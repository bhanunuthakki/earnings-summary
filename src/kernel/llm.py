"""The kernel's one LLM transport: the membership ``claude -p`` CLI. No legacy imports.

The subscription is the only automatic path. ``CLAUDE_API_KEY`` (metered billing) is read
only when the caller passes ``allow_api_key=True`` for one run and the subscription reports
quota exhaustion. ``ANTHROPIC_API_KEY`` and ``ANTHROPIC_AUTH_TOKEN`` are never inherited, so
an ambient key cannot switch a call to metered billing.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from kernel.store import KernelStore

MODEL = "claude-sonnet-5-5"  # legacy pin for purpose post_earnings_readout
TRANSPORT = "subscription_cli"
API_KEY_TRANSPORT = "api_key_cli"  # pragma: allowlist secret
API_KEY_VAR = "CLAUDE_API_KEY"  # pragma: allowlist secret
DROP_ENV: tuple[str, ...] = (
    "FMP_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    API_KEY_VAR,
)
_QUOTA = ("usage limit", "limit will reset", "weekly limit", "5-hour limit", "out of extra usage")
_AUTH = ("authentication", "oauth token", "token has expired", "invalid api key", "/login")
_AUTH += ("not logged in", "credit balance")


class LLMError(Exception):
    """A failed call. ``reason`` is a short class name; the prompt and output never appear."""

    def __init__(
        self, reason: str, *, model: str = MODEL, elapsed_ms: int = 0, transport: str = TRANSPORT
    ) -> None:
        super().__init__(reason)
        self.reason, self.model, self.elapsed_ms = reason, model, elapsed_ms
        self.transport = transport


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    transport: str = field(default=TRANSPORT)
    elapsed_ms: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


def _env(api_key: str | None = None) -> dict[str, str]:
    """Child environment: drop provider keys and an inherited base URL.

    ``ES_CLAUDE_BASE_URL`` reroutes deliberately. ``api_key`` is the one way a key reaches
    the child, as ``ANTHROPIC_API_KEY``, the name the CLI reads.
    """
    env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
    env.pop("ANTHROPIC_BASE_URL", None)
    if env.get("ES_CLAUDE_BASE_URL"):
        env["ANTHROPIC_BASE_URL"] = env["ES_CLAUDE_BASE_URL"]
    if api_key:
        env["ANTHROPIC_API_KEY"] = api_key
    return env


def _env_file() -> Path:
    """The app's external env file: ``EARNINGS_SUMMARY_ENV_FILE``, else the secrets directory."""
    configured = os.environ.get("EARNINGS_SUMMARY_ENV_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    root = os.environ.get("EARNINGS_SUMMARY_SECRETS_DIR", "").strip()
    if root:
        return Path(root).expanduser() / ".env"
    appdata = os.environ.get("APPDATA", "").strip()
    base = (
        Path(appdata) / "earnings-summary" if appdata else Path.home() / ".config/earnings-summary"
    )
    return base / "secrets" / ".env"


def api_key() -> str | None:
    """``CLAUDE_API_KEY`` from the process, else from the app env file; never logged."""
    value = os.environ.get(API_KEY_VAR, "").strip()
    if value:
        return value
    try:
        lines = _env_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        name, sep, raw = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == API_KEY_VAR:
            return raw.strip().strip("'\"") or None
    return None


def signed_in() -> bool:
    """``claude auth status``: true when the CLI holds a sign-in. No model call, no cost."""
    binary = shutil.which("claude")
    if binary is None:
        return False
    try:
        run = subprocess.run(
            [binary, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
            env=_env(),
            check=False,
        )
        payload: object = json.loads(run.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return isinstance(payload, dict) and cast("dict[str, Any]", payload).get("loggedIn") is True


def _reason(text: str, default: str) -> str:
    low = text.lower()
    if any(p in low for p in _QUOTA):
        return "quota"
    return "auth" if any(p in low for p in _AUTH) else default


def _num(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def complete(
    prompt: str, *, model: str = MODEL, timeout_s: int = 1200, allow_api_key: bool = False
) -> Completion:
    """Run one prompt through ``claude -p`` on the subscription.

    With ``allow_api_key`` (the owner's per-run permission), a ``quota`` failure retries once
    on ``CLAUDE_API_KEY``. A missing key fails as ``quota_no_api_key``.
    """
    try:
        return _run(prompt, model=model, timeout_s=timeout_s, key=None)
    except LLMError as error:
        if error.reason != "quota" or not allow_api_key:
            raise
    key = api_key()
    if key is None:
        raise LLMError("quota_no_api_key", model=model, transport=API_KEY_TRANSPORT)
    return _run(prompt, model=model, timeout_s=timeout_s, key=key)


def _run(prompt: str, *, model: str, timeout_s: int, key: str | None) -> Completion:
    """One ``claude -p`` call (prompt on stdin, JSON envelope on stdout)."""
    transport = API_KEY_TRANSPORT if key else TRANSPORT
    binary = shutil.which("claude")
    if binary is None:
        raise LLMError("no_cli", model=model, transport=transport)
    argv = [binary, "-p", "--model", model, "--output-format", "json"]
    argv += ["--no-session-persistence", "--safe-mode", "--tools", ""]
    start = time.monotonic()

    def fail(reason: str) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        return LLMError(reason, model=model, elapsed_ms=elapsed, transport=transport)

    with tempfile.TemporaryDirectory(prefix="kernel_llm_") as cwd:  # no project MCP servers
        try:
            run = subprocess.run(
                argv,
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                cwd=cwd,
                env=_env(key),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise fail("timeout") from None
        except OSError:
            raise fail("spawn") from None
    elapsed_ms = int((time.monotonic() - start) * 1000)
    try:
        payload = json.loads(run.stdout)
    except ValueError:
        payload = None
    body = cast("dict[str, Any]", payload) if isinstance(payload, dict) else {}
    result = body.get("result")
    if run.returncode != 0 or body.get("is_error"):
        seen = (result if isinstance(result, str) else "") + run.stderr
        raise fail(_reason(seen, f"exit_{run.returncode}" if run.returncode else "bad_output"))
    if not isinstance(result, str) or not result.strip():
        raise fail("bad_output")
    usage = body.get("usage")
    tokens = cast("dict[str, Any]", usage) if isinstance(usage, dict) else {}
    cost = body.get("total_cost_usd")
    cost_usd = (
        float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    )
    return Completion(
        result.strip(),
        model,
        transport=transport,
        elapsed_ms=elapsed_ms,
        input_tokens=_num(tokens.get("input_tokens")),
        output_tokens=_num(tokens.get("output_tokens")),
        cost_usd=cost_usd,
    )


def record(
    store: KernelStore, outcome: Completion | LLMError, *, ticker: str, purpose: str, prompt: str
) -> None:
    """Write one ``runs`` row (job ``llm_call``). The prompt is stored as a sha256 only."""
    ok = isinstance(outcome, Completion)
    detail = {
        "ticker": ticker,
        "purpose": purpose,
        "model": outcome.model,
        "transport": outcome.transport,
        "elapsed_ms": outcome.elapsed_ms,
        "input_tokens": outcome.input_tokens if ok else None,
        "output_tokens": outcome.output_tokens if ok else None,
        "cost_usd": outcome.cost_usd if ok else None,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
    }
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {
            "job": "llm_call",
            "started_at": stamp,
            "ended_at": stamp,
            "status": "ok" if ok else "failed",
            "reason_code": None if ok else outcome.reason,
            "detail_json": json.dumps(detail),
        },
    )
    if own:
        store.commit()
