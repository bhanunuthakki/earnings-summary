"""``tenets.*``: the owner's investing tenets, and distilled ones that wait for approval.

A tenet is a belief about how the owner invests (legacy ``insight_notes`` kind ``tenet``). It is
a journal row of kind ``tenet``: ``detail.scope`` is the stable topic (``tenet:<slug>`` or
``macro:<slug>``), ``detail.state`` is ``current`` or ``proposed`` and ``detail.sources`` are
the journal notes it rests on. The owner's tenet is current at once and supersedes the current
tenet on its scope. ``distill`` (one membership call, skill ``distill``) proposes tenets from the
owner's notes; only ``approve`` makes one current. Current tenets go into lens evidence as soft
priors, never as rules (the legacy Worldview anchor).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import journal, loop
from kernel.legacy_sync import legacy_rows, open_legacy_read_only
from kernel.store import KernelStore

KIND = "tenet"
NOTE_KINDS = ("musing", "observation", "decision", "thesis_change", "question", "intent")
MAX_NOTES = 80
Writer = Callable[[str], str]


def _detail(row: sqlite3.Row) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))


def scope_for(body: str, scope: str | None = None) -> str:
    """A ``tenet:`` or ``macro:`` key kept as given; otherwise a slug of its first six words."""
    text = (scope or "").strip()
    if text.startswith(("tenet:", "macro:")):
        return text
    words = re.findall(r"[a-z0-9]+", (text or body).lower())
    return "tenet:" + ("-".join(words[:6])[:60] or "untitled")


def rows(store: KernelStore, state: str = "current") -> list[sqlite3.Row]:
    """Open tenets in one state, oldest first (a stable order keeps prompt inputs stable)."""
    found = [
        r
        for r in store.journal(status="open")
        if r["kind"] == KIND and _detail(r).get("state") == state
    ]
    return sorted(found, key=lambda r: int(r["id"]))


def anchor(store: KernelStore) -> list[dict[str, Any]]:
    """The current tenets as lens evidence: soft priors from the owner, dated."""
    return [
        {"id": int(r["id"]), "scope": _detail(r).get("scope"), "since": str(r["created_at"])[:10]}
        | {"tenet": str(r["body"])}
        for r in rows(store)
    ]


def add(
    store: KernelStore,
    body: str,
    scope: str | None = None,
    *,
    state: str = "current",
    author: str = "owner",
    sources: Sequence[int] = (),
) -> int:
    """Record a tenet. A current one supersedes the current tenet on its scope."""
    key = scope_for(body, scope)
    detail = {"scope": key, "state": state, "sources": sorted({int(s) for s in sources})}
    prior = next((r for r in rows(store) if _detail(r).get("scope") == key), None)
    own = not store.in_transaction
    if own:
        store.begin()
    made = journal.add(
        store,
        body=body,
        kind=KIND,
        author=author,
        detail=detail,
        ref_id=int(prior["id"]) if prior is not None and state == "current" else None,
    )
    if prior is not None and state == "current":
        store.update_journal(int(prior["id"]), {"status": "superseded"})
    if own:
        store.commit()
    return made


def _one(store: KernelStore, tenet_id: int, state: str) -> sqlite3.Row:
    found = store.journal(ids=[tenet_id])
    if not found or found[0]["kind"] != KIND or found[0]["status"] != "open":
        raise ValueError(f"no open tenet {tenet_id}")
    if _detail(found[0]).get("state") != state:
        raise ValueError(f"tenet {tenet_id} is not {state}")
    return found[0]


def approve(store: KernelStore, tenet_id: int) -> int:
    """A proposed tenet becomes current and supersedes the current one on its scope."""
    row = _one(store, tenet_id, "proposed")
    detail = _detail(row) | {"state": "current"}
    prior = next((r for r in rows(store) if _detail(r).get("scope") == detail["scope"]), None)
    own = not store.in_transaction
    if own:
        store.begin()
    fields: dict[str, Any] = {"detail_json": json.dumps(detail, sort_keys=True)}
    if prior is not None:
        fields["ref_id"] = int(prior["id"])
        store.update_journal(int(prior["id"]), {"status": "superseded"})
    store.update_journal(tenet_id, fields)
    if own:
        store.commit()
    return tenet_id


def reject(store: KernelStore, tenet_id: int) -> int:
    _one(store, tenet_id, "proposed")
    own = not store.in_transaction
    store.update_journal(tenet_id, {"status": "archived"})
    if own:
        store.commit()
    return tenet_id


def revert(store: KernelStore, tenet_id: int) -> int:
    """Undo a current tenet: it is superseded and the tenet it replaced is current again.
    Returns the id that is now current (or the retired one when it replaced nothing)."""
    row = _one(store, tenet_id, "current")
    own = not store.in_transaction
    if own:
        store.begin()
    store.update_journal(tenet_id, {"status": "superseded"})
    restored = tenet_id
    if row["ref_id"] is not None and store.journal(ids=[int(row["ref_id"])]):
        restored = int(row["ref_id"])
        store.update_journal(restored, {"status": "open"})
    if own:
        store.commit()
    return restored


def distill(store: KernelStore, writer: Writer) -> dict[str, Any]:
    """Propose tenets from the owner's notes newer than the last distilled note."""
    seen = {s for state in ("current", "proposed") for r in rows(store, state) for s in _sources(r)}
    mark = max(seen, default=0)
    notes = [
        {"id": int(r["id"]), "kind": r["kind"], "ticker": r["ticker"], "note": str(r["body"])}
        | {"created_at": str(r["created_at"])[:10]}
        for r in store.journal()
        if r["kind"] in NOTE_KINDS and r["author"] == "owner" and int(r["id"]) > mark
    ][:MAX_NOTES]
    if not notes:
        return {"status": "no_new_notes", "proposed": []}
    evidence = {"tenets": anchor(store), "notes": notes}
    asked = (
        f"<skill>\n{loop.skill('distill')}\n</skill>\n\n<evidence>\n"
        f"{json.dumps(evidence, indent=1)}\n</evidence>\n\nReturn only the JSON array."
    )
    ids = {n["id"] for n in notes}
    proposed: list[int] = []
    for item in _json_list(writer(asked)):
        body, sources = str(item.get("tenet") or "").strip(), item.get("sources")
        cited = [int(s) for s in cast(list[Any], sources)] if isinstance(sources, list) else []
        if body and cited and set(cited) <= ids:  # a source the notes do not hold is dropped
            scope = str(item.get("scope") or "") or None
            proposed.append(
                add(store, body, scope, state="proposed", author="agent", sources=cited)
            )
    return {"status": "ok", "notes": len(notes), "proposed": proposed}


