"""Governance journal: limits, red-team questions, and supersede transitions."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import __main__ as cli
from kernel import journal
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def test_add_and_actions(store: KernelStore) -> None:
    note = journal.add(store, body=" Max 20% single name ", kind="constraint")
    journal.act(store, note, "resolve", "Reviewed Q4")
    row = store.journal(ids=[note])[0]
    assert (row["status"], row["body"]) == ("resolved", "Max 20% single name")
    assert json.loads(row["detail_json"]) == {"resolution_note": "Reviewed Q4"}
    journal.act(store, note, "archive")
    assert [r["id"] for r in store.journal(status="archived")] == [note]
    journal.act(store, note, "unarchive")
    assert store.journal(ids=[note])[0]["status"] == "open"
    with pytest.raises(ValueError, match="kind"):
        journal.add(store, body="x", kind="musing")
    with pytest.raises(ValueError, match="action"):
        journal.act(store, note, "delete")


def test_supersede_keeps_the_old_row(store: KernelStore) -> None:
    old = journal.add(store, body="Max 20% single name", kind="constraint")
    new = journal.act(store, old, "supersede", "Max 15% single name")
    rows = {r["id"]: r for r in store.journal()}
    assert rows[old]["status"] == "superseded" and rows[old]["body"] == "Max 20% single name"
    assert rows[new]["ref_id"] == old and rows[new]["kind"] == "constraint"


def test_journal_constraint_cli(tmp_path: Path) -> None:
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    assert cli.main(["journal", "--db", str(db), "add", "--kind", "constraint", "Cash >= 5%"]) == 0
    store = KernelStore.open(db)
    assert [(r["kind"], r["body"]) for r in store.journal()] == [("constraint", "Cash >= 5%")]
    store.close()
