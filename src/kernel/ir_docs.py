"""``ir_docs.*``: Google Finance Beta (``files.quartr.com``) IR document discovery and sync.

Renders ``https://www.google.com/finance/beta/quote/{SYMBOL}:{EXCHANGE}?tab=earnings``
in headless Playwright under strict network lockdown (public-IP-only pinned transport,
no proxy, no cookies/auth, bounded response bytes, WebSockets closed) with an explicit
read-only POST allowlist for ``https://www.google.com/finance/beta/_/FinHubUi/data/`` so
the ``Previous reports`` table hydrates.

Extracts direct ``files.quartr.com`` PDFs for **Presentation Slides** (``ir_presentation``)
and **Earnings Releases** (``ir_press_release``), skips SEC filings by default (EDGAR owns
those directly), stores bytes by sha256 with ``source="aggregator:google_finance_quartr"``
and ``source_path=<google finance earnings url>``, and runs ``extract.document``.
"""

from __future__ import annotations

import datetime as dt
import http.client
import importlib
import ipaddress
import re
import socket
import sqlite3
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import IO, Any, Protocol, cast

from requests.utils import DEFAULT_CA_BUNDLE_PATH

from kernel import acquire, extract, issuers, transcripts
from kernel.store import KernelStore

SOURCE = "aggregator:google_finance_quartr"
COMPANY_SOURCE = "ir_doc"
PRESENTATION_KIND = "ir_presentation"
DECK_KINDS = (PRESENTATION_KIND, f"legacy:{PRESENTATION_KIND}")
RELEASE_KIND = "ir_press_release"
FILING_KIND = "sec_10q"

PLAYWRIGHT_NETWORK_LOCKDOWN_ARG = "--host-resolver-rules=MAP * ~NOTFOUND"
PLAYWRIGHT_NO_PROXY_ARG = "--no-proxy-server"
GOOGLE_FINANCE_POST_PREFIX = "https://www.google.com/finance/beta/_/FinHubUi/data/"
_MAX_RESOURCE_BYTES = 32 * 1024 * 1024
_DEFAULT_TIMEOUT: Any = vars(socket)["_GLOBAL_DEFAULT_TIMEOUT"]
_FORWARD_HEADERS = frozenset(
    {
        "accept",
        "accept-language",
        "content-type",
        "if-modified-since",
        "if-none-match",
        "range",
        "user-agent",
    }
)
_SUPPORTED_EXCHANGES = {"NASDAQ": "NASDAQ", "NYSE": "NYSE"}
_QUARTR_HOST_SUFFIX = "quartr.com"
_QUARTER_CELL_RX = re.compile(r"\bQ([1-4])\s+(20\d{2})\b", re.IGNORECASE)
_FILING_LABEL_RX = re.compile(
    r"\b(?:10-?Q|10-?K|20-?F|quarterly\s+report|annual\s+report)\b", re.IGNORECASE
)
_SLIDES_LABEL_RX = re.compile(r"(?:presentation|slides?|deck|investor\s+update)", re.IGNORECASE)
_DECK_TITLES = (  # the slides, else the supplement an issuer files in their place
    re.compile(r"^(?!.*(?:transcript|remarks|script|webcast)).*(?:presentation|slides)", re.I),
    re.compile(r"^supplemental information", re.I),
)
_RELEASE_LABEL_RX = re.compile(
    r"(?:earnings\s+release|press\s+release|financial\s+results|8-?K)", re.IGNORECASE
)
_MATERIAL_ICON_PREFIX_RX = re.compile(
    r"^(?:account_balance|monitoring|slide_library|description|article|picture_as_pdf)\s*",
    re.IGNORECASE,
)


class UnsafeURLError(ValueError):
    """Raised when a URL is not a safe public HTTP(S) target."""


@dataclass(frozen=True, slots=True)
class QuarterLink:
    """One outbound document link extracted from a Google Finance earnings row."""

    label: str
    href: str


@dataclass(frozen=True, slots=True)
class QuarterRow:
    """One ``Previous reports`` table row on Google Finance Beta."""

    quarter_label: str
    links: tuple[QuarterLink, ...]


@dataclass(frozen=True, slots=True)
class Candidate:
    """One filtered ``files.quartr.com`` PDF candidate."""

    url: str
    kind: str  # ir_presentation | ir_press_release | sec_10q
    year: int | None
    quarter: int | None
    label: str
    source_page: str