def _sources(row: sqlite3.Row) -> list[int]:
    sources = _detail(row).get("sources")
    return [int(s) for s in cast(list[Any], sources)] if isinstance(sources, list) else []


def _json_list(text: str) -> list[dict[str, Any]]:
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0]
    try:
        loaded: object = json.loads(body)
    except ValueError:
        return []
    items = cast(list[object], loaded) if isinstance(loaded, list) else []
    return [cast(dict[str, Any], item) for item in items if isinstance(item, dict)]


# --- one-time legacy copy ------------------------------------------------------------------

_STATUS = {"current": ("open", "current"), "proposed": ("open", "proposed")}


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy ``insight_notes`` tenets once (read-only source), keyed by ``legacy_ref``.
    Source note ids map to the journal rows copied from ``analyst_notes``."""
    source = open_legacy_read_only(legacy_db)
    copied = 0
    links: list[tuple[int, str]] = []
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        for row in legacy_rows(source, "insight_notes"):
            ref = f"insight_notes:{row['id']}"
            if row.get("kind") != KIND or store.journal_by_legacy_ref(ref) is not None:
                continue
            status, state = _STATUS.get(str(row.get("status")), ("superseded", "current"))
            if row.get("status") == "rejected":
                status, state = "archived", "proposed"
            notes = [
                store.journal_by_legacy_ref(f"analyst_notes:{n}")
                for n in json.loads(row.get("source_note_ids") or "[]")
            ]
            detail = {
                "scope": row.get("scope_key"),
                "state": state,
                "sources": sorted(int(n["id"]) for n in notes if n is not None),
                "provenance": row.get("provenance"),
                "legacy_meta": row.get("meta_json"),
            }
            made = store.insert_one(
                "journal",
                {
                    "kind": KIND,
                    "body": str(row.get("body_md") or "").strip() or f"({ref} has no text)",
                    "created_at": str(row.get("as_of") or row.get("created_at") or ""),
                    "updated_at": row.get("updated_at"),
                    "status": status,
                    "author": "owner" if row.get("provenance") == "owner" else "agent",
                    "detail_json": json.dumps(detail, sort_keys=True),
                    "legacy_ref": ref,
                },
            )
            copied += 1
            if row.get("supersedes_id"):
                links.append((made, f"insight_notes:{row['supersedes_id']}"))
        for made, previous in links:
            target = store.journal_by_legacy_ref(previous)
            if target is not None:
                store.update_journal(made, {"ref_id": int(target["id"])})
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        source.close()
    if own:
        store.commit()
    return {"tenets": copied}
