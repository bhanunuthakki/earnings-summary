"""``ir_docs.*``: slide decks from the issuer's own site, else from links on Google Finance.

``sync`` (every loop pass) reads the issuer's results feed or results page (``issuers.json``) for
each reported quarter without a deck. Google Finance lists most other decks as
``files.quartr.com`` PDFs, but it answers an automated browser with a human check, so the kernel
never opens it: ``missing`` names the pages for the owner's own Chrome, driven by an assistant
(``skills/operate``), and ``add`` takes the links read there. Every download goes through a
public-IP-only pinned opener with no proxy, no cookies and bounded bytes; files are kept by
sha256 and extracted at once.
"""

from __future__ import annotations

import datetime as dt
import gzip
import http.client
import io
import ipaddress
import re
import socket
import sqlite3
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Any, cast

import requests
from requests.utils import DEFAULT_CA_BUNDLE_PATH

from kernel import acquire, extract, facts, issuers, transcripts
from kernel.store import KernelStore

SOURCE = "aggregator:google_finance_quartr"
COMPANY_SOURCE = "ir_doc"
PRESENTATION_KIND = "ir_presentation"
DECK_KINDS = (PRESENTATION_KIND, f"legacy:{PRESENTATION_KIND}")
RELEASE_KIND = "ir_press_release"
# The owner's browser read the page and it has no deck for the quarter. The retired headless look
# wrote "not_listed" on coverage rows; those settle nothing, so the name differs.
NOT_LISTED = "not_listed_in_chrome"

_MAX_RESOURCE_BYTES = 128 * 1024 * 1024  # one issuer's decks reach 61 MB
_DEFAULT_TIMEOUT: Any = vars(socket)["_GLOBAL_DEFAULT_TIMEOUT"]
_EXCHANGES = ("NASDAQ", "NYSE", "OTCMKTS")  # tried in turn when issuers.json names none
_QUARTR_HOST_SUFFIX = "quartr.com"
_QUARTER_CELL_RX = re.compile(r"\bQ([1-4])\s+(20\d{2})\b", re.IGNORECASE)
_PUBLISHED_RX = re.compile(r"-(20\d{2}-\d{2}-\d{2})(?:-\d{2}-\d{2}-\d{2})?\.pdf$", re.IGNORECASE)
_PUBLISHED_WITHIN = dt.timedelta(days=95)  # later, the file is the next quarter's
_FOREIGN_RX = re.compile(r"\.[A-Z]{2,}$")  # 9999.HK, not a US share class such as BRK.B
_SLIDES_LABEL_RX = re.compile(r"(?:presentation|slides?|deck|investor\s+update)", re.IGNORECASE)
_DECK_TITLES = (  # the slides, else the supplement an issuer files in their place
    re.compile(r"^(?!.*(?:transcript|remarks|script|webcast)).*(?:presentation|slides)", re.I),
    re.compile(r"^(?:supplemental information|financial supplement)", re.I),
)
_PAGE_WORDS = ("presentation", "supplement")  # the same order, in a results page's links
_RELEASE_LABEL_RX = re.compile(
    r"(?:earnings\s+release|press\s+release|financial\s+results|8-?K)", re.IGNORECASE
)


class UnsafeURLError(requests.exceptions.InvalidURL):
    """Not a safe public HTTP(S) target; the text is the reason's code. It is a ``ValueError``,
    and a request that failed to a caller of ``requests``."""


class OversizeError(requests.RequestException, ValueError):
    """The response is over the caller's byte limit."""


@dataclass(frozen=True, slots=True)
class Synced:
    """What became of one document (``sync``) or one link (``add``)."""

    ticker: str
    period_end: str
    kind: str
    status: str  # acquired | reused | have | not_listed_in_chrome | refused | failed
    document_id: int | None = None
    url: str | None = None
    reason: str | None = None


BytesFetcher = Callable[[str, float], bytes]


# --- Public-IP-only pinned HTTP(S) transport ------------------------------------------------


