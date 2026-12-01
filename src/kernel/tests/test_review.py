"""The keep-or-discard review (``kernel.review`` and ``/review``) on a synthetic legacy file:
load fills it once, marks save and change, apply runs only the marked items and records what
each did, and nothing joins the kernel without a mark."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import __main__ as cli
from kernel import dcf, drafts, reader, review
from kernel.store import KernelStore

LEGACY = """
CREATE TABLE tracked_companies (id INTEGER PRIMARY KEY, ticker TEXT, name TEXT,
    list_type TEXT, added_at TEXT, archived_at TEXT);
CREATE TABLE decision_drafts (id INTEGER PRIMARY KEY, source_channel TEXT,
    source_external_id TEXT, idempotency_key TEXT, original_text TEXT, draft_json TEXT,
    status TEXT, decision_id INTEGER, created_at TEXT, updated_at TEXT);
CREATE TABLE earnings_surprises (id INTEGER PRIMARY KEY, ticker TEXT, release_date TEXT,
    eps_estimate REAL, eps_actual REAL, revenue_estimate REAL, revenue_actual REAL,
    eps_surprise_pct REAL, revenue_surprise_pct REAL, num_analysts_eps INTEGER,
    num_analysts_revenue INTEGER, source_name TEXT, source_url TEXT, fetched_at TEXT,
    ingested_at TEXT, source_observation_id TEXT);
CREATE TABLE comparable_sets (comparable_set_id TEXT PRIMARY KEY, ticker TEXT,
    method_version INTEGER, resolved_at TEXT, metric_class TEXT, method_flags TEXT,
    source_summary TEXT);
CREATE TABLE comparable_set_members (comparable_set_id TEXT, member_ticker TEXT,
    membership_reason TEXT, context_only INTEGER, valid_from TEXT, valid_to TEXT);
CREATE TABLE comp_set_metrics_daily (id INTEGER PRIMARY KEY, scope_type TEXT, scope_key TEXT,
    as_of_date TEXT, metric TEXT, stat_type TEXT, value REAL, n_members INTEGER,
    n_valid INTEGER, coverage_pct REAL, method_version INTEGER, method_flags TEXT,
    computed_at TEXT, locator TEXT);
CREATE TABLE dcf_runs (id INTEGER PRIMARY KEY, ticker TEXT, valuation_date TEXT,
    npv_per_share REAL, currency TEXT, engine_version TEXT, is_latest INTEGER,
    assumption_snapshot_json TEXT, breakdown_json TEXT, provenance_json TEXT,
    revenue_growths_json TEXT, created_at TEXT);
CREATE TABLE dcf_run_inputs (id INTEGER PRIMARY KEY, dcf_run_id INTEGER, role TEXT,
    locator TEXT, detail_json TEXT);
INSERT INTO tracked_companies VALUES
    (1, 'ACME', 'Acme Corp', 'evaluation', '2026-01-05', NULL),
    (2, 'BETA', 'Beta Inc', 'evaluation', '2026-02-05', NULL),
    (3, 'GAMMA', 'Gamma plc', 'watchlist', '2026-03-05', NULL),
    (4, 'OLD', 'Old Co', 'evaluation', '2025-01-01', '2026-01-01'),
    (5, 'HELD', 'Held Co', 'portfolio', '2025-01-01', NULL);
INSERT INTO decision_drafts VALUES
    (1, 'tracker', 'ACME:2026-10-01:buy', 'k1', 'Tracker-detected buy fill: ACME',
     '{"proposed_ticker": "ACME", "proposed_action": "buy", "proposed_amount_usd": 500}',
     'awaiting_confirmation', NULL, '2026-10-02', NULL),
    (2, 'tracker', 'ACME:2026-10-01:buy', 'k2', 'Tracker-detected buy fill: ACME',
     '{"proposed_ticker": "ACME", "proposed_action": "buy", "proposed_amount_usd": 250}',
     'awaiting_confirmation', NULL, '2026-10-02', NULL),
    (3, 'tracker', 'BETA:2026-10-03:sell', 'k3', 'Tracker-detected sell fill: BETA',
     '{"proposed_ticker": "BETA", "proposed_action": "sell", "proposed_amount_usd": 100}',
     'awaiting_confirmation', NULL, '2026-10-04', NULL),
    (4, 'tracker', 'BETA:2026-09-01:sell', 'k4', 'old', '{}', 'expired', NULL, '2026-09-01', NULL);
