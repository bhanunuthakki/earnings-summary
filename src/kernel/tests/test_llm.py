"""Offline tests for the kernel's CLI LLM transport."""

from __future__ import annotations

import base64
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import llm
from kernel.store import KernelStore

PRIVATE_PROMPT = "PRIVATE-PROMPT-TEXT"
CLAUDE = "claude-opus-5-6"


def _fake(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any], **kw: Any) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, **kwargs)
        if "raises" in kw:
            raise kw["raises"]
        return subprocess.CompletedProcess(argv, kw.get("code", 0), kw.get("out", ""), "")

    def which(name: str) -> str:
        return f"/bin/{name}"

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)


def test_default_complete_uses_agy_for_gemini_model(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    body = {
        "status": "SUCCESS",
        "response": " hello ",
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }
    _fake(monkeypatch, seen, out=json.dumps(body))
    done = llm.complete(PRIVATE_PROMPT)
    assert (done.text, done.input_tokens, done.output_tokens, done.cost_usd) == (
        "hello",
        7,
        3,
        None,
    )
    assert (done.model, done.transport, done.fallback_from) == (
        "gemini-4-neon-high",
        "antigravity_cli",
        None,
    )
    assert seen["argv"][0] == "/bin/agy" and seen["input"] == PRIVATE_PROMPT


def test_success_parses_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    envelope = {
        "result": " hello ",
        "total_cost_usd": 0.5,
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }
    _fake(monkeypatch, seen, out=json.dumps(envelope))
    done = llm.complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (done.text, done.input_tokens, done.output_tokens, done.cost_usd) == ("hello", 7, 3, 0.5)
    assert (done.model, done.transport) == (CLAUDE, "subscription_cli")
    assert seen["input"] == PRIVATE_PROMPT and "-p" in seen["argv"]


@pytest.mark.parametrize(
    ("said", "recorded"),
    [
        ({"model": "claude-sonnet-5-6"}, "claude-sonnet-5-6"),
        ({"model": "claude-sonnet-5-6", "modelUsage": {CLAUDE: {}}}, "claude-sonnet-5-6"),
        ({"modelUsage": {"claude-sonnet-5-6": {}}}, "claude-sonnet-5-6"),
        ({"modelUsage": {f"{CLAUDE}[1m]": {}}}, CLAUDE),  # a context size, not a model
        ({"modelUsage": {"claude-haiku-4-5": {}, CLAUDE: {}}}, CLAUDE),  # a helper beside it
        ({"modelUsage": {"claude-haiku-4-5": {}, "claude-sonnet-5-6": {}}}, "unknown"),
        ({"model": None, "modelUsage": {}}, CLAUDE),
        ({}, CLAUDE),
    ],
)
def test_the_model_that_answered_is_recorded(
    monkeypatch: pytest.MonkeyPatch, said: dict[str, Any], recorded: str
) -> None:
    _fake(monkeypatch, {}, out=json.dumps({"result": "x"} | said))
    assert llm.complete("p", model=CLAUDE).model == recorded


def test_agy_runs_in_its_sandbox_with_its_own_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    _fake(monkeypatch, seen, out=json.dumps({"status": "SUCCESS", "response": "x"}))
    assert llm.agy_complete(PRIVATE_PROMPT, timeout_s=90).text == "x"
    argv = seen["argv"]
    assert "-p" not in argv and "--print" not in argv
    assert "--sandbox" in argv and "--disable-slash-commands" in argv and "--no-server" in argv
    assert argv[argv.index("--print-timeout") + 1] == "90s" and seen["timeout"] == 90
    assert seen["input"] == PRIVATE_PROMPT and PRIVATE_PROMPT not in " ".join(argv)


def test_documents_go_as_pdf_blocks_and_the_answer_is_the_stream_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    lines = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": '"result"'}]}},
        {"type": "result", "result": " read ", "usage": {"output_tokens": 3}},
    ]
    _fake(monkeypatch, seen, out="\n".join(json.dumps(line) for line in lines) + "\n")
    done = llm.complete(PRIVATE_PROMPT, documents=[b"%PDF-1.4 x"])
    assert (done.text, done.output_tokens, done.transport) == ("read", 3, "subscription_cli")
    argv = seen["argv"]
    assert argv[argv.index("--output-format") + 1] == argv[argv.index("--input-format") + 1]
    assert argv[argv.index("--tools") + 1] == ""  # text in a deck can start no tool
    pdf, asked = json.loads(seen["input"])["message"]["content"]
    assert base64.b64decode(pdf["source"]["data"]) == b"%PDF-1.4 x"
    assert asked == {"type": "text", "text": PRIVATE_PROMPT}
    limit = {"type": "result", "is_error": True, "result": "You've hit your usage limit"}
    for out, code, reason in ((json.dumps(limit), 1, "quota"), ("", 0, "bad_output")):
        _fake(monkeypatch, {}, out=out, code=code)
        with pytest.raises(llm.LLMError) as caught:
            llm.complete(PRIVATE_PROMPT, documents=[b"%PDF-1.4 x"])
        assert caught.value.reason == reason
    monkeypatch.setattr(llm, "MAX_DOCUMENT_BYTES", 9)  # the CLI would drop them and still answer
    seen.clear()
    _fake(monkeypatch, seen, out="{}")
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PRIVATE_PROMPT, documents=[b"%PDF-", b"%PDF-"])
    assert caught.value.reason == "documents_too_large" and seen == {}
    monkeypatch.undo()
    # a raw line separator inside the answer does not cut the result line
    answer = json.dumps({"type": "result", "result": "a\u2028b\u0085c"}, ensure_ascii=False)
    _fake(monkeypatch, {}, out=f"{answer}\r\n")
    assert llm.complete(PRIVATE_PROMPT, documents=[b"%PDF-1.4 x"]).text == "a\u2028b\u0085c"


