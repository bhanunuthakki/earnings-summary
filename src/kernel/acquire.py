"""``acquire.*``: fetch issuer source bytes, keep them by sha256, record the document.

The caller names the source: a URL (an IR press release, slide deck or transcript), the
issuer's SEC companyfacts snapshot, or its SEC earnings filings (``sec_filings``: 8-K item
2.02 exhibits and quarter 6-Ks, discovered from the submissions index, with SEC's
acceptance time as the arrival time), or its latest periodic reports (``sec_reports``: the
primary 10-K/20-F/40-F and 10-Q documents, split into item sections at extraction, and a
40-F's Annual Information Form and MD&A exhibits). What it announced since then
(``sec_announcements``: other material 8-Ks and 6-Ks) is dated by the event, never by a quarter.
An issuer outside SEC names its own results pages in ``issuers.json`` (``ir_releases``). Other
URL discovery is the skill's job. The same bytes fetched twice give one document (two when a 40-F and a 6-K both file them). A
failed fetch is recorded on ``coverage`` with a reason, never as an empty document.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import html
import json
import os
import re
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urljoin, urlparse

import requests

from kernel import filings, issuers, roster, tables
from kernel.store import KernelStore

DEFAULT_USER_AGENT = "counterread-kernel/0.1 (+https://github.com/bhanunuthakki/earnings-summary)"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/"
EARNINGS_KIND = "sec_earnings_filing"
OTHER_FILING_KIND = filings.OTHER_FILING  # an 8-K or 6-K that reports no quarter
# The 8-K items that can change a thesis: agreements, deals, debt, restructuring, impairment,
# delisting, auditors, restatement, leadership, and Reg FD and other events.
MATERIAL_ITEMS = {"1.01", "1.02", "2.01", "2.03", "2.05", "2.06"}
MATERIAL_ITEMS |= {"3.01", "4.01", "4.02", "5.02", "7.01", "8.01"}
REPORT_KINDS = {
    "10-K": "sec_annual_report",
    "20-F": "sec_annual_report",
    "40-F": "sec_annual_report",
    "10-Q": "sec_quarterly_report",
}
REGIME_FORMS = {*REPORT_KINDS, "6-K"}  # the forms that tell a domestic from a foreign filer
ANNUAL_EXHIBIT_KIND = filings.EXHIBIT  # a 40-F's Annual Information Form or annual MD&A
ANNUAL_EXHIBITS, EXHIBIT_LOOKS = 2, 6  # exhibits kept per 40-F, and fetched to find them
# Wording that announces a quarter's results; a filing with none of it (an investor day,
# a monthly revenue report) is kept as ``sec_filing_other``.
RESULTS = re.compile(
    r"(?i)\b(?:(?:first|second|third|fourth|1st|2nd|3rd|4th)[- ]quarter|q[1-4]|[1-4]q\s?\d{2})\b"
    r"[^.]{0,80}?\b(?:results|earnings|financial statements|eps|consolidated report)\b"
    r"|\breports?\b[^.]{0,40}\b(?:first|second|third|fourth)[- ]quarter"
    r"|\b(?:financial|interim|quarterly) report\b"
)
# Issuer-published sources resolve at tier 0 (see facts._tier).
ISSUER_SOURCES = {"sec_xbrl", "sec_edgar", "ir_doc"}


@dataclass(frozen=True)
class Acquired:
    document_id: int | None
    reused: bool
    status: str  # acquired | reused | failed
    reason: str | None = None


MAX_SEC_REDIRECTS = 5
SEC_CONTACT_ENV = "EDGAR_USER_AGENT"  # set by the caller; SEC refuses anonymous agents


class SecContactMissing(requests.RequestException):
    """No SEC contact in the environment, so no request is sent."""


def _is_sec(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return host == "sec.gov" or host.endswith(".sec.gov")


def _is_sec_https(url: str) -> bool:
    return url.startswith("https://") and _is_sec(url)


def _as_sent(url: str) -> str:
    """The address ``requests`` connects to. ``urlparse`` reads the host of
    ``https://evil.example\\@www.sec.gov/`` as SEC's, and ``requests`` as ``evil.example``."""
    return requests.Request("GET", url).prepare().url or ""


def user_agent(url: str) -> str:
    """SEC gets the operator's declared contact; other hosts get a generic agent."""
    if not _is_sec(url):
        return DEFAULT_USER_AGENT
    contact = os.environ.get(SEC_CONTACT_ENV, "").strip()
    if not contact:
        raise SecContactMissing(SEC_CONTACT_ENV)
    return contact


def _get(url: str) -> bytes:
    """SEC's own files by a plain request; any other host's by the pinned public fetch, for its
    address can come from a page or a feed. A redirect may not take the SEC contact elsewhere."""
    url = _as_sent(url)
    if not _is_sec_https(url):
        return _fetch_public(url)
    for _ in range(MAX_SEC_REDIRECTS + 1):
        headers = {"User-Agent": user_agent(url)}
        response = requests.get(url, headers=headers, timeout=60, allow_redirects=False)
        if not response.is_redirect:
            response.raise_for_status()
            return response.content
        url = _as_sent(urljoin(url, response.headers["Location"]))
        if not _is_sec_https(url):
            raise requests.exceptions.InvalidURL("redirect_left_sec")
    raise requests.TooManyRedirects("too_many_redirects")


