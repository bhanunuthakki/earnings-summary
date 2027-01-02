"""The loop does not repeat itself: evidence that says the same keeps its readout, figures keep
their fact ids, refused drafts stop, and schema v8 holds one row per slot. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import requests

from kernel import (
    acquire,
    artifacts,
    calc,
    extract,
    facts,
    loop,
    reader,
    sweep,
    tables,
    thesis,
    valuation,
)
from kernel import store as kernel_store
from kernel.store import KernelStore

Q3, Q2, YEAR_AGO = "2026-09-30", "2026-06-30", "2025-09-30"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.insert_rows(
        "documents",
        [
            _document(1, kind="ir_transcript", sha256="a" * 64, period_end=Q3),
            _document(2, kind="sec_companyfacts_snapshot", source="sec_xbrl", sha256="b" * 64),
        ],
    )
    kernel.insert_rows(
        "metrics", [{"key": "fin:revenue", "family": "financial", "label": "revenue"}]
    )
    kernel.insert_rows("facts", [_revenue(11, Q3, 120.0), _revenue(12, YEAR_AGO, 100.0)])
    kernel.insert_rows("passages", [_passage(21, "The quarter was good.")])
    kernel.commit()
    yield kernel
    kernel.close()


def _document(document_id: int, **fields: Any) -> dict[str, Any]:
    return {
        "id": document_id,
        "issuer_id": 1,
        "kind": None,
        "source": "ir_doc",
        "sha256": None,
        "period_end": None,
        "fetched_at": "2026-10-30T00:00:00+00:00",
        "bytes_status": "copied",
    } | fields


def _revenue(fact_id: int, end: str, value: float, **fields: Any) -> dict[str, Any]:
    return {
        "id": fact_id,
        "issuer_id": 1,
        "metric_key": "fin:revenue",
        "period_end": end,
        "period_type": "Q3",
        "dims_json": "{}",
        "value": value,
        "unit": "USD",
        "currency": "USD",
        "basis": "GAAP",
        "kind": "reported",
        "document_id": 2,
        "extractor": "synthetic",
        "status": "admitted",
        "supersedes_id": None,
    } | fields


def _passage(passage_id: int, text: str) -> dict[str, Any]:
    return {
        "id": passage_id,
        "document_id": 1,
        "kind": "transcript_turn",
        "locator_json": "{}",
        "speaker": "CFO",
        "text": text,
    }


def _artifact(artifact_id: int, end: str | None, key: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": artifact_id,
        "issuer_id": 1,
        "kind": loop.KIND,
        "period_end": end,
        "body_md": f"body {artifact_id}",
        "citations_json": "[]",
        "input_sha256": key,
        "verification": "passed",
        "created_at": f"2026-11-{artifact_id:02d}T00:00:00+00:00",
        "supersedes_id": None,
    } | fields


def _no_section(*_: object) -> str:
    return ""


def _count(store: KernelStore, table: str) -> int:
    return store.counts()[table]


# --- BUG-01: evidence that says the same keeps its readout ------------------------------------


def test_the_readout_key_ignores_ids_fetch_times_and_open_alerts() -> None:
    def bundle(ids: int, fetched: str) -> dict[str, Any]:
        rule = {
            "cite": "[t:margin]",
            "verdict": "met",
            "reason": "holds",
            "quarters": [
                {"cite": f"[f:{ids}]", "period_end": Q3, "period_type": "Q3", "value": 31.0}
            ],
        }
        fact = {"metric": "fin:revenue", "period_end": Q3, "period_type": "Q3", "value": 120.0}
        return {
            "ticker": "ACME",
            "period_end": Q3,
            "thesis_sha256": "sha",
            "facts": [fact | {"cite": f"[f:{ids}]", "unit": "USD", "agreement": f"a{ids}"}],
            "passages": [{"cite": f"[p:{ids}]", "kind": "ir_transcript", "text": "Good."}],
            "rules": [rule | {"excluding_one_time_items": rule | {"cite": "[t:margin@ex_items]"}}],
            "case": [{"cite": "[t:case]", "verdict": "intact", "quarters": []}],
            "sources": [
                {"document_id": ids, "kind": "ir_transcript", "sha256": "a", "period_end": Q3}
                | {"fetched_at": fetched}
            ],
            "claims_due": [
                {"cite": f"[f:{ids}]", "metric": "fin:revenue", "about_quarter": Q3}
                | {"comparator": "ge", "low": 110.0, "high": None, "outcome": "met"}
            ],
        }

    first = bundle(1, "2026-10-30")
    again = bundle(900, "2026-12-01") | {
        "disclosure_changes": [{"rank": 1, "kind": "x", "said": "y"}],
        "valuation": {"price": {"value": 1.0}},
    }
    key = loop.readout_key(first)
    assert loop.readout_key(again) == key
    changed: list[dict[str, Any]] = []
    for part, field, value in (
        ("facts", "value", 121.0),
        ("facts", "basis", "IFRS"),
        ("passages", "text", "Bad."),
        ("rules", "verdict", "broken"),
        ("case", "verdict", "pressured"),
        ("sources", "sha256", "b"),
        ("claims_due", "outcome", "missed"),
    ):
        moved = bundle(1, "2026-10-30")
        moved[part][0][field] = value
        changed.append(moved)
    changed.append(first | {"thesis_sha256": "other"})
    keys = {loop.readout_key(b) for b in changed}
    assert len(keys) == len(changed) and key not in keys


def test_rotated_ids_and_a_new_alert_do_not_rewrite_a_readout(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(valuation, "section", _no_section)
    asked: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        asked.append(prompt)
        return "Good."

    first = loop.write_readout(store, "ACME", Q3, writer, model="m")
    assert first.status == "saved"
    store.begin()
    later = "2026-12-01T00:00:00+00:00"
    store.insert_rows(
        "documents",
        [_document(3, kind="sec_companyfacts_snapshot", source="sec_xbrl", fetched_at=later)],
    )
    store.insert_rows(
        "facts",
        [
            _revenue(91, Q3, 120.0, document_id=3),
            _revenue(92, YEAR_AGO, 100.0, document_id=3),
        ],
    )
    store.conn.execute("DELETE FROM passages WHERE id = 21")
    store.insert_rows("passages", [_passage(77, "The quarter was good.")])
    store.conn.execute("UPDATE documents SET fetched_at = ? WHERE id = 1", (later,))
    store.insert_one(
        "alerts",
        {
            "issuer_id": 1,
            "kind": "disclosure:guidance_withdrawn",
            "body": f"Guidance stopped. [q:{Q3}]",
            "created_at": later,
        },
    )
    store.commit()
    evidence = loop.evidence(store, "ACME", Q3)
    assert "[f:91]" in {row["cite"] for row in evidence["facts"]}  # the ids did move
    assert "disclosure_changes" in evidence  # and the writer would still see the alert
    again = loop.write_readout(store, "ACME", Q3, writer, model="m")
    assert (again.status, again.artifact_id) == ("reused", first.artifact_id)
    assert _count(store, "artifacts") == 1 and len(asked) == 1


def test_a_readout_saved_under_the_exact_key_is_kept(store: KernelStore) -> None:
    """Readouts saved before ``readout_key`` are not all written again on the first pass."""
    exact = loop._exact_key(loop.evidence(store, "ACME", Q3))  # pyright: ignore[reportPrivateUsage]
    store.insert_rows("artifacts", [_artifact(5, Q3, exact)])
    store.commit()

    def writer(prompt: str, ticker: str) -> str:
        raise AssertionError("no call for unchanged evidence")

    kept = loop.write_readout(store, "ACME", Q3, writer, model="m")
    assert (kept.status, kept.artifact_id) == ("reused", 5)


def test_a_quarter_is_not_written_more_than_three_times_a_day(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(valuation, "section", _no_section)
    seen: list[str] = []
    for number in range(5):
        store.insert_rows("passages", [_passage(100 + number, f"New remark {number}.")])
        store.commit()
        done = loop.write_readout(store, "ACME", Q3, lambda p, t: "Good.", model="m")
        seen.append(done.status)
    assert seen == ["saved", "saved", "saved", "kept", "kept"]
    store.conn.execute("UPDATE artifacts SET created_at = '2026-01-01T00:00:00+00:00'")
    store.commit()
    done = loop.write_readout(store, "ACME", Q3, lambda p, t: "Good.", model="m")
    assert done.status == "saved"  # the next day it goes on


def _growth(store: KernelStore) -> tuple[int, float]:
    got = calc.derive(store, "ACME", "revenue_yoy@1", Q3, "Q3")
    assert not isinstance(got, calc.Failure)
    return got[0], got[1].value


def test_derive_keeps_its_row_when_the_inputs_only_change_ids(store: KernelStore) -> None:
    first = _growth(store)
    store.insert_rows(
        "documents",
        [
            _document(
                3, kind="sec_companyfacts_snapshot", source="sec_xbrl", fetched_at="2026-12-01"
            )
        ],
    )
    store.insert_rows(
        "facts",
        [
            _revenue(91, Q3, 120.0, document_id=3),
            _revenue(92, YEAR_AGO, 100.0, document_id=3),
        ],
    )
    store.commit()
    assert facts.get(store, "ACME", ["fin:revenue"], periods=[Q3]).facts[0].fact_id == 91
    rows = _count(store, "facts")
    assert _growth(store) == first and _count(store, "facts") == rows
    store.insert_rows("facts", [_revenue(93, Q3, 130.0, document_id=3)])  # a new figure
    store.commit()
    assert _growth(store)[1] == pytest.approx(30.0) and _count(store, "facts") == rows + 2


def test_derive_does_not_add_a_row_each_pass_beside_a_carried_figure(store: KernelStore) -> None:
    """A carried figure from an issuer document outranks every derivation."""
    store.ensure_metrics(
        [{"key": "calc:revenue_yoy", "family": "financial", "label": "revenue_yoy"}]
    )
    carried = {"metric_key": "calc:revenue_yoy", "unit": "percent", "currency": None}
    store.insert_rows("facts", [_revenue(50, Q3, 19.0, **carried)])
    store.commit()
    first = _growth(store)
    rows = _count(store, "facts")
    assert [_growth(store) for _ in range(3)] == [first] * 3
    assert _count(store, "facts") == rows
    (seen,) = facts.get(store, "ACME", ["calc:revenue_yoy"]).facts
    assert seen.fact_id == 50 and [a.fact_id for a in seen.alternates] == [first[0]]


def test_a_superseded_fact_does_not_compete_unless_the_owner_says_so(store: KernelStore) -> None:
    store.insert_rows(
        "facts",
        [
            # each correction has no document, so on rank alone the first figure would win
            _revenue(31, Q3, 125.0, document_id=None, supersedes_id=11),
            _revenue(32, Q3, 126.0, document_id=None, supersedes_id=31),
        ],
    )
    store.commit()

    def seen() -> tuple[int, list[int]]:
        (fact,) = facts.get(store, "ACME", ["fin:revenue"], periods=[Q3]).facts
        return fact.fact_id, [a.fact_id for a in fact.alternates]

    assert seen() == (32, [])
    facts.override(store, 31, "reject", "a typing error")
    assert seen() == (32, [])  # the chain still ends at the newest correction
    facts.override(store, 32, "reject", "a typing error")
    assert seen() == (11, [])  # both corrections rejected: the filed figure is back
    facts.override(store, 32, "clear", "it was right")
    facts.override(store, 11, "pick", "the filing is right")
    assert seen() == (11, [32])


def test_a_correction_in_another_period_still_replaces_the_figure(store: KernelStore) -> None:
    store.insert_rows("facts", [_revenue(31, Q2, 120.0, period_type="Q2", supersedes_id=11)])
    store.commit()
    found = facts.get(store, "ACME", ["fin:revenue"], periods=[Q3])
    assert found.facts == [] and [m.reason for m in found.missing] == ["no_admitted_fact"]


def _entry(start: str, end: str, val: float, form: str, filed: str, **extra: Any) -> dict[str, Any]:
    row = {"start": start, "end": end, "val": val, "form": form, "filed": filed, "accn": filed}
    return row | extra


def _snapshot(store: KernelStore, entries: list[dict[str, Any]], name: str) -> extract.Extracted:
    payload = {
        "entityName": name,
        "facts": {"us-gaap": {"Revenues": {"units": {"USD": entries}}}},
    }
    got = acquire.store_bytes(
        store, ticker="NEWCO", source="sec_xbrl", kind=acquire.COMPANYFACTS_KIND,
        url="https://data.sec.gov/x", content=json.dumps(payload).encode(), period_end=Q3,
    )  # fmt: skip
    assert got.document_id is not None and not got.reused
    done = extract.document(store, got.document_id)
    store.commit()
    return done


def test_a_changed_byte_in_the_sec_file_stores_no_figure_twice(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "sec.db")
    year = _entry("2025-01-01", "2025-12-31", 400, "10-K", "2026-02-01", fp="FY")
    before = _entry("2026-04-01", "2026-06-30", 110, "10-Q", "2026-07-30")
    now = _entry("2026-07-01", "2026-09-30", 120, "10-Q", "2026-10-30")
    first = _snapshot(store, [year, before], "Newco")
    assert (first.status, first.facts) == ("extracted", 2)
    ids = [f.fact_id for f in facts.get(store, "NEWCO", ["fin:revenue"]).facts]

    same = _snapshot(store, [year, before], "Newco.")
    assert (same.status, same.facts, same.reason) == ("extracted", 0, "no_new_facts")
    assert [f.fact_id for f in facts.get(store, "NEWCO", ["fin:revenue"]).facts] == ids
    assert store.last_acquired(1, acquire.COMPANYFACTS_KIND) is not None
    assert extract.document(store, same.document_id).facts == 0  # and again on the next pass

    added = _snapshot(store, [year, before, now], "Newco.")
    assert added.facts == 1  # the new quarter only

    def second_quarter() -> list[float | None]:
        found = facts.get(store, "NEWCO", ["fin:revenue"], periods=[Q2]).facts
        return [f.value for f in found]

    corrected = _snapshot(store, [year, before | {"val": 111}, now], "Newco.")
    assert corrected.facts == 1 and second_quarter() == [111.0]
    # SEC goes back to the first value: it is not new, but it must be current again.
    assert _snapshot(store, [year, before, now], "Newco!").facts == 1
    assert second_quarter() == [110.0]
    store.close()


def test_an_equal_hash_returns_the_stored_artifact(store: KernelStore) -> None:
    def save(body: str, key: str = "k") -> artifacts.SaveResult:
        return artifacts.save(
            store, kind="memo", ticker="ACME", period_end=Q3, body_md=body, input_sha256=key
        )

    first, again = save("Good."), save("Good, in other words.")
    assert (again.saved, again.reused, again.artifact_id) == (True, True, first.artifact_id)
    other = save("Good.", "k2")
    assert not other.reused and _count(store, "artifacts") == 2
    row = store.artifact_by_id(other.artifact_id or 0)
    assert row is not None and row["supersedes_id"] == first.artifact_id


# --- BUG-04: ordering, refused drafts, sources left unread, and turns ---------------------------


def test_a_backfilled_quarter_never_leads(store: KernelStore, tmp_path: Path) -> None:
    store.insert_rows("documents", [_document(4, kind="ir_transcript", period_end=Q2)])
    price = f"{valuation.HEADING}\n"
    store.insert_rows(
        "artifacts",
        [
            _artifact(1, Q3, "h1", body_md=price + "First."),
            _artifact(2, Q3, "h2", body_md=price + "Current.", supersedes_id=1),
            _artifact(3, Q2, "h3", body_md=price + "Backfilled."),
        ],
    )
    store.commit()
    listed = [(int(r["id"]), r["period_end"]) for r in store.artifacts_for(1, loop.KIND)]
    assert listed == [(2, Q3), (1, Q3), (3, Q2)]
    rows = {r["period_end"]: r for r in loop.coverage(store, since=Q2, root=tmp_path)}
    assert (rows[Q3]["readout"], rows[Q2]["readout"]) == (2, 3)
    assert rows[Q3]["hours_to_readout"] == 48.0  # from the source to the first version
    latest = reader._latest_readout(store, 1)  # pyright: ignore[reportPrivateUsage]
    assert latest is not None and latest["id"] == 2
    shown = reader._stored_valuation(store, 1)  # pyright: ignore[reportPrivateUsage]
    assert "Current." in shown


def test_a_refused_job_waits_a_day_and_stops_after_three_drafts(store: KernelStore) -> None:
    start = dt.datetime(2026, 11, 1, 12, tzinfo=dt.UTC)
    hour = dt.timedelta(hours=1)

    def refuse(at: dt.datetime) -> None:
        detail = {"input_sha256": "k", "gate": "g/p/m"}
        store.insert_one(
            "runs",
            {"job": "readout", "started_at": at.isoformat(timespec="seconds")}
            | {"status": "refused", "detail_json": json.dumps(detail)},
        )
        store.commit()

    def refused(at: dt.datetime, gate: str = "g/p/m", key: str = "k") -> bool:
        return store.refused("readout", key, gate, now=at)

    assert not refused(start)
    for day in range(kernel_store.MAX_REFUSAL_RETRIES):
        at = start + 24 * day * hour
        assert not refused(at)
        refuse(at)
        assert refused(at) and refused(at + 23 * hour)
    much_later = start + 1000 * hour
    assert kernel_store.MAX_REFUSAL_RETRIES == 3 and refused(much_later)
    assert not refused(much_later, gate="g/p/other-model")
    assert not refused(much_later, key="new evidence")


def test_the_last_refusal_raises_one_alert_that_a_saved_readout_closes(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(valuation, "section", _no_section)

    def write(body: str, model: str = "m") -> str:
        return loop.write_readout(store, "ACME", Q3, lambda p, t: body, model=model).status

    def next_day() -> None:
        for row in store.runs("readout"):
            moved = loop.when(str(row["started_at"])) - dt.timedelta(hours=25)
            store.conn.execute(
                "UPDATE runs SET started_at = ? WHERE id = ?", (moved.isoformat(), row["id"])
            )
        store.commit()

    bad = "Margin was 30%."
    for tries in (1, 2, 3):
        assert write(bad) == "refused"
        assert write(bad) == "refused_unchanged"
        assert len(store.alerts()) == (1 if tries == 3 else 0)
        next_day()
    assert write(bad) == "refused_unchanged"  # a day later too: the tries are spent
    (alert,) = store.alerts()
    assert alert["kind"] == "ops:readout_refused" and "uncited_figure" in alert["body"]
    # A note on the loop is no evidence on the company, and Today says the loop has stopped.
    assert sweep.for_period(store, 1, Q3) == []
    assert "No more tries on this evidence." in reader.today(store, Q3, tmp_path)
    for _ in range(3):  # another model tries again at once; its last refusal adds no second alert
        assert write(bad, "other") == "refused"
        next_day()
    assert len(store.alerts()) == 1
    assert write("Good.", "third") == "saved"
    assert store.alerts() == []


def test_a_kept_source_no_pass_could_read_is_read_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(url: str) -> bytes:
        raise requests.ConnectionError("offline")

    def no_cik(ticker: str) -> None:
        return None

    monkeypatch.setattr(acquire, "_get", offline)
    monkeypatch.setattr(acquire, "cik_for", no_cik)
    store = KernelStore.create(tmp_path / "k.db")
    ids: dict[str, int] = {}
    for end in (Q3, "2026-03-31"):  # the second ended before the loop's window
        got = acquire.store_bytes(
            store, ticker="ACME", source="ir_doc", kind="ir_transcript",
            url=f"https://ir.acme.example/{end}.txt", period_end=end,
            content=f"Acme call.\n\nJane Roe, CFO\n\nThe quarter to {end} was good.\n".encode(),
        )  # fmt: skip
        assert got.document_id is not None
        ids[end] = got.document_id
    store.commit()
    day = dt.date(2026, 10, 30)
    done = loop.acquire_issuer(store, "ACME", since=Q2, today=day, seconds={})
    assert done["retried"] == [f"{Q3}:ir_transcript:extracted"]
    assert store.document_has_content(ids[Q3])
    assert not store.document_has_content(ids["2026-03-31"])
    again = loop.acquire_issuer(store, "ACME", since=Q2, today=day, seconds={})
    assert again["retried"] == []
    store.close()


RELEASE = b"""<html><body><p>Acme Reports Third Quarter 2026 Results</p>
<p>Consolidated Statements of Operations (in thousands)</p><table>
<tr><td></td><td>Three Months Ended September 30, 2026</td></tr>
<tr><td>Total revenue</td><td>$ 900,000</td></tr>
<tr><td>Net income</td><td>$ 90,000</td></tr></table></body></html>"""
PROSE = b"<html><body><p>Acme names a new chief financial officer.</p></body></html>"


def _release(store: KernelStore, content: bytes, end: str = Q3) -> int:
    got = acquire.store_bytes(
        store, ticker="ACME", source="sec_edgar", kind="sec_earnings_filing",
        url=f"https://www.sec.gov/{len(content)}/{end}.htm", content=content, period_end=end,
    )  # fmt: skip
    assert got.document_id is not None
    return got.document_id


def test_a_release_with_text_and_no_fact_is_read_once_per_reader_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = ["v1"]
    monkeypatch.setattr(extract, "reader_version", lambda: version[0])
    real_parse = tables.parse

    def misread(*args: Any, **kwargs: Any) -> list[tables.Table]:
        """An older parser: the table is found, its period header is not understood."""
        found = real_parse(*args, **kwargs)
        for cell in (cell for table in found for cell in table.cells):
            cell.header, cell.period_end, cell.months = "?", None, None
        return found

    monkeypatch.setattr(tables, "parse", misread)
    store = KernelStore.create(tmp_path / "k.db")
    misparsed, prose = _release(store, RELEASE), _release(store, PROSE, Q2)
    store.commit()
    done = extract.document(store, misparsed)
    assert (done.status, done.facts, done.reason) == ("extracted", 0, "text_only")
    assert done.passages > 0 and extract.document(store, prose).reason == "text_only"
    store.commit()
    issuer = store.issuer_id("ACME")
    assert issuer is not None

    def due() -> list[int]:
        return [int(doc["id"]) for doc in extract.text_only_due(store, issuer, since=Q2)]

    def reasons() -> dict[str, str | None]:
        return {str(r["period_end"]): r["reason_code"] for r in store.coverage(issuer)}

    assert reasons() == {Q3: "text_only", Q2: "text_only"}
    assert due() == []  # this version has read both
    version[0] = "v2"
    assert due() == [misparsed, prose]
    before = _count(store, "passages")
    assert extract.retry_text_only(store, misparsed) == "text_only"  # still not understood
    assert _count(store, "passages") == before and due() == [prose]

    monkeypatch.setattr(tables, "parse", real_parse)
    version[0] = "v3"
    assert extract.retry_text_only(store, misparsed) == "extracted"
    assert extract.retry_text_only(store, prose) == "text_only"
    (revenue,) = facts.get(store, "ACME", ["fin:revenue"], periods=[Q3]).facts
    assert revenue.value == 900_000_000.0
    assert reasons() == {Q3: None, Q2: "text_only"} and due() == []
    version[0] = "v4"
    assert due() == [prose]  # the release with facts is complete

    def broken(*_: Any, **__: Any) -> list[tables.Table]:
        raise ValueError("unreadable")

    monkeypatch.setattr(tables, "parse", broken)
    assert extract.retry_text_only(store, prose) == "failed: ValueError: unreadable"
    assert due() == []  # a read that fails is not repeated by the same version either
    store.close()


def test_a_reread_changes_the_evidence_only_when_it_finds_a_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``kernel feeds releases`` calls ``reread_release`` with no rollback of its own."""
    real_parse = tables.parse
    header = ["Misread one"]

    def misread(*args: Any, **kwargs: Any) -> list[tables.Table]:
        """A parser that finds the table and does not understand its period header."""
        found = real_parse(*args, **kwargs)
        for cell in (cell for table in found for cell in table.cells):
            cell.header, cell.period_end, cell.months = header[0], None, None
        return found

    monkeypatch.setattr(tables, "parse", misread)
    store = KernelStore.create(tmp_path / "k.db")
    kept = _release(store, RELEASE)
    store.commit()
    assert extract.document(store, kept).reason == "text_only"

    def shown() -> str:
        return " ".join(p["text"] for p in loop.evidence(store, "ACME", Q3)["passages"])

    rows, key = _count(store, "passages"), loop.readout_key(loop.evidence(store, "ACME", Q3))
    header[0] = "Misread two"  # the table's text changes and still gives no fact
    assert extract.reread_release(store, kept) == 0
    assert _count(store, "passages") == rows and "Misread one" in shown()
    assert loop.readout_key(loop.evidence(store, "ACME", Q3)) == key

    monkeypatch.setattr(tables, "parse", real_parse)
    assert extract.reread_release(store, kept) == 2
    store.commit()
    (old,) = extract.replaced_tables(store, kept)
    assert store.passages(ids=[old])  # a readout may cite it
    assert "Misread" not in shown() and "Total revenue" in shown()
    (revenue,) = store.admitted_facts(1, ["fin:revenue"])
    assert "Total revenue" in store.passages(ids=[revenue["passage_id"]])[0]["text"]
    assert extract.reread_release(store, kept) == 0  # the replaced table does not count again
    store.close()


