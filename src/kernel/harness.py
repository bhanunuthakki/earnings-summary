"""Which model answers each purpose, decided in code (owner, 2026-12-31).

``ROUTES`` names every purpose the kernel asks a model about, its group, its lane and its model.
``llm.call``, the one gateway, asks ``route`` before every call:

- ``private``: owner data. Only the local model answers; when it cannot, the work waits. No
  failure, explicit model, attached document or switch sends it to the cloud.
- ``local``: the local model answers first. The cloud answers when the purpose's own code check
  refuses the local answer, when there is none, and for one prompt in ``SAMPLE``, which keeps
  fresh cloud answers to test the local model against.
- ``trial``: the cloud answers, and the local model is tested on the same work.
- ``cloud``: everything else.

``kernel harness set`` is the owner's switch: it takes effect on the next call, and it keeps the
reason and the evidence there was. It holds until ``ROUTES`` changes that entry. Judges have no
switch: ``judge.judge_model_for`` picks one that wrote none of what it grades.

``retest`` (a daily duty of the loop) has the local model answer work the cloud has already
answered, a few cases a day, and compares the figures. A case counts for one setup (model digest,
thinking, context size, prompt version) and for ``FRESH_DAYS``, so a new setup is tested anew.
A ``local`` purpose that falls below the bar returns to the cloud by itself. Nothing moves to the
local model by itself.

Each change of a route is one ``route_change`` run and each tested case one ``local_case`` run,
both dated and never rewritten: ``kernel harness status`` and ``log`` read them.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from kernel import judge, llm
from kernel.store import KernelStore

PRIVATE, LOCAL, TRIAL, CLOUD = "private", "local", "trial", "cloud"
CHANGE, CASE = "route_change", "local_case"
MIN_CASES, RECALL = 20, 0.95
FRESH_DAYS, PER_DAY = 30, 3
SAMPLE = 5


class Route(NamedTuple):
    group: str
    lane: str
    model: str  # the cloud model, or the local one when the lane is private
    since: str  # the day this entry was written
    why: str


_LOCAL_MODEL = f"{llm.OLLAMA_PREFIX}{llm.OLLAMA_DEFAULT_MODEL}"
OWNER, READING, WRITING, DCF, JUDGE = "owner", "reading", "writing", "dcf", "judge"


def _private(why: str) -> Route:
    return Route(OWNER, PRIVATE, _LOCAL_MODEL, "2026-12-31", why)


def _cloud(group: str, why: str, model: str = llm.MODEL) -> Route:
    return Route(group, CLOUD, model, "2026-12-31", why)


_DEFAULT = "the default model of 2026-12-28"
_PICKED = "picked for each grade: never the family that wrote the work"
_UNLISTED = _cloud("retired", "not named in ROUTES: no call can use it")
ROUTES: dict[str, Route] = {
    "decision_clarity": _private("the owner's decision notes; 8 of 8 agreed"),
    "portfolio": _private("the owner's holdings"),
    "tenet_distill": _private("the owner's journal"),
    "call_kpis": _cloud(READING, "the local model's trial; the bar is 20 cases")._replace(
        lane=TRIAL
    ),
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
    "owner_bar_grade": _cloud(JUDGE, _PICKED),
    "dcf_run_grade": _cloud(JUDGE, _PICKED),
    "cohesion_grade": _cloud(JUDGE, _PICKED),
    "style_drift_grade": _cloud(JUDGE, _PICKED),
    "decision_clarity_eval": _cloud(JUDGE, _PICKED),
    "model_eval": _cloud(JUDGE, _PICKED),
}


class Case(NamedTuple):
    key: str  # what the work was about, the same on every test
    prompt: str
    expected: Mapping[str, float]  # what the cloud's answer gave


class Task(NamedTuple):
    version: str  # the prompt version
    cases: Callable[[KernelStore], list[Case]]
    read: Callable[[str, str], dict[str, float] | None]
    """The figures code admits from an answer to a prompt; ``None`` when it refuses any."""


def tasks() -> dict[str, Task]:
    """How code reads and replays each purpose that is not private."""
    from kernel import call_kpis

    return {
        "call_kpis": Task(call_kpis.PROMPT_VERSION, call_kpis.answered, call_kpis.figures),
    }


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
    """``ROUTES``, or the owner's switch or a failed test since that entry was written."""
    code = ROUTES.get(purpose, _UNLISTED)
    if code.lane == PRIVATE:
        return code  # no row in the log can open this door
    now = (_last_changes(store) if last is None else last).get(purpose)
    if now is None or now["entry"] != _entry(code):
        return code
    return code._replace(lane=str(now["to"]), model=str(now["model"]), why=str(now["why"]))