@dataclass(frozen=True, slots=True)
class Discovery:
    """Outcome of discovering Google Finance Beta Quartr links for one issuer."""

    source_page: str
    candidates: tuple[Candidate, ...]
    ok: bool
    anchor_count: int = 0
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class Synced:
    """Per-document sync outcome returned by ``ir_docs.sync``."""

    ticker: str
    period_end: str
    kind: str
    status: str  # acquired | reused | have | failed
    document_id: int | None = None
    url: str | None = None
    reason: str | None = None


RowFetcher = Callable[[str, int], list[QuarterRow]]
BytesFetcher = Callable[[str, float], bytes]


# --- Public-IP-only pinned HTTP(S) and Playwright transport --------------------------------


def _ensure_global_address(address: str, *, url: str) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as exc:
        raise UnsafeURLError(f"unparseable resolved address blocked: {url!r}") from exc
    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
    ):
        raise UnsafeURLError(f"non-public host blocked: {url!r}")


def _resolve_public_addresses(
    host: str, port: int, *, url: str
) -> tuple[tuple[int, int, int, tuple[Any, ...]], ...]:
    try:
        resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise UnsafeURLError(f"host resolution failed: {url!r}") from exc
    if not resolved:
        raise UnsafeURLError(f"host resolved to no addresses: {url!r}")
    endpoints: list[tuple[int, int, int, tuple[Any, ...]]] = []
    seen: set[tuple[int, tuple[Any, ...]]] = set()
    for family, socktype, proto, _canonname, sockaddr in resolved:
        _ensure_global_address(str(sockaddr[0]), url=url)
        key = (family, tuple(sockaddr))
        if key not in seen:
            seen.add(key)
            endpoints.append((family, socktype, proto, tuple(sockaddr)))
    return tuple(endpoints)


def ensure_safe_public_url(url: str) -> str:
    """Return ``url`` unchanged if it is a public HTTP(S) target, else raise."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"non-http(s) URL scheme blocked: {url!r}")
    host = parsed.hostname or ""
    if not host:
        raise UnsafeURLError(f"URL has no host: {url!r}")
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise UnsafeURLError(f"loopback host blocked: {url!r}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        _resolve_public_addresses(host, port, url=url)
    else:
        _ensure_global_address(host, url=url)
    return url


def _connect_public_socket(
    host: str, port: int, *, timeout: Any, source_address: tuple[str, int] | None
) -> socket.socket:
    endpoints = _resolve_public_addresses(host, port, url=f"tcp://{host}:{port}")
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
    raise UnsafeURLError(f"host resolved to no connectable public address: {host!r}")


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
        raise UnsafeURLError("redirect response has no Location header")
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
        safe_redirect_url(req.full_url, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_public_opener() -> urllib.request.OpenerDirector:
    """Build a proxy-free, redirect-guarded opener with DNS-pinned public connections."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedPublicHTTPHandler(),
        _PinnedPublicHTTPSHandler(context=trusted_context()),
        _GuardedHTTPRedirectHandler(),
    )


def fetch_public_bytes(url: str, timeout_s: float = 30.0) -> bytes:
    """Download one public URL through the pinned opener with a strict byte cap."""
    ensure_safe_public_url(url)
    req = urllib.request.Request(
        url, headers={"User-Agent": acquire.DEFAULT_USER_AGENT}, method="GET"
    )
    with build_public_opener().open(req, timeout=timeout_s) as response:
        body = cast(bytes, response.read(_MAX_RESOURCE_BYTES + 1))
    if len(body) > _MAX_RESOURCE_BYTES:
        raise ValueError(f"response exceeded {_MAX_RESOURCE_BYTES} bytes: {url!r}")
    return body