def test_the_loop_reads_a_text_only_release_again_after_a_reader_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(*_: object, **__: object) -> list[Any]:
        return []

    def no_cik(ticker: str) -> None:
        return None

    monkeypatch.setattr(acquire, "cik_for", no_cik)
    monkeypatch.setattr(acquire, "sec_filings", nothing)
    monkeypatch.setattr(acquire, "sec_instances", nothing)
    monkeypatch.setattr(loop.ir_docs, "sync", nothing)
    monkeypatch.setattr(loop.transcripts, "sync", nothing)
    monkeypatch.setattr(loop.insiders, "sync", nothing)
    store = KernelStore.create(tmp_path / "k.db")
    kept = _release(store, PROSE)
    extract.document(store, kept)
    # as stored before text-only releases were noted
    store.conn.execute("DELETE FROM runs")
    store.commit()

    def retried() -> list[str]:
        day = dt.date(2026, 10, 30)
        return loop.acquire_issuer(store, "ACME", since=Q2, today=day, seconds={})["retried"]

    assert [retried(), retried()] == [[f"{Q3}:sec_earnings_filing:text_only"], []]
    monkeypatch.setattr(extract, "reader_version", lambda: "next")
    assert [len(retried()), len(retried())] == [1, 0]
    store.close()


def test_the_daily_ratios_repeat_nothing_and_leave_the_readout_as_it_is(
    store: KernelStore,
) -> None:
    lines = {
        "cost_of_revenue": 48.0,
        "net_income": 24.0,
        "capital_expenditure": -12.0,
        "stock_based_compensation": 6.0,
        "net_cash_from_operating": 36.0,
        "income_before_tax": 30.0,
        "income_tax_expense": 6.0,
    }
    store.ensure_metrics(
        [{"key": f"fin:{line}", "family": "financial", "label": line} for line in lines]
    )
    store.insert_rows(
        "facts",
        [
            _revenue(40 + n, Q3, value, metric_key=f"fin:{line}")
            for n, (line, value) in enumerate(lines.items())
        ],
    )
    quoted = {
        "series_key": "multiples:ACME",
        "ticker": "ACME",
        "kind": "valuation",
        "observed_on": Q3,
        "publisher": "synthetic",
        "captured_at": Q3,
        "detail_json": '{"sector": "Technology"}',
    }
    store.add_series([quoted])
    store.commit()
    key = loop.readout_key(loop.evidence(store, "ACME", Q3))
    today = dt.date(2026, 11, 30)
    assert loop.core_ratios(store, ["ACME", "NONE"], today) == {"derived": 6, "failed": {}}
    found = facts.get(store, "ACME", [calc.metric_key(f) for f in loop.CORE_RATIOS], periods=[Q3])
    assert {f.metric_key: f.value for f in found.facts} == {
        "calc:gross_margin": pytest.approx(60.0),
        "calc:net_margin": pytest.approx(20.0),
        "calc:capex_intensity": pytest.approx(10.0),
        "calc:sbc_pct_revenue": pytest.approx(5.0),
        "calc:ocf_to_net_income": pytest.approx(150.0),
        "calc:effective_tax_rate": pytest.approx(20.0),
    }
    rows = _count(store, "facts")
    assert loop.core_ratios(store, ["ACME"], today)["derived"] == 6
    assert _count(store, "facts") == rows  # the next day stores nothing new
    assert loop.readout_key(loop.evidence(store, "ACME", Q3)) == key  # no readout is rewritten
    assert not set(loop.CORE_RATIOS) & set(loop.FORMULAS)


