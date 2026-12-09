"""
Portfolio Monitor — what STATE the book we hold is in right now ([08-PMON]).

Design: `08_website_and_tooling/portfolio_monitor_IA.md` (CANONICAL). Two pages, both on the live
IBKR paper account:

  * `/{env}/holdings`  — one row per name: held vs the frozen target, $ and % of NAV, P&L,
                         benchmark weight (core), borrow (shorts), last fill.
  * `/{env}/exposures` — per mandate: Benchmark · Target · Today · Change · Band for every sector and
                         style, the sleeve's legs, and the risk rows.

WHERE IT SITS. Portfolios answers "how has it PERFORMED"; this answers "what STATE is it in". The
paper router (`/api/v1/paper`) owns the performance series and the paper page; this router reuses
its reads (`_period_starts`, `exposures`) rather than writing a second copy of them.

FOUR RULES, each decided with the owner (2026-10-12):

1. **READ, NEVER RECOMPUTE.** Joins, filters, sums of stored rows and division by the stored NAV.
   Nothing here re-derives a quantity a job owns: the core/sleeve split is
   `trading.position_attribution`, exposures are `trading.book_exposure_factors`, the target and
   benchmark exposures are `trading.book_exposure_refs` (written by the same nightly job, on the same
   B and b), risk is `trading.book_risk`. The API has no pandas on purpose.
2. **TARGET MEANS THE LIVE BOOK.** The frozen target of the rebalance governing the date — the book
   built from the account's actual holdings and traded (`trading.target_positions`, Track B). Never
   the research (Track A, `*_full`) book: its names differ (~6 of the core's 54 at 2026-09-30). The
   governing rebalance is READ from `position_attribution.rebalance_id` — what the ledger recorded
   that day — not re-derived from today's rebalance statuses, which would claim the two days between
   a rebalance's signal and its trade (10-01/10-02 for rebalance 34).
3. **NO FLAGS.** Values, targets, benchmarks and bands are returned side by side. This payload
   carries no breach booleans, no headroom and no thresholds — the page has nothing to colour.
4. **EVERY SOURCE CARRIES ITS OWN AS-OF**, and the book's date is compared against the latest book
   that should exist by now (`expected_date`): the book for day D is built at 02:00 UTC on D+1.

⚠️ TWO BENCHMARK BASES, AND EACH PAGE MUST SAY WHICH IT SHOWS ([10-BDRF], 2026-12-08).
- `exposures`: the stored rows (`trading.book_exposures`, `book_exposure_refs`) measure the held book
  against the month-end index MOVED WITH PRICES to the book date; `benchmark_px_date` is the close it
  was moved to (`bench_px_date` on the stored row). The frozen TARGET is measured against the
  month-end index it was built against.
- `holdings` and `today`: per-name index weights are still read from `optimizer.benchmark_weights`
  at the MONTH-END, not moved with prices since.
`benchmark_asof` (the month-end) travels with every payload so the page can say so.
"""

import csv
import datetime as dt
import io
import re

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import text

from api.db import get_db
from api.routers import paper as _paper
from api.trading_calendar import is_early_close, is_trading_day, session_close

router = APIRouter(prefix="/api/v1/portfolio-monitor", tags=["portfolio-monitor"])

_f = _paper._f
_env = _paper._env

# The daily book for trading day D is built at 02:00 UTC on D+1 (skypilot-book-daily.timer, with a
# retry at 02:45). A book is "expected" once D+1 02:45 UTC has passed.
_BOOK_READY_AFTER = dt.timedelta(hours=2, minutes=45)


