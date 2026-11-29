"""A minimal legacy database: only the tables and columns ``kernel.legacy_sync`` reads."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE tracked_companies (
    id INTEGER PRIMARY KEY, ticker TEXT, name TEXT, list_type TEXT, archived_at TEXT);
CREATE TABLE documents (
    id INTEGER PRIMARY KEY, ticker TEXT, source_type TEXT, doc_type TEXT, file_path TEXT,
    sha256 TEXT, raw_bytes_size INTEGER, fetched_at TEXT, fetch_status TEXT,
    period_end TEXT, source_url TEXT, source_quality_tier TEXT);
CREATE TABLE transcripts (
    id INTEGER PRIMARY KEY, document_id INTEGER, ticker TEXT, is_current INTEGER);
CREATE TABLE transcript_segments (
    id INTEGER PRIMARY KEY, transcript_id INTEGER, seq INTEGER, speaker TEXT,
    speaker_role TEXT, time_code_start TEXT, time_code_end TEXT, text TEXT);
"""


def create(path: Path) -> sqlite3.Connection:
    """Create the empty legacy tables at ``path`` and return the open connection."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn
