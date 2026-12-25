from pathlib import Path

import pandas as pd
import pytest

from src.analyze import build_db, run_all
from src.generate_data import generate

# Anchored to this file, not to the working directory. Three tests below read the committed
# CSVs, and with a relative path they passed only when pytest happened to be invoked from the
# repository root. Run from anywhere else, including most IDE test runners, they failed with
# FileNotFoundError on data that was sitting right there.
DATA = Path(__file__).resolve().parents[1] / "data"


def test_data_is_deterministic():
    a = generate(seed=1, n_orders=300)[2]
    b = generate(seed=1, n_orders=300)[2]
    pd.testing.assert_frame_equal(a, b)


def test_no_orphan_foreign_keys():
    con = build_db()
    orphans = con.execute("""SELECT COUNT(*) FROM orders o
        LEFT JOIN buyers b USING (buyer_id) LEFT JOIN sellers s USING (seller_id)
        WHERE b.buyer_id IS NULL OR s.seller_id IS NULL""").fetchone()[0]
    assert orphans == 0


def test_order_ids_unique_and_amounts_positive():
    o = pd.read_csv(DATA / "orders.csv")
    assert o.order_id.is_unique and (o.amount > 0).all()


def test_gmv_reconciles_with_raw_data():
    con = build_db()
    r = run_all(con)
    raw = pd.read_csv(DATA / "orders.csv")
    expected = round(raw.loc[raw.status != "cancelled", "amount"].sum(), 2)
    assert round(r["monthly_kpis"]["gmv"].sum(), 2) == expected


def test_cancellation_spike_is_detected():
    r = run_all(build_db())
    c = r["cancellation_rate_by_month"].set_index("month")["cancel_rate_pct"]
    assert c.idxmax() == "2025-08"


def test_late_seller_is_lowest_on_time():
    r = run_all(build_db())
    assert int(r["seller_on_time"].iloc[0]["seller_id"]) == 7


def test_repeat_buyers_spend_more():
    r = run_all(build_db()).get("repeat_vs_one_time").set_index("segment")
    assert r.loc["repeat", "avg_spend"] > r.loc["one-time", "avg_spend"]


def test_the_spike_drilldown_finds_it_everywhere_not_in_one_group():
    d = run_all(build_db())["cancellation_drilldown"]
    assert set(d["peak_month"]) == {"2025-08"}
    assert set(d["dimension"]) == {"buyer region", "seller region", "category"}
    # The planted spike is marketplace-wide, so every group at least doubles.
    assert (d["peak_cancel_pct"] > 2 * d["other_cancel_pct"]).all(), d


def test_the_drilldown_covers_every_order_once_per_dimension():
    con = build_db()
    d = run_all(con)["cancellation_drilldown"]
    peak_orders = con.execute("SELECT COUNT(*) FROM orders WHERE order_date LIKE '2025-08%'").fetchone()[0]
    assert (d.groupby("dimension")["peak_orders"].sum() == peak_orders).all()


def test_wilson_interval_matches_known_values():
    from src.analyze import wilson

    assert wilson(50, 100) == (40.4, 59.6)
    assert wilson(0, 0) == (0.0, 100.0)
    lo, hi = wilson(10, 10)
    assert hi == 100.0 and lo < 100


def test_only_the_planted_late_seller_is_flagged():
    f = run_all(build_db())["seller_flags"]
    assert f.loc[f.status == "below target", "seller_id"].tolist() == [7]
    # The next lowest seller looks low but its interval still reaches the target.
    assert f.iloc[1]["status"] == "too close to call"
    assert (f.ci_low_pct <= f.on_time_pct).all() and (f.on_time_pct <= f.ci_high_pct).all()


def test_the_report_builds_end_to_end(tmp_path):
    from src.analyze import main

    out = tmp_path / "reports"
    main(out)
    text = (out / "FINDINGS.md").read_text()
    assert "Seller **7**" in text and "too close to call" in text
    assert (out / "seller_flags.csv").exists()
    assert len(list((out / "charts").glob("*.png"))) == 7


