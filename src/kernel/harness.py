"""Which model answers each purpose, decided in code (owner, 2026-12-31).

``ROUTES`` is the whole policy; a purpose it does not name is answered in the cloud. ``llm.call``,
the one gateway, asks ``lane`` before every call:

- ``private``: owner data. Only the local model answers; when it cannot, the work waits. No
  failure, explicit model or attached document sends it to the cloud.
- ``local``: the local model answers first. The cloud answers when the purpose's own code check
  refuses the local answer, when there is none, and for one prompt in ``SAMPLE``, which keeps
  fresh cloud answers to test the local model against.
- ``trial``: the cloud answers, and the local model is tested on the same work.
- ``cloud``: everything else, such as analysis, judging and long documents.

``retest`` (a daily duty of the loop) has the local model answer work the cloud has already
answered, a few cases a day, and compares the figures. A case counts for one setup (model digest,
thinking, context size, prompt version) and for ``FRESH_DAYS``, so a new setup is tested anew.
A ``local`` purpose that falls below the bar returns to the cloud by itself. Nothing moves to the
local model by itself: that is an edit of ``ROUTES``.

Each change of a route is one ``route_change`` run and each tested case one ``local_case`` run,
both dated and never rewritten: ``kernel harness status`` and ``log`` read them.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from kernel import llm
from kernel.store import KernelStore

PRIVATE, LOCAL, TRIAL, CLOUD = "private", "local", "trial", "cloud"
CHANGE, CASE = "route_change", "local_case"
MIN_CASES, RECALL = 20, 0.95
FRESH_DAYS, PER_DAY = 30, 3
SAMPLE = 5


class Route(NamedTuple):
    lane: str
    since: str  # the day this entry was written; a demotion before it no longer holds
    why: str


_UNLISTED = Route(CLOUD, "2026-12-31", "not named in ROUTES")
ROUTES: dict[str, Route] = {
    "ask": Route(PRIVATE, "2026-12-31", "the owner's questions and portfolio"),
    "decision_clarity": Route(PRIVATE, "2026-12-31", "the owner's decision notes; 8 of 8 agreed"),
    "portfolio": Route(PRIVATE, "2026-12-31", "the owner's holdings"),
    "tenet_distill": Route(PRIVATE, "2026-12-31", "the owner's journal"),
    "call_kpis": Route(TRIAL, "2026-12-31", "10 of 10 figures found; the bar is 20 cases"),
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


def _effective(purpose: str, last: Mapping[str, Any] | None) -> Route:
    route = ROUTES.get(purpose, _UNLISTED)
    demoted = last is not None and last["by"] == "retest" and last["since"] == route.since
    return Route(CLOUD, route.since, str(last["why"])) if last and demoted else route


def lane(store: KernelStore, purpose: str) -> str:
    route = ROUTES.get(purpose, _UNLISTED)
    if route.lane != LOCAL:
        return route.lane  # only a ``local`` purpose can have been moved by a test
    return _effective(purpose, _last_changes(store).get(purpose)).lane


def sampled(prompt: str) -> bool:
    """Whether the cloud answers this prompt of a ``local`` purpose, by the prompt alone."""
    return int(hashlib.sha256(prompt.encode("utf-8")).hexdigest(), 16) % SAMPLE == 0


def accepts(purpose: str, prompt: str, answer: str) -> bool:
    return tasks()[purpose].read(prompt, answer) is not None


def sync(store: KernelStore) -> list[dict[str, Any]]:
    """Log each route whose entry in ``ROUTES`` changed since the last log."""
    last = _last_changes(store)
    changes: list[dict[str, Any]] = []
    for purpose in sorted({*ROUTES, *last}):
        route, before = ROUTES.get(purpose, _UNLISTED), last.get(purpose)
        if before and before["since"] == route.since and before["entry"] == route.lane:
            continue
        change = {
            "purpose": purpose, "from": before["to"] if before else None, "to": route.lane,
            "entry": route.lane, "since": route.since, "why": route.why, "by": "code",
        }  # fmt: skip
        _log(store, CHANGE, "ok", change)
        changes.append(change)
    return changes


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
            route = ROUTES[purpose]
            why = f"{now['cases']} cases, recall {now['recall']}, {now['wrong']} wrong"
            _log(store, CHANGE, "ok", {
                "purpose": purpose, "from": LOCAL, "to": CLOUD, "entry": route.lane,
                "since": route.since, "why": why, "by": "retest", "setup": setup,
            })  # fmt: skip
            out[purpose]["lane"] = CLOUD
        elif where == TRIAL:
            out[purpose]["ready_for_owner"] = now["passes"] and now["cases"] >= MIN_CASES
    return out


def daily(store: KernelStore) -> dict[str, Any]:
    return {"changes": sync(store), "retest": retest(store)}


def status(store: KernelStore) -> list[dict[str, Any]]:
    last = _last_changes(store)
    rows: list[dict[str, Any]] = []
    for purpose in sorted(ROUTES):
        now = _effective(purpose, last.get(purpose))
        tests = [
            case
            for row in store.runs(CASE)
            if (case := json.loads(row["detail_json"]))["purpose"] == purpose
        ]
        scored = score(store, purpose, str(tests[-1]["setup"])) if tests else None
        if scored:
            del scored["tested"]
        rows.append({"purpose": purpose, **now._asdict(), "tests": scored})
    return rows


def register(commands: Any) -> None:
    sub = commands.add_parser("harness", help="which model answers each purpose, and since when")
    sub.add_argument("--db", required=True)
    sub.add_argument("verb", choices=["status", "log", "retest"])
    sub.add_argument("--cases", type=int, default=PER_DAY, help="retest: cases a purpose")


def run(args: argparse.Namespace) -> int:
    store = KernelStore.open(args.db)
    try:
        if args.verb == "log":
            rows = [(r["started_at"], json.loads(r["detail_json"])) for r in store.runs(CHANGE)]
            out: Any = [{"at": at, **change} for at, change in rows]
        elif args.verb == "retest":
            out = retest(store, per_day=args.cases)
        else:
            out = status(store)
        print(json.dumps(out, indent=2))
    finally:
        store.close()
    return 0
