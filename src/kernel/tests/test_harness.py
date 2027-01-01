"""``kernel.harness``: what may leave the owner's machines, the log of routes, and the re-test."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import (
    ask,
    call_kpis,
    cohesion,
    dcf_assume,
    dcf_judge,
    harness,
    judge,
    lens_cli,
    llm,
    modeleval,
    ownerbar,
    prebrief,
    research,
)  # fmt: skip
from kernel.__main__ import main as kernel_main
from kernel.store import KernelStore


class _FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        return self._payload


def _store(tmp_path: Path) -> KernelStore:
    store = KernelStore.create(tmp_path / "harness.db")
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    return store


def _said(text: str, model: str = "ollama:qwen3.8:27b") -> llm.Completion:
    return llm.Completion(text, model, transport=llm.OLLAMA_TRANSPORT, elapsed_ms=5, cost_usd=0.0)


def test_ollama_complete_parses_chat_and_strips_think() -> None:
    seen: dict[str, Any] = {}

    def fake_post(url: str, *, json: dict[str, Any], timeout: int, **_: Any) -> _FakeResponse:
        seen.update(url=url, body=json, timeout=timeout)
        return _FakeResponse(
            200,
            {
                "message": {
                    "role": "assistant",
                    "content": "<think>internal</think>\nRevenue was $1,250M [f:1].",
                },
                "prompt_eval_count": 120,
                "eval_count": 18,
            },
        )

    done = llm.ollama_complete(
        "Summarize Q3 revenue",
        model="ollama:qwen3:8b",
        base_url="http://127.0.0.1:11434",
        post=fake_post,
    )
    assert done.text == "Revenue was $1,250M [f:1]."
    assert done.model == "ollama:qwen3:8b"
    assert done.transport == llm.OLLAMA_TRANSPORT
    assert done.cost_usd == 0.0
    assert (done.input_tokens, done.output_tokens) == (120, 18)
    assert seen["url"] == "http://127.0.0.1:11434/api/chat"
    assert seen["body"]["model"] == "qwen3:8b"
    assert seen["body"]["stream"] is False


def test_modeleval_and_lens_cli_support_ollama_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert modeleval.family("ollama:qwen3:8b") == "qwen"
    assert modeleval.family("ollama:qwen3.8:27b") == "qwen"
    assert modeleval.family("ollama:llama3.3:70b") == "llama"
    assert modeleval.family("ollama:gemma4:27b") == "gemma"
    assert modeleval.family("ollama:deepseek-r1:32b") == "deepseek"
    chosen = modeleval.judge_model_for([llm.MODEL, "ollama:qwen3.8:27b"])
    assert chosen.family != modeleval.family(llm.MODEL)
    assert chosen.family != "qwen"
    assert chosen.independence == modeleval.CROSS

    # Local model identifiers across families must be caught and redacted by the blind-judge helper.
    assert judge.full_model_id("ollama:qwen3.8:27b")
    with pytest.raises(judge.BlindnessError):
        judge.assert_blind("Drafted with ollama:qwen3.8:27b.", ("ollama:qwen3.8:27b",))
    with pytest.raises(judge.BlindnessError):
        judge.assert_blind("Drafted with llama3.3:70b.", ("ollama:llama3.3:70b",))
    cleaned = judge.strip_models("Written by: ollama:qwen3.8:27b\nText.", ("ollama:qwen3.8:27b",))
    judge.assert_blind(cleaned, ("ollama:qwen3.8:27b",))

    store = _store(tmp_path)
    try:

        def fake_ollama(prompt: str, **kw: Any) -> llm.Completion:
            assert prompt == "hello"
            return llm.Completion(
                "local reply",
                model=str(kw.get("model", "ollama:qwen3.8:27b")),
                transport=llm.OLLAMA_TRANSPORT,
                elapsed_ms=5,
                cost_usd=0.0,
            )

        monkeypatch.setattr(llm, "ollama_complete", fake_ollama)
        done = lens_cli.recorded(store, "model_eval")("hello", "ollama:qwen3.8:27b", "ACME")
        assert done.text == "local reply"
        assert done.transport == llm.OLLAMA_TRANSPORT
    finally:
        store.close()


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("http://127.0.0.1:11434", True), ("http://localhost:11434", True),
        ("http://100.101.102.103:11434", True),  # Tailscale's own range
        ("http://192.168.1.50:11434", False), ("http://100.200.1.1:11434", False),
        ("http://mac.example.com:11434", False), ("ftp://127.0.0.1", False),
    ],
)  # fmt: skip
def test_the_local_model_is_reached_on_the_owners_own_network_only(url: str, allowed: bool) -> None:
    sent: list[str] = []

    def post(at: str, **_: Any) -> _FakeResponse:
        sent.append(at)
        return _FakeResponse(200, {"message": {"content": "ok"}})

    if allowed:
        assert llm.ollama_complete("p", base_url=url, post=post).text == "ok"
        return
    with pytest.raises(llm.LLMError, match="not_own_network"):
        llm.ollama_complete("p", base_url=url, post=post)
    assert not sent


def test_a_prompt_that_may_not_fit_and_a_cut_answer_are_refused() -> None:
    def cut(*_: Any, **__: Any) -> _FakeResponse:
        return _FakeResponse(200, {"message": {"content": "[1"}, "done_reason": "length"})

    def down(*_: Any, **__: Any) -> _FakeResponse:
        raise requests.ConnectionError("refused")

    def absent(*_: Any, **__: Any) -> _FakeResponse:
        return _FakeResponse(404, {})

    tried: tuple[tuple[str, Any, str], ...] = (
        ("x" * 90_000, cut, "prompt_too_long"),
        ("p", cut, "answer_cut_off"),
        ("p", down, "ollama_unreachable"),
        ("p", absent, "model_not_found"),
    )
    for prompt, post, reason in tried:
        with pytest.raises(llm.LLMError, match=reason):
            llm.ollama_complete(prompt, post=post)


def _answers(text: str, model: str = "ollama:qwen3.8:27b") -> Any:
    def answer(*_: Any, **__: Any) -> llm.Completion:
        return _said(text, model)

    return answer


PRIVATE = sorted(p for p, route in harness.ROUTES.items() if route.lane == harness.PRIVATE)


@pytest.mark.parametrize("purpose", PRIVATE)
@pytest.mark.parametrize("model", [llm.MODEL, "claude-opus-5-6", "gemini-4-neon-high"])
def test_private_work_never_reaches_the_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purpose: str, model: str
) -> None:
    def cloud(*_: Any, **__: Any) -> llm.Completion:
        raise AssertionError("private work was sent to the cloud")

    def down(*_: Any, **__: Any) -> llm.Completion:
        raise llm.LLMError("ollama_unreachable", model="ollama:qwen3.8:27b")

    for name in ("complete", "gemini", "_gemini_complete"):
        monkeypatch.setattr(llm, name, cloud)
    store = _store(tmp_path)
    monkeypatch.setattr(llm, "ollama_complete", down)
    with pytest.raises(llm.LLMError, match="ollama_unreachable"):
        llm.call(store, "mine", ticker="ACME", purpose=purpose, model=model)
    monkeypatch.setattr(llm, "ollama_complete", _answers("here"))
    assert llm.writer(store, purpose, model=model)("mine", "ACME") == "here"
    with pytest.raises(llm.LLMError, match="documents_unsupported"):
        llm.writer(store, purpose, model=model)("mine", "ACME", [b"%PDF-"])
    store.close()


def test_a_question_in_a_portfolio_conversation_stays_a_portfolio_question(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.begin()
    about = {
        scope: store.add_conversation(scope, [{"role": "user", "body": "q"}])
        for scope in ("PORTFOLIO", "ACME")
    }
    store.commit()
    assert ask.purpose(store, "portfolio") == "portfolio"
    assert ask.purpose(store, "ACME") == "ask"
    assert ask.purpose(store, "", about["PORTFOLIO"]) == "portfolio"
    assert ask.purpose(store, "PORTFOLIO", about["ACME"]) == "ask"  # the conversation's subject
    store.close()


def test_every_tested_purpose_has_a_code_check() -> None:
    tested = {p for p, r in harness.ROUTES.items() if r.lane in {harness.LOCAL, harness.TRIAL}}
    assert tested == set(harness.tasks())


class _Work:
    """A purpose whose answers are one number each, already answered by the cloud."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, lane: str, cases: int = 24) -> None:
        self.cases = [harness.Case(f"c{n}", f"ask {n}", {"kpi": float(n)}) for n in range(cases)]
        self.patch = monkeypatch
        self.route(lane, "2026-12-31")

        def answered(_: KernelStore) -> list[harness.Case]:
            return self.cases

        task = harness.Task("v1", answered, self.read)
        monkeypatch.setattr(harness, "tasks", lambda: {"work": task})

    def route(self, lane: str, since: str) -> None:
        self.patch.setattr(
            harness,
            "ROUTES",
            {"work": harness.Route(harness.READING, lane, llm.MODEL, since, "test")},
        )

    @staticmethod
    def read(_: str, answer: str) -> dict[str, float] | None:
        return None if answer == "bad" else {"kpi": float(answer)} if answer else {}