def test_every_buyer_with_an_order_is_in_exactly_one_cohort():
    con = build_db()
    cr = run_all(con)["cohort_retention"]
    buyers = con.execute(
        "SELECT COUNT(DISTINCT buyer_id) FROM orders WHERE status != 'cancelled'"
    ).fetchone()[0]
    sizes = cr.drop_duplicates("cohort")["cohort_buyers"].sum()
    # Buyers whose first order is in the final month have no later month to measure, so no row.
    last = con.execute("""SELECT COUNT(*) FROM (SELECT buyer_id, MIN(substr(order_date,1,7)) AS c
        FROM orders WHERE status != 'cancelled' GROUP BY buyer_id) WHERE c = '2025-12'""").fetchone()[0]
    assert sizes + last == buyers
    assert cr.retention_pct.between(0, 100).all()


def test_month_one_retention_matches_a_pandas_recount():
    cr = run_all(build_db())["cohort_retention"].set_index(["cohort", "months_after"])
    o = pd.read_csv(DATA / "orders.csv")
    o = o[o.status != "cancelled"].assign(month=lambda d: pd.PeriodIndex(d.order_date, freq="M"))
    first = o.groupby("buyer_id").month.min()
    sept = first[first == pd.Period("2025-09", "M")].index
    came_back = o[o.buyer_id.isin(sept) & (o.month == pd.Period("2025-10", "M"))].buyer_id.nunique()
    assert cr.loc[("2025-09", 1), "active_buyers"] == came_back
    assert cr.loc[("2025-09", 1), "cohort_buyers"] == len(sept)


def test_only_delivered_orders_count_towards_the_on_time_rate():
    """It used to be status != 'cancelled', so disputed orders landed in a column called
    delivered_orders and in the rate computed from it."""
    con = build_db()
    report = run_all(con)["seller_on_time"].set_index("seller_id")
    truth = dict(
        con.execute("SELECT seller_id, COUNT(*) FROM orders WHERE status='delivered' GROUP BY seller_id")
    )
    for seller_id, row in report.iterrows():
        assert row["delivered_orders"] == truth[seller_id]


def test_the_dataset_actually_contains_disputed_orders():
    """Without these the test above would pass on a technicality."""
    con = build_db()
    assert con.execute("SELECT COUNT(*) FROM orders WHERE status='disputed'").fetchone()[0] > 0


def test_the_database_refuses_an_order_from_a_buyer_who_does_not_exist():
    """schema.sql has always declared these foreign keys. SQLite ignored them until build_db
    turned the pragma on, so an orphan row used to insert cleanly and then vanish from joins."""
    import sqlite3

    con = build_db()
    assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO orders VALUES (999999, 123456789, 1, '2025-06-01', 1, 10.0, 'delivered', 2, 2)"
        )


def test_the_database_refuses_an_order_from_a_seller_who_does_not_exist():
    import sqlite3

    con = build_db()
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO orders VALUES (999998, 1, 987654321, '2025-06-01', 1, 10.0, 'delivered', 2, 2)"
        )


def test_month_before_wraps_the_year():
    from src.analyze import month_before

    assert month_before("2025-08") == "2025-07"
    assert month_before("2025-01") == "2024-12"
    assert month_before("2025-10") == "2025-09"


def test_the_spike_paragraph_follows_the_data_not_a_hardcoded_month(tmp_path):
    """The comparison used to name 2025-08 and 2025-07 outright, so on data whose spike landed
    anywhere else the report described a month it had not measured."""
    from src.analyze import build_db, findings, run_all
    from src.generate_data import generate

    sellers, buyers, orders = generate(seed=42)
    # Move every order back two months: the planted August spike becomes a June one.
    shifted = pd.to_datetime(orders.order_date) - pd.DateOffset(months=2)
    orders = orders.assign(order_date=shifted.dt.strftime("%Y-%m-%d"))
    for name, df in (("sellers", sellers), ("buyers", buyers), ("orders", orders)):
        df.to_csv(tmp_path / f"{name}.csv", index=False)

    text = findings(run_all(build_db(tmp_path)))
    assert "2025-06 cohort, which started during the cancellation spike" in text
    assert "2025-08 cohort" not in text


def _reports_for(orders, tmp_path):
    """Build the report set from a modified orders table and the committed sellers/buyers."""
    from src.analyze import build_db, run_all

    for name in ("sellers", "buyers"):
        pd.read_csv(DATA / f"{name}.csv").to_csv(tmp_path / f"{name}.csv", index=False)
    orders.to_csv(tmp_path / "orders.csv", index=False)
    return run_all(build_db(tmp_path))


