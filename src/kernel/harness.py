"""Which model answers each purpose, decided in code (owner, 2026-12-31).

``ROUTES`` names every purpose the kernel asks a model about, its group, its lane and its model.
``llm.call``, the one gateway, refuses a purpose it does not name and asks ``route`` first:

- ``private``: owner data. Only the local model answers; when it cannot, the work waits. No
  failure, explicit model, attached document or switch sends it to the cloud.
- ``cloud``: everything else. The local model was tested there too and left out on purpose: most
  prompts do not fit it, and what does is a few calls a quarter (owner, 2026-12-31).

``kernel harness set`` is the owner's switch of a cloud model: it takes effect on the next call,
and it keeps the reason and the evidence there was. It holds until ``ROUTES`` changes that entry.
Judges have no switch: ``judge.judge_model_for`` picks one that wrote none of what it grades.

Each change is one ``route_change`` run, dated and never rewritten: ``kernel harness log``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Any, NamedTuple

from kernel import judge, llm
from kernel.store import KernelStore

PRIVATE, CLOUD = "private", "cloud"
CHANGE = "route_change"


class Route(NamedTuple):
    group: str
    lane: str
    model: str  # the cloud model, or the local one when the lane is private
    since: str  # the day this entry was written
    why: str


OWNER, READING, WRITING, DCF, JUDGE = "owner", "reading", "writing", "dcf", "judge"
COMPANY_WORK = {READING, WRITING, DCF}  # only for a company whose list gets it (``roster``)


def _cloud(group: str, why: str, model: str = llm.MODEL, *, since: str = "2026-12-31") -> Route:
    return Route(group, CLOUD, model, since, why)


_DEFAULT = "the default model of 2026-12-28"
_PICKED = "picked for each grade: never the family that wrote the work"
_UNLISTED = _cloud("retired", "not named in ROUTES: no call can use it")
ROUTES: dict[str, Route] = {
    "decision_clarity": _cloud(
        OWNER,
        "owner decision notes (size_usd stripped); local Ollama retired 2027-01-01",
        since="2027-01-01",
    ),
    "portfolio": _cloud(
        OWNER,
        "owner portfolio Q&A; local Ollama retired 2027-01-01",
        since="2027-01-01",
    ),
    "tenet_distill": _cloud(
        OWNER,
        "owner journal distillation; local Ollama retired 2027-01-01",
        since="2027-01-01",
    ),
    "call_kpis": _cloud(READING, _DEFAULT),
    "commitments": _cloud(READING, _DEFAULT),
    "deck_notes": _cloud(READING, _DEFAULT),
    "transcript_qa_judgment": _cloud(READING, _DEFAULT),
    "business_factor_taxonomy": _cloud(READING, _DEFAULT),
    "post_earnings_readout": _cloud(WRITING, _DEFAULT),
    "pre_earnings_brief": _cloud(WRITING, _DEFAULT),
    "research_memo": _cloud(WRITING, _DEFAULT),
    "ask": _cloud(WRITING, "one company's public record; the owner agreed 2026-12-31"),
    "bear_case": _cloud(WRITING, _DEFAULT),
    "red_team": _cloud(WRITING, _DEFAULT),
    "exec_pay": _cloud(WRITING, _DEFAULT),
    "dcf_assumptions": _cloud(DCF, _DEFAULT),
    "dcf_assumptions_review": _cloud(DCF, _DEFAULT),
    "dcf_assumptions_reconcile": _cloud(DCF, _DEFAULT),
    "dcf_assumptions_repair": _cloud(DCF, _DEFAULT),
    "dcf_assumptions_gate_repair": _cloud(DCF, _DEFAULT),
    "owner_bar_grade": _cloud(JUDGE, _PICKED),
    "dcf_run_grade": _cloud(JUDGE, _PICKED),
    "dcf_presentation_grade": _cloud(JUDGE, _PICKED),
    "cohesion_grade": _cloud(JUDGE, _PICKED),
    "style_drift_grade": _cloud(JUDGE, _PICKED),
    "decision_clarity_eval": _cloud(JUDGE, _PICKED),
    "model_eval": _cloud(JUDGE, _PICKED),
}
PURPOSE_SKILL: dict[str, str] = {
    "commitments": "commitments",
    "call_kpis": "call-kpis",
    "deck_notes": "deck-notes",
    "transcript_qa_judgment": "tone",
    "post_earnings_readout": "readout",
    "pre_earnings_brief": "prebrief",
    "research_memo": "research",
    "ask": "ask",
    "portfolio": "portfolio",
    "bear_case": "bear-case",
    "red_team": "red-team",
    "exec_pay": "exec-pay",
    "tenet_distill": "distill",
    "dcf_assumptions": "dcf",
    "dcf_assumptions_review": "dcf",
    "dcf_assumptions_reconcile": "dcf",
    "dcf_assumptions_repair": "dcf",
    "dcf_assumptions_gate_repair": "dcf",
    "owner_bar_grade": "eval-judge",
    "dcf_run_grade": "dcf-judge",
    "dcf_presentation_grade": "rubric:dcf_presentation",
    "cohesion_grade": "cohesion-judge",
    "model_eval": "eval-judge",
    "decision_clarity": "rubric:decision_clarity",
    "decision_clarity_eval": "rubric:decision_clarity",
}


def instruction_sha(purpose: str) -> str | None:
    """SHA-256 of the packaged skill or rubric file backing ``purpose``, if any."""
    name = PURPOSE_SKILL.get(purpose)
    if name is None:
        return None
    root = resources.files("kernel")
    target = (
        root.joinpath("evals", "rubrics", f"{name.removeprefix('rubric:')}.md")
        if name.startswith("rubric:")
        else root.joinpath("skills", name, "SKILL.md")
    )
    return hashlib.sha256(target.read_text("utf-8").encode("utf-8")).hexdigest()


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _log(store: KernelStore, job: str, status: str, detail: Mapping[str, Any]) -> None:
    stamp = _now()
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {"job": job, "started_at": stamp, "ended_at": stamp, "status": status,
         "detail_json": json.dumps(detail, sort_keys=True)},
    )  # fmt: skip
    if own:
        store.commit()


def _last_changes(store: KernelStore) -> dict[str, dict[str, Any]]:
    found = (json.loads(row["detail_json"]) for row in store.runs(CHANGE))
    return {str(change["purpose"]): change for change in found}


def route(
    store: KernelStore, purpose: str, last: Mapping[str, Mapping[str, Any]] | None = None
) -> Route:
    """``ROUTES``, or the owner's switch since that entry was written."""
    code = ROUTES.get(purpose, _UNLISTED)
    if code.lane == PRIVATE:
        return code  # no row in the log can open this door
    now = (_last_changes(store) if last is None else last).get(purpose)
    if now is None or now["entry"] != _entry(code):
        return code
    return code._replace(model=str(now["model"]), why=str(now["why"]))


