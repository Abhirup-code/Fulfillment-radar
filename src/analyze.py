"""Load the CSVs into SQLite, run the KPI queries, and write tables, charts and findings."""

import math
import re
import sqlite3
import textwrap
from pathlib import Path

import matplotlib
import numpy as np
import pandas as pd

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from src.validate import check

ROOT = Path(__file__).resolve().parents[1]


def build_db(data_dir=ROOT / "data"):
    con = sqlite3.connect(":memory:")
    # SQLite ignores REFERENCES unless this is switched on, per connection, before any data is
    # loaded. schema.sql has declared the foreign keys since the first commit and nothing has
    # ever enforced them: an order naming a buyer and a seller that do not exist loaded without
    # complaint and then quietly dropped out of every query that joins.
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript((ROOT / "sql" / "schema.sql").read_text())
    # Parents before children, or the orders insert fails against its own foreign keys.
    for t in ("sellers", "buyers", "orders"):
        pd.read_csv(Path(data_dir) / f"{t}.csv").to_sql(t, con, if_exists="append", index=False)
    return con


def load_queries():
    text = (ROOT / "sql" / "kpis.sql").read_text()
    out = {}
    for block in re.split(r"-- name: ", text)[1:]:
        name, sql = block.split("\n", 1)
        out[name.strip()] = sql.strip()
    return out


def run_all(con):
    r = {name: pd.read_sql_query(sql, con) for name, sql in load_queries().items()}
    r["seller_flags"] = seller_flags(r["seller_on_time"])
    return r


MIN_COHORT = 20  # smaller cohorts swing too much to compare
SPIKE_RATIO = 2.0  # how many times a typical month the worst one must reach to be called a spike
ON_TIME_TARGET = 85.0  # the on-time rate a seller is expected to hold, in percent


def wilson(successes, n, z=1.96):
    """95% Wilson score interval for a rate, in percent. It stays sensible for small samples,
    where the plain +/- formula breaks down."""
    if n == 0:
        return 0.0, 100.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(100 * (centre - half), 1), round(100 * (centre + half), 1)


def seller_flags(seller_on_time, target=ON_TIME_TARGET):
    """Which sellers are below the on-time target for sure, and which only look low by chance.

    A seller is flagged only when even the top of its 95% interval is under the target.
    """
    out = seller_on_time[["seller_id", "category", "region", "delivered_orders", "on_time_pct"]].copy()
    bounds = [
        wilson(round(r.on_time_pct * r.delivered_orders / 100), r.delivered_orders) for r in out.itertuples()
    ]
    out["ci_low_pct"] = [b[0] for b in bounds]
    out["ci_high_pct"] = [b[1] for b in bounds]
    out["status"] = [
        "below target" if hi < target else "meets target" if lo >= target else "too close to call"
        for lo, hi in bounds
    ]
    return out


