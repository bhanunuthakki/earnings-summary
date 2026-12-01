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
CREATE TABLE position_sizing_intent (id INTEGER PRIMARY KEY, user_id TEXT, ticker TEXT,
    intent_kind TEXT, intent_value REAL, narrative TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE position_sizing_intent_withdrawals (id INTEGER PRIMARY KEY, user_id TEXT,
    sizing_intent_id INTEGER, reason TEXT, created_at TEXT);
CREATE TABLE position_sizing_intent_supersessions (id INTEGER PRIMARY KEY, user_id TEXT,
    superseded_intent_id INTEGER, superseding_intent_id INTEGER, reason TEXT, created_at TEXT);
CREATE TABLE owner_decision_checkpoints (id INTEGER PRIMARY KEY, user_id TEXT,
    source_channel TEXT, source_event_id TEXT, checkpoint_schema_version TEXT,
    payload_sha256 TEXT, payload_json TEXT, retrospective INTEGER, created_at TEXT,
    confirmed_at TEXT);
CREATE TABLE owner_decision_checkpoint_decisions (checkpoint_id INTEGER, leg_id TEXT,
    leg_ordinal INTEGER, decision_id INTEGER, recorded_at TEXT);
CREATE TABLE owner_decision_checkpoint_sizing_intents (checkpoint_id INTEGER, leg_id TEXT,
    leg_ordinal INTEGER, sizing_intent_id INTEGER, recorded_at TEXT);
CREATE TABLE owner_decision_checkpoint_ledger_entries (checkpoint_id INTEGER,
    ledger_entry_id INTEGER, recorded_at TEXT);
INSERT INTO position_sizing_intent VALUES
    (1, 'u', 'ACME', 'target_weight_pct', 4.0, 'Cap at 4%', '2026-05-01', '2026-05-01'),
    (2, 'u', 'ACME', 'add_rung', 50.0, 'Add below 50', '2026-05-02', '2026-05-02'),
    (3, 'u', 'ACME', 'target_weight_pct', 5.0, NULL, '2026-05-03', '2026-05-03'),
    (4, 'u', 'ACME', 'covered_call_written', 80.0, 'Call at 80', '2026-05-04', '2026-05-04');
INSERT INTO position_sizing_intent_withdrawals VALUES (1, 'u', 2, 'Price ran', '2026-05-05');
INSERT INTO position_sizing_intent_supersessions VALUES
    (1, 'u', 1, 3, 'Raised the cap', '2026-05-03');
INSERT INTO owner_decision_checkpoints VALUES (1, 'u', 'session', 'e1', 'v1', 'abc',
    '{"legs": [{"action": "add", "ticker": "ACME", "why_now": "Margin held"}]}', 1,
    '2026-05-03', '2026-05-03');
INSERT INTO owner_decision_checkpoint_decisions VALUES (1, 'acme_add', 0, 2, '2026-05-03');
INSERT INTO owner_decision_checkpoint_sizing_intents VALUES (1, 'acme_add', 0, 3, '2026-05-03');
INSERT INTO owner_decision_checkpoint_ledger_entries VALUES (1, 1, '2026-05-03');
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


def test_grade_a_closed_position_is_a_superseding_row(store: KernelStore) -> None:
    held = journal.add(store, body="Entry thesis", kind="position", ticker="ACME")
    with pytest.raises(ValueError, match="closed position"):
        journal.grade(store, held, lessons="x")
    closed = journal.add(
        store, body="Entry thesis", kind="position", ticker="ACME",
        detail={"exit_date": "2026-03-02", "outcome_vs_thesis": "mixed"}, ref_id=held,
    )  # fmt: skip
    with pytest.raises(ValueError, match="outcome"):
        journal.grade(store, closed, outcome="won")
    with pytest.raises(ValueError, match="needs"):
        journal.grade(store, closed, lessons=" ")
    new = journal.grade(store, closed, exit_reason=" Thesis broke ", outcome="broke")
    rows = {r["id"]: r for r in store.journal()}
    assert rows[closed]["status"] == "superseded"
    assert json.loads(rows[closed]["detail_json"])["outcome_vs_thesis"] == "mixed"
    assert (rows[new]["status"], rows[new]["ref_id"], rows[new]["body"]) == (
        "resolved", closed, "Entry thesis",
    )  # fmt: skip
    assert json.loads(rows[new]["detail_json"]) == {
        "exit_date": "2026-03-02", "exit_reason": "Thesis broke", "graded_by": "owner",
        "outcome_vs_thesis": "broke",
    }  # fmt: skip
    with pytest.raises(ValueError, match="superseded"):
        journal.grade(store, closed, lessons="late")
    assert journal.grade(store, new, lessons="Size smaller") != new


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
        "position_sizing_intent": 4,
        "owner_decision_checkpoints": 1,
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
    cap, rung, raised = (rows[f"position_sizing_intent:{i}"] for i in (1, 2, 3))
    assert (cap["kind"], cap["status"], cap["author"]) == ("intent", "superseded", "owner")
    assert (rung["status"], json.loads(rung["detail_json"])["withdrawal"]["reason"]) == (
        "archived",
        "Price ran",
    )
    raised_detail = json.loads(raised["detail_json"])
    assert raised["ref_id"] == cap["id"] and raised["body"] == "target_weight_pct 5.0"
    assert (raised_detail["intent_kind"], raised_detail["intent_value"]) == ("target_weight_pct", 5)
    assert raised_detail["supersedes"] == ["position_sizing_intent:1"]
    point = rows["owner_decision_checkpoints:1"]
    assert (point["kind"], point["author"], point["ticker"]) == ("decision", "owner", "ACME")
    assert point["body"] == "Decision checkpoint: add ACME: Margin held"
    point_detail = json.loads(point["detail_json"])
    assert point_detail["journal_ids"] == {
        "decisions": [rows["decisions:2"]["id"]],
        "position_sizing_intent": [raised["id"]],
        "thesis_ledger_entries": [rows["thesis_ledger_entries:1"]["id"]],
    }
    assert point_detail["checkpoint"]["legs"][0]["why_now"] == "Margin held"
    assert "user_id" not in point_detail and "payload_json" not in point_detail
    assert journal.import_legacy(store, legacy) == dict.fromkeys(copied, 0)


def test_a_new_sizing_intent_supersedes_the_copied_one_and_feeds_vs_intent(
    store: KernelStore, tmp_path: Path
) -> None:
    """Legacy POST /api/sizing-intents: target weight % and conviction, each its own row in
    the copied rows' shape; risk.targets reads both."""
    from kernel import risk

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.executescript(LEGACY)
    conn.close()
    journal.import_legacy(store, legacy)
    assert risk.targets(store) == {"ACME": 5.0}  # the copied open target, in percent
    made = journal.intent(
        store, ticker="acme", values={"target_weight_pct": 0.5, "conviction": 4}, body="Trim"
    )
    rows = {r["id"]: r for r in store.journal()}
    weight, conviction = (json.loads(rows[i]["detail_json"]) for i in made)
    copied = store.journal_by_legacy_ref("position_sizing_intent:3")
    assert copied is not None and rows[int(copied["id"])]["status"] == "superseded"
    assert weight == {"intent_kind": "target_weight_pct", "intent_value": 0.5,
                      "supersedes": [copied["id"]]}  # fmt: skip
    assert rows[made[0]]["ref_id"] == copied["id"] and rows[made[0]]["body"] == "Trim"
    assert conviction["supersedes"] == [] and rows[made[1]]["ticker"] == "ACME"
    assert risk.targets(store) == {"ACME": 0.5}  # 0.5% stays 0.5%, never rescaled
    covered = store.journal_by_legacy_ref("position_sizing_intent:4")
    assert covered is not None and covered["status"] == "open"  # another kind: untouched
    for values, match in (({}, "target weight"), ({"conviction": 6.0}, "between 1 and 5"),
                          ({"add_rung": 3.0}, "unknown intent field")):  # fmt: skip
        with pytest.raises(ValueError, match=match):
            journal.intent(store, ticker="ACME", values=values)


def test_journal_add_intent_from_the_cli(tmp_path: Path) -> None:
    from kernel import __main__ as cli
    from kernel import risk

    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    argv = ["journal", "--db", str(db), "add", "--kind", "intent", "--ticker", "ACME"]
    assert cli.main([*argv, "--target-weight-pct", "3.5"]) == 0
    store = KernelStore.open(db)
    assert risk.targets(store) == {"ACME": 3.5}
    store.close()
