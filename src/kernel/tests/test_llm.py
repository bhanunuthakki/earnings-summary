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


def _which(name: str) -> str | None:
    return None if name == "droid" else f"/bin/{name}"


@pytest.fixture(autouse=True)
def _clear_droid_tools_cache() -> Any:
    llm.clear_droid_tools_cache()
    yield
    llm.clear_droid_tools_cache()


def _fake(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any], **kw: Any) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, **kwargs)
        if "raises" in kw:
            raise kw["raises"]
        return subprocess.CompletedProcess(argv, kw.get("code", 0), kw.get("out", ""), "")

    monkeypatch.setattr(llm.shutil, "which", _which)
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
        purpose="ask",
        prompt=PRIVATE_PROMPT,
    )
    llm.record(
        store, llm.LLMError("timeout", model="m"), ticker="NU", purpose="ask", prompt=PRIVATE_PROMPT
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

    def which(name: str) -> str | None:
        return None if name == "droid" else "/bin/claude"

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
    llm.record(store, done, ticker="NU", purpose="ask", prompt="p")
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
        if name == "droid" or (missing_agy and name == "agy"):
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

    def which(name: str) -> str | None:
        return None if name == "droid" else f"/bin/{name}"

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
    lens_cli.recorded(store, "bear_case")("p", "gemini-4-neon", "ACME")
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


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("memory limit exceeded in subprocess", "exit_1"),
        ("argument list limit reached", "exit_1"),
        ("no limit on growth in partial output", "exit_1"),
        ("rate limit exceeded", "quota"),
        ("usage limit reached for this account", "quota"),
        ("RESOURCE_EXHAUSTED: try again later", "quota"),
        ("HTTP 429 Too Many Requests", "quota"),
    ],
)
def test_agy_quota_precision_does_not_overmatch_bare_limit(
    monkeypatch: pytest.MonkeyPatch, stderr: str, expected: str
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", stderr)

    monkeypatch.setattr(llm.shutil, "which", _which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    with pytest.raises(llm.LLMError) as caught:
        llm.agy_complete(PRIVATE_PROMPT)
    assert caught.value.reason == expected


def test_agy_complete_records_answered_model_from_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"status": "SUCCESS", "response": "ok", "model": "gemini-4-neon-medium"}
    _fake(monkeypatch, {}, out=json.dumps(body))
    done = llm.agy_complete(PRIVATE_PROMPT, model="gemini-4-neon-high")
    assert done.model == "gemini-4-neon-medium"


def test_claude_metered_retry_uses_fallback_model_and_preserves_telemetry(
    monkeypatch: pytest.MonkeyPatch, key_file: Path
) -> None:
    unavail = json.dumps(
        {"is_error": True, "result": "claude-opus-5-6 is not available on your plan"}
    )
    models_asked: list[str] = []

    def setup(replies: list[str]) -> None:
        models_asked.clear()
        queue = list(replies)

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            models_asked.append(argv[argv.index("--model") + 1])
            return subprocess.CompletedProcess(argv, 0, queue.pop(0), "")

        monkeypatch.setattr(llm.shutil, "which", _which)
        monkeypatch.setattr(llm.subprocess, "run", run)

    # Without API key: quota_no_api_key preserves active fallback model + telemetry
    setup([unavail, QUOTA_OUT])
    with pytest.raises(llm.LLMError) as no_key:
        llm.complete("p", model=CLAUDE, allow_api_key=True)
    assert (no_key.value.reason, no_key.value.model, no_key.value.fallback_from) == (
        "quota_no_api_key",
        llm.CLAUDE_FALLBACK_MODEL,
        CLAUDE,
    )
    assert (
        no_key.value.primary_error == "subscription_cli:model_unavailable -> subscription_cli:quota"
    )

    # With API key: metered retry sends CLAUDE_FALLBACK_MODEL (not unavailable CLAUDE)
    key_file.write_text(f"CLAUDE_API_KEY={PLACEHOLDER_KEY}\n")
    setup([unavail, QUOTA_OUT, OK_OUT])
    done = llm.complete("p", model=CLAUDE, allow_api_key=True)
    assert models_asked == [CLAUDE, llm.CLAUDE_FALLBACK_MODEL, llm.CLAUDE_FALLBACK_MODEL]
    assert (done.transport, done.fallback_from) == (llm.API_KEY_TRANSPORT, CLAUDE)
    assert done.primary_error == "subscription_cli:model_unavailable -> subscription_cli:quota"


def test_double_fallback_preserves_chain_and_primary_error_in_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unavail = json.dumps(
        {"is_error": True, "result": "claude-opus-5-6 is not available on your plan"}
    )
    claude_replies = [unavail, json.dumps({"result": "answered"})]

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "You have exhausted your quota")
        return subprocess.CompletedProcess(argv, 0, claude_replies.pop(0), "")

    monkeypatch.setattr(llm.shutil, "which", _which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    store = KernelStore.create(tmp_path / "k.db")
    done = llm.call(store, "p", ticker="ACME", purpose="post_earnings_readout")
    assert done.model == llm.CLAUDE_FALLBACK_MODEL
    assert done.fallback_from == f"{llm.MODEL} -> {llm.FALLBACK_MODEL}"
    assert done.primary_error == "antigravity_cli:quota -> subscription_cli:model_unavailable"
    detail = json.loads(store.runs("llm_call")[-1]["detail_json"])
    assert detail["fallback_from"] == done.fallback_from
    assert detail["primary_error"] == done.primary_error
    store.close()


def test_cumulative_timeout_budget_caps_fallback_and_stops_when_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    timeouts: list[tuple[str, int]] = []

    monkeypatch.setattr(llm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(llm.shutil, "which", _which)

    def run_partial(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeouts.append((argv[0], int(kwargs["timeout"])))
        if argv[0] == "/bin/agy":
            now[0] += 85.0
            return subprocess.CompletedProcess(argv, 1, "", "quota exceeded")
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.subprocess, "run", run_partial)
    done = llm.complete("p", timeout_s=100)
    assert done.text == "readout"
    assert timeouts == [("/bin/agy", 100), ("/bin/claude", 15)]

    # When primary attempt exhausts the full budget, fallback is never spawned.
    timeouts.clear()

    def run_exhausted(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeouts.append((argv[0], int(kwargs["timeout"])))
        now[0] += 105.0
        return subprocess.CompletedProcess(argv, 1, "", "quota exceeded")

    monkeypatch.setattr(llm.subprocess, "run", run_exhausted)
    with pytest.raises(llm.LLMError) as timed_out:
        llm.complete("p", timeout_s=100)
    assert (
        timed_out.value.reason,
        timed_out.value.fallback_from,
        timed_out.value.primary_error,
    ) == (
        "timeout",
        llm.MODEL,
        "antigravity_cli:quota",
    )
    assert timeouts == [("/bin/agy", 100)]


def test_llm_call_enforces_pt_protected_window_and_fallback_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as dt

    from kernel import artifacts, lens_cli, loop

    store = KernelStore.create(tmp_path / "k.db")
    calls: list[str] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv[0])
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "quota exceeded")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "```md\nHello\n```"}), "")

    monkeypatch.setattr(llm.shutil, "which", _which)
    monkeypatch.setattr(llm.subprocess, "run", run)

    # 1. Protected morning window (04:15 PT) blocks before spawning any subprocess
    morning_pt = dt.datetime(2026, 12, 2, 4, 15, tzinfo=loop.PT)
    monkeypatch.setattr(loop, "_clock", lambda: morning_pt)
    with pytest.raises(llm.LLMError) as blocked:
        llm.call(store, "p", ticker="ACME", purpose="post_earnings_readout")
    assert blocked.value.reason == "protected_window" and calls == []
    assert store.runs("llm_call")[-1]["reason_code"] == "protected_window"

    # 2. Day-1 evening window (20:30 PT) blocks normal calls but allows allow_eval_evening=True
    evening_day1_pt = dt.datetime(2026, 12, 1, 20, 30, tzinfo=loop.PT)
    monkeypatch.setattr(loop, "_clock", lambda: evening_day1_pt)
    with pytest.raises(llm.LLMError, match="protected_window"):
        llm.call(store, "p", ticker="ACME", purpose="post_earnings_readout")
    done = llm.call(store, "p", ticker="ACME", purpose="model_eval", allow_eval_evening=True)
    assert done.model == llm.FALLBACK_MODEL and calls == ["/bin/agy", "/bin/claude"]

    # 3. fallback=False stops at agy (no cross-family Claude fallback); fallback=True falls back
    calls.clear()
    with pytest.raises(llm.LLMError) as no_fb:
        lens_cli.recorded(store, "owner_bar_grade", allow_eval_evening=True)("p", llm.MODEL, "ACME")
    assert (no_fb.value.reason, no_fb.value.transport) == ("quota", llm.AGY_TRANSPORT)
    assert calls == ["/bin/agy"]

    calls.clear()
    fb_done = lens_cli.recorded(
        store, "decision_clarity_eval", fallback=True, allow_eval_evening=True
    )("p", llm.MODEL, "ACME")
    assert (fb_done.model, fb_done.fallback_from) == (llm.FALLBACK_MODEL, llm.MODEL)
    assert calls == ["/bin/agy", "/bin/claude"]

    # 4. llm.writer() strips outer Markdown fences and preserves answering model
    noon_pt = dt.datetime(2026, 12, 2, 12, 0, tzinfo=loop.PT)
    monkeypatch.setattr(loop, "_clock", lambda: noon_pt)
    written = llm.writer(store, "bear_case")("p", "ACME")
    assert isinstance(written, artifacts.Written)
    assert written == "Hello" and written.model == llm.FALLBACK_MODEL
    store.close()


