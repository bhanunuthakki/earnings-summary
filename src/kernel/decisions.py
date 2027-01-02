"""``decisions.*``: ex-ante investment decisions, monthly trade collation, LLM clarity grading,
and the 2x2 Process-vs-Outcome scorecard.

Every real investment call (``buy``, ``add``, ``trim``, ``sell``, ``hold``, ``pass``, ``size``)
lives in the typed ``decisions`` table. Notes are free-form dated prose collated chronologically
onto a decision; active rows are prefix-append-only (``decisions_ex_ante_immutable``) so prior
thinking is never rewritten in hindsight.

Material single-name and active-sleeve tracker fills group by calendar month
(``<TICKER>:<YYYY-MM>:<buy|sell>``) and collate with notes within +/- 30 days. Market returns
against ``SPY`` dividend-adjusted closes and ``thesis_then`` verdicts are computed deterministically
on read; process clarity is graded by an LLM against ``evals/rubrics/decision_clarity.md`` and
calibrated by ``evals/golden/decision_clarity.json``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import audit, issuers, llm, loop, risk, roster, thesis
from kernel.judge import parse_json
from kernel.store import KernelStore

ACTIONS = ("buy", "add", "trim", "sell", "hold", "pass", "size")
BUYS = frozenset({"buy", "add"})
SELLS = frozenset({"trim", "sell"})
STATUSES = ("needs_why", "active", "superseded", "archived")
REVIEW_OUTCOMES = ("earned_win", "lucky_win", "sound_process", "unforced_error", "early")

BENCHMARK = "SPY"
HORIZONS = (90, 180, 365)
REPEAT = 3
MATCH_DAYS = 30
MIN_FILL_USD = 1000.0

CASH_SWEEPS = frozenset({"FDRXX", "SGOV", "SPAXX", "VMFXX", "CASH"})
PASSIVE_ETFS = frozenset(
    {"VOO", "VTI", "SPY", "RSP", "QNDX", "AVDE", "AVUV", "QQQ", "VUG", "VTV", "IWM", "MTUM"}
)
ACTIVE_ETFS = frozenset({"AVDV", "VDE", "FLKR", "XLV"})
_DATED_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2}\]\s")

QUADRANT_ORDER = ("Earned Win", "Lucky Win", "Sound Process / Early", "Unforced Error")

RUBRIC = Path(__file__).with_name("evals") / "rubrics" / "decision_clarity.md"
GOLDEN = Path(__file__).with_name("evals") / "golden" / "decision_clarity.json"
Grader = Callable[[str, str], str]


class ClarityGateError(ValueError):
    """Raised when a note fails the LLM clarity rubric at capture time without ``--as-is``."""

    def __init__(self, grade: dict[str, Any]) -> None:
        self.grade = grade
        scores = cast(dict[str, float], grade.get("scores") or {})
        facets = ", ".join(f"{k}={v:g}" for k, v in scores.items())
        score = float(grade.get("score") or 0.0)
        threshold = float(grade.get("threshold") or 0.67)
        critique = str(grade.get("critique") or "note did not pass clarity rubric")
        super().__init__(
            f"clarity check failed ({score:.2f} vs {threshold:.2f}; {facets}): {critique} "
            "(sharpen the note or pass --as-is to save raw)"
        )


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _clean_text(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _side(action: str) -> str:
    if action in BUYS:
        return "buy"
    if action in SELLS:
        return "sell"
    return action


def _notes_sha(notes: str | None) -> str:
    return hashlib.sha256((notes or "").strip().encode("utf-8")).hexdigest()[:16]


def _dated_note(day: str, note: str) -> str:
    text = note.strip()
    return text if _DATED_RE.match(text) else f"[{day}] {text}"


def _append_note(existing: str | None, day: str, note: str) -> str:
    entry = _dated_note(day, note)
    prior = (existing or "").strip()
    return f"{prior}\n{entry}" if prior else entry


def _validate_target(target_weight_pct: float | None) -> None:
    if target_weight_pct is not None and not 0.0 <= target_weight_pct <= 100.0:
        raise ValueError("target_weight_pct must be between 0 and 100")


def thesis_at(store: KernelStore, issuer_id: int | None, day: str) -> str | None:
    """Latest deterministic ``thesis_checks`` case verdict on or before ``day``."""
    if issuer_id is None:
        return None
    period = next((p for p in store.thesis_periods(issuer_id) if p <= day), None)
    if period is None:
        return None
    lines = store.thesis_checks(issuer_id, period)
    return next((str(r["status"]) for r in lines if r["line_key"] == thesis.CASE), None)


# --- LLM clarity rubric grader & golden calibration eval --------------------------------------


def _parse_rubric(rubric_text: str | None = None) -> tuple[str, float, list[str]]:
    text = RUBRIC.read_text(encoding="utf-8") if rubric_text is None else rubric_text
    found = re.search(r"Pass threshold:\s*([0-9.]+)", text)
    threshold = float(found.group(1)) if found else 0.67
    facets = re.findall(r"^## Facet:\s*(\w+)", text, re.MULTILINE)
    return text, threshold, facets


def _evaluate_scores(
    scores: Mapping[str, float],
    *,
    facets: Sequence[str],
    threshold: float,
    action: str,
    thesis_then: str | None,
) -> tuple[float, bool]:
    marks = [float(scores[f]) for f in facets]
    score = round(sum(marks) / len(marks), 3) if marks else 0.0
    critical = False
    if scores.get("falsifiability", 1.0) <= 0.0:
        critical = True
    if _side(action) == "buy" and thesis_then == "broken" and scores.get("coherence", 1.0) <= 0.0:
        critical = True
    return score, (not critical and score >= threshold)


def grade_text(
    notes: str | None,
    *,
    ticker: str,
    action: str,
    decided_on: str,
    thesis_then: str | None = None,
    size_usd: float | None = None,
    target_weight_pct: float | None = None,
    grader: Grader | None = None,
    rubric_text: str | None = None,
) -> dict[str, Any]:
    """Grade one decision's collated ``notes`` against ``decision_clarity.md``."""
    rubric, threshold, facets = _parse_rubric(rubric_text)
    sha = _notes_sha(notes)
    clean = _clean_text(notes)
    if not clean:
        return {
            "status": "graded",
            "rubric": RUBRIC.name,
            "scores": {f: 0.0 for f in facets},
            "score": 0.0,
            "threshold": threshold,
            "passed": False,
            "critique": "Unexplained trade: no note recorded.",
            "notes_sha256": sha,
        }
    if grader is None:
        raise ValueError("grade_text needs a grader callable for non-empty notes")
    _ = size_usd  # intentionally omitted from LLM context
    context = {
        "ticker": ticker.upper(),
        "action": action,
        "decided_on": decided_on,
        "target_weight_pct": target_weight_pct,
        "thesis_then": thesis_then,
    }
    prompt = (
        f"{rubric}\n\nDECISION CONTEXT:\n{json.dumps(context, indent=1)}\n\n"
        f"NOTE:\n{clean}\n\n"
        'Return only JSON: {"scores": {"variant": 0.0 | 0.5 | 1.0, '
        '"falsifiability": 0.0 | 0.5 | 1.0, "coherence": 0.0 | 0.5 | 1.0}, '
        '"critique": "<one concise coaching sentence>"}'
    )
    body = parse_json(grader(prompt, ticker.upper())) or {}
    raw_scores = body.get("scores")
    score_map = cast(dict[str, object], raw_scores) if isinstance(raw_scores, dict) else {}
    extracted: dict[str, float] = {}
    for facet in facets:
        val = score_map.get(facet)
        if isinstance(val, (int, float)) and val in (0.0, 0.5, 1.0):
            extracted[facet] = float(val)
    if len(extracted) != len(facets):
        return {
            "status": "judge_degraded",
            "rubric": RUBRIC.name,
            "scores": extracted,
            "score": None,
            "threshold": threshold,
            "passed": False,
            "critique": "Grader returned incomplete facet scores.",
            "notes_sha256": sha,
        }
    score, passed = _evaluate_scores(
        extracted, facets=facets, threshold=threshold, action=action, thesis_then=thesis_then
    )
    critique = _clean_text(str(body.get("critique") or "")) or ""
    return {
        "status": "graded",
        "rubric": RUBRIC.name,
        "scores": extracted,
        "score": score,
        "threshold": threshold,
        "passed": passed,
        "critique": critique,
        "notes_sha256": sha,
    }


