"""Slide decks from the issuer's own site, and from links the owner's browser read."""

from __future__ import annotations

import datetime as dt
import gzip
import json
import socket
import ssl
import urllib.request
import zlib
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, cast

import pytest
import requests

from kernel import __main__ as kernel_cli
from kernel import acquire, ir_docs, transcripts
from kernel.store import KernelStore
from kernel.tests.conftest import serve_http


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
        ("Financial Supplement", False, True),
    ):
        assert (bool(slides.search(title)), bool(supplement.search(title))) == (first, second)


class Kept:
    """A store with one earnings release for the quarter to 2026-09-30, and a counted download."""

    def __init__(self, path: Path) -> None:
        self.store = KernelStore.create(path / "k.db")
        self.fetched: list[str] = []
        self.answers: dict[str, bytes] = {}

    def file(
        self, ticker: str, kind: str = acquire.EARNINGS_KIND, days: int = 5, end: str = "2026-09-30"
    ) -> int:
        filed = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()
        self.store.begin()
        got = acquire.store_bytes(self.store, ticker=ticker, source="sec_edgar", kind=kind,
                                  url=f"https://www.sec.gov/{ticker}-{kind}-{end}.htm", filed_at=filed,
                                  content=f"{ticker} {kind} {end}".encode(), period_end=end)  # fmt: skip
        self.store.commit()
        assert got.document_id is not None
        return got.document_id

    def fetch(self, url: str, _timeout: float) -> bytes:
        self.fetched.append(url)
        return self.answers.get(url) or _minimal_pdf(url)

    def sync(self, ticker: str) -> list[tuple[str, str, str | None]]:
        got = ir_docs.sync(self.store, ticker, since=SINCE, fetch_bytes=self.fetch)
        return [(item.period_end, item.status, item.reason) for item in got]

    def add(self, *links: dict[str, Any]) -> list[tuple[str, str | None]]:
        got = ir_docs.add(self.store, links, since=SINCE, fetch_bytes=self.fetch)
        return [(item.status, item.reason) for item in got]

    def missing(self, *tickers: str) -> list[str]:
        return [str(m["ticker"]) for m in ir_docs.missing(self.store, tickers, since=SINCE)]


END, SINCE = "2026-09-30", "2026-01-01"
QUARTR = "https://files.quartr.com/conference-calls/ab12-2026-11-12-21-16-51.pdf"
SLIDES = {"ticker": "ACME", "quarter": "Q3 2026", "label": "slide_library Presentation Slides"}


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Kept]:
    _mock_public_dns(monkeypatch)
    held = Kept(tmp_path)
    yield held
    held.store.close()