def _expected_book_date(now: dt.datetime | None = None) -> dt.date:
    """The newest weekday whose book should have been built by `now` (UTC).

    A US market holiday reads as a missing book; the page names the expected date rather than
    calling it a fault, so a reader can tell the two apart.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    d = (now - _BOOK_READY_AFTER).date() - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def _book_date(conn, date: str | None, strategy: str | None):
    d = conn.execute(text("""
        SELECT max(date) FROM trading.book_daily
        WHERE (CAST(:strat AS text) IS NULL OR strategy = :strat)
          AND (CAST(:d AS date) IS NULL OR date = CAST(:d AS date))"""),
        {"strat": strategy, "d": date}).scalar()
    if d is None:
        return None, None
    strat = conn.execute(text(
        "SELECT strategy FROM trading.book_daily WHERE date = :d "
        "AND (CAST(:strat AS text) IS NULL OR strategy = :strat) ORDER BY strategy LIMIT 1"),
        {"d": d, "strat": strategy}).scalar()
    return d, strat


def _governing(conn, strat: str, d: dt.date) -> dict | None:
    """The rebalance the ledger recorded as governing the book on `d` (rule 2 above)."""
    ids = [r[0] for r in conn.execute(text("""
        SELECT DISTINCT rebalance_id FROM trading.position_attribution
        WHERE strategy = :s AND date = :d AND rebalance_id IS NOT NULL"""),
        {"s": strat, "d": d}).fetchall()]
    if len(ids) != 1:
        return None
    r = conn.execute(text("""
        SELECT rebalance_id, signal_date, status, submitted_at
        FROM trading.rebalances WHERE rebalance_id = :r"""), {"r": ids[0]}).mappings().first()
    if r is None:
        return None
    return {"rebalance_id": int(r["rebalance_id"]),
            "signal_date": r["signal_date"].isoformat() if r["signal_date"] else None,
            "status": r["status"],
            "trade_date": r["submitted_at"].date().isoformat() if r["submitted_at"] else None}


def _notices(d: dt.date, expected: dt.date) -> list[str]:
    out = []
    if d < expected:
        out.append(f"Book as of {d:%a %Y-%m-%d} — the latest expected is {expected:%a %Y-%m-%d}. "
                   f"The book for a trading day is built at 02:00 UTC the next day; a US market "
                   f"holiday also reads this way.")
    return out


# =============================================================================== holdings ====

def _holdings(env: str, date: str | None, strategy: str | None) -> dict:
    _env(env)
    with get_db() as conn:
        d, strat = _book_date(conn, date, strategy)
        if d is None:
            return {"env": env, "date": None, "rows": [],
                    "note": "no daily book has been built yet"}

        book = conn.execute(text("""
            SELECT account_id, nav, cash, gross_long, gross_short, net_exposure, n_long, n_short,
                   pnl_d, built_at
            FROM trading.book_daily WHERE strategy = :s AND date = :d"""),
            {"s": strat, "d": d}).mappings().first()
        nav = _f(book["nav"]) if book else None

        gov = _governing(conn, strat, d)
        rb = gov["rebalance_id"] if gov else None

        # Held ∪ target, joined on conid — the broker's permanent id, and the key the ledger and the
        # freeze both use. A name in the target we do not hold (an unfilled order) appears with no
        # position; a name we hold that is not in the target appears with target 0.
        #
        # ⚠️ mandate = 'composite': the tradable row. Each name has ~3 target rows (composite, core,
        # sleeve) and an unfiltered join counts the book about three times.
        rows = conn.execute(text("""
            WITH h AS (
                SELECT conid, isin, ticker, side, qty, price, price_source, mkt_value, pnl_d
                FROM trading.book_daily_positions
                WHERE strategy = :s AND date = :d AND COALESCE(qty, 0) <> 0),
            t AS (
                SELECT conid, isin, ticker, target_wt
                FROM trading.target_positions_keyed
                WHERE rebalance_id = :rb AND mandate = 'composite')
            SELECT COALESCE(h.conid, t.conid)   AS conid,
                   COALESCE(h.isin, t.isin)     AS isin,
                   COALESCE(h.ticker, t.ticker) AS ticker,
                   h.side, h.qty, h.price, h.price_source, h.mkt_value, h.pnl_d,
                   t.target_wt, (h.conid IS NOT NULL) AS held,
                   s.name, s.sector
            FROM h FULL JOIN t ON t.conid = h.conid
            LEFT JOIN secmaster.securities s ON s.isin = COALESCE(h.isin, t.isin)"""),
            {"s": strat, "d": d, "rb": rb}).mappings().all()

        attr = conn.execute(text("""
            SELECT conid, mandate, attr_qty, attr_mkt_value, method
            FROM trading.position_attribution
            WHERE strategy = :s AND date = :d"""), {"s": strat, "d": d}).mappings().all()

        tmand = conn.execute(text("""
            SELECT conid, mandate, target_wt FROM trading.target_positions
            WHERE rebalance_id = :rb AND mandate IN ('core', 'sleeve')"""),
            {"rb": rb}).mappings().all()

        # Since the last rebalance: the SAME window the paper page uses — from the close of the
        # trade day, so the trade's own cost sits inside the trade day, not in this window.
        periods = _paper._period_starts(conn, strat, d, None)
        since = dt.date.fromisoformat(periods["since_reb"])
        pnl_since = {r[0]: _f(r[1]) for r in conn.execute(text("""
            SELECT conid, sum(pnl_d) FROM trading.book_daily_positions
            WHERE strategy = :s AND date > :start AND date <= :d
            GROUP BY conid"""), {"s": strat, "start": since, "d": d}).fetchall()}

        isins = sorted({r["isin"] for r in rows if r["isin"]})
        conids = sorted({int(r["conid"]) for r in rows if r["conid"] is not None})

        bench_asof = conn.execute(text("""
            SELECT max(date) FROM optimizer.benchmark_weights
            WHERE universe = 'sp500' AND date <= :d"""), {"d": d}).scalar()
        bench = {}
        if bench_asof and isins:
            bench = {r[0]: float(r[1]) for r in conn.execute(text("""
                SELECT isin, weight FROM optimizer.benchmark_weights
                WHERE date = :bd AND universe = 'sp500' AND isin = ANY(:isins)"""),
                {"bd": bench_asof, "isins": isins}).fetchall()}

        # Borrow, point-in-time: a file dated D is usable from available_date = D + 1. Latest
        # usable row per name, never a join on `date`, never a range join that multiplies rows.
        borrow = {r["isin"]: r for r in conn.execute(text("""
            SELECT DISTINCT ON (isin) isin, date, fee_rate, available
            FROM clean.borrow_rates
            WHERE isin = ANY(:isins) AND available_date <= :d
            ORDER BY isin, date DESC"""), {"isins": isins, "d": d}).mappings().all()} if isins else {}

        acct = book["account_id"] if book else None
        last_fill = {}
        if conids and acct:
            last_fill = {r[0]: r[1] for r in conn.execute(text("""
                SELECT conid, max(exec_ts) FROM ibkr.executions
                WHERE account_id = :a AND conid = ANY(:c) AND CAST(exec_ts AS date) <= :d
                GROUP BY conid"""), {"a": acct, "c": conids, "d": d}).fetchall()}

    by_attr: dict[int, list] = {}
    for a in attr:
        by_attr.setdefault(int(a["conid"]), []).append(a)
    by_tm: dict[int, list] = {}
    for t in tmand:
        if t["conid"] is not None:
            by_tm.setdefault(int(t["conid"]), []).append(t)

    out = []
    for r in rows:
        conid = int(r["conid"]) if r["conid"] is not None else None
        held = bool(r["held"])
        mv = _f(r["mkt_value"]) or 0.0
        tw = _f(r["target_wt"]) or 0.0
        a_rows = by_attr.get(conid, []) if conid is not None else []

        # Mandate. Held: what the ledger attributed (one row → that mandate; two → split; none →
        # unattributed, reported as such and never re-allocated here). Not held: what the target
        # assigned it to.
        if held:
            mand = ("unattributed" if not a_rows else
                    a_rows[0]["mandate"] if len(a_rows) == 1 else "split")
            split = [{"mandate": a["mandate"], "qty": _f(a["attr_qty"]),
                      "mkt_value": _f(a["attr_mkt_value"]), "method": a["method"]}
                     for a in a_rows]
            core_mv = sum(_f(a["attr_mkt_value"]) or 0.0 for a in a_rows if a["mandate"] == "core")
            in_core = any(a["mandate"] == "core" for a in a_rows)
        else:
            t_rows = by_tm.get(conid, []) if conid is not None else []
            mand = (t_rows[0]["mandate"] if len(t_rows) == 1 else
                    "split" if t_rows else "unattributed")
            split = []
            core_mv = 0.0
            in_core = any(t["mandate"] == "core" for t in t_rows)

        side = r["side"] if held else ("long" if tw > 0 else "short")
        weight = (mv / nav) if nav else None
        bw = bench.get(r["isin"]) if (in_core and r["isin"]) else None
        if in_core and bw is None and bench_asof:
            bw = 0.0            # held in the core but not in the index: a full active bet
        br = borrow.get(r["isin"]) if side == "short" else None
        lf = last_fill.get(conid) if conid is not None else None

        out.append({
            "conid": conid, "isin": r["isin"], "ticker": r["ticker"], "name": r["name"],
            "sector": r["sector"], "side": side, "held": held,
            "mandate": mand, "mandate_split": split if len(split) > 1 else [],
            "qty": _f(r["qty"]) if held else 0.0,
            "price": _f(r["price"]), "price_source": r["price_source"],
            "mkt_value": mv,
            "weight": weight,
            "target_weight": tw,
            "drift_pp": (weight - tw) if weight is not None else None,
            "drift_usd": (mv - tw * nav) if nav else None,
            "pnl_d": _f(r["pnl_d"]) if held else None,
            "pnl_since_rebalance": pnl_since.get(conid) if conid is not None else None,
            # Core only: the S&P 500's month-end cap weight and the core's active weight against it.
            # A split name uses its core share. The sleeve is measured against cash — no column.
            "bench_weight": bw if in_core else None,
            "active_weight": ((core_mv / nav) - bw) if (in_core and nav and bw is not None) else None,
            # Shorts only. fee_rate is percent per year, as IBKR publishes it.
            "borrow_fee_pct": _f(br["fee_rate"]) if br else None,
            "borrow_available": int(br["available"]) if (br and br["available"] is not None) else None,
            "borrow_date": br["date"].isoformat() if br else None,
            "last_fill": lf.date().isoformat() if lf else None,
        })

    expected = _expected_book_date()
    return {
        "env": env,
        "strategy": strat,
        "account_id": acct,
        "date": d.isoformat(),
        "expected_date": expected.isoformat(),
        "built_at": book["built_at"].isoformat() if (book and book["built_at"]) else None,
        "nav": nav,
        "book": None if not book else {
            "cash": _f(book["cash"]), "gross_long": _f(book["gross_long"]),
            "gross_short": _f(book["gross_short"]), "net": _f(book["net_exposure"]),
            "n_long": book["n_long"], "n_short": book["n_short"], "pnl_d": _f(book["pnl_d"]),
        },
        "target": gov,
        "target_note": None if gov else
                       "no single governing rebalance recorded for this date — the target columns "
                       "are empty rather than guessed",
        "since_rebalance_start": since.isoformat(),
        "benchmark_asof": bench_asof.isoformat() if bench_asof else None,
        "notices": _notices(d, expected),
        "rows": out,
        "notes": {
            "basis": "Weights are % of NAV — the account's own book. The sleeve enters at half "
                     "weight, so a sleeve name's weight here is half its weight in the sleeve.",
            "target": "The frozen target of the governing rebalance (the live book we traded), "
                      "never the research book.",
            "drift_usd": "Market value minus target weight × today's NAV. Not an order — the next "
                         "rebalance's trades come from the optimizer, the dust filter and the "
                         "borrow check.",
            "benchmark": "S&P 500 month-end cap weight, core names only; not moved with prices "
                         "since the month-end. The Exposures page measures against the index "
                         "moved with prices to the book date, so the two pages can differ "
                         "slightly.",
            "pnl_since_rebalance": "Sum of daily P&L from the close of the last rebalance's trade "
                                   "day; names exited since are not in this table.",
        },
    }


@router.get("/{env}/holdings")
def holdings(env: str, date: str | None = None, strategy: str | None = None):
    """Today's held book, one row per name, beside the frozen target (IA doc §3)."""
    return _holdings(env, date, strategy)


