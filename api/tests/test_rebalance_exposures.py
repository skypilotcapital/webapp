"""The review page's Exposures panel reads the FROZEN book, never the research book ([10-S3LB]).

Run: python -m api.tests.test_rebalance_exposures   (plain asserts, no database)

The property under test is a refusal: when a rebalance has per-engine rows, the endpoint must not
read `portfolio.attribution` at all — a stored research number is plausible, and plausible is the
problem. The stand-in connection below raises if that table is touched where it must not be.
"""
import datetime as dt
from contextlib import contextmanager

from api.routers import trading

SIG = dt.date(2026, 9, 30)
SOURCE = {"track": "B", "book_label": "ext_live",
          "component_labels": ["n014_full", "nr012_r2500_ls_full"]}


class _Res:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return list(self.rows)

    def scalar(self):
        if not self.rows:
            return None
        r = self.rows[0]
        return next(iter(r.values())) if isinstance(r, dict) else r


class _Conn:
    """Answers by which table the SQL names. `allow_research=False` makes a research read fatal."""

    def __init__(self, *, table=True, hdrs=(), facs=(), mandates=True, allow_research=False,
                 source=SOURCE):
        self.table, self.hdrs, self.facs = table, list(hdrs), list(facs)
        self.mandates, self.allow_research, self.source = mandates, allow_research, source
        self.research_reads = 0

    def execute(self, sql, params=None):
        q = str(sql)
        if "portfolio.attribution" in q or "portfolio.leg_exposures" in q:
            self.research_reads += 1
            if not self.allow_research:
                raise AssertionError("the research book was read for a rebalance that has a "
                                     "frozen book of its own")
            if "max(date)" in q:
                return _Res([{"d": SIG}])
            if "leg_exposures" in q:
                return _Res([])
            if "factor = 'specific'" in q:
                return _Res([{"v": 1e-4}])
            return _Res([{"factor": "sec_consumer_defensive", "active_exposure": 0.0246,
                          "risk_var_contrib": 1e-6}])
        if "to_regclass" in q:
            return _Res([{"t": "trading.rebalance_exposures"}] if self.table else [])
        if "trading.rebalance_exposure_factors" in q:
            return _Res(self.facs)
        if "trading.rebalance_exposures" in q:
            return _Res(self.hdrs)
        if "trading.target_positions" in q:
            return _Res([{"x": 1}] if self.mandates else [])
        if "trading.rebalances" in q:
            return _Res([{"source": self.source, "signal_date": SIG}])
        raise AssertionError(f"unexpected query: {q[:80]}")


def _call(conn):
    @contextmanager
    def fake_db():
        yield conn
    orig = trading.get_db
    trading.get_db = fake_db
    try:
        return trading.rebalance_exposures("paper", 34)
    finally:
        trading.get_db = orig


def _hdr(mandate, leg, gross=1.0, n=54):
    return {"mandate": mandate, "leg": leg, "b_asof": SIG, "gross": gross, "n_names": n,
            "n_covered": n if leg == "net" else None,
            "coverage_weight": 1.0 if leg == "net" else None}


def _fac(mandate, leg, factor, x):
    kind = "sector" if factor.startswith("sec_") else "market" if factor == "market" else "style"
    return {"mandate": mandate, "leg": leg, "factor": factor, "kind": kind, "exposure": x}


def test_frozen_book_is_served_and_research_is_never_read():
    conn = _Conn(
        hdrs=[_hdr("core", "net"), _hdr("sleeve", "net", 1.4, 418),
              _hdr("sleeve", "long", 0.70, 225), _hdr("sleeve", "short", 0.71, 193),
              _hdr("sleeve", "benchmark", 1.0, 2000)],
        facs=[_fac("core", "net", "sec_consumer_defensive", 0.0300),
              _fac("core", "net", "size", -0.098),
              _fac("sleeve", "net", "sec_technology", 0.0166),
              _fac("sleeve", "long", "size", -0.40), _fac("sleeve", "short", "size", -0.45),
              _fac("sleeve", "benchmark", "size", 0.0)])
    out = _call(conn)
    assert conn.research_reads == 0
    assert out["book"] == "frozen" and out["book_label"] == "ext_live"
    core, sleeve = out["sleeves"]
    assert core["sleeve"] == "core" and core["book"] == "frozen" and core["is_current"]
    cd = next(f for f in core["factors"] if f["factor"] == "sec_consumer_defensive")
    assert abs(cd["active_exposure"] - 0.03) < 1e-12 and cd["kind"] == "sector"
    assert cd["risk_var_contrib"] is None            # not computed for the frozen book
    assert not core["legs"]                          # a long-only book has no leg split
    legs = {(l["leg"], l["factor"]): l for l in sleeve["legs"]}
    assert legs[("long", "size")]["leg_gross"] == 0.70 and legs[("long", "size")]["n_names"] == 225
    assert legs[("short", "size")]["active_exposure"] == -0.45
    assert ("benchmark", "size") in legs


def test_missing_frozen_rows_say_so_and_do_not_fall_back():
    for conn in (_Conn(hdrs=[], facs=[]),            # table exists, nothing stored
                 _Conn(table=False)):                # table not created yet
        out = _call(conn)
        assert conn.research_reads == 0
        assert out["book"] == "frozen"
        assert [s["sleeve"] for s in out["sleeves"]] == ["core", "sleeve"]
        for s in out["sleeves"]:
            assert s["as_of"] is None and s["factors"] == []
            assert "not been computed" in s["note"]


def test_stale_risk_model_is_flagged_not_hidden():
    old = dt.date(2026, 8, 31)
    h = _hdr("core", "net")
    h["b_asof"] = old
    out = _call(_Conn(hdrs=[h], facs=[_fac("core", "net", "size", 0.1)]))
    core = out["sleeves"][0]
    assert core["as_of"] == old and core["is_current"] is False


def test_a_rebalance_older_than_the_ledger_reads_research_and_is_labelled():
    conn = _Conn(table=True, hdrs=[], facs=[], mandates=False, allow_research=True)
    out = _call(conn)
    assert conn.research_reads > 0
    assert out["book"] == "research"
    assert all(s["book"] == "research" for s in out["sleeves"])
    assert {s["sleeve"] for s in out["sleeves"]} == {"core", "sleeve"}


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"test_rebalance_exposures (api): {n} tests passed")