INSERT INTO earnings_surprises VALUES
    (1, 'ACME', '2026-08-01', 1.5, 1.6, 1000, 1100, 6.7, 10, 12, 10, 'fmp_calendar',
     'https://example.com/a', '2026-08-02', '2026-08-02', NULL),
    (2, 'ACME', '2026-11-01', NULL, NULL, 1200, NULL, NULL, NULL, NULL, 9, 'yfinance', NULL,
     '2026-11-02', '2026-11-02', 'obs-2');
INSERT INTO comparable_sets VALUES ('ACME_1', 'ACME', 1, '2026-07-01', 'pe', '{}', 'fmp');
INSERT INTO comparable_set_members VALUES ('ACME_1', 'BETA', 'industry', 0, '2026-07-01', NULL);
INSERT INTO comp_set_metrics_daily VALUES
    (1, 'comparable_set', 'ACME_1', '2026-07-18', 'pe_ttm', 'median', 23.1, 59, 56, 0.95, 1,
     '{}', '2026-07-18T01:00:00', '{"kind": "derived"}'),
    (2, 'industry', 'Software', '2026-07-18', 'fcf_yield_ttm', 'median', 0.04, 11, 6, 0.55, 1,
     'not json', '2026-07-18T01:00:00', NULL);
INSERT INTO dcf_runs VALUES
    (1, 'ACME', '2026-06-01', 42.5, 'USD', 'legacy_pre_0211', 1, '{"wacc": 0.1}', NULL, NULL,
     '[0.1]', '2026-06-01T00:00:00'),
    (2, 'ACME', '2026-05-01', 40.0, 'USD', 'legacy_pre_0211', 0, '{}', NULL, NULL, '[]',
     '2026-05-01T00:00:00');