def _stored_grade(row: sqlite3.Row) -> dict[str, Any] | None:
    raw = row["clarity_json"]
    if not raw or not isinstance(raw, str):
        return None
    try:
        loaded: object = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    grade_obj = cast(dict[str, Any], loaded)
    if grade_obj.get("status") != "graded":
        return None
    if grade_obj.get("notes_sha256") != _notes_sha(row["notes"]):
        return None
    return grade_obj


def _grade_fields(graded: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "clarity_score": float(graded["score"]) if graded.get("score") is not None else None,
        "clarity_json": json.dumps(graded, sort_keys=True),
        "graded_at": _now(),
    }


def grade(
    store: KernelStore,
    grader: Grader,
    *,
    decision_id: int | None = None,
    force: bool = False,
    limit: int | None = None,
    only_with_notes: bool = False,
) -> dict[str, Any]:
    """Grade one or all ungraded non-``size`` decisions, caching by ``notes_sha256``.
    When ``limit`` is set, evaluates newest ungraded rows first and stops after ``limit``
    attempts (useful for bounded background backfill)."""
    rows = (
        store.decisions(ids=[decision_id])
        if decision_id is not None
        else store.decisions(statuses=("active", "needs_why"))
    )
    if decision_id is not None and not rows:
        raise ValueError(f"no decision {decision_id}")
    if limit is not None and decision_id is None:
        rows = sorted(rows, key=lambda r: int(r["id"]), reverse=True)
    counts = {"graded": 0, "skipped": 0, "degraded": 0}
    results: list[dict[str, Any]] = []
    for row in rows:
        if limit is not None and (counts["graded"] + counts["degraded"]) >= limit:
            break
        if str(row["action"]) == "size":
            counts["skipped"] += 1
            continue
        if not force and _stored_grade(row) is not None:
            counts["skipped"] += 1
            continue
        if only_with_notes and not _clean_text(row["notes"]):
            counts["skipped"] += 1
            continue
        ticker = str(row["ticker"] or "").upper()
        day = str(row["decided_on"])
        th = thesis_at(store, row["issuer_id"], day)
        res = grade_text(
            row["notes"],
            ticker=ticker or "UNKNOWN",
            action=str(row["action"]),
            decided_on=day,
            thesis_then=th,
            size_usd=float(row["size_usd"]) if row["size_usd"] is not None else None,
            target_weight_pct=(
                float(row["target_weight_pct"]) if row["target_weight_pct"] is not None else None
            ),
            grader=grader,
        )
        if res["status"] != "graded":
            counts["degraded"] += 1
        else:
            own = not store.in_transaction
            if own:
                store.begin()
            store.update_decision(int(row["id"]), _grade_fields(res))
            if own:
                store.commit()
            counts["graded"] += 1
        results.append(
            {
                "id": int(row["id"]),
                "ticker": ticker,
                "score": res["score"],
                "passed": res["passed"],
                "critique": res["critique"],
                "status": res["status"],
            }
        )
    return counts | {"results": results}


def _check_expect(res: Mapping[str, Any], expect: Mapping[str, Any]) -> bool:
    if res.get("status") != "graded":
        return False
    score = float(res["score"])
    scores = cast(dict[str, float], res.get("scores") or {})
    if "passed" in expect and bool(res["passed"]) != bool(expect["passed"]):
        return False
    if "min_score" in expect and score < float(expect["min_score"]):
        return False
    if "max_score" in expect and score > float(expect["max_score"]):
        return False
    for key, bound in expect.items():
        if key in {"passed", "min_score", "max_score"}:
            continue
        if key.startswith("max_"):
            facet = key[4:]
            if scores.get(facet, 1.0) > float(bound):
                return False
        elif key.startswith("min_"):
            facet = key[4:]
            if scores.get(facet, 0.0) < float(bound):
                return False
        elif scores.get(key) != float(bound):
            return False
    return True