def test_findings_survives_a_dataset_where_no_seller_qualifies(tmp_path):
    """A short date range leaves nobody above the 30-delivery bar. findings() used to die on
    IndexError at s.iloc[0] rather than say there was nothing to report."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    r = _reports_for(orders[orders.order_date < "2025-06-01"], tmp_path)
    assert len(r["seller_on_time"]) == 0

    text = findings(r)
    assert "No seller has enough deliveries to judge" in text
    assert "## 3." in text and "## 5." in text  # the rest of the report still builds


def test_findings_handles_exactly_one_qualifying_seller(tmp_path):
    """With one seller there is no field to rank it against, so the comparison is dropped."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    r = _reports_for(orders[orders.seller_id == 7], tmp_path)
    assert len(r["seller_on_time"]) == 1

    text = findings(r)
    assert "no field to rank it against" in text
    assert "too close to call" not in text.split("## 3.")[0]


def test_the_retention_rate_does_not_become_nan_when_no_cohort_is_big_enough(tmp_path, recwarn):
    """It was a bare sum/sum. With every cohort under the minimum that is 0/0, so the report
    printed "**nan%** of new buyers" after a RuntimeWarning nobody was reading."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    r = _reports_for(orders[orders.seller_id == 7], tmp_path)
    assert (r["cohort_retention"]["cohort_buyers"] < 20).all()

    text = findings(r)
    assert "nan" not in text.lower()
    assert "No cohort is big enough to measure repeat ordering" in text
    assert not [w for w in recwarn if issubclass(w.category, RuntimeWarning)]


def test_the_two_order_counts_are_named_apart():
    """monthly_kpis and cancellation_rate_by_month both had a column called "orders" for the
    same month, holding different numbers, because only one of them excludes cancellations."""
    r = run_all(build_db())
    monthly = r["monthly_kpis"]
    cancels = r["cancellation_rate_by_month"]
    assert "orders" not in monthly.columns
    assert "billable_orders" in monthly.columns

    joined = monthly.set_index("month").join(cancels.set_index("month"), how="inner")
    gap = (joined["orders"] - joined["billable_orders"]).sum()
    assert gap == joined["cancelled"].sum() > 0


def test_a_group_with_no_orders_in_the_spike_month_is_not_counted_as_agreeing(tmp_path):
    """The paragraph claimed the rate rose in every region and category, then quoted a min and
    max from pandas, which skips NaN. A group with no orders at all in the spike month was
    therefore silently folded into "every"."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    sellers = pd.read_csv(DATA / "sellers.csv")
    detroit = sellers.loc[sellers.region == "Detroit", "seller_id"]
    quiet = orders.seller_id.isin(detroit) & orders.order_date.str.startswith("2025-08")
    r = _reports_for(orders[~quiet], tmp_path)

    d = r["cancellation_drilldown"]
    assert (d["peak_orders"] == 0).sum() == 1
    assert d["peak_cancel_pct"].isna().sum() == 1

    # textwrap.fill means the sentence can break across lines, so compare on one line
    text = " ".join(findings(r).split())
    assert "1 of the 15 groups had no orders at all in 2025-08 and are left out" in text
    assert "rose in every buyer region" not in text


def test_the_usual_report_says_nothing_about_missing_groups():
    """Every group has orders in the spike month in the committed data, so the caveat stays out."""
    from src.analyze import findings

    text = " ".join(findings(run_all(build_db())).split())
    assert "had no orders at all" not in text
    assert "It was not one region or one category" in text