def _entry(code: Route) -> list[str]:
    return [code.lane, code.model, code.since]


def lane(store: KernelStore, purpose: str) -> str:
    return route(store, purpose).lane


def sampled(prompt: str) -> bool:
    """Whether the cloud answers this prompt of a ``local`` purpose, by the prompt alone."""
    return int(hashlib.sha256(prompt.encode("utf-8")).hexdigest(), 16) % SAMPLE == 0


def accepts(purpose: str, prompt: str, answer: str) -> bool:
    return tasks()[purpose].read(prompt, answer) is not None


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


def switch(
    store: KernelStore, purpose: str, *, model: str | None, to: str | None, why: str
) -> dict[str, Any]:
    """The owner's switch of one purpose, kept with the evidence there was."""
    if purpose not in ROUTES:
        raise ValueError(f"no such purpose: {purpose}")
    now = route(store, purpose)
    if now.lane == PRIVATE:
        raise ValueError(f"{purpose} is private: only the local model may answer it")
    if now.group == JUDGE:
        raise ValueError(f"{purpose} is a judge: {_PICKED}")
    if model and (not judge.full_model_id(model) or judge.family(model) not in judge.JUDGES):
        raise ValueError(f"not a cloud model the kernel can call: {model}")
    if to in {LOCAL, TRIAL} and purpose not in tasks():
        raise ValueError(f"{purpose} has no code check, so the local model cannot be tested on it")
    found = evidence(store, purpose)
    tested = found["local"] or {"passes": False, "cases": 0}
    if to == LOCAL and not (tested["passes"] and tested["cases"] >= MIN_CASES):
        raise ValueError(f"the local model has not met the bar on {purpose}: {found['local']}")
    sync(store)
    chosen = now._replace(model=model or now.model, lane=to or now.lane, why=why)
    return _change(store, purpose, chosen, "owner", evidence=found)


def score(store: KernelStore, purpose: str, setup: str) -> dict[str, Any]:
    """The fresh cases of one setup, the newest test of each."""
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=FRESH_DAYS)).isoformat()
    newest: dict[str, dict[str, Any]] = {}
    for row in store.runs(CASE, since=since):
        case = json.loads(row["detail_json"])
        if case["purpose"] == purpose and case["setup"] == setup:
            newest[str(case["case"])] = case
    with_figures = [case for case in newest.values() if case["expected"]]
    expected = sum(len(case["expected"]) for case in with_figures)
    found = sum(len(case["right"]) for case in with_figures)
    wrong = sum(len(case["wrong"]) for case in newest.values())
    recall = round(found / expected, 3) if expected else None
    return {
        "tested": sorted(newest),
        "cases": len(with_figures),
        "recall": recall,
        "wrong": wrong,
        "passes": recall is not None and recall >= RECALL and not wrong,
    }