@pytest.mark.parametrize(
    ("installed", "code", "out", "err", "expected"),
    [
        (False, 0, "", "", False),
        (True, 0, "gemini-4-neon-high\ngemini-4-neon-medium\n", "", True),
        (True, 1, "", "Error: Please sign in to view available models.", False),
        (True, 0, "Authentication required", "", False),
        (True, 0, "", "", False),
    ],
)
def test_agy_signed_in_checks_models_subcommand(
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
    code: int,
    out: str,
    err: str,
    expected: bool,
) -> None:
    seen: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, code, out, err)

    def which_installed(name: str) -> str | None:
        return f"/bin/{name}" if installed else None

    monkeypatch.setattr(llm.shutil, "which", which_installed)
    monkeypatch.setattr(llm.subprocess, "run", run)
    assert llm.agy_signed_in() is expected
    assert seen == ([["/bin/agy", "models"]] if installed else [])


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_reason"),
    [
        ("You have exhausted your quota for this model", "warning: cache miss", "quota"),
        ("Please sign in to view available models.", "warning: startup notice", "auth"),
        (
            json.dumps(
                {
                    "status": "ERROR",
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "rate limit exceeded",
                    },
                }
            ),
            "warning: retryable stderr noise",
            "quota",
        ),
        (
            json.dumps({"status": "RESOURCE_EXHAUSTED", "message": "try later"}),
            "warning: retryable stderr noise",
            "quota",
        ),
    ],
)
def test_agy_error_extracts_stdout_and_nested_dict_error_despite_stderr_noise(
    monkeypatch: pytest.MonkeyPatch, stdout: str, stderr: str, expected_reason: str
) -> None:
    calls: list[str] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv[0])
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, stdout, stderr)
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.shutil, "which", _which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    done = llm.complete(PRIVATE_PROMPT)
    assert (done.model, done.fallback_from, done.primary_error) == (
        llm.FALLBACK_MODEL,
        llm.MODEL,
        f"{llm.AGY_TRANSPORT}:{expected_reason}",
    )
    assert calls == ["/bin/agy", "/bin/claude"]


