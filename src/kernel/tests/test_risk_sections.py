"""The ported positioning sections on synthetic data: revenue geography from an XBRL instance,
the tactical regime, equity duration, failure-mode clusters, the stress tables, candidate fit,
catalysts and the triage queue. Every expected number is worked by hand from the fixture."""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

from kernel import acquire, artifacts, ask, geography, portfolio, risk, thesis
from kernel.store import KernelStore

ON = "2026-11-27"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _row(
    key: str, ticker: str, day: str, value: float | None, kind: str = "price", detail: Any = None
) -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": ticker,
        "kind": kind,
        "observed_on": day,
        "period_end": None,
        "value": value,
        "unit": "ratio",
        "currency": None,
        "publisher": "test",
        "detail_json": json.dumps(detail, sort_keys=True) if detail is not None else None,
        "captured_at": f"{day}T00:00:00+00:00",
        "supersedes_id": None,
    }


def _days(end: str, n: int) -> list[str]:
    last = dt.date.fromisoformat(end)
    return [(last - dt.timedelta(days=n - 1 - i)).isoformat() for i in range(n)]


def _path(store: KernelStore, ticker: str, prices: list[float], end: str = ON) -> None:
    store.add_series(
        [
            _row(f"price:{ticker}", ticker, d, p)
            for d, p in zip(_days(end, len(prices)), prices, strict=True)
        ]
    )


def _weights(store: KernelStore, weights: dict[str, float]) -> None:
    store.add_series([_row(f"weight:{t}", "BOOK", ON, w, "weight") for t, w in weights.items()])


def _context(cid: str, member: str | None) -> str:
    seg = (
        "<xbrli:segment><xbrldi:explicitMember dimension='srt:StatementGeographicalAxis'>"
        f"{member}</xbrldi:explicitMember></xbrli:segment>"
        if member
        else ""
    )
    return (
        f'<xbrli:context id="{cid}"><xbrli:entity>{seg}</xbrli:entity><xbrli:period>'
        "<xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate>"
        "</xbrli:period></xbrli:context>"
    ).replace("'", '"')


XBRL_OPEN = (
    '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
    'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" xmlns:us-gaap="http://fasb.org/us-gaap/2025" '
    'xmlns:ifrs-full="https://xbrl.ifrs.org/taxonomy/2025-03-27/ifrs-full">'
)

# A nested disclosure: US + Non-US = revenue, the Netherlands sits inside Non-US.
INSTANCE = (
    XBRL_OPEN
    + _context("c0", None)
    + _context("c1", "country:US")
    + _context("c2", "us-gaap:NonUsMember")
    + _context("c3", "country:NL")
    + '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
    + '<us-gaap:Revenues contextRef="c0" unitRef="usd" id="f0">100</us-gaap:Revenues>'
    + '<us-gaap:Revenues contextRef="c1" unitRef="usd" id="f1">60</us-gaap:Revenues>'
    + '<us-gaap:Revenues contextRef="c2" unitRef="usd" id="f2">40</us-gaap:Revenues>'
    + '<us-gaap:Revenues contextRef="c3" unitRef="usd" id="f3">15</us-gaap:Revenues>'
    + "</xbrli:xbrl>"
).encode()


