"""Tests for Phase 2B: modular operating chassis (4 primitives), stub-year FY1 accounting,
snapshot.ytd_inputs, S1 stub gate check, and deterministic dcf_summary.render."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_check, dcf_drivers, dcf_summary, snapshot
from kernel.store import KernelStore


def _base_modular_inputs() -> dict[str, Any]:
    """Hybrid 4-segment company combining ALL 4 revenue primitives on driver:modular:
    - seg_a: growth_rate (Cloud)
    - seg_b: volume_x_price (Hardware)
    - seg_c: volume_x_take_rate (Marketplace)
    - seg_d: arr_rollforward (SaaS)
    """
    inp: dict[str, Any] = {
        "company_class": "growth",
        "overlay": 0,
        "price": 100.0,
        "diluted_shares_m": 100.0,
        "cash_m": 1000.0,
        "total_debt_m": 500.0,
        "cost_of_debt": 0.05,
        "risk_free_rate": 0.04,
        "beta": 1.1,
        "equity_risk_premium": 0.05,
        "long_run_tax_rate": 0.21,
        "valuation_date": dcf_drivers.ordinal("2026-08-15"),
        "balance_date": dcf_drivers.ordinal("2026-06-30"),
        "fiscal_year_end": dcf_drivers.ordinal("2026-12-31"),
        "open:revenue_m": 1000.0,
        "open:ppe_m": 300.0,
        "open:receivables_m": 120.0,
        "open:seg_a_revenue_m": 300.0,
        "open:seg_b_revenue_m": 250.0,
        "open:seg_b_units_m": 5.0,
        "open:seg_c_revenue_m": 250.0,
        "open:seg_c_volume_m": 2500.0,
        "open:seg_d_revenue_m": 200.0,
        "open:seg_d_arr_m": 200.0,
        "tax_rate": 0.21,
        "depreciation_rate": 0.15,
        "receivables_pct": 0.12,
    }
    cases = {
        "bear": (0.08, 0.02, 0.00, 0.04, 0.095, 0.08, 0.12, 0.55, 10.0),
        "base": (0.15, 0.05, 0.02, 0.08, 0.100, 0.05, 0.18, 0.60, 14.0),
        "bull": (0.22, 0.08, 0.04, 0.12, 0.105, 0.03, 0.24, 0.64, 18.0),
    }
    for case, (g_a, vol_b, px_b, vol_c, tr_c, ch_d, ex_d, gm, mult) in cases.items():
        for a in (1, 2, 5, 10):
            inp[f"{case}:seg_a_volume:y{a}"] = g_a
            inp[f"{case}:seg_b_volume:y{a}"] = vol_b
            inp[f"{case}:seg_b_price:y{a}"] = px_b
            inp[f"{case}:seg_c_volume:y{a}"] = vol_c
            inp[f"{case}:seg_c_take_rate:y{a}"] = tr_c
            inp[f"{case}:seg_d_churn:y{a}"] = ch_d
            inp[f"{case}:seg_d_expansion:y{a}"] = ex_d
            inp[f"{case}:gross_margin:y{a}"] = gm
            inp[f"{case}:sales_marketing:y{a}"] = 0.15
            inp[f"{case}:research_development:y{a}"] = 0.12
            inp[f"{case}:general_admin:y{a}"] = 0.06
            inp[f"{case}:sbc:y{a}"] = 0.05
            inp[f"{case}:capex:y{a}"] = 0.06
        inp[f"{case}:exit_multiple"] = mult
    return inp


def test_modular_chassis_combines_all_four_revenue_primitives_and_orders_cases() -> None:
    inp = _base_modular_inputs()
    out = dcf_drivers.ENGINES["driver:modular"](inp)
    assert out["scenarios"]["bear"] < out["scenarios"]["base"] < out["scenarios"]["bull"]
    y1 = out["rows"][0]
    # Verify exact Y1 primitive arithmetic for Base case:
    # seg_a (growth_rate): 300 * 1.15 = 345
    assert y1["seg_a"] == pytest.approx(345.0)
    # seg_b (volume_x_price): units=5*1.05=5.25, price=50*1.02=51 => 267.75
    assert y1["seg_b"] == pytest.approx(267.75)
    # seg_c (volume_x_take_rate): vol=2500*1.08=2700, take_rate=0.10 => 270
    assert y1["seg_c"] == pytest.approx(270.0)
    # seg_d (arr_rollforward): arr=200*(1-0.05+0.18)=226, avg=(200+226)/2=213
    assert y1["seg_d"] == pytest.approx(213.0)
    assert y1["revenue"] == pytest.approx(345.0 + 267.75 + 270.0 + 213.0)


def test_modular_spec_parses_mixed_drivers_cleanly() -> None:
    spec_dict: dict[str, Any] = {
        "ticker": "HYBR",
        "schema": 1,
        "archetype": "modular",
        "margin_basis": "gaap",
        "overlay": {"enabled": False, "label": None},
        "segments": [
            {
                "key": "seg_a",
                "label": "Cloud",
                "units": None,
                "price": None,
                "driver": "growth_rate",
            },
            {
                "key": "seg_b",
                "label": "SaaS",
                "units": None,
                "price": None,
                "driver": "arr_rollforward",
            },
        ],
        "levers": [
            {
                "key": "seg_a_volume",
                "label": "Cloud growth",
                "unit": "pct",
                "better": "up",
                "disclosed": True,
            },
            {
                "key": "seg_b_churn",
                "label": "SaaS churn",
                "unit": "pct",
                "better": "down",
                "disclosed": False,
            },
            {
                "key": "seg_b_expansion",
                "label": "SaaS expansion",
                "unit": "pct",
                "better": "up",
                "disclosed": False,
            },
            {
                "key": "gross_margin",
                "label": "Gross margin",
                "unit": "pct",
                "better": "up",
                "disclosed": True,
            },
            {
                "key": "sales_marketing",
                "label": "Sales",
                "unit": "pct",
                "better": "down",
                "disclosed": True,
            },
            {
                "key": "research_development",
                "label": "R and D",
                "unit": "pct",
                "better": "down",
                "disclosed": True,
            },
            {
                "key": "general_admin",
                "label": "G and A",
                "unit": "pct",
                "better": "down",
                "disclosed": True,
            },
            {
                "key": "sbc",
                "label": "SBC share",
                "unit": "pct",
                "better": "down",
                "disclosed": True,
            },
            {
                "key": "capex",
                "label": "Capex share",
                "unit": "pct",
                "better": "down",
                "disclosed": True,
            },
            {
                "key": "exit_multiple",
                "label": "Terminal multiple",
                "unit": "turns",
                "better": "up",
                "disclosed": False,
            },
        ],
        "cross_checks": [],
        "guidance_tests": [{"line": "revenue"}],
        "not_modeled": [],
    }
    spec = dcf_drivers.parse_spec(spec_dict)
    assert spec.archetype == "modular"
    assert [s.driver for s in spec.segments] == ["growth_rate", "arr_rollforward"]


def test_stub_year_decomposition_and_s1_blocker_and_summary_render(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "stub.db")
    try:
        store.begin()
        iid = store.ensure_issuer("HYBR", list_type="portfolio")
        store.ensure_metrics(
            [
                {"key": "fin:revenue", "family": "financial", "label": "Revenue"},
                {"key": "fin:operating_income", "family": "financial", "label": "EBIT"},
                {"key": "fin:stock_based_compensation", "family": "financial", "label": "SBC"},
                {"key": "fin:capital_expenditure", "family": "financial", "label": "Capex"},
                {"key": "fin:net_cash_from_operating", "family": "financial", "label": "OCF"},
            ]
        )
        rows = [
            ("fin:revenue", "2025-12-31", "FY", 1000e6),
            ("fin:revenue", "2026-03-31", "Q1", 260e6),
            ("fin:revenue", "2026-06-30", "Q2", 280e6),
            ("fin:operating_income", "2026-03-31", "Q1", 50e6),
            ("fin:operating_income", "2026-06-30", "Q2", 55e6),
            ("fin:stock_based_compensation", "2026-03-31", "Q1", 12e6),
            ("fin:stock_based_compensation", "2026-06-30", "Q2", 13e6),
            ("fin:capital_expenditure", "2026-03-31", "Q1", -15e6),
            ("fin:capital_expenditure", "2026-06-30", "Q2", -16e6),
            ("fin:net_cash_from_operating", "2026-03-31", "Q1", 70e6),
            ("fin:net_cash_from_operating", "2026-06-30", "Q2", 75e6),
        ]
        store.insert_rows(
            "facts",
            [
                {
                    "issuer_id": iid,
                    "metric_key": mk,
                    "period_end": pe,
                    "period_type": pt,
                    "dims_json": "{}",
                    "value": val,
                    "unit": "USD",
                    "currency": "USD",
                    "basis": "gaap",
                    "kind": "reported",
                    "captured_at": "2026-08-01T00:00:00Z",
                    "status": "admitted",
                }
                for mk, pe, pt, val in rows
            ],
        )
        store.commit()

        # 1. snapshot.ytd_inputs deterministically compiles GAAP YTD actuals
        ytd = snapshot.ytd_inputs(store, "HYBR", as_of="2026-08-15", root=tmp_path)
        assert ytd["ytd_quarters"] == ["2026-03-31", "2026-06-30"]
        assert ytd["stub_quarters"] == ["2026-09-30", "2026-12-31"]
        assert ytd["inputs"]["ytd:quarters"] == 2.0
        assert ytd["inputs"]["ytd:revenue_m"] == 540.0
        assert ytd["inputs"]["ytd:ebit_m"] == 105.0
        assert ytd["inputs"]["ytd:capex_m"] == 31.0  # positive magnitude
        assert ytd["inputs"]["ytd:sbc_m"] == 25.0
        assert ytd["inputs"]["ytd:operating_cash_flow_m"] == 145.0

        # 2. Valid FY1 stub run exposes fy1_stub decomposition and renders cleared/summary cleanly
        inp = _base_modular_inputs() | ytd["inputs"]
        out = dcf_drivers.ENGINES["driver:modular"](inp)
        assert out["fy1_stub"]["base"]["ytd_quarters"] == 2
        assert out["fy1_stub"]["base"]["stub_quarters"] == 2
        assert out["fy1_stub"]["base"]["ytd_revenue_m"] == pytest.approx(540.0)
        assert out["fy1_stub"]["base"]["stub_revenue_m"] == pytest.approx(1095.75 - 540.0)

        # Save a run with impossible YTD revenue (> FY1 forecast) -> triggers S1 blocker & withholds FV
        bad_inp = _base_modular_inputs() | (ytd["inputs"] | {"ytd:revenue_m": 1200.0})
        bad_out = dcf_drivers.ENGINES["driver:modular"](bad_inp)
        store.add_series(
            [
                {
                    "series_key": "dcf:HYBR:driver:modular",
                    "ticker": "HYBR",
                    "kind": "dcf",
                    "observed_on": "2026-08-15",
                    "value": bad_out["value_per_share"],
                    "unit": "USD",
                    "currency": "USD",
                    "publisher": dcf.PUBLISHER,
                    "captured_at": "2026-08-15T00:00:00Z",
                    "detail_json": json.dumps(
                        {
                            "engine": "driver:modular",
                            "inputs": bad_inp,
                            "outputs": bad_out,
                            "scenarios": bad_out["scenarios"],
                        }
                    ),
                }
            ]
        )
        row = dcf.latest(store, "HYBR", "2026-08-15")
        assert row is not None
        report = dcf_check.check_run(store, row, on="2026-08-15")
        assert any(f.id == "S1" and f.severity == "block" for f in report.blocks)
        rendered = dcf_summary.render(store, row, as_of="2026-08-15")
        assert "Working model — fair value withheld" in rendered
        assert "Blocker `S1`" in rendered
        assert "FY1 Stub Decomposition (2Q YTD locked + 2Q remaining stub, Base):" in rendered
        assert "Base Operating Path (GAAP):" in rendered
    finally:
        store.close()
