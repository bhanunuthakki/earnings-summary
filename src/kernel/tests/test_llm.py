"""Offline tests for the kernel's CLI LLM transport."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kernel import llm
from kernel.store import KernelStore

PRIVATE_PROMPT = "PRIVATE-PROMPT-TEXT"


def _fake(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any], **kw: Any) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, **kwargs)
        if "raises" in kw:
            raise kw["raises"]
        return subprocess.CompletedProcess(argv, kw.get("code", 0), kw.get("out", ""), "")

    def which(_name: str) -> str:
        return "/bin/claude"

    monkeypatch.setattr(llm.shutil, "which", which)
    monkeypatch.setattr(llm.subprocess, "run", run)


def test_success_parses_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    envelope = {
        "result": " hello ",
        "total_cost_usd": 0.5,
        "usage": {"input_tokens": 7, "output_tokens": 3},
    }
    _fake(monkeypatch, seen, out=json.dumps(envelope))
    done = llm.complete(PRIVATE_PROMPT)
    assert (done.text, done.input_tokens, done.output_tokens, done.cost_usd) == ("hello", 7, 3, 0.5)
    assert (done.model, done.transport) == ("claude-sonnet-5-5", "subscription_cli")
    assert seen["input"] == PRIVATE_PROMPT and "-p" in seen["argv"]


def test_nonzero_exit_hides_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, code=1, out="")
    with pytest.raises(llm.LLMError) as caught:
        llm.complete(PRIVATE_PROMPT)
    assert caught.value.reason == "exit_1" and PRIVATE_PROMPT not in str(caught.value)


def test_auth_and_bad_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, out=json.dumps({"is_error": True, "result": "Please run /login"}))
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p")
    assert caught.value.reason == "auth"
    _fake(monkeypatch, {}, out="not json")
    with pytest.raises(llm.LLMError) as caught:
        llm.complete("p")
    assert caught.value.reason == "bad_output"


def test_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, {}, raises=subprocess.TimeoutExpired(["claude"], 1))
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
    llm.complete("p")
    assert "ANTHROPIC_BASE_URL" not in seen["env"]
    assert not set(llm.DROP_ENV) & set(seen["env"])
    monkeypatch.setenv("ES_CLAUDE_BASE_URL", "http://chosen")
    llm.complete("p")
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
