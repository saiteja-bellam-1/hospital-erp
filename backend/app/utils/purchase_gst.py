"""How GST applies to a pharmacy purchase, derived from the supplier master.

Supplier fields used:
  ledger_type  — GST registration: registered | unregistered | composition
  gst_heading  — supply type: local | interstate | composition | exempt

Unregistered and composition dealers cannot charge GST on their invoice
(composition dealers issue a Bill of Supply), so their purchases carry no
GST component at all. Registered interstate suppliers charge IGST; registered
local suppliers charge CGST + SGST.
"""
from typing import Optional, Tuple

GST_INTRA = "intra"   # CGST + SGST
GST_INTER = "inter"   # IGST
GST_NONE = "none"     # no GST component (unregistered / composition / exempt)

GST_TREATMENTS = (GST_INTRA, GST_INTER, GST_NONE)


def supplier_gst_treatment(supplier) -> str:
    """Map a PharmacySupplier row to a purchase GST treatment."""
    if supplier is None:
        return GST_INTRA
    registration = (getattr(supplier, "ledger_type", None) or "registered").strip().lower()
    heading = (getattr(supplier, "gst_heading", None) or "local").strip().lower()
    if registration in ("unregistered", "composition"):
        return GST_NONE
    if heading in ("composition", "exempt"):
        return GST_NONE
    if heading == "interstate":
        return GST_INTER
    return GST_INTRA


def purchase_treatment(purchase) -> str:
    """Treatment stored on a purchase; NULL (pre-feature rows) means CGST + SGST."""
    t = (getattr(purchase, "gst_treatment", None) or "").strip().lower()
    return t if t in GST_TREATMENTS else GST_INTRA


def purchase_line_gst(hsn_row, treatment: str) -> Tuple[float, float, float, float]:
    """Return (total_pct, sgst_pct, cgst_pct, igst_pct) for one purchase line.

    Exactly one side is populated: either SGST + CGST, or IGST, never both, so
    anything summing the three percentages gets the true rate.
    """
    if hsn_row is None or treatment == GST_NONE:
        return 0.0, 0.0, 0.0, 0.0
    sgst = float(getattr(hsn_row, "sgst_pct", 0) or 0)
    cgst = float(getattr(hsn_row, "cgst_pct", 0) or 0)
    igst = float(getattr(hsn_row, "igst_pct", 0) or 0)
    total = (sgst + cgst) or igst
    if treatment == GST_INTER:
        return total, 0.0, 0.0, total
    if not (sgst or cgst) and igst:
        # HSN master only has IGST filled in — split it evenly for a local supply.
        sgst = cgst = igst / 2.0
    return total, sgst, cgst, 0.0


def normalized_line_pcts(sgst: Optional[float], cgst: Optional[float], igst: Optional[float]) -> Tuple[float, float, float]:
    """Clean up legacy snapshots that stored igst = sgst + cgst alongside the split."""
    s, c, i = float(sgst or 0), float(cgst or 0), float(igst or 0)
    if s or c:
        return s, c, 0.0
    return 0.0, 0.0, i
