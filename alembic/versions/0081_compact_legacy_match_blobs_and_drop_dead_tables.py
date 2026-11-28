"""Allow compaction of accepted legacy match audit blobs and drop 2 unused empty tables.

Revision ID: 0081_compact_legacy_match_blobs_and_drop_dead_tables
Revises: 0080_retire_unused_ask_audit_search_fact_archive_population_tables
Create Date: 2026-11-28

1. Drops two verified-empty tables with zero remaining runtime or test
   references (``investor_calibration`` and
   ``research_snapshot_admission_receipts`` plus its two append-only triggers).
2. Rebuilds ``legacy_fact_evidence_match_revisions`` to add
   ``compacted_at DATETIME`` and permit guarded offline compaction
   (``compact_evidence_and_coverage.py --compact-legacy-match-blobs``) to clear
   redundant audit JSON blobs (``candidate_manifest_json``,
   ``fact_payload_json``, ``original_locator_json``) on ``accepted`` rows while
   preserving all SHA-256 digests, ``relocated_locator_json``,
   ``matched_entry_sha256``, foreign keys, views, and insert-time triggers.
"""

from __future__ import annotations

import re

from sqlalchemy.engine import Connection

from alembic import op

revision = "0081_compact_legacy_match_blobs_and_drop_dead_tables"
down_revision = "0080_retire_unused_ask_audit_search_fact_archive_population_tables"
branch_labels = None
depends_on = None

_DROP_EMPTY_TABLES: tuple[str, ...] = (
    "investor_calibration",
    "research_snapshot_admission_receipts",
)

