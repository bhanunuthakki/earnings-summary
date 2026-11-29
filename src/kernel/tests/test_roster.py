"""The roster: portfolio from the Portfolio Tracker API, owner lists kept in the kernel."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from kernel import roster
from kernel.store import KernelStore

SECURITIES = {
    "securities": [
        {"security_id": 1, "ticker": "MELI", "asset_type": "Stock", "option_contract": None},
        {"security_id": 2, "ticker": "VTI", "asset_type": "ETF", "option_contract": None},
        {"security_id": 3, "ticker": "CUR:USD", "asset_type": "Cash", "option_contract": None},
        {
            "security_id": 4,
            "ticker": "NOW280121C00170000",
            "asset_type": "Stock",
            "option_contract": {"underlying_ticker": "NOW"},
        },
        {"security_id": 5, "ticker": "NOW", "asset_type": "Stock", "option_contract": None},
        {"security_id": 6, "ticker": "META", "asset_type": "Stock", "option_contract": None},
    ]
}
POSITIONS = {
    "snapshot_date": "2026-11-29",
    "positions": [
        {"security_id": 1, "ticker": "MELI", "quantity": "65.7", "option_contract": None},
        {"security_id": 2, "ticker": "VTI", "quantity": "390", "option_contract": None},
        {"security_id": 3, "ticker": "CUR:USD", "quantity": "6759", "option_contract": None},
        {
            "security_id": 4,
            "ticker": "NOW280121C00170000",
            "quantity": "-2",
            "option_contract": {"underlying_ticker": "NOW"},
        },
        {"security_id": 5, "ticker": "NOW", "quantity": "373.7", "option_contract": None},
    ],
}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


@pytest.fixture
def tracker() -> Iterator[dict[str, Any]]:
    state: dict[str, Any] = {"up": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            body = {"/api/v1/portfolio/positions": POSITIONS, "/api/v1/securities": SECURITIES}
            if not state["up"] or self.path not in body:
                self.send_response(503)
                self.end_headers()
                return
            data = json.dumps(body[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


def test_held_stocks_skip_funds_cash_options_and_unheld() -> None:
    assert roster.held_stocks(POSITIONS, SECURITIES) == ["MELI", "NOW"]


def test_sync_sets_the_portfolio_and_a_failure_keeps_it(
    store: KernelStore, tracker: dict[str, Any]
) -> None:
    store.begin()
    store.set_portfolio(["META", "MELI"])
    store.commit()
    done = roster.sync_portfolio(store, tracker["url"])
    assert done["status"] == "ok" and done["added"] == ["NOW"] and done["removed"] == ["META"]
    assert store.portfolio_tickers() == ["MELI", "NOW"]
    tracker["up"] = False
    failed = roster.sync_portfolio(store, tracker["url"])
    assert failed["status"] == "failed" and failed["portfolio_kept"] == ["MELI", "NOW"]
    assert store.portfolio_tickers() == ["MELI", "NOW"]
    last = store.last_run("roster")
    assert last is not None and last["status"] == "failed"


def test_sync_refuses_a_non_loopback_http_address(store: KernelStore) -> None:
    assert roster.sync_portfolio(store, "http://example.com")["status"] == "failed"


def test_owner_lists_and_the_thesis_file_fallback(store: KernelStore, tmp_path: Path) -> None:
    root = tmp_path / "holdings"
    root.mkdir()
    (root / "TSM.json").write_text(json.dumps({"_status": "evaluation"}))
    (root / "WIX.json").write_text(json.dumps({"_status": "evaluation"}))
    (root / "MELI.json").write_text(json.dumps({}))
    assert roster.change(store, "evaluation", "wix", add=True, note="margin story")
    assert not roster.change(store, "evaluation", "WIX", add=True)
    listed = roster.owner_list(store, "evaluation", root)
    assert [(r["ticker"], r["source"]) for r in listed] == [
        ("WIX", "kernel"),
        ("TSM", "thesis_file"),
    ]
    assert roster.change(store, "evaluation", "WIX", add=False)
    assert [r["ticker"] for r in roster.owner_list(store, "evaluation", root)] == ["TSM", "WIX"]
    with pytest.raises(ValueError, match="list"):
        roster.change(store, "portfolio", "MELI", add=True)


def test_import_legacy_lists_once(store: KernelStore, tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.executescript(
        "CREATE TABLE tracked_companies (id INTEGER PRIMARY KEY, ticker TEXT, list_type TEXT, "
        "added_at TEXT, archived_at TEXT);"
        "INSERT INTO tracked_companies VALUES (1, 'WIX', 'evaluation', '2026-01-01', NULL),"
        "(2, 'MSFT', 'watchlist', '2026-02-01', NULL), (3, 'OLD', 'evaluation', NULL, '2026-03-01'),"
        "(4, 'META', 'portfolio', NULL, NULL);"
    )
    conn.close()
    assert roster.import_legacy(store, legacy) == {"evaluation": 1, "watchlist": 1}
    assert roster.import_legacy(store, legacy) == {"evaluation": 0, "watchlist": 0}
    assert [r["ticker"] for r in store.owner_list("watchlist")] == ["MSFT"]
    assert store.portfolio_tickers() == []  # legacy never sets the portfolio
