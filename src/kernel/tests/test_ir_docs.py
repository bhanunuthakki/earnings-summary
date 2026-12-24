"""Unit tests for Google Finance Beta (files.quartr.com) kernel IR discovery and sync."""

from __future__ import annotations

import datetime as dt
import json
import socket
import ssl
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest

from kernel import __main__ as kernel_cli
from kernel import acquire, ir_docs, transcripts
from kernel.store import KernelStore


@pytest.fixture(autouse=True)
def _no_company_site(monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline: the issuer's own feed lists nothing unless a test says so."""

    def nothing(*_args: object) -> list[str]:
        return []

    monkeypatch.setattr(transcripts, "feed_links", nothing)
    monkeypatch.setattr(transcripts, "page_links", nothing)


def _minimal_pdf(text: str) -> bytes:
    """Valid minimal single-page PDF that pypdf extracts ``text`` from."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    parts: list[bytes] = [b"%PDF-1.4\n"]
    offsets: list[int] = [0]

    def add(obj: bytes) -> None:
        offsets.append(sum(len(p) for p in parts))
        parts.append(obj)

    add(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    add(b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n")
    add(
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
    )
    add(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    add(
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n"
    )
    xref_pos = sum(len(p) for p in parts)
    parts.append(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        parts.append(f"{off:010d} 00000 n \n".encode("ascii"))
    parts.append(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return b"".join(parts)


def _mock_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_getaddrinfo(
        host: str, port: int, *_args: object, **_kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        if host in {"files.quartr.com", "www.google.com", "example.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port)))]
        if host == "private.internal":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", int(port)))]
        raise socket.gaierror("unknown host")

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


def test_earnings_url_resolves_verified_exchanges_and_never_guesses() -> None:
    assert (
        ir_docs.earnings_url("AMZN")
        == "https://www.google.com/finance/beta/quote/AMZN:NASDAQ?tab=earnings"
    )
    assert (
        ir_docs.earnings_url("UBER")
        == "https://www.google.com/finance/beta/quote/UBER:NYSE?tab=earnings"
    )
    assert (
        ir_docs.earnings_url("BRK-B", exchange="nyse")
        == "https://www.google.com/finance/beta/quote/BRK.B:NYSE?tab=earnings"
    )
    assert ir_docs.earnings_url("NTDOY") is None
    assert ir_docs.earnings_url("LVMUY") is None
    assert ir_docs.earnings_url("1548.HK") is None
    assert ir_docs.earnings_url("ACME") is None
    assert ir_docs.earnings_url("NTDOY", exchange="OTCMKTS") is None


@pytest.mark.parametrize(
    ("year", "quarter", "fye_month", "expected"),
    [
        (2026, 1, 12, "2026-03-31"),
        (2026, 3, 12, "2026-09-30"),
        (2026, 4, 12, "2026-12-31"),
        (2027, 1, 1, "2026-04-30"),
        (2027, 2, 1, "2026-07-31"),
        (2027, 3, 1, "2026-10-31"),
        (2027, 4, 1, "2027-01-31"),
    ],
)
def test_quarter_period_end_inverts_fiscal_quarter(
    year: int, quarter: int, fye_month: int, expected: str
) -> None:
    period_end = ir_docs.quarter_period_end(year, quarter, fye_month)
    assert period_end == expected
    assert transcripts.fiscal_quarter(period_end, fye_month) == (year, quarter)


def test_discover_filters_quartr_pdfs_and_classifies_slides_and_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_public_dns(monkeypatch)
    gf_url = "https://www.google.com/finance/beta/quote/META:NASDAQ?tab=earnings"
    rows = [
        ir_docs.QuarterRow(
            quarter_label="Q3 2026",
            links=(
                ir_docs.QuarterLink(
                    label="account_balanceQuarterly Report (10-Q)",
                    href="https://files.quartr.com/reports/10q-2026-10-22.pdf?ref=R29vZ2xl",
                ),
                ir_docs.QuarterLink(
                    label="monitoringEarnings Release (8-K)",
                    href="https://files.quartr.com/reports/pr-2026-10-21.pdf?ref=R29vZ2xl",
                ),
                ir_docs.QuarterLink(
                    label="slide_libraryPresentation Slides",
                    href="https://files.quartr.com/conference-calls/slides-2026-10-21.pdf?ref=R29vZ2xl",
                ),
                ir_docs.QuarterLink(
                    label="slide_libraryPresentation Slides",
                    href="https://files.quartr.com/conference-calls/slides-2026-10-21.pdf?ref=R29vZ2xl",
                ),
                ir_docs.QuarterLink(
                    label="External blog",
                    href="https://example.com/not-quartr.pdf",
                ),
                ir_docs.QuarterLink(
                    label="Loopback blocked",
                    href="http://127.0.0.1/files.quartr.com/bad.pdf",
                ),
                ir_docs.QuarterLink(
                    label="Non-PDF Quartr link",
                    href="https://files.quartr.com/conference-calls/audio.mp3",
                ),
            ),
        ),
        ir_docs.QuarterRow(
            quarter_label="Q2 2026",
            links=(
                ir_docs.QuarterLink(
                    label="slide_libraryPresentation Slides",
                    href="https://files.quartr.com/conference-calls/slides-2026-07-29.pdf?ref=R29vZ2xl",
                ),
            ),
        ),
    ]

    found = ir_docs.discover(earnings_url=gf_url, fetch_rows=lambda _u, _t: rows)
    assert found.ok is True
    assert len(found.candidates) == 3
    by_url = {c.url: c for c in found.candidates}
    pr = by_url["https://files.quartr.com/reports/pr-2026-10-21.pdf?ref=R29vZ2xl"]
    assert (pr.kind, pr.year, pr.quarter, pr.label) == (
        "ir_press_release",
        2026,
        3,
        "Q3 2026 Earnings Release (8-K)",
    )
    slides = by_url["https://files.quartr.com/conference-calls/slides-2026-10-21.pdf?ref=R29vZ2xl"]
    assert (slides.kind, slides.year, slides.quarter) == ("ir_presentation", 2026, 3)
    assert "https://files.quartr.com/reports/10q-2026-10-22.pdf?ref=R29vZ2xl" not in by_url
    assert "https://example.com/not-quartr.pdf" not in by_url

    with_filings = ir_docs.discover(
        earnings_url=gf_url, include_filings=True, fetch_rows=lambda _u, _t: rows
    )
    assert len(with_filings.candidates) == 4


def test_discover_failure_returns_unhealthy_discovery() -> None:
    def _boom(_u: str, _t: int) -> list[ir_docs.QuarterRow]:
        raise RuntimeError("browser timeout")

    found = ir_docs.discover(
        earnings_url="https://www.google.com/finance/beta/quote/META:NASDAQ?tab=earnings",
        fetch_rows=_boom,
    )
    assert found.ok is False
    assert found.candidates == ()
    assert found.failure_reason == "google_finance_error:RuntimeError"


def test_pinned_playwright_routing_allows_only_prefixed_public_post_and_blocks_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_public_dns(monkeypatch)

    class _FakeResp:
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "application/json"}

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, _limit: int) -> bytes:
            return b"[]"

    class _FakeOpener:
        def __init__(self) -> None:
            self.requests: list[urllib.request.Request] = []

        def open(self, req: urllib.request.Request, **_kw: object) -> _FakeResp:
            self.requests.append(req)
            return _FakeResp()

    class _FakeReq:
        def __init__(self, url: str, method: str, body: bytes | None = None) -> None:
            self.url = url
            self.method = method
            self.headers = {
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": "secret=1",
                "Authorization": "Bearer secret",
            }
            self.post_data_buffer = body

    class _FakeRoute:
        def __init__(self, request: _FakeReq) -> None:
            self.request = request
            self.aborted = False
            self.fulfilled: dict[str, Any] | None = None

        def abort(self, _reason: str) -> None:
            self.aborted = True

        def fulfill(self, **kwargs: Any) -> None:
            self.fulfilled = kwargs

    class _FakeWs:
        def __init__(self) -> None:
            self.closed: tuple[int, str] | None = None

        def close(self, *, code: int, reason: str) -> None:
            self.closed = (code, reason)

    class _FakeContext:
        def __init__(self) -> None:
            self.handler: Any = None
            self.ws_handler: Any = None

        def route(self, _pattern: str, handler: Any) -> None:
            self.handler = handler

        def route_web_socket(self, _pattern: str, handler: Any) -> None:
            self.ws_handler = handler

    opener = _FakeOpener()
    monkeypatch.setattr(ir_docs, "build_public_opener", lambda: opener)
    ctx = _FakeContext()
    ir_docs.install_public_only_routing(
        ctx,
        timeout_s=5.0,
        allow_post_prefixes=(ir_docs.GOOGLE_FINANCE_POST_PREFIX,),
    )

    allowed_post = _FakeRoute(
        _FakeReq(
            "https://www.google.com/finance/beta/_/FinHubUi/data/batchexecute",
            "POST",
            b"f.req=[]",
        )
    )
    blocked_post = _FakeRoute(_FakeReq("https://example.com/api", "POST", b"{}"))
    blocked_private = _FakeRoute(_FakeReq("http://private.internal/secret", "GET"))
    blocked_loopback = _FakeRoute(_FakeReq("http://127.0.0.1:7421/", "GET"))

    for route in (allowed_post, blocked_post, blocked_private, blocked_loopback):
        ctx.handler(route)

    assert allowed_post.aborted is False and allowed_post.fulfilled is not None
    assert blocked_post.aborted is True
    assert blocked_private.aborted is True
    assert blocked_loopback.aborted is True
    assert len(opener.requests) == 1
    assert opener.requests[0].data == b"f.req=[]"
    assert "Cookie" not in opener.requests[0].headers
    assert "Authorization" not in opener.requests[0].headers

    ws = _FakeWs()
    ctx.ws_handler(ws)
    assert ws.closed == (1008, "blocked")


def test_sync_stores_presentations_fills_missing_releases_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_public_dns(monkeypatch)
    store = KernelStore.create(tmp_path / "k.db")
    try:
        store.begin()
        acquire.store_bytes(
            store,
            ticker="META",
            source="sec_edgar",
            kind=acquire.EARNINGS_KIND,
            url="https://www.sec.gov/meta-q3-2026-ex99.htm",
            content=b"<html><p>Meta Q3 2026 results.</p></html>",
            period_end="2026-09-30",
        )
        store.commit()

        q3_slides = "https://files.quartr.com/conference-calls/meta-q3-2026-slides.pdf"
        q3_pr = "https://files.quartr.com/reports/meta-q3-2026-release.pdf"
        q2_pr = "https://files.quartr.com/reports/meta-q2-2026-release.pdf"
        old_slides = "https://files.quartr.com/conference-calls/meta-q4-2024-slides.pdf"
        rows = [
            ir_docs.QuarterRow(
                quarter_label="Q3 2026",
                links=(
                    ir_docs.QuarterLink("slide_libraryPresentation Slides", q3_slides),
                    ir_docs.QuarterLink("monitoringEarnings Release (8-K)", q3_pr),
                ),
            ),
            ir_docs.QuarterRow(
                quarter_label="Q2 2026",
                links=(ir_docs.QuarterLink("monitoringEarnings Release (8-K)", q2_pr),),
            ),
            ir_docs.QuarterRow(
                quarter_label="Q4 2024",
                links=(ir_docs.QuarterLink("slide_libraryPresentation Slides", old_slides),),
            ),
        ]
        blobs = {
            q3_slides: _minimal_pdf("Meta Q3 2026 Investor Presentation Revenue grew 18 percent."),
            q2_pr: _minimal_pdf("Meta Reports Second Quarter 2026 Results."),
        }
        fetched_urls: list[str] = []

        def _fake_bytes(url: str, _timeout: float) -> bytes:
            fetched_urls.append(url)
            return blobs[url]

        first = ir_docs.sync(
            store,
            "META",
            since="2026-01-01",
            fetch_rows=lambda _u, _t: rows,
            fetch_bytes=_fake_bytes,
        )
        assert [(r.period_end, r.kind, r.status) for r in first] == [
            ("2026-09-30", "ir_presentation", "acquired"),
            ("2026-09-30", "ir_press_release", "have"),
            ("2026-06-30", "ir_press_release", "acquired"),
        ]
        assert fetched_urls == [q3_slides, q2_pr]

        slide_doc = store.document_by_url(q3_slides)
        assert slide_doc is not None
        assert slide_doc["source"] == ir_docs.SOURCE
        assert slide_doc["source_path"] == ir_docs.earnings_url("META")
        assert store.document_has_content(int(slide_doc["id"])) is True

        # Second run fetches nothing and reuses stored URLs.
        second = ir_docs.sync(
            store,
            "META",
            since="2026-01-01",
            fetch_rows=lambda _u, _t: rows,
            fetch_bytes=_fake_bytes,
        )
        assert [(r.period_end, r.kind, r.status) for r in second] == [
            ("2026-09-30", "ir_presentation", "reused"),
            ("2026-09-30", "ir_press_release", "have"),
            ("2026-06-30", "ir_press_release", "reused"),
        ]
        assert len(fetched_urls) == 2
    finally:
        store.close()


def test_feeds_cli_dispatches_ir_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    store.begin()
    store.ensure_issuer("META", list_type="portfolio")
    store.commit()
    store.close()

    def _fake_sync(_s: KernelStore, ticker: str, *, since: str) -> list[ir_docs.Synced]:
        assert since == "2026-01-01"
        return [
            ir_docs.Synced(
                ticker,
                "2026-09-30",
                ir_docs.PRESENTATION_KIND,
                "acquired",
                document_id=42,
                url="https://files.quartr.com/conference-calls/meta.pdf",
            )
        ]

    monkeypatch.setattr(ir_docs, "sync", _fake_sync)
    rc = kernel_cli.main(
        ["feeds", "ir-docs", "--db", str(db), "--ticker", "META", "--since", "2026-01-01"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["META"][0]["status"] == "acquired"
    assert payload["META"][0]["document_id"] == 42


def test_security_guards_reject_multicast_nat64_and_malformed_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_public_dns(monkeypatch)
    for bad in (
        "http://224.0.0.1/files.quartr.com/a.pdf",
        "http://[ff02::1]/a.pdf",
        "http://[64:ff9b::127.0.0.1]/a.pdf",
    ):
        with pytest.raises(ir_docs.UnsafeURLError):
            ir_docs.ensure_safe_public_url(bad)

    rows = [
        ir_docs.QuarterRow(
            quarter_label="Q3 2026",
            links=(
                ir_docs.QuarterLink(
                    "slide_libraryPresentation Slides", "https://files.quartr.com:abc/slides.pdf"
                ),
                ir_docs.QuarterLink(
                    "slide_libraryPresentation Slides",
                    "https://files.quartr.com/conference-calls/ok.pdf",
                ),
            ),
        )
    ]
    found = ir_docs.discover(
        earnings_url="https://www.google.com/finance/beta/quote/META:NASDAQ?tab=earnings",
        fetch_rows=lambda _u, _t: rows,
    )
    assert found.ok is True
    assert [c.url for c in found.candidates] == ["https://files.quartr.com/conference-calls/ok.pdf"]


def test_sync_rejects_non_pdf_commits_directly_and_skips_when_covered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_public_dns(monkeypatch)
    db = tmp_path / "k.db"
    store = KernelStore.create(db)
    try:
        store.begin()
        acquire.store_bytes(
            store,
            ticker="META",
            source="sec_edgar",
            kind=acquire.EARNINGS_KIND,
            url="https://www.sec.gov/meta-q3-2026-ex99.htm",
            content=b"<html><p>Meta Q3 2026 results.</p></html>",
            period_end="2026-09-30",
        )
        store.commit()

        bad_url = "https://files.quartr.com/conference-calls/bad.pdf"
        ok_url = "https://files.quartr.com/conference-calls/ok.pdf"
        rows = [
            ir_docs.QuarterRow(
                quarter_label="Q2 2026",
                links=(ir_docs.QuarterLink("Presentation Slides", bad_url),),
            ),
            ir_docs.QuarterRow(
                quarter_label="Q3 2026",
                links=(ir_docs.QuarterLink("Presentation Slides", ok_url),),
            ),
        ]
        blobs = {
            bad_url: b"<html>Access Denied</html>",
            ok_url: _minimal_pdf("Meta Q3 2026 Slides."),
        }
        got = ir_docs.sync(
            store,
            "META",
            since="2026-01-01",
            fetch_rows=lambda _u, _t: rows,
            fetch_bytes=lambda u, _t: blobs[u],
        )
        assert [(r.period_end, r.status, r.reason) for r in got] == [
            ("2026-06-30", "failed", "not_a_pdf"),
            ("2026-09-30", "acquired", None),
        ]
        assert store.document_by_url(bad_url) is None

        # Covered release quarters skip launching Chromium when optional_browser=True.
        def _must_not_fetch(_u: str, _t: int) -> list[ir_docs.QuarterRow]:
            raise AssertionError("browser should not launch when all release quarters have slides")

        assert (
            ir_docs.sync(
                store,
                "META",
                since="2026-01-01",
                optional_browser=True,
                fetch_rows=_must_not_fetch,
            )
            == []
        )
    finally:
        store.close()

    # Reopen to verify direct caller commits persisted without an explicit outer commit.
    reopened = KernelStore.open(db)
    try:
        doc = reopened.document_by_url(ok_url)
        assert doc is not None and reopened.document_has_content(int(doc["id"])) is True
    finally:
        reopened.close()


def test_sync_optional_browser_skips_missing_playwright_without_failed_coverage(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    try:

        def _missing(_u: str, _t: int) -> list[ir_docs.QuarterRow]:
            raise RuntimeError("playwright_unavailable")

        got = ir_docs.sync(
            store, "META", since="2026-01-01", optional_browser=True, fetch_rows=_missing
        )
        assert [(r.status, r.reason) for r in got] == [("skipped", "playwright_unavailable")]
        rows = store.conn.execute("SELECT * FROM coverage").fetchall()
        assert rows == []
    finally:
        store.close()


class _Refusing:
    """A browser whose page is sent to Google's human check, as a stand-in for Playwright."""

    def __init__(self) -> None:
        self.routes: list[tuple[Any, Any]] = []
        self.asked: list[str] = []
        self.waits = 0
        self.closed = False
        self.chromium = self

    def __enter__(self) -> _Refusing:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def launch(self, **_: Any) -> _Refusing:
        return self

    new_context = new_page = launch

    def route(self, pattern: Any, handler: Any) -> None:
        self.routes.append((pattern, handler))

    def route_web_socket(self, *_: Any) -> None:
        return None

    def goto(self, url: str, **_: Any) -> None:
        self.asked.append(url)
        check = "https://www.google.com/sgsync?url=x"
        pattern, handler = self.routes[-1]
        assert pattern.match(check) and not pattern.match(url)
        request = SimpleNamespace(url=check)
        handler(SimpleNamespace(request=request, abort=lambda _reason: self.asked.append("abort")))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]

    def wait_for_selector(self, *_: Any, **__: Any) -> None:
        self.waits += 1
        raise TimeoutError

    def close(self) -> None:
        self.closed = True


