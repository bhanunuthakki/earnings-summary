"""Regression and contract tests for Shift-Left Wave 4.

Covers:
1. FCFF YTD stub actualization in ``dcf.shift()`` / ``dcf.fcff()`` (Y1 shock damped to remaining
   un-reported stub quarters while keeping base case identical and Y2-Y10 spread intact -> N2).
2. Full-diluted share tranches & convertibles in ``xbrl_ladders.json``, ``dcf.balance_sheet_bridge()``,
   and ``dcf_check`` ``K3`` (basic/single-class cover-page shares, anti-dilutive excluded shares,
   convertible debt tranches).
3. ``R4`` intangible-amortization M&A rollup awareness & ``Exit multiple`` non-terminal state.
4. Deduplicated ``dcf.run_balance_date()`` and ``dcf.effective_liquid_cash()`` shared between
   ``dcf_check`` and ``dcf_assume``.
5. Pre-LLM million/billion unit equivalence in ``artifacts.states()``.
"""

from __future__ import annotations

import datetime as dt
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, dcf, dcf_assume, dcf_check, extract
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ON = "2026-11-15"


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
    currency: str | None = "USD",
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


def test_wave4_fcff_ytd_stub_actualization_clears_n2(tmp_path: Path) -> None:
    """FCFF with ytd:quarters=3 damps ONLY Year-1 bull/bear shocks to 25% (Q4 stub), leaving
    base value unchanged and preserving Y2-Y10 spread, so N2 Y1 spread clears cleanly."""
    base_in = synthetic.FCFF | {
        "seg:Core:base": 2_000.0,
        "seg:Core:near": 0.55,
        "seg:Core:term": 0.04,
        "seg:New:base": 200.0,
        "seg:New:near": 0.20,
        "seg:New:term": 0.03,
        "bull:growth_near": 0.15,
        "bear:growth_near": -0.15,
        "bull:margin_near": 0.04,
        "bear:margin_near": -0.04,
    }
    no_ytd = dcf.run("fcff", base_in)
    with_ytd = dcf.run("fcff", base_in | {"ytd:quarters": 3.0})

    # Base case fair value is 100% unchanged by ytd:quarters (including consensus_years=1)
    assert with_ytd["outputs"]["value_per_share"] == pytest.approx(
        no_ytd["outputs"]["value_per_share"]
    )
    cy1 = dcf.fcff(base_in | {"consensus_years": 1})
    assert cy1["rows"][0]["ebit"] / cy1["rows"][0]["revenue"] == pytest.approx(
        base_in["terminal_op_margin"]
    )

    # Without ytd:quarters, Y1 spread is full 30% of base revenue (~$660M)
    full_bear = dcf.fcff(dcf.shift("fcff", base_in, "bear", {"growth_near": -0.15}))
    full_bull = dcf.fcff(dcf.shift("fcff", base_in, "bull", {"growth_near": 0.15}))
    full_spread = full_bull["rows"][0]["revenue"] - full_bear["rows"][0]["revenue"]
    assert full_spread == pytest.approx(660.0)

    # With ytd:quarters=3, Y1 spread is damped to 25% ($165M), while Y2 growth retains full shift
    ytd_in = base_in | {"ytd:quarters": 3.0}
    stub_bear = dcf.fcff(dcf.shift("fcff", ytd_in, "bear", {"growth_near": -0.15}))
    stub_bull = dcf.fcff(dcf.shift("fcff", ytd_in, "bull", {"growth_near": 0.15}))
    stub_spread = stub_bull["rows"][0]["revenue"] - stub_bear["rows"][0]["revenue"]
    assert stub_spread == pytest.approx(165.0)
    # Year-2 revenue growth rate in Bull still exceeds Base by full shifted near curve (not damped!)
    y2_g_bull = stub_bull["rows"][1]["revenue"] / stub_bull["rows"][0]["revenue"] - 1.0
    y2_g_bear = stub_bear["rows"][1]["revenue"] / stub_bear["rows"][0]["revenue"] - 1.0
    assert (y2_g_bull - y2_g_bear) > 0.20

    # End-to-end N2 check: 9M YTD actuals on file -> 0 N2 escalations (was $660M > 60% of $895M)
    with closing(kit.store_for(tmp_path, "RDX")) as store:
        _add_fact(store, "RDX", "fin:revenue", "2026-09-30", "9M", 2_300e6)
        _add_fact(store, "RDX", "fin:revenue", "2026-09-30", "Q3", 895e6)
        row = kit.saved(store, "RDX", "fcff", ytd_in)
        n2 = _by_id(dcf_check.check_run(store, row, on=ON), "N2")
        assert not any(f.severity in ("block", "escalate") for f in n2)


