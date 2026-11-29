"""Build a fresh kernel database from a legacy portfolio database, read-only.

The import report is the P1 parity proof: every legacy fact row becomes exactly one
kernel fact, and every legacy-admitted fact that the kernel does not admit carries a
typed reason. Admission keeps the authority that the November cleanup established for
each family, and the importer does not reimplement it:

- Financial facts: the resolver's current selection (``canonical_fact_relation``).
  Rows that the resolver never captured stay candidates, because some of them repeat a
  selected key with a stale parser value.
- KPI facts: the current ``kpi_fact_semantic_contexts`` status from atomic admission,
  minus derived facts whose declared lineage fails the legacy derived-lineage check.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

from kernel.store import KernelStore

FactTable = Literal["financial_facts", "kpi_facts"]
FACT_TABLES: tuple[FactTable, ...] = ("financial_facts", "kpi_facts")
PORTFOLIO_THRESHOLD = 0.995

Row = Mapping[str, Any]


@dataclass(frozen=True)
class Verdict:
    status: str
    reason: str | None


def classify(
    *,
    superseded: bool,
    gate: str | None,
    kind: str,
    has_value: bool,
    unit: str | None,
    has_document: bool,
    has_inputs: bool,
    extractor: str | None,
) -> Verdict:
    """Map one legacy fact to a kernel status. The order of checks is the contract.

    ``gate`` is ``None`` when the fact passes its family's legacy admission, otherwise
    the reason it does not.
    """
    if superseded:
        return Verdict("superseded", None)
    if gate == "semantic_quarantined":
        return Verdict("rejected", gate)
    if gate is not None:
        return Verdict("candidate", gate)
    if not has_value:
        return Verdict("candidate", "missing_value")
    if not unit:
        return Verdict("candidate", "missing_unit")
    if kind == "derived" and not has_inputs:
        return Verdict("candidate", "missing_derivation_inputs")
    if kind != "derived" and not has_document:
        return Verdict("candidate", "missing_source_document")
    if not extractor:
        return Verdict("candidate", "missing_extractor")
    return Verdict("admitted", None)


@dataclass
class ImportReport:
    legacy: dict[str, Any] = field(default_factory=dict[str, Any])
    kernel: dict[str, Any] = field(default_factory=dict[str, Any])
    facts: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    invariant_gaps: Counter[str] = field(default_factory=Counter[str])
    documents: dict[str, Any] = field(default_factory=dict[str, Any])
    portfolio: dict[str, Any] = field(default_factory=dict[str, Any])
    parity: dict[str, dict[str, int]] = field(default_factory=dict[str, dict[str, int]])
    problems: list[str] = field(default_factory=list[str])
    elapsed_seconds: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "legacy": self.legacy,
            "kernel": self.kernel,
            "facts": self.facts,
            "invariant_gaps": dict(sorted(self.invariant_gaps.items())),
            "documents": self.documents,
            "portfolio": self.portfolio,
            "parity": self.parity,
            "problems": self.problems,
            "elapsed_seconds": round(self.elapsed_seconds, 1),
        }


def open_legacy_read_only(path: Path) -> sqlite3.Connection:
    from sqlite_runtime import SQLiteConnectionRole, connect_sqlite

    conn = connect_sqlite(path, role=SQLiteConnectionRole.READ_ONLY, schema_preflight=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = 1")
    return conn


def _exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _resolver_selected_ids(conn: sqlite3.Connection, table: FactTable) -> set[int]:
    from provenance.financial_fact_resolution import canonical_fact_relation

    relation = canonical_fact_relation(conn, table)
    sql = f"SELECT selected.id FROM {relation.sql} AS selected"  # nosec B608 -- fixed resolver relation
    return {int(row[0]) for row in conn.execute(sql)}


def _financial_gate(conn: sqlite3.Connection, superseded: set[int]) -> dict[int, str]:
    """Reasons for current financial facts outside the resolver's selection."""
    if not _exists(conn, "fact_observation_revisions"):
        return {}  # pre-cutover schema: the legacy reader uses every row
    selected = _resolver_selected_ids(conn, "financial_facts")
    captured = {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT fact_row_id FROM fact_observation_revisions "
            "WHERE fact_table = 'financial_facts'"
        )
    }
    rows = [
        (int(r[0]), (r[1], r[2], r[3], r[4]))
        for r in conn.execute(
            "SELECT id, ticker, line_item, period_end, fiscal_period_type FROM financial_facts"
        )
    ]
    selected_keys = {key for legacy_id, key in rows if legacy_id in selected}
    gate: dict[int, str] = {}
    for legacy_id, key in rows:
        if legacy_id in selected or legacy_id in superseded:
            continue
        if legacy_id in captured:
            gate[legacy_id] = "resolver_not_selected"
        elif key in selected_keys:
            gate[legacy_id] = "not_captured_duplicate"
        else:
            gate[legacy_id] = "not_captured"
    return gate