def test_a_pass_takes_the_names_with_a_readout_missing_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.set_portfolio(["AAA", "BBB", "MMM", "ZZZ"])
    ids = {t: store.issuer_id(t) for t in ("AAA", "MMM", "ZZZ")}
    store.insert_rows(
        "documents",
        [
            _document(n, issuer_id=ids[t], kind="ir_transcript", period_end=end)
            for n, (t, end) in enumerate(
                [("AAA", Q3), ("MMM", Q3), ("ZZZ", Q2), ("ZZZ", Q3)], start=1
            )
        ],
    )
    store.insert_rows(
        "artifacts",
        [
            _artifact(1, Q3, "h", issuer_id=ids["AAA"]),
            _artifact(2, Q3, "h", issuer_id=ids["MMM"]),
            _artifact(3, Q2, "h", issuer_id=ids["ZZZ"]),  # its newest quarter has none yet
        ],
    )
    store.commit()
    walked: list[str] = []

    def acquired(store: KernelStore, ticker: str, **_: object) -> dict[str, Any]:
        walked.append(ticker)
        return {}

    def nothing(*_: object, **__: object) -> list[Any]:
        return []

    monkeypatch.setattr(loop, "acquire_issuer", acquired)
    monkeypatch.setattr(valuation, "sync_market", nothing)
    monkeypatch.setattr(sweep, "run", nothing)
    result = loop.run_once(
        store, tmp_path / "k.db", since=Q2, writer=None, model=None, root=tmp_path,
        now=lambda: dt.datetime(2026, 11, 30, 12, 0),
    )  # fmt: skip
    assert result["status"] == "ok" and walked == ["ZZZ", "BBB", "AAA", "MMM"]
    store.close()


