from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kernel.__main__ import main
from kernel.legacy_import import classify, run_import
from kernel.store import KernelStore

KERNEL_SRC = Path(__file__).resolve().parents[1] / "src" / "kernel"


def _legacy_db(tmp_path: Path, migrated_db: Callable[..., Path]) -> Path:
    """Current legacy schema without the observation plane, so the resolver uses every row."""
    path = migrated_db(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name IN "
        "('financial_facts', 'kpi_facts', 'documents', 'kpi_fact_semantic_contexts', "
        "'kpi_definitions', 'tracked_companies', 'fact_overrides', 'transcripts', "
        "'transcript_segments')"
    ).fetchall():
        conn.execute(f'DROP TRIGGER "{name}"')
    conn.execute("DROP VIEW IF EXISTS v_financial_facts_resolved_current")
    conn.execute("DROP VIEW IF EXISTS v_kpi_facts_resolved_current")
    conn.execute("DROP TABLE fact_observation_revisions")
    conn.execute(
        "INSERT INTO tracked_companies (ticker, name, list_type) VALUES ('ACME', 'Acme', 'portfolio')"
    )
    conn.execute(
        "INSERT INTO tracked_companies (ticker, name, list_type) VALUES ('BETA', 'Beta', 'evaluation')"
    )
    doc = (
        "INSERT INTO documents (id, ticker, source_type, doc_type, file_path, sha256, "
        "fetched_at, fetch_status, raw_bytes_size) VALUES (?, 'ACME', 'sec', '10-Q', ?, ?, "
        "'2026-08-01', 'ok', 5)"
    )
    conn.execute(doc, (1, "docs/good.txt", hashlib.sha256(b"hello").hexdigest()))
    conn.execute(doc, (2, "docs/bad.txt", hashlib.sha256(b"other").hexdigest()))
    conn.execute(doc, (3, "docs/absent.txt", hashlib.sha256(b"x").hexdigest()))
    fin = (
        "INSERT INTO financial_facts (id, ticker, period_end, fiscal_period_type, line_item, "
        "value, currency, unit, source_doc_id, confidence, extracted_by, supersedes_id, locator) "
        "VALUES (?, ?, '2026-06-30', 'Q2', ?, ?, 'USD', ?, ?, 0.9, 'xbrl', ?, '{}')"
    )
    conn.execute(fin, (10, "ACME", "revenue", "100", "actual", 1, None))  # superseded by 11
    conn.execute(fin, (11, "ACME", "revenue", "101", "actual", 2, 10))  # admitted
    conn.execute(fin, (12, "ACME", "opex", "5", "", 1, None))  # missing unit
    conn.execute(fin, (13, "ACME", "capex", "7", "actual", 999, None))  # dangling document
    conn.execute(fin, (14, "BETA", "revenue", "9", "actual", 1, None))  # not portfolio
    conn.execute(
        "INSERT INTO kpi_definitions (id, ticker, name, unit, primary_source) "
        "VALUES (900001, 'ACME', 'Active customers', 'count', 'ir')"
    )
    kpi = (
        "INSERT INTO kpi_facts (id, ticker, period_end, fiscal_period_type, kpi_definition_id, "
        "value, unit, source_doc_id, source_excerpt, confidence, extracted_by, computed_from, "
        "locator) VALUES (?, 'ACME', '2026-06-30', 'Q2', 900001, ?, 'count', ?, ?, 0.9, 'ir', ?, '{}')"
    )
    conn.execute(kpi, (20, "50", 1, "We now serve 50 customers.", None))  # admitted
    conn.execute(kpi, (21, "60", 2, None, None))  # quarantined context
    conn.execute(kpi, (22, "70", 3, None, '{"inputs": [20]}'))  # derived
    earlier = kpi.replace("'2026-06-30'", "'2026-03-31'")
    conn.execute(earlier, (23, "40", 1, None, None))  # legacy_unknown context
    conn.execute(earlier, (24, "45", 2, None, None))  # no semantic context
    ctx = (
        "INSERT INTO kpi_fact_semantic_contexts (kpi_fact_id, revision, metric_name_as_reported, "
        "period_role, publication_lane, accounting_basis, consolidation_scope, dimensions_json, "
        "unit_scale, status, reviewed_by, knowledge_at, source_value_text, reported_period_end, "
        "reason_code) VALUES (?, 1, 'Active customers', 'current', 'current_actual', "
        "'management', 'consolidated', '{}', 'none', ?, 'test', '2026-08-01', ?, '2026-06-30', ?)"
    )
    conn.execute(ctx, (20, "admitted", "50", None))
    conn.execute(ctx, (21, "quarantined", "60", "unit_conflict"))
    conn.execute(ctx, (22, "admitted", "70", None))
    conn.execute(ctx, (23, "legacy_unknown", "40", "legacy_unclassified"))
    conn.execute("INSERT INTO transcripts (id, document_id, ticker) VALUES (1, 3, 'ACME')")
    conn.execute("INSERT INTO transcripts (id, document_id, ticker) VALUES (2, 999, 'ACME')")
    conn.execute(
        "INSERT INTO transcript_segments (id, transcript_id, seq, speaker, speaker_role, text) "
        "VALUES (1, 1, 1, 'CFO', 'executive', 'Revenue grew.'), (2, 2, 1, 'CEO', NULL, 'Hi.')"
    )
    conn.commit()
    conn.close()
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_BASE: dict[str, Any] = {
    "superseded": False,
    "gate": None,
    "kind": "reported",
    "has_value": True,
    "unit": "USD",
    "has_document": True,
    "has_inputs": False,
    "extractor": "xbrl",
}


