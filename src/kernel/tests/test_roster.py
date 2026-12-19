"""The roster: portfolio from the Portfolio Tracker API, owner lists kept in the kernel."""

from __future__ import annotations

import json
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
    state: dict[str, Any] = {"up": True, "accounts": {"meta": {"is_partial": False}}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            body = {
                "/api/v1/portfolio/positions": POSITIONS,
                "/api/v1/securities": SECURITIES,
                "/api/v1/accounts": state["accounts"],
            }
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


def test_a_partial_snapshot_adds_but_never_removes(
    store: KernelStore, tracker: dict[str, Any]
) -> None:
    store.begin()
    store.set_portfolio(["META", "MELI"])
    store.commit()
    tracker["accounts"] = {
        "meta": {"is_partial": True, "account_coverage": {"lagging_account_ids": [6, 8]}}
    }
    done = roster.sync_portfolio(store, tracker["url"])
    assert done["status"] == "ok" and done["added"] == ["NOW"] and done["removed"] == []
    assert done["partial"] == ["account 6", "account 8"]
    assert done["removal_deferred"] == ["META"]
    assert store.portfolio_tickers() == ["MELI", "META", "NOW"]
    tracker["accounts"] = {"meta": {"is_partial": False, "account_coverage": {}}}
    whole = roster.sync_portfolio(store, tracker["url"])
    assert whole["removed"] == ["META"] and "partial" not in whole


def test_sync_refuses_a_non_loopback_http_address(store: KernelStore) -> None:
    assert roster.sync_portfolio(store, "http://example.com")["status"] == "failed"


def test_the_kernel_list_is_the_only_source(store: KernelStore, tmp_path: Path) -> None:
    root = tmp_path / "holdings"
    root.mkdir()
    (root / "TSM.json").write_text(json.dumps({"_status": "evaluation"}))  # a file adds nothing
    assert roster.change(store, "evaluation", "wix", add=True, note="margin story")
    assert not roster.change(store, "evaluation", "WIX", add=True)
    assert [r["ticker"] for r in roster.owner_list(store, "evaluation")] == ["WIX"]
    assert roster.change(store, "evaluation", "WIX", add=False)
    assert roster.owner_list(store, "evaluation") == []
    with pytest.raises(ValueError, match="list"):
        roster.change(store, "portfolio", "MELI", add=True)


def test_a_share_class_alias_is_one_issuer(tmp_path: Path) -> None:
    """GOOG is the kernel's GOOGL: no write path makes a second issuer row for it."""
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    held = store.ensure_issuer("GOOGL")
    assert store.ensure_issuer("goog") == held
    assert store.issuer_id("GOOG") == held
    assert store.add_to_list("evaluation", "GOOG", added_at="2026-11-01")
    store.commit()
    assert [r["ticker"] for r in store.owner_list("evaluation")] == ["GOOGL"]
    assert store.conn.execute("SELECT COUNT(*) FROM issuers").fetchone()[0] == 1


def test_sync_promotes_held_names_out_of_evaluation_and_watchlist(
    store: KernelStore, tracker: dict[str, Any]
) -> None:
    """When a tracked evaluation or watchlist stock enters live holdings, roster sync promotes it
    into the portfolio and clears its stale pre-buy list row (including share-class aliases)."""
    assert roster.change(store, "evaluation", "NOW", add=True, note="candidate")
    assert roster.change(store, "watchlist", "MELI", add=True, note="watch")
    assert roster.change(store, "evaluation", "GOOG", add=True, note="alias")
    done = roster.sync_portfolio(store, tracker["url"])
    assert done["status"] == "ok" and set(store.portfolio_tickers()) == {"MELI", "NOW"}
    assert [r["ticker"] for r in roster.owner_list(store, "evaluation")] == ["GOOGL"]
    assert roster.owner_list(store, "watchlist") == []
    # Buying GOOG via alias promotes GOOGL out of evaluation without adding a duplicate issuer.
    store.begin()
    added, _ = store.set_portfolio(["MELI", "NOW", "GOOG"])
    store.commit()
    assert added == ["GOOGL"]
    assert roster.owner_list(store, "evaluation") == []
    assert store.portfolio_tickers() == ["GOOGL", "MELI", "NOW"]