_REBUILD_TABLE_SQL = """
CREATE TABLE legacy_fact_evidence_match_revisions_rebuild (
	match_revision_id VARCHAR(128) NOT NULL,
	idempotency_key VARCHAR(256) NOT NULL,
	fact_table VARCHAR(32) NOT NULL,
	fact_row_id INTEGER NOT NULL,
	issuer_id VARCHAR(128) NOT NULL,
	revision INTEGER NOT NULL,
	fact_payload_json TEXT,
	fact_payload_fingerprint_sha256 VARCHAR(64) NOT NULL,
	original_locator_json TEXT,
	original_locator_sha256 VARCHAR(64),
	relocated_locator_json TEXT,
	relocated_locator_sha256 VARCHAR(64),
	legacy_binding_revision_id VARCHAR(128) NOT NULL,
	legacy_binding_revision INTEGER NOT NULL,
	binding_scope_content_sha256 VARCHAR(64) NOT NULL,
	evidence_node_id VARCHAR(128) NOT NULL,
	matched_entry_sha256 VARCHAR(64),
	candidate_manifest_json TEXT,
	candidate_manifest_sha256 VARCHAR(64) NOT NULL,
	candidate_count INTEGER NOT NULL,
	matched_candidate_count INTEGER NOT NULL,
	issuer_check VARCHAR(16) NOT NULL,
	context_check VARCHAR(16) NOT NULL,
	unit_check VARCHAR(16) NOT NULL,
	sign_check VARCHAR(16) NOT NULL,
	fiscal_period_check VARCHAR(16) NOT NULL,
	value_check VARCHAR(16) NOT NULL,
	matcher_name VARCHAR(128) NOT NULL,
	matcher_version VARCHAR(64) NOT NULL,
	matcher_config_sha256 VARCHAR(64) NOT NULL,
	outcome VARCHAR(16) NOT NULL,
	reason_code VARCHAR(128) NOT NULL,
	reason_details_json TEXT NOT NULL,
	effective_at DATETIME NOT NULL,
	knowledge_at DATETIME NOT NULL,
	recorded_at DATETIME NOT NULL,
	supersedes_match_revision_id VARCHAR(128),
	compacted_at DATETIME,
	PRIMARY KEY (match_revision_id),
	CONSTRAINT fk_legacy_fact_evidence_match_issuer FOREIGN KEY(issuer_id) REFERENCES issuer_entities (issuer_id),
	CONSTRAINT uq_legacy_fact_evidence_match_revision UNIQUE (fact_table, fact_row_id, revision),
	CONSTRAINT ck_legacy_fact_evidence_match_fact_table CHECK (fact_table IN ('financial_facts', 'kpi_facts')),
	CONSTRAINT ck_legacy_fact_evidence_match_positive_ids CHECK (fact_row_id > 0 AND revision > 0 AND legacy_binding_revision > 0),
	CONSTRAINT ck_legacy_fact_evidence_match_compacted CHECK (compacted_at IS NULL OR outcome = 'accepted'),
	CONSTRAINT ck_legacy_fact_evidence_match_json CHECK (((compacted_at IS NOT NULL AND fact_payload_json IS NULL) OR (fact_payload_json IS NOT NULL AND json_valid(fact_payload_json) AND json_type(fact_payload_json) = 'object')) AND json_valid(reason_details_json) AND json_type(reason_details_json) = 'object'),
	CONSTRAINT ck_legacy_fact_evidence_match_payload_v1 CHECK ((compacted_at IS NOT NULL AND fact_payload_json IS NULL) OR (fact_table = 'financial_facts' AND json_extract(fact_payload_json, '$.schema_version') = 'financial_fact_payload.v1' AND json_extract(fact_payload_json, '$.fact_table') = fact_table AND json_type(fact_payload_json, '$.fact_row_id') = 'integer' AND json_type(fact_payload_json, '$.ticker') = 'text' AND json_type(fact_payload_json, '$.period_end') = 'text' AND json_type(fact_payload_json, '$.fiscal_period_type') = 'text' AND json_type(fact_payload_json, '$.line_item') = 'text' AND json_type(fact_payload_json, '$.value') = 'text' AND json_type(fact_payload_json, '$.unit') = 'text' AND json_type(fact_payload_json, '$.source_doc_id') = 'integer') OR (fact_table = 'kpi_facts' AND json_extract(fact_payload_json, '$.schema_version') = 'kpi_fact_payload.v1' AND json_extract(fact_payload_json, '$.fact_table') = fact_table AND json_type(fact_payload_json, '$.fact_row_id') = 'integer' AND json_type(fact_payload_json, '$.ticker') = 'text' AND json_type(fact_payload_json, '$.period_end') = 'text' AND json_type(fact_payload_json, '$.fiscal_period_type') = 'text' AND json_type(fact_payload_json, '$.kpi_definition_id') = 'integer' AND json_type(fact_payload_json, '$.value') = 'text' AND json_type(fact_payload_json, '$.unit') = 'text' AND json_type(fact_payload_json, '$.source_doc_id') = 'integer')),
	CONSTRAINT ck_legacy_fact_evidence_match_original_locator CHECK ((original_locator_json IS NULL AND (original_locator_sha256 IS NULL OR compacted_at IS NOT NULL)) OR (original_locator_json IS NOT NULL AND json_valid(original_locator_json) AND json_type(original_locator_json) = 'object' AND length(original_locator_sha256) = 64)),
	CONSTRAINT ck_legacy_fact_evidence_match_relocated_locator CHECK ((relocated_locator_json IS NULL AND relocated_locator_sha256 IS NULL) OR (relocated_locator_json IS NOT NULL AND json_valid(relocated_locator_json) AND json_type(relocated_locator_json) = 'object' AND json_type(relocated_locator_json, '$.accession_number') = 'text' AND json_type(relocated_locator_json, '$.namespace') = 'text' AND json_type(relocated_locator_json, '$.concept') = 'text' AND json_type(relocated_locator_json, '$.unit') = 'text' AND json_type(relocated_locator_json, '$.entry_index') = 'integer' AND json_extract(relocated_locator_json, '$.entry_index') >= 0 AND json_type(relocated_locator_json, '$.json_path') = 'text' AND json_extract(relocated_locator_json, '$.json_path') = 'facts.' || json_extract(relocated_locator_json, '$.namespace') || '.' || json_extract(relocated_locator_json, '$.concept') || '.units.' || json_extract(relocated_locator_json, '$.unit') || '[' || json_extract(relocated_locator_json, '$.entry_index') || ']' AND length(relocated_locator_sha256) = 64)),
	CONSTRAINT ck_legacy_fact_evidence_match_hashes CHECK ((length(fact_payload_fingerprint_sha256) = 64 AND fact_payload_fingerprint_sha256 NOT GLOB '*[^0-9a-f]*') AND (original_locator_sha256 IS NULL OR (length(original_locator_sha256) = 64 AND original_locator_sha256 NOT GLOB '*[^0-9a-f]*')) AND (relocated_locator_sha256 IS NULL OR (length(relocated_locator_sha256) = 64 AND relocated_locator_sha256 NOT GLOB '*[^0-9a-f]*')) AND (length(binding_scope_content_sha256) = 64 AND binding_scope_content_sha256 NOT GLOB '*[^0-9a-f]*') AND (matched_entry_sha256 IS NULL OR (length(matched_entry_sha256) = 64 AND matched_entry_sha256 NOT GLOB '*[^0-9a-f]*')) AND (length(candidate_manifest_sha256) = 64 AND candidate_manifest_sha256 NOT GLOB '*[^0-9a-f]*') AND (length(matcher_config_sha256) = 64 AND matcher_config_sha256 NOT GLOB '*[^0-9a-f]*')),
	CONSTRAINT ck_legacy_fact_evidence_match_candidates CHECK (((compacted_at IS NOT NULL AND candidate_manifest_json IS NULL) OR (candidate_manifest_json IS NOT NULL AND json_valid(candidate_manifest_json) AND json_type(candidate_manifest_json) = 'object' AND json_extract(candidate_manifest_json, '$.schema_version') = 'companyfacts_candidate_manifest.v1' AND json_type(candidate_manifest_json, '$.candidates') = 'array' AND candidate_count = json_array_length(candidate_manifest_json, '$.candidates'))) AND candidate_count >= 0 AND matched_candidate_count >= 0 AND matched_candidate_count <= candidate_count),
	CONSTRAINT ck_legacy_fact_evidence_match_issuer_check CHECK (issuer_check IN ('pass', 'fail', 'not_evaluated')),
	CONSTRAINT ck_legacy_fact_evidence_match_context_check CHECK (context_check IN ('pass', 'fail', 'not_evaluated')),
	CONSTRAINT ck_legacy_fact_evidence_match_unit_check CHECK (unit_check IN ('pass', 'fail', 'not_evaluated')),
	CONSTRAINT ck_legacy_fact_evidence_match_sign_check CHECK (sign_check IN ('pass', 'fail', 'not_evaluated')),
	CONSTRAINT ck_legacy_fact_evidence_match_fiscal_period_check CHECK (fiscal_period_check IN ('pass', 'fail', 'not_evaluated')),
	CONSTRAINT ck_legacy_fact_evidence_match_value_check CHECK (value_check IN ('pass', 'fail', 'not_evaluated')),
	CONSTRAINT ck_legacy_fact_evidence_match_outcome CHECK (outcome IN ('accepted', 'retryable', 'terminal')),
	CONSTRAINT ck_legacy_fact_evidence_match_acceptance CHECK ((outcome = 'accepted' AND issuer_check = 'pass' AND context_check = 'pass' AND unit_check = 'pass' AND sign_check = 'pass' AND fiscal_period_check = 'pass' AND value_check = 'pass' AND relocated_locator_json IS NOT NULL AND relocated_locator_sha256 IS NOT NULL AND matched_entry_sha256 IS NOT NULL AND candidate_count > 0 AND matched_candidate_count = 1) OR (outcome IN ('retryable', 'terminal') AND (issuer_check <> 'pass' OR context_check <> 'pass' OR unit_check <> 'pass' OR sign_check <> 'pass' OR fiscal_period_check <> 'pass' OR value_check <> 'pass' OR matched_candidate_count <> 1))),
	CONSTRAINT ck_legacy_fact_evidence_match_reported_kpi CHECK (outcome <> 'accepted' OR fact_table <> 'kpi_facts' OR (compacted_at IS NOT NULL AND fact_payload_json IS NULL) OR (json_extract(fact_payload_json, '$.computed_from') IS NULL AND json_extract(fact_payload_json, '$.formula_id') IS NULL AND json_extract(fact_payload_json, '$.formula_version') IS NULL AND LOWER(COALESCE(json_extract(fact_payload_json, '$.extracted_by'), '')) NOT LIKE '%derived%')),
	CONSTRAINT ck_legacy_fact_evidence_match_clocks CHECK (knowledge_at >= effective_at AND recorded_at >= knowledge_at),
	UNIQUE (idempotency_key),
	FOREIGN KEY(legacy_binding_revision_id) REFERENCES legacy_document_evidence_binding_revisions (binding_revision_id),
	FOREIGN KEY(evidence_node_id) REFERENCES evidence_nodes (node_id),
	FOREIGN KEY(supersedes_match_revision_id) REFERENCES legacy_fact_evidence_match_revisions_rebuild (match_revision_id)
)
"""