def _ensure_global_address(address: str) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as exc:
        raise UnsafeURLError("private_address") from exc
    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
    ):
        raise UnsafeURLError("private_address")


def _resolve_public_addresses(
    host: str, port: int
) -> tuple[tuple[int, int, int, tuple[Any, ...]], ...]:
    try:
        resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise UnsafeURLError("unresolved_host") from exc
    if not resolved:
        raise UnsafeURLError("unresolved_host")
    endpoints: list[tuple[int, int, int, tuple[Any, ...]]] = []
    seen: set[tuple[int, tuple[Any, ...]]] = set()
    for family, socktype, proto, _canonname, sockaddr in resolved:
        _ensure_global_address(str(sockaddr[0]))
        key = (family, tuple(sockaddr))
        if key not in seen:
            seen.add(key)
            endpoints.append((family, socktype, proto, tuple(sockaddr)))
    return tuple(endpoints)


def ensure_safe_public_url(url: str) -> str:
    """Return ``url`` unchanged if it is a public HTTP(S) target, else raise."""
    try:
        parsed = urllib.parse.urlparse(url)
        host, port = parsed.hostname or "", parsed.port
    except ValueError as exc:  # a malformed IPv6 host or port
        raise UnsafeURLError("malformed_url") from exc
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError("not_http")
    if not host:
        raise UnsafeURLError("no_host")
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise UnsafeURLError("private_address")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        _resolve_public_addresses(host, port or (443 if parsed.scheme == "https" else 80))
    else:
        _ensure_global_address(host)
    return url


def _connect_public_socket(
    host: str, port: int, *, timeout: Any, source_address: tuple[str, int] | None
) -> socket.socket:
    endpoints = _resolve_public_addresses(host, port)
    last_error: OSError | None = None
    for family, socktype, proto, sockaddr in endpoints:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not _DEFAULT_TIMEOUT:
                sock.settimeout(cast(float | None, timeout))
            if source_address:
                sock.bind(source_address)
            if hasattr(socket, "TCP_NODELAY"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            if sock is not None:
                sock.close()
    if last_error is not None:
        raise last_error
    raise UnsafeURLError("unresolved_host")


class PinnedPublicHTTPConnection(http.client.HTTPConnection):
    """HTTP connection pinned to the same public-IP snapshot it validates."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: Any = _DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        blocksize: int = 8192,
    ) -> None:
        super().__init__(
            host, port, timeout=timeout, source_address=source_address, blocksize=blocksize
        )
        self._public_source_address = source_address

    def connect(self) -> None:
        self.sock = _connect_public_socket(
            self.host, self.port, timeout=self.timeout, source_address=self._public_source_address
        )
        tunnel_host = cast(str | None, getattr(self, "_tunnel_host", None))
        if tunnel_host:
            cast(Callable[[], None], cast(Any, self)._tunnel)()


def trusted_context() -> ssl.SSLContext:
    """Full certificate checks against this machine's roots and the pinned list ``requests`` uses
    for the other downloads: Windows holds only the roots its own software has already met."""
    context = ssl.create_default_context()
    context.load_verify_locations(DEFAULT_CA_BUNDLE_PATH)
    return context


class PinnedPublicHTTPSConnection(PinnedPublicHTTPConnection):
    """HTTPS connection preserving the original hostname for certificate/SNI."""

    default_port = http.client.HTTPS_PORT

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: Any = _DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        context: ssl.SSLContext | None = None,
        blocksize: int = 8192,
        **_kwargs: Any,
    ) -> None:
        super().__init__(
            host, port, timeout=timeout, source_address=source_address, blocksize=blocksize
        )
        self._context = context or trusted_context()

    def connect(self) -> None:
        super().connect()
        tunnel_host = cast(str | None, getattr(self, "_tunnel_host", None))
        assert self.sock is not None
        self.sock = self._context.wrap_socket(self.sock, server_hostname=tunnel_host or self.host)


class _PinnedPublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(PinnedPublicHTTPConnection, req)


class _PinnedPublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        context = cast(ssl.SSLContext | None, getattr(self, "_context", None))
        return self.do_open(PinnedPublicHTTPSConnection, req, context=context)


def safe_redirect_url(current_url: str, location: str) -> str:
    if not location:
        raise UnsafeURLError("no_redirect_target")
    return ensure_safe_public_url(urllib.parse.urljoin(current_url, location))


_MAX_REDIRECT_BODY_BYTES = 64 * 1024


class _GuardedHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
    ) -> Any:
        # Drain at most 64 KiB before delegating so an unbounded redirect body cannot OOM.
        fp.read(_MAX_REDIRECT_BODY_BYTES)
        fp.close()
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        target = safe_redirect_url(req.full_url, newurl)
        following = super().redirect_request(req, fp, code, msg, headers, newurl)
        if following is not None:  # the SEC contact is for SEC alone
            following.add_header("User-Agent", acquire.user_agent(target))
        return following


def build_public_opener() -> urllib.request.OpenerDirector:
    """Build a proxy-free, redirect-guarded opener with DNS-pinned public connections."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedPublicHTTPHandler(),
        _PinnedPublicHTTPSHandler(context=trusted_context()),
        _GuardedHTTPRedirectHandler(),
    )


