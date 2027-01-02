"""Regression and contract tests for Shift-Left Wave 2 (all 7 systemic root causes).

Covers:
1. Auto-refresh of stale ``ytd:*`` inputs and credit-sleeve OCF exemption in ``N2``.
2. Total liquid cash ceiling (``max(cash+st_inv, combined) + marketable_securities_non_current``)
   in ``K4`` and ``dcf.seed()``, with strategic-investment double-count guard.
3. Verified ``[p:id]`` footnote provenance preservation across carried runs and ``dcf.edit()``,
   plus Pass 1 prompt instructions and ``_has_primary_cite`` key scoping.
4. ``K3`` upward-drift guard for GAAP loss anti-dilution traps and verified share-count cites.
5. Per-case ``bear:ronic`` / ``base:ronic`` / ``bull:ronic`` and Bear auto-cap in
   ``dcf_drivers.py``, ``dcf_exit.py``, and ``T4``.
6. Non-USD borrower cost-of-debt scoping in ``D1`` (US 10Y + CRP convention).
7. ``fcff`` Perpetuity KVD reinvestment/CapEx floor and deterministic post-Pass-2 gate repair.
"""

from __future__ import annotations

import datetime as dt
import json
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import dcf, dcf_assume, dcf_check, dcf_drivers, dcf_exit, dcf_terminal, llm
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic
from kernel.tests.test_dcf_drivers import SETS

ON = kit.ON


def _by_id(report: dcf_check.Report, check_id: str) -> list[dcf_check.Finding]:
    return [f for f in report.findings if f.id == check_id]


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
) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    if store.in_transaction:
        store.commit()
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
            "raw_label": "",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    return fid


def _add_passage(store: KernelStore, ticker: str, text: str) -> int:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    if not store.in_transaction:
        store.begin()
    doc_id = store.insert_one(
        "documents", {"issuer_id": issuer_id, "kind": "sec_annual_report", "source": "sec"}
    )
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "note",
            "speaker": "",
            "locator_json": "{}",
            "text": text,
        },
    )
    store.commit()
    return pid


# --- Fix 1: Stale ytd:* refresh & credit-sleeve OCF exemption in N2 --------------------------


