"""Unit tests for Google Finance Beta first-source IR document discovery."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from execution import discover_ir_documents
from ir_pipeline.discover._docmeta import CandidateDoc
from ir_pipeline.discover.generic import CrawlPageOutcome, DocumentDiscoveryInventory
from ir_pipeline.discover.google_finance import (
    GOOGLE_FINANCE_QUARTR_NOTE_PREFIX,
    GoogleFinanceQuarterLink,
    GoogleFinanceQuarterRow,
    discover_google_finance_inventory,
)
from ir_pipeline.manifest import load_manifest


def _make_tracked_db(db: Path, ticker: str, role: str, *, ir_url: str | None = None) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE tracked_companies (ticker TEXT, list_type TEXT, archived_at TEXT, ir_url TEXT, instrument_type TEXT)"
        )
        conn.execute(
            "INSERT INTO tracked_companies VALUES (?, ?, NULL, ?, 'equity')",
            (ticker, role, ir_url),
        )


def _seed_fmp_profile(repo_root: Path, ticker: str, exchange: str) -> None:
    prof_dir = repo_root / "data" / "historical" / "fmp"
    prof_dir.mkdir(parents=True, exist_ok=True)
    (prof_dir / f"{ticker.upper()}_profile.json").write_text(
        json.dumps([{"symbol": ticker.upper(), "exchangeShortName": exchange}]),
        encoding="utf-8",
    )


def test_discover_google_finance_filters_slides_and_releases_skips_10q_by_default() -> None:
    gf_url = "https://www.google.com/finance/beta/quote/META:NASDAQ?tab=earnings"
    rows = [
        GoogleFinanceQuarterRow(
            quarter_label="Q3 2026",
            links=(
                GoogleFinanceQuarterLink(
                    label="account_balanceQuarterly Report (10-Q)",
                    href="https://files.quartr.com/reports/10q-2026-10-22.pdf?ref=R29vZ2xl",
                ),
                GoogleFinanceQuarterLink(
                    label="monitoringEarnings Release (8-K)",
                    href="https://files.quartr.com/reports/pr-2026-10-21.pdf?ref=R29vZ2xl",
                ),
                GoogleFinanceQuarterLink(
                    label="slide_libraryPresentation Slides",
                    href="https://files.quartr.com/conference-calls/slides-2026-10-21.pdf?ref=R29vZ2xl",
                ),
                GoogleFinanceQuarterLink(
                    label="External blog link",
                    href="https://example.com/not-quartr.pdf",
                ),
                GoogleFinanceQuarterLink(
                    label="Private IP blocked",
                    href="http://127.0.0.1/files.quartr.com/bad.pdf",
                ),
            ),
        ),
        GoogleFinanceQuarterRow(
            quarter_label="Q2 2026",
            links=(
                GoogleFinanceQuarterLink(
                    label="slide_libraryPresentation Slides",
                    href="https://files.quartr.com/conference-calls/slides-2026-07-29.pdf?ref=R29vZ2xl",
                ),
            ),
        ),
    ]

    inv = discover_google_finance_inventory(
        earnings_url=gf_url,
        fetch_rows=lambda _u, _t: rows,
    )
    assert inv.crawl_complete is True
    assert len(inv.candidates) == 3
    by_url = {c.url: c for c in inv.candidates}
    assert (
        by_url["https://files.quartr.com/reports/pr-2026-10-21.pdf?ref=R29vZ2xl"].doc_type_guess
        == "press_release"
    )
    assert (
        by_url["https://files.quartr.com/reports/pr-2026-10-21.pdf?ref=R29vZ2xl"].year_guess == 2026
    )
    assert (
        by_url["https://files.quartr.com/reports/pr-2026-10-21.pdf?ref=R29vZ2xl"].quarter_guess == 3
    )
    assert (
        by_url[
            "https://files.quartr.com/conference-calls/slides-2026-10-21.pdf?ref=R29vZ2xl"
        ].doc_type_guess
        == "presentation"
    )
    assert (
        by_url[
            "https://files.quartr.com/conference-calls/slides-2026-07-29.pdf?ref=R29vZ2xl"
        ].quarter_guess
        == 2
    )
    # 10-Q skipped by default, non-Quartr & loopback URLs rejected.
    assert "https://files.quartr.com/reports/10q-2026-10-22.pdf?ref=R29vZ2xl" not in by_url
    assert "https://example.com/not-quartr.pdf" not in by_url

    # include_filings=True includes the 10-Q PDF.
    inv_with_filings = discover_google_finance_inventory(
        earnings_url=gf_url,
        include_filings=True,
        fetch_rows=lambda _u, _t: rows,
    )
    assert len(inv_with_filings.candidates) == 4


def test_discover_google_finance_failure_returns_partial_inventory() -> None:
    def _boom(_u: str, _t: int) -> list[GoogleFinanceQuarterRow]:
        raise RuntimeError("browser timeout")

    inv = discover_google_finance_inventory(
        earnings_url="https://www.google.com/finance/beta/quote/META:NASDAQ?tab=earnings",
        fetch_rows=_boom,
    )
    assert inv.crawl_complete is False
    assert inv.crawl_stop_reason == "page_failure"
    assert inv.candidates == ()
    assert inv.pages[0].outcome == "failed"


def test_cli_uses_google_finance_first_without_any_ir_url(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "portfolio.db"
    _make_tracked_db(db, "META", "portfolio", ir_url=None)
    _seed_fmp_profile(tmp_path, "META", "NASDAQ")

    gf_url = "https://www.google.com/finance/beta/quote/META:NASDAQ?tab=earnings"
    gf_cands = (
        CandidateDoc(
            url="https://files.quartr.com/conference-calls/meta-q3-2026.pdf?ref=R29vZ2xl",
            link_text="Q3 2026 Presentation Slides",
            filename_hint="meta-q3-2026.pdf",
            doc_type_guess="presentation",
            year_guess=2026,
            quarter_guess=3,
            source_page=gf_url,
        ),
        CandidateDoc(
            url="https://files.quartr.com/reports/meta-pr-q3-2026.pdf?ref=R29vZ2xl",
            link_text="Q3 2026 Earnings Release (8-K)",
            filename_hint="meta-pr-q3-2026.pdf",
            doc_type_guess="press_release",
            year_guess=2026,
            quarter_guess=3,
            source_page=gf_url,
        ),
    )

    def _fake_gf(**_kw: object) -> DocumentDiscoveryInventory:
        return DocumentDiscoveryInventory(
            gf_cands,
            (CrawlPageOutcome(gf_url, "ok", 2),),
            True,
            "frontier_exhausted",
        )

    def _fail_ir(**_kw: object) -> DocumentDiscoveryInventory:
        raise AssertionError("issuer IR crawler should not be called when Google Finance succeeded")

    monkeypatch.setattr(discover_ir_documents, "discover_google_finance_inventory", _fake_gf)
    monkeypatch.setattr(discover_ir_documents, "discover_inventory_hybrid", _fail_ir)

    rc = discover_ir_documents.main(
        ["--ticker", "META", "--repo-root", str(tmp_path), "--db", str(db)]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "done"
    assert out["discovery_sources"] == ["google_finance_beta"]
    assert out["discovered"] == 2
    assert out["added"] == 2

    entries = load_manifest(tmp_path, "META")
    assert len(entries) == 2
    assert all((e.note or "").startswith(GOOGLE_FINANCE_QUARTR_NOTE_PREFIX) for e in entries)


def test_cli_falls_back_to_issuer_ir_when_google_finance_returns_empty(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "portfolio.db"
    _make_tracked_db(db, "UBER", "portfolio", ir_url="https://investor.uber.com/")
    _seed_fmp_profile(tmp_path, "UBER", "NYSE")

    gf_url = "https://www.google.com/finance/beta/quote/UBER:NYSE?tab=earnings"
    ir_cands = (
        CandidateDoc(
            url="https://investor.uber.com/files/q3-2026-slides.pdf",
            link_text="Q3 2026 Slides",
            filename_hint="q3-2026-slides.pdf",
            doc_type_guess="presentation",
            year_guess=2026,
            quarter_guess=3,
            source_page="https://investor.uber.com/",
        ),
    )

    def _empty_gf(**_kw: object) -> DocumentDiscoveryInventory:
        return DocumentDiscoveryInventory(
            (), (CrawlPageOutcome(gf_url, "ok", 0),), True, "frontier_exhausted"
        )

    def _ir_fallback(**_kw: object) -> DocumentDiscoveryInventory:
        return DocumentDiscoveryInventory(
            ir_cands,
            (CrawlPageOutcome("https://investor.uber.com/", "ok", 1),),
            True,
            "frontier_exhausted",
        )

    monkeypatch.setattr(discover_ir_documents, "discover_google_finance_inventory", _empty_gf)
    monkeypatch.setattr(discover_ir_documents, "discover_inventory_hybrid", _ir_fallback)

    rc = discover_ir_documents.main(
        ["--ticker", "UBER", "--repo-root", str(tmp_path), "--db", str(db)]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "done"
    assert out["discovery_sources"] == ["google_finance_beta", "issuer_ir"]
    assert out["discovered"] == 1