def test_the_issuers_own_site_supplies_the_deck(
    kept: Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    deck, page = "https://cdn.acme.example/Q3-26.pdf", "https://ir.acme.example/results.html"
    listed: list[Exception | list[str]] = [["https://cdn.acme.example/book.xlsx", deck]]
    asked: list[tuple[object, ...]] = []

    def links(*args: object) -> list[str]:
        asked.append(args)
        if isinstance(listed[0], Exception):
            raise listed[0]
        return listed[0] if args[-1] != "presentation" else []

    sites = {"ACME": {"q4_feed": "ir.acme.example"}, "BETA": {"deck_page": page},
             "DELT": {"deck_feed": "ir.delt.example"}}  # fmt: skip
    monkeypatch.setattr(transcripts, "feed_links", links)
    monkeypatch.setattr(transcripts, "page_links", links)
    monkeypatch.setattr(ir_docs.issuers, "profile", lambda ticker: sites.get(ticker, {}))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    for ticker in ("ACME", "BETA", "CARR", "DELT"):
        kept.file(ticker)
    assert kept.sync("ACME") == [(END, "acquired", None)]
    assert asked[0][:3] == ("ir.acme.example", 2026, 3)  # only the quarter's own entry
    issuer = kept.store.issuer_id("ACME")
    assert issuer is not None
    (doc,) = kept.store.documents(issuer_id=issuer, kinds=[ir_docs.PRESENTATION_KIND])
    assert (doc["url"], doc["source"]) == (deck, ir_docs.COMPANY_SOURCE)
    assert kept.sync("ACME") == [] and len(asked) == 1  # held: the site is not asked again

    listed[0] = OSError("down")
    assert kept.sync("BETA") == [(END, "failed", "company_site:OSError")]
    listed[0] = ["https://cdn.beta.example/2026/Q3/supplemental.pdf"]
    assert kept.sync("BETA") == [(END, "acquired", None)]  # no slides, so the supplement
    assert [a[-1] for a in asked[-2:]] == ["presentation", "supplement"]
    assert kept.sync("DELT") == [(END, "acquired", None)] and asked[-1][0] == "ir.delt.example"
    assert kept.sync("CARR") == [] and kept.missing("ACME", "CARR") == ["CARR"]


def test_missing_names_the_pages_for_the_owners_browser(kept: Kept) -> None:
    for ticker in ("META", "ACME"):
        kept.file(ticker)
    known, unknown = ir_docs.missing(kept.store, ["META", "ACME", "NONE"], since=SINCE)
    assert known["pages"] == ["https://www.google.com/finance/quote/META:NASDAQ/earnings"]
    assert known["quarters"] == ["Q3 2026"]
    assert [p.split(":")[-1].split("/")[0] for p in unknown["pages"]] == [
        "NASDAQ", "NYSE", "OTCMKTS",
    ]  # fmt: skip
    carried = kept.file("ACME", "legacy:ir_presentation")
    assert kept.missing("ACME") == []  # a deck held from before counts, while its file is there
    kept.store.begin()
    kept.store.conn.execute(
        "UPDATE documents SET bytes_status = 'missing' WHERE id = ?", (carried,)
    )
    kept.store.commit()
    assert kept.missing("ACME") == ["ACME"]


def test_a_look_that_found_no_deck_is_kept_once_the_deck_would_be_listed(kept: Kept) -> None:
    kept.file("ACME", days=5)
    kept.file("BETA", days=0)  # just reported: its deck may still come
    looks = [{"ticker": t, "quarter": "Q3 2026", "url": None} for t in ("ACME", "BETA")]
    assert kept.add(*looks) == [(ir_docs.NOT_LISTED, None)] * 2
    assert kept.missing("ACME", "BETA") == []
    kept.store.begin()
    stamp = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=21)).isoformat(timespec="seconds")
    kept.store.conn.execute("UPDATE coverage SET checked_at = ?", (stamp,))
    kept.store.commit()
    assert kept.missing("ACME", "BETA") == ["BETA"]
    kept.file("ACME", days=95, end="2026-06-30")  # another quarter: the look says nothing of it
    (only,) = ir_docs.missing(kept.store, ["ACME"], since=SINCE)
    assert only["quarters"] == ["Q2 2026"]


def test_a_look_by_the_retired_headless_browser_settles_nothing(kept: Kept) -> None:
    """It wrote ``not_listed`` under the first day it looked from, which can be a quarter's end."""
    kept.file("ACME", days=5)
    kept.store.begin()
    acquire.failed(kept.store, "ACME", END, ir_docs.PRESENTATION_KIND, "not_listed")
    kept.store.commit()

    def waiting() -> list[str]:
        return [m["ticker"] for m in ir_docs.missing(kept.store, ["ACME"], since=END)]

    assert waiting() == ["ACME"]
    look = {"ticker": "ACME", "quarter": "Q3 2026", "url": None}
    (said,) = ir_docs.add(kept.store, [look], since=END)
    issuer = kept.store.issuer_id("ACME")
    assert issuer is not None
    (row,) = kept.store.coverage(issuer)
    assert said.status == row["reason_code"] == "not_listed_in_chrome"
    kept.store.begin()
    stamp = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=21)).isoformat(timespec="seconds")
    kept.store.conn.execute("UPDATE coverage SET checked_at = ?", (stamp,))
    kept.store.commit()
    assert waiting() == []  # settled: the look came three days or more after the release


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ({}, ("acquired", None)),
        ({"url": QUARTR + "?ref=x"}, ("acquired", None)),
        ({"ticker": "NONE"}, ("refused", "unknown_ticker")),
        ({"quarter": "2026"}, ("refused", "no_quarter")),
        ({"quarter": "Q2 2026"}, ("refused", "wrong_quarter")),  # published 135 days later
        ({"quarter": "Q4 2026"}, ("refused", "wrong_quarter")),  # published before it ended
        ({"quarter": "Q3 2025"}, ("refused", "wrong_quarter")),
        ({"url": QUARTR.replace("2026-11-12", "2024-02-01").replace(".pdf", ".PDF")},
         ("refused", "wrong_quarter")),
        ({"url": "https://files.quartr.com/decks/q3-2026.pdf"}, ("refused", "no_date_in_link")),
        ({"url": QUARTR.replace("2026-11-12", "2026-13-45")}, ("refused", "no_date_in_link")),
        ({"label": "Q3 Financial Results Presentation"}, ("acquired", None)),  # slides, not a release
        ({"url": None}, (ir_docs.NOT_LISTED, None)),
        ({"url": ""}, ("refused", "no_url")),
        ({"url": None, "quarter": "Q4 2031"}, ("refused", "no_quarter_without_a_deck")),
        ({"url": None, "label": "Earnings Release"}, ("refused", "no_quarter_without_a_deck")),
        ({"label": "Quarterly Report (10-Q)"}, ("refused", "not_a_quartr_deck_or_release")),
        ({"label": "Earnings Release (8-K)"}, ("have", None)),
        ({"url": "https://quartr.com.evil.example/a.pdf"},
         ("refused", "not_a_quartr_deck_or_release")),
        ({"url": "http://files.quartr.com/a.pdf"}, ("refused", "not_a_quartr_deck_or_release")),
        ({"url": "https://files.quartr.com:abc/a.pdf"},
         ("refused", "not_a_quartr_deck_or_release")),
        ({"url": QUARTR.replace("files.", "user:pw@files.")},
         ("refused", "not_a_quartr_deck_or_release")),
        ({"url": QUARTR.replace("files.", "@files.")}, ("refused", "not_a_quartr_deck_or_release")),
        ({"url": QUARTR.replace(".com/", ".com:8443/")},
         ("refused", "not_a_quartr_deck_or_release")),
        ({"url": QUARTR.replace(".com/", ".com:99999/")},
         ("refused", "not_a_quartr_deck_or_release")),
        ({"url": "https://files.quartr.com/a.html"}, ("refused", "not_a_quartr_deck_or_release")),
    ],
)  # fmt: skip
def test_a_link_read_in_the_browser_is_checked_before_it_is_downloaded(
    kept: Kept, change: dict[str, str], outcome: tuple[str, str | None]
) -> None:
    kept.file("ACME")
    assert kept.add(SLIDES | {"url": QUARTR} | change) == [outcome]
    assert kept.fetched == ([QUARTR] if outcome[0] == "acquired" else [])