def test_gemini_documents_with_fallback_false_refuses_silent_family_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(argv)
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.shutil, "which", _which)
    monkeypatch.setattr(llm.subprocess, "run", run)
    store = KernelStore.create(tmp_path / "k.db")
    with pytest.raises(llm.LLMError) as caught:
        llm.call(
            store,
            "p",
            ticker="ACME",
            purpose="deck_notes",
            model=llm.MODEL,
            fallback=False,
            documents=[b"%PDF-1.4"],
        )
    assert (caught.value.reason, caught.value.transport) == (
        "documents_unsupported",
        llm.AGY_TRANSPORT,
    )
    assert called == []
    store.close()


def test_windows_ssh_session_detection() -> None:
    assert llm.windows_ssh_session({"SSH_CONNECTION": "10.0.0.1 22 10.0.0.2 51234"}, os_name="nt")
    assert llm.windows_ssh_session({"SSH_CLIENT": "10.0.0.1 51234 22"}, os_name="nt")
    assert not llm.windows_ssh_session({}, os_name="nt")
    assert not llm.windows_ssh_session(
        {"SSH_CONNECTION": "10.0.0.1 22 10.0.0.2 51234"}, os_name="posix"
    )


def test_agy_recent_status_tracks_ok_auth_recovery_and_fallback(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        assert llm.agy_recent_status(store) is None

        llm.record(
            store,
            llm.Completion("ok", llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p1",
        )
        assert llm.agy_recent_status(store) == "ok"

        # Non-auth failure (quota) after an ok run does not look like an auth failure.
        llm.record(
            store,
            llm.LLMError("quota", model=llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p2",
        )
        assert llm.agy_recent_status(store) == "ok"

        # Direct antigravity_cli auth failure marks auth_failed.
        llm.record(
            store,
            llm.LLMError("auth", model=llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="owner_bar_grade",
            prompt="p3",
        )
        assert llm.agy_recent_status(store) == "auth_failed"

        # Later ok antigravity_cli run recovers the auth failure.
        llm.record(
            store,
            llm.Completion("ok2", llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p4",
        )
        assert llm.agy_recent_status(store) == "ok"

        # Fallback row whose primary_error carries antigravity_cli:auth marks auth_failed.
        llm.record(
            store,
            llm.Completion(
                "fallback-ok",
                llm.FALLBACK_MODEL,
                transport=llm.TRANSPORT,
                fallback_from=llm.MODEL,
                primary_error=f"{llm.AGY_TRANSPORT}:auth",
            ),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p5",
        )
        assert llm.agy_recent_status(store) == "auth_failed"
    finally:
        store.close()


def test_agy_recent_status_ignores_windows_ssh_session_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:
        # Non-SSH scheduled-task run succeeds; detail_json omits ssh_session.
        monkeypatch.setattr(llm, "windows_ssh_session", lambda: False)
        llm.record(
            store,
            llm.Completion("ok", llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p1",
        )
        assert "ssh_session" not in json.loads(store.runs("llm_call")[-1]["detail_json"])
        assert llm.agy_recent_status(store) == "ok"

        # Ad-hoc Windows SSH run hitting DPAPI-locked auth (direct & fallback) must not poison ok.
        monkeypatch.setattr(llm, "windows_ssh_session", lambda: True)
        llm.record(
            store,
            llm.LLMError("auth", model=llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="owner_bar_grade",
            prompt="p2",
        )
        assert json.loads(store.runs("llm_call")[-1]["detail_json"]).get("ssh_session") is True
        llm.record(
            store,
            llm.Completion(
                "fallback-ok",
                llm.FALLBACK_MODEL,
                transport=llm.FACTORY_TRANSPORT,
                primary_error=f"{llm.AGY_TRANSPORT}:auth",
            ),
            ticker="TSM",
            purpose="commitments",
            prompt="p3",
        )
        assert json.loads(store.runs("llm_call")[-1]["detail_json"]).get("ssh_session") is True
        assert llm.agy_recent_status(store) == "ok"

        # A real non-SSH auth failure still marks auth_failed, and an SSH ok cannot mask it.
        monkeypatch.setattr(llm, "windows_ssh_session", lambda: False)
        llm.record(
            store,
            llm.LLMError("auth", model=llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p4",
        )
        assert llm.agy_recent_status(store) == "auth_failed"

        monkeypatch.setattr(llm, "windows_ssh_session", lambda: True)
        llm.record(
            store,
            llm.Completion("ssh-file-ok", llm.MODEL, transport=llm.AGY_TRANSPORT),
            ticker="TSM",
            purpose="post_earnings_readout",
            prompt="p5",
        )
        assert llm.agy_recent_status(store) == "auth_failed"
    finally:
        store.close()


# --- Factory droid CLI transport -------------------------------------------------------------


def _which_all(name: str) -> str:
    return f"/bin/{name}"


_SAMPLE_DROID_TOOLS = json.dumps(
    [
        {"id": "execute-cli", "llmId": "Execute", "currentlyAllowed": True},
        {"id": "read-cli", "llmId": "Read", "currentlyAllowed": True},
        {"id": "tool-search-cli", "llmId": "ToolSearch", "currentlyAllowed": True},
        {"id": "web_search", "llmId": "WebSearch", "currentlyAllowed": True},
        {"id": "linear_issues", "llmId": "linear__list_issues", "currentlyAllowed": True},
        {"id": "edit-cli", "llmId": "Edit", "currentlyAllowed": False},
    ]
)


def test_droid_complete_discovers_tools_caches_strips_mcp_and_drops_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in llm.DROP_ENV:
        monkeypatch.setenv(name, "placeholder")
    calls: list[dict[str, Any]] = []
    body = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": " OK ",
        "usage": {
            "input_tokens": 12,
            "output_tokens": 5,
            "by_model": {
                "claude-opus-5-6[1m]": {"input_tokens": 12, "output_tokens": 5},
                "claude-opus-5-6-fast": {"input_tokens": 1, "output_tokens": 1},
            },
        },
    }

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"argv": argv, **kwargs})
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run)
    done = llm.droid_complete(PRIVATE_PROMPT, model=CLAUDE, timeout_s=45)
    assert (done.text, done.model, done.transport, done.input_tokens, done.output_tokens) == (
        "OK",
        CLAUDE,
        llm.FACTORY_TRANSPORT,
        12,
        5,
    )
    assert done.cost_usd is None
    assert len(calls) == 2 and "--list-tools" in calls[0]["argv"]
    seen = calls[1]
    argv = seen["argv"]
    assert argv[:4] == ["/bin/droid", "exec", "--output-format", "json"]
    assert argv[argv.index("--model") + 1] == CLAUDE
    assert "--reasoning-effort" not in argv
    assert "--disable-builtin-skills" in argv
    removed = argv[argv.index("--remove-tools") + 1]
    assert removed == "Execute,Read,ToolSearch,WebSearch,linear__list_issues"
    assert "Edit" not in removed
    assert seen["input"] == PRIVATE_PROMPT and PRIVATE_PROMPT not in " ".join(argv)
    assert 1 <= seen["timeout"] <= 45
    assert not (set(llm.DROP_ENV) & set(seen["env"]))
    assert "FACTORY_API_KEY" in llm.DROP_ENV

    # Second call reuses the cached tool list without invoking --list-tools again.
    llm.droid_complete(PRIVATE_PROMPT, model=CLAUDE, timeout_s=45)
    assert len(calls) == 3 and "--list-tools" not in calls[2]["argv"]


@pytest.mark.parametrize(
    ("list_code", "list_out", "raises"),
    [
        (1, "", None),
        (0, "not json", None),
        (0, json.dumps({"not": "a list"}), None),
        (0, json.dumps([]), None),
        (0, json.dumps([{"llmId": "Read", "currentlyAllowed": False}]), None),
        (0, json.dumps([{"llmId": "Read"}]), None),
        (0, json.dumps([{"llmId": "Read", "currentlyAllowed": "yes"}]), None),
        (0, json.dumps([{"llmId": "   ", "currentlyAllowed": True}]), None),
        (0, "", subprocess.TimeoutExpired(["/bin/droid"], 30)),
    ],
)
def test_droid_tool_discovery_fails_closed_without_caching_and_falls_back_to_claude(
    monkeypatch: pytest.MonkeyPatch,
    list_code: int,
    list_out: str,
    raises: Exception | None,
) -> None:
    calls: list[list[str]] = []

    def run_bad_discovery(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "--list-tools" in argv:
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(argv, list_code, list_out, "err")
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run_bad_discovery)
    with pytest.raises(llm.LLMError) as caught:
        llm.droid_complete("p", model=CLAUDE)
    assert (caught.value.reason, caught.value.transport) == (
        "tools_unverified",
        llm.FACTORY_TRANSPORT,
    )
    assert len(calls) == 1 and "--list-tools" in calls[0]

    # Same model must re-probe (failure was never cached), and when claude -p hits quota,
    # a broken droid fallback preserves claude's deferrable quota error with droid telemetry.
    calls.clear()

    def run_claude_quota_bad_droid(
        argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[0] == "/bin/claude":
            return subprocess.CompletedProcess(argv, 1, "", "You've hit your usage limit")
        if "--list-tools" in argv:
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(argv, list_code, list_out, "err")
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.subprocess, "run", run_claude_quota_bad_droid)
    with pytest.raises(llm.LLMError) as fallback_err:
        llm.complete("p", model=CLAUDE)
    assert (
        fallback_err.value.reason,
        fallback_err.value.transport,
        fallback_err.value.primary_error,
    ) == ("quota", llm.TRANSPORT, f"{llm.FACTORY_TRANSPORT}:tools_unverified")
    assert [c[0] for c in calls] == ["/bin/claude", "/bin/droid"]
    assert "--list-tools" in calls[1]


def test_droid_cache_ttl_stale_retry_and_shared_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr(llm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(llm.shutil, "which", _which_all)

    calls: list[tuple[list[str], int]] = []
    stale_tools = json.dumps([{"llmId": "OldRemovedTool", "currentlyAllowed": True}])
    list_replies = [stale_tools, _SAMPLE_DROID_TOOLS, _SAMPLE_DROID_TOOLS]
    reject_stale = False

    def run_retry(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, int(kwargs["timeout"])))
        now[0] += 5.0
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, list_replies.pop(0), "")
        if "OldRemovedTool" in argv and not reject_stale:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"is_error": False, "result": "first"}), ""
            )
        if "OldRemovedTool" in argv:
            return subprocess.CompletedProcess(
                argv, 1, "", "Error: Unknown tool identifier(s): OldRemovedTool"
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "is_error": False,
                    "result": "healed",
                    "usage": {"by_model": {"gemini-4-neon": {}, "gemini-4-neon-mini": {}}},
                }
            ),
            "",
        )

    monkeypatch.setattr(llm.subprocess, "run", run_retry)
    assert llm.droid_complete("p", model="gemini-4-neon-xhigh", timeout_s=40).text == "first"
    assert [t for _, t in calls] == [30, 35]

    # Stale cached tool rejected -> invalidates cache, re-discovers, retries once within shared budget.
    calls.clear()
    reject_stale = True
    done = llm.droid_complete("p", model="gemini-4-neon-xhigh", timeout_s=40)
    assert (done.text, done.model) == ("healed", "gemini-4-neon")
    assert len(calls) == 3
    assert "--list-tools" in calls[1][0]
    assert [t for _, t in calls] == [40, 30, 30]
    final_argv = calls[2][0]
    assert final_argv[final_argv.index("--model") + 1] == "gemini-4-neon"
    assert final_argv[final_argv.index("--reasoning-effort") + 1] == "xhigh"
    assert final_argv[final_argv.index("--remove-tools") + 1] == (
        "Execute,Read,ToolSearch,WebSearch,linear__list_issues"
    )

    # Advancing past TTL forces a fresh --list-tools probe even without an unknown-tool error.
    calls.clear()
    now[0] += 305.0
    assert llm.droid_complete("p", model="gemini-4-neon-xhigh", timeout_s=40).text == "healed"
    assert len(calls) == 2 and "--list-tools" in calls[0][0]


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "expected"),
    [
        (1, "", "Please sign in to Factory", "auth"),
        (1, json.dumps({"is_error": True, "result": "Insufficient credits"}), "", "quota"),
        (1, "", "Invalid model: claude-opus-9-9", "model_unavailable"),
        (1, "", "Input exceeds context window limit", "prompt_too_long"),
        (0, "not json", "", "bad_output"),
        (0, json.dumps({"is_error": False, "result": "   "}), "", "bad_output"),
    ],
)
def test_droid_complete_classifies_errors(
    monkeypatch: pytest.MonkeyPatch, code: int, stdout: str, stderr: str, expected: str
) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run)
    with pytest.raises(llm.LLMError) as caught:
        llm.droid_complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (caught.value.reason, caught.value.transport) == (expected, llm.FACTORY_TRANSPORT)
    assert PRIVATE_PROMPT not in str(caught.value)

    monkeypatch.setattr(llm, "droid_binary", lambda: None)
    with pytest.raises(llm.LLMError) as missing:
        llm.droid_complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (missing.value.reason, missing.value.transport) == ("no_cli", llm.FACTORY_TRANSPORT)


