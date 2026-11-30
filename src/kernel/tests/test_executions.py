"""Owner decisions linked to the tracker trades that followed them (legacy stage 0c2)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from kernel import executions, journal
from kernel.store import KernelStore


def _decision(store: KernelStore, ticker: str, kind: str, made: str, **extra: Any) -> int:
    detail = {"recommendation_kind": kind, "made_at": made, **extra}
    return journal.add(store, body=f"{kind} {ticker}", kind="decision", ticker=ticker,
                       author="owner", detail=detail)  # fmt: skip


def _fill(ticker: str, day: str, kind: str, tid: str) -> dict[str, Any]:
    return {"ticker": ticker, "date": day, "type": kind, "transaction_id": tid, "amount": 1000.0}


def _detail(store: KernelStore, ident: int) -> dict[str, Any]:
    row = next(r for r in store.journal() if int(r["id"]) == ident)
    return json.loads(row["detail_json"])


def test_each_call_gets_the_action_its_fills_show_once(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    for t in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF"):
        store.ensure_issuer(t, list_type="portfolio")
    store.commit()
    today = dt.date(2026, 11, 30)
    followed = _decision(store, "AAA", "add", "2026-11-01")
    reversed_ = _decision(store, "BBB", "trim", "2026-11-01")
    partial = _decision(store, "CCC", "hold", "2026-11-01")
    ignored = _decision(store, "DDD", "buy", "2026-09-01")
    open_ = _decision(store, "EEE", "sell", "2026-11-20")  # window still open, no fill yet
    reported = _decision(
        store, "FFF", "sell", "2026-11-01", execution_verification="broker_reconciled"
    )
    fills = [
        _fill("AAA", "2026-10-31", "buy", "t0"),  # before the call: not its fill
        _fill("AAA", "2026-11-03", "buy", "t1"),
        _fill("AAA", "2026-11-04", "buy", "t2"),
        _fill("BBB", "2026-11-05", "buy", "t3"),
        _fill("CCC", "2026-11-10", "sell", "t4"),
        _fill("FFF", "2026-11-02", "sell", "t5"),
    ]
    tally = executions.reconcile(store, fills, today)
    assert tally == {"scanned": 5, "followed": 1, "reversed": 1, "partial": 1, "ignored": 1,
                     "undetermined": 1}  # fmt: skip
    got = _detail(store, followed)
    assert (got["user_action_kind"], got["user_acted_at"]) == ("followed", "2026-11-03")
    assert len(got["user_action_fills"]) == 2 and got["recommendation_kind"] == "add"
    assert _detail(store, reversed_)["user_action_kind"] == "reversed"
    assert _detail(store, partial)["user_action_kind"] == "partial"
    assert (
        _detail(store, ignored)["user_action_kind"],
        _detail(store, ignored)["user_acted_at"],
    ) == (
        "ignored",
        "2026-10-01",
    )
    assert "user_action_kind" not in _detail(store, open_)
    assert "user_action_kind" not in _detail(store, reported)  # the owner's record stands
    again = executions.reconcile(store, fills, today)
    assert again["scanned"] == 1 and again["undetermined"] == 1  # idempotent
    later = executions.reconcile(store, [*fills, _fill("EEE", "2026-11-25", "sell", "t6")], today)
    assert later["followed"] == 1 and _detail(store, open_)["user_action_kind"] == "followed"
    noted = journal.add(store, body=json.dumps({"execution_verification": "broker_reconciled"}),
                        kind="decision", ticker="AAA", author="owner",
                        detail={"recommendation_kind": "add", "made_at": "2026-11-01"})  # fmt: skip
    executions.reconcile(store, fills, today)
    assert "user_action_kind" not in _detail(store, noted)  # legacy user_notes record stands
    store.close()


def test_sync_reports_an_unreachable_tracker(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    got = executions.sync(store, "http://example.invalid", dt.date(2026, 11, 30))
    assert got["status"] == "tracker_unavailable"
    store.close()
