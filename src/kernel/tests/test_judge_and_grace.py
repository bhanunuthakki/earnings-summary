"""The judge comes from another model family, a subscription limit is a pause and not a failure,
and the schedule registry names each job's runner. No network, no LLM, no key."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import __main__ as cli
from kernel import lens_cli, lenses, llm, modeleval, ownerbar, reader, reader_v4, style
from kernel.judge import STAND_IN, STAND_IN_JUDGE
from kernel.store import KernelStore

LIMIT = "You've hit your session limit · resets 4:20pm"
OPUS, SONNET = "claude-opus-5-6", "claude-sonnet-5-6"
PROMPT = "PRIVATE-PROMPT-TEXT"
KEYS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_API_KEY",
    "OPENAI_API_KEY",
)


@pytest.fixture(autouse=True)
def no_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The built-in order, whatever this machine's fleet policy says; and keys to leak."""
    monkeypatch.delenv("AGENT_INSTRUCTIONS_HOME", raising=False)
    for name in KEYS:
        monkeypatch.setenv(name, "ambient-must-not-leak")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.ensure_issuer("ACME")
    kernel.commit()
    yield kernel
    kernel.close()


def _cli(monkeypatch: pytest.MonkeyPatch, *answers: tuple[int, str, str]) -> list[dict[str, Any]]:
    """Each subprocess call returns the next (exit code, stdout, stderr)."""
    calls: list[dict[str, Any]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kwargs})
        code, out, err = answers[len(calls) - 1]
        return subprocess.CompletedProcess(argv, code, out, err)

    def which(name: str) -> str:
        return f"/bin/{name}"

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    return calls


def _said(text: str) -> tuple[int, str, str]:
    return 1, json.dumps({"is_error": True, "result": text}), ""


def _agy(response: str, status: str = "SUCCESS") -> tuple[int, str, str]:
    usage = {"input_tokens": 17400, "output_tokens": 19, "total_tokens": 17419}
    body = {"status": status, "response": response, "duration_seconds": 5.3, "usage": usage}
    return 0, json.dumps(body), ""


# --- the Claude plan -------------------------------------------------------------------------


def test_a_session_limit_is_a_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _cli(monkeypatch, _said(LIMIT))
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PROMPT)
    assert caught.value.reason == "quota" and len(calls) == 1


@pytest.mark.parametrize(
    "said",
    [
        "claude-opus-5-6 is not available on your plan",
        "Opus requires Pro or Max. Upgrade your plan to use it.",
        "Your account does not have access to claude-opus-5-6",
        # wordings from memory, not from a downgraded account: the second would read as "auth"
        "It may not exist or you may not have access to it. Run /model to pick another model.",
        "Claude Opus is not available with the Claude Pro plan. If you have updated your "
        "subscription plan recently, run /logout and /login for the plan to take effect.",
    ],
)
def test_a_plan_without_opus_falls_back_once_to_sonnet_on_the_subscription(
    monkeypatch: pytest.MonkeyPatch, store: KernelStore, said: str
) -> None:
    calls = _cli(monkeypatch, _said(said), (0, json.dumps({"result": "written"}), ""))
    done = llm.complete(PROMPT)
    assert (done.text, done.model, done.fallback_from) == ("written", SONNET, OPUS)
    assert done.transport == llm.TRANSPORT
    assert [c["argv"][c["argv"].index("--model") + 1] for c in calls] == [OPUS, SONNET]
    assert not any(set(KEYS) & set(c["env"]) for c in calls)
    llm.record(store, done, ticker="ACME", purpose="readout", prompt=PROMPT)
    detail = json.loads(store.runs("llm_call")[-1]["detail_json"])
    assert (detail["model"], detail["fallback_from"]) == (SONNET, OPUS)


@pytest.mark.parametrize(
    ("said", "reason"),
    [
        ("Invalid API key · Please run /login", "auth"),
        ("Your plan's usage limit is reached and the model is not available", "quota"),
        ("The file is not available. Make a plan first.", "exit_1"),
    ],
)
def test_other_failures_do_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, said: str, reason: str
) -> None:
    calls = _cli(monkeypatch, _said(said))
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PROMPT)
    assert caught.value.reason == reason and len(calls) == 1