def run_eval_cases(
    grader: Grader | None = None, *, rubric_text: str | None = None
) -> dict[str, Any]:
    """Run deterministic rubric checks (always) and live golden calibration (when ``grader``
    is supplied)."""
    _, threshold, facets = _parse_rubric(rubric_text)
    loaded: object = json.loads(GOLDEN.read_text(encoding="utf-8"))
    spec = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    cases = cast(list[dict[str, Any]], spec.get("cases") or [])

    if grader is None:
        # Deterministic checks: rubric schema, empty-note short-circuit, critical failures,
        # and golden fixture validity.
        checks: list[dict[str, Any]] = []
        rubric_ok = facets == ["variant", "falsifiability", "coherence"] and 0.5 <= threshold <= 1.0
        checks.append({"id": "rubric_schema", "passed": rubric_ok})

        empty_res = grade_text(None, ticker="AVDV", action="buy", decided_on="2026-11-08")
        checks.append(
            {
                "id": "empty_note_zero",
                "passed": empty_res["score"] == 0.0 and empty_res["passed"] is False,
            }
        )

        # Critical failure 1: falsifiability == 0.0 fails even if variant=1, coherence=1 (avg 0.67)
        s1, p1 = _evaluate_scores(
            {"variant": 1.0, "falsifiability": 0.0, "coherence": 1.0},
            facets=facets,
            threshold=threshold,
            action="buy",
            thesis_then="intact",
        )
        checks.append({"id": "critical_falsifiability_zero", "passed": s1 >= 0.66 and not p1})

        # Critical failure 2: buying broken thesis with coherence == 0.0 fails even if avg >= 0.67
        s2, p2 = _evaluate_scores(
            {"variant": 1.0, "falsifiability": 1.0, "coherence": 0.0},
            facets=facets,
            threshold=threshold,
            action="buy",
            thesis_then="broken",
        )
        checks.append({"id": "critical_broken_thesis_buy", "passed": s2 >= 0.66 and not p2})

        # Golden file covers both passing and failing cases + an empty-note case
        pass_n = sum(1 for c in cases if c.get("expect", {}).get("passed") is True)
        fail_n = sum(1 for c in cases if c.get("expect", {}).get("passed") is False)
        empty_n = sum(1 for c in cases if not c.get("notes"))
        checks.append(
            {
                "id": "golden_fixture_coverage",
                "passed": pass_n >= 3 and fail_n >= 3 and empty_n >= 1,
            }
        )
        return {
            "mode": "deterministic",
            "cases": len(checks),
            "passed": sum(1 for c in checks if c["passed"]),
            "results": checks,
        }

    results: list[dict[str, Any]] = []
    for case in cases:
        ctx = cast(dict[str, Any], case["context"])
        res = grade_text(
            case.get("notes"),
            ticker=str(ctx["ticker"]),
            action=str(ctx["action"]),
            decided_on=str(ctx["decided_on"]),
            thesis_then=ctx.get("thesis_then"),
            size_usd=ctx.get("size_usd"),
            target_weight_pct=ctx.get("target_weight_pct"),
            grader=grader,
        )
        ok = _check_expect(res, cast(dict[str, Any], case["expect"]))
        results.append(
            {
                "id": str(case["id"]),
                "passed": ok,
                "score": res["score"],
                "grade_passed": res["passed"],
                "scores": res["scores"],
                "critique": res["critique"],
            }
        )
    return {
        "mode": "graded",
        "cases": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "results": results,
    }


# --- Capture, ±30d multi-note collation, lifecycle & monthly trade sync -----------------------


def _find_collation_target(
    store: KernelStore, issuer_id: int, side: str, day: str
) -> sqlite3.Row | None:
    target_dt = dt.date.fromisoformat(day)
    start = (target_dt - dt.timedelta(days=MATCH_DAYS)).isoformat()
    end = (target_dt + dt.timedelta(days=MATCH_DAYS)).isoformat()
    candidates = [
        r
        for r in store.decisions(issuer_id=issuer_id, statuses=("needs_why", "active"))
        if _side(str(r["action"])) == side
        and str(r["action"]) != "size"
        and start <= str(r["decided_on"])[:10] <= end
    ]
    if not candidates:
        return None
    # Prefer an unexplained fill (`needs_why`) first, then the closest date.
    return min(
        candidates,
        key=lambda r: (
            0 if r["status"] == "needs_why" else 1,
            abs((dt.date.fromisoformat(str(r["decided_on"])[:10]) - target_dt).days),
        ),
    )


