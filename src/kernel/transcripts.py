"""``transcripts.sync``: the kernel's own earnings-call transcript discovery and fetch.

A quarter is looked for when the kernel holds its earnings release and no issuer
transcript. Sources, in order:

1. The issuer's Q4 results feed (``issuers.json`` ``q4_feed``, a public JSON list of each
   quarter's documents): every document titled transcript or prepared remarks.
2. The issuer's results page (``transcript_page``): links named transcript and the quarter.
3. roic.ai, an aggregator page with the call's turns, only while no transcript of any
   source is stored for the quarter. It is kept as ``earnings_call_transcript`` with
   source ``aggregator:roic``, so it never ranks as an issuer document.

Bytes are kept by sha256 (``acquire.store_bytes``) and extracted at once. A quarter with
no transcript yet records ``coverage`` failed with a reason; the next pass looks again.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, urljoin

import requests

from kernel import acquire, extract, issuers
from kernel.store import KernelStore

ISSUER_KIND = "ir_transcript"
AGGREGATOR_KIND = "earnings_call_transcript"
AGGREGATOR = "aggregator:roic"
ROIC_URL = "https://www.roic.ai/quote/{ticker}/transcripts/{year}-year/{quarter}-quarter"
FEED_URL = (
    "https://{host}/feed/FinancialReport.svc/GetFinancialReportList?LanguageId=1&year={year}"
    "&reportSubType=&reportTypes=&pageSize=-1&pageNumber=0&tagList=&includeTags=true"
    "&excludeSelection=1"
)
ORDINAL = {1: "First", 2: "Second", 3: "Third", 4: "Fourth"}
TITLE = re.compile(r"(?i)transcript|prepared remarks")
RECHECK_DAYS = 45  # an issuer transcript seldom appears later than this after quarter end
_HREF = re.compile(r"""href=["']([^"'#]+)["']""", re.I)


@dataclass(frozen=True)
class Found:
    ticker: str
    period_end: str
    source: str  # q4_feed | page | roic | none
    status: str  # acquired | reused | failed | have
    document_ids: tuple[int, ...] = ()
    reason: str | None = None


def fiscal_quarter(period_end: str, fye_month: int) -> tuple[int, int]:
    """(fiscal year, quarter) of a quarter end. A fiscal year is named for the calendar
    year it ends in (Veeva's quarter ending 2026-07-31 is Q2 of fiscal 2027). A 52/53-week
    quarter that spills into a month's first nine days belongs to the month before."""
    day = dt.date.fromisoformat(period_end[:10])
    eff = day - dt.timedelta(days=10) if day.day < 10 else day
    quarter = ((eff.month - fye_month - 1) % 12) // 3 + 1
    return eff.year + (eff.month > fye_month), quarter


def feed_links(host: str, year: int, quarter: int, title: re.Pattern[str] = TITLE) -> list[str]:
    """One quarter's documents in a Q4 results feed whose title matches (transcripts and
    prepared remarks when not given)."""
    loaded: object = json.loads(acquire.get(FEED_URL.format(host=host, year=year)))
    reports = (
        cast(dict[str, Any], loaded).get("GetFinancialReportListResult")
        if isinstance(loaded, dict)
        else None
    )
    urls: list[str] = []
    for report in cast(list[dict[str, Any]], reports or []):
        wanted = f"{ORDINAL[quarter]} Quarter"
        if str(report.get("ReportYear")) != str(year) or report.get("ReportSubType") != wanted:
            continue
        for doc in cast(list[dict[str, Any]], report.get("Documents") or []):
            path = str(doc.get("DocumentPath") or "")
            if title.search(str(doc.get("DocumentTitle") or "")) and path.startswith("http"):
                urls.append(path)
    return urls


def page_links(url: str, year: int, quarter: int, word: str = "transcript") -> list[str]:
    """Links on a static results page whose path holds ``word`` and the quarter."""
    html = acquire.get(url).decode("utf-8", "replace")
    yy = f"{year % 100:02d}"
    token = re.compile(
        rf"(?i)(?:\b{quarter}q{yy}\b|q{quarter}[-_ ]?(?:20)?{yy}\b|{year}/q{quarter}\b)"
    )
    return sorted(
        {
            urljoin(url, href)
            for href in _HREF.findall(html)
            if word in unquote(href).lower() and token.search(unquote(href))
        }
    )


def _roic(ticker: str, year: int, quarter: int) -> tuple[str, bytes] | None:
    """The aggregator's call page, or None when it holds no call for the quarter (it answers
    404 for a call not posted yet and for an issuer it never covers)."""
    url = ROIC_URL.format(ticker=ticker.upper(), year=year, quarter=quarter)
    try:
        content = acquire.get(url)
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 404:
            return None
        raise
    return (url, content) if extract.ROIC_TURN in content else None


def _store(
    store: KernelStore,
    ticker: str,
    period_end: str,
    kind: str,
    source: str,
    url: str,
    content: bytes,
) -> acquire.Acquired:
    got = acquire.store_bytes(
        store,
        ticker=ticker,
        source=source,
        kind=kind,
        url=url,
        content=content,
        period_end=period_end,
    )
    if got.document_id is not None and not got.reused:
        extract.document(store, got.document_id)
    return got


def is_call(url: str) -> bool:
    """A call transcript, not prepared remarks (which have no questions and answers)."""
    return "remarks" not in url.lower()


_call = is_call


def _copied(doc: Any) -> bool:
    """True when the kernel holds the document's raw bytes on disk."""
    return doc["bytes_status"] == "copied"


def _issuer_grade(doc: Any) -> bool:
    """True when a held transcript is a copied issuer copy (not a carried legacy stub
    or an aggregator copy)."""
    return (
        _copied(doc) and doc["source"] in acquire.ISSUER_SOURCES and doc["quality_tier"] == "issuer"
    )


def find(store: KernelStore, ticker: str, period_end: str, today: dt.date) -> Found:
    """Look for one quarter's call transcript; store and extract whatever is found. Prepared
    remarks are kept, but the search goes on to the aggregator for the full call."""
    acquire.prescribed(store, ticker, ISSUER_KIND)
    issuer_id = store.ensure_issuer(ticker)
    held = [
        d
        for d in store.period_documents(issuer_id, period_end)
        if d["kind"] in extract.TRANSCRIPT_KINDS and _copied(d)
    ]
    calls = [d for d in held if is_call(str(d["url"] or ""))]
    if any(_issuer_grade(d) for d in calls):
        return Found(ticker, period_end, "none", "have")
    age = (today - dt.date.fromisoformat(period_end)).days
    if calls and age > RECHECK_DAYS:
        return Found(ticker, period_end, "none", "have")
    year, quarter = fiscal_quarter(period_end, store.fiscal_year_end_month(issuer_id))
    profile = issuers.profile(ticker)
    remarks: tuple[int, ...] = ()
    try:
        for source, urls in (
            (
                "q4_feed",
                feed_links(profile["q4_feed"], year, quarter) if "q4_feed" in profile else [],
            ),
            (
                "page",
                page_links(profile["transcript_page"], year, quarter)
                if "transcript_page" in profile
                else [],
            ),
        ):
            got = [
                _store(store, ticker, period_end, ISSUER_KIND, "ir_doc", u, acquire.get(u))
                for u in urls
            ]
            ids = tuple(g.document_id for g in got if g.document_id is not None)
            if ids and any(is_call(u) for u in urls):
                status = "reused" if all(g.reused for g in got) else "acquired"
                return Found(ticker, period_end, source, status, ids)
            remarks += ids
        if calls:
            return Found(ticker, period_end, "roic", "have")
        page = _roic(ticker, year, quarter)
    except (requests.RequestException, ValueError) as error:
        return _missing(store, ticker, period_end, f"fetch_failed:{type(error).__name__}")
    if page is None and remarks:
        return Found(ticker, period_end, "q4_feed", "acquired", remarks, "prepared_remarks_only")
    if page is None:
        return _missing(store, ticker, period_end, "no_transcript_yet")
    got = _store(store, ticker, period_end, AGGREGATOR_KIND, AGGREGATOR, *page)
    ids = (got.document_id,) if got.document_id is not None else ()
    return Found(ticker, period_end, "roic", got.status, remarks + ids)


def _missing(store: KernelStore, ticker: str, period_end: str, reason: str) -> Found:
    acquire.failed(store, ticker, period_end, AGGREGATOR_KIND, reason)
    return Found(ticker, period_end, "none", "failed", reason=reason)


def _near(day: dt.date, dates: list[dt.date], window: int = 10) -> bool:
    return any(abs((day - other).days) <= window for other in dates)


def sync(store: KernelStore, ticker: str, *, since: str, today: dt.date) -> list[Found]:
    """``transcripts.sync``: every quarter since ``since`` with an earnings release or
    admitted quarterly facts (covers Q4s reported in a 40-F/20-F without a separate 6-K)."""
    issuer_id = store.ensure_issuer(ticker)
    ends = sorted(
        {
            str(d["period_end"])[:10]
            for d in store.documents(
                issuer_id=issuer_id, kinds=[acquire.EARNINGS_KIND, "ir_press_release"]
            )
            if d["period_end"] and str(d["period_end"])[:10] >= since
        }
    )
    kept = [dt.date.fromisoformat(end) for end in ends]
    fact_ends = sorted(
        ((end, count) for end, count in store.quarter_ends(issuer_id) if end >= since),
        key=lambda item: (-item[1], item[0]),
    )
    for end, _ in fact_ends:
        day = dt.date.fromisoformat(end)
        if not _near(day, kept):
            ends.append(end)
            kept.append(day)
    ends.sort()
    return [find(store, ticker, end, today) for end in ends]
