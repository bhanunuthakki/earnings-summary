"""Schema migrations, backup and restore, and the doctor (no network, no model call)."""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from kernel import __main__ as cli
from kernel import acquire, protect
from kernel import store as kernel_store
from kernel.store import KernelStore


def _columns(path: Path) -> dict[str, list[tuple[str, str]]]:
    conn = sqlite3.connect(path)
    tables = [
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
    ]
    out = {
        t: [(str(r[1]), str(r[2])) for r in conn.execute(f'PRAGMA table_info("{t}")')]
        for t in tables
    }
    conn.close()
    return out


def _version_one(path: Path) -> None:
    """Turn a new file back into schema version 1, as the host database was."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, called_at TEXT NOT NULL);"
        "ALTER TABLE thesis_checks DROP COLUMN period_end;"
        "ALTER TABLE thesis_checks DROP COLUMN period_type;"
        "ALTER TABLE thesis_checks DROP COLUMN value;"
        "ALTER TABLE thesis_checks DROP COLUMN thesis_sha256;"
        "DROP TABLE owner_lists;"
        "ALTER TABLE journal DROP COLUMN status;"
        "ALTER TABLE journal DROP COLUMN updated_at;"
        "ALTER TABLE journal DROP COLUMN ref_id;"
        "ALTER TABLE journal DROP COLUMN detail_json;"
        "ALTER TABLE journal DROP COLUMN author;"
        "PRAGMA user_version = 1;"
    )
    conn.close()


def test_migrations_bring_version_one_to_the_new_schema(tmp_path: Path) -> None:
    fresh, old = tmp_path / "fresh.db", tmp_path / "old.db"
    KernelStore.create(fresh).close()
    KernelStore.create(old).close()
    _version_one(old)
    with pytest.raises(kernel_store.SchemaVersionError, match="kernel migrate"):
        KernelStore.open(old)
    assert kernel_store.migrate(old) == [2, 3, 4, 5, 6]
    assert _columns(old) == _columns(fresh)
    KernelStore.open(old).close()
    assert kernel_store.migrate(old) == []


def test_v6_keeps_stored_closes_and_adds_dividend_columns(tmp_path: Path) -> None:
    """A version 5 file with closes moves to v6 through ``kernel migrate``: the closes stay,
    the new columns are empty until the next price sync backfills them."""
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    conn = sqlite3.connect(db)
    conn.executescript(kernel_store.MIGRATIONS[5] + ";\nPRAGMA user_version = 5;")  # v5 series
    conn.execute(
        "INSERT INTO series (series_key, ticker, kind, observed_on, value, publisher, captured_at)"
        " VALUES ('price:AAA', 'AAA', 'price', '2026-11-27', 10.0, 'yahoo_finance', 't')"
    )
    conn.commit()
    conn.close()
    assert "dividend" not in dict(_columns(db)["series"])
    assert cli.main(["migrate", "--db", str(db), "--backup-to", str(tmp_path / "b")]) == 0
    store = KernelStore.open(db)
    row = store.series("price:AAA")[0]
    assert (row["value"], row["dividend"], row["adj_close"]) == (10.0, None, None)
    store.close()


def test_unknown_version_is_refused_and_the_loop_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(kernel_store.SchemaVersionError, match="unknown to this code"):
        kernel_store.migrate(db)
    assert cli.main(["loop", "--db", str(db), "--since", "2026-06-30", "--no-llm", "--no-sec"]) == 3
    assert "schema version 99" in capsys.readouterr().err


def _filled(tmp_path: Path) -> KernelStore:
    store = KernelStore.create(tmp_path / "live" / "k.db")
    store.begin()
    acquire.store_bytes(
        store,
        ticker="ACME",
        source="ir_doc",
        kind="ir_press_release",
        url="https://ir.acme/q3.html",
        content=b"<html><p>Revenue grew 22% to $120.</p></html>",
        period_end="2026-09-30",
        filed_at="2026-10-29T20:05:00+00:00",
    )
    store.commit()
    return store


def test_backup_restores_with_equal_counts_and_blobs(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    made = protect.backup(store, tmp_path / "backups", now=dt.datetime(2026, 11, 29, tzinfo=dt.UTC))
    assert made["integrity"] == [] and made["blobs"] == 1
    target = tmp_path / "restored" / "k.db"
    done = protect.restore(Path(made["backup"]), target)
    assert done["ok"], done["problems"]
    assert done["counts"] == store.counts()
    with pytest.raises(FileExistsError):
        protect.restore(Path(made["backup"]), target)
    restored = KernelStore.open(target)
    blob = restored.blob(restored.blob_hashes()[0])
    blob.write_bytes(b"tampered")
    assert protect.blob_problems(restored)["hash_mismatch"] == [blob.name]
    restored.close()
    store.close()


def test_doctor_reports_an_overdue_readout(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    early = protect.doctor(
        store, since="2026-06-30", now=dt.datetime(2026, 10, 30, tzinfo=dt.UTC), cli=False
    )
    assert early["ok"] and early["overdue"] == []
    late = protect.doctor(
        store, since="2026-06-30", now=dt.datetime(2026, 10, 30, 3, tzinfo=dt.UTC), cli=False
    )
    assert not late["ok"] and late["problems"] == ["readout overdue: ACME 2026-09-30"]
    store.close()
