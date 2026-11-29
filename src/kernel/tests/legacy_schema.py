"""A minimal legacy database for the importer tests.

It holds only the tables and columns that ``kernel.legacy_import`` reads. Resolver
relations (``fact_observation_revisions``, ``reported_observations``) are left out on
purpose: the importer then treats every legacy row as selected.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

_FACT = (
    "id INTEGER PRIMARY KEY, ticker TEXT, period_end TEXT, fiscal_period_type TEXT, "
    "value TEXT, currency TEXT, unit TEXT, source_doc_id INTEGER, confidence REAL, "
    "extracted_by TEXT, supersedes_id INTEGER, locator TEXT"
)

SCHEMA = f"""
CREATE TABLE tracked_companies (
    id INTEGER PRIMARY KEY, ticker TEXT, name TEXT, list_type TEXT, archived_at TEXT);
CREATE TABLE documents (
    id INTEGER PRIMARY KEY, ticker TEXT, source_type TEXT, doc_type TEXT, file_path TEXT,
    sha256 TEXT, raw_bytes_size INTEGER, fetched_at TEXT, fetch_status TEXT,
    parent_document_id INTEGER, period_start TEXT, period_end TEXT, source_url TEXT,
    accession_number TEXT, filing_date TEXT, source_quality_tier TEXT);
CREATE TABLE financial_facts ({_FACT}, line_item TEXT);
CREATE TABLE kpi_definitions (
    id INTEGER PRIMARY KEY, ticker TEXT, name TEXT, unit TEXT, notes TEXT);
CREATE TABLE kpi_facts (
    {_FACT}, kpi_definition_id INTEGER, source_excerpt TEXT, computed_from TEXT);
CREATE TABLE kpi_fact_semantic_contexts (
    id INTEGER PRIMARY KEY, kpi_fact_id INTEGER, supersedes_context_id INTEGER, status TEXT,
    metric_name_as_reported TEXT, accounting_basis TEXT, consolidation_scope TEXT,
    dimensions_json TEXT, unit_scale TEXT, source_value_text TEXT);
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
