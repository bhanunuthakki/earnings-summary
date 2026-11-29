"""Kernel P4: one earnings-loop pass, offline, over a small legacy database."""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from kernel import acquire, loop
from kernel.store import KernelStore


def _legacy(tmp_path: Path, migrated_db: Callable[..., Path]) -> Path:
    path = migrated_db(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name IN "
        "('documents', 'tracked_companies', 'transcripts', 'transcript_segments')"
    ).fetchall():
        conn.execute(f'DROP TRIGGER "{name}"')
    conn.execute(
        "INSERT INTO tracked_companies (ticker, name, list_type) VALUES ('ACME', 'Acme', 'portfolio')"
    )
    doc = (
        "INSERT INTO documents (id, ticker, source_type, doc_type, period_end, source_url, "
        "file_path, sha256, raw_bytes_size, fetched_at, fetch_status) VALUES (?, 'ACME', ?, ?, '2026-09-30', ?, "
        "'docs/x', 'sha' || ?, 5, '2026-10-30T20:00:00+00:00', 'ok')"
    )
    conn.execute(
        doc, (1, "ir_doc", "earnings_call_transcript", "https://www.google.com/finance/x", 1)
    )
    conn.execute(doc, (2, "ir_doc", "ir_press_release", "https://ir.acme.example/q3.html", 2))
    conn.execute(doc, (3, "ir_doc", "ir_press_release", "https://ir.acme.example/old.html", 3))
    conn.execute("UPDATE documents SET period_end = '2025-12-31' WHERE id = 3")  # before --since
    conn.execute(
        "INSERT INTO transcripts (id, document_id, ticker, is_current) VALUES (1, 1, 'ACME', 1)"
    )
    conn.execute(
        "INSERT INTO transcript_segments (id, transcript_id, seq, speaker, speaker_role, text) "
        "VALUES (1, 1, 1, 'CFO', 'executive', 'Revenue grew 12% this quarter.')"
    )
    conn.commit()
    conn.close()
    return path


def test_loop_syncs_writes_one_gated_readout_and_reuses_it(
    tmp_path: Path, migrated_db: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _legacy(tmp_path, migrated_db)
    fetched: list[str] = []

    def fake_get(url: str) -> bytes:
        fetched.append(url)
        return b"<html><p>Acme Q3 revenue was $50 million.</p></html>"

    monkeypatch.setattr(acquire, "_get", fake_get)
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    prompts: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:  # the first body has an uncited figure
            return "Revenue grew 12% [p:1]. Margin was 30%."
        return "## Quarter in one line\n\nRevenue grew 12% [p:1] to $50 million [p:2]."

    noon = lambda: dt.datetime(2026, 10, 30, 12, 0)  # noqa: E731
    result = loop.run_once(
        store,
        db,
        legacy_db=legacy,
        since="2026-06-30",
        writer=writer,
        model="fake",
        now=noon,
        sec=False,
    )
    assert fetched == ["https://ir.acme.example/q3.html"]
    assert result["sync"] == {"issuers": 1, "copied_documents": 1, "copied_passages": 1}
    assert [(r["status"], r["revisions"]) for r in result["readouts"]] == [("saved", 1)]
    assert "uncited_figure" in prompts[1] and "<evidence>" in prompts[0]
    assert result["status"] == "ok"

    again = loop.run_once(
        store,
        db,
        legacy_db=legacy,
        since="2026-06-30",
        writer=writer,
        model="fake",
        now=noon,
        sec=False,
    )
    assert [r["status"] for r in again["readouts"]] == ["reused"]
    assert len(prompts) == 2 and again["sync"]["copied_documents"] == 0
    assert again["fetched"] == []

    rows = loop.coverage(store, since="2026-06-30")
    assert rows[0]["status"] == "readout" and rows[0]["sources"] == [
        "earnings_call_transcript",
        "ir_press_release",
    ]
    assert rows[0]["hours_to_readout"] is not None
    store.close()


def test_refused_twice_is_recorded_not_loosened(
    tmp_path: Path, migrated_db: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _legacy(tmp_path, migrated_db)

    def fake_get(url: str) -> bytes:
        return b"<html><p>Nothing.</p></html>"

    monkeypatch.setattr(acquire, "_get", fake_get)
    db = tmp_path / "kernel.db"
    store = KernelStore.create(db)
    result = loop.run_once(
        store,
        db,
        legacy_db=legacy,
        since="2026-06-30",
        writer=lambda prompt, ticker: "Margin was 30%.",
        model="fake",
        now=lambda: dt.datetime(2026, 10, 30, 12, 0),
        sec=False,
    )
    (readout,) = result["readouts"]
    assert readout["status"] == "refused" and readout["failures"]
    assert result["status"] == "failed"
    assert loop.coverage(store, since="2026-06-30")[0]["status"] == "due"
    again = loop.write_readout(store, "ACME", "2026-09-30", lambda p, t: "x", model="fake")
    assert again.status == "refused_unchanged"  # no second spend on unchanged evidence
    store.close()


def test_protected_windows() -> None:
    assert loop.protected(dt.datetime(2026, 11, 2, 4, 30))
    assert loop.protected(dt.datetime(2026, 12, 1, 21, 0))
    assert not loop.protected(dt.datetime(2026, 12, 2, 21, 0))
    assert not loop.protected(dt.datetime(2026, 11, 2, 6, 0))
