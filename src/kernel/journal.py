"""``journal.*``: the owner's notes, questions, decisions and position entries.

A journal row is owner state, not a fact: its status changes in place (archive, resolve).
Superseding keeps the old row and links the new one to it (``ref_id``). ``author`` tells the
owner's own words from agent and machine rows (legacy advisor decisions, reconciler entries).

``import_legacy`` copies the legacy owner rows once, read-only, keyed by ``legacy_ref``
(owner decision 2026-11-29: run it on the host at K8 cutover, after a backup). The owner's
sizing intents (target weights, add rungs, covered calls) become ``intent`` rows, and each
decision checkpoint a ``decision`` row that names the decisions, intents and ledger entries
it recorded.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from kernel.legacy import legacy_rows, note_anchor, open_legacy_read_only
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


# Legacy ``POST /api/sizing-intents``: the fields it took and their bounds. The copied legacy
# intents (``_copy_intents``) carry the same ``intent_kind`` / ``intent_value`` detail.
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


# --- one-time legacy copy ------------------------------------------------------------------

_NOTE_AUTHOR = {"manual": "owner", "comment": "owner", "capture": "owner", "chat": "agent"}
# (legacy table, journal kind or None for the row's own kind, body columns in order of choice)
_TABLES: tuple[tuple[str, str | None, tuple[str, ...]], ...] = (
    ("analyst_notes", None, ("body",)),
    ("decisions", "decision", ("user_notes", "source_prose", "rationale_excerpt")),
    ("position_entries", "position", ("entry_thesis_excerpt", "lessons", "exit_reason")),
    ("thesis_ledger_entries", "thesis_change", ("body",)),
    ("owner_profile_facts", "constraint", ("narrative",)),
)


def _author(table: str, row: Mapping[str, Any]) -> str:
    if table == "analyst_notes":
        return _NOTE_AUTHOR.get(str(row.get("source")), "machine")
    if table == "decisions":
        return "owner" if row.get("decided_by") == "owner" else "machine"
    if table == "position_entries":
        return "owner" if row.get("source") == "manual" else "machine"
    return "owner"


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy owner rows once (read-only source). Idempotent on ``legacy_ref``."""
    source = open_legacy_read_only(legacy_db)
    copied: dict[str, int] = {}
    links: list[tuple[int, str]] = []  # (kernel id, legacy ref it supersedes)
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        for table, kind, body_columns in _TABLES:
            copied[table] = 0
            for row in legacy_rows(source, table):
                ref = f"{table}:{row['id']}"
                if store.journal_by_legacy_ref(ref) is not None:
                    continue
                body = next((str(row[c]) for c in body_columns if row.get(c)), "")
                if not body and table == "owner_profile_facts":
                    body = f"{row.get('key')}: {row.get('value_json')}"
                ticker = row.get("ticker")
                detail = {k: v for k, v in row.items() if k not in {*body_columns, "user_id"}}
                if table == "analyst_notes" and row.get("source") == "comment":
                    shape = note_anchor(row)
                    if shape is not None:
                        detail["anchor"] = shape
                journal_id = store.insert_one(
                    "journal",
                    {
                        "issuer_id": store.ensure_issuer(str(ticker)) if ticker else None,
                        "kind": kind or str(row.get("kind")),
                        "body": body or f"({table} {row['id']} has no text)",
                        "created_at": str(row.get("created_at") or row.get("made_at") or ""),
                        "updated_at": row.get("updated_at"),
                        "status": _status(table, row),
                        "author": _author(table, row),
                        "detail_json": json.dumps(detail, sort_keys=True, default=str),
                        "legacy_ref": ref,
                    },
                )
                copied[table] += 1
                previous = row.get("supersedes_id")
                if previous:
                    links.append((journal_id, f"{table}:{previous}"))
        copied |= _copy_intents(store, source, links)
        copied |= _copy_checkpoints(store, source)
        for journal_id, previous_ref in links:
            target = store.journal_by_legacy_ref(previous_ref)
            if target is not None:
                store.update_journal(journal_id, {"ref_id": int(target["id"])})
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        source.close()
    if own:
        store.commit()
    return copied


def _status(table: str, row: Mapping[str, Any]) -> str:
    if table == "analyst_notes":
        status = str(row.get("status") or "open")
        return status if status in STATUSES else "open"
    if table == "position_entries" and (row.get("exit_date") or row.get("superseded_by_entry_id")):
        return "resolved"
    if table == "decisions" and row.get("outcome_label"):
        return "resolved"
    if table == "owner_profile_facts":
        return "open" if row.get("status") == "affirmed" and row.get("is_latest") else "archived"
    return "open"


