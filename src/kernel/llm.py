"""The kernel's LLM transports: Gemini through the Antigravity subscription (``agy -p``), the
membership ``claude -p`` CLI, Claude on Vertex AI, and (for a model eval run given a spend cap
only) Gemini's REST ``generateContent``. No legacy imports.

A subscription comes first. When the Claude CLI cannot answer (not installed, signed out, over
its limit, or a plan without the model) and Vertex AI is configured, the call goes there, which is
metered (owner decision 2026-12-28). When it is not configured, a plan without the model gets one
more try on ``FALLBACK_MODEL``, on the same subscription, and ``CLAUDE_API_KEY`` (metered) is read
only when the caller passes ``allow_api_key=True`` for one run and the subscription reports quota
exhaustion. No provider key is inherited by a child process, so an ambient key cannot switch a
call to metered billing.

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
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import requests

from kernel import gdrive
from kernel.store import KernelStore

# owner decision 2026-12-28: Gemini Neon default; Claude Opus judge/PDF with Vertex fallback
MODEL = "gemini-4-neon-high"
CLAUDE_MODEL = "claude-opus-5-6"  # judges Gemini's work and reads PDFs
FALLBACK_MODEL = "claude-sonnet-5-6"  # for a Claude plan without the model asked for
TRANSPORT = "subscription_cli"
API_KEY_TRANSPORT = "api_key_cli"  # pragma: allowlist secret
API_KEY_VAR = "CLAUDE_API_KEY"  # pragma: allowlist secret
DROP_ENV: tuple[str, ...] = (
    "FMP_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    API_KEY_VAR,
    "GOOGLE_APPLICATION_CREDENTIALS",
    "VERTEX_CREDENTIALS_PATH",
    "VERTEX_PROJECT_ID",
    "VERTEX_REGION",
    "VERTEX_OPUS_MODEL",
)
AGY_TRANSPORT = "antigravity_cli"
AGY_MODEL = "gemini-4-neon-high"  # agy 1.6.4 names a model with its effort
_AGY_EFFORTS = ("-low", "-medium", "-high", "-xhigh")
_NO_PROMPT = "NO_PROMPT_RECEIVED"
_AGY_ASK = (  # the prompt itself goes on stdin: Windows cuts a command line at 32,767 characters
    "Do the task given on standard input. Use no tools. Output only the answer it asks for. If "
    f"standard input is empty, output exactly {_NO_PROMPT}."
)
GEMINI_TRANSPORT = "gemini_api"
GEMINI_KEY_VAR = "GEMINI_API_KEY"  # pragma: allowlist secret
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_USD_PER_MILLION = (3.0, 15.0)  # input, output (thinking tokens are output)
GEMINI_MAX_OUTPUT = 65_536  # thinking counts here: about 33k on a large prompt at "high"
VERTEX_TRANSPORT = "vertex_ai"
VERTEX_SCOPE = ("https://www.googleapis.com/auth/cloud-platform",)
VERTEX_OPUS_USD_PER_MILLION = (4.0, 5.0, 0.20, 20.0)  # input, cache write, cache read, output
VERTEX_MAX_OUTPUT = 16_384
_CACHED = {"cache_control": {"type": "ephemeral"}}
_STATIC = re.compile(
    r"((?:\s*<(?:skill|rubric)>.*?</(?:skill|rubric)>)+)(.*)", re.DOTALL
)  # leading skill/rubric blocks only; never matches a tag injected in evidence
_QUOTA = ("usage limit", "limit will reset", "weekly limit", "5-hour limit", "out of extra usage")
_QUOTA += ("session limit", "resets ")
# A plan without the model. The CLI's exact words are not verified, so the pattern is loose.
_MODEL_UNAVAILABLE = re.compile(
    r"not (available|included|supported)\b[^.\n]{0,40}\bplan\b|requires (a )?(claude )?(pro|max)\b"
    r"|upgrade your plan|(does|do|may) not have access to|model (is )?not available"
)
_AUTH = ("authentication", "oauth token", "token has expired", "invalid api key", "/login")
_AUTH += ("not logged in", "credit balance")
_AGY_SIZE = re.compile(r"(context|token|length|size|input)\w*( window)? limit|too (long|large)")
_AGY_QUOTA = re.compile(r"quota|limit|resource.?exhausted")
_AGY_AUTH = re.compile(r"sign in|signed out|not logged in|unauthenticated")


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
    ) -> None:
        super().__init__(reason)
        self.reason, self.model, self.elapsed_ms = reason, model, elapsed_ms
        self.transport, self.fallback_from = transport, fallback_from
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
    fallback_from: str | None = None  # the model asked for, when the plan does not include it


_TO_VERTEX = {"no_cli", "auth", "quota", "model_unavailable"}
_PAUSES = {TRANSPORT: {"quota"}, AGY_TRANSPORT: {"quota", "auth", "no_cli"}}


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


def _reason(text: str, default: str) -> str:
    low = text.lower()
    if any(p in low for p in _QUOTA):
        return "quota"
    if _MODEL_UNAVAILABLE.search(low):  # first: it may also say to run /login
        return "model_unavailable"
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
    """Run one prompt: a Gemini model through ``agy -p``, a Claude model through ``claude -p``.
    ``documents`` are PDFs the model reads as pages (text and image) before the prompt. ``agy``
    takes none, so ``CLAUDE_MODEL`` reads them and ``fallback_from`` names the Gemini model."""
    if not is_gemini(model):
        return _claude(prompt, model, timeout_s, allow_api_key, documents)
    if not documents:
        return agy_complete(prompt, model=agy_model(model), timeout_s=timeout_s)
    try:
        done = _claude(prompt, CLAUDE_MODEL, timeout_s, allow_api_key, documents)
    except LLMError as error:
        error.fallback_from = model
        raise
    return replace(done, fallback_from=model)


def _claude(
    prompt: str, model: str, timeout_s: int, allow_api_key: bool, documents: Sequence[bytes]
) -> Completion:
    """``claude -p`` on the subscription, then Vertex AI when that is configured.

    Without Vertex, a plan that does not include ``model`` gets one more try on
    ``FALLBACK_MODEL``, still on the subscription; the result names the model that answered and,
    in ``fallback_from``, ``model``. With ``allow_api_key`` (the owner's per-run permission), a
    ``quota`` failure then retries once on ``CLAUDE_API_KEY``. A missing key fails as
    ``quota_no_api_key``.
    """
    try:
        return _run(prompt, model=model, timeout_s=timeout_s, key=None, documents=documents)
    except LLMError as error:
        failed = error
    if failed.reason in _TO_VERTEX and vertex_configured():
        done = vertex_complete(prompt, model=model, timeout_s=timeout_s, documents=documents)
        return done if done.model.startswith(model) else replace(done, fallback_from=model)
    if failed.reason == "model_unavailable" and model != FALLBACK_MODEL:
        try:
            done = _run(
                prompt, model=FALLBACK_MODEL, timeout_s=timeout_s, key=None, documents=documents
            )
            return replace(done, fallback_from=model)
        except LLMError as error:
            error.fallback_from = model
            failed = error
    if failed.reason != "quota" or not allow_api_key:
        raise failed
    key = api_key()
    if key is None:
        raise LLMError("quota_no_api_key", model=model, transport=API_KEY_TRANSPORT)
    return _run(prompt, model=model, timeout_s=timeout_s, key=key, documents=documents)


# The CLI drops a message's PDFs over about 19 MB in total and still answers, as if there were none
# (measured on 2.1.281: 18.7 MB arrives, 19.2 MB does not). A larger file goes in parts.
MAX_DOCUMENT_BYTES = 17_000_000


def _pdf_blocks(documents: Sequence[bytes]) -> list[dict[str, Any]]:
    return [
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


def _message(prompt: str, documents: Sequence[bytes]) -> str:
    """The CLI's stream-json input: one user message, each PDF first and then the prompt."""
    content = [*_pdf_blocks(documents), {"type": "text", "text": prompt}]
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
        _answered(body, model),
        transport=transport,
        elapsed_ms=elapsed_ms,
        input_tokens=_num(tokens.get("input_tokens")),
        output_tokens=_num(tokens.get("output_tokens")),
        cost_usd=cost_usd,
    )