def test_fix1_refresh_ytd_and_credit_sleeve_n2(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "ACME", "CRED")) as store:
        for q, end, rev, ocf, capex, sbc in (
            ("Q1", "2026-03-31", 100e6, 30e6, -10e6, 5e6),
            ("Q2", "2026-06-30", 120e6, 35e6, -12e6, 6e6),
        ):
            _add_fact(store, "ACME", "fin:revenue", end, q, rev)
            _add_fact(store, "ACME", "fin:net_cash_from_operating", end, q, ocf)
            _add_fact(store, "ACME", "fin:capital_expenditure", end, q, capex)
            _add_fact(store, "ACME", "fin:stock_based_compensation", end, q, sbc)
            _add_fact(store, "CRED", "fin:revenue", end, q, rev)
            _add_fact(store, "CRED", "fin:net_cash_from_operating", end, q, ocf)
            _add_fact(store, "CRED", "fin:capital_expenditure", end, q, capex)
            _add_fact(store, "CRED", "fin:stock_based_compensation", end, q, sbc)

        stale_in = synthetic.ACV | {
            "valuation_date": dt.date(2026, 8, 10).toordinal(),
            "balance_date": dt.date(2026, 6, 30).toordinal(),
            "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
            "ytd:quarters": 2,
            "ytd:revenue_m": 180.0,  # stale vs 220.0
            "ytd:operating_cash_flow_m": 40.0,  # stale vs 65.0
            "ytd:capex_m": 15.0,  # stale vs 22.0
            "ytd:sbc_m": 11.0,  # exact match -> untouched
        }
        chgs, reasons = dcf_assume.refresh_ytd_changes(
            store, "ACME", "driver:acv", stale_in, {"ytd:capex_m"}, "2026-08-10"
        )
        assert float(chgs["ytd:revenue_m"]) == pytest.approx(220.0)
        assert float(chgs["ytd:operating_cash_flow_m"]) == pytest.approx(65.0)
        assert "ytd:capex_m" not in chgs  # owner override honored
        assert "ytd:sbc_m" not in chgs  # already current
        assert "[f:" in reasons["ytd:revenue_m"]

        # Credit sleeve skips OCF equality in both refresh_ytd_changes and N2
        cred_in = {
            **stale_in,
            "overlay": 1,
            "open:credit_book_m": 500.0,
            "ytd:revenue_m": 220.0,
            "ytd:capex_m": 22.0,
            "ytd:operating_cash_flow_m": 25.0,  # credit-adjusted OCF vs 65.0 GAAP
            "ytd:credit_cash_m": -40.0,
        }
        cred_chgs, _ = dcf_assume.refresh_ytd_changes(
            store, "CRED", "driver:take_rate", cred_in, set(), "2026-08-10"
        )
        assert "ytd:operating_cash_flow_m" not in cred_chgs

        # N2 skips raw GAAP OCF on credit_sleeve, still blocks stale revenue on credit_sleeve
        cred_row = kit.saved(
            store,
            "CRED",
            "driver:take_rate",
            SETS["MELI"]
            | {
                "valuation_date": dt.date(2026, 8, 10).toordinal(),
                "balance_date": dt.date(2026, 6, 30).toordinal(),
                "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
                "ytd:quarters": 2,
                "ytd:revenue_m": 220.0,
                "ytd:operating_cash_flow_m": 25.0,
                "ytd:capex_m": 22.0,
                "ytd:sbc_m": 11.0,
                "ytd:credit_cash_m": -40.0,
            },
        )
        assert not _by_id(dcf_check.check_run(store, cred_row, on="2026-08-10"), "N2")

        cred_bad_rev = kit.saved(
            store,
            "CRED",
            "driver:take_rate",
            json.loads(cred_row["detail_json"])["inputs"] | {"ytd:revenue_m": 150.0},
        )
        assert any(
            f.severity == "block"
            for f in _by_id(dcf_check.check_run(store, cred_bad_rev, on="2026-08-10"), "N2")
        )


# --- Fix 2: Total liquid cash ceiling in K4 & dcf.seed() -------------------------------------


def test_fix2_k4_liquid_cash_ceiling_and_no_double_count(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "LIQD", "STIO")) as store:
        _add_fact(store, "LIQD", "fin:revenue", "2025-12-31", "FY", 10_000e6)
        _add_fact(store, "LIQD", "fin:operating_income", "2025-12-31", "FY", 2_000e6)
        _add_fact(store, "LIQD", "fin:weighted_avg_shares_diluted", "2025-12-31", "FY", 500e6)
        _add_fact(store, "LIQD", "fin:total_debt", "2025-12-31", "FY", 1_000e6)
        _add_fact(store, "LIQD", "fin:cash_and_equivalents", "2025-12-31", "FY", 2_000e6)
        _add_fact(store, "LIQD", "fin:short_term_investments", "2025-12-31", "FY", 1_500e6)
        # Combined tag under-reports cash-only (2,000m) vs cash+st_inv (3,500m)
        _add_fact(store, "LIQD", "fin:cash_and_short_term_investments", "2025-12-31", "FY", 2_000e6)
        f_mkt = _add_fact(
            store, "LIQD", "fin:marketable_securities_non_current", "2025-12-31", "FY", 1_500e6
        )
        store.begin()
        store.add_series(
            [
                {
                    "series_key": "price:LIQD",
                    "ticker": "LIQD",
                    "kind": "price",
                    "observed_on": ON,
                    "period_end": None,
                    "value": 50.0,
                    "unit": "USD",
                    "currency": "USD",
                    "publisher": "test",
                    "detail_json": None,
                    "captured_at": f"{ON}T00:00:00+00:00",
                    "supersedes_id": None,
                }
            ]
        )
        store.commit()

        _, meta = dcf.seed(store, "LIQD", on=ON)
        ceil = meta["source"]["liquid_cash_ceiling"]
        assert ceil["value_m"] == pytest.approx(5_000.0)
        assert f"[f:{f_mkt}]" in ceil["cites"]

        # 4,800m <= 105% of 5,000m -> K4 clears!
        ok_row = kit.saved(store, "LIQD", "driver:acv", synthetic.ACV | {"cash_m": 4_800.0})
        assert not [
            f for f in _by_id(dcf_check.check_run(store, ok_row), "K4") if f.severity == "escalate"
        ]

        # If strategic_investments_m cites that exact marketable_securities_non_current [f:id],
        # K4 excludes it from the liquid cash ceiling (no double-counting!) -> escalates.
        dbl_row = kit.saved(
            store,
            "LIQD",
            "driver:acv",
            synthetic.ACV | {"cash_m": 4_800.0, "strategic_investments_m": 1_500.0},
            source={"from_facts": {"strategic_investments_m": f"[f:{f_mkt}]"}},
        )
        assert any(
            f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, dbl_row), "K4")
        )

        # Short-term investments alone without cash_and_equivalents or combined tag is NOT cash.
        _add_fact(store, "STIO", "fin:short_term_investments", "2025-12-31", "FY", 900e6)
        st_bridge = dcf.balance_sheet_bridge(store, "STIO", ON)
        assert st_bridge["cash_m"] is None
        assert st_bridge["liquid_cash_m"] is None