_LEGACY_COLUMNS = (
    "match_revision_id, idempotency_key, fact_table, fact_row_id, issuer_id, revision, "
    "fact_payload_json, fact_payload_fingerprint_sha256, original_locator_json, "
    "original_locator_sha256, relocated_locator_json, relocated_locator_sha256, "
    "legacy_binding_revision_id, legacy_binding_revision, binding_scope_content_sha256, "
    "evidence_node_id, matched_entry_sha256, candidate_manifest_json, "
    "candidate_manifest_sha256, candidate_count, matched_candidate_count, "
    "issuer_check, context_check, unit_check, sign_check, fiscal_period_check, "
    "value_check, matcher_name, matcher_version, matcher_config_sha256, outcome, "
    "reason_code, reason_details_json, effective_at, knowledge_at, recorded_at, "
    "supersedes_match_revision_id"
)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _table_exists(connection: Connection, name: str) -> bool:
    return (
        connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (name,),
        ).fetchone()
        is not None
    )


def _drop_verified_empty_tables(connection: Connection) -> None:
    existing_tables = {
        str(row[0])
        for row in connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    to_drop = [table for table in _DROP_EMPTY_TABLES if table in existing_tables]
    if not to_drop:
        return
    drop_set = set(to_drop)

    non_empty: list[tuple[str, int]] = []
    for table_name in to_drop:
        count_row = connection.exec_driver_sql(
            f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}"  # nosec B608
        ).fetchone()
        row_count = int(count_row[0]) if count_row is not None else 0
        if row_count != 0:
            non_empty.append((table_name, row_count))
    if non_empty:
        summary = ", ".join(f"{name}={count}" for name, count in non_empty)
        raise RuntimeError(f"0081 refuses to drop non-empty table(s): {summary}")

    surviving_tables = existing_tables - drop_set
    for table_name in sorted(surviving_tables):
        if table_name.startswith("sqlite_"):
            continue
        for fk_row in connection.exec_driver_sql(
            f"PRAGMA foreign_key_list({_quote_identifier(table_name)})"
        ).fetchall():
            if str(fk_row[2]) in drop_set:
                raise RuntimeError(
                    f"0081 refuses to drop {fk_row[2]}: referenced by FK on {table_name}"
                )

    patterns = [(t, re.compile(rf"\b{re.escape(t)}\b", re.IGNORECASE)) for t in to_drop]
    for obj_type, obj_name, tbl_name, sql in connection.exec_driver_sql(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE type IN ('view', 'trigger') AND sql IS NOT NULL"
    ).fetchall():
        if obj_type == "trigger" and str(tbl_name) in drop_set:
            continue
        for target_table, pattern in patterns:
            if pattern.search(str(sql)):
                raise RuntimeError(
                    f"0081 refuses to drop {target_table}: referenced by {obj_type} {obj_name}"
                )

    for table_name in to_drop:
        connection.exec_driver_sql(f"DROP TABLE IF EXISTS {_quote_identifier(table_name)}")


