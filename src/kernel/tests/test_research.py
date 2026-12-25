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

from kernel import artifacts, calc, loop, research, segments, valuation
from kernel.store import KernelStore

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
        g.startswith(f"product split for Q4 {FY26}: not stored for New")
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
    store.begin()
    issuer_id = store.issuer_id("ANNUAL")
    store.insert_rows(
        "documents",
        [
            {"id": i, "issuer_id": issuer_id, "kind": "sec_annual_report", "filed_at": day}
            for i, day in ((1, "2026-03-01"), (2, "2026-09-01"))
        ],
    )
    store.commit()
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
    assert research.segment_economics(store, "ANNUAL")["segments"][0]["period_type"] == "FY"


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
    assert research.PROMPT_VERSION == "kernel-research@5"
    text = loop.skill("research")
    spine = [
        "## The case in brief", "## How it makes money", "### Revenue segments and billing",
        "### Moat and switching-cost test", "## What the numbers say",
        "### Margin expansion bridge", "### Cash OpEx, SBC, and true free cash flow",
        "### Tapped out vs runway", "## What is in the price", "## Risks that matter",
        "## What to watch",
    ]  # fmt: skip
    shape = text[text.index("## Shape") :]
    places = [shape.index(f"`{heading}`") for heading in spine]
    assert places == sorted(places)
    for name in ("segment_economics", "margin_bridge", "accounting_breaks"):
        assert f"- `{name}`" in text
    for label in ("`Inference:`", "`Unverified hypothesis:`", "`Undisclosed:`"):
        assert label in text
