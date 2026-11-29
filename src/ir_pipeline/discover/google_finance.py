"""Google Finance Beta first-source IR document discovery (Quartr PDFs).

Renders ``https://www.google.com/finance/beta/quote/{SYMBOL}:{EXCHANGE}?tab=earnings``
in headless Playwright (with public-only network routing and zero login required)
and extracts the ``Previous reports`` quarterly table's outbound ``files.quartr.com``
PDF links for **Presentation Slides** (``presentation``) and **Earnings Releases**
(``press_release``).

Why this exists:
  - Eliminates the need to manually find and maintain per-company IR URLs for
    NASDAQ/NYSE coverage companies (up to 12 historical quarters in one page load).
  - Returns direct ``files.quartr.com`` S3/CloudFront PDF URLs (no scraping of
    Google-hosted transcripts or audio).
  - Tags candidates transparently with the Google Finance Earnings page URL as
    ``source_page`` so manifests record Google Finance / Quartr provenance rather
    than misrepresenting the file as fetched directly from an issuer IR domain.
  - Issuer IR crawling (``discover_inventory_hybrid``) remains the fallback for
    Excel financial supplements, 10-K/20-F annual reports, OTC/non-US exchanges,
    or tickers where Google Finance Beta surfaces no documents.

The Playwright step is isolated behind an injectable ``fetch_rows`` seam so all
filtering, quarter parsing, deduplication, and error handling are unit-testable
without a browser.
"""

from __future__ import annotations

import importlib
import re
import urllib.parse
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol, cast

from ir_pipeline._net import (
    PLAYWRIGHT_NETWORK_LOCKDOWN_ARG,
    PLAYWRIGHT_NO_PROXY_ARG,
    UnsafeURLError,
    ensure_safe_public_url,
    install_public_only_playwright_routing,
)
from ir_pipeline.discover._docmeta import CandidateDoc
from ir_pipeline.discover.generic import CrawlPageOutcome, DocumentDiscoveryInventory

GOOGLE_FINANCE_QUARTR_NOTE_PREFIX = "discovered:google_finance_quartr:"

_QUARTER_CELL_RX = re.compile(r"\bQ([1-4])\s+(20\d{2})\b", re.IGNORECASE)
_FILING_LABEL_RX = re.compile(
    r"\b(?:10-?Q|10-?K|20-?F|quarterly\s+report|annual\s+report)\b",
    re.IGNORECASE,
)
_SLIDES_LABEL_RX = re.compile(
    r"(?:presentation|slides?|deck|investor\s+update)",
    re.IGNORECASE,
)
_RELEASE_LABEL_RX = re.compile(
    r"(?:earnings\s+release|press\s+release|financial\s+results|8-?K)",
    re.IGNORECASE,
)
_MATERIAL_ICON_PREFIX_RX = re.compile(
    r"^(?:account_balance|monitoring|slide_library|description|article|picture_as_pdf)\s*",
    re.IGNORECASE,
)
_QUARTR_HOST_SUFFIX = "quartr.com"


@dataclass(frozen=True, slots=True)
class GoogleFinanceQuarterLink:
    """One outbound document link extracted from a Google Finance earnings row."""

    label: str
    href: str


@dataclass(frozen=True, slots=True)
class GoogleFinanceQuarterRow:
    """One ``Previous reports`` table row on Google Finance Beta."""

    quarter_label: str
    links: tuple[GoogleFinanceQuarterLink, ...]


RowFetcher = Callable[[str, int], list[GoogleFinanceQuarterRow]]


def _clean_label(raw: str) -> str:
    """Strip Material Symbols icon ligature prefixes from Google Finance link text."""
    text = " ".join(raw.split())
    return _MATERIAL_ICON_PREFIX_RX.sub("", text).strip()


def _parse_quarter_label(label: str) -> tuple[int | None, int | None]:
    """Parse ``'Q3 2026'`` -> ``(2026, 3)``, or ``(None, None)``."""
    match = _QUARTER_CELL_RX.search(label)
    if match is None:
        return None, None
    return int(match.group(2)), int(match.group(1))


def _is_quartr_pdf_url(url: str) -> bool:
    try:
        ensure_safe_public_url(url)
    except UnsafeURLError:
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host == _QUARTR_HOST_SUFFIX or host.endswith("." + _QUARTR_HOST_SUFFIX)):
        return False
    return parsed.path.lower().endswith(".pdf")


def _classify_google_finance_link(
    label: str,
    href: str,
    *,
    include_filings: bool = False,
) -> str | None:
    """Map a Google Finance / Quartr link to a canonical manifest doc_type, or None to skip."""
    cleaned = _clean_label(label)
    if _FILING_LABEL_RX.search(cleaned):
        return "sec_10q" if include_filings else None
    if _SLIDES_LABEL_RX.search(cleaned) or "/conference-calls/" in href.lower():
        return "presentation"
    if _RELEASE_LABEL_RX.search(cleaned):
        return "press_release"
    return None


class _PlaywrightPage(Protocol):
    def goto(self, url: str, *, wait_until: str, timeout: int) -> object: ...

    def wait_for_selector(self, selector: str, *, state: str, timeout: int) -> object: ...

    def evaluate(self, expression: str) -> object: ...


class _PlaywrightContext(Protocol):
    def new_page(self) -> _PlaywrightPage: ...


class _PlaywrightBrowser(Protocol):
    def new_context(self, *, user_agent: str, service_workers: str) -> _PlaywrightContext: ...

    def close(self) -> None: ...


class _ChromiumRuntime(Protocol):
    def launch(self, *, headless: bool, args: list[str]) -> _PlaywrightBrowser: ...


