"""Tests for Wave 6 trigger and integrity-audit slimming migration (0084)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command
from provenance.integrity_audit import AuditOptions, audit_connection

ROOT = Path(__file__).resolve().parents[1]
PRIOR_REV = "0083_retire_embedding_image_ocr_and_fact_selection"
TARGET_REV = "0084_slim_triggers_and_audit_surface"

REQUIRED_SYNC_TRIGGERS = (
    "analyst_notes_fts_ai",
    "analyst_notes_fts_ad",
    "analyst_notes_fts_au",
    "trg_search_chunks_fts_after_insert",
    "trg_ask_exchange_invalidate_governed_proposals",
    "trg_artifacts_dirty_on_commitment_insert",
    "trg_artifacts_dirty_on_exec_comp_insert",
    "trg_artifacts_dirty_on_insider_insert",
    "trg_artifacts_dirty_on_segment_dimensions_insert",
    "trg_dirty_segment_dimensions_ins",
    "trg_insights_dirty_on_prediction_grade",
)


def _alembic_config(db_path: Path) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def test_0084_drops_redundant_guard_triggers_and_preserves_sync_and_audit(
    tmp_path: Path,
    migrated_db: Callable[..., Path],
) -> None:
    db_path = migrated_db(tmp_path / "wave6.db", target=PRIOR_REV)
    with sqlite3.connect(db_path) as conn:
        before_count = int(
            conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0]
        )

    cfg = _alembic_config(db_path)
    command.upgrade(cfg, TARGET_REV)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (TARGET_REV,)
        after_triggers = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert before_count - len(after_triggers) >= 300
        assert set(REQUIRED_SYNC_TRIGGERS) <= after_triggers
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        summary = audit_connection(conn, AuditOptions(deep_sqlite_checks=False))
        assert not summary.has_blockers
        assert list(summary.findings) == []


def test_0084_downgrade_fails_closed(
    tmp_path: Path,
    migrated_db: Callable[..., Path],
) -> None:
    db_path = migrated_db(tmp_path / "downgrade.db", target=TARGET_REV)
    cfg = _alembic_config(db_path)
    with pytest.raises(RuntimeError, match="Restore a reviewed predecessor database snapshot"):
        command.downgrade(cfg, PRIOR_REV)
