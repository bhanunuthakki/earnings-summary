"""Tests for Wave 5 schema retirement migration (0083)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command
from provenance.integrity_audit import AuditOptions, audit_connection

ROOT = Path(__file__).resolve().parents[1]
PRIOR_REV = "0082_compact_legacy_match_blobs_and_drop_dead_tables"
TARGET_REV = "0083_retire_embedding_image_ocr_and_fact_selection"

RETIRED_TABLES = (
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

RETIRED_VIEWS = (
    "v_search_embedding_model_promotion_current",
    "v_fact_selection_current",
)

RETIRED_CROSS_TRIGGERS = (
    "trg_search_projection_seals_vector_coverage",
    "trg_vector_seals_runtime_binding",
)


def _alembic_config(db_path: Path) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def test_0083_drops_all_10_empty_tables_2_views_and_2_cross_triggers(
    tmp_path: Path,
    migrated_db: Callable[..., Path],
) -> None:
    db_path = migrated_db(tmp_path / "wave5.db", target=PRIOR_REV)
    with sqlite3.connect(db_path) as conn:
        before_tables = {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert set(RETIRED_TABLES) <= before_tables

    cfg = _alembic_config(db_path)
    command.upgrade(cfg, TARGET_REV)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (TARGET_REV,)
        after_tables = {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        after_views = {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
        }
        after_triggers = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert after_tables.isdisjoint(RETIRED_TABLES)
        assert after_views.isdisjoint(RETIRED_VIEWS)
        assert after_triggers.isdisjoint(RETIRED_CROSS_TRIGGERS)
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        summary = audit_connection(conn, AuditOptions(deep_sqlite_checks=False))
        assert list(summary.findings) == []


def test_0083_refuses_to_drop_non_empty_retired_table(
    tmp_path: Path,
    migrated_db: Callable[..., Path],
) -> None:
    db_path = migrated_db(tmp_path / "nonempty.db", target=PRIOR_REV)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO current_fact_selection "
            "(logical_key, fact_table, fact_row_id, fact_revision, observation_id, "
            "resolution_id, resolution_revision, ticker, concept_key, period_end, "
            "fiscal_period_type) VALUES "
            "('k1', 'kpi_facts', 1, 1, 'obs-1', 'res-1', 1, 'META', 'rev', '2026-09-30', 'quarterly')"
        )
        conn.commit()

    cfg = _alembic_config(db_path)
    with pytest.raises(RuntimeError, match="refusing to drop non-empty retired tables"):
        command.upgrade(cfg, TARGET_REV)


def test_0083_downgrade_fails_closed(
    tmp_path: Path,
    migrated_db: Callable[..., Path],
) -> None:
    db_path = migrated_db(tmp_path / "downgrade.db", target=TARGET_REV)
    cfg = _alembic_config(db_path)
    with pytest.raises(RuntimeError, match="Restore a reviewed predecessor database snapshot"):
        command.downgrade(cfg, PRIOR_REV)
