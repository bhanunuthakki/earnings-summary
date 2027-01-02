"""Kernel P4: one earnings-loop pass, offline, over faked SEC and transcript pages."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, cast

import pytest
import requests

from kernel import __main__ as cli
from kernel import (
    acquire,
    artifacts,
    extract,
    facts,
    harness,
    llm,
    loop,
    market,
    passages,
    valuation,
)
from kernel.store import KernelStore


def _portfolio(store: KernelStore) -> None:
    store.begin()
    store.set_portfolio(["ACME"])
    store.commit()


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
    "https://www.roic.ai/quote/ACME/transcripts/2026-year/3-quarter": (
        b'<div data-cy="transcripts_call_message"><div data-transcript-avatar="true">J</div>'
        b'<p data-transcript-speaker-name="true">Jane Roe</p><p>Revenue grew 12% this quarter.</p></div>'
    ),
}


def _filed(accession: str, form: str, text: str) -> dict[str, bytes]:
    """The index and the one document of a filing with no exhibit."""
    path = f"/Archives/edgar/data/1/{accession.replace('-', '')}/"
    row = (
        f'<tr><td>1</td><td>{form}</td><td><a href="{path}d.htm">d.htm</a></td><td>{form}</td></tr>'
    )
    return {
        f"https://www.sec.gov{path}{accession}-index.htm": f"<table>{row}</table>".encode(),
        f"https://www.sec.gov{path}d.htm": f"<html><p>{text}</p></html>".encode(),
    }


SEC |= _filed("0000000001-26-000009", "8-K", "Item 8.01 The merger talks with Beta ended.")
SEC |= _filed("0000000001-26-000008", "6-K", "Acme signed a lease.")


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
    fetched: list[str] = []

    def fake_get(url: str) -> bytes:
        fetched.append(url)
        return SEC[url]

    quoted: list[list[str]] = []

    def no_quotes(store: KernelStore, names: list[str], today: dt.date) -> list[market.Synced]:
        quoted.append(list(names))  # offline: no Yahoo call; every name synced "ok"
        return []

    monkeypatch.setattr(valuation, "sync_market", no_quotes)
    monkeypatch.setattr(acquire, "_get", fake_get)
    monkeypatch.setattr(acquire, "cik_for", _cik)
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    _portfolio(store)  # the tracker sets it in production (roster.sync_portfolio)
    prompts: list[str] = []
    readout_prompts: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        release = store.document_by_accession(ACCESSION)
        assert release is not None
        cite = passages.document(store, int(release["id"]))[0].cite
        acme = store.issuer_id("ACME")
        assert acme is not None
        (call,) = store.documents(issuer_id=acme, kinds=["earnings_call_transcript"])
        said = passages.document(store, int(call["id"]))[0].cite
        if "forward-looking numeric guidance" in prompt:  # the commitments extraction
            return "[]"
        readout_prompts.append(prompt)
        if len(readout_prompts) == 1:  # the first readout body has an uncited figure
            return f"Revenue grew 12% {said}. Margin was 30%."
        return f"## Quarter in one line\n\nRevenue grew 12% {said} to $50 million {cite}."

    noon = lambda: dt.datetime(2026, 10, 30, 12, 0)  # noqa: E731
    result = loop.run_once(
        store, db, since="2026-06-30", writer=writer, model="fake", now=noon, root=tmp_path
    )
    assert quoted == [["ACME"]] and result["market"] == "ok"  # prices before readouts
    # the release is kept and gave no fact; then what the company announced after the quarter
    assert result["filings"] == {"ACME": ["text_only", "acquired", "acquired"]}
    assert result["transcripts"] == {"ACME": ["2026-09-30:roic:acquired"]}
    assert result["insiders"] == {"ACME": {"acquired": 0, "failed": 0}}
    assert result["sweep"] == {
        "ACME": {
            "tags": 0,
            "definitions": 0,
            "basis_breaks": 0,
            "speakers": 0,
            "topics": 0,
            "guidance": 0,
            "tone": 0,
            "non_answers": 0,
            "items": 0,
        },
        "book_similarity": {},
    }
    assert [(r["status"], r["revisions"]) for r in result["readouts"]] == [("saved", 1)]
    assert "uncited_figure" in readout_prompts[1] and "<evidence>" in readout_prompts[0]
    assert "Jane Roe" in readout_prompts[0]  # the call is evidence for the readout
    assert loop.LATER_RULE in readout_prompts[0] and "talks with Beta ended" in readout_prompts[0]
    assert '"event_date":"2026-10-20"' in readout_prompts[0]
    assert result["status"] == "ok"

    again = loop.run_once(
        store, db, since="2026-06-30", writer=writer, model="fake", now=noon, root=tmp_path
    )
    assert [r["status"] for r in again["readouts"]] == ["reused"]
    assert [c["status"] for c in result["commitments"]] == ["extracted"]
    assert [c["status"] for c in again["commitments"]] == ["reused"]
    assert len(prompts) == 3 and again["filings"] == {"ACME": []}
    assert again["retried"] == {"ACME": []}  # the same readers do not read it twice
    assert len(quoted) == 2  # each pass refreshes quotes
    assert again["transcripts"] == {"ACME": ["2026-09-30:roic:have"]}
    assert fetched.count(f"{FOLDER}{ACCESSION}-index.htm") == 1
    assert sum("roic.ai" in url for url in fetched) == 1  # held, so not fetched again

    # each pass: one SEC index for every step that reads it, and the time each step took
    assert fetched.count("https://data.sec.gov/submissions/CIK0000000001.json") == 2
    assert {"market", "sec", "filings", "insiders", "sweep", "readouts"} <= set(again["seconds"])

    (row,) = loop.coverage(store, since="2026-06-30", root=tmp_path)
    assert row["status"] == "readout"
    assert row["sources"] == ["earnings_call_transcript", "sec_earnings_filing"]
    assert row["arrived_at"] == "2026-10-29T20:05:00+00:00"  # SEC acceptance, not fetch time
    assert row["hours_to_readout"] is not None
    store.close()


def test_no_fetch_holds_the_write_lock_and_a_bad_document_does_not_stop_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    _portfolio(store)
    held: list[bool] = []

    def fake_get(url: str) -> bytes:
        held.append(store.in_transaction)
        return SEC[url]

    def bad(store: KernelStore, document_id: int) -> extract.Extracted:
        raise ValueError("unreadable")

    def no_quotes(*args: Any, **kwargs: Any) -> list[market.Synced]:
        held.append(store.in_transaction)
        return []

    monkeypatch.setattr(valuation, "sync_market", no_quotes)
    monkeypatch.setattr(acquire, "_get", fake_get)
    monkeypatch.setattr(acquire, "cik_for", _cik)
    monkeypatch.setattr(extract, "document", bad)
    noon = lambda: dt.datetime(2026, 10, 30, 12, 0)  # noqa: E731
    result = loop.run_once(
        store, db, since="2026-06-30", writer=None, model=None, now=noon, root=tmp_path
    )
    assert held and not any(held)  # every fetch ran outside a transaction
    assert result["filings"] == {"ACME": ["failed: ValueError: unreadable"] * 3}
    assert result["transcripts"]["ACME"].startswith("failed: ValueError")  # the step, not the pass
    assert result["status"] == "ok" and store.document_by_accession(ACCESSION) is not None

    def crash(*args: Any, **kwargs: Any) -> list[str]:
        raise RuntimeError("disk")

    monkeypatch.setattr(loop, "covered", crash)
    with pytest.raises(RuntimeError):
        loop.run_once(store, db, since="2026-06-30", writer=None, model=None, now=noon)
    last = store.last_run("earnings_loop")
    assert last is not None and last["status"] == "failed"  # not left at "running"
    store.close()


def test_a_saved_readout_names_the_model_that_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    call = acquire.store_bytes(
        store, ticker="ACME", source="ir_doc", kind="ir_transcript", url="https://ir.acme.example/c",
        content=b"Acme call.\n\nJane Roe, CFO\n\nWe had a good quarter.\n", period_end="2026-09-30",
    )  # fmt: skip
    store.commit()
    extract.document(store, call.document_id or 0)
    replies = iter([("Margin was 30%.", llm.MODEL), ("A good quarter.", llm.FALLBACK_MODEL)])

    def complete(prompt: str, **_: Any) -> llm.Completion:
        return llm.Completion(*next(replies))

    monkeypatch.setattr(llm, "complete", complete)
    writer = llm.writer(store, "post_earnings_readout")
    done = loop.write_readout(store, "ACME", "2026-09-30", writer, model=llm.MODEL)
    assert (done.status, done.revisions) == ("saved", 1)
    saved = store.artifact_by_id(done.artifact_id or 0)
    assert saved is not None and saved["model"] == llm.FALLBACK_MODEL  # it wrote the saved text
    store.close()


def test_refused_twice_is_recorded_not_loosened_until_the_prompt_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def writer(asked: str, ticker: str) -> str:
        calls.append(asked)
        return "Margin was 30%."

    def fake_get(url: str) -> bytes:
        return b"<html><p>Nothing.</p></html>"

    monkeypatch.setattr(acquire, "_get", fake_get)
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    _portfolio(store)  # the tracker sets it in production (roster.sync_portfolio)
    store.begin()
    release = acquire.store_bytes(
        store,
        ticker="ACME",
        source="ir_doc",
        kind="ir_transcript",
        url="https://ir.acme.example/call.txt",
        content=b"Acme call.\n\nJane Roe, CFO\n\nWe had a good quarter.\n",
        period_end="2026-09-30",
    )
    assert release.document_id is not None
    extract.document(store, release.document_id)
    store.commit()
    result = loop.run_once(
        store,
        db,
        since="2026-06-30",
        writer=writer,
        model="fake",
        now=lambda: dt.datetime(2026, 10, 30, 12, 0),
        sec=False,
        root=tmp_path,
    )
    (readout,) = result["readouts"]
    assert readout["status"] == "refused" and readout["failures"]
    assert result["status"] == "failed"
    assert [f["reason"] for f in readout["first_draft"]] == ["uncited_figure"]
    (row,) = loop.coverage(store, since="2026-06-30", root=tmp_path)
    assert row["status"] == "due" and row["refused"]["failures"] == readout["failures"]
    spent = len(calls)
    again = loop.write_readout(store, "ACME", "2026-09-30", writer, model="fake")
    assert again.status == "refused_unchanged"  # no second spend on unchanged evidence
    assert len(calls) == spent
    monkeypatch.setattr(loop, "PROMPT_VERSION", "kernel-loop-readout@next")
    retried = loop.write_readout(store, "ACME", "2026-09-30", writer, model="fake")
    assert retried.status == "refused"
    assert len(calls) > spent  # the new prompt version tried again
    monkeypatch.setattr(loop, "PROMPT_VERSION", "kernel-loop-readout@after")

    def no_section(*_: object) -> str:
        return ""

    def no_figures(*_: object) -> str:
        return "Good."

    monkeypatch.setattr(loop.valuation, "section", no_section)
    store.begin()
    store.conn.execute("UPDATE runs SET started_at = '2026-10-30T12:00:00+00:00'")
    store.commit()
    saved = loop.write_readout(store, "ACME", "2026-09-30", no_figures, model="fake")
    assert saved.status == "saved" and saved.first_draft == []
    (row,) = loop.coverage(store, since="2026-06-30", root=tmp_path)
    assert row["status"] == "readout" and "refused" not in row  # a newer version is shown
    store.close()


def test_revision_names_the_passage_and_the_same_sentence_rule() -> None:
    body = (
        "The release discloses a charge of $900 million and a loss of $100 million. "
        "Both are excluded [p:7]."
    )
    failures = [
        loop.artifacts.GateFailure("$900 million", body.split(". ")[0] + ".", "uncited_figure"),
        loop.artifacts.GateFailure("$100 million", body.split(". ")[0] + ".", "uncited_figure"),
    ]
    passages = [
        {"cite": "[p:3]", "text": "Revenue was $5 billion."},
        {"cite": "[p:7]", "text": "A charge of $900 million and a loss of $100 million."},
    ]
    asked = loop.revision(body, failures, "ORIGINAL", passages)
    assert "same sentence as the figure" in asked
    assert "$900 million is in [p:7]" in asked and "$100 million is in [p:7]" in asked
    assert "[p:3]" not in asked.split("Evidence passages")[1]
    assert "Evidence passages" not in loop.revision(body, failures[:0], "ORIGINAL", passages)
    wrong = [
        loop.artifacts.GateFailure("$900 million", "It was $900 million [p:3].", reason)
        for reason in ("figure_not_in_cited_source", "table_cell_ambiguous")
    ]
    assert loop.revision(body, wrong, "ORIGINAL", passages).count("$900 million is in [p:7]") == 1


def test_protected_windows() -> None:
    assert loop.protected(dt.datetime(2026, 11, 2, 4, 30))
    assert loop.protected(dt.datetime(2026, 12, 1, 21, 0))
    assert not loop.protected(dt.datetime(2026, 12, 2, 21, 0))
    assert not loop.protected(dt.datetime(2026, 11, 2, 6, 0))
    # Timezone-aware timestamps convert to America/Los_Angeles (PST = UTC-8 in Dec, PDT = UTC-7 in Jul)
    assert loop.protected(dt.datetime(2026, 12, 2, 12, 30, tzinfo=dt.UTC))  # 04:30 PST
    assert loop.protected(dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC))  # Dec 1 20:30 PST
    assert not loop.protected(dt.datetime(2026, 12, 3, 4, 30, tzinfo=dt.UTC))  # Dec 2 20:30 PST
    assert loop.protected(dt.datetime(2026, 7, 2, 11, 30, tzinfo=dt.UTC))  # 04:30 PDT
    # Monthly day-1 evening window is open only when allow_eval_evening=True
    day1_evening_utc = dt.datetime(2026, 12, 2, 4, 30, tzinfo=dt.UTC)  # 2026-12-01 20:30 PST
    assert loop.in_protected_window(day1_evening_utc, allow_eval_evening=False)
    assert not loop.in_protected_window(day1_evening_utc, allow_eval_evening=True)
    morning_utc = dt.datetime(2026, 12, 2, 12, 30, tzinfo=dt.UTC)  # 2026-12-02 04:30 PST
    assert loop.in_protected_window(morning_utc, allow_eval_evening=True)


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


def test_every_evaluation_name_is_covered_and_dropped_names_shown(
    tmp_path: Path,
) -> None:
    from kernel import reader

    root = tmp_path / "holdings"
    root.mkdir()
    (root / "BETA.json").write_text('{"_status": "evaluation"}')  # a thesis file alone: not read
    (root / "GAMA.json").write_text("{}")
    store = KernelStore.create(tmp_path / "k.db")
    _portfolio(store)
    store.begin()
    store.add_to_list("evaluation", "GAMA", added_at="2026-11-01")
    store.add_to_list("evaluation", "NOTH", added_at="2026-11-01")  # no thesis file: still read
    (root / "GOOG.json").write_text("{}")
    store.add_to_list("evaluation", "GOOGL", added_at="2026-11-01")  # reads GOOG.json
    store.add_to_list("evaluation", "GOOG", added_at="2026-11-01")  # legacy ticker for GOOGL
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
    assert loop.covered(store, root) == ["ACME", "GAMA", "GOOGL", "NOTH"]
    assert loop.uncovered(store, root) == ["META"]
    assert {r["ticker"] for r in loop.coverage(store, since="2026-06-30", root=root)} == {
        "ACME",
        "GAMA",
        "GOOGL",
        "NOTH",
    }
    assert "no longer reads" in reader.today(store, "2026-06-30", root)
    store.close()


def test_daily_duties_run_once_a_day_and_retry_what_did_not_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Risk sync, book_cma.json export, material-fill decisions sync, fit, scale, sections,
    ratios, guards and dcf run once per local date. An unreachable tracker or a failing duty runs
    again on the next pass; a finished duty waits for the next day."""
    from kernel import decisions, portfolio, risk

    store = KernelStore.create(tmp_path / "k.db")
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    calls: list[str] = []
    tracker_up = {"up": False}

    def synced(store: KernelStore, source: object, *, today: dt.date) -> dict[str, Any]:
        calls.append(f"risk:{today}")
        return {"status": "ok", "rows": 3, "failed": []}

    def synced_decisions(store: KernelStore, base: str | None, today: dt.date) -> dict[str, Any]:
        calls.append(f"decisions:{base}")
        if not tracker_up["up"]:
            return {"status": "tracker_unavailable", "reason": "refused"}
        return {"status": "ok", "matched": 0, "recorded": 1, "known": 0, "skipped": 0}

    def simulated(store: KernelStore, *, on: str) -> dict[str, Any]:
        calls.append(f"cma:{on}")
        return {"schema_version": 1, "as_of": on}

    def kept(store: KernelStore, export: dict[str, Any], day: str) -> None:
        calls.append("vol")

    monkeypatch.setattr(risk, "sync", synced)
    monkeypatch.setattr(portfolio, "book_cma", simulated)
    monkeypatch.setattr(portfolio, "save_vol", kept)
    monkeypatch.setattr(decisions, "sync", synced_decisions)

    def daily(at: dt.datetime) -> dict[str, Any]:
        return loop.daily(
            store,
            now=lambda: at,
            tracker="http://127.0.0.1:8000",
            risk_source=cast(market.Source, object()),
            cma_out=tmp_path / "book_cma.json",
            root=tmp_path,
        )

    early = daily(dt.datetime(2026, 11, 30, 4, 30))
    assert early["risk"]["status"] == "ok" and early["decisions"]["status"] == "tracker_unavailable"
    assert early["book_cma"] == {"written": "book_cma.json"}
    assert early["guards"] == {
        "ACME:naked": "no thesis file; no bear case: no DCF run on file; no thesis date on file"
    }
    assert json.loads((tmp_path / "book_cma.json").read_text())["as_of"] == "2026-11-30"
    tracker_up["up"] = True
    later = daily(dt.datetime(2026, 11, 30, 9, 20))
    first_done = [
        "book_cma",
        "dcf",
        "fit",
        "guards",
        "ratios",
        "release_reread",
        "risk",
        "routes",
        "scale",
        "sections",
    ]
    assert later["done_earlier"] == first_done and "risk" not in later
    assert later["decisions"]["recorded"] == 1
    assert daily(dt.datetime(2026, 11, 30, 13, 20)) == {
        "done_earlier": [
            "book_cma",
            "dcf",
            "decisions",
            "fit",
            "guards",
            "ratios",
            "release_reread",
            "risk",
            "routes",
            "scale",
            "sections",
        ]
    }
    assert calls == [
        "risk:2026-11-30",
        "cma:2026-11-30",
        "vol",
        "decisions:http://127.0.0.1:8000",
        "decisions:http://127.0.0.1:8000",
    ]

    def broken(store: KernelStore, source: object, *, today: dt.date) -> dict[str, Any]:
        raise ZeroDivisionError("feed down")

    monkeypatch.setattr(risk, "sync", broken)
    tomorrow = daily(dt.datetime(2026, 12, 1, 1, 20))
    assert str(tomorrow["risk"]).startswith("failed: ZeroDivisionError")
    runs = store.runs(loop.DAILY)
    duties = ["fit", "sections", "release_reread", "scale", "ratios", "guards", "routes", "dcf"]
    assert [json.loads(r["detail_json"])["done"] for r in runs] == [
        ["risk", "book_cma", *duties],
        ["decisions"],
        ["book_cma", "decisions", *duties],
    ]
    assert [r["status"] for r in runs] == ["partial", "ok", "partial"]

    def unreachable(store: KernelStore, source: object, *, today: dt.date) -> dict[str, Any]:
        calls.append(f"risk-down:{today}")  # every fetch failed: nothing stored
        return {"status": "partial", "rows": 0, "facts": 0, "failed": ["price:SPY:Timeout"]}

    monkeypatch.setattr(risk, "sync", unreachable)
    assert "risk" not in daily(dt.datetime(2026, 12, 2, 1, 20))["done_earlier"]
    monkeypatch.setattr(risk, "sync", synced)
    retried = daily(dt.datetime(2026, 12, 2, 5, 20))  # the next 4-hour pass tries again
    assert retried["risk"]["status"] == "ok" and "risk" not in retried["done_earlier"]
    assert "risk" in daily(dt.datetime(2026, 12, 2, 9, 20))["done_earlier"]
    assert [c for c in calls if c.startswith("risk")][-2:] == [
        "risk-down:2026-12-02",
        "risk:2026-12-02",
    ]
    store.close()