def test_default_claude_uses_claude_cli_first_and_falls_back_to_factory_droid_for_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    claude_quota = False

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        calls.append(argv)
        if argv[0] == "/bin/droid":
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"is_error": False, "result": "via-droid", "usage": {}}),
                "",
            )
        if claude_quota:
            return subprocess.CompletedProcess(argv, 1, "", "You've hit your usage limit")
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"type": "result", "result": "via-claude"}) + "\n",
            "",
        )

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run)
    text_done = llm.complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (text_done.text, text_done.transport) == ("via-claude", llm.TRANSPORT)
    assert calls == [["/bin/claude", *calls[0][1:]]]

    pdf_done = llm.complete(PRIVATE_PROMPT, model=CLAUDE, documents=[b"%PDF-1.4 x"])
    assert (pdf_done.text, pdf_done.transport) == ("via-claude", llm.TRANSPORT)
    assert calls[-1][0] == "/bin/claude"

    # When claude -p hits quota, text calls fall back to Factory droid, while PDFs stay on claude -p.
    claude_quota = True
    calls.clear()
    droid_done = llm.complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (droid_done.text, droid_done.transport, droid_done.primary_error) == (
        "via-droid",
        llm.FACTORY_TRANSPORT,
        f"{llm.TRANSPORT}:quota",
    )
    assert [c[0] for c in calls] == ["/bin/claude", "/bin/droid"]

    calls.clear()
    with pytest.raises(llm.LLMError) as pdf_err:
        llm.complete(PRIVATE_PROMPT, model=CLAUDE, documents=[b"%PDF-1.4 x"])
    assert (pdf_err.value.reason, pdf_err.value.transport) == ("quota", llm.TRANSPORT)
    assert [c[0] for c in calls] == ["/bin/claude"]