def test_geography_sync_keeps_the_instance_and_fits_the_nested_mix(store: KernelStore) -> None:
    assert geography.fit({"A": 60, "B": 40, "C": 15}, 100.0) == ({"A": 60, "B": 40}, None)
    assert geography.fit({"A": 30}, 100.0)[1] == "members sum to 30% of reported revenue"
    store.ensure_issuer("AAA", list_type="portfolio")
    acquire.store_bytes(
        store, ticker="AAA", source="sec_edgar", kind="sec_annual_report",
        url="https://www.sec.gov/Archives/edgar/data/1/0001/aaa-20251231.htm", content=b"10-K",
        period_end="2025-12-31", filed_at="2026-02-10", accession="0001",
    )  # fmt: skip
    store.commit()  # the acquiring caller's transaction
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        return INSTANCE

    got = geography.sync(store, ["AAA"], get=get)
    assert got == {"facts": 3, "failed": []}  # one fact per member; the total is its locator
    assert asked == ["https://www.sec.gov/Archives/edgar/data/1/0001/aaa-20251231_htm.xml"]
    assert geography.sync(store, ["AAA"], get=get)["facts"] == 0 and len(asked) == 1
    assert not store.in_transaction  # committed: a CLI close keeps the facts
    reopened = KernelStore.open(store.path)
    assert (
        len(reopened.admitted_facts(cast(int, reopened.issuer_id("AAA")), [geography.METRIC])) == 3
    )
    reopened.close()
    mix = geography.mix(store, "AAA")
    assert mix is not None and mix["period_end"] == "2025-12-31" and mix["currency"] == "USD"
    assert mix["shares"] == {"United States": pytest.approx(0.6), "Non Us": pytest.approx(0.4)}
    assert geography.currencies(mix["shares"]) == {
        "USD": pytest.approx(0.6),
        geography.UNMAPPED: pytest.approx(0.4),
    }
    _weights(store, {"AAA": 0.5, "ZZZ": 0.3, "SGOV": 0.2})
    rows = portfolio.book(store, ON)["weights"]
    geo = risk.revenue_geography(store, rows, ON)
    assert geo["shares_pct"] == {
        "United States": pytest.approx(30.0),
        "Non Us": pytest.approx(20.0),
    }
    assert geo["unattributed_pct"] == pytest.approx(30.0) and "ZZZ" in geo["unattributed"]


def test_geography_fits_members_to_their_own_scoped_total() -> None:
    """Countries tagged x ReportableSegmentsMember add to that scope's total (NU), not to
    consolidated revenue, which also carries unallocated items."""
    scoped = "<xbrldi:explicitMember dimension='ifrs-full:SegmentsAxis'>ifrs-full:ReportableSegmentsMember</xbrldi:explicitMember>"

    def ctx(cid: str, member: str | None, scope: bool) -> str:
        geo = (
            f"<xbrldi:explicitMember dimension='ifrs-full:GeographicalAreasAxis'>{member}</xbrldi:explicitMember>"
            if member
            else ""
        )
        inner = geo + (scoped if scope else "")
        seg = f"<xbrli:segment>{inner}</xbrli:segment>" if inner else ""
        return (
            f"<xbrli:context id='{cid}'><xbrli:entity>{seg}</xbrli:entity><xbrli:period>"
            "<xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate>"
            "</xbrli:period></xbrli:context>"
        ).replace("'", '"')

    facts = [("all", None, False, 130), ("seg", None, True, 100), ("br", "nu:CountryOfBrazilMember", True, 90),
             ("mx", "nu:CountryOfMexicoMember", True, 10)]  # fmt: skip
    xml = XBRL_OPEN + "".join(ctx(c, m, s) for c, m, s, _ in facts)
    xml += "".join(
        f'<ifrs-full:Revenue contextRef="{c}" unitRef="usd">{v}</ifrs-full:Revenue>'
        for c, _, _, v in facts
    )
    groups = geography.parse((xml + "</xbrli:xbrl>").encode())
    found = geography.rows(groups, issuer_id=1, document_id=1)
    assert {json.loads(r["dims_json"])["geography"] for r in found} == {"Brazil", "Mexico"}
    assert {json.loads(r["locator_json"])["total"] for r in found} == {100.0}


