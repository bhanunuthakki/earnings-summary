"""The journal: owner actions, supersede, grading and sizing intents."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel import journal
from kernel.store import KernelStore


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


def _carried_intent(
    issuer_id: int, ref: int, kind: str, value: float, body: str
) -> dict[str, object]:
    """A sizing intent in the shape the K8 carry copied from legacy."""
    day = f"2026-05-0{ref}"
    detail: dict[str, object] = {
        "created_at": day, "id": ref, "intent_kind": kind, "intent_value": value,
        "superseded_by": [], "supersedes": [], "ticker": "ACME", "updated_at": day,
        "withdrawal": None,
    }  # fmt: skip
    return {
        "issuer_id": issuer_id,
        "kind": "intent",
        "body": body,
        "created_at": day,
        "updated_at": day,
        "status": "open",
        "author": "owner",
        "detail_json": json.dumps(detail, sort_keys=True),
        "legacy_ref": f"position_sizing_intent:{ref}",
    }


def test_a_new_sizing_intent_supersedes_the_copied_one_and_feeds_vs_intent(
    store: KernelStore,
) -> None:
    """Legacy POST /api/sizing-intents: target weight % and conviction, each its own row in
    the copied rows' shape; risk.targets reads both."""
    from kernel import risk

    store.begin()
    acme = store.ensure_issuer("ACME")
    store.insert_one("journal", _carried_intent(acme, 3, "target_weight_pct", 5.0, "target 5"))
    store.insert_one(
        "journal", _carried_intent(acme, 4, "covered_call_written", 80.0, "Call at 80")
    )
    store.commit()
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