def record(
    store: KernelStore,
    *,
    ticker: str,
    action: str,
    note: str | None = None,
    decided_on: str | None = None,
    size_usd: float | None = None,
    target_weight_pct: float | None = None,
    source: str = "owner",
    fill_group: str | None = None,
    allow_thin: bool = False,
    collate: bool = True,
    grader: Grader | None = None,
) -> int:
    """Record one investment decision or sizing target, collating onto any matching trade within
    +/- 30 days and gating on the LLM clarity rubric unless ``allow_thin=True``."""
    sym = issuers.issuer_ticker(ticker)
    if not sym:
        raise ValueError("a decision needs a ticker")
    act = action.strip().lower()
    if act not in ACTIONS:
        raise ValueError(f"unknown action {action!r}; one of {', '.join(ACTIONS)}")
    _validate_target(target_weight_pct)
    day = (decided_on or dt.date.today().isoformat())[:10]
    dt.date.fromisoformat(day)  # validate ISO date

    clean = _clean_text(note)
    if act == "size":
        if target_weight_pct is None:
            raise ValueError("a size decision needs --target-weight (0-100)")
        if clean is None:
            clean = f"target weight {target_weight_pct:g}%"
    elif source == "owner" and clean is None:
        raise ValueError("an owner decision needs a --note")

    issuer_id = store.issuer_id(sym)
    target = (
        _find_collation_target(store, issuer_id, _side(act), day)
        if (collate and source == "owner" and act in (BUYS | SELLS) and issuer_id is not None)
        else None
    )
    target_day = str(target["decided_on"])[:10] if target is not None else day
    combined = (
        _append_note(target["notes"], day, clean)
        if (target is not None and clean is not None)
        else (_dated_note(day, clean) if clean is not None else None)
    )

    graded: dict[str, Any] | None = None
    if grader is not None and act != "size" and combined is not None:
        th = thesis_at(store, issuer_id, target_day)
        eff_size = (
            abs(float(size_usd))
            if size_usd is not None
            else (
                float(target["size_usd"])
                if target is not None and target["size_usd"] is not None
                else None
            )
        )
        graded = grade_text(
            combined,
            ticker=sym,
            action=str(target["action"]) if target is not None else act,
            decided_on=target_day,
            thesis_then=th,
            size_usd=eff_size,
            target_weight_pct=target_weight_pct,
            grader=grader,
        )
        if graded["status"] != "graded":
            raise ValueError("clarity grader returned incomplete scores; decision not saved")
        if not graded["passed"] and not allow_thin:
            raise ClarityGateError(graded)

    own = not store.in_transaction
    if own:
        store.begin()
    if target is not None:
        fields: dict[str, Any] = {"notes": combined, "status": "active"}
        if size_usd is not None and target["size_usd"] is None:
            fields["size_usd"] = abs(float(size_usd))
        if target_weight_pct is not None:
            fields["target_weight_pct"] = float(target_weight_pct)
        if graded is not None:
            fields |= _grade_fields(graded)
        store.update_decision(int(target["id"]), fields)
        if own:
            store.commit()
        return int(target["id"])

    ensured_id = store.ensure_issuer(sym)
    prior_size_ids: list[int] = []
    if act == "size" and target_weight_pct is not None:
        prior_size_ids = [
            int(r["id"])
            for r in store.decisions(issuer_id=ensured_id, status="active")
            if r["action"] == "size" and r["target_weight_pct"] is not None
        ]
    status = "active" if (combined is not None or act == "size") else "needs_why"
    extra = (
        _grade_fields(graded)
        if graded is not None
        else {
            "clarity_score": 0.0 if status == "needs_why" else None,
            "clarity_json": None,
            "graded_at": None,
        }
    )
    decision_id = store.insert_one(
        "decisions",
        {
            "issuer_id": ensured_id,
            "decided_on": day,
            "action": act,
            "size_usd": abs(float(size_usd)) if size_usd is not None else None,
            "target_weight_pct": (
                float(target_weight_pct) if target_weight_pct is not None else None
            ),
            "notes": combined,
            "source": source,
            "fill_group": fill_group,
            "status": status,
            "supersedes_id": None,
            "review_outcome": None,
            "review_note": None,
            "created_at": _now(),
            "reviewed_at": None,
            **extra,
        },
    )
    for old_id in prior_size_ids:
        store.update_decision(old_id, {"status": "superseded"})
    if own:
        store.commit()
    return decision_id


def explain(
    store: KernelStore,
    decision_id: int,
    *,
    note: str,
    decided_on: str | None = None,
    target_weight_pct: float | None = None,
    allow_thin: bool = False,
    grader: Grader | None = None,
) -> int:
    """Attach a dated note onto an existing ``needs_why`` or ``active`` decision by id."""
    rows = store.decisions(ids=[decision_id])
    if not rows:
        raise ValueError(f"no decision {decision_id}")
    row = rows[0]
    if row["status"] not in {"needs_why", "active"}:
        raise ValueError(f"decision {decision_id} is {row['status']}; cannot attach a note")
    clean = _clean_text(note)
    if clean is None:
        raise ValueError("explain needs a non-empty --note")
    _validate_target(target_weight_pct)
    day = (decided_on or dt.date.today().isoformat())[:10]
    dt.date.fromisoformat(day)
    combined = _append_note(row["notes"], day, clean)

    graded: dict[str, Any] | None = None
    if grader is not None and str(row["action"]) != "size":
        th = thesis_at(store, row["issuer_id"], str(row["decided_on"]))
        graded = grade_text(
            combined,
            ticker=str(row["ticker"] or "UNKNOWN"),
            action=str(row["action"]),
            decided_on=str(row["decided_on"]),
            thesis_then=th,
            size_usd=float(row["size_usd"]) if row["size_usd"] is not None else None,
            target_weight_pct=(
                target_weight_pct if target_weight_pct is not None else row["target_weight_pct"]
            ),
            grader=grader,
        )
        if graded["status"] != "graded":
            raise ValueError("clarity grader returned incomplete scores; note not saved")
        if not graded["passed"] and not allow_thin:
            raise ClarityGateError(graded)

    fields: dict[str, Any] = {"notes": combined, "status": "active"}
    if target_weight_pct is not None:
        fields["target_weight_pct"] = float(target_weight_pct)
    if graded is not None:
        fields |= _grade_fields(graded)
    own = not store.in_transaction
    if own:
        store.begin()
    store.update_decision(decision_id, fields)
    if own:
        store.commit()
    return decision_id


def revise(
    store: KernelStore,
    decision_id: int,
    *,
    note: str | None = None,
    target_weight_pct: float | None = None,
    size_usd: float | None = None,
    allow_thin: bool = False,
    grader: Grader | None = None,
) -> int:
    """Append a dated superseding decision row without overwriting prior ex-ante thinking."""
    rows = store.decisions(ids=[decision_id])
    if not rows:
        raise ValueError(f"no decision {decision_id}")
    old = rows[0]
    if old["status"] != "active":
        raise ValueError(f"decision {decision_id} is {old['status']}; revise an active decision")
    _validate_target(target_weight_pct)
    today = dt.date.today().isoformat()
    clean = _clean_text(note)
    new_notes = _dated_note(today, clean) if clean is not None else old["notes"]
    new_target = target_weight_pct if target_weight_pct is not None else old["target_weight_pct"]
    new_size = abs(float(size_usd)) if size_usd is not None else old["size_usd"]

    graded: dict[str, Any] | None = None
    if grader is not None and str(old["action"]) != "size" and new_notes is not None:
        th = thesis_at(store, old["issuer_id"], today)
        graded = grade_text(
            str(new_notes),
            ticker=str(old["ticker"] or "UNKNOWN"),
            action=str(old["action"]),
            decided_on=today,
            thesis_then=th,
            size_usd=float(new_size) if new_size is not None else None,
            target_weight_pct=float(new_target) if new_target is not None else None,
            grader=grader,
        )
        if graded["status"] != "graded":
            raise ValueError("clarity grader returned incomplete scores; revision not saved")
        if not graded["passed"] and not allow_thin:
            raise ClarityGateError(graded)

    extra = (
        _grade_fields(graded)
        if graded is not None
        else {"clarity_score": None, "clarity_json": None, "graded_at": None}
    )
    own = not store.in_transaction
    if own:
        store.begin()
    new_id = store.insert_one(
        "decisions",
        {
            "issuer_id": old["issuer_id"],
            "decided_on": today,
            "action": old["action"],
            "size_usd": new_size,
            "target_weight_pct": new_target,
            "notes": new_notes,
            "source": "owner",
            "fill_group": None,
            "status": "active",
            "supersedes_id": decision_id,
            "review_outcome": None,
            "review_note": None,
            "created_at": _now(),
            "reviewed_at": None,
            **extra,
        },
    )
    store.update_decision(decision_id, {"status": "superseded"})
    if own:
        store.commit()
    return new_id