def test_wave4_full_diluted_shares_and_convertibles_k3(tmp_path: Path) -> None:
    """XBRL ladders, balance_sheet_bridge(), and K3 shift left on multi-class basic-only
    filings (ONON), anti-dilutive excluded share tranches (RBRK), and convertible debt."""
    ladders = extract.ladders()
    by_name = {str(item["line_item"]): item for item in ladders}
    assert "antidilutive_excluded_shares" in by_name
    assert "convertible_debt" in by_name
    new_names = {"antidilutive_excluded_shares", "convertible_debt"}
    other_tags = {
        (str(t), str(tag)): str(item["line_item"])
        for item in ladders
        if str(item["line_item"]) not in new_names
        for t, tag in item["rungs"]
    }
    for name in new_names:
        for t, tag in by_name[name]["rungs"]:
            assert (str(t), str(tag)) not in other_tags

    with closing(kit.store_for(tmp_path, "DUAL", "ANTI", "CONV", "PLAIN")) as store:
        # 1. Dual-class issuer where facts only hold basic cover-page shares (296.87m -> 334.5m)
        _add_fact(
            store,
            "DUAL",
            "fin:common_shares_outstanding",
            "2026-09-30",
            "Q3",
            296.87e6,
            unit="shares",
            currency=None,
        )
        b_dual = dcf.balance_sheet_bridge(store, "DUAL", ON)
        assert b_dual["shares_metric"] == "fin:common_shares_outstanding"
        r_dual = kit.saved(store, "DUAL", "fcff", synthetic.FCFF | {"diluted_shares_m": 334.5})
        k3_dual = _by_id(dcf_check.check_run(store, r_dual, on=ON), "K3")
        assert k3_dual and all(f.severity == "flag" for f in k3_dual)

        # 2. Anti-dilutive excluded share tranche on file (207.8m + 37.9m excluded -> 235m full diluted)
        _add_fact(
            store,
            "ANTI",
            "fin:weighted_avg_shares_diluted",
            "2026-09-30",
            "Q3",
            207.8e6,
            unit="shares",
            currency=None,
        )
        _add_fact(
            store,
            "ANTI",
            "fin:antidilutive_excluded_shares",
            "2026-09-30",
            "Q3",
            37.9e6,
            unit="shares",
            currency=None,
        )
        b_anti = dcf.balance_sheet_bridge(store, "ANTI", ON)
        assert b_anti["antidilutive_excluded_shares_m"] == pytest.approx(37.9)
        r_anti = kit.saved(store, "ANTI", "fcff", synthetic.FCFF | {"diluted_shares_m": 235.0})
        k3_anti = _by_id(dcf_check.check_run(store, r_anti, on=ON), "K3")
        assert k3_anti and all(f.severity == "flag" for f in k3_anti)

        # 3. Convertible debt tranche bounded by economic materiality ($1,500m on $6,000m mcap
        #    = 25% -> +18% drift -> FLAG; tiny $10m note on $50,000m mcap = 0.02% -> ESCALATE)
        _add_fact(
            store,
            "CONV",
            "fin:weighted_avg_shares_diluted",
            "2026-09-30",
            "Q3",
            100.0e6,
            unit="shares",
            currency=None,
        )
        _add_fact(store, "CONV", "fin:convertible_debt", "2026-09-30", "Q3", 1_500e6)
        b_conv = dcf.balance_sheet_bridge(store, "CONV", ON)
        assert b_conv["convertible_debt_m"] == pytest.approx(1_500.0)
        r_conv = kit.saved(
            store, "CONV", "fcff", synthetic.FCFF | {"price": 60.0, "diluted_shares_m": 118.0}
        )
        k3_conv = _by_id(dcf_check.check_run(store, r_conv, on=ON), "K3")
        assert k3_conv and all(f.severity == "flag" for f in k3_conv)

        # Tiny convertible debt ($10m vs $50,000m mcap) MUST NOT clear +18% share inflation
        r_tiny_conv = kit.saved(
            store,
            "CONV",
            "fcff",
            synthetic.FCFF | {"price": 5000.0, "diluted_shares_m": 118.0},
        )
        k3_tiny = _by_id(dcf_check.check_run(store, r_tiny_conv, on=ON), "K3")
        assert any(f.severity == "escalate" for f in k3_tiny)

        # 4. Negative check: cover-page common_shares_outstanding dated 15 days after
        #    weighted_avg_shares_diluted must NOT mask diluted shares; stale/retired convertible
        #    or anti-dilutive tranches must NOT clear K3; basic-only >15% without cite escalates.
        _add_fact(
            store,
            "PLAIN",
            "fin:weighted_avg_shares_diluted",
            "2026-09-30",
            "Q3",
            100.0e6,
            unit="shares",
            currency=None,
        )
        _add_fact(
            store,
            "PLAIN",
            "fin:common_shares_outstanding",
            "2026-10-15",
            "Q3",
            98.0e6,
            unit="shares",
            currency=None,
        )
        _add_fact(store, "PLAIN", "fin:cash_and_equivalents", "2026-09-30", "Q3", 500e6)
        _add_fact(store, "PLAIN", "fin:convertible_debt", "2024-12-31", "FY", 2_000e6)
        _add_fact(store, "PLAIN", "fin:convertible_debt", "2026-09-30", "Q3", 0.0)
        _add_fact(
            store,
            "PLAIN",
            "fin:antidilutive_excluded_shares",
            "2024-12-31",
            "FY",
            25.0e6,
            unit="shares",
            currency=None,
        )
        b_plain = dcf.balance_sheet_bridge(store, "PLAIN", ON)
        assert b_plain["shares_metric"] == "fin:weighted_avg_shares_diluted"
        assert b_plain["convertible_debt_m"] is None
        assert b_plain["antidilutive_excluded_shares_m"] is None
        r_plain = kit.saved(store, "PLAIN", "fcff", synthetic.FCFF | {"diluted_shares_m": 115.0})
        k3_plain = _by_id(dcf_check.check_run(store, r_plain, on=ON), "K3")
        assert any(f.severity == "escalate" for f in k3_plain)

        # Un-cited basic-only drift > 15% (e.g. +20%) still escalates
        r_dual_hi = kit.saved(store, "DUAL", "fcff", synthetic.FCFF | {"diluted_shares_m": 360.0})
        k3_dual_hi = _by_id(dcf_check.check_run(store, r_dual_hi, on=ON), "K3")
        assert any(f.severity == "escalate" for f in k3_dual_hi)