def test_agy_falls_back_to_factory_gemini_before_claude_and_preserves_family_on_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str | None]] = []

    def run_agy_to_droid_gemini(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        model_arg = argv[argv.index("--model") + 1]
        effort_arg = (
            argv[argv.index("--reasoning-effort") + 1] if "--reasoning-effort" in argv else None
        )
        calls.append((argv[0], model_arg, effort_arg))
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "You have exhausted your quota")
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "is_error": False,
                    "result": "neon-via-factory",
                    "usage": {
                        "by_model": {"gemini-4-neon": {"input_tokens": 2, "output_tokens": 1}}
                    },
                }
            ),
            "",
        )

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run_agy_to_droid_gemini)
    # 1. Default fallback=True stays on Gemini via Factory before ever touching Claude.
    done = llm.complete(PRIVATE_PROMPT)
    assert (done.text, done.model, done.transport, done.fallback_from, done.primary_error) == (
        "neon-via-factory",
        "gemini-4-neon",
        llm.FACTORY_TRANSPORT,
        None,
        f"{llm.AGY_TRANSPORT}:quota",
    )
    assert calls == [("/bin/agy", llm.MODEL, None), ("/bin/droid", "gemini-4-neon", "high")]

    # 2. Unsuffixed Gemini model normalizes to -high on BOTH agy and Factory (no effort drift).
    calls.clear()
    no_cross = llm.complete(PRIVATE_PROMPT, model="gemini-4-neon", fallback=False)
    assert (no_cross.model, no_cross.transport, no_cross.fallback_from, no_cross.primary_error) == (
        "gemini-4-neon",
        llm.FACTORY_TRANSPORT,
        None,
        f"{llm.AGY_TRANSPORT}:quota",
    )
    assert calls == [("/bin/agy", llm.MODEL, None), ("/bin/droid", "gemini-4-neon", "high")]

    # 3. When both agy and Factory hit quota:
    #    - fallback=False pauses without switching families to Claude;
    #    - fallback=True skips retrying Factory for Opus and goes straight to claude -p.
    def run_both_quota(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        model_arg = argv[argv.index("--model") + 1]
        calls.append((argv[0], model_arg, None))
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "You have exhausted your quota")
        if argv[0] == "/bin/droid":
            return subprocess.CompletedProcess(argv, 1, "", "Insufficient credits")
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.subprocess, "run", run_both_quota)
    calls.clear()
    with pytest.raises(llm.LLMError) as paused:
        llm.complete(PRIVATE_PROMPT, fallback=False)
    assert (paused.value.reason, paused.value.transport, paused.value.primary_error) == (
        "quota",
        llm.FACTORY_TRANSPORT,
        f"{llm.AGY_TRANSPORT}:quota",
    )
    assert llm.deferrable(paused.value)
    assert calls == [("/bin/agy", llm.MODEL, None), ("/bin/droid", "gemini-4-neon", None)]

    calls.clear()
    recovered = llm.complete(PRIVATE_PROMPT, fallback=True)
    assert (
        recovered.text,
        recovered.model,
        recovered.transport,
        recovered.fallback_from,
        recovered.primary_error,
    ) == (
        "readout",
        CLAUDE,
        llm.TRANSPORT,
        llm.MODEL,
        f"{llm.AGY_TRANSPORT}:quota -> {llm.FACTORY_TRANSPORT}:quota",
    )
    assert calls == [
        ("/bin/agy", llm.MODEL, None),
        ("/bin/droid", "gemini-4-neon", None),
        ("/bin/claude", CLAUDE, None),
    ]

    # 4. If Factory rejects Gemini as model_unavailable (not Factory quota/auth), Claude fallback
    #    tries claude -p first, and falls back to Factory Opus if claude -p also fails.
    def run_factory_gemini_unavailable(
        argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        model_arg = argv[argv.index("--model") + 1]
        calls.append((argv[0], model_arg, None))
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "Please sign in")
        if argv[0] == "/bin/droid" and model_arg == "gemini-4-neon":
            return subprocess.CompletedProcess(argv, 1, "", "Invalid model: gemini-4-neon")
        if argv[0] == "/bin/claude":
            return subprocess.CompletedProcess(argv, 1, "", "You've hit your usage limit")
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "is_error": False,
                    "result": "opus-via-factory",
                    "usage": {"by_model": {CLAUDE: {"input_tokens": 1, "output_tokens": 1}}},
                }
            ),
            "",
        )

    monkeypatch.setattr(llm.subprocess, "run", run_factory_gemini_unavailable)
    calls.clear()
    cross = llm.complete(PRIVATE_PROMPT, fallback=True)
    assert (cross.text, cross.model, cross.transport, cross.fallback_from, cross.primary_error) == (
        "opus-via-factory",
        CLAUDE,
        llm.FACTORY_TRANSPORT,
        llm.MODEL,
        f"{llm.AGY_TRANSPORT}:auth -> {llm.FACTORY_TRANSPORT}:model_unavailable -> {llm.TRANSPORT}:quota",
    )
    assert calls == [
        ("/bin/agy", llm.MODEL, None),
        ("/bin/droid", "gemini-4-neon", None),
        ("/bin/claude", CLAUDE, None),
        ("/bin/droid", CLAUDE, None),
    ]

    # 5. Direct Claude call uses claude -p first (no Factory call when claude -p succeeds).
    calls.clear()
    monkeypatch.setattr(llm.subprocess, "run", run_both_quota)
    claude_rec = llm.complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (claude_rec.text, claude_rec.transport, claude_rec.primary_error) == (
        "readout",
        llm.TRANSPORT,
        None,
    )
    assert calls == [("/bin/claude", CLAUDE, None)]