def test_the_loop_runs_the_daily_duties(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    result = loop.run_once(
        store,
        tmp_path / "k.db",
        since="2026-06-30",
        writer=None,
        model=None,
        now=lambda: dt.datetime(2026, 11, 30, 12, 0),
        sec=False,
        root=tmp_path,
    )
    routes = result["daily"].pop("routes")
    assert {change["purpose"] for change in routes} == set(harness.ROUTES)
    assert result["daily"] == {  # no tracker or network
        "done_earlier": [],
        "fit": {"stored": []},
        "scale": {"marked": [], "already_decided": 0},
        "sections": {},
        "release_reread": {
            "reader": extract.reader_version(),
            "complete": True,
            "read": {},
            "failed": {},
        },
        "ratios": {"derived": 0, "failed": {}},
        "guards": {},
        "dcf": {"rebuilt": {}, "needs_review": {}, "current": 0},
    }
    assert loop.done_today(store, dt.date(2026, 11, 30)) == {
        "fit",
        "scale",
        "sections",
        "release_reread",
        "ratios",
        "guards",
        "routes",
        "dcf",
    }
    store.close()


def test_daily_reread_resumes_after_budget_and_records_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel import scale

    store = KernelStore.create(tmp_path / "k.db")
    store.set_portfolio(["AAA", "BBB", "CCC", "DDD"])
    for ticker in ("AAA", "BBB", "CCC", "DDD"):
        kept = acquire.store_bytes(
            store, ticker=ticker, source="issuer", kind="ir_press_release",
            url=f"https://example.com/{ticker}.htm", content=b"<html>Results</html>",
            period_end="2026-09-30",
        )  # fmt: skip
        assert kept.document_id is not None
        if ticker != "DDD":
            extract.document(store, kept.document_id)
    store.commit()
    version = ["v1"]
    clock = [0.0]
    calls: list[str] = []
    held = [{"action": "replace", "reason": "structured figure supports only the old value"}]

    def repair(
        store: KernelStore, ticker: str, *, apply: bool, releases_only: bool
    ) -> dict[str, Any]:
        assert apply and releases_only
        calls.append(ticker)
        if ticker == "BBB" and version[0] == "v1":
            store.begin()
            store.ensure_issuer("ROLL")
            raise ValueError("bad release")
        if ticker == "AAA" and version[0] == "v1":
            clock[0] += 300
        return {"counts": {"add": 1}, "held": held, "tables": 0, "unread": []}

    def scaled(*_: object) -> dict[str, Any]:
        calls.append("scale")
        return {}

    def rated(*_: object) -> dict[str, Any]:
        calls.append("ratios")
        return {"failed": {}}

    monkeypatch.setattr(loop.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(extract, "reader_version", lambda: version[0])
    monkeypatch.setattr(extract, "repair_facts", repair)
    monkeypatch.setattr(scale, "scan", scaled)
    monkeypatch.setattr(loop, "core_ratios", rated)

    def daily(day: int = 30) -> dict[str, Any]:
        return loop.daily(
            store, now=lambda: dt.datetime(2026, 11, day), tracker=None, risk_source=None,
            root=tmp_path,
        )  # fmt: skip

    first = daily()
    assert first["release_reread"]["complete"] is False and calls == ["AAA"]
    assert not {"release_reread", "scale", "ratios"} & loop.done_today(store, dt.date(2026, 11, 30))
    second = daily()
    assert second["release_reread"]["complete"] is True
    assert second["release_reread"]["failed"] == {"BBB": "failed: ValueError: bad release"}
    assert calls == ["AAA", "BBB", "CCC", "scale", "ratios"]
    assert store.issuer_id("ROLL") is None
    assert "release_reread" not in daily() and len(calls) == 5
    runs = store.runs("release_reread")
    assert [row["status"] for row in runs] == ["ok", "failed", "ok"]
    notes = [json.loads(row["detail_json"]) for row in runs]
    assert [(note["ticker"], note["reader"]) for note in notes] == [
        ("AAA", "v1+0"),
        ("BBB", "v1+0"),
        ("CCC", "v1+0"),
    ]
    assert notes[0]["counts"] == {"add": 1} and notes[0]["held"] == held
    assert notes[1]["counts"] == {} and notes[1]["held"] == []

    version[0] = "v2"
    assert daily()["release_reread"]["reader"] == "v2"
    assert calls[5:] == ["AAA", "BBB", "CCC", "scale", "ratios"]
    assert "release_reread" not in daily()
    daily(29)  # a different local day, same successful reader
    assert calls[10:] == ["scale", "ratios"]
    assert len(store.runs("release_reread")) == 6

    for ticker in ("AAA", "BBB"):  # new SEC figures: the releases are checked against them once
        acquire.store_bytes(
            store, ticker=ticker, source="sec_edgar", kind="sec_companyfacts_snapshot",
            url=f"https://example.com/{ticker}.json", content=ticker.encode(), period_end=None,
        )  # fmt: skip
    store.set_portfolio(["AAA", "CCC", "DDD"])  # BBB is off the lists: no more work on it
    store.commit()
    daily(28)
    assert calls[12:] == ["AAA", "scale", "ratios"]
    store.close()


@pytest.mark.parametrize(
    ("readouts", "commitments", "status"),
    [
        ({"AAA": "saved", "BBB": "reused"}, "extracted", "ok"),
        ({"AAA": "failed", "BBB": "reused"}, "reused", "partial"),
        ({"AAA": "refused", "BBB": "saved"}, "no_source", "partial"),
        ({"AAA": "saved", "BBB": "saved"}, "parse_failed", "partial"),
        ({"AAA": "failed", "BBB": "refused"}, "no_source", "failed"),  # nothing finished
        ({"AAA": "failed", "BBB": "refused"}, "reused", "failed"),  # old claims are no progress
        ({"AAA": "no_source", "BBB": "refused_unchanged"}, "no_source", "ok"),
    ],
)
def test_one_failed_item_does_not_fail_the_whole_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    readouts: dict[str, str],
    commitments: str,
    status: str,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.set_portfolio(list(readouts))
    store.commit()

    def due(store: KernelStore, ticker: str, since: str) -> list[str]:
        return ["2026-09-30"]

    def written(store: KernelStore, ticker: str, end: str, *_: Any, **__: Any) -> Any:
        if readouts[ticker] == "failed":
            raise ValueError("one issuer's fault")
        return loop.ReadoutResult(ticker, end, readouts[ticker])

    def claims(*_: Any, **__: Any) -> dict[str, Any]:
        return {"status": commitments}

    def no_brief(*_: Any, **__: Any) -> dict[str, Any]:
        return {"status": "not_due"}

    monkeypatch.setattr(loop, "due_periods", due)
    monkeypatch.setattr(loop, "write_readout", written)
    monkeypatch.setattr(loop, "_commitments", claims)
    monkeypatch.setattr(loop, "prebrief_step", no_brief)
    result = loop.run_once(
        store, tmp_path / "k.db", since="2026-06-30", writer=lambda p, t: "", model=None,
        now=lambda: dt.datetime(2026, 11, 30, 12, 0), sec=False, root=tmp_path,
    )  # fmt: skip
    last = store.last_run("earnings_loop")
    assert result["status"] == status and last is not None and last["status"] == status
    store.close()


@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("partial", 1), ("failed", 1)])
def test_the_loop_command_exits_1_unless_every_item_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, code: int
) -> None:
    def passed(*_: Any, **__: Any) -> dict[str, Any]:
        return {"status": status}

    monkeypatch.setattr(loop, "run_once", passed)
    asked = ["loop", "--db", str(tmp_path / "k.db"), "--since", "2026-06-30", "--no-llm"]
    assert cli.main([*asked, "--no-sec", "--no-tracker"]) == code


def test_a_one_name_refresh_skips_the_roster_scan_and_the_daily_duties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    _portfolio(store)
    walked: list[str] = []

    def readouts_due(store: KernelStore, ticker: str, since: str) -> list[str]:
        walked.append(ticker)
        return []

    def crash(*args: Any, **kwargs: Any) -> list[str]:
        raise RuntimeError("the roster is not read for a one-name refresh")

    monkeypatch.setattr(loop, "covered", crash)
    monkeypatch.setattr(loop, "due_periods", readouts_due)
    result = loop.run_once(
        store,
        tmp_path / "k.db",
        since="2026-06-30",
        writer=None,
        model=None,
        now=lambda: dt.datetime(2026, 11, 30, 12, 0),
        sec=False,
        root=tmp_path,
        only=["acme"],
    )
    assert walked == ["ACME"] and result["status"] == "ok"
    assert result["daily"] == "skipped: one-name refresh"
    assert loop.done_today(store, dt.date(2026, 11, 30)) == set()
    store.close()


def test_a_52_week_quarter_end_stands_for_the_calendar_end(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer = store.ensure_issuer("ACME")
    store.insert_rows(
        "metrics",
        [{"key": "fin:revenue", "issuer_id": issuer, "family": "financial", "label": "r"}],
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": issuer,
                "metric_key": "fin:revenue",
                "period_end": end,
                "period_type": "Q3",
                "dims_json": "{}",
                "value": 1.0,
                "unit": "USD",
                "kind": "reported",
                "status": "admitted",
            }
            for end in ("2026-09-27", "2026-09-27", "2026-09-30", "2026-06-28", "2025-09-28")
        ],
    )
    store.commit()
    assert facts.fact_end(store, issuer, "2026-09-30") == "2026-09-27"  # most facts win
    assert facts.fact_end(store, issuer, "2026-06-30") == "2026-06-28"
    assert facts.fact_end(store, issuer, "2025-09-30") == "2025-09-28"
    assert facts.fact_end(store, issuer, "2025-12-31") == "2025-12-31"  # nothing near: unchanged
    store.close()


