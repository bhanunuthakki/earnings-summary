"""``kernel.judge``: shared blind-judge harness, blinding, JSON parsing, score validation, and
``run_blind_judge`` retry/fail-fast/queue behavior."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from kernel import judge, llm
from kernel.store import KernelStore

WON = {"winner": "A"}


@pytest.mark.parametrize(
    ("reply", "want"),
    [
        ('{"winner": "A"}', WON),
        ('My verdict:\n{"winner": "A"}\nDone.', WON),
        ('```json\n{"winner": "A"}\n```', WON),
        ('```json\n{"winner": "A"}\n```\nNote: {not json}', WON),
        ('```json {"winner": "A"}```', WON),
        ('```\n{"winner": "A"}', WON),  # a fence that never closes
        ('{"winner": "A"}\n{"winner": "B"}', None),  # two answers are none
        ("{bad json}", None),
        ('{"winner": "A"', None),
        ('["A"]', None),
        ("} {", None),
        ("```", None),
        ("", None),
    ],
)
def test_parse_json_reads_the_one_object_in_a_reply(
    reply: str, want: dict[str, str] | None
) -> None:
    assert judge.parse_json(reply) == want


def test_model_identity_blinding_and_no_stand_in() -> None:
    assert not hasattr(judge, "STAND_IN_JUDGE")
    assert not hasattr(judge, "stand_in")
    assert judge.JUDGES["claude"] == llm.FALLBACK_MODEL
    assert judge.canonical_id("anthropic/claude-opus-5-6-20260101[1m]") == "claude-opus-5-6"
    assert judge.full_model_id("claude-opus-5-6")
    assert judge.full_model_id("gemini-4-neon-high")
    assert not judge.full_model_id("opus")
    assert "gemini 4 neon" in judge.model_markers("gemini-4-neon-high")
    assert "opus 5.6" in judge.model_markers("claude-opus-5-6")

    dirty = (
        "Written by: claude-opus-5-6\nSummary from Gemini 4 Neon, claude-fable-5-1, and Opus 5.6."
    )
    cleaned = judge.strip_models(dirty, ("gemini-4-neon-high", "claude-opus-5-6"))
    assert "written by" not in cleaned.lower()
    assert "gemini 4 neon" not in cleaned.lower()
    assert "fable" not in cleaned.lower()
    assert "opus 5.6" not in cleaned.lower()
    judge.assert_blind(cleaned, ("gemini-4-neon-high", "claude-opus-5-6"))
    with pytest.raises(judge.BlindnessError):
        judge.assert_blind("Drafted with Gemini 4 Neon.", ("gemini-4-neon-high",))


def test_validate_scores_enforces_half_points() -> None:
    ok, faults = judge.validate_scores({"a": 4.5, "b": 4}, ("a", "b"))
    assert ok == {"a": 4.5, "b": 4.0} and faults == []
    bad, bad_faults = judge.validate_scores({"a": 3.99, "b": 4.0}, ("a", "b"))
    assert bad == {} and any("0.5 increments" in f for f in bad_faults)


def test_run_blind_judge_fail_fast_completion_and_deferrable_queue(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "j.db")
    try:

        def boom(_prompt: str) -> str:
            raise AssertionError("must not call LLM")

        def ok_parse(reply: str) -> tuple[dict[str, Any], list[str]]:
            return ({"ok": True}, []) if reply == "OK" else ({}, ["bad reply"])

        # 1. Fail-fast on Tier-1 blocks
        blocked = judge.run_blind_judge(
            packet_text="clean packet",
            packet_limit=1000,
            models=("gemini-4-neon-high",),
            prompt_text="prompt",
            ask=boom,
            parse_reply=ok_parse,
            retry_prompt=lambda p, _r, _f: p,
            tier1_blocks=["block C1"],
        )
        assert not blocked.ok and blocked.hold_reason is not None
        assert blocked.hold_reason[0] == "tier1_blocked"

        # 2. Blindness failure holds without calling LLM
        leaked = judge.run_blind_judge(
            packet_text="mentions gemini 4 neon",
            packet_limit=1000,
            models=("gemini-4-neon-high",),
            prompt_text="prompt",
            ask=boom,
            parse_reply=ok_parse,
            retry_prompt=lambda p, _r, _f: p,
        )
        assert not leaked.ok and leaked.hold_reason is not None
        assert leaked.hold_reason[0] == "packet_not_blind"

        # 3. Completion preserves answered_model & fallback_from
        done = judge.run_blind_judge(
            packet_text="clean packet",
            packet_limit=1000,
            models=("claude-opus-5-6",),
            prompt_text="prompt",
            ask=lambda _p: llm.Completion(
                "OK", "claude-sonnet-5-6", fallback_from="claude-opus-5-6"
            ),
            parse_reply=ok_parse,
            retry_prompt=lambda p, _r, _f: p,
        )
        assert done.ok and done.answered_model == "claude-sonnet-5-6"
        assert done.fallback_from == "claude-opus-5-6"

        # 4. Deferrable LLMError queues cleanly via judge.queue()
        def paused(_p: str) -> str:
            raise llm.LLMError("quota", model="gemini-4-neon-high", transport=llm.AGY_TRANSPORT)

        queued = judge.run_blind_judge(
            packet_text="clean packet",
            packet_limit=1000,
            models=("gemini-4-neon-high",),
            prompt_text="prompt",
            ask=paused,
            parse_reply=ok_parse,
            retry_prompt=lambda p, _r, _f: p,
            store=store,
            job="test_eval",
            queue_detail={"verdict": "hold"},
        )
        assert queued.queued is not None and queued.queued["status"] == judge.QUEUED
        assert len(store.runs("test_eval")) == 1
    finally:
        store.close()
