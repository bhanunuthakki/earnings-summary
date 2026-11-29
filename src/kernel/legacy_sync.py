"""Shadow re-sync: recent legacy transcripts into a kernel database, read-only on legacy.

Releases come from SEC filings (``acquire.sec_filings``). Legacy supplies only the
transcripts it has found. An issuer transcript URL is returned for the kernel to fetch
itself; text that legacy holds only from an aggregator page is copied with its turns.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kernel.store import KernelStore

FETCH_KINDS = frozenset({"ir_transcript", "earnings_call_transcript"})
# Hosts that serve a page, not the document: the text is copied from legacy instead.
AGGREGATOR_HOSTS = ("google.com", "roic.ai")


@dataclass
class SyncReport:
    issuers: int = 0
    to_fetch: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    copied_documents: int = 0
    copied_passages: int = 0


def open_legacy_read_only(path: Path) -> sqlite3.Connection:
    """``mode=ro`` with a busy timeout: never writes, checkpoints or creates the file."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = 1")
    return conn


def legacy_rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """Every row of one legacy owner table, oldest first (the journal's one-time copy)."""
    if not table.isidentifier():
        raise ValueError(f"not a table name: {table!r}")
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


def legacy_dcf_latest(conn: sqlite3.Connection) -> list[int]:
    """The ids of the latest legacy ``dcf_runs`` rows, by ticker."""
    query = "SELECT id FROM dcf_runs WHERE is_latest = 1 ORDER BY ticker, id"
    return [int(row["id"]) for row in conn.execute(query)]


def legacy_dcf_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """One legacy ``dcf_runs`` row with its parsed assumption snapshot and its recorded
    inputs by role (the market price, the global CAPM assumptions)."""
    row = conn.execute(
        "SELECT ticker, engine_version, npv_per_share, valuation_date, assumption_snapshot_json "
        "FROM dcf_runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    roles = {
        str(r["role"]): json.loads(r["detail_json"] or "{}")
        for r in conn.execute(
            "SELECT role, detail_json FROM dcf_run_inputs WHERE dcf_run_id = ?", (run_id,)
        )
    }
    return {
        "id": run_id,
        "ticker": str(row["ticker"]),
        "engine_version": str(row["engine_version"]),
        "npv_per_share": row["npv_per_share"],
        "valuation_date": str(row["valuation_date"] or "")[:10] or None,
        "snapshot": json.loads(row["assumption_snapshot_json"] or "{}"),
        "inputs": roles,
    }


def legacy_segments(conn: sqlite3.Connection, ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Legacy transcript segments by id (the source turn of a legacy commitment)."""
    found: dict[int, dict[str, Any]] = {}
    for start in range(0, len(ids), 500):
        chunk = list(ids[start : start + 500])
        marks = ", ".join("?" for _ in chunk)
        query = (
            f"SELECT id, speaker, speaker_role, text FROM transcript_segments WHERE id IN ({marks})"  # nosec B608
        )
        found |= {int(row["id"]): dict(row) for row in conn.execute(query, chunk)}
    return found


def _text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _iso(value: Any) -> str | None:
    """Legacy periods mix ``2026-06-30``, ``2026-06-30 00:00:00`` and ``...T00:00:00``."""
    text = _text(value)
    return text[:10] if text and len(text) >= 10 and text[4] == "-" else text


def _fetchable(url: str | None) -> bool:
    return (
        bool(url)
        and str(url).startswith("http")
        and not any(h in str(url) for h in AGGREGATOR_HOSTS)
    )


def _turns(conn: sqlite3.Connection, document_id: int) -> list[dict[str, Any]]:
    """Current transcript turns of one legacy document, one passage each, speaker as spoken."""
    rows = conn.execute(
        "SELECT segment.id, segment.seq, segment.speaker, segment.speaker_role, "
        "segment.time_code_start, segment.time_code_end, segment.text, "
        "transcript.id AS transcript_id "
        "FROM transcript_segments AS segment "
        "JOIN transcripts AS transcript ON transcript.id = segment.transcript_id "
        "WHERE transcript.document_id = ? AND transcript.is_current "
        "ORDER BY segment.id",
        (document_id,),
    )
    return [
        {
            "kind": "transcript_turn",
            "locator_json": json.dumps(
                {
                    "transcript_id": int(row["transcript_id"]),
                    "seq": row["seq"],
                    "speaker_role": row["speaker_role"],
                    "time_start": row["time_code_start"],
                    "time_end": row["time_code_end"],
                    "current": True,
                },
                sort_keys=True,
            ),
            "speaker": row["speaker"],
            "text": str(row["text"]),
            "cells_json": None,
            "legacy_ref": f"transcript_segments:{int(row['id'])}",
        }
        for row in rows
        if _text(row["text"])
    ]


def sync_recent(legacy_db: Path, store: KernelStore, *, since: str) -> SyncReport:
    """Bring in the kernel portfolio's transcripts since ``since`` (legacy never sets the
    portfolio: the Portfolio Tracker does, through ``roster.sync_portfolio``).

    A transcript copied from legacy is keyed by ``legacy_ref``, so a re-sync never
    duplicates it. Runs inside the caller's transaction.
    """
    conn = open_legacy_read_only(legacy_db)
    report = SyncReport()
    try:
        tickers = store.portfolio_tickers()
        report.issuers = len(tickers)
        marks = ", ".join("?" for _ in tickers)
        documents = conn.execute(
            f"SELECT * FROM documents WHERE upper(ticker) IN ({marks}) "  # nosec B608
            "AND substr(period_end, 1, 10) >= ? ORDER BY id",
            (*tickers, since),
        ).fetchall()
        for doc in documents:
            kind, url = _text(doc["doc_type"]), _text(doc["source_url"])
            ticker = str(doc["ticker"]).upper()
            if kind not in FETCH_KINDS:
                continue
            if _fetchable(url):
                if store.document_by_url(url or "") is None:
                    report.to_fetch.append(
                        {
                            "ticker": ticker,
                            "url": url,
                            "kind": kind,
                            "period_end": _iso(doc["period_end"]),
                        }
                    )
                continue
            legacy_ref = f"documents:{int(doc['id'])}"
            if store.document_by_legacy_ref(legacy_ref) is not None:
                continue
            turns = _turns(conn, int(doc["id"]))
            if not turns:
                continue  # nothing to copy yet; a later sync picks it up
            document_id = store.insert_one(
                "documents",
                {
                    "issuer_id": store.ensure_issuer(ticker),
                    "source": doc["source_type"],
                    "kind": kind,
                    "period_end": _iso(doc["period_end"]),
                    "url": url,
                    "fetched_at": _text(doc["fetched_at"]),
                    "fetch_status": doc["fetch_status"],
                    "sha256": doc["sha256"],
                    "byte_size": doc["raw_bytes_size"],
                    "quality_tier": doc["source_quality_tier"],
                    "legacy_ref": legacy_ref,
                },
            )
            store.insert_rows("passages", [{**t, "document_id": document_id} for t in turns])
            store.index_passages(document_id)
            report.copied_documents += 1
            report.copied_passages += len(turns)
    finally:
        conn.close()
    return report