_CSV_COLS = ["ticker", "name", "sector", "side", "mandate", "held", "qty", "price",
             "price_source", "mkt_value", "weight", "target_weight", "drift_pp", "drift_usd",
             "pnl_d", "pnl_since_rebalance", "bench_weight", "active_weight", "borrow_fee_pct",
             "borrow_available", "borrow_date", "last_fill", "conid", "isin"]


@router.get("/{env}/holdings.csv")
def holdings_csv(env: str, date: str | None = None, strategy: str | None = None,
                 side: str | None = Query(None, pattern="^(long|short)$"),
                 mandate: str | None = None, sector: str | None = None):
    """The Holdings table as CSV, filtered the way the page filters it."""
    data = _holdings(env, date, strategy)
    rows = data["rows"]
    if not rows:
        raise HTTPException(status_code=404, detail="no daily book to export")
    if side:
        rows = [r for r in rows if r["side"] == side]
    if mandate:
        rows = [r for r in rows if r["mandate"] == mandate]
    if sector:
        rows = [r for r in rows if (r["sector"] or "") == sector]
    rows = sorted(rows, key=lambda r: -abs(r["drift_pp"] or 0.0))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=_CSV_COLS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k) for k in _CSV_COLS})
    name = f"holdings_{data['account_id'] or env}_{data['date']}.csv"
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ============================================================================== exposures ====

@router.get("/{env}/exposures")
def exposures(env: str, date: str | None = None, strategy: str | None = None):
    """Benchmark · Target · Today · Change · Band per factor, per mandate (IA doc §4).

    The held side and the risk rows are the paper router's `exposures` payload, reused as-is; this
    adds the two references from `trading.book_exposure_refs` (same B, same b, same code path as the
    held rows) and reshapes the result with every flag removed.
    """
    _env(env)
    base = _paper.exposures(env, strategy, date)
    if not base.get("date"):
        return {"env": env, "date": None, "mandates": [], "note": base.get("note")}
    d = dt.date.fromisoformat(base["date"])
    strat = base["strategy"]

    with get_db() as conn:
        rhdr = conn.execute(text("""
            SELECT mandate, leg, rebalance_id, signal_date, benchmark, b_asof, target_gross,
                   target_n_names, target_n_covered, target_coverage_weight
            FROM trading.book_exposure_refs WHERE strategy = :s AND date = :d"""),
            {"s": strat, "d": d}).mappings().all()
        rfac = conn.execute(text("""
            SELECT mandate, leg, factor, target_exposure, bench_exposure
            FROM trading.book_exposure_ref_factors WHERE strategy = :s AND date = :d"""),
            {"s": strat, "d": d}).mappings().all()
        bench_asof = conn.execute(text("""
            SELECT max(date) FROM optimizer.benchmark_weights
            WHERE universe = 'sp500' AND date <= :d"""), {"d": d}).scalar()
        # The close the stored rows' benchmark was moved to ([10-BDRF]). The EARLIEST across the
        # rows that have a benchmark, so a row left behind by late prices is what the page states.
        bench_px = conn.execute(text("""
            SELECT min(bench_px_date) FROM trading.book_exposures
            WHERE strategy = :s AND date = :d"""), {"s": strat, "d": d}).scalar()
        account = conn.execute(text(
            "SELECT account_id FROM trading.book_daily WHERE strategy = :s AND date = :d"),
            {"s": strat, "d": d}).scalar()
        gov = _governing(conn, strat, d)

    ref = {(r["mandate"], r["leg"], r["factor"]): r for r in rfac}
    rh = {(h["mandate"], h["leg"]): h for h in rhdr}

    def row(m: str, leg: str, f: dict, band=None, band_kind=None) -> dict:
        rr = ref.get((m, leg, f["factor"]))
        today = f.get("exposure")
        target = _f(rr["target_exposure"]) if rr else None
        return {"factor": f["factor"], "kind": f["kind"], "unit": f["unit"],
                "benchmark": _f(rr["bench_exposure"]) if rr else None,
                "target": target, "today": today,
                "change": (today - target) if (today is not None and target is not None) else None,
                "band": band, "band_kind": band_kind}

    mandates = []
    for m in base["mandates"]:
        name = m["mandate"]
        rows = [row(name, "net", f, f.get("band"), f.get("band_kind")) for f in m["factors"]]
        th = rh.get((name, "net"))
        legs = []
        for lg in m["legs"]:
            if lg["leg"] == "benchmark":
                continue        # carried as the `benchmark` column of the long/short rows
            lh = rh.get((name, lg["leg"]))
            legs.append({
                "leg": lg["leg"], "benchmark": lg["benchmark"],
                "leg_gross": lg["leg_gross"], "n_names": lg["n_names"],
                "target_leg_gross": _f(lh["target_gross"]) if lh else None,
                "target_n_names": lh["target_n_names"] if lh else None,
                "factors": [row(name, lg["leg"], f) for f in lg["factors"]],
            })
        mandates.append({
            "mandate": name, "benchmark": m["benchmark"], "basis": m["basis"],
            "gross": m["gross"], "n_names": m["n_names"], "n_covered": m["n_covered"],
            "coverage_weight": m["coverage_weight"], "n_no_isin": m["n_no_isin"],
            "band": m["band"], "band_kind": m["band_kind"],
            "target": None if th is None else {
                "rebalance_id": th["rebalance_id"],
                "signal_date": th["signal_date"].isoformat() if th["signal_date"] else None,
                "gross": _f(th["target_gross"]), "n_names": th["target_n_names"],
                "coverage_weight": _f(th["target_coverage_weight"]),
            },
            "target_note": None if th else
                           "the frozen target has not been measured for this date — "
                           "jobs.book_exposures writes it after the held book",
            "risk": m["risk"], "risk_note": m["risk_note"],
            "sectors": [r for r in rows if r["kind"] == "sector"],
            "styles": [r for r in rows if r["kind"] != "sector"],
            "legs": legs,
        })

    expected = _expected_book_date()
    return {
        "env": env,
        "strategy": strat,
        "account_id": account,
        "date": base["date"],
        "expected_date": expected.isoformat(),
        "b_asof": base.get("b_asof"),
        "b_age_days": base.get("b_age_days"),
        "benchmark_asof": bench_asof.isoformat() if bench_asof else None,
        "benchmark_px_date": bench_px.isoformat() if bench_px else None,
        "target": gov,
        "fund": base.get("fund"),
        "fund_note": base.get("fund_note"),
        "mandates": mandates,
        # Freshness and coverage notices — the data's own health, never a judgement on the book.
        "notices": _notices(d, expected) + list(base.get("degradations") or []),
        "notes": {**(base.get("notes") or {}),
                  "target": "The frozen target of the governing rebalance — the live book we "
                            "traded — measured on the same risk-model data as today's book, "
                            "against the month-end index it was built against. Today is measured "
                            "against the index as it stands on the book date, so Change is what "
                            "the bet did since the trade: the book's own move less the index's.",
                  "benchmark": "The benchmark's own exposure: the S&P 500 for the core, the "
                               "Russell 2500 band for the sleeve's legs, none for the sleeve's "
                               "net (it is measured against cash). Month-end weights moved with "
                               "prices to the book date; a change of index membership or share "
                               "count inside the month is not seen until the next month-end."},
    }