def test_the_https_port_written_out_is_accepted(kept: Kept) -> None:
    kept.file("ACME")
    assert kept.add(SLIDES | {"url": QUARTR.replace(".com/", ".com:443/")}) == [("acquired", None)]


def test_no_page_is_guessed_for_a_name_listed_only_abroad(kept: Kept) -> None:
    for ticker in ("9999.HK", "ACME.B"):
        kept.file(ticker)
    (only,) = ir_docs.missing(kept.store, ["9999.HK", "ACME.B"], since=SINCE)
    assert only["ticker"] == "ACME.B"  # a share class is a US listing
    assert only["pages"][0] == "https://www.google.com/finance/quote/ACME.B:NASDAQ/earnings"


@pytest.mark.parametrize("ended", ["2026-09-26", "2026-10-03"])
@pytest.mark.parametrize("url", [QUARTR, None])
def test_a_52_53_week_release_is_cleared_by_its_quarters_deck_or_look(
    kept: Kept, ended: str, url: str | None
) -> None:
    kept.file("ACME", end=ended)
    issuer = kept.store.issuer_id("ACME")
    assert issuer is not None
    (waiting,) = ir_docs.missing(kept.store, ["ACME"], since=SINCE)
    assert waiting["quarters"] == ["Q3 2026"]
    link = {"ticker": "ACME", "quarter": waiting["quarters"][0], "label": "Slides", "url": url}
    assert kept.add(link) == [("acquired" if url else ir_docs.NOT_LISTED, None)]
    assert kept.missing("ACME") == []
    looks = [(row["period_end"], row["reason_code"]) for row in kept.store.coverage(issuer)
             if row["document_kind"] == ir_docs.PRESENTATION_KIND and row["reason_code"]]  # fmt: skip
    assert looks == ([] if url else [(ended, ir_docs.NOT_LISTED)])  # under the release's own date
    undecked = ir_docs._undecked(kept.store, issuer, SINCE)  # pyright: ignore[reportPrivateUsage]
    assert undecked == (set() if url else {ended})


def test_a_look_on_the_calendar_date_settles_a_52_53_week_release(kept: Kept) -> None:
    """Looks kept before the release's date was used are still read."""
    kept.file("ACME", end="2026-09-26")
    kept.store.begin()
    acquire.failed(kept.store, "ACME", END, ir_docs.PRESENTATION_KIND, ir_docs.NOT_LISTED)
    kept.store.commit()
    assert kept.missing("ACME") == []


