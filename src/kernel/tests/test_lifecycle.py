"""``lifecycle.sync``: position entries opened and closed from the tracker (synthetic data)."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from kernel import journal, lifecycle, roster, thesis
from kernel.store import KernelStore

DAY = dt.date(2026, 11, 30)


class Tracker:
    """A read-only tracker stand-in: positions and recent fills, or unreachable."""

    def __init__(self, held: Mapping[str, tuple[float, float]], fills: list[dict[str, Any]]):
        self.held, self.fills, self.up = held, fills, True
        self.paths: list[str] = []

    def __call__(self, path: str) -> dict[str, Any]:
        self.paths.append(path)
        if not self.up:
            raise roster.TrackerError(f"{path}: URLError")
        if path.startswith("/api/v1/portfolio/positions"):
            return {
                "positions": [
                    {"ticker": t, "quantity": q, "cost_basis": c} for t, (q, c) in self.held.items()
                ]
                + [{"ticker": "ACME", "quantity": 1, "option_contract": {"strike": 1}}]
            }
        return {"transactions": self.fills}


def _store(tmp_path: Path, portfolio: list[str]) -> KernelStore:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.set_portfolio(portfolio)
    store.commit()
    return store


def _positions(store: KernelStore) -> list[dict[str, Any]]:
    return [
        {
            "ticker": r["ticker"],
            "status": r["status"],
            "author": r["author"],
            "ref_id": r["ref_id"],
            "body": r["body"],
            **json.loads(r["detail_json"]),
        }
        for r in reversed(store.journal())
        if r["kind"] == "position"
    ]


def _case(store: KernelStore, ticker: str, period_end: str, status: str) -> None:
    issuer_id = store.ensure_issuer(ticker)
    store.commit()
    verdict = thesis.Verdict(thesis.CASE, status, status, period_end, None, None, None, "rollup")
    thesis.record(store, issuer_id, [verdict], "sha")


def test_a_new_portfolio_name_opens_an_entry_with_its_buy_and_context(tmp_path: Path) -> None:
    root = tmp_path / "holdings"
    root.mkdir()
    (root / "ACME.json").write_text(json.dumps({"thesis": "  " + "x" * 700}))
    store = _store(tmp_path, ["ACME", "BETA"])
    journal.intent(store, ticker="ACME", values={"conviction": 4})
    journal.add(
        store,
        body="Bought on the margin case.",
        kind="decision",
        ticker="ACME",
        detail={"falsifier": "Gross margin below 40% for two quarters", "conviction": "high"},
    )
    tracker = Tracker(
        {"ACME": (10, 1000.0), "BETA": (4, 200.0)},
        [
            {
                "ticker": "ACME",
                "date": "2026-11-20",
                "type": "buy",
                "quantity": 4,
                "amount": -480.0,
            },
            {
                "ticker": "ACME",
                "date": "2026-11-25",
                "type": "buy",
                "quantity": 6,
                "amount": -660.0,
            },
            {"ticker": "ACME", "date": "2026-11-26", "type": "dividend", "amount": 3.0},
        ],
    )
    got = lifecycle.sync(store, None, DAY, root=root, get=tracker)
    assert got["opened"] == ["ACME", "BETA"] and got["closed"] == []
    assert tracker.paths[1] == "/api/v1/transactions?start_date=2026-10-31&limit=500"
    acme, beta = _positions(store)
    assert acme["body"] == "x" * 600 and acme["author"] == "machine" and acme["status"] == "open"
    assert (acme["key"], acme["entry_date"], acme["entry_price"]) == (
        "ACME:2026-11-20",
        "2026-11-20",
        120.0,
    )
    assert acme["entry_conviction"] == "4"  # the open intent wins over the decision
    assert json.loads(acme["entry_conditions"])[0]["falsifier"].startswith("Gross margin")
    assert (acme["exit_date"], acme["outcome_vs_thesis"], acme["source"]) == (
        None,
        None,
        "reconciler",
    )
    # no buy in the window: today's date and the tracker's average cost, as legacy did
    assert (beta["entry_date"], beta["entry_price"], beta["entry_conviction"]) == (
        "2026-11-30",
        50.0,
        None,
    )
    assert beta["body"] == "Position in BETA opened 2026-11-30."
    again = lifecycle.sync(store, None, DAY, root=root, get=tracker)
    assert again == {
        "status": "ok",
        "opened": [],
        "closed": [],
        "unchanged": 2,
        "coverage_gap": [],
    }
    assert len(_positions(store)) == 2
    store.close()


def test_a_sold_name_closes_by_superseding_with_its_sell_and_outcome(tmp_path: Path) -> None:
    store = _store(tmp_path, ["ACME", "FUND"])
    tracker = Tracker({"ACME": (10, 1000.0), "FUND": (5, 500.0)}, [])
    lifecycle.sync(store, None, dt.date(2026, 6, 1), root=tmp_path, get=tracker)
    _case(store, "ACME", "2026-03-31", "intact")
    _case(store, "ACME", "2026-06-30", "pressured")
    _case(store, "ACME", "2026-12-31", "broken")  # a quarter after the exit does not count
    store.begin()
    store.set_portfolio([])  # ACME sold; FUND is no portfolio name but is still held
    store.commit()
    tracker.held = {"FUND": (5, 500.0)}
    tracker.fills = [
        {"ticker": "ACME", "date": "2026-11-02", "type": "sell", "quantity": -4, "amount": 600.0},
        {"ticker": "ACME", "date": "2026-11-09", "type": "sell", "quantity": -6, "amount": 840.0},
    ]
    got = lifecycle.sync(store, None, DAY, root=tmp_path, get=tracker)
    assert (got["closed"], got["unchanged"], got["coverage_gap"]) == (["ACME"], 1, [])
    opened, fund, closed = _positions(store)
    assert opened["status"] == "superseded" and fund["status"] == "open"
    assert closed["status"] == "resolved" and closed["ref_id"] is not None
    assert (closed["key"], closed["entry_date"]) == ("ACME:2026-06-01", "2026-06-01")
    assert (closed["exit_date"], closed["exit_price"]) == ("2026-11-09", 140.0)
    assert closed["outcome_vs_thesis"] == "mixed"
    assert lifecycle.sync(store, None, DAY, root=tmp_path, get=tracker)["closed"] == []
    # re-bought: a new entry after the exit; FUND sold out in the window closes on its sale
    tracker.held = {"ACME": (2, 300.0)}
    tracker.fills = [
        {"ticker": "ACME", "date": "2026-11-05", "type": "buy", "quantity": 1, "amount": -90.0},
        {"ticker": "ACME", "date": "2026-11-28", "type": "buy", "quantity": 2, "amount": -300.0},
        {"ticker": "FUND", "date": "2026-11-30", "type": "sell", "quantity": -5, "amount": 550.0},
    ]
    store.begin()
    store.set_portfolio(["ACME"])
    store.commit()
    got = lifecycle.sync(store, None, DAY, root=tmp_path, get=tracker)
    assert got["opened"] == ["ACME"] and got["closed"] == ["FUND"]
    rows = _positions(store)
    assert [(r["ticker"], r["status"]) for r in rows] == [
        ("ACME", "superseded"),
        ("FUND", "superseded"),
        ("ACME", "resolved"),
        ("ACME", "open"),
        ("FUND", "resolved"),
    ]
    assert rows[3]["entry_date"] == "2026-11-28"  # the buy before the last exit is not it
    assert (rows[4]["exit_date"], rows[4]["outcome_vs_thesis"]) == ("2026-11-30", None)
    store.close()


def test_an_imported_legacy_entry_closes_in_its_own_shape(tmp_path: Path) -> None:
    store = _store(tmp_path, ["ACME"])
    for ref, ticker in (("position_entries:1", "ACME"), ("position_entries:2", "GONE")):
        store.begin()
        store.insert_one(
            "journal",
            {
                "issuer_id": store.ensure_issuer(ticker),
                "kind": "position",
                "body": "Legacy excerpt.",
                "created_at": "2026-06-12T02:49:51",
                "status": "open",
                "author": "machine",
                "detail_json": json.dumps(
                    {"id": 1, "ticker": ticker, "entry_date": None, "source": "backfill"}
                ),
                "legacy_ref": ref,
            },
        )
        store.commit()
    sold = {"ticker": "GONE", "date": "2026-11-20", "type": "sell", "quantity": -1, "amount": 9}
    tracker = Tracker({"ACME": (1, 1.0)}, [sold])
    got = lifecycle.sync(store, None, DAY, root=tmp_path, get=tracker)
    assert (got["opened"], got["closed"], got["unchanged"]) == ([], ["GONE"], 1)
    closed = _positions(store)[-1]
    assert closed["source"] == "backfill" and closed["key"] == "GONE:unknown"
    assert closed["entry_date"] is None and closed["exit_date"] == "2026-11-20"
    assert "id" not in closed and closed["closed_by"] == "reconciler"
    store.close()


@pytest.mark.parametrize("fault", ["unreachable", "empty"])
def test_a_tracker_fault_changes_nothing(tmp_path: Path, fault: str) -> None:
    store = _store(tmp_path, ["ACME"])
    tracker = Tracker({"ACME": (1, 1.0)}, [])
    lifecycle.sync(store, None, DAY, root=tmp_path, get=tracker)
    store.begin()
    store.set_portfolio([])
    store.commit()
    tracker.up, tracker.held = fault == "empty", {}
    got = lifecycle.sync(store, None, DAY, root=tmp_path, get=tracker)
    assert got["status"] == ("tracker_empty" if fault == "empty" else "tracker_unavailable")
    assert [r["status"] for r in _positions(store)] == ["open"]
    store.close()


def test_a_name_missing_from_the_tracker_without_a_sale_stays_open_as_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner rule (2026-11-30): a position closes only on a recorded sale. A name the tracker
    stops showing with no sale stays open and is reported, on the duty result and the page."""
    from kernel import loop, reader

    store = _store(tmp_path, ["ACME", "MISS"])
    tracker = Tracker({"ACME": (1, 1.0), "MISS": (1, 1.0)}, [])

    def fetch(base: str, path: str) -> dict[str, Any]:
        return tracker(path)

    monkeypatch.setattr(roster, "fetch", fetch)
    for day, held in ((dt.date(2026, 11, 28), ["ACME", "MISS"]), (dt.date(2026, 11, 29), ["ACME"])):
        tracker.held = {t: (1, 1.0) for t in held}
        store.begin()
        store.set_portfolio(held)  # the roster follows the tracker
        store.commit()
        got = loop.daily(
            store,
            now=lambda day=day: dt.datetime.combine(day, dt.time(9)),
            tracker="http://127.0.0.1:8000",
            risk_source=None,
            grade_writer=None,
            root=tmp_path,
        )
    assert got["positions"]["coverage_gap"] == ["MISS"]
    assert got["positions"]["closed"] == []
    assert [r["status"] for r in _positions(store)] == ["open", "open"]
    assert lifecycle.gaps(store) == {"MISS": "2026-11-29"}
    page = reader.company(store, "MISS", tmp_path)
    assert "Tracker coverage gap: the open MISS position is not in the Portfolio Tracker" in page
    assert "Tracker coverage gap" not in reader.company(store, "ACME", tmp_path)
    assert "MISS position" in reader.journal_page(store)
    store.close()