def _right(prompt: str) -> llm.Completion:
    return _said(prompt.split()[1])


def test_the_cloud_answers_what_code_refuses_from_the_local_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    _Work(monkeypatch, harness.LOCAL)

    def sampled(prompt: str) -> bool:
        return prompt == "sampled"

    monkeypatch.setattr(llm, "complete", _answers("7", "claude-opus-5-6"))
    monkeypatch.setattr(harness, "sampled", sampled)
    for prompt, local, model in (
        ("a", "7", "ollama:qwen3.8:27b"), ("b", "bad", "claude-opus-5-6"),
        ("sampled", "7", "claude-opus-5-6"),
    ):  # fmt: skip
        monkeypatch.setattr(llm, "ollama_complete", _answers(local))
        assert llm.call(store, prompt, ticker="ACME", purpose="work").model == model
    calls = [
        (r["reason_code"], json.loads(r["detail_json"])["lane"]) for r in store.runs("llm_call")
    ]
    assert calls == [
        (None, "local"),
        ("refused_by_code", "local"),
        (None, "local"),
        (None, "local"),
    ]
    store.close()


def test_every_purpose_a_model_is_asked_about_is_in_the_table() -> None:
    """A purpose left out would run on the default model and could not be switched or audited."""
    src = Path(harness.__file__).parent
    text = "\n".join(p.read_text("utf-8") for p in src.glob("*.py"))
    asked = r'(?:llm\.writer|recorded)\(\s*store,\s*"(\w+)"|purpose(?:: str)? ?= ?"(\w+)"'
    named = {a or b for a, b in re.findall(asked, text)}
    named |= {cohesion.JOB, dcf_judge.RUN_JOB, ownerbar.JOB, prebrief.KIND, research.KIND}
    named |= {*modeleval.KINDS.values()}
    named |= {f"{dcf_assume.PURPOSE}{s}" for s in ("", "_review", "_reconcile", "_repair")}
    assert len(named) > 15 and not named - set(harness.ROUTES)
    assert not re.findall(r"llm\.complete\(", text)  # every call goes through the gateway


