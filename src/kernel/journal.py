"""``journal.*``: the owner's notes, questions, decisions and position entries.

A journal row is owner state, not a fact: its status changes in place (archive, resolve).
Superseding keeps the old row and links the new one to it (``ref_id``). ``author`` tells the
owner's own words from agent and machine rows (legacy advisor decisions, reconciler entries).

The legacy owner rows were copied once at the K8 cutover, keyed by ``legacy_ref``: the
owner's sizing intents (target weights, add rungs, covered calls) are ``intent`` rows, and
each decision checkpoint a ``decision`` row that names the decisions, intents and ledger
entries it recorded.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Mapping
from typing import Any, cast

from kernel.store import KernelStore

KINDS = (
    "question",
    "decision",
    "watch",
    "assumption",
    "observation",
    "musing",
    "intent",
    "position",
    "thesis_change",
    "tenet",  # tenets.py: an investing tenet, current or proposed
    "prediction",  # predictions.py: a falsifiable prediction judged after its date
    "constraint",  # an affirmed owner limit (legacy owner_profile_facts), shown on /p
)
STATUSES = ("open", "resolved", "superseded", "archived")
ACTIONS = ("archive", "unarchive", "resolve", "reclassify", "set_ticker", "supersede")


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def add(
    store: KernelStore,
    *,
    body: str,
    kind: str = "observation",
    ticker: str | None = None,
    author: str = "owner",
    detail: Mapping[str, Any] | None = None,
    ref_id: int | None = None,
) -> int:
    if kind not in KINDS:
        raise ValueError(f"unknown journal kind {kind!r}; one of {', '.join(KINDS)}")
    if not body.strip():
        raise ValueError("a journal entry needs a body")
    own = not store.in_transaction
    if own:
        store.begin()
    journal_id = store.insert_one(
        "journal",
        {
            "issuer_id": store.ensure_issuer(ticker) if ticker else None,
            "kind": kind,
            "body": body.strip(),
            "created_at": _now(),
            "status": "open",
            "author": author,
            "detail_json": json.dumps(dict(detail), sort_keys=True) if detail else None,
            "ref_id": ref_id,
        },
    )
    if own:
        store.commit()
    return journal_id


# Legacy ``POST /api/sizing-intents``: the fields it took and their bounds. The intents copied
# from legacy at K8 carry the same ``intent_kind`` / ``intent_value`` detail.
INTENT_FIELDS = {"target_weight_pct": (0.0, 100.0), "conviction": (1.0, 5.0)}


def _detail(row: sqlite3.Row) -> dict[str, Any]:
    loaded: object = json.loads(row["detail_json"] or "{}")
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}


def intent(
    store: KernelStore,
    *,
    ticker: str,
    values: Mapping[str, float | None],
    body: str = "",
    author: str = "owner",
) -> list[int]:
    """Record a sizing intent as legacy did: each given field (``INTENT_FIELDS``) is its own
    ``intent`` row and supersedes the open intent of that kind for the ticker (the old row
    stays, ``superseded``; the new one links to it)."""
    given = {k: float(v) for k, v in values.items() if v is not None}
    if not ticker.strip():
        raise ValueError("a sizing intent needs a ticker")
    if not given:
        raise ValueError("a sizing intent needs a target weight % or a conviction (1-5)")
    for name, value in given.items():
        low, high = INTENT_FIELDS.get(name, (None, None))
        if low is None or high is None:
            raise ValueError(f"unknown intent field {name!r}; one of {', '.join(INTENT_FIELDS)}")
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low:g} and {high:g}")
    own = not store.in_transaction
    if own:
        store.begin()
    issuer_id = store.ensure_issuer(ticker.strip().upper())
    made: list[int] = []
    for name, value in given.items():
        older = [
            int(r["id"])
            for r in store.journal(issuer_id=issuer_id, status="open")
            if r["kind"] == "intent" and _detail(r).get("intent_kind") == name
        ]
        made.append(
            store.insert_one(
                "journal",
                {
                    "issuer_id": issuer_id,
                    "kind": "intent",
                    "body": body.strip() or f"{name} {value:g}",
                    "created_at": _now(),
                    "status": "open",
                    "author": author,
                    "detail_json": json.dumps(
                        {"intent_kind": name, "intent_value": value, "supersedes": older},
                        sort_keys=True,
                    ),
                    "ref_id": older[0] if older else None,
                },
            )
        )
        for old in older:
            store.update_journal(old, {"status": "superseded", "updated_at": _now()})
    if own:
        store.commit()
    return made


# --- anchored report comments (legacy ``comments.Anchor``) ---------------------------------
# A comment's anchor lives in ``detail.anchor``: ``kind`` (text, section or kpi), the quoted
# ``quote`` with ``before`` and ``after`` context, its ``section`` heading or ``kpi``, and the
# ``artifact_id`` / ``artifact_kind`` (or ``passage_id``) it was made on. A re-rendered
# readout re-attaches it by quote plus context, else to its section.

ANCHOR_KINDS = ("text", "section", "kpi")
_CONTEXT = 120


def _norm(text: str | None) -> str:
    return " ".join(str(text or "").split())


def anchor(
    *,
    kind: str = "text",
    quote: str | None = None,
    before: str | None = None,
    after: str | None = None,
    section: str | None = None,
    kpi: str | None = None,
    artifact_id: int | None = None,
    artifact_kind: str | None = None,
    passage_id: int | None = None,
) -> dict[str, Any]:
    if kind not in ANCHOR_KINDS:
        raise ValueError(f"unknown anchor kind {kind!r}; one of {', '.join(ANCHOR_KINDS)}")
    found: dict[str, Any] = {
        "kind": kind,
        "quote": _norm(quote)[:500] or None,
        "before": _norm(before)[-_CONTEXT:] or None,
        "after": _norm(after)[:_CONTEXT] or None,
        "section": _norm(section)[:200] or None,
        "kpi": _norm(kpi)[:200] or None,
        "artifact_id": artifact_id,
        "artifact_kind": artifact_kind,
        "passage_id": passage_id,
    }
    if not (found["quote"] or found["section"] or found["kpi"]):
        raise ValueError("an anchor needs a quote, a section or a KPI")
    return {k: v for k, v in found.items() if v is not None}


def comment(store: KernelStore, *, ticker: str | None, body: str, at: Mapping[str, Any]) -> int:
    """One anchored comment as a journal row (a question when it ends with '?')."""
    kind = "question" if body.rstrip().endswith("?") else "observation"
    detail = {"anchor": dict(at), "source": "report_comment"}
    return add(store, body=body, kind=kind, ticker=ticker, detail=detail)


def anchored(store: KernelStore, issuer_id: int) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
    """The issuer's comments that carry an anchor, oldest first; archived ones are left out."""
    out: list[tuple[sqlite3.Row, dict[str, Any]]] = []
    for row in reversed(store.journal(issuer_id=issuer_id)):
        if row["status"] == "archived" or not row["detail_json"]:
            continue
        loaded: object = json.loads(row["detail_json"])
        found = cast(dict[str, Any], loaded).get("anchor") if isinstance(loaded, dict) else None
        if isinstance(found, dict) and found.get("kind") in ANCHOR_KINDS:
            out.append((row, cast(dict[str, Any], found)))
    return out