def _unpacked(body: bytes, encoding: str, max_bytes: int) -> bytes:
    """A response body without its compression, read to one byte over the limit at most. A gzip
    body may hold several members; one that ends early is refused."""
    if not body or encoding.lower() not in {"gzip", "deflate"}:
        return body
    if encoding.lower() == "gzip":
        try:
            return gzip.GzipFile(fileobj=io.BytesIO(body)).read(max_bytes + 1)
        except EOFError as error:
            raise requests.ConnectionError("incomplete_response") from error
    packed = zlib.decompressobj(zlib.MAX_WBITS | 32)
    out = packed.decompress(body, max_bytes + 1)
    if not packed.eof and len(out) <= max_bytes:
        raise requests.ConnectionError("incomplete_response")
    return out


def fetch_public_bytes(
    url: str, timeout_s: float = 30.0, max_bytes: int = _MAX_RESOURCE_BYTES
) -> bytes:
    """Download one public URL through the pinned opener with a strict byte cap. A failure is the
    exception ``requests`` has for it, so a caller handles this fetch and an SEC one alike."""
    url = requests.Request("GET", url).prepare().url or ""  # a scraped link can hold spaces
    ensure_safe_public_url(url)
    headers = {"User-Agent": acquire.user_agent(url), "Accept": "*/*"}
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with build_public_opener().open(req, timeout=timeout_s) as response:
            body = cast(bytes, response.read(max_bytes + 1))
            if response.length and len(body) <= max_bytes:
                raise requests.ConnectionError("incomplete_response")
            if len(body) <= max_bytes:
                body = _unpacked(body, response.headers.get("Content-Encoding", ""), max_bytes)
    except requests.RequestException:
        raise
    except urllib.error.HTTPError as error:
        error.close()
        answer = requests.Response()
        answer.status_code, answer.url = error.code, url
        raise requests.HTTPError(f"HTTP {error.code}", response=answer) from None
    except (OSError, http.client.HTTPException, zlib.error) as error:
        cause = error.reason if isinstance(error, urllib.error.URLError) else error
        if isinstance(cause, requests.RequestException):  # refused when its host was resolved
            raise cause from None
        kind = requests.Timeout if isinstance(cause, TimeoutError) else requests.ConnectionError
        raise kind(type(cause).__name__) from error
    if len(body) > max_bytes:
        raise OversizeError("too_large")
    return body


# --- Quarters ---------------------------------------------------------------------------------


def _month_end(year: int, month: int) -> dt.date:
    following = dt.date(year + (month == 12), month % 12 + 1, 1)
    return following - dt.timedelta(days=1)