def _verdict(**overrides: Any) -> tuple[str, str | None]:
    verdict = classify(**{**_BASE, **overrides})
    return verdict.status, verdict.reason


def test_classify_order_is_the_contract() -> None:
    assert _verdict() == ("admitted", None)
    assert _verdict(superseded=True, gate="not_captured") == ("superseded", None)
    assert _verdict(gate="semantic_quarantined") == ("rejected", "semantic_quarantined")
    assert _verdict(gate="not_captured", has_value=False) == ("candidate", "not_captured")
    assert _verdict(has_value=False) == ("candidate", "missing_value")
    assert _verdict(has_document=False) == ("candidate", "missing_source_document")
    assert _verdict(kind="derived", has_document=False) == (
        "candidate",
        "missing_derivation_inputs",
    )
    assert _verdict(kind="derived", has_document=False, has_inputs=True) == ("admitted", None)
    assert _verdict(extractor=None) == ("candidate", "missing_extractor")


def test_financial_gate_keeps_the_resolver_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    from kernel import legacy_import

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE financial_facts (id INTEGER PRIMARY KEY, ticker, line_item, period_end, "
        "fiscal_period_type)"
    )
    conn.execute("CREATE TABLE fact_observation_revisions (fact_table, fact_row_id)")
    key = ("ACME", "revenue", "2026-06-30", "Q2")
    conn.executemany(
        "INSERT INTO financial_facts VALUES (?, ?, ?, ?, ?)",
        [(1, *key), (2, *key), (3, *key), (4, "ACME", "capex", "2026-06-30", "Q2"), (5, *key)],
    )
    conn.executemany(
        "INSERT INTO fact_observation_revisions VALUES ('financial_facts', ?)", [(1,), (2,)]
    )

    def selected(_conn: sqlite3.Connection, _table: str) -> set[int]:
        return {1}

    monkeypatch.setattr(legacy_import, "_resolver_selected_ids", selected)
    assert legacy_import._financial_gate(conn, superseded={5}) == {  # pyright: ignore[reportPrivateUsage]
        2: "resolver_not_selected",
        3: "not_captured_duplicate",
        4: "not_captured",
    }