def is_gemini(model: str) -> bool:
    return model.startswith("gemini-")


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
    return "quota" if _AGY_QUOTA.search(low) else default


def agy_complete(prompt: str, *, model: str = AGY_MODEL, timeout_s: int = 1200) -> Completion:
    """Run one prompt through ``agy -p`` on the Antigravity subscription. The child gets no
    provider key, so the call cannot be metered. A CLI that ignores stdin fails as
    ``prompt_not_read``: its answer would be about nothing."""
    binary = shutil.which("agy")
    if binary is None:
        raise LLMError("no_cli", model=model, transport=AGY_TRANSPORT)
    argv = [binary, "-p", _AGY_ASK, "--model", model, "--output-format", "json"]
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
        raise fail(_agy_reason(run.stdout + run.stderr, default))
    text = body.get("response")
    if not isinstance(text, str) or not text.strip():
        raise fail("bad_output")
    if text.strip() == _NO_PROMPT:
        raise fail("prompt_not_read")
    usage = body.get("usage")
    tokens = cast("dict[str, Any]", usage) if isinstance(usage, dict) else {}
    return Completion(
        text.strip(),
        model,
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


def _vertex_project() -> str | None:
    return _secret("VERTEX_PROJECT_ID") or _secret("GOOGLE_CLOUD_PROJECT")


def _vertex_credentials_path() -> Path:
    configured = _secret("VERTEX_CREDENTIALS_PATH") or _secret("GOOGLE_APPLICATION_CREDENTIALS")
    default = "~/.config/gcloud/application_default_credentials.json"
    return Path(configured or default).expanduser()


def vertex_configured() -> bool:
    """Whether a Vertex AI project and an existing credentials file are set. No call, no cost."""
    return _vertex_project() is not None and _vertex_credentials_path().is_file()


def _vertex_token(path: Path) -> str:
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    info = cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else {}
    kind = info.get("type")
    if kind == "service_account":
        source = gdrive.ServiceAccountCredentials.from_service_account_info(info, VERTEX_SCOPE)
        return source.access_token()
    if kind == "authorized_user":
        return gdrive.UserCredentials.from_authorized_user_info(info, VERTEX_SCOPE).access_token()
    raise ValueError("unsupported credentials type")


def _vertex_payload(prompt: str, documents: Sequence[bytes]) -> dict[str, Any]:
    """The request, with its reusable part cached: the PDFs, and the prompt up to its last
    ``</skill>`` or ``</rubric>`` as ``system``, or the whole prompt when it has neither."""
    content = _pdf_blocks(documents)
    if content:
        content[-1] |= _CACHED
    payload: dict[str, Any] = {
        "anthropic_version": "vertex-2023-10-16",
        "max_tokens": VERTEX_MAX_OUTPUT,
        "messages": [{"role": "user", "content": content}],
    }
    split = _STATIC.fullmatch(prompt)
    if split and (rest := split[2].strip()):
        payload["system"] = [{"type": "text", "text": split[1], **_CACHED}]
        content.append({"type": "text", "text": rest})
    else:
        content.append({"type": "text", "text": prompt, **_CACHED})
    return payload


def _vertex_usage(usage: object) -> dict[str, Any]:
    """The tokens and cost of one reply; cached input is counted as input, at its own price."""
    if not isinstance(usage, dict):
        return {}
    told = cast("dict[str, Any]", usage)
    names = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    used = [_num(told.get(name)) or 0 for name in (*names, "output_tokens")]
    cost = sum(n * usd for n, usd in zip(used, VERTEX_OPUS_USD_PER_MILLION, strict=True))
    return {
        "input_tokens": sum(used[:3]),
        "output_tokens": used[3],
        "cost_usd": round(cost / 1_000_000, 6),
    }


def vertex_complete(
    prompt: str,
    *,
    model: str = CLAUDE_MODEL,
    timeout_s: int = 1200,
    documents: Sequence[bytes] = (),
    post: Callable[..., Any] = requests.post,
) -> Completion:
    """One metered ``rawPredict`` call to Claude on Vertex AI. Its errors carry a reason code
    only, never a token or response text. A reply cut at the output limit is ``bad_output``."""
    start = time.monotonic()

    def fail(reason: str, used: Mapping[str, Any] | None = None) -> LLMError:
        elapsed = int((time.monotonic() - start) * 1000)
        return LLMError(
            reason, model=model, elapsed_ms=elapsed, transport=VERTEX_TRANSPORT, **(used or {})
        )

    if sum(map(len, documents)) > MAX_DOCUMENT_BYTES:
        raise fail("documents_too_large")
    project = _vertex_project()
    if project is None:
        raise fail("auth")
    try:
        token = _vertex_token(_vertex_credentials_path())
    except (OSError, ValueError, gdrive.DriveError):
        raise fail("auth") from None
    region = _secret("VERTEX_REGION") or "global"
    host = (
        "aiplatform.googleapis.com" if region == "global" else f"{region}-aiplatform.googleapis.com"
    )
    target = _secret("VERTEX_OPUS_MODEL") or model
    try:
        response = post(
            f"https://{host}/v1/projects/{project}/locations/{region}/publishers/anthropic/models/"
            f"{target}:rawPredict",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=_vertex_payload(prompt, documents),
            timeout=timeout_s,
        )
    except requests.Timeout:
        raise fail("timeout") from None
    except requests.RequestException as error:
        raise fail(f"transport_{type(error).__name__}") from None
    status = int(response.status_code)
    if status != 200:
        raise fail({401: "auth", 403: "auth", 429: "quota"}.get(status, f"http_{status}"))
    try:
        payload: object = response.json()
    except ValueError:
        raise fail("bad_output") from None
    body = cast("dict[str, Any]", payload) if isinstance(payload, dict) else {}
    used = _vertex_usage(body.get("usage"))
    content = body.get("content")
    blocks = cast("list[object]", content) if isinstance(content, list) else []
    told = [cast("dict[str, Any]", block) for block in blocks if isinstance(block, dict)]
    text = "".join(str(b.get("text") or "") for b in told if b.get("type") == "text").strip()
    if not text or body.get("stop_reason") == "max_tokens":
        raise fail("bad_output", used)
    named = body.get("model")
    return Completion(
        text,
        named if isinstance(named, str) and named else model,
        transport=VERTEX_TRANSPORT,
        elapsed_ms=int((time.monotonic() - start) * 1000),
        **used,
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
        "fallback_from": outcome.fallback_from,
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