# --- Fix 3: Footnote [p:id] provenance preservation & key scoping ----------------------------


def test_fix3_carried_passage_provenance_and_scoping(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "STRT", "OTHR")) as store:
        pid = _add_passage(
            store, "STRT", "Note 7: Our strategic investments total $1,200 million at year end."
        )
        other_pid = _add_passage(store, "OTHR", "Other issuer footnote.")

        r1 = kit.saved(
            store,
            "STRT",
            "driver:acv",
            synthetic.ACV | {"strategic_investments_m": 1_200.0},
            source={
                "assumption_pass": {
                    "prose": {
                        "narrative": f"Strategic investments total $1,200m per footnote [p:{pid}]."
                    }
                }
            },
        )
        # Key scoping: strategic investments [p:id] must NOT satisfy diluted_shares_m
        assert dcf_check._has_primary_cite(  # pyright: ignore[reportPrivateUsage]
            json.loads(r1["detail_json"])["source"], "strategic_investments_m"
        )
        assert not dcf_check._has_primary_cite(  # pyright: ignore[reportPrivateUsage]
            json.loads(r1["detail_json"])["source"], "diluted_shares_m"
        )

        # Owner edit on an unrelated lever preserves verified [p:id] from ancestor chain
        r2 = dcf.edit(store, "STRT", {"base:ronic": "0.28"}, on=ON, enforce_gate=False)
        assert isinstance(r2, dict) or r2["id"] != r1["id"]
        src2 = json.loads(cast(Any, r2)["detail_json"])["source"]
        assert src2["from_facts"]["strategic_investments_m"] == f"[p:{pid}]"
        assert not _by_id(dcf_check.check_run(store, cast(Any, r2)), "K4")

        # Value change drops ancestor [p:id]
        dropped = dcf_assume.resolve_carried_provenance(
            store,
            "STRT",
            synthetic.ACV | {"strategic_investments_m": 2_500.0},
            {"from_run": f"[s:{r1['id']}]"},
            ON,
        )
        assert "strategic_investments_m" not in dropped

        # Dead or cross-issuer [p:id] never survives verification
        bad_prov = dcf_assume.resolve_carried_provenance(
            store,
            "STRT",
            synthetic.ACV | {"strategic_investments_m": 1_200.0},
            {"from_facts": {"strategic_investments_m": f"[p:{other_pid}] [p:999999]"}},
            ON,
        )
        assert "strategic_investments_m" not in bad_prov

        # Pass 1 prompts mention footnote [p:ID] directly
        p_fcff = dcf_assume.prompt("STRT", "evidence", ["Core"])
        spec = dcf_drivers.load_spec("META")
        assert spec is not None
        p_drv = dcf_assume.driver_prompt("META", "evidence", "driver:capacity_capex", spec)
        assert "[p:ID]" in p_fcff and "strategic_investments_m" in p_fcff
        assert "[p:ID]" in p_drv and "strategic_investments_m" in p_drv