def _entry(code: Route) -> list[str]:
    return [code.lane, code.model, code.since]


def _change(store: KernelStore, purpose: str, to: Route, by: str, **more: object) -> dict[str, Any]:
    before = _last_changes(store).get(purpose)
    change = {
        "purpose": purpose, "by": by, "why": to.why, "to": to.lane, "model": to.model,
        "from": before and before["to"], "from_model": before and before["model"],
        "entry": _entry(ROUTES.get(purpose, _UNLISTED)), **more,
    }  # fmt: skip
    _log(store, CHANGE, "ok", change)
    return change


def sync(store: KernelStore) -> list[dict[str, Any]]:
    """Log each route whose entry in ``ROUTES`` changed since the last log."""
    last = _last_changes(store)
    return [
        _change(store, purpose, code, "code")
        for purpose in sorted({*ROUTES, *last})
        for code in (ROUTES.get(purpose, _UNLISTED),)
        if purpose not in last or last[purpose]["entry"] != _entry(code)
    ]


def switch(store: KernelStore, purpose: str, *, model: str, why: str) -> dict[str, Any]:
    """The owner's switch of one purpose, kept with the evidence there was."""
    if purpose not in ROUTES:
        raise ValueError(f"no such purpose: {purpose}")
    now = route(store, purpose)
    if now.lane == PRIVATE:
        raise ValueError(f"{purpose} is private: only the local model may answer it")
    if now.group == JUDGE:
        raise ValueError(f"{purpose} is a judge: {_PICKED}")
    if not judge.full_model_id(model) or judge.family(model) not in judge.JUDGES:
        raise ValueError(f"not a cloud model the kernel can call: {model}")
    found = evidence(store, purpose)
    sync(store)
    return _change(store, purpose, now._replace(model=model, why=why), "owner", evidence=found)