def _shared(a: str, b: str, *, suffix: bool) -> int:
    count = 0
    for x, y in zip(reversed(a) if suffix else a, reversed(b) if suffix else b, strict=False):
        if x != y:
            break
        count += 1
    return count


def attach(lines: list[tuple[str, bool]], at: Mapping[str, Any]) -> tuple[int | None, str]:
    """Where an anchor sits in a rendered document: ``lines`` are (plain text, is heading).
    Returns (line index, "quote") for the occurrence whose context matches best, else
    (heading index, "section"), else (None, "unplaced")."""
    starts: list[int] = []
    joined = ""
    for text, _ in lines:
        starts.append(len(joined))
        joined += _norm(text) + " "
    for needle in (_norm(at.get("quote")), _norm(at.get("kpi"))):
        if not needle:
            continue
        best: tuple[int, int] | None = None
        position = joined.find(needle)
        while position >= 0:
            score = _shared(joined[:position].rstrip(), _norm(at.get("before")), suffix=True)
            score += _shared(
                joined[position + len(needle) :].lstrip(), _norm(at.get("after")), suffix=False
            )
            if best is None or score > best[0]:
                best = (score, position)
            position = joined.find(needle, position + 1)
        if best is not None:
            line = max(i for i, start in enumerate(starts) if start <= best[1])
            return line, "quote"
    section = _norm(at.get("section")).lower()
    for index, (text, heading) in enumerate(lines):
        if heading and section and _norm(text).lower() == section:
            return index, "section"
    return None, "unplaced"


