"""Release discovery for foreign and off-calendar issuers, offline over faked pages."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from kernel import acquire
from kernel.store import KernelStore

FOLDER = "https://www.sec.gov/Archives/edgar/data/1/{}/"
RELEASE = (
    b"<html><p>Acme Reports Q3 2026 Results</p><table>"
    b"<tr><td></td><td>Three months ended September 30,</td></tr>"
    b"<tr><td></td><td>2026</td><td>2025</td></tr>"
    b"<tr><td>Revenue</td><td>$ 450.1</td><td>$ 275.7</td></tr></table></html>"
)
NOTICE = b"<html><p>Acme to Release Third Quarter 2026 Results on November 11</p></html>"


def _recent(rows: list[tuple[str, str, str, str, str]]) -> dict[str, Any]:
    """(accession, form, filed, report date, items) rows as a submissions index."""
    return {
        "accessionNumber": [r[0] for r in rows],
        "form": [r[1] for r in rows],
        "filingDate": [r[2] for r in rows],
        "acceptanceDateTime": [f"{r[2]}T21:00:00.000Z" for r in rows],
        "reportDate": [r[3] for r in rows],
        "items": [r[4] for r in rows],
    }


def _index(accession: str) -> bytes:
    folder = f"/Archives/edgar/data/1/{accession.replace('-', '')}/"
    return (
        f'<table><tr><td>1</td><td>NEWS</td><td><a href="{folder}ex99.htm">ex99.htm</a></td>'
        "<td>EX-99.1</td></tr></table>"
    ).encode()


def test_fiscal_month_reads_a_52_53_week_year_end() -> None:
    assert acquire.fiscal_month("1231") == 12
    assert acquire.fiscal_month("0201") == 1  # TJX: the year closes with January
    assert acquire.fiscal_month("1101") == 10  # AVGO: 52/53-week year closes with October
    assert acquire.fiscal_month("0328") == 3
    assert acquire.fiscal_month("") == 12


def test_earnings_filings_off_calendar_8k_and_undated_6k() -> None:
    tjx = {
        "fiscalYearEnd": "0201",
        "filings": {"recent": _recent([("a-1", "8-K", "2026-11-18", "2026-11-18", "2.02,9.01")])},
    }
    (found,) = acquire.earnings_filings(tjx, since="2026-09-30")
    assert (found.period_end, found.inferred) == ("2026-10-31", False)
    avgo = {
        "fiscalYearEnd": "1101",
        "filings": {
            "recent": _recent(
                [
                    ("av-4", "8-K", "2026-09-03", "2026-09-03", "2.02,9.01"),
                    ("av-3", "8-K", "2026-06-04", "2026-06-04", "2.02,9.01"),
                    ("av-2", "8-K", "2026-03-05", "2026-03-05", "2.02,9.01"),
                    ("av-1", "8-K", "2025-12-11", "2025-12-11", "2.02,9.01"),
                ]
            )
        },
    }
    found_avgo = acquire.earnings_filings(avgo, since="2025-10-01")
    assert [(f.accession, f.period_end) for f in found_avgo] == [
        ("av-4", "2026-07-31"),
        ("av-3", "2026-04-30"),
        ("av-2", "2026-01-31"),
        ("av-1", "2025-10-31"),
    ]
    fnv = {
        "fiscalYearEnd": "1231",
        "filings": {
            "recent": _recent(
                [
                    ("b-3", "6-K", "2026-11-12", "2026-11-12", ""),  # report date = filing date
                    ("b-2", "6-K", "2026-11-25", "2026-10-31", ""),  # a dated non-quarter report
                    ("b-1", "6-K", "2026-08-12", "2026-06-30", ""),  # a dated quarter end
                ]
            )
        },
    }
    found_6k = acquire.earnings_filings(fnv, since="2026-06-30")
    assert [(f.accession, f.period_end, f.inferred) for f in found_6k] == [
        ("b-3", "2026-09-30", True),
        ("b-1", "2026-06-30", False),
    ]


def test_inferred_6k_needs_a_table_for_its_quarter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submissions = {
        "fiscalYearEnd": "1231",
        "filings": {
            "recent": _recent(
                [
                    ("0000000001-26-000003", "6-K", "2026-11-12", "2026-11-12", ""),
                    ("0000000001-26-000002", "6-K", "2026-10-13", "2026-10-13", ""),
                ]
            )
        },
    }
    pages = {
        "https://data.sec.gov/submissions/CIK0000000001.json": json.dumps(submissions).encode()
    }
    for accession, body in (("0000000001-26-000003", RELEASE), ("0000000001-26-000002", NOTICE)):
        folder = FOLDER.format(accession.replace("-", ""))
        pages[f"{folder}{accession}-index.htm"] = _index(accession)
        pages[f"{folder}ex99.htm"] = body
    monkeypatch.setattr(acquire, "_get", pages.__getitem__)
    store = KernelStore.create(tmp_path / "k.db")
    got = acquire.sec_filings(store, ticker="ACME", since="2026-09-30", cik="1")
    assert [a.status for a in got] == ["acquired", "acquired"]
    release = store.document_by_accession("0000000001-26-000003")
    assert release is not None and release["kind"] == acquire.EARNINGS_KIND
    notice = store.document_by_accession("0000000001-26-000002")
    assert notice is not None and notice["kind"] == acquire.OTHER_FILING_KIND
    assert notice["period_end"] == "2026-09-30"
    store.close()


NINTENDO = "https://www.nintendo.co.jp/ir/en/index.html"
NINTENDO_PAGE = (
    b'<a href="library/earnings/index.html">Earnings Release</a>'
    b'<a href="../pdf/2026/261105e.pdf">Six Months Earnings</a>'
    b'<a href="../pdf/2026/261105_2e.pdf">Notice of Dividend (end of 2nd quarter)</a>'
)
NINTENDO_PDF = "https://www.nintendo.co.jp/ir/pdf/2026/261105e.pdf"


def test_ir_releases_keep_the_latest_quarter_from_the_results_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []

    def fake_get(url: str) -> bytes:
        fetched.append(url)
        return {NINTENDO: NINTENDO_PAGE, NINTENDO_PDF: b"%PDF-1.4 six months"}[url]

    monkeypatch.setattr(acquire, "_get", fake_get)
    store = KernelStore.create(tmp_path / "k.db")
    got = acquire.ir_releases(
        store, ticker="NTDOY", since="2026-09-30", today=dt.date(2026, 11, 30)
    )
    assert [a.status for a in got] == ["acquired"]
    issuer = store.issuer_id("NTDOY")
    assert issuer is not None and store.fiscal_year_end_month(issuer) == 3
    (doc,) = store.documents(issuer_id=issuer, kinds=["ir_press_release"])
    assert (doc["url"], doc["period_end"], doc["source"]) == (NINTENDO_PDF, "2026-09-30", "ir_doc")
    # a quarter already held is not fetched again
    fetched.clear()
    assert (
        acquire.ir_releases(store, ticker="NTDOY", since="2026-09-30", today=dt.date(2026, 12, 1))
        == []
    )
    assert fetched == []
    # the next quarter ended, its release is not out: the six-month one is never refiled
    later = acquire.ir_releases(
        store, ticker="NTDOY", since="2026-09-30", today=dt.date(2027, 1, 5)
    )
    assert [(a.status, a.reason) for a in later] == [("failed", "no_results_link")]
    assert len(store.documents(issuer_id=issuer, kinds=["ir_press_release"])) == 1
    store.close()


def test_ir_releases_format_the_quarter_page_and_sec_filings_route_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = "https://www.lvmh.com/en/financial-calendar/2026-q3-revenue"
    release = "https://www.lvmh.com/en/publications/growth-in-the-third-quarter-of-2026"
    pages = {
        page: (
            f'<a href="/en/publications?tag=Press%20releases">Press releases</a>'
            f'<a href="{release}"><span>Access the press release</span></a>'
        ).encode(),
        release: b"<html><p>Revenue for the first nine months of 2026</p></html>",
    }
    monkeypatch.setattr(acquire, "_get", pages.__getitem__)
    store = KernelStore.create(tmp_path / "k.db")
    got = acquire.ir_releases(
        store, ticker="LVMUY", since="2026-09-30", today=dt.date(2026, 10, 20)
    )
    assert [a.status for a in got] == ["acquired"]
    assert (
        acquire.ir_releases(store, ticker="LVMUY", since="2027-01-01", today=dt.date(2026, 10, 20))
        == []
    )
    calls: list[str] = []

    def routed(_: KernelStore, **kw: Any) -> list[acquire.Acquired]:
        calls.append(str(kw["ticker"]))
        return []

    monkeypatch.setattr(acquire, "ir_releases", routed)
    assert acquire.sec_filings(store, ticker="LVMUY", since="2026-09-30") == []
    assert calls == ["LVMUY"]
    store.close()


def test_ir_releases_iterate_historical_quarters_only_for_year_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``{year}`` templates backfill every ended quarter from ``since`` through ``today``;
    static pages without ``{year}`` still fetch only the latest ended quarter."""
    base = "https://www.lvmh.com/en/financial-calendar/"
    pub = "https://www.lvmh.com/en/publications/"
    quarters = [
        ("2026-09-30", f"{base}2026-q3-revenue", f"{pub}2026-q3"),
        ("2026-06-30", f"{base}2026-first-half-results", f"{pub}2026-h1"),
        ("2026-03-31", f"{base}2026-q1-revenue", f"{pub}2026-q1"),
        ("2025-12-31", f"{base}2025-full-year-results", f"{pub}2025-fy"),
    ]
    pages: dict[str, bytes] = {}
    for period, page_url, release_url in quarters:
        pages[page_url] = f'<a href="{release_url}">Access the press release</a>'.encode()
        pages[release_url] = f"<html><p>Results for {period}</p></html>".encode()
    fetched: list[str] = []

    def fake_get(url: str) -> bytes:
        fetched.append(url)
        return pages[url]

    monkeypatch.setattr(acquire, "_get", fake_get)
    store = KernelStore.create(tmp_path / "k.db")
    got = acquire.ir_releases(
        store, ticker="LVMUY", since="2025-12-31", today=dt.date(2026, 10, 20)
    )
    assert [a.status for a in got] == ["acquired"] * 4
    issuer = store.issuer_id("LVMUY")
    assert issuer is not None
    stored = {
        d["period_end"]: d["url"]
        for d in store.documents(issuer_id=issuer, kinds=["ir_press_release"])
    }
    assert stored == {period: release_url for period, _, release_url in quarters}
    # Repeat call skips all already-held quarters without network calls
    fetched.clear()
    assert (
        acquire.ir_releases(store, ticker="LVMUY", since="2025-12-31", today=dt.date(2026, 10, 20))
        == []
    )
    assert fetched == []

    # Static page (NTDOY, no {year}) still fetches only the latest ended quarter even with old since
    nt_fetched: list[str] = []

    def fake_nt(url: str) -> bytes:
        nt_fetched.append(url)
        return {NINTENDO: NINTENDO_PAGE, NINTENDO_PDF: b"%PDF-1.4 six months"}[url]

    monkeypatch.setattr(acquire, "_get", fake_nt)
    got_nt = acquire.ir_releases(
        store, ticker="NTDOY", since="2025-03-31", today=dt.date(2026, 11, 30)
    )
    assert [a.status for a in got_nt] == ["acquired"]
    nt_issuer = store.issuer_id("NTDOY")
    assert nt_issuer is not None
    nt_docs = store.documents(issuer_id=nt_issuer, kinds=["ir_press_release"])
    assert [(d["period_end"], d["url"]) for d in nt_docs] == [("2026-09-30", NINTENDO_PDF)]
    assert nt_fetched == [NINTENDO, NINTENDO_PDF]
    store.close()
