"""``roster.*``: which issuers the kernel follows (owner decision 2026-11-29).

- **Portfolio**: the stocks the Portfolio Tracker holds now, read from its read-only API
  (``/api/v1/portfolio/positions`` and ``/api/v1/securities``). Funds, cash and option legs
  are not issuers to read out. When the tracker cannot be read, the last list stands and the
  failure is recorded; a partial answer never empties the portfolio.
- **Evaluation list and watchlist**: owned here and edited by the owner (reader or CLI),
  carried over once from legacy. A thesis file's ``"_status": "evaluation"`` stays behind
  the kernel list as a fallback: such a name shows with ``source = thesis_file``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from kernel import thesis
from kernel.legacy_sync import legacy_rows, open_legacy_read_only
from kernel.store import KernelStore

TRACKER_URL = "http://127.0.0.1:8000"  # the tracker API's loopback address on the host
LISTS: tuple[str, ...] = ("evaluation", "watchlist")
TIMEOUT_S = 20


class TrackerError(Exception):
    pass


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def fetch(base: str, path: str) -> dict[str, Any]:
    url = base.rstrip("/") + path
    if not url.startswith(("http://127.0.0.1", "http://localhost", "https://")):
        raise TrackerError(f"refused tracker address {base!r}")
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as response:
            loaded = json.loads(response.read())
    except (OSError, ValueError) as error:
        raise TrackerError(f"{path}: {type(error).__name__}") from error
    if not isinstance(loaded, dict):
        raise TrackerError(f"{path}: not a JSON object")
    return cast(dict[str, Any], loaded)


def records(payload: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    items = payload.get(key)
    if not isinstance(items, list):
        return []
    return [
        cast(dict[str, Any], item) for item in cast(list[object], items) if isinstance(item, dict)
    ]


def held_stocks(positions: Mapping[str, Any], securities: Mapping[str, Any]) -> list[str]:
    """Tickers of held stocks: a positive position, no option contract, asset type Stock."""
    stock_ids = {
        s.get("security_id")
        for s in records(securities, "securities")
        if s.get("asset_type") == "Stock" and not s.get("option_contract")
    }
    held: set[str] = set()
    for position in records(positions, "positions"):
        if position.get("option_contract"):
            continue
        try:
            quantity = float(position.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if quantity > 0 and position.get("security_id") in stock_ids and position.get("ticker"):
            held.add(str(position["ticker"]).upper())
    return sorted(held)


def sync_portfolio(store: KernelStore, base: str | None = None) -> dict[str, Any]:
    """Make the kernel portfolio equal the tracker's held stocks; record the run."""
    base = base or os.environ.get("PORTFOLIO_TRACKER_URL") or TRACKER_URL
    started = _now()
    detail: dict[str, Any] = {"source": "portfolio_tracker"}
    try:
        positions = fetch(base, "/api/v1/portfolio/positions")
        tickers = held_stocks(positions, fetch(base, "/api/v1/securities"))
        if not tickers:
            raise TrackerError("the tracker returned no held stock")
        detail["snapshot_date"] = positions.get("snapshot_date")
        status, reason = "ok", None
    except TrackerError as error:
        tickers, status, reason = [], "failed", str(error)
    own = not store.in_transaction
    if own:
        store.begin()
    if status == "ok":
        added, removed = store.set_portfolio(tickers)
        detail |= {"portfolio": tickers, "added": added, "removed": removed}
    else:
        detail |= {"portfolio_kept": store.portfolio_tickers()}
    store.insert_one(
        "runs",
        {
            "job": "roster",
            "started_at": started,
            "ended_at": _now(),
            "status": status,
            "reason_code": reason,
            "detail_json": json.dumps(detail, sort_keys=True),
        },
    )
    if own:
        store.commit()
    return {"status": status, "reason": reason, **detail}


def owner_list(
    store: KernelStore, name: str, root: Path = thesis.DEFAULT_ROOT
) -> list[dict[str, Any]]:
    """The kernel list, then (evaluation only) thesis-file names the list does not have."""
    rows = [
        {
            "ticker": str(r["ticker"]),
            "added_at": r["added_at"],
            "note": r["note"],
            "author": r["author"],
            "source": "kernel",
        }
        for r in store.owner_list(name)
    ]
    if name == "evaluation" and root.is_dir():
        listed = {row["ticker"] for row in rows} | set(store.portfolio_tickers())
        for path in sorted(root.glob("*.json")):
            try:
                status = json.loads(path.read_text()).get("_status")
            except (OSError, ValueError, AttributeError):
                continue
            if status == "evaluation" and path.stem.upper() not in listed:
                rows.append(
                    {
                        "ticker": path.stem.upper(),
                        "added_at": None,
                        "note": None,
                        "author": "owner",
                        "source": "thesis_file",
                    }
                )
    return rows


def change(
    store: KernelStore, name: str, ticker: str, *, add: bool, note: str | None = None
) -> bool:
    if name not in LISTS:
        raise ValueError(f"unknown list {name!r}; one of {', '.join(LISTS)}")
    if not ticker.strip() or not ticker.replace(".", "").replace("-", "").isalnum():
        raise ValueError(f"not a ticker: {ticker!r}")
    own = not store.in_transaction
    if own:
        store.begin()
    done = (
        store.add_to_list(name, ticker.strip().upper(), added_at=_now(), note=note)
        if add
        else store.remove_from_list(name, ticker.strip().upper())
    )
    if own:
        store.commit()
    return done


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy's active evaluation list and watchlist once (read-only source)."""
    source = open_legacy_read_only(legacy_db)
    copied: dict[str, int] = dict.fromkeys(LISTS, 0)
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        for row in legacy_rows(source, "tracked_companies"):
            name = row.get("list_type")
            if name not in LISTS or row.get("archived_at") or not row.get("ticker"):
                continue
            added = store.add_to_list(
                str(name),
                str(row["ticker"]).strip().upper(),
                added_at=str(row.get("added_at") or row.get("created_at") or _now()),
                note=row.get("notes") or row.get("note"),
                author="owner",
                legacy_ref=f"tracked_companies:{row['id']}",
            )
            copied[str(name)] += int(added)
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        source.close()
    if own:
        store.commit()
    return copied
