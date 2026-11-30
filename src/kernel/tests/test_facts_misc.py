"""Owner fact overrides, local IR files, anchored report comments, the Form 4 ten-percent
owner and the protected window on ``dcf assume``. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from kernel import __main__ as cli
from kernel import acquire, extract, facts, insiders, journal, legacy, loop, reader
from kernel.store import KernelStore

FACT: dict[str, Any] = {
    "issuer_id": 1,
    "metric_key": "fin:revenue",
    "period_end": "2026-09-30",
    "period_type": "Q3",
    "dims_json": "[]",
    "value": 100.0,
    "unit": "USD",
    "currency": "USD",
    "kind": "reported",
    "document_id": 1,
    "extractor": "synthetic",
    "captured_at": "2026-10-30T00:00:00",
    "status": "admitted",
}
BODY = (
    "## What changed\n"
    "Revenue rose 12% on cloud demand [f:1].\n"
    "- Margins held at **31%** despite hiring.\n"
    "## Risks\n"
    "Capex guidance doubled.\n"
)


def _fact(fact_id: int, **overrides: Any) -> dict[str, Any]:
    return {**FACT, "id": fact_id, **overrides}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "k.db"
    store = KernelStore.create(path)
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    store.insert_rows(
        "documents",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "sec_10q",
                "source": "sec_xbrl",
                "filed_at": "2026-10-30",
            },
            {"id": 2, "issuer_id": 1, "kind": "fmp", "source": "fmp", "filed_at": "2026-11-02"},
        ],
    )
    store.insert_rows(
        "metrics",
        [{"key": "fin:revenue", "issuer_id": None, "family": "financial", "label": "revenue"}],
    )
    store.insert_rows(
        "facts",
        [
            _fact(1, value=100.0),
            _fact(2, value=104.0, document_id=2),  # vendor: loses to the issuer filing
            _fact(3, value=101.0, status="candidate"),  # never admitted
        ],
    )
    store.insert_rows(
        "artifacts",
        [
            {
                "id": 1,
                "issuer_id": 1,
                "kind": "post_earnings_readout",
                "period_end": "2026-09-30",
                "body_md": BODY,
                "citations_json": "{}",
                "input_sha256": "x",
                "verification": "gate-v4",
                "created_at": "2026-11-01T00:00:00+00:00",
            }
        ],
    )
    store.commit()
    store.close()
    return path


@contextmanager
def _serve(db: Path, root: Path) -> Generator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.RequestHandlerClass = reader.make_handler(db, root, "2026-09-30", port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _call(url: str, data: bytes | None = None, ctype: str | None = None) -> tuple[int, str, str]:
    request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    request.add_header("Origin", url.split("/", 3)[0] + "//" + url.split("/", 3)[2])
    if ctype:
        request.add_header("Content-Type", ctype)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request) as response:
            return response.status, response.read().decode(), response.headers.get("Location", "")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), error.headers.get("Location", "")


def _resolved(db: Path) -> facts.ResolvedFact:
    store = KernelStore.open(db)
    try:
        return facts.get(store, "ACME", ["fin:revenue"], periods=["2026-09-30"]).facts[0]
    finally:
        store.close()


# --- 1. owner fact overrides ------------------------------------------------------------


def test_the_resolver_honours_an_owner_pick_and_reject(db: Path) -> None:
    assert _resolved(db).fact_id == 1 and _resolved(db).policy_version == "resolve-v2"
    store = KernelStore.open(db)
    with pytest.raises(ValueError, match="reason"):
        facts.override(store, 2, "pick", "  ")
    facts.override(store, 2, "pick", "the filing table is misread")
    store.close()
    picked = _resolved(db)
    assert (picked.fact_id, picked.value) == (2, 104.0)
    assert picked.override is not None and "misread" in picked.override
    assert [a.fact_id for a in picked.alternates] == [1]
    store = KernelStore.open(db)
    facts.override(store, 3, "pick", "the candidate is the right figure")  # never admitted
    store.close()
    again = _resolved(db)
    assert again.fact_id == 3  # one pick per group: the newer pick wins, the older retires
    store = KernelStore.open(db)
    assert [r["status"] for r in store.fact_decisions(1)] == ["retired", "active"]
    facts.override(store, 3, "clear", "back to policy")
    facts.override(store, 1, "reject", "wrong period")
    as_of = facts.get(store, "ACME", ["fin:revenue"], as_of="2026-11-01T00:00:00").facts[0]
    values = [r["value"] for r in store.facts_by_id([1, 2, 3])]
    store.close()
    assert as_of.fact_id == 1  # a decision made after as_of is not yet known
    rejected = _resolved(db)
    assert rejected.fact_id == 2 and rejected.rejected == (1,)
    assert rejected.agreement == "single"  # a rejected fact does not make a conflict
    assert values == [100.0, 104.0, 101.0]  # facts never change: decisions sit beside them


def test_cli_override_and_the_fact_page_control(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["facts", "override", "--db", str(db), "--fact", "2", "--action", "pick"]
    assert cli.main([*argv, "--reason", "synthetic reason"]) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "pick"
    assert cli.main(["facts", "override", "--db", str(db), "--fact", "99", "--action",
                     "reject", "--reason", "x"]) == 4  # fmt: skip
    with _serve(db, tmp_path) as base:
        status, page, _ = _call(base + "/s/f1")
        assert status == 200 and "Pick this fact" in page and "Reject this fact" in page
        status, page, _ = _call(base + "/s/f2")
        assert "picked" in page and "synthetic reason" in page and "Clear the decision" in page
        form = urlencode({"action": "reject", "reason": "vendor rounding"}).encode()
        status, _, where = _call(base + "/fact/2/override", form)
        assert (status, where) == (303, "/s/f2")
        status, page, _ = _call(base + "/fact/2/override", urlencode({"action": "pick"}).encode())
        assert status == 400 and "reason" in page
        company = _call(base + "/c/ACME")[1]
        assert "Owner fact decisions (2)" in company and "vendor rounding" in company
    assert _resolved(db).fact_id == 1 and _resolved(db).rejected == (2,)


def _legacy_overrides(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE fact_overrides (id INTEGER PRIMARY KEY, user_id TEXT, ticker TEXT, "
        "period_end TEXT, fiscal_period_type TEXT, fact_kind TEXT, fact_key TEXT, action TEXT, "
        "value REAL, unit TEXT, value_json TEXT, source_accession TEXT, status TEXT, "
        "rationale TEXT, created_by TEXT, created_at TEXT, retired_at TEXT)"
    )
    rows = [
        (1, "u", "GOOG", "2026-09-30", "Q3", "segment", "product", "replace", None, "USD",
         json.dumps({"Cloud": 2_000, "Search & other": 9_000}), "0000000000-26-000001",
         "active", "vendor split was wrong", "owner", "2026-10-01T10:00:00", None),
        (2, "u", "GOOG", "2026-09-30", "Q3", "segment", "product", "replace", None, "USD",
         json.dumps({"Cloud": 2_000}), None, "active", "matches", "owner", "2026-10-02", None),
        (3, "u", "ZETA", "2026-07-31", "Q2", "kpi", "billings", "replace", 5.0, "USD", None,
         None, "retired", "typo", "owner", "2026-10-03T09:00:00", "2026-10-03T10:30:00"),
    ]  # fmt: skip
    conn.executemany(f"INSERT INTO fact_overrides VALUES ({', '.join('?' * 17)})", rows)
    conn.commit()
    conn.close()
    return path


def test_legacy_overrides_carry_as_satisfied_active_or_retired(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "GOOGL"}])
    store.insert_rows(
        "metrics",
        [
            {"key": "kpi:GOOGL:cloud_revenue", "issuer_id": 1, "family": "kpi", "label": "Cloud revenue"},
            {"key": "kpi:GOOGL:search_revenue", "issuer_id": 1, "family": "kpi", "label": "Search & other revenue"},
        ],
    )  # fmt: skip
    store.insert_rows(
        "facts",
        [
            _fact(1, issuer_id=1, metric_key="kpi:GOOGL:cloud_revenue", value=2_000e6,
                  document_id=None),
            _fact(2, issuer_id=1, metric_key="kpi:GOOGL:search_revenue", value=9_100e6,
                  document_id=None),
        ],
    )  # fmt: skip
    store.commit()
    legacy_db = _legacy_overrides(tmp_path / "legacy.db")
    counts = legacy.copy_fact_overrides(store, legacy_db)
    assert counts == {"carried": 3, "active": 1, "satisfied": 1, "retired": 1, "already": 0}
    assert legacy.copy_fact_overrides(store, legacy_db)["already"] == 3
    rows = {r["legacy_ref"]: r for r in store.fact_decisions(1)}
    differ = json.loads(rows["fact_overrides:1"]["payload_json"])
    assert rows["fact_overrides:1"]["status"] == "active"
    assert {c["segment"]: c["result"] for c in differ["compare"]} == {
        "Cloud": "agree",  # 2,000 (millions) is the kernel's 2,000e6
        "Search & other": "differ",
    }
    assert differ["legacy_ticker"] == "GOOG" and "user_id" not in differ["legacy"]
    assert rows["fact_overrides:2"]["status"] == "satisfied"
    retired = store.fact_decision_by_legacy_ref("fact_overrides:3")
    assert retired is not None and retired["status"] == "retired" and retired["retired_at"]
    # A carried record is history: it never changes what the resolver returns.
    found = facts.get(store, "GOOGL", ["kpi:GOOGL:search_revenue"]).facts[0]
    assert (found.fact_id, found.override) == (2, None)
    store.close()


# --- 4. Form 4 ten-percent owner -----------------------------------------------------------

FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>0000000001</issuerCik></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerName>Fund Example LP</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship>%s</reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-02</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>10</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>9000</value>
      </sharesOwnedFollowingTransaction></postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""


@pytest.mark.parametrize(
    ("flags", "title", "floor"),
    [
        (b"<isTenPercentOwner>1</isTenPercentOwner>", "10% owner", 0.6),
        (b"<isDirector>1</isDirector><isTenPercentOwner>true</isTenPercentOwner>",
         "Director, 10% owner", 0.4),  # legacy: a director floor first
        (b"<isOfficer>1</isOfficer>", "Officer", 0.5),
    ],
)  # fmt: skip
def test_form4_relationship_flags_set_the_role_floor(
    tmp_path: Path, flags: bytes, title: str, floor: float
) -> None:
    (row,) = extract.form4_rows(FORM4 % flags, document_id=1)
    assert json.loads(row["cells_json"])["title"] == title
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    got = acquire.store_bytes(
        store, ticker="ACME", source="sec_edgar", kind=extract.FORM4_KIND,
        url="https://www.sec.gov/x/form4.xml", content=FORM4 % flags, period_end="2026-11-02",
    )  # fmt: skip
    assert got.document_id is not None
    extract.document(store, got.document_id)
    store.commit()
    (signal,) = insiders.signals(store, "ACME", today=dt.date(2026, 11, 20))
    store.close()
    size = min(1.0, math.log10(10_000) / 8.0)
    assert signal["signal_strength"] == pytest.approx(floor * size, abs=1e-4)


# --- 5. protected window on dcf assume -------------------------------------------------------


def test_dcf_assume_refuses_in_the_protected_window(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def protected(now: dt.datetime) -> bool:
        return True

    monkeypatch.setattr(loop, "protected", protected)

    def never(*args: object, **kwargs: object) -> object:
        raise AssertionError("no LLM call in the protected window")

    monkeypatch.setattr(cli.dcf_assume, "propose", never)
    assert cli.main(["dcf", "assume", "--db", str(db), "--ticker", "ACME"]) == 4
    assert "protected LLM window" in capsys.readouterr().err


# --- 6. local issuer files -----------------------------------------------------------------

DECK = b"<html><body><h1>Acme Q3 deck</h1><p>Cloud revenue rose to a record.</p></body></html>"


def test_acquire_file_keeps_a_named_hashed_local_document(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "private-folder"
    folder.mkdir()
    deck = folder / "acme-q3-deck.html"
    deck.write_bytes(DECK)
    argv = ["acquire", "--db", str(db), "--ticker", "ACME", "--file", str(deck)]
    assert cli.main([*argv, "--kind", "ir_presentation", "--period-end", "2026-09-30"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["extract"]["status"] == "extracted"
    store = KernelStore.open(db)
    (doc,) = store.documents_by_id([done["acquire"]["document_id"]])
    digest = hashlib.sha256(DECK).hexdigest()
    assert doc["url"] == f"file:acme-q3-deck.html#sha256={digest}" and doc["sha256"] == digest
    assert doc["source_path"] == "acme-q3-deck.html" and "private-folder" not in str(dict(doc))
    assert (doc["source"], doc["kind"], doc["period_end"]) == (
        "ir_doc",
        "ir_presentation",
        "2026-09-30",
    )
    assert store.blob(digest).read_bytes() == DECK
    store.begin()
    again = acquire.local_file(
        store, ticker="ACME", name="copy.html", content=DECK, kind="ir_presentation",
        period_end="2026-09-30",
    )  # fmt: skip
    store.commit()
    store.close()
    assert again.reused and again.document_id == doc["id"]  # same bytes, one document


def _upload(base: str, name: str, data: bytes, kind: str, period: str) -> tuple[int, str, str]:
    edge = "kernel-test-boundary"
    parts = [
        f'--{edge}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode()
        + data
        + b"\r\n"
    ]
    for field, value in (("kind", kind), ("period_end", period)):
        parts.append(
            f'--{edge}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
        )
    body = b"".join(parts) + f"--{edge}--\r\n".encode()
    return _call(base + "/c/ACME/upload", body, f"multipart/form-data; boundary={edge}")


def test_the_company_page_uploads_an_issuer_document(db: Path, tmp_path: Path) -> None:
    with _serve(db, tmp_path) as base:
        page = _call(base + "/c/ACME")[1]
        assert "Add the document" in page and "ir_presentation" in page
        status, _, where = _upload(base, "deck.html", DECK, "ir_presentation", "2026-09-30")
        assert status == 303 and where.startswith("/s/d")
        shown = _call(base + where)[1]
        assert "file:deck.html#sha256=" in shown and "Cloud revenue rose" in shown
        assert _upload(base, "deck.html", DECK, "not_a_kind", "2026-09-30")[0] == 400
        assert _upload(base, "deck.html", DECK, "ir_presentation", "Q3")[0] == 400
        assert _upload(base, "deck.html", b"", "ir_presentation", "2026-09-30")[0] == 400


# --- 7. anchored report comments -------------------------------------------------------------


def test_attach_finds_the_quote_by_context_then_the_section() -> None:
    lines = reader.plain_lines("## A\nThe rate rose.\n## B\nThe rate rose.\n")
    at = journal.anchor(quote="rate rose", before="B The", section="B")
    assert journal.attach(lines, at) == (3, "quote")  # the second occurrence, by context
    assert journal.attach(lines, journal.anchor(quote="gone", section="b")) == (2, "section")
    assert journal.attach(lines, journal.anchor(quote="gone", section="C")) == (None, "unplaced")
    cites = reader.plain_lines("Revenue **rose** [f:12].")
    assert journal.attach(cites, journal.anchor(quote="rose f12")) == (0, "quote")


def test_comments_re_attach_after_the_readout_is_re_rendered(db: Path, tmp_path: Path) -> None:
    with _serve(db, tmp_path) as base:
        page = _call(base + "/c/ACME")[1]
        assert "data-anchor-artifact='1'" in page and "anchor-add" in page
        note = {
            "artifact_id": "1",
            "quote": "despite hiring",
            "before": "Margins held at 31%",
            "after": ".",
            "section": "What changed",
            "body": "Is hiring slowing?",
            "next": "/r/1",
        }
        status, _, where = _call(base + "/comment", urlencode(note).encode())
        assert (status, where) == (303, "/r/1")
        lost = note | {"quote": "Capex guidance doubled", "section": "Risks", "body": "Watch capex"}
        assert _call(base + "/comment", urlencode(lost).encode())[0] == 303
        assert _call(base + "/comment", urlencode(note | {"artifact_id": "9"}).encode())[0] == 400
        shown = _call(base + "/r/1")[1]
        hiring = shown.index("despite hiring")
        assert shown.index("Is hiring slowing?") > hiring > shown.index("What changed")
        store = KernelStore.open(db)
        (row,) = [r for r in store.journal(issuer_id=1) if r["body"] == "Is hiring slowing?"]
        assert row["kind"] == "question"
        anchor = json.loads(row["detail_json"])["anchor"]
        assert anchor == {
            "kind": "text",
            "quote": "despite hiring",
            "before": "Margins held at 31%",
            "after": ".",
            "section": "What changed",
            "artifact_id": 1,
            "artifact_kind": "post_earnings_readout",
        }
        new = BODY.replace(
            "Margins held at **31%** despite hiring.", "Margins held despite hiring."
        )
        new = new.replace("Capex guidance doubled.", "Capex guidance rose.")
        store.begin()
        store.insert_rows(
            "artifacts",
            [
                {
                    "id": 2,
                    "issuer_id": 1,
                    "kind": "post_earnings_readout",
                    "period_end": "2026-12-31",
                    "body_md": new,
                    "citations_json": "{}",
                    "input_sha256": "y",
                    "verification": "gate-v4",
                    "created_at": "2027-02-01T00:00:00+00:00",
                }
            ],
        )
        store.commit()
        store.close()
        again = _call(base + "/r/2")[1]
        assert again.index("Is hiring slowing?") > again.index("despite hiring")  # by quote
        risks = again.index("Risks</h")
        assert again.index("Watch capex") > risks and "re-attached to its section" in again


def test_legacy_comments_carry_with_their_anchors(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.commit()
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        "CREATE TABLE analyst_notes (id INTEGER PRIMARY KEY, source TEXT, source_ref TEXT, "
        "anchor_type TEXT, anchor_key TEXT, fact_ref TEXT, context_json TEXT)"
    )
    conn.executemany(
        "INSERT INTO analyst_notes VALUES (?, 'comment', ?, ?, ?, ?, ?)",
        [
            (7, "GOOG/2026-08-01/c1", "free_text", "cloud margin", None, "{}"),
            (8, "GOOG/2026-07-01/c9", "kpi_ledger_row", "Paid clicks", "kpi:GOOG:9",
             json.dumps({"selected_text": "Paid clicks +4%", "tab": "earnings"})),
        ],
    )  # fmt: skip
    conn.commit()
    conn.close()
    store.begin()
    for note_id in (7, 8):  # as an earlier journal import left them, with no kernel anchor
        store.insert_one(
            "journal",
            {
                "issuer_id": store.ensure_issuer("GOOGL"),
                "kind": "observation",
                "body": f"note {note_id}",
                "created_at": "2026-08-02",
                "status": "open",
                "author": "owner",
                "legacy_ref": f"analyst_notes:{note_id}",
            },
        )
    store.commit()
    folder = tmp_path / "report_comments" / "GOOG"
    folder.mkdir(parents=True)
    (folder / "2026-08-01.json").write_text(
        json.dumps(
            {
                "ticker": "GOOG",
                "report_date": "2026-08-01",
                "comments": [
                    {
                        "id": "c1",
                        "comment": "mirrored",
                        "anchor": {
                            "type": "free_text",
                            "key": "cloud margin",
                            "parent_landmark": "Segments",
                            "occurrence_index": 1,
                        },
                    },
                    {
                        "id": "c2",
                        "comment": "file only",
                        "selected_text": "YouTube ads",
                        "anchor": {"type": "failure_mode", "key": "ads slowdown"},
                    },
                ],
            }
        )
    )
    counts = legacy.copy_comments(store, folder.parent, legacy_db)
    assert counts == {"files": 2, "notes": 2, "copied": 1, "already_mirrored": 1, "anchored": 3}
    assert legacy.copy_comments(store, folder.parent, legacy_db)["anchored"] == 0  # idempotent

    def anchor_of(ref: str) -> dict[str, Any]:
        row = store.journal_by_legacy_ref(ref)
        assert row is not None
        return json.loads(row["detail_json"])["anchor"]

    assert anchor_of("analyst_notes:7") == {
        "kind": "text",
        "quote": "cloud margin",
        "section": "Segments",
        "legacy_type": "free_text",
        "occurrence": 1,
    }
    assert anchor_of("analyst_notes:8") == {
        "kind": "kpi",
        "kpi": "Paid clicks",
        "quote": "Paid clicks +4%",
        "section": "earnings",
        "legacy_type": "kpi_ledger_row",
        "fact_ref": "kpi:GOOG:9",
    }
    copied = store.journal_by_legacy_ref("report_comments:GOOG/2026-08-01/c2")
    assert copied is not None and store.ticker(int(copied["issuer_id"])) == "GOOGL"
    assert json.loads(copied["detail_json"])["anchor"]["section"] == "ads slowdown"
    store.close()
