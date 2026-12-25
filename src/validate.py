"""Data quality checks that run before any KPI is computed.

A dashboard built on bad rows is worse than no dashboard, so the analysis stops with a clear
list of problems instead of quietly producing wrong numbers.
"""

import numpy as np
import pandas as pd

DATE_FORMAT = "%Y-%m-%d"  # both date columns; without it pandas guesses per row and warns
STATUSES = {"delivered", "cancelled", "disputed"}
COLUMNS = {
    "sellers": ["seller_id", "category", "region"],
    "buyers": ["buyer_id", "region", "signup_date"],
    "orders": [
        "order_id",
        "buyer_id",
        "seller_id",
        "order_date",
        "quantity",
        "amount",
        "status",
        "promised_days",
        "actual_days",
    ],
}


def check(sellers: pd.DataFrame, buyers: pd.DataFrame, orders: pd.DataFrame) -> list[str]:
    """Every problem found, as a sentence. An empty list means the data is fit to analyze."""
    tables = {"sellers": sellers, "buyers": buyers, "orders": orders}
    problems = []
    for name, cols in COLUMNS.items():
        missing = [c for c in cols if c not in tables[name].columns]
        if missing:
            problems.append(f"{name} is missing columns: {', '.join(missing)}")
    if problems:
        return problems  # the checks below need these columns

    def bad(mask, what):
        n = int(mask.sum())
        if n:
            problems.append(f"{n} {what}")

    # A CSV column with one stray word in it is read as text, and comparing text with a number
    # raises. That took the whole check down with a TypeError, on exactly the kind of file it is
    # here to describe. Unreadable values are reported on their own and then treated as missing.
    o = orders.copy()
    for col in ("quantity", "amount", "promised_days", "actual_days"):
        numbers = pd.to_numeric(o[col], errors="coerce").astype(float)
        bad(numbers.isna() & o[col].notna(), f"orders with a {col} that is not a number")
        # Infinity is above zero, so it passed as an amount and made every total infinite.
        bad(np.isinf(numbers), f"orders with an infinite {col}")
        o[col] = numbers
    bad(o.order_id.duplicated(), "duplicate order ids")
    bad(sellers.seller_id.duplicated(), "duplicate seller ids")
    bad(buyers.buyer_id.duplicated(), "duplicate buyer ids")
    bad(~(o.amount > 0), "orders with an amount that is zero, negative, or missing")
    bad(~(o.quantity >= 1), "orders with a quantity below 1")
    bad(~o.status.isin(STATUSES), f"orders with a status other than {', '.join(sorted(STATUSES))}")
    bad(~(o.promised_days >= 1), "orders promised in under 1 day")
    cancelled = o.status == "cancelled"
    bad(cancelled & o.actual_days.notna(), "cancelled orders with a delivery time")
    bad(
        ~cancelled & o.status.isin(STATUSES) & o.actual_days.isna(),
        "delivered or disputed orders with no delivery time",
    )
    bad(~o.buyer_id.isin(buyers.buyer_id), "orders from an unknown buyer")
    bad(~o.seller_id.isin(sellers.seller_id), "orders from an unknown seller")
    # promised_days had a floor and actual_days had none, so a delivery time of -5 days was
    # accepted and then counted as comfortably on time, since -5 <= promised.
    bad(o.actual_days < 0, "orders with a negative delivery time")

    dates = pd.to_datetime(o.order_date, errors="coerce", format=DATE_FORMAT)
    bad(dates.isna(), "orders with a missing or unreadable date")

    # A signup_date that will not parse became NaT, and every comparison against NaT is False,
    # so the before-signup check below silently skipped that buyer instead of failing. The bad
    # column went unreported and took a real check down with it.
    signup_dates = pd.to_datetime(buyers.signup_date, errors="coerce", format=DATE_FORMAT)
    bad(signup_dates.isna(), "buyers with a missing or unreadable signup date")

    # drop_duplicates: a duplicated buyer is reported above and must not crash this lookup
    first_signup = buyers.drop_duplicates("buyer_id").set_index("buyer_id").signup_date
    signup = pd.to_datetime(o.buyer_id.map(first_signup), errors="coerce", format=DATE_FORMAT)
    bad(dates < signup, "orders placed before the buyer signed up")
    # Nothing stopped a date in the future. One order dated 2099 creates seventy-odd empty
    # months in the cohort grid and becomes the "latest month" every cohort is measured against.
    bad(dates > pd.Timestamp.today().normalize(), "orders dated in the future")
    return problems
