"""``drafts.*``: decision drafts the owner confirms, corrects or dismisses (legacy decision_drafts).

A draft is a journal row of kind ``decision`` by ``agent`` whose ``detail.draft`` is
``awaiting_confirmation``. It comes from one of two places:

- a Portfolio Tracker buy or sell with no decision on that ticker in the 30 days up to it
  (code, no LLM; legacy ``decision_extractor._draft_unmatched_fills``). Fills of one ticker,
  day and direction make one draft. A detected trade is kept at once, never put to the owner:
  ``from_fills`` confirms the draft it writes (decision ``decided_by`` ``tracker``, author
  ``machine``), and the next ``sync`` confirms any tracker draft still waiting;
- an owner note, parsed by one membership call (skill ``decision-draft``; legacy
  ``decision_draft_parse``). A plain musing makes no draft.

Confirm writes the decision (``ref_id`` = the draft; by the owner unless ``decided_by`` says
otherwise) and supersedes the draft; correct does the same with the owner's changed fields;
dismiss archives it; a note draft left 72 hours expires (archived). Only confirm and correct
make a decision. A draft copied from legacy never expires: it waits for the owner's mark on
``/review`` (review.py), which confirms a legacy tracker fill group as one decision (kept by
``review.apply`` without a mark), as legacy confirm did.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import journal, loop, roster
from kernel.legacy import legacy_rows, open_legacy_read_only
from kernel.store import KernelStore

WAITING = "awaiting_confirmation"
ACTIONS = ("buy", "sell", "add", "trim", "hold", "pass", "watch", "promote")
INTENTS = ("executed_change", "disposition", "rationale", "correction", "request", "musing")
WINDOW_DAYS = 30
EXPIRE_HOURS = 72.0
FIELDS = ("ticker", "action", "amount_usd", "amount_pct", "rationale")
Writer = Callable[[str], str]


def _detail(row: sqlite3.Row) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))


def pending(store: KernelStore) -> list[sqlite3.Row]:
    return [
        r
        for r in store.journal(status="open")
        if r["kind"] == "decision" and _detail(r).get("draft") == WAITING
    ]


def _draft(store: KernelStore, body: str, fields: Mapping[str, Any]) -> int:
    ticker = fields.get("ticker")
    detail = {"draft": WAITING} | {k: v for k, v in fields.items() if v is not None}
    return journal.add(
        store,
        body=body,
        kind="decision",
        ticker=str(ticker) if ticker else None,
        author="agent",
        detail=detail,
    )


def fill_key(fill: Mapping[str, Any]) -> str:
    """Legacy ``_fill_identity_key``: the tracker's transaction id, else the fill's fields."""
    if fill.get("transaction_id"):
        return (
            "tracker-id:" + hashlib.sha256(f"id|{fill['transaction_id']}".encode()).hexdigest()[:20]
        )
    raw = f"{fill['ticker']}|{fill['date']}|{fill['type']}|{fill.get('quantity')}|{fill.get('amount')}"
    return "tracker:" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def from_fills(store: KernelStore, fills: list[dict[str, Any]]) -> dict[str, int]:
    """Record every buy or sell group that no decision explains, as one decision by the tracker
    (through a draft, then confirmed). Idempotent per group."""
    counts = {"matched": 0, "drafted": 0, "known": 0}
    groups: dict[str, list[dict[str, Any]]] = {}
    for fill in fills:
        kind = str(fill.get("type") or "").lower()
        if fill.get("ticker") and kind in {"buy", "sell"} and fill.get("date"):
            ticker, day = str(fill["ticker"]).upper(), str(fill["date"])[:10]
            groups.setdefault(f"{ticker}:{day}:{kind}", []).append(fill | {"ticker": ticker})
    decisions = [r for r in store.journal() if r["kind"] == "decision"]
    known = {_detail(r).get("group") for r in decisions}
    for group, members in sorted(groups.items()):
        ticker, day, kind = group.split(":")
        if group in known:
            counts["known"] += 1
            continue
        start = (dt.date.fromisoformat(day) - dt.timedelta(days=WINDOW_DAYS)).isoformat()
        if any(
            r["ticker"] == ticker
            and _detail(r).get("draft") is None
            and start <= str(_detail(r).get("made_at") or r["created_at"])[:10] <= day
            for r in decisions
        ):
            counts["matched"] += 1
            continue
        amounts = [abs(float(m["amount"])) for m in members if m.get("amount") is not None]
        _draft(
            store,
            f"Tracker-detected {kind} fill: {ticker} on {day} (no candidate decision on record)",
            {
                "ticker": ticker,
                "action": kind,
                "amount_usd": round(sum(amounts), 2) if amounts else None,
                "intent": "executed_change",
                "source": "tracker",
                "group": group,
                "fills": sorted(fill_key(m) for m in members),
                "made_at": day,
            },
        )
        counts["drafted"] += 1
    keep_detected(store)
    return counts


def keep_detected(store: KernelStore) -> int:
    """Confirm every waiting kernel tracker draft: a detected trade is never put to the owner."""
    kept = [
        r
        for r in pending(store)
        if r["legacy_ref"] is None and _detail(r).get("source") == "tracker"
    ]
    for row in kept:
        confirm(store, int(row["id"]), decided_by="tracker")
    return len(kept)


def sync(store: KernelStore, base: str | None, today: dt.date, days: int = 30) -> dict[str, Any]:
    """Read recent fills from the tracker (read-only API), record the unexplained ones as
    decisions and expire stale note drafts."""
    start = (today - dt.timedelta(days=days)).isoformat()
    url = base or roster.TRACKER_URL
    try:
        payload = roster.fetch(url, f"/api/v1/transactions?start_date={start}&limit=500")
    except roster.TrackerError as error:
        return {"status": "tracker_unavailable", "reason": str(error)}
    counts = from_fills(store, roster.records(payload, "transactions"))
    return {"status": "ok", **counts, "expired": expire(store)}


def from_note(store: KernelStore, journal_id: int, writer: Writer) -> dict[str, Any]:
    """Parse one owner note into a draft (idempotent per note)."""
    rows = store.journal(ids=[journal_id])
    if not rows:
        raise ValueError(f"no journal entry {journal_id}")
    if any(
        _detail(r).get("note_id") == journal_id for r in store.journal() if r["kind"] == "decision"
    ):
        return {"status": "known"}
    tickers = sorted(
        set(store.portfolio_tickers()) | {str(r["ticker"]) for r in store.owner_list("evaluation")}
    )
    asked = (
        f"<skill>\n{loop.skill('decision-draft')}\n</skill>\n\n<tickers>\n{', '.join(tickers)}\n"
        f"</tickers>\n\n<note>\n{rows[0]['body']}\n</note>\n\nReturn only the JSON object."
    )
    text = writer(asked).strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    try:
        loaded: object = json.loads(text)
    except ValueError:
        return {"status": "parse_failed"}
    parsed = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    intent = parsed.get("intent")
    if intent not in INTENTS:
        return {"status": "parse_failed"}
    if intent == "musing":
        return {"status": "musing"}
    ticker = str(parsed.get("ticker") or "").upper() or None
    action = str(parsed.get("action") or "").lower() or None
    fields: dict[str, Any] = {
        "ticker": ticker if ticker in tickers else None,  # never trust an unknown ticker
        "action": action if action in ACTIONS else None,
        "amount_usd": parsed.get("amount_usd"),
        "amount_pct": parsed.get("amount_pct"),
        "rationale": parsed.get("rationale"),
        "intent": intent,
        "ambiguity": parsed.get("ambiguity") or ([] if ticker in tickers else ["which ticker?"]),
        "source": "note",
        "note_id": journal_id,
    }
    return {"status": "drafted", "id": _draft(store, str(rows[0]["body"]), fields)}


def _waiting(store: KernelStore, draft_id: int) -> sqlite3.Row:
    rows = store.journal(ids=[draft_id])
    if not rows or rows[0]["kind"] != "decision" or _detail(rows[0]).get("draft") != WAITING:
        raise ValueError(f"no draft awaiting confirmation with id {draft_id}")
    return rows[0]


def confirm(
    store: KernelStore,
    draft_id: int,
    changes: Mapping[str, Any] | None = None,
    *,
    siblings: Sequence[int] = (),
    decided_by: str = "owner",
) -> int:
    """Write the decision from the draft (with ``changes``, a correction), by the owner unless
    ``decided_by`` names who kept it (``tracker``: a detected trade kept without a prompt).

    ``siblings`` are the other waiting drafts of one tracker fill group: like legacy confirm,
    the group makes one decision whose amounts are the sum of its drafts', and every draft
    in it links to that decision."""
    row = _waiting(store, draft_id)
    detail = _detail(row)
    group = [row, *(_waiting(store, i) for i in siblings)]
    if any(
        not detail.get("group") or _detail(r).get("group") != detail["group"] for r in group[1:]
    ):
        raise ValueError(f"drafts {list(siblings)} are not in the fill group of draft {draft_id}")
    for field in ("amount_usd", "amount_pct") if siblings else ():
        values = [float(_detail(r)[field]) for r in group if _detail(r).get(field) is not None]
        detail = detail | {field: sum(values) if values else None}
    unknown = set(changes or {}) - set(FIELDS)
    if unknown:
        raise ValueError(f"cannot correct {sorted(unknown)}; fields: {', '.join(FIELDS)}")
    merged = {k: detail.get(k) for k in FIELDS} | dict(changes or {})
    if merged.get("action") not in ACTIONS:
        raise ValueError(f"a decision needs an action, one of {', '.join(ACTIONS)}")
    ticker = str(merged["ticker"]).upper() if merged.get("ticker") else None
    words = [str(merged["action"]), ticker or "portfolio"]
    amount = merged.get("amount_usd")
    if amount:
        words.append(f"(${float(amount):,.0f})")
    body = " ".join(words) + (f": {merged['rationale']}" if merged.get("rationale") else "")
    own = not store.in_transaction
    if own:
        store.begin()
    decision = journal.add(
        store,
        body=body,
        kind="decision",
        ticker=ticker,
        author="owner" if decided_by == "owner" else "machine",
        detail={
            "recommendation_kind": merged["action"],
            "size_usd": merged.get("amount_usd"),
            "size_pct": merged.get("amount_pct"),
            "decided_by": decided_by,
            "made_at": detail.get("made_at") or str(row["created_at"])[:10],
            "draft_id": draft_id,
        },
        ref_id=draft_id,
    )
    state = "corrected" if changes else "confirmed"
    for member in group:
        store.update_journal(
            int(member["id"]),
            {
                "status": "superseded",
                "detail_json": json.dumps(
                    _detail(member) | {"draft": state, "decision_id": decision}
                ),
                "updated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            },
        )
    if own:
        store.commit()
    return decision


def dismiss(store: KernelStore, draft_id: int, state: str = "dismissed") -> int:
    row = _waiting(store, draft_id)
    own = not store.in_transaction
    detail = json.dumps(_detail(row) | {"draft": state})
    store.update_journal(draft_id, {"status": "archived", "detail_json": detail})
    if own:
        store.commit()
    return draft_id


def expire(store: KernelStore, hours: float = EXPIRE_HOURS) -> int:
    """Archive kernel note drafts older than ``hours``. A legacy draft waits for the owner's mark."""
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)).isoformat(timespec="seconds")
    stale = [
        r for r in pending(store) if str(r["created_at"]) <= cutoff and r["legacy_ref"] is None
    ]
    for row in stale:
        dismiss(store, int(row["id"]), "expired")
    return len(stale)