def test_a_switch_names_the_model_of_the_next_call_and_of_the_monthly_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, asked = _store(tmp_path), list[str]()

    def complete(_: str, *, model: str, **__: Any) -> llm.Completion:
        asked.append(model)
        return _said("text", model)

    monkeypatch.setattr(llm, "complete", complete)
    opus, memo = llm.FALLBACK_MODEL, llm.writer(store, "research_memo")
    memo("a", "ACME")
    args = ["harness", "set", "research_memo", "--db", str(tmp_path / "harness.db")]
    assert kernel_main([*args, "--model", opus]) == 2  # a switch gives its reason
    assert kernel_main([*args, "--model", opus, "--why", "better memos"]) == 0
    memo("b", "ACME")
    llm.writer(store, "ask")("c", "ACME")  # another purpose stays
    assert asked == [llm.MODEL, opus, llm.MODEL]
    change = json.loads(store.runs(harness.CHANGE)[-1]["detail_json"])
    assert (change["by"], change["from_model"], change["model"]) == ("owner", llm.MODEL, opus)
    assert change["evidence"]["answered"] == {llm.MODEL: {"ok": 1, "failed": 0, "fallback": 0}}
    assert harness.sync(store) == []  # the daily log leaves the owner's switch alone

    case = {"id": "r", "purpose": "research", "ticker": "ACME", "prompt": "p"}
    sides = list[tuple[str, str]]()

    def contest(*_: Any, incumbent: str, candidate: str, **__: Any) -> modeleval.Tally:
        sides.append((incumbent, candidate))
        return modeleval.Tally()

    monkeypatch.setattr(modeleval, "contest", contest)
    modeleval.run(store, [case], candidate=opus, complete=_answers(""))
    assert sides == [(opus, llm.MODEL)]  # the switched purpose stays under test
    monkeypatch.setitem(
        harness.ROUTES,
        "research_memo",
        harness.ROUTES["research_memo"]._replace(since="2027-02-01"),
    )
    assert harness.route(store, "research_memo").model == llm.MODEL  # code has decided since
    store.close()