def test_the_fallback_is_tried_once_and_its_limit_is_a_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = _said("not available on your plan")
    calls = _cli(monkeypatch, refused, refused)
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PROMPT)
    assert caught.value.reason == "model_unavailable" and len(calls) == 2
    assert (caught.value.model, caught.value.fallback_from) == (SONNET, OPUS)
    calls = _cli(monkeypatch, refused)
    with pytest.raises(llm.LLMError):
        llm.complete(PROMPT, model=SONNET)
    assert len(calls) == 1
    _cli(monkeypatch, refused, _said(LIMIT))
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PROMPT)
    assert caught.value.reason == "quota"


# --- Gemini through Antigravity --------------------------------------------------------------


def test_agy_gets_the_prompt_on_stdin_and_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _cli(monkeypatch, _agy("OK\n"))
    done = llm.agy_complete(PROMPT)
    assert (done.text, done.model, done.transport) == (
        "OK",
        "gemini-4-neon-high",
        "antigravity_cli",
    )
    assert (done.input_tokens, done.output_tokens, done.cost_usd) == (17400, 19, None)
    (call,) = calls
    argv = call["argv"]
    assert argv[:2] == ["/bin/agy", "-p"] and call["input"] == PROMPT
    assert not any(PROMPT in part for part in argv)
    assert argv[3:] == [
        "--model", "gemini-4-neon-high", "--output-format", "json",
        "--disable-slash-commands", "--no-server", "--sandbox", "--print-timeout", "1200s",
    ]  # fmt: skip
    assert not set(KEYS) & set(call["env"])


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((1, "", "Error: Please sign in to view available models."), "auth"),
        ((1, "", "Authentication required. Please visit the URL to log in:"), "auth"),
        ((1, '{"status": "ERROR", "error": "authentication failed or timed out"}', ""), "auth"),
        ((1, "", "You have exhausted your quota for this model"), "quota"),
        (_agy("Weekly limit reached", status="ERROR"), "quota"),
        ((1, "", "The input exceeds the context window limit"), "prompt_too_long"),
        ((3, "", "boom"), "exit_3"),
        ((0, "not json", ""), "bad_output"),
        (_agy(""), "bad_output"),
        (_agy("NO_PROMPT_RECEIVED"), "prompt_not_read"),  # a CLI that ignored stdin
    ],
)
def test_agy_failures_have_a_reason(
    monkeypatch: pytest.MonkeyPatch, answer: tuple[int, str, str], reason: str
) -> None:
    _cli(monkeypatch, answer)
    with pytest.raises(llm.LLMError) as caught:
        llm.agy_complete(PROMPT)
    assert (caught.value.reason, caught.value.transport) == (reason, llm.AGY_TRANSPORT)
    assert llm.deferrable(caught.value) is (reason in {"auth", "quota"})


def test_a_missing_agy_defers_but_a_missing_claude_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def which(_name: str) -> None:
        return None

    monkeypatch.setattr(llm.shutil, "which", which)
    for call, waits in ((llm.agy_complete, True), (llm.complete, False)):
        with pytest.raises(llm.LLMError) as caught:
            call(PROMPT)
        assert caught.value.reason == "no_cli" and llm.deferrable(caught.value) is waits


# --- who judges ------------------------------------------------------------------------------


def test_the_judge_is_the_first_family_that_wrote_none_of_it() -> None:
    assert modeleval.judge_model_for([OPUS]) == ("gemini-4-neon-high", "gemini", "cross_family")
    assert modeleval.judge_model_for(["gemini-4-neon"]) == (OPUS, "claude", "cross_family")
    both = modeleval.judge_model_for([OPUS, "gemini-4-neon"])
    assert both == (OPUS, "claude", "same_family_no_third_backend")  # the incumbent's family


def test_a_pinned_judge_stands_and_its_family_is_checked() -> None:
    same = modeleval.judge_model_for([OPUS], pinned=SONNET)
    assert same == (SONNET, "claude", "same_family_pinned")
    assert modeleval.judge_model_for([OPUS], pinned="gemini-4-neon").model == llm.AGY_MODEL


