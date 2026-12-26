"""Kernel feeds, offline: transcripts, insider filings, the disclosure sweep, restatements,
business factors and ETF look-through, on synthetic payloads shaped like the real sources."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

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


def test_an_aggregator_404_is_no_transcript_yet_and_other_errors_stay_failures(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def get(url: str) -> bytes:
        answer = acquire.requests.Response()
        answer.status_code = 404 if "NADA" in url else 503
        raise acquire.requests.HTTPError(str(answer.status_code), response=answer)

    def profile(ticker: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(acquire, "_get", get)
    monkeypatch.setattr(issuers, "profile", profile)
    today = dt.date(2026, 11, 5)
    store.begin()
    absent = transcripts.find(store, "NADA", "2026-09-30", today)
    assert (absent.status, absent.reason) == ("failed", "no_transcript_yet")
    down = transcripts.find(store, "BUSY", "2026-09-30", today)
    assert (down.status, down.reason) == ("failed", "fetch_failed:HTTPError")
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


def test_a_restated_material_line_or_a_stated_redefinition_is_one_alert(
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
                            entry(98, "2026-10-30"),  # restated by 2%: a finding
                            entry(98, "2026-11-20"),  # the same value again: not another
                        ]
                    }
                },
                "IncomeTaxesPaidNet": {  # rounding noise and a return: neither is a finding
                    "units": {
                        "USD": [
                            entry(1000, "2025-10-30"),
                            entry(1004, "2026-10-30"),
                            entry(1000, "2026-11-20"),
                        ]
                    }
                },
                "EarningsPerShareDiluted": {  # a 5-for-1 split is not a restatement
                    "units": {"USD/shares": [entry(6.85, "2025-10-30"), entry(1.37, "2026-10-30")]}
                },
                "SomethingNobodyReads": {
                    "units": {"USD": [entry(5, "2025-10-30"), entry(9, "2026-10-30")]}
                },
            }
        }
    }
    found = sweep.restated(payload)
    assert [(r["tag"], r["was"], r["now"]) for r in found] == [
        ("us-gaap:Revenues", 100.0, 98.0),
        ("us-gaap:SomethingNobodyReads", 5.0, 9.0),
    ]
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
    issuer_id = store.ensure_issuer("ACME")
    doc = store.insert_one(
        "documents",
        {"issuer_id": issuer_id, "kind": "sec_earnings_filing", "period_end": "2026-09-30"},
    )
    said = (
        "Effective Q1 2026, the definition of Free cash flow has been updated and comparative "
        "figures have been restated accordingly. The definition of the weather was changed."
    )
    passage = store.insert_one(
        "passages", {"document_id": doc, "kind": "page", "locator_json": "{}", "text": said}
    )
    store.index_passages(doc)
    root = tmp_path / "holdings"
    root.mkdir()
    (root / "ACME.json").write_text(
        json.dumps(
            {"break_rules": [{"rule_id": "fcf", "kpi_name": "FCF Margin (GAAP)", "threshold": 5}]}
        )
    )
    assert sweep.definition_changes(store, issuer_id, "ACME", root) == 2
    assert sweep.definition_changes(store, issuer_id, "ACME", root) == 0  # found once
    store.commit()
    bodies = sorted(str(r["body"]) for r in store.alerts(issuer_id=issuer_id, limit=10))
    fact = store.fact_for_label(issuer_id, "us-gaap:Revenues", "2025-09-30")
    assert bodies[0].startswith("A filing says the definition of free cash flow changed.")
    assert f"[p:{passage}]" in bodies[0] and "an owner KPI (fcf margin)" in bodies[0]
    assert bodies[1].startswith(
        "The 10-Q filed 2026-10-30 restated 1 earlier figure of material lines by more than 1%."
    )
    assert f"100 USD before, 98 USD now [f:{fact}]" in bodies[1] and bodies[1].endswith(
        "[q:2025-09-30]"
    )
    page = reader.triage_page(store)
    assert "definition changed" in page.lower() and "Restatements" not in page
    assert "Disclosure changes" not in reader.today(store, "2026-06-30", tmp_path)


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
                "observed_on": day,
                "period_end": day,
                "value": w,
                "unit": "fraction",
                "currency": None,
                "publisher": "issuer:vanguard",
                "detail_json": json.dumps({"constituent_ticker": t, "country": c}),
                "captured_at": "2026-06-01T00:00:00+00:00",
                "supersedes_id": None,
            }
            # an older snapshot, with a name the fund sold since, is not counted
            for day, held in [("2026-05-31", rows), ("2026-02-28", [*rows, ("SOLD", 0.6, "BR")])]
            for t, w, c in held
        ]
    )
    got = etf.overlap(store, "VWO")
    assert (got["status"], got["matched_weight"], got["as_of"]) == ("partial", 0.05, "2026-05-31")
    assert got["missing_weights"] == 0
    assert [s["ticker"] for s in got["shared"]] == ["ACME"]
    assert etf.overlap(store, "AVUV")["status"] == "no_holdings"


def test_etf_overlap_marks_missing_weight_rows_as_partial(store: KernelStore) -> None:
    _weights(store, {"ACME": 0.1, "VTI": 0.2})
    store.add_series(
        [
            {
                "series_key": "holding:VTI:ACME",
                "ticker": "VTI",
                "kind": "weight",
                "observed_on": "2026-05-31",
                "period_end": "2026-05-31",
                "value": 0.99,
                "unit": "fraction",
                "currency": None,
                "publisher": "issuer:vanguard",
                "detail_json": json.dumps({"constituent_ticker": "ACME", "country": "US"}),
                "captured_at": "2026-06-01T00:00:00+00:00",
                "supersedes_id": None,
            },
            {
                "series_key": "holding:VTI:UNKNOWN",
                "ticker": "VTI",
                "kind": "weight",
                "observed_on": "2026-05-31",
                "period_end": "2026-05-31",
                "value": None,
                "unit": "fraction",
                "currency": None,
                "publisher": "issuer:vanguard",
                "detail_json": json.dumps({"constituent_ticker": "UNKNOWN", "country": "US"}),
                "captured_at": "2026-06-01T00:00:00+00:00",
                "supersedes_id": None,
            },
        ]
    )
    got = etf.overlap(store, "VTI")
    assert got["status"] == "partial"
    assert got["missing_weights"] == 1


def test_issuers_is_foreign_handles_regimes_and_usd_fpi_profiles() -> None:
    from kernel import issuers

    assert issuers.is_foreign("SHOP", "foreign_private_issuer") is True
    assert issuers.is_foreign("SHOP", "non_us") is True
    assert issuers.is_foreign("SHOP", "40-F") is True
    assert issuers.is_foreign("ACME", "domestic_us") is False
    assert issuers.is_foreign("ACME", "10-K") is False
    # USD-reporting foreign private issuers (Brookfield, Nu, Wix) and HKEX ticker
    assert issuers.is_foreign("BN") is True
    assert issuers.is_foreign("NU") is True
    assert issuers.is_foreign("WIX") is True
    assert issuers.is_foreign("1548.HK") is True
    assert issuers.is_foreign("AMZN") is False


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


def test_a_host_who_names_each_analyst_is_not_an_executive() -> None:
    """An investor-relations officer opens the line for each analyst ("Mr. A from Firm")."""
    call = [
        _turn(1, "Operator", "Welcome to the call. You may submit questions in the Q&A box."),
        _turn(2, "Ivy Host", "Thank you, operator. Here is our team."),
        _turn(3, "Jane Roe", "Revenue grew."),
        _turn(4, "Operator", "We will now start the Q&A session for analysts."),
        _turn(
            5, "Ivy Host", "Operator, could you please open the line for Mr. Bob Ray from Firm A?"
        ),
        _turn(6, "Bob Ray", "How is demand?"),
        _turn(7, "Jane Roe", "Demand is strong."),
        _turn(8, "Ivy Host", "Operator, could you please open the line for Cy Dee from Firm B?"),
        _turn(9, "Cy Dee", "And costs?"),
        _turn(10, "Jane Roe", "Costs fell."),
    ]
    assert sweep.analysts(call) == {"Bob Ray": 6, "Cy Dee": 9}
    assert list(sweep.answers(call)) == ["Jane Roe"]


def test_an_operator_who_names_the_next_one_and_a_host_who_relays_are_not_executives() -> None:
    call = [
        _turn(1, "Ivy Host", "Welcome."),
        _turn(2, "Jane Roe", "Prepared remarks."),
        _turn(3, "Operator", "Yes. First one, Bob Ray, Firm A. Go ahead, please."),
        _turn(4, "Bob Ray", "How is demand?"),
        _turn(5, "Ivy Host", "Bob asks about demand."),
        _turn(6, "Jane Roe", "Demand is strong."),
        _turn(7, "Ivy Host", "Operator, can we move on to the next participant, please?"),
        _turn(8, "Operator", "Next one, Cy Dee, Firm B. Go ahead, please."),
        _turn(9, "Cy Dee", "And costs?"),
        _turn(10, "Ivy Host", "Cy asks about costs."),
        _turn(11, "Jane Roe", "Costs fell."),
    ]
    assert sweep.analysts(call) == {"Bob Ray": 4, "Cy Dee": 9}
    assert list(sweep.answers(call)) == ["Jane Roe"]


def test_a_host_names_the_next_question_without_an_operator_line() -> None:
    call = [
        _turn(1, "Operator", "Good afternoon."),
        _turn(2, "Ivy Host", "Welcome. Next question comes from Bob Ray with Firm A."),
        _turn(3, "Bob Ray", "How is demand?"),
        _turn(4, "Jane Roe", "Demand is strong."),
        _turn(5, "Ivy Host", "Next question comes from Cy Dee with Firm B."),
        _turn(6, "Cy Dee", "And costs?"),
        _turn(7, "Jane Roe", "Costs fell."),
    ]
    assert sweep.analysts(call) == {"Bob Ray": 3, "Cy Dee": 6}
    assert list(sweep.answers(call)) == ["Jane Roe"]


def test_a_call_copy_with_parsed_speakers_is_read_over_one_with_none(store: KernelStore) -> None:
    issuer = store.ensure_issuer("ZZZ")
    ids = {
        kind: store.insert_one(
            "documents",
            {"issuer_id": issuer, "kind": kind, "period_end": "2026-09-30", "url": url},
        )
        for kind, url in (
            ("ir_transcript", "https://x/a.pdf"),
            ("earnings_call_transcript", "https://x/b"),
        )
    }
    turn = {"kind": "transcript_turn", "locator_json": "{}", "text": "words"}
    store.insert_rows(
        "passages",
        [{"document_id": ids["ir_transcript"], "speaker": None, **turn}]
        + [{"document_id": ids["earnings_call_transcript"], "speaker": s, **turn} for s in "AB"],
    )
    (rows,) = sweep.calls_held(store, issuer).values()
    assert {r["document_id"] for r in rows} == {ids["earnings_call_transcript"]}
