"""``kernel eval grade``: grade one saved artifact against the owner's bar.

The bar is the owner's own judging: the weighted rubric of the purpose
(``evals/rubrics/``), the yes/no checks in ``evals/owner_bar.json`` (each holds the owner's
words) and one owner-approved example (``evals/references/``). One judge call, by a family
other than the writer's (``judge.judge_model_for``), blind to author and judge model IDs. The
score is the rubric's weighted facet score, capped by its gate; the checks are reported as
misses so the writer skill can be fixed. The result is a ``runs`` row (job ``owner_bar_grade``),
``queued`` when the independent judge's subscription is at its limit or signed out.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from kernel import llm, modeleval
from kernel.judge import (
    ORDER,
    UNKNOWN_AUTHOR,
    Judge,
    assert_blind,
    family,
    judge_model_for,
    parse_json,
    queue,
    record,
    same_family,
    strip_models,
)
from kernel.store import KernelStore

JOB = "owner_bar_grade"
EVALS = Path(__file__).resolve().parent / "evals"
BAR = EVALS / "owner_bar.json"
TASK_CHARS = 80_000  # the judge sees the head of the evidence; at 30,000 six briefs lost half of it
_FACET = re.compile(r"^## Facet: (\w+) \[weight: ([0-9.]+)\]", re.MULTILINE)
_GATE = re.compile(r"^## Gate: (\w+) \[cap: ([0-9.]+)\]", re.MULTILINE)
_INCLUDE = re.compile(r"^Include: (\S+)$", re.MULTILINE)
_HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")


def bar() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(BAR.read_text("utf-8")))


def rubric(name: str) -> tuple[str, float, dict[str, float], dict[str, float]]:
    """The rubric text with its include expanded, its pass threshold, facet weights and gate caps."""
    folder = EVALS / "rubrics"
    text = _INCLUDE.sub(
        lambda m: (folder / m.group(1)).read_text("utf-8"), (folder / name).read_text("utf-8")
    )
    found = re.search(r"Pass threshold: ([0-9.]+)", text)
    weights = {k: float(w) for k, w in _FACET.findall(text)}
    caps = {k: float(c) for k, c in _GATE.findall(text)}
    return text, float(found.group(1)) if found else 1.0, weights, caps


def checks(purpose: str, ticker: str) -> list[dict[str, Any]]:
    """The owner's checks that apply to this purpose and ticker."""
    return [
        c
        for c in cast(list[dict[str, Any]], bar()["checks"])
        if purpose in c.get("purposes", [purpose]) and ticker in c.get("tickers", [ticker])
    ]


def prompt(
    purpose: str,
    ticker: str,
    task: str,
    body: str,
    *,
    extra_models: Iterable[str] = (),
) -> str:
    spec = cast(dict[str, str], bar()["purposes"][purpose])
    text, _, weights, caps = rubric(spec["rubric"])
    asked = "\n".join(f"- {c['id']}: {c['question']}" for c in checks(purpose, ticker))
    raw_example = (EVALS / "references" / spec["reference"]).read_text("utf-8")
    models = tuple(extra_models)
    example = strip_models(_HTML_COMMENT.sub("", raw_example), models)
    blind_task = strip_models(task[:TASK_CHARS], models)
    blind_body = strip_models(body, models)
    return (
        f"{text}\n\nOWNER CHECKS (answer each yes or no from the RESPONSE alone):\n{asked}\n\n"
        "REFERENCE (an example the owner approved, on another company; use it for depth and "
        f"shape, never for facts):\n{example}\n\n"
        f"PROMPT (the evidence the response was written from):\n{blind_task}\n\n"
        f"RESPONSE:\n{blind_body}\n\n"
        'Return only JSON: {"scores": {"<facet or gate>": 0.0 | 0.5 | 1.0, ...}, '
        '"checks": {"<check id>": true | false, ...}, "rationale": "<two sentences>"}\n'
        f"Score every one of: {', '.join([*weights, *caps])}."
    )


