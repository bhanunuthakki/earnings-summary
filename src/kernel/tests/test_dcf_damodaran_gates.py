"""Comprehensive tests for PR A: 3-tier severity, all 33 Damodaran corporate-finance checks
(T1-T6, R1-R6, D1-D6, K1-K6, N1-N5, X1-X4), 5 historic failure reproductions, 5 false-positive
guards, and all 6 pipeline shift-left fixes.

All fixtures and tickers are synthetic (no private issuer numbers or views).
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import dcf, dcf_assume, dcf_check, dcf_diagnostics, dcf_drivers
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ON = kit.ON


def _tamper(row: sqlite3.Row, fn: Callable[[dict[str, Any]], Any]) -> sqlite3.Row:
    detail = cast(dict[str, Any], json.loads(row["detail_json"]))
    fn(detail)
    return cast(sqlite3.Row, {**dict(row), "detail_json": json.dumps(detail)})


def _by_id(report: dcf_check.Report, check_id: str) -> list[dcf_check.Finding]:
    return [f for f in report.findings if f.id == check_id]


def _add_series(
    store: KernelStore,
    key: str,
    ticker: str | None,
    kind: str,
    value: float,
    day: str = ON,
    *,
    unit: str = "percent",
    currency: str | None = None,
) -> int:
    store.begin()
    rid = store.add_series(
        [
            {
                "series_key": key,
                "ticker": ticker or "",
                "kind": kind,
                "observed_on": day,
                "period_end": None,
                "value": value,
                "unit": unit,
                "currency": currency,
                "publisher": "test",
                "detail_json": None,
                "captured_at": f"{day}T00:00:00+00:00",
                "supersedes_id": None,
            }
        ]
    )[0]
    store.commit()
    return rid


def _add_fact(
    store: KernelStore,
    ticker: str,
    metric_key: str,
    period_end: str,
    period_type: str,
    value: float,
    *,
    unit: str = "USD",
    currency: str = "USD",
    raw_label: str = "",
) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    store.begin()
    store.ensure_metrics([{"key": metric_key, "family": "financial", "label": metric_key}])
    doc_id = store.insert_one(
        "documents",
        {"issuer_id": issuer_id, "kind": "sec_annual_report", "source": "sec_edgar"},
    )
    fid = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "document_id": doc_id,
            "metric_key": metric_key,
            "period_end": period_end,
            "period_type": period_type,
            "dims_json": "{}",
            "value": value,
            "unit": unit,
            "currency": currency,
            "raw_label": raw_label,
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    return fid


# =============================================================================================
# 1. Three-tier severity architecture & preview_flags alignment
# =============================================================================================


def test_report_three_tier_severity_properties() -> None:
    b = dcf_check.Finding("T1", "block", ("run:exit:base:10",), "g breaches ceiling")
    e = dcf_check.Finding("T4", "escalate", ("run:inputs:ronic",), "high ronic")
    fl = dcf_check.Finding("X4", "flag", ("run:outputs:fade_check",), "slightly outside fade")

    r_all = dcf_check.Report((b, e, fl))
    assert r_all.blocks == [b]
    assert r_all.escalations == [e]
    assert r_all.flags == [fl]
    assert not r_all.ok and not r_all.clear

    r_esc = dcf_check.Report((e, fl))
    assert r_esc.ok  # backward-compatible: ok == not blocks
    assert not r_esc.clear  # clear == not blocks and not escalations

    r_flag = dcf_check.Report((fl,))
    assert r_flag.ok and r_flag.clear


def test_preview_flags_surfaces_damodaran_blocks_and_escalations() -> None:
    bad_fcff = synthetic.FCFF | {"beta": 5.0, "terminal_capex_da": 0.5}
    preview: dict[str, Any] = {**dcf.run("fcff", bad_fcff), "source": {}}
    found = dcf_check.preview_flags("ACME", "fcff", preview)
    ids = {f.id for f in found}
    assert "D4" in ids and "T3" in ids


# =============================================================================================
# 2. Pillar 1: Terminal Value & Growth Laws (T1-T6)
# =============================================================================================


def test_t1_perpetual_growth_ceiling_and_em_crp_guard(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME", "EMCO")) as store:
        # Gordon g >= WACC - 50bp -> BLOCK
        bad_gordon = synthetic.FCFF | {
            "terminal_method": "Perpetuity",
            "terminal_growth_g": 0.088,
            "terminal_capex_da": 2.0,
        }
        row = kit.saved(store, "ACME", "fcff", bad_gordon)
        t1 = _by_id(dcf_check.check_run(store, row), "T1")
        assert any(f.severity == "block" for f in t1)

        # EM firm with CRP=4.0%: rf=4.0%, rf_cap=8.0%, WACC~13%:
        # - implied_g=6.5% (<= rf_cap) -> clean
        # - implied_g=8.5% (> rf_cap, <= rf_cap+150bp) -> FLAG
        # - implied_g=9.8% (> rf_cap+150bp=9.5%, <= rf_cap+300bp=11%) -> ESCALATE, NOT BLOCK
        em_inputs = synthetic.FCFF | {
            "risk_free_rate": 0.04,
            "country_risk_premium": 0.04,
            "exit_multiple": 14.0,
        }
        em_row = kit.saved(store, "EMCO", "fcff", em_inputs)
        em_clean = _tamper(
            em_row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update({"implied_g": 0.065}),
        )
        assert not _by_id(dcf_check.check_run(store, em_clean), "T1")

        em_flag = _tamper(
            em_row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update({"implied_g": 0.085}),
        )
        assert [f.severity for f in _by_id(dcf_check.check_run(store, em_flag), "T1")] == ["flag"]

        em_esc = _tamper(
            em_row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update({"implied_g": 0.098}),
        )
        assert [f.severity for f in _by_id(dcf_check.check_run(store, em_esc), "T1")] == [
            "escalate"
        ]

        # Same EM firm breaching rf+CRP+300bp (11%) -> BLOCK
        em_bad = _tamper(
            em_row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update({"implied_g": 0.115}),
        )
        t1_em_bad = _by_id(dcf_check.check_run(store, em_bad), "T1")
        assert any(f.severity == "block" for f in t1_em_bad)


def test_t2_reinvestment_law_and_negative_wc_asset_light_guard(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME", "TRVL")) as store:
        # 1. Gordon Perpetuity with implied_RONIC = 190% (> 100%) -> HARD BLOCK (NVO-like failure)
        perp_high = synthetic.FCFF | {
            "terminal_method": "Perpetuity",
            "terminal_growth_g": 0.03,
            "terminal_capex_da": 1.05,  # tiny net reinvestment -> implied RONIC > 100%
        }
        r_high = kit.saved(store, "ACME", "fcff", perp_high)
        t2_high = _by_id(dcf_check.check_run(store, r_high), "T2")
        assert any(f.severity == "block" for f in t2_high)

        # 2. Severely negative reinvestment rate (-67%) on Gordon Perpetuity -> HARD BLOCK (MBGL-like)
        r_neg = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"terminal_method": "Perpetuity"})
        r_neg = _tamper(
            r_neg,
            lambda d: d["outputs"]["rows"][-1].update(
                {"ebit": 1000.0, "fcf": 1320.0, "da": 200.0, "revenue": 4000.0}
            ),
        )
        t2_neg = _by_id(dcf_check.check_run(store, r_neg), "T2")
        assert any(f.severity == "block" for f in t2_neg)

        # 3. Asset-light / negative-WC guard on Gordon Perpetuity (BKNG-like):
        #    da_10 / rev_10 < 2% AND rr_10 in (-0.10, 0] -> downgraded from BLOCK to ESCALATE!
        r_trvl = kit.saved(
            store, "TRVL", "fcff", synthetic.FCFF | {"terminal_method": "Perpetuity"}
        )
        r_trvl = _tamper(
            r_trvl,
            lambda d: d["outputs"]["rows"][-1].update(
                {"ebit": 1000.0, "fcf": 810.0, "da": 40.0, "revenue": 4000.0}
            ),
        )
        t2_trvl = _by_id(dcf_check.check_run(store, r_trvl), "T2")
        assert t2_trvl and all(f.severity == "escalate" for f in t2_trvl)


def test_t3_steady_state_capex_vs_da(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        # CapEx/D&A < 0.85 -> BLOCK
        r_blk = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"terminal_capex_da": 0.70})
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_blk), "T3"))

        # 0.85 <= CapEx/D&A < 1.00 -> ESCALATE
        r_esc = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"terminal_capex_da": 0.92})
        assert [f.severity for f in _by_id(dcf_check.check_run(store, r_esc), "T3")] == ["escalate"]

        # Ultra-asset-light (da_ratio < 1.5%) -> exempt
        r_light = kit.saved(
            store, "ACME", "fcff", synthetic.FCFF | {"da_ratio": 0.01, "terminal_capex_da": 0.70}
        )
        assert not _by_id(dcf_check.check_run(store, r_light), "T3")


def test_t4_ronic_bounds_and_shared_scalar_bear_capex_guard(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        # 1. RONIC = 190% (> 100%) -> BLOCK (NVO-like failure)
        r_190 = kit.saved(store, "ACME", "driver:acv", synthetic.ACV | {"ronic": 1.90})
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_190), "T4"))

        # 2. Base inc_ROIC < WACC while RONIC high -> BLOCK
        r_base = kit.saved(store, "ACME", "driver:acv", synthetic.ACV | {"ronic": 0.35})
        r_base = _tamper(
            r_base,
            lambda d: d["outputs"].update(
                {"new_capital_return": {"bear": 0.04, "base": 0.05, "bull": 0.25}}
            ),
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_base), "T4"))

        # 3. Heavy-CapEx bear case guard (GOOGL/META/TSM-like): bear inc_ROIC < WACC while
        #    base inc_ROIC >= WACC and RONIC is a single shared scalar -> ESCALATE (not BLOCK!)
        r_bear = _tamper(
            r_base,
            lambda d: d["outputs"].update(
                {"new_capital_return": {"bear": 0.04, "base": 0.28, "bull": 0.35}}
            ),
        )
        t4_bear = _by_id(dcf_check.check_run(store, r_bear), "T4")
        assert t4_bear and all(f.severity == "escalate" for f in t4_bear)


def test_t5_terminal_value_share_and_t6_handoff_continuity(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        row = kit.saved(store, "ACME", "fcff", synthetic.FCFF)
        # T5: TV/EV > 125% -> BLOCK
        r_t5 = _tamper(
            row,
            lambda d: d["outputs"].update(
                {"pv_flows_m": -4000.0, "pv_terminal_m": 14000.0, "operating_value_m": 10000.0}
            ),
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_t5), "T5"))

        # T6: implied_g > g_10 + 300bp -> BLOCK; +150bp -> ESCALATE; +50bp -> FLAG
        r_t6_blk = _tamper(
            row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update(
                {"implied_g": 0.085, "revenue_growth": 0.04}
            ),
        )
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_t6_blk), "T6")
        )
        r_t6_esc = _tamper(
            row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update(
                {"implied_g": 0.06, "revenue_growth": 0.04}
            ),
        )
        assert any(
            f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_t6_esc), "T6")
        )


# =============================================================================================
# 3. Pillar 2: Reinvestment, Capital Intensity & Solvency Laws (R1-R6)
# =============================================================================================


def test_r1_r2_t5_launch_capex_blowup_reproduction(tmp_path: Path) -> None:
    """Reproduces the historic launch-CapEx blowup (SPCX-like): huge Y1 CapEx/D&A trap (>4x),
    Y4+ CapEx/Rev > 150%, massive unfunded negative cash trough, and TV/EV > 125%."""
    with closing(kit.store_for(tmp_path, "LNCH")) as store:
        blowup = synthetic.FCFF | {
            "seg:Core:base": 15_000.0,
            "seg:Core:near": 0.45,
            "seg:Core:term": 0.10,
            "da_ratio": 0.10,
            "capex_y1_m": 40_000.0,  # ~20x D&A -> linear CapEx/D&A trap
            "terminal_capex_da": 1.2,
            "cash_m": 5_000.0,
            "exit_multiple": 25.0,
        }
        row = kit.saved(store, "LNCH", "fcff", blowup)
        report = dcf_check.check_run(store, row)
        block_ids = {f.id for f in report.blocks}
        assert {"R1", "R2", "T5"} <= block_ids


def test_r3_r4_r5_r6_capital_and_solvency_checks(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        # R3: negative Net PP&E -> BLOCK
        r_acv = kit.saved(store, "ACME", "driver:acv", synthetic.ACV)
        r_neg_ppe = _tamper(
            r_acv,
            lambda d: d["outputs"]["rows"][0].update({"depreciation": 500.0, "capex": 10.0}),
        )
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_neg_ppe), "R3")
        )

        # R4: capital-intensive Perpetuity >50% growth with <=0 net reinvestment -> ESCALATE
        r_fcff = kit.saved(
            store,
            "ACME",
            "fcff",
            synthetic.FCFF
            | {
                "terminal_method": "Perpetuity",
                "terminal_growth_g": 0.03,
                "da_ratio": 0.08,
                "capex_y1_m": 500.0,
                "terminal_capex_da": 0.90,
            },
        )
        assert any(
            f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_fcff), "R4")
        )

        # R5: negative balance-sheet WC account -> BLOCK
        r_neg_wc = _tamper(r_acv, lambda d: d["outputs"]["rows"][2].update({"receivables": -25.0}))
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_neg_wc), "R5")
        )

        # R6: share buyback when cash < 0 -> BLOCK
        r_bb = _tamper(
            r_acv,
            lambda d: (
                d["outputs"]["rows"][0].update({"shares": 100.0}),
                d["outputs"]["rows"][1].update({"shares": 95.0, "cash": -50.0, "owner_fcf": -10.0}),
            ),
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_bb), "R6"))


# =============================================================================================
# 4. Pillar 3: Currency & Discount-Rate Consistency Laws (D1-D6)
# =============================================================================================


def test_d1_us_10y_plus_crp_convention_and_stale_rf_block(tmp_path: Path) -> None:
    """Owner convention: non-USD reporters using US 10Y + country_risk_premium pass D1 cleanly;
    stale/wildly-off risk_free_rate (>200bp off US 10Y) or impossible rf hard-BLOCKs D1."""
    with closing(kit.store_for(tmp_path, "CHFC")) as store:
        _add_series(store, "macro:us_10y", "US10Y", "price", 4.30, unit="percent")
        # Non-USD reporter using US 10Y (4.30%) passes D1 cleanly under US 10Y + CRP convention
        chf_inputs = synthetic.FCFF | {"risk_free_rate": 0.043, "fx_to_usd": 1.12}
        row = kit.saved(store, "CHFC", "fcff", chf_inputs)
        row = _tamper(row, lambda d: d.update({"history": {"currency": "CHF", "rows": []}}))
        assert not _by_id(dcf_check.check_run(store, row), "D1")

        # Stale/corrupted risk_free_rate >200bp away from US 10Y hard-BLOCKs D1
        stale_inputs = synthetic.FCFF | {"risk_free_rate": 0.015, "fx_to_usd": 1.12}
        row_stale = kit.saved(store, "CHFC", "fcff", stale_inputs)
        d1_stale = _by_id(dcf_check.check_run(store, row_stale), "D1")
        assert any(f.severity == "block" for f in d1_stale)

        # Sub-risk-free cost_of_debt (>50bp below rf) is informational FLAG (legacy fixed tranches / FX);
        # physically invalid coupons (< 0% or > 25%) hard-BLOCK D1
        low_cod = synthetic.FCFF | {
            "risk_free_rate": 0.043,
            "total_debt_m": 5_000.0,
            "cost_of_debt": 0.025,
        }
        row_cod = kit.saved(store, "CHFC", "fcff", low_cod)
        d1_cod = _by_id(dcf_check.check_run(store, row_cod), "D1")
        assert d1_cod and all(f.severity == "flag" for f in d1_cod)

        bad_cod = kit.saved(store, "CHFC", "fcff", low_cod | {"cost_of_debt": 0.30})
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, bad_cod), "D1"))


def test_d2_levered_exit_irr_hurdle_and_unlevered_guard(tmp_path: Path) -> None:
    """Reproduces the historic levered Exit IRR vs WACC error (TDG-like) and verifies
    unlevered firms (Ke == WACC) never false-trigger."""
    with closing(kit.store_for(tmp_path, "LEVR")) as store:
        lev = synthetic.FCFF | {"total_debt_m": 20_000.0, "cost_of_debt": 0.055}
        row = kit.saved(store, "LEVR", "fcff", lev)
        # Fresh fcff run emits hurdle_basis="cost_of_equity" and hurdle_rate=Ke -> passes D2
        detail = dcf.detail_of(row)
        e10 = detail["outputs"]["exit"]["base"]["10"]
        assert e10["hurdle_basis"] == "cost_of_equity"
        assert e10["hurdle_rate"] == pytest.approx(detail["outputs"]["cost_of_equity"])
        assert not _by_id(dcf_check.check_run(store, row), "D2")

        # Tamper hurdle_basis to "wacc" -> BLOCK
        bad_basis = _tamper(
            row, lambda d: d["outputs"]["exit"]["base"]["10"].update({"hurdle_basis": "wacc"})
        )
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, bad_basis), "D2")
        )

        # Tamper hurdle_rate to WACC on levered firm -> BLOCK
        wacc_val = detail["outputs"]["wacc"]
        bad_rate = _tamper(
            row, lambda d: d["outputs"]["exit"]["base"]["10"].update({"hurdle_rate": wacc_val})
        )
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, bad_rate), "D2")
        )

        # Unlevered firm (debt == 0 -> Ke == WACC) never false-triggers D2
        unlev = synthetic.FCFF | {"total_debt_m": 0.0}
        r_unlev = kit.saved(store, "LEVR", "fcff", unlev)
        assert not _by_id(dcf_check.check_run(store, r_unlev), "D2")


def test_d3_d4_d5_d6_discount_and_currency_checks(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME", "NVO")) as store:
        # D3: rep_ccy != quote_ccy with fx == 1.0 -> BLOCK
        row = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"fx_to_usd": 1.0})
        r_d3 = _tamper(row, lambda d: d.update({"history": {"currency": "EUR", "rows": []}}))
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_d3), "D3"))

        # D4: beta > 4.0 -> BLOCK; EM r_f > 8% + CRP > 2% -> ESCALATE
        r_d4_blk = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"beta": 4.5})
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_d4_blk), "D4")
        )
        r_d4_esc = kit.saved(
            store,
            "ACME",
            "fcff",
            synthetic.FCFF | {"risk_free_rate": 0.10, "country_risk_premium": 0.03},
        )
        assert any(
            f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_d4_esc), "D4")
        )

        # D5: tax >= 60% -> BLOCK; tax < 10% -> ESCALATE; 13% low-tax domicile -> clean
        r_d5_blk = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"tax_rate": 0.62})
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_d5_blk), "D5")
        )
        r_d5_ok = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"tax_rate": 0.13})
        assert not _by_id(dcf_check.check_run(store, r_d5_ok), "D5")

        # D6: adr_ratio contradicts verified issuers.json (NVO adr_ratio == 1.0) -> BLOCK
        #     and fx_to_usd off stored FX quote > 15% -> ESCALATE
        _add_series(store, "fx:DKKUSD", None, "fx", 0.15, unit="rate")
        r_d6 = kit.saved(
            store,
            "NVO",
            "fcff",
            synthetic.FCFF | {"adr_ratio": 5.0, "fx_to_usd": 0.20, "risk_free_rate": 0.026},
        )
        d6 = _by_id(dcf_check.check_run(store, r_d6), "D6")
        assert any(f.severity == "block" for f in d6)
        assert any(f.severity == "escalate" for f in d6)


# =============================================================================================
# 5. Pillar 4: Capital Structure, Debt, Leases, SBC & Share-Count Laws (K1-K6)
# =============================================================================================


def test_k1_k2_k3_k4_k5_k6_capital_structure_checks(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        _add_fact(store, "ACME", "fin:revenue", "2025-12-31", "FY", 12_000e6)
        _add_fact(store, "ACME", "fin:operating_income", "2025-12-31", "FY", 2_400e6)
        _add_fact(store, "ACME", "fin:stock_based_compensation", "2025-12-31", "FY", 600e6)
        _add_fact(store, "ACME", "fin:total_debt", "2025-12-31", "FY", 8_000e6)
        _add_fact(store, "ACME", "fin:cash_and_equivalents", "2025-12-31", "FY", 2_000e6)
        _add_fact(store, "ACME", "fin:weighted_avg_shares_diluted", "2025-12-31", "FY", 500e6)
        _add_fact(store, "ACME", "fin:noncontrolling_interest", "2025-12-31", "FY", 10_000e6)
        _add_fact(store, "ACME", "fin:research_and_development", "2025-12-31", "FY", 1_800e6)

        # K1 (omitted >10% filing debt), K2 (double-charging SBC), K3 (>25% share drift),
        # K4 (strategic_investments_m ignored by fcff + cash > 105% filing), K5 (NCI > 10% EV)
        bad_fcff = synthetic.FCFF | {
            "total_debt_m": 2_000.0,  # omits 6,000m of 8,000m filing debt -> K1 BLOCK
            "near_op_margin": 0.20,  # GAAP is 20% and near_sbc_pct is 5% -> K2 BLOCK
            "near_sbc_pct": 0.05,
            "diluted_shares_m": 300.0,  # 40% off 500m filing -> K3 BLOCK
            "strategic_investments_m": 500.0,  # ignored by fcff -> K4 BLOCK
            "cash_m": 2_500.0,  # 125% of filing cash 2,000m -> K4 ESCALATE
        }
        row = kit.saved(store, "ACME", "fcff", bad_fcff)
        rep = dcf_check.check_run(store, row)
        assert any(f.severity == "block" for f in _by_id(rep, "K1"))
        assert any(f.severity == "block" for f in _by_id(rep, "K2"))
        assert any(f.severity == "block" for f in _by_id(rep, "K3"))
        assert any(f.severity == "block" for f in _by_id(rep, "K4"))
        assert any(f.severity == "escalate" for f in _by_id(rep, "K4"))
        assert any(f.severity == "block" for f in _by_id(rep, "K5"))

        # K6: R&D > 3% historically drops > 75% in Y1 without capitalize_rd -> BLOCK
        bad_rd = synthetic.ACV | {
            "base:research_development:y1": 0.02,  # historical is 15% -> drops 87%
            "diluted_shares_m": 95.0,
            "basic_shares_m": 100.0,  # also tests K3 diluted < basic -> BLOCK
        }
        r_rd = kit.saved(store, "ACME", "driver:acv", bad_rd)
        rep_rd = dcf_check.check_run(store, r_rd)
        assert any(f.severity == "block" for f in _by_id(rep_rd, "K6"))
        assert any(f.severity == "block" for f in _by_id(rep_rd, "K3"))


# =============================================================================================
# 6. Pillar 5: Near-Term Reality, Stub & Scenario Consistency Laws (N1-N5)
# =============================================================================================


def test_n1_bear_q4_collapse_seasonal_guard_and_s1_dedup(tmp_path: Path) -> None:
    """Reproduces the historic bear-Q4 collapse (RDDT-like), verifies seasonal Q4 businesses
    (BKNG-like) never false-trigger, and verifies N1 skips duplicate rem_rev<=0 when fy1_stub
    already covers it for driver:*."""
    with closing(kit.store_for(tmp_path, "SOCL", "SEAS")) as store:
        # SOCL: Q3 2026 rev = 400m, prior Q4 2025 rev = 380m, 9M YTD = 1050m.
        # Bear FY1 = 1200m -> implied Q4 = 150m (-61% YoY AND -62.5% QoQ -> BLOCK!)
        _add_fact(store, "SOCL", "fin:revenue", "2025-12-31", "Q4", 380e6)
        _add_fact(store, "SOCL", "fin:revenue", "2026-09-30", "Q3", 400e6)
        r_socl = kit.saved(store, "SOCL", "driver:acv", synthetic.ACV)
        r_socl = _tamper(
            r_socl,
            lambda d: (
                d.update(
                    {
                        "history": {
                            "currency": "USD",
                            "rows": [{"key": "revenue", "cells": {"ytd": {"value": 1050.0}}}],
                        }
                    }
                ),
                d["inputs"].update(
                    {
                        "open:core_acv_m": 1200.0,
                        "open:revenue_m": 1150.0,
                        "bear:lost_customers:y1": 0.15,
                        "bear:expansion:y1": 0.05,
                    }
                ),
            ),
        )
        n1_socl = _by_id(dcf_check.check_run(store, r_socl), "N1")
        assert any(f.severity == "block" for f in n1_socl)

        # Coordination with S1: when outputs["fy1_stub"][case]["stub_revenue_m"] <= 0 on driver:*,
        # N1 skips emitting a duplicate rem_rev <= 0 block
        r_dedup = _tamper(
            r_socl,
            lambda d: (
                d["history"]["rows"][0]["cells"]["ytd"].update({"value": 5000.0}),
                d["outputs"].update(
                    {
                        "fy1_stub": {
                            "bear": {"stub_revenue_m": -100.0},
                            "base": {"stub_revenue_m": -100.0},
                            "bull": {"stub_revenue_m": -100.0},
                        }
                    }
                ),
            ),
        )
        assert not _by_id(dcf_check.check_run(store, r_dedup), "N1")

        # Seasonal business (BKNG-like): Q3 peak = 800m, prior Q4 = 320m, 9M YTD = 1700m,
        # FY1 = 2030m -> implied Q4 = 330m (-59% QoQ from summer peak, +3% YoY!) -> ZERO N1!
        _add_fact(store, "SEAS", "fin:revenue", "2025-12-31", "Q4", 320e6)
        _add_fact(store, "SEAS", "fin:revenue", "2026-09-30", "Q3", 800e6)
        seas_in = synthetic.FCFF | {
            "valuation_date": dt.date(2026, 11, 20).toordinal(),
            "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
            "ytd:quarters": 3,
            "ytd:revenue_m": 1700.0,
            "seg:Core:base": 1800.0,
            "seg:Core:near": 0.12,
            "seg:New:base": 0.0,
        }
        r_seas = kit.saved(store, "SEAS", "fcff", seas_in)
        assert not _by_id(dcf_check.check_run(store, r_seas), "N1")


def test_n2_n3_n4_n5_and_mega_scale_guard(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME", "MEGA", "ROYL")) as store:
        # N2: ytd:* disagrees >1% with store facts -> BLOCK
        kit.evidence(store, "ACME")
        r_n2 = kit.saved(
            store, "ACME", "driver:acv", synthetic.ACV | {"ytd:operating_cash_flow_m": 310.0}
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_n2), "N2"))

        # N3: FV monotonicity on fcff -> BLOCK
        r_n3 = kit.saved(store, "ACME", "fcff", synthetic.FCFF)
        r_n3 = _tamper(
            r_n3,
            lambda d: d["scenarios"].update(
                {"bear": {"value_per_share": 90.0}, "base": {"value_per_share": 60.0}}
            ),
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_n3), "N3"))

        # N4: Mega-scale guard (AMZN-like: starts at $750B growing ~9.5% to ~$1.7T -> < 3x rev1,
        #     so NO N4 false escalation!)
        mega_in = synthetic.FCFF | {
            "seg:Core:base": 700_000.0,
            "seg:Core:near": 0.11,
            "seg:Core:term": 0.08,
            "seg:New:base": 50_000.0,
            "seg:New:near": 0.12,
            "seg:New:term": 0.08,
        }
        r_mega = kit.saved(store, "MEGA", "fcff", mega_in)
        assert not _by_id(dcf_check.check_run(store, r_mega), "N4")

        # N4: Runaway scale > max($3T, 5x rev1) -> BLOCK
        runaway = synthetic.FCFF | {
            "seg:Core:base": 500_000.0,
            "seg:Core:near": 0.45,
            "seg:Core:term": 0.25,
            "seg:New:base": 0.0,
        }
        r_run = kit.saved(store, "MEGA", "fcff", runaway)
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_run), "N4"))

        # N4: Non-royalty EBIT margin > 85% -> BLOCK; royalty firm exempt
        r_royl = kit.saved(
            store,
            "ROYL",
            "fcff",
            synthetic.FCFF
            | {"near_op_margin": 0.88, "terminal_op_margin": 0.88, "business_model": "royalty"},
        )
        assert not _by_id(dcf_check.check_run(store, r_royl), "N4")

        # N5: balance sheet > 120 days behind latest admitted filing -> ESCALATE
        _add_fact(store, "MEGA", "fin:revenue", "2026-09-30", "Q3", 200_000e6)
        r_stale = kit.saved(
            store,
            "MEGA",
            "fcff",
            synthetic.FCFF,
            source={"balance_as_of": "2025-12-31"},
        )
        assert any(
            f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_stale), "N5")
        )


# =============================================================================================
# 7. Pillar 6: Exit Multiple <-> Fundamental Driver Equivalence (X1-X4)
# =============================================================================================


def test_x1_x2_x3_x4_exit_equivalence_checks(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        row = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"exit_multiple_y5": 16.0})
        # X1: no real KVD root when RONIC > WACC -> BLOCK; Y10 exit P/E > 80x on <15% growth -> BLOCK
        r_x1 = _tamper(
            row,
            lambda d: d["outputs"]["exit"]["base"]["10"].update(
                {"implied_g": None, "implied_exit_pe": 95.0, "revenue_growth": 0.05}
            ),
        )
        x1 = _by_id(dcf_check.check_run(store, r_x1), "X1")
        assert len([f for f in x1 if f.severity == "block"]) == 2

        # X2: decelerating growth (g5-g10 > 3pp) & flat margin yet M10 > 1.05 * M5 -> ESCALATE
        r_x2 = _tamper(
            row,
            lambda d: (
                d["outputs"]["exit"]["base"]["5"].update(
                    {"exit_multiple": 12.0, "revenue_growth": 0.14}
                ),
                d["outputs"]["exit"]["base"]["10"].update(
                    {"exit_multiple": 16.0, "revenue_growth": 0.05}
                ),
            ),
        )
        assert any(f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_x2), "X2"))

        # X3: Y5 exit PV diverges > 50% from 10Y DCF -> BLOCK
        r_x3 = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"exit_multiple_y5": 2.0})
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_x3), "X3"))

        # X4: Exit multiple > 25% outside H-model fade band -> ESCALATE (never BLOCK)
        r_x4 = kit.saved(store, "ACME", "fcff", synthetic.FCFF | {"exit_multiple": 25.0})
        x4 = _by_id(dcf_check.check_run(store, r_x4), "X4")
        assert any(f.severity == "escalate" for f in x4)
        assert all(f.severity != "block" for f in x4)


# =============================================================================================
# 8. All 6 Pipeline Shift-Left Fixes
# =============================================================================================


def test_shift_left_1_fcff_ke_wacc_fx_diagnostics_cross_check_and_curvature(
    tmp_path: Path,
) -> None:
    # fcff_wacc applies fx_to_usd even when adr_ratio is omitted
    with_adr = synthetic.FCFF | {"adr_ratio": 1.0, "fx_to_usd": 0.15, "price": 9.0}
    no_adr = synthetic.FCFF | {"fx_to_usd": 0.15, "price": 9.0}
    assert dcf.fcff_wacc(no_adr) == pytest.approx(dcf.fcff_wacc(with_adr), rel=1e-12)

    out = dcf.fcff(synthetic.FCFF)
    assert out["cost_of_equity"] == pytest.approx(dcf.capm(synthetic.FCFF))
    assert out["growth_fade_curvature"] == pytest.approx(2.0)
    assert out["exit"]["base"]["10"]["hurdle_basis"] == "cost_of_equity"
    assert out["exit"]["base"]["10"]["hurdle_rate"] == pytest.approx(out["cost_of_equity"])

    with closing(kit.store_for(tmp_path, "ACME")) as store:
        base_row = kit.saved(store, "ACME", "fcff", synthetic.FCFF)
        preview = dcf.run("fcff", synthetic.FCFF)
        diag, _ = dcf_diagnostics.compute(
            store, "ACME", "fcff", base_row, synthetic.FCFF, preview, None, ON
        )
        assert diag["cost_of_equity"] == pytest.approx(round(out["cost_of_equity"], 4))
        assert diag["growth_fade_curvature"] == 2.0
        assert "cross_check" in diag and "base" in diag["cross_check"]
        assert diag["cross_check"]["base"]["method"] == "perpetuity"


def test_shift_left_2_dcf_edit_refreshes_diagnostics_and_facts_summary(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        kit.saved(store, "ACME", "fcff", synthetic.FCFF)
        stale_ap = {
            "diagnostics": {"base_value_per_share": 1.23},
            "facts_summary": {"headline": {"base": 1.23}},
        }
        edited = dcf.edit(
            store,
            "ACME",
            {"exit_multiple": "16.0"},
            on=ON,
            note={"assumption_pass": stale_ap},
        )
        assert isinstance(edited, sqlite3.Row)
        detail = dcf.detail_of(edited)
        ap = detail["source"]["assumption_pass"]
        assert ap["diagnostics"]["base_value_per_share"] == pytest.approx(
            round(float(edited["value"]), 2)
        )
        assert ap["facts_summary"]["headline"]["base"] == pytest.approx(float(edited["value"]))

        # Plain owner edit also stores fresh top-level diagnostics & facts_summary
        plain = dcf.edit(store, "ACME", {"exit_multiple": "15.0"}, on=ON)
        assert isinstance(plain, sqlite3.Row)
        p_src = dcf.detail_of(plain)["source"]
        assert p_src["diagnostics"]["base_value_per_share"] == pytest.approx(
            round(float(plain["value"]), 2)
        )
        assert p_src["facts_summary"]["headline"]["base"] == pytest.approx(float(plain["value"]))


def test_shift_left_3_us_10y_base_risk_free_rate_lookup(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "CHFC", "ACME")) as store:
        rid_us = _add_series(store, "macro:us_10y", "US10Y", "price", 4.40, unit="percent")
        # Owner convention: non-USD without explicit macro:10y_chf uses US 10Y (+ CRP)
        rf_chf, cite_chf = dcf.risk_free_rate_for(store, "CHFC", "CHF", on=ON)
        assert rf_chf == pytest.approx(0.044)
        assert cite_chf == f"[s:{rid_us}]"

        # If macro:10y_chf is explicitly stored, it is honored and normalized with its cite
        rid = _add_series(store, "macro:10y_chf", "CHF10Y", "price", 0.65, unit="percent")
        rf_chf2, cite_chf2 = dcf.risk_free_rate_for(store, "CHFC", "CHF", on=ON)
        assert rf_chf2 == pytest.approx(0.0065)
        assert cite_chf2 == f"[s:{rid}]"

        # USD resolves macro:us_10y normalized to decimal
        rf_usd, cite_usd = dcf.risk_free_rate_for(store, "ACME", "USD", on=ON)
        assert rf_usd == pytest.approx(0.044)
        assert cite_usd == f"[s:{rid_us}]"


def test_shift_left_4_primary_filing_provenance_for_carried_balance_sheet_inputs(
    tmp_path: Path,
) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        f_cash = _add_fact(store, "ACME", "fin:cash_and_equivalents", "2025-12-31", "FY", 500e6)
        f_debt = _add_fact(store, "ACME", "fin:total_debt", "2025-12-31", "FY", 400e6)
        f_sh = _add_fact(
            store,
            "ACME",
            "fin:weighted_avg_shares_diluted",
            "2025-12-31",
            "FY",
            105e6,
            unit="shares",
        )
        f_strat = _add_fact(store, "ACME", "fin:long_term_investments", "2025-12-31", "FY", 50e6)
        prior_source = {
            "reasons": {
                "strategic_investments_m": "Carried from prior run [s:999]",
                "total_debt_m": "Carried from [s:999]",
            }
        }
        prov = dcf_assume.resolve_carried_provenance(store, "ACME", synthetic.ACV, prior_source, ON)
        assert prov["cash_m"] == f"[f:{f_cash}]"
        assert prov["total_debt_m"] == f"[f:{f_debt}]"
        assert prov["diluted_shares_m"] == f"[f:{f_sh}]"
        assert prov["strategic_investments_m"] == f"[f:{f_strat}]"
        # None of the resolved citations cite [s:...]
        assert all("[s:" not in v for v in prov.values())


def test_shift_left_5_stub_only_y1_bear_bull_shocks(tmp_path: Path) -> None:
    spec = dcf_drivers.load_spec("NOW")
    assert spec is not None
    # With 9M YTD (ytd:quarters = 3), remaining fraction is 1/4 (25%).
    # A crazy -20pp Year-1 bear expansion shock gets bounded to 25% of full-year shock band.
    proposed = {
        "base:expansion:y1": "0.20",
        "base:expansion:y2": "0.18",
        "bear:expansion:y1": "0.00",  # -20pp full-year shock!
        "bear:expansion:y2": "0.10",  # -8pp Y2 spread
        "bull:expansion:y1": "0.40",  # +20pp full-year shock!
        "bull:expansion:y2": "0.24",
    }
    bounded = dcf_assume.bound_stub_y1_shocks(proposed, synthetic.ACV, "driver:acv", spec)
    assert float(bounded["bear:expansion:y1"]) == pytest.approx(0.15)  # 0.20 - 0.25 * 0.20
    assert float(bounded["bull:expansion:y1"]) == pytest.approx(0.25)  # 0.20 + 0.25 * 0.20

    with closing(kit.store_for(tmp_path, "NOW")) as store:
        ctx = dcf_assume.context(store, "NOW", dict(synthetic.ACV), on=ON, spec=spec)
        assert "YTD STUB CONSTRAINT" in ctx and "25%" in ctx


def test_shift_left_6_own_historical_pe_and_ev_ebitda_with_window_in_context(
    tmp_path: Path,
) -> None:
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        for yr, px, ebit, da, ni in (
            (2021, 40.0, 2000e6, 400e6, 1500e6),
            (2022, 50.0, 2200e6, 450e6, 1700e6),
            (2023, 60.0, 2500e6, 500e6, 2000e6),
            (2024, 72.0, 2800e6, 550e6, 2300e6),
            (2025, 80.0, 3100e6, 600e6, 2600e6),
        ):
            end = f"{yr}-12-31"
            _add_series(store, "price:ACME", "ACME", "price", px, end, unit="USD", currency="USD")
            _add_fact(store, "ACME", "fin:operating_income", end, "FY", ebit)
            _add_fact(store, "ACME", "fin:depreciation_and_amortization", end, "FY", da)
            _add_fact(store, "ACME", "fin:net_income", end, "FY", ni)
            _add_fact(
                store, "ACME", "fin:weighted_avg_shares_diluted", end, "FY", 500e6, unit="shares"
            )
            _add_fact(store, "ACME", "fin:total_debt", end, "FY", 3000e6)
            _add_fact(store, "ACME", "fin:cash_and_equivalents", end, "FY", 2000e6)
        ctx = dcf_assume.context(store, "ACME", dict(synthetic.FCFF), on=ON)
        assert "own historical P/E (4Y window" in ctx
        assert "own historical EV/EBITDA (4Y window" in ctx
        assert "median" in ctx and "min" in ctx and "max" in ctx


# =============================================================================================
# 9. Independent Review Regression Tests (P0 #1-#4, P1 #5-#10, P2 polish)
# =============================================================================================


def test_p0_1_fcff_perpetuity_without_exit_multiple_never_crashes(tmp_path: Path) -> None:
    """P0 #1: fcff Perpetuity runs lacking exit_multiple/terminal_basis must not crash
    value_of, check_run, preview_flags, or dcf_diagnostics.compute."""
    perp_only = {
        k: v
        for k, v in synthetic.FCFF.items()
        if k not in ("exit_multiple", "exit_multiple_y5", "terminal_basis")
    } | {"terminal_method": "Perpetuity", "terminal_growth_g": 0.025, "terminal_capex_da": 2.0}
    assert dcf.value_of("fcff", {**perp_only, "terminal_method": "Exit multiple"}) is None
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        row = kit.saved(store, "ACME", "fcff", perp_only)
        rep = dcf_check.check_run(store, row)
        assert isinstance(rep, dcf_check.Report)
        preview: dict[str, Any] = {**dcf.run("fcff", perp_only), "source": {}}
        assert isinstance(dcf_check.preview_flags("ACME", "fcff", preview), list)
        diag, _ = dcf_diagnostics.compute(store, "ACME", "fcff", row, perp_only, preview, None, ON)
        assert diag["cross_check"]["base"] is None


def test_p0_2_n4_locally_quoted_non_usd_revenue_converts_or_skips(tmp_path: Path) -> None:
    """P0 #2: Locally quoted JPY firm with 15T JPY (~$100B USD) must NOT be treated as $15T USD
    when no FX rate is stored, and must convert via stored fx:JPYUSD when present; dimensionless
    EBIT margin ceiling still fires regardless."""
    with closing(kit.store_for(tmp_path, "JPCO")) as store:
        jpy_in = synthetic.FCFF | {
            "seg:Core:base": 10_000_000.0,  # 10T JPY (~$67B USD)
            "seg:Core:near": 0.08,
            "seg:Core:term": 0.04,
            "seg:New:base": 0.0,
            "risk_free_rate": 0.012,
            "fx_to_usd": 1.0,
        }
        row = kit.saved(store, "JPCO", "fcff", jpy_in, source={"quote_currency": "JPY"})
        row = _tamper(row, lambda d: d.update({"history": {"currency": "JPY", "rows": []}}))
        # Without fx:JPYUSD in store -> USD revenue ceiling skipped cleanly (no false BLOCK!)
        assert not _by_id(dcf_check.check_run(store, row), "N4")

        # Dimensionless EBIT margin > 85% still blocks even without FX
        row_hi_m = _tamper(
            row,
            lambda d: d["outputs"]["rows"][-1].update(
                {"ebit": float(d["outputs"]["rows"][-1]["revenue"]) * 0.90}
            ),
        )
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, row_hi_m), "N4")
        )

        # With fx:JPYUSD = 0.0067 -> ~$67B starting -> ~$115B Y10 -> passes cleanly
        _add_series(store, "fx:JPYUSD", "JPYUSD", "fx", 0.0067, unit="rate")
        assert not _by_id(dcf_check.check_run(store, row), "N4")


def test_p0_3_d3_blocks_non_parity_usd_pegs_and_allows_parity(tmp_path: Path) -> None:
    """P0 #3: HKD/AED/SAR/QAR pegged at non-1.0 FX MUST block D3 when fx_to_usd == 1.0,
    while 1:1 USD parity currencies (PAB/BMD) pass."""
    with closing(kit.store_for(tmp_path, "HKCO", "PACO")) as store:
        r_hk = kit.saved(store, "HKCO", "fcff", synthetic.FCFF | {"fx_to_usd": 1.0})
        r_hk = _tamper(r_hk, lambda d: d.update({"history": {"currency": "HKD", "rows": []}}))
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_hk), "D3"))

        r_pa = kit.saved(store, "PACO", "fcff", synthetic.FCFF | {"fx_to_usd": 1.0})
        r_pa = _tamper(r_pa, lambda d: d.update({"history": {"currency": "PAB", "rows": []}}))
        assert not _by_id(dcf_check.check_run(store, r_pa), "D3")


def test_p0_4_t2_driver_mature_gordon_does_not_false_block_on_deferred_tax(
    tmp_path: Path,
) -> None:
    """P0 #4: driver:* mature Gordon TV enforces RR = g / ronic analytically; deferred_tax_share
    making Y10 owner_ufcf >= nopat must NOT false-block T2 when g / ronic < 1.0."""
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        mature = synthetic.ACV_CORE | {
            "company_class": "mature",
            "long_run_g": 0.025,
            "ronic": 0.25,
            "deferred_tax_share": 0.20,
        }
        row = kit.saved(store, "ACME", "driver:acv", mature)
        assert not _by_id(dcf_check.check_run(store, row), "T2")


def test_p1_5_own_historical_multiples_scales_millions_and_skips_unadjusted_splits(
    tmp_path: Path,
) -> None:
    """P1 #5: _own_historical_multiples uses scale_millions (USD_m), historical FX, and skips
    unadjusted split-distorted years (>1.8x share jump)."""
    with closing(kit.store_for(tmp_path, "ACME")) as store:
        # 2022 has a 4x pre-split share count (unrecorded split); 2023-2025 are clean at 500m
        for yr, px, sh_m, ebit_m, da_m, ni_m in (
            (2022, 50.0, 125.0, 2000.0, 400.0, 1500.0),  # 4x jump vs 500m -> skipped!
            (2023, 60.0, 500.0, 2500.0, 500.0, 2000.0),  # P/E = 15.0x
            (2024, 72.0, 500.0, 2800.0, 550.0, 2400.0),  # P/E = 15.0x
            (2025, 80.0, 500.0, 3100.0, 600.0, 2666.7),  # P/E = 15.0x
        ):
            end = f"{yr}-12-31"
            _add_series(store, "price:ACME", "ACME", "price", px, end, unit="USD", currency="USD")
            _add_fact(store, "ACME", "fin:operating_income", end, "FY", ebit_m, unit="USD_m")
            _add_fact(
                store, "ACME", "fin:depreciation_and_amortization", end, "FY", da_m, unit="USD_m"
            )
            _add_fact(store, "ACME", "fin:net_income", end, "FY", ni_m, unit="USD_m")
            _add_fact(
                store,
                "ACME",
                "fin:weighted_avg_shares_diluted",
                end,
                "FY",
                sh_m * 1e6,
                unit="shares",
            )
            _add_fact(store, "ACME", "fin:total_debt", end, "FY", 3000.0, unit="USD_m")
            _add_fact(store, "ACME", "fin:cash_and_equivalents", end, "FY", 2000.0, unit="USD_m")
        ctx = dcf_assume.context(store, "ACME", dict(synthetic.FCFF), on=ON)
        assert "own historical P/E (2Y window, 2023-12 to 2025-12, n=3): median 15.0x" in ctx
        assert "own historical EV/EBITDA (2Y window, 2023-12 to 2025-12, n=3):" in ctx


def test_p1_6_p1_7_p1_9_p1_10_and_p2_review_regressions(tmp_path: Path) -> None:
    # P1 #9: S1 included in SAVE_GATE_IDS
    assert "S1" in dcf_check.SAVE_GATE_IDS

    # P1 #6: preview_flags respects quote_currency, and _review_prompt labels severity & deduplicates
    jpy_preview: dict[str, Any] = {
        **dcf.run("fcff", synthetic.FCFF | {"fx_to_usd": 1.0, "risk_free_rate": 0.012}),
        "history": {"currency": "JPY", "rows": []},
        "source": {},
    }
    pf = dcf_check.preview_flags("JPCO", "fcff", jpy_preview, quote_currency="JPY")
    assert "D3" not in {f.id for f in pf}

    dup_flags = [
        dcf_check.Finding("W5", "flag", ("run:exit:bear:10",), "bear implied_g > base"),
        dcf_check.Finding("N3", "escalate", ("run:exit:bear:10",), "Year-10 bear implied_g > base"),
        dcf_check.Finding("T3", "block", ("run:rows:y10",), "CapEx/D&A below 0.85x"),
    ]
    ev = dcf_assume._Evidence("", (), ())  # pyright: ignore[reportPrivateUsage]
    p2 = dcf_assume._review_prompt(  # pyright: ignore[reportPrivateUsage]
        "ACME", "pass1", {}, {}, [], ev, check_flags=dup_flags
    )
    assert "[BLOCK] T3:" in p2
    assert "BLOCK findings MUST be fixed in the model levers/inputs" in p2
    assert "[ESCALATE] N3:" in p2
    assert "W5:" not in p2  # deduplicated against N3

    # P1 #7: resolve_carried_provenance never attaches stale/mismatched facts or keyword passages
    with closing(kit.store_for(tmp_path, "ACME", "TSM")) as store:
        # Stale fact (>18m old) and mismatched value (>10% off) must NOT be auto-attached
        _add_fact(store, "ACME", "fin:long_term_investments", "2023-12-31", "FY", 50e6)
        _add_fact(store, "ACME", "fin:strategic_investments", "2025-12-31", "FY", 900e6)
        issuer_id = store.issuer_id("ACME")
        assert issuer_id is not None
        store.begin()
        doc_id = store.insert_one(
            "documents", {"issuer_id": issuer_id, "kind": "sec_annual_report", "source": "sec"}
        )
        store.insert_one(
            "passages",
            {
                "document_id": doc_id,
                "kind": "note",
                "speaker": "",
                "locator_json": "{}",
                "text": "Our strategic investments are discussed in Note 6.",
            },
        )
        store.commit()
        prov = dcf_assume.resolve_carried_provenance(
            store, "ACME", synthetic.ACV | {"strategic_investments_m": 50.0}, {}, ON
        )
        assert "strategic_investments_m" not in prov

        # P1 #10: K5 scales USD_m properly and K1 sums current + non-current operating leases
        _add_fact(
            store, "ACME", "fin:noncontrolling_interest", "2025-12-31", "FY", 10_000.0, unit="USD_m"
        )
        _add_fact(
            store,
            "ACME",
            "fin:operating_lease_liability_current",
            "2025-12-31",
            "FY",
            1_500.0,
            unit="USD_m",
        )
        _add_fact(
            store,
            "ACME",
            "fin:operating_lease_liability_non_current",
            "2025-12-31",
            "FY",
            2_500.0,
            unit="USD_m",
        )
        r_k = kit.saved(
            store,
            "ACME",
            "fcff",
            synthetic.FCFF,
            source={"lease_check": "operating leases double counted"},
        )
        rep_k = dcf_check.check_run(store, r_k)
        assert any(f.severity == "block" for f in _by_id(rep_k, "K5"))
        assert any(f.severity == "escalate" for f in _by_id(rep_k, "K1"))

        # P2: T1 checks g >= wacc - 50bp even when r_f is absent & names actual key (g_term)
        r_plat = kit.saved(store, "ACME", "platform_fcfe", synthetic.PLATFORM)
        r_plat_bad = _tamper(
            r_plat,
            lambda d: (
                d["inputs"].pop("risk_free_rate", None),
                d["inputs"].update({"g_term": 0.138}),  # ke = 0.14 -> within 50bp!
            ),
        )
        t1_p = _by_id(dcf_check.check_run(store, r_plat_bad), "T1")
        assert any(f.severity == "block" and f.cells == ("run:inputs:g_term",) for f in t1_p)

        # P2: D6 catches omitted adr_ratio (default 1.0) on USD-quoted ADR (TSM verified adr_ratio=5.0)
        r_tsm = kit.saved(
            store,
            "TSM",
            "fcff",
            synthetic.FCFF | {"risk_free_rate": 0.016, "fx_to_usd": 0.031},  # adr_ratio omitted!
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_tsm), "D6"))

        # P2: R5 catches negative year-indexed WC pct (receivables_pct:3 = -0.05)
        r_r5 = kit.saved(store, "ACME", "driver:acv", synthetic.ACV)
        r_r5 = _tamper(r_r5, lambda d: d["inputs"].update({"receivables_pct:3": -0.05}))
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_r5), "R5"))