def test_wave4_r4_intangible_amortization_and_exit_multiple(tmp_path: Path) -> None:
    """R4 recognizes M&A intangible amortization (TDG: CapEx 2.6% > tangible PP&E D&A 1.8%)
    and downgrades Exit-multiple non-terminal reinvestment to informational FLAG."""
    # Rollup-like FCFF: 4.2% total D&A, 2.5% Y1 CapEx, 1.05x terminal CapEx/D&A, >50% 10Y growth
    rollup_in = synthetic.FCFF | {
        "da_ratio": 0.042,
        "capex_y1_m": 260.0,
        "terminal_capex_da": 1.05,
        "nwc_pct": 0.005,
        "seg:Core:base": 9_000.0,
        "seg:Core:near": 0.10,
        "seg:Core:term": 0.05,
        "seg:New:base": 1_000.0,
        "seg:New:near": 0.12,
        "seg:New:term": 0.05,
        "terminal_method": "Perpetuity",
        "terminal_growth_g": 0.03,
    }
    with closing(kit.store_for(tmp_path, "TDGX", "EXITX", "PERPX")) as store:
        # 1. With M&A intangible amortization (2.5% of rev -> tangible D&A 1.7% < CapEx 2.6%):
        #    clears R4 escalation even under Perpetuity!
        _add_fact(store, "TDGX", "fin:revenue", "2026-09-30", "FY", 10_000e6)
        _add_fact(store, "TDGX", "fin:amortization_of_intangible_assets", "2026-09-30", "FY", 250e6)
        r_tdg = kit.saved(store, "TDGX", "fcff", rollup_in)
        r4_tdg = _by_id(dcf_check.check_run(store, r_tdg, on=ON), "R4")
        assert not any(f.severity in ("block", "escalate") for f in r4_tdg)

        # 2. Without intangible amortization, Exit multiple downgrades non-positive reinvestment to FLAG
        r_exit = kit.saved(store, "EXITX", "fcff", rollup_in | {"terminal_method": "Exit multiple"})
        r4_exit = _by_id(dcf_check.check_run(store, r_exit, on=ON), "R4")
        assert r4_exit and all(f.severity == "flag" for f in r4_exit)

        # 3. Without intangible amortization under Perpetuity -> still ESCALATE
        r_perp = kit.saved(store, "PERPX", "fcff", rollup_in)
        r4_perp = _by_id(dcf_check.check_run(store, r_perp, on=ON), "R4")
        assert any(f.severity == "escalate" for f in r4_perp)