# ================================================================================== today ====
#
# [08-TODAY] — the book TODAY. Design: `08_website_and_tooling/today_page.md` (CANONICAL).
#
# The droplet job `jobs/intraday_poll.py` reads the account every 15 minutes during US hours into
# `trading.intraday_polls` / `intraday_positions`, and computes every number there (rule 1 above
# holds: this section sums and divides stored rows, it never re-derives a P&L). The API never calls
# the broker.
#
# ONE NUMBER PER DAY. `phase` decides which source is the headline:
#   open                — market open: the latest poll (broker marks, delayed)
#   closed_preliminary  — after the closing poll, before the official book exists: the last poll
#   closed_official     — `trading.book_daily` for today exists (02:00 UTC next morning): the same
#                         number as the Paper Account page and the daily report; the polls become
#                         the intraday PATH under it, never a second headline
#   preopen             — no poll yet today (before the open, a weekend, a holiday): the last
#                         official day
# The 22:15 UTC snapshot is never a headline (today_page.md D4).

# The page calls the day closed one poll after the close (the poll after a 4 p.m. close is the
# 16:15 fire). On a 1 p.m. early close that is 13:15 — until 2026-11-28 the page waited for 16:15
# on a half day too, and said "market open" for three hours after prices stopped.
_AFTER_CLOSE = dt.timedelta(minutes=15)


def _session_last(d: dt.date) -> dt.time:
    return (dt.datetime.combine(d, session_close(d)) + _AFTER_CLOSE).time()


_TOP = 5


def _iso(v):
    return v.isoformat() if v is not None else None


def _ny_now(conn) -> dt.datetime:
    """New York wall-clock time, from Postgres. Asked of the database rather than `zoneinfo`
    because the API also runs on Windows for local checks, where Python ships no tz database; the
    database's answer is the same everywhere and carries DST correctly."""
    return conn.execute(text("SELECT (now() AT TIME ZONE 'America/New_York')")).scalar()


def _ratio(a, b):
    a, b = _f(a), _f(b)
    return (a / b - 1.0) if a and b else None


def _poll_base(conn, prev_date, d: dt.date) -> dict:
    """Does the poll's starting point sit on the PREVIOUS market session?

    A poll prices the book against OUR closes at `prev_date` = the last official book. When a
    session in between has no book (2026-11-23: the 22:15 snapshot ran during a 16-minute gateway
    drop AND the vendor had not published that day's closes), the poll's P&L runs from the older
    date, while SPY's own prior close is yesterday's: a two-day P&L set against a one-day index
    move, and every "excess" on the page is wrong by the skipped session's market move. So the
    index is chained across the skipped session(s) on the S&P 500 total-return level — the same
    series the official day uses — and the page is told the base is stale. When a trading day in
    the gap has no index level yet (the vendor is late), the chain is None and excess is not
    computed rather than guessed. Scheduled NYSE holidays are NOT gaps: until 2026-11-27 a
    weekday holiday counted as one, so the Friday after Thanksgiving showed no S&P comparison."""
    if prev_date is None:
        return {"stale": False, "chain": 1.0, "prev_date": None, "skipped": []}
    lv = {r["date"]: _f(r["tr_level"]) for r in conn.execute(text("""
        SELECT date, tr_level FROM clean.beta_sp500_daily WHERE date >= :p AND date < :d"""),
        {"p": prev_date, "d": d}).mappings()}
    skipped = sorted(x for x in lv if x > prev_date)
    last_lv = max(lv) if lv else prev_date
    unknown = [prev_date + dt.timedelta(days=i) for i in range(1, (d - prev_date).days)]
    unknown = [x for x in unknown if is_trading_day(x) and x > last_lv]
    if not skipped and not unknown:
        return {"stale": False, "chain": 1.0, "prev_date": prev_date.isoformat(), "skipped": []}
    a, b = lv.get(prev_date), (lv.get(skipped[-1]) if skipped else None)
    chain = (b / a) if (a and b and not unknown) else None
    return {"stale": True, "chain": chain, "prev_date": prev_date.isoformat(),
            "skipped": [x.isoformat() for x in skipped + unknown]}


def _chained(move, base: dict):
    """SPY's move since its own prior close, carried back to the poll's starting point."""
    if not base["stale"]:
        return move
    return None if move is None or base["chain"] is None else base["chain"] * (1.0 + move) - 1.0


def _today_mandates_official(conn, strat: str, d: dt.date, pnl_total) -> dict:
    """The official day's split, from `trading.mandate_pnl_daily` (the ledger's own application of
    position_attribution). The sleeve leg is the sign of the sleeve's claim that day."""
    rows = conn.execute(text("""
        SELECT m.mandate,
               CASE WHEN m.mandate <> 'sleeve' THEN NULL
                    WHEN pa.attr_qty < 0 THEN 'short' ELSE 'long' END AS leg,
               SUM(m.pnl) AS pnl
        FROM trading.mandate_pnl_daily m
        LEFT JOIN trading.position_attribution pa
               ON pa.strategy = m.strategy AND pa.date = m.attr_date AND pa.conid = m.conid
              AND pa.mandate = 'sleeve' AND m.mandate = 'sleeve'
        WHERE m.strategy = :s AND m.date = :d
        GROUP BY 1, 2"""), {"s": strat, "d": d}).mappings().all()
    if not rows:
        return {"available": False, "note": "the mandate split for this date has not been built"}
    out = {"core": 0.0, "sleeve_long": 0.0, "sleeve_short": 0.0, "unattributed": 0.0}
    for r in rows:
        key = r["mandate"] if r["mandate"] != "sleeve" else f"sleeve_{r['leg']}"
        out[key] = out.get(key, 0.0) + (_f(r["pnl"]) or 0.0)
    out["other"] = (pnl_total - sum(out.values())) if pnl_total is not None else None
    out["n_uncaptured"] = None
    out["available"] = True
    return out


def _today_movers(conn, rows, nav) -> dict:
    out = []
    for r in rows:
        price, prev = _f(r["price"]), _f(r["prev_close"])
        out.append({"conid": int(r["conid"]), "ticker": r["ticker"], "qty": _f(r["qty"]),
                    "price": price, "prev_close": prev,
                    "move": (price / prev - 1.0) if price and prev else None,
                    "weight": (_f(r["mkt_value"]) / nav) if nav and r["mkt_value"] is not None else None,
                    "pnl": _f(r["pnl"])})
    out = [x for x in out if x["pnl"] is not None]
    out.sort(key=lambda x: x["pnl"])
    return {"top": [x for x in reversed(out[-_TOP:]) if x["pnl"] > 0],
            "bottom": [x for x in out[:_TOP] if x["pnl"] < 0]}


def _exposure(gl, gs, nav, n_long, n_short) -> dict:
    gl, gs = _f(gl) or 0.0, _f(gs) or 0.0
    return {"gross": (gl + gs) / nav if nav else None, "net": (gl - gs) / nav if nav else None,
            "gross_long": gl, "gross_short": gs, "n_long": n_long, "n_short": n_short}