def test_a_link_is_kept_once_and_a_page_in_its_place_is_not(kept: Kept) -> None:
    kept.file("ACME")
    kept.answers[QUARTR] = b"<html>Access Denied</html>"
    link = SLIDES | {"url": QUARTR}
    assert kept.add(link) == [("failed", "not_a_pdf")]
    kept.answers.clear()
    assert kept.add(link, link) == [("acquired", None), ("have", None)]
    doc = kept.store.document_by_url(QUARTR)
    assert doc is not None and kept.store.document_has_content(int(doc["id"]))
    assert (doc["source"], doc["period_end"]) == (ir_docs.SOURCE, END)
    assert kept.missing("ACME") == []


def test_feeds_deck_links_lists_the_pages_and_takes_the_links(
    kept: Kept, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kept.file("ACME")
    monkeypatch.setattr(ir_docs, "fetch_public_bytes", kept.fetch)
    base = ["feeds", "deck-links", "--db", str(tmp_path / "k.db"), "--since", SINCE,
            "--ticker", "ACME"]  # fmt: skip
    assert kernel_cli.main(base) == 0
    assert json.loads(capsys.readouterr().out)["missing"][0]["ticker"] == "ACME"
    said = tmp_path / "links.json"
    said.write_text(json.dumps([SLIDES | {"url": QUARTR}]), encoding="utf-8")
    assert kernel_cli.main([*base, "--links", str(said)]) == 0
    assert json.loads(capsys.readouterr().out)["links"][0]["status"] == "acquired"
    said.write_text('{"url": 1}', encoding="utf-8")
    assert kernel_cli.main([*base, "--links", str(said)]) == 4


# --- the public fetch -----------------------------------------------------------------------------

PUBLIC = "93.184.216.34"


class Site:
    """Synthetic public hosts on one loopback server: a path answers (status, headers, body).
    ``hosts`` is the name service; ``dialled`` is each address a socket was opened to."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.hosts: dict[str, list[str]] = {"example.com": [PUBLIC], "other.example": [PUBLIC]}
        self.dialled: list[tuple[str, int]] = []
        self.asked: list[tuple[str, str, str]] = []  # host, path, user agent

    def resolve(
        self, host: str, port: int | None, *_args: object, **_kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        answers = self.hosts.get(host, [host])  # a literal address is its own answer
        address = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]


@contextmanager
def public_site(monkeypatch: pytest.MonkeyPatch) -> Generator[Site]:
    site = Site()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            agent = self.headers["User-Agent"]
            site.asked.append((self.headers["Host"], self.path, agent))
            status, headers, body = site.pages.get(self.path, (404, {}, b""))
            self.send_response(status)
            for name, value in ({"Content-Length": str(len(body))} | headers).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    with serve_http(Handler) as base:
        here = ("127.0.0.1", int(base.rsplit(":", 1)[1]))

        class Wire(socket.socket):
            def connect(self, address: Any) -> None:
                site.dialled.append(tuple(address))
                super().connect(here)

        with monkeypatch.context() as patched:
            patched.setattr(socket, "getaddrinfo", site.resolve)
            patched.setattr(socket, "socket", Wire)
            yield site


def test_a_public_file_is_fetched_from_the_address_that_was_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")  # never used
    with public_site(monkeypatch) as site:
        site.pages["/a%20b.pdf"] = (200, {}, b"%PDF-1")
        assert ir_docs.fetch_public_bytes("http://example.com/a b.pdf") == b"%PDF-1"
        assert site.dialled == [(PUBLIC, 80)]
        assert site.asked == [("example.com", "/a%20b.pdf", acquire.DEFAULT_USER_AGENT)]
        # The name answers a public address to the check and a private one to the connection.
        site.dialled.clear()
        site.hosts["example.com"] = [PUBLIC, "127.0.0.1"]
        with pytest.raises(ir_docs.UnsafeURLError, match="private_address"):
            ir_docs.fetch_public_bytes("http://example.com/a b.pdf")
        assert site.dialled == []


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://127.0.0.1/x", "private_address"),
        ("http://localhost/x", "private_address"),
        ("http://[::1]/x", "private_address"),
        ("http://10.0.0.5/x", "private_address"),
        ("http://192.168.1.1/x", "private_address"),
        ("http://100.100.1.1/x", "private_address"),  # a tailnet address
        ("http://169.254.169.254/latest/meta-data", "private_address"),
        ("http://[::ffff:127.0.0.1]/x", "private_address"),
        ("http://[fec0::1]/x", "private_address"),  # site-local, retired but still routed inside
        ("ftp://example.com/x", "not_http"),
        ("file:///etc/passwd", "not_http"),
    ],
)
def test_a_private_address_is_refused_first_hand_and_as_a_redirect(
    url: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with public_site(monkeypatch) as site:
        with pytest.raises(ir_docs.UnsafeURLError, match=reason):
            ir_docs.fetch_public_bytes(url)
        assert site.dialled == []
        site.pages["/go"] = (302, {"Location": url}, b"")
        with pytest.raises((ir_docs.UnsafeURLError, requests.HTTPError)):
            ir_docs.fetch_public_bytes("http://example.com/go")  # urllib refuses ``file:`` itself
        assert site.dialled == [(PUBLIC, 80)]


def test_a_redirect_to_a_public_host_is_followed_without_the_sec_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(acquire.SEC_CONTACT_ENV, "Owner owner@example.com")
    with public_site(monkeypatch) as site:
        site.hosts["www.sec.gov"] = [PUBLIC]
        site.pages["/old"] = (301, {"Location": "http://other.example/new"}, b"")
        site.pages["/new"] = (200, {}, b"moved")
        assert ir_docs.fetch_public_bytes("http://www.sec.gov/old") == b"moved"
        assert [(host, agent) for host, _, agent in site.asked] == [
            ("www.sec.gov", "Owner owner@example.com"),
            ("other.example", acquire.DEFAULT_USER_AGENT),
        ]
        site.pages["/port"] = (302, {"Location": "http://example.com:99999/x"}, b"")
        with pytest.raises(ir_docs.UnsafeURLError, match="malformed_url"):
            ir_docs.fetch_public_bytes("http://example.com/port")
        site.pages["/loop"] = (302, {"Location": "/loop"}, b"")
        with pytest.raises(requests.HTTPError):
            ir_docs.fetch_public_bytes("http://example.com/loop")


def test_a_response_over_the_limit_or_cut_short_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with public_site(monkeypatch) as site:
        packed = gzip.compress(b"x" * 5000)
        site.pages |= {
            "/ten": (200, {}, b"x" * 10),
            "/bomb": (200, {"Content-Encoding": "gzip"}, packed),
            "/cut": (200, {"Content-Length": "99"}, b"x" * 10),
        }
        assert ir_docs.fetch_public_bytes("http://example.com/ten", max_bytes=10) == b"x" * 10
        assert ir_docs.fetch_public_bytes("http://example.com/bomb") == b"x" * 5000
        for path, limit in (("/ten", 9), ("/bomb", 4999)):
            with pytest.raises(ir_docs.OversizeError, match="too_large"):
                ir_docs.fetch_public_bytes(f"http://example.com{path}", max_bytes=limit)
        with pytest.raises(requests.ConnectionError, match="incomplete_response"):
            ir_docs.fetch_public_bytes("http://example.com/cut")


def test_a_gzip_body_is_read_to_the_end_of_its_last_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = gzip.compress(b"a" * 5000), gzip.compress(b"b" * 700)
    noise = bytes(range(256)) * 50
    cut = gzip.compress(noise)[:-200]
    flat = zlib.compress(noise)
    packed = {
        "/two": ("gzip", first + second),
        "/padded": ("gzip", first + second + b"\0" * 8),
        "/cut": ("gzip", cut),
        "/cut-second": ("gzip", first + second[:-9]),
        "/no-trailer": ("gzip", first[:-8]),
        "/flat": ("deflate", flat),
        "/flat-cut": ("deflate", flat[:-20]),
        "/not-gzip": ("gzip", b"plain"),
    }
    with public_site(monkeypatch) as site:
        site.pages |= {
            path: (200, {"Content-Encoding": name}, body) for path, (name, body) in packed.items()
        }

        def fetch(path: str, limit: int = 20_000) -> bytes:
            return ir_docs.fetch_public_bytes(f"http://example.com{path}", max_bytes=limit)

        whole = b"a" * 5000 + b"b" * 700
        assert fetch("/two") == fetch("/padded") == fetch("/two", 5700) == whole
        assert fetch("/flat") == noise
        for path, limit in (("/two", 5699), ("/two", 5000), ("/flat", 12_799)):
            with pytest.raises(ir_docs.OversizeError, match="too_large"):
                fetch(path, limit)
        for path in ("/cut", "/cut-second", "/no-trailer", "/flat-cut"):
            with pytest.raises(requests.ConnectionError, match="incomplete_response"):
                fetch(path)
        with pytest.raises(requests.ConnectionError):
            fetch("/not-gzip")