def test_wave4_shared_helpers_and_unit_equivalence(tmp_path: Path) -> None:
    """Locks in deduplicated dcf.run_balance_date / dcf.effective_liquid_cash parity across
    dcf_check & dcf_assume, plus million/billion unit equivalence in artifacts.states."""
    d_ord = dt.date(2026, 9, 30)
    assert dcf.run_balance_date({"balance_date": d_ord.toordinal()}, {}) == d_ord
    assert dcf.run_balance_date({}, {"balance_as_of": "2026-09-30"}) == d_ord
    assert dcf.run_balance_date({}, {}, fallback="2026-11-15") == dt.date(2026, 11, 15)

    bridge: dict[str, Any] = {
        "cash_m": 600.0,
        "liquid_cash_m": 800.0,
        "marketable_securities_nc_m": 200.0,
        "cites": {
            "cash_m": ("[f:1]",),
            "liquid_cash_m": ("[f:1]", "[f:2]"),
            "marketable_securities_nc_m": ("[f:2]",),
        },
    }
    val_full, cites_full = dcf.effective_liquid_cash(bridge, {"strategic_investments_m": 200.0}, {})
    assert val_full == pytest.approx(800.0)
    assert cites_full == ("[f:1]", "[f:2]")

    # When strategic_investments_m cites [f:2], deducts 200m to prevent double-counting
    val_ded, cites_ded = dcf.effective_liquid_cash(
        bridge,
        {"strategic_investments_m": 200.0},
        {},
        extra_strat_refs="Strategic investments [f:2]",
    )
    assert val_ded == pytest.approx(600.0)
    assert cites_ded == ("[f:1]",)

    # Pre-LLM unit-scale & IEEE-754 half-way rounding check:
    # - 8.54 billion matches 8,540 in a (in millions) passage
    # - 8.54 billion matches 8,545,000,000 (banker's rounding half-way boundary, IEEE-754 ULP safe!)
    # - unrounded 8.5 billion passage does NOT falsely match 8.54 billion
    assert artifacts.states(8.54e9, "CapEx was 8,540", "(Amounts in DKK million)") is True
    assert artifacts.states(8.54e9, "CapEx was DKK 8.5 billion in 2024", "") is False
    ulp_dir = tmp_path / "ulp"
    ulp_dir.mkdir()
    with closing(kit.store_for(ulp_dir, "ULPX")) as ulp_store:
        fid_ulp = _add_fact(
            ulp_store,
            "ULPX",
            "fin:depreciation_and_amortization",
            "2024-12-31",
            "FY",
            8_545_000_000.0,
            unit="DKK",
            currency="DKK",
        )
        fails, _ = artifacts.check(
            ulp_store,
            f"D&A was DKK 8.54 billion [f:{fid_ulp}].",
            issuer_id=ulp_store.issuer_id("ULPX"),
        )
        assert fails == []
    # Verify refresh_cash_changes uses shared helper seamlessly
    with closing(kit.store_for(tmp_path, "SHRC")) as store:
        _add_fact(store, "SHRC", "fin:cash_and_equivalents", "2026-09-30", "Q3", 500e6)
        chgs, _, _ = dcf_assume.refresh_cash_changes(
            store,
            "SHRC",
            synthetic.FCFF | {"cash_m": 700.0},
            {"balance_as_of": "2026-09-30"},
            set(),
            ON,
            engine="fcff",
        )
        assert float(chgs["cash_m"]) == pytest.approx(500.0)