def install_public_only_routing(
    context: Any,
    *,
    timeout_s: float,
    allow_post_prefixes: tuple[str, ...] = (),
) -> None:
    """Fulfil browser requests through the pinned public opener; fail closed otherwise."""

    def _route_public_request(route: Any) -> None:
        request = route.request
        method = str(request.method).upper()
        url = str(request.url)
        post_allowed = method == "POST" and any(url.startswith(p) for p in allow_post_prefixes)
        if method not in {"GET", "HEAD"} and not post_allowed:
            route.abort("blockedbyclient")
            return
        try:
            ensure_safe_public_url(url)
            headers = {
                str(key): str(value)
                for key, value in dict(request.headers).items()
                if str(key).lower() in _FORWARD_HEADERS
            }
            data = getattr(request, "post_data_buffer", None) if post_allowed else None
            pinned = urllib.request.Request(url, data=data, headers=headers, method=method)
            with build_public_opener().open(
                pinned, timeout=min(max(timeout_s, 1.0), 15.0)
            ) as response:
                body = response.read(_MAX_RESOURCE_BYTES + 1)
                if len(body) > _MAX_RESOURCE_BYTES:
                    route.abort("blockedbyclient")
                    return
                resp_headers = {
                    str(key): str(value)
                    for key, value in response.headers.items()
                    if str(key).lower() not in {"content-length", "transfer-encoding"}
                }
                route.fulfill(status=response.status, headers=resp_headers, body=body)
        except urllib.error.HTTPError as exc:
            try:
                if 300 <= exc.code < 400 and exc.code != http.client.NOT_MODIFIED:
                    try:
                        safe_redirect_url(url, exc.headers.get("Location", ""))
                    except UnsafeURLError:
                        route.abort("blockedbyclient")
                        return
                body = exc.read(_MAX_RESOURCE_BYTES + 1)
                if len(body) > _MAX_RESOURCE_BYTES:
                    route.abort("blockedbyclient")
                    return
                resp_headers = {
                    str(key): str(value)
                    for key, value in exc.headers.items()
                    if str(key).lower() not in {"content-length", "transfer-encoding"}
                }
                route.fulfill(status=exc.code, headers=resp_headers, body=body)
            finally:
                exc.close()
        except (UnsafeURLError, urllib.error.URLError, OSError, ValueError):
            route.abort("blockedbyclient")

    context.route("**/*", _route_public_request)
    route_ws = getattr(context, "route_web_socket", None)
    if not callable(route_ws):
        raise RuntimeError("Playwright >=1.48 is required for fail-closed WebSocket routing")

    def _block_ws(ws: Any) -> None:
        ws.close(code=1008, reason="blocked")

    route_ws("**/*", _block_ws)


# --- Google Finance Beta discovery ---------------------------------------------------------


def earnings_url(ticker: str, *, exchange: str | None = None) -> str | None:
    """Google Finance Beta Earnings tab URL for a verified NASDAQ/NYSE ticker, else None."""
    cleaned = ticker.strip().upper()
    if not cleaned:
        return None
    raw_exchange = exchange if exchange is not None else issuers.exchange(cleaned)
    if not raw_exchange:
        return None
    suffix = _SUPPORTED_EXCHANGES.get(raw_exchange.strip().upper())
    if suffix is None:
        return None
    symbol = cleaned.replace("-", ".")
    return f"https://www.google.com/finance/beta/quote/{symbol}:{suffix}?tab=earnings"


def _month_end(year: int, month: int) -> dt.date:
    following = dt.date(year + (month == 12), month % 12 + 1, 1)
    return following - dt.timedelta(days=1)


def quarter_period_end(year: int, quarter: int, fye_month: int) -> str:
    """Inverse of ``transcripts.fiscal_quarter``: quarter end ISO date for (FY, Q)."""
    month = (fye_month + 3 * quarter - 1) % 12 + 1
    cal_year = year - (1 if month > fye_month else 0)
    return _month_end(cal_year, month).isoformat()


def _clean_label(raw: str) -> str:
    return _MATERIAL_ICON_PREFIX_RX.sub("", " ".join(raw.split())).strip()


def _parse_quarter_label(label: str) -> tuple[int | None, int | None]:
    match = _QUARTER_CELL_RX.search(label)
    return (int(match.group(2)), int(match.group(1))) if match else (None, None)


def _is_quartr_pdf_url(url: str) -> bool:
    try:
        ensure_safe_public_url(url)
    except (UnsafeURLError, ValueError):
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host == _QUARTR_HOST_SUFFIX or host.endswith("." + _QUARTR_HOST_SUFFIX)):
        return False
    return parsed.path.lower().endswith(".pdf")


def _classify_link(label: str, href: str, *, include_filings: bool = False) -> str | None:
    cleaned = _clean_label(label)
    if _FILING_LABEL_RX.search(cleaned):
        return FILING_KIND if include_filings else None
    if _SLIDES_LABEL_RX.search(cleaned) or "/conference-calls/" in href.lower():
        return PRESENTATION_KIND
    if _RELEASE_LABEL_RX.search(cleaned):
        return RELEASE_KIND
    return None