def test_technical_rsi_and_the_defensive_factor_regime(store: KernelStore) -> None:
    rising = [100.0 * 1.001**i for i in range(300)]
    _path(store, "SPY", [100.0] * 300)
    _path(store, "VUG", [100.0] * 300)
    for t in ("VTV", "USMV", "XLP"):
        _path(store, t, rising)
    _path(store, "MTUM", [100.0 * 0.999**i for i in range(300)])
    tech = risk.technical(store, "VTV", ON)
    assert tech["trend"] == "uptrend" and tech["slope_200d"] == "rising"
    assert tech["rsi_14"] == 100.0 and tech["drawdown_52w_pct"] == 0.0
    assert risk.rsi([1.0, 2.0, 1.0] * 10) == pytest.approx(50.0, abs=5)
    store.add_series(
        [
            _row("macro:hy_oas", "MACRO", ON, 3.5),
            _row("macro:vix", "MACRO", ON, 20.0),
            _row("macro:vix3m", "MACRO", ON, 18.0),
            _row("macro:us_10y", "MACRO", "2026-11-19", 4.0),
            _row("macro:us_10y", "MACRO", ON, 4.25),
        ]
    )
    reg = risk.regime(store, {}, ON)
    assert reg["factor_regime"] == "defensive" and reg["credit"] == "widening"
    assert reg["vix_curve"] == "inverted" and reg["vix_term_slope"] == pytest.approx(2.0)
    ten = next(r for r in reg["strip"] if r["id"] == "us_10y")
    assert ten["1w"] == pytest.approx(25.0)  # bps: 4.25 - 4.00 over the week
    value = next(s for s in reg["spreads"] if s["key"] == "value_vs_growth")
    assert value["1w"] == pytest.approx((1.001**5 - 1) * 100)


def _multiples(store: KernelStore, ticker: str, **detail: Any) -> None:
    store.add_series([_row(f"multiples:{ticker}", ticker, ON, None, "valuation", detail)])


def test_duration_primary_multiple_and_hybrid_stresses(store: KernelStore) -> None:
    for t in ("AAA", "BBB", "CCC"):
        store.ensure_issuer(t, list_type="portfolio")
    _multiples(store, "AAA", forward_pe=40.0, peg=2.0)
    _multiples(store, "BBB", forward_pe=10.0, peg=1.0)
    _multiples(store, "CCC", forward_pe=80.0, ev_to_fcf=30.0)
    _weights(store, {"AAA": 0.4, "BBB": 0.3, "CCC": 0.1, "SGOV": 0.2})
    rows = portfolio.book(store, ON)["weights"]
    dur = risk.duration(store, rows, ON)
    primary = {r["ticker"]: r["metric"] for r in dur["rows"]}
    assert primary == {"AAA": "Fwd P/E", "BBB": "Fwd P/E", "CCC": "EV/FCF", "SGOV": "N/A"}
    # Harmonic P/E over 80% equity: 80 / (40/40 + 30/10 + 10/80).
    assert dur["book_pe"] == pytest.approx(80 / (1 + 3 + 0.125))
    assert dur["tiers_pct"] == pytest.approx(
        {"gt_25x": 50.0, "15_25x": 0.0, "lt_15x": 30.0, "cash": 20.0}
    )
    assert dur["pe_compression_pct"] == pytest.approx(40 * -5 / 40 + 10 * -5 / 80)
    assert dur["median_peg"] == pytest.approx(1.5)
    macro: dict[str, Any] = {
        "scenarios": [
            {"id": "oil_to_50", "title": "Oil to $50", "book_pct": -9.0, "modeled_weight_pct": 80.0,
             "detractors": [{"ticker": "AAA"}], "offsets": [{"ticker": "BBB", "book_pct": 0.5}]},
            {"id": "fed_cuts_50bps", "title": "Cuts", "book_pct": 1.0, "modeled_weight_pct": 80.0,
             "detractors": [], "offsets": []},
        ]
    }  # fmt: skip
    got = risk.stresses(rows, {"cash": 20.0}, dur, [], [], macro)
    by = {r["id"]: r for r in got["hybrid"]}
    assert set(by) == {"real_yield_plus_100bp", "pe_compression_5x", "oil_to_50"}
    # -(50 x 0.18 + 30 x 0.04); 20% cash covers its share: 0.2 x 10.2 / 0.8.
    assert by["real_yield_plus_100bp"]["book_pct"] == pytest.approx(-10.2)
    assert by["real_yield_plus_100bp"]["offset_pct"] == pytest.approx(2.55)
    assert by["oil_to_50"]["offset_pct"] == pytest.approx(0.5 + 0.2 * 9 / 0.8, abs=0.01)
    bare = risk.stresses(rows, {"cash": 0.0}, dur, [], [], {"scenarios": macro["scenarios"][:1]})
    assert bare["hybrid"][0]["id"] == "real_yield_plus_100bp" and bare["hybrid"][0]["blind_spot"]
    assert [r["blind_spot"] for r in bare["hybrid"]] == [True, True, False]


