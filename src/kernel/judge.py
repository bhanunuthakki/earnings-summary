"""What the evals share: which model judges, how packets stay blind, how JSON replies are read
and retried, and the ``runs`` row that keeps each result. ``directives/model_policy.md`` owns
the judge rules.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, TypeGuard, cast

from kernel import llm
from kernel.store import KernelStore

QUEUED = "queued"
PASS_MARK = 4.0  # of 5: the mark each dimension of a grade needs on the earlier 1-5 rubrics
FACET_FLOOR = 0.5  # of 1: no weight can offset a facet below it
FACET_STEP = 0.25
WEIGHTED_RUBRIC = 2  # ``rubric_version`` of a grade on weighted 0-1 facets; 1-5 grades have none
SEVERITIES = ("P0", "P1", "P2")
FACET_RE = re.compile(r"^## Facet: (\w+) \[weight: ([0-9.]+)\]", re.MULTILINE)
THRESHOLD_RE = re.compile(r"^Pass threshold:\s*([0-9.]+)", re.MULTILINE)
CITE_RE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")
# A model ID that states its version; an alias ("opus") can mean any model.
FULL_MODEL_ID_RE = re.compile(
    r"claude-[a-z]+-\d+(?:-\d+)*|gemini-\d+(?:\.\d+)*(?:-[a-z0-9.]+)*"
    r"|gpt-\d+(?:\.\d+)*(?:-[a-z0-9.]+)*|o\d+(?:-[a-z0-9.]+)*"
    r"|ollama:[a-z0-9._-]+(?::[a-z0-9._-]+)*"
)
_MODEL_LINE_RE = re.compile(
    r"^(?:written[ \t]+by|authored[ \t]+by|model|generated[ \t]+by)[ \t]*[:\-].*$",
    re.IGNORECASE | re.MULTILINE,
)
_MODEL_ID_ANY_RE = re.compile(
    r"\b(?:claude-[a-z]+-\d[a-z0-9.-]*|gemini-\d[a-z0-9.-]*|gpt-\d[a-z0-9.-]*|"
    r"ollama:[a-z0-9._-]+(?::[a-z0-9._-]+)*|"
    r"(?:qwen|llama|gemma|deepseek|mistral|phi)\d*(?:\.\d+)?[:\-][a-z0-9._-]+|"
    r"gemini\s+\d+(?:\.\d+)?\s+[a-z]+|"
    r"(?:claude\s+)?(?:opus|sonnet|haiku|fable)\s+\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)

JUDGES = {"gemini": llm.AGY_MODEL, "claude": llm.FALLBACK_MODEL}  # families the kernel can call
ORDER = ("gemini", "claude", "codex")  # the fleet's order, when no policy file gives one
DISABLED = ("codex",)
CROSS, NO_THIRD, PINNED_SAME, UNKNOWN_AUTHOR = (
    "cross_family",
    "same_family_no_third_backend",
    "same_family_pinned",
    "unknown_author",
)

Ask = Callable[[str], str | llm.Completion]


class BlindnessError(ValueError):
    """Raised when a judge packet leaks a judge or author model identifier."""

    def __init__(self, leaks: Sequence[str]) -> None:
        self.leaks = tuple(leaks)
        super().__init__(f"packet leaks model identifier(s): {', '.join(self.leaks[:5])}")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def weighted_rubric(path: Path) -> tuple[str, float, dict[str, float]]:
    """A weighted rubric's text, its pass threshold, and its ``{facet: weight}`` map."""
    text = path.read_text("utf-8")
    found = THRESHOLD_RE.search(text)
    if found is None:
        raise ValueError(f"{path.name}: missing Pass threshold")
    weights = {k: float(w) for k, w in FACET_RE.findall(text)}
    if not weights or abs(sum(weights.values()) - 1.0) > 1e-6:
        raise ValueError(f"{path.name}: facet weights must sum to 1.0")
    return text, float(found.group(1)), weights


def is_number(value: object) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


class Judge(NamedTuple):
    model: str
    family: str
    independence: str  # CROSS, NO_THIRD, PINNED_SAME or UNKNOWN_AUTHOR

    def detail(self, answered: str | None = None) -> dict[str, str]:
        """What a stored result says about its judge. ``answered`` is the model that judged: when
        it is the plan's fallback, ``judge_fallback_from`` is the one asked for."""
        said = {
            "judge": answered or self.model,
            "judge_family": self.family,
            "judge_independence": self.independence,
        }
        return said if said["judge"] == self.model else said | {"judge_fallback_from": self.model}