def _valid_mark(val: object) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float))
        and float(val) in {0.0, 0.5, 1.0}
    )


def score(purpose: str, ticker: str, reply: str) -> dict[str, Any]:
    """The weighted, gate-capped score and the owner checks the response missed."""
    _, threshold, weights, caps = rubric(str(bar()["purposes"][purpose]["rubric"]))
    data = parse_json(reply) or {}
    raw, told = data.get("scores"), data.get("checks")
    marks = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    answers = cast(dict[str, Any], told) if isinstance(told, dict) else {}
    wanted = [c["id"] for c in checks(purpose, ticker)]
    complete = all(_valid_mark(marks.get(k)) for k in [*weights, *caps]) and all(
        isinstance(answers.get(k), bool) for k in wanted
    )
    result: dict[str, Any] = {"status": "graded" if complete else "judge_degraded"}
    result |= {"scores": marks, "threshold": threshold, "rationale": data.get("rationale")}
    if not complete:
        return result | {"score": None, "passed": False, "missed_checks": None}
    total = sum(float(marks[k]) * w for k, w in weights.items())
    for gate, cap in caps.items():
        if float(marks[gate]) < 1.0:
            total = min(total, cap)
    missed = [k for k in wanted if not answers[k]]
    rounded = round(total, 4)
    return result | {
        "score": rounded,
        "passed": rounded >= threshold,
        "missed_checks": missed,
    }


def grade(
    store: KernelStore,
    purpose: str,
    ticker: str,
    judge: Callable[[str, str], llm.Completion],
    *,
    pinned: str | None = None,
) -> dict[str, Any]:
    """Grade the newest saved artifact of ``purpose`` for ``ticker``: one blind ``judge`` call,
    given the prompt and the model that judges (``pinned``, else one of another family). Unknown
    or legacy non-model author tags stay recorded as ``unknown_author`` rather than coerced to
    a model family."""
    spec = cast(dict[str, str], bar()["purposes"][purpose])
    issuer_id = store.issuer_id(ticker)
    saved = store.artifacts_for(issuer_id, spec["kind"]) if issuer_id is not None else []
    if not saved:
        return {"status": "no_artifact", "reason": f"no saved {spec['kind']} for {ticker}"}
    newest = max(saved, key=lambda r: (str(r["period_end"] or ""), int(r["id"])))
    row = store.artifact_by_id(int(newest["id"]))
    assert row is not None
    period, made = str(row["period_end"])[:10], dt.date.fromisoformat(str(row["created_at"])[:10])
    task = modeleval.case_prompt(store, purpose, ticker, period, made)
    writer = str(row["model"] or "").strip()
    author_known = bool(writer) and family(writer) in ORDER
    chosen = judge_model_for([writer] if author_known else [], pinned=pinned)
    if not author_known:
        chosen = Judge(chosen.model, chosen.family, UNKNOWN_AUTHOR)
    about: dict[str, Any] = {
        "artifact_id": int(row["id"]),
        "ticker": ticker,
        "purpose": purpose,
        "period_end": period,
        "rubric": spec["rubric"],
        "bar_version": bar()["version"],
        "author_known": author_known,
    }
    blind_models = [chosen.model, *([writer] if author_known else [])]
    asked = prompt(
        purpose,
        ticker,
        task[0] if task else "",
        str(row["body_md"]),
        extra_models=blind_models,
    )
    assert_blind(asked, blind_models)
    try:
        done = judge(asked, chosen.model)
    except llm.LLMError as error:
        if not llm.deferrable(error):
            raise
        return queue(store, JOB, error, about | chosen.detail())
    answered = done.model or chosen.model
    effective = chosen
    if (
        author_known
        and same_family(answered, [writer])
        and chosen.independence != "same_family_pinned"
    ):
        effective = Judge(chosen.model, family(answered), "same_family_fallback")
    result = score(purpose, ticker, done.text) | about | effective.detail(answered)
    record(store, {"job": JOB, "status": result["status"]}, result)
    return result