def set_falsifier(store: KernelStore, decision_id: int, text: str | None) -> int:
    """Set or drop (``text`` None) the falsifier on a decision: what would prove the call wrong
    (legacy ``/api/reconcile/falsifier``). The replaced text stays in ``falsifier_history``
    with the time it was replaced; the same text writes nothing."""
    rows = store.journal(ids=[decision_id])
    if not rows or rows[0]["kind"] != "decision" or _detail(rows[0]).get("draft") == WAITING:
        raise ValueError(f"no decision {decision_id} (a draft is confirmed first)")
    detail = _detail(rows[0])
    was, now = detail.get("falsifier") or None, (text or "").strip() or None
    if now == was:
        return decision_id
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    history = list(detail.get("falsifier_history") or [])
    if was:
        history.append({"falsifier": was, "replaced_at": stamp})
    detail = {k: v for k, v in detail.items() if k != "falsifier"}
    detail |= {"falsifier": now} if now else {}
    own = not store.in_transaction
    if own:
        store.begin()
    store.update_journal(
        decision_id,
        {
            "detail_json": json.dumps(detail | {"falsifier_history": history}, sort_keys=True),
            "updated_at": stamp,
        },
    )
    if own:
        store.commit()
    return decision_id


# --- one-time legacy copy ------------------------------------------------------------------