def test_clusters_use_overrides_cash_and_the_drawdown_proxy(
    store: KernelStore, tmp_path: Path
) -> None:
    store.ensure_issuer("AAA", list_type="portfolio")
    store.ensure_issuer("BBB", list_type="portfolio")
    _path(store, "AAA", [100.0, 120.0, 90.0, *([95.0] * 30)])  # max drawdown -25%
    _path(store, "BBB", [100.0] * 40)
    _weights(store, {"AAA": 0.3, "BBB": 0.3, "SGOV": 0.4})
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "failure_clusters.json").write_text(
        json.dumps({"BBB": {"cluster": "Owner Cluster", "driver": "shared buyer"}})
    )
    rows = portfolio.book(store, ON)["weights"]
    groups = {g["cluster"]: g for g in risk.clusters(store, rows, ON, tmp_path)}
    assert set(groups) == {"T-Bills & Liquidity", "Other Single-Name", "Owner Cluster"}
    assert groups["T-Bills & Liquidity"]["bear_nav_pct"] == 0.0
    assert groups["Other Single-Name"]["bear_nav_pct"] == pytest.approx(30 * -25 / 100)
    assert groups["Other Single-Name"]["basis"] == "2Y Max DD Proxy"
    assert groups["Owner Cluster"]["driver"] == "shared buyer"
    assert sum(g["weight_pct"] for g in groups.values()) == pytest.approx(100.0)
    forward = risk.stresses(
        rows,
        {"cash": 40.0},
        risk.duration(store, rows, ON),
        list(groups.values()),
        [],
        {"scenarios": []},
    )
    ids = {f["id"]: f["nav_pct"] for f in forward["forward"]}
    assert ids["all_bear_floor"] == pytest.approx(-7.5)  # BBB never fell: a 0% bear, not -20%
    assert ids["top_cluster_30"] == pytest.approx(-0.30 * 30.0)


def test_fit_bands_sector_weights_and_what_if_extras(store: KernelStore) -> None:
    rng = np.random.default_rng(11)
    for t in ("AAA", "BBB", "NEW"):
        price, prices = 50.0, list[float]()
        for _ in range(260):
            price *= math.exp(float(rng.normal(0.0005, 0.01)))
            prices.append(price)
        _path(store, t, prices)
    _weights(store, {"AAA": 0.6, "BBB": 0.4})
    day = "2026-11-20"
    store.add_series(
        [
            _row("book:sharpe", "BOOK", ON, 0.8, "weight"),
            _row("book:risk_free", "BOOK", ON, 0.04, "weight"),
            _row("book:sector:Retired", "BOOK", day, 0.5, "weight"),  # an older snapshot
            _row("book:sector:Technology", "BOOK", ON, 0.35, "weight"),
            _row("book:sector:Health Care", "BOOK", ON, 0.65, "weight"),
        ]
    )
    _multiples(store, "NEW", sector="Technology")
    held = portfolio.book(store, ON)
    assert risk.book_sectors(held) == {"Technology": 0.35, "Health Care": 0.65}
    fit = risk.fit(store, "NEW", ON)
    mult = {f["label"]: f["multiplier"] for f in fit["factors"]}
    assert mult["Sector fit"] == 0.88 and mult["Factor fit"] == 1.0 and fit["partial"]
    assert fit["fit"] == pytest.approx(math.prod(mult.values()))
    out = risk.what_if(store, "NEW", 0.10, ON, "pro_rata")
    assert out["sector_mix_after"]["Technology"] == pytest.approx(0.9 * 0.35 + 0.10)
    assert sum(out["sector_mix_after"].values()) == pytest.approx(1.0)
    assert "pro-rata" in out["funding"] and out["fit"]["ticker"] == "NEW"
    with pytest.raises(ValueError, match="funding"):
        risk.what_if(store, "NEW", 0.10, ON, "margin")