@pytest.mark.parametrize(
    ("droid_code", "droid_out", "droid_err", "expected_droid_reason"),
    [
        (1, "", "unexpected crash", "exit_1"),
        (0, "not json", "", "bad_output"),
        (1, "", "Invalid model: gemini-4-neon", "model_unavailable"),
    ],
)
def test_broken_factory_hop_never_blocks_claude_or_breaks_eval_deferral(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    droid_code: int,
    droid_out: str,
    droid_err: str,
    expected_droid_reason: str,
) -> None:
    calls: list[tuple[str, str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        model_arg = argv[argv.index("--model") + 1]
        calls.append((argv[0], model_arg))
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", "Please sign in")
        if argv[0] == "/bin/droid":
            return subprocess.CompletedProcess(argv, droid_code, droid_out, droid_err)
        return subprocess.CompletedProcess(argv, 0, OK_OUT, "")

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run)

    # fallback=True: continues to Claude despite a broken optional Factory Gemini hop.
    done = llm.complete(PRIVATE_PROMPT, fallback=True)
    assert (done.text, done.model, done.fallback_from) == ("readout", CLAUDE, llm.MODEL)
    assert f"{llm.AGY_TRANSPORT}:auth" in (done.primary_error or "")
    assert f"{llm.FACTORY_TRANSPORT}:{expected_droid_reason}" in (done.primary_error or "")
    if expected_droid_reason != "model_unavailable":
        # Skipped retrying broken Factory for Opus.
        assert calls == [
            ("/bin/agy", llm.MODEL),
            ("/bin/droid", "gemini-4-neon"),
            ("/bin/claude", CLAUDE),
        ]

    # fallback=False: preserves agy's deferrable auth failure so evals pause & agy_recent_status sees auth_failed.
    calls.clear()
    with pytest.raises(llm.LLMError) as paused:
        llm.complete(PRIVATE_PROMPT, fallback=False)
    assert (paused.value.reason, paused.value.transport, paused.value.primary_error) == (
        "auth",
        llm.AGY_TRANSPORT,
        f"{llm.FACTORY_TRANSPORT}:{expected_droid_reason}",
    )
    assert llm.deferrable(paused.value)
    assert calls == [("/bin/agy", llm.MODEL), ("/bin/droid", "gemini-4-neon")]

    store = KernelStore.create(tmp_path / "k.db")
    try:
        llm.record(
            store, paused.value, ticker="ACME", purpose="owner_bar_grade", prompt=PRIVATE_PROMPT
        )
        assert llm.agy_recent_status(store) == "auth_failed"
    finally:
        store.close()


def test_claude_org_disabled_classifies_as_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(
        monkeypatch,
        {},
        code=1,
        out="Your organization has disabled Claude subscription access for Claude Code · Use an Anthropic API key instead",
    )
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p", model=CLAUDE)
    assert caught.value.reason == "auth"


def test_droid_only_models_route_to_factory_and_reject_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"is_error": False, "result": "astra-ok"}), ""
        )

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run)
    done = llm.complete(PRIVATE_PROMPT, model="gpt-6-astra")
    assert (done.text, done.model, done.transport) == (
        "astra-ok",
        "gpt-6-astra",
        llm.FACTORY_TRANSPORT,
    )
    assert calls == [calls[0]] and calls[0][0] == "/bin/droid"

    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PRIVATE_PROMPT, model="gpt-6-astra", documents=[b"%PDF-1.4"])
    assert (caught.value.reason, caught.value.transport) == (
        "documents_unsupported",
        llm.FACTORY_TRANSPORT,
    )


