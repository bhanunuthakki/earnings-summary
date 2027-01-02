"""Comprehensive tests for the Cross-Artifact Cohesion Layer (Tier-1 C1-C6/C10, Tier-2 X1-X6, CLI)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import cohesion, dcf_drivers, dcf_history, dcf_judge, facts, llm, loop
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

ENGINE = "driver:acv"
DOLLARS = {
    k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")
} | kit.year_to_date()


def _save_brief(
    store: KernelStore,
    ticker: str,
    kind: str,
    period_end: str,
    body_md: str,
    *,
    citations: list[dict[str, Any]] | None = None,
    model: str = "gemini-4-neon-high",
    created_at: str = "2026-11-18T12:00:00+00:00",
    sha_salt: str = "",
) -> int:
    issuer_id = store.ensure_issuer(ticker)
    aid = store.insert_one(
        "artifacts",
        {
            "issuer_id": issuer_id,
            "kind": kind,
            "period_end": period_end,
            "body_md": body_md,
            "citations_json": json.dumps(citations or []),
            "input_sha256": f"sha-{kind}-{period_end}-{len(body_md)}-{sha_salt}",
            "policy_version": "p1",
            "model": model,
            "prompt_version": "v1",
            "verification": "gate-v18",
            "created_at": created_at,
        },
    )
    store.commit()
    return aid


def _clear_dcf(store: KernelStore, ticker: str, *, on: str = "2026-11-18") -> None:
    _, _, weights = dcf_judge.rubric()
    good = json.dumps(
        {
            "scores": dict.fromkeys(weights, 1.0),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered cleanly."),
            "findings": [],
        }
    )
    res = dcf_judge.grade_run(store, ticker, "gemini-4-neon-high", lambda _p: good, on=on)
    assert res["result"] == "cleared"


def _add_price(
    store: KernelStore, ticker: str, observed_on: str, value: float, *, currency: str = "USD"
) -> int:
    ids = store.add_series(
        [
            {
                "series_key": f"price:{ticker}",
                "ticker": ticker,
                "kind": "price",
                "observed_on": observed_on,
                "value": value,
                "unit": "price",
                "currency": currency,
                "publisher": "yahoo_finance",
                "captured_at": f"{observed_on}T21:00:00+00:00",
            }
        ]
    )
    return ids[0]


def _add_valuation(
    store: KernelStore,
    ticker: str,
    series_key: str,
    observed_on: str,
    value: float,
    *,
    unit: str = "x",
    detail: dict[str, Any] | None = None,
) -> int:
    ids = store.add_series(
        [
            {
                "series_key": series_key,
                "ticker": ticker,
                "kind": "valuation",
                "observed_on": observed_on,
                "value": value,
                "unit": unit,
                "publisher": "kernel.valuation",
                "detail_json": json.dumps(detail or {}),
                "captured_at": f"{observed_on}T21:05:00+00:00",
            }
        ]
    )
    return ids[0]


def _add_fact(
    store: KernelStore,
    ticker: str,
    metric_key: str,
    period_end: str,
    value: float,
    *,
    basis: str = "GAAP",
    kind: str = "reported",
    document_id: int | None = None,
) -> int:
    issuer_id = store.ensure_issuer(ticker)
    store.ensure_metrics([{"key": metric_key, "family": "financial", "label": metric_key}])
    fid = store.insert_one(
        "facts",
        {
            "issuer_id": issuer_id,
            "metric_key": metric_key,
            "period_end": period_end,
            "period_type": "Q3",
            "value": value,
            "unit": "percent",
            "basis": basis,
            "kind": kind,
            "document_id": document_id,
            "status": "admitted",
        },
    )
    store.commit()
    return fid


def _setup_dcf_store(
    tmp_path: Path,
    ticker: str = "NOW",
    *,
    observed_on: str = "2026-11-18",
    history: dict[str, Any] | None = None,
) -> tuple[KernelStore, sqlite3.Row]:
    store = kit.store_for(tmp_path, ticker)
    kit.evidence(store, ticker)
    source: dict[str, Any] = {
        "assumption_pass": {
            "model": "claude-sonnet-5-6",
            "prose": {
                "narrative": "Subscription growth compounds steadily above twenty percent.",
                "main_risks": "Enterprise seat expansion slowdown.",
            },
        },
        "price_observed_on": observed_on,
    }
    row = kit.saved(store, ticker, ENGINE, DOLLARS, on=observed_on, source=source)
    if history is not None:
        detail = json.loads(row["detail_json"])
        detail["history"] = history
        new_ids = store.add_series(
            [
                {
                    "series_key": row["series_key"],
                    "ticker": row["ticker"],
                    "kind": "dcf",
                    "observed_on": observed_on,
                    "value": float(row["value"]),
                    "unit": row["unit"],
                    "currency": row["currency"],
                    "publisher": row["publisher"],
                    "detail_json": json.dumps(detail),
                    "captured_at": f"{observed_on}T22:00:00+00:00",
                    "supersedes_id": int(row["id"]),
                }
            ]
        )
        row = store.series_by_id(new_ids)[0]
    return store, row


# --- C1: Ungraded/not-cleared DCF cited in brief ---------------------------------------------


def test_c1_blocks_ungraded_dcf_and_passes_once_cleared(tmp_path: Path) -> None:
    store, dcf_row = _setup_dcf_store(tmp_path, observed_on="2026-11-18")
    dcf_id = int(dcf_row["id"])
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## What is in the price\nThe model values the share at $900 [s:{dcf_id}].",
        citations=[
            {
                "cite": f"[s:{dcf_id}]",
                "series_key": str(dcf_row["series_key"]),
                "value": float(dcf_row["value"]),
            }
        ],
    )

    rep_ungraded = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert not rep_ungraded.ok
    assert "C1" in {f.id for f in rep_ungraded.blocks}

    # Same-family review_note is NOT cleared -> still blocked by C1
    _, _, weights = dcf_judge.rubric()
    good = json.dumps(
        {
            "scores": dict.fromkeys(weights, 1.0),
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered."),
            "findings": [],
        }
    )
    dcf_judge.grade_run(
        store, "NOW", "claude-opus-5-6", lambda _p: good, on="2026-11-18", allow_same_family=True
    )
    rep_note = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C1" in {f.id for f in rep_note.blocks}

    # Cross-family cleared -> C1 passes cleanly
    _clear_dcf(store, "NOW", on="2026-11-18")
    rep_clean = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C1" not in {f.id for f in rep_clean.findings}
    assert rep_clean.ok

    # Per-run check: drafting a newer ungraded DCF must NOT false-positive C1 on a brief citing
    # the earlier cleared DCF (C3 banner fires instead, never C1).
    kit.saved(
        store,
        "NOW",
        ENGINE,
        {**DOLLARS, "price": 960.0},
        on="2026-11-19",
        source={"assumption_pass": {"model": "claude-sonnet-5-6"}},
    )
    rep_draft = cohesion.check_cohesion(store, "NOW", on="2026-11-19")
    assert "C1" not in {f.id for f in rep_draft.findings}
    assert "C3" in {f.id for f in rep_draft.banners}
    store.close()


# --- C2: Single-snapshot parity (DCF runs, spot price, peer multiples) -----------------------


def test_c2_catches_conflicting_dcf_price_and_peer_snapshots_and_passes_clean(
    tmp_path: Path,
) -> None:
    store, dcf1 = _setup_dcf_store(tmp_path, observed_on="2026-11-16")
    dcf2 = kit.saved(
        store,
        "NOW",
        ENGINE,
        {**DOLLARS, "price": 950.0},
        on="2026-11-18",
        source={
            "assumption_pass": {"model": "claude-sonnet-5-6"},
            "price_observed_on": "2026-11-18",
        },
    )
    _clear_dcf(store, "NOW", on="2026-11-18")

    p_old = _add_price(store, "NOW", "2026-11-16", 800.0)
    p_new = _add_price(store, "NOW", "2026-11-18", 950.0)
    peer_old = _add_valuation(
        store, "NOW", "valuation:NOW:peer_forward_pe_median", "2026-11-16", 24.0
    )
    peer_new = _add_valuation(
        store, "NOW", "valuation:NOW:peer_forward_pe_median", "2026-11-18", 31.5
    )
    upside_id = _add_valuation(
        store,
        "NOW",
        "valuation:NOW:dcf_upside",
        "2026-11-18",
        0.10,
        unit="ratio",
        detail={"inputs": [f"[s:{int(dcf2['id'])}]", f"[s:{p_new}]"]},
    )

    # Clean single snapshot (same DCF + derived upside, same price, same peer median;
    # "trades at 15% discount" and "trades at 25 times" must NOT false-positive as spot prices)
    _save_brief(
        store,
        "NOW",
        "research_memo",
        "2026-09-30",
        f"## Thesis\nShares trade at $950 [s:{p_new}] (trading at 25 times earnings and 15% discount "
        f"to intrinsic value) vs peer median 31.5x [s:{peer_new}]. "
        f"DCF upside is 10.0% [s:{upside_id}] on [s:{int(dcf2['id'])}].\n\n"
        f"## Valuation\nNOW trades at 950.00 USD (price of 2026-11-18) [s:{p_new}]. "
        f"Peers on their aligned years: median 31.5x [s:{peer_new}].",
        sha_salt="clean",
    )
    clean = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C2" not in {f.id for f in clean.findings}

    # Defect 2a: Two conflicting DCF runs cited in one brief
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## What is in the price\nEarlier model [s:{int(dcf1['id'])}] vs updated [s:{int(dcf2['id'])}].",
        sha_salt="two-dcf",
    )
    rep_dcf = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C2" in {f.id for f in rep_dcf.blocks}

    # Defect 2b + 2c: Conflicting spot price and peer median between body and ## Valuation
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-12-31",
        f"## What is priced in\nStock trades at $800 [s:{p_old}] with peer median 24.0x [s:{peer_old}].\n\n"
        f"## Valuation\nNOW trades at 950.00 USD (price of 2026-11-18) [s:{p_new}]. "
        f"Peers on their aligned years: median 31.5x [s:{peer_new}].",
        sha_salt="price-peer-mismatch",
    )
    rep_both = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    c2_words = [f.words for f in rep_both.blocks if f.id == "C2"]
    assert any("spot price" in w for w in c2_words)
    assert any("peer multiple" in w for w in c2_words)
    store.close()


# --- C3: Superseded DCF lineage --------------------------------------------------------------


def test_c3_banners_superseded_dcf_with_exact_drift_and_passes_latest(tmp_path: Path) -> None:
    store, old_dcf = _setup_dcf_store(tmp_path, observed_on="2026-11-12")
    old_val = float(old_dcf["value"])
    new_dcf = kit.saved(
        store,
        "NOW",
        ENGINE,
        {
            **DOLLARS,
            "bear:exit_multiple": float(DOLLARS["bear:exit_multiple"]) + 2.0,
            "base:exit_multiple": float(DOLLARS["base:exit_multiple"]) + 2.0,
            "bull:exit_multiple": float(DOLLARS["bull:exit_multiple"]) + 2.0,
        },
        on="2026-11-18",
        source={
            "assumption_pass": {"model": "claude-sonnet-5-6"},
            "price_observed_on": "2026-11-18",
        },
    )
    new_val = float(new_dcf["value"])
    _clear_dcf(store, "NOW", on="2026-11-18")

    # Brief citing older DCF -> C3 banner with exact drift % and dates
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## What is in the price\nDCF values shares at {old_val:.2f} [s:{int(old_dcf['id'])}].",
        sha_salt="old-dcf",
    )
    rep = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    c3 = [f for f in rep.banners if f.id == "C3"]
    assert len(c3) == 1
    expected_drift = round(((new_val - old_val) / old_val) * 100.0, 2)
    assert c3[0].detail["drift_pct"] == expected_drift
    assert c3[0].detail["cited_date"] == "2026-11-12"
    assert c3[0].detail["latest_date"] == "2026-11-18"
    assert f"{expected_drift:+.2f}%" in c3[0].words

    # Newer brief citing latest DCF -> no C3
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-10-01",
        f"## What is in the price\nDCF values shares at {new_val:.2f} [s:{int(new_dcf['id'])}].",
        sha_salt="new-dcf",
    )
    rep_clean = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C3" not in {f.id for f in rep_clean.findings}
    store.close()


# --- C4: Basis-key mixing --------------------------------------------------------------------


def test_c4_blocks_unexplained_basis_mixing_and_allows_disclosed_breaks(tmp_path: Path) -> None:
    mixed_history: dict[str, Any] = {
        "columns": ["fy-1", "ltm"],
        "breaks": [],
        "rows": [
            {
                "key": "gross_margin",
                "label": "Gross margin",
                "cells": {
                    "fy-1": {"value": 0.78, "basis": "GAAP", "cites": []},
                    "ltm": {"value": 0.82, "basis": "non-GAAP", "cites": []},
                },
            }
        ],
    }
    store, _ = _setup_dcf_store(tmp_path, observed_on="2026-11-18", history=mixed_history)
    f_gaap = _add_fact(store, "NOW", "calc:gross_margin", "2026-06-30", 78.0, basis="GAAP")
    f_nongaap = _add_fact(store, "NOW", "calc:gross_margin", "2026-09-30", 82.0, basis="non_GAAP")

    # Defect: mixed DCF history row AND mixed brief prose/table without disclosure
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        "## What changed\n"
        f"Gross margin expanded from 78.0% GAAP gross margin [f:{f_gaap}] to 82.0% ex-SBC gross margin [f:{f_nongaap}].\n\n"
        "| Metric | Q2 | Q3 |\n| --- | --- | --- |\n"
        f"| Gross margin | 78.0% [f:{f_gaap}] | 82.0% [f:{f_nongaap}] |\n",
        sha_salt="mixed",
    )
    rep_bad = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    c4_blocks = [f for f in rep_bad.blocks if f.id == "C4"]
    assert len(c4_blocks) >= 2  # both DCF history and brief caught

    # Also test GAAP FCF vs Adjusted/Owner FCF structured fact mixing (including "vs." sentence split)
    f_fcf_gaap = _add_fact(store, "NOW", "calc:free_cash_flow", "2026-06-30", 1_000.0, basis="GAAP")
    f_fcf_adj = _add_fact(
        store, "NOW", "calc:free_cash_flow", "2026-09-30", 1_400.0, basis="non_GAAP"
    )
    _save_brief(
        store,
        "NOW",
        "research_memo",
        "2026-09-30",
        "## Cash flow\n"
        f"Free cash flow was $1.0B [f:{f_fcf_gaap}] vs. $1.4B [f:{f_fcf_adj}] this year.",
        sha_salt="fcf-mixed",
    )
    rep_fcf = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert any(
        f.id == "C4" and "free_cash_flow" in list(f.detail.get("metrics") or [])
        for f in rep_fcf.blocks
    )
    store.close()

    # Clean case: disclosed basis break in DCF history, explicit reconciliation in brief,
    # and a code-written ## Drivers row with GAAP actual + (non-GAAP) guidance claim.
    disclosed_history: dict[str, Any] = {
        **mixed_history,
        "breaks": [
            {"kind": "basis:break", "metric": "basis:break", "target": "gross_margin"},
        ],
    }
    store2, _ = _setup_dcf_store(
        tmp_path / "clean", observed_on="2026-11-18", history=disclosed_history
    )
    f1 = _add_fact(store2, "NOW", "calc:gross_margin", "2026-06-30", 78.0, basis="GAAP")
    f2 = _add_fact(store2, "NOW", "calc:gross_margin", "2026-09-30", 79.0, basis="GAAP")
    f_guide = _add_fact(
        store2,
        "NOW",
        "claim:calc:gross_margin",
        "2026-12-31",
        82.0,
        basis="non_GAAP",
        kind="management_claim",
    )
    _save_brief(
        store2,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        "## What changed\n"
        f"GAAP gross margin expanded from 78.0% [f:{f1}] to 79.0% [f:{f2}]. "
        "GAAP operating margin was 18.0% (vs. 17.5% in Q2), while non-GAAP operating margin was 28.0%. "
        "Note on basis break: GAAP FCF and owner FCF are on separate bases and not directly comparable.\n\n"
        "## Drivers\n"
        "| Driver | Actual | Guidance |\n| --- | --- | --- |\n"
        f"| Gross margin | 79.0% [f:{f2}] | 2026-12-31: 82.0% (non-GAAP) [f:{f_guide}] |\n"
        "| Operating margin | 18.0% | 25.0% (non-GAAP) |\n\n"
        "Footnote: guidance is on a separate basis from GAAP actuals.\n",
        sha_salt="clean-basis",
    )
    rep_ok = cohesion.check_cohesion(store2, "NOW", on="2026-11-18")
    assert "C4" not in {f.id for f in rep_ok.findings}
    store2.close()


@pytest.mark.parametrize("section", ["warnings", "breaks"])
@pytest.mark.parametrize(
    "entry",
    [
        {"kind": "quarterly_step", "metric": "gross_margin", "summary": "Ratio moved 4 pp YoY"},
        {"kind": "quarterly_step", "metric": "gross_margin", "target": "gross_margin"},
        {"kind": "basis:break", "target": "adjusted_gross_margin", "summary": "gross_margin"},
        {"kind": "basis:break", "metric": "basis:break", "summary": "gross_margin"},
    ],
)
def test_c4_detected_steps_and_inexact_break_keys_never_exempt_mixed_rows(
    tmp_path: Path, section: str, entry: dict[str, str]
) -> None:
    history = {
        section: [entry],
        "rows": [
            {
                "key": "gross_margin",
                "cells": {
                    "fy_0": {"value": 0.78, "basis": "GAAP"},
                    "ltm": {"value": 0.82, "basis": "non-GAAP"},
                },
            }
        ],
    }
    store, _ = _setup_dcf_store(tmp_path, observed_on="2026-11-18", history=history)
    try:
        report = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
        assert any(f.id == "C4" for f in report.blocks)
    finally:
        store.close()


@pytest.mark.parametrize("state", ["admitted", "untargeted", "rejected", "absent"])
def test_c4_exempts_only_the_row_a_real_admitted_break_names(tmp_path: Path, state: str) -> None:
    """Real ``model_history`` output: revenue changed basis under an admitted break, while gross
    margin only has a detected quarterly step over gross profit of mixed basis."""
    store = kit.store_for(tmp_path, "NOW")
    store.ensure_metrics(
        [
            {"key": k, "family": "financial", "label": k}
            for k in ("fin:revenue", "fin:gross_profit", "basis:break")
        ]
    )
    shared = {"issuer_id": 1, "kind": "reported", "status": "admitted"}
    store.insert_rows(
        "facts",
        [
            {
                **shared,
                "metric_key": metric,
                "period_end": end,
                "period_type": period,
                "value": value,
                "unit": "USD_m",
                "basis": basis,
                "dims_json": "{}",
            }
            for end, period, basis, revenue, gross_profit in (
                ("2024-12-31", "FY", "non_GAAP", 360, 280),
                ("2025-12-31", "FY", "GAAP", 400, 300),
                ("2025-03-31", "Q1", "GAAP", 100, 75),
                ("2026-03-31", "Q1", "GAAP", 110, 77),
            )
            for metric, value in (("fin:revenue", revenue), ("fin:gross_profit", gross_profit))
        ],
    )
    if state != "absent":
        dims = {} if state == "untargeted" else {"metric": "fin:revenue", "passage_id": 7}
        break_id = store.insert_one(
            "facts",
            {
                **shared,
                "metric_key": "basis:break",
                "period_end": "2025-01-01",
                "dims_json": json.dumps(dims),
                "text_value": "Revenue moved to GAAP; gross_margin is discussed separately",
            },
        )
        store.commit()
        if state == "rejected":
            facts.override(store, break_id, "reject", "not a break")
    store.commit()
    row = kit.saved(store, "NOW", ENGINE, DOLLARS, on="2026-11-18")
    detail = json.loads(row["detail_json"])
    hist = dcf_history.model_history(
        store,
        "NOW",
        ENGINE,
        detail["inputs"],
        on="2026-11-18",
        spec=dcf_drivers.load_spec("NOW"),
        outputs=detail["outputs"],
    )
    assert detail["history"] == hist
    assert [(w["kind"], w["metric"]) for w in hist["warnings"]] == [
        ("quarterly_step", "gross_margin")
    ]
    assert [b.get("target") for b in hist["breaks"]] == {
        "admitted": ["fin:revenue"],
        "absent": [],
    }.get(state, [None])
    report = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    store.close()
    flagged = {str(f.detail.get("row")) for f in report.blocks if f.id == "C4"}
    if state == "admitted":
        assert flagged == {"gross_profit", "gross_margin"}
    else:
        assert {"revenue", "gross_profit", "gross_margin"} <= flagged


@pytest.mark.parametrize(
    ("target", "axis", "named"),
    [
        ("segment:revenue", "segment", {"seg_a_revenue"}),
        ("segment:revenue", "geography", set[str]()),
        ("segment:operating_income", "segment", set[str]()),
    ],
)
def test_segment_break_names_only_segment_revenue_rows(
    target: str, axis: str, named: set[str]
) -> None:
    brk = {"kind": "segment:break", "target": target, "axis": axis}
    rows = {
        "revenue": "fin:revenue",
        "seg_a_revenue": "kpi:UBER:mobility_revenue",
        "seg_a_volume": "kpi:UBER:mobility_gross_bookings",
        "seg_a_take_rate": None,
        "ebit": "fin:operating_income",
    }
    assert {
        k for k, m in rows.items() if dcf_history.break_names_row(brk, {"key": k, "metric": m})
    } == named


# --- C5: Pre-earnings evidence cutoff --------------------------------------------------------


def test_c5_blocks_post_release_evidence_and_allows_pre_release_or_retrospective(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    issuer_id = store.ensure_issuer("NOW")
    # Q3 2026 earnings release filed on 2026-10-28
    rel_doc = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "kind": "sec_earnings_filing",
            "period_end": "2026-09-30",
            "filed_at": "2026-10-28",
            "source": "sec",
        },
    )
    prior_doc = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "kind": "sec_earnings_filing",
            "period_end": "2026-06-30",
            "filed_at": "2026-07-29",
            "source": "sec",
        },
    )
    post_passage = store.insert_one(
        "passages",
        {
            "document_id": rel_doc,
            "kind": "prepared_remarks",
            "speaker": "CFO",
            "locator_json": "{}",
            "text": "Q3 revenue beat expectations.",
        },
    )
    store.commit()
    f_post = _add_fact(store, "NOW", "fin:revenue", "2026-09-30", 3_000.0, document_id=rel_doc)
    f_pre = _add_fact(store, "NOW", "fin:revenue", "2026-06-30", 2_800.0, document_id=prior_doc)
    p_post = _add_price(store, "NOW", "2026-10-30", 920.0)
    p_pre = _add_price(store, "NOW", "2026-10-26", 890.0)

    # Clean pre-brief citing only pre-release evidence -> zero C5
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-09-30",
        f"## Setup\nQ2 revenue was $2.8B [f:{f_pre}] and shares traded at $890 [s:{p_pre}].",
        sha_salt="clean-pre",
    )
    rep_clean = cohesion.check_cohesion(store, "NOW", on="2026-11-01")
    assert "C5" not in {f.id for f in rep_clean.findings}

    # Defect: pre-brief cites post-release price, Q3 reported fact, and Q3 release passage
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-09-30",
        f"## Setup\nShares traded at $920 [s:{p_post}], revenue hit $3.0B [f:{f_post}] per [p:{post_passage}].",
        sha_salt="leaky-pre",
    )
    rep_bad = cohesion.check_cohesion(store, "NOW", on="2026-11-01")
    c5 = [f for f in rep_bad.blocks if f.id == "C5"]
    assert len(c5) == 1
    assert len(c5[0].detail["offenders"]) == 3

    # Mid-prose "hindsight" must NOT disable C5!
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-09-30",
        f"## Setup\nIn hindsight, Q2 capex was cautious.\nShares traded at $920 [s:{p_post}].",
        sha_salt="hindsight-prose",
    )
    rep_hindsight = cohesion.check_cohesion(store, "NOW", on="2026-11-01")
    assert "C5" in {f.id for f in rep_hindsight.blocks}

    # Explicitly tagged retrospective on opening header -> C5 bypassed cleanly
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-09-30",
        f"[retrospective] ## Setup\nWritten retrospectively: price $920 [s:{p_post}], revenue [f:{f_post}].",
        sha_salt="retro-pre",
    )
    rep_retro = cohesion.check_cohesion(store, "NOW", on="2026-11-01")
    assert "C5" not in {f.id for f in rep_retro.findings}

    # Superseded prior-quarter leaky pre-brief surfaces as a C5 flag (never blocks active Q4 brief)
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-09-30",
        f"## Setup\nOld Q3 pre-brief citing post-release price $920 [s:{p_post}].",
        sha_salt="leaky-q3-before-q4",
    )
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## Readout\nQ3 revenue hit $3.0B [f:{f_post}].",
        sha_salt="q3-readout",
    )
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-12-31",
        f"## Setup\nClean Q4 pre-brief using Q3 revenue $3.0B [f:{f_post}].",
        sha_salt="clean-q4-pre",
    )
    rep_next_q = cohesion.check_cohesion(store, "NOW", on="2026-12-20")
    assert "C5" not in {f.id for f in rep_next_q.blocks}
    assert "C5" in {f.id for f in rep_next_q.flags}
    store.close()


def test_historical_already_printed_prebrief_downgraded_to_flag_without_next_q_schedule(
    tmp_path: Path,
) -> None:
    """An already-printed Q3 pre-brief with no Q4 schedule (e.g. MBGL) must flag, not block."""
    store = kit.store_for(tmp_path, "MBGT")
    issuer_id = store.ensure_issuer("MBGT")
    rel_doc = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "kind": "sec_earnings_filing",
            "period_end": "2026-09-30",
            "filed_at": "2026-11-12",
            "source": "sec",
        },
    )
    store.commit()
    p_post = _add_price(store, "MBGT", "2026-12-26", 25.0)
    f_q3 = _add_fact(store, "MBGT", "fin:revenue", "2026-09-30", 478.0, document_id=rel_doc)
    _save_brief(
        store,
        "MBGT",
        "pre_earnings_brief",
        "2026-09-30",
        f"## Setup\nOld Q3 pre-brief citing post-release price $25 [s:{p_post}].",
        sha_salt="hist-q3-pre",
    )
    _save_brief(
        store,
        "MBGT",
        "post_earnings_readout",
        "2026-09-30",
        f"## Readout\nQ3 revenue was $478M [f:{f_q3}].",
        sha_salt="q3-ro",
    )
    rep = cohesion.check_cohesion(store, "MBGT", on="2026-12-29")
    assert "C5" not in {f.id for f in rep.blocks}
    assert "C5" in {f.id for f in rep.flags}

    # Verify C1 also flags historical pre-briefs while still blocking active upcoming pre-briefs
    import datetime as dt

    dcf_row = kit.saved(store, "MBGT", ENGINE, DOLLARS, on="2026-12-29", source={"kind": "test"})
    dcf_id = int(dcf_row["id"])
    _save_brief(
        store,
        "MBGT",
        "pre_earnings_brief",
        "2026-09-30",
        f"## Setup\nOld Q3 pre-brief citing ungraded DCF [s:{dcf_id}].",
        sha_salt="hist-q3-c1",
    )
    rep_hist_c1 = cohesion.check_cohesion(store, "MBGT", on="2026-12-29")
    assert "C1" not in {f.id for f in rep_hist_c1.blocks}
    assert "C1" in {f.id for f in rep_hist_c1.flags}
    # Historical pre-brief (<= readout period) is excluded from active Tier-2 packet
    pkt_hist = cohesion.packet_cohesion(store, "MBGT", on="2026-12-29")
    assert "pre_earnings_brief" not in pkt_hist.artifact_texts

    _save_brief(
        store,
        "MBGT",
        "pre_earnings_brief",
        "2026-12-31",
        f"## Setup\nActive Q4 pre-brief citing ungraded DCF [s:{dcf_id}].",
        sha_salt="active-q4-c1",
    )
    rep_active_c1 = cohesion.check_cohesion(store, "MBGT", on="2026-12-29")
    assert "C1" in {f.id for f in rep_active_c1.blocks}
    pkt_active = cohesion.packet_cohesion(store, "MBGT", on="2026-12-29")
    assert "pre_earnings_brief" in pkt_active.artifact_texts

    # Verify research._latest_readout_notes drops wrapped [s:ID]/foreign cites & filters by today
    from kernel import loop as _loop
    from kernel import research as _research

    _save_brief(
        store,
        "MBGT",
        "post_earnings_readout",
        "2026-09-30",
        f"## What changed\n\nOur unapproved FV is $99 per share,\nwell above spot [s:{dcf_id}].\n\n"
        f"Foreign cite [f:999999] dropped.\n\n"
        f"Thesis check held [t:rule1] with Q3 revenue $478M [f:{f_q3}] and forward bar 15% [e:scenario@FY2027].\n\n"
        f"Valid basis break: Q3 revenue $478M [f:{f_q3}].\n\n"
        f"## Valuation\n\nShould be excluded.",
        sha_salt="ro-c1-filter",
        created_at="2026-12-29T00:00:00+00:00",
    )
    notes_ok, carried_ok = _research._latest_readout_notes(  # pyright: ignore[reportPrivateUsage]
        store, issuer_id, dt.date(2026, 12, 29)
    )
    assert notes_ok is not None and f_q3 in carried_ok
    assert "$478M" in notes_ok["excerpt"]
    assert "Thesis check held" in notes_ok["excerpt"] and "[t:" not in notes_ok["excerpt"]
    assert "[e:" not in notes_ok["excerpt"]
    assert "$99" not in notes_ok["excerpt"] and "[s:" not in notes_ok["excerpt"]
    assert "999999" not in notes_ok["excerpt"] and "Should be excluded" not in notes_ok["excerpt"]

    # Code-rendered working-model drivers block (fair value withheld) does not trigger C1,
    # while any prose cite of the same ungraded DCF still hard-blocks C1.
    from kernel import drivers as _drivers

    _save_brief(
        store,
        "MBGT",
        "research_memo",
        "2026-09-30",
        f"## Thesis\nClean prose without DCF cite.\n\n## Drivers\n{_drivers.WORKING_MODEL_HEADING}\n"
        f"| Assumption | Owner Model Assumptions: near term |\n| --- | --- |\n"
        f"| Revenue growth | 15.0% [s:{dcf_id}] |\n",
        sha_salt="working-table-b-c1-ok",
        created_at="2026-12-29T00:00:00+00:00",
    )
    rep_working_ok = cohesion.check_cohesion(store, "MBGT", on="2026-12-29")
    c1_blocks = [f for f in rep_working_ok.blocks if f.id == "C1"]
    assert all("research_memo" not in " ".join(f.artifacts) for f in c1_blocks)
    assert any("post_earnings_readout" in " ".join(f.artifacts) for f in c1_blocks)
    notes_past, _ = _research._latest_readout_notes(  # pyright: ignore[reportPrivateUsage]
        store, issuer_id, dt.date(2026, 12, 20)
    )
    assert notes_past is not None and "Valid basis break" not in notes_past["excerpt"]
    notes_none, _ = _research._latest_readout_notes(  # pyright: ignore[reportPrivateUsage]
        store, issuer_id, dt.date(2026, 10, 1)
    )
    assert notes_none is None

    # Verify working_dcf_scenarios has no [s:ID] or fair_value_per_share
    working = _research._working_dcf_scenarios(  # pyright: ignore[reportPrivateUsage]
        store, "MBGT", dt.date(2026, 12, 29)
    )
    assert working is not None
    assert "[s:" not in json.dumps(working) and "fair_value" not in json.dumps(working)

    # Verify loop.prompt guards [t:case] accurately on bundle["case"]
    p_no_case = _loop.prompt({"ticker": "MBGT", "case": [], "rules": []})
    assert "Do NOT cite [t:case]" in p_no_case
    p_with_case = _loop.prompt({"ticker": "MBGT", "case": [{"cite": "[t:case]"}], "rules": []})
    assert "State the case verdict with its [t:case] cite" in p_with_case

    # Verify style_revision is body-only (compact) and includes the failure note
    from kernel import artifacts as _artifacts

    sr = _loop.style_revision(
        "## Summary\nRevenue was $478M [f:1].",
        [_artifacts.GateFailure("prose_bloat", "2800 words", "too long")],
    )
    assert "Revenue was $478M [f:1]." in sr and "prose_bloat" in sr and "<evidence>" not in sr
    store.close()


# --- C6: Weekend / non-trading-day price date or >7 day divergence ---------------------------


def test_c6_flags_weekend_price_and_stale_divergence_and_passes_fresh_weekday(
    tmp_path: Path,
) -> None:
    # Clean: Wednesday 2026-11-18 DCF and Monday 2026-11-16 brief (2-day gap <= 7, both weekdays)
    store, _ = _setup_dcf_store(tmp_path, observed_on="2026-11-18")
    p_mon = _add_price(store, "NOW", "2026-11-16", 900.0)
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## Valuation\nNOW trades at 900.00 USD (price of 2026-11-16) [s:{p_mon}].",
        sha_salt="fresh",
    )
    rep_ok = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C6" not in {f.id for f in rep_ok.findings}

    # Defect 6a: Weekend price date (2026-11-14 is Saturday) + stale divergence (15 days > 7)
    p_old_sat = _add_price(
        store, "NOW", "2026-11-01", 850.0
    )  # 2026-11-01 is Sunday, 17 days before 11-18
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-10-01",
        f"## Valuation\nNOW trades at 850.00 USD (price of 2026-11-01) [s:{p_old_sat}].",
        sha_salt="weekend-stale",
    )
    rep_bad = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    c6 = [f for f in rep_bad.flags if f.id == "C6"]
    assert any("Sunday" in f.words for f in c6)
    assert any("17 calendar days" in f.words for f in c6)
    store.close()


# --- C10: Hygiene scan (briefs + DCF why/review_reasons, ccTLD safe) -------------------------


def test_c10_blocks_leaked_tokens_prs_filenames_enums_and_passes_clean_prose(
    tmp_path: Path,
) -> None:
    store = kit.store_for(tmp_path, "NOW")
    f_id = _add_fact(store, "NOW", "fin:revenue", "2026-09-30", 2_900.0)

    # Clean brief with normal markdown citation [f:id] and .py ccTLD URL -> zero C10
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## Quarter in one line\nSubscription revenue reached $2.9 billion [f:{f_id}] "
        "across https://www.mercadolibre.com.py/store and mercadolibre.com.py.",
        sha_salt="clean-hygiene",
    )
    rep_clean = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    assert "C10" not in {f.id for f in rep_clean.findings}

    # Dirty brief leaking raw cite tokens, PR #, filename, and status enums -> blocked
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-10-01",
        "## Headline [f:123]\n"
        "Revenue was {f:456} and check `[f:789]` after PR #42 in dcf_drivers.py.\n"
        "The model is currently not_cleared and only holds a review_note.",
        sha_salt="dirty-hygiene",
    )
    rep_dirty = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    c10 = [f for f in rep_dirty.blocks if f.id == "C10"]
    assert len(c10) == 1
    leaks_text = " ".join(c10[0].detail["leaks"])
    for expected in (
        "{f:456}",
        "`[f:789]`",
        "[f:123]",
        "PR #42",
        "dcf_drivers.py",
        "not_cleared",
        "review_note",
    ):
        assert expected in leaks_text
    store.close()


def test_c10_scans_dcf_why_records_and_review_reasons(tmp_path: Path) -> None:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    kit.saved(
        store,
        "NOW",
        ENGINE,
        DOLLARS,
        on="2026-11-18",
        source={
            "assumption_pass": {
                "model": "claude-sonnet-5-6",
                "prose": {"narrative": "Clean narrative."},
                "review_reasons": {"fade_check": "See PR #2005 for details."},
                "why": {"base:exit_multiple": {"anchor": "Value is {s:99} and not_cleared."}},
            }
        },
    )
    rep = cohesion.check_cohesion(store, "NOW", on="2026-11-18")
    c10 = [f for f in rep.blocks if f.id == "C10"]
    assert len(c10) == 1
    leaks = " ".join(c10[0].detail["leaks"])
    assert "PR #2005" in leaks and "{s:99}" in leaks and "not_cleared" in leaks
    store.close()


# --- Tier-2: packet_cohesion, quote verification, retry, hold, and CLI -----------------------


def test_tier2_packet_blindness_quote_verification_retry_and_hold(tmp_path: Path) -> None:
    store, dcf_row = _setup_dcf_store(tmp_path, observed_on="2026-11-18")
    _clear_dcf(store, "NOW", on="2026-11-18")
    dcf_id = int(dcf_row["id"])
    _save_brief(
        store,
        "NOW",
        "pre_earnings_brief",
        "2026-12-31",
        "Written by claude-sonnet-5-6\n## Setup\nEnterprise backlog acceleration is the key bull driver.",
        model="claude-sonnet-5-6",
        sha_salt="t2-pre",
    )
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## What changed\nNet debt rose sharply while DCF [s:{dcf_id}] assumes net cash.",
        model="claude-sonnet-5-6",
        sha_salt="t2-ro",
    )
    _save_brief(
        store,
        "NOW",
        "research_memo",
        "2026-09-30",
        "## Balance sheet\nBalance sheet liquidity covers five years of maturities.",
        model="claude-sonnet-5-6",
        sha_salt="t2-memo",
    )

    pkt = cohesion.packet_cohesion(store, "NOW", on="2026-11-18")
    assert set(pkt.artifact_texts) == {
        "dcf",
        "pre_earnings_brief",
        "post_earnings_readout",
        "research_memo",
    }
    # Author model names are stripped from the blind packet
    assert "claude-sonnet-5-6" not in pkt.text.lower()
    assert "Tier-1 deterministic findings" in pkt.text

    _, threshold, weights = cohesion.rubric()
    dims = tuple(weights)
    assert threshold == 0.85
    assert dims == (
        "narrative_to_dcf_mapping",
        "basis_valid_valuation_alignment",
        "near_term_bar_and_trigger_continuity",
        "open_loop_and_red_team_closure",
        "management_credibility_and_epistemic_parity",
    )

    # 1. Clean coherent reply -> verdict "coherent", stored in runs(job="cohesion_grade")
    coherent_json = json.dumps(
        {
            "scores": dict.fromkeys(dims, 1.0),
            "contradictions": [],
            "summary": "All four artifacts align.",
        }
    )
    res_ok = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", lambda _p: coherent_json, on="2026-11-18"
    )
    assert res_ok["verdict"] == "coherent"
    assert res_ok["weighted_score"] == 1.0
    assert res_ok["judge_independence"] == "cross_family"
    assert len(store.runs(cohesion.JOB)) == 1

    # 2. Hallucinated quote triggers 1 retry -> fixed verbatim quote succeeds as contradictions_found
    bad_quote_reply = json.dumps(
        {
            "scores": {**dict.fromkeys(dims, 1.0), "narrative_to_dcf_mapping": 0.5},
            "contradictions": [
                {
                    "severity": "P1",
                    "dimension": "narrative_to_dcf_mapping",
                    "artifacts": ["post_earnings_readout", "research_memo"],
                    "quote_a": "This quote was totally hallucinated by the judge",
                    "quote_b": "Balance sheet liquidity covers five years of maturities.",
                    "defect": "Debt stance differs.",
                    "resolution": "Reconcile balance sheet debt bridge.",
                }
            ],
            "summary": "Balance sheet tension.",
        }
    )
    fixed_quote_reply = json.dumps(
        {
            "scores": {**dict.fromkeys(dims, 1.0), "narrative_to_dcf_mapping": 0.5},
            "contradictions": [
                {
                    "severity": "P1",
                    "dimension": "narrative_to_dcf_mapping",
                    "artifacts": ["post_earnings_readout", "research_memo"],
                    "quote_a": "Net debt rose sharply",
                    "quote_b": "Balance sheet liquidity covers five years of maturities.",
                    "defect": "Readout flags rising net debt without matching memo buffer.",
                    "resolution": "Update memo balance sheet section with Q3 debt figures.",
                }
            ],
            "summary": "Balance sheet tension verified.",
        }
    )
    replies = iter([bad_quote_reply, fixed_quote_reply])
    calls: list[str] = []

    def retrying_ask(prompt_txt: str) -> str:
        calls.append(prompt_txt)
        return next(replies)

    res_retry = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", retrying_ask, on="2026-11-18"
    )
    assert len(calls) == 2
    assert res_retry["verdict"] == "contradictions_found"
    assert res_retry["retried"] and "not found verbatim" in res_retry["retried"][0]
    assert len(res_retry["contradictions"]) == 1

    # 3. Persistent hallucinated quote after retry -> verdict "hold"
    res_degraded = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", lambda _p: bad_quote_reply, on="2026-11-18"
    )
    assert res_degraded["verdict"] == "hold"
    assert res_degraded["reason_code"] == "judge_degraded"

    # 4. Failed LLM call -> verdict "hold" with judge_failed
    def failing_ask(_p: str) -> str:
        raise llm.LLMError("rate_limited", model="gemini-4-neon-high", transport="agy")

    res_fail = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", failing_ask, on="2026-11-18"
    )
    assert res_fail["verdict"] == "hold"
    assert res_fail["reason_code"] == "judge_failed"
    store.close()


def test_grade_cohesion_fail_fast_blindness_same_family_downgrade_and_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, dcf_row = _setup_dcf_store(tmp_path, observed_on="2026-11-18")
    dcf_id = int(dcf_row["id"])
    # Ungraded DCF cited in brief -> C1 Tier-1 block!
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## Summary\nDCF [s:{dcf_id}] written by Gemini 4 Neon and claude-fable-5-1.",
        model="claude-sonnet-5-6",
        sha_salt="ff-1",
    )

    def never_called(_p: str) -> str:
        raise AssertionError("LLM must not be called")

    # 1. Bare model alias rejected
    with pytest.raises(ValueError, match="not a full model ID"):
        cohesion.grade_cohesion(store, "NOW", "opus", never_called, on="2026-11-18")

    # 2. Fail fast on Tier-1 block without calling the LLM
    blocked = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", never_called, on="2026-11-18"
    )
    assert blocked["verdict"] == "contradictions_found"
    assert blocked["reason_code"] == "tier1_blocked"

    # 3. Packet strips "gemini 4 neon", "claude-fable-5-1", and judge_model
    _clear_dcf(store, "NOW", on="2026-11-18")
    pkt = cohesion.packet_cohesion(store, "NOW", on="2026-11-18", judge_model="gemini-4-neon-high")
    assert "gemini 4 neon" not in pkt.text.lower()
    assert "claude-fable-5-1" not in pkt.text.lower()

    # 4. Same-family judge can NEVER clear "coherent" -> downgraded to "review_note"
    _, _, weights = cohesion.rubric()
    coherent_json = json.dumps(
        {"scores": dict.fromkeys(weights, 1.0), "contradictions": [], "summary": "Aligned."}
    )
    same_fam = cohesion.grade_cohesion(
        store, "NOW", "claude-opus-5-6", lambda _p: coherent_json, on="2026-11-18"
    )
    assert same_fam["verdict"] == "review_note"
    assert same_fam["reason_code"] == "same_family_override"
    assert same_fam["judge_independence"] == "same_family"

    # 5. Completion preserves fallback_from AND downgrades if fallback lands in author family
    comp_ok = cohesion.grade_cohesion(
        store,
        "NOW",
        "gemini-4-neon-high",
        lambda _p: llm.Completion(
            coherent_json, "gemini-4-neon-medium", fallback_from="gemini-4-neon-high"
        ),
        on="2026-11-18",
    )
    assert comp_ok["verdict"] == "coherent"
    assert comp_ok["judge_model"] == "gemini-4-neon-medium"
    assert comp_ok["judge_fallback_from"] == "gemini-4-neon-high"

    comp_same = cohesion.grade_cohesion(
        store,
        "NOW",
        "gemini-4-neon-high",
        lambda _p: llm.Completion(
            coherent_json, "claude-opus-5-6", fallback_from="gemini-4-neon-high"
        ),
        on="2026-11-18",
    )
    assert comp_same["verdict"] == "review_note"
    assert comp_same["judge_independence"] == "same_family"

    # 6. Unredacted packet leak triggers packet_not_blind hold without calling LLM
    leaked_pkt = cohesion.CohesionPacket(
        ticker=pkt.ticker,
        as_of=pkt.as_of,
        text=pkt.text + "\nLeaked Gemini 4 Neon mention.",
        artifact_texts=pkt.artifact_texts,
        artifacts_checked=pkt.artifacts_checked,
        report=pkt.report,
    )

    def _leaked_packet(*_a: object, **_kw: object) -> cohesion.CohesionPacket:
        return leaked_pkt

    monkeypatch.setattr(cohesion, "packet_cohesion", _leaked_packet)
    blind_hold = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", never_called, on="2026-11-18"
    )
    assert blind_hold["verdict"] == "hold" and blind_hold["reason_code"] == "packet_not_blind"
    store.close()


def test_grade_cohesion_downgrades_when_any_artifact_has_unknown_author(tmp_path: Path) -> None:
    # P1-3: Claude DCF + legacy unknown-author brief -> Gemini must NOT get cross_family / coherent
    store, _ = _setup_dcf_store(tmp_path, observed_on="2026-11-18")
    _clear_dcf(store, "NOW", on="2026-11-18")
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        "## Summary\nRevenue compounded steadily.",
        model="purpose:post_earnings_readout",
        sha_salt="unk-1",
    )
    _, _, weights = cohesion.rubric()
    coherent_json = json.dumps(
        {"scores": dict.fromkeys(weights, 1.0), "contradictions": [], "summary": "Aligned."}
    )
    res = cohesion.grade_cohesion(
        store, "NOW", "gemini-4-neon-high", lambda _p: coherent_json, on="2026-11-18"
    )
    assert res["has_unknown_author"] is True
    assert res["judge_independence"] == "unknown_author"
    assert res["verdict"] == "review_note"
    assert res["reason_code"] == "unknown_author"

    # Deferrable pause returns queued dict with both "id" and "verdict": "hold"
    def paused(_p: str) -> str:
        raise llm.LLMError("quota", model="gemini-4-neon-high", transport=llm.AGY_TRANSPORT)

    queued = cohesion.grade_cohesion(store, "NOW", "gemini-4-neon-high", paused, on="2026-11-18")
    assert queued["status"] == "queued" and queued["verdict"] == "hold"
    assert isinstance(queued["id"], int)
    store.close()


def test_cli_cohesion_deterministic_only_and_full_judge_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, dcf_row = _setup_dcf_store(tmp_path, observed_on=dt.date.today().isoformat())
    dcf_id = int(dcf_row["id"])
    _save_brief(
        store,
        "NOW",
        "post_earnings_readout",
        "2026-09-30",
        f"## Valuation note\nDCF value [s:{dcf_id}].",
        model="claude-sonnet-5-6",
        sha_salt="cli-1",
    )
    db = tmp_path / "k.db"
    store.close()

    # --deterministic-only: zero LLM calls, returns exit code 1 because DCF is ungraded (C1 block)
    llm_called = False

    def boom(*_args: Any, **_kwargs: Any) -> llm.Completion:
        nonlocal llm_called
        llm_called = True
        raise AssertionError("LLM must not be called in --deterministic-only mode")

    def closed_window(_now: object) -> bool:
        return True

    def open_window(_now: object) -> bool:
        return False

    monkeypatch.setattr(llm, "complete", boom)
    monkeypatch.setattr(llm, "agy_complete", boom)
    # Even if protected window returns True, --deterministic-only must still run!
    monkeypatch.setattr(loop, "protected", closed_window)

    rc_block = cli.main(
        ["eval", "cohesion", "--ticker", "NOW", "--db", str(db), "--deterministic-only"]
    )
    assert rc_block == 1
    assert not llm_called
    out_block = json.loads(capsys.readouterr().out)
    assert out_block["ok"] is False
    assert any(f["id"] == "C1" for f in out_block["findings"])

    # Clear the DCF -> --deterministic-only returns exit code 0
    store2 = KernelStore.open(db)
    _clear_dcf(store2, "NOW", on=dt.date.today().isoformat())
    store2.close()

    rc_ok = cli.main(
        ["eval", "cohesion", "--ticker", "NOW", "--db", str(db), "--deterministic-only"]
    )
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True

    # Full judge mode: uses cross-family judge_model_for() and returns 0 when coherent
    _, _, weights = cohesion.rubric()
    good_reply = json.dumps(
        {"scores": dict.fromkeys(weights, 1.0), "contradictions": [], "summary": "Coherent."}
    )
    seen_models: list[str] = []

    def fake_complete(_prompt: str, *, model: str, **_: Any) -> llm.Completion:
        seen_models.append(model)
        return llm.Completion(good_reply, model)

    monkeypatch.setattr(llm, "complete", fake_complete)
    monkeypatch.setattr(llm, "agy_complete", fake_complete)
    monkeypatch.setattr(loop, "protected", open_window)

    rc_judge = cli.main(["eval", "cohesion", "--ticker", "NOW", "--db", str(db)])
    assert rc_judge == 0
    out_judge = json.loads(capsys.readouterr().out)
    assert out_judge["verdict"] == "coherent"
    assert seen_models and not seen_models[0].startswith("claude")  # cross-family vs claude author


def test_public_boundary_and_zero_raw_sql() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "verify_public_tree", repo_root / "execution" / "verify_public_tree.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for rel in (
        "src/kernel/cohesion.py",
        "src/kernel/evals/rubrics/cohesion.md",
        "src/kernel/skills/cohesion-judge/SKILL.md",
    ):
        data = (repo_root / rel).read_bytes()
        assert mod.content_violation_categories(rel, data) == set(), rel
    cohesion_src = (repo_root / "src/kernel/cohesion.py").read_text("utf-8")
    assert ".execute(" not in cohesion_src
    assert ".executemany(" not in cohesion_src
    assert ".executescript(" not in cohesion_src