def family(model: str) -> str:
    """Underlying model family (``claude``, ``gemini``, ``codex``, ``qwen``, ``llama``, etc.).

    Strips transport/provider prefixes (``ollama:``, ``provider/``) so distinct local model
    families remain independent rather than collapsing under the transport name.
    """
    raw = llm.ollama_model(model) if llm.is_ollama(model) else model
    name = raw.strip().rpartition("/")[2].lower()
    if re.match(r"gpt|codex|o\d", name):
        return "codex"
    head = re.split(r"[:\-]", name, maxsplit=1)[0]
    alpha = re.match(r"[a-z]+", head)
    return alpha.group(0) if alpha else head


def canonical_id(name: str) -> str:
    """A model ID without provider prefix, context bracket, or 8-digit date suffix."""
    bare = name.strip().lower().rpartition("/")[2]
    return re.sub(r"-\d{8}$", "", re.sub(r"\[[^\]]*\]$", "", bare))


def full_model_id(name: str) -> bool:
    """Whether ``name`` is a versioned model ID rather than a bare alias."""
    return FULL_MODEL_ID_RE.fullmatch(canonical_id(name)) is not None


def same_family(judge_model: str, authors: Sequence[str]) -> bool:
    """Whether ``judge_model`` shares a model family with any model in ``authors``."""
    return family(judge_model) in {family(name) for name in authors if name}


def model_markers(name: str) -> set[str]:
    """Canonical model ID plus common prose spellings (e.g. ``opus 5.6``, ``gemini 4 neon``)."""
    base = canonical_id(name)
    if not base:
        return set()
    out = {base}
    if m := re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)", base):
        out.add(f"{m[1]} {m[2]}.{m[3]}")
        out.add(f"claude {m[1]} {m[2]}.{m[3]}")
    if m := re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-([a-z]+)(?:-[a-z]+)?", base):
        out.add(f"gemini {m[1]} {m[2]}")
    if llm.is_ollama(base):
        tag = llm.ollama_model(base)
        if tag:
            out.add(tag)
    return out


