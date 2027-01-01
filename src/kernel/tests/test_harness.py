"""``kernel.harness``: what may leave the owner's machines, the log of routes, and the re-test."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import ask, call_kpis, harness, judge, lens_cli, llm, modeleval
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
        self.patch.setattr(harness, "ROUTES", {"work": harness.Route(lane, since, "test")})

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
