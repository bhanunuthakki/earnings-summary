"""The journal: owner actions, supersede, and the one-time legacy copy (synthetic legacy DB)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import journal
from kernel.store import KernelStore

LEGACY = """
CREATE TABLE analyst_notes (id INTEGER PRIMARY KEY, ticker TEXT, kind TEXT, body TEXT,
    status TEXT, source TEXT, created_at TEXT, updated_at TEXT, supersedes_id INTEGER,
    user_id TEXT);
CREATE TABLE decisions (id INTEGER PRIMARY KEY, ticker TEXT, user_notes TEXT, source_prose TEXT,
    rationale_excerpt TEXT, decided_by TEXT, outcome_label TEXT, made_at TEXT);
CREATE TABLE position_entries (id INTEGER PRIMARY KEY, ticker TEXT, entry_thesis_excerpt TEXT,
    lessons TEXT, exit_reason TEXT, source TEXT, exit_date TEXT, superseded_by_entry_id INTEGER,
    created_at TEXT);
CREATE TABLE thesis_ledger_entries (id INTEGER PRIMARY KEY, ticker TEXT, body TEXT,
    created_at TEXT);
CREATE TABLE owner_profile_facts (id INTEGER PRIMARY KEY, category TEXT, key TEXT,
    value_json TEXT, narrative TEXT, status TEXT, is_latest INTEGER, created_at TEXT);
INSERT INTO owner_profile_facts VALUES
    (1, 'capacity', 'human_capital.max_drawdown', '0.35', NULL, 'affirmed', 0, '2026-05-01'),
    (2, 'capacity', 'human_capital.max_drawdown', '0.30', 'Can sit through a 30% fall',
     'affirmed', 1, '2026-06-01');
INSERT INTO analyst_notes VALUES
    (1, 'ACME', 'question', 'Is churn rising?', 'open', 'manual', '2026-01-02', NULL, NULL, 'u'),
    (2, 'ACME', 'question', 'Is churn rising in EU?', 'open', 'chat', '2026-01-03', NULL, 1, 'u'),
    (3, NULL, 'musing', 'Rates matter', 'weird', 'auto', '2026-01-04', NULL, NULL, 'u');
INSERT INTO decisions VALUES
    (1, 'ACME', NULL, 'Hold: thesis intact', NULL, 'advisor', NULL, '2026-02-01'),
    (2, 'ACME', 'Trimmed 10%', NULL, NULL, 'owner', 'right', '2026-02-02');
INSERT INTO position_entries VALUES
    (1, 'ACME', 'Durable moat', NULL, NULL, 'manual', '2026-03-01', NULL, '2025-01-01');
INSERT INTO thesis_ledger_entries VALUES (1, 'ACME', 'Raised margin floor', '2026-04-01');
"""


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def test_add_and_actions(store: KernelStore) -> None:
    note = journal.add(store, body=" Watch NRR ", kind="watch", ticker="acme")
    journal.act(store, note, "resolve", "NRR held at 120%")
    row = store.journal(ids=[note])[0]
    assert (row["status"], row["body"], row["ticker"]) == ("resolved", "Watch NRR", "ACME")
    assert json.loads(row["detail_json"]) == {"resolution_note": "NRR held at 120%"}
    journal.act(store, note, "reclassify", "question")
    journal.act(store, note, "archive")
    assert store.journal(ids=[note])[0]["kind"] == "question"
    assert [r["id"] for r in store.journal(status="archived")] == [note]
    journal.act(store, note, "unarchive")
    assert store.journal(ids=[note])[0]["status"] == "open"
    with pytest.raises(ValueError, match="kind"):
        journal.add(store, body="x", kind="news")
    with pytest.raises(ValueError, match="action"):
        journal.act(store, note, "delete")


def test_supersede_keeps_the_old_row(store: KernelStore) -> None:
    old = journal.add(store, body="Margin floor 30%", kind="assumption", ticker="ACME")
    new = journal.act(store, old, "supersede", "Margin floor 28%")
    rows = {r["id"]: r for r in store.journal()}
    assert rows[old]["status"] == "superseded" and rows[old]["body"] == "Margin floor 30%"
    assert rows[new]["ref_id"] == old and rows[new]["kind"] == "assumption"


def test_import_legacy_once(store: KernelStore, tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.executescript(LEGACY)
    conn.close()
    before = legacy.read_bytes()
    copied = journal.import_legacy(store, legacy)
    assert copied == {
        "analyst_notes": 3,
        "decisions": 2,
        "position_entries": 1,
        "thesis_ledger_entries": 1,
        "owner_profile_facts": 2,
    }
    assert legacy.read_bytes() == before  # read-only source
    rows = {r["legacy_ref"]: r for r in store.journal()}
    assert rows["analyst_notes:2"]["ref_id"] == rows["analyst_notes:1"]["id"]
    assert rows["analyst_notes:2"]["author"] == "agent"
    assert rows["analyst_notes:3"]["status"] == "open"  # unknown legacy status
    assert rows["analyst_notes:3"]["author"] == "machine"
    assert (rows["decisions:1"]["author"], rows["decisions:1"]["status"]) == ("machine", "open")
    assert rows["decisions:2"]["body"] == "Trimmed 10%"
    assert rows["decisions:2"]["status"] == "resolved"
    assert rows["position_entries:1"]["status"] == "resolved"
    assert rows["thesis_ledger_entries:1"]["kind"] == "thesis_change"
    limit = rows["owner_profile_facts:2"]
    assert (limit["kind"], limit["status"], limit["body"]) == (
        "constraint",
        "open",
        "Can sit through a 30% fall",
    )
    assert rows["owner_profile_facts:1"]["status"] == "archived"
    assert rows["owner_profile_facts:1"]["body"] == "human_capital.max_drawdown: 0.35"
    assert "user_id" not in json.loads(rows["analyst_notes:1"]["detail_json"])
    assert journal.import_legacy(store, legacy) == dict.fromkeys(copied, 0)
