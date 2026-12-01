"""``review.*``: the owner keeps or discards legacy data item by item before cutover (``/review``).

``load`` fills the items from the legacy database (read-only); a second run adds nothing it
already has. The owner marks each item keep or discard on the page or with ``kernel review
mark``; a mark saves at once and can change. ``apply`` carries out every marked item once and
records on the item what it did; an unmarked item stays open, and an applied one is locked.

Categories: the legacy evaluation list and watchlist (keep adds the name to the kernel list),
the legacy decision drafts still waiting (keep confirms a tracker fill group as one decision,
as legacy confirm did; discard dismisses it; ``apply`` keeps a tracker fill group the owner
did not mark, as a decision by the tracker, since a detected trade is never put to the owner), the legacy data no carry copies (keep imports it
once with its source; discard leaves it in the legacy file, which is kept for good), and open
questions any agent adds with ``kernel review add`` (the answer is recorded, nothing runs).

Items are ``settings`` rows keyed ``review:<category>:<ref>``, so no table is added.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import drafts, issuers, legacy, thesis
from kernel.store import KernelStore

PREFIX = "review:"
CHOICES = ("keep", "discard")
# category: (heading, what keep does, what discard does)
CATEGORIES: dict[str, tuple[str, str, str]] = {
    "evaluation": (
        "Evaluation list",
        "Keep adds the name to the kernel evaluation list.",
        "Discard leaves it out.",
    ),
    "watchlist": (
        "Watchlist",
        "Keep adds the name to the kernel watchlist.",
        "Discard leaves it out.",
    ),
    "drafts": (
        "Decision drafts",
        "Confirm records your decision, as legacy confirm did (one decision per fill group); a detected tracker trade is kept without a mark.",
        "Discard dismisses the draft.",
    ),
    "data": (
        "Data not carried over",
        "Keep imports the rows into the kernel once, with their source.",
        "Discard leaves them in the legacy file, which is kept.",
    ),
    "questions": (
        "Open questions",
        "Your answer is recorded for the agent that asked.",
        "Nothing else runs.",
    ),
}
_DATA = {
    "consensus": (
        "Consensus history",
        "legacy earnings_surprises: estimate and actual per release",
    ),
    "peers": ("Peer comps", "legacy comp_set_metrics_daily: peer-set, industry and sector medians"),
    "dcf_pre_0211": (
        "Pre-redesign DCF runs",
        "legacy dcf_runs of the retired legacy_pre_0211 engine, the latest run per name",
    ),
}
_COPIES: dict[str, Callable[[KernelStore, Path], dict[str, int]]] = {
    "consensus": legacy.copy_consensus,
    "peers": legacy.copy_peers,
    "dcf_pre_0211": legacy.copy_dcf_pre_0211,
}


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def items(store: KernelStore, category: str | None = None) -> list[dict[str, Any]]:
    """Every item in category order, then by date and key."""
    found = [
        cast(dict[str, Any], json.loads(row["value_json"])) | {"key": str(row["key"])}
        for row in store.settings(PREFIX + (f"{category}:" if category else ""))
    ]
    order = list(CATEGORIES)
    return sorted(
        found,
        key=lambda i: (order.index(i["category"]), str(i.get("date") or ""), i["key"]),
    )


def progress(found: Sequence[dict[str, Any]]) -> tuple[int, int]:
    """(decided, total): an item is decided once it has a mark."""
    return sum(1 for i in found if i.get("mark")), len(found)


def _put(store: KernelStore, item: dict[str, Any], *, replace: bool = True) -> bool:
    key = PREFIX + f"{item['category']}:{item['ref']}"
    body = {k: v for k, v in item.items() if k != "key"}
    return store.put_setting(key, json.dumps(body, sort_keys=True, default=str), replace=replace)


def _new(category: str, ref: str, title: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {
        "category": category,
        "ref": ref,
        "title": title,
        "summary": summary,
        "date": extra.pop("date", None),
        "link": extra.pop("link", None),
        "flags": extra.pop("flags", []),
        "target": extra.pop("target", {}),
        "created_at": _now(),
        "mark": None,
        "marked_at": None,
        "applied_at": None,
        "outcome": None,
    }


def _link(store: KernelStore, ticker: str) -> str | None:
    return f"/c/{ticker}" if store.issuer_id(ticker) is not None else None


def _legacy_drafts(store: KernelStore) -> dict[str, list[Any]]:
    """Waiting drafts copied from legacy, by fill group (a draft with no group stands alone)."""
    groups: dict[str, list[Any]] = {}
    for row in sorted(drafts.pending(store), key=lambda r: int(r["id"])):
        if row["legacy_ref"] is None:
            continue
        detail = json.loads(row["detail_json"] or "{}")
        groups.setdefault(str(detail.get("group") or row["legacy_ref"]), []).append(row)
    return groups


def load(store: KernelStore, legacy_db: Path, root: Path = thesis.DEFAULT_ROOT) -> dict[str, int]:
    """Add the items the legacy file holds; an item already here is left as it is."""
    added = dict.fromkeys(CATEGORIES, 0)
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        held = set(store.portfolio_tickers())
        for row in legacy.owner_list_rows(legacy_db):
            name, ticker = str(row["list_type"]), str(row["ticker"]).strip().upper()
            listed = {str(r["ticker"]) for r in store.owner_list(name)}
            flags = [
                *(["held now"] if ticker in held else []),
                *(["already on the kernel list"] if ticker in listed else []),
                *(
                    ["thesis file"]
                    if (root / f"{issuers.thesis_file(ticker)}.json").is_file()
                    else []
                ),
            ]
            added[name] += _put(
                store,
                _new(
                    name,
                    f"tracked_companies:{row['id']}",
                    ticker,
                    str(row.get("name") or ""),
                    date=str(row.get("added_at") or "")[:10] or None,
                    link=_link(store, ticker),
                    flags=flags,
                    target={"ticker": ticker, "added_at": row.get("added_at")},
                ),
                replace=False,
            )
        drafts.import_legacy(store, legacy_db)
        for group, rows in _legacy_drafts(store).items():
            first = json.loads(rows[0]["detail_json"] or "{}")
            amounts = [
                float(d) for r in rows if (d := json.loads(r["detail_json"]).get("amount_usd"))
            ]
            ticker = str(first.get("ticker") or "")
            summary = str(rows[0]["body"]) + (f" ({len(rows)} fills)" if len(rows) > 1 else "")
            if amounts:
                total = sum(amounts)
                summary += f". Amount {'-' if total < 0 else ''}${abs(total):,.2f}."
            added["drafts"] += _put(
                store,
                _new(
                    "drafts",
                    f"draft_group:{group}",
                    f"{first.get('action') or '?'} {ticker}".strip(),
                    summary,
                    date=str(rows[0]["created_at"])[:10],
                    link=_link(store, ticker) if ticker else None,
                    target={"group": group, "draft_ids": [int(r["id"]) for r in rows]},
                ),
                replace=False,
            )
        for what, numbers in legacy.not_carried(legacy_db).items():
            if not numbers.get("n"):
                continue
            title, source = _DATA[what]
            summary = (
                f"{numbers['n']:,} rows over {numbers['names']:,} names or scopes, "
                f"{numbers['first']} to {numbers['last']} ({source})."
            )
            target = {"what": what, "legacy_db": str(legacy_db.resolve())}
            added["data"] += _put(
                store, _new("data", what, title, summary, target=target), replace=False
            )
        store.insert_one(
            "runs",
            {
                "job": "review_load",
                "started_at": _now(),
                "ended_at": _now(),
                "status": "ok",
                "detail_json": json.dumps({"added": added}),
            },
        )
    except Exception:
        if own:
            store.rollback()
        raise
    if own:
        store.commit()
    return added


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "question"


def add(
    store: KernelStore, title: str, summary: str, *, link: str | None = None, ref: str | None = None
) -> str:
    """Add an open question for the owner; return its key. The same ``ref`` twice is one item."""
    if not title.strip():
        raise ValueError("a question needs a title")
    if link and not (link.startswith("/") or link.startswith("https://")):
        raise ValueError("a link is a reader path (/c/...) or an https address")
    item = _new("questions", _slug(ref or title), title.strip(), summary.strip(), link=link)
    item["date"] = _now()[:10]
    own = not store.in_transaction
    if own:
        store.begin()
    _put(store, item, replace=False)
    if own:
        store.commit()
    return PREFIX + f"questions:{item['ref']}"


def mark(store: KernelStore, keys: Sequence[str], choice: str | None) -> dict[str, Any]:
    """Set (or with ``None`` clear) the mark of each item. An applied item keeps its mark."""
    if choice is not None and choice not in CHOICES:
        raise ValueError(f"unknown choice {choice!r}; one of {', '.join(CHOICES)}")
    by_key = {i["key"]: i for i in items(store)}
    unknown = [k for k in keys if k not in by_key]
    if unknown:
        raise ValueError(f"no review item {unknown[0]!r}")
    own = not store.in_transaction
    if own:
        store.begin()
    changed: dict[str, str | None] = {}
    locked: list[str] = []
    for key in dict.fromkeys(keys):
        item = by_key[key]
        if item.get("applied_at"):
            locked.append(key)
            continue
        item |= {"mark": choice, "marked_at": _now() if choice else None}
        _put(store, item)
        changed[key] = choice
    if own:
        store.commit()
    return {"marks": changed, "locked": locked}


def _waiting_group(store: KernelStore, group: str) -> list[int]:
    return [int(r["id"]) for r in _legacy_drafts(store).get(group, [])]


def _tracker_fills(store: KernelStore, item: dict[str, Any]) -> bool:
    """True when every waiting draft of the item's group is a detected tracker fill."""
    rows = _legacy_drafts(store).get(str(item["target"]["group"]), [])
    return bool(rows) and all(json.loads(r["detail_json"]).get("source") == "tracker" for r in rows)