def test_a_second_pass_skips_while_one_is_running(tmp_path: Path) -> None:
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    store.begin()
    now = dt.datetime.now(dt.UTC)
    for hours in (8, 1):  # an old killed pass, then a live one
        store.insert_one(
            "runs",
            {
                "job": "earnings_loop",
                "started_at": (now - dt.timedelta(hours=hours)).isoformat(timespec="seconds"),
                "status": "running",
            },
        )
    store.commit()
    skipped = loop.run_once(store, db, since="2026-06-30", writer=None, model=None, sec=False)
    assert skipped["status"] == "skipped" and "still running" in skipped["reason"]
    assert len(store.runs("earnings_loop")) == 2
    store.close()


def test_revision_drops_a_figure_whose_table_has_no_scale(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "rev.db")
    store.begin()
    iid = store.ensure_issuer("ACME")
    store.insert_rows("documents", [{"id": 1, "issuer_id": iid, "kind": "sec_earnings_filing"}])
    cells = [
        {"label": "Diluted shares", "raw": "232,216", "value": 232216.0, "scale": 1.0},
        {"label": "Revenue", "raw": "439,370", "value": 439370.0, "scale": 1000.0},
        {"label": "Margin", "raw": "25%", "value": 25.0, "scale": 1.0, "percent": True},
    ]
    table = {"id": 99, "document_id": 1, "kind": "table", "locator_json": "{}", "text": "t"}
    store.insert_rows("passages", [table | {"cells_json": json.dumps(cells)}])
    store.commit()

    def asked(figure: str) -> str:
        said = f"It shows {figure} [p:99]."
        failed = artifacts.GateFailure(figure, said, "figure_not_in_cited_source")
        return loop.revision("body", [failed], "orig", store=store)

    assert "Leave these figures out: 232.2 million" in asked("232.2 million")
    # no such digits, a scale on file, no scale word, a percent row
    for other in ("240.2 million", "439.4 billion", "232.2", "25 million"):
        assert "Leave these figures out" not in asked(other)
    store.close()


def test_a_year_in_a_table_is_not_the_digits_of_a_scaled_figure(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "rev.db")
    store.begin()
    iid = store.ensure_issuer("ACME")
    store.insert_rows("documents", [{"id": 1, "issuer_id": iid, "kind": "sec_earnings_filing"}])
    year = {"label": "Fiscal year", "raw": "2026", "value": 2026.0, "scale": 1.0}
    count = {"label": "Stores", "raw": "2,026", "value": 2026.0, "scale": 1.0}
    part = {"label": "Yield", "raw": "2026.4", "value": 2026.4, "scale": 1.0}
    money = {"label": "Revenue", "raw": "$2026", "value": 2026.0, "scale": 1.0}
    tenth = {"label": "Revenue", "raw": "2010.0", "value": 2010.0, "scale": 1.0}
    table = {"document_id": 1, "kind": "table", "locator_json": "{}", "text": "t"}
    store.insert_rows("passages", [
        table | {"id": n, "cells_json": json.dumps(cells)}
        for n, cells in (
            (97, [year]), (98, [year, count]), (99, [part]), (100, [money]), (101, [tenth])
        )
    ])  # fmt: skip
    store.commit()

    def asked(figure: str, pid: int) -> str:
        said = f"It shows {figure} [p:{pid}]."
        failed = artifacts.GateFailure(figure, said, "figure_not_in_cited_source")
        return loop.revision("body", [failed], "orig", store=store)

    for figure in ("$2.0 billion", "$2.0 million"):
        assert "Leave these figures out" not in asked(figure, 97)
        for pid in (98, 99, 100, 101):  # a comma, a "$" or a decimal is a figure, not a date
            assert f"Leave these figures out: {figure}" in asked(figure, pid)
    store.close()


def test_revision_includes_table_cell_ambiguous_row_labels(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "rev.db")
    store.begin()
    iid = store.ensure_issuer("ACME")
    store.insert_rows("documents", [{"id": 1, "issuer_id": iid, "kind": "sec_earnings_filing"}])
    cells = [
        {"label": "Weighted average shares — basic", "value": 65253.0, "scale": 1000.0},
        {"label": "Weighted average shares — diluted", "value": 65253.0, "scale": 1000.0},
    ]
    store.insert_rows(
        "passages",
        [
            {
                "id": 99,
                "document_id": 1,
                "kind": "table",
                "locator_json": "{}",
                "text": "shares table",
                "cells_json": json.dumps(cells),
            }
        ],
    )
    store.commit()
    failures = [
        artifacts.GateFailure(
            "65,253",
            "Diluted shares were 65,253 [p:99].",
            "table_cell_ambiguous",
        )
    ]
    prompt = loop.revision("body", failures, "orig", store=store)
    assert "table_cell_ambiguous" in prompt
    assert "Weighted average shares — basic" in prompt
    assert "Weighted average shares — diluted" in prompt
    store.close()


def test_accounting_breaks_propagate_across_calc_thesis_loop_ask_and_skills(
    tmp_path: Path,
) -> None:
    """M-47 eval gate: admitted basis:break / segment:break surfaces in calc excerpt (keeping
    dims_json='{}'), thesis Verdict.note (keeping reported verdict), loop.evidence(), ask.bundle(),
    and writer skills."""
    from kernel import ask, calc, segments, thesis

    eval_spec = json.loads(
        (Path(__file__).resolve().parents[1] / "evals" / "accounting_breaks.json").read_text(
            "utf-8"
        )
    )
    for skill_name in eval_spec["skills"]:
        text = " ".join(loop.skill(skill_name).split())
        for case in eval_spec["cases"]:
            assert case["required_skill_phrase"] in text

    store = KernelStore.create(tmp_path / "m47.db")
    store.begin()
    iid = store.ensure_issuer("UBER")
    store.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "calc:revenue_yoy", "family": "financial", "label": "revenue YoY"},
            *segments.METRIC_ROWS,
        ]
    )
    for end, pt, val in (
        ("2025-09-30", "Q3", 10_000.0),
        ("2026-09-30", "Q3", 10_500.0),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": end,
                "period_type": pt,
                "dims_json": "{}",
                "value": val,
                "unit": "USD",
                "currency": "USD",
                "basis": "GAAP",
                "kind": "reported",
                "status": "admitted",
                "captured_at": "t",
            },
        )
    store.commit()
    # Unchanged quarter with no breaks omits accounting_breaks key cleanly.
    clean_ev = loop.evidence(store, "UBER", "2026-09-30", unpriced=True)
    assert "accounting_breaks" not in clean_ev

    # Admit a basis:break overlapping (2025-09-30, 2026-09-30].
    case = eval_spec["cases"][0]
    store.begin()
    store.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": case["break_type"],
            "period_end": case["period_end"],
            "period_type": None,
            "dims_json": json.dumps(
                {
                    "metric": case["metric"],
                    "first_period": case["period_end"],
                    "kind": "accounting_basis",
                }
            ),
            "value": None,
            "text_value": case["summary"],
            "kind": "reported",
            "status": "admitted",
            "captured_at": "t",
        },
    )
    store.commit()

    # 1. calc.derive keeps dims_json="{}" and writes break warning to excerpt
    got = calc.derive(store, "UBER", "revenue_yoy@1", "2026-09-30", "Q3")
    assert not isinstance(got, calc.Failure)
    fid, _ = got
    row = store.conn.execute("SELECT dims_json, excerpt FROM facts WHERE id = ?", (fid,)).fetchone()
    assert row["dims_json"] == "{}"
    assert row["excerpt"] and "basis break (2026-09-30)" in row["excerpt"]

    # 2. thesis.judge keeps reported verdict and notes the break
    rule = thesis.Rule(
        rule_id="rev_growth_min",
        kpi_name="Revenue YoY",
        comparator="lt",
        threshold=10.0,
        unit="percent",
        consecutive_periods=1,
        narrative="Revenue YoY below 10%",
        soft=False,
    )
    verdict = thesis.judge(store, "UBER", rule, "2026-09-30", {"calc": "revenue_yoy@1"})
    assert verdict.status == "broken"
    assert verdict.note is not None and "basis break (2026-09-30)" in verdict.note

    # 3. loop.evidence and ask.bundle surface accounting_breaks
    ev = loop.evidence(store, "UBER", "2026-09-30", unpriced=True)
    assert len(ev["accounting_breaks"]) == 1
    assert ev["accounting_breaks"][0]["type"] == "basis:break"
    ask_ev = ask.bundle(store, "UBER", "Why did revenue slow?", "2026-09-30")
    assert len(ask_ev["accounting_breaks"]) == 1
    store.close()


def test_prompt_orders_structured_evidence_before_passages_and_revision_leads_with_failures() -> (
    None
):
    bundle: dict[str, Any] = {
        "ticker": "ACME",
        "period_end": "2026-09-30",
        "passages": [{"cite": "[p:1]", "text": "x" * 2000}],
        "later_announcements": [{"cite": "[p:2]", "event_date": "2026-11-01", "text": "y" * 500}],
        "facts": [{"cite": "[f:1]", "value": 100.0}],
        "rules": [{"cite": "[t:r1]", "verdict": "met"}],
        "case": [{"cite": "[t:case]", "verdict": "intact"}],
        "valuation": [{"cite": "[s:1]", "metric": "price", "value": 50.0}],
        "sources": [{"kind": "sec_earnings_filing"}],
        "thesis_sha256": "abc",
    }
    notes = [{"cite": "[p:9]", "text": "deck note"}]
    built = loop.prompt(bundle, notes)
    evidence_json = built.split("<evidence>\n", 1)[1].split("\n</evidence>", 1)[0]
    # Compact JSON (no indent=1 newlines) and high-value structured keys precede passages.
    assert "\n" not in evidence_json
    for key in ('"valuation":', '"rules":', '"case":', '"facts":', '"deck_notes":'):
        assert evidence_json.index(key) < evidence_json.index('"passages":'), key
    # Revision places failures and <first_body> ahead of the original prompt.
    failed = [artifacts.GateFailure("$5 million", "Revenue was $5 million.", "uncited_figure")]
    rev = loop.revision("FIRST DRAFT", failed, built)
    assert rev.index("Your first body was refused by the gate:") < rev.index("<skill>")
    assert rev.index("<first_body>\nFIRST DRAFT\n</first_body>") < rev.index("<evidence>")


def test_revision_unscaled_hint_covers_document_text_passages(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "rev_text.db")
    store.begin()
    iid = store.ensure_issuer("ACME")
    store.insert_rows("documents", [{"id": 1, "issuer_id": iid, "kind": "sec_earnings_filing"}])
    store.insert_rows(
        "passages",
        [
            {
                "id": 42,
                "document_id": 1,
                "kind": "document_text",
                "locator_json": "{}",
                "text": "Cash balance 2,751.06 at quarter end.",
            }
        ],
    )
    store.commit()
    failed = artifacts.GateFailure(
        "2,751.06 billion",
        "Cash balance was NT$2,751.06 billion [p:42].",
        "figure_not_in_cited_source",
    )
    asked = loop.revision("body", [failed], "orig", store=store)
    assert "Leave these figures out: 2,751.06 billion" in asked
    store.close()


def test_shared_compact_json_used_across_prompt_builders_and_modeleval_task_chars() -> None:
    from kernel import lenses, modeleval, prebrief, research

    assert modeleval.TASK_CHARS == 80_000

    pre = prebrief.prompt(
        {
            "standing_guidance": [{"cite": "[f:1]", "quote": "x" * 500}],
            "call_tone": [{"period_end": "2026-09-30", "passages": []}],
            "valuation": {"price": {"value": 100.0}},
            "consensus": [{"measure": "eps", "value": 2.0}],
            "ticker": "ACME",
        }
    )
    pre_json = pre.split("<evidence>\n", 1)[1].split("\n</evidence>", 1)[0]
    assert "\n" not in pre_json
    assert pre_json.index('"valuation":') < pre_json.index('"standing_guidance":')
    assert pre_json.index('"consensus":') < pre_json.index('"call_tone":')

    res = research.prompt(
        {
            "sections": [{"cite": "[p:1]", "text": "y" * 500}],
            "call_qa": [{"cite": "[p:2]", "text": "z" * 500}],
            "valuation": {"price": {"value": 100.0}},
            "financials": [{"cite": "[f:1]", "value": 10.0}],
            "ticker": "ACME",
        }
    )
    res_json = res.split("<evidence>\n", 1)[1].split("\n</evidence>", 1)[0]
    assert "\n" not in res_json
    assert res_json.index('"valuation":') < res_json.index('"sections":')
    assert res_json.index('"financials":') < res_json.index('"call_qa":')

    lens_p = lenses.prompt(
        "bear_case",
        {
            "passages": [{"cite": "[p:1]", "text": "w" * 500}],
            "valuation": {"price": {"value": 100.0}},
            "ticker": "ACME",
        },
    )
    lens_json = lens_p.split("<evidence>\n", 1)[1].split("\n</evidence>", 1)[0]
    assert "\n" not in lens_json
    assert lens_json.index('"valuation":') < lens_json.index('"passages":')


def test_commitments_step_is_skipped_when_protected_window_opens_mid_pass(
    tmp_path: Path,
) -> None:
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    _portfolio(store)
    store.begin()
    release = acquire.store_bytes(
        store,
        ticker="ACME",
        source="ir_doc",
        kind="ir_transcript",
        url="https://ir.acme.example/call.txt",
        content=b"Acme call.\n\nJane Roe, CFO\n\nWe expect steady demand.\n",
        period_end="2026-09-30",
    )
    assert release.document_id is not None
    extract.document(store, release.document_id)
    store.commit()
    # Clock starts at 03:54 PT (open for commitments) and advances into 04:00 PT before readout.
    ticks = iter(
        [
            dt.datetime(2026, 11, 2, 3, 54, tzinfo=loop.PT),  # commitments check
            dt.datetime(2026, 11, 2, 4, 0, tzinfo=loop.PT),  # readout check
            dt.datetime(2026, 11, 2, 4, 1, tzinfo=loop.PT),  # prebrief check
            dt.datetime(2026, 11, 2, 4, 2, tzinfo=loop.PT),  # daily
        ]
    )
    calls: list[str] = []

    def writer(asked: str, ticker: str) -> str:
        calls.append(ticker)
        return "[]" if "<passages>" in asked else "Steady quarter."

    res = loop.run_once(
        store,
        db,
        since="2026-06-30",
        writer=writer,
        model="fake",
        now=lambda: next(ticks, dt.datetime(2026, 11, 2, 4, 5, tzinfo=loop.PT)),
        sec=False,
        root=tmp_path,
    )
    assert len(calls) == 1
    assert res["commitments"][0]["status"] == "extracted"
    assert res["readouts"][0]["status"] == "skipped_protected"
    store.close()