def test_portfolio_sync_stores_tracker_sector_weights(store: KernelStore) -> None:
    pages = {
        "/api/v1/portfolio/positions": {"snapshot_date": ON, "positions": [{"ticker": "AAA", "percent_of_portfolio": 100}]},
        "/api/v1/analytics/positioning": {"positioning": {"by_sector": [{"label": "Technology", "weight_pct": "62.5"}, {"label": None, "weight_pct": 1}]}},
        "/api/v1/analytics/risk": {},
    }  # fmt: skip
    portfolio.sync(store, today=dt.date(2026, 11, 29), get=lambda path: pages[path])
    assert risk.book_sectors(portfolio.book(store, ON)) == {"Technology": pytest.approx(0.625)}


def test_catalyst_priced_in_and_the_triage_queue(store: KernelStore) -> None:
    store.ensure_issuer("AAA", list_type="portfolio")
    soon = (dt.date.fromisoformat(ON) + dt.timedelta(days=12)).isoformat()
    _multiples(store, "AAA", next_earnings=soon, earnings_confirmed=True)
    assert risk.catalyst(store, "AAA", ON) == (12, "12d · Earn (conf)")
    assert risk.catalyst(store, "ZZZ", ON) is None
    run = {
        "detail_json": json.dumps(
            {"levers": [{"id": "g", "unit": "pct", "base_value": 0.10, "implied_value": 0.15}]}
        )
    }
    assert risk.priced_in(run) == "+5.0pp vs DCF (15.0% implied)"
    _weights(store, {"AAA": 0.2, "SGOV": 0.8})
    rows = portfolio.book(store, ON)["weights"]
    dur = risk.duration(store, rows, ON)
    holdings = risk.triage(store, rows, ON, root=None, share={}, dur=dur)
    assert [h["ticker"] for h in holdings] == ["AAA"]
    assert holdings[0]["reasons"] == ["Concentrated (20.0% LT)", "Catalyst 12d"]
    assert holdings[0]["verdict"] == "UNSCORED" and holdings[0]["gap_pp"] is None
    queue = risk.queue(holdings, [], rows, {"available": False}, store)
    assert [q["category"] for q in queue] == ["Concentration"]
    calm = risk.queue([], [], {}, {"available": False}, store)
    assert calm[0]["severity"] == "ok"


def test_tax_profile_path_sits_beside_the_thesis_root(tmp_path: Path) -> None:
    holdings = tmp_path / "micro_thesis" / "holdings"
    holdings.mkdir(parents=True)
    assert risk.tax_path(holdings) == tmp_path.resolve() / "data" / "tax_profile.json"
    missing = risk.tax_profile(holdings)
    assert missing["default"] and missing["source"] == "default rates: no data/tax_profile.json"
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "tax_profile.json").write_text(json.dumps({"state_rate": 0.0}))
    found = risk.tax_profile(holdings)
    assert not found["default"] and found["state_rate"] == 0.0
    other = tmp_path / "elsewhere.json"
    other.write_text(json.dumps({"state_rate": 0.05}))
    assert risk.tax_profile(holdings, other)["state_rate"] == 0.05
    ladder = risk.tax_ladder({"positions": []}, [], today=dt.date(2026, 11, 29), root=holdings)
    assert not ladder["profile_default"]
    bare = risk.tax_ladder({"positions": []}, [], today=dt.date(2026, 11, 29))
    assert bare["profile_default"] and "default rates: no data/tax_profile.json" in bare["profile"]


def test_rotation_reads_thesis_files_from_the_given_root(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.ensure_issuer("AAA", list_type="portfolio")
    _weights(store, {"AAA": 0.5})
    seen: list[Path] = []

    def get(ticker: str, root: Path = thesis.DEFAULT_ROOT) -> None:
        seen.append(root)

    def period(store: KernelStore, issuer_id: int) -> str:
        return "2026-09-30"

    def verdicts(*args: object) -> tuple[dict[str, str], list[str]]:
        return {}, []

    monkeypatch.setattr(ask, "latest_period", period)
    monkeypatch.setattr(artifacts, "stored_verdicts", verdicts)
    monkeypatch.setattr(thesis, "get", get)
    risk.rotation(store, portfolio.book(store, ON)["weights"], ON, tmp_path)
    assert seen == [tmp_path]
