"""The kernel's LLM transports: the membership ``claude -p`` CLI, and (for the monthly
model eval's candidate only) Gemini's REST ``generateContent``. No legacy imports.

The subscription is the only automatic path for kernel work. ``CLAUDE_API_KEY`` (metered billing) is read
only when the caller passes ``allow_api_key=True`` for one run and the subscription reports
quota exhaustion. ``ANTHROPIC_API_KEY`` and ``ANTHROPIC_AUTH_TOKEN`` are never inherited, so
an ambient key cannot switch a call to metered billing.

``gemini`` is metered (the owner directed it for the monthly eval candidate, with a per-run
spend cap). ``GEMINI_API_KEY`` comes from the app env file or the process and is sent only in
the ``x-goog-api-key`` header: never in a URL, an argument or a log. Its errors carry a reason
code only (HTTP status or exception class), never response text, so nothing echoes the key.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import requests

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
GEMINI_TRANSPORT = "gemini_api"
GEMINI_KEY_VAR = "GEMINI_API_KEY"  # pragma: allowlist secret
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_USD_PER_MILLION = (3.0, 15.0)  # input, output (thinking tokens are output)
GEMINI_MAX_OUTPUT = 65_536  # thinking counts here: about 33k on a large prompt at "high"
_QUOTA = ("usage limit", "limit will reset", "weekly limit", "5-hour limit", "out of extra usage")
_AUTH = ("authentication", "oauth token", "token has expired", "invalid api key", "/login")
_AUTH += ("not logged in", "credit balance")


class LLMError(Exception):
    """A failed call. ``reason`` is a short class name; the prompt and output never appear."""

    def __init__(
        self,
        reason: str,
        *,
        model: str = MODEL,
        elapsed_ms: int = 0,
        transport: str = TRANSPORT,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason, self.model, self.elapsed_ms = reason, model, elapsed_ms
        self.transport = transport
        self.input_tokens, self.output_tokens, self.cost_usd = (
            input_tokens,
            output_tokens,
            cost_usd,
        )  # a metered call that answered nothing still cost this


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
    return _secret(API_KEY_VAR)


def gemini_key() -> str | None:
    """``GEMINI_API_KEY`` from the process, else from the app env file; never logged."""
    return _secret(GEMINI_KEY_VAR)


def _secret(name_wanted: str) -> str | None:
    value = os.environ.get(name_wanted, "").strip()
    if value:
        return value
    try:
        lines = _env_file().read_text(encoding="utf-8-sig").splitlines()  # BOM-safe
    except OSError:
        return None
    for line in lines:
        name, sep, raw = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == name_wanted:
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
    prompt: str,
    *,
    model: str = MODEL,
    timeout_s: int = 1200,
    allow_api_key: bool = False,
    documents: Sequence[bytes] = (),
) -> Completion:
    """Run one prompt through ``claude -p`` on the subscription. ``documents`` are PDFs the
    model reads as pages (text and image) before the prompt.

    With ``allow_api_key`` (the owner's per-run permission), a ``quota`` failure retries once
    on ``CLAUDE_API_KEY``. A missing key fails as ``quota_no_api_key``.
    """
    try:
        return _run(prompt, model=model, timeout_s=timeout_s, key=None, documents=documents)
    except LLMError as error:
        if error.reason != "quota" or not allow_api_key:
            raise
    key = api_key()
    if key is None:
        raise LLMError("quota_no_api_key", model=model, transport=API_KEY_TRANSPORT)
    return _run(prompt, model=model, timeout_s=timeout_s, key=key, documents=documents)


# The CLI drops a message's PDFs over about 19 MB in total and still answers, as if there were none
# (measured on 2.1.281: 18.7 MB arrives, 19.2 MB does not). A larger file goes in parts.
MAX_DOCUMENT_BYTES = 17_000_000


def _message(prompt: str, documents: Sequence[bytes]) -> str:
    """The CLI's stream-json input: one user message, each PDF first and then the prompt."""
    blocks: list[dict[str, Any]] = [
        {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": base64.b64encode(content).decode("ascii"),
            },
        }
        for content in documents
    ]
    content = [*blocks, {"type": "text", "text": prompt}]
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def _envelope(stdout: str, streamed: bool) -> object:
    """The CLI's JSON result: all of stdout, or the ``result`` line of a stream."""
    if not streamed:
        return json.loads(stdout)
    for line in reversed(stdout.split("\n")):  # JSON text may hold other line separators
        if line.startswith("{") and '"result"' in line:
            loaded: object = json.loads(line)
            if isinstance(loaded, dict) and cast("dict[str, Any]", loaded).get("type") == "result":
                return cast("object", loaded)
    return None