@pytest.mark.parametrize("kind", ["one-time", "repeat"])
def test_findings_survives_a_dataset_with_only_one_kind_of_buyer(tmp_path, kind):
    """The query groups by segment, so an empty segment has no row, and .loc raised KeyError."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    if kind == "one-time":
        orders = orders.drop_duplicates("buyer_id")
    else:
        billable = orders[orders.status != "cancelled"].groupby("buyer_id").size()
        orders = orders[orders.buyer_id.isin(billable[billable >= 2].index)]
    r = _reports_for(orders, tmp_path)
    assert r["repeat_vs_one_time"]["segment"].tolist() == [kind]
    assert f"## 3. Every buyer is a {kind} buyer" in findings(r)


def test_the_revenue_heading_follows_the_share():
    from src.analyze import repeat_text

    table = pd.DataFrame(
        {
            "segment": ["one-time", "repeat"],
            "buyers": [90, 10],
            "avg_spend": [100.0, 200.0],
            "total_spend": [9000.0, 2000.0],
        }
    )
    assert repeat_text(table)[0] == "One-time buyers carry the revenue"


def _seller_section(orders, tmp_path):
    from src.analyze import findings

    r = _reports_for(orders, tmp_path)
    text = findings(r).split("## 2. ")[1].split("## 3.")[0]
    return r["seller_flags"], " ".join(text.split())


def test_no_seller_is_called_late_when_none_is(tmp_path):
    """With seller 7 on time, the report picked the next lowest, quoted an interval that reached
    91.9%, and said all of it was under 85%."""
    orders = pd.read_csv(DATA / "orders.csv")
    fixed = (orders.seller_id == 7) & orders.actual_days.notna()
    orders.loc[fixed, "actual_days"] = orders.promised_days
    flags, text = _seller_section(orders, tmp_path)
    assert not (flags.status == "below target").any()
    assert text.startswith("No seller is reliably late")
    assert "not bad luck" not in text


def test_several_late_sellers_are_not_reported_as_one(tmp_path):
    orders = pd.read_csv(DATA / "orders.csv")
    late = orders.seller_id.isin([3, 7]) & (orders.status == "delivered") & (orders.order_id % 2 == 0)
    orders.loc[late, "actual_days"] = 9
    flags, text = _seller_section(orders, tmp_path)
    assert set(flags.loc[flags.status == "below target", "seller_id"]) == {3, 7}
    assert text.startswith("2 sellers are reliably late")
    assert "the others are 3 " in text


def test_the_seller_it_leads_with_is_one_that_is_flagged():
    """The lowest rate can belong to a seller with too few orders to be sure about."""
    from src.analyze import seller_flags, seller_text

    on_time = pd.DataFrame(
        {
            "seller_id": [1, 2, 3],
            "category": ["Meat", "Dairy", "Bakery"],
            "region": ["Chicago"] * 3,
            "delivered_orders": [30, 400, 400],
            "on_time_pct": [73.3, 75.0, 95.0],
        }
    )
    flags = seller_flags(on_time)
    assert flags.status.tolist() == ["too close to call", "below target", "meets target"]
    assert "Seller **2**" in seller_text(on_time, flags, 85.0)[1]


def test_a_year_without_cancellations_has_no_spike(tmp_path):
    """Some month is always the maximum. The report said cancellations spiked in it, at 0.0%."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    text = findings(_reports_for(orders[orders.status != "cancelled"], tmp_path))
    assert "## 1. No month stands out for cancellations" in text
    assert "spiked" not in text
    assert "during the cancellation spike" not in text


def test_a_single_month_cannot_be_a_spike(tmp_path):
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    text = findings(_reports_for(orders[orders.order_date.str.startswith("2025-08")], tmp_path))
    assert "only one month of orders" in " ".join(text.split())
    assert "nan" not in text.lower()


def test_a_spike_in_one_category_is_not_called_marketplace_wide(tmp_path):
    """Every August cancellation moved into one category. The report still said it was not one
    category, with a range of 0.0% to 100.0% beside it."""
    from src.analyze import findings

    orders = pd.read_csv(DATA / "orders.csv")
    sellers = pd.read_csv(DATA / "sellers.csv")
    drinks = orders.seller_id.isin(sellers.loc[sellers.category == "Beverages", "seller_id"])
    august = orders.order_date.str.startswith("2025-08")
    orders.loc[august & ~drinks & (orders.status == "cancelled"), ["status", "actual_days"]] = [
        "delivered",
        2,
    ]
    orders.loc[august & drinks, ["status", "actual_days"]] = ["cancelled", None]
    text = " ".join(findings(_reports_for(orders, tmp_path)).split())
    assert "Cancellations spiked in 2025-08" in text
    assert "highest in Beverages (category), at **100.0%**" in text
    assert "It was not one region or one category" not in text
    assert "marketplace-wide" not in text


def test_a_spike_cohort_above_average_is_not_called_below_average():
    """ "That is below average" was part of the sentence, not something anyone had checked."""
    from src.analyze import spike_text

    text = spike_text("2025-08", "2025-07", 60.0, 40.0, average=42.0)
    assert "below average" not in text
    assert "no lower than the 42% average" in text


@pytest.mark.parametrize("prior", [28.8, 50.0])
def test_a_spike_cohort_below_average_still_is(prior):
    from src.analyze import spike_text

    assert "That is below average" in spike_text("2025-08", "2025-07", 34.2, prior, average=42.0)
