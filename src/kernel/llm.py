"""The kernel's LLM transports and single recorded gateway: Gemini through the Antigravity
subscription (``agy`` on stdin with ``--output-format json``), Factory CLI (``droid exec`` on
stdin with ``--output-format json`` and tools stripped), the membership ``claude -p`` CLI, and
(for a model eval run given a spend cap only) Gemini's REST ``generateContent``. No legacy
imports.

A subscription is the only automatic path for kernel work. Callers go through ``llm.call()`` (or
``llm.writer()``), which enforces the PT protected windows, routes default prompts on ``MODEL``
(``gemini-4-neon-high`` through ``agy``, falling back on deferrable/unavailable failures to the
same Gemini model on Factory ``droid`` when installed), falls back once across families to
``FALLBACK_MODEL`` (``claude-opus-5-6``) when Gemini cannot run and ``fallback=True``, and
records every attempt in ``runs``. Text Claude calls default to ``CLAUDE_TRANSPORT``
(``claude -p``, falling back on quota/auth/no_cli/unavailable-model failures to Factory
``droid exec`` when installed); PDF document
reads stay on ``claude -p``. Cross-family judges and ``modeleval`` contestants pass
``fallback=False`` (keeping same-family transport fallback while refusing cross-family switches). ``CLAUDE_API_KEY`` (metered billing) is read
only when the caller passes ``allow_api_key=True`` for one run and the Claude subscription reports
quota exhaustion. No provider key is inherited by a child process, so an ambient key cannot switch
a call to metered billing. When a Claude plan does not include the Claude model asked for, the call
is made once more on ``CLAUDE_FALLBACK_MODEL``, on the same subscription.

``gemini`` is metered (available for a model eval candidate with a per-run spend cap).
``GEMINI_API_KEY`` comes from the app env file or the process and is sent only in
the ``x-goog-api-key`` header: never in a URL, an argument or a log. Its errors carry a reason
code only (HTTP status or exception class), never response text, so nothing echoes the key.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import requests

from kernel.store import KernelStore

MODEL = "gemini-4-neon-high"  # owner decision 2026-12-28
FALLBACK_MODEL = "claude-opus-5-6"  # Claude fallback when Gemini/agy is unavailable
CLAUDE_FALLBACK_MODEL = "claude-sonnet-5-6"  # for a Claude plan without the model asked for
TRANSPORT = "subscription_cli"
FACTORY_TRANSPORT = "factory_cli"
CLAUDE_TRANSPORT = TRANSPORT  # owner decision 2027-01-01: Claude CLI > Factory CLI
API_KEY_TRANSPORT = "api_key_cli"  # pragma: allowlist secret
API_KEY_VAR = "CLAUDE_API_KEY"  # pragma: allowlist secret
DROP_ENV: tuple[str, ...] = (
    "FMP_API_KEY",
    "FACTORY_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    API_KEY_VAR,
)
AGY_TRANSPORT = "antigravity_cli"
AGY_MODEL = "gemini-4-neon-high"  # agy 1.6.4 names a model with its effort
_AGY_EFFORTS = ("-low", "-medium", "-high", "-xhigh")
_DROID_TOOLS_TTL_S = 300.0
_DROID_TOOLS_CACHE: dict[tuple[str, str, tuple[int, int] | None], tuple[float, str]] = {}
_DROID_UNKNOWN_TOOL = re.compile(r"unknown tool identifier", re.I)


def clear_droid_tools_cache() -> None:
    """Clear the per-process Factory ``droid --list-tools`` cache."""
    _DROID_TOOLS_CACHE.clear()


GEMINI_TRANSPORT = "gemini_api"
GEMINI_KEY_VAR = "GEMINI_API_KEY"  # pragma: allowlist secret
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_USD_PER_MILLION = (3.0, 15.0)  # input, output (thinking tokens are output)
GEMINI_MAX_OUTPUT = 65_536  # thinking counts here: about 33k on a large prompt at "high"
OLLAMA_TRANSPORT = "ollama_local"
OLLAMA_PREFIX = "ollama:"
OLLAMA_DEFAULT_URL = "http://127.0.0.1:11434"
OLLAMA_DEFAULT_MODEL = "qwen3.8:27b"
OLLAMA_DEFAULT_NUM_CTX = 32_768
OLLAMA_CHARS_PER_TOKEN = 2.5  # measured on lines full of figures; prose is nearer 4
_TAILNET = ipaddress.ip_network("100.64.0.0/10")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Ollama may drop the opening tag of the thinking it lets through: all before the last end is it.
_THINKING = re.compile(r".*</think>", re.DOTALL | re.IGNORECASE)
_QUOTA = ("usage limit", "limit will reset", "weekly limit", "5-hour limit", "out of extra usage")
_QUOTA += ("session limit", "resets ")
# A plan without the model. The CLI's exact words are not verified, so the pattern is loose.
_MODEL_UNAVAILABLE = re.compile(
    r"not (available|included|supported)\b[^.\n]{0,40}\bplan\b|requires (a )?(claude )?(pro|max)\b"
    r"|upgrade your plan|(does|do|may) not have access to|model (is )?not available"
)
_AUTH = ("authentication", "oauth token", "token has expired", "invalid api key", "/login")
_AUTH += ("not logged in", "credit balance", "disabled claude subscription")
_AUTH += ("use an anthropic api key",)
_AGY_SIZE = re.compile(r"(context|token|length|size|input)\w*( window)? limit|too (long|large)")
_AGY_QUOTA = re.compile(
    r"quota|resource.?exhausted|"
    r"(?:rate|usage|weekly|daily|session|hourly|5-hour|spend|request|credit)s?[\s_-]+limit|"
    r"limit\s+will\s+reset|too many requests|\b429\b"
)
_AGY_AUTH = re.compile(
    r"sign in|signed out|not logged in|unauthenticated|authentication (required|failed|timed out)"
)
_AGY_UNAVAILABLE = re.compile(
    r"model\b[^.\n]{0,40}\b(not (available|found|supported)|unavailable)|unknown model|invalid model"
)
_DROID_QUOTA = re.compile(r"insufficient credits?|out of credits?")
_CLI_TIMEOUT = re.compile(
    r"\b(?:timed?\s*out|timeout|deadline[\s_-]+exceeded|etimedout|504\b|gateway\s+timeout)\b"
)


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
        fallback_from: str | None = None,
        primary_error: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason, self.model, self.elapsed_ms = reason, model, elapsed_ms
        self.transport, self.fallback_from = transport, fallback_from
        self.primary_error = primary_error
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
    fallback_from: str | None = None  # the model(s) asked for before fallback answered
    primary_error: str | None = None  # why the earlier attempt(s) fell back


@dataclass
class SpendBudget:
    """Per-run USD cap for metered Gemini candidate calls inside ``eval run``."""

    cap_usd: float
    spent_usd: float = 0.0


def strip_fences(text: str) -> str:
    """Strip a single outer Markdown code fence (`` ```...``` ``) if present."""
    body = text.strip()
    if body.startswith("```") and "\n" in body:
        body = body.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return body


_PAUSES = {
    TRANSPORT: {"quota"},
    AGY_TRANSPORT: {"quota", "auth", "no_cli"},
    FACTORY_TRANSPORT: {"quota", "auth", "no_cli"},
}


_CLAUDE_DROID_FALLBACK = frozenset({"quota", "auth", "no_cli", "model_unavailable"})


def deferrable(error: LLMError) -> bool:
    """Whether an eval waits for its next pass instead of failing: a subscription limit, or an
    Antigravity that is signed out or not installed. A metered call never pauses an eval."""
    return error.reason in _PAUSES.get(error.transport, ())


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


def agy_signed_in() -> bool:
    """``agy models``: true when the Antigravity CLI is installed and signed in. No model call."""
    binary = shutil.which("agy")
    if binary is None:
        return False
    try:
        run = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            timeout=30,
            env=_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if run.returncode != 0 or not run.stdout.strip():
        return False
    combined = (run.stdout + "\n" + run.stderr).lower()
    return not _AGY_AUTH.search(combined)


def windows_ssh_session(
    env: Mapping[str, str] | None = None, *, os_name: str | None = None
) -> bool:
    """True under a Windows OpenSSH network logon where DPAPI / Credential Manager is locked."""
    mapping = os.environ if env is None else env
    name = os.name if os_name is None else os_name
    return name == "nt" and bool(mapping.get("SSH_CONNECTION") or mapping.get("SSH_CLIENT"))


def agy_recent_status(store: KernelStore, *, since: str | None = None) -> str | None:
    """Latest non-SSH sign-in health of ``antigravity_cli`` in ``runs`` (``'ok'``,
    ``'auth_failed'``, or ``None`` when no conclusive non-SSH run is recorded since ``since``).
    Rows recorded under a Windows SSH session (``ssh_session: true``) are skipped because
    OpenSSH key logons cannot read Windows Credential Manager (DPAPI) and must neither poison
    nor mask scheduled-task sign-in health. A later ``ok`` run on ``antigravity_cli`` clears an
    earlier ``auth`` failure; a fallback row carrying ``antigravity_cli:auth`` in
    ``primary_error`` counts as an ``auth`` failure."""
    state: str | None = None
    auth_tag = f"{AGY_TRANSPORT}:auth"
    for row in store.runs("llm_call", since=since):
        try:
            loaded: object = json.loads(str(row["detail_json"] or "{}"))
        except ValueError:
            loaded = {}
        detail = cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else {}
        if detail.get("ssh_session") is True:
            continue
        transport = str(detail.get("transport") or "")
        primary = [part.strip() for part in str(detail.get("primary_error") or "").split("->")]
        if transport == AGY_TRANSPORT:
            if row["status"] == "ok":
                state = "ok"
            elif row["reason_code"] == "auth":
                state = "auth_failed"
        elif auth_tag in primary:
            state = "auth_failed"
    return state


def _reason(text: str, default: str) -> str:
    low = text.lower()
    if any(p in low for p in _QUOTA):
        return "quota"
    if _MODEL_UNAVAILABLE.search(low):  # first: it may also say to run /login
        return "model_unavailable"
    return "auth" if any(p in low for p in _AUTH) else default


def _num(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _chain(first: str | None, second: str | None) -> str | None:
    if first and second and first != second:
        return f"{first} -> {second}"
    return first or second


def _remaining(
    deadline: float | None,
    timeout_s: int,
    *,
    start: float,
    model: str,
    transport: str,
    fallback_from: str | None = None,
    primary_error: str | None = None,
) -> int:
    """Remaining seconds in the cumulative call budget; raises ``timeout`` once exhausted."""
    if deadline is None:
        return timeout_s
    left = deadline - time.monotonic()
    if left <= 0:
        elapsed = int((time.monotonic() - start) * 1000)
        raise LLMError(
            "timeout",
            model=model,
            elapsed_ms=elapsed,
            transport=transport,
            fallback_from=fallback_from,
            primary_error=primary_error,
        )
    return min(timeout_s, max(1, math.ceil(left)))


def _claude_complete(
    prompt: str,
    *,
    model: str,
    timeout_s: int,
    allow_api_key: bool,
    documents: Sequence[bytes] = (),
    _deadline: float | None = None,
    _start: float | None = None,
    _skip_droid: bool = False,
) -> Completion:
    """Run one Claude prompt on the subscription transport: ``claude -p`` primary, falling back on
    quota/auth/no_cli/unavailable-model failures to the same model on Factory ``droid`` when
    installed (text calls only; PDF ``documents`` stay on ``claude -p``). A plan without ``model``
    gets one try on ``CLAUDE_FALLBACK_MODEL``; with ``allow_api_key``, a ``quota`` failure retries
    once on ``CLAUDE_API_KEY`` using the active model (failing closed as ``quota_no_api_key`` when
    no key is configured). All attempts share one cumulative ``timeout_s`` deadline."""
    start = time.monotonic() if _start is None else _start
    deadline = start + timeout_s if _deadline is None else _deadline
    active_model = model
    fallback_from: str | None = None
    primary_error: str | None = None
    try:
        return _run(
            prompt,
            model=model,
            timeout_s=_remaining(
                deadline, timeout_s, start=start, model=model, transport=TRANSPORT
            ),
            key=None,
            documents=documents,
        )
    except LLMError as error:
        failed = error
    if (
        not documents
        and not _skip_droid
        and failed.reason in _CLAUDE_DROID_FALLBACK
        and droid_binary() is not None
    ):
        claude_err = f"{failed.transport}:{failed.reason}"
        try:
            done = droid_complete(
                prompt,
                model=model,
                timeout_s=_remaining(
                    deadline,
                    timeout_s,
                    start=start,
                    model=model,
                    transport=FACTORY_TRANSPORT,
                    primary_error=claude_err,
                ),
            )
            return replace(done, primary_error=_chain(claude_err, done.primary_error))
        except LLMError as droid_error:
            primary_error = _chain(
                droid_error.primary_error, f"{droid_error.transport}:{droid_error.reason}"
            )
            failed.primary_error = _chain(failed.primary_error, primary_error)
    if failed.reason == "model_unavailable" and model != CLAUDE_FALLBACK_MODEL:
        primary_error = _chain(f"{failed.transport}:{failed.reason}", primary_error)
        fallback_from = model
        active_model = CLAUDE_FALLBACK_MODEL
        try:
            done = _run(
                prompt,
                model=active_model,
                timeout_s=_remaining(
                    deadline,
                    timeout_s,
                    start=start,
                    model=active_model,
                    transport=TRANSPORT,
                    fallback_from=fallback_from,
                    primary_error=primary_error,
                ),
                key=None,
                documents=documents,
            )
            return replace(done, fallback_from=fallback_from, primary_error=primary_error)
        except LLMError as error:
            error.fallback_from = fallback_from
            error.primary_error = primary_error
            failed = error
    if failed.reason != "quota" or not allow_api_key:
        raise failed
    meter_error = _chain(primary_error, f"{failed.transport}:{failed.reason}")
    key = api_key()
    if key is None:
        raise LLMError(
            "quota_no_api_key",
            model=active_model,
            elapsed_ms=int((time.monotonic() - start) * 1000),
            transport=API_KEY_TRANSPORT,
            fallback_from=fallback_from,
            primary_error=meter_error,
        )
    try:
        done = _run(
            prompt,
            model=active_model,
            timeout_s=_remaining(
                deadline,
                timeout_s,
                start=start,
                model=active_model,
                transport=API_KEY_TRANSPORT,
                fallback_from=fallback_from,
                primary_error=meter_error,
            ),
            key=key,
            documents=documents,
        )
        return replace(done, fallback_from=fallback_from, primary_error=meter_error)
    except LLMError as error:
        error.fallback_from = fallback_from
        error.primary_error = meter_error
        raise


def _gemini_complete(
    prompt: str,
    *,
    model: str,
    timeout_s: int | None = None,
    _deadline: float | None = None,
    _start: float | None = None,
    _for_cross_fallback: bool = False,
) -> Completion:
    """Run one Gemini prompt on subscription transports: primary ``agy`` CLI, falling back on
    deferrable or unavailable-model errors to the same Gemini model on Factory ``droid`` when
    installed. Normalizes effort once via ``agy_model()`` so both transports use the same effort.
    Same-family transport fallback keeps ``fallback_from=None`` and records the primary error in
    ``primary_error``. When ``agy`` failed deferrably and the optional Factory hop fails with a
    non-deferrable error, preserves deferrability so evals pause instead of failing permanently."""
    start = time.monotonic() if _start is None else _start
    budget = 1200 if timeout_s is None else timeout_s
    deadline = start + budget if _deadline is None else _deadline
    asked = agy_model(model)
    try:
        if timeout_s is None and _deadline is None:
            return agy_complete(prompt, model=asked)
        return agy_complete(
            prompt,
            model=asked,
            timeout_s=_remaining(
                deadline,
                budget,
                start=start,
                model=asked,
                transport=AGY_TRANSPORT,
            ),
        )
    except LLMError as failed:
        if not (deferrable(failed) or failed.reason in {"model_unavailable", "timeout"}):
            raise
        if droid_binary() is None:
            raise
        agy_error = failed
        primary_error = f"{failed.transport}:{failed.reason}"
    try:
        left = _remaining(
            deadline,
            budget,
            start=start,
            model=asked,
            transport=FACTORY_TRANSPORT,
            primary_error=primary_error,
        )
        done = droid_complete(prompt, model=asked, timeout_s=left)
        return replace(done, primary_error=_chain(primary_error, done.primary_error))
    except LLMError as error:
        if not _for_cross_fallback and deferrable(agy_error) and not deferrable(error):
            # Preserve agy's deferrable reason & transport (including antigravity_cli:auth for
            # agy_recent_status) while recording the Factory failure in primary_error.
            raise LLMError(
                agy_error.reason,
                model=agy_error.model,
                elapsed_ms=int((time.monotonic() - start) * 1000),
                transport=agy_error.transport,
                primary_error=_chain(error.primary_error, f"{error.transport}:{error.reason}"),
            ) from None
        error.primary_error = _chain(primary_error, error.primary_error)
        raise


def complete(
    prompt: str,
    *,
    model: str = MODEL,
    timeout_s: int = 1200,
    allow_api_key: bool = False,
    documents: Sequence[bytes] = (),
    fallback: bool = True,
) -> Completion:
    """Run one prompt on the active subscription transport. ``documents`` are PDFs the model reads
    as pages (text and image) before the prompt; since ``agy`` and ``droid`` accept text only, PDF
    reads run through ``claude -p`` on ``FALLBACK_MODEL``.

    Gemini models run through ``agy`` (prompt on stdin, ``--output-format json``), falling back on
    deferrable or unavailable-model errors to the same Gemini model on Factory ``droid`` when
    installed. When Gemini still cannot run and ``fallback=True``, the call falls back once across
    families to ``FALLBACK_MODEL`` on Claude; the result names the model that answered, the
    fallback chain in ``fallback_from``, and the primary failure reason in ``primary_error``. All
    attempts share one cumulative ``timeout_s`` deadline budget. Pass ``fallback=False`` for
    cross-family judges and model-eval contestants so a Gemini call never silently switches
    families to Claude.

    With ``allow_api_key`` (the owner's per-run permission), a Claude ``quota`` failure retries
    once on ``CLAUDE_API_KEY``. A missing key fails as ``quota_no_api_key``.
    """
    start = time.monotonic()
    deadline = start + timeout_s
    if is_gemini(model):
        if documents:
            if not fallback:
                raise LLMError("documents_unsupported", model=model, transport=AGY_TRANSPORT)
            return _claude_complete(
                prompt,
                model=FALLBACK_MODEL,
                timeout_s=timeout_s,
                allow_api_key=allow_api_key,
                documents=documents,
                _deadline=deadline,
                _start=start,
            )
        try:
            return _gemini_complete(
                prompt,
                model=model,
                timeout_s=timeout_s,
                _deadline=deadline,
                _start=start,
                _for_cross_fallback=fallback,
            )
        except LLMError as failed:
            # Once agy already failed eligibility and we attempted the optional Factory Gemini hop,
            # any Factory error (except an exhausted deadline timeout) still falls through to Claude.
            agy_failed_eligible = (
                failed.transport == FACTORY_TRANSPORT
                and failed.reason != "timeout"
                and bool(failed.primary_error)
            )
            if not fallback or not (
                agy_failed_eligible or deferrable(failed) or failed.reason == "model_unavailable"
            ):
                raise
            primary = _chain(failed.primary_error, f"{failed.transport}:{failed.reason}")
            skip_droid = (
                failed.transport == FACTORY_TRANSPORT and failed.reason != "model_unavailable"
            )
        try:
            left = _remaining(
                deadline,
                timeout_s,
                start=start,
                model=FALLBACK_MODEL,
                transport=TRANSPORT,
                fallback_from=model,
                primary_error=primary,
            )
            done = _claude_complete(
                prompt,
                model=FALLBACK_MODEL,
                timeout_s=left,
                allow_api_key=allow_api_key,
                _deadline=deadline,
                _start=start,
                _skip_droid=skip_droid,
            )
            return replace(
                done,
                fallback_from=_chain(model, done.fallback_from),
                primary_error=_chain(primary, done.primary_error),
            )
        except LLMError as error:
            error.fallback_from = _chain(model, error.fallback_from)
            error.primary_error = _chain(primary, error.primary_error)
            raise
    if is_droid_only(model):
        if documents:
            raise LLMError("documents_unsupported", model=model, transport=FACTORY_TRANSPORT)
        return droid_complete(prompt, model=model, timeout_s=timeout_s)
    return _claude_complete(
        prompt,
        model=model,
        timeout_s=timeout_s,
        allow_api_key=allow_api_key,
        documents=documents,
        _deadline=deadline,
        _start=start,
    )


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


def _answered(body: Mapping[str, Any], asked: str) -> str:
    """The model that answered, as the CLI's result names it; ``asked`` when it names none. A
    small helper model can be listed beside it: then the one asked for, else ``unknown``."""
    named = body.get("model")
    if isinstance(named, str) and named.strip():
        used = [named.strip()]
    else:
        usage = body.get("modelUsage")
        used = list(cast("dict[str, Any]", usage)) if isinstance(usage, dict) else []
    names = {name.partition("[")[0] for name in used}  # "[1m]" is a context size, not a model
    if len(names) > 1:
        names = {name for name in names if name.startswith(asked)}
    return names.pop() if len(names) == 1 else "unknown" if used else asked


def _spawn(
    argv: Sequence[str],
    sent: str,
    env: Mapping[str, str],
    timeout_s: int,
    fail: Callable[[str], LLMError],
) -> subprocess.CompletedProcess[str]:
    """Run one CLI call in an empty folder, with ``sent`` on stdin."""
    with tempfile.TemporaryDirectory(
        prefix="kernel_llm_", ignore_cleanup_errors=True
    ) as cwd:  # no project MCP servers
        try:
            return subprocess.run(
                argv,
                input=sent,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                cwd=cwd,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise fail("timeout") from None
        except OSError:
            raise fail("spawn") from None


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

    sent = _message(prompt, documents) if documents else prompt
    run = _spawn(argv, sent, _env(key), timeout_s, fail)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    try:
        payload = _envelope(run.stdout, bool(documents))
    except ValueError:
        payload = None
    body = cast("dict[str, Any]", payload) if isinstance(payload, dict) else {}
    result = body.get("result")
    if run.returncode != 0 or body.get("is_error"):
        seen = (result if isinstance(result, str) else run.stdout) + "\n" + run.stderr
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
        _answered(body, model),
        transport=transport,
        elapsed_ms=elapsed_ms,
        input_tokens=_num(tokens.get("input_tokens")),
        output_tokens=_num(tokens.get("output_tokens")),
        cost_usd=cost_usd,
    )


def is_gemini(model: str) -> bool:
    return model.startswith("gemini-")


def is_droid_only(model: str) -> bool:
    return model.startswith(("gpt-", "claude-fable-"))


def droid_binary() -> str | None:
    """Path to the Factory ``droid`` CLI on ``PATH`` (or ``%USERPROFILE%\\bin\\droid.exe`` on
    Windows when a long-lived service has not yet reloaded the user PATH)."""
    found = shutil.which("droid")
    if found is not None:
        return found
    if os.name == "nt":
        candidate = Path.home() / "bin" / "droid.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _droid_answered(body: Mapping[str, Any], asked: str) -> str:
    """Extract the model Factory actually served from ``usage.by_model`` when present."""
    usage = body.get("usage")
    if isinstance(usage, dict):
        by_model = cast("dict[str, Any]", usage).get("by_model")
        if isinstance(by_model, dict) and by_model:
            names = {str(name).partition("[")[0] for name in cast("dict[str, Any]", by_model)}
            if len(names) > 1:
                if asked in names:
                    return asked
                names = {name for name in names if name.startswith(asked)}
            return names.pop() if len(names) == 1 else "unknown"
    return _answered(body, asked)


def _droid_reason(text: str, default: str) -> str:
    low = text.lower()
    if _AGY_AUTH.search(low) or any(p in low for p in _AUTH):
        return "auth"
    if _AGY_SIZE.search(low):
        return "prompt_too_long"
    if _MODEL_UNAVAILABLE.search(low) or _AGY_UNAVAILABLE.search(low):
        return "model_unavailable"
    if _AGY_QUOTA.search(low) or _DROID_QUOTA.search(low):
        return "quota"
    return "timeout" if _CLI_TIMEOUT.search(low) else default


def _droid_model_and_effort(model: str) -> tuple[str, str | None]:
    """Map an effort-suffixed Gemini name (``gemini-4-neon-high``) to Factory ``droid``'s
    separate ``--model`` and ``--reasoning-effort`` flags."""
    if is_gemini(model):
        for suffix in _AGY_EFFORTS:
            if model.endswith(suffix):
                return model.removesuffix(suffix), suffix.lstrip("-")
    return model, None


def _droid_binary_stamp(binary: str) -> tuple[int, int] | None:
    try:
        st = os.stat(binary)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _droid_remove_tools(
    binary: str, model: str, env: Mapping[str, str], timeout_s: int
) -> tuple[str, bool]:
    """Discover currently allowed tools for ``(binary, model)`` via ``droid exec --list-tools``
    (cached per process with a short TTL and binary stat key) so all built-ins and user MCP
    tools are stripped without hardcoding rot. Fails closed (raises ``tools_unverified``) if
    discovery fails, times out, changes schema, or yields an empty allowed set."""
    key = (binary, model, _droid_binary_stamp(binary))
    now = time.monotonic()
    cached = _DROID_TOOLS_CACHE.get(key)
    if cached is not None and (now - cached[0]) < _DROID_TOOLS_TTL_S:
        return cached[1], True
    argv = [binary, "exec", "--model", model, "--list-tools", "--output-format", "json"]
    with tempfile.TemporaryDirectory(prefix="kernel_llm_", ignore_cleanup_errors=True) as cwd:
        try:
            run = subprocess.run(
                argv,
                input="",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(timeout_s, 30),
                cwd=cwd,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT) from None
    if run.returncode != 0:
        raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT)
    try:
        payload: object = json.loads(run.stdout)
    except ValueError:
        raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT) from None
    if not isinstance(payload, list):
        raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT)
    allowed: set[str] = set()
    for item in cast("list[object]", payload):
        if not isinstance(item, dict):
            raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT)
        entry = cast("dict[str, Any]", item)
        flag = entry.get("currentlyAllowed")
        if not isinstance(flag, bool):
            raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT)
        if flag:
            raw_name = entry.get("llmId") or entry.get("id")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT)
            allowed.add(raw_name.strip())
    if not allowed:
        raise LLMError("tools_unverified", model=model, transport=FACTORY_TRANSPORT)
    joined = ",".join(sorted(allowed))
    _DROID_TOOLS_CACHE[key] = (now, joined)
    return joined, False


def droid_complete(
    prompt: str, *, model: str = FALLBACK_MODEL, timeout_s: int = 1200
) -> Completion:
    """Run one prompt (delivered on stdin) through Factory ``droid exec --output-format json``.

    Hard-disables all allowed built-in and user MCP tools discovered via ``--list-tools`` (failing
    closed as ``tools_unverified`` if discovery fails or returns an unverified schema) plus
    ``--disable-builtin-skills``, runs in an empty temporary folder, and strips all ambient
    provider API keys via ``DROP_ENV``."""
    binary = droid_binary()
    if binary is None:
        raise LLMError("no_cli", model=model, transport=FACTORY_TRANSPORT)
    base_model, effort = _droid_model_and_effort(model)
    env = _env()
    start = time.monotonic()
    deadline = start + timeout_s

    def fail(reason: str) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        return LLMError(reason, model=model, elapsed_ms=elapsed, transport=FACTORY_TRANSPORT)

    def build_argv(removed: str) -> list[str]:
        cmd = [binary, "exec", "--output-format", "json", "--model", base_model]
        if effort is not None:
            cmd += ["--reasoning-effort", effort]
        cmd += ["--disable-builtin-skills", "--remove-tools", removed]
        return cmd

    cache_key = (binary, base_model, _droid_binary_stamp(binary))
    for attempt in range(2):
        try:
            removed, was_cached = _droid_remove_tools(
                binary,
                base_model,
                env,
                _remaining(
                    deadline, timeout_s, start=start, model=model, transport=FACTORY_TRANSPORT
                ),
            )
        except LLMError as error:
            if error.reason == "tools_unverified":
                raise fail("tools_unverified") from None
            raise
        argv = build_argv(removed)
        run = _spawn(
            argv,
            prompt,
            env,
            _remaining(deadline, timeout_s, start=start, model=model, transport=FACTORY_TRANSPORT),
            fail,
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)
        try:
            payload: object = json.loads(run.stdout)
        except ValueError:
            payload = None
        body = cast("dict[str, Any]", payload) if isinstance(payload, dict) else {}
        result = body.get("result")
        if run.returncode != 0 or body.get("is_error"):
            seen = (
                (result if isinstance(result, str) else "") + "\n" + run.stdout + "\n" + run.stderr
            )
            if attempt == 0 and was_cached and _DROID_UNKNOWN_TOOL.search(seen):
                _DROID_TOOLS_CACHE.pop(cache_key, None)
                continue
            default = f"exit_{run.returncode}" if run.returncode else "bad_output"
            raise fail(_droid_reason(seen, default))
        if not isinstance(result, str) or not result.strip():
            raise fail("bad_output")
        served = _droid_answered(body, base_model)
        if not served.startswith(base_model):  # Factory may route a call to another model
            raise fail("model_substituted")
        usage = body.get("usage")
        tokens = cast("dict[str, Any]", usage) if isinstance(usage, dict) else {}
        return Completion(
            result.strip(),
            served,
            transport=FACTORY_TRANSPORT,
            elapsed_ms=elapsed_ms,
            input_tokens=_num(tokens.get("input_tokens")),
            output_tokens=_num(tokens.get("output_tokens")),
        )
    raise fail("bad_output")


def agy_model(model: str) -> str:
    """Antigravity's name for a Gemini model: ``gemini-4-neon`` is ``gemini-4-neon-high``, the
    effort the REST call uses too. A name that ends in an effort is Antigravity's already."""
    return model if model.endswith(_AGY_EFFORTS) else f"{model}-high"


def _agy_reason(text: str, default: str) -> str:
    low = text.lower()
    if _AGY_AUTH.search(low):
        return "auth"
    if _AGY_SIZE.search(low):  # waiting would not help
        return "prompt_too_long"
    if _MODEL_UNAVAILABLE.search(low) or _AGY_UNAVAILABLE.search(low):
        return "model_unavailable"
    if _AGY_QUOTA.search(low):
        return "quota"
    return "timeout" if _CLI_TIMEOUT.search(low) else default


def _agy_error_text(body: Mapping[str, Any], stdout: str, stderr: str) -> str:
    """Extract error text from an ``agy`` JSON envelope (including nested dict ``error``) plus
    ``stderr``; when the envelope yields no error text, include raw ``stdout`` too."""
    body_parts: list[str] = []
    err_obj: object = body.get("error")
    if isinstance(err_obj, dict):
        err_map = cast("dict[str, Any]", err_obj)
        for key in ("status", "message", "code"):
            val: object = err_map.get(key)
            if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
                body_parts.append(str(val))
    elif isinstance(err_obj, str) and err_obj:
        body_parts.append(err_obj)
    for key in ("status", "message", "response", "code"):
        field_val: object = body.get(key)
        if isinstance(field_val, (str, int)) and not isinstance(field_val, bool) and str(field_val):
            body_parts.append(str(field_val))
    if not body_parts and stdout:
        body_parts.append(stdout)
    if stderr:
        body_parts.append(stderr)
    return "\n".join(body_parts)


def agy_complete(prompt: str, *, model: str = AGY_MODEL, timeout_s: int = 1200) -> Completion:
    """Run one prompt (delivered on stdin) through ``agy --output-format json`` on the Antigravity
    subscription. Passing ``-p <arg>`` causes ``agy`` to ignore stdin, so the prompt goes on stdin
    only (matching ``fleetllm.agy_cli`` and avoiding Windows' 32,767-char command-line limit). The
    child gets no provider key, so the call cannot be metered."""
    binary = shutil.which("agy")
    if binary is None:
        raise LLMError("no_cli", model=model, transport=AGY_TRANSPORT)
    argv = [binary, "--model", model, "--output-format", "json"]
    argv += ["--disable-slash-commands", "--no-server", "--sandbox"]
    argv += ["--print-timeout", f"{timeout_s}s"]  # its own stop, should it outlive the kill
    start = time.monotonic()

    def fail(reason: str) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        return LLMError(reason, model=model, elapsed_ms=elapsed, transport=AGY_TRANSPORT)

    run = _spawn(argv, prompt, _env(), timeout_s, fail)
    try:
        payload: object = json.loads(run.stdout)
    except ValueError:
        payload = None
    body = cast("dict[str, Any]", payload) if isinstance(payload, dict) else {}
    if run.returncode != 0 or body.get("status") != "SUCCESS":
        default = f"exit_{run.returncode}" if run.returncode else "bad_output"
        raise fail(_agy_reason(_agy_error_text(body, run.stdout, run.stderr), default))
    text = body.get("response")
    if not isinstance(text, str) or not text.strip():
        raise fail("bad_output")
    usage = body.get("usage")
    tokens = cast("dict[str, Any]", usage) if isinstance(usage, dict) else {}
    return Completion(
        text.strip(),
        _answered(body, model),
        transport=AGY_TRANSPORT,
        elapsed_ms=int((time.monotonic() - start) * 1000),
        input_tokens=_num(tokens.get("input_tokens")),
        output_tokens=_num(tokens.get("output_tokens")),
    )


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
    """Classify a non-200 Gemini REST reply into a fixed reason code; never echo response text. A
    429 is ``http_429``, often a limit per minute: ``quota`` is a subscription's limit only."""
    if status in (401, 403):
        return "auth"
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


def is_ollama(model: str) -> bool:
    """Whether ``model`` addresses a local Ollama model (``ollama:<tag>``)."""
    return model.startswith(OLLAMA_PREFIX)


def ollama_model(model: str) -> str:
    """Strip the ``ollama:`` transport prefix to get the Ollama model tag."""
    return model.removeprefix(OLLAMA_PREFIX)


def ollama_url(override: str | None = None) -> str:
    """Configured Ollama base URL (``ES_OLLAMA_URL`` or local loopback default)."""
    raw = (override or os.environ.get("ES_OLLAMA_URL") or OLLAMA_DEFAULT_URL).strip()
    return (raw or OLLAMA_DEFAULT_URL).rstrip("/")


def is_own_network(url: str) -> bool:
    """Whether ``url`` is this machine or an address of the owner's Tailscale network, the only
    places the local model is reached at (owner, 2026-12-31)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"}:
        return False
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host) in _TAILNET
    except ValueError:
        return False  # a name can be pointed anywhere


def ollama_complete(
    prompt: str,
    *,
    model: str = OLLAMA_DEFAULT_MODEL,
    base_url: str | None = None,
    num_ctx: int = OLLAMA_DEFAULT_NUM_CTX,
    think: bool = True,
    post: Callable[..., Any] = requests.post,
    timeout_s: int = 1200,  # a full window takes this Mac eight minutes just to read
) -> Completion:
    """Run one prompt against Ollama ``/api/chat`` on the owner's own network; any other address is
    refused. Ollama drops the start of a prompt that does not fit, so one that may not is refused
    too, and so is an answer cut off at the end. Thinking is on: it is how the model was tested."""
    tag = ollama_model(model)
    recorded_model = model if is_ollama(model) else f"{OLLAMA_PREFIX}{tag}"
    root = ollama_url(base_url)
    start = time.monotonic()

    def fail(reason: str) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        return LLMError(
            reason, model=recorded_model, elapsed_ms=elapsed, transport=OLLAMA_TRANSPORT
        )

    if not is_own_network(root):
        raise fail("not_own_network")
    if len(prompt) > OLLAMA_CHARS_PER_TOKEN * num_ctx:
        raise fail("prompt_too_long")
    body: dict[str, Any] = {
        "model": tag,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": think,
        "options": {"num_ctx": num_ctx},
    }
    try:
        response = post(f"{root}/api/chat", json=body, timeout=timeout_s, allow_redirects=False)
    except requests.Timeout:
        raise fail("timeout") from None
    except requests.ConnectionError:
        raise fail("ollama_unreachable") from None
    except requests.RequestException as error:
        raise fail(f"transport_{type(error).__name__}") from None
    status = int(response.status_code)
    if status == 404:
        raise fail("model_not_found")
    if status != 200:
        raise fail(f"http_{status}")
    try:
        payload: object = response.json()
    except ValueError:
        raise fail("bad_output") from None
    if not isinstance(payload, dict):
        raise fail("bad_output")
    got = cast("dict[str, Any]", payload)
    if got.get("done_reason") == "length":
        raise fail("answer_cut_off")
    message = got.get("message")
    raw_content = (
        cast("dict[str, Any]", message).get("content") if isinstance(message, dict) else None
    )
    if not isinstance(raw_content, str):
        raise fail("bad_output")
    cleaned = _THINKING.sub("", raw_content, count=1).strip()
    if not cleaned:
        raise fail("empty_answer")
    return Completion(
        cleaned,
        recorded_model,
        transport=OLLAMA_TRANSPORT,
        elapsed_ms=int((time.monotonic() - start) * 1000),
        input_tokens=_num(got.get("prompt_eval_count")),
        output_tokens=_num(got.get("eval_count")),
        cost_usd=0.0,
    )


def record(
    store: KernelStore,
    outcome: Completion | LLMError,
    *,
    ticker: str,
    purpose: str,
    prompt: str,
    lane: str | None = None,
    instruction_sha256: str | None = None,
) -> None:
    """Write one ``runs`` row (job ``llm_call``). The prompt is stored as a sha256 only."""
    from kernel import harness

    ok = isinstance(outcome, Completion)
    sha = instruction_sha256 if instruction_sha256 is not None else harness.instruction_sha(purpose)
    detail: dict[str, Any] = {
        "ticker": ticker,
        "purpose": purpose,
        "model": outcome.model,
        "fallback_from": outcome.fallback_from,
        "primary_error": outcome.primary_error,
        "transport": outcome.transport,
        "elapsed_ms": outcome.elapsed_ms,
        "input_tokens": outcome.input_tokens,
        "output_tokens": outcome.output_tokens,
        "cost_usd": outcome.cost_usd,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
    }
    if sha is not None:
        detail["instruction_sha256"] = sha
    if lane is not None:
        detail["lane"] = lane
    if windows_ssh_session():
        detail["ssh_session"] = True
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


def call(
    store: KernelStore,
    prompt: str,
    *,
    ticker: str,
    purpose: str,
    model: str | None = None,
    fallback: bool = True,
    allow_api_key: bool = False,
    documents: Sequence[bytes] = (),
    spend_budget: SpendBudget | None = None,
    check_protected: bool = True,
    allow_eval_evening: bool = False,
    instruction_sha256: str | None = None,
) -> Completion:
    """Single recorded LLM gateway: enforces PT protected windows, routes subscription or capped
    metered-eval calls, controls cross-family fallback, and writes one ``llm_call`` row.
    ``harness.route`` names the model when ``model`` is not given. A private purpose is answered
    by the local model alone, whatever ``model`` says."""
    from kernel import harness, roster

    if purpose not in harness.ROUTES:
        raise ValueError(f"no such purpose: {purpose}; name it in harness.ROUTES first")
    set_to = harness.route(store, purpose)
    if set_to.group in harness.COMPANY_WORK and purpose != "ask":  # a question is the owner's own
        roster.require(store, ticker, roster.MODEL)
    lane = set_to.lane
    if model is None or (lane == harness.PRIVATE and not is_ollama(model)):
        model = set_to.model
    if check_protected and not is_ollama(model):
        from kernel import loop

        if loop.in_protected_window(allow_eval_evening=allow_eval_evening):
            blocked = LLMError(
                "protected_window",
                model=model,
                transport=(
                    AGY_TRANSPORT
                    if is_gemini(model)
                    else FACTORY_TRANSPORT
                    if is_droid_only(model)
                    else CLAUDE_TRANSPORT
                ),
            )
            record(
                store,
                blocked,
                ticker=ticker,
                purpose=purpose,
                prompt=prompt,
                lane=lane,
                instruction_sha256=instruction_sha256,
            )
            raise blocked

    def dispatch() -> Completion:
        if is_ollama(model):
            if documents:
                raise LLMError("documents_unsupported", model=model, transport=OLLAMA_TRANSPORT)
            return ollama_complete(prompt, model=model)
        if is_gemini(model) and spend_budget is not None and model != agy_model(model):
            if spend_budget.spent_usd >= spend_budget.cap_usd:
                raise LLMError("spend_cap", model=model, transport=GEMINI_TRANSPORT)
            key = gemini_key()
            if key is None:
                raise LLMError("no_gemini_key", model=model, transport=GEMINI_TRANSPORT)
            try:
                got = gemini(prompt, model=model, key=key)
            except LLMError as error:
                spend_budget.spent_usd += error.cost_usd or 0.0
                raise
            spend_budget.spent_usd += got.cost_usd or 0.0
            return got
        if is_gemini(model) and not fallback:
            if documents:
                raise LLMError("documents_unsupported", model=model, transport=AGY_TRANSPORT)
            return _gemini_complete(prompt, model=model)
        extra: dict[str, Any] = {}
        if allow_api_key:
            extra["allow_api_key"] = True
        if documents:
            extra["documents"] = documents
        return complete(prompt, model=model, **extra)

    try:
        done = dispatch()
    except LLMError as error:
        record(
            store,
            error,
            ticker=ticker,
            purpose=purpose,
            prompt=prompt,
            lane=lane,
            instruction_sha256=instruction_sha256,
        )
        raise
    record(
        store,
        done,
        ticker=ticker,
        purpose=purpose,
        prompt=prompt,
        lane=lane,
        instruction_sha256=instruction_sha256,
    )
    return done


def writer(
    store: KernelStore,
    purpose: str,
    *,
    model: str | None = None,
    fallback: bool = True,
    allow_api_key: bool = False,
    check_protected: bool = True,
    allow_eval_evening: bool = False,
) -> Callable[..., str]:
    """Return a recorded Markdown writer ``(prompt, ticker, documents=()) -> artifacts.Written``."""
    from kernel import artifacts

    def write(prompt: str, ticker: str, documents: Sequence[bytes] = ()) -> str:
        done = call(
            store,
            prompt,
            ticker=ticker,
            purpose=purpose,
            model=model,
            fallback=fallback,
            allow_api_key=allow_api_key,
            documents=documents,
            check_protected=check_protected,
            allow_eval_evening=allow_eval_evening,
        )
        return artifacts.Written(strip_fences(done.text), done.model)

    return write
