"""Transcript discovery, 52/53-week quarter mapping, legacy stub handling, 40-F Q4 union,
and the ``feeds --covered`` CLI flag."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as kernel_cli
from kernel import acquire, ir_docs, issuers, roster, transcripts
from kernel.store import KernelStore
from kernel.tests.test_ir_docs import public_site


def _roic_call(tag: str) -> bytes:
    return (
        b'<div data-cy="transcripts_call_message"><p data-transcript-speaker-name="true">'
        b"Jane Roe</p><p>Prepared remarks and Q&amp;A answer for "
        + tag.encode("ascii")
        + b".</p></div>"
    )


def _empty_profile(_ticker: str) -> dict[str, Any]:
    return {}


def _now_profile(_ticker: str) -> dict[str, Any]:
    return {"q4_feed": "ir.now.example"}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    yield kernel
    kernel.close()


def _fake_pages(monkeypatch: pytest.MonkeyPatch, pages: dict[str, bytes]) -> list[str]:
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        if url not in pages:
            resp = acquire.requests.Response()
            resp.status_code = 404
            raise acquire.requests.HTTPError("404", response=resp)
        return pages[url]

    monkeypatch.setattr(acquire, "_get", get)
    return asked


def test_fiscal_quarter_shifts_early_month_52_53_week_ends() -> None:
    # AVGO (fiscal_year_end='1101' -> fye_month=10)
    assert transcripts.fiscal_quarter("2025-11-02", 10) == (2025, 4)
    assert transcripts.fiscal_quarter("2026-02-01", 10) == (2026, 1)
    assert transcripts.fiscal_quarter("2026-05-03", 10) == (2026, 2)
    assert transcripts.fiscal_quarter("2026-08-02", 10) == (2026, 3)
    # TJX (fiscal_year_end='0201' -> fye_month=1)
    assert transcripts.fiscal_quarter("2025-02-01", 1) == (2025, 4)
    assert transcripts.fiscal_quarter("2025-05-03", 1) == (2026, 1)
    assert transcripts.fiscal_quarter("2025-08-02", 1) == (2026, 2)
    assert transcripts.fiscal_quarter("2025-11-01", 1) == (2026, 3)
    # Calendar-year 52/53-week spillover into January stays in prior fiscal year
    assert transcripts.fiscal_quarter("2026-01-03", 12) == (2025, 4)
    assert transcripts.fiscal_quarter("2026-04-04", 12) == (2026, 1)
    # Sep-FYE (QCOM) Q1 spilling into January belongs to December -> FY26 Q1
    assert transcripts.fiscal_quarter("2026-01-03", 9) == (2026, 1)


def test_old_remarks_only_quarter_still_upgrades_to_full_call(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    roic_url = transcripts.ROIC_URL.format(ticker="VEVA", year=2026, quarter=3)
    asked = _fake_pages(monkeypatch, {roic_url: _roic_call("VEVA Q3 2026")})
    monkeypatch.setattr(issuers, "profile", _empty_profile)

    store.begin()
    acquire.store_bytes(
        store,
        ticker="VEVA",
        source="ir_doc",
        kind=transcripts.ISSUER_KIND,
        url="https://ir.veva.example/files/Q3-26-Prepared-Remarks.txt",
        content=b"Prepared remarks only.\n",
        period_end="2026-09-30",
    )
    # 63 days after quarter end (> RECHECK_DAYS = 45)
    got = transcripts.find(store, "VEVA", "2026-09-30", dt.date(2026, 12, 2))
    store.commit()

    assert (got.source, got.status) == ("roic", "acquired")
    assert roic_url in asked
    # Once a copied full call is held, an >45-day quarter stops re-checking
    asked.clear()
    store.begin()
    again = transcripts.find(store, "VEVA", "2026-09-30", dt.date(2026, 12, 2))
    store.commit()
    assert (again.source, again.status) == ("none", "have")
    assert asked == []


def test_legacy_uncopied_stub_is_not_treated_as_issuer_grade(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    roic_url = transcripts.ROIC_URL.format(ticker="NU", year=2026, quarter=3)
    asked = _fake_pages(monkeypatch, {roic_url: _roic_call("NU Q3 2026")})
    monkeypatch.setattr(issuers, "profile", _empty_profile)

    store.begin()
    issuer_id = store.ensure_issuer("NU")
    store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "source": "ir_doc",
            "kind": transcripts.AGGREGATOR_KIND,
            "period_end": "2026-09-30",
            "url": "https://www.google.com/finance/beta/quote/NU:NYSE?tab=earnings",
            "bytes_status": "not_attempted",
            "quality_tier": "fmp_normalized",
        },
    )
    # Even past RECHECK_DAYS (63 days), an uncopied legacy stub must not block fetching
    got = transcripts.find(store, "NU", "2026-09-30", dt.date(2026, 12, 2))
    store.commit()

    assert (got.source, got.status) == ("roic", "acquired")
    assert roic_url in asked
    (new_doc,) = store.documents_by_id(list(got.document_ids))
    assert new_doc["bytes_status"] == "copied"


def test_legacy_copied_non_issuer_tier_allows_issuer_upgrade_within_window(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed_url = transcripts.FEED_URL.format(host="ir.now.example", year=2026)
    transcript_url = "https://ir.now.example/q3-2026-transcript.txt"
    feed_body = json.dumps(
        {
            "GetFinancialReportListResult": [
                {
                    "ReportYear": 2026,
                    "ReportSubType": "Third Quarter",
                    "Documents": [
                        {
                            "DocumentTitle": "Earnings Call Transcript",
                            "DocumentPath": transcript_url,
                        }
                    ],
                }
            ]
        }
    ).encode()
    asked = _fake_pages(
        monkeypatch,
        {
            feed_url: feed_body,
            transcript_url: b"Jane Roe, CFO\n\nFull issuer transcript.\n",
        },
    )
    monkeypatch.setattr(issuers, "profile", _now_profile)

    store.begin()
    issuer_id = store.ensure_issuer("NOW")
    store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "source": "ir_doc",
            "kind": transcripts.AGGREGATOR_KIND,
            "period_end": "2026-09-30",
            "url": "https://www.roic.ai/quote/NOW/transcripts/2026-year/3-quarter",
            "bytes_status": "copied",
            "quality_tier": "fmp_normalized",
        },
    )
    # Within RECHECK_DAYS: non-issuer quality_tier does not short-circuit as issuer-grade
    got = transcripts.find(store, "NOW", "2026-09-30", dt.date(2026, 11, 5))
    store.commit()

    assert (got.source, got.status) == ("q4_feed", "acquired")
    assert transcript_url in asked
    # Now that a genuine copied issuer transcript exists, find short-circuits with zero fetches
    asked.clear()
    store.begin()
    have = transcripts.find(store, "NOW", "2026-09-30", dt.date(2026, 11, 6))
    store.commit()
    assert (have.source, have.status) == ("none", "have")
    assert asked == []


def test_sync_unions_quarter_ends_for_40f_q4_and_dedups_within_10_days(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # BN: 6-K release for Q3 2025, but Q4 2024 and Q4 2025 only in admitted facts (40-F).
    # AVGO: 8-K release at 2025-10-31 AND XBRL Q4 fact at 2025-11-02 (2 days apart -> 1 fetch);
    # plus XBRL-only Q1 fact at 2026-02-01 (maps via 10-day shift to FY26 Q1, not Q2).
    pages = {
        transcripts.ROIC_URL.format(ticker="BN", year=2024, quarter=4): _roic_call("BN Q4 2024"),
        transcripts.ROIC_URL.format(ticker="BN", year=2025, quarter=3): _roic_call("BN Q3 2025"),
        transcripts.ROIC_URL.format(ticker="BN", year=2025, quarter=4): _roic_call("BN Q4 2025"),
        transcripts.ROIC_URL.format(ticker="AVGO", year=2025, quarter=4): _roic_call(
            "AVGO Q4 2025"
        ),
        transcripts.ROIC_URL.format(ticker="AVGO", year=2026, quarter=1): _roic_call(
            "AVGO Q1 2026"
        ),
    }
    asked = _fake_pages(monkeypatch, pages)
    monkeypatch.setattr(issuers, "profile", _empty_profile)

    store.begin()
    bn_id = store.ensure_issuer("BN")
    avgo_id = store.ensure_issuer("AVGO")
    store.set_fiscal_year_end(avgo_id, "1101")
    store.ensure_metrics(
        [{"key": "fin:revenue", "family": "financial", "label": "Revenue", "unit": "USD"}]
    )
    store.insert_rows(
        "documents",
        [
            {"issuer_id": bn_id, "kind": acquire.EARNINGS_KIND, "period_end": "2025-09-30"},
            {"issuer_id": avgo_id, "kind": acquire.EARNINGS_KIND, "period_end": "2025-10-31"},
        ],
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": bn_id,
                "metric_key": "fin:revenue",
                "period_end": day,
                "period_type": ptype,
                "value": 100.0,
                "kind": "reported",
                "status": "admitted",
            }
            for day, ptype in (
                ("2023-12-31", "Q4"),  # before since -> excluded
                ("2024-12-31", "Q4"),
                ("2025-09-30", "Q3"),  # matches release exactly
                ("2025-12-31", "Q4"),
            )
        ]
        + [
            {
                "issuer_id": avgo_id,
                "metric_key": "fin:revenue",
                "period_end": day,
                "period_type": ptype,
                "value": 200.0,
                "kind": "reported",
                "status": "admitted",
            }
            for day, ptype in (
                ("2025-11-02", "Q4"),  # within 10 days of 2025-10-31 release -> deduped
                ("2026-02-01", "Q1"),  # no release -> fetched as (2026, 1), not (2026, 2)
            )
        ],
    )
    bn_found = transcripts.sync(store, "BN", since="2024-12-01", today=dt.date(2026, 3, 15))
    avgo_found = transcripts.sync(store, "AVGO", since="2025-10-01", today=dt.date(2026, 3, 15))
    store.commit()

    assert [(f.period_end, f.status) for f in bn_found] == [
        ("2024-12-31", "acquired"),
        ("2025-09-30", "acquired"),
        ("2025-12-31", "acquired"),
    ]
    assert [(f.period_end, f.status) for f in avgo_found] == [
        ("2025-10-31", "acquired"),
        ("2026-02-01", "acquired"),
    ]
    assert transcripts.ROIC_URL.format(ticker="AVGO", year=2026, quarter=1) in asked
    assert transcripts.ROIC_URL.format(ticker="AVGO", year=2026, quarter=2) not in asked


def test_feeds_cli_covered_flag_targets_portfolio_and_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    store.begin()
    store.ensure_issuer("PORT", list_type="portfolio")
    store.commit()
    roster.change(store, "evaluation", "EVAL", add=True)
    store.close()

    seen_tx: list[str] = []
    seen_ir: list[str] = []

    def fake_tx(_s: KernelStore, ticker: str, *, since: str, today: dt.date) -> list[Any]:
        seen_tx.append(ticker)
        return []

    def fake_ir(_s: KernelStore, ticker: str, *, since: str) -> list[Any]:
        seen_ir.append(ticker)
        return []

    monkeypatch.setattr(transcripts, "sync", fake_tx)
    monkeypatch.setattr(ir_docs, "sync", fake_ir)

    assert kernel_cli.main(["feeds", "transcripts", "--db", str(db), "--since", "2025-01-01"]) == 0
    assert json.loads(capsys.readouterr().out) == {"PORT": []}
    assert seen_tx == ["PORT"]

    seen_tx.clear()
    assert (
        kernel_cli.main(
            ["feeds", "transcripts", "--db", str(db), "--covered", "--since", "2025-01-01"]
        )
        == 0
    )
    assert sorted(json.loads(capsys.readouterr().out)) == ["EVAL", "PORT"]
    assert seen_tx == ["PORT", "EVAL"]

    assert (
        kernel_cli.main(["feeds", "ir-docs", "--db", str(db), "--covered", "--since", "2025-01-01"])
        == 0
    )
    assert sorted(json.loads(capsys.readouterr().out)) == ["EVAL", "PORT"]
    assert seen_ir == ["PORT", "EVAL"]

    assert (
        kernel_cli.main(
            ["feeds", "releases", "--db", str(db), "--covered", "--since", "2025-01-01"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"PORT": 0, "EVAL": 0}

    seen_tx.clear()
    assert (
        kernel_cli.main(["feeds", "transcripts", "--db", str(db), "--covered", "--ticker", "EVAL"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"EVAL": []}
    assert seen_tx == ["EVAL"]


def test_the_same_links_reader_finds_a_deck_by_title_or_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def report(year: int, quarter: str, name: str) -> dict[str, Any]:
        path = f"https://cdn.acme.example/{name}"
        return {
            "ReportYear": year,
            "ReportSubType": quarter,
            "Documents": [
                {"DocumentTitle": "Investor Presentation", "DocumentPath": f"{path}-deck.pdf"},
                {"DocumentTitle": "Transcript", "DocumentPath": f"{path}-call.pdf"},
            ],
        }

    feed = [report(2026, "Third Quarter", "q3"), report(2026, "Second Quarter", "q2")]
    page = "https://ir.beta.example/results.html"
    _fake_pages(
        monkeypatch,
        {
            transcripts.FEED_URL.format(host="ir.acme.example", year=2026): json.dumps(
                {"GetFinancialReportListResult": feed}
            ).encode(),
            page: b'<a href="/f/2026/Q3-2026-full-presentation.pdf">Deck</a>'
            b'<a href="/f/2026/Q1-2026-investor-presentation.pdf">Deck</a>'
            b'<a href="/f/2026/Q3-2026-company-announcement.pdf">Release</a>',
        },
    )
    deck = ["https://cdn.acme.example/q3-deck.pdf"]
    slides = re.compile("presentation", re.IGNORECASE)
    assert transcripts.feed_links("ir.acme.example", 2026, 3, slides) == deck
    call = ["https://cdn.acme.example/q3-call.pdf"]
    assert transcripts.feed_links("ir.acme.example", 2026, 3) == call
    assert transcripts.page_links(page, 2026, 3, "presentation") == [
        "https://ir.beta.example/f/2026/Q3-2026-full-presentation.pdf"
    ]


def test_a_transcript_link_to_a_private_address_is_never_opened(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def profile(_ticker: str) -> dict[str, Any]:
        return {"transcript_page": "http://example.com/results"}

    monkeypatch.setattr(issuers, "profile", profile)
    inside = "http://169.254.169.254/Q3-2026-transcript.pdf"
    with public_site(monkeypatch) as site:
        for link in (inside, "/go/Q3-2026-transcript.pdf"):
            site.pages = {
                "/results": (200, {}, f"<a href='{link}'>Call</a>".encode()),
                "/go/Q3-2026-transcript.pdf": (302, {"Location": inside}, b""),
            }
            found = transcripts.find(store, "ACME", "2026-09-30", dt.date(2026, 11, 5))
            assert (found.status, found.reason) == ("failed", "fetch_failed:UnsafeURLError")
        assert {address for address, _ in site.dialled} == {"93.184.216.34"}
    assert store.documents(issuer_id=store.ensure_issuer("ACME")) == []