def _execute(store: KernelStore, item: dict[str, Any], legacy_db: Path | None) -> dict[str, Any]:
    category, choice = str(item["category"]), str(item["mark"])
    target = cast(dict[str, Any], item.get("target") or {})
    if category in {"evaluation", "watchlist"}:
        if choice == "discard":
            return {"done": "left out"}
        added = store.add_to_list(
            category,
            str(target["ticker"]),
            added_at=str(target.get("added_at") or _now()),
            author="owner",
            legacy_ref=str(item["ref"]),
        )
        where = "evaluation list" if category == "evaluation" else "watchlist"
        return {"done": f"added to the {where}" if added else f"already on the {where}"}
    if category == "drafts":
        ids = _waiting_group(store, str(target["group"]))
        if not ids:
            return {"done": "no draft waits any more"}
        if choice == "keep":
            by = str(item.get("marked_by") or "owner")
            decision = drafts.confirm(store, ids[0], siblings=ids[1:], decided_by=by)
            return {"done": f"decision {decision} recorded", "decision_id": decision, "drafts": ids}
        for draft_id in ids:
            drafts.dismiss(store, draft_id)
        return {"done": "dismissed", "drafts": ids}
    if category == "data":
        if choice == "discard":
            return {"done": "left in the legacy file (archive only)"}
        path = legacy_db or Path(str(target.get("legacy_db") or ""))
        if not path.is_file():
            raise ValueError(f"legacy database not found: {path}")
        return {"done": "imported"} | _COPIES[str(target["what"])](store, path)
    return {"done": f"answer recorded: {choice}"}


