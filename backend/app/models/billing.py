from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, Text, Float
from sqlalchemy.orm import relationship
from config.database import Base
from app.utils.time import system_now

class PaymentMethod(Base):
    __tablename__ = "payment_methods"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(50), nullable=False)
    description = Column(Text)
    is_active = Column(Boolean, default=True)
    hospital_id = Column(Integer, ForeignKey("hospitals.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=system_now)
    
    payments = relationship("Payment", back_populates="payment_method")

class Bill(Base):
    __tablename__ = "bills"

    id = Column(Integer, primary_key=True, index=True)
    bill_number = Column(String(50), unique=True, nullable=False)
    patient_id = Column(Integer, ForeignKey("patients.id"), nullable=False)
    bill_type = Column(String(20), nullable=False)  # consultation, lab, pharmacy, admission, outpatient, credit_note
    bill_subtype = Column(String(20), default="final")  # final, interim, advance_receipt
    reference_id = Column(Integer)  # ID of the source record (consultation_id, lab_order_id, etc.)
    subtotal = Column(Float, nullable=False, default=0.0)
    tax_amount = Column(Float, default=0.0)
    discount_amount = Column(Float, default=0.0)
    total_amount = Column(Float, nullable=False)
    status = Column(String(20), default="pending")  # pending, paid, partial, cancelled
    bill_date = Column(DateTime(timezone=True), default=system_now)
    due_date = Column(DateTime)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    notes = Column(Text)
    hospital_id = Column(Integer, ForeignKey("hospitals.id"), nullable=False)

    # Credit notes: parent_bill_id points to the bill the credit note offsets.
    parent_bill_id = Column(Integer, ForeignKey("bills.id"), nullable=True)
    # Free-text referral source (matches the `referred_by` convention on
    # Appointment + PatientLabOrder). Populated by procedure / day-care bills
    # and surfaced in the central billing dashboard + the printed PDF.
    referred_by = Column(String(100), nullable=True)
    # Snapshot of the paying party's GSTIN at invoice time (B2B vs B2C).
    customer_gstin = Column(String(20), nullable=True)
    # Locked when an admission final bill is saved. Null on older bills,
    # which still read the live scheme approval.
    payer_share_amount = Column(Float, nullable=True)
    payer_approval_status = Column(String(20), nullable=True)
    payer_approval_ref = Column(String(100), nullable=True)

    patient = relationship("Patient", back_populates="bills")
    items = relationship("BillItem", back_populates="bill")
    payments = relationship("Payment", back_populates="bill")
    splits = relationship("BillSplit", back_populates="bill", cascade="all, delete-orphan")

class BillItem(Base):
    __tablename__ = "bill_items"
    
    id = Column(Integer, primary_key=True, index=True)
    bill_id = Column(Integer, ForeignKey("bills.id"), nullable=False)
    item_type = Column(String(50), nullable=False)  # consultation, lab_test, medicine, room_charge, etc.
    item_name = Column(String(200), nullable=False)
    item_code = Column(String(50))
    quantity = Column(Float, default=1.0)
    unit_price = Column(Float, nullable=False)
    total_price = Column(Float, nullable=False)
    discount_percentage = Column(Float, default=0.0)
    tax_percentage = Column(Float, default=0.0)
    hsn_sac = Column(String(20), nullable=True)
    tax_category = Column(String(20), nullable=True)  # exempt | taxable | nil
    sgst_pct = Column(Float, default=0.0)
    cgst_pct = Column(Float, default=0.0)
    igst_pct = Column(Float, default=0.0)
    sgst_amount = Column(Float, default=0.0)
    cgst_amount = Column(Float, default=0.0)
    igst_amount = Column(Float, default=0.0)

    # Source pointer for reversal. e.g. ('prescription_item', 42) lets the
    # pharmacy cancel flow find this exact line and emit a credit-note for it.
    source_ref_type = Column(String(50), nullable=True)
    source_ref_id = Column(Integer, nullable=True)

    bill = relationship("Bill", back_populates="items")


def _register_gst_listeners():
    from app.services.gst_classification import register_bill_gst_listeners
    register_bill_gst_listeners()


_register_gst_listeners()

class Payment(Base):
    __tablename__ = "payments"
    
    id = Column(Integer, primary_key=True, index=True)
    payment_number = Column(String(50), unique=True, nullable=False)
    bill_id = Column(Integer, ForeignKey("bills.id"), nullable=False)
    amount_paid = Column(Float, nullable=False)
    payment_method_id = Column(Integer, ForeignKey("payment_methods.id"), nullable=True)
    payment_method_name = Column(String(50), default="cash")
    payment_date = Column(DateTime(timezone=True), default=system_now)
    transaction_reference = Column(String(100))
    notes = Column(Text)
    received_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    # Reversal / refund tracking. A refund row is a Payment with negative
    # amount_paid and parent_payment_id pointing to the original. The original
    # row gets reversed_* populated when fully reversed.
    parent_payment_id = Column(Integer, ForeignKey("payments.id"), nullable=True)
    reversed_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reversed_at = Column(DateTime(timezone=True), nullable=True)
    reversal_reason = Column(Text, nullable=True)

    bill = relationship("Bill", back_populates="payments")
    payment_method = relationship("PaymentMethod", back_populates="payments")

class ServicePayment(Base):
    """Payment ledger for invoices that do not live in the ``bills`` table.

    OP appointments, reception lab orders, pharmacy counter sales and canteen
    sales keep their own header rows. Each money collection against one of
    them (at booking or later) is one row here, so partial payments and
    multi-day / multi-method collections are reported on the day and method
    they were actually received. Refunds are negative rows.

    The parent row caches the running total in its ``amount_paid`` column.
    ``amount_paid IS NULL`` on the parent means the row predates this ledger
    and its collection is derived from ``payment_status`` (legacy rule).
    """
    __tablename__ = "service_payments"

    id = Column(Integer, primary_key=True, index=True)
    hospital_id = Column(Integer, ForeignKey("hospitals.id"), nullable=True, index=True)
    # appointment | lab_order | pharmacy_sale | canteen_sale
    source_type = Column(String(30), nullable=False, index=True)
    source_id = Column(Integer, nullable=False, index=True)
    amount = Column(Float, nullable=False)
    payment_method = Column(String(50), default="cash")
    payment_date = Column(DateTime, nullable=False, default=system_now, index=True)
    reference = Column(String(100), nullable=True)
    notes = Column(Text, nullable=True)
    received_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=system_now)


class InsuranceReceivable(Base):
    """Insurer or TPA amount still owed after an admission bill is closed.

    The approval reduces what the patient owes so the bill can close.
    It is not cash. Rows in ``insurance_receipts`` are the money the
    insurer actually paid.
    """
    __tablename__ = "insurance_receivables"

    id = Column(Integer, primary_key=True, index=True)
    hospital_id = Column(Integer, ForeignKey("hospitals.id"), nullable=False, index=True)
    bill_id = Column(Integer, ForeignKey("bills.id"), nullable=False, unique=True, index=True)
    admission_id = Column(Integer, ForeignKey("admissions.id"), nullable=True, index=True)
    payer_name = Column(String(200), nullable=False)
    approval_reference = Column(String(100), nullable=True)
    approved_amount = Column(Float, nullable=False)
    # pending | partial | received | cancelled
    status = Column(String(20), nullable=False, default="pending", index=True)
    created_at = Column(DateTime(timezone=True), default=system_now)
    updated_at = Column(DateTime(timezone=True), onupdate=system_now)


class InsuranceReceipt(Base):
    """Money received from an insurer or TPA against one receivable."""
    __tablename__ = "insurance_receipts"

    id = Column(Integer, primary_key=True, index=True)
    receivable_id = Column(Integer, ForeignKey("insurance_receivables.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)
    payment_method = Column(String(30), nullable=False, default="neft")
    payment_date = Column(DateTime(timezone=True), nullable=False, default=system_now, index=True)
    reference = Column(String(100), nullable=True)
    notes = Column(Text, nullable=True)
    received_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=system_now)
    voided_at = Column(DateTime(timezone=True), nullable=True)
    voided_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    void_reason = Column(Text, nullable=True)
