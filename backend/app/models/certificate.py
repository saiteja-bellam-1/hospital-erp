"""Certificates, consents and forms issued at the front desk."""
from sqlalchemy import JSON, Column, Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import relationship

from app.utils.time import system_now
from config.database import Base


class IssuedCertificate(Base):
    """One issued document. Never edited after issue: cancel it and issue again,
    so a reprint always matches the paper that was handed over."""
    __tablename__ = "issued_certificates"
    __table_args__ = (
        UniqueConstraint("hospital_id", "certificate_type", "year", "sequence", name="uq_issued_certificate_seq"),
        Index("ix_issued_certificates_hosp_created", "hospital_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    hospital_id = Column(Integer, ForeignKey("hospitals.id"), nullable=False)
    certificate_type = Column(String(40), nullable=False)
    certificate_number = Column(String(30), nullable=False, index=True)
    year = Column(Integer, nullable=False)
    sequence = Column(Integer, nullable=False)
    certificate_date = Column(Date, nullable=False)
    patient_id = Column(Integer, ForeignKey("patients.id"), nullable=False, index=True)
    doctor_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    guardian_relation = Column(String(10), nullable=True)
    guardian_name = Column(String(150), nullable=True)
    # What was typed, by field key (see services/certificate_catalog.py)
    field_values = Column(JSON, nullable=False, default=dict)
    # Patient and doctor details as printed, so later edits don't change a reprint
    snapshot = Column(JSON, nullable=False, default=dict)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, default=system_now, nullable=False)
    cancelled_at = Column(DateTime, nullable=True)
    cancelled_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    cancel_reason = Column(String(300), nullable=True)

    patient = relationship("Patient", foreign_keys=[patient_id])
    created_by = relationship("User", foreign_keys=[created_by_id])
    cancelled_by = relationship("User", foreign_keys=[cancelled_by_id])
