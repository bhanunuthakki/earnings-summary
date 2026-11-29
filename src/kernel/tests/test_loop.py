"""Kernel P4: one earnings-loop pass, offline, over a small legacy database."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import acquire, loop, passages
from kernel.store import KernelStore
from kernel.tests import legacy_schema


def _portfolio(store: KernelStore) -> None:
    store.begin()
    store.set_portfolio(["ACME"])
    store.commit()


def _legacy(tmp_path: Path) -> Path:
    path = tmp_path / "legacy.db"
    conn = legacy_schema.create(path)
    conn.execute(
        "INSERT INTO tracked_companies (ticker, name, list_type) VALUES ('ACME', 'Acme', 'portfolio')"
    )
    doc = (
        "INSERT INTO documents (id, ticker, source_type, doc_type, period_end, source_url, "
        "file_path, sha256, raw_bytes_size, fetched_at, fetch_status) VALUES (?, 'ACME', ?, ?, '2026-09-30', ?, "
        "'docs/x', 'sha' || ?, 5, '2026-10-30T20:00:00+00:00', 'ok')"
    )
    conn.execute(
        doc, (1, "ir_doc", "earnings_call_transcript", "https://www.google.com/finance/x", 1)
    )
    conn.execute(doc, (2, "ir_doc", "ir_transcript", "https://ir.acme.example/call.txt", 2))
    conn.execute(doc, (3, "ir_doc", "ir_transcript", "https://ir.acme.example/old.txt", 3))
    conn.execute("UPDATE documents SET period_end = '2025-12-31' WHERE id = 3")  # before --since
    conn.execute(doc, (4, "ir_doc", "ir_press_release", "https://ir.acme.example/q3.html", 4))
    conn.execute(
        "INSERT INTO transcripts (id, document_id, ticker, is_current) VALUES (1, 1, 'ACME', 1)"
    )
    conn.execute(
        "INSERT INTO transcript_segments (id, transcript_id, seq, speaker, speaker_role, text) "
        "VALUES (1, 1, 1, 'CFO', 'executive', 'Revenue grew 12% this quarter.')"
    )
    conn.commit()
    conn.close()
    return path


ACCESSION = "0000000001-26-000010"
FOLDER = "https://www.sec.gov/Archives/edgar/data/1/000000000126000010/"
SUBMISSIONS: dict[str, Any] = {
    "fiscalYearEnd": "1231",
    "filings": {
        "recent": {
            "accessionNumber": [ACCESSION, "0000000001-26-000009", "0000000001-26-000008"],
            "form": ["8-K", "8-K", "6-K"],
            "filingDate": ["2026-10-29", "2026-10-20", "2026-11-25"],
            "acceptanceDateTime": [
                "2026-10-29T20:05:00.000Z",
                "2026-10-20T12:00:00.000Z",
                "2026-11-25T11:00:00.000Z",
            ],
            "items": ["2.02,9.01", "8.01", ""],
            "reportDate": ["2026-10-29", "2026-10-20", "2026-10-31"],
        }
    },
}
INDEX = (
    "<table><tr><th>Seq</th></tr>"
    '<tr><td>1</td><td>8-K</td><td><a href="/ix?doc=/Archives/edgar/data/1/000000000126000010/'
    'a8k.htm">a8k.htm</a></td><td>8-K</td></tr>'
    '<tr><td>2</td><td>PRESS RELEASE</td><td><a href="/Archives/edgar/data/1/000000000126000010/'
    'ex99.htm">ex99.htm</a></td><td>EX-99.1</td></tr>'
    '<tr><td>3</td><td>GRAPHIC</td><td><a href="/Archives/edgar/data/1/000000000126000010/'
    'logo.jpg">logo.jpg</a></td><td>GRAPHIC</td></tr></table>'
)
SEC = {
    "https://data.sec.gov/submissions/CIK0000000001.json": json.dumps(SUBMISSIONS).encode(),
    "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json": b'{"facts": {}}',
    f"{FOLDER}{ACCESSION}-index.htm": INDEX.encode(),
    f"{FOLDER}ex99.htm": b"<html><p>Acme Reports Third Quarter Results. Revenue was $50 million.</p></html>",
    "https://ir.acme.example/call.txt": b"Acme call.\n\nJane Roe, CFO\n\nWe had a good quarter.\n",
}


def _cik(ticker: str) -> str:
    return "0000000001"


def test_earnings_filings_map_8k_and_6k_to_fiscal_quarters() -> None:
    found = acquire.earnings_filings(SUBMISSIONS, since="2026-06-30")
    assert found == [acquire.Filing(ACCESSION, "8-K", "2026-10-29T20:05:00+00:00", "2026-09-30")]
    january = {**SUBMISSIONS, "fiscalYearEnd": "0131"}
    recent = {
        **SUBMISSIONS["filings"]["recent"],
        "filingDate": ["2026-12-03", "2026-10-20", "2026-11-25"],
    }
    january["filings"] = {"recent": recent}
    assert [f.period_end for f in acquire.earnings_filings(january, since="2026-06-30")] == [
        "2026-10-31",  # FYE January: the 8-K reports the October quarter
        "2026-10-31",  # and the 6-K's October 31 report date is now a quarter end
    ]
    assert acquire.exhibit_urls(INDEX) == [f"{FOLDER}ex99.htm"]
    assert acquire.announces_results(b"<p>Acme Reports Third Quarter 2026 Financial Results</p>")
    assert acquire.announces_results(b"Financial report for the period 1 January to 30 September")
    assert not acquire.announces_results(b"<p>Investor Day: FY2028 revenue target $5 billion</p>")
    assert not acquire.announces_results(b"<p>September 2026 Revenue Report</p>")


def test_partial_filing_fetch_stores_nothing_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def flaky(url: str) -> bytes:
        calls.append(url)
        if url.endswith("ex99.htm") and calls.count(url) == 1:
            raise requests.ConnectionError("reset")
        return SEC[url]

    monkeypatch.setattr(acquire, "_get", flaky)
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    first = acquire.sec_filings(store, ticker="ACME", since="2026-06-30", cik="1")
    assert [(a.status, a.reason) for a in first] == [("failed", "fetch_failed:ConnectionError")]
    assert store.document_by_accession(ACCESSION) is None
    second = acquire.sec_filings(store, ticker="ACME", since="2026-06-30", cik="1")
    assert [a.status for a in second] == ["acquired"]
    doc = store.document_by_accession(ACCESSION)
    assert doc is not None and doc["filed_at"] == "2026-10-29T20:05:00+00:00"
    assert acquire.sec_filings(store, ticker="ACME", since="2026-06-30", cik="1") == []
    store.close()


def test_loop_syncs_writes_one_gated_readout_and_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _legacy(tmp_path)
    fetched: list[str] = []

    def fake_get(url: str) -> bytes:
        fetched.append(url)
        return SEC[url]

    monkeypatch.setattr(acquire, "_get", fake_get)
    monkeypatch.setattr(acquire, "cik_for", _cik)
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    _portfolio(store)  # the tracker sets it in production (roster.sync_portfolio)
    prompts: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        release = store.document_by_accession(ACCESSION)
        assert release is not None
        cite = passages.document(store, int(release["id"]))[0].cite
        if "forward-looking numeric guidance" in prompt:  # the commitments extraction
            return "[]"
        if len(prompts) == 1:  # the first body has an uncited figure
            return "Revenue grew 12% [p:1]. Margin was 30%."
        return f"## Quarter in one line\n\nRevenue grew 12% [p:1] to $50 million {cite}."

    noon = lambda: dt.datetime(2026, 10, 30, 12, 0)  # noqa: E731
    result = loop.run_once(
        store,
        db,
        legacy_db=legacy,
        since="2026-06-30",
        writer=writer,
        model="fake",
        now=noon,
        root=tmp_path,
    )
    assert [f["url"] for f in result["fetched"]] == ["https://ir.acme.example/call.txt"]
    assert "https://ir.acme.example/q3.html" not in fetched  # releases come from SEC
    assert result["filings"] == {"ACME": ["acquired"]}
    assert result["sync"] == {"issuers": 1, "copied_documents": 1, "copied_passages": 1}
    assert [(r["status"], r["revisions"]) for r in result["readouts"]] == [("saved", 1)]
    assert "uncited_figure" in prompts[1] and "<evidence>" in prompts[0]
    assert result["status"] == "ok"

    again = loop.run_once(
        store,
        db,
        legacy_db=legacy,
        since="2026-06-30",
        writer=writer,
        model="fake",
        now=noon,
        root=tmp_path,
    )
    assert [r["status"] for r in again["readouts"]] == ["reused"]
    assert [c["status"] for c in result["commitments"]] == ["extracted"]
    assert [c["status"] for c in again["commitments"]] == ["reused"]
    assert len(prompts) == 3 and again["sync"]["copied_documents"] == 0
    assert again["fetched"] == [] and again["filings"] == {"ACME": []}
    assert fetched.count(f"{FOLDER}{ACCESSION}-index.htm") == 1

    (row,) = loop.coverage(store, since="2026-06-30", root=tmp_path)
    assert row["status"] == "readout"
    assert row["sources"] == ["earnings_call_transcript", "ir_transcript", "sec_earnings_filing"]
    assert row["arrived_at"] == "2026-10-29T20:05:00+00:00"  # SEC acceptance, not fetch time
    assert row["hours_to_readout"] is not None
    store.close()


def test_refused_twice_is_recorded_not_loosened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _legacy(tmp_path)

    def fake_get(url: str) -> bytes:
        return b"<html><p>Nothing.</p></html>"

    monkeypatch.setattr(acquire, "_get", fake_get)
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    _portfolio(store)  # the tracker sets it in production (roster.sync_portfolio)
    result = loop.run_once(
        store,
        db,
        legacy_db=legacy,
        since="2026-06-30",
        writer=lambda prompt, ticker: "Margin was 30%.",
        model="fake",
        now=lambda: dt.datetime(2026, 10, 30, 12, 0),
        sec=False,
        root=tmp_path,
    )
    (readout,) = result["readouts"]
    assert readout["status"] == "refused" and readout["failures"]
    assert result["status"] == "failed"
    assert loop.coverage(store, since="2026-06-30", root=tmp_path)[0]["status"] == "due"
    again = loop.write_readout(store, "ACME", "2026-09-30", lambda p, t: "x", model="fake")
    assert again.status == "refused_unchanged"  # no second spend on unchanged evidence
    store.close()


def test_protected_windows() -> None:
    assert loop.protected(dt.datetime(2026, 11, 2, 4, 30))
    assert loop.protected(dt.datetime(2026, 12, 1, 21, 0))
    assert not loop.protected(dt.datetime(2026, 12, 2, 21, 0))
    assert not loop.protected(dt.datetime(2026, 11, 2, 6, 0))


def test_a_holding_with_no_quarter_fetches_a_year_of_filings_to_date_its_print(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def filings(store: KernelStore, *, ticker: str, since: str) -> list[Any]:
        asked.append(since)
        return []

    monkeypatch.setattr(acquire, "sec_filings", filings)
    store = KernelStore.create(tmp_path / "k.db")
    _portfolio(store)  # a January fiscal year: no quarter on or after the loop's --since
    done = loop.prebrief_step(store, "ACME", lambda p, t: "", dt.date(2026, 11, 29), None, True)
    assert asked == ["2025-10-25"] and done["status"] == "no_schedule"
    store.close()


def test_evaluation_names_with_a_thesis_are_covered_and_dropped_names_shown(
    tmp_path: Path,
) -> None:
    from kernel import reader

    root = tmp_path / "holdings"
    root.mkdir()
    (root / "BETA.json").write_text('{"_status": "evaluation"}')  # thesis-file evaluation name
    (root / "GAMA.json").write_text("{}")
    store = KernelStore.create(tmp_path / "k.db")
    _portfolio(store)
    store.begin()
    store.add_to_list("evaluation", "GAMA", added_at="2026-11-01")
    store.add_to_list("evaluation", "NOTH", added_at="2026-11-01")  # no thesis file
    (root / "GOOG.json").write_text("{}")
    store.add_to_list("evaluation", "GOOGL", added_at="2026-11-01")  # reads GOOG.json
    gone = store.ensure_issuer("META")  # sold, or missing from the tracker
    store.insert_one(
        "artifacts",
        {
            "issuer_id": gone,
            "kind": loop.KIND,
            "period_end": "2026-09-30",
            "body_md": "x",
            "citations_json": "[]",
            "input_sha256": "h",
            "verification": "passed",
            "created_at": "2026-10-30T00:00:00+00:00",
        },
    )
    store.commit()
    assert loop.covered(store, root) == ["ACME", "BETA", "GAMA", "GOOGL"]
    assert loop.uncovered(store, root) == ["META"]
    assert {r["ticker"] for r in loop.coverage(store, since="2026-06-30", root=root)} == {
        "ACME",
        "BETA",
        "GAMA",
        "GOOGL",
    }
    assert "no longer reads" in reader.today(store, "2026-06-30", root)
    store.close()