def test_opus_review_p1_fixes_ccy_shares_fcff_ytd_and_context_refresh(tmp_path: Path) -> None:
    """Regression coverage for Opus 5.6 full Shift-Left review findings:
    1) _fact_ccy never treats generic units like MILLIONS/CURRENCY as currency codes.
    2) scale_shares_millions handles shares_b, mn, shares_k, and raw counts uniformly.
    3) fcff accepts ytd:quarters as an optional lever in dcf._apply().
    4) refreshed_context_state exposes refreshed ytd:* figures to Pass 1 context_inputs.
    """
    from kernel import dcf_drivers, facts

    ccy_dir = tmp_path / "ccy"
    ccy_dir.mkdir()
    with closing(kit.store_for(ccy_dir, "CCYX")) as ccy_store:
        _add_fact(
            ccy_store,
            "CCYX",
            "fin:cash_and_equivalents",
            "2026-09-30",
            "Q3",
            100.0,
            unit="MILLIONS",
            currency=None,
        )
        _add_fact(
            ccy_store,
            "CCYX",
            "fin:short_term_investments",
            "2026-09-30",
            "Q3",
            50.0,
            unit="CURRENCY",
            currency=None,
        )
        _add_fact(
            ccy_store,
            "CCYX",
            "fin:long_term_debt",
            "2026-09-30",
            "Q3",
            200.0,
            unit="DKK_M",
            currency=None,
        )
        _add_fact(
            ccy_store,
            "CCYX",
            "fin:total_debt",
            "2026-09-30",
            "Q3",
            250.0,
            unit="USD",
            currency="CHF",
        )
        got_ccy = {
            f.metric_key: f
            for f in facts.get(
                ccy_store,
                "CCYX",
                [
                    "fin:cash_and_equivalents",
                    "fin:short_term_investments",
                    "fin:long_term_debt",
                    "fin:total_debt",
                ],
                as_of="2026-12-31",
            ).facts
        }
        assert dcf._fact_ccy(got_ccy["fin:cash_and_equivalents"], "USD") == "USD"  # pyright: ignore[reportPrivateUsage]
        assert dcf._fact_ccy(got_ccy["fin:short_term_investments"], "EUR") == "EUR"  # pyright: ignore[reportPrivateUsage]
        assert dcf._fact_ccy(got_ccy["fin:long_term_debt"], "USD") == "DKK"  # pyright: ignore[reportPrivateUsage]
        assert dcf._fact_ccy(got_ccy["fin:total_debt"], "USD") == "CHF"  # pyright: ignore[reportPrivateUsage]

    assert dcf.scale_shares_millions(1.25, "shares_b") == pytest.approx(1250.0)
    assert dcf.scale_shares_millions(250.0, "mn") == pytest.approx(250.0)
    assert dcf.scale_shares_millions(350_000.0, "shares_k") == pytest.approx(350.0)
    assert dcf.scale_shares_millions(450_000_000.0, "shares") == pytest.approx(450.0)

    assert dcf_drivers.optional_lever("fcff", "ytd:quarters") is True
    applied = dcf._apply("fcff", dict(synthetic.FCFF), {"ytd:quarters": "3"})  # pyright: ignore[reportPrivateUsage]
    assert applied["ytd:quarters"] == pytest.approx(3.0)

    ytd_dir = tmp_path / "ytd"
    ytd_dir.mkdir()
    with closing(kit.store_for(ytd_dir, "YTDX")) as store:
        for ptype, pend in (("Q1", "2026-03-31"), ("Q2", "2026-06-30"), ("Q3", "2026-09-30")):
            _add_fact(store, "YTDX", "fin:revenue", pend, ptype, 300e6)
            _add_fact(store, "YTDX", "fin:net_cash_from_operating", pend, ptype, 70e6)
        _add_fact(store, "YTDX", "fin:revenue", "2026-09-30", "9M", 1_401e6)
        _add_fact(store, "YTDX", "fin:amortization_of_intangible_assets", "2026-09-30", "9M", 222e6)
        base_inputs: dict[str, Any] = {
            "fiscal_year_end": dt.date(2026, 12, 31).toordinal(),
            "balance_date": dt.date(2026, 9, 30).toordinal(),
            "ytd:quarters": 3.0,
            "ytd:revenue_m": 600.0,
            "ytd:operating_cash_flow_m": 140.0,
        }
        changes, _, _, ctx_inputs, ctx_source = dcf_assume.refreshed_context_state(
            store, "YTDX", "driver:acv", base_inputs, {}, (), "2026-12-31"
        )
        assert float(changes["ytd:revenue_m"]) == pytest.approx(900.0)
        assert float(ctx_inputs["ytd:revenue_m"]) == pytest.approx(900.0)
        assert float(ctx_inputs["ytd:operating_cash_flow_m"]) == pytest.approx(210.0)
        assert "ytd:revenue_m" in ctx_source.get("reasons", {})
        # Same-period 9M intangible amortization ratio fallback when FY is absent (e.g. spin-off/IPO)
        assert dcf_check._intangible_amort_ratio(  # pyright: ignore[reportPrivateUsage]
            store, "YTDX", "USD", "2026-12-31"
        ) == pytest.approx(222.0 / 1_401.0)
