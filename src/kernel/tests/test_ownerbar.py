"""The owner's bar: the restored rubrics carry the owner's weights, every check carries the
owner's words, and the grade is the weighted, gate-capped score. No network, no LLM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kernel import llm, modeleval, ownerbar
from kernel.store import KernelStore

# The facet weights the owner set in rubric comments on 2026-11-26 (commit 25015b767); the
# deep dive's are the split the owner approved on 2026-12-24 with the v4 brief.
OWNER_WEIGHTS = {
    "mbi_deep_dive.md": [0.20, 0.20, 0.20, 0.15, 0.15, 0.10],
    "pre_earnings_preview.md": [0.30, 0.25, 0.15, 0.20, 0.10],
    "post_earnings_readout.md": [0.30, 0.20, 0.10, 0.20, 0.20],
}
READOUT = [
    "operational_signal_vs_noise",
    "call_qa_and_say_do_interrogation",
    "price_implied_path_candor_and_imagination",
    "risk_buffers_and_competitive_reality",
    "thesis_verdict_and_mbi_voice",
]


def _reply(marks: list[float], gate: float = 1.0, **answers: bool) -> str:
    told = {c["id"]: answers.get(c["id"], True) for c in ownerbar.checks("readout", "RBRK")}
    scores = dict(zip(READOUT, marks, strict=True)) | {"grounding_and_attribution": gate}
    return "Here it is: " + json.dumps({"scores": scores, "checks": told, "rationale": "r"})


def test_rubrics_carry_the_owner_weights_and_the_grounding_gate() -> None:
    for name, weights in OWNER_WEIGHTS.items():
        text, threshold, got, caps = ownerbar.rubric(name)
        assert list(got.values()) == weights
        assert sum(got.values()) == pytest.approx(1.0)
        assert caps == {"grounding_and_attribution": 0.0}
        assert "Table B (table stakes" in text  # the shared definitions are included
        assert threshold == (0.90 if name == "mbi_deep_dive.md" else 0.80)


def test_every_check_holds_the_owner_words_and_every_purpose_resolves() -> None:
    bar = ownerbar.bar()
    for check in bar["checks"]:
        assert check["owner_said"] and check["said_on"].startswith("2026-")
        assert check["question"].endswith("?")
    for purpose, spec in bar["purposes"].items():
        assert spec["kind"] == modeleval.KINDS[purpose]
        assert (ownerbar.EVALS / "references" / spec["reference"]).read_text("utf-8")
        asked = ownerbar.prompt(purpose, "NU", "TASK", "BODY")
        assert "OWNER CHECKS" in asked and "Table B" in asked and "REFERENCE" in asked
    ids = [c["id"] for c in ownerbar.checks("research", "NU")]
    assert "nu_price_and_credit_stress" in ids
    assert "nu_price_and_credit_stress" not in [c["id"] for c in ownerbar.checks("readout", "NU")]
    assert "nu_price_and_credit_stress" not in [c["id"] for c in ownerbar.checks("research", "NOW")]


def test_the_deep_brief_checks_apply_to_research_only() -> None:
    added = {"how_it_makes_money_and_moat_test", "reading_behind_the_numbers_margin_bridge"}
    assert ownerbar.bar()["version"] == 3 and len(ownerbar.bar()["checks"]) == 12
    for ticker in ("NU", "VEEV"):
        assert added <= {c["id"] for c in ownerbar.checks("research", ticker)}
        for purpose in ("readout", "prebrief"):
            assert not added & {c["id"] for c in ownerbar.checks(purpose, ticker)}
    _, threshold, weights, _ = ownerbar.rubric("mbi_deep_dive.md")
    assert threshold == 0.90 and list(weights) == [
        "materiality_and_thesis_selection",
        "how_it_makes_money_and_moat_reality",
        "reading_behind_the_numbers_margin_bridge",
        "empirical_thesis_interrogation",
        "whats_in_the_price_candor_and_imagination",
        "portfolio_fit_and_independent_voice",
    ]


def test_the_judge_sees_the_whole_evidence_of_a_long_brief() -> None:
    assert ownerbar.TASK_CHARS == 80_000
    asked = ownerbar.prompt("research", "NU", "x" * 79_990 + "[f:9]" + "y" * 100, "BODY")
    assert "[f:9]" in asked and "y" * 100 not in asked


def test_the_three_lane_check_covers_research_and_readouts() -> None:
    name = "three_lane_epistemic_separation"
    for purpose, asked in (("research", True), ("readout", True), ("prebrief", False)):
        assert (name in {c["id"] for c in ownerbar.checks(purpose, "NU")}) is asked
    (check,) = [c for c in ownerbar.checks("readout", "NU") if c["id"] == name]
    assert check["said_on"] == "2026-12-25" and check["source"] in ownerbar.bar()["sources"]
    assert "delineating between historicals, company guidance/consensus" in check["owner_said"]
    missed = ownerbar.score("readout", "RBRK", _reply([1.0] * 5, **{name: False}))
    assert missed["missed_checks"] == [name]


def test_score_is_weighted_capped_by_the_gate_and_lists_missed_checks() -> None:
    tactical = ownerbar.score(
        "readout", "RBRK", _reply([0.5, 1.0, 0.5, 0.5, 0.5], driver_table=False)
    )
    assert tactical["score"] == pytest.approx(0.6)  # 0.15 + 0.20 + 0.05 + 0.10 + 0.10
    assert tactical["passed"] is False and tactical["missed_checks"] == ["driver_table"]
    strong = ownerbar.score("readout", "RBRK", _reply([1.0, 1.0, 0.5, 1.0, 1.0]))
    assert strong["score"] == pytest.approx(0.95) and strong["passed"] is True
    ungrounded = ownerbar.score("readout", "RBRK", _reply([1.0] * 5, gate=0.0))
    assert ungrounded["score"] == 0.0 and ungrounded["passed"] is False
    degraded = ownerbar.score("readout", "RBRK", '{"scores": {"operational_signal_vs_noise": 1}}')
    assert degraded["status"] == "judge_degraded" and degraded["passed"] is False
    malformed = ownerbar.score("readout", "RBRK", "{bad json}")
    assert malformed["status"] == "judge_degraded" and malformed["passed"] is False
    boundary = ownerbar.score("readout", "RBRK", _reply([1.0, 1.0, 0.0, 1.0, 0.5]))
    assert boundary["score"] == 0.8 and boundary["passed"] is True
    out_of_range = ownerbar.score("readout", "RBRK", _reply([1.0] * 5, gate=2.0))
    assert out_of_range["status"] == "judge_degraded" and out_of_range["passed"] is False
    bad_bool = _reply([1.0] * 5).replace(
        '"grounding_and_attribution": 1.0', '"grounding_and_attribution": true'
    )
    assert ownerbar.score("readout", "RBRK", bad_bool)["status"] == "judge_degraded"


def test_grade_reads_the_newest_artifact_and_stores_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "bar.db")
    try:
        empty = ownerbar.grade(store, "readout", "RBRK", lambda _p, m: llm.Completion("", m))
        assert empty["status"] == "no_artifact"
        issuer_id = store.ensure_issuer("RBRK")
        for period_end, body in (
            ("2026-10-31", "OLD BODY"),
            ("2026-10-31", "NEW BODY"),
            ("2026-07-31", "BACKFILLED OLDER QUARTER"),
        ):
            store.insert_one(
                "artifacts",
                {
                    "issuer_id": issuer_id,
                    "kind": modeleval.KINDS["readout"],
                    "period_end": period_end,
                    "body_md": body,
                    "citations_json": "[]",
                    "input_sha256": body,
                    "policy_version": "p",
                    "model": "m",
                    "prompt_version": "v",
                    "verification": "g",
                    "created_at": "2026-12-03T01:27:47+00:00",
                },
            )
        store.commit()

        def evidence(*_: object) -> tuple[str, str]:
            return "THE EVIDENCE", "2026-10-31"

        monkeypatch.setattr(modeleval, "case_prompt", evidence)
        seen: list[str] = []

        def judge(asked: str, model: str) -> llm.Completion:
            seen.append(asked)
            return llm.Completion(_reply([1.0, 1.0, 1.0, 1.0, 1.0]), model)

        out = ownerbar.grade(store, "readout", "RBRK", judge)
        assert out["status"] == "graded" and out["passed"] is True and out["score"] == 1.0
        assert out["judge_independence"] == "unknown_author" and out["author_known"] is False
        assert "RESPONSE:\nNEW BODY" in seen[0] and "THE EVIDENCE" in seen[0]
        assert "OLD BODY" not in seen[0]
        run = store.runs(ownerbar.JOB)[-1]
        assert json.loads(run["detail_json"])["rubric"] == "post_earnings_readout.md"
    finally:
        store.close()


def test_prompt_redacts_model_ids_in_reference_task_and_body() -> None:
    from kernel import judge

    asked = ownerbar.prompt(
        "readout",
        "RBRK",
        "Evidence written by gemini 4 neon and claude-opus-5-6.",
        "Written by: claude-sonnet-5-6\nBody mentions claude-fable-5-1 and Gemini 4 Neon.",
        extra_models=("claude-opus-5-6", "gemini-4-neon-high"),
    )
    for leaked in (
        "gemini-4-neon",
        "gemini 4 neon",
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-fable-5-1",
    ):
        assert leaked not in asked.lower()
    judge.assert_blind(asked, ("claude-opus-5-6", "gemini-4-neon-high"))