def quarter_period_end(year: int, quarter: int, fye_month: int) -> str:
    """Inverse of ``transcripts.fiscal_quarter``: quarter end ISO date for (FY, Q)."""
    month = (fye_month + 3 * quarter - 1) % 12 + 1
    cal_year = year - (1 if month > fye_month else 0)
    return _month_end(cal_year, month).isoformat()


def _is_quartr_pdf_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.port not in (None, 443):  # a malformed port raises ValueError
            return False
        ensure_safe_public_url(url)
    except ValueError:  # UnsafeURLError is one
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not f".{host}".endswith("." + _QUARTR_HOST_SUFFIX):
        return False
    return parsed.path.lower().endswith(".pdf")


def _commit_if_own(store: KernelStore, own: bool) -> None:
    if own and store.in_transaction:
        store.commit()


def _undecked(store: KernelStore, issuer_id: int, since: str) -> set[str] | None:
    """Quarters since ``since`` with a release and no slides, each once under a release's date;
    ``None`` when no release is on file. A deck dated on the calendar quarter end is the deck of
    a 52/53-week release. A carried legacy deck counts once its file is held."""
    release_periods = {
        str(d["period_end"])[:10]
        for d in store.documents(issuer_id=issuer_id, kinds=[acquire.EARNINGS_KIND, RELEASE_KIND])
        if d["period_end"] and str(d["period_end"])[:10] >= since
    }
    if not release_periods:
        return None
    slide_periods = {
        str(d["period_end"])[:10]
        for d in store.documents(issuer_id=issuer_id, kinds=DECK_KINDS)
        if d["period_end"] and _held(d)
    }
    return {
        dates[-1]
        for dates in facts.quarters(release_periods)
        if not any(facts.same_quarter(day, deck) for day in dates for deck in slide_periods)
    }


def _held(document: sqlite3.Row) -> bool:
    return document["kind"] == PRESENTATION_KIND or document["bytes_status"] == "copied"


def _keep(
    store: KernelStore,
    symbol: str,
    period_end: str,
    kind: str,
    source: str,
    url: str,
    source_page: str,
    download: Callable[[], bytes],
) -> Synced:
    """Download one PDF, store it and extract its text; a failure is recorded, not raised."""
    own = not store.in_transaction
    try:
        content = download()
    except Exception as exc:
        reason = f"fetch_failed:{type(exc).__name__}"
        acquire.failed(store, symbol, period_end, kind, reason)
        _commit_if_own(store, own)
        return Synced(symbol, period_end, kind, "failed", url=url, reason=reason)
    if not content.startswith(b"%PDF-"):
        acquire.failed(store, symbol, period_end, kind, "not_a_pdf")
        _commit_if_own(store, own)
        return Synced(symbol, period_end, kind, "failed", url=url, reason="not_a_pdf")
    got = acquire.store_bytes(
        store,
        ticker=symbol,
        source=source,
        kind=kind,
        url=url,
        content=content,
        period_end=period_end,
        source_path=source_page,
    )
    _commit_if_own(store, own)
    status, reason = got.status, got.reason
    if got.document_id is not None and not got.reused:
        try:
            extract.document(store, got.document_id)
            _commit_if_own(store, own)
        except Exception as exc:
            if own and store.in_transaction:
                store.rollback()
            status, reason = "failed", f"extract_failed:{type(exc).__name__}"
    return Synced(symbol, period_end, kind, status, got.document_id, url, reason)