def evidence(store: KernelStore, purpose: str, *, days: int = 90) -> dict[str, Any]:
    """What is on record about how well models do one purpose: who answered and how often each
    failed, the blind comparisons, and the grades against the owner's bar.
    Grades of two writers compare only under one judge, so each judge has its own line."""
    from kernel import dcf_assume, dcf_judge, modeleval, ownerbar

    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()

    def details(job: str, start: str = since) -> list[tuple[Any, dict[str, Any]]]:
        return [(r, json.loads(r["detail_json"] or "{}")) for r in store.runs(job, since=start)]

    answered: dict[str, dict[str, int]] = {}
    instructions: dict[str, dict[str, int]] = {}
    for row, call in details("llm_call"):
        if call.get("purpose") == purpose:
            by = answered.setdefault(str(call.get("model")), {"ok": 0, "failed": 0, "fallback": 0})
            by["ok" if row["status"] == "ok" else "failed"] += 1
            by["fallback"] += bool(call.get("fallback_from")) and row["status"] == "ok"
            if sha := call.get("instruction_sha256"):
                seen = instructions.setdefault(str(sha), {"ok": 0, "failed": 0})
                seen["ok" if row["status"] == "ok" else "failed"] += 1
    compared = [
        {
            "on": str(row["started_at"])[:10],
            **{
                k: one.get(k)
                for k in (
                    "incumbent",
                    "candidate",
                    "judge",
                    "recommendation",
                    "label",
                    "comparison_mode",
                    "prompt_sha256_a",
                    "prompt_sha256_b",
                    "judge_independence",
                    "deterministic",
                )
                if one.get(k) is not None
                or k in {"incumbent", "candidate", "judge", "recommendation", "label"}
            },
            "cases": one.get("judged", one.get("attempted")),
        }
        for row, one in details(modeleval.JOB)
        if modeleval.KINDS.get(str(one.get("purpose"))) == purpose and row["status"] == "ok"
    ]
    graded: dict[tuple[str, str], list[tuple[float, bool]]] = {}
    for row, one in details(ownerbar.JOB):
        if row["status"] == "graded" and modeleval.KINDS.get(str(one.get("purpose"))) == purpose:
            made = store.artifact_by_id(int(one["artifact_id"]))
            key = (str(made["model"]) if made else "unknown", str(one.get("judge")))
            graded.setdefault(key, []).append((float(one["score"] or 0), bool(one["passed"])))
    for row, one in details(dcf_judge.RUN_JOB) if purpose == dcf_assume.PURPOSE else ():
        scores: dict[str, float] = one.get("scores") or {}
        marks = [float(mark) for mark in scores.values()]
        if row["status"] == "ok" and marks:
            by = " + ".join(sorted(one.get("author_models") or ["unknown"]))
            mark = (sum(marks) / len(marks), one.get("result") == "cleared")
            graded.setdefault((by, str(one.get("judge_model"))), []).append(mark)
    out: dict[str, Any] = {
        "answered": answered,
        "compared": compared[-6:],
        "graded": [
            {
                "writer": writer, "judge": by, "n": len(rows),
                "mean": round(sum(score for score, _ in rows) / len(rows), 3),
                "passed": sum(passed for _, passed in rows),
            }
            for (writer, by), rows in sorted(graded.items())
        ],
    }  # fmt: skip
    if instructions:
        out["instructions"] = instructions
    return out


def status(store: KernelStore) -> list[dict[str, Any]]:
    """Every purpose in ``ROUTES``, then each one that made calls under a name no longer there."""
    last = _last_changes(store)
    logged = {
        str(json.loads(row["detail_json"] or "{}").get("purpose")) for row in store.runs("llm_call")
    }
    return [
        {"purpose": purpose, **route(store, purpose, last)._asdict(),
         "evidence": evidence(store, purpose)}
        for purpose in [*ROUTES, *sorted(logged - set(ROUTES))]
    ]  # fmt: skip


def register(commands: Any) -> None:
    sub = commands.add_parser("harness", help="which model answers each purpose, and since when")
    sub.add_argument("--db", required=True)
    sub.add_argument("verb", choices=["status", "log", "set"])
    sub.add_argument("purpose", nargs="?", help="set, status: one purpose")
    sub.add_argument("--model", help="set: the cloud model that answers from now on")
    sub.add_argument("--why", help="set: the reason, kept in the log")


def run(args: argparse.Namespace) -> int:
    store = KernelStore.open(Path(args.db))
    try:
        if args.verb == "log":
            rows = [(r["started_at"], json.loads(r["detail_json"])) for r in store.runs(CHANGE)]
            out: Any = [{"at": at, **change} for at, change in rows]
        elif args.verb == "set":
            if not args.purpose or not args.why or not args.model:
                raise ValueError("set needs a purpose, --why and --model")
            out = switch(store, args.purpose, model=args.model, why=args.why)
        else:
            out = [r for r in status(store) if args.purpose in {None, r["purpose"]}]
        print(json.dumps(out, indent=2))
    except ValueError as error:
        print(f"kernel: refused: {error}", file=sys.stderr)
        return 2
    finally:
        store.close()
    return 0