# --- Fix 4: K3 GAAP loss anti-dilution & verified share-count cite ---------------------------


def test_fix4_k3_loss_antidilution_and_verified_share_cite(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "LOSS", "DUAL")) as store:
        _add_fact(store, "LOSS", "fin:revenue", "2025-12-31", "FY", 1_000e6)
        _add_fact(store, "LOSS", "fin:net_income", "2025-12-31", "FY", -150e6)
        _add_fact(store, "LOSS", "fin:stock_based_compensation", "2025-12-31", "FY", 80e6)
        _add_fact(store, "LOSS", "fin:weighted_avg_shares_diluted", "2025-12-31", "FY", 200e6)

        # Upward drift (+12%) on GAAP loss-making high-SBC firm -> downgraded to FLAG
        r_up = kit.saved(store, "LOSS", "fcff", synthetic.FCFF | {"diluted_shares_m": 224.0})
        k3_up = _by_id(dcf_check.check_run(store, r_up), "K3")
        assert k3_up and [f.severity for f in k3_up] == ["flag"]

        # Downward drift (-12%) still escalates!
        r_dn = kit.saved(store, "LOSS", "fcff", synthetic.FCFF | {"diluted_shares_m": 176.0})
        assert any(f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_dn), "K3"))

        # Extreme upward drift (+40%) still blocks!
        r_huge = kit.saved(store, "LOSS", "fcff", synthetic.FCFF | {"diluted_shares_m": 280.0})
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, r_huge), "K3"))

        # Profitable dual-class issuer with verified cover-page [p:id] cite -> downgraded to FLAG
        _add_fact(store, "DUAL", "fin:revenue", "2025-12-31", "FY", 2_000e6)
        _add_fact(store, "DUAL", "fin:net_income", "2025-12-31", "FY", 200e6)
        _add_fact(store, "DUAL", "fin:weighted_avg_shares_diluted", "2025-12-31", "FY", 300e6)
        sh_pid = _add_passage(store, "DUAL", "Class A and B diluted shares: 335 million.")
        r_dual = kit.saved(
            store,
            "DUAL",
            "fcff",
            synthetic.FCFF | {"diluted_shares_m": 335.0},
            source={"from_facts": {"diluted_shares_m": f"[p:{sh_pid}]"}},
        )
        k3_dual = _by_id(dcf_check.check_run(store, r_dual), "K3")
        assert k3_dual and [f.severity for f in k3_dual] == ["flag"]


# --- Fix 5: Per-case bear/base/bull:ronic & Bear auto-cap ------------------------------------


