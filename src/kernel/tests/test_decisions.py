"""Tests for free-form decision notes, prefix-append-only triggers, monthly fill collation,
LLM clarity capture gate + batch grading, golden eval, 2x2 scorecard, and Schema v7 migration."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import decisions, llm, loop, risk, thesis
from kernel import store as kernel_store
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _px(ticker: str, day: str, price: float) -> dict[str, Any]:
    return {
        "series_key": f"price:{ticker}",
        "ticker": ticker,
        "kind": "price",
        "observed_on": day,
        "period_end": None,
        "value": price,
        "unit": "USD",
        "currency": "USD",
        "publisher": "yahoo_finance",
        "detail_json": "{}",
        "captured_at": f"{day}T21:00:00+00:00",
        "supersedes_id": None,
        "dividend": 0.0,
        "adj_close": price,
    }


def _seed_prices(store: KernelStore, points: dict[str, list[tuple[str, float]]]) -> None:
    rows = [_px(ticker, day, price) for ticker, pairs in points.items() for day, price in pairs]
    store.add_series(rows)


def _mock_grader(scores: dict[str, float], critique: str = "Clear and falsifiable.") -> Any:
    def _call(prompt: str, ticker: str) -> str:
        return json.dumps({"scores": scores, "critique": critique})

    return _call


def test_prefix_append_only_trigger_revise_review_and_targets(store: KernelStore) -> None:
    with pytest.raises(ValueError, match="--note"):
        decisions.record(store, ticker="ACME", action="buy")
    with pytest.raises(ValueError, match="between 0 and 100"):
        decisions.record(
            store, ticker="ACME", action="size", target_weight_pct=120.0, note="too big"
        )

    did = decisions.record(
        store,
        ticker="acme",
        action="buy",
        decided_on="2026-06-01",
        size_usd=-15_000.0,
        target_weight_pct=8.0,
        note="Buying at 15% discount to base_dcf; wrong if NRR < 110% 2Q.",
    )
    row = store.decisions(ids=[did])[0]
    assert row["ticker"] == "ACME"
    assert row["status"] == "active"
    assert row["size_usd"] == 15_000.0
    assert (
        row["notes"] == "[2026-06-01] Buying at 15% discount to base_dcf; wrong if NRR < 110% 2Q."
    )
    assert risk.targets(store) == {"ACME": 8.0}

    # Prefix-append-only trigger permits appending a dated addendum even when OLD.notes has % and _
    decisions.explain(
        store,
        did,
        decided_on="2026-06-12",
        note="Second tranche after Q2 bookings beat.",
    )
    updated = store.decisions(ids=[did])[0]
    assert updated["notes"].startswith("[2026-06-01] Buying at 15% discount to base_dcf")
    assert "[2026-06-12] Second tranche after Q2 bookings beat." in updated["notes"]

    # Rewriting or truncating prior notes or identity columns is blocked by SQLite trigger
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.update_decision(did, {"notes": "Hindsight rewrite"})
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.update_decision(did, {"notes": "[2026-06-01] Buying at 15%"})
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.conn.execute("DELETE FROM decisions WHERE id = ?", (did,))

    # Ex-post review updates review columns without touching ex-ante notes
    decisions.review(store, did, outcome="earned_win", note="Held through Q2 noise.")
    reviewed = store.decisions(ids=[did])[0]
    assert (reviewed["review_outcome"], reviewed["review_note"]) == (
        "earned_win",
        "Held through Q2 noise.",
    )

    # Revise appends a superseding row and marks the prior row superseded
    rev = decisions.revise(store, did, note="Raised bar: wrong if NRR < 115% 2Q.")
    assert store.decisions(ids=[did])[0]["status"] == "superseded"
    rev_row = store.decisions(ids=[rev])[0]
    assert (rev_row["supersedes_id"], rev_row["status"]) == (did, "active")
    assert "NRR < 115%" in rev_row["notes"]

    # Standalone size decision supersedes earlier standalone size rows
    s1 = decisions.record(store, ticker="BETA", action="size", target_weight_pct=5.0)
    s2 = decisions.record(
        store, ticker="BETA", action="size", target_weight_pct=7.5, note="Base target 7.5%"
    )
    assert store.decisions(ids=[s1])[0]["status"] == "superseded"
    assert store.decisions(ids=[s2])[0]["status"] == "active"
    assert risk.targets(store) == {"ACME": 8.0, "BETA": 7.5}

    decisions.archive(store, rev)
    assert store.decisions(ids=[rev])[0]["status"] == "archived"


def test_capture_clarity_gate_reject_override_and_batch_grade(store: KernelStore) -> None:
    store.begin()
    issuer = store.ensure_issuer("NVO", list_type="portfolio")
    store.commit()
    thesis.record(
        store,
        issuer,
        [
            thesis.Verdict(
                rule_id=thesis.CASE,
                status="broken",
                reason="growth tripped",
                period_end="2026-03-31",
                period_type="quarter",
                value=None,
                unit=None,
                source="",
            )
        ],
        "sha",
    )

    # 1. Failing clarity note (falsifiability = 0.0) is rejected with zero DB writes
    fail_grader = _mock_grader(
        {"variant": 0.5, "falsifiability": 0.0, "coherence": 0.5},
        critique="Missing an observable operating kill condition.",
    )
    with pytest.raises(decisions.ClarityGateError, match="clarity check failed"):
        decisions.record(
            store,
            ticker="VEEV",
            action="buy",
            decided_on="2026-06-01",
            note="Great company on a pullback, buying the dip.",
            grader=fail_grader,
        )
    assert store.decisions() == []

    # 2. Buying a broken thesis with coherence = 0.0 fails even if avg >= 0.67
    broken_grader = _mock_grader(
        {"variant": 1.0, "falsifiability": 1.0, "coherence": 0.0},
        critique="Ignores broken thesis verdict.",
    )
    with pytest.raises(decisions.ClarityGateError, match="Ignores broken thesis"):
        decisions.record(
            store,
            ticker="NVO",
            action="buy",
            decided_on="2026-06-05",
            note="GLP-1 demand durable; wrong if script growth < 5%.",
            grader=broken_grader,
        )
    assert store.decisions() == []

    # 3. Explicit override (allow_thin=True) saves raw note and stores the low grade
    thin_id = decisions.record(
        store,
        ticker="VEEV",
        action="buy",
        decided_on="2026-06-01",
        note="Great company on a pullback, buying the dip.",
        allow_thin=True,
        grader=fail_grader,
    )
    thin_row = store.decisions(ids=[thin_id])[0]
    assert thin_row["clarity_score"] == pytest.approx(0.333)
    assert json.loads(thin_row["clarity_json"])["passed"] is False

    # 4. Passing note saves already graded
    pass_grader = _mock_grader({"variant": 1.0, "falsifiability": 1.0, "coherence": 1.0})
    good_id = decisions.record(
        store,
        ticker="ACME",
        action="buy",
        decided_on="2026-06-02",
        note="Market overprices churn; wrong if NRR < 110% for two quarters.",
        grader=pass_grader,
    )
    good_row = store.decisions(ids=[good_id])[0]
    assert good_row["clarity_score"] == 1.0
    assert json.loads(good_row["clarity_json"])["passed"] is True

    # 5. Batch grade skips already-graded unchanged notes and grades ungraded ones
    ungraded_id = decisions.record(
        store,
        ticker="BETA",
        action="pass",
        decided_on="2026-06-03",
        note="Valuation assumes 40% share; revisit if bookings > 30%.",
    )
    calls: list[str] = []

    def counting_grader(prompt: str, ticker: str) -> str:
        calls.append(ticker)
        return json.dumps(
            {"scores": {"variant": 1.0, "falsifiability": 1.0, "coherence": 1.0}, "critique": "Ok"}
        )

    got = decisions.grade(store, counting_grader)
    assert got["graded"] == 1 and got["skipped"] == 2 and calls == ["BETA"]
    assert store.decisions(ids=[ungraded_id])[0]["clarity_score"] == 1.0
    # Second run is a pure cache hit
    calls.clear()
    got2 = decisions.grade(store, counting_grader)
    assert got2["graded"] == 0 and got2["skipped"] == 3 and calls == []


def test_grade_bounded_limit_orders_newest_first_and_skips_empty_notes(
    store: KernelStore,
) -> None:
    d1 = decisions.record(
        store,
        ticker="OLD1",
        action="buy",
        decided_on="2026-06-01",
        note="Old thesis; kill if growth < 10%.",
    )
    d2 = decisions.record(
        store,
        ticker="MID2",
        action="buy",
        decided_on="2026-06-02",
        note="Mid thesis; kill if margin < 20%.",
    )
    decisions.from_fills(
        store, [{"ticker": "EMPTY", "type": "buy", "date": "2026-06-03", "amount": -5000.0}]
    )
    d3 = decisions.record(
        store,
        ticker="NEW3",
        action="sell",
        decided_on="2026-06-04",
        note="New exit thesis; revisit if NRR > 120%.",
    )
    seen: list[str] = []

    def grader(_prompt: str, ticker: str) -> str:
        seen.append(ticker)
        return json.dumps(
            {"scores": {"variant": 1.0, "falsifiability": 1.0, "coherence": 1.0}, "critique": "Ok"}
        )

    got = decisions.grade(store, grader, limit=2, only_with_notes=True)
    assert got["graded"] == 2 and seen == ["NEW3", "MID2"]
    assert store.decisions(ids=[d3])[0]["clarity_score"] == 1.0
    assert store.decisions(ids=[d2])[0]["clarity_score"] == 1.0
    assert store.decisions(ids=[d1])[0]["clarity_score"] is None
    assert store.decisions(status="needs_why")[0]["graded_at"] is None


def test_monthly_fill_grouping_and_symmetric_30d_collation(store: KernelStore) -> None:
    # 1. Pre-logged note on Nov 2 matches fills across all of November (calendar-month formula)
    logged = decisions.record(
        store,
        ticker="VEEV",
        action="add",
        decided_on="2026-11-02",
        note="Scaling into Vault CRM strength; wrong if sub growth < 12% 2Q.",
    )
    # 2. Second note 14 days later auto-collates onto the same trade (prefix-append-only)
    same_id = decisions.record(
        store,
        ticker="VEEV",
        action="buy",
        decided_on="2026-11-16",
        note="Added second tranche after enterprise bookings acceleration.",
    )
    assert same_id == logged
    assert "[2026-11-02]" in store.decisions(ids=[logged])[0]["notes"]
    assert "[2026-11-16]" in store.decisions(ids=[logged])[0]["notes"]

    fills = [
        {"ticker": "FDRXX", "type": "buy", "date": "2026-11-05", "amount": -50_000.0},
        {"ticker": "VOO", "type": "buy", "date": "2026-11-05", "amount": -5_000.0},
        {"ticker": "AAPL260619C00200000", "type": "sell", "date": "2026-11-05", "amount": 2_500.0},
        {"ticker": "TINY", "type": "buy", "date": "2026-11-05", "amount": -350.0},
        {"ticker": "TINY", "type": "buy", "date": "2026-11-20", "amount": -400.0},  # month sum $750
        {"ticker": "VEEV", "type": "buy", "date": "2026-11-05", "amount": -4_000.0},
        {"ticker": "VEEV", "type": "buy", "date": "2026-11-18", "amount": -6_500.0},
        # Two fills in Nov on AVDV sum to $13,000 -> one monthly group AVDV:2026-11:buy
        {"ticker": "AVDV", "type": "buy", "date": "2026-11-08", "amount": -5_000.0},
        {"ticker": "AVDV", "type": "buy", "date": "2026-11-22", "amount": -8_000.0},
    ]
    res = decisions.from_fills(store, fills)
    assert res == {"matched": 1, "recorded": 1, "known": 0, "skipped": 4}
    veev = store.decisions(ids=[logged])[0]
    assert veev["fill_group"] == "VEEV:2026-11:buy" and veev["size_usd"] == 10_500.0

    # Later fill in the same month updates size_usd idempotently without creating a second row
    fills.append({"ticker": "AVDV", "type": "buy", "date": "2026-11-28", "amount": -2_000.0})
    res2 = decisions.from_fills(store, fills)
    assert res2 == {"matched": 0, "recorded": 0, "known": 2, "skipped": 4}
    avdv_inbox = store.decisions(status="needs_why")[0]
    assert avdv_inbox["fill_group"] == "AVDV:2026-11:buy" and avdv_inbox["size_usd"] == 15_000.0

    # 3. Note recorded up to 30 days AFTER the fill auto-collates onto the needs_why trade!
    explained_id = decisions.record(
        store,
        ticker="AVDV",
        action="buy",
        decided_on="2026-12-05",  # 27 days after 2026-11-08
        note="Non-US small-cap value allocation funded from WIX exit; wrong if earnings lag.",
    )
    assert explained_id == int(avdv_inbox["id"])
    avdv = store.decisions(ids=[explained_id])[0]
    assert avdv["status"] == "active" and "[2026-12-05]" in avdv["notes"]
    assert store.decisions(status="needs_why") == []


def test_scorecard_deterministic_returns_llm_2x2_and_ungraded(store: KernelStore) -> None:
    _seed_prices(
        store,
        {
            "SPY": [("2026-01-05", 100.0), ("2026-04-06", 105.0), ("2026-07-06", 110.0)],
            "WIN": [("2026-01-05", 100.0), ("2026-04-06", 120.0), ("2026-07-06", 140.0)],
            "LUCK": [("2026-01-05", 100.0), ("2026-04-06", 115.0), ("2026-07-06", 125.0)],
            "EARLY": [("2026-01-05", 100.0), ("2026-04-06", 95.0), ("2026-07-06", 90.0)],
            "ERR": [("2026-01-05", 100.0), ("2026-04-06", 90.0), ("2026-07-06", 85.0)],
            "RAW": [("2026-01-05", 100.0), ("2026-04-06", 110.0), ("2026-07-06", 120.0)],
        },
    )
    sound = _mock_grader({"variant": 1.0, "falsifiability": 1.0, "coherence": 1.0})
    decisions.record(
        store,
        ticker="WIN",
        action="buy",
        decided_on="2026-01-05",
        note="Underpriced growth; wrong if NRR < 110%.",
        grader=sound,
    )
    decisions.record(
        store,
        ticker="EARLY",
        action="buy",
        decided_on="2026-01-05",
        note="Temporary air-pocket; wrong if backlog falls 2Q.",
        grader=sound,
    )
    # Unexplained tracker fills -> deterministically thin (0.0) without LLM call
    decisions.record(
        store, ticker="LUCK", action="buy", decided_on="2026-01-05", size_usd=5000, source="tracker"
    )
    decisions.record(
        store, ticker="ERR", action="buy", decided_on="2026-01-05", size_usd=5000, source="tracker"
    )
    # Documented note not yet graded -> shown honestly as ungraded, never fake-scored
    decisions.record(
        store,
        ticker="RAW",
        action="buy",
        decided_on="2026-01-05",
        note="Waiting for LLM batch grading.",
    )

    sc = decisions.scorecard(store, "2026-07-06")
    assert sc["quadrants"]["Earned Win"]["count"] == 1
    assert sc["quadrants"]["Lucky Win"]["count"] == 1
    assert sc["quadrants"]["Sound Process / Early"]["count"] == 1
    assert sc["quadrants"]["Unforced Error"]["count"] == 1
    assert sc["totals"]["ungraded"] == 1
    assert sc["totals"]["unexplained"] == 2
    assert sc["clarity_edge_pts"] == 10.0  # Sound (+30, -20 -> +5) minus Thin (+15, -25 -> -5)
    rendered = decisions.format_scorecard(sc)
    assert "Earned Win" in rendered and "1 documented decision(s) await LLM grading" in rendered


def test_cli_capture_gate_and_eval_decisions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "cli.db"
    KernelStore.create(db).close()

    def _unprotected(_now: object) -> bool:
        return False

    monkeypatch.setattr(loop, "protected", _unprotected)
    monkeypatch.setattr("kernel.lens_cli._blocked", _unprotected)  # its own clock, for eval

    # 1. Deterministic golden eval passes offline
    assert cli.main(["eval", "decisions", "--db", str(db)]) == 0
    det = json.loads(capsys.readouterr().out)["cases"]
    assert det["mode"] == "deterministic" and det["passed"] == det["cases"]

    # 2. Failing capture gate rejects input (exit code 2, nothing saved)
    def fake_complete(prompt: str, *, model: str) -> llm.Completion:
        if "Great company on dip" in prompt:
            body = json.dumps(
                {
                    "scores": {"variant": 0.5, "falsifiability": 0.0, "coherence": 0.5},
                    "critique": "No falsifiable operating kill rule.",
                }
            )
        elif (
            "vague_dip_buy" in prompt
            or "Stock is down 15%" in prompt
            or "drops another 20%" in prompt
        ):
            body = json.dumps(
                {
                    "scores": {"variant": 0.5, "falsifiability": 0.0, "coherence": 0.5},
                    "critique": "Unfalsifiable.",
                }
            )
        elif "Ozempic script growth" in prompt:
            body = json.dumps(
                {
                    "scores": {"variant": 1.0, "falsifiability": 1.0, "coherence": 0.0},
                    "critique": "Ignores broken thesis.",
                }
            )
        else:
            body = json.dumps(
                {
                    "scores": {"variant": 1.0, "falsifiability": 1.0, "coherence": 1.0},
                    "critique": "Clear and falsifiable.",
                }
            )
        return llm.Completion(text=body, model=model, transport="test", elapsed_ms=5)

    def fake_local(prompt: str, **_: object) -> llm.Completion:
        return fake_complete(prompt, model="ollama:test")

    monkeypatch.setattr(llm, "ollama_complete", fake_local)  # a decision note stays local
    monkeypatch.setattr(llm, "complete", fake_complete)  # the eval's own made-up notes do not
    monkeypatch.setattr(llm, "agy_complete", fake_complete)
    rc_fail = cli.main(
        [
            "decisions",
            "record",
            "--db",
            str(db),
            "--ticker",
            "ACME",
            "--action",
            "buy",
            "--note",
            "Great company on dip.",
        ]
    )
    assert rc_fail == 2
    assert "clarity check failed" in capsys.readouterr().err

    # 3. --as-is overrides gate and saves raw ungraded note
    assert (
        cli.main(
            [
                "decisions",
                "record",
                "--db",
                str(db),
                "--ticker",
                "ACME",
                "--action",
                "buy",
                "--note",
                "Great company on dip.",
                "--as-is",
            ]
        )
        == 0
    )
    saved_id = json.loads(capsys.readouterr().out)["id"]
    assert cli.main(["decisions", "grade", "--db", str(db), "--id", str(saved_id)]) == 0
    graded_out = json.loads(capsys.readouterr().out)
    assert graded_out["graded"] == 1 and graded_out["results"][0]["passed"] is False

    # 4. Passing note succeeds through CLI capture gate directly
    assert (
        cli.main(
            [
                "decisions",
                "record",
                "--db",
                str(db),
                "--ticker",
                "VEEV",
                "--action",
                "buy",
                "--note",
                "Vault CRM churn overstated; wrong if NRR < 110% 2Q.",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] > saved_id

    # 5. Live golden calibration eval passes with mocked judge and writes a runs row
    assert cli.main(["eval", "decisions", "--db", str(db), "--grade"]) == 0
    eval_res = json.loads(capsys.readouterr().out)["cases"]
    assert eval_res["mode"] == "graded" and eval_res["passed"] == eval_res["cases"] == 8


def test_migrate_v7_collates_notes_monthly_fills_falsifiers_and_purges_noise(
    tmp_path: Path,
) -> None:
    db = tmp_path / "v6.db"
    KernelStore.create(db).close()
    conn = sqlite3.connect(db)
    conn.executescript(
        "DROP TRIGGER IF EXISTS decisions_ex_ante_immutable;"
        "DROP TRIGGER IF EXISTS decisions_never_deleted;"
        "DROP TABLE IF EXISTS decisions;"
        "PRAGMA user_version = 6;"
    )
    conn.execute("INSERT INTO issuers (ticker) VALUES ('ACME'), ('FDRXX'), ('VOO')")
    acme, fdrxx, voo = (
        conn.execute("SELECT id FROM issuers WHERE ticker = ?", (t,)).fetchone()[0]
        for t in ("ACME", "FDRXX", "VOO")
    )
    rows = [
        # 1. Stranded Jul-1 narrative + Jul-2 execution row with falsifier + negative size_usd
        (
            acme,
            "decision",
            "Sticky vertical SaaS moat.",
            "2026-07-01T10:00:00",
            "open",
            "owner",
            "{}",
        ),
        (
            acme,
            "decision",
            "buy ACME ($-12,000)",
            "2026-07-02T10:00:00",
            "open",
            "owner",
            json.dumps(
                {
                    "decision_date": "2026-03-15",
                    "recommendation_kind": "buy",
                    "size_usd": -12000.0,
                    "falsifier": "NRR < 110% 2Q",
                }
            ),
        ),
        # 2. Noise rows to purge
        (acme, "prediction", "Bear mode", "2026-08-14", "resolved", "machine", "{}"),
        (
            acme,
            "decision",
            "Tracker draft",
            "2026-08-10",
            "archived",
            "agent",
            json.dumps({"source": "tracker"}),
        ),
        (
            acme,
            "decision",
            "Advisor hold",
            "2026-08-10",
            "resolved",
            "machine",
            json.dumps({"decided_by": "advisor"}),
        ),
        (
            fdrxx,
            "decision",
            "buy FDRXX ($-12,000)",
            "2026-11-30",
            "open",
            "machine",
            json.dumps({"recommendation_kind": "buy", "size_usd": -12000.0}),
        ),
        (
            voo,
            "decision",
            "buy VOO ($50)",
            "2026-11-11",
            "open",
            "owner",
            json.dumps({"recommendation_kind": "buy", "size_usd": 50.0}),
        ),
        (acme, "position", "Excerpt", "2026-07-01", "open", "machine", "{}"),
        (acme, "observation", "Old comment", "2026-05-22", "resolved", "owner", "{}"),
        # 3. Open target-weight intent + two unexplained same-month fills in Nov
        (
            acme,
            "intent",
            "Target 9% with add ladder below $35",
            "2026-08-01",
            "open",
            "owner",
            json.dumps({"intent_kind": "target_weight_pct", "intent_value": 9.0}),
        ),
        (
            acme,
            "decision",
            "buy ACME ($3,000)",
            "2026-11-05",
            "open",
            "owner",
            json.dumps({"recommendation_kind": "buy", "size_usd": 3000.0}),
        ),
        (
            acme,
            "decision",
            "buy ACME ($2,500)",
            "2026-11-20",
            "open",
            "owner",
            json.dumps({"recommendation_kind": "buy", "size_usd": 2500.0}),
        ),
        # 4. Governance rows kept in journal
        (
            None,
            "tenet",
            "Hold winners longer",
            "2026-07-23",
            "open",
            "owner",
            json.dumps({"scope": "tenet:winners", "state": "current"}),
        ),
        (
            None,
            "constraint",
            "Max 20% single name",
            "2026-07-28",
            "open",
            "owner",
            json.dumps({"category": "behavioral"}),
        ),
        (
            acme,
            "question",
            "Does DCF assume 40% growth?",
            "2026-12-03",
            "open",
            "agent",
            json.dumps({"source": "red_team", "lens": "model_vs_market"}),
        ),
    ]
    conn.executemany(
        "INSERT INTO journal (issuer_id, kind, body, created_at, status, author, detail_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()

    assert kernel_store.migrate(db) == [7, 8, 9, 10]
    store = KernelStore.open(db)
    try:
        jrows = store.journal()
        assert sorted(str(r["kind"]) for r in jrows) == ["constraint", "question", "tenet"]
        drows = store.decisions()
        assert len(drows) == 3  # 2026-03-15 merged buy, 2026-08-01 size, 2026-11 summed needs_why
        buy = next(r for r in drows if r["decided_on"] == "2026-03-15")
        assert "Sticky vertical SaaS moat." in buy["notes"]
        assert "Falsifier: NRR < 110% 2Q" in buy["notes"]
        assert buy["size_usd"] == 12000.0 and buy["status"] == "active"
        size = next(r for r in drows if r["action"] == "size")
        assert size["status"] == "active" and "add ladder below $35" in size["notes"]
        nov = next(r for r in drows if r["decided_on"] == "2026-11-05")
        assert nov["status"] == "needs_why" and nov["size_usd"] == 5500.0
        assert nov["clarity_score"] == 0.0
        assert risk.targets(store) == {"ACME": 9.0}
    finally:
        store.close()