def get(url: str) -> bytes:
    """One URL's bytes, for a discovery page or feed the caller reads before keeping bytes."""
    return _get(url)


def _write_blob(store: KernelStore, digest: str, content: bytes) -> None:
    blob = store.blob(digest)
    blob.parent.mkdir(parents=True, exist_ok=True)
    if not blob.exists():
        blob.write_bytes(content)


def prescribed(store: KernelStore, ticker: str, kind: str) -> None:
    """Raise before anything is fetched for a company whose list does not get this document."""
    figures = kind in {COMPANYFACTS_KIND, INSTANCE_KIND}
    roster.require(store, ticker, roster.FIGURES if figures else roster.DOCUMENTS)


def store_bytes(
    store: KernelStore,
    *,
    ticker: str,
    source: str,
    kind: str,
    url: str,
    content: bytes,
    period_end: str | None,
    filed_at: str | None = None,
    accession: str | None = None,
    source_path: str | None = None,
) -> Acquired:
    """Keep ``content`` by hash and record one document row (idempotent on the hash). A 40-F's
    annual exhibit keeps its own row beside a 6-K's copy of the same bytes: one is read as the
    year's text and the other as the quarter's, so neither stands in for the other."""
    prescribed(store, ticker, kind)
    issuer_id = store.ensure_issuer(ticker)
    digest = hashlib.sha256(content).hexdigest()
    existing = store.document_by_sha(issuer_id, digest)
    exhibit = kind == ANNUAL_EXHIBIT_KIND
    if existing is not None and (existing["kind"] == ANNUAL_EXHIBIT_KIND) != exhibit:
        same = [d for d in store.documents(issuer_id=issuer_id) if d["sha256"] == digest]
        existing = next((d for d in same if (d["kind"] == ANNUAL_EXHIBIT_KIND) == exhibit), None)
    if existing is not None:
        return Acquired(int(existing["id"]), True, "reused")
    _write_blob(store, digest, content)
    document_id = store.insert_one(
        "documents",
        {
            "issuer_id": issuer_id,
            "source": source,
            "kind": kind,
            "period_end": period_end,
            "url": url,
            "accession": accession,
            "filed_at": filed_at,
            "fetched_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "fetch_status": "ok",
            "sha256": digest,
            "byte_size": len(content),
            "source_path": source_path,
            "bytes_status": "copied",
            "quality_tier": "issuer" if source in ISSUER_SOURCES else None,
        },
    )
    return Acquired(document_id, False, "acquired")


UPLOAD_KINDS = ("ir_press_release", "ir_transcript", "ir_presentation", "ir_other")


def local_file(
    store: KernelStore, *, ticker: str, name: str, content: bytes, kind: str, period_end: str
) -> Acquired:
    """An issuer document the owner holds as a file (legacy ``ir_uploads``): the same blob
    store and extractor as a fetched one. Its locator is ``file:<name>#sha256=<hash>``; only
    the file's base name is kept, never the folder it came from."""
    base = Path(name).name.strip()
    if not base or not content:
        return _failed(store, ticker, period_end, kind, "empty_file")
    digest = hashlib.sha256(content).hexdigest()
    return store_bytes(
        store,
        ticker=ticker,
        source="ir_doc",
        kind=kind,
        url=f"file:{base}#sha256={digest}",
        content=content,
        period_end=period_end,
        source_path=base,
    )


def fetch(
    store: KernelStore,
    *,
    ticker: str,
    url: str,
    kind: str,
    period_end: str,
    source: str = "ir_doc",
) -> Acquired:
    """``acquire.fetch``: one issuer document by URL."""
    prescribed(store, ticker, kind)
    try:
        content = _get(url)
    except requests.RequestException as error:
        return _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
    return store_bytes(
        store,
        ticker=ticker,
        source=source,
        kind=kind,
        url=url,
        content=content,
        period_end=period_end,
    )


MAX_BYTES = 200_000_000


def _fetch_public(url: str) -> bytes:
    """One http(s) file, refusing a loopback or private address at every redirect hop."""
    from kernel import ir_docs  # builds on this module

    return ir_docs.fetch_public_bytes(url, 60.0, MAX_BYTES)


def restore_bytes(
    store: KernelStore,
    *,
    tickers: Sequence[str] | None = None,
    limit: int | None = None,
    fetch: Callable[[str], bytes] = _fetch_public,
) -> dict[str, Any]:
    """Fetch again the carried documents that kept a URL but no bytes, one at a time. The bytes
    are kept only when they hash to the stored ``sha256`` (the file is what the facts cite);
    nothing else on any row changes. Each refusal is reported with its reason."""
    rows = store.documents_missing_bytes(tickers, limit)
    failed: list[dict[str, Any]] = []
    stored = size = 0
    with store.autocommit():
        for row in rows:
            who: dict[str, Any] = {
                "document_id": row["id"],
                "ticker": row["ticker"],
                "url": row["url"],
            }
            try:
                content = fetch(row["url"])
            except requests.HTTPError as error:
                code = error.response.status_code if error.response is not None else 0
                failed.append({**who, "reason": f"http_{code}"})
                continue
            except requests.Timeout:
                failed.append({**who, "reason": "timeout"})
                continue
            except (ValueError, OSError) as error:  # OSError covers requests and DNS failures
                reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                failed.append({**who, "reason": reason})
                continue
            digest = hashlib.sha256(content).hexdigest()
            if digest != row["sha256"]:
                failed.append(
                    {
                        **who,
                        "reason": "sha_mismatch",
                        "fetched_sha256": digest,
                        "bytes": len(content),
                    }
                )
                continue
            _write_blob(store, digest, content)
            store.mark_bytes_kept(int(row["id"]), len(content))
            stored += 1
            size += len(content)
    return {"candidates": len(rows), "stored": stored, "bytes": size, "failed": failed}