def test_nonzero_exit_hides_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, code=1, out="")
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PRIVATE_PROMPT)
    assert caught.value.reason == "exit_1" and PRIVATE_PROMPT not in str(caught.value)


def test_auth_and_bad_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, out=json.dumps({"is_error": True, "result": "Please run /login"}))
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p", model=CLAUDE)
    assert caught.value.reason == "auth"
    _fake(monkeypatch, {}, out="not json")
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p", model=CLAUDE)
    assert caught.value.reason == "bad_output"


def test_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, raises=subprocess.TimeoutExpired(["agy"], 1))
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PRIVATE_PROMPT, timeout_s=1)
    assert caught.value.reason == "timeout" and PRIVATE_PROMPT not in str(caught.value)


def test_base_url_stripped_unless_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://ambient")
    for name in llm.DROP_ENV:
        monkeypatch.setenv(name, "placeholder")
    monkeypatch.delenv("ES_CLAUDE_BASE_URL", raising=False)
    seen: dict[str, Any] = {}
    _fake(monkeypatch, seen, out=json.dumps({"result": "x"}))
    llm.complete("p", model=CLAUDE)
    assert "ANTHROPIC_BASE_URL" not in seen["env"]
    assert not set(llm.DROP_ENV) & set(seen["env"])
    monkeypatch.setenv("ES_CLAUDE_BASE_URL", "http://chosen")
    llm.complete("p", model=CLAUDE)
    assert seen["env"]["ANTHROPIC_BASE_URL"] == "http://chosen"


def test_record_stores_hash_not_prompt(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    llm.record(
        store,
        llm.Completion("out", "m", elapsed_ms=5),
        ticker="NU",
        purpose="p",
        prompt=PRIVATE_PROMPT,
    )
    llm.record(
        store, llm.LLMError("timeout", model="m"), ticker="NU", purpose="p", prompt=PRIVATE_PROMPT
    )
    rows = store.conn.execute("SELECT status, reason_code, detail_json FROM runs").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("ok", None), ("failed", "timeout")]
    detail = json.loads(rows[0][2])
    assert len(detail["prompt_sha256"]) == 64 and detail["ticker"] == "NU"
    assert all(PRIVATE_PROMPT not in r[2] for r in rows)
    store.close()


QUOTA_OUT = json.dumps({"is_error": True, "result": "Claude AI usage limit reached"})
OK_OUT = json.dumps({"result": "readout", "total_cost_usd": 0.01})
PLACEHOLDER_KEY = "synthetic-claude-key"