def test_import_accounts_for_every_fact_and_leaves_legacy_untouched(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    legacy = _legacy_db(tmp_path, migrated_db)
    before = _sha(legacy)
    source_root = tmp_path / "src-root"
    (source_root / "docs").mkdir(parents=True)
    (source_root / "docs" / "good.txt").write_bytes(b"hello")
    (source_root / "docs" / "bad.txt").write_bytes(b"tampered")
    blobs = tmp_path / "blobs"

    report = run_import(legacy, tmp_path / "kernel.db", source_root=source_root, blobs_dir=blobs)

    assert report.problems == []
    assert report.parity["financial_facts"]["rows"] == 2
    assert report.parity["kpi_facts"]["rows"] == 2
    assert all(
        count == 0
        for diffs in report.parity.values()
        for name, count in diffs.items()
        if name != "rows"
    )
    assert _sha(legacy) == before
    assert report.kernel["table_counts"]["facts"] == 10
    conn = sqlite3.connect(tmp_path / "kernel.db")
    rows = {
        ref: (status, reason)
        for ref, status, reason in conn.execute("SELECT legacy_ref, status, reason_code FROM facts")
    }
    assert rows == {
        "financial_facts:10": ("superseded", None),
        "financial_facts:11": ("admitted", None),
        "financial_facts:12": ("candidate", "missing_unit"),
        "financial_facts:13": ("candidate", "missing_source_document"),
        "financial_facts:14": ("admitted", None),
        "kpi_facts:20": ("admitted", None),
        "kpi_facts:21": ("rejected", "semantic_quarantined"),
        "kpi_facts:22": ("admitted", None),
        "kpi_facts:23": ("candidate", "semantic_legacy_unknown"),
        "kpi_facts:24": ("candidate", "no_semantic_admission"),
    }
    successor, predecessor = conn.execute(
        "SELECT s.supersedes_id, p.id FROM facts s JOIN facts p "
        "ON p.legacy_ref = 'financial_facts:10' WHERE s.legacy_ref = 'financial_facts:11'"
    ).fetchone()
    assert successor == predecessor
    excerpt, basis, kind = conn.execute(
        "SELECT excerpt, basis, kind FROM facts WHERE legacy_ref = 'kpi_facts:20'"
    ).fetchone()
    assert (excerpt, basis, kind) == ("We now serve 50 customers.", "management", "reported")
    assert conn.execute("SELECT kind FROM facts WHERE legacy_ref = 'kpi_facts:22'").fetchone() == (
        "derived",
    )
    statuses = dict(conn.execute("SELECT legacy_ref, bytes_status FROM documents"))
    assert statuses == {
        "documents:1": "copied",
        "documents:2": "hash_mismatch",
        "documents:3": "missing",
    }
    good = hashlib.sha256(b"hello").hexdigest()
    assert (blobs / good[:2] / good).read_bytes() == b"hello"
    assert report.invariant_gaps["dangling_source_document_ref"] == 1
    assert report.passages == {"rows": 1, "gaps": {"transcript_segment_without_document": 1}}
    speaker, text, locator = conn.execute(
        "SELECT speaker, text, locator_json FROM passages WHERE legacy_ref = 'transcript_segments:1'"
    ).fetchone()
    assert (speaker, text, json.loads(locator)["speaker_role"]) == (
        "CFO",
        "Revenue grew.",
        "executive",
    )
    assert report.portfolio["issuers"] == ["ACME"]
    assert report.portfolio["legacy_admitted"] == 5
    assert report.portfolio["admitted"] == 3
    assert report.portfolio["pass"] is False
    assert report.portfolio["unmapped_by_reason"] == {
        "missing_source_document": 1,
        "missing_unit": 1,
    }
    assert report.facts["kpi_facts"]["not_admitted_by_gate"] == {
        "no_semantic_admission": 1,
        "semantic_legacy_unknown": 1,
        "semantic_quarantined": 1,
    }
    conn.close()


def test_facts_are_append_only(tmp_path: Path, migrated_db: Callable[..., Path]) -> None:
    legacy = _legacy_db(tmp_path, migrated_db)
    run_import(legacy, tmp_path / "kernel.db")
    conn = sqlite3.connect(tmp_path / "kernel.db")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE facts SET value = 1 WHERE legacy_ref = 'financial_facts:11'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM facts WHERE legacy_ref = 'financial_facts:11'")
    conn.execute("UPDATE facts SET status = 'admitted' WHERE legacy_ref = 'financial_facts:12'")
    conn.close()


def test_store_refuses_existing_file_and_unknown_columns(tmp_path: Path) -> None:
    path = tmp_path / "k.db"
    store = KernelStore.create(path)
    with pytest.raises(KeyError, match="unknown columns"):
        store.insert_rows("issuers", [{"ticker": "X", "nope": 1}])
    store.close()
    with pytest.raises(FileExistsError):
        KernelStore.create(path)


def test_cli_writes_report_and_refuses_to_replace(
    tmp_path: Path, migrated_db: Callable[..., Path]
) -> None:
    legacy = _legacy_db(tmp_path, migrated_db)
    out, report = tmp_path / "k.db", tmp_path / "report.json"
    args = ["import", "--legacy-db", str(legacy), "--out", str(out), "--report", str(report)]
    assert main(args) == 0
    assert json.loads(report.read_text())["kernel"]["table_counts"]["facts"] == 10
    assert main(args) == 2
    assert main([*args, "--replace"]) == 0


def test_only_the_store_and_importer_run_sql() -> None:
    allowed = {"store.py", "legacy_import.py"}
    offenders = [
        path.name
        for path in KERNEL_SRC.glob("*.py")
        if path.name not in allowed and re.search(r"\.execute(many|script)?\(", path.read_text())
    ]
    assert offenders == []