def test_fix5_per_case_ronic_and_bear_autocap(tmp_path: Path) -> None:
    assert dcf_drivers.optional_lever("driver:acv", "bear:ronic")
    assert dcf_drivers.optional_lever("driver:acv", "base:ronic")
    assert dcf_drivers.optional_lever("driver:acv", "bull:ronic")

    with pytest.raises(ValueError, match="bear:ronic"):
        dcf_drivers.ENGINES["driver:capacity_capex"](SETS["META"] | {"bear:ronic": 1.5})

    # Construct a heavy-CapEx bear case whose 10Y incremental ROIC is below WACC.
    heavy_bear: dict[str, Any] = {
        **SETS["META"],
        "ronic": 0.25,
        "bear:capex:y1": 0.30,
        "bear:capex:y2": 0.30,
        "bear:capex:y5": 0.30,
        "bear:capex:y10": 0.30,
        "bear:seg_a_volume:y1": 0.02,
        "bear:seg_a_volume:y2": 0.02,
        "bear:seg_a_volume:y5": 0.01,
        "bear:seg_a_volume:y10": 0.01,
        "bear:seg_a_price:y1": 0.0,
        "bear:seg_a_price:y2": 0.0,
        "bear:seg_a_price:y5": 0.0,
        "bear:seg_a_price:y10": 0.0,
    }
    res = dcf_drivers.ENGINES["driver:capacity_capex"](heavy_bear)
    wacc = float(res["wacc"])
    bear_inc = res["new_capital_return"]["bear"]
    assert bear_inc is not None and bear_inc < wacc
    assert res["ronic_effective"]["base"] == pytest.approx(0.25)
    assert res["ronic_effective"]["bear"] == pytest.approx(wacc)
    assert res["exit"]["bear"]["10"]["implied_g"] is None  # RONIC == WACC -> no fake growth root

    # Fresh run clears T4 bear-RONIC contradiction by construction
    with closing(kit.store_for(tmp_path, "CAPX")) as store:
        row = kit.saved(store, "CAPX", "driver:capacity_capex", heavy_bear)
        assert not _by_id(dcf_check.check_run(store, row), "T4")

        # Explicit high bear:ronic still triggers T4 block
        bad_row = kit.saved(
            store, "CAPX", "driver:capacity_capex", heavy_bear | {"bear:ronic": 0.35}
        )
        assert any(f.severity == "block" for f in _by_id(dcf_check.check_run(store, bad_row), "T4"))

    # dcf_exit.paid_out honors explicit ronic kwarg
    out_ex = dcf_exit.paid_out(
        heavy_bear | {"bear:ronic": 0.25}, res["rows"], "bear", wacc, ronic=wacc
    )
    assert out_ex["10"]["implied_g"] is None


# --- Fix 6: Non-USD borrower cost of debt in D1 ----------------------------------------------


def test_fix6_d1_non_usd_cost_of_debt_scoping(tmp_path: Path) -> None:
    with closing(kit.store_for(tmp_path, "DKCO", "USCO")) as store:
        base_in = synthetic.FCFF | {
            "risk_free_rate": 0.0484,
            "total_debt_m": 5_000.0,
            "cost_of_debt": 0.042,
        }
        # Non-USD borrower at 4.20% under US 10Y (4.84%) clears D1 cleanly
        r_dk = kit.saved(store, "DKCO", "fcff", base_in)
        r_dk = cast(
            Any,
            {
                **dict(r_dk),
                "detail_json": json.dumps(
                    json.loads(r_dk["detail_json"]) | {"history": {"currency": "DKK", "rows": []}}
                ),
            },
        )
        assert not _by_id(dcf_check.check_run(store, r_dk), "D1")

        # Bogus coupon <= 0.5% on non-USD borrower with debt still escalates D1
        r_dk_bogus = kit.saved(store, "DKCO", "fcff", base_in | {"cost_of_debt": 0.004})
        r_dk_bogus = cast(
            Any,
            {
                **dict(r_dk_bogus),
                "detail_json": json.dumps(
                    json.loads(r_dk_bogus["detail_json"])
                    | {"history": {"currency": "DKK", "rows": []}}
                ),
            },
        )
        assert any(
            f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_dk_bogus), "D1")
        )

        # USD borrower at 4.20% vs US 10Y (4.84%) still escalates D1
        r_us = kit.saved(store, "USCO", "fcff", base_in)
        assert any(f.severity == "escalate" for f in _by_id(dcf_check.check_run(store, r_us), "D1"))


# --- Fix 7: fcff Perpetuity KVD floor + post-Pass-2 auto-repair ------------------------------


