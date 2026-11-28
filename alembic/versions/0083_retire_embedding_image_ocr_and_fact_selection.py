"""Retire 10 verified-empty embedding, image-OCR, and fact-selection tables.

Revision ID: 0083_retire_embedding_image_ocr_and_fact_selection
Revises: 0082_compact_legacy_match_blobs_and_drop_dead_tables
Create Date: 2026-11-28

Drops three unused, zero-row schema families that have no live production
writers or readers:
  1. Local vector / embedding promotion stack (4 tables, 21 triggers, 1 view):
     ``search_embedding_artifacts``, ``search_embedding_model_promotions``,
     ``search_embedding_evaluation_receipts``,
     ``search_embedding_runtime_registrations``,
     ``v_search_embedding_model_promotion_current``, and the two vector-only
     triggers on ``search_projection_seals``.
  2. Image OCR extraction governance stack (3 tables, 12 triggers):
     ``image_ocr_results``, ``image_ocr_extraction_governance``,
     ``image_ocr_assessments``.
  3. Retired fact-selection and orphan attention repair tables (3 tables,
     6 triggers, 1 view): ``fact_selection_decisions``,
     ``current_fact_selection``, ``operations_attention_repair_references``,
     and ``v_fact_selection_current``.

Every present target table is asserted empty (``COUNT(*) == 0``) before drop,
and unexpected surviving cross-table triggers, views, or foreign keys fail
closed. Restore a reviewed predecessor database snapshot to recover retired
empty schema objects.
"""

from __future__ import annotations

import re

from sqlalchemy.engine import Connection

from alembic import op

revision = "0083_retire_embedding_image_ocr_and_fact_selection"
down_revision = "0082_compact_legacy_match_blobs_and_drop_dead_tables"
branch_labels = None
depends_on = None

_DROP_VIEWS: tuple[str, ...] = (
    "v_search_embedding_model_promotion_current",
    "v_fact_selection_current",
)

_DROP_CROSS_TRIGGERS: tuple[str, ...] = (
    "trg_search_projection_seals_vector_coverage",
    "trg_vector_seals_runtime_binding",
)

# Topological order: child tables dropped strictly before parents they reference.
_DROP_TABLES: tuple[str, ...] = (
    "search_embedding_artifacts",
    "search_embedding_model_promotions",
    "search_embedding_evaluation_receipts",
    "search_embedding_runtime_registrations",
    "image_ocr_results",
    "image_ocr_extraction_governance",
    "image_ocr_assessments",
    "fact_selection_decisions",
    "current_fact_selection",
    "operations_attention_repair_references",
)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _preflight(connection: Connection) -> list[str]:
    existing_tables = {
        str(row[0])
        for row in connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    to_drop = [table for table in _DROP_TABLES if table in existing_tables]
    drop_set = set(to_drop)
    drop_views_set = set(_DROP_VIEWS)
    drop_triggers_set = set(_DROP_CROSS_TRIGGERS)

    non_empty: list[tuple[str, int]] = []
    for table_name in to_drop:
        count = int(
            connection.exec_driver_sql(
                f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}"  # nosec B608
            ).scalar_one()
        )
        if count != 0:
            non_empty.append((table_name, count))
    if non_empty:
        raise RuntimeError(f"refusing to drop non-empty retired tables: {non_empty}")

    for row in connection.exec_driver_sql(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
    ).fetchall():
        trigger_name, source_table, sql = str(row[0]), str(row[1]), str(row[2])
        if source_table in drop_set or trigger_name in drop_triggers_set:
            continue
        for table_name in to_drop:
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(table_name)}(?![A-Za-z0-9_])"
            if re.search(pattern, sql, re.I):
                raise RuntimeError(
                    f"trigger {trigger_name!r} on {source_table!r} still references {table_name!r}"
                )

    for row in connection.exec_driver_sql(
        "SELECT name, sql FROM sqlite_master WHERE type='view' AND sql IS NOT NULL"
    ).fetchall():
        view_name, sql = str(row[0]), str(row[1])
        if view_name in drop_views_set:
            continue
        for table_name in to_drop:
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(table_name)}(?![A-Za-z0-9_])"
            if re.search(pattern, sql, re.I):
                raise RuntimeError(f"view {view_name!r} still references {table_name!r}")

    for surviving in sorted(existing_tables - drop_set):
        for fk_row in connection.exec_driver_sql(
            f"PRAGMA foreign_key_list({_quote_identifier(surviving)})"
        ).fetchall():
            target = str(fk_row[2])
            if target in drop_set:
                raise RuntimeError(f"surviving table {surviving!r} has FK to {target!r}")

    return to_drop


def upgrade() -> None:
    connection = op.get_bind()
    to_drop = _preflight(connection)

    for trigger_name in _DROP_CROSS_TRIGGERS:
        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {_quote_identifier(trigger_name)}")

    for view_name in _DROP_VIEWS:
        connection.exec_driver_sql(f"DROP VIEW IF EXISTS {_quote_identifier(view_name)}")

    for table_name in to_drop:
        connection.exec_driver_sql(f"DROP TABLE IF EXISTS {_quote_identifier(table_name)}")


def downgrade() -> None:
    raise RuntimeError(
        "0083_retire_embedding_image_ocr_and_fact_selection is irreversible. "
        "Restore a reviewed predecessor database snapshot to recover retired empty schema objects."
    )