def retest(
    store: KernelStore,
    *,
    per_day: int = PER_DAY,
    complete: Callable[..., llm.Completion] | None = None,
    digest: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Test up to ``per_day`` cases a purpose, then return a failing ``local`` purpose to the
    cloud. With the local model out of reach nothing is tested and nothing moves."""
    ask, built = complete or llm.ollama_complete, (digest or llm.ollama_digest)()
    if built is None:
        return {"status": "local_model_unreachable"}
    out: dict[str, Any] = {}
    for purpose, task in tasks().items():
        where = lane(store, purpose)
        if where not in {LOCAL, TRIAL}:
            continue
        stamp = {
            "model": llm.OLLAMA_DEFAULT_MODEL, "digest": built, "think": True,
            "num_ctx": llm.OLLAMA_DEFAULT_NUM_CTX, "prompt": task.version,
        }  # fmt: skip
        setup = hashlib.sha256(json.dumps(stamp, sort_keys=True).encode()).hexdigest()[:12]
        tested = set(score(store, purpose, setup)["tested"])
        due = [case for case in task.cases(store) if case.key not in tested]
        for case in due[:per_day]:
            reason, got, ms = None, None, None
            try:
                answer = ask(case.prompt)
                got, ms = task.read(case.prompt, answer.text), answer.elapsed_ms
            except llm.LLMError as error:
                if error.reason in {"ollama_unreachable", "model_not_found"}:
                    return out | {"status": error.reason}
                reason, ms = error.reason, error.elapsed_ms
            read = got or {}
            right = sorted(k for k, v in case.expected.items() if read.get(k) == v)
            detail = stamp | {
                "purpose": purpose, "setup": setup, "case": case.key, "ms": ms,
                "expected": dict(case.expected), "right": right,
                "wrong": {k: v for k, v in read.items() if case.expected.get(k) != v},
                "refused": reason or ("code_check" if got is None else None),
            }  # fmt: skip
            _log(store, CASE, "ok" if got is not None else "refused", detail)
        now = score(store, purpose, setup)
        out[purpose] = {k: now[k] for k in ("cases", "recall", "wrong", "passes")}
        out[purpose] |= {"lane": where, "left": max(0, len(due) - per_day)}
        if where == LOCAL and not now["passes"] and (now["wrong"] or now["cases"] >= MIN_CASES):
            why = f"{now['cases']} cases, recall {now['recall']}, {now['wrong']} wrong"
            back = route(store, purpose)._replace(lane=CLOUD, why=why)
            _change(store, purpose, back, "retest", setup=setup)
            out[purpose]["lane"] = CLOUD
        elif where == TRIAL:
            out[purpose]["ready_for_owner"] = now["passes"] and now["cases"] >= MIN_CASES
    return out


def daily(store: KernelStore) -> dict[str, Any]:
    return {"changes": sync(store), "retest": retest(store)}


def evidence(store: KernelStore, purpose: str, *, days: int = 90) -> dict[str, Any]:
    """What is on record about how well models do one purpose: who answered and how often each
    failed, the blind comparisons, the grades against the owner's bar, and the local tests.
    Grades of two writers compare only under one judge, so each judge has its own line."""
    from kernel import dcf_assume, dcf_judge, modeleval, ownerbar

    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()

    def details(job: str, start: str = since) -> list[tuple[Any, dict[str, Any]]]:
        return [(r, json.loads(r["detail_json"] or "{}")) for r in store.runs(job, since=start)]

    answered: dict[str, dict[str, int]] = {}
    for row, call in details("llm_call"):
        if call.get("purpose") == purpose:
            by = answered.setdefault(str(call.get("model")), {"ok": 0, "failed": 0, "fallback": 0})
            by["ok" if row["status"] == "ok" else "failed"] += 1
            by["fallback"] += bool(call.get("fallback_from")) and row["status"] == "ok"
    compared = [
        {
            "on": str(row["started_at"])[:10],
            **{
                k: one.get(k)
                for k in ("incumbent", "candidate", "judge", "recommendation", "label")
            },
            "cases": one.get("judged"),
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
    tests = [one for _, one in details(CASE, "") if one["purpose"] == purpose]
    local = score(store, purpose, str(tests[-1]["setup"])) if tests else None
    if local:
        del local["tested"]
    return {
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
        "local": local,
    }  # fmt: skip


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
    sub.add_argument("verb", choices=["status", "log", "retest", "set"])
    sub.add_argument("purpose", nargs="?", help="set, status: one purpose")
    sub.add_argument("--cases", type=int, default=PER_DAY, help="retest: cases a purpose")
    sub.add_argument("--model", help="set: the cloud model that answers from now on")
    sub.add_argument("--lane", choices=[LOCAL, TRIAL, CLOUD], help="set: who answers first")
    sub.add_argument("--why", help="set: the reason, kept in the log")


def run(args: argparse.Namespace) -> int:
    store = KernelStore.open(Path(args.db))
    try:
        if args.verb == "log":
            rows = [(r["started_at"], json.loads(r["detail_json"])) for r in store.runs(CHANGE)]
            out: Any = [{"at": at, **change} for at, change in rows]
        elif args.verb == "retest":
            out = retest(store, per_day=args.cases)
        elif args.verb == "set":
            if not args.purpose or not args.why or not (args.model or args.lane):
                raise ValueError("set needs a purpose, --why, and --model or --lane")
            out = switch(store, args.purpose, model=args.model, to=args.lane, why=args.why)
        else:
            out = [r for r in status(store) if args.purpose in {None, r["purpose"]}]
        print(json.dumps(out, indent=2))
    except ValueError as error:
        print(f"kernel: refused: {error}", file=sys.stderr)
        return 2
    finally:
        store.close()
    return 0