def act(store: KernelStore, journal_id: int, action: str, value: str | None = None) -> int:
    """Apply one action; return the id of the row the owner now sees (a new one on supersede)."""
    rows = store.journal(ids=[journal_id])
    if not rows:
        raise ValueError(f"no journal entry {journal_id}")
    row = rows[0]
    own = not store.in_transaction
    if own:
        store.begin()
    fields: dict[str, Any] = {"updated_at": _now()}
    result = journal_id
    if action == "archive":
        fields["status"] = "archived"
    elif action == "unarchive":
        fields["status"] = "open"
    elif action == "resolve":
        detail = json.loads(row["detail_json"] or "{}")
        if value:
            detail["resolution_note"] = value
        fields |= {"status": "resolved", "detail_json": json.dumps(detail, sort_keys=True)}
    elif action == "reclassify":
        if value not in KINDS:
            raise ValueError(f"unknown journal kind {value!r}")
        fields["kind"] = value
    elif action == "set_ticker":
        if not value:
            raise ValueError("set_ticker needs a ticker")
        fields["issuer_id"] = store.ensure_issuer(value)
    elif action == "supersede":
        if not value:
            raise ValueError("supersede needs the new body")
        result = store.insert_one(
            "journal",
            {
                "issuer_id": row["issuer_id"],
                "kind": row["kind"],
                "body": value.strip(),
                "created_at": _now(),
                "status": "open",
                "author": "owner",
                "ref_id": journal_id,
            },
        )
        fields["status"] = "superseded"
    else:
        raise ValueError(f"unknown journal action {action!r}; one of {', '.join(ACTIONS)}")
    store.update_journal(journal_id, fields)
    if own:
        store.commit()
    return result


OUTCOMES = ("played_out", "broke", "mixed", "unrelated")  # legacy OUTCOME_VOCAB


def grade(
    store: KernelStore,
    journal_id: int,
    *,
    exit_reason: str | None = None,
    lessons: str | None = None,
    outcome: str | None = None,
) -> int:
    """The owner's grading of a closed position, as a superseding row; return its id."""
    rows = store.journal(ids=[journal_id])
    detail = _detail(rows[0]) if rows else {}
    if not rows or rows[0]["kind"] != "position" or not detail.get("exit_date"):
        raise ValueError(f"journal entry {journal_id} is not a closed position")
    if rows[0]["status"] == "superseded":
        raise ValueError(f"journal entry {journal_id} is superseded; grade its newest row")
    if outcome is not None and outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}; one of {', '.join(OUTCOMES)}")
    given = {"exit_reason": exit_reason, "lessons": lessons, "outcome_vs_thesis": outcome}
    marks = {key: value.strip() for key, value in given.items() if value and value.strip()}
    if not marks:
        raise ValueError("grade needs an exit reason, lessons or an outcome")
    own = not store.in_transaction
    if own:
        store.begin()
    row = rows[0]
    new = store.insert_one(
        "journal",
        {
            "issuer_id": row["issuer_id"],
            "kind": row["kind"],
            "body": row["body"],
            "created_at": _now(),
            "status": "resolved",
            "author": "owner",
            "detail_json": json.dumps(detail | marks | {"graded_by": "owner"}, sort_keys=True),
            "ref_id": journal_id,
        },
    )
    store.update_journal(journal_id, {"status": "superseded", "updated_at": _now()})
    if own:
        store.commit()
    return new