def sync(
    store: KernelStore, ticker: str, *, since: str, fetch_bytes: BytesFetcher | None = None
) -> list[Synced]:
    """The deck of each reported quarter without one, from the issuer's own results feed
    (``q4_feed``, or ``deck_feed`` when only its slides are read) or results page
    (``deck_page``): only the entry that names the quarter. The rest is for ``missing``."""
    symbol = issuers.kernel_ticker(ticker)
    held = issuers.profile(symbol)
    feed, page = held.get("q4_feed") or held.get("deck_feed"), held.get("deck_page")
    issuer_id = store.issuer_id(symbol)
    out: list[Synced] = []
    if issuer_id is None or not (feed or page):
        return out
    download = fetch_bytes or fetch_public_bytes
    fye_month = store.fiscal_year_end_month(issuer_id)
    for period_end in sorted(_undecked(store, issuer_id, since) or ()):
        year, quarter = transcripts.fiscal_quarter(period_end, fye_month)
        try:
            looks = (
                (transcripts.page_links(page, year, quarter, word) for word in _PAGE_WORDS)
                if page
                else (transcripts.feed_links(str(feed), year, quarter, t) for t in _DECK_TITLES)
            )
            pdfs = (
                [u for u in links if urllib.parse.urlparse(u).path.lower().endswith(".pdf")]
                for links in looks
            )
            url = next((found[0] for found in pdfs if found), None)
        except Exception as exc:  # the next pass looks again
            out.append(Synced(symbol, period_end, PRESENTATION_KIND, "failed",
                              reason=f"company_site:{type(exc).__name__}"))  # fmt: skip
            continue
        if url:
            out.append(
                _keep(store, symbol, period_end, PRESENTATION_KIND, COMPANY_SOURCE, url,
                      page or f"https://{feed}/", lambda u=url: download(u, 60.0))
            )  # fmt: skip
    return out


def _reported(store: KernelStore, issuer_id: int, period_end: str) -> str:
    """The day of the quarter's newest earnings release on file."""
    return max(
        (str(d["filed_at"] or d["fetched_at"] or "")[:10]
         for d in store.period_documents(issuer_id, period_end)
         if d["kind"] in (acquire.EARNINGS_KIND, RELEASE_KIND)), default="",
    )  # fmt: skip


def _looked(store: KernelStore, issuer_id: int, period_end: str) -> bool:
    """A look found no deck for the quarter, and it was today or three days or more after its
    release (decks are listed late, so an earlier look does not settle it)."""
    stamp = max(
        (str(c["checked_at"]) for c in store.coverage(issuer_id)
         if (c["document_kind"], c["reason_code"]) == (PRESENTATION_KIND, NOT_LISTED)
         and facts.same_quarter(str(c["period_end"]), period_end)), default=None,
    )  # fmt: skip
    if stamp is None:
        return False
    look = dt.datetime.fromisoformat(stamp)
    released = _reported(store, issuer_id, period_end)
    settled = (look - dt.timedelta(days=3)).date().isoformat() >= released
    return settled or dt.datetime.now(dt.UTC) - look < dt.timedelta(hours=20)


def missing(store: KernelStore, tickers: Sequence[str], *, since: str) -> list[dict[str, Any]]:
    """Reported quarters still without a deck, each with the Google Finance pages to open in the
    owner's browser (``quarters`` as that page prints them; try ``pages`` in turn). Google can
    list an issuer's documents under its other share class, so that page comes last. A name
    listed only abroad has no page to guess, so it is left out."""
    out: list[dict[str, Any]] = []
    for symbol in dict.fromkeys(issuers.kernel_ticker(ticker) for ticker in tickers):
        issuer_id = store.issuer_id(symbol)
        if issuer_id is None:
            continue
        undecked = sorted(_undecked(store, issuer_id, since) or ())
        periods = [day for day in undecked if not _looked(store, issuer_id, day)]
        if not periods:
            continue
        fye_month = store.fiscal_year_end_month(issuer_id)
        named = [transcripts.fiscal_quarter(day, fye_month) for day in periods]
        known = issuers.exchange(symbol)
        classes = [symbol, *(a for a in issuers.ticker_aliases(symbol)[1:] if a.isalpha())]
        if known is None:
            classes = [name for name in classes if not _FOREIGN_RX.search(name)]
        if not classes:
            continue
        pages = list(dict.fromkeys(
            f"https://www.google.com/finance/quote/{name.replace('-', '.')}:{e}/earnings"
            for name in classes for e in ([known] if known else _EXCHANGES)
        ))  # fmt: skip
        out.append({"ticker": symbol, "quarters": [f"Q{q} {y}" for y, q in named],
                    "reported": min(_reported(store, issuer_id, d) for d in periods), "pages": pages})  # fmt: skip
    return out