@functools.cache
def _ciks() -> dict[str, str]:
    """SEC's ticker map, fetched once per process."""
    loaded: object = json.loads(_get(SEC_TICKERS_URL))
    out: dict[str, str] = {}
    if isinstance(loaded, dict):
        for entry in cast(dict[str, object], loaded).values():
            if isinstance(entry, dict):
                item = cast(dict[str, object], entry)
                out.setdefault(
                    str(item.get("ticker", "")).upper(), f"{int(str(item['cik_str'])):010d}"
                )
    return out


def cik_for(ticker: str) -> str | None:
    return _ciks().get(ticker.upper())


@dataclass(frozen=True)
class Filing:
    accession: str
    form: str
    accepted_at: str
    period_end: str
    inferred: bool = False  # the period comes from the filing date; a results table confirms it
    event_date: str = field(default="", compare=False)  # its period when it reports no quarter


def _month_end(year: int, month: int) -> dt.date:
    following = dt.date(year + (month == 12), month % 12 + 1, 1)
    return following - dt.timedelta(days=1)


def fiscal_month(mmdd: str) -> int:
    """The month a fiscal year closes, from SEC's ``MMDD``. A 52/53-week year that ends in a
    month's first days (TJX ``0201``) closes the month before (as ``store.fiscal_year_end_month``)."""
    month = int(mmdd[:2]) if mmdd[:2].isdigit() and 1 <= int(mmdd[:2]) <= 12 else 12
    early = mmdd[2:4].isdigit() and int(mmdd[2:4]) < 10
    return (month - 2) % 12 + 1 if early else month


def quarter_months(fye_month: int) -> set[int]:
    return {(fye_month + 3 * k - 1) % 12 + 1 for k in range(4)}


def last_quarter_end(day: dt.date, fye_month: int, *, inclusive: bool = False) -> dt.date:
    """The latest fiscal quarter end before ``day`` (or on it, when ``inclusive``)."""
    months = quarter_months(fye_month)
    year, month = day.year, day.month
    while True:
        end = _month_end(year, month)
        if month in months and (end <= day if inclusive else end < day):
            return end
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)


def _items(recent: Mapping[str, Sequence[str]], i: int) -> set[str]:
    """The item numbers SEC lists for an 8-K."""
    return set(recent["items"][i].split(",")) if recent.get("items") else set()


def _event_date(recent: Mapping[str, Sequence[str]], i: int) -> str:
    """The day an 8-K or 6-K is about: its report date, else the day it was filed."""
    try:
        return dt.date.fromisoformat(recent["reportDate"][i]).isoformat()
    except ValueError:
        return recent["filingDate"][i]


def _accepted(recent: Mapping[str, Sequence[str]], i: int) -> str:
    """SEC's acceptance time, else the day of filing."""
    stamp = recent["acceptanceDateTime"][i] or recent["filingDate"][i]
    return stamp.replace(".000Z", "+00:00").replace("Z", "+00:00")


def earnings_filings(submissions: dict[str, Any], *, since: str) -> list[Filing]:
    """Earnings filings in an SEC submissions index, each with the fiscal quarter it reports.

    An 8-K with item 2.02 reports the latest fiscal quarter ended before it was filed. A
    6-K (foreign issuer, no item codes) counts when its report date is a fiscal quarter end
    within 100 days of filing. A 6-K whose report date is only its filing date (FNV's Q3
    2026 release) names no period: it is read as the latest quarter ended before filing,
    and ``sec_filings`` keeps it as an earnings filing only when a table confirms it.
    """
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    fye_month = fiscal_month(str(submissions.get("fiscalYearEnd") or "1231"))
    months = quarter_months(fye_month)
    out: list[Filing] = []
    for i, form in enumerate(recent.get("form", [])):
        filed = dt.date.fromisoformat(recent["filingDate"][i])
        reported = recent["reportDate"][i]
        inferred = False
        if form == "8-K" and "2.02" in _items(recent, i):
            end = last_quarter_end(filed, fye_month)
        elif form == "6-K" and reported and reported != recent["filingDate"][i]:
            end = dt.date.fromisoformat(reported)
            if end.month not in months or end != _month_end(end.year, end.month):
                continue
            if not 0 <= (filed - end).days <= 100:
                continue
        elif form == "6-K":
            end, inferred = last_quarter_end(filed, fye_month), True
        else:
            continue
        if end.isoformat() < since:
            continue
        event = _event_date(recent, i)
        if event == end.isoformat():  # a 6-K dated to its quarter names no event day
            event = filed.isoformat()
        accession, accepted = recent["accessionNumber"][i], _accepted(recent, i)
        out.append(Filing(accession, form, accepted, end.isoformat(), inferred, event))
    return out


