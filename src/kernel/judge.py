"""What the evals share: which model judges, how its JSON reply is read and the ``runs`` row that
keeps the result. ``directives/model_policy.md`` owns the judge rules.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast

from kernel import llm
from kernel.store import KernelStore

QUEUED = "queued"
PASS_MARK = 4.0
SEVERITIES = ("P0", "P1", "P2")
DIMENSION_RE = re.compile(r"^## Dimension: (\w+)", re.MULTILINE)
CITE_RE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def rubric_dimensions(path: Path) -> tuple[str, tuple[str, ...]]:
    text = path.read_text("utf-8")
    return text, tuple(DIMENSION_RE.findall(text))


JUDGES = {"gemini": llm.AGY_MODEL, "claude": "claude-opus-5-6"}  # families the kernel can call
ORDER = ("gemini", "claude", "codex")  # the fleet's order, when no policy file gives one
DISABLED = ("codex",)
CROSS, NO_THIRD, PINNED_SAME, STAND_IN = (
    "cross_family",
    "same_family_no_third_backend",
    "same_family_pinned",
    "same_family_stand_in",
)
STAND_IN_JUDGE = "claude-fable-5-1"  # judged the report grades of 2026-12-27 and 2026-12-28


class Judge(NamedTuple):
    model: str
    family: str
    independence: str  # CROSS, NO_THIRD, PINNED_SAME or STAND_IN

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
    """``claude``, ``gemini`` or ``codex`` (OpenAI's); another model's family is its first word."""
    name = model.rpartition("/")[2].lower()
    return "codex" if re.match(r"gpt|codex|o\d", name) else name.partition("-")[0]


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


def stand_in(judge: Judge, writer: str) -> Judge | None:
    """The Claude judge of what Claude wrote while ``judge``, the independent one, cannot answer:
    never the model that wrote it, and named as no independent judge. None when ``judge`` is
    itself no independent judge, or is Claude."""
    if judge.independence != CROSS or judge.family == "claude" or family(writer) != "claude":
        return None
    model = STAND_IN_JUDGE if writer != STAND_IN_JUDGE else JUDGES["claude"]
    return Judge(model, "claude", STAND_IN)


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


def record(store: KernelStore, row: Mapping[str, Any], detail: Mapping[str, Any]) -> int:
    """Write one eval result as a ``runs`` row, committed unless the caller has a transaction.
    ``row`` gives the job and status where the caller writes them: a test finds job names there."""
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    run_id = store.insert_one(
        "runs",
        {"started_at": stamp, "ended_at": stamp}
        | dict(row)
        | {"detail_json": json.dumps(detail, sort_keys=True, default=str)},
    )
    if own:
        store.commit()
    return run_id


def queue(
    store: KernelStore, job: str, error: llm.LLMError, detail: Mapping[str, Any]
) -> dict[str, Any]:
    """Record an eval that stopped at a pause (``llm.deferrable``) as a ``queued`` run."""
    result = {
        "status": QUEUED,
        "reason": error.reason,
        "next": "queued_for_next_pass",
        "waiting_on": {"model": error.model, "transport": error.transport},
    } | dict(detail)
    row = {"job": job, "status": QUEUED, "reason_code": error.reason}
    return result | {"run_id": record(store, row, result)}