def strip_models(text: str, extra_models: Iterable[str] = ()) -> str:
    """Redact model attribution lines and model identifiers so a packet stays strictly blind."""
    cleaned = _MODEL_LINE_RE.sub("", text)
    cleaned = _MODEL_ID_ANY_RE.sub("[redacted-model]", cleaned)
    markers = {
        marker
        for name in extra_models
        if name
        for marker in model_markers(name)
        if len(marker) >= 4
    }
    for marker in sorted(markers, key=len, reverse=True):
        cleaned = re.sub(re.escape(marker), "[redacted-model]", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def blind_leaks(text: str, models: Sequence[str] = (), *, scan_any: bool = True) -> list[str]:
    """Any judge/author (and optionally fleet-wide) model identifiers still visible in ``text``."""
    lower = text.lower()
    found: list[str] = []
    for name in models:
        for marker in sorted(model_markers(name)):
            if len(marker) >= 4 and marker in lower:
                found.append(marker)
    if scan_any:
        for match in _MODEL_ID_ANY_RE.findall(text):
            found.append(match.lower())
    else:
        for line in _MODEL_LINE_RE.findall(text):
            for match in _MODEL_ID_ANY_RE.findall(line):
                found.append(match.lower())
    return list(dict.fromkeys(found))


def assert_blind(text: str, models: Sequence[str] = (), *, scan_any: bool = True) -> None:
    """Raise ``BlindnessError`` if ``text`` exposes any disallowed model identifier."""
    if leaks := blind_leaks(text, models, scan_any=scan_any):
        raise BlindnessError(leaks)


def _routing(path: Path | None) -> tuple[list[str], set[str]]:
    """The fleet policy's provider order and the backends it disables. An absent or unreadable
    policy, or one without these lists, gives the built-in ones."""
    home = os.environ.get("AGENT_INSTRUCTIONS_HOME", "").strip()
    if path is None and home:
        path = Path(home).expanduser() / "config" / "llm_routing_policy.json"
    try:
        loaded: object = json.loads(path.read_text("utf-8")) if path else {}
    except (OSError, ValueError):
        loaded = {}
    policy = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    first, disabled = policy.get("preferred_provider_order"), policy.get("disabled_backends")
    order = [str(f) for f in cast(list[object], first)] if isinstance(first, list) else []
    off = cast(list[object], disabled) if isinstance(disabled, list) else DISABLED
    return list(dict.fromkeys([*order, *ORDER])), {str(f) for f in off}


def judge_model_for(
    contestants: Sequence[str], *, pinned: str | None = None, policy_path: Path | None = None
) -> Judge:
    """The judge of what ``contestants`` wrote: ``pinned`` when given, else the first enabled
    family in the fleet's order that wrote none of it. The kernel has no Codex transport, so a
    contest of Claude against Gemini has no independent judge. The first contestant's family
    then judges, and the result says so: in a model comparison that is the incumbent's, whose
    bias can only delay a switch."""
    wrote = [family(m) for m in contestants]
    if pinned:
        model = llm.agy_model(pinned) if llm.is_gemini(pinned) else pinned
        return Judge(model, family(model), PINNED_SAME if family(model) in wrote else CROSS)
    order, off = _routing(policy_path)
    usable = [f for f in order if f in JUDGES and f not in off] or ["claude"]
    for name in usable:
        if name not in wrote:
            return Judge(JUDGES[name], name, CROSS)
    name = next((f for f in wrote if f in usable), usable[0])
    return Judge(JUDGES[name], name, NO_THIRD)


def parse_json(text: str) -> dict[str, Any] | None:
    """The one JSON object in a reply, with or without a code fence or prose around it."""
    body = text.strip()
    if body.startswith("```"):
        body = body[3:].rsplit("```", 1)[0]
    start, end = body.find("{"), body.rfind("}")
    try:
        loaded: object = json.loads(body[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        return None
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else None


def validate_scores(
    raw: object,
    dimensions: Sequence[str],
    *,
    lo: float = 1.0,
    hi: float = 5.0,
    step: float = 0.5,
) -> tuple[dict[str, float], list[str]]:
    """Validate dimension scores in ``[lo, hi]``, each a multiple of ``step``."""
    scores = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    faults: list[str] = []
    parsed: dict[str, float] = {}
    for name in dimensions:
        val = scores.get(name)
        if not is_number(val) or not lo <= float(val) <= hi:
            faults.append(f"scores.{name} is not a number from {lo:g} to {hi:g}")
        elif abs(float(val) / step - round(float(val) / step)) > 1e-9:
            faults.append(f"scores.{name} must be in {step:g} increments")
        else:
            parsed[name] = float(val)
    for k in scores:
        if k not in dimensions:
            faults.append(f"scores.{k} is not a dimension of the rubric")
    return ({} if faults else parsed), faults


def validate_facets(raw: object, facets: Sequence[str]) -> tuple[dict[str, float], list[str]]:
    """Validate the 0-1 facet scores of a weighted rubric."""
    return validate_scores(raw, facets, lo=0.0, hi=1.0, step=FACET_STEP)


def weighted_score(scores: Mapping[str, float], weights: Mapping[str, float]) -> float:
    """Rounded, so that a sum of binary fractions cannot miss the pass threshold."""
    return round(sum(scores[k] * weights[k] for k in weights), 4)


def is_weighted(detail: Mapping[str, Any]) -> bool:
    """Whether a stored grade is on weighted 0-1 facets, not the earlier 1-5 dimensions."""
    if "weighted_score" not in detail and "rubric_version" not in detail:
        return False
    scores = cast(Mapping[str, float], detail.get("scores") or {})
    return max(scores.values(), default=0.0) <= 1.0


def score_faults(detail: Mapping[str, Any]) -> list[str]:
    """Why the scores of a grade do not pass, on the scale the grade was made with."""
    scores = cast(Mapping[str, float], detail.get("scores") or {})
    if not is_weighted(detail):
        return [
            f"{k} scored {v:g}, below {PASS_MARK:g}" for k, v in scores.items() if v < PASS_MARK
        ]
    total, threshold = detail.get("weighted_score"), detail.get("pass_threshold")
    if not scores or not is_number(total) or not is_number(threshold):
        return ["it has no weighted score"]
    faults = [f"the weighted score is {total:g}, below {threshold:g}"] if total < threshold else []
    return faults + [
        f"{k} scored {v:g}, below the floor of {FACET_FLOOR:g}"
        for k, v in scores.items()
        if v < FACET_FLOOR
    ]


def record(store: KernelStore, row: Mapping[str, Any], detail: Mapping[str, Any]) -> int:
    """Write one eval result as a ``runs`` row, committed unless the caller has a transaction.
    ``row`` gives the job and status where the caller writes them: a test finds job names there."""
    stamp = utc_now()
    own = not store.in_transaction
    if own:
        store.begin()
    run_id = store.insert_one(
        "runs",
        {"started_at": stamp, "ended_at": stamp}
        | dict(row)
        | {"detail_json": json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str)},
    )
    if own:
        store.commit()
    return run_id


def queue(
    store: KernelStore, job: str, error: llm.LLMError, detail: Mapping[str, Any]
) -> dict[str, Any]:
    """Record an eval that stopped at a pause (``llm.deferrable``) as a ``queued`` run."""
    result = dict(detail) | {
        "status": QUEUED,
        "reason": error.reason,
        "next": "queued_for_next_pass",
        "waiting_on": {"model": error.model, "transport": error.transport},
    }
    row = {"job": job, "status": QUEUED, "reason_code": error.reason}
    runs_row_id = record(store, row, result)
    if "run_id" in result:
        return {"id": runs_row_id, **result}
    return result | {"id": runs_row_id, "run_id": runs_row_id}


@dataclass(frozen=True)
class BlindJudgeRun:
    """Outcome of one shared blind-judge execution (fail-fast, blindness, 2-attempt retry)."""

    ok: bool
    parsed: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    hold_reason: tuple[str, str] | None = None  # (reason_code, reason_words)
    retried: list[str] = field(default_factory=list[str])
    answered_model: str | None = None
    fallback_from: str | None = None
    queued: dict[str, Any] | None = None


def run_blind_judge(
    *,
    packet_text: str,
    packet_limit: int,
    models: Sequence[str],
    prompt_text: str,
    ask: Ask,
    parse_reply: Callable[[str], tuple[dict[str, Any], list[str]]],
    retry_prompt: Callable[[str, str, Sequence[str]], str],
    tier1_blocks: Sequence[Any] = (),
    unresolved: Sequence[str] = (),
    scan_any_model: bool = True,
    store: KernelStore | None = None,
    job: str | None = None,
    queue_detail: Mapping[str, Any] | None = None,
) -> BlindJudgeRun:
    """Run a blind judge call with fail-fast Tier-1 blocks, packet size/blindness enforcement,
    deferrable error queuing, and one structured retry on verification faults."""
    if tier1_blocks:
        return BlindJudgeRun(
            ok=False,
            hold_reason=("tier1_blocked", f"the gate has {len(tier1_blocks)} block(s)"),
        )
    if unresolved:
        return BlindJudgeRun(
            ok=False,
            hold_reason=("unresolved_cite", f"no stored row for {', '.join(unresolved)}"),
        )
    if len(packet_text) > packet_limit:
        return BlindJudgeRun(
            ok=False,
            hold_reason=(
                "packet_too_long",
                f"the packet has {len(packet_text):,} characters; the limit is {packet_limit:,}",
            ),
        )
    try:
        assert_blind(packet_text, models, scan_any=scan_any_model)
    except BlindnessError:
        return BlindJudgeRun(
            ok=False,
            hold_reason=("packet_not_blind", "the packet names the judge or a model identifier"),
        )
    asked = prompt_text
    earlier: list[str] = []
    answered_model: str | None = None
    fallback_from: str | None = None
    faults: list[str] = []
    for attempt in (1, 2):
        try:
            raw = ask(asked)
        except llm.LLMError as error:
            if llm.deferrable(error) and store is not None and job is not None:
                queued = queue(store, job, error, queue_detail or {})
                return BlindJudgeRun(ok=False, retried=earlier, queued=queued)
            if error.reason == "timeout" and attempt == 1:
                earlier.append("timeout")
                continue
            return BlindJudgeRun(
                ok=False,
                hold_reason=("judge_failed", f"the judge call failed: {error.reason}"),
                retried=earlier,
            )
        if isinstance(raw, llm.Completion):
            reply = raw.text
            answered_model = raw.model
            fallback_from = raw.fallback_from
        else:
            reply = raw
        held, faults = parse_reply(reply)
        if not faults:
            return BlindJudgeRun(
                ok=True,
                parsed=held,
                retried=earlier,
                answered_model=answered_model,
                fallback_from=fallback_from,
            )
        if attempt == 1:
            earlier = list(faults)
            asked = retry_prompt(prompt_text, reply, faults)
    return BlindJudgeRun(
        ok=False,
        hold_reason=("judge_degraded", f"two replies were not valid: {'; '.join(faults)}"),
        retried=earlier,
        answered_model=answered_model,
        fallback_from=fallback_from,
    )