def announcements(submissions: dict[str, Any], *, since: str) -> list[Filing]:
    """The 8-Ks with a ``MATERIAL_ITEMS`` item and no results, and the 6-Ks not dated to a quarter
    end, filed after ``since``. Each period is the event's day; an undated 6-K stays as
    ``earnings_filings`` infers it, because only its text tells whether it reports the quarter."""
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    quarterly = {f.accession: f for f in earnings_filings(submissions, since=since)}
    out: list[Filing] = []
    for i, form in enumerate(recent.get("form", [])):
        if form not in ("8-K", "6-K") or recent["filingDate"][i] <= since[:10]:
            continue
        accession = recent["accessionNumber"][i]
        if (known := quarterly.get(accession)) is not None:
            out += [known] if known.inferred else []
        elif form == "6-K" or _items(recent, i) & MATERIAL_ITEMS:
            event = _event_date(recent, i)
            out.append(Filing(accession, form, _accepted(recent, i), event, event_date=event))
    return out


_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_HREF = re.compile(r'href="([^"]+)"', re.I)
_TAG = re.compile(r"<[^>]+>")


def _opening(content: bytes) -> str:
    """The first words of an HTML or text document; none of a PDF."""
    if content[:5] == b"%PDF-":
        return ""
    page = content.decode("utf-8", "replace")
    page = re.sub(r"(?is)<(script|style|ix:header)\b.*?</\1>", " ", page)
    return " ".join(html.unescape(_TAG.sub(" ", page)).split())[: filings.OPENING]


def announces_results(content: bytes) -> bool:
    """True when an HTML or text filing document announces quarterly results."""
    text = html.unescape(_TAG.sub(" ", content.decode("utf-8", "replace")))
    return RESULTS.search(" ".join(text.split())) is not None


def reports_period(content: bytes, period_end: str, fye_month: int) -> bool:
    """True when a table in the document has a column for the period ending at
    ``period_end`` (within 10 days, for a 52/53-week year). A notice of a coming release
    ("to release third quarter results") has none."""
    end = dt.date.fromisoformat(period_end)
    return any(
        cell.months is not None
        and cell.period_end is not None
        and not cell.forecast
        and abs((dt.date.fromisoformat(cell.period_end) - end).days) <= 10
        for table in tables.parse(content.decode("utf-8", "replace"), fye_month=fye_month)
        for cell in table.cells
    )


def filing_kind(
    ticker: str,
    contents: Sequence[tuple[str, bytes]],
    *,
    confirm: str | None = None,
    fye_month: int = 12,
) -> str:
    """A filing is an earnings filing when a document announces results or is a results
    exhibit by the issuer's own filename (NU ``nufs3q26_6k.htm`` states no headline). With
    ``confirm`` (a period inferred from the filing date), a table must also report it."""
    if not any(
        issuers.results_exhibit(ticker, url) or announces_results(content)
        for url, content in contents
    ):
        return OTHER_FILING_KIND
    if confirm is not None and not any(
        reports_period(content, confirm, fye_month) for _, content in contents
    ):
        return OTHER_FILING_KIND
    return EARNINGS_KIND


def _index_documents(index_html: str) -> list[tuple[str, str, str]]:
    """(description, URL, document type) of each readable document in a filing index."""
    found: list[tuple[str, str, str]] = []
    for row in _ROW.findall(index_html):
        cells = [_TAG.sub("", cell).strip() for cell in _CELL.findall(row)]
        href = _HREF.search(row)
        if len(cells) < 4 or href is None:
            continue
        path = href.group(1).removeprefix("/ix?doc=")
        if not path.lower().endswith((".htm", ".html", ".pdf", ".txt")):
            continue
        found.append((html.unescape(cells[1]), f"https://www.sec.gov{path}", cells[3].upper()))
    return found


def exhibit_urls(index_html: str) -> list[str]:
    """The filing's EX-99 exhibits (the release), else its main 6-K or 8-K document."""
    documents = _index_documents(index_html)
    exhibits = [url for _, url, kind in documents if kind.startswith("EX-99")]
    return exhibits or [url for _, url, kind in documents if kind in {"6-K", "8-K"}]


def announcement_urls(index_html: str) -> list[str]:
    """An 8-K's main document, whose items say what happened, before its EX-99 exhibits."""
    main = [url for _, url, kind in _index_documents(index_html) if kind == "8-K"]
    return list(dict.fromkeys([*main, *exhibit_urls(index_html)]))


def annual_exhibits(index_html: str) -> list[tuple[str, str]]:
    """(description and file name, URL) of the EX-99 exhibits that may hold a 40-F's annual
    text: those named as the AIF or MD&A first, then financial ones, and those named as financial
    statements last, HTML before PDF. Consents, certificates and mine notices are left out."""
    named = [
        (f"{description} {url.rsplit('/', 1)[1]}", url)
        for description, url, kind in _index_documents(index_html)
        if kind.startswith("EX-99")
    ]
    return sorted(
        (item for item in named if not filings.not_a_report(item[0])),
        key=lambda item: (
            filings.exhibit_role(item[0], "") is None,
            filings.STATEMENTS.search(item[0]) is not None,
            "financial" not in item[0].lower(),
            not item[1].lower().endswith((".htm", ".html")),
        ),
    )


_INDEXES: ContextVar[dict[str, object] | None] = ContextVar("sec_indexes", default=None)