def _run(
    prompt: str,
    *,
    model: str,
    timeout_s: int,
    key: str | None,
    documents: Sequence[bytes] = (),
) -> Completion:
    """One ``claude -p`` call (prompt on stdin, JSON envelope on stdout; stream-json both ways
    when it carries documents)."""
    transport = API_KEY_TRANSPORT if key else TRANSPORT
    binary = shutil.which("claude")
    if binary is None:
        raise LLMError("no_cli", model=model, transport=transport)
    if sum(map(len, documents)) > MAX_DOCUMENT_BYTES:
        raise LLMError("documents_too_large", model=model, transport=transport)
    argv = [binary, "-p", "--model", model, "--output-format"]
    argv += ["stream-json", "--verbose", "--input-format", "stream-json"] if documents else ["json"]
    argv += ["--no-session-persistence", "--safe-mode", "--tools", ""]
    start = time.monotonic()

    def fail(reason: str) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        return LLMError(reason, model=model, elapsed_ms=elapsed, transport=transport)

    with tempfile.TemporaryDirectory(
        prefix="kernel_llm_", ignore_cleanup_errors=True
    ) as cwd:  # no project MCP servers
        try:
            run = subprocess.run(
                argv,
                input=_message(prompt, documents) if documents else prompt,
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
        payload = _envelope(run.stdout, bool(documents))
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


def is_gemini(model: str) -> bool:
    return model.startswith("gemini-")


def gemini_cost(input_tokens: int, output_tokens: int) -> float:
    per_in, per_out = GEMINI_USD_PER_MILLION
    return round((input_tokens * per_in + output_tokens * per_out) / 1_000_000, 6)


_GEMINI_AUTH_REASONS = frozenset(
    {
        "API_KEY_INVALID",
        "API_KEY_EXPIRED",
        "API_KEY_SERVICE_BLOCKED",
        "API_KEY_HTTP_REFERRER_BLOCKED",
        "API_KEY_IP_ADDRESS_BLOCKED",
        "API_KEY_ANDROID_APP_BLOCKED",
        "API_KEY_IOS_APP_BLOCKED",
    }
)
_GEMINI_400_STATUSES = {
    "FAILED_PRECONDITION": "http_400_precondition",
    "INVALID_ARGUMENT": "http_400_invalid_arg",
}


def _gemini_http_reason(status: int, response: Any) -> str:
    """Classify a non-200 Gemini REST reply into a fixed reason code; never echo response text."""
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "quota"
    if status != 400:
        return f"http_{status}"
    try:
        payload: object = response.json()
    except (AttributeError, ValueError):
        return "http_400"
    if not isinstance(payload, dict):
        return "http_400"
    error = cast("dict[str, Any]", payload).get("error")
    if not isinstance(error, dict):
        return "http_400"
    err = cast("dict[str, Any]", error)
    details = err.get("details")
    if isinstance(details, list):
        for item in cast("list[object]", details):
            if (
                isinstance(item, dict)
                and cast("dict[str, Any]", item).get("reason") in _GEMINI_AUTH_REASONS
            ):
                return "auth"
    rpc_status = err.get("status")
    if isinstance(rpc_status, str) and rpc_status in _GEMINI_400_STATUSES:
        return _GEMINI_400_STATUSES[rpc_status]
    return "http_400"


def gemini(
    prompt: str,
    *,
    model: str,
    key: str,
    post: Callable[..., Any] = requests.post,
    timeout_s: int = 1200,
) -> Completion:
    """One ``generateContent`` call. An empty answer fails as ``empty_answer`` with its cost."""
    start = time.monotonic()
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": GEMINI_MAX_OUTPUT,
            "thinkingConfig": {"thinkingLevel": "HIGH"},
        },
    }

    def fail(reason: str, used: tuple[int, int] | None = None) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        cost = gemini_cost(*used) if used else None
        return LLMError(reason, model=model, elapsed_ms=elapsed, transport=GEMINI_TRANSPORT,
                        input_tokens=used[0] if used else None,
                        output_tokens=used[1] if used else None, cost_usd=cost)  # fmt: skip

    try:
        response = post(
            GEMINI_URL.format(model=model),
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json=body,
            timeout=timeout_s,
        )
    except requests.Timeout:
        raise fail("timeout") from None
    except requests.RequestException as error:
        raise fail(f"transport_{type(error).__name__}") from None
    status = int(response.status_code)
    if status != 200:
        raise fail(_gemini_http_reason(status, response))
    try:
        payload: object = response.json()
    except ValueError:
        raise fail("bad_output") from None
    got = cast(dict[str, Any], payload) if isinstance(payload, dict) else {}
    usage = cast(dict[str, Any], got.get("usageMetadata") or {})
    used = (
        _num(usage.get("promptTokenCount")) or 0,
        (_num(usage.get("candidatesTokenCount")) or 0)
        + (_num(usage.get("thoughtsTokenCount")) or 0),
    )
    candidates = cast(list[dict[str, Any]], got.get("candidates") or [{}])
    parts = cast(list[dict[str, Any]], (candidates[0].get("content") or {}).get("parts") or [])
    text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise fail("empty_answer", used)
    return Completion(
        text,
        model,
        transport=GEMINI_TRANSPORT,
        elapsed_ms=int((time.monotonic() - start) * 1000),
        input_tokens=used[0],
        output_tokens=used[1],
        cost_usd=gemini_cost(*used),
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
        "input_tokens": outcome.input_tokens,
        "output_tokens": outcome.output_tokens,
        "cost_usd": outcome.cost_usd,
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
