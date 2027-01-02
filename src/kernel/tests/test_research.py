"""The research brief's calculated evidence: segment economics, the margin bridge and breaks.
Every calculated figure must pass the gate on its own cite. No network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, calc, dcf, facts, loop, research, segments, valuation
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

DAY = dt.date(2026, 12, 24)
FY24, FY25, FY26 = (f"{year}-01-31" for year in (2024, 2025, 2026))
Q_PRIOR, Q_NOW = "2025-10-31", "2026-10-31"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _add(
    store: KernelStore,
    ticker: str,
    rows: Mapping[tuple[str, str, str], float],
    dims: Mapping[str, str] | None = None,
    unit: str = "USD",
    document_id: int | None = None,
) -> None:
    """Reported facts: (metric, period end, period type) -> value."""
    store.begin()
    issuer_id = store.ensure_issuer(ticker)
    store.ensure_metrics(
        [{"key": k, "family": "financial", "label": k.split(":")[-1]} for k, _, _ in rows]
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": issuer_id,
                "metric_key": metric,
                "period_end": end,
                "period_type": kind,
                "dims_json": json.dumps(dims or {}),
                "value": value,
                "unit": unit,
                "currency": unit if unit == "USD" else None,
                "kind": "reported",
                "document_id": document_id,
                "status": "admitted",
            }
            for (metric, end, kind), value in rows.items()
        ],
    )
    store.commit()


def _filings(store: KernelStore, ticker: str, *filed: str) -> None:
    """Filings 1, 2, ... of the issuer, filed on these days."""
    store.begin()
    every = {"issuer_id": store.issuer_id(ticker), "kind": "sec_annual_report"}
    store.insert_rows(
        "documents", [every | {"id": i, "filed_at": day} for i, day in enumerate(filed, 1)]
    )
    store.commit()


def _software(store: KernelStore) -> None:
    """A software company: three fiscal years and a quarter with its year-earlier quarter. No
    acquisitions line, and no stock-based compensation in the latest quarter."""
    years = {
        "fin:revenue": (2_000e6, 2_400e6, 3_000e6),
        "fin:gross_profit": (1_400e6, 1_740e6, 2_250e6),
        "fin:research_and_development": (600e6, 660e6, 750e6),
        "fin:sga": (500e6, 540e6, 600e6),
        "fin:operating_income": (300e6, 540e6, 900e6),
        "fin:stock_based_compensation": (400e6, 420e6, 450e6),
        "fin:net_cash_from_operating": (800e6, 1_000e6, 1_300e6),
        "fin:capital_expenditure": (-20e6, -25e6, -40e6),
    }
    _add(
        store,
        "SOFT",
        {
            (metric, end, "FY"): value
            for metric, values in years.items()
            for end, value in zip((FY24, FY25, FY26), values, strict=True)
        }
        | {
            ("fin:revenue", Q_PRIOR, "Q3"): 800e6,
            ("fin:revenue", Q_NOW, "Q3"): 1_000e6,
            ("fin:operating_income", Q_PRIOR, "Q3"): 200e6,
            ("fin:operating_income", Q_NOW, "Q3"): 300e6,
            ("fin:stock_based_compensation", Q_PRIOR, "Q3"): 110e6,
        },
    )
    for name, before, now in (("Subscription", 680e6, 860e6), ("Services", 120e6, 140e6)):
        _add(
            store,
            "SOFT",
            {(segments.REVENUE, Q_PRIOR, "Q3"): before, (segments.REVENUE, Q_NOW, "Q3"): now},
            {"product": name},
        )
    _add(store, "SOFT", {(segments.REVENUE, Q_NOW, "Q3"): 1_000e6}, {"segment": "Reportable"})
    _add(store, "SOFT", {(segments.OPERATING, Q_NOW, "Q3"): 430e6}, {"product": "Subscription"})


def _break(store: KernelStore, axis: str, end: str) -> None:
    store.begin()
    store.ensure_metrics(segments.METRIC_ROWS)
    store.insert_one(
        "facts",
        {
            "issuer_id": store.issuer_id("SOFT"),
            "metric_key": segments.BREAK,
            "period_end": end,
            "period_type": "Q3",
            "dims_json": json.dumps({"axis": axis, "metric": segments.REVENUE}),
            "text_value": json.dumps({"kind": "recast", "before": ["Services"], "after": []}),
            "kind": "derived",
            "status": "admitted",
        },
    )
    store.commit()


def _by_name(economics: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in economics["segments"]}


def _passes(store: KernelStore, sentence: str) -> bool:
    return artifacts.check(store, sentence, require_case=False)[0] == []


def test_segment_economics_gives_cited_shares_growth_and_stated_gaps(store: KernelStore) -> None:
    _software(store)
    economics = research.segment_economics(store, "SOFT")
    rows = _by_name(economics)
    assert list(rows) == ["Subscription", "Services"]  # largest first; the total is no segment
    sub, services = rows["Subscription"], rows["Services"]
    assert sub["share_pct"] == pytest.approx(86.0) and services["share_pct"] == pytest.approx(14.0)
    assert sub["yoy_pct"] == pytest.approx(26.4706, abs=1e-4)
    assert sub["operating_margin_pct"] == pytest.approx(50.0)
    assert "gross_margin_pct" not in sub and "operating_margin_pct" not in services
    gaps = economics["undisclosed"]
    assert any("gross_margin_pct" in g and "Subscription, Services" in g for g in gaps)
    assert any("operating_margin_pct" in g and "Subscription" not in g for g in gaps)
    # The gate takes the share on its own cite, and refuses it on the amount behind it.
    assert _passes(store, f"Subscription was 86% of revenue {sub['share_cite']}.")
    assert not _passes(store, f"Subscription was 86% of revenue {sub['cite']}.")
    assert research.segment_economics(store, "SOFT") == economics


def test_a_segment_break_withholds_growth_on_its_own_axis_only(store: KernelStore) -> None:
    _software(store)
    _break(store, "geography", Q_NOW)
    before = _by_name(research.segment_economics(store, "SOFT")).values()
    withheld = {row["yoy_cite"] for row in before}
    assert len(withheld) == 2 and all(row["yoy_pct"] is not None for row in before)
    _break(store, "product", Q_NOW)
    rows = _by_name(research.segment_economics(store, "SOFT"))
    for row in rows.values():
        assert row["yoy_pct"] is None and "yoy_cite" not in row
        assert (
            row["yoy_note"].startswith("not comparable: segment break") and "[f:" in row["yoy_note"]
        )
        assert row["share_pct"] is not None
    bundle = research.evidence(store, "SOFT", DAY)
    assert {b["type"] for b in bundle["accounting_breaks"]} == {segments.BREAK}
    # The growth stored before the break is still an admitted fact; the writer never sees it.
    assert not any(cite in json.dumps(bundle) for cite in withheld)


def test_a_partial_fourth_quarter_gives_way_to_the_full_year(store: KernelStore) -> None:
    _add(store, "SOFT", {("fin:revenue", FY26, "FY"): 100e6, ("fin:revenue", FY26, "Q4"): 30e6})
    _add(
        store,
        "SOFT",
        {(segments.REVENUE, FY26, "FY"): 60e6, (segments.REVENUE, FY26, "Q4"): 20e6},
        {"product": "Core"},
    )
    assert _by_name(research.segment_economics(store, "SOFT"))["Core"]["period_type"] == "Q4"
    _add(store, "SOFT", {(segments.REVENUE, FY26, "FY"): 40e6}, {"product": "New"})
    economics = research.segment_economics(store, "SOFT")
    assert {n: (r["period_type"], r["share_pct"]) for n, r in _by_name(economics).items()} == {
        "Core": ("FY", pytest.approx(60.0)),
        "New": ("FY", pytest.approx(40.0)),
    }
    assert any(
        g.startswith(f"product split for Q4 {FY26}: unavailable for New")
        for g in economics["undisclosed"]
    )


def test_overlapping_lines_are_marked_and_a_slash_in_a_name_is_read(store: KernelStore) -> None:
    _software(store)
    assert not any("share_note" in r for r in research.segment_economics(store, "SOFT")["segments"])
    _add(store, "SOFT", {(segments.REVENUE, Q_NOW, "Q3"): 300e6}, {"product": "Data/AI"})
    rows = _by_name(research.segment_economics(store, "SOFT"))
    assert rows["Data/AI"]["share_pct"] == pytest.approx(30.0)  # a part of Subscription
    assert all("never add them" in row["share_note"] for row in rows.values())


def test_segment_economics_falls_back_to_the_year_and_the_newest_filing(store: KernelStore) -> None:
    _add(store, "ANNUAL", {("fin:revenue", FY26, "FY"): 100e6})
    _filings(store, "ANNUAL", "2026-03-01", "2026-09-01")
    for name, value, filing in (("Old", 100e6, 1), ("Brazil", 80e6, 2), ("Mexico", 20e6, 2)):
        line = {(segments.REVENUE, FY26, "FY"): value}
        _add(store, "ANNUAL", line, {"geography": name}, document_id=filing)
    economics = research.segment_economics(store, "ANNUAL")
    assert {n: r["share_pct"] for n, r in _by_name(economics).items()} == {
        "Brazil": pytest.approx(80.0),
        "Mexico": pytest.approx(20.0),
    }
    assert (
        economics["segments"][0]["yoy_pct"] is None and "yoy_note" not in economics["segments"][0]
    )
    assert economics["segments"][0]["period_type"] == "FY"
    assert any(f"FY {FY26}: Old left out" in g for g in economics["undisclosed"])


def test_an_owner_pick_of_an_older_filing_keeps_the_line(store: KernelStore) -> None:
    _add(store, "ANNUAL", {("fin:revenue", FY26, "FY"): 100e6})
    _filings(store, "ANNUAL", "2026-03-01", "2026-09-01")
    for name, first, second in (("Brazil", 75e6, 80e6), ("Mexico", 25e6, 20e6)):
        for filing, value in ((1, first), (2, second)):
            line = {(segments.REVENUE, FY26, "FY"): value}
            _add(store, "ANNUAL", line, {"geography": name}, document_id=filing)
    found = facts.get(store, "ANNUAL", [segments.REVENUE]).facts
    (brazil,) = [f for f in found if "Brazil" in f.dims]
    facts.override(store, brazil.alternates[0].fact_id, "pick", "the first filing is right")
    economics = research.segment_economics(store, "ANNUAL")
    values = {name: row["value"] for name, row in _by_name(economics).items()}
    assert values == {"Brazil": 75e6, "Mexico": 20e6}
    assert not any("left out" in g for g in economics["undisclosed"])


def _derived_fourth_quarters(store: KernelStore) -> None:
    """Two years whose fourth quarters exist only as the year less nine months."""
    _add(
        store,
        "SPLIT",
        {
            ("fin:revenue", "2024-12-31", "Q4"): 100e6,
            ("fin:revenue", "2024-12-31", "FY"): 400e6,
            ("fin:revenue", "2025-12-31", "Q4"): 150e6,
            ("fin:revenue", "2025-12-31", "FY"): 600e6,
        },
    )
    _filings(store, "SPLIT", "2024-10-30", "2025-02-10", "2025-10-30", "2026-02-10", "2026-06-01")
    spans = (
        ("2024-09-30", "9M", 300e6),
        ("2024-12-31", "FY", 400e6),
        ("2025-09-30", "9M", 450e6),
        ("2025-12-31", "FY", 600e6),
    )
    for name, part in (("Core", 0.6), ("Other", 0.4)):
        for filing, (end, kind, total) in enumerate(spans, 1):
            line = {(segments.REVENUE, end, kind): total * part}
            _add(store, "SPLIT", line, {"product": name}, document_id=filing)
    assert segments.derive(store, store.ensure_issuer("SPLIT")) == 4
    store.commit()


def _core(store: KernelStore, end: str, kind: str) -> int:
    found = facts.get(store, "SPLIT", [segments.REVENUE], periods=[end], period_type=kind).facts
    return next(f.fact_id for f in found if "Core" in f.dims)


@pytest.mark.parametrize("how", ["rejected", "restated"])
def test_a_derived_quarter_the_reader_withholds_is_not_cited(store: KernelStore, how: str) -> None:
    _derived_fourth_quarters(store)
    quarter = _by_name(research.segment_economics(store, "SPLIT"))["Core"]
    assert quarter["cite"] == f"[f:{_core(store, '2025-12-31', 'Q4')}]"
    assert (quarter["period_type"], quarter["yoy_pct"]) == ("Q4", pytest.approx(50.0))
    if how == "rejected":
        facts.override(store, _core(store, "2025-09-30", "9M"), "reject", "misread table")
    else:
        line = {(segments.REVENUE, "2025-09-30", "9M"): 240e6}
        _add(store, "SPLIT", line, {"product": "Core"}, document_id=5)
    economics = research.segment_economics(store, "SPLIT")
    assert quarter["cite"] not in json.dumps(economics)
    assert {n: r["period_type"] for n, r in _by_name(economics).items()} == {
        "Core": "FY",
        "Other": "FY",
    }
    withheld = "product split for Q4 2025-12-31: withheld for Core;"
    assert any(g.startswith(withheld) for g in economics["undisclosed"])


def test_growth_on_a_withheld_year_earlier_quarter_is_a_gap(store: KernelStore) -> None:
    _derived_fourth_quarters(store)
    facts.override(store, _core(store, "2024-09-30", "9M"), "reject", "misread table")
    economics = research.segment_economics(store, "SPLIT")
    rows, gaps = _by_name(economics), economics["undisclosed"]
    assert (rows["Core"]["period_type"], rows["Core"]["yoy_pct"]) == ("Q4", None)
    assert rows["Other"]["yoy_pct"] == pytest.approx(50.0)
    assert any(g.startswith("product split for Q4 2024-12-31: withheld for Core;") for g in gaps)
    assert any(g.startswith("product yoy_pct: none for Core (Q4") for g in gaps)


def test_a_split_no_longer_given_is_not_shown_as_current(store: KernelStore) -> None:
    _software(store)
    _add(store, "SOFT", {(segments.REVENUE, FY25, "FY"): 900e6}, {"geography": "Europe"})
    economics = research.segment_economics(store, "SOFT")
    assert "Europe" not in _by_name(economics)
    left_out = f"geography split: last stored for {FY25}"
    assert any(g.startswith(left_out) for g in economics["undisclosed"])
    # An area split given once a year stays current until the next year is due.
    _add(store, "SOFT", {(segments.REVENUE, FY26, "FY"): 990e6}, {"geography": "Europe"})
    assert _by_name(research.segment_economics(store, "SOFT"))["Europe"]["period_end"] == FY26


def test_a_semicolon_in_a_name_keeps_the_amount_and_states_the_gap(store: KernelStore) -> None:
    _software(store)
    _add(store, "SOFT", {(segments.REVENUE, Q_NOW, "Q3"): 50e6}, {"product": "Sales; Marketing"})
    economics = research.segment_economics(store, "SOFT")
    row = _by_name(economics)["Sales; Marketing"]
    assert row["value"] == 50e6 and row["share_pct"] is None
    gap = "product share_pct: none for Sales; Marketing"
    assert any(g.startswith(gap) for g in economics["undisclosed"])


def test_margin_bridge_adds_up_and_names_each_gap(store: KernelStore) -> None:
    _software(store)
    bridge = research.margin_bridge(store, "SOFT")
    annual = bridge["annual"]
    assert (annual["from"], annual["to"]) == (FY24, FY26) and len(annual["periods"]) == 3
    bps = {name: cell["value"] for name, cell in annual["delta_bps"].items()}
    assert bps == {
        "gross_margin_pct": pytest.approx(500.0),  # 70% -> 75%
        "research_and_development_pct": pytest.approx(-500.0),  # 30% -> 25%
        "sga_pct": pytest.approx(-500.0),  # 25% -> 20%
        "other_opex_pct": pytest.approx(-500.0),
        "operating_margin_pct": pytest.approx(1500.0),  # 15% -> 30%
        "sbc_pct": pytest.approx(-500.0),  # 20% -> 15%
        "headline_fcf_margin_pct": pytest.approx(300.0),  # 39% -> 42%
        "post_sbc_fcf_margin_pct": pytest.approx(800.0),  # 19% -> 27%
    }
    assert bps["operating_margin_pct"] == pytest.approx(
        bps["gross_margin_pct"] - bps["research_and_development_pct"] - bps["other_opex_pct"]
    )
    last = annual["periods"][-1]
    assert last["pct_of_revenue"]["sbc_pct"]["value"] == pytest.approx(15.0)
    assert last["cash"]["headline_fcf"]["value"] == pytest.approx(1_260e6)
    assert last["cash"]["post_sbc_fcf"]["value"] == pytest.approx(810e6)
    assert all(re.fullmatch(r"\[f:\d+\]", cell["cite"]) for cell in last["reported"].values())
    change = annual["delta_bps"]["operating_margin_pct"]
    assert _passes(store, f"The operating margin rose 1,500 bps {change['cite']}.")
    free = last["cash"]["post_sbc_fcf"]
    assert _passes(store, f"Free cash flow after stock pay was $810 million {free['cite']}.")

    quarter = bridge["latest_quarter"]
    assert quarter["delta_bps"]["operating_margin_pct"]["value"] == pytest.approx(500.0)
    now = quarter["periods"][-1]  # what is absent has no cell; it is never a zero
    assert "sbc_pct" not in now["pct_of_revenue"] and "sbc_pct" not in quarter["delta_bps"]
    assert now["cash"] == {} and "acquisitions_net" not in last["reported"]
    gaps = bridge["gaps"]
    assert [g for g in gaps if g.startswith("stock_based_compensation")] == [
        f"stock_based_compensation: not stored for Q3 {Q_NOW}; unavailable, not zero"
    ]
    assert any(g.startswith("acquisitions_net: not stored for FY") for g in gaps)
    assert any(g.startswith("sales and marketing vs general and administrative") for g in gaps)
    assert "lender" not in bridge


def test_a_capital_outlay_stored_as_a_positive_figure_is_still_spent(store: KernelStore) -> None:
    _add(
        store,
        "SOFT",
        {
            ("fin:revenue", FY26, "FY"): 100e6,
            ("fin:net_cash_from_operating", FY26, "FY"): 30e6,
            ("fin:capital_expenditure", FY26, "FY"): 10e6,
        },
    )
    (year,) = research.margin_bridge(store, "SOFT")["annual"]["periods"]
    assert year["cash"]["headline_fcf"]["value"] == pytest.approx(20e6)


def test_a_lender_gets_credit_lines_and_no_free_cash_flow(store: KernelStore) -> None:
    ends = ("2025-09-30", "2026-09-30")
    _add(
        store,
        "LEND",
        {("fin:revenue", end, "Q3"): v for end, v in zip(ends, (3_000e6, 4_000e6), strict=True)}
        | {("fin:net_cash_from_operating", ends[1], "Q3"): 900e6},
    )
    kpis = {
        "risk_adjusted_nim": (9.2, 10.5),
        "npl_15_90": (4.4, 4.9),
        "npl_90": (6.8, 7.3),
        "roe": (30.0, 32.0),
        "capital_adequacy_ratio": (14.0, 15.7),
    }
    _add(
        store,
        "LEND",
        {
            (f"kpi:LEND:{name}", end, "Q3"): value
            for name, values in kpis.items()
            for end, value in zip(ends, values, strict=True)
        },
        unit="percent",
    )
    bridge = research.margin_bridge(store, "LEND")
    lines = bridge["lender"]
    assert {name: line["value"] for name, line in lines.items()} == {
        "risk_adjusted_nim": 10.5, "npl_15_90d": 4.9, "npl_90d": 7.3, "roe": 32.0, "car": 15.7,
    }  # fmt: skip
    nim = lines["risk_adjusted_nim"]
    assert nim["year_ago"]["value"] == 9.2 and nim["delta_bps"]["value"] == pytest.approx(130.0)
    assert _passes(store, f"Risk-adjusted NIM rose 130 bps {nim['delta_bps']['cite']}.")
    for period in bridge["latest_quarter"]["periods"]:
        assert period["cash"] == {} and "capital_expenditure" not in period["reported"]
        assert not any("fcf" in name for name in period["pct_of_revenue"])
    assert any(g.startswith("fcf_not_applicable_lender") for g in bridge["gaps"])
    assert not any(g.startswith("capital_expenditure") for g in bridge["gaps"])


def test_a_bank_known_only_by_its_sector_gets_no_free_cash_flow(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _software(store)
    year = research.margin_bridge(store, "SOFT")["annual"]["periods"][-1]
    calculated = calc.derive(store, "SOFT", "fcf_margin@1", FY26, "FY")
    assert year["cash"] and not isinstance(calculated, calc.Failure)
    assert f"[f:{calculated[0]}]" in json.dumps(research.evidence(store, "SOFT", DAY)["financials"])
    store.insert_one(
        "series",
        {
            "series_key": "multiples:SOFT",
            "ticker": "SOFT",
            "kind": "valuation",
            "observed_on": "2026-12-23",
            "publisher": "synthetic",
            "captured_at": "2026-12-23T00:00:00",
            "detail_json": json.dumps({"sector": "Financial Services"}),
        },
    )
    store.commit()
    priced = valuation.Valuation("SOFT", DAY.isoformat())
    priced.rows["fcf_yield"] = store.series("multiples:SOFT", latest_only=True)[0]

    def compute(*_: object) -> valuation.Valuation:
        return priced

    monkeypatch.setattr(valuation, "compute", compute)
    bundle = research.evidence(store, "SOFT", DAY)  # free cash flow stored earlier stays hidden
    assert bundle["margin_bridge"]["lender"] == {}
    assert all(not p["cash"] for p in bundle["margin_bridge"]["annual"]["periods"])
    assert any(g.startswith("fcf_not_applicable_lender") for g in bundle["margin_bridge"]["gaps"])
    assert not any("fcf" in f["metric"] for f in bundle["financials"])
    assert bundle["valuation"] == {}
    assert bundle["valuation_gaps"] == ["FCF yield: not_meaningful_for_a_lender"]


def test_evidence_keeps_its_keys_and_is_the_same_on_a_second_read(store: KernelStore) -> None:
    _software(store)
    first = research.evidence(store, "SOFT", DAY)
    assert {
        "ticker", "as_of", "sources", "sections", "financials", "valuation", "valuation_gaps",
        "segment_economics", "margin_bridge",
    } <= set(first)  # fmt: skip
    assert "accounting_breaks" not in first  # absent rather than empty
    assert research.evidence(store, "SOFT", DAY) == first  # an unchanged issuer is reused


def test_the_owner_dcf_reaches_the_writer_as_cited_assumptions(store: KernelStore) -> None:
    _software(store)
    assert "owner_dcf_drivers" not in research.evidence(store, "SOFT", DAY)  # absent, not empty
    run = dcf.save(
        store, "SOFT", "fcff", synthetic.FCFF, on="2026-11-20", source={"kind": "test"}
    )  # fmt: skip
    owned = research.evidence(store, "SOFT", DAY)["owner_dcf_drivers"]
    assert owned["cite"] == f"[s:{run['id']}]" and owned["set_on"] == "2026-11-20"
    assert owned["last_year"] == "Year-10"
    held = {row.pop("driver"): row for row in owned["assumptions"]}
    assert held["Revenue growth, Core"] == {
        "near_term": "12.0%",
        "in_last_year": "4.0%",
    }
    assert "Discount rate (WACC)" in held and set(owned["fair_value_per_share"]) == {
        "bear", "base", "bull",
    }  # fmt: skip
    summary = [owned[k] for k in ("wacc", "exit_multiple", "implied_perpetual_growth")]
    assert summary[1] == "14.0x" and "cost_of_equity" not in owned
    assert owned["stale_vs_latest_quarter"] is False  # set after the October quarter ended
    # Each figure the writer is handed passes the gate on the one cite.
    for figure in re.findall(
        r"\$?[\d.]+(?:%|x)?", json.dumps([held, summary, owned["fair_value_per_share"]])
    ):
        assert _passes(store, f"The owner's model assumes {figure} {owned['cite']}."), figure
    before = dt.date(2026, 11, 19)
    assert research.evidence(store, "SOFT", before).get("owner_dcf_drivers") is None
    dcf.save(store, "SOFT", "fcff", synthetic.FCFF, on="2026-10-01", source={"kind": "test"})
    old = research.evidence(store, "SOFT", before)["owner_dcf_drivers"]
    assert old["set_on"] == "2026-10-01" and old["stale_vs_latest_quarter"] is True


def test_an_issuer_with_no_figures_states_gaps(store: KernelStore) -> None:
    store.ensure_issuer("BARE")
    store.commit()
    assert research.segment_economics(store, "BARE") == {
        "segments": [],
        "undisclosed": ["segment revenue: not stored"],
    }
    bridge = research.margin_bridge(store, "BARE")
    assert "annual" not in bridge and "annual: no revenue stored" in bridge["gaps"]


def test_the_skill_carries_the_reading_spine_and_the_evidence_blocks() -> None:
    assert research.PROMPT_VERSION == "kernel-research@13"
    text = loop.skill("research")
    spine = [
        "## The case in brief", "## How it makes money", "### Revenue segments and billing",
        "### Moat and switching-cost test", "## What the numbers say",
        "### Margin expansion bridge", "### Cash OpEx, SBC, and true free cash flow",
        "### Tapped out vs runway", "## What is in the price", "## Forward scenarios",
        "## Risks that matter", "## What to watch",
    ]  # fmt: skip
    shape = text[text.index("## Shape") :]
    places = [shape.index(f"`{heading}`") for heading in spine]
    assert places == sorted(places)
    blocks = ("segment_economics", "margin_bridge", "accounting_breaks", "owner_dcf_drivers")
    for name in (*blocks, "later_announcements"):
        assert f"- `{name}`" in text
    for label in ("`Inference:`", "`Unverified hypothesis:`", "`Undisclosed:`"):
        assert label in text


def test_evidence_places_valuation_before_sections(store: KernelStore) -> None:
    store.begin()
    store.ensure_issuer("ACME")
    store.commit()
    keys = list(research.evidence(store, "ACME", dt.date(2026, 12, 26)).keys())
    assert keys.index("valuation") < keys.index("sections")
    assert keys.index("valuation_gaps") < keys.index("sections")


def test_research_carries_forward_readout_facts_and_marks_superseded(store: KernelStore) -> None:
    store.begin()
    issuer_id = store.ensure_issuer("CARRY")
    store.ensure_metrics(
        [
            {"key": "kpi:retention", "family": "kpi", "label": "Net Retention", "issuer_id": None},
            {"key": "kpi:backlog", "family": "kpi", "label": "Backlog", "issuer_id": None},
        ]
    )
    doc_old = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "source": "sec_8k",
            "kind": "press_release",
            "period_end": "2026-09-30",
            "filed_at": "2026-10-20",
            "fetched_at": "2026-10-20T12:00:00Z",
            "sha256": "carry-old",
        },
    )
    doc_fix = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "source": "sec_edgar",
            "kind": "sec_10q",
            "period_end": "2026-09-30",
            "filed_at": "2026-11-10",
            "fetched_at": "2026-11-10T12:00:00Z",
            "sha256": "carry-fix",
        },
    )
    # Retention fact from an older quarter (outside research's narrow default window).
    f_old_kpi = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "document_id": doc_old,
            "metric_key": "kpi:retention",
            "period_end": "2020-09-30",
            "period_type": "Q3",
            "value": 118.5,
            "unit": "percent",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    # Backlog fact superseded by a different value in the 10-Q.
    f_backlog_old = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "document_id": doc_old,
            "metric_key": "kpi:backlog",
            "period_end": "2026-09-30",
            "period_type": "Q3",
            "value": 500.0e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    f_backlog_new = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "document_id": doc_fix,
            "metric_key": "kpi:backlog",
            "period_end": "2026-09-30",
            "period_type": "Q3",
            "value": 540.0e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    other_id = store.ensure_issuer("OTHER")
    doc_other = store.insert_one(
        "documents",
        {
            "issuer_id": other_id,
            "source": "sec_8k",
            "kind": "press_release",
            "period_end": "2026-09-30",
            "filed_at": "2026-10-20",
            "fetched_at": "2026-10-20T12:00:00Z",
            "sha256": "other-doc",
        },
    )
    p_foreign = store.insert_one(
        "passages",
        {
            "document_id": doc_other,
            "locator_json": "{}",
            "kind": "paragraph",
            "text": "Other issuer quote.",
        },
    )
    p_unseen = store.insert_one(
        "passages",
        {
            "document_id": doc_old,
            "locator_json": "{}",
            "kind": "paragraph",
            "text": "Press release passage not in research sections.",
        },
    )
    store.insert_one(
        "artifacts",
        {
            "issuer_id": issuer_id,
            "kind": "post_earnings_readout",
            "period_end": "2026-09-30",
            "body_md": (
                f"## What changed\n\n"
                f"Historical net retention reached 118.5% [f:{f_old_kpi}] (signed +118.5% [f:{f_old_kpi}]).\n\n"
                f"Grouped backlog cite $500.0 million [f:{f_old_kpi}, f:{f_backlog_old}].\n\n"
                f"Foreign passage [p:{p_foreign}] must drop.\n\n"
                f"Out-of-bundle passage [p:{p_unseen}] must drop."
            ),
            "citations_json": "[]",
            "input_sha256": "carry-ro-1",
            "verification": "passed",
            "created_at": "2026-10-25T00:00:00+00:00",
        },
    )
    store.commit()

    bundle = research.evidence(store, "CARRY", dt.date(2026, 12, 1))
    notes = bundle.get("latest_readout_notes")
    assert notes is not None
    excerpt = notes["excerpt"]
    # Valid fact outside default window was kept AND folded cleanly where safe,
    # while +118.5% was NOT folded into warped +{f:id}.
    assert f"Historical net retention reached {{f:{f_old_kpi}}}" in excerpt
    assert f"(signed +118.5% [f:{f_old_kpi}])" in excerpt
    assert f"+{{f:{f_old_kpi}}}" not in excerpt
    # Grouped superseded cite is annotated OUTSIDE the brackets naming the old ID.
    assert (
        f"[f:{f_old_kpi}, f:{f_backlog_old}] ([f:{f_backlog_old}] superseded by {{f:{f_backlog_new}}})"
        in excerpt
    )
    # Foreign and out-of-bundle passages were dropped.
    assert "Foreign passage" not in excerpt
    assert "Out-of-bundle passage" not in excerpt
    # Direct helper call without allowed_pids still drops foreign issuer passages.
    direct, _ = research._latest_readout_notes(  # pyright: ignore[reportPrivateUsage]
        store, issuer_id, dt.date(2026, 12, 1)
    )
    assert direct is not None and "Foreign passage" not in direct["excerpt"]
    # Both carried valid fact and replacement fact are in bundle["financials"].
    fin_cites = {row["cite"] for row in bundle["financials"]}
    assert f"[f:{f_old_kpi}]" in fin_cites
    assert f"[f:{f_backlog_new}]" in fin_cites
