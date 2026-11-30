"""``lifecycle.sync``: open and close position entries as the book changes (legacy
``position_lifecycle.sync_position_lifecycle``, morning stage 0c; a daily duty of the loop).

A position entry is a journal row of kind ``position``, in the shape ``journal.import_legacy``
gives the copied legacy ``position_entries``: the body is the thesis excerpt at entry and the
detail holds ``entry_date``, ``entry_price``, ``entry_conviction``, ``entry_conditions``,
``exit_date``, ``exit_price``, ``outcome_vs_thesis`` and ``source``. Its natural key is the
ticker and entry date (``detail.key``).

The reconcile is state-based, as legacy was. Each run reads the tracker's positions and its
fills of the last ``days`` days (read-only API):

- a portfolio name (``roster``) with no open entry gets one. The entry date and price come
  from the earliest buy in the window, else today's date and the tracker's average cost; the
  conviction from the newest open conviction intent, else the newest decision with one; the
  excerpt from the thesis file; the conditions from the open decisions' falsifiers.
- an open entry closes only on evidence of an exit (owner, 2026-11-30): the tracker no longer
  holds the name and its fills hold a sell after the entry date. Exit date and price come from
  the latest such sell. The close is a new ``resolved`` row that supersedes the open one
  (``ref_id``); the open row is kept. An open entry whose name is missing from the tracker with
  no sell stays open and is reported as a tracker coverage gap (``coverage_gap``; ``gaps``).
  ``outcome_vs_thesis`` is a prefill from the code verdicts of the quarters ended by the exit:
  a broken case gives ``broke``, a pressured one ``mixed``, an intact one ``played_out``.

An unreachable tracker or a tracker with no held position changes nothing.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import journal, loop, roster, thesis
from kernel.store import KernelStore

KIND = "position"
SOURCE = "reconciler"
EXCERPT_CHARS = 600  # legacy _THESIS_EXCERPT_CAP
CONVICTIONS = ("low", "medium", "high")
OUTCOME = {"broken": "broke", "pressured": "mixed", "intact": "played_out"}


def _detail(row: sqlite3.Row) -> dict[str, Any]:
    loaded: object = json.loads(row["detail_json"] or "{}")
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}


def _num(value: object) -> float | None:
    try:
        return float(cast(Any, value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _fill(
    fills: Sequence[Mapping[str, Any]], kind: str, after: str, *, earliest: bool
) -> tuple[str | None, float | None]:
    """(date, per-share price) of the earliest buy or the latest sell after ``after``."""
    found = sorted(
        (f for f in fills if str(f.get("type") or "").lower() == kind),
        key=lambda f: str(f["date"]),
    )
    found = [f for f in found if str(f["date"])[:10] > after]
    if not found:
        return None, None
    pick = found[0] if earliest else found[-1]
    amount, quantity = _num(pick.get("amount")), _num(pick.get("quantity"))
    price = round(abs(amount) / abs(quantity), 4) if amount is not None and quantity else None
    return str(pick["date"])[:10], price


def excerpt(root: Path, ticker: str) -> str | None:
    """The thesis file's ``thesis`` statement, capped as legacy did."""
    try:
        loaded: object = json.loads((root / f"{ticker}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    text = cast(dict[str, Any], loaded).get("thesis") if isinstance(loaded, dict) else None
    return text.strip()[:EXCERPT_CHARS] if isinstance(text, str) and text.strip() else None


def conviction(rows: Sequence[sqlite3.Row]) -> str | None:
    """The newest open conviction intent (a 1-5 value or a legacy label), else the newest
    decision whose conviction is low, medium or high. ``rows`` are newest first."""
    for row in rows:
        detail = _detail(row)
        if (
            row["kind"] == "intent"
            and row["status"] == "open"
            and detail.get("intent_kind") == "conviction"
        ):
            label = str(row["body"] or "").strip().lower()
            value = detail.get("intent_value")
            if label in CONVICTIONS:
                return label
            number = _num(value)
            if number is not None:
                return f"{number:g}"
            if str(value or "").strip().lower() in CONVICTIONS:
                return str(value).strip().lower()
    for row in rows:
        label = str(_detail(row).get("conviction") or "").lower()
        if row["kind"] == "decision" and label in CONVICTIONS:
            return label
    return None


def conditions(rows: Sequence[sqlite3.Row]) -> str | None:
    """JSON of the live decisions' falsifiable conditions (legacy ``decision_conditions``
    copied with a decision, and the kernel's ``falsifier``), or None when there are none. A
    decision is live while open; an owner's stays live after it is resolved (legacy 0130)."""
    found: list[Any] = []
    for row in rows:
        detail = _detail(row)
        live = row["status"] == "open" or (row["status"] == "resolved" and row["author"] == "owner")
        if row["kind"] != "decision" or detail.get("draft") or not live:
            continue
        copied: object = detail.get("decision_conditions")
        if isinstance(copied, str):
            try:
                copied = json.loads(copied)
            except ValueError:
                copied = None
        found += cast(list[Any], copied) if isinstance(copied, list) else []
        if detail.get("falsifier"):
            found.append({"falsifier": detail["falsifier"], "decision_journal_id": row["id"]})
    return json.dumps(found, ensure_ascii=False) if found else None


def outcome(store: KernelStore, ticker: str, exit_date: str) -> str | None:
    """Legacy ``infer_outcome_vs_thesis`` over the kernel's case verdicts for the quarters
    that ended on or before the exit; None when there are none."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return None
    seen = {
        str(row["status"])
        for period in store.thesis_periods(issuer_id)
        if period <= exit_date
        for row in store.thesis_checks(issuer_id, period)
        if row["line_key"] == thesis.CASE
    }
    return next((OUTCOME[s] for s in OUTCOME if s in seen), None)


def sync(
    store: KernelStore,
    base: str | None,
    today: dt.date,
    *,
    root: Path = thesis.DEFAULT_ROOT,
    days: int = 30,
    get: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Open entries for new portfolio names; close the entries of names sold out of."""
    url = base or roster.TRACKER_URL

    def tracker(path: str) -> dict[str, Any]:
        return roster.fetch(url, path)

    fetch = get or tracker
    start = (today - dt.timedelta(days=days)).isoformat()
    try:
        positions = roster.records(fetch("/api/v1/portfolio/positions"), "positions")
        fills = roster.records(
            fetch(f"/api/v1/transactions?start_date={start}&limit=500"), "transactions"
        )
    except roster.TrackerError as error:
        return {"status": "tracker_unavailable", "reason": str(error)}
    held: dict[str, list[float]] = {}  # ticker -> [quantity, cost basis]
    for p in positions:
        quantity = _num(p.get("quantity")) or 0.0
        if p.get("ticker") and not p.get("option_contract") and quantity > 0:
            sums = held.setdefault(str(p["ticker"]).upper(), [0.0, 0.0])
            sums[0] += quantity
            sums[1] += _num(p.get("cost_basis")) or 0.0
    if not held:
        return {"status": "tracker_empty", "reason": "the tracker returned no held position"}
    by_ticker: dict[str, list[dict[str, Any]]] = {}
    for f in fills:
        if f.get("ticker") and f.get("date"):
            by_ticker.setdefault(str(f["ticker"]).upper(), []).append(f)
    rows = store.journal()
    entries = [r for r in rows if r["kind"] == KIND and r["ticker"]]
    open_rows = {str(r["ticker"]): r for r in entries if r["status"] == "open"}
    portfolio = set(store.portfolio_tickers())
    today_iso = today.isoformat()
    opened: list[str] = []
    closed: list[str] = []
    own = not store.in_transaction
    if own:
        store.begin()
    for ticker in sorted(portfolio - set(open_rows)):
        mine = [r for r in rows if r["ticker"] == ticker]
        last_exit = max(
            (str(_detail(r).get("exit_date") or "") for r in entries if r["ticker"] == ticker),
            default="",
        )
        day, price = _fill(by_ticker.get(ticker, []), "buy", last_exit, earliest=True)
        quantity, basis = held.get(ticker, [0.0, 0.0])
        if price is None and quantity and basis:
            price = round(basis / quantity, 4)
        day = day or today_iso
        text = excerpt(root, ticker)
        journal.add(
            store,
            body=text or f"Position in {ticker} opened {day}.",
            kind=KIND,
            ticker=ticker,
            author="machine",
            detail={
                "key": f"{ticker}:{day}",
                "ticker": ticker,
                "entry_date": day,
                "entry_price": price,
                "entry_conviction": conviction(mine),
                "entry_conditions": conditions(mine),
                "exit_date": None,
                "exit_price": None,
                "outcome_vs_thesis": None,
                "source": SOURCE,
            },
        )
        opened.append(ticker)
    gap: list[str] = []
    for ticker in sorted(set(open_rows) - set(held)):
        row = open_rows[ticker]
        detail = _detail(row)
        entered = str(detail.get("entry_date") or "")
        day, price = _fill(by_ticker.get(ticker, []), "sell", entered, earliest=False)
        if day is None:  # absent from the tracker, but no recorded exit: keep it open
            gap.append(ticker)
            continue
        kept = {k: v for k, v in detail.items() if k not in {"id", "created_at", "updated_at"}}
        closing = journal.add(
            store,
            body=str(row["body"]),
            kind=KIND,
            ticker=ticker,
            author=str(row["author"]),
            detail=kept
            | {
                "key": detail.get("key") or f"{ticker}:{entered or 'unknown'}",
                "exit_date": day,
                "exit_price": price,
                "outcome_vs_thesis": outcome(store, ticker, day),
                "closed_by": SOURCE,
            },
            ref_id=int(row["id"]),
        )
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        store.update_journal(closing, {"status": "resolved"})
        store.update_journal(int(row["id"]), {"status": "superseded", "updated_at": stamp})
        closed.append(ticker)
    if own:
        store.commit()
    return {
        "status": "ok",
        "opened": opened,
        "closed": closed,
        "unchanged": len(set(open_rows) - set(closed)),
        "coverage_gap": gap,
    }


def gaps(store: KernelStore) -> dict[str, str]:
    """Open entries the tracker does not hold, from the newest positions duty, each with the
    first date of its unbroken run of gap reports."""
    reports: list[tuple[str, set[str]]] = []  # newest first
    for row in reversed(store.runs(loop.DAILY)):
        got = json.loads(row["detail_json"] or "{}")
        result = got.get("results", {}).get("positions")
        if isinstance(result, dict) and result.get("status") == "ok":
            listed = cast(list[str], result.get("coverage_gap") or [])
            reports.append((str(got.get("date")), set(listed)))
    out: dict[str, str] = {}
    for ticker in sorted(reports[0][1] if reports else ()):
        out[ticker] = reports[0][0]
        for day, listed in reports[1:]:
            if ticker not in listed:
                break
            out[ticker] = day
    return out
