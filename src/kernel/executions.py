"""``executions.reconcile``: link each owner decision to the tracker trades that followed it.

The port of legacy ``decision_extractor.reconcile_decision_actions`` (morning stage 0c2,
daily). For every decision in the last 180 days with no recorded action, the tracker fills of
its ticker in ``[made_at, made_at + 30 days]`` set ``user_action_kind`` on the decision:

- ``followed``: a fill in the direction the call implies (buy, add, initiate: buy; trim,
  sell: sell), or a hold, pass, avoid or watch with no trade once the window has passed;
- ``reversed``: only a fill in the opposite direction;
- ``partial``: a hold, pass, avoid or watch that traded anyway;
- ``ignored``: a directional call with no fill once the window has passed.

``user_acted_at`` is the first matching fill's date (or the window end) and
``user_action_fills`` names the fills (``drafts.fill_key``). An undetermined call is left for
the next day. A decision the owner reported as executed (legacy ``execution_verification``)
or one already carrying an action is never touched. The reader shows ``user_action_kind`` on
the decision. Legacy ``reconcile-recorded-trades`` (12:12) confirmed private execution
requests against the same fills; in the kernel this link is that record.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Mapping, Sequence
from typing import Any, cast

from kernel import roster
from kernel.store import KernelStore

WINDOW_DAYS = 30
LOOKBACK_DAYS = 180
DIRECTION = {"buy": "buy", "add": "buy", "initiate": "buy", "trim": "sell", "sell": "sell"}
STILL = {"hold", "pass", "avoid", "watch"}  # calls to not trade
SOURCE = f"tracker fills ({WINDOW_DAYS}-day window)"


def _key(fill: Mapping[str, Any]) -> str:
    from kernel import drafts  # drafts builds on loop, which calls this module

    return drafts.fill_key(fill)


def _owner_reported(detail: Mapping[str, Any], body: str) -> bool:
    """Legacy kept the owner's execution record as JSON in ``user_notes``, which the journal
    copy made the body."""
    if detail.get("execution_verification"):
        return True
    try:
        noted: object = json.loads(body)
    except ValueError:
        return False
    return isinstance(noted, dict) and bool(
        cast(dict[str, Any], noted).get("execution_verification")
    )


def judge(
    kind: str, made: dt.date, fills: Sequence[Mapping[str, Any]], today: dt.date
) -> tuple[str, dt.date, list[str]] | None:
    """(action, acted on, fill keys) for one call, or None while it is undetermined."""
    end = made + dt.timedelta(days=WINDOW_DAYS)
    window = sorted(
        (
            (dt.date.fromisoformat(str(f["date"])[:10]), str(f["type"]).lower(), _key(f))
            for f in fills
            if str(f.get("type") or "").lower() in {"buy", "sell"}
        ),
        key=lambda item: item[0],
    )
    window = [w for w in window if made <= w[0] <= end]
    elapsed = today > end
    want = DIRECTION.get(kind)
    if want is not None:
        for side, action in ((want, "followed"), ("sell" if want == "buy" else "buy", "reversed")):
            hits = [w for w in window if w[1] == side]
            if hits:
                return action, hits[0][0], [w[2] for w in hits]
        return ("ignored", end, []) if elapsed else None
    if kind in STILL:
        if window:
            return "partial", window[0][0], [w[2] for w in window]
        return ("followed", end, []) if elapsed else None
    return None  # promote and the like say nothing about trading


def reconcile(
    store: KernelStore, fills: Sequence[Mapping[str, Any]], today: dt.date
) -> dict[str, int]:
    """Set the action on every determinable open decision. Idempotent."""
    tally = {"scanned": 0, "followed": 0, "reversed": 0, "partial": 0, "ignored": 0}
    tally["undetermined"] = 0
    by_ticker: dict[str, list[Mapping[str, Any]]] = {}
    for fill in fills:
        if fill.get("ticker") and fill.get("date"):
            by_ticker.setdefault(str(fill["ticker"]).upper(), []).append(fill)
    cutoff = (today - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    own = not store.in_transaction
    if own:
        store.begin()
    for row in store.journal():
        detail: dict[str, Any] = json.loads(row["detail_json"] or "{}")
        made = str(detail.get("made_at") or row["created_at"])[:10]
        if (
            row["kind"] != "decision"
            or row["status"] in {"archived", "superseded"}
            or "draft" in detail
            or detail.get("user_action_kind")
            or _owner_reported(detail, str(row["body"] or ""))
            or not row["ticker"]
            or made < cutoff
        ):
            continue
        tally["scanned"] += 1
        kind = str(detail.get("recommendation_kind") or detail.get("action") or "").lower()
        got = judge(kind, dt.date.fromisoformat(made), by_ticker.get(str(row["ticker"]), []), today)
        if got is None:
            tally["undetermined"] += 1
            continue
        action, acted, keys = got
        linked = detail | {
            "user_action_kind": action,
            "user_acted_at": acted.isoformat(),
            "user_action_source": SOURCE,
            "user_action_fills": keys,
        }
        store.update_journal(
            int(row["id"]),
            {
                "detail_json": json.dumps(linked),
                "updated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            },
        )
        tally[action] += 1
    if own:
        store.commit()
    return tally


def sync(store: KernelStore, base: str | None, today: dt.date) -> dict[str, Any]:
    """Read the fills since the oldest open window (read-only tracker API) and reconcile."""
    start = (today - dt.timedelta(days=LOOKBACK_DAYS + WINDOW_DAYS)).isoformat()
    try:
        payload = roster.fetch(
            base or roster.TRACKER_URL, f"/api/v1/transactions?start_date={start}&limit=500"
        )
    except roster.TrackerError as error:
        return {"status": "tracker_unavailable", "reason": str(error)}
    return {"status": "ok", **reconcile(store, roster.records(payload, "transactions"), today)}
