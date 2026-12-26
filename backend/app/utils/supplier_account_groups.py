"""Supplier account groups (the accounting group a supplier ledger sits under).

Groups are stored by name on ``PharmacySupplier.account_group``. The usual
choices are offered as standard; any other name is a hospital-defined group,
treated as a sub-group of Sundry Creditors when exported to Tally.
Names are compared case-insensitively.
"""
from typing import Optional

DEFAULT_ACCOUNT_GROUP = "Sundry Creditors"
MAX_ACCOUNT_GROUP_LENGTH = 60

# Offered in the supplier form.
STANDARD_ACCOUNT_GROUPS = (
    DEFAULT_ACCOUNT_GROUP,
    "Sundry Debtors",
    "Current Liabilities",
    "Branch / Divisions",
)

# Groups every Tally company already has, so they must never be re-created.
TALLY_BUILTIN_GROUPS = STANDARD_ACCOUNT_GROUPS + (
    "Bank Accounts", "Bank OD A/c", "Capital Account", "Cash-in-Hand", "Current Assets",
    "Deposits (Asset)", "Direct Expenses", "Direct Incomes", "Duties & Taxes", "Fixed Assets",
    "Indirect Expenses", "Indirect Incomes", "Investments", "Loans & Advances (Asset)",
    "Loans (Liability)", "Misc. Expenses (ASSET)", "Provisions", "Purchase Accounts",
    "Reserves & Surplus", "Sales Accounts", "Secured Loans", "Stock-in-Hand",
    "Suspense A/c", "Unsecured Loans",
)
_BUILTIN_BY_KEY = {g.casefold(): g for g in TALLY_BUILTIN_GROUPS}


def normalize_account_group(value: Optional[str]) -> str:
    """Trim, collapse spaces, default blanks, and fix the case of built-in names."""
    name = " ".join(str(value or "").split())
    if not name:
        return DEFAULT_ACCOUNT_GROUP
    return _BUILTIN_BY_KEY.get(name.casefold(), name)


def account_group_key(value: Optional[str]) -> str:
    """Key for comparing / grouping by account group."""
    return normalize_account_group(value).casefold()


def is_tally_builtin_group(value: Optional[str]) -> bool:
    return account_group_key(value) in _BUILTIN_BY_KEY
