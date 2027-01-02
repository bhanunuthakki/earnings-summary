"""SPCX Tier-A ``driver:capacity_capex`` spec, peers, and solvency/valuation remodel tests."""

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


def spcx_capacity_capex_inputs() -> dict[str, Any]:
    """Realistic Jan 1, 2027 ``driver:capacity_capex`` remodel input set for SPCX.

    Uses verified Q3 2026 Form 10-Q capital structure (13,581M shares, $38,840M debt & finance
    leases, $89,855M cash & marketable securities), Q1'27-anchored FY27 ~$155B revenue ramp
    across Super Intelligence / Connectivity / Space, CapEx fading smoothly from 100% of revenue
    in Y1 to 20% steady-state in Y10, blended GPU + satellite depreciation, and SOTP-anchored
    EV/EBITDA exit multiples (Y5 15.5x / Y10 12.5x base).
    """
    inputs: dict[str, Any] = {
        "valuation_date": dt.date(2027, 1, 1).toordinal(),
        "balance_date": dt.date(2026, 12, 31).toordinal(),
        "fiscal_year_end": dt.date(2027, 12, 31).toordinal(),
        "price": 152.34,
        "company_class": "growth",
        "overlay": 0,
        "diluted_shares_m": 13_581.0,
        "basic_shares_m": 13_581.0,
        "cash_m": 89_855.0,
        "total_debt_m": 38_840.0,
        "cost_of_debt": 0.065,
        "fixed_interest_m": 2_525.0,
        "open:seg_a_revenue_m": 26_000.0,  # Super Intelligence (FY26E)
        "open:seg_b_revenue_m": 18_500.0,  # Connectivity / Starlink (FY26E)
        "open:seg_c_revenue_m": 5_500.0,  # Space / Launch / Starshield (FY26E)
        "open:revenue_m": 50_000.0,
        "open:ppe_m": 125_000.0,
        "open:receivables_m": 4_500.0,
        "open:deferred_revenue_m": 6_000.0,
        "open:payables_m": 5_500.0,
        "risk_free_rate": 0.042,
        "equity_risk_premium": 0.045,
        "beta": 1.35,
        "long_run_tax_rate": 0.21,
        "tax_rate:1": 0.08,
        "tax_rate:2": 0.14,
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
        "receivables_pct": 0.09,
        "deferred_revenue_pct": 0.12,
        "payables_pct": 0.11,
        "cash_yield": 0.038,
        "buyback_share": 0.0,
        "weight:bear": 0.25,
        "weight:base": 0.50,
        "weight:bull": 0.25,
        "ronic": 0.35,
        "bear:exit_multiple_y5": 11.0,
        "base:exit_multiple_y5": 14.5,
        "bull:exit_multiple_y5": 17.5,
        "bear:exit_multiple": 8.5,
        "base:exit_multiple": 11.5,
        "bull:exit_multiple": 14.0,
    }
    levers: dict[str, list[list[float]]] = {
        "seg_a_volume": [
            [2.80, 0.26, 0.09, 0.05],
            [3.45, 0.42, 0.14, 0.07],
            [4.00, 0.48, 0.18, 0.09],
        ],
        "seg_b_volume": [
            [0.55, 0.22, 0.09, 0.04],
            [0.72, 0.32, 0.12, 0.06],
            [0.85, 0.38, 0.16, 0.08],
        ],
        "seg_c_volume": [
            [0.25, 0.14, 0.07, 0.04],
            [0.36, 0.20, 0.10, 0.05],
            [0.45, 0.26, 0.14, 0.07],
        ],
        "gross_margin": [
            [0.76, 0.76, 0.75, 0.74],
            [0.79, 0.79, 0.79, 0.78],
            [0.81, 0.82, 0.82, 0.81],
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
            [0.075, 0.065, 0.05, 0.04],
            [0.065, 0.055, 0.04, 0.03],
            [0.06, 0.05, 0.035, 0.025],
        ],
        "capex": [
            [0.92, 0.56, 0.30, 0.21],
            [1.00, 0.58, 0.30, 0.20],
            [1.00, 0.56, 0.28, 0.18],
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


def test_spcx_capacity_capex_remodel_is_solvent_and_brackets_market_price(tmp_path: Path) -> None:
    """Verify the SPCX capacity_capex remodel fixes the generic fcff collapse (-$688B / $5.21):
    solvent cash curve in Base & Bear, realistic Y1/Y5/Y10 scale & margins, credible paid-out
    Y5/Y10 Exit IRRs, base FV bracketing $152.34, zero W5-W8 preview flags, and clean save/view."""
    engine = "driver:capacity_capex"
    inputs = spcx_capacity_capex_inputs()
    spec = dcf_drivers.load_spec("SPCX")
    assert spec is not None
    dcf_drivers.spec_check(spec, engine, inputs)

    result = dcf.run(engine, inputs)
    outputs = result["outputs"]
    rows = outputs["rows"]

    # 1. Realistic Y1 / Y5 / Y10 revenue & margins (no squared growth fade collapse)
    assert rows[0]["revenue"] == pytest.approx(155_000.0, rel=0.01)
    assert 340_000.0 <= rows[4]["revenue"] <= 420_000.0
    assert 520_000.0 <= rows[9]["revenue"] <= 650_000.0
    assert 0.50 <= rows[4]["ebitda"] / rows[4]["revenue"] <= 0.65
    assert 0.30 <= rows[4]["ebit"] / rows[4]["revenue"] <= 0.45
    assert rows[9]["capex"] / rows[9]["revenue"] == pytest.approx(0.20, abs=1e-6)

    # 2. Solvent cash curve across all 10 forecast years in BOTH Base and Bear
    min_base_cash = min(r["cash"] for r in rows)
    assert min_base_cash > 0.0, f"Base cash floor went negative: {min_base_cash:,.1f}m"
    assert rows[4]["owner_ufcf"] > 50_000.0
    assert rows[9]["owner_ufcf"] > 150_000.0

    kind = dcf_drivers.ARCHETYPES["capacity_capex"]
    checked = dcf_drivers._check(inputs, kind)  # pyright: ignore[reportPrivateUsage]
    bear_rows = dcf_drivers._statement(checked, kind, "bear")  # pyright: ignore[reportPrivateUsage]
    dcf_drivers._owners(checked, bear_rows, "bear")  # pyright: ignore[reportPrivateUsage]
    assert min(r["cash"] for r in bear_rows) > 0.0

    # 3. Fair value tightly brackets the $152.34 market price with ordered Bear < Base < Bull
    bear_fv = float(result["scenarios"]["bear"]["value_per_share"])
    base_fv = float(result["scenarios"]["base"]["value_per_share"])
    bull_fv = float(result["scenarios"]["bull"]["value_per_share"])
    assert bear_fv < base_fv < bull_fv
    assert abs(base_fv / inputs["price"] - 1.0) <= 0.05

    # 4. Credible paid-out Y5 and Y10 Exit IRRs across all cases
    for case in dcf_drivers.CASES:
        for horizon in ("5", "10"):
            entry = outputs["exit"][case][horizon]
            assert entry["cash_basis"] == "paid_out"
            assert entry["irr"] is not None
            assert entry["moic"] is not None and entry["moic"] > 0.5
    base_y5_irr = float(outputs["exit"]["base"]["5"]["irr"])
    base_y10_irr = float(outputs["exit"]["base"]["10"]["irr"])
    wacc = float(outputs["wacc"])
    assert abs(base_y5_irr - wacc) <= 0.03
    assert abs(base_y10_irr - wacc) <= 0.03
    assert outputs["exit"]["bear"]["5"]["irr"] < base_y5_irr < outputs["exit"]["bull"]["5"]["irr"]
    assert (
        outputs["exit"]["bear"]["10"]["irr"] < base_y10_irr < outputs["exit"]["bull"]["10"]["irr"]
    )

    # 5. Zero W5-W8 preview flags, clean DB save, zero check_run blocks, and browser render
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
        detail = json.loads(saved_row["detail_json"])
        html = dcf_workspace.workspace_html(store, "SPCX", saved_row, detail)
        assert "Base fair value" in html
        assert "Year-5 Exit IRR" in html
        assert "Year-10 Exit IRR" in html
        assert "Primary segment revenue" in html
        assert "Capital expenditure" in html
    finally:
        store.close()


def test_capacity_capex_accepts_hyper_buildout_fy26_stub_growth_and_capex() -> None:
    """Hyper-ramp segment growth (>500% YoY, e.g. FY25->FY26E SI) and peak-buildout CapEx (>170%
    of revenue) clear driver:capacity_capex bounds without issuer-specific overrides."""
    inputs = spcx_capacity_capex_inputs() | {
        "valuation_date": dt.date(2026, 12, 31).toordinal(),
        "balance_date": dt.date(2026, 9, 30).toordinal(),
        "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
        "open:seg_a_revenue_m": 3_201.0,
        "open:seg_b_revenue_m": 11_387.0,
        "open:seg_c_revenue_m": 4_086.0,
        "open:revenue_m": 18_674.0,
        "base:seg_a_volume:y1": 7.12,  # +712% ($3.2B -> $26.0B FY26E)
        "base:capex:y1": 1.75,  # ~175% of FY26E revenue (~$85B peak buildout)
        "ytd:quarters": 3,
        "ytd:operating_cash_flow_m": 12_000.0,
        "ytd:capex_m": 58_000.0,
        "ytd:sbc_m": 2_400.0,
        "ytd:interest_income_m": 2_200.0,
        "ytd:interest_expense_m": 1_800.0,
    }
    res = dcf.run("driver:capacity_capex", inputs)
    assert res["outputs"]["rows"][0]["seg_a"] == pytest.approx(3_201.0 * 8.12, rel=1e-6)
    assert res["outputs"]["rows"][0]["capex"] == pytest.approx(
        res["outputs"]["rows"][0]["revenue"] * 1.75, rel=1e-6
    )