# --- BUG-06: one verdict per rule and quarter -----------------------------------------------------


def _verdict(rule_id: str, status: str = "met", fact_id: int = 11) -> thesis.Verdict:
    return thesis.Verdict(
        rule_id, status, "holds", Q3, "Q3", 20.0, "percent", "calc:x", None,
        ((Q3, "Q3", 20.0, fact_id),),
    )  # fmt: skip


def _slots(store: KernelStore) -> dict[str, tuple[int, str]]:
    rows = store.conn.execute("SELECT * FROM thesis_checks ORDER BY id").fetchall()
    assert len({row["line_key"] for row in rows}) == len(rows)
    return {str(row["line_key"]): (int(row["id"]), str(row["status"])) for row in rows}


def test_a_verdict_is_replaced_in_its_slot_only_when_it_changes(store: KernelStore) -> None:
    assert thesis.record(store, 1, [_verdict("a"), _verdict("b")], "sha") == 2
    first = _slots(store)
    assert thesis.record(store, 1, [_verdict("a", fact_id=99), _verdict("b")], "sha") == 0
    moved = replace(_verdict("a"), quarters=((Q3, "Q3", 21.0, 11),))
    assert thesis.record(store, 1, [moved, _verdict("b")], "sha") == 1
    assert thesis.record(store, 1, [_verdict("a", "broken"), _verdict("b")], "sha") == 1
    now = _slots(store)
    assert (now["a"], now["b"]) == ((first["a"][0], "broken"), first["b"])