def _invalid_derived_kpi_ids(conn: sqlite3.Connection) -> set[int]:
    """Derived KPI facts whose declared lineage fails the legacy derived-source check.

    The legacy graph check is not applied: it walks observation links, and most
    admitted KPI facts never entered the observation plane.
    """
    from provenance import financial_fact_resolution as legacy_resolution
    from provenance.semantic_disposition import semantic_quarantine_available
    from sqlite_runtime import ensure_fact_capture_functions

    if not semantic_quarantine_available(conn) or not _exists(conn, "v_kpi_facts_resolved_current"):
        return set()  # pre-cutover schema: the legacy reader has no lineage check
    ensure_fact_capture_functions(conn)
    source_invalid = legacy_resolution._derived_source_quarantine_sql(  # pyright: ignore[reportPrivateUsage]
        "fact", as_known=False
    )
    sql = f"SELECT fact.id FROM kpi_facts AS fact WHERE {source_invalid}"  # nosec B608 -- fixed legacy predicate
    return {int(row[0]) for row in conn.execute(sql)}


def _kpi_gate(
    conn: sqlite3.Connection, superseded: set[int], contexts: Mapping[int, sqlite3.Row]
) -> dict[int, str]:
    """Reasons for current KPI facts outside last week's atomic semantic admission."""
    invalid_derived = _invalid_derived_kpi_ids(conn)
    gate: dict[int, str] = {}
    for (legacy_id,) in conn.execute("SELECT id FROM kpi_facts"):
        legacy_id = int(legacy_id)
        if legacy_id in superseded:
            continue
        context = contexts.get(legacy_id)
        status = str(context["status"]) if context is not None else None
        if status == "admitted":
            if legacy_id in invalid_derived:
                gate[legacy_id] = "derived_inputs_invalid"
        elif status == "quarantined":
            gate[legacy_id] = "semantic_quarantined"
        elif status == "legacy_unknown":
            gate[legacy_id] = "semantic_legacy_unknown"
        else:
            gate[legacy_id] = "no_semantic_admission"
    return gate


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- issuers


def _issuer_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    chosen: dict[str, dict[str, Any]] = {}
    if _exists(conn, "tracked_companies"):
        cols = _columns(conn, "tracked_companies")
        wanted = (
            "name",
            "list_type",
            "instrument_type",
            "filing_regime",
            "accounting_standard",
            "fiscal_year_end",
            "ir_url",
            "archived_at",
        )
        select = ", ".join(c if c in cols else f"NULL AS {c}" for c in wanted)
        # Prefer an active row; among equals, the newest.
        for row in conn.execute(
            f"SELECT ticker, {select} FROM tracked_companies "  # nosec B608 -- fixed columns
            "ORDER BY (archived_at IS NULL), id"
        ):
            ticker = _text(row["ticker"])
            if ticker:
                chosen[ticker.upper()] = {"ticker": ticker.upper(), **{c: row[c] for c in wanted}}
    for table in (*FACT_TABLES, "documents", "kpi_definitions"):
        if not _exists(conn, table):
            continue
        for (ticker,) in conn.execute(f'SELECT DISTINCT ticker FROM "{table}"'):  # nosec B608
            key = _text(ticker)
            if key and key.upper() not in chosen:
                chosen[key.upper()] = {"ticker": key.upper()} | {
                    c: None
                    for c in (
                        "name",
                        "list_type",
                        "instrument_type",
                        "filing_regime",
                        "accounting_standard",
                        "fiscal_year_end",
                        "ir_url",
                        "archived_at",
                    )
                }
    rows = sorted(chosen.values(), key=lambda r: r["ticker"])
    for index, row in enumerate(rows, start=1):
        row["id"] = index
    return rows


# ---------------------------------------------------------------- documents


