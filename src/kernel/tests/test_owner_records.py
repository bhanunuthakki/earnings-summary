"""Tenets, predictions and decision drafts: owner actions, fake LLM writers and the one-time
legacy copies (synthetic legacy database)."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import acquire, drafts, extract, journal, predictions, tenets
from kernel.store import KernelStore

TODAY = dt.date(2026, 11, 29)
LEGACY = """
CREATE TABLE insight_notes (id INTEGER PRIMARY KEY, scope_key TEXT, kind TEXT, body_md TEXT,
    source_note_ids TEXT, meta_json TEXT, as_of TEXT, supersedes_id INTEGER, status TEXT,
    provenance TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE predictions (id INTEGER PRIMARY KEY, ticker TEXT, source_kind TEXT,
    source_artifact_id INTEGER, source_excerpt TEXT, made_at TEXT, target_period TEXT,
    prediction_md TEXT, kpi_name TEXT, comparator TEXT, target_value REAL, outcome TEXT,
    evaluated_at TEXT, notes TEXT, created_at TEXT);
CREATE TABLE decision_drafts (id INTEGER PRIMARY KEY, source_channel TEXT,
    source_external_id TEXT, idempotency_key TEXT, original_text TEXT, draft_json TEXT,
    status TEXT, decision_id INTEGER, created_at TEXT, updated_at TEXT);
INSERT INTO insight_notes VALUES
    (1, 'tenet:size-slowly', 'tenet', 'Size up slowly', '[1, 99]', NULL, '2026-01-01', NULL,
     'superseded', 'owner', '2026-01-01', NULL),
    (2, 'tenet:size-slowly', 'tenet', 'Size up after two prints', '[1]', NULL, '2026-02-01', 1,
     'current', 'owner', '2026-02-01', NULL),
    (3, 'tenet:fx', 'tenet', 'Ignore FX noise', '[]', NULL, '2026-03-01', NULL, 'rejected',
     'derived', '2026-03-01', NULL),
    (4, NULL, 'summary', 'Not a tenet', '[]', NULL, '2026-03-01', NULL, 'current', 'derived',
     '2026-03-01', NULL);
INSERT INTO predictions VALUES
    (1, 'ACME', 'llm_bear_case', 44, 'seat cuts', '2026-08-01', '2026-11-05', 'Seats shrink',
     NULL, NULL, NULL, 'pending', NULL, NULL, '2026-08-01'),
    (2, 'ACME', 'llm_bear_case', 44, 'pricing', '2026-08-01', '2026-11-05', 'Pricing holds',
     NULL, NULL, NULL, 'hit', '2026-11-06', 'confirmed', '2026-08-01'),
    (3, 'ACME', 'mgmt_commitment', NULL, NULL, '2026-08-01', '2026-09-30', 'Guide 120',
     'revenue', 'ge', 120, 'pending', NULL, NULL, '2026-08-01');
INSERT INTO decision_drafts VALUES
    (1, 'tracker', 'ACME:2026-10-01:buy', 'tracker-id:abc', 'Tracker-detected buy fill',
     '{"proposed_ticker": "ACME", "proposed_action": "buy", "proposed_amount_usd": 500,
       "intent": "executed_change"}', 'awaiting_confirmation', NULL, '2026-10-01', NULL),
    (2, 'tracker', 'ACME:2026-09-01:sell', NULL, 'Tracker-detected sell fill',
     '{"proposed_ticker": "ACME", "proposed_action": "sell"}', 'confirmed', 7, '2026-09-01',
     NULL),
    (3, 'tracker', 'ACME:2026-08-01:buy', NULL, '', '{}', 'expired', NULL, '2026-08-01', NULL);
"""


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


@pytest.fixture
def legacy(tmp_path: Path) -> Path:
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY)
    conn.commit()
    conn.close()
    return path


def _detail(store: KernelStore, row_id: int) -> dict[str, Any]:
    return json.loads(store.journal(ids=[row_id])[0]["detail_json"] or "{}")


def _status(store: KernelStore, row_id: int) -> str:
    return str(store.journal(ids=[row_id])[0]["status"])


# --------------------------------------------------------------------------- tenets


def test_tenets_supersede_distill_approve_revert(store: KernelStore) -> None:
    first = tenets.add(store, "Size up only after two prints confirm the turn")
    scope = _detail(store, first)["scope"]
    assert scope == "tenet:size-up-only-after-two-prints"
    second = tenets.add(store, "Size up after one confirming print", scope)
    assert (_status(store, first), store.journal(ids=[second])[0]["ref_id"]) == (
        "superseded",
        first,
    )
    notes = [
        journal.add(store, body=text, kind="musing")
        for text in ("I sold too early again", "Selling winners early cost me", "Rates")
    ]

    def writer(prompt: str) -> str:
        assert "Kernel tenet distillation" in prompt and "Selling winners" in prompt
        return json.dumps(
            [
                {"tenet": "Let winners run", "scope": "tenet:winners", "sources": notes[:2]},
                {"tenet": "Made up", "sources": [999]},  # a source not in the notes
                {"tenet": "Revise sizing", "scope": scope, "sources": [notes[2]]},
            ]
        )

    got = tenets.distill(store, writer)
    assert got["status"] == "ok" and len(got["proposed"]) == 2
    assert [r["id"] for r in tenets.rows(store)] == [second]  # proposals are not current
    assert tenets.distill(store, writer)["status"] == "no_new_notes"
    winners, sizing = got["proposed"]
    tenets.reject(store, winners)
    assert _status(store, winners) == "archived"
    tenets.approve(store, sizing)
    assert [r["id"] for r in tenets.rows(store)] == [sizing] and _status(
        store, second
    ) == "superseded"
    assert tenets.revert(store, sizing) == second
    assert [r["id"] for r in tenets.rows(store)] == [second]
    with pytest.raises(ValueError, match="not proposed"):
        tenets.approve(store, second)
    assert [t["tenet"] for t in tenets.anchor(store)] == ["Size up after one confirming print"]


def test_tenets_import_legacy_copies_only_current(store: KernelStore, tmp_path: Path) -> None:
    """Owner decision 2026-11-29: the 6 current legacy tenets arrive current; the 5
    superseded ones (and any rejected one) are not copied."""
    legacy = tmp_path / "tenets_legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute(LEGACY.split(";")[0])

    def note(n: int, kind: str, body: str, status: str, by: str, day: str) -> tuple[Any, ...]:
        scope = f"tenet:t{n}" if kind == "tenet" else None
        return (n, scope, kind, body, "[1, 99]", None, day, None, status, by, day, None)

    rows = [
        note(n, "tenet", f"old belief {n}", "superseded", "derived", "2026-05-01")
        for n in range(1, 6)
    ]
    rows += [
        note(n, "tenet", f"belief {n}", "current", "owner", "2026-07-01") for n in range(6, 12)
    ]
    rows += [
        note(12, "tenet", "Ignore FX", "rejected", "derived", "2026-03-01"),
        note(13, "summary", "Not a tenet", "current", "derived", "2026-03-01"),
    ]
    conn.executemany("INSERT INTO insight_notes VALUES (" + ",".join("?" * 12) + ")", rows)
    conn.commit()
    conn.close()
    store.insert_one(
        "journal",
        {"kind": "musing", "body": "old note", "created_at": "2025-12-01", "status": "open"}
        | {"author": "owner", "legacy_ref": "analyst_notes:1"},
    )
    store.commit()
    assert tenets.import_legacy(store, legacy) == {"tenets": 6}
    assert tenets.import_legacy(store, legacy) == {"tenets": 0}
    copied = [r for r in store.journal() if r["kind"] == "tenet"]
    assert sorted(r["legacy_ref"] for r in copied) == sorted(
        f"insight_notes:{n}" for n in range(6, 12)
    )
    assert {(r["status"], r["author"], r["ref_id"]) for r in copied} == {("open", "owner", None)}
    assert len(tenets.rows(store)) == 6 and not tenets.rows(store, "proposed")
    assert json.loads(copied[0]["detail_json"])["sources"] == [1]  # 99 is unknown
    assert [t["tenet"] for t in tenets.anchor(store)] == [f"belief {n}" for n in range(6, 12)]


# --------------------------------------------------------------------------- predictions


def _revenue(store: KernelStore) -> None:
    rows = [
        {"start": "2025-01-01", "end": "2025-12-31", "val": 400, "form": "10-K", "fp": "FY"}
        | {"filed": "2026-02-01", "accn": "a0"},
        {"start": "2026-07-01", "end": "2026-09-30", "val": 120, "form": "10-Q"}
        | {"filed": "2026-10-30", "accn": "a1"},
    ]
    content = json.dumps({"facts": {"us-gaap": {"Revenues": {"units": {"USD": rows}}}}})
    store.begin()
    got = acquire.store_bytes(
        store,
        ticker="ACME",
        source="sec_xbrl",
        kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/x",
        content=content.encode(),
        period_end="2026-09-30",
    )
    assert got.document_id is not None
    extract.document(store, got.document_id)
    store.commit()


def test_predictions_code_judge_and_llm_grade(store: KernelStore) -> None:
    _revenue(store)
    figure = {"metric": "fin:revenue", "comparator": "ge", "low": 110, "target": "2026-09-30"}
    coded = predictions.add(store, "ACME", "Revenue at least 110", due="2026-11-01", figure=figure)
    early = predictions.add(store, "ACME", "Margins expand", due="2027-06-01")
    told = predictions.add(store, "ACME", "Churn rises", due="2026-11-01")
    bad = predictions.add(store, "ACME", "Seats shrink", due="2026-11-01")
    with pytest.raises(ValueError, match="comparator"):
        predictions.add(store, "ACME", "x", due="2026-11-01", figure={"comparator": "about"})
    replies = {"Churn rises": "Outcome: mixed\nChurn rose in one segment only.", "Seats": "maybe"}

    def writer(prompt: str) -> str:
        assert "Kernel prediction grade" in prompt
        return next(v for k, v in replies.items() if k in prompt)

    assert {r["id"] for r in predictions.judge(store, TODAY, None)} == {coded, told, bad}
    got = {r["id"]: r for r in predictions.judge(store, TODAY, writer)}
    assert early not in got
    assert got[told]["outcome"] == "mixed" and got[bad]["status"] == "open"
    coded_detail = _detail(store, coded)
    assert (coded_detail["outcome"], _status(store, coded)) == ("met", "resolved")
    assert coded_detail["note"].startswith("Judged in code against [f:")
    assert _status(store, bad) == "open"


def test_predictions_import_skips_management_claims(store: KernelStore, legacy: Path) -> None:
    assert predictions.import_legacy(store, legacy) == {"predictions": 2}
    assert predictions.import_legacy(store, legacy) == {"predictions": 0}
    rows = {r["legacy_ref"]: r for r in store.journal() if r["kind"] == predictions.KIND}
    assert rows["predictions:1"]["status"] == "open"
    resolved = json.loads(rows["predictions:2"]["detail_json"])
    assert (rows["predictions:2"]["status"], resolved["outcome"]) == ("resolved", "met")
    assert resolved["due"] == "2026-11-05"


# --------------------------------------------------------------------------- drafts


def test_detected_fills_are_kept_at_once_by_the_tracker(store: KernelStore) -> None:
    journal.add(
        store,
        body="Bought BETA",
        kind="decision",
        ticker="BETA",
        detail={"made_at": "2026-10-20"},
    )
    fills = [
        {
            "ticker": "acme",
            "date": "2026-11-02",
            "type": "buy",
            "amount": -300,
            "transaction_id": 1,
        },
        {"ticker": "ACME", "date": "2026-11-02", "type": "BUY", "amount": 200, "transaction_id": 2},
        {"ticker": "ACME", "date": "2026-11-03", "type": "sell", "amount": 100},
        {"ticker": "BETA", "date": "2026-11-01", "type": "buy", "amount": 50},
        {"ticker": "GAMMA", "date": "2026-11-01", "type": "dividend", "amount": 5},
    ]
    assert drafts.from_fills(store, fills) == {"matched": 1, "drafted": 2, "known": 0}
    assert drafts.from_fills(store, fills) == {"matched": 1, "drafted": 0, "known": 2}
    assert drafts.pending(store) == []  # nothing waits for the owner
    made = {
        r["body"]: r
        for r in store.journal()
        if r["kind"] == "decision" and r["author"] == "machine"
    }
    assert sorted(made) == ["buy ACME ($500)", "sell ACME ($100)"]  # one decision per group
    buy = made["buy ACME ($500)"]
    detail = json.loads(buy["detail_json"])
    assert (detail["decided_by"], detail["size_usd"], detail["made_at"]) == (
        "tracker",
        500.0,
        "2026-11-02",
    )
    draft = store.journal(ids=[buy["ref_id"]])[0]
    assert (draft["status"], json.loads(draft["detail_json"])["fills"][0][:11]) == (
        "superseded",
        "tracker-id:",
    )


def _waiting(store: KernelStore, body: str, **fields: object) -> int:
    return journal.add(
        store,
        body=body,
        kind="decision",
        ticker=str(fields["ticker"]),
        author="agent",
        detail={"draft": drafts.WAITING, **fields},
    )


def test_a_waiting_tracker_draft_is_kept_by_the_next_sync(store: KernelStore) -> None:
    waiting = _waiting(  # a draft written before this rule, or by a failed run
        store,
        "Tracker-detected buy fill: ACME",
        ticker="ACME",
        action="buy",
        amount_usd=40.0,
        source="tracker",
        group="g",
    )
    assert drafts.keep_detected(store) == 1 and drafts.pending(store) == []
    assert _detail(store, waiting)["draft"] == "confirmed"
    assert drafts.keep_detected(store) == 0


def test_note_drafts_still_wait_confirm_correct_dismiss_expire(store: KernelStore) -> None:
    ids = [
        _waiting(store, f"Note {name}", ticker=name, action="buy", source="note")
        for name in ("ACME", "BETA", "GAMMA", "DELTA")
    ]
    assert drafts.keep_detected(store) == 0 and len(drafts.pending(store)) == 4
    decision = drafts.confirm(store, ids[0])
    made = store.journal(ids=[decision])[0]
    assert (made["author"], made["ref_id"], made["body"]) == ("owner", ids[0], "buy ACME")
    assert json.loads(made["detail_json"])["decided_by"] == "owner"
    assert _detail(store, ids[0])["draft"] == "confirmed"
    with pytest.raises(ValueError, match="cannot correct"):
        drafts.confirm(store, ids[1], {"price": "1"})
    corrected = drafts.confirm(store, ids[1], {"action": "trim", "rationale": "Sized down"})
    assert _detail(store, corrected)["recommendation_kind"] == "trim"
    assert _detail(store, ids[1])["draft"] == "corrected"
    drafts.dismiss(store, ids[2])
    assert _status(store, ids[2]) == "archived"
    assert drafts.expire(store, hours=0) == 1 and _detail(store, ids[3])["draft"] == "expired"
    assert drafts.pending(store) == []


def test_drafts_from_note(store: KernelStore) -> None:
    store.add_to_list("evaluation", "ACME", added_at="2026-01-01")
    store.commit()
    musing = journal.add(store, body="Rates feel high", kind="musing")
    trade = journal.add(store, body="Bought ACME and some ZETA", kind="observation")
    replies = {
        "Rates": '{"intent": "musing"}',
        "Bought": '```json\n{"intent": "executed_change", "ticker": "ZETA", "action": "BUY",'
        ' "amount_usd": 1000, "ambiguity": []}\n```',
    }

    def writer(prompt: str) -> str:
        assert "ACME" in prompt.rsplit("<tickers>", 1)[1]
        return next(v for k, v in replies.items() if k in prompt.rsplit("<note>", 1)[1])

    assert drafts.from_note(store, musing, writer) == {"status": "musing"}
    got = drafts.from_note(store, trade, writer)
    detail = _detail(store, got["id"])
    assert (detail["action"], detail.get("ticker"), detail["ambiguity"]) == (
        "buy",
        None,
        ["which ticker?"],
    )
    assert drafts.from_note(store, trade, writer) == {"status": "known"}


def test_drafts_import_legacy(store: KernelStore, legacy: Path) -> None:
    store.insert_one(
        "journal",
        {"kind": "decision", "body": "Sold ACME", "created_at": "2026-09-01", "status": "open"}
        | {"author": "owner", "legacy_ref": "decisions:7"},
    )
    store.commit()
    assert drafts.import_legacy(store, legacy) == {"decision_drafts": 3}
    assert drafts.import_legacy(store, legacy) == {"decision_drafts": 0}
    rows = {r["legacy_ref"]: r for r in store.journal() if r["legacy_ref"]}
    assert [int(r["id"]) for r in drafts.pending(store)] == [rows["decision_drafts:1"]["id"]]
    confirmed = rows["decision_drafts:2"]
    assert (confirmed["status"], confirmed["ref_id"]) == ("superseded", rows["decisions:7"]["id"])
    assert rows["decision_drafts:3"]["status"] == "archived"
    assert json.loads(rows["decision_drafts:1"]["detail_json"])["amount_usd"] == 500


# --------------------------------------------------------------------------- CLI


def test_cli_tenets_and_drafts_without_llm(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "cli.db")
    KernelStore.create(Path(db)).close()
    assert cli.main(["tenets", "add", "--db", db, "--body", "Own few names"]) == 0
    assert cli.main(["tenets", "list", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "Own few names" in out
    assert cli.main(["drafts", "list", "--db", db]) == 0
    assert cli.main(["drafts", "confirm", "--db", db, "--id", "999"]) == 2
    assert cli.main(["predictions", "judge", "--db", db, "--no-llm"]) == 0


def test_a_decision_falsifier_is_set_replaced_and_dropped_with_history(
    store: KernelStore, capsys: pytest.CaptureFixture[str]
) -> None:
    decision = journal.add(store, body="buy ACME", kind="decision", ticker="ACME")
    note = journal.add(store, body="a thought", ticker="ACME")
    store.commit()
    with pytest.raises(ValueError, match="no decision"):
        drafts.set_falsifier(store, note, "x")
    drafts.set_falsifier(store, decision, "Net adds turn negative")
    drafts.set_falsifier(store, decision, "Net adds turn negative")  # same text: no history
    drafts.set_falsifier(store, decision, "Churn above 3%")
    detail = _detail(store, decision)
    assert detail["falsifier"] == "Churn above 3%"
    assert [h["falsifier"] for h in detail["falsifier_history"]] == ["Net adds turn negative"]
    db = str(store.path)
    assert cli.main(["drafts", "falsifier", "--db", db, "--id", str(decision)]) == 2
    assert cli.main(["drafts", "falsifier", "--db", db, "--id", str(decision), "--drop"]) == 0
    assert json.loads(capsys.readouterr().out) == {"id": decision}
    detail = _detail(store, decision)
    assert "falsifier" not in detail and len(detail["falsifier_history"]) == 2