def test_a_retired_rule_leaves_the_quarter_when_the_thesis_changes(store: KernelStore) -> None:
    old = replace(_verdict("old"), period_end=Q2)
    thesis.record(store, 1, [_verdict("a"), _verdict("old", "broken"), _verdict("case")], "one")
    thesis.record(store, 1, [old], "one")
    assert thesis.record(store, 1, [_verdict("a")], "one") == 0  # the same thesis drops nothing
    assert {r["line_key"] for r in store.thesis_checks(1, Q3)} == {"a", "old", "case"}
    assert thesis.record(store, 1, [_verdict("a"), _verdict("new")], "two") == 2
    assert {r["line_key"] for r in store.thesis_checks(1, Q3)} == {"a", "new"}
    assert {r["line_key"] for r in store.thesis_checks(1, Q2)} == {"old"}  # another quarter


def test_a_rule_the_data_cannot_judge_does_not_make_the_thesis_fresh(store: KernelStore) -> None:
    def judged(period_end: str, status: str, at: str) -> None:
        store.put_thesis_check(
            {"issuer_id": 1, "period_end": period_end, "line_key": "a", "status": status}
            | {"checked_at": at}
        )
        store.commit()

    judged(Q3, "cannot_judge", "2026-12-01T00:00:00+00:00")
    assert store.last_thesis_check(1) is None
    judged(Q2, "met", "2026-08-01T00:00:00+00:00")
    assert store.last_thesis_check(1) == "2026-08-01T00:00:00+00:00"