def test_fix7_fcff_perpetuity_kvd_floor_and_pass2_gate_repair(tmp_path: Path) -> None:
    assert dcf.SEED_ASSUMED["terminal_capex_da"] == 1.05

    # _read_fcff enforces terminal_capex_da >= 1.05 and KVD reinvestment floor (RONIC <= 60%)
    raw_ans = {
        "segments": {"Core": {"near_term_growth": 0.08, "terminal_growth": 0.03}},
        "near_term_op_margin": 0.35,
        "terminal_op_margin": 0.35,
        "tax_rate": 0.20,
        "capex_pct_revenue": 0.04,
        "terminal_capex_da": 0.80,
        "terminal_method": "Perpetuity",
        "exit_basis": "EV/EBITDA",
        "exit_multiple_y5": None,
        "exit_multiple": 15.0,
        "terminal_growth_g": 0.03,
    }
    read = dcf_assume._read_fcff(  # pyright: ignore[reportPrivateUsage]
        raw_ans, synthetic.FCFF, 1_000.0
    )
    assert float(read.changes["terminal_capex_da"]) >= 1.05
    # Verify implied RONIC at the floored terminal_capex_da <= 60% (no T2 block)
    out_floor = dcf.fcff(
        synthetic.FCFF
        | {
            "terminal_method": "Perpetuity",
            "terminal_growth_g": 0.03,
            "near_op_margin": 0.35,
            "terminal_op_margin": 0.35,
            "tax_rate": 0.20,
            "terminal_capex_da": float(read.changes["terminal_capex_da"]),
        }
    )
    last = out_floor["rows"][-1]
    nopat_10 = last["ebit"] * 0.80
    rr_10 = (nopat_10 - last["fcf"]) / nopat_10
    assert (0.03 / rr_10) <= 0.60 + 0.01

    # Optional ronic on fcff Perpetuity matches KVD gordon_value and clears T2
    kvd_in = synthetic.FCFF | {
        "terminal_method": "Perpetuity",
        "terminal_growth_g": 0.03,
        "ronic": 0.25,
    }
    res_kvd = dcf.fcff(kvd_in)
    last_k = res_kvd["rows"][-1]
    nopat_post_sbc = (
        float(last_k["ebit"]) - float(kvd_in["terminal_sbc_pct"]) * float(last_k["revenue"])
    ) * (1.0 - float(kvd_in["tax_rate"]))
    expected_tv = dcf_terminal.gordon_value(
        nopat_post_sbc,
        0.03,
        float(res_kvd["wacc"]),
        0.25,
        mid_year=False,
    )
    assert expected_tv is not None
    assert res_kvd["terminal_tv_basis"] == "kvd_gordon"
    assert res_kvd["exit"]["base"]["10"]["exit_ev_m"] == pytest.approx(expected_tv)
    with closing(kit.store_for(tmp_path, "KVDC")) as store:
        row_kvd = kit.saved(store, "KVDC", "fcff", kvd_in)
        assert not _by_id(dcf_check.check_run(store, row_kvd), "T2")

        # Legacy RULES 1-2 raw-FCF Perpetuity run carrying an unused "ronic" MUST still block T2
        legacy_d = json.loads(row_kvd["detail_json"])
        legacy_d["outputs"].pop("terminal_tv_basis", None)
        legacy_d["outputs"]["rows"][-1].update(
            {"ebit": 1000.0, "fcf": 1320.0, "da": 200.0, "revenue": 4000.0}
        )
        legacy_row = cast(Any, {**dict(row_kvd), "detail_json": json.dumps(legacy_d)})
        assert any(
            f.severity == "block" for f in _by_id(dcf_check.check_run(store, legacy_row), "T2")
        )

        # Post-Pass-2 gate repair loop triggers 1 retry when actionable BLOCK/ESCALATE survives
        kit.saved(store, "KVDC", "fcff", synthetic.FCFF)
        bad_payload: dict[str, Any] = {
            "segments": {
                "Core": {"near_term_growth": 0.08, "terminal_growth": 0.03},
                "New": {"near_term_growth": 0.08, "terminal_growth": 0.03},
            },
            "near_term_op_margin": 0.25,
            "terminal_op_margin": 0.25,
            "tax_rate": 0.20,
            "capex_pct_revenue": 0.04,
            "terminal_capex_da": 0.60,  # triggers T3 BLOCK under Exit multiple!
            "terminal_method": "Exit multiple",
            "exit_basis": "EV/EBITDA",
            "exit_multiple_y5": 14.0,
            "exit_multiple": 12.0,
            "terminal_growth_g": 0.025,
            "excluded_peers": {},
            "owner_conflicts": [],
            "narrative": "Base valuation reflects steady operations.",
            "reasoning": "Key levers remain centered on margin stability.",
            "consensus_comparison": "Consensus estimates are unavailable in this fixture.",
            "assumption_records": [],
            "revision_reason": None,
            "review_reasons": {},
        }
        fixed_payload: dict[str, Any] = {
            **bad_payload,
            "terminal_capex_da": 1.10,
            "revision_reason": "Raised terminal CapEx to replacement level.",
        }
        replies = [
            json.dumps(bad_payload),  # Pass 1
            json.dumps(bad_payload),  # Pass 2 (leaves T3 BLOCK open!)
            json.dumps(fixed_payload),  # Pass 2 gate repair fixes T3 BLOCK!
        ]
        calls = {"n": 0}

        def fake_complete(_: str) -> llm.Completion:
            idx = min(calls["n"], len(replies) - 1)
            calls["n"] += 1
            return llm.Completion(text=replies[idx], model="mock", input_tokens=1, output_tokens=1)

        prop = dcf_assume.propose(
            store, "KVDC", on=ON, complete=fake_complete, review=True, record_calls=False
        )
        assert calls["n"] >= 3
        assert float(prop["changes"]["terminal_capex_da"]) == pytest.approx(1.10)
        repair_meta = prop["audit"]["passes"]["pass2_gate_repair"]
        assert repair_meta["status"] == "applied"
        assert int(repair_meta["before_blocks"]) >= 1
        assert int(repair_meta["after_blocks"]) == 0