class _PlaywrightRuntime(Protocol):
    chromium: _ChromiumRuntime


class _SyncPlaywrightFactory(Protocol):
    def __call__(self) -> AbstractContextManager[_PlaywrightRuntime]: ...


def _playwright_fetch_rows(url: str, timeout_ms: int) -> list[GoogleFinanceQuarterRow]:
    """Render Google Finance Beta's Earnings tab headlessly and read Previous reports rows."""
    ensure_safe_public_url(url)
    try:
        module = importlib.import_module("playwright.sync_api")
    except ImportError as exc:
        raise RuntimeError(
            "playwright is required for Google Finance IR discovery; install optional extra 'ir'"
        ) from exc
    factory_value = getattr(module, "sync_playwright", None)
    if not callable(factory_value):
        raise RuntimeError("playwright sync_playwright runtime is unavailable")
    sync_playwright = cast(_SyncPlaywrightFactory, factory_value)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[PLAYWRIGHT_NETWORK_LOCKDOWN_ARG, PLAYWRIGHT_NO_PROXY_ARG],
        )
        try:
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                service_workers="block",
            )
            install_public_only_playwright_routing(
                context,
                timeout_s=max(1.0, timeout_ms / 1000.0),
                allow_post_prefixes=("https://www.google.com/finance/beta/_/FinHubUi/data/",),
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_selector(
                    "a[href*='quartr.com']",
                    state="attached",
                    timeout=min(timeout_ms, 15_000),
                )
            except Exception:
                # Some tickers legitimately have no Quartr docs on Google Finance Beta.
                return []
            raw_rows: object = page.evaluate(
                """() => {
                    const out = [];
                    for (const tr of document.querySelectorAll('tr')) {
                        const links = Array.from(tr.querySelectorAll("a[href*='quartr.com']")).map(a => ({
                            label: (a.innerText || a.textContent || '').trim(),
                            href: a.href || ''
                        }));
                        if (links.length > 0) {
                            const cells = Array.from(tr.querySelectorAll('td,th')).map(c => (c.innerText || '').trim());
                            out.push({ quarter_label: cells[0] || '', links });
                        }
                    }
                    return out;
                }"""
            )
        finally:
            browser.close()

    rows: list[GoogleFinanceQuarterRow] = []
    if not isinstance(raw_rows, list):
        return rows
    for raw_item in cast("list[object]", raw_rows):
        if not isinstance(raw_item, dict):
            continue
        item = cast("dict[str, object]", raw_item)
        q_label = str(item.get("quarter_label") or "")
        raw_links = item.get("links")
        if not isinstance(raw_links, list):
            continue
        parsed_links: list[GoogleFinanceQuarterLink] = []
        for raw_link in cast("list[object]", raw_links):
            if not isinstance(raw_link, dict):
                continue
            link_map = cast("dict[str, object]", raw_link)
            href = link_map.get("href")
            if not isinstance(href, str) or not href:
                continue
            parsed_links.append(
                GoogleFinanceQuarterLink(
                    label=str(link_map.get("label") or ""),
                    href=href,
                )
            )
        if parsed_links:
            rows.append(GoogleFinanceQuarterRow(quarter_label=q_label, links=tuple(parsed_links)))
    return rows


def discover_google_finance_inventory(
    *,
    earnings_url: str,
    timeout_ms: int = 30_000,
    include_filings: bool = False,
    fetch_rows: RowFetcher | None = None,
) -> DocumentDiscoveryInventory:
    """Discover Presentation Slides and Earnings Releases from Google Finance Beta."""
    fetcher = fetch_rows or _playwright_fetch_rows
    try:
        rows = fetcher(earnings_url, timeout_ms)
    except Exception as exc:
        return DocumentDiscoveryInventory(
            candidates=(),
            pages=(
                CrawlPageOutcome(
                    page_url=earnings_url,
                    outcome="failed",
                    anchor_count=0,
                    failure_reason=f"google_finance_error:{type(exc).__name__}",
                ),
            ),
            crawl_complete=False,
            crawl_stop_reason="page_failure",
        )

    candidates: list[CandidateDoc] = []
    seen_urls: set[str] = set()
    total_links = 0
    for row in rows:
        year, quarter = _parse_quarter_label(row.quarter_label)
        for link in row.links:
            total_links += 1
            href = link.href.strip()
            if not href or href in seen_urls or not _is_quartr_pdf_url(href):
                continue
            doc_type = _classify_google_finance_link(
                link.label, href, include_filings=include_filings
            )
            if doc_type is None:
                continue
            seen_urls.add(href)
            cleaned_label = _clean_label(link.label)
            filename_hint = urllib.parse.urlparse(href).path.rsplit("/", 1)[-1]
            candidates.append(
                CandidateDoc(
                    url=href,
                    link_text=f"{row.quarter_label} {cleaned_label}".strip(),
                    filename_hint=filename_hint,
                    doc_type_guess=doc_type,
                    year_guess=year,
                    quarter_guess=quarter,
                    source_page=earnings_url,
                )
            )

    return DocumentDiscoveryInventory(
        candidates=tuple(candidates),
        pages=(
            CrawlPageOutcome(
                page_url=earnings_url,
                outcome="ok",
                anchor_count=total_links,
                failure_reason=None,
            ),
        ),
        crawl_complete=True,
        crawl_stop_reason="frontier_exhausted",
    )


__all__ = [
    "GOOGLE_FINANCE_QUARTR_NOTE_PREFIX",
    "GoogleFinanceQuarterLink",
    "GoogleFinanceQuarterRow",
    "discover_google_finance_inventory",
]