# --- schema v8 ------------------------------------------------------------------------------------

OPTIONS = ("ACME270115C00200000", "ACME270115P00100000", "ACME270115C00300000")


def _version_seven(path: Path) -> None:
    KernelStore.create(path).close()
    conn = sqlite3.connect(path)
    conn.executescript(
        "DROP INDEX artifacts_unique_input;"
        "DROP INDEX thesis_checks_unique_slot;"
        "ALTER TABLE thesis_checks DROP COLUMN unit;"
        "ALTER TABLE thesis_checks DROP COLUMN threshold;"
        "ALTER TABLE thesis_checks DROP COLUMN comparator;"
        "ALTER TABLE thesis_checks DROP COLUMN soft;"
        "PRAGMA user_version = 7;"
    )
    conn.close()


def _put(conn: sqlite3.Connection, table: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        marks = ", ".join("?" for _ in row)
        conn.execute(
            f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})",  # nosec B608
            tuple(row.values()),
        )


def test_v8_drops_repeated_rows_and_orphan_options(tmp_path: Path) -> None:
    db = tmp_path / "v7.db"
    _version_seven(db)
    conn = sqlite3.connect(db)
    names = ("ACME", *OPTIONS)
    _put(conn, "issuers", [{"id": n, "ticker": t} for n, t in enumerate(names, start=1)])
    _put(
        conn,
        "artifacts",
        [
            _artifact(1, Q3, "h1"),
            _artifact(2, Q3, "h1", supersedes_id=1),
            _artifact(3, Q3, "h2", supersedes_id=2),  # its evidence came back in 4
            _artifact(4, Q3, "h1", supersedes_id=3),
            _artifact(5, Q3, "h3", supersedes_id=4),
            _artifact(6, Q2, "h1"),  # another quarter, and rows with no quarter: no repeats
            _artifact(7, None, "h1"),
            _artifact(8, None, "h1", supersedes_id=7),
        ],
    )
    check = {"issuer_id": 1, "checked_at": "t", "line_key": "a", "period_end": Q3}
    _put(
        conn,
        "thesis_checks",
        [
            check | {"id": 1, "status": "cannot_judge", "artifact_id": 1},
            check | {"id": 2, "status": "met", "artifact_id": 2},
            check | {"id": 3, "status": "met", "line_key": "b", "artifact_id": 5},
            check | {"id": 4, "status": "met", "period_end": None},
            check | {"id": 5, "status": "met", "period_end": None},
        ],
    )
    # One option still has a journal row and one a coverage row; the first has nothing.
    _put(conn, "journal", [{"issuer_id": 3, "kind": "question", "body": "x", "created_at": "t"}])
    _put(
        conn,
        "coverage",
        [
            {"issuer_id": 4, "period_end": Q3, "document_kind": "x"}
            | {"acquisition_status": "failed", "extraction_status": "not_attempted"}
        ],
    )
    conn.commit()
    conn.close()

    assert kernel_store.migrate(db) == [8, 9, 10] and kernel_store.migrate(db) == []
    store = KernelStore.open(db)
    assert store.check() == []  # integrity and every foreign key
    kept = store.conn.execute("SELECT id, supersedes_id FROM artifacts ORDER BY id").fetchall()
    assert [tuple(r) for r in kept] == [
        (3, None), (4, 3), (5, 4), (6, None), (7, None), (8, 7),
    ]  # fmt: skip
    checks = store.conn.execute("SELECT id, status, artifact_id FROM thesis_checks ORDER BY id")
    assert [tuple(r) for r in checks] == [
        (2, "met", 4), (3, "met", 5), (4, "met", None), (5, "met", None),
    ]  # fmt: skip
    tickers = [str(r[0]) for r in store.conn.execute("SELECT ticker FROM issuers ORDER BY id")]
    assert tickers == ["ACME", OPTIONS[1], OPTIONS[2]]
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        store.insert_rows("artifacts", [_artifact(9, Q3, "h2")])
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        store.insert_rows("thesis_checks", [check | {"status": "met"}])
    store.rollback()
    before = store.counts()
    kernel_store._migrate_v8(store.conn)  # pyright: ignore[reportPrivateUsage]
    assert store.counts() == before  # safe to run twice
    store.close()