def review(
    store: KernelStore,
    decision_id: int,
    *,
    outcome: str | None = None,
    note: str | None = None,
) -> int:
    """Record ex-post review judgment on an active decision without mutating ex-ante notes."""
    rows = store.decisions(ids=[decision_id])
    if not rows:
        raise ValueError(f"no decision {decision_id}")
    if rows[0]["status"] not in {"active", "needs_why"}:
        raise ValueError(f"decision {decision_id} is {rows[0]['status']}; review an active row")
    if outcome is not None and outcome not in REVIEW_OUTCOMES:
        raise ValueError(f"unknown review outcome {outcome!r}; one of {', '.join(REVIEW_OUTCOMES)}")
    clean_note = _clean_text(note)
    if outcome is None and clean_note is None:
        raise ValueError("review needs --outcome or --note")
    fields: dict[str, Any] = {"reviewed_at": _now()}
    if outcome is not None:
        fields["review_outcome"] = outcome
    if clean_note is not None:
        fields["review_note"] = clean_note
    own = not store.in_transaction
    if own:
        store.begin()
    store.update_decision(decision_id, fields)
    if own:
        store.commit()
    return decision_id


def archive(store: KernelStore, decision_id: int) -> int:
    rows = store.decisions(ids=[decision_id])
    if not rows:
        raise ValueError(f"no decision {decision_id}")
    own = not store.in_transaction
    if own:
        store.begin()
    store.update_decision(decision_id, {"status": "archived"})
    if own:
        store.commit()
    return decision_id


def targets(store: KernelStore) -> dict[str, float]:
    """Latest active owner target weight (%) per ticker, feeding ``risk.targets``."""
    out: dict[str, float] = {}
    for row in reversed(store.decisions(status="active")):
        if row["ticker"] and row["target_weight_pct"] is not None:
            out[str(row["ticker"]).upper()] = float(row["target_weight_pct"])
    return out


