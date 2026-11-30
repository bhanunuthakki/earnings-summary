"""K8 reader parity: the DCF workbook actions, Ask follow-ups, new decision drafts, red-team
responses and tenets work from the page, as legacy's controls did. Synthetic data only."""

from __future__ import annotations

import html
import io
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from kernel import dcf, dcf_assume, dcf_sheets, drafts, journal, lenses, llm, reader, risk, tenets
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF
from kernel.tests.test_k7 import seedable


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "k.db"
    store = KernelStore.create(path)
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    store.commit()
    store.close()
    return path


@contextmanager
def _serve(db: Path, root: Path, tools: reader.Tools | None = None) -> Generator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.RequestHandlerClass = reader.make_handler(db, root, "2026-09-30", port, tools)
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


def _call(
    url: str, data: bytes | None = None, origin: str | None = None, ctype: str | None = None
) -> tuple[int, bytes, dict[str, str]]:
    request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if origin:
        request.add_header("Origin", origin)
    if ctype:
        request.add_header("Content-Type", ctype)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read(), dict(error.headers)


def _page(url: str) -> str:
    status, body, _ = _call(url)
    assert status == 200
    return body.decode()


def _multipart(name: str, filename: str, data: bytes) -> tuple[bytes, str]:
    edge = "kernel-test-boundary"
    body = (
        (
            f'--{edge}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{edge}--\r\n".encode()
    )
    return body, f"multipart/form-data; boundary={edge}"


class _Request:
    def __init__(self, result: object) -> None:
        self.result = result

    def execute(self) -> object:
        return self.result


class _Drive:
    """A fake Drive v3 client holding one file."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.data = b""
        self.minute = 0  # Drive's modifiedTime, in minutes after 2026-11-01

    def stamp(self) -> str:
        return f"2026-11-01T{self.minute // 60:02d}:{self.minute % 60:02d}:00.000Z"

    def owner_edits(self) -> None:
        self.minute += 5

    def get(self, **kw: Any) -> _Request:
        return _Request({"modifiedTime": self.stamp()})

    def files(self) -> _Drive:
        return self

    def permissions(self) -> _Drive:
        return self

    def create(self, **kw: Any) -> _Request:
        self.calls.append("create" if "media_body" in kw else "share")
        if "media_body" in kw:
            self.data = Path(kw["media_body"]).read_bytes()
            self.minute += 1
        return _Request({"id": "sheet-1", "modifiedTime": self.stamp()})

    def update(self, **kw: Any) -> _Request:
        self.calls.append(f"update:{kw['fileId']}")
        self.data = Path(kw["media_body"]).read_bytes()
        self.minute += 1
        return _Request({"id": kw["fileId"], "modifiedTime": self.stamp()})

    def export(self, **kw: Any) -> _Request:
        return _Request(self.data)


def _runs(db: Path) -> list[Any]:
    store = KernelStore.open(db)
    try:
        return store.series("dcf:ACME:fcff")
    finally:
        store.close()


def _save_run(db: Path) -> None:
    store = KernelStore.open(db)
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    store.close()


def test_workbook_download_upload_and_the_sheet_round_trip(db: Path, tmp_path: Path) -> None:
    _save_run(db)
    drive = _Drive()
    tools = reader.Tools(
        push=lambda s, t, share, over: dcf_sheets.push(
            s, t, drive, share_with=share, overwrite=over, media=str
        ),
        pull=lambda s, t: dcf_sheets.pull(s, t, drive, on="2026-11-03"),
    )
    with _serve(db, tmp_path, tools) as base:
        company = _page(base + "/c/ACME")
        for control in ("Download workbook", "Upload and revalue", "Create the Google Sheet"):
            assert control in company
        assert "Rebuild from the latest print" in company and "Propose assumptions" in company
        status, data, headers = _call(base + "/dcf/ACME/workbook")
        assert (
            status == 200
            and data.startswith(b"PK")
            and "attachment" in headers["Content-Disposition"]
        )
        assert len(_runs(db)) == 1  # the download stored nothing
        book = load_workbook(io.BytesIO(data))
        sheet = book["Inputs"]
        row = next(
            r for r in range(2, sheet.max_row + 1) if sheet.cell(r, 1).value == "exit_multiple"
        )
        sheet.cell(row, 2, 20.0)
        edited = io.BytesIO()
        book.save(edited)
        body, ctype = _multipart("workbook", "ACME edited.xlsx", edited.getvalue())
        assert _call(base + "/dcf/ACME/import", body, base, ctype)[0] == 303
        detail = json.loads(_runs(db)[-1]["detail_json"])
        assert (
            detail["source"]["kind"] == "sheet_import" and detail["inputs"]["exit_multiple"] == 20
        )
        assert detail["source"]["path"] == "ACME_edited.xlsx"
        wrong, _ = _multipart("workbook", "x.xlsx", edited.getvalue())
        assert _call(base + "/dcf/OTHER/import", wrong, base, ctype)[0] == 400  # header names ACME
        junk, _ = _multipart("workbook", "x.xlsx", b"not a workbook")
        status, page, _ = _call(base + "/dcf/ACME/import", junk, base, ctype)
        assert status == 400 and b"not a kernel DCF workbook" in page
        assert _call(base + "/dcf/ACME/import", body, "https://evil.example", ctype)[0] == 403
        push = b"share_with=owner%40example.com"
        assert _call(base + "/dcf/ACME/push", push, base)[0] == 303
        assert drive.calls == ["create", "share"]
        company = _page(base + "/c/ACME")
        assert "docs.google.com/spreadsheets/d/sheet-1/edit" in company
        assert "Pull edits from the Sheet" in company and "Press Push to the Sheet again" in company
        assert _call(base + "/dcf/ACME/push", b"x=1", base)[0] == 303
        assert drive.calls[-1] == "update:sheet-1"
        drive.owner_edits()  # the owner changes the Sheet: the next push stops
        status, page, _ = _call(base + "/dcf/ACME/push", b"x=1", base)
        assert status == 200 and b"pull first" in page and b"Overwrite the Sheet" in page
        assert drive.calls[-1] == "update:sheet-1" and drive.calls.count("update:sheet-1") == 1
        assert _call(base + "/dcf/ACME/push", b"overwrite=1", base)[0] == 303
        assert drive.calls.count("update:sheet-1") == 2
        drive.owner_edits()
        assert _call(base + "/dcf/ACME/pull", b"x=1", base)[0] == 303
        assert _call(base + "/dcf/ACME/push", b"x=1", base)[0] == 303  # pulled: pushes again
    assert len(_runs(db)) == 3
    with _serve(db, tmp_path) as base:  # no Sheets tool wired: refused, said plainly
        status, page, _ = _call(base + "/dcf/ACME/push", b"x=1", base)
        assert status == 400 and b"Google Sheets is not wired" in page


def test_rebuild_previews_then_saves(db: Path, tmp_path: Path) -> None:
    store = KernelStore.open(db)
    seedable(store, "ACME", 1, 2_400e6)
    assert not isinstance(dcf.new(store, "ACME", {"exit_multiple": "15"}, on="2026-11-20"), dict)
    store.close()
    with _serve(db, tmp_path) as base:
        status, page, _ = _call(base + "/dcf/ACME/rebuild", b"action=preview", base)
        assert status == 200 and b"Preview (not saved)" in page and b"Save as a new run" in page
        assert b"Kept:" in page and b"exit_multiple" in page
        assert len(_runs(db)) == 1
        assert _call(base + "/dcf/ACME/rebuild", b"action=save", base)[0] == 303
    detail = json.loads(_runs(db)[-1]["detail_json"])
    assert detail["source"]["kind"] == "full_refresh" and detail["inputs"]["exit_multiple"] == 15


def test_the_assumption_pass_is_shown_for_review_and_saves_through_dcf_assume(
    db: Path, tmp_path: Path
) -> None:
    from urllib.parse import urlencode

    from kernel.tests.test_dcf_edges import assumption_answer, assumption_record, revenue_cite

    store = KernelStore.open(db)
    seedable(store, "ACME", 1, 2_400e6)
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    cite = revenue_cite(store)
    store.close()
    answers = [
        assumption_answer(cite, tax_rate=0.9, reasoning="Margins reach 30% by the terminal year."),
        assumption_answer(
            cite, consensus_comparison="", assumption_records=[assumption_record("beta", cite)]
        ),
    ]

    def fake(prompt: str) -> llm.Completion:
        return llm.Completion(text=json.dumps(answers.pop(0)), model="test")

    tools = reader.Tools(
        assume=lambda s, t: dcf_assume.propose(s, t, on="2026-11-29", complete=fake)
    )
    with _serve(db, tmp_path, tools) as base:
        status, body, _ = _call(base + "/dcf/ACME/assume", b"x=1", base)
        page = body.decode()
        assert status == 200 and "Proposal (not saved)" in page and "analyst inference" in page
        assert "Refused (out of range, never clipped)" in page and "tax_rate 0.9" in page
        assert "The story" in page and "Growth fades" in page  # narrative, gated and shown
        assert "Against consensus" in page and "Competition could slow growth" in page
        assert "Withheld by the citation gate" in page and "uncited_figure" in page
        assert "reported_fact" in page and "medium confidence" in page
        assert "name='in:" not in page and "Cannot be saved" not in page
        assert len(_runs(db)) == 1
        start = page.index("name='proposal' value='") + len("name='proposal' value='")
        reviewed = html.unescape(page[start : page.index("'", start)])
        form = urlencode({"action": "save", "proposal": reviewed}).encode()
        assert _call(base + "/dcf/ACME/assume", form, base)[0] == 303
        kept = json.loads(_runs(db)[-1]["detail_json"])["source"]["assumption_pass"]
        assert (
            kept["prose"]["narrative"].startswith("Revenue was") and "reasoning" in kept["withheld"]
        )
        assert kept["why"]["exit_multiple"]["anchor_class"] == "reported_fact"
        assert _call(base + "/dcf/ACME/assume", form, base)[0] == 400  # the run moved on
        status, body, _ = _call(base + "/dcf/ACME/assume", b"x=1", base)
        page = body.decode()  # incomplete records: shown, with no Save
        assert "Cannot be saved" in page and "missing record for exit_multiple" in page
        assert "consensus_comparison is empty" in page and "name='proposal'" not in page
    assert len(_runs(db)) == 2
    with _serve(db, tmp_path) as base:
        assert _call(base + "/dcf/ACME/assume", b"x=1", base)[0] == 400


def test_the_journal_form_records_a_sizing_intent_and_rows_carry_their_anchor_id(
    db: Path, tmp_path: Path
) -> None:
    with _serve(db, tmp_path) as base:
        page = _page(base + "/j")
        assert "name='target_weight_pct'" in page and "name='conviction'" in page
        form = b"kind=intent&ticker=acme&target_weight_pct=6&conviction=&body=Room+to+add&next=/j"
        assert _call(base + "/j", form, base)[0] == 303
        assert _call(base + "/j", b"kind=intent&ticker=ACME&target_weight_pct=7", base)[0] == 303
        assert _call(base + "/j", b"kind=intent&ticker=ACME&conviction=9", base)[0] == 400
        assert _call(base + "/j", b"kind=observation&ticker=ACME&body=", base)[0] == 400
        page = _page(base + "/j")
    store = KernelStore.open(db)
    try:
        rows = [r for r in store.journal() if r["kind"] == "intent"]
        assert [r["status"] for r in rows] == ["open", "superseded"]  # newest first
        assert risk.targets(store) == {"ACME": 7.0}
        assert all(f"<tr id='j{r['id']}'>" in page for r in rows)  # /j#j<id> lands on the row
    finally:
        store.close()


@pytest.mark.parametrize("engine", ["platform_fcfe", "bank_excess_return"])
def test_rebuild_is_offered_for_every_engine_and_names_what_it_did_not_refresh(
    db: Path, tmp_path: Path, engine: str
) -> None:
    from kernel.tests.dcf_synthetic import BANK, PLATFORM
    from kernel.tests.test_k7 import series_row

    inputs = PLATFORM if engine == "platform_fcfe" else BANK
    store = KernelStore.open(db)
    dcf.save(store, "ACME", engine, inputs, on="2026-11-01", source={})
    store.add_series([{**series_row("price:ACME", inputs["price"], "2026-11-28", "price"),
                       "unit": "USD"}])  # fmt: skip
    store.commit()
    store.close()
    with _serve(db, tmp_path) as base:
        company = _page(base + "/c/ACME")
        assert "Rebuild from the latest print" in company and "Propose assumptions" not in company
        status, body, _ = _call(base + "/dcf/ACME/rebuild", b"action=preview", base)
        assert status == 200 and "Not refreshed: " in body.decode()
        assert dcf.NOT_REFRESHED[engine][:40] in html.unescape(body.decode())


def test_ask_follow_up_continues_the_same_conversation(db: Path, tmp_path: Path) -> None:
    store = KernelStore.open(db)
    store.insert_rows(
        "conversations", [{"id": 4, "scope": "PORTFOLIO", "started_at": "2026-11-28"}]
    )
    store.insert_rows(
        "messages",
        [
            {"conversation_id": 4, "role": "user", "body": "Where is the book exposed?",
             "created_at": "2026-11-28"},
            {"conversation_id": 4, "role": "assistant", "body": "Rates.", "created_at": "2026-11-28"},
        ],
    )  # fmt: skip
    store.commit()
    store.close()
    asked: list[tuple[str, str, int | None]] = []

    def asker(s: KernelStore, ticker: str, question: str, follow: int | None) -> int | None:
        asked.append((ticker, question, follow))
        return follow or 9

    with _serve(db, tmp_path, reader.Tools(ask=asker)) as base:
        page = _page(base + "/a/4")
        assert "name='conversation' value='4'" in page and "Follow up (PORTFOLIO)" in page
        status, _, headers = _call(base + "/a", b"conversation=4&question=And+FX%3F", base)
        assert status == 303 and headers["Location"] == "/a/4"
        assert _call(base + "/a", b"ticker=portfolio&question=Biggest+risk", base)[0] == 303
        assert asked == [("", "And FX?", 4), ("PORTFOLIO", "Biggest risk", None)]
        assert _call(base + "/a", b"conversation=99&question=x", base)[0] == 400
        assert _call(base + "/a", b"question=x", base)[0] == 400
        assert len(asked) == 2


def _waiting(store: KernelStore, body: str, **fields: Any) -> int:
    return journal.add(
        store, body=body, kind="decision", ticker="ACME", author="agent",
        detail={"draft": drafts.WAITING, **fields},
    )  # fmt: skip


def test_new_decision_drafts_confirm_correct_and_dismiss_from_today(
    db: Path, tmp_path: Path
) -> None:
    store = KernelStore.open(db)
    group = {"ticker": "ACME", "action": "buy", "group": "ACME:2026-11-20:buy"}
    first = _waiting(store, "Tracker buy fill", amount_usd=100.0, **group)
    _waiting(store, "Tracker buy fill", amount_usd=50.0, **group)
    note = _waiting(store, "Thinking of trimming", ticker="ACME", action="sell", source="note")
    stale = _waiting(store, "Musing on a sale", ticker="ACME", action="sell")
    legacy = store.insert_one(
        "journal",
        {"kind": "decision", "body": "Old legacy draft", "created_at": "2026-10-01",
         "status": "open", "author": "agent", "legacy_ref": "decision_drafts:1",
         "detail_json": json.dumps({"draft": drafts.WAITING, "action": "buy"})},
    )  # fmt: skip
    store.commit()
    store.close()
    with _serve(db, tmp_path) as base:
        today = _page(base + "/")
        assert "Decision drafts (3)" in today and "2 fills" in today and "$150" in today
        assert "1 drafts copied from legacy wait on" in today
        assert "Press Dismiss again to confirm" in today
        assert _call(f"{base}/draft/{first}/confirm", b"next=/", base)[0] == 303
        fix = b"ticker=acme&action=trim&amount_usd=%24200&amount_pct=&rationale=Too+big"
        assert _call(f"{base}/draft/{note}/correct", fix, base)[0] == 303
        assert _call(f"{base}/draft/{stale}/correct", b"amount_usd=lots", base)[0] == 400
        assert _call(f"{base}/draft/{stale}/dismiss", b"next=/", base)[0] == 303
        assert _call(f"{base}/draft/{legacy}/confirm", b"next=/", base)[0] == 400  # on /review
        assert "Decision drafts (0)" in _page(base + "/")
    store = KernelStore.open(db)
    made = {
        r["body"]: json.loads(r["detail_json"])
        for r in store.journal()
        if r["author"] == "owner" and r["kind"] == "decision"
    }
    assert made["buy ACME ($150)"]["size_usd"] == 150.0
    assert made["trim ACME ($200): Too big"]["recommendation_kind"] == "trim"
    states = {
        int(r["id"]): (r["status"], json.loads(r["detail_json"])["draft"])
        for r in store.journal()
        if r["author"] == "agent"
    }
    assert states[first] == ("superseded", "confirmed") and states[first + 1][1] == "confirmed"
    assert states[note] == ("superseded", "corrected")
    assert states[stale] == ("archived", "dismissed") and states[legacy][1] == drafts.WAITING
    store.close()


def test_red_team_responses_and_tenets_from_the_journal(db: Path, tmp_path: Path) -> None:
    store = KernelStore.open(db)
    attack = {"lens": "red_team", "title": "Churn", "attack": "Renewals slip", "severity": "high",
              "question": "Is churn rising?", "proposed_change": "Track renewals"}  # fmt: skip
    one, two = lenses.record_items(
        store, "ACME", [attack, attack | {"question": "Q2?"}], None, "2026-11"
    )
    old = tenets.add(store, "Let winners run", "tenet:winners")
    idea = tenets.add(
        store, "Trim at 8%", "tenet:winners", state="proposed", author="agent", sources=[one]
    )
    spare = tenets.add(store, "Buy dips", None, state="proposed", author="agent", sources=[one])
    store.close()
    with _serve(db, tmp_path) as base:
        page = _page(base + "/j")
        assert "Refute" in page and "Accept" in page and "Defer" in page
        assert "red team · high · Churn" in page and "Attack: Renewals slip" in page
        assert "Proposed: approve to adopt" in page and "Let winners run" in page
        assert _call(f"{base}/rt/{one}", b"action=defer&next=/j", base)[0] == 303
        assert "deferred once" in _page(base + "/j")
        assert _call(f"{base}/rt/{one}", b"action=defer", base)[0] == 400
        assert _call(f"{base}/rt/{one}", b"action=refute&note=", base)[0] == 400
        assert _call(f"{base}/rt/{one}", b"action=refute&note=Renewals+held", base)[0] == 303
        assert _call(f"{base}/rt/{two}", b"action=accept", base)[0] == 303
        assert _call(f"{base}/tenet/{idea}/approve", b"next=/j", base)[0] == 303
        assert _call(f"{base}/tenet/{spare}/reject", b"next=/j", base)[0] == 303
        assert _call(f"{base}/tenet/{idea}/revert", b"next=/j", base)[0] == 303
        assert _call(f"{base}/tenet", b"body=Size+by+conviction&scope=", base)[0] == 303
        assert _call(f"{base}/tenet/{idea}/bogus", b"x=1", base)[0] == 400
    store = KernelStore.open(db)
    rows = {int(r["id"]): r for r in store.journal()}
    assert json.loads(rows[one]["detail_json"])["response_note"] == "Renewals held"
    assert rows[two]["status"] == "resolved"
    assert any(r["kind"] == "intent" and r["ref_id"] == two for r in rows.values())
    assert (rows[old]["status"], rows[idea]["status"], rows[spare]["status"]) == (
        "open",
        "superseded",
        "archived",
    )
    assert [str(r["body"]) for r in tenets.rows(store)] == ["Let winners run", "Size by conviction"]
    store.close()


def test_private_origin_is_exactly_the_configured_one() -> None:
    assert reader.private_origin("https://Host.Example.ts.net/") == "https://host.example.ts.net"
    assert reader.private_origin("https://host.example.ts.net:8443") == (
        "https://host.example.ts.net:8443"
    )
    for wider in ("", "host.example.ts.net", "https://host.example.ts.net/app",
                  "https://u:p@host.example.ts.net", "ftp://host.example.ts.net",
                  "https://host.example.ts.net?x=1", "https://host:99999"):  # fmt: skip
        assert reader.private_origin(wider) is None


def test_writes_accept_the_private_origin_and_nothing_wider(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(reader.PRIVATE_ORIGIN_ENV, "https://host.example.ts.net")
    with _serve(db, tmp_path) as base:
        note = b"body=From+the+phone&kind=observation"
        assert _call(base + "/j", note, "https://host.example.ts.net")[0] == 303
        assert _call(base + "/j", note, "https://other.example.ts.net")[0] == 403
        assert _call(base + "/j", note, "http://host.example.ts.net")[0] == 403
        assert _call(base + "/j", note, base)[0] == 303
    monkeypatch.delenv(reader.PRIVATE_ORIGIN_ENV)
    with _serve(db, tmp_path) as base:
        assert _call(base + "/j", note, "https://host.example.ts.net")[0] == 403


def test_healthz_reports_the_schema_and_whether_the_database_opens(
    db: Path, tmp_path: Path
) -> None:
    with _serve(db, tmp_path) as base:
        status, body, headers = _call(base + "/healthz")
        said = json.loads(body)
        assert status == 200 and headers["Content-Type"] == "application/json"
        assert said["db"] == "ok" and said["schema"] == reader.SCHEMA_VERSION and said["gate"]
    with _serve(tmp_path / "missing.db", tmp_path) as base:
        status, body, _ = _call(base + "/healthz")
        assert status == 503 and json.loads(body)["reason"] == "FileNotFoundError"