def _target(conn, rid) -> dict | None:
    if rid is None:
        return None
    t = conn.execute(text("""
        SELECT SUM(ABS(target_wt)) AS g, SUM(target_wt) AS n,
               COUNT(*) FILTER (WHERE target_wt > 0) AS nl,
               COUNT(*) FILTER (WHERE target_wt < 0) AS ns
        FROM trading.target_positions WHERE rebalance_id = :r AND mandate = 'composite'"""),
        {"r": int(rid)}).mappings().first()
    return {"rebalance_id": int(rid), "gross": _f(t["g"]), "net": _f(t["n"]),
            "n_long": t["nl"], "n_short": t["ns"]}


def _today_status(conn, strat: str, account) -> dict:
    last = conn.execute(text("""
        SELECT poll_ts, status, detail FROM trading.intraday_polls WHERE strategy = :s
        ORDER BY poll_ts DESC LIMIT 1"""), {"s": strat}).mappings().first()
    last_ok = conn.execute(text("""
        SELECT max(poll_ts) FROM trading.intraday_polls WHERE strategy = :s AND status = 'ok'"""),
        {"s": strat}).scalar()
    snap = conn.execute(text("""
        SELECT max(snap_ts) FROM ibkr.account_snapshots
        WHERE CAST(:a AS text) IS NULL OR account_id = :a"""), {"a": account}).scalar()
    book = conn.execute(text("""
        SELECT date, built_at FROM trading.book_daily WHERE strategy = :s
        ORDER BY date DESC LIMIT 1"""), {"s": strat}).mappings().first()
    return {
        "last_poll_ts": _iso(last["poll_ts"]) if last else None,
        "last_poll_status": last["status"] if last else None,
        "last_poll_detail": last["detail"] if last else None,
        "last_ok_poll_ts": _iso(last_ok),
        # The session as the LAST POLL found it — the poll never logs in; keepalive owns recovery.
        "session_up_at_last_poll": (last["status"] != "session_down") if last else None,
        "last_official_snapshot_ts": _iso(snap),
        "last_official_book_date": _iso(book["date"]) if book else None,
        "last_official_book_built_at": _iso(book["built_at"]) if book else None,
    }


def _today(env: str, strategy: str | None) -> dict:
    _env(env)
    now = dt.datetime.now(dt.timezone.utc)
    with get_db() as conn:
        ny = _ny_now(conn)
        d_ny = ny.date()
        latest_book, strat = _book_date(conn, None, strategy)
        if strat is None:
            return {"env": env, "phase": None, "note": "no book yet"}
        account = conn.execute(text("""
            SELECT account_id FROM trading.book_daily WHERE strategy = :s
            ORDER BY date DESC LIMIT 1"""), {"s": strat}).scalar()
        n_polls_today = conn.execute(text("""
            SELECT count(*) FROM trading.intraday_polls
            WHERE strategy = :s AND ny_date = :d AND status = 'ok'"""),
            {"s": strat, "d": d_ny}).scalar() or 0

        if latest_book == d_ny:
            phase, day = "closed_official", d_ny
        elif n_polls_today:
            phase = "closed_preliminary" if ny.time() > _session_last(d_ny) else "open"
            day = d_ny
        else:
            phase, day = "preopen", latest_book

        bases: dict = {}

        def base_of(pd_):
            if pd_ not in bases:
                bases[pd_] = _poll_base(conn, pd_, day)
            return bases[pd_]

        series = [{"ts": _iso(r["poll_ts"]), "nav": _f(r["nav"]), "pnl": _f(r["pnl"]),
                   "pnl_pct": (_f(r["pnl"]) / _f(r["prev_nav"]))
                   if r["pnl"] is not None and r["prev_nav"] else None,
                   "index_move": _chained(_ratio(r["spy_last"], r["spy_prev_close"]),
                                          base_of(r["prev_date"]))}
                  for r in conn.execute(text("""
                      SELECT poll_ts, nav, pnl, prev_nav, prev_date, spy_last, spy_prev_close
                      FROM trading.intraday_polls
                      WHERE strategy = :s AND ny_date = :d AND status = 'ok' ORDER BY poll_ts"""),
                      {"s": strat, "d": day}).mappings()]

        if phase in ("open", "closed_preliminary"):
            p = conn.execute(text("""
                SELECT * FROM trading.intraday_polls
                WHERE strategy = :s AND ny_date = :d AND status = 'ok'
                ORDER BY poll_ts DESC LIMIT 1"""), {"s": strat, "d": d_ny}).mappings().first()
            nav, pnl, prev_nav = _f(p["nav"]), _f(p["pnl"]), _f(p["prev_nav"])
            as_of = _iso(p["poll_ts"])
            base = base_of(p["prev_date"])
            idx_move = _chained(_ratio(p["spy_last"], p["spy_prev_close"]), base)
            headline = {
                "source": "poll", "as_of": as_of, "date": d_ny.isoformat(),
                "prev_date": _iso(p["prev_date"]), "nav": nav, "pnl": pnl,
                "pnl_pct": (pnl / prev_nav) if pnl is not None and prev_nav else None,
                "pnl_broker": _f(p["pnl_broker"]), "broker_prev_ts": _iso(p["broker_prev_ts"]),
                "n_moved": p["n_moved"], "n_names": p["n_names"],
                "index": {"name": ("S&P 500 (TR to the last close, then SPY)" if base["stale"]
                                   else "SPY (price)"),
                          "move": idx_move,
                          "last": _f(p["spy_last"]), "as_of": _iso(p["spy_ts"]),
                          "availability": p["spy_avail"]},
                "base": base,
            }
            mandates = {"available": True, "as_of": as_of, "source": "poll",
                        "shares_from": _iso(p["prev_date"]),
                        "core": _f(p["pnl_core"]), "sleeve_long": _f(p["pnl_sleeve_long"]),
                        "sleeve_short": _f(p["pnl_sleeve_short"]),
                        "unattributed": _f(p["pnl_unattributed"]), "other": _f(p["pnl_other"]),
                        "n_uncaptured": p["n_uncaptured"]}
            mover_rows = conn.execute(text("""
                SELECT conid, ticker, qty, mkt_price AS price, prev_close, mkt_value, pnl
                FROM trading.intraday_positions WHERE poll_ts = :k"""),
                {"k": p["poll_ts"]}).mappings().all()
            exposure = {"as_of": as_of,
                        "now": _exposure(p["gross_long"], p["gross_short"], nav,
                                         p["n_long"], p["n_short"]),
                        "target": _target(conn, p["target_rebalance_id"]),
                        "trading_rebalance_id": p["trading_rebalance_id"]}
            bw_date, bw = _bench_weights(conn, d_ny)
            relative = _relative(_names_poll(conn, p["poll_ts"], p["prev_date"], strat, prev_nav),
                                 prev_nav, pnl, idx_move, _f(p["pnl_other"]), bw, bw_date)
            relative.update(as_of=as_of, index_name=headline["index"]["name"])
        else:
            b = conn.execute(text("""
                SELECT * FROM trading.book_daily WHERE strategy = :s AND date = :d"""),
                {"s": strat, "d": day}).mappings().first()
            nav, pnl = _f(b["nav"]), _f(b["pnl_d"])
            prev_nav = (nav - pnl) if nav is not None and pnl is not None else None
            lv = {r["date"]: r["tr_level"] for r in conn.execute(text("""
                SELECT date, tr_level FROM clean.beta_sp500_daily WHERE date IN (:a, :b)"""),
                {"a": b["prev_date"] or day, "b": day}).mappings()}
            headline = {
                "source": "official", "as_of": _iso(b["snap_ts"]), "date": day.isoformat(),
                "prev_date": _iso(b["prev_date"]), "built_at": _iso(b["built_at"]),
                "nav": nav, "pnl": pnl,
                "pnl_pct": (pnl / prev_nav) if pnl is not None and prev_nav else None,
                "pnl_broker": None, "mark_quality": b["mark_quality"],
                "index": {"name": "S&P 500 (total return)",
                          "move": _ratio(lv.get(day), lv.get(b["prev_date"])),
                          "as_of": day.isoformat()},
                # The official day measures both sides from the book's own prev_date, so a skipped
                # session is already consistent here; the flag is for the label only.
                "base": base_of(b["prev_date"]),
            }
            mandates = dict(_today_mandates_official(conn, strat, day, pnl),
                            as_of=day.isoformat(), source="official")
            mover_rows = conn.execute(text("""
                SELECT conid, ticker, qty, price,
                       CASE WHEN prev_qty <> 0 THEN prev_mkt_value / prev_qty END AS prev_close,
                       mkt_value, pnl_d AS pnl
                FROM trading.book_daily_positions WHERE strategy = :s AND date = :d"""),
                {"s": strat, "d": day}).mappings().all()
            gov = _governing(conn, strat, day)
            exposure = {"as_of": day.isoformat(),
                        "now": _exposure(b["gross_long"], b["gross_short"], nav,
                                         b["n_long"], b["n_short"]),
                        "target": _target(conn, gov["rebalance_id"] if gov else None),
                        "trading_rebalance_id": None}
            bw_date, bw = _bench_weights(conn, day)
            relative = _relative(_names_official(conn, strat, day, prev_nav), prev_nav, pnl,
                                 headline["index"]["move"], mandates.get("other"), bw, bw_date)
            relative.update(as_of=day.isoformat(), index_name="S&P 500 (total return)")

        movers = dict(_today_movers(conn, mover_rows, nav), as_of=headline["as_of"])
        n_orders = conn.execute(text("""
            SELECT count(*) FROM ibkr.orders
            WHERE (submitted_at AT TIME ZONE 'America/New_York')::date = :d"""),
            {"d": day}).scalar() or 0
        status = _today_status(conn, strat, account)
        _name_rows(conn, movers, relative)

    return {"env": env, "strategy": strat, "phase": phase, "now": now.isoformat(),
            "date": day.isoformat() if day else None, "headline": headline, "series": series,
            "mandates": mandates, "movers": movers, "exposure": exposure, "relative": relative,
            "trade_day": n_orders > 0, "status": status,
            "session_close": (session_close(day).strftime("%H:%M") if day else None),
            "early_close": bool(day and is_early_close(day))}