def _check_columns(store: KernelStore) -> list[tuple[Any, ...]]:
    return [tuple(row)[1:] for row in store.conn.execute("PRAGMA table_info(thesis_checks)")]


def test_v8_keeps_one_verdict_where_a_quarter_has_two_dates(tmp_path: Path) -> None:
    """A 52/53-week filer judged at its own quarter end and, unjudged, at the calendar's."""
    db = tmp_path / "v7.db"
    _version_seven(db)
    conn = sqlite3.connect(db)
    names = ("QCOM", "TMO", "NTDOY", "MIXED", "FACTS", "CHAIN", "NOCASE", "AGREE")
    _put(conn, "issuers", [{"id": n, "ticker": t} for n, t in enumerate(names, start=1)])
    _put(conn, "metrics", [{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    fact = {"document_id": None, "issuer_id": 3}
    _put(conn, "facts", [_revenue(1, Q3, 1.0, **fact), _revenue(2, "2026-09-26", 1.0, **fact)])
    _put(conn, "facts", [_revenue(3, "2026-09-26", 2.0, **fact)])  # most facts: 09-26
    _put(conn, "facts", [_revenue(4, Q3, 1.0, **fact | {"issuer_id": 5})])
    for n in (4, 7, 8):
        _put(conn, "facts", [_revenue(n + 1, "2026-09-27", 1.0, **fact | {"issuer_id": n})])
    rows = [
        # QCOM: the unjudged sibling is newer, and carries a false case line of old
        (1, 1, "2026-09-27", "a", "met"),
        (2, 1, "2026-09-27", "b", "cannot_judge"),
        (3, 1, "2026-09-27", "case", "pressured"),
        (4, 1, Q3, "a", "cannot_judge"),
        (5, 1, Q3, "b", "cannot_judge"),
        (6, 1, Q3, "case", "intact"),
        (7, 1, "2026-06-28", "a", "cannot_judge"),  # another quarter
        (8, 1, "2026-10-08", "a", "cannot_judge"),  # eleven days on: another date altogether
        # TMO: the unjudged sibling is older
        (9, 2, Q3, "a", "cannot_judge"),
        (10, 2, "2026-09-26", "a", "broken"),
        # NTDOY: the same status twice: the date most facts use, not the newest row
        (11, 3, "2026-09-26", "a", "cannot_judge"),
        (12, 3, Q3, "a", "cannot_judge"),
        (13, 3, "2026-06-27", "a", "met"),
        (14, 3, Q2, "a", "met"),  # no facts near: the latest date
        # MIXED: rules judged at different dates, so neither case line rolled up both
        (15, 4, "2026-09-27", "a", "met"),
        (16, 4, "2026-09-27", "b", "cannot_judge"),
        (17, 4, Q3, "a", "cannot_judge"),
        (18, 4, Q3, "b", "broken"),
        (25, 4, "2026-09-27", "case", "intact"),
        (26, 4, Q3, "case", "broken"),
        # FACTS: judged at one date, the facts at the other, whose old case line is false
        (19, 5, "2026-09-27", "a", "met"),
        (20, 5, Q3, "a", "cannot_judge"),
        (21, 5, Q3, "case", "intact"),
        # CHAIN: the date that stays from the first two is near the third
        (22, 6, "2026-09-22", "a", "cannot_judge"),
        (23, 6, Q3, "a", "met"),
        (24, 6, "2026-10-08", "b", "broken"),
        # NOCASE: the only case line rolled up a verdict that goes
        (27, 7, "2026-09-27", "a", "met"),
        (28, 7, Q3, "a", "broken"),
        (29, 7, Q3, "case", "broken"),
        # AGREE: the same verdicts at both dates, so the one case line holds at either
        (30, 8, "2026-09-27", "a", "broken"),
        (31, 8, Q3, "a", "broken"),
        (32, 8, Q3, "case", "broken"),
    ]
    _put(
        conn,
        "thesis_checks",
        [
            {"id": ident, "issuer_id": issuer, "checked_at": "t"}
            | {"period_end": end, "line_key": line, "status": status}
            for ident, issuer, end, line, status in rows
        ],
    )
    conn.commit()
    conn.close()

    assert kernel_store.migrate(db) == [8, 9, 10]
    store = KernelStore.open(db)

    def kept() -> list[tuple[Any, ...]]:
        return [tuple(r) for r in store.conn.execute("SELECT * FROM thesis_checks ORDER BY id")]

    first = kept()
    ids = [1, 2, 3, 7, 8, 10, 11, 14, 15, 18, 19, 23, 24, 27, 30, 32]
    assert [row[0] for row in first] == ids
    assert {row[-4:] for row in first} == {(None, None, None, 0)}
    fresh = KernelStore.create(tmp_path / "fresh.db")
    assert _check_columns(store) == _check_columns(fresh)
    for kernel in (store, fresh):
        kernel_store._migrate_v8(kernel.conn)  # pyright: ignore[reportPrivateUsage]
        assert _check_columns(kernel) == _check_columns(fresh)
    assert kept() == first
    for issuer, end, want in (
        (1, "2026-09-27", {"a": "met", "b": "cannot_judge", "case": "pressured"}),
        (4, "2026-09-27", {"a": "met", "b": "broken"}),
        (5, Q3, {"a": "met"}),
        (6, "2026-10-08", {"a": "met", "b": "broken"}),
        (7, "2026-09-27", {"a": "met"}),
        (8, "2026-09-27", {"a": "broken", "case": "broken"}),
    ):
        assert store.thesis_periods(issuer) == [end]
        shown = store.thesis_checks(issuer, end)
        assert {str(row["line_key"]): str(row["status"]) for row in shown} == want
    store.close()
    fresh.close()


def test_force_rewrite_replaces_legacy_model_but_stays_idempotent(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(valuation, "section", _no_section)
    calls = 0

    def writer(prompt: str, ticker: str) -> str:
        nonlocal calls
        calls += 1
        return "Revenue was steady."

    first = loop.write_readout(store, "ACME", Q3, writer, model="purpose:post_earnings_readout")
    assert first.status == "saved" and calls == 1
    # Default force=False reuses even when requested model differs
    assert (
        loop.write_readout(store, "ACME", Q3, writer, model="gemini-4-neon-high").status == "reused"
    )
    assert calls == 1
    # force=True regenerates when stored model differs, saving a new artifact idempotently
    forced = loop.write_readout(store, "ACME", Q3, writer, model="gemini-4-neon-high", force=True)
    assert forced.status == "saved" and forced.artifact_id != first.artifact_id and calls == 2
    # Calling force=True again with the same model reuses the forced artifact (no duplicate LLM call)
    again = loop.write_readout(store, "ACME", Q3, writer, model="gemini-4-neon-high", force=True)
    assert again.status == "reused" and again.artifact_id == forced.artifact_id and calls == 2
    # Normal force=False run with the replacement model resolves to the forced artifact, not legacy
    normal = loop.write_readout(store, "ACME", Q3, writer, model="gemini-4-neon-high")
    assert normal.status == "reused" and normal.artifact_id == forced.artifact_id and calls == 2