def _rebuild_legacy_match_table(connection: Connection) -> None:
    if not _table_exists(connection, "legacy_fact_evidence_match_revisions"):
        return
    cols = {
        str(row[1])
        for row in connection.exec_driver_sql(
            "PRAGMA table_info(legacy_fact_evidence_match_revisions)"
        ).fetchall()
    }
    if "compacted_at" in cols:
        return

    table_indexes = [
        (str(row[0]), str(row[1]))
        for row in connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_schema "
            "WHERE tbl_name='legacy_fact_evidence_match_revisions' "
            "AND type = 'index' AND sql IS NOT NULL "
            "ORDER BY name"
        ).fetchall()
    ]
    # Capture all views and triggers referencing legacy_fact_evidence_match_revisions
    # (directly or via dependent views) so SQLite's ALTER TABLE RENAME validator does
    # not fail between DROP TABLE and RENAME TO.
    dependent_triggers = [
        (str(row[0]), str(row[1]))
        for row in connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_schema "
            "WHERE type = 'trigger' AND sql IS NOT NULL "
            "AND (tbl_name = 'legacy_fact_evidence_match_revisions' "
            "OR sql LIKE '%legacy_fact_evidence_match_revisions%' "
            "OR sql LIKE '%v_legacy_fact_evidence_matches%' "
            "OR sql LIKE '%v_fact_observation_match_proofs%') "
            "ORDER BY name"
        ).fetchall()
    ]
    dependent_views = [
        (str(row[0]), str(row[1]))
        for row in connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_schema "
            "WHERE type = 'view' AND sql IS NOT NULL "
            "AND (sql LIKE '%legacy_fact_evidence_match_revisions%' "
            "OR sql LIKE '%v_legacy_fact_evidence_matches%' "
            "OR sql LIKE '%v_fact_observation_match_proofs%') "
            "ORDER BY name"
        ).fetchall()
    ]

    connection.exec_driver_sql("SAVEPOINT rebuild_legacy_fact_evidence_match_revisions")
    try:
        connection.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
        for trigger_name, _ in dependent_triggers:
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {_quote_identifier(trigger_name)}")
        for view_name, _ in dependent_views:
            connection.exec_driver_sql(f"DROP VIEW IF EXISTS {_quote_identifier(view_name)}")
        connection.exec_driver_sql(_REBUILD_TABLE_SQL)
        connection.exec_driver_sql(
            f"INSERT INTO legacy_fact_evidence_match_revisions_rebuild "  # nosec B608
            f"({_LEGACY_COLUMNS}, compacted_at) "
            f"SELECT {_LEGACY_COLUMNS}, NULL FROM legacy_fact_evidence_match_revisions"
        )
        connection.exec_driver_sql("DROP TABLE legacy_fact_evidence_match_revisions")
        connection.exec_driver_sql(
            "ALTER TABLE legacy_fact_evidence_match_revisions_rebuild "
            "RENAME TO legacy_fact_evidence_match_revisions"
        )
        for _, index_sql in table_indexes:
            connection.exec_driver_sql(index_sql)
        # Restore base views before dependent views.
        base_views = [
            v for v in dependent_views if v[0] == "v_legacy_fact_evidence_matches_current"
        ]
        other_views = [
            v for v in dependent_views if v[0] != "v_legacy_fact_evidence_matches_current"
        ]
        for _, view_sql in (*base_views, *other_views):
            connection.exec_driver_sql(view_sql)
        for _, trigger_sql in dependent_triggers:
            connection.exec_driver_sql(trigger_sql)

        for check_table in (
            "legacy_fact_evidence_match_revisions",
            "fact_observation_match_proofs",
            "fact_observations_v2",
        ):
            if _table_exists(connection, check_table):
                violation = connection.exec_driver_sql(
                    f"PRAGMA foreign_key_check({_quote_identifier(check_table)})"
                ).fetchone()
                if violation is not None:
                    raise RuntimeError(
                        f"0081 foreign key check failed on {check_table}: {violation!r}"
                    )
        connection.exec_driver_sql("RELEASE SAVEPOINT rebuild_legacy_fact_evidence_match_revisions")
    except Exception:
        connection.exec_driver_sql(
            "ROLLBACK TO SAVEPOINT rebuild_legacy_fact_evidence_match_revisions"
        )
        connection.exec_driver_sql("RELEASE SAVEPOINT rebuild_legacy_fact_evidence_match_revisions")
        raise


def upgrade() -> None:
    connection = op.get_bind()
    _drop_verified_empty_tables(connection)
    _rebuild_legacy_match_table(connection)


def downgrade() -> None:
    raise NotImplementedError(
        "0081_compact_legacy_match_blobs_and_drop_dead_tables retires empty tables and "
        "adds compaction support; restore a pre-migration snapshot to roll back."
    )
