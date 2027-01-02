"""Weighted 0.00-1.00 evals for DCF logic, DCF presentation/UX, cross-artifact cohesion,
and the semantic-only ``grounding_and_attribution`` gate. Zero LLM calls."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from kernel import cohesion, dcf, dcf_check, dcf_judge, dcf_view_check, judge, loop, ownerbar
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic

DAY = kit.ON
JUDGE = "gemini-9-judge-high"
WRITER = "claude-writer-7"
INPUTS = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}


def _logic_reply(scores: dict[str, float], *findings: dict[str, Any]) -> str:
    return json.dumps(
        {
            "scores": scores,
            "questions": dict.fromkeys(dcf_judge.QUESTIONS, "Answered cleanly."),
            "findings": list(findings),
        }
    )


def _pres_reply(scores: dict[str, float], *findings: dict[str, Any]) -> str:
    return json.dumps({"scores": scores, "findings": list(findings)})


def _cohesion_reply(scores: dict[str, float], *contradictions: dict[str, Any]) -> str:
    return json.dumps(
        {
            "scores": scores,
            "contradictions": list(contradictions),
            "summary": "Cross-artifact review complete.",
        }
    )


def _setup_run(
    tmp_path: Path, *, with_history_and_call: bool = False, leaked_model_note: bool = False
) -> KernelStore:
    store = kit.store_for(tmp_path, "NOW")
    kit.evidence(store, "NOW")
    if with_history_and_call:
        iid = store.ensure_issuer("NOW")
        store.ensure_metrics(
            [
                {"key": "fin:revenue", "family": "financial", "label": "Revenue"},
                {"key": "fin:operating_income", "family": "financial", "label": "Operating income"},
                {"key": "fin:gross_profit", "family": "financial", "label": "Gross profit"},
                {"key": "fin:capex", "family": "financial", "label": "CapEx"},
                {"key": "fin:da", "family": "financial", "label": "D&A"},
            ]
        )
        filing = store.insert_one(
            "documents",
            {
                "issuer_id": iid,
                "kind": "sec_10k",
                "period_end": "2025-12-31",
                "filed_at": "2026-02-15",
                "source": "sec",
            },
        )
        for yr, rev, ebit, gp in (
            ("2024-12-31", 8_971.0, 1_100.0, 7_100.0),
            ("2025-12-31", 10_984.0, 1_500.0, 8_700.0),
        ):
            for metric, val in (
                ("fin:revenue", rev),
                ("fin:operating_income", ebit),
                ("fin:gross_profit", gp),
                ("fin:capex", rev * 0.05),
                ("fin:da", rev * 0.04),
            ):
                store.insert_one(
                    "facts",
                    {
                        "issuer_id": iid,
                        "metric_key": metric,
                        "period_end": yr,
                        "period_type": "FY",
                        "value": val,
                        "unit": "USD",
                        "currency": "USD",
                        "scale": "millions",
                        "basis": "GAAP",
                        "kind": "reported",
                        "document_id": filing,
                        "status": "admitted",
                    },
                )
        call = store.insert_one(
            "documents",
            {
                "issuer_id": iid,
                "kind": "ir_transcript",
                "period_end": "2026-09-30",
                "filed_at": "2026-10-25",
                "source": "ir",
            },
        )
        store.insert_one(
            "passages",
            {
                "document_id": call,
                "kind": "prepared_remarks",
                "speaker": "CEO",
                "locator_json": "{}",
                "text": (
                    "Subscription revenue growth remained durable this quarter as enterprise "
                    "demand and workflow volume expanded across all core verticals."
                ),
            },
        )
        store.commit()
    inputs = (
        {
            **INPUTS,
            "bear:exit_multiple_y5": 10.0,
            "base:exit_multiple_y5": 14.0,
            "bull:exit_multiple_y5": 18.0,
        }
        if with_history_and_call
        else INPUTS
    )
    narrative = (
        f"Enterprise subscription growth compounds cleanly (by {WRITER})."
        if leaked_model_note
        else "Enterprise subscription growth compounds cleanly."
    )
    kit.saved(
        store,
        "NOW",
        "driver:acv",
        inputs,
        source={
            "assumption_pass": {
                "model": WRITER,
                "prose": {
                    "narrative": narrative,
                    "reasoning": "Retention and expansion drive operating leverage.",
                    "main_risks": "Seat compression from IT budget tightening.",
                },
                "why": {
                    "base:exit_multiple": {
                        "anchor": "Anchored to lifecycle growth and RONIC.",
                        "counter_argument": "Multiple could compress if growth slows.",
                    }
                },
            }
        },
    )
    return store


# --- 1. Weighted DCF Valuation Logic Eval ----------------------------------------------------


def test_dcf_logic_weighted_scoring_threshold_floor_and_escalations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text, threshold, weights = dcf_judge.rubric()
    assert threshold == 0.85
    assert weights == {
        "driver_and_operating_trajectory": 0.40,
        "terminal_value_and_lifecycle_returns": 0.30,
        "scenario_asymmetry_and_risk_calibration": 0.20,
        "peer_and_market_triangulation": 0.10,
    }
    assert sum(weights.values()) == pytest.approx(1.0)
    assert "0.25 increments" in text

    store = _setup_run(tmp_path)
    try:
        # Exact pass boundary: 0.40*0.75 + 0.30*1.00 + 0.20*0.75 + 0.10*1.00 = 0.85 -> cleared
        at_bar = {
            "driver_and_operating_trajectory": 0.75,
            "terminal_value_and_lifecycle_returns": 1.00,
            "scenario_asymmetry_and_risk_calibration": 0.75,
            "peer_and_market_triangulation": 1.00,
        }
        res_pass = dcf_judge.grade_run(store, "NOW", JUDGE, lambda _p: _logic_reply(at_bar), on=DAY)
        assert res_pass["result"] == "cleared"
        assert res_pass["weighted_score"] == 0.85
        assert res_pass["pass_threshold"] == 0.85
        assert res_pass["rubric_version"] == judge.WEIGHTED_RUBRIC

        # Just below threshold: 0.40*0.75 + 0.30*1.00 + 0.20*0.75 + 0.10*0.75 = 0.825 -> not_cleared
        below_bar = {**at_bar, "peer_and_market_triangulation": 0.75}
        res_low = dcf_judge.grade_run(
            store, "NOW", JUDGE, lambda _p: _logic_reply(below_bar), on=DAY
        )
        assert res_low["result"] == "not_cleared"
        assert res_low["weighted_score"] == 0.825
        assert "below 0.85" in res_low["reason"]

        # Single-facet floor (< 0.50) fails even when weighted_score (0.925) >= 0.85
        floor_breach = {
            "driver_and_operating_trajectory": 1.00,
            "terminal_value_and_lifecycle_returns": 1.00,
            "scenario_asymmetry_and_risk_calibration": 1.00,
            "peer_and_market_triangulation": 0.25,
        }
        res_floor = dcf_judge.grade_run(
            store, "NOW", JUDGE, lambda _p: _logic_reply(floor_breach), on=DAY
        )
        assert res_floor["result"] == "not_cleared"
        assert res_floor["weighted_score"] == 0.925
        assert "below the floor of 0.5" in res_floor["reason"]

        # Non-0.25 increment or legacy 1-5 score is rejected by validate_facets
        bad_reply = _logic_reply({**at_bar, "peer_and_market_triangulation": 0.80})
        res_bad = dcf_judge.grade_run(store, "NOW", JUDGE, lambda _p: bad_reply, on=DAY)
        assert res_bad["result"] == "hold" and res_bad["reason_code"] == "judge_degraded"

        # Unresolved gate escalations (PR A forward-compat via getattr) fail fast before LLM call
        @dataclass(frozen=True)
        class _EscalatedReport:
            blocks: tuple[Any, ...] = ()
            escalations: tuple[str, ...] = ("escalate T4: RONIC 85% exceeds cap",)
            findings: tuple[Any, ...] = ()

        def _escalated(*_a: object, **_kw: object) -> _EscalatedReport:
            return _EscalatedReport()

        monkeypatch.setattr(dcf_check, "check_run", _escalated)

        def _never(_p: str) -> str:
            raise AssertionError("LLM must not be called when gate has unresolved escalations")

        res_esc = dcf_judge.grade_run(store, "NOW", JUDGE, _never, on=DAY, gate=True)
        assert res_esc["result"] == "not_cleared"
        assert res_esc["reason_code"] == "gate_escalated"
        assert res_esc["escalations"] == ["escalate T4: RONIC 85% exceeds cap"]
    finally:
        store.close()


def test_dcf_judge_preserves_legacy_1_to_5_backward_compatibility() -> None:
    legacy_pass: dict[str, Any] = {
        "scores": {"structure": 4.5, "calculation": 4.0, "terminal_value": 5.0},
        "findings": [],
        "accepted": [],
        "blocks": [],
    }
    assert dcf_judge.verdict(legacy_pass) == ("cleared", "every condition is met")

    legacy_fail: dict[str, Any] = {
        "scores": {"structure": 4.5, "honesty": 3.5},
        "findings": [],
        "accepted": [],
        "blocks": [],
    }
    res, reason = dcf_judge.verdict(legacy_fail)
    assert res == "not_cleared" and "honesty scored 3.5, below 4" in reason

    # Even if a legacy dict accidentally had rubric_version set, scores > 1.0 still use 1-5 logic
    legacy_over_one: dict[str, Any] = {**legacy_pass, "rubric_version": 2}
    assert not judge.is_weighted(legacy_over_one)
    assert dcf_judge.verdict(legacy_over_one)[0] == "cleared"


# --- 2. Separate DCF Presentation & UX Eval --------------------------------------------------


def test_dcf_presentation_rubric_packet_parity_and_separate_grading(tmp_path: Path) -> None:
    text, threshold, weights = dcf_judge.presentation_rubric()
    assert threshold == 0.85
    assert weights == {
        "decision_first_scannability": 0.30,
        "concise_owner_voice": 0.30,
        "side_panel_context_quality": 0.25,
        "table_clarity_and_epistemic_signaling": 0.15,
    }
    assert sum(weights.values()) == pytest.approx(1.0)
    assert "dcf_presentation" in text

    store = _setup_run(tmp_path, with_history_and_call=True, leaked_model_note=True)
    try:
        row = dcf.latest(store, "NOW")
        assert row is not None
        pkt = dcf_judge.packet_presentation(store, row, on=DAY, gate=True, judge_model=JUDGE)
        assert not pkt.blocks, f"Unexpected page check faults: {pkt.blocks}"
        assert WRITER not in pkt.text and JUDGE not in pkt.text
        assert dcf_view_check.GRADE_KPI not in pkt.text
        assert "view:kpi:1" in pkt.run_fields
        assert "view:note:narrative" in pkt.run_fields
        assert any(k.startswith("view:panel:") for k in pkt.run_fields)
        assert any(k.startswith("view:row:") for k in pkt.run_fields)

        # Grading presentation stores under dcf_presentation_grade and NEVER clears dcf_run_grade!
        good_scores = {
            "decision_first_scannability": 1.00,
            "concise_owner_voice": 0.75,
            "side_panel_context_quality": 1.00,
            "table_clarity_and_epistemic_signaling": 0.75,
        }
        # 0.30*1 + 0.30*0.75 + 0.25*1 + 0.15*0.75 = 0.8875 >= 0.85
        pres_ok = dcf_judge.grade_presentation(
            store, "NOW", JUDGE, lambda _p: _pres_reply(good_scores), on=DAY, gate=True
        )
        assert pres_ok["result"] == "cleared"
        assert pres_ok["weighted_score"] == 0.8875
        assert len(store.runs(dcf_judge.PRESENTATION_JOB)) == 1
        assert len(store.runs(dcf_judge.RUN_JOB)) == 0
        assert dcf_judge.presentation_standing(store, "NOW") is not None
        assert dcf_judge.standing(store, "NOW") is None
        assert not dcf_judge.is_cleared(store, "NOW")

        # Verified view:... P1 finding fails presentation clearance
        p1_finding = {
            "cell": "view:kpi:1",
            "quote": "Base fair value",
            "evidence": ["view:note:narrative"],
            "severity": "P1",
            "dimension": "decision_first_scannability",
            "defect": "Headline KPI omits core driver context.",
            "effect": "Owner must dig into notes.",
        }
        pres_p1 = dcf_judge.grade_presentation(
            store, "NOW", JUDGE, lambda _p: _pres_reply(good_scores, p1_finding), on=DAY, gate=True
        )
        assert pres_p1["result"] == "not_cleared" and "1 open P1" in pres_p1["reason"]

        # Single-facet floor breach on presentation rubric fails even if weighted >= 0.85
        pres_floor = dcf_judge.grade_presentation(
            store,
            "NOW",
            JUDGE,
            lambda _p: _pres_reply(
                {**dict.fromkeys(weights, 1.0), "table_clarity_and_epistemic_signaling": 0.25}
            ),
            on=DAY,
            gate=True,
        )
        assert pres_floor["result"] == "not_cleared"
        assert pres_floor["weighted_score"] == 0.8875
        assert "below the floor of 0.5" in pres_floor["reason"]
    finally:
        store.close()


def test_dcf_view_check_catches_leaks_and_presentation_fails_fast(tmp_path: Path) -> None:
    leaked_html = (
        "<div class='dcf-kpi'><span class='k-label'>Base fair value</span>"
        "<strong class='dcf-kpi-val'>$120 [f:12345]</strong></div>"
    )
    found = dcf_view_check.faults(leaked_html, "", run_id=1, turns=())
    assert any("[f:12345]" in f for f in found)
    assert any("sticky:" in f for f in found)

    # A DCF without historicals triggers automated page check fault -> grade_presentation fails fast
    store = _setup_run(tmp_path, with_history_and_call=False)
    try:

        def _never(_p: str) -> str:
            raise AssertionError("LLM must not be called when page parity checks fail")

        blocked = dcf_judge.grade_presentation(store, "NOW", JUDGE, _never, on=DAY, gate=True)
        assert blocked["result"] == "not_cleared"
        assert blocked["reason_code"] == "gate_blocked"
        assert blocked["blocks"]
    finally:
        store.close()


# --- 3. Weighted Cross-Artifact Cohesion Eval ------------------------------------------------


def test_cohesion_rubric_directional_match_weights_threshold_floor_and_legacy(
    tmp_path: Path,
) -> None:
    text, threshold, weights = cohesion.rubric()
    assert threshold == 0.85
    assert weights == {
        "narrative_to_dcf_mapping": 0.30,
        "basis_valid_valuation_alignment": 0.25,
        "near_term_bar_and_trigger_continuity": 0.20,
        "open_loop_and_red_team_closure": 0.15,
        "management_credibility_and_epistemic_parity": 0.10,
    }
    assert sum(weights.values()) == pytest.approx(1.0)
    # Explicit directional "Match" rule embedded in cohesion.md
    for phrase in ("±5%", "±100bp", "±50bp", "±0.5x", "reconciliation"):
        assert phrase in text
    skill = loop.skill("cohesion-judge")
    for facet in weights:
        assert f'"{facet}"' in skill

    # Exact weighted boundary: 0.30*0.75 + 0.25*1.0 + 0.20*0.75 + 0.15*0.75 + 0.10*1.0 = 0.8375 (fail)
    # vs 0.30*1.0 + 0.25*1.0 + 0.20*0.75 + 0.15*0.50 + 0.10*0.75 = 0.85 (pass)
    at_bar = {
        "narrative_to_dcf_mapping": 1.00,
        "basis_valid_valuation_alignment": 1.00,
        "near_term_bar_and_trigger_continuity": 0.75,
        "open_loop_and_red_team_closure": 0.50,
        "management_credibility_and_epistemic_parity": 0.75,
    }
    v_pass, _ = cohesion.compute_verdict(at_bar, [], [], weights=weights, pass_threshold=threshold)
    assert v_pass == "coherent"

    below_bar = {**at_bar, "management_credibility_and_epistemic_parity": 0.50}
    v_low, why_low = cohesion.compute_verdict(
        below_bar, [], [], weights=weights, pass_threshold=threshold
    )
    assert v_low == "contradictions_found" and "below 0.85" in why_low

    # Single-facet floor (< 0.50) fails even when weighted_score (0.925) >= 0.85
    floor_breach = {
        **dict.fromkeys(weights, 1.00),
        "management_credibility_and_epistemic_parity": 0.25,
    }
    v_floor, why_floor = cohesion.compute_verdict(
        floor_breach, [], [], weights=weights, pass_threshold=threshold
    )
    assert v_floor == "contradictions_found" and "below the floor of 0.5" in why_floor

    # Legacy 1-5 cohesion grades remain supported cleanly
    legacy_scores = {"X1": 4.5, "X2": 4.0, "X3": 4.5, "X4": 5.0, "X5": 4.0, "X6": 4.0}
    legacy_ok: dict[str, Any] = {
        "scores": legacy_scores,
        "contradictions": [],
        "tier1": {"blocks": []},
    }
    assert cohesion.verdict(legacy_ok)[0] == "coherent"
    assert cohesion.compute_verdict(legacy_scores, [], [])[0] == "coherent"

    legacy_bad: dict[str, Any] = {**legacy_ok, "scores": {**legacy_scores, "X4": 3.5}}
    v_leg, why_leg = cohesion.verdict(legacy_bad)
    assert v_leg == "contradictions_found" and "X4 scored 3.5, below 4" in why_leg

    # End-to-end grade_cohesion persists weighted_score, pass_threshold, rubric_version
    store = _setup_run(tmp_path)
    try:
        dcf_judge.grade_run(
            store,
            "NOW",
            JUDGE,
            lambda _p: _logic_reply(dict.fromkeys(dcf_judge.rubric()[2], 1.0)),
            on=DAY,
        )
        res = cohesion.grade_cohesion(
            store, "NOW", JUDGE, lambda _p: _cohesion_reply(at_bar), on=DAY
        )
        assert res["verdict"] == "coherent"
        assert res["weighted_score"] == 0.85
        assert res["pass_threshold"] == 0.85
        assert res["rubric_version"] == judge.WEIGHTED_RUBRIC

        res_floor = cohesion.grade_cohesion(
            store, "NOW", JUDGE, lambda _p: _cohesion_reply(floor_breach), on=DAY
        )
        assert res_floor["verdict"] == "contradictions_found"
        assert res_floor["weighted_score"] == 0.925
    finally:
        store.close()


# --- 4. Trimmed grounding_and_attribution Gate in _shared_mbi_definitions.md -----------------


def test_shared_grounding_gate_stays_semantic_only_and_parsed_by_ownerbar() -> None:
    for name in ("mbi_deep_dive.md", "pre_earnings_preview.md", "post_earnings_readout.md"):
        text, _, _, caps = ownerbar.rubric(name)
        assert caps == {"grounding_and_attribution": 0.0}
        assert "artifacts.py" in text
        assert "epistemic misrepresentation" in text.lower()
        assert "absent disclosures" in text.lower()

    # Confirm hard ceiling cap at 0.0 still functions identically in ownerbar.score()
    _, _, weights, _ = ownerbar.rubric("post_earnings_readout.md")
    checks = {c["id"]: True for c in ownerbar.checks("readout", "RBRK")}
    reply = json.dumps(
        {
            "scores": {**dict.fromkeys(weights, 1.0), "grounding_and_attribution": 0.0},
            "checks": checks,
            "rationale": "Fabricated claim.",
        }
    )
    scored = ownerbar.score("readout", "RBRK", reply)
    assert scored["score"] == 0.0 and scored["passed"] is False