def test_review_p0_p1_regressions(tmp_path: Path) -> None:
    """Locks in fixes for independent Neon review findings P0-1..P0-5 and P1-1..P1-8."""
    with closing(kit.store_for(tmp_path, "REVW")) as store:
        # P0-5: fcff ronic is editable via dcf.edit and rejects 0 < ronic <= g (negative TV)
        assert dcf_drivers.optional_lever("fcff", "ronic")
        with pytest.raises(dcf.DcfError, match="RONIC"):
            dcf.fcff(
                synthetic.FCFF
                | {"terminal_method": "Perpetuity", "terminal_growth_g": 0.03, "ronic": 0.025}
            )
        kit.saved(store, "REVW", "fcff", synthetic.FCFF)
        edited = dcf.edit(store, "REVW", {"ronic": "0.25"}, on=ON, enforce_gate=False)
        assert json.loads(cast(Any, edited)["detail_json"])["inputs"]["ronic"] == 0.25

        # P0-4: liquid_cash_ceiling returns None when cash is missing (never mkt_nc alone)
        # and scales USD_m facts properly via dcf_history.scale_millions
        _add_fact(
            store,
            "REVW",
            "fin:marketable_securities_non_current",
            "2025-12-31",
            "FY",
            1_500.0,
            unit="USD_m",
        )
        b_only_nc = dcf.balance_sheet_bridge(store, "REVW", ON)
        assert b_only_nc["liquid_cash_m"] is None
        _add_fact(
            store, "REVW", "fin:cash_and_equivalents", "2025-12-31", "FY", 2_000.0, unit="USD_m"
        )
        b_scaled = dcf.balance_sheet_bridge(store, "REVW", ON)
        assert b_scaled["liquid_cash_m"] == pytest.approx(3_500.0)

        # P0-3: _has_primary_cite does NOT leak strategic_investments_m key onto diluted_shares_m
        src_strat = {"assumption_pass": {"why": {"strategic_investments_m": "Note 6 [p:1]"}}}
        assert dcf_check._has_primary_cite(  # pyright: ignore[reportPrivateUsage]
            src_strat, "strategic_investments_m"
        )
        assert not dcf_check._has_primary_cite(  # pyright: ignore[reportPrivateUsage]
            src_strat, "diluted_shares_m"
        )

        # P0-2: dcf.refresh() copies verified [p:id] provenance onto top-level from_facts
        pid = _add_passage(store, "REVW", "Note 9: Strategic investments total $900 million.")
        _add_fact(store, "REVW", "fin:revenue", "2025-12-31", "FY", 10_000.0, unit="USD_m")
        store.begin()
        store.add_series(
            [
                {
                    "series_key": "price:REVW",
                    "ticker": "REVW",
                    "kind": "price",
                    "observed_on": ON,
                    "period_end": None,
                    "value": 61.0,
                    "unit": "USD",
                    "currency": "USD",
                    "publisher": "test",
                    "detail_json": None,
                    "captured_at": f"{ON}T00:00:00+00:00",
                    "supersedes_id": None,
                }
            ]
        )
        store.commit()
        kit.saved(
            store,
            "REVW",
            "driver:acv",
            synthetic.ACV | {"strategic_investments_m": 900.0},
            source={"from_facts": {"strategic_investments_m": f"[p:{pid}]"}},
        )
        refreshed = dcf.refresh(store, "REVW", on=ON)
        ref_src = json.loads(refreshed["detail_json"])["source"]
        assert ref_src["from_facts"]["strategic_investments_m"] == f"[p:{pid}]"
        assert not _by_id(dcf_check.check_run(store, refreshed), "K4")

        # P1-4: _enforce_fcff_perpetuity_floor respects nwc_pct=0.0, held_owner, and rounds UP
        chgs: dict[str, str] = {"terminal_method": "Perpetuity", "terminal_growth_g": "0.03"}
        dcf_assume._enforce_fcff_perpetuity_floor(  # pyright: ignore[reportPrivateUsage]
            chgs,
            synthetic.FCFF | {"nwc_pct": 0.0, "terminal_op_margin": 0.35, "tax_rate": 0.20},
            held_owner={"terminal_capex_da"},
        )
        assert "terminal_capex_da" not in chgs
        chgs2: dict[str, str] = {"terminal_method": "Perpetuity", "terminal_growth_g": "0.03"}
        dcf_assume._enforce_fcff_perpetuity_floor(  # pyright: ignore[reportPrivateUsage]
            chgs2,
            synthetic.FCFF
            | {
                "nwc_pct": 0.0,
                "terminal_op_margin": 0.35,
                "tax_rate": 0.20,
                "seg:Core:term": 0.01,
                "seg:New:term": 0.01,
            },
        )
        out2 = dcf.fcff(
            synthetic.FCFF
            | {
                "nwc_pct": 0.0,
                "terminal_op_margin": 0.35,
                "tax_rate": 0.20,
                "terminal_method": "Perpetuity",
                "terminal_growth_g": 0.03,
                "seg:Core:term": 0.01,
                "seg:New:term": 0.01,
                "terminal_capex_da": float(chgs2["terminal_capex_da"]),
            }
        )
        last2 = out2["rows"][-1]
        nopat2 = float(last2["ebit"]) * 0.80
        rr2 = (nopat2 - float(last2["fcf"])) / nopat2
        assert (0.03 / rr2) <= 0.60 + 1e-6

        # P1-6: _scan_source_cites never steals unrelated [f:id] from assumption_records dict
        f_rev = _add_fact(store, "REVW", "fin:revenue", "2025-12-31", "FY", 9_999.0, unit="USD_m")
        iid = store.issuer_id("REVW")
        stolen = dcf_assume._scan_source_cites(  # pyright: ignore[reportPrivateUsage]
            store,
            iid,
            {
                "assumption_pass": {
                    "records": [
                        {
                            "anchor": f"Revenue was $9,999m [f:{f_rev}].",
                            "counter_argument": "Strategic investments could fluctuate.",
                        }
                    ]
                }
            },
            {"strategic_investments_m"},
        )
        assert "strategic_investments_m" not in stolen