@contextmanager
def one_index() -> Generator[None]:
    """Inside this block the steps for one issuer share one fetch of its SEC submissions index.
    A failed fetch is not kept, so the next step tries again."""
    token = _INDEXES.set({})
    try:
        yield
    finally:
        _INDEXES.reset(token)


def submissions_index(cik: str) -> object:
    """An issuer's SEC submissions index as parsed JSON."""
    url, held = SEC_SUBMISSIONS_URL.format(cik=f"{int(cik):010d}"), _INDEXES.get()
    if held is not None and url in held:
        return held[url]
    loaded: object = json.loads(_get(url))
    if held is not None:
        held[url] = loaded
    return loaded


def _submissions(
    store: KernelStore, ticker: str, period_end: str, kind: str, cik: str | None
) -> tuple[str, dict[str, Any]] | Acquired:
    """The issuer's SEC submissions index, or a recorded failure. The fiscal year end and the
    name it states are kept on the issuer."""
    prescribed(store, ticker, kind)
    try:
        cik = cik or cik_for(ticker)
        if cik is None:
            return _failed(store, ticker, period_end, kind, "cik_not_found")
        loaded = submissions_index(cik)
    except (requests.RequestException, ValueError) as error:
        return _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
    if not isinstance(loaded, dict):
        return _failed(store, ticker, period_end, kind, "submissions_not_an_object")
    submissions = cast(dict[str, Any], loaded)
    if submissions.get("fiscalYearEnd"):
        store.set_fiscal_year_end(store.ensure_issuer(ticker), str(submissions["fiscalYearEnd"]))
    if submissions.get("name"):
        issuer_id = store.ensure_issuer(ticker)
        store.set_issuer_name(issuer_id, str(submissions["name"]), overwrite=True)
    listed = cast(list[str], submissions.get("filings", {}).get("recent", {}).get("form") or [])
    forms = [form for form in listed if form in REGIME_FORMS]
    if forms:  # the newest decides: an issuer that changed forms still has the old ones listed
        annual = next((form for form in forms if form in ("20-F", "40-F")), "20-F")
        regime = "10-K/10-Q" if forms[0] in ("10-K", "10-Q") else f"{annual}/6-K"
        store.set_issuer_accounting(store.ensure_issuer(ticker), filing_regime=regime)
    return cik, submissions


def sec_reports(
    store: KernelStore, *, ticker: str, today: dt.date, cik: str | None = None
) -> list[Acquired]:
    """``acquire.sec_reports``: the latest annual report and the latest 10-Q filed after it
    (primary documents, and a 40-F's annual exhibits), so research reads the issuer's own
    business, risk and MD&A text. A recent IPO gives its prospectus. What the company announced
    after the newest of them comes too (``announcements``)."""
    loaded = _submissions(store, ticker, today.isoformat(), "sec_annual_report", cik)
    if isinstance(loaded, Acquired):
        return [loaded]
    cik, submissions = loaded
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    chosen: dict[str, int] = {}  # kind -> newest index (the index lists newest first)
    for i, form in enumerate(recent.get("form", [])):
        kind = REPORT_KINDS.get(form)
        if kind and kind not in chosen and recent["primaryDocument"][i]:
            chosen[kind] = i
    annual = chosen.get("sec_annual_report")
    prospectus = filings.recent_ipo(recent.get("form", []), recent.get("filingDate", []), today)
    if prospectus is not None:
        chosen[filings.PROSPECTUS] = prospectus
    if annual is not None and chosen.get("sec_quarterly_report", -1) > annual:
        del chosen["sec_quarterly_report"]  # a 10-Q older than the annual report adds nothing
    if not chosen:
        return [
            _failed(store, ticker, today.isoformat(), "sec_annual_report", "no_periodic_report")
        ]
    out: list[Acquired] = []
    # A foreign filer's newest report is its annual one: look back one reported quarter at most.
    fye_month = fiscal_month(str(submissions.get("fiscalYearEnd") or "1231"))
    since = last_quarter_end(today - dt.timedelta(days=90), fye_month).isoformat()
    for kind, i in chosen.items():
        accession = recent["accessionNumber"][i]
        folder = SEC_ARCHIVE_URL.format(cik=int(cik), folder=accession.replace("-", ""))
        url = folder + recent["primaryDocument"][i]
        period_end = recent["reportDate"][i] or recent["filingDate"][i]
        since = max(since, period_end)
        try:
            content = _get(url)
        except requests.RequestException as error:
            out.append(
                _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
            )
            continue
        accepted = recent["acceptanceDateTime"][i].replace(".000Z", "+00:00").replace("Z", "+00:00")
        out.append(
            store_bytes(
                store,
                ticker=ticker,
                source="sec_edgar",
                kind=kind,
                url=url,
                content=content,
                period_end=period_end,
                filed_at=accepted,
                accession=accession,
            )
        )
        if recent["form"][i].startswith("40-F"):
            out += _annual_exhibits(store, ticker, folder, accession, period_end, accepted)
    for filing in announcements(submissions, since=since):
        out += _keep_filing(store, ticker, cik, filing, fye_month)
    return out