def _sequence(monkeypatch: pytest.MonkeyPatch, outs: list[str]) -> list[dict[str, str]]:
    """Each call returns the next output; the returned list holds each child env."""
    envs: list[dict[str, str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        envs.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, outs[len(envs) - 1], "")

    def which(_name: str) -> str:
        return "/bin/claude"

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    return envs


@pytest.fixture
def key_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An isolated app env file; the real secrets file is never read."""
    path = tmp_path / ".env"
    monkeypatch.setenv("EARNINGS_SUMMARY_ENV_FILE", str(path))
    monkeypatch.delenv(llm.API_KEY_VAR, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-must-not-leak")
    return path


def test_quota_without_permission_never_reads_key(
    monkeypatch: pytest.MonkeyPatch, key_file: Path
) -> None:
    key_file.write_text(f"CLAUDE_API_KEY={PLACEHOLDER_KEY}\n")
    envs = _sequence(monkeypatch, [QUOTA_OUT])
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p", model=CLAUDE)
    assert caught.value.reason == "quota" and len(envs) == 1
    assert "ANTHROPIC_API_KEY" not in envs[0]


def test_quota_with_permission_retries_on_claude_api_key(
    monkeypatch: pytest.MonkeyPatch, key_file: Path, tmp_path: Path
) -> None:
    key_file.write_text(f"EDGAR_USER_AGENT=x\nexport CLAUDE_API_KEY='{PLACEHOLDER_KEY}'\n")
    envs = _sequence(monkeypatch, [QUOTA_OUT, OK_OUT])
    done = llm.complete("p", model=CLAUDE, allow_api_key=True)
    assert done.text == "readout" and done.transport == llm.API_KEY_TRANSPORT
    assert "ANTHROPIC_API_KEY" not in envs[0]
    assert envs[1]["ANTHROPIC_API_KEY"] == PLACEHOLDER_KEY
    assert llm.API_KEY_VAR not in envs[1]
    store = KernelStore.create(tmp_path / "k.db")
    llm.record(store, done, ticker="NU", purpose="p", prompt="p")
    detail = json.loads(store.conn.execute("SELECT detail_json FROM runs").fetchone()[0])
    assert detail["transport"] == "api_key_cli" and detail["cost_usd"] == 0.01
    assert PLACEHOLDER_KEY not in json.dumps(detail)
    store.close()


def test_permission_without_key_fails_closed(
    monkeypatch: pytest.MonkeyPatch, key_file: Path
) -> None:
    envs = _sequence(monkeypatch, [QUOTA_OUT])
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p", model=CLAUDE, allow_api_key=True)
    assert caught.value.reason == "quota_no_api_key" and len(envs) == 1


def test_permission_does_not_spend_on_non_quota_failure(
    monkeypatch: pytest.MonkeyPatch, key_file: Path
) -> None:
    key_file.write_text(f"CLAUDE_API_KEY={PLACEHOLDER_KEY}\n")
    envs = _sequence(monkeypatch, ["not json"])
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p", model=CLAUDE, allow_api_key=True)
    assert caught.value.reason == "bad_output" and len(envs) == 1


@pytest.mark.parametrize(
    ("agy_err", "missing_agy"),
    [
        ("You have exhausted your quota for this model", False),
        ("Please sign in to view available models.", False),
        ("Unknown model: gemini-4-neon-high", False),
        ("", True),
    ],
)
def test_gemini_falls_back_to_claude_opus_on_deferrable_or_unavailable(
    monkeypatch: pytest.MonkeyPatch, key_file: Path, agy_err: str, missing_agy: bool
) -> None:
    key_file.write_text(f"CLAUDE_API_KEY={PLACEHOLDER_KEY}\n")
    calls: list[dict[str, Any]] = []

    def which(name: str) -> str | None:
        if missing_agy and name == "agy":
            return None
        return f"/bin/{name}"

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kwargs})
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", agy_err)
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    done = llm.complete(PRIVATE_PROMPT)
    assert (done.text, done.model, done.transport, done.fallback_from) == (
        "readout",
        llm.FALLBACK_MODEL,
        llm.TRANSPORT,
        llm.MODEL,
    )
    claude_call = calls[-1]
    assert claude_call["argv"][0] == "/bin/claude"
    assert claude_call["argv"][claude_call["argv"].index("--model") + 1] == llm.FALLBACK_MODEL
    assert not any(set(llm.DROP_ENV) & set(c["env"]) for c in calls)


def test_gemini_non_deferrable_failure_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 1, "", "The input exceeds the context window limit"
        )

    def which(name: str) -> str:
        return f"/bin/{name}"

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PRIVATE_PROMPT)
    assert (caught.value.reason, caught.value.transport) == ("prompt_too_long", llm.AGY_TRANSPORT)
    assert len(calls) == 1 and calls[0][0] == "/bin/agy"


def test_gemini_fallback_preserves_allow_api_key_without_leaking_keys(
    monkeypatch: pytest.MonkeyPatch, key_file: Path
) -> None:
    key_file.write_text(f"CLAUDE_API_KEY={PLACEHOLDER_KEY}\n")
    calls: list[dict[str, Any]] = []
    claude_replies = [QUOTA_OUT, OK_OUT]

    def which(name: str) -> str:
        return f"/bin/{name}"

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kwargs})
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "quota exceeded")
        return subprocess.CompletedProcess(argv, 0, claude_replies.pop(0), "")

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    with pytest.raises(llm.LLMError) as blocked:
        llm.complete("p")
    assert (blocked.value.reason, blocked.value.model, blocked.value.fallback_from) == (
        "quota",
        llm.FALLBACK_MODEL,
        llm.MODEL,
    )
    assert all("ANTHROPIC_API_KEY" not in c["env"] for c in calls)

    calls.clear()
    claude_replies[:] = [QUOTA_OUT, OK_OUT]
    done = llm.complete("p", allow_api_key=True)
    assert (done.text, done.model, done.transport, done.fallback_from) == (
        "readout",
        llm.FALLBACK_MODEL,
        llm.API_KEY_TRANSPORT,
        llm.MODEL,
    )
    assert "ANTHROPIC_API_KEY" not in calls[0]["env"]
    assert "ANTHROPIC_API_KEY" not in calls[1]["env"]
    assert calls[2]["env"]["ANTHROPIC_API_KEY"] == PLACEHOLDER_KEY


# --- the Gemini candidate transport (monthly model eval only) ------------------------------

FAKE_KEY = "AIza-FAKE-KEY-0123456789"  # pragma: allowlist secret


class _Response:
    def __init__(self, status: int, payload: object) -> None:
        self.status_code, self.payload = status, payload

    def json(self) -> object:
        return self.payload


def _post(seen: list[dict[str, Any]], *answers: _Response) -> Callable[..., _Response]:
    queue = list(answers)

    def post(url: str, **kwargs: Any) -> _Response:
        seen.append({"url": url, **kwargs})
        return queue.pop(0)

    return post


def _answer(text: str, thought: str = "thinking...") -> _Response:
    parts = [{"text": thought, "thought": True}, {"text": text}]
    usage = {"promptTokenCount": 100_000, "candidatesTokenCount": 2_000,
             "thoughtsTokenCount": 32_700}  # fmt: skip
    return _Response(200, {"candidates": [{"content": {"parts": parts}}], "usageMetadata": usage})


def test_gemini_sends_the_key_in_a_header_only_and_counts_thinking_as_output() -> None:
    seen: list[dict[str, Any]] = []
    done = llm.gemini(PRIVATE_PROMPT, model="gemini-4-neon", key=FAKE_KEY,
                      post=_post(seen, _answer("The answer.")))  # fmt: skip
    assert done.text == "The answer." and done.transport == llm.GEMINI_TRANSPORT
    (call,) = seen
    assert FAKE_KEY not in call["url"] and call["url"].endswith("gemini-4-neon:generateContent")
    assert call["headers"]["x-goog-api-key"] == FAKE_KEY
    assert FAKE_KEY not in json.dumps(call["json"])
    assert call["json"]["generationConfig"]["maxOutputTokens"] == 65_536
    assert call["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}
    assert (done.input_tokens, done.output_tokens) == (100_000, 34_700)
    assert done.cost_usd == pytest.approx(0.3 + 34_700 * 15 / 1e6)


def test_gemini_failures_carry_a_reason_code_and_the_cost_of_an_empty_answer() -> None:
    seen: list[dict[str, Any]] = []
    with pytest.raises(llm.LLMError) as empty:
        llm.gemini(PRIVATE_PROMPT, model="gemini-4-neon", key=FAKE_KEY,
                   post=_post(seen, _answer("", thought="all budget spent thinking")))  # fmt: skip
    assert empty.value.reason == "empty_answer" and (empty.value.cost_usd or 0) > 0
    for status, reason in ((403, "auth"), (429, "http_429"), (500, "http_500")):
        echoed = _Response(status, {"error": {"message": f"bad key {FAKE_KEY}"}})
        with pytest.raises(llm.LLMError) as failed:
            llm.gemini(
                PRIVATE_PROMPT, model="gemini-4-neon", key=FAKE_KEY, post=_post(seen, echoed)
            )
        assert failed.value.reason == reason
        assert FAKE_KEY not in str(failed.value) and PRIVATE_PROMPT not in str(failed.value)

    def down(url: str, **kwargs: Any) -> _Response:
        raise requests.ConnectionError(f"{url} refused, key {FAKE_KEY}")

    with pytest.raises(llm.LLMError) as broken:
        llm.gemini(PRIVATE_PROMPT, model="gemini-4-neon", key=FAKE_KEY, post=down)
    assert broken.value.reason == "transport_ConnectionError" and FAKE_KEY not in str(broken.value)


def test_gemini_http_400_classifies_auth_precondition_and_invalid_argument() -> None:
    cases: list[tuple[object, str]] = [
        (
            {
                "error": {
                    "code": 400,
                    "message": f"API key not valid: {FAKE_KEY}",
                    "status": "INVALID_ARGUMENT",
                    "details": [{"reason": "API_KEY_INVALID"}],
                }
            },
            "auth",
        ),
        (
            {
                "error": {
                    "code": 400,
                    "message": "Billing account required for paid tier",
                    "status": "FAILED_PRECONDITION",
                }
            },
            "http_400_precondition",
        ),
        (
            {
                "error": {
                    "code": 400,
                    "message": "Invalid thinkingLevel",
                    "status": "INVALID_ARGUMENT",
                }
            },
            "http_400_invalid_arg",
        ),
        ("not-a-dict", "http_400"),
    ]
    for payload, expected in cases:
        seen: list[dict[str, Any]] = []
        with pytest.raises(llm.LLMError) as failed:
            llm.gemini(
                PRIVATE_PROMPT,
                model="gemini-4-neon",
                key=FAKE_KEY,
                post=_post(seen, _Response(400, payload)),
            )
        assert failed.value.reason == expected
        assert FAKE_KEY not in str(failed.value) and PRIVATE_PROMPT not in str(failed.value)

    class _BadJson(_Response):
        def json(self) -> object:
            raise ValueError("not json")

    with pytest.raises(llm.LLMError) as non_json:
        llm.gemini(
            PRIVATE_PROMPT,
            model="gemini-4-neon",
            key=FAKE_KEY,
            post=_post([], _BadJson(400, None)),
        )
    assert non_json.value.reason == "http_400"


def test_the_eval_candidate_stops_at_the_spend_cap_and_its_cost_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel import lens_cli

    seen: list[str] = []

    def gemini(prompt: str, *, model: str, key: str) -> llm.Completion:
        seen.append(prompt)
        return llm.Completion("answer", model, transport=llm.GEMINI_TRANSPORT,
                              input_tokens=100_000, output_tokens=20_000, cost_usd=0.6)  # fmt: skip

    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(llm, "gemini", gemini)
    store = KernelStore.create(tmp_path / "k.db")
    complete = lens_cli.recorded(store, "model_eval", spend_cap_usd=1.0)
    assert complete("p1", "gemini-4-neon", "ACME").cost_usd == 0.6
    assert complete("p2", "gemini-4-neon", "ACME").cost_usd == 0.6  # 1.2 spent: over the cap
    with pytest.raises(llm.LLMError, match="spend_cap"):
        complete("p3", "gemini-4-neon", "ACME")
    assert seen == ["p1", "p2"]  # the capped call was never sent
    rows = [json.loads(r["detail_json"]) for r in store.runs("llm_call")]
    assert [r["cost_usd"] for r in rows] == [0.6, 0.6, None]
    assert all(FAKE_KEY not in json.dumps(r) for r in rows)
    asked: list[str] = []

    def agy(prompt: str, *, model: str) -> llm.Completion:
        asked.append(model)
        return llm.Completion("answer", model, transport=llm.AGY_TRANSPORT)

    monkeypatch.setattr(llm, "agy_complete", agy)
    # with no cap, or under Antigravity's own name (the judge), a call is never metered
    lens_cli.recorded(store, "lens")("p", "gemini-4-neon", "ACME")
    complete("p", llm.AGY_MODEL, "ACME")
    assert asked == [llm.AGY_MODEL, llm.AGY_MODEL] and seen == ["p1", "p2"]
    store.close()


def test_a_byte_order_mark_does_not_hide_the_first_key(
    monkeypatch: pytest.MonkeyPatch, key_file: Path
) -> None:
    """The host's secrets file starts with a UTF-8 BOM and the Gemini key on line one."""
    monkeypatch.delenv(llm.GEMINI_KEY_VAR, raising=False)
    key_file.write_bytes(b"\xef\xbb\xbf" + f"GEMINI_API_KEY={FAKE_KEY}\r\nOTHER=1\r\n".encode())
    assert llm.gemini_key() == FAKE_KEY
