"""``journal.*``: governance records — investing tenets, affirmed limits, and red-team questions.

Investment decisions and sizing targets live in ``decisions.py`` (the typed ``decisions`` table).
``journal`` keeps only the three governance kinds (``tenet``, ``constraint``, ``question`` for
red-team challenges). Superseding keeps the old row and links the new one to it (``ref_id``).
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Mapping
from typing import Any

from kernel import issuers
from kernel.store import KernelStore

KINDS = ("question", "tenet", "constraint")
STATUSES = ("open", "resolved", "superseded", "archived")
ACTIONS = ("archive", "unarchive", "resolve", "supersede")


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def add(
    store: KernelStore,
    *,
    body: str,
    kind: str = "constraint",
    ticker: str | None = None,
    author: str = "owner",
    detail: Mapping[str, Any] | None = None,
    ref_id: int | None = None,
) -> int:
    if kind not in KINDS:
        raise ValueError(f"unknown journal kind {kind!r}; one of {', '.join(KINDS)}")
    if not body.strip():
        raise ValueError("a journal entry needs a body")
    symbol = issuers.issuer_ticker(ticker) if ticker else None  # refused before any write
    own = not store.in_transaction
    if own:
        store.begin()
    journal_id = store.insert_one(
        "journal",
        {
            "issuer_id": store.ensure_issuer(symbol) if symbol else None,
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
        detail: dict[str, Any] = json.loads(row["detail_json"] or "{}")
        if value:
            detail["resolution_note"] = value
        fields |= {"status": "resolved", "detail_json": json.dumps(detail, sort_keys=True)}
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