# ------------------------------------------------------------------------- today: names ----
#
# Owner, 2026-11-25: the tables showed only the ticker. Each row now also carries a SHORT company
# name. Every source we have stores the legal name in capitals ("NVIDIA CORP", "COMFORT SYSTEMS USA
# INC", "BERKSHIRE HATHAWAY INC-CL B"), so the short name is that name with the legal ending and any
# share-class tag removed — capitals KEPT (owner's choice): re-casing gets acronyms wrong ("Msci",
# "Pg&e"). Source: the security master's refreshed name via the pinned conid bridge, else the
# broker's own contract description. Looked up once per request for every conid in the payload.

_LEGAL = {"INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "COS", "LTD", "LIMITED",
          "PLC", "LP", "LLC", "SA", "NV", "BV", "AG", "SE", "AB", "ASA", "OYJ", "SPA", "THE",
          "PUBLIC"}                                       # 'CRH PUBLIC LTD CO' -> 'CRH'
# A share-class tag at the end: "-CL B", " - A", "-CLASS A", " CLASS C SHARES", " - B".
_CLASS = re.compile(r"(\s*-\s*(CL(ASS)?\s*)?[A-Z]|\s+CL(ASS)?\s+[A-Z])(\s+SHARES)?$")


def short_name(raw: str | None) -> str | None:
    """'NVIDIA CORP' -> 'NVIDIA'; 'TRAVELERS COS INC/THE' -> 'TRAVELERS'; 'BERKSHIRE HATHAWAY
    INC-CL B' -> 'BERKSHIRE HATHAWAY'; 'JOHNSON & JOHNSON' unchanged. Falls back to the raw name
    rather than ever returning an empty one."""
    if not raw:
        return None
    n = " ".join(raw.upper().replace(",", " ").split())
    n = re.sub(r"\s+A/S$", "", n)                         # Danish 'A/S' before the slash rule eats '/S'
    n = re.sub(r"/[A-Z]{1,4}$", "", n)                    # vendor suffixes: '/THE', '/DE', '/NEW'
    n = _CLASS.sub("", n)
    words = n.replace(".", "").split()
    if len(words) > 1 and words[0] == "THE":
        words = words[1:]
    while len(words) > 1 and words[-1] in _LEGAL:
        words = words[:-1]
    out = " ".join(words).strip(" -&")
    return out or raw


def _short_names(conn, conids) -> dict:
    ids = sorted({int(c) for c in conids if c is not None})
    if not ids:
        return {}
    rows = conn.execute(text("""
        SELECT c.conid, COALESCE(s.name, k.raw->>'name', k.name) AS name
        FROM unnest(CAST(:c AS bigint[])) AS c(conid)
        LEFT JOIN LATERAL (SELECT isin FROM secmaster.ibkr_contracts b
                           WHERE b.conid = c.conid ORDER BY b.last_seen DESC LIMIT 1) br ON true
        LEFT JOIN secmaster.securities s ON s.isin = br.isin
        LEFT JOIN ibkr.contracts k ON k.conid = c.conid"""), {"c": ids}).mappings().all()
    return {int(r["conid"]): short_name(r["name"]) for r in rows}


def _name_rows(conn, *blocks) -> None:
    """Attach `name` to every dict carrying a conid anywhere inside `blocks` (lists/dicts)."""
    found = []

    def walk(x):
        if isinstance(x, dict):
            if "conid" in x and "ticker" in x:
                found.append(x)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    for b in blocks:
        walk(b)
    names = _short_names(conn, [x["conid"] for x in found])
    for x in found:
        x["name"] = names.get(int(x["conid"])) if x["conid"] is not None else None


@router.get("/{env}/today")
def today(env: str, strategy: str | None = None):
    """The book today: headline, intraday path, core vs sleeve, movers, exposure vs the frozen live
    target, and the poll's own status. The section comment above says which number leads when."""
    return _today(env, strategy)