def test_the_policy_file_orders_and_disables_families(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "config"
    home.mkdir()
    path = home / "llm_routing_policy.json"

    def judge(policy: object, *contestants: str) -> modeleval.Judge:
        path.write_text(json.dumps(policy), encoding="utf-8")
        return modeleval.judge_model_for(contestants, policy_path=path)

    fleet = {"preferred_provider_order": ["gemini", "claude"], "disabled_backends": ["codex"]}
    assert judge(fleet, OPUS).family == "gemini"
    assert judge({"preferred_provider_order": ["claude", "gemini"]}, "gpt-6").family == "claude"
    alone = judge(fleet | {"disabled_backends": ["codex", "gemini"]}, OPUS)
    assert (alone.family, alone.independence) == ("claude", modeleval.NO_THIRD)
    # an enabled Codex is no judge: the kernel has no way to call it
    assert judge(fleet | {"disabled_backends": []}, OPUS, "gemini-4-neon").independence == (
        modeleval.NO_THIRD
    )
    judge(fleet | {"disabled_backends": ["gemini"]}, OPUS)
    monkeypatch.setenv("AGENT_INSTRUCTIONS_HOME", str(tmp_path))
    assert modeleval.judge_model_for([OPUS]).family == "claude"
    path.write_text("not json", encoding="utf-8")
    assert modeleval.judge_model_for([OPUS]).family == "gemini"


# --- a pause is queued -----------------------------------------------------------------------


def _artifact(store: KernelStore, model: str | None) -> None:
    store.insert_one(
        "artifacts",
        {
            "issuer_id": store.issuer_id("ACME"),
            "kind": modeleval.KINDS["readout"],
            "period_end": "2026-09-30",
            "body_md": "BODY",
            "citations_json": "[]",
            "input_sha256": str(model),
            "policy_version": "p",
            "model": model,
            "prompt_version": "v",
            "verification": "g",
            "created_at": "2026-12-03T01:27:47+00:00",
        },
    )
    store.commit()


def _cases(*purposes: str) -> list[dict[str, Any]]:
    return [
        {"id": f"{p}:ACME", "purpose": p, "ticker": "ACME", "period_end": "2026-09-30",
         "require_case": False, "prompt": "case", "prompt_sha256": p}
        for p in purposes
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("writer", "judge"),
    [
        (OPUS, llm.AGY_MODEL),
        ("gemini-4-neon", OPUS),
        ("purpose:post_earnings_readout", llm.AGY_MODEL),  # as the loop stores it
        (None, llm.AGY_MODEL),
    ],
)
def test_a_grade_goes_to_another_family_than_the_writers(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, writer: str | None, judge: str
) -> None:
    def evidence(*_: object) -> None:
        return None

    monkeypatch.setattr(modeleval, "case_prompt", evidence)
    _artifact(store, writer)
    asked: list[str] = []

    def answer(_prompt: str, model: str) -> llm.Completion:
        asked.append(model)
        return llm.Completion("{}", model)

    out = ownerbar.grade(store, "readout", "ACME", answer)
    assert asked == [judge] and out["judge"] == judge
    assert out["judge_independence"] == modeleval.CROSS


@pytest.mark.parametrize(
    ("writer", "stand_in"),
    [
        (OPUS, STAND_IN_JUDGE),
        ("purpose:post_earnings_readout", STAND_IN_JUDGE),
        (STAND_IN_JUDGE, OPUS),  # never the model that wrote it
    ],
)
def test_a_claude_report_gets_a_labelled_grade_while_gemini_cannot_answer(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, writer: str, stand_in: str
) -> None:
    def evidence(*_: object) -> None:
        return None

    monkeypatch.setattr(modeleval, "case_prompt", evidence)
    _artifact(store, writer)

    def answer(_prompt: str, model: str) -> llm.Completion:
        if llm.is_gemini(model):
            raise llm.LLMError("auth", model=model, transport=llm.AGY_TRANSPORT)
        return llm.Completion("{}", model)

    out = ownerbar.grade(store, "readout", "ACME", answer)
    assert (out["judge"], out["judge_independence"]) == (stand_in, STAND_IN)
    assert out["independent_grade"] == {
        "status": "queued", "judge": llm.AGY_MODEL, "reason": "auth",
    }  # fmt: skip
    queued, graded = store.runs(ownerbar.JOB)
    assert (queued["status"], queued["reason_code"]) == ("queued", "auth")
    assert json.loads(graded["detail_json"]) == out


@pytest.mark.parametrize(
    ("writer", "pinned", "reason", "raises"),
    [
        ("gemini-4-neon", None, "quota", False),  # Claude is the independent judge: it waits
        (OPUS, "gemini-4-neon", "auth", False),  # a judge the owner named is not replaced
        (OPUS, None, "bad_output", True),  # a broken answer is a failure, not a pause
    ],
)
def test_no_stand_in_for_a_named_judge_a_claude_judge_or_a_failure(
    store: KernelStore,
    monkeypatch: pytest.MonkeyPatch,
    writer: str,
    pinned: str | None,
    reason: str,
    raises: bool,
) -> None:
    def evidence(*_: object) -> None:
        return None

    monkeypatch.setattr(modeleval, "case_prompt", evidence)
    _artifact(store, writer)
    asked: list[str] = []

    def answer(_prompt: str, model: str) -> llm.Completion:
        asked.append(model)
        transport = llm.AGY_TRANSPORT if llm.is_gemini(model) else llm.TRANSPORT
        raise llm.LLMError(reason, model=model, transport=transport)

    if raises:
        with pytest.raises(llm.LLMError):
            ownerbar.grade(store, "readout", "ACME", answer, pinned=pinned)
    else:
        out = ownerbar.grade(store, "readout", "ACME", answer, pinned=pinned)
        assert out["status"] == "queued" and "independent_grade" not in out
    assert len(asked) == 1


def test_a_comparison_stops_at_the_limit_and_queues_what_is_left(store: KernelStore) -> None:
    asked: list[str] = []

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        asked.append(model)
        raise llm.LLMError("quota", model=model)

    cases = _cases("bear_case", "exec_pay")
    out = modeleval.run(store, cases, candidate="gemini-4-neon-high", complete=complete)
    assert asked == [llm.MODEL]  # the second purpose would meet the same limit
    assert [(o["status"], o["purpose"], o["next"]) for o in out] == [
        ("queued", "bear_case", "queued_for_next_pass"),
        ("queued", "exec_pay", "queued_for_next_pass"),
    ]
    rows = store.runs(modeleval.JOB)
    assert [(r["status"], r["reason_code"]) for r in rows] == [("queued", "quota")] * 2
    assert modeleval.status(store) == []  # a pause is no verdict


def test_a_comparison_says_when_its_judge_is_not_independent(store: KernelStore) -> None:
    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        text = '{"winner": "tie"}' if "<response_a>" in prompt else "The pay rewards the thesis."
        return llm.Completion(text, model)

    modeleval.run(store, _cases("exec_pay"), candidate="gemini-4-neon-high", complete=complete)
    detail = json.loads(store.runs(modeleval.JOB)[-1]["detail_json"])
    assert (detail["judge"], detail["judge_family"]) == (OPUS, "claude")
    assert detail["judge_independence"] == "same_family_no_third_backend"


def test_a_fallback_draft_is_not_scored_as_the_model_asked_for(store: KernelStore) -> None:
    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        return llm.Completion("The pay rewards the thesis.", SONNET, fallback_from=model)

    out = modeleval.write(store, _cases("exec_pay")[0], OPUS, complete)
    assert out.error == "model_unavailable" and out.body == ""


def _sonnet_judges(prompt: str, model: str, ticker: str) -> llm.Completion:
    """The plan does not include the judge asked for."""
    if "<response_a>" in prompt:
        return llm.Completion('{"winner": "tie"}', SONNET, fallback_from=model)
    return llm.Completion("The pay rewards the thesis.", model)


def test_a_comparison_names_the_judge_that_answered(store: KernelStore) -> None:
    modeleval.run(
        store,
        _cases("exec_pay"),
        candidate="gemini-4-neon-high",
        incumbent="claude-haiku-4-5",
        complete=_sonnet_judges,
    )
    detail = json.loads(store.runs(modeleval.JOB)[-1]["detail_json"])
    assert (detail["judge"], detail["judge_fallback_from"]) == (SONNET, OPUS)
    assert (detail["judge_family"], detail["judged"], detail["judge_errors"]) == ("claude", 1, 0)


def test_a_verdict_has_one_judge(store: KernelStore) -> None:
    judged: list[str] = []

    def complete(prompt: str, model: str, ticker: str) -> llm.Completion:
        if "<response_a>" in prompt and not judged:
            judged.append(model)
            return llm.Completion('{"winner": "tie"}', model)
        return _sonnet_judges(prompt, model, ticker)

    modeleval.run(store, _cases("exec_pay"), candidate="gemini-4-neon-high", complete=complete)
    detail = json.loads(store.runs(modeleval.JOB)[-1]["detail_json"])
    assert (detail["judge"], detail["judged"], detail["judge_errors"]) == (OPUS, 0, 1)
    assert "judge_fallback_from" not in detail


def test_a_grade_names_the_judge_that_answered(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def evidence(*_: object) -> None:
        return None

    def answer(_prompt: str, model: str) -> llm.Completion:
        return llm.Completion("{}", SONNET, fallback_from=model)

    monkeypatch.setattr(modeleval, "case_prompt", evidence)
    _artifact(store, "gemini-4-neon")
    ownerbar.grade(store, "readout", "ACME", answer)
    detail = json.loads(store.runs(ownerbar.JOB)[-1]["detail_json"])
    assert (detail["judge"], detail["judge_fallback_from"]) == (SONNET, OPUS)
    assert detail["judge_independence"] == modeleval.CROSS


def _attack(store: KernelStore) -> None:
    found = lenses.items(
        "## style_drift: Momentum beyond the sleeve\nSeverity: med\nAttack: The book leans on "
        "momentum.\nQuestion: Is that intended?\nProposed change: Cap the momentum sleeve.\n"
    )
    lenses.record_items(store, None, found, None, "2026-11", {"style_drift": {"style": {"x": 1}}})
    store.commit()


@pytest.mark.parametrize(
    ("pinned", "judge", "fell_back"),
    [
        ([], [llm.AGY_MODEL, "gemini", modeleval.CROSS], None),
        (["--judge", OPUS], [OPUS, "claude", modeleval.PINNED_SAME], None),
        (["--judge", OPUS], [SONNET, "claude", modeleval.PINNED_SAME], OPUS),
    ],
)
def test_a_style_grade_records_its_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pinned: list[str],
    judge: list[str],
    fell_back: str | None,
) -> None:
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    marks = ("source_fidelity", "reasoning_quality", "countercase", "calibration")

    def answered(prompt: str, *, model: str) -> llm.Completion:
        text = json.dumps({"scores": dict.fromkeys(marks, 1.0)})
        return llm.Completion(text, SONNET if fell_back else model, fallback_from=fell_back)

    def open_window(_args: argparse.Namespace) -> bool:
        return False

    monkeypatch.setattr(llm, "complete", answered)
    monkeypatch.setattr(llm, "agy_complete", answered)
    monkeypatch.setattr(lens_cli, "_blocked", open_window)
    command = ["eval", "style", "--db", str(db), "--grade", *pinned]
    assert cli.main(command) == 0  # no attack on file: nothing is judged and nothing is written
    assert "judge" not in json.loads(capsys.readouterr().out)["grade"]
    kernel = KernelStore.open(db)
    assert kernel.runs("style_drift_grade") == []
    _attack(kernel)
    kernel.close()
    assert cli.main(command) == 0
    said = json.loads(capsys.readouterr().out)["grade"]
    kernel = KernelStore.open(db)
    (row,) = kernel.runs("style_drift_grade")
    kernel.close()
    assert row["status"] == "graded" and json.loads(row["detail_json"]) == said
    assert [said[k] for k in ("judge", "judge_family", "judge_independence")] == judge
    assert said["score"] == 1.0 and said.get("judge_fallback_from") == fell_back


def test_a_style_grade_keeps_its_meta_in_the_run_it_writes(store: KernelStore) -> None:
    about: dict[str, Any] = {"judge": OPUS, "status": "not a grade"}

    def judge(_prompt: str) -> str:
        about["judge"] = SONNET  # who answered is known only now
        return "no scores"

    assert "judge" not in style.grade(store, judge, meta=about)  # no attack on file
    assert store.runs("style_drift_grade") == []
    _attack(store)
    got = style.grade(store, judge, meta=about)
    (row,) = store.runs("style_drift_grade")
    assert json.loads(row["detail_json"]) == got and got["judge"] == SONNET
    assert row["status"] == got["status"] == "judge_degraded"
    assert "judge" not in style.grade(store, judge)


@pytest.mark.parametrize(("reason", "code"), [("quota", "quota"), ("auth", "auth")])
def test_a_paused_eval_exits_0_and_trust_shows_it_quietly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    code: str,
) -> None:
    db = tmp_path / "k.db"
    kernel = KernelStore.create(db)
    kernel.ensure_issuer("ACME")
    _artifact(kernel, OPUS)
    _attack(kernel)
    before = reader_v4.issues(kernel, tmp_path, {})
    kernel.close()

    def paused(prompt: str, *, model: str) -> llm.Completion:
        raise llm.LLMError(reason, model=model, transport=llm.AGY_TRANSPORT)

    def evidence(*_: object) -> None:
        return None

    def open_window(_args: argparse.Namespace) -> bool:
        return False

    def limited(prompt: str, *, model: str) -> llm.Completion:
        raise llm.LLMError("quota", model=model)  # the stand-in judge cannot answer either

    monkeypatch.setattr(llm, "agy_complete", paused)
    monkeypatch.setattr(llm, "complete", limited)
    monkeypatch.setattr(modeleval, "case_prompt", evidence)
    monkeypatch.setattr(lens_cli, "_blocked", open_window)
    grade = ["eval", "grade", "--db", str(db), "--ticker", "acme", "--purpose", "readout"]
    assert cli.main(grade) == 0
    assert json.loads(capsys.readouterr().out)["next"] == "queued_for_next_pass"
    assert cli.main(["eval", "style", "--db", str(db), "--grade"]) == 0
    assert json.loads(capsys.readouterr().out)["grade"]["status"] == "queued"

    kernel = KernelStore.open(db)
    try:
        for job in (ownerbar.JOB, "style_drift_grade"):
            assert [(r["status"], r["reason_code"]) for r in kernel.runs(job)] == [("queued", code)]
        assert reader_v4.issues(kernel, tmp_path, {}) == before
        page = reader.trust_page(kernel, tmp_path)
    finally:
        kernel.close()
    log = page.split("<h2>Recent Step", 1)[1]
    rows = dict(re.findall(r"<td class='name'>([^<]+)</td><td>(.*?)</td>", log))
    shown = "Queued (quota)" if reason == "quota" else "Queued (Antigravity unavailable)"
    assert rows["Report grade"] == rows["Style review grade"] == shown
    # the call itself: quiet at a limit, a warning when the owner has to sign in
    calls = re.findall(r"<td class='name'>AI call</td><td>(.*?)</td>", log)
    assert any("k-pill-warn" in shown for shown in calls) is (reason == "auth")