def from_fills(store: KernelStore, fills: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Ingest material single-name and active-sleeve tracker fills grouped by calendar month
    (``<TICKER>:<YYYY-MM>:<buy|sell>``), collating with notes within +/- 30 days."""
    counts = {"matched": 0, "recorded": 0, "known": 0, "skipped": 0}
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for fill in fills:
        kind = str(fill.get("type") or "").lower()
        raw_ticker = str(fill.get("ticker") or "").strip().upper()
        raw_date = str(fill.get("date") or "")[:10]
        if not raw_ticker or kind not in {"buy", "sell"} or len(raw_date) < 7:
            counts["skipped"] += 1
            continue
        if (
            fill.get("option_contract")
            or raw_ticker in CASH_SWEEPS
            or raw_ticker in PASSIVE_ETFS
            or issuers.is_option_symbol(raw_ticker)
        ):
            counts["skipped"] += 1
            continue
        groups.setdefault(f"{raw_ticker}:{raw_date[:7]}:{kind}", []).append(fill)

    existing = store.decisions(statuses=("active", "needs_why"))
    own = not store.in_transaction
    if own:
        store.begin()
    for group, members in sorted(groups.items()):
        ticker, _month, kind = group.split(":")
        days = sorted(str(m["date"])[:10] for m in members)
        first_day, last_day = days[0], days[-1]
        amounts = [abs(float(m["amount"])) for m in members if m.get("amount") is not None]
        total_usd = round(sum(amounts), 2) if amounts else None
        if total_usd is not None and total_usd < MIN_FILL_USD:
            counts["skipped"] += 1
            continue
        known = store.decision_by_fill_group(group)
        if known is not None:
            if total_usd is not None and known["size_usd"] != total_usd:
                store.update_decision(int(known["id"]), {"size_usd": total_usd})
            counts["known"] += 1
            continue
        start = (dt.date.fromisoformat(first_day) - dt.timedelta(days=MATCH_DAYS)).isoformat()
        end = (dt.date.fromisoformat(last_day) + dt.timedelta(days=MATCH_DAYS)).isoformat()
        match = next(
            (
                r
                for r in existing
                if str(r["ticker"] or "").upper() == ticker
                and _side(str(r["action"])) == kind
                and str(r["action"]) != "size"
                and r["fill_group"] is None
                and start <= str(r["decided_on"])[:10] <= end
            ),
            None,
        )
        if match is not None:
            patch: dict[str, Any] = {"fill_group": group}
            if total_usd is not None:
                patch["size_usd"] = total_usd
            store.update_decision(int(match["id"]), patch)
            existing = [r for r in existing if int(r["id"]) != int(match["id"])]
            counts["matched"] += 1
            continue
        new_id = record(
            store,
            ticker=ticker,
            action=kind,
            decided_on=first_day,
            size_usd=total_usd,
            source="tracker",
            fill_group=group,
            collate=False,
        )
        counts["recorded"] += 1
        existing.extend(store.decisions(ids=[new_id]))
    if own:
        store.commit()
    return counts


def sync(store: KernelStore, base: str | None, today: dt.date | None = None) -> dict[str, Any]:
    """Pull tracker fills and ingest material unmatched monthly trades into ``decisions``."""
    as_of = today or dt.date.today()
    start = (as_of - dt.timedelta(days=180)).isoformat()
    try:
        payload = roster.fetch(
            base or roster.TRACKER_URL, f"/api/v1/transactions?start_date={start}&limit=500"
        )
    except roster.TrackerError as error:
        return {"status": "tracker_unavailable", "reason": str(error), "as_of": as_of.isoformat()}
    fills = roster.records(payload, "transactions")
    counts = from_fills(store, fills)
    return {"status": "ok", "fills": len(fills), **counts}


# --- Deterministic SPY scorecard + LLM-graded 2x2 Process-vs-Outcome Matrix -------------------


def _group_stats(label: str, items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    scored = [x for x in items if x["right"] is not None]
    wins = sum(1 for x in scored if x["right"])
    s90 = [x for x in items if x["signed_d90"] is not None]
    s180 = [x for x in items if x["signed_d180"] is not None]
    return {
        "label": label,
        "count": len(items),
        "scored": len(scored),
        "wins": wins,
        "hit_pct": round(wins / len(scored) * 100.0, 1) if scored else None,
        "avg_alpha_pts": (
            round(sum(float(x["signed_alpha"]) for x in scored) / len(scored), 1)
            if scored
            else None
        ),
        "avg_d90_pts": (
            round(sum(float(x["signed_d90"]) for x in s90) / len(s90), 1) if s90 else None
        ),
        "avg_d180_pts": (
            round(sum(float(x["signed_d180"]) for x in s180) / len(s180), 1) if s180 else None
        ),
    }


def scorecard(store: KernelStore, on: str) -> dict[str, Any]:
    """Compute deterministic SPY outcomes paired with stored LLM clarity grades as of ``on``."""
    today = dt.date.fromisoformat(on)
    index = risk.closes(store, BENCHMARK, on)
    px_cache: dict[str, list[tuple[str, float]]] = {}

    def px(sym: str) -> list[tuple[str, float]]:
        if sym not in px_cache:
            px_cache[sym] = risk.closes(store, sym, on)
        return px_cache[sym]

    all_rows = list(reversed(store.decisions(statuses=("active", "needs_why"))))
    scored_rows: list[dict[str, Any]] = []
    for row in all_rows:
        action = str(row["action"])
        if action == "size" or str(row["decided_on"]) > on:
            continue
        ticker = str(row["ticker"] or "").upper()
        if not ticker or ticker in CASH_SWEEPS:
            continue
        day = dt.date.fromisoformat(str(row["decided_on"]))
        side = _side(action)
        closes = px(ticker)
        to_date = audit.rel_return(closes, index, str(row["decided_on"]), on)
        is_long = side in {"buy", "hold"}
        signed_alpha = (to_date if is_long else -to_date) if to_date is not None else None
        right = (signed_alpha > 0) if (signed_alpha is not None and signed_alpha != 0) else None

        horizons: dict[str, float | None] = {}
        for days in HORIZONS:
            end = day + dt.timedelta(days=days)
            raw = (
                audit.rel_return(closes, index, str(row["decided_on"]), end.isoformat())
                if end <= today
                else None
            )
            horizons[f"d{days}"] = raw
            horizons[f"signed_d{days}"] = (raw if is_long else -raw) if raw is not None else None

        th = thesis_at(store, row["issuer_id"], str(row["decided_on"]))
        has_note = bool(_clean_text(row["notes"]))
        stored = _stored_grade(row)
        if not has_note:
            grade_state = "thin"
            clarity_score: float | None = 0.0
            clarity_critique: str | None = "Unexplained trade: no note recorded."
            clarity_facets: dict[str, float] | None = None
        elif stored is not None:
            grade_state = "sound" if stored.get("passed") else "thin"
            clarity_score = float(stored["score"]) if stored.get("score") is not None else None
            clarity_critique = str(stored.get("critique") or "") or None
            clarity_facets = cast(dict[str, float], stored.get("scores") or {})
        else:
            grade_state = "ungraded"
            clarity_score = None
            clarity_critique = None
            clarity_facets = None

        flags: list[str] = []
        if row["status"] == "needs_why" or not has_note:
            flags.append("missing_note")
        if side == "buy" and th == "broken":
            flags.append("bought_on_broken_thesis")

        bucket = (
            "passive_etf"
            if ticker in PASSIVE_ETFS
            else "active_etf"
            if ticker in ACTIVE_ETFS
            else "single_name"
        )
        quadrant: str | None = None
        if bucket != "passive_etf" and right is not None and grade_state in {"sound", "thin"}:
            if grade_state == "sound" and right:
                quadrant = "Earned Win"
            elif grade_state == "thin" and right:
                quadrant = "Lucky Win"
            elif grade_state == "sound" and not right:
                quadrant = "Sound Process / Early"
            else:
                quadrant = "Unforced Error"

        scored_rows.append(
            {
                "id": int(row["id"]),
                "ticker": ticker,
                "decided_on": str(row["decided_on"]),
                "action": action,
                "side": side,
                "status": str(row["status"]),
                "size_usd": row["size_usd"],
                "target_weight_pct": row["target_weight_pct"],
                "notes": row["notes"],
                "thesis_then": th,
                "to_date": to_date,
                "signed_alpha": signed_alpha,
                "right": right,
                "grade_state": grade_state,
                "clarity_score": clarity_score,
                "clarity_facets": clarity_facets,
                "clarity_critique": clarity_critique,
                "quadrant": quadrant,
                "process_flags": flags,
                "review_outcome": row["review_outcome"],
                "review_note": row["review_note"],
                "bucket": bucket,
                **horizons,
            }
        )

    scorable = [r for r in scored_rows if r["bucket"] != "passive_etf"]
    quadrants = {}
    for name in QUADRANT_ORDER:
        members = [r for r in scorable if r["quadrant"] == name]
        quadrants[name] = {
            "count": len(members),
            "avg_alpha_pts": (
                round(sum(float(x["signed_alpha"]) for x in members) / len(members), 1)
                if members
                else None
            ),
            "ids": [int(x["id"]) for x in members],
        }

    sound = [r for r in scorable if r["grade_state"] == "sound"]
    thin = [r for r in scorable if r["grade_state"] == "thin"]
    ungraded = [r for r in scorable if r["grade_state"] == "ungraded"]
    by_clarity = [
        _group_stats("Sound Process (passed rubric)", sound),
        _group_stats("Thin / Unexplained", thin),
    ]
    if ungraded:
        by_clarity.append(_group_stats("Ungraded (run decisions grade)", ungraded))
    sound_alpha, thin_alpha = by_clarity[0]["avg_alpha_pts"], by_clarity[1]["avg_alpha_pts"]
    clarity_edge = (
        round(float(sound_alpha) - float(thin_alpha), 1)
        if sound_alpha is not None and thin_alpha is not None
        else None
    )

    by_action = [
        _group_stats("Buys & Adds", [r for r in scorable if r["side"] == "buy"]),
        _group_stats("Sells & Trims", [r for r in scorable if r["side"] == "sell"]),
        _group_stats("Holds & Passes", [r for r in scorable if r["side"] in {"hold", "pass"}]),
    ]

    counts_by_ticker = Counter(r["ticker"] for r in scorable)
    by_repeat = [
        _group_stats(f"{sym} ({cnt} calls)", [r for r in scorable if r["ticker"] == sym])
        for sym, cnt in counts_by_ticker.most_common()
        if cnt >= REPEAT
    ]

    inbox = [
        {
            "id": r["id"],
            "ticker": r["ticker"],
            "decided_on": r["decided_on"],
            "action": r["action"],
            "size_usd": r["size_usd"],
            "thesis_then": r["thesis_then"],
            "flags": r["process_flags"],
        }
        for r in scored_rows
        if r["status"] == "needs_why"
    ]
    unpriced = sorted({r["ticker"] for r in scorable if r["to_date"] is None})
    return {
        "as_of": on,
        "benchmark": BENCHMARK,
        "totals": {
            "decisions": len(scored_rows),
            "scorable": len(scorable),
            "priced": sum(1 for r in scorable if r["right"] is not None),
            "graded": len(sound) + len(thin),
            "ungraded": len(ungraded),
            "unexplained": len(inbox),
        },
        "quadrants": quadrants,
        "clarity_edge_pts": clarity_edge,
        "by_clarity": by_clarity,
        "by_action": by_action,
        "by_repeat": by_repeat,
        "inbox": inbox,
        "unpriced": unpriced,
        "decisions": scored_rows,
    }


def evidence(store: KernelStore, on: str) -> dict[str, Any]:
    """Structured evidence packet for ``tenets.distill``: every cited figure lives here."""
    found = scorecard(store, on)
    return {
        "as_of": found["as_of"],
        "benchmark": found["benchmark"],
        "totals": found["totals"],
        "quadrants": found["quadrants"],
        "clarity_edge_pts": found["clarity_edge_pts"],
        "by_clarity": found["by_clarity"],
        "by_action": found["by_action"],
        "by_repeat": found["by_repeat"],
        "decisions": [
            {
                "id": d["id"],
                "ticker": d["ticker"],
                "decided_on": d["decided_on"],
                "action": d["action"],
                "size_usd": d["size_usd"],
                "thesis_then": d["thesis_then"],
                "grade_state": d["grade_state"],
                "clarity_score": d["clarity_score"],
                "clarity_critique": d["clarity_critique"],
                "quadrant": d["quadrant"],
                "signed_alpha": d["signed_alpha"],
                "signed_d90": d["signed_d90"],
                "signed_d180": d["signed_d180"],
                "notes": d["notes"],
                "review_outcome": d["review_outcome"],
            }
            for d in found["decisions"]
        ],
    }


def _fmt_pts(val: float | None) -> str:
    return "—" if val is None else f"{val:+.1f} pt"


def _fmt_table(title: str, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    if not rows:
        return []
    lines = [
        "",
        title,
        f"  {'Group':<32} {'Calls':>5}  {'Hit':<14} {'Avg alpha':>10} {'180d':>10}",
    ]
    for r in rows:
        hit = f"{r['wins']}/{r['scored']} ({r['hit_pct']:.0f}%)" if r["scored"] else "—"
        lines.append(
            f"  {r['label']!s:<32} {int(r['count']):>5}  {hit:<14} "
            f"{_fmt_pts(r['avg_alpha_pts']):>10} {_fmt_pts(r['avg_d180_pts']):>10}"
        )
    return lines


def format_scorecard(found: Mapping[str, Any]) -> str:
    """Human-readable Layout A scorecard for terminal and agent-skill coaching."""
    totals = cast(dict[str, int], found["totals"])
    lines = [
        f"Process & Clarity Scorecard vs {found['benchmark']} as of {found['as_of']} "
        f"({totals['decisions']} decisions, {totals['unexplained']} unexplained, "
        f"{totals['ungraded']} ungraded)",
        "",
        "2x2 Process vs Outcome",
    ]
    quads = cast(dict[str, dict[str, Any]], found["quadrants"])
    for name in QUADRANT_ORDER:
        q = quads[name]
        lines.append(
            f"  {name:<24} {int(q['count']):>3} calls   avg {_fmt_pts(q['avg_alpha_pts'])}"
        )
    if found["clarity_edge_pts"] is not None:
        lines.append(
            f"  Clarity edge (sound minus thin): {_fmt_pts(float(found['clarity_edge_pts']))}"
        )
    if totals["ungraded"]:
        lines.append(
            f"  Note: {totals['ungraded']} documented decision(s) await LLM grading "
            "(run `python -m kernel decisions grade --db <db>`)."
        )
    lines += _fmt_table("By Clarity", found["by_clarity"])
    lines += _fmt_table("By Action", found["by_action"])
    lines += _fmt_table("Repeated Names", found["by_repeat"])
    inbox = cast(list[dict[str, Any]], found["inbox"])
    if inbox:
        lines += ["", f"Unexplained Trades Inbox ({len(inbox)})"]
        for item in inbox[:10]:
            amt = f"${float(item['size_usd']):,.0f}" if item["size_usd"] is not None else "—"
            warn = " [BROKEN THESIS]" if "bought_on_broken_thesis" in item["flags"] else ""
            lines.append(
                f"  #{item['id']:<4} {item['decided_on']}  {str(item['action']).upper():<5} "
                f"{item['ticker']:<6} {amt:>10}{warn}"
            )
    if found["unpriced"]:
        lines += ["", "No stored price: " + ", ".join(found["unpriced"])]
    return "\n".join(lines)


def format_inbox(rows: Sequence[Mapping[str, Any]], store: KernelStore | None = None) -> str:
    if not rows:
        return "No unexplained trades in the inbox."
    lines = [f"Unexplained trades ({len(rows)}):"]
    for row in rows:
        amt = f"${float(row['size_usd']):,.0f}" if row.get("size_usd") is not None else "—"
        th_val = (
            thesis_at(store, row.get("issuer_id"), str(row["decided_on"]))
            if store is not None
            else None
        )
        th = f" thesis={th_val}" if th_val else ""
        lines.append(
            f"  #{row['id']}  {row['decided_on']}  {str(row['action']).upper():<5} "
            f"{row['ticker'] or '—'!s:<6} {amt:>10}{th}"
        )
    return "\n".join(lines)


# --- CLI registration & dispatch --------------------------------------------------------------


def live_grader(store: KernelStore, purpose: str = "decision_clarity") -> Grader:
    def run_llm(prompt: str, ticker: str) -> str:
        return llm.call(store, prompt, ticker=ticker, purpose=purpose).text

    return run_llm


_live_grader = live_grader


def register(commands: Any) -> None:
    """Add ``decisions`` to ``kernel``'s parser."""
    sub = commands.add_parser(
        "decisions",
        help="ex-ante investment decisions, monthly trade collation, clarity grading, and scorecard",
    )
    sub.add_argument(
        "verb",
        choices=[
            "record",
            "explain",
            "revise",
            "review",
            "archive",
            "grade",
            "list",
            "inbox",
            "scorecard",
            "sync",
        ],
    )
    sub.add_argument("--db", type=Path, required=True)
    sub.add_argument("--id", type=int, help="decision id (explain, revise, review, archive, grade)")
    sub.add_argument("--ticker", help="ticker symbol")
    sub.add_argument("--action", choices=ACTIONS, help="record: call type")
    sub.add_argument("--date", dest="decided_on", help="record/explain: YYYY-MM-DD (default today)")
    sub.add_argument("--note", help="free-form decision note (or post-mortem note for review)")
    sub.add_argument(
        "--as-is",
        dest="as_is",
        action="store_true",
        help="override capture clarity gate and save the raw note ungraded",
    )
    sub.add_argument(
        "--new",
        dest="as_new",
        action="store_true",
        help="record: insert a new row instead of collating onto a trade within 30 days",
    )
    sub.add_argument(
        "--force", action="store_true", help="grade: re-grade even when notes are unchanged"
    )
    sub.add_argument("--size-usd", type=float, help="dollar size of the trade")
    sub.add_argument("--target-weight", type=float, help="target portfolio weight percent (0-100)")
    sub.add_argument("--outcome", choices=REVIEW_OUTCOMES, help="review: process-vs-outcome tag")
    sub.add_argument("--status", choices=STATUSES, help="list: filter by status")
    sub.add_argument("--as-of", default=None, help="scorecard: as-of date YYYY-MM-DD")
    sub.add_argument("--tracker", help="sync: Portfolio Tracker URL")
    sub.add_argument("--json", action="store_true", help="emit JSON (inbox, scorecard)")


def run(args: Any) -> int:
    needs_llm = args.verb == "grade" or (
        args.verb in {"record", "explain", "revise"}
        and not args.as_is
        and getattr(args, "action", None) != "size"
    )
    if needs_llm and loop.in_protected_window():
        hint = " (pass --as-is to save ungraded)" if args.verb != "grade" else ""
        print(f"kernel: refused: {loop.PROTECTED}{hint}", file=sys.stderr)
        return 4

    store = KernelStore.open(args.db)
    today = dt.date.today()
    grader = _live_grader(store) if needs_llm else None
    try:
        if args.verb == "record":
            if not args.ticker or not args.action:
                raise ValueError("record needs --ticker and --action")
            made = record(
                store,
                ticker=args.ticker,
                action=args.action,
                note=args.note,
                decided_on=args.decided_on,
                size_usd=args.size_usd,
                target_weight_pct=args.target_weight,
                allow_thin=bool(args.as_is),
                collate=not bool(args.as_new),
                grader=grader,
            )
            print(json.dumps({"id": made}))
        elif args.verb == "explain":
            if args.id is None or not args.note:
                raise ValueError("explain needs --id and --note")
            done = explain(
                store,
                args.id,
                note=args.note,
                decided_on=args.decided_on,
                target_weight_pct=args.target_weight,
                allow_thin=bool(args.as_is),
                grader=grader,
            )
            print(json.dumps({"id": done, "status": "active"}))
        elif args.verb == "revise":
            if args.id is None:
                raise ValueError("revise needs --id")
            new_id = revise(
                store,
                args.id,
                note=args.note,
                target_weight_pct=args.target_weight,
                size_usd=args.size_usd,
                allow_thin=bool(args.as_is),
                grader=grader,
            )
            print(json.dumps({"id": new_id, "supersedes_id": args.id}))
        elif args.verb == "review":
            if args.id is None:
                raise ValueError("review needs --id")
            done = review(store, args.id, outcome=args.outcome, note=args.note)
            print(json.dumps({"id": done}))
        elif args.verb == "archive":
            if args.id is None:
                raise ValueError("archive needs --id")
            print(json.dumps({"id": archive(store, args.id), "status": "archived"}))
        elif args.verb == "grade":
            assert grader is not None
            got = grade(store, grader, decision_id=args.id, force=bool(args.force))
            print(json.dumps(got, indent=2, default=str))
            return 0 if got["degraded"] == 0 else 1
        elif args.verb == "list":
            issuer = store.issuer_id(args.ticker.upper()) if args.ticker else None
            rows = store.decisions(issuer_id=issuer, status=args.status)
            print(json.dumps([dict(r) for r in rows], indent=2, default=str))
        elif args.verb == "inbox":
            rows = [dict(r) for r in store.decisions(status="needs_why")]
            print(
                json.dumps(rows, indent=2, default=str) if args.json else format_inbox(rows, store)
            )
        elif args.verb == "scorecard":
            found = scorecard(store, args.as_of or today.isoformat())
            print(
                json.dumps(found, indent=2, default=str) if args.json else format_scorecard(found)
            )
        elif args.verb == "sync":
            got = sync(store, args.tracker or os.environ.get("PORTFOLIO_TRACKER_URL"), today)
            print(json.dumps(got, indent=2, default=str))
            return 0 if got["status"] == "ok" else 1
    except llm.LLMError as error:
        if error.reason == "protected_window":
            print(f"kernel: refused: {loop.PROTECTED}", file=sys.stderr)
            return 4
        print(f"kernel: {error}", file=sys.stderr)
        return 2
    except ValueError as error:
        print(f"kernel: {error}", file=sys.stderr)
        return 2
    finally:
        store.close()
    return 0