def charts(r, outdir):
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    m = r["monthly_kpis"]
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.bar(m["month"], m["gmv"], color="#2b6cb0")
    ax.set_title("Monthly GMV (synthetic data)")
    ax.set_ylabel("GMV ($)")
    ax.tick_params(axis="x", rotation=45)
    fig.tight_layout()
    fig.savefig(outdir / "monthly_gmv.png", dpi=130)
    plt.close(fig)

    c = r["cancellation_rate_by_month"]
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.plot(c["month"], c["cancel_rate_pct"], marker="o", color="#c53030")
    ax.set_title("Cancellation rate by month (%)")
    ax.tick_params(axis="x", rotation=45)
    fig.tight_layout()
    fig.savefig(outdir / "cancellation_rate.png", dpi=130)
    plt.close(fig)

    cat = r["category_performance"]
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.bar(cat["category"], cat["gmv"], color="#2f855a")
    ax.set_title("GMV by category")
    ax.set_ylabel("GMV ($)")
    ax.tick_params(axis="x", rotation=30)
    fig.tight_layout()
    fig.savefig(outdir / "category_gmv.png", dpi=130)
    plt.close(fig)

    rv = r["repeat_vs_one_time"]
    fig, axes = plt.subplots(1, 2, figsize=(8, 4))
    axes[0].bar(rv["segment"], rv["buyers"], color=["#718096", "#2b6cb0"])
    axes[0].set_title("Buyers")
    axes[1].bar(rv["segment"], rv["total_spend"], color=["#718096", "#2b6cb0"])
    axes[1].set_title("Total spend ($)")
    fig.suptitle("Repeat vs one-time buyers")
    fig.tight_layout()
    fig.savefig(outdir / "repeat_vs_one_time.png", dpi=130)
    plt.close(fig)

    d = r["cancellation_drilldown"]
    d = d[d["dimension"] == "category"]
    x = range(len(d))
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.bar([i - 0.2 for i in x], d["other_cancel_pct"], width=0.4, color="#718096", label="Rest of the year")
    ax.bar(
        [i + 0.2 for i in x], d["peak_cancel_pct"], width=0.4, color="#c53030", label=d["peak_month"].iloc[0]
    )
    ax.set_xticks(list(x), d["value"], rotation=30)
    ax.set_title("Cancellation rate by category: the spike month vs the rest (%)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(outdir / "cancellation_drilldown.png", dpi=130)
    plt.close(fig)

    h = r["cohort_retention"].pivot(index="cohort", columns="months_after", values="retention_pct")
    sizes = r["cohort_retention"].drop_duplicates("cohort").set_index("cohort")["cohort_buyers"]
    fig, ax = plt.subplots(figsize=(6, 5))
    im = ax.imshow(h.values, cmap="Blues", vmin=0, vmax=100, aspect="auto")
    ax.set_xticks(range(len(h.columns)), [f"+{c} mo" for c in h.columns])
    ax.set_yticks(range(len(h.index)), [f"{c} ({sizes[c]})" for c in h.index])
    for (i, j), v in np.ndenumerate(h.values):
        if not np.isnan(v):
            ax.text(
                j, i, f"{v:.0f}%", ha="center", va="center", color="white" if v > 55 else "black", fontsize=9
            )
    ax.set_title("Buyers ordering again, by first-order month")
    ax.set_ylabel("Cohort (buyers)")
    fig.colorbar(im, ax=ax, label="%")
    fig.tight_layout()
    fig.savefig(outdir / "cohort_retention.png", dpi=130)
    plt.close(fig)

    s = r["seller_on_time"].head(10)
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.barh(s["seller_id"].astype(str), s["on_time_pct"], color="#dd6b20")
    ax.set_title("Lowest on-time delivery rate by seller (%)")
    ax.set_ylabel("Seller ID")
    ax.invert_yaxis()
    fig.tight_layout()
    fig.savefig(outdir / "seller_on_time.png", dpi=130)
    plt.close(fig)


def month_before(month):
    """The 'YYYY-MM' before a 'YYYY-MM'."""
    year, m = (int(x) for x in month.split("-"))
    return f"{year - 1:04d}-12" if m == 1 else f"{year:04d}-{m - 1:02d}"


def spike_text(spike_cohort, prior_cohort, spike_ret, prior_ret, average):
    """Finding 4's middle sentences, which only hold when the cohorts they name exist."""
    tail = "Together with finding 3, the biggest lever is the second order."
    if spike_ret is None:
        return tail
    opening = (
        f"The {spike_cohort} cohort, which started during the cancellation spike, came back at "
        f"**{spike_ret}%**."
    )
    if spike_ret >= average:
        return (
            f"{opening} That is no lower than the {average:.0f}% average, so there is no sign here that the "
            f"spike drove new buyers away. {tail}"
        )
    if prior_ret is None:
        return (
            f"{opening} There is no {prior_cohort} cohort of comparable size to set against it, so this "
            f"data cannot show whether the spike drove new buyers away. {tail}"
        )
    if prior_ret < spike_ret:
        verdict = (
            f"but {prior_cohort}'s cohort ({prior_ret}%) was lower without any spike, so this data "
            "cannot show that the spike drove new buyers away"
        )
    else:
        verdict = f"and {prior_cohort}'s cohort, before the spike, came back at {prior_ret}%"
    return f"{opening} That is below average, {verdict}. {tail}"


def seller_text(on_time, flags, target):
    """Finding 2's heading and body, for however many sellers cleared the minimum order count."""
    if on_time.empty:
        return (
            "No seller has enough deliveries to judge",
            textwrap.fill(
                "No seller reached the minimum delivered-order count, so none can be compared against "
                f"the {target:g}% on-time target with any confidence. There is nothing to report here "
                "until the sellers have more orders behind them.",
                100,
            ),
        )
    late = flags["status"] == "below target"
    flagged = int(late.sum())
    close = int((flags["status"] == "too close to call").sum())
    if flagged == 0:
        return (
            "No seller is reliably late",
            textwrap.fill(
                f"The lowest on-time rate is {flags['on_time_pct'].iloc[0]}%, and no seller's 95% confidence "
                f"interval sits wholly under the {target:g}% target. {close} of {len(flags)} are too close "
                "to call (`seller_flags.csv`), so recheck them once they have more orders.",
                100,
            ),
        )
    # The lowest rate is not always a reliable one: a seller with few orders can sit at the bottom
    # of the ranking and still be too close to call. Lead with the lowest that is flagged.
    at = late.to_numpy().argmax()
    worst, worst_flag = on_time.iloc[at], flags.iloc[at]
    lead = textwrap.fill(
        f"Seller **{int(worst['seller_id'])}** ({worst['category']}, {worst['region']}) delivers on time "
        f"only **{worst['on_time_pct']}%** of the time across {int(worst['delivered_orders'])} orders. "
        f"Even the top of its 95% confidence interval ({worst_flag['ci_low_pct']}% to "
        f"{worst_flag['ci_high_pct']}%) is under the {target:g}% target, so this is not bad luck.",
        100,
    )
    if len(flags) == 1:
        heading = "The only seller with enough deliveries is late"
        rest = (
            f"It is the only seller with enough deliveries to judge, so there is no field to rank it "
            f"against (`seller_flags.csv`). Recommendation: review seller {int(worst['seller_id'])}'s "
            "promised delivery windows and flag its late orders before the buyer has to ask."
        )
    else:
        if flagged > 1:
            others = ", ".join(str(int(i)) for i in flags.loc[late, "seller_id"].iloc[1:6])
            more = f" and {flagged - 6} more" if flagged > 6 else ""
            return (
                f"{flagged} sellers are reliably late",
                lead
                + "\n\n"
                + textwrap.fill(
                    f"{flagged} of {len(flags)} sellers are reliably below target: the others are "
                    f"{others}{more} (`seller_flags.csv`). {close} more are **too close to call**, because "
                    f"their intervals still include {target:g}%. Recommendation: with this many, look for "
                    "something the late sellers share, such as a region or a promised delivery window, "
                    "before reviewing them one at a time.",
                    100,
                ),
            )
        runners = flags[~late].head(3)["on_time_pct"]
        heading = "One seller is reliably late, and the next few are not"
        rest = (
            f"The next lowest sellers ({runners.min()}% to {runners.max()}% on time) look worrying in a "
            f"ranked list, but they are not clearly below target: {close} sellers are **too close to "
            f"call**, because their intervals still include {target:g}%. Their low rank may just be "
            f"chance, and chasing them would mean chasing noise. Only {flagged} of {len(flags)} sellers "
            f"is reliably below target (`seller_flags.csv`). Recommendation: review seller "
            f"{int(worst['seller_id'])}'s promised delivery windows, flag its late orders before the "
            'buyer has to ask, and recheck the "too close to call" sellers once they have more orders.'
        )
    return heading, lead + "\n\n" + textwrap.fill(rest, 100)


def month_one_rate(month_one):
    """Share of new buyers who ordered again the next month, across every cohort given."""
    buyers = int(month_one["cohort_buyers"].sum())
    return 100 * int(month_one["active_buyers"].sum()) / buyers if buyers else float("nan")


def retention_text(month_one):
    """Finding 4's heading and opening line, for however many cohorts are big enough to use.

    The rate was a plain sum/sum. With no cohort above the minimum that is 0/0, which numpy
    answers with nan and a RuntimeWarning, and the report then printed "**nan%** of new buyers".
    """
    buyers = int(month_one["cohort_buyers"].sum())
    if buyers == 0:
        return (
            "No cohort is big enough to measure repeat ordering",
            textwrap.fill(
                f"No month produced {MIN_COHORT} or more new buyers, which is the minimum this report "
                "uses before quoting a retention rate. Smaller cohorts swing too much to compare.",
                100,
            ),
        )
    rate = month_one_rate(month_one)
    return (
        "Most new buyers do not come back the next month",
        textwrap.fill(
            f"Across cohorts of at least {MIN_COHORT} buyers, **{rate:.0f}%** of new buyers placed "
            f"another order the month after their first one (cohort range "
            f"{month_one['retention_pct'].min()}% to {month_one['retention_pct'].max()}%, see "
            "`cohort_retention.csv`).",
            100,
        ),
    )


def spread_text(drilldown, peak_month):
    """Finding 1's "was it one group or all of them" paragraph.

    A group with no orders at all in the peak month gets a NULL rate from the query, which is
    honest: there is nothing to measure. The sentence was not. It said the rate rose in EVERY
    region and category, then quoted a min and max from pandas, which skips NaN, so a group
    with no data silently became a group that agreed with the conclusion.
    """
    measured = drilldown[drilldown["peak_orders"] > 0]
    flat = measured[measured["peak_cancel_pct"] <= measured["other_cancel_pct"]]
    missing = len(drilldown) - len(measured)
    if measured.empty:
        return textwrap.fill(
            f"No group had any orders in {peak_month}, so the spike cannot be broken down "
            "(see `cancellation_drilldown.csv`).",
            100,
        )
    if len(flat):
        top = measured.loc[measured["peak_cancel_pct"].idxmax()]
        names = ", ".join(f"{g.value} ({g.dimension})" for g in flat.head(5).itertuples())
        more = f" and {len(flat) - 5} more" if len(flat) > 5 else ""
        return textwrap.fill(
            f"**It did not happen everywhere.** In {peak_month} the rate was highest in {top['value']} "
            f"({top['dimension']}), at **{top['peak_cancel_pct']}%**, and did not rise at all in {names}{more} "
            "(see `cancellation_drilldown.csv`). Start with the groups that rose and look for what they "
            "share.",
            100,
        )
    body = (
        f"**It was not one region or one category.** In {peak_month} the rate rose across buyer "
        f"regions, seller regions and categories alike, to between "
        f"**{measured['peak_cancel_pct'].min()}%** and **{measured['peak_cancel_pct'].max()}%**, while "
        f"each of them stayed between {measured['other_cancel_pct'].min()}% and "
        f"{measured['other_cancel_pct'].max()}% the rest of the year (see "
        "`cancellation_drilldown.csv`). The smallest groups swing the most, because a few orders "
        "move their rate a lot."
    )
    if missing:
        body += (
            f" {missing} of the {len(drilldown)} groups had no orders at all in {peak_month} and are "
            "left out of that range rather than counted as agreeing with it."
        )
    return (
        textwrap.fill(body, 100)
        + """
When everything moves together, the cause is usually marketplace-wide: a checkout or payment
problem, a policy or pricing change, or a stock-out across many sellers. That is where I would look next."""
    )


def is_spike(peak_rate, typical_rate):
    """Whether the worst month stands out. Some month is always the worst one, including in a year
    with no cancellations, so being the maximum is not enough. typical is nan with one month."""
    return peak_rate > 0 and peak_rate >= SPIKE_RATIO * typical_rate


def cancellation_text(drilldown, peak, typical):
    """Finding 1's heading and body."""
    if not is_spike(peak["cancel_rate_pct"], typical):
        if pd.isna(typical):
            why = "There is only one month of orders, so there is nothing to compare it with."
        else:
            why = f"That is not {SPIKE_RATIO:g} times a typical month ({typical}%), so it is not treated as a spike."
        return (
            "No month stands out for cancellations",
            textwrap.fill(
                f"The highest monthly cancellation rate was **{peak['cancel_rate_pct']}%**, in "
                f"{peak['month']}. {why}",
                100,
            ),
        )
    return (
        f"Cancellations spiked in {peak['month']}",
        f"""The cancellation rate hit **{peak["cancel_rate_pct"]}%** in {peak["month"]}, against a typical
month of about **{typical}%**.

{spread_text(drilldown, peak["month"])}""",
    )


def repeat_text(repeat_vs_one_time):
    """Finding 3's heading and body. A segment with no buyers has no row in the query at all."""
    rv = repeat_vs_one_time.set_index("segment")
    if len(rv) < 2:
        kind = rv.index[0]
        return (
            f"Every buyer is a {kind} buyer",
            f"All {int(rv['buyers'].iloc[0])} buyers are {kind} buyers, so there is nothing to compare them with.",
        )
    rep, one = rv.loc["repeat"], rv.loc["one-time"]
    share = 100 * rep["total_spend"] / (rep["total_spend"] + one["total_spend"])
    heading = "Repeat buyers carry the revenue" if share > 50 else "One-time buyers carry the revenue"
    return (
        heading,
        f"""Repeat buyers are {int(rep["buyers"])} of {int(rep["buyers"] + one["buyers"])} buyers but account for
**{share:.0f}%** of spend (average ${rep["avg_spend"]:,.0f} against ${one["avg_spend"]:,.0f} for one-time buyers).
Recommendation: put effort into getting a second order from new buyers.""",
    )


def findings(r):
    m, c, s = r["monthly_kpis"], r["cancellation_rate_by_month"], r["seller_on_time"]
    d = r["cancellation_drilldown"]
    f = r["seller_flags"]
    target = ON_TIME_TARGET
    # s and f are empty whenever no seller clears the 30-delivery bar in seller_on_time, which
    # a short date range or a small dataset does easily. Every .iloc below used to assume at
    # least two rows, so findings() died on an IndexError instead of saying there was nothing
    # to report.
    seller_heading, seller_paragraphs = seller_text(s, f, target)
    repeat_heading, repeat_body = repeat_text(r["repeat_vs_one_time"])
    peak = c.loc[c["cancel_rate_pct"].idxmax()]
    typical = c.loc[c["month"] != peak["month"], "cancel_rate_pct"].median()
    cr = r["cohort_retention"]
    m1 = cr[(cr.months_after == 1) & (cr.cohort_buyers >= MIN_COHORT)]
    # The comparison is "the cohort that started during the spike, against the one before it".
    # Those were written in as "2025-08" and "2025-07", which is only the same thing for the
    # data that happened to be committed. The spike month is already known here, so read it.
    spike_heading, spike_body = cancellation_text(d, peak, typical)
    retention_heading, retention_lead = retention_text(m1)
    by_cohort = m1.set_index("cohort")["retention_pct"]
    spike_cohort, prior_cohort = peak["month"], month_before(peak["month"])
    # No spike, no spike cohort to describe.
    spike_ret = by_cohort.get(spike_cohort) if is_spike(peak["cancel_rate_pct"], typical) else None
    spike_paragraph = textwrap.fill(
        spike_text(spike_cohort, prior_cohort, spike_ret, by_cohort.get(prior_cohort), month_one_rate(m1)),
        100,
    )
    best_month = m.loc[m["gmv"].idxmax()]
    cat = r["category_performance"].iloc[0]
    return f"""# Findings

These findings come from **synthetic** data with a few patterns built in on purpose.
They show the method, not real business results.

## 1. {spike_heading}
{spike_body}

## 2. {seller_heading}
{seller_paragraphs}

## 3. {repeat_heading}
{repeat_body}

## 4. {retention_heading}
{retention_lead}
{spike_paragraph}

## 5. Revenue overview
Best month for GMV was **{best_month["month"]}** (${best_month["gmv"]:,.0f}). The top category by GMV
was **{cat["category"]}** (${cat["gmv"]:,.0f}).

## Assumptions
- GMV and AOV exclude cancelled orders.
- On-time means delivered within the promised number of days.
- A repeat buyer has two or more non-cancelled orders.
"""


def load_csvs(data_dir=ROOT / "data"):
    return [pd.read_csv(Path(data_dir) / f"{t}.csv") for t in ("sellers", "buyers", "orders")]


def main(out=ROOT / "reports"):
    problems = check(*load_csvs())
    if problems:
        raise SystemExit("Data checks failed, so no reports were written:\n- " + "\n- ".join(problems))
    print("Data checks passed.")
    con = build_db()
    r = run_all(con)
    con.close()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for k, v in r.items():
        v.to_csv(out / f"{k}.csv", index=False)
    charts(r, out / "charts")
    (out / "FINDINGS.md").write_text(findings(r))
    print("wrote reports/")


if __name__ == "__main__":
    main()
