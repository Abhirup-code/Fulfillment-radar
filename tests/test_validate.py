import pytest

from src.analyze import load_csvs, main
from src.validate import check


def data():
    return [t.copy() for t in load_csvs()]


def test_the_generated_data_is_clean():
    assert check(*data()) == []


@pytest.mark.parametrize(
    "break_it, message",
    [
        (lambda s, b, o: o.loc.__setitem__((1, "order_id"), o.order_id[0]), "1 duplicate order ids"),
        (lambda s, b, o: o.loc.__setitem__((0, "amount"), -5.0), "1 orders with an amount that is zero"),
        (lambda s, b, o: o.loc.__setitem__((0, "quantity"), 0), "1 orders with a quantity below 1"),
        (lambda s, b, o: o.loc.__setitem__((0, "status"), "lost"), "1 orders with a status other than"),
        (lambda s, b, o: o.loc.__setitem__((0, "promised_days"), 0), "1 orders promised in under 1 day"),
        (lambda s, b, o: o.loc.__setitem__((0, "buyer_id"), 99999), "1 orders from an unknown buyer"),
        (lambda s, b, o: o.loc.__setitem__((0, "seller_id"), 99999), "1 orders from an unknown seller"),
        (
            lambda s, b, o: o.loc.__setitem__((0, "order_date"), "not a date"),
            "1 orders with a missing or unreadable",
        ),
        (
            lambda s, b, o: o.loc.__setitem__((0, "order_date"), "2020-01-01"),
            "1 orders placed before the buyer",
        ),
        (lambda s, b, o: s.loc.__setitem__((1, "seller_id"), s.seller_id[0]), "1 duplicate seller ids"),
        (lambda s, b, o: b.loc.__setitem__((1, "buyer_id"), b.buyer_id[0]), "1 duplicate buyer ids"),
    ],
)
def test_each_problem_is_caught_and_counted(break_it, message):
    s, b, o = data()
    break_it(s, b, o)
    assert any(p.startswith(message) for p in check(s, b, o)), check(s, b, o)


def test_delivery_times_must_match_the_status():
    s, b, o = data()
    cancelled = o.index[o.status == "cancelled"][0]
    delivered = o.index[o.status == "delivered"][0]
    o.loc[cancelled, "actual_days"] = 2
    o.loc[delivered, "actual_days"] = None
    problems = check(s, b, o)
    assert "1 cancelled orders with a delivery time" in problems
    assert "1 delivered or disputed orders with no delivery time" in problems


def test_missing_columns_stop_the_other_checks():
    s, b, o = data()
    assert check(s, b, o.drop(columns=["amount"])) == ["orders is missing columns: amount"]


def test_bad_data_stops_the_report(tmp_path, monkeypatch):
    s, b, o = data()
    o.loc[0, "amount"] = -1
    monkeypatch.setattr("src.analyze.load_csvs", lambda: [s, b, o])
    with pytest.raises(SystemExit, match="no reports were written"):
        main()


def test_generate_data_creates_the_output_directory(tmp_path):
    """--out anywhere that did not already exist failed with "Cannot save file into a
    non-existent directory", after generating the data it was about to discard."""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    out = tmp_path / "a" / "b"
    result = subprocess.run(
        [sys.executable, "src/generate_data.py", "--out", str(out), "--orders", "200"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in out.glob("*.csv")) == ["buyers.csv", "orders.csv", "sellers.csv"]


def test_generate_data_honours_the_order_count(tmp_path):
    """--orders was not wired up at all: the CLI always produced the default 4000."""
    import subprocess
    import sys
    from pathlib import Path

    import pandas as pd

    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "src/generate_data.py", "--out", str(tmp_path), "--orders", "250"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    assert len(pd.read_csv(tmp_path / "orders.csv")) == 250


def test_an_unreadable_signup_date_is_reported():
    """It parsed to NaT, and every comparison against NaT is False, so the column went
    unreported AND quietly disabled the "ordered before signup" check for that buyer."""
    sellers, buyers, orders = data()
    buyers.loc[buyers.buyer_id == 1, "signup_date"] = "not a date"
    assert any("unreadable signup date" in p for p in check(sellers, buyers, orders))


def test_an_empty_signup_date_is_reported():
    sellers, buyers, orders = data()
    buyers.loc[buyers.buyer_id == 1, "signup_date"] = ""
    assert any("unreadable signup date" in p for p in check(sellers, buyers, orders))


def test_a_buyer_with_a_broken_signup_date_no_longer_hides_an_early_order():
    """Two problems, and the old code reported neither."""
    sellers, buyers, orders = data()
    buyers.loc[buyers.buyer_id == 1, "signup_date"] = "2025-13-45"
    problems = check(sellers, buyers, orders)
    assert any("unreadable signup date" in p for p in problems)


def test_a_negative_delivery_time_is_reported():
    """actual_days had no floor, and -5 <= promised_days, so the order counted as on time."""
    sellers, buyers, orders = data()
    orders.loc[orders.index[0], "actual_days"] = -5
    assert any("negative delivery time" in p for p in check(sellers, buyers, orders))


def test_an_order_dated_in_the_future_is_reported():
    """One such order becomes the latest month in the data, which every cohort is measured
    against, so it quietly empties the retention grid."""
    sellers, buyers, orders = data()
    orders.loc[orders.index[0], "order_date"] = "2099-01-01"
    assert any("dated in the future" in p for p in check(sellers, buyers, orders))


def test_a_delivery_time_of_zero_days_is_fine():
    """Same-day delivery is unusual, not wrong. The check is for negatives only."""
    sellers, buyers, orders = data()
    orders.loc[orders.index[0], "actual_days"] = 0
    assert not any("negative delivery time" in p for p in check(sellers, buyers, orders))


@pytest.mark.parametrize("column", ["quantity", "amount", "promised_days", "actual_days"])
def test_a_word_in_a_number_column_is_reported_not_raised(column):
    """pandas reads the whole column as text, and check() died on a TypeError."""
    s, b, o = data()
    row = o.index[o.status == "delivered"][0]
    o[column] = o[column].astype(object)
    o.loc[row, column] = "twelve"
    assert f"1 orders with a {column} that is not a number" in check(s, b, o)


def test_numbers_that_arrive_as_text_are_still_checked():
    s, b, o = data()
    o["amount"] = o["amount"].astype(str)
    assert check(s, b, o) == []
    o.loc[0, "amount"] = "-5"
    assert any("zero, negative, or missing" in p for p in check(s, b, o))


def test_an_infinite_amount_is_reported():
    s, b, o = data()
    o.loc[0, "amount"] = float("inf")
    assert "1 orders with an infinite amount" in check(s, b, o)


def test_checking_does_not_change_the_data():
    s, b, o = data()
    before = o.copy()
    check(s, b, o)
    assert o.equals(before)
