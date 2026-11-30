"""A minimal legacy database: only the tables and columns ``kernel.legacy`` copies read."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE tracked_companies (
    id INTEGER PRIMARY KEY, ticker TEXT, name TEXT, list_type TEXT, archived_at TEXT);
CREATE TABLE documents (
    id INTEGER PRIMARY KEY, ticker TEXT, source_type TEXT, doc_type TEXT, period_start TEXT,
    period_end TEXT, file_path TEXT, sha256 TEXT, fetched_at TEXT, fetch_status TEXT,
    raw_bytes_size INTEGER, source_url TEXT, source_quality_tier TEXT, accession_number TEXT,
    filing_date TEXT);
CREATE TABLE transcripts (
    id INTEGER PRIMARY KEY, document_id INTEGER, ticker TEXT, is_current INTEGER);
CREATE TABLE transcript_segments (
    id INTEGER PRIMARY KEY, transcript_id INTEGER, seq INTEGER, speaker TEXT,
    speaker_role TEXT, time_code_start TEXT, time_code_end TEXT, text TEXT);
CREATE TABLE kpi_definitions (
    id INTEGER PRIMARY KEY, ticker TEXT, name TEXT, unit TEXT, notes TEXT,
    reporting_cadence TEXT);
CREATE TABLE kpi_facts (
    id INTEGER PRIMARY KEY, ticker TEXT, period_end TEXT, fiscal_period_type TEXT,
    kpi_definition_id INTEGER, value TEXT, unit TEXT, source_doc_id INTEGER,
    source_excerpt TEXT, confidence REAL, extracted_by TEXT, supersedes_id INTEGER,
    locator TEXT, computed_from TEXT, formula_id TEXT, formula_version INTEGER, currency TEXT);
CREATE TABLE kpi_fact_semantic_contexts (
    id INTEGER PRIMARY KEY, kpi_fact_id INTEGER, supersedes_context_id INTEGER,
    metric_name_as_reported TEXT, accounting_basis TEXT, consolidation_scope TEXT,
    dimensions_json TEXT, unit_scale TEXT, source_value_text TEXT, status TEXT,
    reason_code TEXT, created_at TEXT, kpi_definition_revision_id INTEGER,
    reported_period_start TEXT);
CREATE TABLE fact_observation_revisions (
    fact_table TEXT, fact_row_id INTEGER, fact_revision INTEGER, observation_id TEXT);
CREATE TABLE reported_observations (observation_id TEXT PRIMARY KEY, method_version TEXT);
CREATE TABLE ask_sessions (id INTEGER PRIMARY KEY, scope TEXT, created_at TEXT);
CREATE TABLE ask_turns (
    id INTEGER PRIMARY KEY, session_id INTEGER, role TEXT, text TEXT, citations_json TEXT,
    model TEXT, created_at TEXT);
CREATE TABLE analyst_notes (id INTEGER PRIMARY KEY, source TEXT, source_ref TEXT);
CREATE TABLE business_factor_exposures (
    id INTEGER PRIMARY KEY, ticker TEXT, factor TEXT, loading REAL, rationale TEXT,
    provenance TEXT, input_sha TEXT, owner_edited INTEGER, is_latest INTEGER, created_at TEXT);
CREATE TABLE etf_holdings (
    ticker TEXT, as_of_date TEXT, constituent_ticker TEXT, name TEXT, weight_pct REAL,
    shares_held REAL, market_value_usd REAL, sector TEXT, asset_class TEXT,
    rank_position INTEGER, source TEXT, fetched_at TEXT, country TEXT);
CREATE TABLE disclosure_events (
    id INTEGER PRIMARY KEY, ticker TEXT, event_type TEXT, fiscal_year INTEGER,
    fiscal_period TEXT, subject TEXT, subject_label TEXT, evidence_quote TEXT, status TEXT,
    thesis_materiality TEXT, thesis_materiality_rationale TEXT, created_at TEXT);
"""


def create(path: Path) -> sqlite3.Connection:
    """Create the empty legacy tables at ``path`` and return the open connection."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn
