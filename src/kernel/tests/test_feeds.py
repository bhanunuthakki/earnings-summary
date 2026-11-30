"""Kernel feeds, offline: transcripts, insider filings, the disclosure sweep, restatements,
business factors and ETF look-through, on synthetic payloads shaped like the real sources."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import acquire, etf, extract, factors, insiders, issuers, reader, sweep, transcripts
from kernel.store import KernelStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _fake(monkeypatch: pytest.MonkeyPatch, pages: dict[str, bytes]) -> list[str]:
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        if url not in pages:
            raise acquire.requests.HTTPError("404")
        return pages[url]

    monkeypatch.setattr(acquire, "_get", get)
    return asked


ROIC = (
    b'<div data-cy="transcripts_call_message"><div data-transcript-avatar="true"><div>J</div></div>'
    b'<p data-transcript-speaker-name="true">Jane Roe</p><p>Revenue grew 12%.</p></div>'
    b'<div data-cy="transcripts_call_message"><p data-transcript-speaker-name="true">Bob Ray</p>'
    b"<p>How is demand?</p></div>"
)


def test_fiscal_quarters_are_named_for_the_year_they_end_in() -> None:
    assert transcripts.fiscal_quarter("2026-09-30", 12) == (2026, 3)
    assert transcripts.fiscal_quarter("2026-07-31", 1) == (2027, 2)  # Veeva Q2 FY2027
    assert transcripts.fiscal_quarter("2026-12-31", 6) == (2027, 2)


def test_aggregator_turns_drop_the_avatar() -> None:
    assert extract.html_turns(ROIC) == [
        ("Jane Roe", "Revenue grew 12%."),
        ("Bob Ray", "How is demand?"),
    ]


def test_wire_service_speaker_lines_start_turns() -> None:
    text = (
        "PRESENTATION\nJeff Su - Acme Company Limited - Director of Investor Relations\n"
        "Welcome to the call.\nOperator\nThe first question.\n"
        "Laura Chen - Citigroup - Analyst\nHow is demand?\n"
    )
    found = [(t.speaker, t.title) for t in extract.turns(text)]
    assert found == [
        (None, None),
        ("Jeff Su", "Director of Investor Relations, Acme Company Limited"),
        ("Operator", None),
        ("Laura Chen", "Analyst, Citigroup"),
    ]


def test_issuer_feed_wins_and_the_aggregator_is_only_a_fallback(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = transcripts.FEED_URL.format(host="ir.acme.example", year=2026)
    report = {
        "ReportYear": 2026,
        "ReportSubType": "Third Quarter",
        "Documents": [
            {
                "DocumentTitle": "Earnings Call Transcript",
                "DocumentPath": "https://ir.acme.example/t.txt",
            },
            {"DocumentTitle": "Press Release", "DocumentPath": "https://ir.acme.example/pr.pdf"},
        ],
    }
    asked = _fake(
        monkeypatch,
        {
            feed: json.dumps({"GetFinancialReportListResult": [report]}).encode(),
            "https://ir.acme.example/t.txt": b"Acme call.\n\nJane Roe, CFO\n\nWe had a good quarter.\n",
            transcripts.ROIC_URL.format(ticker="ZETA", year=2026, quarter=3): ROIC,
            transcripts.ROIC_URL.format(ticker="VEVA", year=2026, quarter=3): ROIC,
            # A page link must name a transcript; this one is prepared remarks only.
            "https://ir.veva.example/q3.htm": b'<a href="/files/Q3-26-Transcript-Remarks.txt">Q3</a>',
            "https://ir.veva.example/files/Q3-26-Transcript-Remarks.txt": b"Remarks only.\n",
        },
    )

    def profile(ticker: str) -> dict[str, str]:
        pages = {"ACME": {"q4_feed": "ir.acme.example"}}
        pages["VEVA"] = {"transcript_page": "https://ir.veva.example/q3.htm"}
        return pages.get(ticker, {})

    monkeypatch.setattr(issuers, "profile", profile)
    today = dt.date(2026, 11, 5)
    store.begin()
    got = transcripts.find(store, "ACME", "2026-09-30", today)
    assert (got.source, got.status) == ("q4_feed", "acquired")
    assert "https://ir.acme.example/pr.pdf" not in asked
    assert transcripts.find(store, "ACME", "2026-09-30", today).status == "have"
    zeta = transcripts.find(store, "ZETA", "2026-09-30", today)
    assert (zeta.source, zeta.status) == ("roic", "acquired")
    (doc,) = store.documents_by_id(list(zeta.document_ids))
    assert (doc["kind"], doc["source"]) == (transcripts.AGGREGATOR_KIND, transcripts.AGGREGATOR)
    assert [p["speaker"] for p in store.passages(document_id=int(doc["id"]))] == [
        "Jane Roe",
        "Bob Ray",
    ]
    # Prepared remarks alone: kept, and the aggregator still supplies the call.
    remarks = transcripts.find(store, "VEVA", "2026-09-30", today)
    assert (remarks.source, remarks.status, len(remarks.document_ids)) == ("roic", "acquired", 2)
    assert transcripts.find(store, "VEVA", "2026-09-30", today).status == "have"
    none = transcripts.find(store, "NADA", "2026-09-30", today)
    assert (none.status, none.reason) == ("failed", "fetch_failed:HTTPError")
    store.commit()


FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>0000000001</issuerCik></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Roe Jane</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isOfficer>1</isOfficer>
      <officerTitle>Chief Executive Officer</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <aff10b5One>0</aff10b5One>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-02</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>12.5</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>5000</value>
      </sharesOwnedFollowingTransaction></postTransactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership>
      </ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""


def test_form4_lines_become_cited_insider_trades(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    recent = {
        "accessionNumber": ["0000000001-26-000020", "0000000001-26-000010", "0000000009-26-000001"],
        "form": ["4", "8-K", "4"],
        "filingDate": ["2026-11-03", "2026-10-29", "2026-11-04"],
        "acceptanceDateTime": [
            "2026-11-03T21:00:00.000Z",
            "2026-10-29T20:05:00.000Z",
            "2026-11-04T21:00:00.000Z",
        ],
        "reportDate": ["2026-11-02", "2026-10-29", "2026-11-03"],
        "primaryDocument": ["xslF345X06/form4.xml", "a8k.htm", "xslF345X06/owner.xml"],
    }
    folder = acquire.SEC_ARCHIVE_URL.format(cik=1, folder="000000000126000020")
    asked = _fake(
        monkeypatch,
        {
            acquire.SEC_SUBMISSIONS_URL.format(cik="0000000001"): json.dumps(
                {"filings": {"recent": recent}}
            ).encode(),
            folder + "form4.xml": FORM4,
            # Acme as the reporting owner of another issuer's shares: not Acme's insiders.
            acquire.SEC_ARCHIVE_URL.format(cik=1, folder="000000000926000001")
            + "owner.xml": FORM4.replace(b"0000000001</issuerCik>", b"0000000009</issuerCik>"),
        },
    )
    store.begin()
    first = insiders.sync(store, "ACME", since="2026-10-01", cik="1")
    assert first == {"acquired": 1, "failed": 0, "other_issuer": 1}
    assert insiders.sync(store, "ACME", since="2026-10-01", cik="1") == {"acquired": 0, "failed": 0}
    store.commit()
    assert asked.count(folder + "form4.xml") == 1  # the raw XML, once
    seen = insiders.activity(store, "ACME", today=dt.date(2026, 11, 29))
    assert (seen["buys"], seen["bought_shares"], seen["sells"]) == (1, 1000.0, 0)
    (line,) = seen["lines"]
    assert (line["owner"], line["code"], line["price"], line["held_after"]) == (
        "Roe Jane",
        "P",
        "12.5",
        "5000",
    )
    assert seen["signals"] == [
        f"Roe Jane (Chief Executive Officer) bought in the open market on 2026-11-02 {line['cite']}"
    ]


def _concept(filings: list[tuple[str, float]], form: str = "10-Q") -> dict[str, Any]:
    return {"units": {"USD": [{"form": form, "filed": f, "accn": f, "val": v} for f, v in filings]}}


def test_sweep_finds_a_relabeled_tag_a_stopped_tag_and_changed_items() -> None:
    dates = [f"2025-{m:02d}-01" for m in range(1, 11)]
    payload = {
        "facts": {
            "us-gaap": {
                "Revenues": _concept([(d, 100.0) for d in dates[:7]]),
                "RevenueFromContractWithCustomer": _concept([(d, 105.0) for d in dates[7:]]),
                "Steady": _concept([(d, 1.0) for d in dates]),
            },
            "ifrs-full": {"OldMetric": _concept([(d, 5.0) for d in dates[:8]])},
        }
    }
    found = {f["tag"]: f for f in sweep.lifecycle(payload)}
    assert sorted(found) == ["ifrs-full:OldMetric", "us-gaap:Revenues"]
    assert found["us-gaap:Revenues"]["successor"] == "us-gaap:RevenueFromContractWithCustomer"
    assert found["ifrs-full:OldMetric"]["successor"] is None

    base = " ".join(f"w{i}" for i in range(400))
    prior = {
        "Part I Item 1A": (base, 1),
        "Part I Item 7": ("Revenue was 100 in 2025. " + base, 2),
        "Part II Item 8": (base, 5),
        "Part I Item 9": ("Old text that is long enough to count here.", 6),
    }
    current = {
        "Part I Item 1A": (base + " " + " ".join(f"n{i}" for i in range(300)), 3),
        "Part I Item 7": ("Revenue was 120 in 2026. " + base, 7),  # new figures only
        "Part II Item 8": (
            " ".join(f"n{i}" for i in range(400)),
            8,
        ),  # statements: facts cover them
        "Part I Item 1C": ("x", 4),
    }
    changed = {(kind, pid) for kind, _, pid in sweep.items(current, prior)}
    assert changed == {("item_reworded", 3), ("item_added", 4), ("item_removed", 6)}

    rows = [
        {"id": 1, "speaker": "Operator", "locator_json": "{}"},
        {"id": 2, "speaker": "Jane Roe", "locator_json": "{}"},
        {"id": 3, "speaker": "Ann Lee", "locator_json": "{}"},
    ]
    assert sweep.executives(rows) == {"Jane Roe": 2, "Ann Lee": 3}


def test_a_later_snapshot_value_that_differs_is_a_restatement_on_today(
    store: KernelStore, tmp_path: Path
) -> None:
    def entry(val: float, filed: str) -> dict[str, Any]:
        return {
            "start": "2025-07-01",
            "end": "2025-09-30",
            "val": val,
            "form": "10-Q",
            "filed": filed,
            "accn": filed,
        }

    payload = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 400,
                                "form": "10-K",
                                "filed": "2026-02-01",
                                "accn": "a",
                                "fp": "FY",
                            },
                            entry(100, "2025-10-30"),
                            entry(98, "2026-10-30"),
                        ]
                    }
                }
            }
        }
    }
    store.begin()
    got = acquire.store_bytes(
        store,
        ticker="ACME",
        source="sec_xbrl",
        kind="sec_companyfacts_snapshot",
        url="https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json",
        content=json.dumps(payload).encode(),
        period_end=None,
    )
    assert got.document_id is not None
    extract.document(store, got.document_id)
    store.commit()
    (row,) = store.restatements()
    assert (row["ticker"], row["metric_key"], row["old_value"], row["value"], row["filed"]) == (
        "ACME",
        "fin:revenue",
        100.0,
        98.0,
        "2026-10-30",
    )
    page = reader.today(store, "2026-06-30", tmp_path)
    assert f"/s/f{row['old_id']}" in page and "2026-10-30" in page
    split = {"old_value": 6.85, "value": 1.37, "metric_key": "fin:eps_diluted"}
    assert reader.split_adjusted(cast(sqlite3.Row, split))  # a 5-for-1 split is not a restatement
    assert not reader.split_adjusted(cast(sqlite3.Row, {**split, "metric_key": "fin:revenue"}))


def _weights(store: KernelStore, weights: dict[str, float]) -> None:
    store.add_series(
        [
            {
                "series_key": f"weight:{t}",
                "ticker": "BOOK",
                "kind": "weight",
                "observed_on": "2026-11-01",
                "period_end": None,
                "value": w,
                "unit": "fraction",
                "currency": None,
                "publisher": "tracker",
                "detail_json": None,
                "captured_at": "2026-11-01T00:00:00+00:00",
                "supersedes_id": None,
            }
            for t, w in weights.items()
        ]
    )


def test_factor_loadings_owner_edits_and_the_book_vector(
    store: KernelStore, tmp_path: Path
) -> None:
    assert factors.parse(
        'ok [{"factor": "digital ad spend", "loading": 0.8, "rationale": "ads"},'
        ' {"factor": "made up", "loading": 0.5}, {"factor": "rates/duration", "loading": 2}]'
    ) == [{"factor": "digital ad spend", "loading": 0.8, "rationale": "ads"}]
    store.ensure_issuer("ACME")
    prompts: list[str] = []

    def writer(prompt: str) -> str:
        prompts.append(prompt)
        return '[{"factor": "digital ad spend", "loading": 0.8, "rationale": "ads"}, {"factor": "rates/duration", "loading": 0.2}]'

    assert factors.refresh(store, "ACME", writer, root=tmp_path)["status"] == "saved"
    assert factors.refresh(store, "ACME", writer, root=tmp_path)["status"] == "reused"
    assert len(prompts) == 1
    factors.edit(store, "ACME", "rates/duration", 0.5, "owner view")
    held = factors.current(store, "ACME")
    assert {f: (r["value"], r["publisher"]) for f, r in held.items()} == {
        "digital ad spend": (0.8, factors.PUBLISHER),
        "rates/duration": (0.5, "owner"),
    }
    _weights(store, {"ACME": 0.5, "ZETA": 0.25})
    book = factors.book_vector(store)
    assert book["vector"] == {
        "digital ad spend": pytest.approx(0.4),
        "rates/duration": pytest.approx(0.25),
    }
    assert (book["status"], book["covered_weight"]) == ("partial", 0.5)


def test_etf_overlap_marks_a_partial_snapshot(store: KernelStore) -> None:
    _weights(store, {"ACME": 0.1, "VWO": 0.2})
    rows = [
        ("ACME", 0.05, "BR"),
        ("ZETA", 0.30, "IN"),
    ]
    store.add_series(
        [
            {
                "series_key": f"holding:VWO:{t}",
                "ticker": "VWO",
                "kind": "weight",
                "observed_on": "2026-05-31",
                "period_end": "2026-05-31",
                "value": w,
                "unit": "fraction",
                "currency": None,
                "publisher": "issuer:vanguard",
                "detail_json": json.dumps({"constituent_ticker": t, "country": c}),
                "captured_at": "2026-06-01T00:00:00+00:00",
                "supersedes_id": None,
            }
            for t, w, c in rows
        ]
    )
    got = etf.overlap(store, "VWO")
    assert (got["status"], got["matched_weight"], got["as_of"]) == ("partial", 0.05, "2026-05-31")
    assert [s["ticker"] for s in got["shared"]] == ["ACME"]
    assert etf.overlap(store, "AVUV")["status"] == "no_holdings"


def _turn(pid: int, speaker: str, text: str, role: str | None = None) -> dict[str, Any]:
    locator = json.dumps({"speaker_role": role} if role else {})
    return {"id": pid, "speaker": speaker, "text": text, "locator_json": locator}


def test_call_checks_find_analysts_answers_and_kpi_mentions() -> None:
    call = [
        _turn(1, "Operator", "Welcome. Our first question comes from Bob Ray with Firm A."),
        _turn(2, "Jane Roe", "Revenue grew; take rate held at 3%."),
        _turn(3, "Ann Lee", "Thanks, Jane."),
        _turn(4, "Bob Ray", "How is demand?"),
        _turn(5, "Jane Roe", "Demand is strong."),
        _turn(6, "Ann Lee", "Margins are steady."),
        _turn(7, "Operator", "Next question comes from Cy Dee with Firm B."),
        _turn(8, "Cy Dee", "Thanks. On costs?"),
        _turn(9, "Jane Roe", "Costs fell."),
        _turn(10, "Ann Lee", "Opex is flat."),
        _turn(11, "Cy Dee", "And capex?"),
        _turn(12, "Jane Roe", "Capex rose."),
    ]
    assert sweep.analysts(call) == {"Bob Ray": 4, "Cy Dee": 8}
    assert sweep.answers(call) == {  # executives: two or more answer turns, the top four
        "Jane Roe": ("Demand is strong. Costs fell. Capex rose.", 5),
        "Ann Lee": ("Margins are steady. Opex is flat.", 6),
    }
    titled = [
        _turn(1, "Kim Su", "Question?", "analyst"),
        _turn(2, "Jane Roe", "Answer.", "management"),
    ]
    assert sweep.analysts(titled) == {"Kim Su": 1}

    assert sweep.kpi_phrases("GMV; take rate (net); Revenue [legacy 9]") == ["GMV", "take rate"]
    assert sweep.mention(call, ["take rate"]) == 2
    assert sweep.mention(call, ["GMV"]) is None


def test_guidance_cadence_outlook_phrases_and_section_change() -> None:
    assert sweep.cadence([1, 2, 3], 9) is None  # under four guided quarters
    assert sweep.stopped(sweep.cadence([1, 2, 3, 4], 7))  # three silent, longest gap one
    assert not sweep.stopped(sweep.cadence([1, 3, 5, 7], 9))  # its own two-quarter habit
    assert not sweep.stopped(sweep.cadence([1, 2, 3, 4], 5))  # one quarter is not a stop

    text = "Business Performance and Outlook. Recently Adopted Accounting Guidance applies."
    assert sweep.outlooks(text) == {"Business Performance and Outlook"}

    assert sweep.overlap("a b c d", "a b c e") == 3 / 5
    assert sweep.bucket("2026-01-31") == sweep.bucket("2025-12-31") == "2025Q4"
    rows = [
        _turn(
            7,
            "",
            "The same risk sentence stays here today. A wholly novel risk about tariffs appears now.",
        )
    ]
    assert sweep.novel(rows, "The same risk sentence stays here today.") == (
        "A wholly novel risk about tariffs appears now.",
        7,
    )


def test_tone_shift_needs_the_surprise_control_and_flags_a_residual_move(
    store: KernelStore,
) -> None:
    ends = ("2026-06-30", "2026-09-30")
    store.begin()
    issuer_id = store.ensure_issuer("ACME", list_type="portfolio")
    observed: list[tuple[str, str, float, float]] = [
        (f"T{i}", end, 2.0 * i + j, 0.01 * (2.0 * i + j))
        for i in range(5)
        for j, end in enumerate(ends)
    ]
    observed += [("ACME", ends[0], 1.0, 0.01), ("ACME", ends[1], 2.0, -0.6)]
    for ticker, end, cut, score in observed:
        scores = {"Jane Roe": {"score": score, "rationale": "Hedged answers.", "passage_id": 9}}
        store.insert_one(
            "runs",
            {
                "job": "tone",
                "started_at": "2026-11-01",
                "status": "ok",
                "detail_json": json.dumps({"ticker": ticker, "period_end": end, "scores": scores}),
            },
        )
        if ticker != "ACME" or end == ends[0]:
            store.add_series(
                [
                    {
                        "series_key": f"surprise:{ticker}:eps_pct:{end}",
                        "ticker": ticker,
                        "kind": "consensus",
                        "observed_on": "2026-11-01",
                        "period_end": end,
                        "value": cut,
                        "unit": "percent",
                        "currency": None,
                        "publisher": "yahoo_finance",
                        "detail_json": None,
                        "captured_at": "2026-11-01T00:00:00",
                        "supersedes_id": None,
                    }
                ]
            )
    calls: dict[str, list[Any]] = {end: [] for end in ends}
    assert sweep.tone_shift(store, issuer_id, "ACME", calls) == "no_surprise"
    store.add_series(
        [
            {
                "series_key": f"surprise:ACME:eps_pct:{ends[1]}",
                "ticker": "ACME",
                "kind": "consensus",
                "observed_on": "2026-11-01",
                "period_end": ends[1],
                "value": 2.0,
                "unit": "percent",
                "currency": None,
                "publisher": "yahoo_finance",
                "detail_json": None,
                "captured_at": "2026-11-01T00:00:00",
                "supersedes_id": None,
            }
        ]
    )
    assert sweep.tone_shift(store, issuer_id, "ACME", calls) == 1
    assert sweep.tone_shift(store, issuer_id, "ACME", calls) == 0  # stored once
    store.commit()
    (alert,) = store.alerts()
    assert str(alert["body"]).startswith("Jane Roe's answer tone on the 2026-09-30 call moved")
    assert str(alert["body"]).endswith("[p:9]")
    assert sweep.parse_tone('{"tone": {"Jane Roe": {"score": 3, "rationale": "x"}}}') == {
        "Jane Roe": (1.0, "x")
    }
    assert sweep.parse_tone("not json") == {}


def test_section_similarity_ranks_each_name_against_the_held_book(store: KernelStore) -> None:
    store.begin()
    words = " ".join(f"w{i}" for i in range(200))
    rewritten = " ".join(f"n{i}" for i in range(150)) + ". " + words
    for n, ticker in enumerate(["ACME", "BETA", "CORP", "DELT"]):
        issuer_id = store.ensure_issuer(ticker, list_type="portfolio")
        for end, text in [
            ("2024-12-31", words),
            ("2025-12-31", rewritten if n == 0 else f"{words} x{n}"),
        ]:
            doc = store.insert_one(
                "documents",
                {"issuer_id": issuer_id, "kind": "sec_annual_report", "period_end": end},
            )
            for part, item, body in [("I", "1A", words), ("II", "7", text)]:  # a 10-K layout
                locator = json.dumps({"part": part, "item": item})
                store.insert_one(
                    "passages",
                    {"document_id": doc, "kind": "section", "locator_json": locator, "text": body},
                )
    assert sweep.similarity(store) == {"ACME": 1}
    assert sweep.similarity(store) == {"ACME": 0}  # stored once
    store.commit()
    (alert,) = store.alerts()
    assert str(alert["body"]).startswith("The MD&A of the annual report for 2025-12-31 changed")