INSERT INTO dcf_run_inputs VALUES (1, 1, 'market_price', 'yahoo', '{"price": 30}');
"""


@pytest.fixture
def legacy(tmp_path: Path) -> Path:
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _keys(store: KernelStore) -> dict[str, str]:
    return {f"{i['category']}:{i['title']}": i["key"] for i in review.items(store)}


def test_load_fills_once_and_adds_nothing_to_the_lists(
    store: KernelStore, legacy: Path, tmp_path: Path
) -> None:
    added = review.load(store, legacy, tmp_path)
    assert added == {"evaluation": 2, "watchlist": 1, "drafts": 2, "data": 3, "questions": 0}
    assert review.load(store, legacy, tmp_path) == dict.fromkeys(added, 0)
    assert store.owner_list("evaluation") == [] and store.owner_list("watchlist") == []
    found = review.items(store)
    assert [i["category"] for i in found][:3] == ["evaluation", "evaluation", "watchlist"]
    group = next(i for i in found if i["category"] == "drafts" and "ACME" in i["title"])
    assert group["title"] == "buy ACME" and "(2 fills)" in group["summary"]
    assert "$750.00" in group["summary"]
    data = {i["ref"]: i for i in found if i["category"] == "data"}
    assert data["consensus"]["summary"].startswith("2 rows over 1 names")
    assert data["dcf_pre_0211"]["summary"].startswith("1 rows")  # the latest run only
    assert review.progress(found) == (0, 8)


def test_legacy_drafts_never_expire_while_they_wait(store: KernelStore, legacy: Path) -> None:
    drafts.import_legacy(store, legacy)
    assert len(drafts.pending(store)) == 3
    assert drafts.expire(store, hours=0) == 0
    assert len(drafts.pending(store)) == 3


def test_marks_save_change_and_batch(store: KernelStore, legacy: Path, tmp_path: Path) -> None:
    review.load(store, legacy, tmp_path)
    keys = _keys(store)
    one = keys["evaluation:ACME"]
    assert review.mark(store, [one], "keep")["marks"] == {one: "keep"}
    assert review.mark(store, [one], "discard")["marks"] == {one: "discard"}
    batch = [keys["evaluation:BETA"], keys["watchlist:GAMMA"]]
    assert review.mark(store, batch, "keep")["marks"] == dict.fromkeys(batch, "keep")
    review.mark(store, [keys["watchlist:GAMMA"]], None)
    marks = {i["key"]: i["mark"] for i in review.items(store)}
    assert (marks[one], marks[batch[0]], marks[batch[1]]) == ("discard", "keep", None)
    with pytest.raises(ValueError, match="no review item"):
        review.mark(store, ["review:evaluation:nope"], "keep")
    with pytest.raises(ValueError, match="unknown choice"):
        review.mark(store, [one], "maybe")


def test_apply_runs_marked_items_once_and_records_each(
    store: KernelStore, legacy: Path, tmp_path: Path
) -> None:
    review.load(store, legacy, tmp_path)
    question = review.add(store, "Keep the old factor?", "A review flagged it.", ref="q-1")
    assert review.add(store, "Keep the old factor?", "Again.", ref="q-1") == question
    keys = _keys(store)
    review.mark(store, [keys["evaluation:ACME"], keys["drafts:buy ACME"], question], "keep")
    review.mark(store, [keys["evaluation:BETA"], keys["drafts:sell BETA"]], "discard")
    review.mark(store, [keys[f"data:{t}"] for t in ("Consensus history", "Peer comps")], "keep")
    review.mark(store, [keys["data:Pre-redesign DCF runs"]], "discard")
    report = review.apply(store, legacy)
    assert report["failed"] == [] and report["undecided"] == 1  # GAMMA stays open
    assert [r["ticker"] for r in store.owner_list("evaluation")] == ["ACME"]
    assert store.owner_list("watchlist") == []
    # the ACME fill group: one owner decision for both drafts, its amount their sum
    (decision,) = [r for r in store.journal() if r["kind"] == "decision" and r["author"] == "owner"]
    detail = json.loads(decision["detail_json"])
    assert (detail["recommendation_kind"], detail["size_usd"]) == ("buy", 750.0)
    assert drafts.pending(store) == []
    states = {
        r["legacy_ref"]: (r["status"], json.loads(r["detail_json"])["draft"])
        for r in store.journal()
        if r["legacy_ref"]
    }
    assert states["decision_drafts:1"] == states["decision_drafts:2"] == ("superseded", "confirmed")
    assert states["decision_drafts:3"] == ("archived", "dismissed")
    # consensus and peers imported with provenance; the discarded DCF runs were not
    eps = store.series("legacy_consensus:ACME:eps_estimate")
    revenue = store.series("legacy_consensus:ACME:revenue_estimate")
    assert [r["value"] for r in eps] == [1.5] and [r["value"] for r in revenue] == [1000, 1200]
    assert json.loads(eps[0]["detail_json"])["legacy_ref"] == "earnings_surprises:1"
    assert eps[0]["publisher"] == "legacy:fmp_calendar"
    (peer,) = store.series("legacy_peer:comparable_set:ACME_1:pe_ttm:median:v1")
    assert (peer["ticker"], peer["value"], peer["kind"]) == ("ACME", 23.1, "valuation")
    (industry,) = store.series("legacy_peer:industry:Software:fcf_yield_ttm:median:v1")
    assert industry["ticker"] == "PEERS" and industry["unit"] == "ratio"
    assert json.loads(industry["detail_json"])["method_flags"] == "not json"
    (sets,) = store.runs("carry_peer_sets")
    assert (
        json.loads(sets["detail_json"])["comparable_sets"]["ACME_1"]["members"][0]["member_ticker"]
        == "BETA"
    )
    assert store.series_keys("ACME", "valuation") == [
        "legacy_peer:comparable_set:ACME_1:pe_ttm:median:v1"
    ]
    by_key = {i["key"]: i for i in review.items(store)}
    assert by_key[question]["outcome"] == {"done": "answer recorded: keep"}
    assert by_key[keys["data:Pre-redesign DCF runs"]]["outcome"]["done"].startswith("left in")
    assert by_key[keys["watchlist:GAMMA"]]["applied_at"] is None
    # applied items are locked; a second apply does nothing new
    assert review.mark(store, [keys["evaluation:ACME"]], "discard")["locked"] == [
        keys["evaluation:ACME"]
    ]
    again = review.apply(store, legacy)
    assert again["applied"] == [] and again["undecided"] == 1
    assert [r["status"] for r in store.runs("review_apply")] == ["ok", "ok"]


def test_apply_keeps_an_unmarked_tracker_fill_and_leaves_a_note_draft_waiting(
    store: KernelStore, legacy: Path, tmp_path: Path
) -> None:
    review.load(store, legacy, tmp_path)
    note = store.insert_one(
        "journal",
        {"kind": "decision", "body": "Note draft", "created_at": "2026-10-01", "status": "open",
         "author": "agent", "legacy_ref": "decision_drafts:9",
         "detail_json": json.dumps({"draft": drafts.WAITING, "action": "buy", "source": "note",
                                    "group": "note-group"})},
    )  # fmt: skip
    store.put_setting(
        "review:drafts:draft_group:note-group",
        json.dumps({"category": "drafts", "ref": "draft_group:note-group", "title": "buy",
                    "mark": None, "applied_at": None, "target": {"group": "note-group"}}),
        replace=False,
    )  # fmt: skip
    store.commit()
    keys = _keys(store)
    review.mark(store, [keys["drafts:sell BETA"]], "discard")  # an owner mark still wins
    report = review.apply(store)
    assert report["failed"] == []
    kept = [
        a
        for a in report["applied"]
        if a["key"].startswith("review:drafts:") and a["mark"] == "keep"
    ]
    assert [a["key"] for a in kept] == [keys["drafts:buy ACME"]]
    (decision,) = [
        r for r in store.journal() if r["kind"] == "decision" and r["author"] == "machine"
    ]
    detail = json.loads(decision["detail_json"])
    assert (detail["decided_by"], detail["size_usd"]) == ("tracker", 750.0)
    by_key = {i["key"]: i for i in review.items(store)}
    assert by_key[keys["drafts:buy ACME"]]["marked_by"] == "tracker"
    assert by_key["review:drafts:draft_group:note-group"]["mark"] is None
    assert [int(r["id"]) for r in drafts.pending(store)] == [note]


def test_kept_pre_redesign_dcf_runs_never_become_the_current_dcf(
    store: KernelStore, legacy: Path, tmp_path: Path
) -> None:
    review.load(store, legacy, tmp_path)
    review.mark(store, [_keys(store)["data:Pre-redesign DCF runs"]], "keep")
    assert review.apply(store)["failed"] == []  # the stored legacy path is used
    (run,) = store.series("legacy_dcf_pre_0211:ACME")
    held = json.loads(run["detail_json"])
    assert (run["value"], held["legacy_ref"], held["run"]["assumption_snapshot_json"]) == (
        42.5,
        "dcf_runs:1",
        {"wacc": 0.1},
    )
    assert held["inputs"][0]["role"] == "market_price"
    assert dcf.latest(store, "ACME") is None


def test_a_failed_item_stays_marked_with_its_error(
    store: KernelStore, legacy: Path, tmp_path: Path
) -> None:
    review.load(store, legacy, tmp_path)
    key = _keys(store)["data:Consensus history"]
    review.mark(store, [key], "keep")
    report = review.apply(store, tmp_path / "missing.db")
    assert report["failed"] == [{"key": key, "error": "ValueError"}]
    (item,) = [i for i in review.items(store) if i["key"] == key]
    assert item["mark"] == "keep" and item["applied_at"] is None
    assert "not found" in item["outcome"]["error"]
    assert store.runs("review_apply")[0]["status"] == "partial"


def test_cli_load_list_mark_add_apply(
    store: KernelStore, legacy: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(store.path)
    store.close()

    def run(*words: str) -> object:
        capsys.readouterr()
        assert cli.main(["review", words[0], "--db", db, *words[1:]]) == 0
        return json.loads(capsys.readouterr().out)

    assert run("load", "--legacy-db", str(legacy), "--root", str(tmp_path)) == {
        "evaluation": 2, "watchlist": 1, "drafts": 2, "data": 3, "questions": 0
    }  # fmt: skip
    assert run("add", "--title", "Drop the old lens?") == {
        "key": "review:questions:drop-the-old-lens"
    }
    listed = run("list", "--category", "questions")
    assert isinstance(listed, dict) and (listed["decided"], listed["total"]) == (0, 1)
    key = "review:questions:drop-the-old-lens"
    run("mark", "--key", key, "--choice", "discard")
    applied = run("apply")
    assert isinstance(applied, dict)
    assert key in [a["key"] for a in cast(list[dict[str, Any]], applied["applied"])]
    assert applied["undecided"] == 6  # the two tracker fill groups were kept without a mark
    assert cli.main(["review", "mark", "--db", db]) == 4  # needs --key and --choice


# --------------------------------------------------------------------------- the page


@pytest.fixture
def base(store: KernelStore, legacy: Path, tmp_path: Path) -> Iterator[str]:
    review.load(store, legacy, tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.RequestHandlerClass = reader.make_handler(store.path, tmp_path, "2026-09-30", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


def _post(url: str, data: dict[str, str], origin: str, fetch: bool = False) -> tuple[int, str]:
    body = urllib.parse.urlencode(data).encode()
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Origin", origin)
    if fetch:
        request.add_header("X-Review", "fetch")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def test_page_marks_batches_and_applies(base: str, store: KernelStore) -> None:
    with urllib.request.urlopen(base + "/review") as response:
        page = response.read().decode()
    assert "0 of 8 decided" in page and "Decision drafts" in page and "Open questions" in page
    assert "value='review:evaluation:tracked_companies:1|keep'" in page
    keys = _keys(store)
    one = keys["evaluation:ACME"]
    status, body = _post(base + "/review/mark", {"pick": f"{one}|keep"}, base, fetch=True)
    assert status == 200 and json.loads(body) == {"marks": {one: "keep"}, "locked": []}
    batch = {f"sel:{keys['evaluation:BETA']}": "1", f"sel:{keys['watchlist:GAMMA']}": "1"}
    assert _post(base + "/review/mark", {"choice": "discard", **batch}, base)[0] == 303
    assert _post(base + "/review/mark", {"choice": "keep"}, base)[0] == 400  # nothing selected
    assert (
        _post(base + "/review/mark", {"pick": f"{one}|discard"}, "https://evil.example")[0] == 403
    )
    with urllib.request.urlopen(base + "/review") as response:
        page = response.read().decode()
    assert "3 of 8 decided" in page and "is-on' name='pick' value='" + one + "|keep'" in page
    assert _post(base + "/review/apply", {}, base)[0] == 303
    assert [r["ticker"] for r in store.owner_list("evaluation")] == ["ACME"]
    with urllib.request.urlopen(base + "/review") as response:
        page = response.read().decode()
    assert "Keep: applied" in page and "added to the evaluation" in page