class _PlaywrightPage(Protocol):
    def goto(self, url: str, *, wait_until: str, timeout: int) -> object: ...
    def wait_for_selector(self, selector: str, *, state: str, timeout: int) -> object: ...
    def evaluate(self, expression: str) -> object: ...


class _PlaywrightContext(Protocol):
    def route(self, url: object, handler: Callable[[Any], None]) -> None: ...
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


NOT_LISTED = "not_listed"  # the page was read and has no deck for some quarter
BLOCKED = "source_blocks_automation"  # Google asks for a human check: stop, never work round it
UNAVAILABLE = "playwright_unavailable"
_HUMAN_CHECK = re.compile(r"^https://www\.google\.com/(?:sgsync|sorry)\b")


def _playwright_fetch_rows(url: str, timeout_ms: int) -> list[QuarterRow]:
    """Render Google Finance Beta's Earnings tab headlessly and read Previous reports rows."""
    try:
        module = importlib.import_module("playwright.sync_api")
    except ImportError as exc:
        raise RuntimeError("playwright_unavailable") from exc
    factory_value = getattr(module, "sync_playwright", None)
    if not callable(factory_value):
        raise RuntimeError("playwright_unavailable")
    ensure_safe_public_url(url)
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
            install_public_only_routing(
                context,
                timeout_s=max(1.0, timeout_ms / 1000.0),
                allow_post_prefixes=(GOOGLE_FINANCE_POST_PREFIX,),
            )
            refused: list[str] = []

            def _stop(route: Any) -> None:
                refused.append(str(route.request.url))
                route.abort("blockedbyclient")

            context.route(_HUMAN_CHECK, _stop)  # the last route added is tried first
            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            except Exception:
                if refused:
                    raise RuntimeError(BLOCKED) from None
                raise
            for _ in range(max(1, min(timeout_ms, 15_000) // 1_000)):
                try:
                    page.wait_for_selector("a[href*='quartr.com']", state="attached", timeout=1_000)
                    break
                except Exception:
                    if refused:
                        raise RuntimeError(BLOCKED) from None
            else:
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

    rows: list[QuarterRow] = []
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
        parsed_links: list[QuarterLink] = []
        for raw_link in cast("list[object]", raw_links):
            if not isinstance(raw_link, dict):
                continue
            link_map = cast("dict[str, object]", raw_link)
            href = link_map.get("href")
            if isinstance(href, str) and href:
                parsed_links.append(QuarterLink(label=str(link_map.get("label") or ""), href=href))
        if parsed_links:
            rows.append(QuarterRow(quarter_label=q_label, links=tuple(parsed_links)))
    return rows


def discover(
    *,
    earnings_url: str,
    include_filings: bool = False,
    timeout_ms: int = 30_000,
    fetch_rows: RowFetcher | None = None,
) -> Discovery:
    """Discover Presentation Slides and Earnings Releases from Google Finance Beta."""
    fetcher = fetch_rows or _playwright_fetch_rows
    try:
        rows = fetcher(earnings_url, timeout_ms)
    except Exception as exc:
        reason = (
            str(exc)
            if str(exc) in {UNAVAILABLE, BLOCKED}
            else f"google_finance_error:{type(exc).__name__}"
        )
        return Discovery(source_page=earnings_url, candidates=(), ok=False, failure_reason=reason)

    candidates: list[Candidate] = []
    seen_urls: set[str] = set()
    total_links = 0
    for row in rows:
        year, quarter = _parse_quarter_label(row.quarter_label)
        for link in row.links:
            total_links += 1
            href = link.href.strip()
            if not href or href in seen_urls or not _is_quartr_pdf_url(href):
                continue
            kind = _classify_link(link.label, href, include_filings=include_filings)
            if kind is None:
                continue
            seen_urls.add(href)
            cleaned = _clean_label(link.label)
            candidates.append(
                Candidate(
                    url=href,
                    kind=kind,
                    year=year,
                    quarter=quarter,
                    label=f"{row.quarter_label} {cleaned}".strip(),
                    source_page=earnings_url,
                )
            )
    return Discovery(
        source_page=earnings_url,
        candidates=tuple(candidates),
        ok=True,
        anchor_count=total_links,
    )


def _commit_if_own(store: KernelStore, own: bool) -> None:
    if own and store.in_transaction:
        store.commit()


def _undecked(store: KernelStore, issuer_id: int, since: str) -> set[str] | None:
    """Quarters since ``since`` with a release and no slides; ``None`` when no release is on
    file. A carried legacy deck counts once its file is held."""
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
    return release_periods - slide_periods


def _held(document: sqlite3.Row) -> bool:
    return document["kind"] == PRESENTATION_KIND or document["bytes_status"] == "copied"


def _presentations_covered(store: KernelStore, issuer_id: int, since: str) -> bool:
    """True when at least one release since ``since`` is on file and each already has slides."""
    return _undecked(store, issuer_id, since) == set()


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


def _company_decks(
    store: KernelStore, symbol: str, issuer_id: int, since: str, download: BytesFetcher
) -> list[Synced]:
    """Decks from the issuer's own Q4 results feed or results page (``issuers.json`` ``q4_feed``
    and ``deck_page``): only the entry that names the quarter, for each quarter without one."""
    held = issuers.profile(symbol)
    out: list[Synced] = []
    if not held.keys() & {"q4_feed", "deck_page"}:
        return out
    fye_month = store.fiscal_year_end_month(issuer_id)
    for period_end in sorted(_undecked(store, issuer_id, since) or ()):
        year, quarter = transcripts.fiscal_quarter(period_end, fye_month)
        try:
            if "deck_page" in held:
                source_page = held["deck_page"]
                found = transcripts.page_links(source_page, year, quarter, "presentation")
            else:
                source_page = f"https://{held['q4_feed']}/"
                feed = held["q4_feed"]
                looks = (transcripts.feed_links(feed, year, quarter, t) for t in _DECK_TITLES)
                found = next((links for links in looks if links), list[str]())
        except Exception as exc:  # the other route may still have it
            out.append(Synced(symbol, period_end, PRESENTATION_KIND, "failed",
                              reason=f"company_site:{type(exc).__name__}"))  # fmt: skip
            continue
        pdfs = [u for u in found if urllib.parse.urlparse(u).path.lower().endswith(".pdf")]
        if pdfs:
            url = pdfs[0]
            out.append(
                _keep(
                    store,
                    symbol,
                    period_end,
                    PRESENTATION_KIND,
                    COMPANY_SOURCE,
                    url,
                    source_page,
                    lambda u=url: download(u, 30.0),
                )
            )
    return out


def _looked_today(store: KernelStore, issuer_id: int) -> str | None:
    """Why no look is due for this name, or ``None``. A look under 20 hours ago was refused for
    any name (then no name is tried), or it found no deck and the newest release is over three
    days old. In the days after a print every pass looks, because decks are listed late."""
    now = dt.datetime.now(dt.UTC)

    def recent(stamp: str | None) -> bool:
        return stamp is not None and now - dt.datetime.fromisoformat(stamp) < dt.timedelta(hours=20)

    if recent(store.last_coverage(PRESENTATION_KIND, BLOCKED)):
        return BLOCKED
    if not recent(store.last_coverage(PRESENTATION_KIND, NOT_LISTED, issuer_id)):
        return None
    releases = store.documents(issuer_id=issuer_id, kinds=[acquire.EARNINGS_KIND, RELEASE_KIND])
    newest = max((str(d["filed_at"] or d["fetched_at"] or "")[:10] for d in releases), default="")
    return NOT_LISTED if newest < (now - dt.timedelta(days=3)).date().isoformat() else None


def sync(
    store: KernelStore,
    ticker: str,
    *,
    since: str,
    exchange: str | None = None,
    include_filings: bool = False,
    timeout_ms: int = 30_000,
    optional_browser: bool = False,
    fetch_rows: RowFetcher | None = None,
    fetch_bytes: BytesFetcher | None = None,
) -> list[Synced]:
    """Presentations and missing releases since ``since``: decks from the issuer's own site
    first (``_company_decks``), then ``files.quartr.com`` links that Google Finance lists.

    When ``optional_browser`` is True (used by ``loop.acquire_issuer``), skips launching Chromium
    once every quarter with a release since ``since`` already holds a presentation or no look is
    due (``_looked_today``), and treats a missing Playwright runtime as ``skipped`` rather than
    recording a ``coverage`` failure.

    Google can list an issuer's documents under its other share class. That page is read only
    when the first was read normally and shows no link, never after a failed or refused look.
    """
    symbol = issuers.kernel_ticker(ticker)
    page_url = earnings_url(symbol, exchange=exchange)
    if page_url is None:
        held = issuers.profile(symbol)
        if not held.keys() & {"q4_feed", "deck_page"}:
            return (
                []
                if optional_browser
                else [Synced(symbol, since, PRESENTATION_KIND, "skipped", reason="no_deck_route")]
            )
        return []
    downloader = fetch_bytes or fetch_public_bytes
    own = not store.in_transaction
    issuer_id = store.ensure_issuer(symbol)
    fye_month = store.fiscal_year_end_month(issuer_id)
    _commit_if_own(store, own)
    if optional_browser and _presentations_covered(store, issuer_id, since):
        return []
    reason = _looked_today(store, issuer_id) if optional_browser else None
    if reason == NOT_LISTED:
        return [Synced(symbol, since, PRESENTATION_KIND, "skipped", reason=reason)]
    results = _company_decks(store, symbol, issuer_id, since, downloader)
    own_site = len(results)
    if optional_browser and _presentations_covered(store, issuer_id, since):
        return results
    if reason:  # Google refused a look today; the issuer's own site did not
        return [*results, Synced(symbol, since, PRESENTATION_KIND, "skipped", reason=reason)]
    found = discover(
        earnings_url=page_url,
        include_filings=include_filings,
        timeout_ms=timeout_ms,
        fetch_rows=fetch_rows,
    )
    for alias in issuers.ticker_aliases(symbol)[1:]:
        if not alias.isalpha():
            continue
        other = earnings_url(alias, exchange=exchange or issuers.exchange(symbol))
        if other is None or not found.ok or found.anchor_count:
            break
        found = discover(
            earnings_url=other,
            include_filings=include_filings,
            timeout_ms=timeout_ms,
            fetch_rows=fetch_rows,
        )
    if not found.ok:
        reason = found.failure_reason or "google_finance_error"
        if optional_browser and reason == UNAVAILABLE:
            return [*results, Synced(symbol, since, PRESENTATION_KIND, "skipped", reason=reason)]
        acquire.failed(store, symbol, since, PRESENTATION_KIND, reason)
        _commit_if_own(store, own)
        return [*results, Synced(symbol, since, PRESENTATION_KIND, "failed", reason=reason)]

    timeout_s = max(1.0, timeout_ms / 1000.0)
    for cand in found.candidates:
        if cand.year is None or cand.quarter is None:
            continue
        period_end = quarter_period_end(cand.year, cand.quarter, fye_month)
        if period_end < since:
            continue
        existing = store.document_by_url(cand.url)
        if existing is not None and int(existing["issuer_id"]) == issuer_id:
            doc_id = int(existing["id"])
            if not store.document_has_content(doc_id):
                try:
                    extract.document(store, doc_id)
                    _commit_if_own(store, own)
                except Exception as exc:
                    if own and store.in_transaction:
                        store.rollback()
                    reason = f"extract_failed:{type(exc).__name__}"
                    results.append(
                        Synced(symbol, period_end, cand.kind, "failed", doc_id, cand.url, reason)
                    )
                    continue
            results.append(Synced(symbol, period_end, cand.kind, "reused", doc_id, cand.url))
            continue
        documents = store.period_documents(issuer_id, period_end)
        held_kinds = {str(d["kind"]) for d in documents}
        if cand.kind == RELEASE_KIND and (held_kinds & {acquire.EARNINGS_KIND, RELEASE_KIND}):
            results.append(Synced(symbol, period_end, cand.kind, "have", url=cand.url))
            continue
        if cand.kind == PRESENTATION_KIND and any(
            d["kind"] in DECK_KINDS and _held(d) for d in documents
        ):
            results.append(Synced(symbol, period_end, cand.kind, "have", url=cand.url))
            continue
        results.append(
            _keep(
                store,
                symbol,
                period_end,
                cand.kind,
                SOURCE,
                cand.url,
                cand.source_page,
                lambda u=cand.url: downloader(u, timeout_s),
            )
        )
    # a failed download is retried next pass; the issuer's site failing brings no extra look
    failed = any(item.status == "failed" for item in results[own_site:])
    if optional_browser and not failed and not _presentations_covered(store, issuer_id, since):
        acquire.failed(store, symbol, since, PRESENTATION_KIND, NOT_LISTED)
        _commit_if_own(store, own)
    return results