def test_an_eval_that_fails_for_another_cause_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "k.db"
    kernel = KernelStore.create(db)
    _attack(kernel)
    kernel.close()

    def broken(prompt: str, *, model: str) -> llm.Completion:
        raise llm.LLMError("timeout", model=model, transport=llm.AGY_TRANSPORT)

    def open_window(_args: argparse.Namespace) -> bool:
        return False

    monkeypatch.setattr(llm, "agy_complete", broken)
    monkeypatch.setattr(lens_cli, "_blocked", open_window)
    assert cli.main(["eval", "style", "--db", str(db), "--grade"]) == 1
    assert "timeout" in capsys.readouterr().err


def test_a_gemini_candidate_is_metered_only_with_a_spend_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db, folder = tmp_path / "k.db", tmp_path / "cases"
    folder.mkdir()
    kernel = KernelStore.create(db)
    kernel.ensure_issuer("ACME")
    kernel.commit()
    kernel.close()
    (folder / "c.json").write_text(json.dumps(_cases("exec_pay")[0]), encoding="utf-8")
    used: list[str] = []

    def answered(transport: str) -> Any:
        def call(prompt: str, *, model: str, **_: Any) -> llm.Completion:
            used.append(transport)
            text = '{"winner": "tie"}' if "<response_a>" in prompt else "The pay is fair."
            return llm.Completion(text, model, transport=transport)

        return call

    def open_window(_args: argparse.Namespace) -> bool:
        return False

    monkeypatch.setattr(llm, "complete", answered("claude"))
    monkeypatch.setattr(llm, "agy_complete", answered("agy"))
    monkeypatch.setattr(llm, "gemini", answered("metered"))
    monkeypatch.setattr(lens_cli, "_blocked", open_window)
    run = ["eval", "run", "--db", str(db), "--cases", str(folder), "--candidate", "gemini-4-neon"]
    assert cli.main(run) == 0
    assert set(used) == {"claude", "agy"}
    used.clear()
    assert cli.main([*run, "--spend-cap", "5"]) == 0
    assert set(used) == {"claude", "metered"}
    capsys.readouterr()