@router.get("/{env}/today/orders")
def today_orders(env: str, date: str | None = None):
    """A day's orders, fills and broker cancellations as the executor and the capture jobs recorded
    them (`ibkr.orders` / `ibkr.executions`). The API never calls the broker, so a status is only
    as fresh as the last capture — `as_of` says when that was."""
    _env(env)
    with get_db() as conn:
        d = dt.date.fromisoformat(date) if date else _ny_now(conn).date()
        orders = conn.execute(text("""
            SELECT o.internal_order_id, o.rebalance_id, o.conid, c.ticker, o.side, o.qty,
                   o.order_type, o.limit_px, o.status, o.submitted_at, o.last_status_at,
                   f.filled, f.avg_px,
                   (SELECT e.detail FROM ibkr.order_events e
                    WHERE e.internal_order_id = o.internal_order_id
                    ORDER BY e.event_ts DESC LIMIT 1) AS last_event
            FROM ibkr.orders o
            LEFT JOIN ibkr.contracts c ON c.conid = o.conid
            LEFT JOIN (SELECT internal_order_id, SUM(ABS(qty)) AS filled,
                              SUM(ABS(qty) * price) / NULLIF(SUM(ABS(qty)), 0) AS avg_px
                       FROM ibkr.executions WHERE internal_order_id IS NOT NULL GROUP BY 1) f
                   ON f.internal_order_id = o.internal_order_id
            WHERE (o.submitted_at AT TIME ZONE 'America/New_York')::date = :d
            ORDER BY o.submitted_at"""), {"d": d}).mappings().all()
        fills = conn.execute(text("""
            SELECT x.exec_ts, x.conid, c.ticker, x.qty, x.price, x.commission, x.order_ref
            FROM ibkr.executions x LEFT JOIN ibkr.contracts c ON c.conid = x.conid
            WHERE (x.exec_ts AT TIME ZONE 'America/New_York')::date = :d
            ORDER BY x.exec_ts"""), {"d": d}).mappings().all()
        captured = conn.execute(text("""
            SELECT max(last_status_at) FROM ibkr.orders
            WHERE (submitted_at AT TIME ZONE 'America/New_York')::date = :d"""), {"d": d}).scalar()
        names = _short_names(conn, [o["conid"] for o in orders] + [f["conid"] for f in fills])
    rows = [{"internal_order_id": int(o["internal_order_id"]), "rebalance_id": o["rebalance_id"],
             "conid": int(o["conid"]) if o["conid"] is not None else None, "ticker": o["ticker"],
             "name": names.get(int(o["conid"])) if o["conid"] is not None else None,
             "side": o["side"], "qty": _f(o["qty"]), "order_type": o["order_type"],
             "limit_px": _f(o["limit_px"]), "status": o["status"],
             "submitted_at": _iso(o["submitted_at"]), "last_status_at": _iso(o["last_status_at"]),
             "filled_qty": _f(o["filled"]) or 0.0, "avg_px": _f(o["avg_px"]),
             "last_event": o["last_event"]} for o in orders]
    ended = ("filled", "cancelled", "rejected")
    return {
        "env": env, "date": d.isoformat(), "as_of": _iso(captured),
        "n_orders": len(rows), "n_filled": sum(1 for r in rows if r["status"] == "filled"),
        "working": [r for r in rows if r["status"] not in ended],
        "cancelled": [r for r in rows if r["status"] in ("cancelled", "rejected")],
        "fills": [{"exec_ts": _iso(f["exec_ts"]), "conid": int(f["conid"]), "ticker": f["ticker"],
                   "name": names.get(int(f["conid"])),
                   "qty": _f(f["qty"]), "price": _f(f["price"]),
                   "commission": _f(f["commission"]), "order_ref": f["order_ref"]}
                  for f in fills],
    }


# ------------------------------------------------------------------- today: vs the S&P 500 ----
#
# RELATIVE PERFORMANCE (owner, 2026-10-23: "hard to see the performance versus benchmark and the
# contribution to relative performance"). The fund's benchmark is the S&P 500 on the starting NAV
# (the extension's benchmark is its core's index; the sleeve is market-neutral against cash).
#
#     active $ = P&L − NAV0 · r_b                      (r_b = SPY while open, S&P 500 TR when official)
#
# EXACT decomposition, by ACTIVE WEIGHT — not by "each name's P&L minus the market move". The second
# looks simpler and gets the sign of the biggest names wrong: NVDA held at 6.9% against an index
# weight of ~7.5% on a day it falls 4% is a GAIN relative to the index (we were underweight a faller),
# yet it is the day's largest dollar loss. A name held at its index weight is a zero bet.
#
#   core, name i       sel_i = core_pnl_i − NAV0·[ w0_i·r_b + b_i·(r_i − r_b) ]
#                            = NAV0·(w0_i − b_i)·(r_i − r_b)   for a name not traded today
#   core, names we do not hold
#                      not_held = NAV0 · Σ_held b_i·(r_i − r_b)   ( = −Σ_not-held b_j·(r_j − r_b),
#                      because Σ_all b·(r − r_b) = 0; computed from the names we DO price — the
#                      account has no prices for the rest)
#   core, invested level
#                      invest = NAV0 · r_b · (Σ w0_i − 1)
#   sleeve legs, unattributed, cash/other: their own P&L (benchmark = cash)
#
#   Σ sel + not_held + invest = core_pnl − NAV0·r_b, so the rows add to `active` with no residual.
#
# Two approximations, both stated on the page: SPY's price move stands in for the index while open,
# and b_i are the MONTH-END index weights, not drifted since (the Portfolio Monitor caveat, [10-BDRF]).
# A name with no return (bought today, no prior close) has b·(r − r_b) unknown: it is left in sel_i
# and out of not_held, which keeps the identity exact.

def _bench_weights(conn, d: dt.date) -> tuple:
    bw_date = conn.execute(text(
        "SELECT max(date) FROM optimizer.benchmark_weights WHERE universe = 'sp500' AND date <= :d"),
        {"d": d}).scalar()
    if not bw_date:
        return None, {}
    return bw_date, {r["isin"]: _f(r["weight"]) for r in conn.execute(text(
        "SELECT isin, weight FROM optimizer.benchmark_weights WHERE universe = 'sp500' AND date = :d"),
        {"d": bw_date}).mappings()}


def _relative(names: list, nav0, pnl, r_b, other, bw: dict, bw_date) -> dict:
    """`names`: one dict per conid with conid, ticker, isin, ret (r_i or None), w0_core, w0 (held
    weight at the start, signed, fraction of NAV0), w0_sleeve, core_pnl, sleeve_pnl, sleeve_leg,
    unattr_pnl. Returns the bridge rows and per-name contributions, in $ and bp of NAV0.

    Movers are split BY MANDATE (owner, 2026-11-23). Core (LO) names carry both their actual P&L and
    their excess over the index (active weight x move vs the index), ranked both ways — the two can
    disagree (an overweight name that falls less than the index loses money but helps). Sleeve (LS)
    names carry their P&L only: on this page the sleeve's excess IS its P&L (benchmark zero — the
    fund's index exposure sits in the core; interest is in `other`)."""
    if not nav0 or r_b is None or pnl is None:
        return {"available": False,
                "note": "no index move or starting NAV for this day — relative figures not computed"}
    sel_tot = not_held = 0.0
    sleeve_long = sleeve_short = unattr = 0.0
    w0_core_sum = 0.0
    held_b = held_b_pnl = 0.0          # the index's weight in, and P&L from, the names the core holds
    sl_w_long = sl_w_short = 0.0       # the sleeve legs' starting weights
    rows, core_rows, sleeve_rows = [], [], []
    core_actual = 0.0
    for n in names:
        b = bw.get(n["isin"], 0.0) if n.get("isin") else 0.0
        r = n["ret"]
        w0c = n["w0_core"] or 0.0
        core_pnl = n["core_pnl"] or 0.0
        w0_core_sum += w0c
        sel = core_pnl - nav0 * w0c * r_b
        if r is not None:
            sel -= nav0 * b * (r - r_b)
            not_held += nav0 * b * (r - r_b)
        sel_tot += sel
        core_actual += core_pnl
        if w0c:
            held_b += b
            if r is not None:
                held_b_pnl += nav0 * b * r
        w0s = n.get("w0_sleeve") or 0.0
        if n["sleeve_leg"] == "short":
            sl_w_short += w0s
        else:
            sl_w_long += w0s
        if w0c or core_pnl or (b and r is not None):
            core_rows.append({"conid": n["conid"], "ticker": n["ticker"], "move": r,
                              "move_vs_index": (r - r_b) if r is not None else None,
                              "weight": w0c, "index_weight": b, "active_weight": w0c - b,
                              "pnl": core_pnl, "excess": sel})
        sp = n["sleeve_pnl"] or 0.0
        if sp or n.get("w0_sleeve"):
            sleeve_rows.append({"conid": n["conid"], "ticker": n["ticker"], "leg": n["sleeve_leg"],
                                "move": r, "weight": n.get("w0_sleeve"), "pnl": sp})
        if n["sleeve_leg"] == "short":
            sleeve_short += sp
        else:
            sleeve_long += sp
        up = n["unattr_pnl"] or 0.0
        unattr += up
        rows.append({"conid": n["conid"], "ticker": n["ticker"], "move": r,
                     "move_vs_index": (r - r_b) if r is not None else None,
                     "weight": n["w0"], "weight_core": w0c, "index_weight": b,
                     "active_weight": (w0c - b) if (w0c or b) else None,
                     "contribution": sel + sp + up,
                     "contribution_bp": (sel + sp + up) / nav0 * 1e4})
    invest = nav0 * r_b * (w0_core_sum - 1.0)
    active = pnl - nav0 * r_b
    parts = {"core_selection": sel_tot, "core_not_held": not_held, "core_invested": invest,
             "sleeve_long": sleeve_long, "sleeve_short": sleeve_short,
             "unattributed": unattr, "other": other or 0.0}
    residual = active - sum(parts.values())
    rows = [x for x in rows if x["contribution"] is not None]
    rows.sort(key=lambda x: x["contribution"])
    bp = lambda v: v / nav0 * 1e4  # noqa: E731
    return {
        "available": True, "index_move": r_b, "book_return": pnl / nav0,
        "active": active, "active_bp": bp(active), "benchmark_pnl": nav0 * r_b,
        "core_weight": w0_core_sum, "nav0": nav0,
        # Core (LO) actual P&L, and its excess = actual − the S&P 500 on the whole NAV0
        # (= core_selection + core_not_held + core_invested, exactly).
        "core_actual": core_actual, "core_excess": sel_tot + not_held + invest,
        # The same core excess split by WHERE the index's money sits (owner, 2026-11-23): on every row
        # actual − S&P 500 = excess. Names the core holds: our P&L vs the index's P&L from those same
        # names; names it does not hold: 0 vs the rest of the index. Adds to core_excess exactly.
        "held": {"weight": w0_core_sum, "index_weight": held_b,
                 "actual": core_actual, "index_pnl": held_b_pnl},
        "not_held": {"weight": 0.0, "index_weight": 1.0 - held_b,
                     "actual": 0.0, "index_pnl": nav0 * r_b - held_b_pnl},
        "sleeve_weight": {"long": sl_w_long, "short": sl_w_short},
        "parts": {k: {"usd": v, "bp": bp(v)} for k, v in parts.items()},
        # Must be ~0 by construction; published so the page can show the bridge closes.
        "residual": residual,
        "benchmark_weights_asof": _iso(bw_date),
        "top": [x for x in reversed(rows[-_TOP:]) if x["contribution"] > 0],
        "bottom": [x for x in rows[:_TOP] if x["contribution"] < 0],
        "core_movers": {"by_excess": _top_bottom(core_rows, "excess"),
                        "by_actual": _top_bottom(core_rows, "pnl")},
        "sleeve_movers": _top_bottom(sleeve_rows, "pnl"),
    }