_STATUS = {WAITING: "open", "confirmed": "superseded", "corrected": "superseded"}


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy ``decision_drafts`` once (read-only), keyed by ``legacy_ref``. A confirmed
    draft links to its decision when ``journal.import_legacy`` has copied it."""
    source = open_legacy_read_only(legacy_db)
    copied = 0
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        for row in legacy_rows(source, "decision_drafts"):
            ref = f"decision_drafts:{row['id']}"
            if store.journal_by_legacy_ref(ref) is not None:
                continue
            parsed = cast(dict[str, Any], json.loads(row.get("draft_json") or "{}"))
            ticker = parsed.get("proposed_ticker")
            detail = {
                "draft": row.get("status"),
                "ticker": ticker,
                "action": parsed.get("proposed_action"),
                "amount_usd": parsed.get("proposed_amount_usd"),
                "amount_pct": parsed.get("proposed_amount_pct"),
                "rationale": parsed.get("proposed_rationale"),
                "intent": parsed.get("intent"),
                "source": row.get("source_channel"),
                "group": row.get("source_external_id"),
                "fills": [row["idempotency_key"]] if row.get("idempotency_key") else [],
            }
            decision = (
                store.journal_by_legacy_ref(f"decisions:{row['decision_id']}")
                if row.get("decision_id")
                else None
            )
            store.insert_one(
                "journal",
                {
                    "issuer_id": store.ensure_issuer(str(ticker)) if ticker else None,
                    "kind": "decision",
                    "body": str(row.get("original_text") or "").strip() or f"({ref} has no text)",
                    "created_at": str(row.get("created_at") or ""),
                    "updated_at": row.get("updated_at"),
                    "status": _STATUS.get(str(row.get("status")), "archived"),
                    "author": "agent",
                    "ref_id": int(decision["id"]) if decision is not None else None,
                    "detail_json": json.dumps(
                        {k: v for k, v in detail.items() if v is not None}, sort_keys=True
                    ),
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
    return {"decision_drafts": copied}