def test_one_metered_429_is_one_candidate_error_and_the_run_goes_on(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Reply:
        def __init__(self, status: int) -> None:
            self.status_code = status

        def json(self) -> object:
            return {"candidates": [{"content": {"parts": [{"text": "The pay is fair."}]}}]}

    statuses, metered = [429, 200, 200], llm.gemini

    def gemini(prompt: str, *, model: str, key: str) -> llm.Completion:
        def post(_url: str, **_: Any) -> Reply:
            return Reply(statuses.pop(0))

        return metered(prompt, model=model, key=key, post=post)

    def claude(prompt: str, *, model: str) -> llm.Completion:
        text = '{"winner": "tie"}' if "<response_a>" in prompt else "The pay is fair."
        return llm.Completion(text, model)

    monkeypatch.setattr(llm, "gemini", gemini)
    monkeypatch.setattr(llm, "complete", claude)
    out = modeleval.run(
        store,
        _cases("bear_case", "bear_case", "exec_pay"),
        candidate="gemini-4-neon",
        complete=lens_cli.recorded(store, "model_eval", spend_cap_usd=25.0),
    )
    assert statuses == [] and [o["purpose"] for o in out] == ["bear_case", "exec_pay"]
    rows = store.runs(modeleval.JOB)
    assert [r["status"] for r in rows] == ["ok", "ok"]
    tallies = [json.loads(r["detail_json"]) for r in rows]
    assert [(t["candidate_errors"], t["judged"]) for t in tallies] == [(1, 1), (0, 1)]
    # the call itself is a failed one, and never the subscription's limit
    assert [r["reason_code"] for r in store.runs("llm_call") if r["reason_code"]] == ["http_429"]
    log = reader.trust_page(store, tmp_path).split("<h2>Recent Step", 1)[1].split("</table>", 1)[0]
    assert "No answer" in log and "Queued (quota)" not in log


@pytest.mark.parametrize("transport", [llm.GEMINI_TRANSPORT, llm.API_KEY_TRANSPORT])
def test_a_metered_call_never_pauses_an_eval(transport: str) -> None:
    for reason in ("quota", "quota_no_api_key", "auth", "no_cli", "http_429"):
        assert not llm.deferrable(llm.LLMError(reason, transport=transport))


# --- the schedule registry -------------------------------------------------------------------


SCHEDULE = reader_v4.REGISTRY.parent


def _registry(part: str = "tasks") -> dict[str, Any]:
    loaded = json.loads(reader_v4.REGISTRY.read_text(encoding="utf-8"))
    return cast(dict[str, Any], loaded[part])


def _parsed(monkeypatch: pytest.MonkeyPatch, command: str) -> dict[str, Any]:
    """The arguments the real CLI reads from ``command``. Nothing runs."""

    class ParsedError(Exception):
        pass

    parse = argparse.ArgumentParser.parse_args

    def stop(parser: argparse.ArgumentParser, argv: list[str]) -> None:
        raise ParsedError(vars(parse(parser, argv)))

    with monkeypatch.context() as patch:
        patch.setattr(argparse.ArgumentParser, "parse_args", stop)
        with pytest.raises(ParsedError) as read:  # a usage error is a SystemExit and fails here
            cli.main(shlex.split(command))
    return cast(dict[str, Any], read.value.args[0])


def test_each_portable_command_asks_for_what_its_windows_wrapper_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given = {"db": "/k/counterread.db", "root": "/k/holdings", "backups": "/k/backups/daily"}
    given |= {"scratch": "/k/drill-scratch", "cases": "/k/eval_cases", "month": "2026-12"}
    given |= {"clone": "/clone", "sec_contact": "a@example.com"}
    assert set(given) == set(_registry("placeholders"))
    batch = {k.upper(): v for k, v in given.items()} | {"KHOME": "/k", "CANDIDATE": "gemini-4-neon"}
    for name, spec in _registry().items():
        wrapper = (SCHEDULE / f"run_{name.replace('counterread', 'kernel')}.bat").read_text("utf-8")
        ran = re.findall(r'^"%PY%" -m kernel (.+?) >> ', wrapper, re.M)
        steps = spec["entrypoint"].split("; ")
        assert len(steps) == len(ran), name
        for step, line in zip(steps, ran, strict=True):
            assert step.startswith("python -m kernel ")
            ours = _parsed(monkeypatch, step.removeprefix("python -m kernel ").format(**given))
            filled = re.sub(r"%(\w+)%", lambda m: batch[m[1]], line).replace("\\", "/")
            windows = _parsed(monkeypatch, filled)
            if "eval run" in step:  # the wrapper pays for the candidate, the subscription does not
                assert (ours.pop("spend_cap"), windows.pop("spend_cap")) == (None, 25.0)
            assert ours == windows, (name, step)
    assert 'set "CANDIDATE=gemini-4-neon"' in (SCHEDULE / "run_kernel_eval.bat").read_text("utf-8")


def test_the_registry_names_the_environment_the_wrappers_set() -> None:
    wrappers = "".join(p.read_text("utf-8") for p in SCHEDULE.glob("*.bat"))
    for name, value in _registry("environment").items():
        assert f'set "{name}=' in wrappers
        assert set(re.findall(r"\{(\w+)\}", value)) <= set(_registry("placeholders"))


def test_each_registered_task_names_its_runner_and_schedule() -> None:
    for name, spec in _registry().items():
        assert spec["runner"] in reader_v4.RUNNERS
        assert ("sidecar_id" in spec) is (spec["runner"] == "antigravity_automation")
        zone, *fields = spec["cron"].split()
        assert zone == "CRON_TZ=America/Los_Angeles" and len(fields) == 5
        hour, minute, _ = map(int, spec["start_time"].split(":"))
        assert (int(fields[0]), int(fields[1].partition("-")[0])) == (minute, hour), name
    assert _registry()["counterread_eval"]["sidecar_id"] == "counterread-monthly-eval"


def test_trust_names_the_runner_of_each_automation(store: KernelStore, tmp_path: Path) -> None:
    page = reader.trust_page(store, tmp_path)
    part = page.split("<h2>Scheduled Automations", 1)[1].split("<h2>", 1)[0]
    for name, spec in _registry().items():
        row = part.split(f"<tr data-panel='panel-{name}'>", 1)[1].split("</tr>", 1)[0]
        assert reader_v4.RUNNERS[spec["runner"]] in row
        panel = part.split(f"<template id='panel-{name}'", 1)[1].split("</template>", 1)[0]
        assert spec["cron"] in panel and spec["entrypoint"] in panel
