"""``roster.*``: which issuers the kernel follows (owner decision 2026-11-29).

- **Portfolio**: the stocks the Portfolio Tracker holds now, read from its read-only API
  (``/api/v1/portfolio/positions`` and ``/api/v1/securities``). Funds, cash and option legs
  are not issuers to read out. When the tracker cannot be read, the last list stands and the
  failure is recorded; a partial answer never empties the portfolio. When the tracker says
  its snapshot is partial (an account lags its provider sync) or its account coverage cannot
  be read, new names are added but no name is removed: a lagging account looks like a sale.
- **Evaluation list and watchlist**: owned here and edited by the owner (reader or CLI).
  Legacy list rows joined only where the owner kept them at the K8 cutover review.
  A thesis file's ``"_status": "evaluation"`` stays behind the kernel list as a fallback:
  such a name shows with ``source = thesis_file``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any, cast

from kernel import issuers
from kernel.store import KernelStore

TRACKER_URL = "http://127.0.0.1:8000"  # the tracker API's loopback address on the host
LISTS: tuple[str, ...] = ("evaluation", "watchlist")
TIMEOUT_S = 20
# What each list gets (owner, 2027-01-01). Every fetch and every AI call about a company asks
# ``require`` first, so a name on no list costs nothing, whoever passes it in.
DOCUMENTS, FIGURES, PRICES, MODEL = "documents", "SEC figures", "prices", "AI calls"
PEER = "Peer"  # named by a packaged peer or value-chain map: compared, never read
PRESCRIBED: dict[str | None, frozenset[str]] = {
    "Portfolio": frozenset({DOCUMENTS, FIGURES, PRICES, MODEL}),
    "Evaluation": frozenset({DOCUMENTS, FIGURES, PRICES, MODEL}),
    "Watchlist": frozenset(),
    PEER: frozenset({FIGURES, PRICES}),
    None: frozenset(),
}


class TrackerError(Exception):
    pass


class OffListError(ValueError):
    """The company's list does not prescribe this data, so nothing was fetched or asked."""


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
    """Tickers of held stocks: a positive position, no option contract, asset type Stock. An
    option symbol is left out even when the tracker marks no contract on it."""
    stock_ids = {
        s.get("security_id")
        for s in records(securities, "securities")
        if s.get("asset_type") == "Stock" and not s.get("option_contract")
    }
    held: set[str] = set()
    for position in records(positions, "positions"):
        ticker = str(position.get("ticker") or "")
        if position.get("option_contract") or issuers.is_option_symbol(ticker):
            continue
        try:
            quantity = float(position.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if quantity > 0 and position.get("security_id") in stock_ids and ticker:
            held.add(issuers.kernel_ticker(ticker))
    return sorted(held)


def sync_portfolio(store: KernelStore, base: str | None = None) -> dict[str, Any]:
    """Make the kernel portfolio equal the tracker's held stocks; record the run."""
    base = base or os.environ.get("PORTFOLIO_TRACKER_URL") or TRACKER_URL
    started = _now()
    detail: dict[str, Any] = {"source": "portfolio_tracker"}
    lagging: list[str] = []
    securities: dict[str, Any] = {}
    try:
        positions = fetch(base, "/api/v1/portfolio/positions")
        securities = fetch(base, "/api/v1/securities")
        tickers = held_stocks(positions, securities)
        if not tickers:
            raise TrackerError("the tracker returned no held stock")
        detail["snapshot_date"] = positions.get("snapshot_date")
        lagging = coverage_gap(base)
        status, reason = "ok", None
    except TrackerError as error:
        tickers, status, reason = [], "failed", str(error)
    own = not store.in_transaction
    if own:
        store.begin()
    if status == "ok":
        if lagging:
            deferred = sorted(
                t
                for t in set(store.portfolio_tickers()) - set(tickers)
                if not issuers.is_option_symbol(t)
            )
            tickers = sorted(set(tickers) | set(deferred))
            detail |= {"partial": lagging, "removal_deferred": deferred}
        added, removed = store.set_portfolio(tickers)
        _name_issuers(store, tickers, securities)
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


def _name_issuers(
    store: KernelStore, tickers: Sequence[str], securities: Mapping[str, Any]
) -> None:
    """The tracker's security names, for held issuers with no name yet."""
    for security in records(securities, "securities"):
        ticker = issuers.kernel_ticker(str(security.get("ticker") or ""))
        issuer_id = store.issuer_id(ticker) if ticker in tickers else None
        if issuer_id is not None and not security.get("option_contract"):
            store.set_issuer_name(issuer_id, str(security.get("name") or ""))


def coverage_gap(base: str) -> list[str]:
    """Why the tracker's snapshot may miss holdings: lagging account ids, or [] when complete."""
    try:
        meta = fetch(base, "/api/v1/accounts").get("meta")
    except TrackerError as error:
        return [f"accounts unreadable: {error}"]
    if not isinstance(meta, dict):
        return ["accounts unreadable: no meta"]
    meta = cast(dict[str, Any], meta)
    coverage = meta.get("account_coverage")
    lagging: list[object] = []
    if isinstance(coverage, dict):
        ids = cast(dict[str, Any], coverage).get("lagging_account_ids")
        if isinstance(ids, list):
            lagging = cast(list[object], ids)
    if lagging:
        return [f"account {a}" for a in lagging]
    return ["snapshot marked partial"] if meta.get("is_partial") else []


def owner_list(store: KernelStore, name: str) -> list[dict[str, Any]]:
    """The kernel list: the one source the loop, the reader and the risk page read. A thesis
    file's ``_status`` does not add a name (owner, 2026-11-30)."""
    return [
        {
            "ticker": str(r["ticker"]),
            "added_at": r["added_at"],
            "note": r["note"],
            "author": r["author"],
        }
        for r in store.owner_list(name)
    ]


def groups(store: KernelStore) -> dict[str, str]:
    """Each followed company and its one list: a held name is Portfolio, then Evaluation comes
    before Watchlist."""
    out = dict.fromkeys(store.portfolio_tickers(), "Portfolio")
    for name in LISTS:
        for row in store.owner_list(name):
            out.setdefault(str(row["ticker"]), name.capitalize())
    return out


def group(store: KernelStore, ticker: str) -> str | None:
    """The one list a company is on, ``PEER``, or None."""
    symbol = issuers.kernel_ticker(ticker)
    return groups(store).get(symbol) or (PEER if store.is_peer(symbol) else None)


def require(store: KernelStore, ticker: str, data: str) -> None:
    """Refuse data ``PRESCRIBED`` does not name for the company's list."""
    on = group(store, ticker)
    if data not in PRESCRIBED[on]:
        where = f"on the {on.lower()} list" if on else "on no list"
        raise OffListError(
            f"{ticker} is {where}, which gets no {data}; "
            "kernel roster add puts it on the evaluation list"
        )


def change(
    store: KernelStore, name: str, ticker: str, *, add: bool, note: str | None = None
) -> bool:
    if name not in LISTS:
        raise ValueError(f"unknown list {name!r}; one of {', '.join(LISTS)}")
    if not ticker.strip() or not ticker.replace(".", "").replace("-", "").isalnum():
        raise ValueError(f"not a ticker: {ticker!r}")
    # A removal stays open, so an option symbol listed by mistake can be taken off.
    symbol = issuers.issuer_ticker(ticker) if add else ticker
    own = not store.in_transaction
    if own:
        store.begin()
    done = (
        store.add_to_list(name, symbol, added_at=_now(), note=note)
        if add
        else store.remove_from_list(name, symbol)
    )
    if own:
        store.commit()
    return done