def _top_bottom(rows: list, key: str) -> dict:
    """The _TOP largest positive and _TOP largest negative rows by `key`."""
    rs = sorted((x for x in rows if x[key] is not None), key=lambda x: x[key])
    return {"top": [x for x in reversed(rs[-_TOP:]) if x[key] > 0],
            "bottom": [x for x in rs[:_TOP] if x[key] < 0]}


def _names_poll(conn, poll_ts, prev_date, strat: str, nav0) -> list:
    """Per-name inputs from a poll. conid → isin from yesterday's book row, else the pinned bridge."""
    rows = conn.execute(text("""
        SELECT p.conid, p.ticker, p.pnl, p.prev_mkt_value, p.mkt_price, p.prev_close,
               p.share_core, p.share_sleeve, p.sleeve_leg,
               COALESCE(bdp.isin, br.isin) AS isin
        FROM trading.intraday_positions p
        LEFT JOIN trading.book_daily_positions bdp
               ON bdp.strategy = :s AND bdp.date = :pd AND bdp.conid = p.conid
        LEFT JOIN LATERAL (SELECT isin FROM secmaster.ibkr_contracts c
                           WHERE c.conid = p.conid ORDER BY last_seen DESC LIMIT 1) br ON true
        WHERE p.poll_ts = :t AND p.pnl IS NOT NULL"""),
        {"t": poll_ts, "pd": prev_date, "s": strat}).mappings().all()
    out = []
    for r in rows:
        pnl, pmv = _f(r["pnl"]) or 0.0, _f(r["prev_mkt_value"]) or 0.0
        sc, ss = _f(r["share_core"]), _f(r["share_sleeve"])
        claimed = sc is not None and ss is not None
        px, prev = _f(r["mkt_price"]), _f(r["prev_close"])
        out.append({"conid": int(r["conid"]), "ticker": r["ticker"], "isin": r["isin"],
                    "ret": (px / prev - 1.0) if px and prev else None,
                    "w0": pmv / nav0, "w0_core": (sc or 0.0) * pmv / nav0,
                    "w0_sleeve": (ss or 0.0) * pmv / nav0 if claimed else 0.0,
                    "core_pnl": pnl * sc if claimed else 0.0,
                    "sleeve_pnl": pnl * ss if claimed else 0.0, "sleeve_leg": r["sleeve_leg"],
                    "unattr_pnl": pnl * (1.0 - sc - ss) if claimed else pnl})
    return out


def _names_official(conn, strat: str, d: dt.date, nav0) -> list:
    """Per-name inputs from the official day: book_daily_positions + the ledger's mandate split."""
    pos = {r["conid"]: r for r in conn.execute(text("""
        SELECT conid, ticker, isin, price, prev_qty, prev_mkt_value
        FROM trading.book_daily_positions WHERE strategy = :s AND date = :d"""),
        {"s": strat, "d": d}).mappings()}
    acc: dict = {}
    for r in conn.execute(text("""
        SELECT m.conid, m.mandate, m.pnl, m.share,
               CASE WHEN pa.attr_qty < 0 THEN 'short' ELSE 'long' END AS leg
        FROM trading.mandate_pnl_daily m
        LEFT JOIN trading.position_attribution pa
               ON pa.strategy = m.strategy AND pa.date = m.attr_date AND pa.conid = m.conid
              AND pa.mandate = 'sleeve' AND m.mandate = 'sleeve'
        WHERE m.strategy = :s AND m.date = :d"""), {"s": strat, "d": d}).mappings():
        a = acc.setdefault(r["conid"], {"core_pnl": 0.0, "sleeve_pnl": 0.0, "unattr_pnl": 0.0,
                                         "share_core": 0.0, "share_sleeve": 0.0, "sleeve_leg": None})
        if r["mandate"] == "core":
            a["core_pnl"] += _f(r["pnl"]) or 0.0
            a["share_core"] += _f(r["share"]) or 0.0
        elif r["mandate"] == "sleeve":
            a["sleeve_pnl"] += _f(r["pnl"]) or 0.0
            a["share_sleeve"] += _f(r["share"]) or 0.0
            a["sleeve_leg"] = r["leg"]
        else:
            a["unattr_pnl"] += _f(r["pnl"]) or 0.0
    out = []
    for cid, a in acc.items():
        p = pos.get(cid, {})
        pmv = _f(p.get("prev_mkt_value")) or 0.0
        pq, px = _f(p.get("prev_qty")), _f(p.get("price"))
        prev = (pmv / pq) if pq else None
        out.append({"conid": int(cid), "ticker": p.get("ticker"), "isin": p.get("isin"),
                    "ret": (px / prev - 1.0) if px and prev else None,
                    "w0": pmv / nav0, "w0_core": a["share_core"] * pmv / nav0,
                    "w0_sleeve": a["share_sleeve"] * pmv / nav0, **a})
    return out