def _resolve_source(file_path: str, source_root: Path) -> Path:
    if "\\" in file_path or (len(file_path) > 1 and file_path[1] == ":"):
        parts = PureWindowsPath(file_path).parts
        relative = Path(*parts[1:]) if PureWindowsPath(file_path).is_absolute() else Path(*parts)
        return source_root / relative
    candidate = Path(file_path)
    return candidate if candidate.is_absolute() else source_root / candidate


def _copy_blob(source: Path, sha256: str | None, blobs_dir: Path) -> tuple[str, str | None]:
    if not source.is_file():
        return "missing", None
    if not sha256:
        return "no_hash", None
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != sha256.lower():
        return "hash_mismatch", None
    target = blobs_dir / sha256[:2] / sha256.lower()
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".part")
        shutil.copyfile(source, tmp)
        tmp.replace(target)
    return "copied", str(target.relative_to(blobs_dir))


def _document_rows(
    conn: sqlite3.Connection,
    issuer_ids: Mapping[str, int],
    *,
    source_root: Path | None,
    blobs_dir: Path | None,
    bytes_status: Counter[str],
) -> Iterator[dict[str, Any]]:
    if not _exists(conn, "documents"):
        return
    for row in conn.execute("SELECT * FROM documents ORDER BY id"):
        file_path = _text(row["file_path"])
        status, blob_path = "not_attempted", None
        if source_root is not None and blobs_dir is not None and file_path:
            status, blob_path = _copy_blob(
                _resolve_source(file_path, source_root), _text(row["sha256"]), blobs_dir
            )
        bytes_status[status] += 1
        ticker = _text(row["ticker"])
        yield {
            "id": int(row["id"]),
            "issuer_id": issuer_ids.get(ticker.upper()) if ticker else None,
            "parent_id": row["parent_document_id"],
            "source": row["source_type"],
            "kind": row["doc_type"],
            "period_start": _text(row["period_start"]),
            "period_end": _text(row["period_end"]),
            "url": row["source_url"],
            "accession": row["accession_number"],
            "filed_at": row["filing_date"],
            "fetched_at": _text(row["fetched_at"]),
            "fetch_status": row["fetch_status"],
            "sha256": row["sha256"],
            "byte_size": row["raw_bytes_size"],
            "source_path": file_path,
            "blob_path": blob_path,
            "bytes_status": status,
            "quality_tier": row["source_quality_tier"],
            "legacy_ref": f"documents:{int(row['id'])}",
        }


# ---------------------------------------------------------------- metrics


