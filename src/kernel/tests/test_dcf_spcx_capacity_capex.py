"""SPCX Tier-A ``driver:capacity_capex`` spec, peers, bounds, and synthetic remodel tests.

Every numeric input in this module is made up for the test: it is no view on the company.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    dcf,
    dcf_archetypes,
    dcf_check,
    dcf_drivers,
    dcf_tier,
    dcf_workspace,
    valuation,
)
from kernel.tests import dcf_sheet_kit as kit


def synthetic_capacity_capex_inputs() -> dict[str, Any]:
    """Made-up round-number ``driver:capacity_capex`` fixture; not a view on the company.

    Models a three-segment infrastructure buildout (10,000M shares, $30,000M debt, $70,000M cash),
    CapEx fading from 100% of revenue in Y1 to 20% steady-state in Y10, per-case terminal RONIC
    (Bear 20% / Base 35% / Bull 45%), and discrete EV/EBITDA exit multiples (Y5 14.0x / Y10 11.5x
    base; Y5 9.0x / Y10 8.5x bear; Y5 17.0x / Y10 13.5x bull).
    """
    inputs: dict[str, Any] = {
        "valuation_date": dt.date(2027, 1, 1).toordinal(),
        "balance_date": dt.date(2026, 12, 31).toordinal(),
        "fiscal_year_end": dt.date(2027, 12, 31).toordinal(),
        "price": 130.0,
        "company_class": "growth",
        "overlay": 0,
        "diluted_shares_m": 10_000.0,
        "basic_shares_m": 10_000.0,
        "cash_m": 70_000.0,
        "total_debt_m": 30_000.0,
        "cost_of_debt": 0.06,
        "fixed_interest_m": 1_800.0,
        "open:seg_a_revenue_m": 20_000.0,
        "open:seg_b_revenue_m": 15_000.0,
        "open:seg_c_revenue_m": 5_000.0,
        "open:revenue_m": 40_000.0,
        "open:ppe_m": 100_000.0,
        "open:receivables_m": 4_000.0,
        "open:deferred_revenue_m": 4_500.0,
        "open:payables_m": 4_500.0,
        "risk_free_rate": 0.04,
        "equity_risk_premium": 0.045,
        "beta": 1.3,
        "long_run_tax_rate": 0.21,
        "tax_rate:1": 0.10,
        "tax_rate:2": 0.15,
        "tax_rate:3": 0.18,
        "tax_rate:4": 0.20,
        "tax_rate:5": 0.21,
        "tax_rate:6": 0.21,
        "tax_rate:7": 0.21,
        "tax_rate:8": 0.21,
        "tax_rate:9": 0.21,
        "tax_rate:10": 0.21,
        "deferred_tax_share": 0.15,
        "depreciation_rate:1": 0.18,
        "depreciation_rate:2": 0.19,
        "depreciation_rate:3": 0.19,
        "depreciation_rate:4": 0.18,
        "depreciation_rate:5": 0.17,
        "depreciation_rate:6": 0.17,
        "depreciation_rate:7": 0.16,
        "depreciation_rate:8": 0.16,
        "depreciation_rate:9": 0.16,
        "depreciation_rate:10": 0.16,
        "receivables_pct": 0.10,
        "deferred_revenue_pct": 0.11,
        "payables_pct": 0.11,
        "cash_yield": 0.035,
        "buyback_share": 0.0,
        "weight:bear": 0.25,
        "weight:base": 0.50,
        "weight:bull": 0.25,
        "bear:ronic": 0.20,
        "base:ronic": 0.35,
        "bull:ronic": 0.45,
        "bear:exit_multiple_y5": 9.0,
        "base:exit_multiple_y5": 14.0,
        "bull:exit_multiple_y5": 17.0,
        "bear:exit_multiple": 8.5,
        "base:exit_multiple": 11.5,
        "bull:exit_multiple": 13.5,
    }
    levers: dict[str, list[list[float]]] = {
        "seg_a_volume": [
            [2.0, 0.25, 0.10, 0.05],
            [2.6, 0.38, 0.14, 0.07],
            [3.2, 0.46, 0.18, 0.09],
        ],
        "seg_b_volume": [
            [0.4, 0.20, 0.08, 0.04],
            [0.6, 0.30, 0.12, 0.06],
            [0.8, 0.36, 0.15, 0.08],
        ],
        "seg_c_volume": [
            [0.2, 0.12, 0.06, 0.04],
            [0.3, 0.18, 0.10, 0.05],
            [0.4, 0.24, 0.14, 0.07],
        ],
        "gross_margin": [
            [0.75, 0.75, 0.74, 0.73],
            [0.78, 0.78, 0.78, 0.77],
            [0.80, 0.81, 0.81, 0.80],
        ],
        "sales_marketing": [
            [0.06, 0.06, 0.055, 0.05],
            [0.055, 0.05, 0.045, 0.04],
            [0.05, 0.045, 0.04, 0.035],
        ],
        "research_development": [
            [0.14, 0.13, 0.11, 0.10],
            [0.13, 0.115, 0.095, 0.085],
            [0.12, 0.105, 0.085, 0.075],
        ],
        "general_admin": [
            [0.045, 0.04, 0.035, 0.035],
            [0.04, 0.035, 0.03, 0.025],
            [0.035, 0.03, 0.025, 0.02],
        ],
        "sbc": [
            [0.07, 0.06, 0.05, 0.04],
            [0.065, 0.055, 0.04, 0.03],
            [0.06, 0.05, 0.035, 0.025],
        ],
        "capex": [
            [0.90, 0.55, 0.30, 0.20],
            [1.00, 0.55, 0.30, 0.20],
            [1.00, 0.52, 0.28, 0.18],
        ],
    }
    for idx, case in enumerate(dcf_drivers.CASES):
        for lever, rows in levers.items():
            for year, val in zip(dcf_archetypes.ANCHORS, rows[idx], strict=True):
                inputs[f"{case}:{lever}:y{year}"] = val
    return inputs


def test_spcx_spec_tier_and_curated_peers(tmp_path: Path) -> None:
    """SPCX loads as a 3-segment Tier-A capacity_capex spec with curated 3-pillar peers."""
    spec = dcf_drivers.load_spec("SPCX")
    assert spec is not None
    assert spec.archetype == "capacity_capex"
    assert spec.margin_basis == "gaap"
    assert [(s.key, s.label) for s in spec.segments] == [
        ("seg_a", "Super Intelligence"),
        ("seg_b", "Connectivity"),
        ("seg_c", "Space"),
    ]
    assert [v.key for v in spec.levers] == [
        "seg_a_volume",
        "seg_b_volume",
        "seg_c_volume",
        "gross_margin",
        "sales_marketing",
        "research_development",
        "general_admin",
        "sbc",
        "capex",
        "exit_multiple_y5",
        "exit_multiple",
    ]
    assert {"revenue", "capital_expenditure", "adjusted_ebitda_margin"} <= set(spec.guidance_tests)

    peers = valuation.peer_set("SPCX")
    assert peers["basis"]
    assert set(peers["median"]) == {"AMZN", "ORCL", "TMUS", "IRDM"}
    assert {p["ticker"] for p in peers["shown"]} == {"CRWV", "NBIS", "RKLB"}

    store = kit.store_for(tmp_path, "SPCX")
    try:
        assert dcf_tier.of(store, "SPCX").state == "tier_a"
    finally:
        store.close()


def test_spcx_capacity_capex_synthetic_remodel_passes_gates_and_renders(tmp_path: Path) -> None:
    """Verify the synthetic SPCX capacity_capex fixture: solvent Base & Bear cash curves,
    near-term buildout ROIC dip before mature recovery, consistent per-case RONIC checks,
    paid-out Y5/Y10 Exit IRRs vs cost of equity, zero preview flags, clean save/check_run
    (no blocks and no non-K4 fixture escalations), and browser workspace render."""
    engine = "driver:capacity_capex"
    inputs = synthetic_capacity_capex_inputs()
    spec = dcf_drivers.load_spec("SPCX")
    assert spec is not None
    dcf_drivers.spec_check(spec, engine, inputs)

    result = dcf.run(engine, inputs)
    outputs = result["outputs"]
    rows = outputs["rows"]

    # 1. Scale, margins, and endogenously depressed near-term ROIC during peak buildout
    assert rows[0]["revenue"] == pytest.approx(102_500.0, rel=0.01)
    assert 220_000.0 <= rows[4]["revenue"] <= 260_000.0
    assert 350_000.0 <= rows[9]["revenue"] <= 400_000.0
    assert 0.50 <= rows[4]["ebitda"] / rows[4]["revenue"] <= 0.65
    assert 0.30 <= rows[4]["ebit"] / rows[4]["revenue"] <= 0.45
    assert rows[9]["capex"] / rows[9]["revenue"] == pytest.approx(0.20, abs=1e-6)
    assert rows[1]["return_on_capital"] < rows[0]["return_on_capital"]
    assert rows[9]["return_on_capital"] > rows[1]["return_on_capital"]

    # 2. Solvent cash curve across all 10 forecast years in Base and Bear
    min_base_cash = min(r["cash"] for r in rows)
    assert min_base_cash > 0.0, f"Base cash floor went negative: {min_base_cash:,.1f}m"
    assert rows[4]["owner_ufcf"] > 30_000.0
    assert rows[9]["owner_ufcf"] > 100_000.0

    kind = dcf_drivers.ARCHETYPES["capacity_capex"]
    checked = dcf_drivers._check(inputs, kind)  # pyright: ignore[reportPrivateUsage]
    bear_rows = dcf_drivers._statement(checked, kind, "bear")  # pyright: ignore[reportPrivateUsage]
    dcf_drivers._owners(checked, bear_rows, "bear")  # pyright: ignore[reportPrivateUsage]
    assert min(r["cash"] for r in bear_rows) > 0.0

    # 3. Per-case RONIC matches realized 10Y incremental ROIC and scenario ordering
    assert outputs["ronic_effective"] == {"bear": 0.20, "base": 0.35, "bull": 0.45}
    assert outputs["new_capital_check"]["bear"] == "OK"
    assert outputs["new_capital_check"]["base"] == "OK"
    assert outputs["new_capital_check"]["bull"] == "OK"
    bear_fv = float(result["scenarios"]["bear"]["value_per_share"])
    base_fv = float(result["scenarios"]["base"]["value_per_share"])
    bull_fv = float(result["scenarios"]["bull"]["value_per_share"])
    assert bear_fv < base_fv < bull_fv
    assert abs(base_fv / inputs["price"] - 1.0) <= 0.05

    # 4. Credible paid-out Y5 and Y10 Exit IRRs measured against cost of equity (D2)
    ke = float(outputs["cost_of_equity"])
    for case in dcf_drivers.CASES:
        for horizon in ("5", "10"):
            entry = outputs["exit"][case][horizon]
            assert entry["cash_basis"] == "paid_out"
            assert entry["hurdle_basis"] == "cost_of_equity"
            assert entry["hurdle_rate"] == pytest.approx(ke)
            assert entry["irr"] is not None
            assert entry["moic"] is not None and entry["moic"] > 0.5
    base_y5_irr = float(outputs["exit"]["base"]["5"]["irr"])
    base_y10_irr = float(outputs["exit"]["base"]["10"]["irr"])
    assert abs(base_y5_irr - ke) <= 0.03
    assert abs(base_y10_irr - ke) <= 0.03
    assert outputs["exit"]["bear"]["5"]["irr"] < base_y5_irr < outputs["exit"]["bull"]["5"]["irr"]
    assert (
        outputs["exit"]["bear"]["10"]["irr"] < base_y10_irr < outputs["exit"]["bull"]["10"]["irr"]
    )

    # 5. Zero preview flags, clean DB save, no blocks or non-K4 escalations, and browser render
    flags = dcf_check.preview_flags(
        "SPCX",
        engine,
        {"inputs": inputs, "outputs": outputs, "scenarios": result["scenarios"], "source": {}},
    )
    assert flags == [], [(f.id, f.words) for f in flags]

    store = kit.store_for(tmp_path, "SPCX")
    try:
        kit.evidence(store, "SPCX", price=inputs["price"])
        saved_row = kit.saved(store, "SPCX", engine, inputs, on="2027-01-01")
        report = dcf_check.check_run(store, saved_row, on="2027-01-01")
        assert not report.blocks, [(f.id, f.words) for f in report.blocks]
        # kit.evidence() seeds a fixed synthetic $500m cash balance, so only K4 may escalate here.
        assert [f for f in report.escalations if f.id != "K4"] == [], [
            (f.id, f.words) for f in report.escalations
        ]
        detail = json.loads(saved_row["detail_json"])
        html = dcf_workspace.workspace_html(store, "SPCX", saved_row, detail)
        assert "Base fair value" in html
        assert "Year-5 Exit IRR" in html
        assert "Year-10 Exit IRR" in html
        assert "Primary segment revenue" in html
        assert "Capital expenditure" in html
    finally:
        store.close()


def test_capacity_capex_hyper_buildout_bounds_are_scoped() -> None:
    """Hyper-buildout limits (10x volume growth, 300% CapEx/revenue) apply solely to
    driver:capacity_capex; other archetypes retain their tighter 5x / 200% guardrails."""
    inputs = synthetic_capacity_capex_inputs() | {
        "valuation_date": dt.date(2026, 12, 31).toordinal(),
        "balance_date": dt.date(2026, 9, 30).toordinal(),
        "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
        "open:seg_a_revenue_m": 3_000.0,
        "open:seg_b_revenue_m": 12_000.0,
        "open:seg_c_revenue_m": 5_000.0,
        "open:revenue_m": 20_000.0,
        "bear:seg_a_volume:y1": 5.5,
        "base:seg_a_volume:y1": 7.0,
        "bull:seg_a_volume:y1": 8.5,
        "bear:capex:y1": 2.05,
        "base:capex:y1": 2.25,
        "bull:capex:y1": 2.50,
        "ytd:quarters": 3,
        "ytd:operating_cash_flow_m": 10_000.0,
        "ytd:capex_m": 45_000.0,
        "ytd:sbc_m": 2_000.0,
        "ytd:interest_income_m": 1_500.0,
        "ytd:interest_expense_m": 1_500.0,
    }
    res = dcf.run("driver:capacity_capex", inputs)
    assert res["outputs"]["rows"][0]["seg_a"] == pytest.approx(3_000.0 * 8.0, rel=1e-6)
    assert res["outputs"]["rows"][0]["capex"] == pytest.approx(
        res["outputs"]["rows"][0]["revenue"] * 2.25, rel=1e-6
    )

    with pytest.raises(ValueError, match="outside"):
        dcf.run("driver:capacity_capex", inputs | {"base:seg_a_volume:y1": 10.01})
    with pytest.raises(ValueError, match="outside"):
        dcf.run("driver:capacity_capex", inputs | {"base:capex:y1": 3.01})

    cap_levers = {v.key: v for v in dcf_archetypes.ARCHETYPES["capacity_capex"].levers}
    assert cap_levers["seg_a_volume"].high == 10.0
    assert cap_levers["capex"].high == 3.0
    for name in ("acv", "take_rate", "wafer", "units_dtc"):
        levers = {v.key: v for v in dcf_archetypes.ARCHETYPES[name].levers}
        assert levers["capex"].high == 2.0
        if "seg_a_volume" in levers:
            assert levers["seg_a_volume"].high == 5.0