def test_mid_flight_protected_window_between_draft_and_revision_skips_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from kernel import lens_cli

    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    _portfolio(store)
    store.begin()
    release = acquire.store_bytes(
        store,
        ticker="ACME",
        source="ir_doc",
        kind="ir_transcript",
        url="https://ir.acme.example/call.txt",
        content=b"Acme call.\n\nJane Roe, CFO\n\nWe expect steady demand.\n",
        period_end="2026-09-30",
    )
    assert release.document_id is not None
    extract.document(store, release.document_id)
    store.commit()

    # Pass 1: starts at 03:54 PT (open for commitments + draft #1, which fails gate), then clock
    # enters 03:56 PT before revision #1 -> llm.call() raises protected_window -> skipped_protected.
    clock = [dt.datetime(2026, 11, 2, 3, 54, tzinfo=loop.PT)]
    monkeypatch.setattr(loop, "_clock", lambda: clock[0])
    replies = iter(["Margin was 30%.", "Steady quarter."])

    def fake_complete(prompt: str, *, model: str) -> llm.Completion:
        if "<passages>" in prompt:
            return llm.Completion("[]", model)
        text = next(replies)
        clock[0] = dt.datetime(2026, 11, 2, 3, 56, tzinfo=loop.PT)  # window opens mid-flight
        return llm.Completion(text, model)

    monkeypatch.setattr(llm, "complete", fake_complete)
    writer = llm.writer(store, "post_earnings_readout")
    first = loop.run_once(
        store,
        db,
        since="2026-06-30",
        writer=writer,
        model=llm.MODEL,
        now=loop.now_pt,
        sec=False,
        root=tmp_path,
    )
    assert first["status"] == "ok"
    assert first["commitments"][0]["status"] == "extracted"
    assert first["readouts"][0]["status"] == "skipped_protected"

    # Pass 2: after the window closes (06:00 PT), the readout retries and saves cleanly.
    clock[0] = dt.datetime(2026, 11, 2, 6, 0, tzinfo=loop.PT)

    def clean_complete(prompt: str, *, model: str) -> llm.Completion:
        return llm.Completion("[]" if "<passages>" in prompt else "Steady quarter.", model)

    monkeypatch.setattr(llm, "complete", clean_complete)
    second = loop.run_once(
        store,
        db,
        since="2026-06-30",
        writer=writer,
        model=llm.MODEL,
        now=loop.now_pt,
        sec=False,
        root=tmp_path,
    )
    assert second["status"] == "ok" and second["readouts"][0]["status"] == "saved"
    store.close()

    # lens_cli.run() exits 4 (not 1) when protected_window triggers mid-flight.
    def open_entry(_args: object) -> bool:
        return False

    def blocked_dispatch(_s: object, _a: object, _t: object) -> tuple[object, bool]:
        raise llm.LLMError("protected_window", model=llm.MODEL)

    monkeypatch.setattr(lens_cli, "_blocked", open_entry)
    monkeypatch.setattr(lens_cli, "_dispatch", blocked_dispatch)
    assert cli.main(["lens", "bear_case", "--db", str(db), "--ticker", "ACME"]) == 4
    assert "protected LLM window" in capsys.readouterr().err


def test_loop_backfills_ungraded_decisions_and_tolerates_llm_errors(tmp_path: Path) -> None:
    from kernel import decisions

    db = tmp_path / "loop_decisions.db"
    store = KernelStore.create(db)
    try:
        dec_id = decisions.record(
            store,
            ticker="ACME",
            action="buy",
            decided_on="2026-11-01",
            note="Variant view on enterprise mix; wrong if NRR < 110%.",
        )

        def noon() -> dt.datetime:
            return dt.datetime(2026, 11, 2, 12, 0, tzinfo=loop.PT)

        def failing_grader(_p: str, _t: str) -> str:
            raise llm.LLMError("ollama_unavailable", transport=llm.OLLAMA_TRANSPORT)

        first = loop.run_once(
            store,
            db,
            since="2026-06-30",
            writer=None,
            model=None,
            decision_grader=failing_grader,
            now=noon,
            sec=False,
            root=tmp_path,
        )
        assert first["status"] == "ok"
        assert first["decisions_graded"] == {"status": "failed", "reason": "ollama_unavailable"}
        assert store.decisions(ids=[dec_id])[0]["clarity_score"] is None

        def ok_grader(_p: str, _t: str) -> str:
            return json.dumps(
                {
                    "scores": {"variant": 1.0, "falsifiability": 1.0, "coherence": 1.0},
                    "critique": "Clear falsifier.",
                }
            )

        second = loop.run_once(
            store,
            db,
            since="2026-06-30",
            writer=None,
            model=None,
            decision_grader=ok_grader,
            now=noon,
            sec=False,
            root=tmp_path,
        )
        assert second["status"] == "ok" and second["decisions_graded"]["graded"] == 1
        assert store.decisions(ids=[dec_id])[0]["clarity_score"] == 1.0
    finally:
        store.close()


def test_commitments_runs_before_write_readout_in_loop_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "dag.db"
    store = KernelStore.create(db)
    try:
        store.begin()
        issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
        store.insert_one(
            "documents",
            {
                "issuer_id": issuer_id,
                "kind": "earnings_release",
                "source": "ir",
                "period_end": "2026-09-30",
                "url": "https://example.test/q3",
                "sha256": "dag1",
                "bytes_status": "copied",
            },
        )
        store.commit()
        order: list[str] = []

        def fake_commitments(
            _store: KernelStore, ticker: str, period_end: str, _writer: Any, _model: Any
        ) -> dict[str, Any]:
            order.append(f"commitments:{ticker}:{period_end}")
            return {"ticker": ticker, "period_end": period_end, "status": "reused"}

        def fake_readout(
            _store: KernelStore,
            ticker: str,
            period_end: str,
            _writer: Any,
            *,
            model: Any = None,
            read_deck: Any = None,
        ) -> loop.ReadoutResult:
            order.append(f"readout:{ticker}:{period_end}")
            return loop.ReadoutResult(ticker, period_end, "reused")

        def fake_prebrief(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "skipped"}

        def fake_due(_s: KernelStore, _t: str, _since: str) -> list[str]:
            return ["2026-09-30"]

        monkeypatch.setattr(loop, "_commitments", fake_commitments)
        monkeypatch.setattr(loop, "write_readout", fake_readout)
        monkeypatch.setattr(loop, "prebrief_step", fake_prebrief)
        monkeypatch.setattr(loop, "due_periods", fake_due)

        def noon() -> dt.datetime:
            return dt.datetime(2026, 11, 2, 12, 0, tzinfo=loop.PT)

        out = loop.run_once(
            store,
            db,
            since="2026-06-30",
            writer=lambda _p, _t: "ok",
            model="test",
            now=noon,
            sec=False,
            root=tmp_path,
        )
        assert out["status"] == "ok"
        assert order == ["commitments:ACME:2026-09-30", "readout:ACME:2026-09-30"]
    finally:
        store.close()