def _metric_rows(conn: sqlite3.Connection, issuer_ids: Mapping[str, int]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if _exists(conn, "financial_facts"):
        for (line_item,) in conn.execute(
            "SELECT DISTINCT line_item FROM financial_facts ORDER BY line_item"
        ):
            label = _text(line_item) or "unknown"
            rows.append(
                {
                    "key": f"fin:{label}",
                    "issuer_id": None,
                    "family": "financial",
                    "label": label,
                    "unit": None,
                    "cadence": None,
                    "origin": "legacy_line_item",
                    "notes": None,
                    "legacy_ref": f"financial_facts.line_item:{label}",
                }
            )
    if _exists(conn, "kpi_definitions"):
        cols = _columns(conn, "kpi_definitions")
        cadence = "reporting_cadence" if "reporting_cadence" in cols else "NULL"
        origin = "definition_origin" if "definition_origin" in cols else "NULL"
        for row in conn.execute(
            f"SELECT id, ticker, name, unit, notes, {cadence} AS cadence, {origin} AS origin "  # nosec B608
            "FROM kpi_definitions ORDER BY id"
        ):
            ticker = _text(row["ticker"])
            rows.append(
                {
                    "key": f"kpi:{int(row['id'])}",
                    "issuer_id": issuer_ids.get(ticker.upper()) if ticker else None,
                    "family": "kpi",
                    "label": _text(row["name"]) or f"kpi {int(row['id'])}",
                    "unit": row["unit"],
                    "cadence": row["cadence"],
                    "origin": row["origin"],
                    "notes": row["notes"],
                    "legacy_ref": f"kpi_definitions:{int(row['id'])}",
                }
            )
    return rows


# ---------------------------------------------------------------- facts


def _latest_semantic_contexts(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    if not _exists(conn, "kpi_fact_semantic_contexts"):
        return {}
    return {
        int(row["kpi_fact_id"]): row
        for row in conn.execute(
            "SELECT * FROM kpi_fact_semantic_contexts AS context WHERE NOT EXISTS ("
            "SELECT 1 FROM kpi_fact_semantic_contexts AS successor "
            "WHERE successor.supersedes_context_id = context.id) ORDER BY context.id"
        )
    }


def _fact_query(conn: sqlite3.Connection, table: str) -> str:
    if _exists(conn, "fact_observation_revisions") and _exists(conn, "reported_observations"):
        return (
            "SELECT fact.*, rev.captured_at AS rev_captured_at, "
            "obs.method_version AS obs_method_version, obs.evidence_node_id AS obs_evidence_node_id, "
            "obs.period_start AS obs_period_start, obs.scale AS obs_scale, "
            "obs.dimensions_json AS obs_dimensions_json, obs.recorded_at AS obs_recorded_at "
            f"FROM {table} AS fact "  # nosec B608 -- table is one of FACT_TABLES
            "LEFT JOIN (SELECT fact_row_id, observation_id, captured_at, ROW_NUMBER() OVER ("
            "PARTITION BY fact_row_id ORDER BY fact_revision DESC) AS rn "
            f"FROM fact_observation_revisions WHERE fact_table = '{table}') AS rev "
            "ON rev.fact_row_id = fact.id AND rev.rn = 1 "
            "LEFT JOIN reported_observations AS obs ON obs.observation_id = rev.observation_id "
            "ORDER BY fact.id"
        )
    return (
        "SELECT fact.*, NULL AS rev_captured_at, NULL AS obs_method_version, "
        "NULL AS obs_evidence_node_id, NULL AS obs_period_start, NULL AS obs_scale, "
        "NULL AS obs_dimensions_json, NULL AS obs_recorded_at "
        f"FROM {table} AS fact ORDER BY fact.id"  # nosec B608 -- table is one of FACT_TABLES
    )


@dataclass
class _FactPlan:
    kernel_ids: dict[str, dict[int, int]]
    superseded: dict[str, set[int]]
    gate: dict[str, dict[int, str]]
    contexts: dict[int, sqlite3.Row]


def _plan_fact_ids(conn: sqlite3.Connection) -> _FactPlan:
    kernel_ids: dict[str, dict[int, int]] = {}
    superseded: dict[str, set[int]] = {}
    gate: dict[str, dict[int, str]] = {}
    contexts = _latest_semantic_contexts(conn)
    next_id = 1
    for table in FACT_TABLES:
        if not _exists(conn, table):
            kernel_ids[table], superseded[table], gate[table] = {}, set(), {}
            continue
        ids = [int(r[0]) for r in conn.execute(f"SELECT id FROM {table} ORDER BY id")]  # nosec B608
        kernel_ids[table] = {legacy: next_id + offset for offset, legacy in enumerate(ids)}
        next_id += len(ids)
        superseded[table] = {
            int(r[0])
            for r in conn.execute(
                f"SELECT DISTINCT supersedes_id FROM {table} WHERE supersedes_id IS NOT NULL"  # nosec B608
            )
        }
        gate[table] = (
            _financial_gate(conn, superseded[table])
            if table == "financial_facts"
            else _kpi_gate(conn, superseded[table], contexts)
        )
    return _FactPlan(kernel_ids, superseded, gate, contexts)


def _fact_rows(
    conn: sqlite3.Connection,
    table: str,
    plan: _FactPlan,
    issuer_ids: Mapping[str, int],
    document_ids: set[int],
    report: ImportReport,
) -> Iterator[dict[str, Any]]:
    contexts = plan.contexts if table == "kpi_facts" else {}
    verdicts: Counter[str] = Counter()
    by_issuer: dict[str, Counter[str]] = {}
    is_kpi = table == "kpi_facts"
    for row in conn.execute(_fact_query(conn, table)):
        keys = row.keys()
        legacy_id = int(row["id"])
        ticker = (_text(row["ticker"]) or "").upper()
        context = contexts.get(legacy_id)
        context_keys: set[str] = set(context.keys()) if context is not None else set()
        computed_from = _text(row["computed_from"]) if "computed_from" in keys else None
        formula_id = _text(row["formula_id"]) if "formula_id" in keys else None
        derived_by = "derived" in (_text(row["extracted_by"]) or "").lower()
        kind = "derived" if (computed_from or formula_id or derived_by) else "reported"
        value = _number(row["value"])
        text_value = None if value is not None else _text(row["value"])
        doc_ref = row["source_doc_id"]
        document_id = int(doc_ref) if doc_ref is not None else None
        has_document = document_id is not None and document_id in document_ids
        if doc_ref is not None and not has_document:
            report.invariant_gaps["dangling_source_document_ref"] += 1
        superseded = legacy_id in plan.superseded[table]
        gate = plan.gate[table].get(legacy_id)
        verdict = classify(
            superseded=superseded,
            gate=gate,
            kind=kind,
            has_value=value is not None or text_value is not None,
            unit=_text(row["unit"]),
            has_document=has_document,
            has_inputs=bool(computed_from),
            extractor=_text(row["extracted_by"]),
        )
        verdicts[f"{verdict.status}:{verdict.reason or '-'}"] += 1
        if gate is None and not superseded:
            by_issuer.setdefault(ticker, Counter())[
                "admitted" if verdict.status == "admitted" else f"unmapped:{verdict.reason}"
            ] += 1
        supersedes_legacy = row["supersedes_id"]
        supersedes_id = (
            plan.kernel_ids[table].get(int(supersedes_legacy))
            if supersedes_legacy is not None
            else None
        )
        if supersedes_legacy is not None and supersedes_id is None:
            report.invariant_gaps["dangling_supersedes_ref"] += 1
        basis = context["accounting_basis"] if context is not None else None
        scope = context["consolidation_scope"] if context is not None else None
        captured_at = _text(row["rev_captured_at"]) or _text(row["obs_recorded_at"])
        if verdict.status == "admitted":
            for name, present in (
                ("admitted_without_basis", basis),
                ("admitted_without_scope", scope),
                ("admitted_without_currency", row["currency"]),
                ("admitted_without_captured_at", captured_at),
                ("admitted_without_extractor_version", row["obs_method_version"]),
            ):
                if present in (None, ""):
                    report.invariant_gaps[name] += 1
        metric_key = (
            f"kpi:{int(row['kpi_definition_id'])}"
            if is_kpi
            else f"fin:{_text(row['line_item']) or 'unknown'}"
        )
        yield {
            "id": plan.kernel_ids[table][legacy_id],
            "issuer_id": issuer_ids[ticker],
            "metric_key": metric_key,
            "metric_def_version": (
                _text(context["kpi_definition_revision_id"])
                if context is not None and "kpi_definition_revision_id" in context_keys
                else (
                    _text(row["line_item_concept_id"]) if "line_item_concept_id" in keys else None
                )
            ),
            "period_start": _text(context["reported_period_start"])
            if context is not None
            and "reported_period_start" in context_keys
            and context["reported_period_start"]
            else _text(row["obs_period_start"]),
            "period_end": _text(row["period_end"]),
            "period_type": row["fiscal_period_type"],
            "dims_json": (context["dimensions_json"] if context is not None else None)
            or row["obs_dimensions_json"],
            "value": value,
            "text_value": text_value,
            "unit": row["unit"],
            "currency": row["currency"],
            "scale": (context["unit_scale"] if context is not None else None) or row["obs_scale"],
            "basis": basis,
            "scope": scope,
            "raw_label": context["metric_name_as_reported"] if context is not None else None,
            "raw_value_text": context["source_value_text"] if context is not None else None,
            "excerpt": row["source_excerpt"] if "source_excerpt" in keys else None,
            "speaker": None,
            "kind": kind,
            "formula_id": (
                f"{formula_id}@{row['formula_version']}"
                if formula_id and "formula_version" in keys and row["formula_version"]
                else formula_id
            ),
            "inputs_json": computed_from,
            "document_id": document_id if has_document else None,
            "passage_id": None,
            "evidence_ref": row["obs_evidence_node_id"],
            "locator_json": row["locator"],
            "extractor": row["extracted_by"],
            "extractor_version": row["obs_method_version"],
            "confidence": row["confidence"],
            "captured_at": captured_at,
            "status": verdict.status,
            "reason_code": verdict.reason,
            "supersedes_id": supersedes_id,
            "legacy_ref": f"{table}:{legacy_id}",
        }
    report.facts[table] = {
        "legacy_rows": len(plan.kernel_ids[table]),
        "legacy_admitted": len(plan.kernel_ids[table])
        - len(plan.superseded[table])
        - len(plan.gate[table]),
        "not_admitted_by_gate": dict(sorted(Counter(plan.gate[table].values()).items())),
        "by_status_reason": dict(sorted(verdicts.items())),
    }
    report.facts.setdefault("_by_issuer", {})
    for ticker, counts in by_issuer.items():
        merged: Counter[str] = Counter()
        previous: dict[str, int] = report.facts["_by_issuer"].get(ticker, {})
        merged.update(previous)
        merged.update(counts)
        report.facts["_by_issuer"][ticker] = dict(merged)


def _decision_rows(
    conn: sqlite3.Connection, issuer_ids: Mapping[str, int]
) -> Iterator[dict[str, Any]]:
    if not _exists(conn, "fact_overrides"):
        return
    for row in conn.execute("SELECT * FROM fact_overrides ORDER BY id"):
        ticker = (_text(row["ticker"]) or "").upper()
        kind = _text(row["fact_kind"]) or "fact"
        yield {
            "id": int(row["id"]),
            "issuer_id": issuer_ids.get(ticker),
            "metric_key": f"{kind}:{_text(row['fact_key'])}",
            "period_end": _text(row["period_end"]),
            "period_type": row["fiscal_period_type"],
            "action": _text(row["action"]) or "unknown",
            "value": _number(row["value"]),
            "unit": row["unit"],
            "rationale": row["rationale"],
            "status": row["status"],
            "decided_by": row["created_by"],
            "decided_at": row["created_at"],
            "retired_at": row["retired_at"],
            "payload_json": json.dumps(dict(row), sort_keys=True, default=str),
            "legacy_ref": f"fact_overrides:{int(row['id'])}",
        }


# ---------------------------------------------------------------- entrypoint


def _portfolio_summary(report: ImportReport, portfolio: list[str]) -> dict[str, Any]:
    by_issuer: dict[str, dict[str, int]] = report.facts.get("_by_issuer", {})
    legacy_admitted = admitted = 0
    unmapped: Counter[str] = Counter()
    for ticker in portfolio:
        counts = by_issuer.get(ticker, {})
        for key, count in counts.items():
            legacy_admitted += count
            if key == "admitted":
                admitted += count
            else:
                unmapped[key.removeprefix("unmapped:")] += count
    share = admitted / legacy_admitted if legacy_admitted else 0.0
    return {
        "issuers": portfolio,
        "legacy_admitted": legacy_admitted,
        "admitted": admitted,
        "mapped_share": round(share, 5),
        "threshold": PORTFOLIO_THRESHOLD,
        "pass": legacy_admitted > 0 and share >= PORTFOLIO_THRESHOLD,
        "unmapped_by_reason": dict(sorted(unmapped.items())),
    }


_PARITY_FIELDS = (
    "value_diff",
    "period_diff",
    "unit_diff",
    "currency_diff",
    "metric_diff",
    "document_diff",
    "locator_diff",
)


def _admitted_parity(kernel: sqlite3.Connection, legacy_path: Path) -> dict[str, dict[str, int]]:
    """Compare every admitted kernel fact with its legacy row, field by field."""
    kernel.execute("ATTACH DATABASE ? AS legacy", (f"{legacy_path.resolve().as_uri()}?mode=ro",))
    try:
        result: dict[str, dict[str, int]] = {}
        for table, metric in (
            ("financial_facts", "'fin:' || legacy_row.line_item"),
            ("kpi_facts", "'kpi:' || legacy_row.kpi_definition_id"),
        ):
            if (
                kernel.execute(
                    "SELECT 1 FROM legacy.sqlite_master WHERE name = ?", (table,)
                ).fetchone()
                is None
            ):
                continue
            row = kernel.execute(
                "SELECT COUNT(*), "
                "COALESCE(SUM(fact.value IS NOT CAST(legacy_row.value AS REAL) "
                "AND NOT (fact.value IS NULL AND fact.text_value = legacy_row.value)), 0), "
                "COALESCE(SUM(fact.period_end IS NOT legacy_row.period_end), 0), "
                "COALESCE(SUM(fact.unit IS NOT legacy_row.unit), 0), "
                "COALESCE(SUM(fact.currency IS NOT legacy_row.currency), 0), "
                f"COALESCE(SUM(fact.metric_key IS NOT {metric}), 0), "
                "COALESCE(SUM(fact.document_id IS NOT legacy_row.source_doc_id), 0), "
                "COALESCE(SUM(fact.locator_json IS NOT legacy_row.locator), 0) "
                f"FROM facts AS fact CROSS JOIN legacy.{table} AS legacy_row "  # nosec B608
                f"ON legacy_row.id = CAST(substr(fact.legacy_ref, {len(table) + 2}) AS INTEGER) "
                f"WHERE fact.legacy_ref LIKE '{table}:%' AND fact.status = 'admitted'"
            ).fetchone()
            result[table] = {"rows": int(row[0])} | {
                name: int(value) for name, value in zip(_PARITY_FIELDS, row[1:], strict=True)
            }
        return result
    finally:
        kernel.execute("DETACH DATABASE legacy")


def run_import(
    legacy_path: Path,
    out_path: Path,
    *,
    portfolio_list_type: str = "portfolio",
    source_root: Path | None = None,
    blobs_dir: Path | None = None,
) -> ImportReport:
    """Build ``out_path`` from ``legacy_path``. Fails closed if any fact is unaccounted."""
    started = time.monotonic()
    report = ImportReport()
    building = out_path.with_name(out_path.name + ".building")
    building.unlink(missing_ok=True)
    legacy = open_legacy_read_only(legacy_path)
    store = KernelStore.create(building)
    try:
        version = (
            legacy.execute("SELECT version_num FROM alembic_version").fetchone()
            if _exists(legacy, "alembic_version")
            else None
        )
        report.legacy = {
            "path": str(legacy_path),
            "bytes": legacy_path.stat().st_size,
            "alembic_version": version[0] if version else None,
        }
        store.begin()
        issuers = _issuer_rows(legacy)
        store.insert_rows("issuers", issuers)
        issuer_ids = {row["ticker"]: int(row["id"]) for row in issuers}
        bytes_status: Counter[str] = Counter()
        store.insert_rows(
            "documents",
            _document_rows(
                legacy,
                issuer_ids,
                source_root=source_root,
                blobs_dir=blobs_dir,
                bytes_status=bytes_status,
            ),
        )
        document_ids: set[int] = (
            {int(r[0]) for r in legacy.execute("SELECT id FROM documents")}
            if _exists(legacy, "documents")
            else set()
        )
        report.documents = {"rows": len(document_ids), "bytes_status": dict(bytes_status)}
        metrics = _metric_rows(legacy, issuer_ids)
        known: set[str] = {str(row["key"]) for row in metrics}
        if _exists(legacy, "kpi_facts"):
            for (definition_id,) in legacy.execute(
                "SELECT DISTINCT kpi_definition_id FROM kpi_facts ORDER BY 1"
            ):
                key = f"kpi:{int(definition_id)}"
                if key not in known:
                    report.invariant_gaps["fact_without_metric_definition"] += 1
                    metrics.append(
                        {
                            "key": key,
                            "issuer_id": None,
                            "family": "kpi",
                            "label": key,
                            "unit": None,
                            "cadence": None,
                            "origin": "orphan_fact_reference",
                            "notes": None,
                            "legacy_ref": None,
                        }
                    )
        store.insert_rows("metrics", metrics)
        plan = _plan_fact_ids(legacy)
        for table in FACT_TABLES:
            if _exists(legacy, table):
                store.insert_rows(
                    "facts", _fact_rows(legacy, table, plan, issuer_ids, document_ids, report)
                )
        store.insert_rows("fact_decisions", _decision_rows(legacy, issuer_ids))
        store.commit()
        counts = store.table_counts()
        expected = sum(len(ids) for ids in plan.kernel_ids.values())
        if counts["facts"] != expected:
            report.problems.append(
                f"fact accounting: legacy rows {expected}, kernel rows {counts['facts']}"
            )
        report.problems += store.check()
        report.parity = _admitted_parity(store.conn, legacy_path)
        for table, diffs in report.parity.items():
            for name, count in diffs.items():
                if name != "rows" and count:
                    report.problems.append(f"parity {table}.{name}: {count} admitted rows differ")
        portfolio: list[str] = sorted(
            str(row["ticker"]) for row in issuers if row.get("list_type") == portfolio_list_type
        )
        report.portfolio = _portfolio_summary(report, portfolio)
        report.kernel = {
            "path": str(out_path),
            "table_counts": counts,
            "facts_by_status": store.facts_by_status(),
        }
    except BaseException:
        store.close()
        legacy.close()
        building.unlink(missing_ok=True)
        raise
    store.close()
    legacy.close()
    if report.problems:
        building.unlink(missing_ok=True)
        report.kernel["path"] = None
    else:
        building.replace(out_path)
        report.kernel["bytes"] = out_path.stat().st_size
    report.elapsed_seconds = time.monotonic() - started
    return report
