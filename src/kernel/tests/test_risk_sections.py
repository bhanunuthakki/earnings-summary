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

from kernel import (
    acquire,
    artifacts,
    ask,
    factors,
    geography,
    market,
    portfolio,
    risk,
    thesis,
    valuation,
)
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


def test_targets_compare_with_nav_and_the_offset_is_not_a_sector(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.ensure_issuer("MELI", list_type="portfolio")
    _weights(store, {"MELI": 0.1319, "SGOV": 0.8881})  # 102% of NAV long
    store.add_series(
        [
            _row("book:sector:Consumer Cyclical", "BOOK", ON, 0.1319, "weight"),
            _row("book:sector:Cash", "BOOK", ON, 0.8881, "weight"),
            _row("book:sector:Unclassified", "BOOK", ON, -0.02, "weight"),
        ]
    )
    _multiples(store, "NEW", sector="Technology")

    def targets(_store: KernelStore) -> dict[str, float]:
        return {"MELI": 15.0}

    monkeypatch.setattr(risk, "targets", targets)
    held = portfolio.book(store, ON)
    dur = risk.duration(store, held["weights"], ON)
    for rows in (held["weights"], portfolio.normalized_rows(held["weights"])):
        (meli,) = risk.triage(store, rows, ON, root=None, share={}, dur=dur)
        assert meli["gap_pp"] == pytest.approx(-1.81)  # 13.19% of NAV, not 12.93% of longs
        assert meli["nav_weight_pct"] == pytest.approx(13.19)
        assert meli["weight_pct"] == pytest.approx(13.19 / 1.02)
        assert "-1.8pp vs intent (NAV)" in meli["reasons"]

    sectors = risk.book_sectors(held)
    assert set(sectors) == {"Consumer Cyclical", "Cash"}
    assert sum(sectors.values()) == pytest.approx(1.0)  # shares of gross longs, as the weights
    out = risk.what_if(store, "NEW", 0.10, ON)
    assert sum(out["sector_mix_after"].values()) == pytest.approx(1.0)
    assert "Unclassified" not in out["sector_mix_after"]
    assert out["sector_offset"]["nav_pct"] == pytest.approx(-2.0)
    assert "short option and margin offset" in out["sector_offset"]["label"]
    assert "short option and margin offset" in portfolio.posture_label("book:sector:Unclassified")


def test_publisher_ratios_across_currencies_give_way_to_the_kernels(store: KernelStore) -> None:
    published = {
        "currency": "USD", "financialCurrency": "TWD", "forwardPE": 0.9, "trailingPE": 1.1,
        "pegRatio": 0.5, "priceToSalesTrailing12Months": 0.38, "enterpriseValue": 100.0,
        "freeCashflow": 50.0, "trailingAnnualDividendYield": 0.079, "revenueGrowth": 0.3,
        "sector": "Technology",
    }  # fmt: skip
    detail = risk.multiples_detail(published, "TSM")
    assert all(detail[k] is None for k in (*risk.STATEMENT_RATIOS, "peg_basis"))
    assert detail["reporting_currency"] == "TWD"
    assert detail["sector"] == "Technology" and detail["revenue_growth_pct"] == 30.0
    # issuers.json alone is enough, and so is the publisher's own statement currency.
    bare = {k: v for k, v in published.items() if "urrency" not in k}
    assert risk.multiples_detail(bare, "TSM")["price_to_sales"] is None
    assert risk.multiples_detail(published, "ZZZ")["price_to_sales"] is None
    home = risk.multiples_detail(published | {"financialCurrency": "USD"}, "ZZZ")
    assert home["price_to_sales"] == 0.38 and "reporting_currency" not in home

    for t in ("TSM", "NVO", "AAA"):
        store.ensure_issuer(t, list_type="portfolio")
        _multiples(store, t, forward_pe=6.0, price_to_sales=0.5, peg=0.3, sector="Technology")
    old = "2026-09-01"
    store.add_series(
        [
            _row("valuation:TSM:forward_pe", "TSM", ON, 28.0, "valuation"),
            _row("valuation:TSM:price_to_sales", "TSM", ON, 12.05, "valuation"),
            _row("valuation:NVO:forward_pe", "NVO", old, 11.0, "valuation"),  # too old to use
        ]
    )
    _weights(store, {"TSM": 0.5, "NVO": 0.3, "AAA": 0.2})
    dur = risk.duration(store, portfolio.book(store, ON)["weights"], ON)
    by = {r["ticker"]: r for r in dur["rows"]}
    assert (by["TSM"]["value"], by["TSM"]["price_to_sales"]) == (28.0, 12.05)
    assert by["TSM"]["peg"] is None and str(by["TSM"]["cite"]).count("[s:") == 3
    assert by["NVO"]["value"] is None and "DKK" in by["NVO"]["reason"]
    assert by["AAA"]["value"] == 6.0
    assert dur["tiers_pct"] == pytest.approx(
        {"gt_25x": 50.0, "15_25x": 0.0, "lt_15x": 20.0, "cash": 0.0}
    )


class _Source:
    def quote(self, ticker: str) -> dict[str, Any]:
        return {}

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        return []

    def bars(self, ticker: str, start: str) -> list[market.Bar]:
        return [market.Bar(ON, 300.0)]

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        return {}


def _no_macro(code: str, start: str) -> list[tuple[str, float]]:
    return []


def test_sync_stores_the_converted_multiple_of_a_foreign_reporter(store: KernelStore) -> None:
    _weights(store, {"TSM": 1.0})
    store.add_series(
        [
            _row("consensus:TSM:eps:2027-12-31", "TSM", ON, 480.0, "consensus")
            | {"currency": "TWD", "period_end": "2027-12-31"},
            _row("fx:TWDUSD", "FX", ON, 0.03125, "fx"),
        ]
    )

    def info(ticker: str) -> dict[str, Any]:
        return {"forwardPE": 0.9, "currency": "USD", "financialCurrency": "TWD"}

    risk.sync(store, _Source(), today=dt.date.fromisoformat(ON), fred=_no_macro, info=info)
    dur = risk.duration(store, portfolio.book(store, ON)["weights"], ON)
    # NT$480 is $15 a share: 300 / 15.
    assert dur["rows"][0]["forward_pe"] == pytest.approx(20.0)


def test_sync_keeps_a_foreign_reporter_through_an_empty_payload_and_a_failed_valuation(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _weights(store, {"NVO": 0.5, "TSM": 0.5})
    day = dt.date.fromisoformat(ON)
    earnings = dt.datetime(2027, 1, 14, tzinfo=dt.UTC)
    good = {"sector": "Technology", "earningsTimestampStart": earnings.timestamp()}

    def broken(_store: KernelStore, ticker: str, _as_of: dt.date) -> tuple[dict[str, Any], None]:
        if ticker == "NVO":
            raise ValueError(ticker)
        return {}, None

    def published(ticker: str) -> dict[str, Any]:
        return good

    def empty(ticker: str) -> dict[str, Any]:
        return {}

    with monkeypatch.context() as patch:
        patch.setattr(valuation, "trailing_pe", broken)
        out = risk.sync(store, _Source(), today=day, fred=_no_macro, info=published)
    assert out["failed"] == ["valuation:NVO:ValueError"]
    after = day + dt.timedelta(days=1)
    risk.sync(store, _Source(), today=after, fred=_no_macro, info=empty)
    for t in ("NVO", "TSM"):  # the failure cost neither name its row, nor did the empty payload
        (row,) = store.series(f"multiples:{t}", end=after.isoformat())
        detail = json.loads(row["detail_json"])
        assert (detail["sector"], detail["next_earnings"]) == ("Technology", "2027-01-14")


def test_factor_shifts_show_over_the_single_names_with_their_coverage(store: KernelStore) -> None:
    for t in ("AAA", "BBB", "NEW"):
        store.ensure_issuer(t, list_type="portfolio")
    ads, rates = "digital ad spend", "rates/duration"
    factors.edit(store, "AAA", ads, 0.5)
    factors.edit(store, "NEW", rates, 0.8)
    _weights(store, {"AAA": 0.3, "VTI": 0.6, "SGOV": 0.1})
    book = factors.book_vector(store)
    assert book["status"] == "full" and book["covered_weight_pct"] == pytest.approx(100.0)
    assert book["total_weight"] == pytest.approx(0.3)  # neither the fund nor cash
    out = risk.what_if(store, "NEW", 0.10, ON)
    # New cash dilutes 0.3 x 0.5 by a tenth and adds 0.10 x 0.8.
    assert dict(out["factor_shifts"]) == pytest.approx({rates: 0.08, ads: -0.015})
    assert out["factor_coverage"] == {
        "covered_weight_pct": pytest.approx(100.0),
        "status": "full",
    }
    swap = risk.what_if(store, "NEW", 0.10, ON, trim={"VTI": 0.10})
    assert dict(swap["factor_shifts"]) == pytest.approx({rates: 0.08, ads: 0.0})

    _weights(store, {"BBB": 0.1})  # a single name with no loadings
    part = risk.what_if(store, "NEW", 0.10, ON)
    assert part["factor_shifts"] and part["factor_coverage"]["status"] == "partial"
    assert part["factor_coverage"]["covered_weight_pct"] == pytest.approx(75.0)
    assert any("cover 75.0% of the single-name weight" in d for d in part["degraded"])
    assert factors.book_vector(store, {})["status"] == "unavailable"


def test_a_scenario_cannot_lose_more_than_the_share(store: KernelStore) -> None:
    for t, bear in (("ON", -1.09), ("MELI", -5.0)):
        store.ensure_issuer(t, list_type="portfolio")
        scenarios = {
            k: {"value_per_share": v} for k, v in (("bear", bear), ("base", 40.0), ("bull", 80.0))
        }
        weights = {"bear": 0.25, "base": 0.5, "bull": 0.25}
        store.add_series(
            [
                _row(f"price:{t}", t, ON, 50.0),
                _row(f"dcf:{t}:fcff", t, ON, 40.0, "dcf", {"scenarios": scenarios, "weights": weights}),
            ]
        )  # fmt: skip
    got = risk.upside(store, "ON", ON)
    assert got is not None and got["bear_pct"] == -100.0
    # 0.25 x -100% + 0.5 x -20% + 0.25 x +60%
    assert got["expected_pct"] == pytest.approx(-20.0) and got["base_pct"] == pytest.approx(-20.0)
    stress = portfolio.latam_stress(store, {"MELI": 0.5, "SGOV": 0.5}, ON)
    assert stress is not None and stress["book_return_pct"] == pytest.approx(-50.0)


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