@pytest.mark.parametrize(
    "msg",
    [
        "RPC error: DEADLINE_EXCEEDED after 60s",
        "Request timed out waiting for upstream",
        "HTTP 504 Gateway Timeout",
    ],
)
def test_agy_cli_timeout_classifies_and_falls_back_to_factory_same_model(
    monkeypatch: pytest.MonkeyPatch, msg: str
) -> None:
    calls: list[tuple[str, str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        calls.append((argv[0], argv[argv.index("--model") + 1]))
        if argv[0] == "/bin/agy":
            return subprocess.CompletedProcess(argv, 1, "", msg)
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "is_error": False,
                    "result": "gemini-via-droid",
                    "usage": {
                        "by_model": {"gemini-4-neon": {"input_tokens": 5, "output_tokens": 3}}
                    },
                }
            ),
            "",
        )

    monkeypatch.setattr(llm.shutil, "which", _which_all)
    monkeypatch.setattr(llm.subprocess, "run", run)
    done = llm.complete(PRIVATE_PROMPT, model=llm.MODEL, fallback=False)
    assert (done.text, done.model, done.transport, done.fallback_from, done.primary_error) == (
        "gemini-via-droid",
        "gemini-4-neon",
        llm.FACTORY_TRANSPORT,
        None,
        f"{llm.AGY_TRANSPORT}:timeout",
    )
    assert calls == [("/bin/agy", llm.MODEL), ("/bin/droid", "gemini-4-neon")]

    def droid_timeout(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list-tools" in argv:
            return subprocess.CompletedProcess(argv, 0, _SAMPLE_DROID_TOOLS, "")
        return subprocess.CompletedProcess(argv, 1, "", msg)

    monkeypatch.setattr(llm.subprocess, "run", droid_timeout)
    with pytest.raises(llm.LLMError) as caught:
        llm.droid_complete(PRIVATE_PROMPT, model=CLAUDE)
    assert (caught.value.reason, caught.value.transport) == ("timeout", llm.FACTORY_TRANSPORT)