def _copy_intents(
    store: KernelStore, source: sqlite3.Connection, links: list[tuple[int, str]]
) -> dict[str, int]:
    """Legacy ``position_sizing_intent`` with its withdrawal and supersessions in the detail.
    A withdrawn intent is archived; a superseded one is superseded, and the newer intent links
    to it (``ref_id``; ``detail.supersedes`` names every intent it replaced)."""
    table = "position_sizing_intent"
    withdrawn = {
        int(r["sizing_intent_id"]): {k: v for k, v in r.items() if k != "user_id"}
        for r in legacy_rows(source, "position_sizing_intent_withdrawals")
    }
    replaced: dict[int, list[dict[str, Any]]] = {}
    replaces: dict[int, list[dict[str, Any]]] = {}
    for r in legacy_rows(source, "position_sizing_intent_supersessions"):
        kept = {k: v for k, v in r.items() if k != "user_id"}
        replaced.setdefault(int(r["superseded_intent_id"]), []).append(kept)
        replaces.setdefault(int(r["superseding_intent_id"]), []).append(kept)
    copied = 0
    for row in legacy_rows(source, table):
        ref, legacy_id = f"{table}:{row['id']}", int(row["id"])
        if store.journal_by_legacy_ref(ref) is not None:
            continue
        older = sorted(f"{table}:{r['superseded_intent_id']}" for r in replaces.get(legacy_id, []))
        detail = {k: v for k, v in row.items() if k not in {"narrative", "user_id"}} | {
            "withdrawal": withdrawn.get(legacy_id),
            "superseded_by": replaced.get(legacy_id, []),
            "supersedes": older,
        }
        status = "superseded" if legacy_id in replaced else "open"
        journal_id = store.insert_one(
            "journal",
            {
                "issuer_id": store.ensure_issuer(str(row["ticker"])) if row.get("ticker") else None,
                "kind": "intent",
                "body": str(row.get("narrative") or "").strip()
                or f"{row.get('intent_kind')} {row.get('intent_value')}",
                "created_at": str(row.get("created_at") or ""),
                "updated_at": row.get("updated_at"),
                "status": "archived" if legacy_id in withdrawn else status,
                "author": "owner",
                "detail_json": json.dumps(detail, sort_keys=True, default=str),
                "legacy_ref": ref,
            },
        )
        copied += 1
        if older:
            links.append((journal_id, older[0]))
    return {table: copied}


_CHECKPOINT_LINKS = (
    ("owner_decision_checkpoint_decisions", "decision_id", "decisions"),
    ("owner_decision_checkpoint_sizing_intents", "sizing_intent_id", "position_sizing_intent"),
    ("owner_decision_checkpoint_ledger_entries", "ledger_entry_id", "thesis_ledger_entries"),
)


def _copy_checkpoints(store: KernelStore, source: sqlite3.Connection) -> dict[str, int]:
    """Legacy ``owner_decision_checkpoints``: one owner ``decision`` row per checkpoint. Its
    detail keeps the full payload and the journal rows of the decisions, sizing intents and
    ledger entries it recorded, so it runs after those are copied (``import_legacy`` does)."""
    table = "owner_decision_checkpoints"
    named: dict[int, dict[str, list[str]]] = {}
    for link, column, target in _CHECKPOINT_LINKS:
        for r in legacy_rows(source, link):
            refs = named.setdefault(int(r["checkpoint_id"]), {}).setdefault(target, [])
            refs.append(f"{target}:{r[column]}")
    copied = 0
    for row in legacy_rows(source, table):
        ref = f"{table}:{row['id']}"
        if store.journal_by_legacy_ref(ref) is not None:
            continue
        loaded: object = json.loads(str(row.get("payload_json") or "{}"))
        payload = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
        legs = [
            cast(dict[str, Any], leg)
            for leg in cast(list[object], payload.get("legs") or [])
            if isinstance(leg, dict)
        ]
        said = "; ".join(
            f"{leg.get('action')} {leg.get('ticker')}"
            + (f": {leg['why_now']}" if leg.get("why_now") else "")
            for leg in legs
        )
        tickers = {str(leg["ticker"]) for leg in legs if leg.get("ticker")}
        refs = named.get(int(row["id"]), {})
        found = {
            target: [int(hit["id"]) for r in items if (hit := store.journal_by_legacy_ref(r))]
            for target, items in refs.items()
        }
        detail = {k: v for k, v in row.items() if k not in {"payload_json", "user_id"}} | {
            "checkpoint": payload,
            "records": refs,
            "journal_ids": found,
        }
        store.insert_one(
            "journal",
            {
                "issuer_id": store.ensure_issuer(tickers.pop()) if len(tickers) == 1 else None,
                "kind": "decision",
                "body": f"Decision checkpoint: {said}" if said else f"({ref} has no legs)",
                "created_at": str(row.get("created_at") or ""),
                "updated_at": row.get("confirmed_at"),
                "status": "open",
                "author": "owner",
                "detail_json": json.dumps(detail, sort_keys=True, default=str),
                "legacy_ref": ref,
            },
        )
        copied += 1
    return {table: copied}