def _annual_exhibits(
    store: KernelStore, ticker: str, folder: str, accession: str, period_end: str, accepted: str
) -> list[Acquired]:
    """The Annual Information Form and annual MD&A filed with a 40-F, whose primary document is
    a cover. An exhibit its index entry does not name is known by the title it opens with. A
    failure here is recorded on the exhibits' own coverage, never on the 40-F."""
    kind, issuer_id = ANNUAL_EXHIBIT_KIND, store.ensure_issuer(ticker)
    held = [
        Acquired(int(d["id"]), True, "reused")
        for d in store.documents(issuer_id=issuer_id, kinds=[kind])
        if d["accession"] == accession
    ]
    if len(held) >= ANNUAL_EXHIBITS:
        return held
    try:
        index = _get(f"{folder}{accession}-index.htm").decode("utf-8", "replace")
    except requests.RequestException as error:
        return [_failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")]
    kept: dict[str, Acquired] = {}
    failures: list[Acquired] = []
    for name, url in annual_exhibits(index)[:EXHIBIT_LOOKS]:
        if len(kept) == ANNUAL_EXHIBITS or filings.exhibit_role(name, "") in kept:
            continue
        try:
            content = _get(url)
        except requests.RequestException as error:
            reason = f"fetch_failed:{type(error).__name__}"
            failures.append(_failed(store, ticker, period_end, kind, reason))
            continue
        role = filings.exhibit_role(name, _opening(content))
        if role is None or role in kept:
            continue
        kept[role] = store_bytes(
            store,
            ticker=ticker,
            source="sec_edgar",
            kind=kind,
            url=url,
            content=content,
            period_end=period_end,
            filed_at=accepted,
            accession=accession,
            source_path=name,
        )
    if not kept and not failures:
        failures.append(_failed(store, ticker, period_end, kind, "no_annual_exhibits"))
    return [*kept.values(), *failures]


INSTANCE_KIND = "sec_xbrl_instance"
INSTANCE_FORMS = {"10-Q", "10-K", "20-F", "40-F", "10-Q/A", "10-K/A", "20-F/A", "40-F/A"}


def instance_url(report_url: str) -> str:
    """EDGAR's extracted XBRL instance beside an inline-XBRL primary document."""
    return re.sub(r"\.htm$", "_htm.xml", report_url)


def sec_instances(
    store: KernelStore, *, ticker: str, since: str, cik: str | None = None
) -> list[Acquired]:
    """``acquire.sec_instances``: the XBRL instance of every periodic report (10-Q, 10-K,
    20-F, 40-F) whose report date is on or after ``since``, unless already kept. The
    instance holds the filing's dimensioned figures (segments, products, areas)."""
    loaded = _submissions(store, ticker, since, INSTANCE_KIND, cik)
    if isinstance(loaded, Acquired):
        return [loaded]
    cik, submissions = loaded
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    inline = recent.get("isInlineXBRL") or []
    out: list[Acquired] = []
    for i, form in enumerate(recent.get("form", [])):
        period_end = recent["reportDate"][i]
        if form not in INSTANCE_FORMS or not period_end or period_end < since:
            continue
        if not recent["primaryDocument"][i].endswith(".htm") or not (i < len(inline) and inline[i]):
            continue  # EDGAR writes the instance beside an inline-XBRL primary document only
        accession = recent["accessionNumber"][i]
        folder = SEC_ARCHIVE_URL.format(cik=int(cik), folder=accession.replace("-", ""))
        url = instance_url(folder + recent["primaryDocument"][i])
        if store.document_by_url(url) is not None:
            continue
        try:
            content = _get(url)
        except requests.RequestException as error:
            reason = f"fetch_failed:{type(error).__name__}"
            out.append(_failed(store, ticker, period_end, INSTANCE_KIND, reason))
            continue
        accepted = recent["acceptanceDateTime"][i].replace(".000Z", "+00:00").replace("Z", "+00:00")
        out.append(
            store_bytes(
                store,
                ticker=ticker,
                source="sec_edgar",
                kind=INSTANCE_KIND,
                url=url,
                content=content,
                period_end=period_end,
                filed_at=accepted,
                accession=accession,
            )
        )
    return out


def sec_filings(
    store: KernelStore, *, ticker: str, since: str, cik: str | None = None
) -> list[Acquired]:
    """``acquire.sec_filings``: earnings filings since ``since`` that the kernel lacks.

    A filing is kept whole or not at all, so a partial fetch is retried next run. Its kind
    is ``sec_earnings_filing`` only when a document in it announces quarterly results. An
    issuer with results pages in ``issuers.json`` files nothing with SEC: those pages stand
    in (``ir_releases``).
    """
    if issuers.results_pages(ticker):
        return ir_releases(store, ticker=ticker, since=since, today=dt.date.today())
    if not issuers.is_sec_filer(ticker):
        return [Acquired(None, False, "skipped", reason="manual_non_sec_issuer")]
    loaded = _submissions(store, ticker, since, EARNINGS_KIND, cik)
    if isinstance(loaded, Acquired):
        return [loaded]
    cik, submissions = loaded
    fye_month = fiscal_month(str(submissions.get("fiscalYearEnd") or "1231"))
    out: list[Acquired] = []
    for filing in earnings_filings(submissions, since=since):
        out += _keep_filing(store, ticker, cik, filing, fye_month)
    return out


def sec_announcements(
    store: KernelStore, *, ticker: str, since: str, cik: str | None = None
) -> list[Acquired]:
    """``acquire.sec_announcements``: the ``announcements`` since ``since`` that the kernel lacks."""
    if issuers.results_pages(ticker) or not issuers.is_sec_filer(ticker):
        return []
    loaded = _submissions(store, ticker, since, OTHER_FILING_KIND, cik)
    if isinstance(loaded, Acquired):
        return [loaded]
    cik, submissions = loaded
    fye_month = fiscal_month(str(submissions.get("fiscalYearEnd") or "1231"))
    out: list[Acquired] = []
    for filing in announcements(submissions, since=since):
        out += _keep_filing(store, ticker, cik, filing, fye_month)
    return out


def _keep_filing(
    store: KernelStore, ticker: str, cik: str, filing: Filing, fye_month: int
) -> list[Acquired]:
    """One 8-K or 6-K that is not held yet, kept whole or not at all. One that proves to report no
    quarter is dated by its event."""
    if store.document_by_accession(filing.accession) is not None:
        return []
    announced = filing.period_end == filing.event_date
    kind = OTHER_FILING_KIND if announced else EARNINGS_KIND
    folder = SEC_ARCHIVE_URL.format(cik=int(cik), folder=filing.accession.replace("-", ""))
    try:
        index = _get(f"{folder}{filing.accession}-index.htm").decode("utf-8", "replace")
        urls = announcement_urls(index) if announced else exhibit_urls(index)
        contents = [(url, _get(url)) for url in urls]
    except requests.RequestException as error:
        reason = f"fetch_failed:{type(error).__name__}"
        return [_failed(store, ticker, filing.period_end, kind, reason)]
    if not announced:
        confirm = filing.period_end if filing.inferred else None
        kind = filing_kind(ticker, contents, confirm=confirm, fye_month=fye_month)
    own = not store.in_transaction  # one filing's documents commit together
    if own:
        store.begin()
    out = [
        store_bytes(
            store,
            ticker=ticker,
            source="sec_edgar",
            kind=kind,
            url=url,
            content=content,
            period_end=filing.event_date if kind == OTHER_FILING_KIND else filing.period_end,
            filed_at=filing.accepted_at,
            accession=filing.accession,
        )
        for url, content in contents
    ]
    if own:
        store.commit()
    return out


_ANCHOR = re.compile(r"<a\b[^>]*?href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", re.S | re.I)


def page_links(page_html: str, base: str, pattern: str) -> list[str]:
    """Absolute URLs of the page's links whose visible text matches ``pattern``."""
    wanted = re.compile(pattern, re.IGNORECASE)
    found: list[str] = []
    for href, text in _ANCHOR.findall(page_html):
        label = " ".join(html.unescape(_TAG.sub(" ", text)).split())
        url = urljoin(base, html.unescape(href))
        if wanted.search(label) and url not in found:
            found.append(url)
    return found


def _quarter_ends_since(latest: dt.date, since: str, fye_month: int) -> list[dt.date]:
    """Ended fiscal quarters from ``latest`` back through ``since`` (inclusive)."""
    if latest.isoformat() < since:
        return []
    ends = [latest]
    if not since:
        return ends
    while True:
        prev = last_quarter_end(ends[-1], fye_month)
        if prev.isoformat() < since or prev.year < 1990:
            break
        ends.append(prev)
    return ends


def ir_releases(store: KernelStore, *, ticker: str, since: str, today: dt.date) -> list[Acquired]:
    """``acquire.ir_releases``: releases for ended fiscal quarters from the issuer's own results
    page (``issuers.json`` ``results_pages``: per fiscal quarter, a page URL optionally with
    ``{year}``, the link text to keep, and the document kind). Pages whose URL template includes
    ``{year}`` iterate ended quarters from ``since`` through the latest ended quarter; static
    pages without ``{year}`` read the latest ended quarter only so a single-release index page
    is never filed under another quarter. A quarter already held is not fetched again. No
    matching link is a recorded failure."""
    prescribed(store, ticker, "ir_press_release")
    issuer_id = store.ensure_issuer(ticker)
    stated = issuers.profile(ticker).get("fiscal_year_end")
    if stated:
        store.set_fiscal_year_end(issuer_id, stated)
    fye_month = store.fiscal_year_end_month(issuer_id)
    latest = last_quarter_end(today, fye_month, inclusive=True)
    ends = _quarter_ends_since(latest, since, fye_month)
    if not ends:
        return []
    pages = issuers.results_pages(ticker)
    out: list[Acquired] = []
    for end in ends:
        period_end = end.isoformat()
        quarter = ((end.month - fye_month - 1) % 12) // 3 + 1
        entries = [
            e
            for e in pages
            if e.get("quarter") == str(quarter) and (end == latest or "{year}" in e["page"])
        ]
        for entry in entries:
            kind = entry.get("kind", "ir_press_release")
            held = store.period_documents(issuer_id, period_end)
            if any(d["kind"] == kind and d["source"] == "ir_doc" for d in held):
                continue
            page = entry["page"].format(year=end.year)
            try:
                urls = page_links(get(page).decode("utf-8", "replace"), page, entry["link"])
            except requests.RequestException as error:
                out.append(
                    _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
                )
                continue
            if not urls:
                out.append(_failed(store, ticker, period_end, kind, "no_results_link"))
            out += [
                fetch(store, ticker=ticker, url=url, kind=kind, period_end=period_end)
                for url in urls
            ]
    return out


COMPANYFACTS_KIND = "sec_companyfacts_snapshot"


def _companyfacts_current(store: KernelStore, ticker: str, cik: str, now: dt.datetime) -> bool:
    """The held snapshot was checked under 20 hours ago and SEC lists no XBRL filing since a day
    before that check (SEC can add a filing's facts after it lists the filing)."""
    checked = store.last_acquired(store.ensure_issuer(ticker), COMPANYFACTS_KIND)
    if checked is None or now - dt.datetime.fromisoformat(checked) > dt.timedelta(hours=20):
        return False
    edge = (dt.datetime.fromisoformat(checked) - dt.timedelta(days=1)).isoformat()[:16]
    try:
        index = cast(dict[str, Any], submissions_index(cik))
        recent = cast(Mapping[str, Sequence[Any]], index["filings"]["recent"])
        listed = list(zip(recent["isXBRL"], recent["acceptanceDateTime"], strict=True))
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return False  # the index cannot tell: read the facts
    return not any(xbrl and str(accepted)[:16] >= edge for xbrl, accepted in listed)


def sec_sync(
    store: KernelStore,
    *,
    ticker: str,
    period_end: str,
    cik: str | None = None,
    if_filed: bool = False,
) -> Acquired:
    """``acquire.sec_sync``: the issuer's SEC XBRL companyfacts snapshot. It is SEC's largest
    file, so with ``if_filed`` it is ``unchanged`` and not fetched until SEC lists a new XBRL
    filing. It is still read once a day, because SEC can correct it with no new filing."""
    kind, now = COMPANYFACTS_KIND, dt.datetime.now(dt.UTC)
    if not issuers.is_sec_filer(ticker):
        return Acquired(None, False, "skipped", reason="non_sec_issuer")
    prescribed(store, ticker, kind)
    try:
        cik = cik or cik_for(ticker)
        if cik is None:
            return _failed(store, ticker, period_end, kind, "cik_not_found")
        if if_filed and _companyfacts_current(store, ticker, cik, now):
            return Acquired(None, True, "unchanged")
        url = SEC_COMPANYFACTS_URL.format(cik=f"{int(cik):010d}")
        content = _get(url)
    except requests.RequestException as error:
        return _failed(store, ticker, period_end, kind, f"fetch_failed:{type(error).__name__}")
    got = store_bytes(
        store,
        ticker=ticker,
        source="sec_xbrl",
        kind=kind,
        url=url,
        content=content,
        period_end=period_end,
    )
    if got.reused and got.document_id is not None and store.document_has_content(got.document_id):
        (held,) = store.documents_by_id([got.document_id])
        store.set_coverage(
            {
                "issuer_id": int(held["issuer_id"]),
                "period_end": str(held["period_end"]),
                "document_kind": kind,
                "acquisition_status": "acquired",
                "extraction_status": "extracted",
                "document_id": got.document_id,
                "checked_at": now.isoformat(timespec="seconds"),
            }
        )
    return got


def failed(store: KernelStore, ticker: str, period_end: str, kind: str, reason: str) -> Acquired:
    """Record a failed acquisition on ``coverage``; nothing is stored as a document."""
    return _failed(store, ticker, period_end, kind, reason)


def _failed(store: KernelStore, ticker: str, period_end: str, kind: str, reason: str) -> Acquired:
    store.set_coverage(
        {
            "issuer_id": store.ensure_issuer(ticker),
            "period_end": period_end,
            "document_kind": kind,
            "acquisition_status": "failed",
            "extraction_status": "not_attempted",
            "document_id": None,
            "reason_code": reason,
            "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
    )
    return Acquired(None, False, "failed", reason)


PROXY_KIND = "sec_proxy_statement"


def sec_proxy(
    store: KernelStore, *, ticker: str, today: dt.date, cik: str | None = None
) -> Acquired:
    """``acquire.sec_proxy``: the latest DEF 14A primary document (executive pay, for the
    exec-pay lens). A foreign private issuer files none: that is a recorded ``no_proxy``."""
    loaded = _submissions(store, ticker, today.isoformat(), PROXY_KIND, cik)
    if isinstance(loaded, Acquired):
        return loaded
    cik, submissions = loaded
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    found = [i for i, form in enumerate(recent.get("form", [])) if form == "DEF 14A"]
    if not found or not recent["primaryDocument"][found[0]]:
        return _failed(store, ticker, today.isoformat(), PROXY_KIND, "no_proxy")
    i = found[0]
    accession, filed = recent["accessionNumber"][i], recent["filingDate"][i]
    folder = SEC_ARCHIVE_URL.format(cik=int(cik), folder=accession.replace("-", ""))
    url = folder + recent["primaryDocument"][i]
    try:
        content = _get(url)
    except requests.RequestException as error:
        return _failed(store, ticker, filed, PROXY_KIND, f"fetch_failed:{type(error).__name__}")
    accepted = recent["acceptanceDateTime"][i].replace(".000Z", "+00:00").replace("Z", "+00:00")
    return store_bytes(
        store,
        ticker=ticker,
        source="sec_edgar",
        kind=PROXY_KIND,
        url=url,
        content=content,
        period_end=filed,
        filed_at=accepted,
        accession=accession,
    )
