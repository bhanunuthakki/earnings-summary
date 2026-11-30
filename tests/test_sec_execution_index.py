"""The one-pass receipt index selects exactly what the per-ticker reader selects."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pipeline import sec_operations_view
from pipeline.sec_operations_view import read_sec_coverage_state
from provenance.sec_execution import (
    SecExecutionReceipt,
    SecExecutionResult,
    SecExecutionScope,
    begin_sec_execution,
    finish_sec_execution,
    read_sec_execution_index,
    read_sec_executions,
)
from sqlite_runtime import SQLiteConnectionRole

NOW = datetime(2026, 11, 12, 9, tzinfo=UTC)
TICKERS = ("ACME", "BETA", "GAMMA", "NONE")
# The per-ticker query as it stood before the one-pass index; kept here as the oracle.
_ORIGINAL_LANE_QUERY = (
    "SELECT receipt.* FROM sec_execution_receipts AS receipt "
    "WHERE json_extract(receipt.payload_json,'$.scope.kind')=? "
    "AND EXISTS(SELECT 1 FROM json_each(receipt.payload_json,'$.scope.tickers') WHERE value=?) "
    "AND NOT EXISTS(SELECT 1 FROM sec_execution_receipts newer "
    "WHERE newer.attempt_id=receipt.attempt_id AND newer.sequence>receipt.sequence) "
    "ORDER BY (SELECT started.rowid FROM sec_execution_receipts AS started "
    "WHERE started.attempt_id=receipt.attempt_id AND started.sequence=0) DESC LIMIT 1"
)


def _original(conn: sqlite3.Connection, ticker: str) -> tuple[SecExecutionReceipt, ...]:
    selected: list[SecExecutionReceipt] = []
    for kind in ("native_capture", "inventory_sync"):
        row = conn.execute(_ORIGINAL_LANE_QUERY, (kind, ticker)).fetchone()
        if row is not None:
            selected.append(SecExecutionReceipt.model_validate_json(str(row[5])))
    return tuple(selected)


def _seed(conn: sqlite3.Connection) -> None:
    clock = iter(NOW + timedelta(minutes=step) for step in range(100))

    def attempt(
        kind: str, tickers: tuple[str, ...], key: str, result: SecExecutionResult | None
    ) -> None:
        scope = SecExecutionScope.model_validate({"kind": kind, "tickers": tickers})
        started = begin_sec_execution(conn, request_key=key, scope=scope, now=next(clock))
        if result is not None:
            finish_sec_execution(conn, started, result, now=next(clock))

    failed = SecExecutionResult(state="failed", reason_code="inventory_failed", failed=1)
    done = SecExecutionResult(state="succeeded", reason_code="inventory_complete")
    batch = SecExecutionResult(state="succeeded", reason_code="batch_complete", considered=2)
    # ACME inventory: a finished attempt (sequences 0-1 superseded by 2), then an incomplete retry.
    attempt("inventory_sync", ("ACME",), "acme-inventory", failed)
    attempt("inventory_sync", ("ACME",), "acme-inventory", None)
    # One native-capture batch names ACME and BETA; BETA then gets its own incomplete batch.
    attempt("native_capture", ("ACME", "BETA"), "batch-1", batch)
    attempt("native_capture", ("BETA",), "batch-2", None)
    # GAMMA has a single finished inventory attempt; NONE has no receipts.
    attempt("inventory_sync", ("GAMMA",), "gamma-inventory", done)


def test_index_matches_per_ticker_reader_and_original_query(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    db = migrated_db(tmp_path / "receipts.db")
    with sqlite3.connect(db) as conn:
        _seed(conn)
        index = read_sec_execution_index(conn)
        for ticker in TICKERS:
            expected = _original(conn, ticker)
            assert read_sec_executions(conn, ticker=ticker) == expected
            assert index.for_ticker(ticker) == expected

        acme = {receipt.scope.kind: receipt for receipt in index.for_ticker("ACME")}
        assert acme["inventory_sync"].state == "running"
        assert acme["native_capture"].scope.tickers == ("ACME", "BETA")
        assert [receipt.state for receipt in index.for_ticker("BETA")] == ["running"]
        assert [receipt.state for receipt in index.for_ticker("GAMMA")] == ["succeeded"]
        assert index.for_ticker("NONE") == ()


def test_coverage_build_reads_receipts_once_for_any_roster_size(
    tmp_path: Path, migrated_db: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = migrated_db(tmp_path / "roster.db")
    with sqlite3.connect(db) as conn:
        _seed(conn)
        conn.executemany(
            "INSERT INTO tracked_companies(ticker,name,list_type,sec_validated,filing_regime) "
            "VALUES(?,?,?,?,?)",
            [(ticker, ticker, "watchlist", 0, "10-K") for ticker in TICKERS]
            + [(f"IDX{number}", f"IDX{number}", "index_member", 0, "10-K") for number in range(60)],
        )
        conn.commit()

    statements: list[str] = []
    connect = sec_operations_view.connect_sqlite

    def traced(path: Path, *, role: SQLiteConnectionRole) -> sqlite3.Connection:
        opened = connect(path, role=role)
        opened.set_trace_callback(statements.append)
        return opened

    monkeypatch.setattr(sec_operations_view, "connect_sqlite", traced)
    summary = read_sec_coverage_state(db, as_of=NOW + timedelta(days=1))

    receipt_reads = [sql for sql in statements if "FROM sec_execution_receipts" in sql]
    assert len(receipt_reads) == 1
    by_ticker = {company.ticker: company for company in summary.companies}
    assert len(by_ticker) == 64
    assert by_ticker["ACME"].execution_state == "available"
    assert len(by_ticker["ACME"].executions) == 2
    assert by_ticker["NONE"].execution_state == "empty"
    assert by_ticker["IDX0"].execution_state == "empty"