def test_a_human_check_stops_the_look_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    browser = _Refusing()
    fake = SimpleNamespace(sync_playwright=lambda: browser)
    monkeypatch.setattr(ir_docs.importlib, "import_module", lambda _name: fake)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ir_docs, "ensure_safe_public_url", lambda url: url)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    url = ir_docs.earnings_url("META")
    assert url is not None
    got = ir_docs.discover(earnings_url=url)
    assert (got.ok, got.failure_reason) == (False, ir_docs.BLOCKED)
    assert browser.asked == [url, "abort"] and browser.waits == 1 and browser.closed


def test_the_loop_looks_for_missing_decks_once_a_day_and_stops_for_all_when_refused(
    tmp_path: Path,
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    looks: list[str] = []
    answer: list[Exception | None] = [None]

    def fetch(url: str, _timeout: int) -> list[ir_docs.QuarterRow]:
        looks.append(url.split("/")[-1].split(":")[0])
        if answer[0] is not None:
            raise answer[0]
        return []

    def reasons(*tickers: str) -> list[tuple[str, str | None]]:
        looks.clear()
        return [
            (item.status, item.reason)
            for ticker in tickers
            for item in ir_docs.sync(
                store, ticker, since="2026-01-01", optional_browser=True, fetch_rows=fetch
            )
        ]

    def age(sql: str, **back: int) -> None:
        stamp = (dt.datetime.now(dt.UTC) - dt.timedelta(**back)).isoformat(timespec="seconds")
        store.begin()
        store.conn.execute(sql, (stamp,))
        store.commit()

    try:
        for ticker in ("META", "AMZN"):
            store.begin()
            acquire.store_bytes(store, ticker=ticker, source="sec_edgar", kind=acquire.EARNINGS_KIND,
                                url=f"https://www.sec.gov/{ticker}.htm", content=ticker.encode(),
                                period_end="2026-09-30")  # fmt: skip
            store.commit()
        assert reasons("META") == [] and reasons("META") == []
        assert looks == ["META"]  # just filed: every pass looks, as decks are listed late
        age("UPDATE documents SET fetched_at = ?", days=5)
        assert reasons("META") == [("skipped", "not_listed")] and looks == []
        assert reasons("AMZN") == [] and looks == ["AMZN"]  # each name has its own day
        age("UPDATE coverage SET checked_at = ?", hours=21)

        answer[0] = RuntimeError(ir_docs.BLOCKED)
        assert reasons("META", "AMZN") == [
            ("failed", ir_docs.BLOCKED),
            ("skipped", ir_docs.BLOCKED),
        ]
        assert looks == ["META"]  # one refusal stops the look for every name
        assert reasons("META", "AMZN") == [("skipped", ir_docs.BLOCKED)] * 2 and looks == []
        age("UPDATE coverage SET checked_at = ?", hours=21)
        answer[0] = None
        assert reasons("META", "AMZN") == [] and looks == ["META", "AMZN"]  # tried again next day
    finally:
        store.close()


def test_downloads_check_certificates_against_the_pinned_roots_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Windows store without a site's root refused one issuer's file server."""
    monkeypatch.setattr(
        ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )
    opener: Any = ir_docs.build_public_opener()
    (used,) = [
        cast(ssl.SSLContext, vars(h)["_context"])
        for h in opener.handlers
        if isinstance(h, urllib.request.HTTPSHandler)
    ]
    assert used.verify_mode == ssl.CERT_REQUIRED and used.check_hostname
    assert len(used.get_ca_certs()) > 100


def test_a_call_script_is_not_taken_for_the_deck_and_a_supplement_comes_second() -> None:
    slides, supplement = ir_docs._DECK_TITLES  # pyright: ignore[reportPrivateUsage]
    for title, first, second in (
        ("Q3 Earnings Presentation", True, False),
        ("Third Quarter Slides", True, False),
        ("Earnings Presentation Transcript", False, False),
        ("Presentation Prepared Remarks", False, False),
        ("Supplemental Information", False, True),
    ):
        assert (bool(slides.search(title)), bool(supplement.search(title))) == (first, second)


def test_the_issuers_own_site_supplies_the_deck_before_google_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    deck = "https://cdn.acme.example/Q3-26-Presentation.pdf"
    page = "https://ir.acme.example/results.html"
    listed: list[Exception | list[str]] = [["https://cdn.acme.example/book.xlsx", deck]]
    asked: list[tuple[object, ...]] = []
    google: list[str] = []

    def links(*args: object) -> list[str]:
        asked.append(args)
        if isinstance(listed[0], Exception):
            raise listed[0]
        return listed[0]

    def profile(ticker: str) -> dict[str, str]:
        sites = {"ACME": {"q4_feed": "ir.acme.example"}, "BETA": {"deck_page": page}}
        return sites.get(ticker, {}) | {"exchange": "NYSE"}

    def rows(url: str, _timeout: int) -> list[ir_docs.QuarterRow]:
        google.append(url)
        return []

    def fetch(url: str, _timeout: float) -> bytes:
        return _minimal_pdf(url)

    def sync(ticker: str) -> list[tuple[str, str, str | None]]:
        return [
            (item.period_end, item.status, item.reason)
            for item in ir_docs.sync(store, ticker, since="2026-01-01", optional_browser=True,
                                     fetch_rows=rows, fetch_bytes=fetch)
        ]  # fmt: skip

    def file(ticker: str, kind: str, url: str) -> int:
        store.begin()
        got = acquire.store_bytes(store, ticker=ticker, source="sec_edgar", kind=kind, url=url,
                                  content=url.encode(), period_end="2026-09-30")  # fmt: skip
        store.commit()
        assert got.document_id is not None
        return got.document_id

    monkeypatch.setattr(transcripts, "feed_links", links)
    monkeypatch.setattr(transcripts, "page_links", links)
    monkeypatch.setattr(ir_docs.issuers, "profile", profile)
    try:
        for ticker in ("ACME", "BETA", "CARR"):
            file(ticker, acquire.EARNINGS_KIND, f"https://www.sec.gov/{ticker}.htm")
        assert sync("ACME") == [("2026-09-30", "acquired", None)] and google == []
        assert asked[0][:3] == ("ir.acme.example", 2026, 3)  # only the quarter's own entry
        issuer = store.issuer_id("ACME")
        assert issuer is not None
        (doc,) = store.documents(issuer_id=issuer, kinds=[ir_docs.PRESENTATION_KIND])
        assert (doc["url"], doc["source"]) == (deck, ir_docs.COMPANY_SOURCE)
        assert sync("ACME") == [] and len(asked) == 1

        listed[0] = OSError("down")  # the issuer's site fails: Google is still asked
        assert sync("BETA") == [("2026-09-30", "failed", "company_site:OSError")]
        assert asked[-1] == (page, 2026, 3, "presentation") and len(google) == 1

        carried = file("CARR", "legacy:ir_presentation", "https://ir.carr.example/old.pdf")
        assert sync("CARR") == [] and len(google) == 1  # a deck held from before counts
        store.begin()
        store.conn.execute("UPDATE documents SET bytes_status = 'missing' WHERE id = ?", (carried,))
        store.commit()
        sync("CARR")
        assert len(google) == 2  # its file is gone: look for the deck again
    finally:
        store.close()