def apply(store: KernelStore, legacy_db: Path | None = None) -> dict[str, Any]:
    """Carry out each marked, unapplied item in its own transaction; record what it did. A
    failed item stays marked and unapplied, with the error on it."""
    if store.in_transaction:
        raise ValueError("apply runs each item in its own transaction")
    started = _now()
    report: dict[str, Any] = {"applied": [], "failed": [], "undecided": 0}
    for item in items(store):
        if item.get("applied_at"):
            continue
        if not item.get("mark") and item["category"] == "drafts" and _tracker_fills(store, item):
            item |= {"mark": "keep", "marked_at": _now(), "marked_by": "tracker"}
        if not item.get("mark"):
            report["undecided"] += 1
            continue
        store.begin()
        try:
            outcome = _execute(store, item, legacy_db)
        except Exception as error:  # one item's failure leaves the others to run
            store.rollback()
            store.begin()
            _put(store, item | {"outcome": {"error": f"{type(error).__name__}: {error}"}})
            store.commit()
            report["failed"].append({"key": item["key"], "error": type(error).__name__})
            continue
        _put(store, item | {"applied_at": _now(), "outcome": outcome})
        store.commit()
        report["applied"].append({"key": item["key"], "mark": item["mark"], **outcome})
    store.begin()
    store.insert_one(
        "runs",
        {
            "job": "review_apply",
            "started_at": started,
            "ended_at": _now(),
            "status": "ok" if not report["failed"] else "partial",
            "detail_json": json.dumps(report, sort_keys=True, default=str),
        },
    )
    store.commit()
    return report


# --- CLI: ``kernel review <load|list|mark|add|apply>`` ----------------------------------------


def register(commands: Any) -> None:
    """Add ``review`` to ``kernel``'s parser (``commands`` is its subparsers action)."""
    review = commands.add_parser("review", help="keep or discard legacy data, item by item")
    review.add_argument("verb", choices=["load", "list", "mark", "add", "apply"])
    review.add_argument("--db", type=Path, required=True)
    review.add_argument("--legacy-db", type=Path, help="load: required; apply: read-only")
    review.add_argument("--root", type=Path, default=thesis.DEFAULT_ROOT, help="holdings folder")
    review.add_argument("--category", choices=list(CATEGORIES), help="list: one category")
    review.add_argument("--key", action="append", default=[], help="mark: an item key")
    review.add_argument("--choice", choices=[*CHOICES, "clear"], help="mark: the choice")
    review.add_argument("--title", help="add: the question")
    review.add_argument("--summary", default="", help="add: what the owner needs to decide")
    review.add_argument("--link", help="add: a reader path or https address")
    review.add_argument("--ref", help="add: a stable id, so a second add is the same item")


def run(args: Any) -> int:
    store = KernelStore.open(args.db)
    try:
        if args.verb == "load":
            if args.legacy_db is None:
                raise ValueError("load needs --legacy-db")
            out: object = load(store, args.legacy_db, args.root)
        elif args.verb == "mark":
            if not args.key or args.choice is None:
                raise ValueError("mark needs --key and --choice")
            out = mark(store, args.key, None if args.choice == "clear" else args.choice)
        elif args.verb == "add":
            out = {"key": add(store, args.title or "", args.summary, link=args.link, ref=args.ref)}
        elif args.verb == "apply":
            out = apply(store, args.legacy_db)
        else:
            found = items(store, args.category)
            decided, total = progress(found)
            out = {"decided": decided, "total": total, "items": found}
    except ValueError as error:
        print(f"kernel: refused: {error}", file=sys.stderr)
        return 4
    finally:
        store.close()
    print(json.dumps(out, indent=2, default=str))
    return 0
