"""``predictions.*``: falsifiable predictions recorded now and judged after their date.

A prediction is a journal row of kind ``prediction`` (legacy ``predictions``). ``detail.due`` is
the first day it can be judged and ``detail.source`` says who made it (``bear_case`` with its
artifact id, or ``owner``). A prediction that names a figure also holds ``metric``,
``comparator`` (``ge``, ``gt``, ``le``, ``lt``, ``eq``, ``range``), ``low``, ``high`` and
``target`` (the quarter end); code judges it against the reported figure with the say-do rules
of ``commitments.judge_value``. Any other due prediction gets one membership call (skill
``grade``) over the readouts and quarterly facts after it was made; the note must pass the gate,
or the prediction stays open. Outcomes follow legacy ``bear_case_grader``: ``met``, ``missed``,
``mixed`` or ``unfalsifiable``. A judged prediction is resolved with its outcome in ``detail``.
Management guidance is not here: it is a ``management_claim`` fact (``commitments``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from kernel import artifacts, commitments, facts, journal, loop
from kernel.legacy_sync import legacy_rows, open_legacy_read_only
from kernel.store import KernelStore

KIND = "prediction"
OUTCOMES = ("met", "missed", "mixed", "unfalsifiable")
BEAR_HORIZON_DAYS = 95  # legacy: a bear-case failure mode is judged after the next print
_CODE_OUTCOME = {"met": "met", "beat": "met"}  # missed, below_range, above_range -> missed
_MODE = re.compile(r"^###\s+(?:\d+[.)]\s*)?(?P<title>.+)$", re.MULTILINE)
_FIELD = re.compile(r"^\s*[-*]?\s*\**(Leading indicator|Refuted if)\**:\s*(.+)$", re.IGNORECASE)
Writer = Callable[[str], str]


def _detail(row: sqlite3.Row) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))


def add(
    store: KernelStore,
    ticker: str,
    body: str,
    *,
    due: str,
    source: Mapping[str, Any] | None = None,
    figure: Mapping[str, Any] | None = None,
    author: str = "owner",
) -> int:
    """Record one prediction. ``figure`` (metric, comparator, low, high, target) lets code
    judge it."""
    detail: dict[str, Any] = {"due": due[:10], "source": dict(source or {"kind": author})}
    if figure:
        if figure.get("comparator") not in commitments.COMPARATORS:
            raise ValueError(f"comparator must be one of {', '.join(commitments.COMPARATORS)}")
        detail |= {k: figure.get(k) for k in ("metric", "comparator", "low", "high", "target")}
    return journal.add(store, body=body, kind=KIND, ticker=ticker, author=author, detail=detail)


def from_bear_case(
    store: KernelStore, ticker: str, artifact_id: int, body: str, *, made: dt.date
) -> list[int]:
    """Each ``###`` failure mode of a saved bear case, as a prediction due after the next
    print (legacy ``materialize_predictions``). Idempotent per artifact."""
    issuer_id = store.issuer_id(ticker)
    if any(
        r["kind"] == KIND and _detail(r).get("source", {}).get("artifact_id") == artifact_id
        for r in store.journal(issuer_id=issuer_id)
    ):
        return []
    marks = list(_MODE.finditer(body))
    made_ids: list[int] = []
    for n, mark in enumerate(marks):
        block = body[mark.end() : marks[n + 1].start() if n + 1 < len(marks) else len(body)]
        block = block.split("\n## ", 1)[0]
        fields = {
            m.group(1).lower(): m.group(2).strip()
            for m in map(_FIELD.match, block.splitlines())
            if m
        }
        text = f"**{mark.group('title').strip()}**"
        for name in ("leading indicator", "refuted if"):
            if name in fields:
                text += f"\n- {name.capitalize()}: {fields[name]}"
        due = (made + dt.timedelta(days=BEAR_HORIZON_DAYS)).isoformat()
        source = {"kind": "bear_case", "artifact_id": artifact_id, "mode": n}
        made_ids.append(add(store, ticker, text, due=due, source=source, author="agent"))
    return made_ids


def due(store: KernelStore, today: dt.date, ticker: str | None = None) -> list[sqlite3.Row]:
    issuer_id = store.issuer_id(ticker) if ticker else None
    return [
        r
        for r in store.journal(issuer_id=issuer_id, status="open")
        if r["kind"] == KIND and str(_detail(r).get("due") or "9999") <= today.isoformat()
    ]


def _code_outcome(store: KernelStore, row: sqlite3.Row) -> tuple[str, int] | str:
    """Judge a figure prediction in code: (outcome, fact id), or why it cannot be yet."""
    d = _detail(row)
    found = [
        f
        for f in facts.get(
            store, str(row["ticker"]), [str(d["metric"])], periods=[str(d["target"])]
        ).facts
        if f.dims == "{}" and f.value is not None
    ]
    if not found:
        return "no reported figure for the target period"
    high = d.get("high")
    claim = commitments.Claim(
        fact_id=0,
        metric_key=str(d["metric"]),
        made=str(row["created_at"])[:10],
        target=str(d["target"]),
        comparator=str(d["comparator"]),
        low=float(d["low"]),
        high=None if high is None else float(high),
        unit=None,
        quote=str(row["body"]),
        speaker=None,
    )
    said = commitments.judge_value(claim, float(found[0].value or 0.0))
    return _CODE_OUTCOME.get(said, "missed"), found[0].fact_id


def grade_evidence(store: KernelStore, row: sqlite3.Row) -> dict[str, Any]:
    """What happened after the prediction: later readouts and quarterly facts, with cites."""
    issuer_id = int(row["issuer_id"])
    made = str(row["created_at"])[:10]
    printed = [a for a in store.artifacts_for(issuer_id, loop.KIND) if str(a["created_at"]) >= made]
    readouts = [
        {"artifact_id": int(a["id"]), "period_end": str(a["period_end"])[:10]}
        | {"body": str((store.artifact_by_id(int(a["id"])) or {"body_md": ""})["body_md"])}
        for a in printed[-2:]
    ]
    found = facts.get(store, str(row["ticker"]), store.issuer_metric_keys(issuer_id)).facts
    later = [
        {"cite": f.cite, "metric": f.metric_label or f.metric_key, "period_end": f.period_end}
        | {"period_type": f.period_type, "value": f.value, "unit": f.unit}
        for f in found
        if f.dims == "{}"
        and f.value is not None
        and (f.period_type or "").startswith("Q")
        and f.period_end >= made[:10]
    ]
    return {"prediction": str(row["body"]), "made": made, "readouts": readouts, "facts": later}


def judge(
    store: KernelStore, today: dt.date, writer: Writer | None, ticker: str | None = None
) -> list[dict[str, Any]]:
    """Judge every due prediction. Without a writer only figure predictions are judged."""
    out: list[dict[str, Any]] = []
    for row in due(store, today, ticker):
        d, ident = _detail(row), int(row["id"])
        note, outcome, cites = "", "", []
        if d.get("metric") and d.get("target"):
            got = _code_outcome(store, row)
            if isinstance(got, str):
                out.append({"id": ident, "status": "open", "reason": got})
                continue
            outcome, note, cites = got[0], f"Judged in code against [f:{got[1]}].", [got[1]]
        elif writer is None:
            out.append({"id": ident, "status": "open", "reason": "needs an LLM grade"})
            continue
        else:
            asked = (
                f"<skill>\n{loop.skill('grade')}\n</skill>\n\n<evidence>\n"
                f"{json.dumps(grade_evidence(store, row), indent=1, default=str)}\n</evidence>"
            )
            reply = writer(asked).strip()
            first, _, rest = reply.partition("\n")
            outcome = first.lower().removeprefix("outcome:").strip().strip("*. ")
            failures, _ = artifacts.check(store, rest, require_case=False)
            if outcome not in OUTCOMES or failures or not rest.strip():
                reason = "bad outcome" if outcome not in OUTCOMES else "gate refused the note"
                out.append({"id": ident, "status": "open", "reason": reason})
                continue
            note = rest.strip()
        detail = d | {"outcome": outcome, "judged_on": today.isoformat(), "note": note}
        own = not store.in_transaction
        store.update_journal(
            ident, {"status": "resolved", "detail_json": json.dumps(detail | {"cites": cites})}
        )
        if own:
            store.commit()
        out.append({"id": ident, "status": "resolved", "outcome": outcome})
    return out


# --- one-time legacy copy ------------------------------------------------------------------

_LEGACY_OUTCOME = {"hit": "met", "beat": "met", "miss": "missed"}


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy ``predictions`` once (read-only), keyed by ``legacy_ref``. Management
    commitments are left out: ``commitments.import_legacy`` carries them as claim facts."""
    source = open_legacy_read_only(legacy_db)
    copied = 0
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        for row in legacy_rows(source, "predictions"):
            ref = f"predictions:{row['id']}"
            if row.get("source_kind") == "mgmt_commitment" or store.journal_by_legacy_ref(ref):
                continue
            outcome = str(row.get("outcome") or "pending")
            keep = ("source_kind", "source_artifact_id", "kpi_name", "comparator", "target_value")
            detail = {k: row.get(k) for k in keep} | {
                "due": str(row.get("target_period") or "")[:10],
                "source": {
                    "kind": row.get("source_kind"),
                    "legacy_artifact_id": row.get("source_artifact_id"),
                },
                "legacy_excerpt": row.get("source_excerpt"),
            }
            if outcome != "pending":
                detail |= {
                    "outcome": _LEGACY_OUTCOME.get(outcome, outcome),
                    "note": row.get("notes"),
                }
            store.insert_one(
                "journal",
                {
                    "issuer_id": store.ensure_issuer(str(row["ticker"]))
                    if row.get("ticker")
                    else None,
                    "kind": KIND,
                    "body": str(row.get("prediction_md") or "").strip() or f"({ref} has no text)",
                    "created_at": str(row.get("made_at") or row.get("created_at") or ""),
                    "updated_at": row.get("evaluated_at"),
                    "status": "open" if outcome == "pending" else "resolved",
                    "author": "machine",
                    "detail_json": json.dumps(detail, sort_keys=True, default=str),
                    "legacy_ref": ref,
                },
            )
            copied += 1
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        source.close()
    if own:
        store.commit()
    return {"predictions": copied}