@pytest.mark.parametrize(
    ("purpose", "model", "to", "reason"),
    [
        ("portfolio", "claude-opus-5-6", None, "private"),
        ("tenet_distill", None, harness.CLOUD, "private"),
        ("owner_bar_grade", "claude-opus-5-6", None, "judge"),
        ("research_memo", None, harness.LOCAL, "no code check"),
        ("call_kpis", None, harness.LOCAL, "has not met the bar"),
        ("ask", "glm-5.3", None, "not a cloud model"),
        ("ask", "ollama:qwen3.8:27b", None, "not a cloud model"),
        ("typo", "claude-opus-5-6", None, "no such purpose"),
    ],
)
def test_a_switch_that_breaks_a_rule_is_refused(
    tmp_path: Path, purpose: str, model: str | None, to: str | None, reason: str
) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError, match=reason):
        harness.switch(store, purpose, model=model, to=to, why="test")
    assert not store.runs(harness.CHANGE)
    store.close()


def test_a_log_row_cannot_open_a_private_purpose(tmp_path: Path) -> None:
    store = _store(tmp_path)
    harness.sync(store)
    row = json.loads(store.runs(harness.CHANGE)[-1]["detail_json"])
    private = harness.ROUTES["portfolio"]
    forged = row | {"purpose": "portfolio", "to": "cloud", "model": "claude-opus-5-6"}
    forged["entry"] = [private.lane, private.model, private.since]
    store.begin()
    store.insert_one(
        "runs",
        {"job": harness.CHANGE, "started_at": "2027-01-01", "ended_at": "2027-01-01",
         "status": "ok", "detail_json": json.dumps(forged)},
    )  # fmt: skip
    store.commit()
    assert harness.route(store, "portfolio") == private
    store.close()


def test_grades_of_two_writers_are_kept_apart_by_judge(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.begin()
    for judge_name, score in (("j1", 0.8), ("j1", 0.6), ("j2", 0.9)):
        detail = {"purpose": "research", "artifact_id": 1, "judge": judge_name, "score": score}
        store.insert_one(
            "runs",
            {"job": "owner_bar_grade", "started_at": harness._now(), "status": "graded",  # pyright: ignore[reportPrivateUsage]
             "detail_json": json.dumps(detail | {"passed": score > 0.7})},
        )  # fmt: skip
    store.commit()
    graded = harness.evidence(store, "research_memo")["graded"]
    assert [(g["judge"], g["n"], g["mean"], g["passed"]) for g in graded] == [
        ("j1", 2, 0.7, 1), ("j2", 1, 0.9, 1),
    ]  # fmt: skip
    store.close()


def test_a_call_needs_a_listed_purpose_and_an_old_name_stays_in_the_audit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="no such purpose: backfill"):
        llm.call(store, "p", ticker="ACME", purpose="backfill")
    llm.record(store, _said("x"), ticker="ACME", purpose="backfill", prompt="p")
    old = harness.status(store)[-1]
    assert (old["purpose"], old["group"]) == ("backfill", "retired")
    assert old["evidence"]["answered"]["ollama:qwen3.8:27b"]["ok"] == 1
    store.close()