def _published(url: str) -> dt.date | None:
    """The day in the file's name, as quartr.com writes it."""
    found = _PUBLISHED_RX.search(url)
    try:
        return dt.date.fromisoformat(found.group(1)) if found else None
    except ValueError:
        return None


def add(
    store: KernelStore,
    links: Sequence[Mapping[str, Any]],
    *,
    since: str,
    fetch_bytes: BytesFetcher | None = None,
) -> list[Synced]:
    """Keep what the owner's browser read on Google Finance, one entry per link: ``ticker``,
    ``quarter`` ("Q3 2026"), ``label`` as printed, ``url``. A null ``url`` records that the page
    lists no deck. The entries come from a web page, so only a known name's quartr.com PDF for a
    quarter that lacks it, dated within 95 days after the quarter's end, is downloaded."""
    download = fetch_bytes or fetch_public_bytes
    out: list[Synced] = []
    for entry in links:
        raw = str(entry.get("ticker") or "").strip()
        symbol = issuers.kernel_ticker(raw) if raw else ""
        url = str(entry.get("url") or "").strip().split("?")[0] or None
        label = str(entry.get("label") or "")
        slides = bool(_SLIDES_LABEL_RX.search(label))
        release = not slides and bool(_RELEASE_LABEL_RX.search(label))
        kind = RELEASE_KIND if release else PRESENTATION_KIND
        named = _QUARTER_CELL_RX.search(str(entry.get("quarter") or ""))
        issuer_id = store.issuer_id(symbol)
        if issuer_id is None or named is None:
            reason = "unknown_ticker" if issuer_id is None else "no_quarter"
            out.append(Synced(symbol, "", kind, "refused", url=url, reason=reason))
            continue
        fye_month = store.fiscal_year_end_month(issuer_id)
        period_end = quarter_period_end(int(named.group(2)), int(named.group(1)), fye_month)
        ended, filed = dt.date.fromisoformat(period_end), _published(url or "")
        undecked = next(  # the release's own date, days away for a 52/53-week filer
            (day for day in sorted(_undecked(store, issuer_id, since) or ())
             if facts.same_quarter(day, period_end)), None,
        )  # fmt: skip
        documents = store.period_documents(issuer_id, period_end)
        held = {d["kind"] for d in documents if release or _held(d)}
        status, reason = "refused", None
        if url is None and entry.get("url", "") is not None:
            reason = "no_url"
        elif url is None and (release or undecked is None):
            reason = "no_quarter_without_a_deck"
        elif url is None:
            period_end = undecked or period_end
            own = not store.in_transaction
            acquire.failed(store, symbol, period_end, PRESENTATION_KIND, NOT_LISTED)
            _commit_if_own(store, own)
            status = NOT_LISTED
        elif not _is_quartr_pdf_url(url) or not (release or slides):
            reason = "not_a_quartr_deck_or_release"
        elif filed is None:
            reason = "no_date_in_link"
        elif (undecked or period_end) < since or not ended < filed <= ended + _PUBLISHED_WITHIN:
            reason = "wrong_quarter"
        elif held & set((acquire.EARNINGS_KIND, RELEASE_KIND) if release else DECK_KINDS):
            status = "have"
        else:
            page = f"https://www.google.com/finance/quote/{symbol}"
            fetch = lambda u=url: download(u, 60.0)  # noqa: E731
            out.append(_keep(store, symbol, period_end, kind, SOURCE, url, page, fetch))
            continue
        out.append(Synced(symbol, period_end, kind, status, url=url, reason=reason))
    return out