def test_a_route_change_is_logged_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    work = _Work(monkeypatch, harness.TRIAL)
    assert [(c["from"], c["to"], c["by"]) for c in harness.sync(store)] == [(None, "trial", "code")]
    assert harness.sync(store) == []
    work.route(harness.LOCAL, "2027-01-20")
    assert [(c["from"], c["to"]) for c in harness.sync(store)] == [("trial", "local")]
    store.close()


def test_a_trial_is_ready_for_the_owner_only_after_twenty_good_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    _Work(monkeypatch, harness.TRIAL)
    first = harness.retest(store, per_day=19, complete=_right, digest=lambda: "a")["work"]
    assert (first["cases"], first["ready_for_owner"], first["left"]) == (19, False, 5)
    second = harness.retest(store, per_day=19, complete=_right, digest=lambda: "a")["work"]
    assert (second["cases"], second["recall"], second["ready_for_owner"]) == (24, 1.0, True)
    assert harness.lane(store, "work") == harness.TRIAL  # ready is not moved
    rebuilt = harness.retest(store, per_day=2, complete=_right, digest=lambda: "b")["work"]
    assert rebuilt["cases"] == 2  # another build of the model starts again
    store.close()


def test_a_failing_local_purpose_returns_to_the_cloud_until_routes_says_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    work = _Work(monkeypatch, harness.LOCAL)
    harness.sync(store)
    missed = harness.retest(store, per_day=3, complete=_answers(""), digest=lambda: "a")
    assert missed["work"]["lane"] == harness.LOCAL  # three misses are too few to judge on
    harness.retest(store, per_day=1, complete=_answers("999"), digest=lambda: "a")
    assert harness.lane(store, "work") == harness.CLOUD  # one wrong figure is enough
    assert harness.sync(store) == []
    assert harness.status(store)[0]["lane"] == harness.CLOUD
    work.route(harness.LOCAL, "2027-02-01")
    harness.sync(store)
    assert harness.lane(store, "work") == harness.LOCAL
    store.close()


def test_an_unreachable_model_tests_and_moves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    _Work(monkeypatch, harness.LOCAL)
    assert harness.retest(store, digest=lambda: None) == {"status": "local_model_unreachable"}

    def down(_: str) -> llm.Completion:
        raise llm.LLMError("ollama_unreachable")

    assert (
        harness.retest(store, complete=down, digest=lambda: "a")["status"] == "ollama_unreachable"
    )
    assert not store.runs(harness.CASE) and not store.runs(harness.CHANGE)
    store.close()


def test_call_kpi_answers_are_read_back_from_the_prompt_alone() -> None:
    from kernel.passages import Passage

    turn = Passage(7, 1, "transcript_turn", "CFO", None, None, None, "Retention was over 119%.")
    asked = call_kpis.prompt("ACME", "2026-09-30", [{"metric": "nrr", "ask": "retention"}], [turn])
    claim = {
        "metric": "nrr", "passage_id": 7, "quote": "Retention was over 119%",
        "value_text": "over 119%", "value": 119, "kind": "management_claim",
    }  # fmt: skip
    assert call_kpis.figures(asked, json.dumps([claim])) == {"nrr": 119.0}
    assert call_kpis.figures(asked, "[]") == {}
    assert call_kpis.figures(asked, json.dumps([claim | {"value": 120}])) is None
    assert call_kpis.figures(asked, "no figures") is None
