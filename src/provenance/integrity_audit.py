"""Read-only, schema-adaptive integrity checks for investor-grade evidence.

The auditor is deliberately separate from repair and ingestion paths: it
reports deterministic, bounded findings but never writes to the database or
its evidence storage.  It can therefore run before a migration, backfill, or
index build without risking the chain it is meant to inspect.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, cast
from urllib.parse import unquote, urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

from filings.inline_xbrl_processor import (
    FILING_XBRL_PROTOCOL_SQL,
    ProcessorBundleManifest,
    verify_raw_normalized_unit_semantics,
)
from provenance.canonical_fact_resolution import CanonicalFactResolutionEngine
from provenance.document_processing_evidence import (
    verify_document_processing_evidence,
)
from provenance.evidence_node_store import (
    EvidenceArchiveError,
    ExternalArchiveReceipt,
    resolve_state_root_for_connection,
    validate_archive_relpath,
    verify_archive_receipt,
)
from provenance.filing_xbrl_extraction_ledger import (
    FilingXbrlExtractionDispositionRecord,
    FilingXbrlExtractionDispositionSeal,
)
from provenance.financial_fact_resolution import (
    HistoricalFactAuthorityUnavailableError,
    diagnose_fact_compatibility_drift_as_known,
)
from provenance.metric_ontology import MetricOntology
from provenance.population_completeness import PopulationTemporalScope
from provenance.research_snapshot import (
    verify_processing_snapshot,
    verify_research_snapshot,
)
from provenance.source_fact_publication import (
    canonical_json as publication_canonical_json,
)
from provenance.source_fact_publication import (
    digest_text as publication_digest_text,
)
from provenance.source_fact_publication import verify_source_fact_publication
from provenance.source_fact_stream import (
    publication_event_for_publication,
    verify_resolution_snapshot_watermark,
)
from runtime.deterministic import canonical_json
from search.canonical_fact_projection import verify_canonical_projection_generation


class Severity(StrEnum):
    ADVISORY = "advisory"
    WARNING = "warning"
    BLOCKER = "blocker"


class RemediationClass(StrEnum):
    REPAIRABLE = "repairable"
    BACKFILL = "backfill"
    REINGEST = "reingest"
    MANUAL = "manual"
    HARD_STOP = "hard-stop"


class AuditOptions(BaseModel):
    """Bounded audit configuration; byte verification is explicitly opt-in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sample_limit: int = Field(default=20, ge=1, le=500)
    deep_sqlite_checks: bool = True
    verify_bytes: bool = False
    repo_root: Path | None = None
    state_root: Path | None = None
    content_roots: tuple[Path, ...] = ()
    max_verify_bytes: int = Field(default=100 * 1024 * 1024, ge=0)
    fact_drift_effective_at: datetime | None = None
    fact_drift_known_at: datetime | None = None
    fact_drift_only: bool = False

    @model_validator(mode="after")
    def _require_root_for_byte_verification(self) -> AuditOptions:
        if (
            self.verify_bytes
            and self.repo_root is None
            and self.state_root is None
            and not self.content_roots
        ):
            raise ValueError(
                "repo_root, state_root, or at least one content_root is required when verify_bytes is enabled"
            )
        if (self.fact_drift_effective_at is None) != (self.fact_drift_known_at is None):
            raise ValueError("fact compatibility drift requires both temporal cutoffs")
        if self.fact_drift_only and self.fact_drift_known_at is None:
            raise ValueError("fact-drift-only audit requires temporal cutoffs")
        if self.fact_drift_effective_at is not None and (
            self.fact_drift_effective_at.tzinfo is None
            or self.fact_drift_known_at is None
            or self.fact_drift_known_at.tzinfo is None
        ):
            raise ValueError("fact compatibility drift cutoffs must be timezone-aware")
        return self


class IntegrityFinding(BaseModel):
    """One stable, bounded finding suitable for CI and analyst review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(pattern=r"^[A-Z0-9_]+$")
    severity: Severity
    remediation: RemediationClass
    count: int = Field(ge=0)
    query_context: str
    samples: tuple[str, ...]


class FactCompatibilityAuditTable(BaseModel):
    """Value-free status for one requested compatibility table."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fact_table: Literal["financial_facts", "kpi_facts"]
    status: Literal["complete", "unavailable"]
    scanned_count: int | None
    selected_count: int | None
    drift_count: int | None
    sample_complete: bool | None


class FactCompatibilityAuditScope(BaseModel):
    """Exact cutoffs and coverage retained even when no drift is found."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["drift_only", "full"]
    effective_at: datetime
    known_at: datetime
    sample_limit: int
    tables: tuple[FactCompatibilityAuditTable, ...]


class IntegrityAuditSummary(BaseModel):
    """Closed stdout contract for the command-line entrypoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = "evidence-integrity-audit/v1"
    generated_at: datetime
    findings: tuple[IntegrityFinding, ...]
    has_blockers: bool
    tables_present: tuple[str, ...]
    fact_drift_scope: FactCompatibilityAuditScope | None = None


class CutoverAuditOptions(BaseModel):
    """One immutable dual-clock scope and bounded materialization budget."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    knowledge_cutoff: datetime
    observed_through: datetime
    sample_limit: int = Field(default=20, ge=1, le=500)
    fetch_size: int = Field(default=250, ge=1, le=1_000)

    @model_validator(mode="before")
    @classmethod
    def _legacy_single_clock(cls, value: object) -> object:
        if isinstance(value, dict) and "cutoff_at" in value:
            migrated = dict(cast(dict[str, object], value))
            cutoff = migrated.pop("cutoff_at")
            migrated.setdefault("knowledge_cutoff", cutoff)
            migrated.setdefault("observed_through", cutoff)
            return migrated
        return cast(object, value)

    @model_validator(mode="after")
    def _require_timezone(self) -> CutoverAuditOptions:
        PopulationTemporalScope(
            knowledge_cutoff=self.knowledge_cutoff,
            observed_through=self.observed_through,
        )
        return self

    @property
    def temporal_scope(self) -> PopulationTemporalScope:
        return PopulationTemporalScope(
            knowledge_cutoff=self.knowledge_cutoff,
            observed_through=self.observed_through,
        )

    @property
    def cutoff_at(self) -> datetime:
        """Compatibility name for verifier APIs whose cutoff is the K clock."""

        return self.knowledge_cutoff


class CutoverGateCoverage(BaseModel):
    """Exact row coverage for one cutoff-pinned verifier gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate: str = Field(pattern=r"^[a-z0-9_]+$")
    eligible_count: int = Field(ge=0)
    verified_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _reconcile(self) -> CutoverGateCoverage:
        if self.verified_count + self.failed_count != self.eligible_count:
            raise ValueError("cutover gate coverage counts do not reconcile")
        return self


class CutoverGateCandidateCommitment(BaseModel):
    """Exact ordered candidate-set commitment for one governed gate query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate: str = Field(pattern=r"^[a-z0-9_]+$")
    selection_policy_id: str = Field(min_length=1, max_length=256)
    row_count: int = Field(ge=0)
    rows_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CutoverReadinessSummary(BaseModel):
    """Closed output contract for the operational cutover readiness command."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = "data-cutover-readiness-audit/v1"
    knowledge_cutoff: datetime
    observed_through: datetime
    generated_at: datetime
    coverage: tuple[CutoverGateCoverage, ...]
    candidate_commitments: tuple[CutoverGateCandidateCommitment, ...]
    findings: tuple[IntegrityFinding, ...]
    has_blockers: bool
    tables_present: tuple[str, ...]

    @property
    def temporal_scope(self) -> PopulationTemporalScope:
        return PopulationTemporalScope(
            knowledge_cutoff=self.knowledge_cutoff,
            observed_through=self.observed_through,
        )

    @property
    def cutoff_at(self) -> datetime:
        return self.knowledge_cutoff


class CutoverGateQuerySpec(BaseModel):
    """Closed, versioned selector for one gate's dual-clock candidate universe."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate: str = Field(pattern=r"^[a-z0-9_]+$")
    selection_policy_id: str = Field(min_length=1, max_length=256)
    query: str
    key_column: str = Field(pattern=r"^[a-z0-9_]+$")

    @model_validator(mode="after")
    def _explicit_scope(self) -> CutoverGateQuerySpec:
        normalized = " ".join(self.query.strip().split()).upper()
        if not normalized.startswith("SELECT "):
            raise ValueError("cutover gate query must be an explicit SELECT")
        if " ORDER BY " not in f" {normalized} ":
            raise ValueError("cutover gate query must declare deterministic ordering")
        if ":KNOWLEDGE_CUTOFF" not in normalized or ":OBSERVED_THROUGH" not in normalized:
            raise ValueError("cutover gate query must explicitly bind both temporal clocks")
        return self


_EVIDENCE_TABLES = (
    "evidence_content_blobs",
    "evidence_source_observations",
    "evidence_document_versions",
    "evidence_extraction_runs",
    "evidence_nodes",
)
_RESOLUTION_TABLES = (
    "reported_observations",
    "observation_resolution_revisions",
    "observation_resolution_candidates",
)
_REPLICA_TABLES = (
    "evidence_blob_location_observations",
    "evidence_document_observation_links",
)
_SOURCE_COVERAGE_TABLES = (
    "source_inventory_snapshots",
    "expected_documents",
    "source_coverage_assessments",
)


_EXPECTATION_LIFECYCLE_TABLES = ("expected_document_lifecycle_revisions",)
_FACT_RESOLUTION_CUTOVER_TABLES = (
    "fact_observation_revisions",
    "fact_resolution_outcomes",
)
_FACT_MATCH_PROOF_TABLES = (
    "legacy_fact_evidence_match_revisions",
    "fact_observation_match_proofs",
)
_FACT_CURRENT_CANDIDATE_SET_INCOMPLETE_QUERY = (
    "WITH current_links AS MATERIALIZED ("
    "SELECT link.logical_key, link.observation_id "
    "FROM fact_observation_revisions AS link "
    "WHERE NOT EXISTS (SELECT 1 FROM fact_observation_revisions AS newer "
    "WHERE newer.fact_table = link.fact_table "
    "AND newer.fact_row_id = link.fact_row_id "
    "AND newer.fact_revision > link.fact_revision)"
    "), current_members AS MATERIALIZED ("
    "SELECT resolution.logical_key, member.observation_id "
    "FROM observation_resolution_revisions AS resolution "
    "JOIN fact_resolution_outcomes AS outcome "
    "ON outcome.resolution_id = resolution.resolution_id "
    "JOIN observation_resolution_candidates AS member "
    "ON member.resolution_id = resolution.resolution_id "
    "WHERE NOT EXISTS (SELECT 1 FROM observation_resolution_revisions AS newer "
    "WHERE newer.logical_key = resolution.logical_key "
    "AND newer.revision > resolution.revision)"
    "), missing_members AS ("
    "SELECT logical_key, observation_id FROM current_links "
    "EXCEPT SELECT logical_key, observation_id FROM current_members"
    "), extra_members AS ("
    "SELECT logical_key, observation_id FROM current_members "
    "EXCEPT SELECT logical_key, observation_id FROM current_links"
    ") SELECT logical_key FROM missing_members "
    "UNION SELECT logical_key FROM extra_members ORDER BY logical_key"
)
FACT_CURRENT_CANDIDATE_SET_INCOMPLETE_QUERY = _FACT_CURRENT_CANDIDATE_SET_INCOMPLETE_QUERY
_ISSUER_REGISTRY_TABLES = (
    "issuer_entities",
    "issuer_profile_revisions",
    "issuer_identifier_assertions",
    "issuer_identifier_resolution_outcomes",
    "securities",
    "security_listing_assertions",
    "security_listing_resolution_outcomes",
    "issuer_authority_surface_revisions",
    "issuer_reporting_scope_revisions",
    "legacy_issuer_binding_revisions",
)
_REPORTING_IDENTITY_TABLES = (
    "reporting_entities",
    "reporting_entity_identifier_assertions",
    "reporting_entity_identifier_resolution_outcomes",
    "security_identifier_assertions",
    "security_identifier_resolution_outcomes",
    "security_reporting_entity_revisions",
    "source_obligation_revisions",
)
_SUBJECT_BINDING_TABLES = ("recorded_subject_binding_revisions",)
_FACT_PLANE_V2_TABLES = (
    "fact_cells_v2",
    "fact_observations_v2",
    "fact_observation_relations_v2",
    "fact_resolution_candidates_v2",
    "fact_resolution_revisions_v2",
    "fact_derivation_input_edges_v2",
    "fact_derivation_seals_v2",
)
_FACT_PLANE_V2_HARDENING_TABLES = (
    "fact_dimensions_normalized_v2",
    "fact_cell_identity_seals_v2",
    "fact_reported_observation_anchors_v2",
    "fact_observation_payload_commitments_v2",
    "fact_derivation_basis_commitments_v2",
    "fact_extraction_run_completeness_seals_v2",
)
_FACT_PLANE_V2_VIEWS = (
    "v_fact_resolutions_current_v2",
    "v_fact_cells_resolved_current_v2",
    "v_fact_observations_as_reported_v2",
)
_FACT_PLANE_V2_HARDENING_VIEWS = (
    "v_fact_cells_hardened_v2",
    "v_fact_reported_anchors_selected_v2",
    "v_fact_observations_committed_v2",
    "v_fact_extraction_runs_complete_v2",
)
_FACT_PLANE_V2_INDEXES = (
    "ix_fact_cells_v2_entity_period",
    "ix_fact_cells_v2_security_period",
    "ix_fact_observations_v2_as_known",
    "ix_fact_observations_v2_document",
    "ix_fact_observation_relations_v2_subject",
    "ix_fact_observation_relations_v2_object",
    "ix_fact_resolution_candidates_v2_set",
    "ix_fact_resolution_revisions_v2_current",
    "ix_fact_resolution_revisions_v2_as_known",
    "ix_fact_derivation_edges_v2_output",
    "ix_fact_derivation_edges_v2_input",
)
_FACT_PLANE_V2_GUARD_TRIGGERS = (
    "trg_fact_cells_v2_security_scope",
    "trg_fact_cells_v2_security_relationship",
    "trg_fact_observations_v2_revision_parent",
    "trg_fact_observations_v2_match_scope",
    "trg_fact_observation_relations_v2_scope",
    "trg_fact_resolution_candidates_v2_scope",
    "trg_fact_resolution_candidates_v2_finalized",
    "trg_fact_resolution_revisions_v2_first",
    "trg_fact_resolution_revisions_v2_parent",
    "trg_fact_resolution_revisions_v2_candidates",
    "trg_fact_resolution_revisions_v2_selected",
    "trg_fact_resolution_revisions_v2_derived_seals",
    "trg_fact_derivation_edges_v2_output",
    "trg_fact_derivation_edges_v2_resolution",
    "trg_fact_derivation_edges_v2_sealed",
    "trg_fact_derivation_seals_v2_validate",
)
_FACT_PLANE_V2_HARDENING_GUARD_TRIGGERS = (
    "trg_fact_observations_v2_evidence_chain_hardened",
    "trg_fact_dimensions_normalized_v2_typed_digest",
    "trg_fact_cell_identity_seals_v2_complete",
    "trg_fact_reported_anchors_v2_exact",
    "trg_fact_observation_payload_commitments_v2_exact",
    "trg_fact_resolution_candidates_v2_payload_commitment",
    "trg_fact_derivation_basis_v2_exact",
    "trg_fact_extraction_seals_v2_complete",
    "trg_evidence_nodes_fact_extraction_sealed_v2",
    "trg_fact_reported_anchors_extraction_sealed_v2",
)
_CUTOVER_GATE_TABLES: dict[str, tuple[str, ...]] = {
    "source_fact_publications": (
        "source_fact_publications",
        "source_fact_publication_members",
        "source_fact_publication_seals",
    ),
    "source_fact_publication_stream": (
        "source_fact_publications",
        "source_fact_publication_stream",
    ),
    "filing_xbrl_dispositions": (
        "filing_xbrl_extraction_dispositions",
        "filing_xbrl_extraction_disposition_seals",
        "source_fact_publications",
        "source_fact_publication_members",
        "source_fact_publication_seals",
    ),
    "ontology_snapshots": (
        "ontology_snapshot_headers",
        "ontology_snapshot_members",
        "ontology_snapshot_seals",
        "fact_cell_canonical_binding_revisions",
    ),
    "canonical_resolution_snapshots": (
        "canonical_fact_resolution_snapshot_seals",
        "canonical_fact_resolution_snapshot_members",
        "canonical_fact_resolution_snapshot_scope_headers",
        "canonical_fact_resolution_snapshot_scope_members",
        "canonical_fact_resolution_snapshot_scope_seals",
        "canonical_fact_resolution_snapshot_watermarks",
    ),
    "canonical_projection_generations": (
        "canonical_fact_projection_generations",
        "canonical_fact_projection_entries",
        "canonical_fact_projection_batches",
        "canonical_fact_projection_buckets",
        "canonical_fact_projection_seals",
        "canonical_fact_projection_scope_bindings",
    ),
    "document_processing_evidence": (
        "document_processing_evidence_headers",
        "document_processing_evidence_members",
        "document_processing_evidence_seals",
    ),
    "document_processing_snapshots": (
        "document_processing_snapshot_headers",
        "document_processing_snapshot_members",
        "document_processing_snapshot_seals",
        "document_processing_disposition_headers",
        "document_processing_disposition_members",
        "document_processing_disposition_seals",
    ),
    "research_snapshots": (
        "research_snapshot_headers",
        "research_snapshot_members",
        "research_snapshot_seals",
    ),
}
_JSON_OBJECT_ADAPTER: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_OBJECT_LIST_ADAPTER: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(
    list[dict[str, JsonValue]]
)


def exit_code(*, has_blockers: bool, strict: bool) -> int:
    """Return the stable CLI status without treating advisory drift as failure."""
    return 2 if strict and has_blockers else 0


def audit_connection(conn: sqlite3.Connection, options: AuditOptions) -> IntegrityAuditSummary:
    """Inspect a SQLite connection without issuing any mutating statement."""
    tables = _table_names(conn)
    findings: list[IntegrityFinding] = []
    if options.fact_drift_only:
        fact_drift_scope = _audit_fact_compatibility_drift(conn, tables, findings, options)
        return IntegrityAuditSummary(
            generated_at=datetime.now(UTC),
            findings=tuple(findings),
            has_blockers=bool(findings),
            tables_present=tuple(sorted(tables)),
            fact_drift_scope=fact_drift_scope,
        )
    if options.deep_sqlite_checks:
        _audit_sqlite_pragmas(conn, findings, options)
    _audit_document_parents(conn, tables, findings, options)
    _audit_lifecycle(conn, tables, findings, options)
    _audit_evidence_ledger(conn, tables, findings, options)
    _audit_evidence_replica_links(conn, tables, findings, options)
    _audit_observation_resolution(conn, tables, findings, options)
    _audit_fact_resolution_cutover(conn, tables, findings, options)
    fact_drift_scope = None
    if options.fact_drift_known_at is not None and options.fact_drift_effective_at is not None:
        fact_drift_scope = _audit_fact_compatibility_drift(conn, tables, findings, options)
    _audit_fact_match_proofs(conn, tables, findings, options)
    _audit_filing_xbrl_processor_closure(conn, tables, findings, options)
    _audit_issuer_registry(conn, tables, findings, options)
    _audit_reporting_identity(conn, tables, findings, options)
    _audit_evidence_subject_bindings(conn, tables, findings, options)
    _audit_source_coverage(conn, tables, findings, options)
    _audit_expectation_lifecycle(conn, tables, findings, options)
    if options.verify_bytes:
        _audit_blob_bytes(conn, tables, findings, options)
    findings.sort(key=lambda item: (item.severity.value, item.code))
    return IntegrityAuditSummary(
        generated_at=datetime.now(UTC),
        findings=tuple(findings),
        has_blockers=any(finding.severity is Severity.BLOCKER for finding in findings),
        tables_present=tuple(sorted(tables)),
        fact_drift_scope=fact_drift_scope,
    )


class FilingXbrlRunVerificationLimits(BaseModel):
    """Reject oversized complete populations before any retained replay."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_members: int = Field(strict=True, default=512, ge=1, le=512)
    raw_facts: int = Field(strict=True, default=8192, ge=0, le=8192)
    footnotes: int = Field(strict=True, default=8192, ge=0, le=8192)
    nodes: int = Field(strict=True, default=8192, ge=0, le=8192)
    dispositions: int = Field(strict=True, default=8192, ge=0, le=8192)
    total_rows: int = Field(strict=True, default=81920, ge=1, le=81920)
    individual_row_bytes: int = Field(strict=True, default=1048576, ge=1, le=1048576)
    total_text_bytes: int = Field(strict=True, default=33554432, ge=1, le=33554432)


class FilingXbrlRunVerificationReceipt(BaseModel):
    """Raw integrity and source-unit replay; not publication or semantic admission."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["filing-xbrl-run-verification/v1"] = "filing-xbrl-run-verification/v1"
    extraction_run_id: str
    document_version_id: str
    processor_artifact_id: str
    input_member_count: int
    raw_fact_count: int
    footnote_count: int
    node_count: int
    disposition_count: int
    normalized_fact_count: int
    unit_semantics: Literal["verified_v2", "not_proven_legacy_v1"]


def verify_filing_xbrl_run(
    conn: sqlite3.Connection,
    *,
    extraction_run_id: str,
    limits: FilingXbrlRunVerificationLimits | None = None,
) -> FilingXbrlRunVerificationReceipt:
    """Read every selected commitment in one caller-owned transaction, with no writes.

    The global auditor and this entrypoint share the raw acceptance owner. Unit
    replay shares the processor's exact rule. Historical v1 remains readable but
    cannot receive a current unit-semantics claim. Publication, financial role,
    canonical admission and reader qualification remain separate verifiers.
    """
    if type(extraction_run_id) is not str or not extraction_run_id or len(extraction_run_id) > 128:
        raise ValueError("filing-XBRL replay requires an exact run ID")
    if not conn.in_transaction:
        raise ValueError("filing-XBRL replay requires one read transaction")
    budget = limits or FilingXbrlRunVerificationLimits()
    tables = _table_names(conn)
    required = {
        "filing_xbrl_processor_artifacts",
        "filing_xbrl_extraction_input_members",
        "filing_xbrl_extraction_input_seals",
        "filing_xbrl_raw_fact_commitments",
        "filing_xbrl_footnote_commitments",
        "filing_xbrl_extraction_dispositions",
        "filing_xbrl_extraction_disposition_seals",
        "evidence_extraction_runs",
        "evidence_nodes",
        "evidence_content_blobs",
        "evidence_document_versions",
        "evidence_source_observations",
        "issuer_identifier_assertions",
        "issuer_identifier_resolution_outcomes",
    }
    if missing := required - tables:
        raise ValueError(
            "filing-XBRL replay required schema is missing: " + ", ".join(sorted(missing))
        )
    # The referenced artifact selector stays bound to this run; no newest fallback.
    artifact_selector = (
        "processor_artifact_id IN (SELECT processor_artifact_id "
        "FROM filing_xbrl_extraction_input_seals WHERE extraction_run_id=?)"
    )
    populations = (
        ("evidence_extraction_runs", "extraction_run_id=?", 1),
        ("filing_xbrl_extraction_input_seals", "extraction_run_id=?", 1),
        ("filing_xbrl_extraction_disposition_seals", "extraction_run_id=?", 1),
        ("filing_xbrl_processor_artifacts", artifact_selector, 1),
        ("filing_xbrl_extraction_input_members", "extraction_run_id=?", budget.input_members),
        ("filing_xbrl_raw_fact_commitments", "extraction_run_id=?", budget.raw_facts),
        ("filing_xbrl_footnote_commitments", "extraction_run_id=?", budget.footnotes),
        ("evidence_nodes", "extraction_run_id=?", budget.nodes),
        ("filing_xbrl_extraction_dispositions", "extraction_run_id=?", budget.dispositions),
    )
    counts: dict[str, int] = {}
    total_rows = total_bytes = 0
    for table, predicate, cap in populations:
        columns = sorted(_columns(conn, table))
        # Schema names are quoted; values are parameters. Count all selected rows,
        # including rejections, duplicates and quarantines. Never truncate replay.
        sizes = "+".join(
            'COALESCE(length(CAST("' + column.replace('"', '""') + '" AS BLOB)),0)'
            for column in columns
        )
        row = conn.execute(
            f"SELECT COUNT(*),COALESCE(SUM({sizes}),0),COALESCE(MAX({sizes}),0) "  # nosec B608 -- quoted schema names and closed selectors; bound values
            f"FROM {table} WHERE {predicate}",
            (extraction_run_id,),
        ).fetchone()
        assert row is not None
        count, byte_count, max_row = (int(value) for value in row)
        if count > cap or max_row > budget.individual_row_bytes:
            raise ValueError("filing-XBRL replay population or row-byte limit exceeded")
        if table in {item[0] for item in populations[:4]} and count != 1:
            raise ValueError("filing-XBRL replay run, seal or artifact is missing")
        if table == "filing_xbrl_extraction_input_members" and count == 0:
            raise ValueError("filing-XBRL replay input population is missing")
        counts[table] = count
        total_rows += count
        total_bytes += byte_count
    if total_rows > budget.total_rows or total_bytes > budget.total_text_bytes:
        raise ValueError("filing-XBRL replay total population or byte limit exceeded")
    seal = conn.execute(
        "SELECT processor_artifact_id,recorded_at FROM filing_xbrl_extraction_input_seals "
        "WHERE extraction_run_id=?",
        (extraction_run_id,),
    ).fetchone()
    run = conn.execute(
        "SELECT document_version_id FROM evidence_extraction_runs WHERE extraction_run_id=?",
        (extraction_run_id,),
    ).fetchone()
    assert seal is not None and run is not None
    # Lazy loading preserves the global auditor import surface; only selected
    # replay loads these existing retained eligibility and atomic closure owners.
    from provenance.sec_filing_xbrl_ingest import verify_retained_filing_xbrl_run_closure
    from provenance.source_coverage_refresh import approved_filing_xbrl_run

    if not approved_filing_xbrl_run(
        conn,
        extraction_run_id=extraction_run_id,
        document_version_id=str(run[0]),
        require_facts=counts["filing_xbrl_raw_fact_commitments"] > 0,
    ):
        raise ValueError("filing-XBRL replay retained run is unqualified or incomplete")

    verify_retained_filing_xbrl_run_closure(
        conn,
        run_id=extraction_run_id,
        recorded_at=_audit_utc_datetime(seal[1]),
    )
    findings: list[IntegrityFinding] = []
    _audit_filing_xbrl_processor_closure(
        conn,
        tables,
        findings,
        AuditOptions(deep_sqlite_checks=False),
        extraction_run_id=extraction_run_id,
    )
    if findings:
        raise ValueError(
            "filing-XBRL replay integrity failed: " + ", ".join(item.code for item in findings)
        )
    artifact = conn.execute(
        "SELECT bridge_protocol_version FROM filing_xbrl_processor_artifacts "
        "WHERE processor_artifact_id=?",
        (seal[0],),
    ).fetchone()
    assert artifact is not None
    protocol = str(artifact[0])
    _, records = _verify_filing_disposition_commitments(
        conn,
        extraction_run_id=extraction_run_id,
    )
    normalized_count = 0
    replayed = 0
    for ordinal, row in enumerate(
        conn.execute(
            "SELECT raw.input_ordinal,raw.canonical_raw_fact_json,raw.normalization_outcome,"
            "disposition.canonical_normalized_entry_json,raw.source_entry_sha256,raw.source_locator_sha256 "
            "FROM filing_xbrl_raw_fact_commitments raw "
            "JOIN filing_xbrl_extraction_dispositions disposition "
            "ON disposition.extraction_run_id=raw.extraction_run_id "
            "AND disposition.input_ordinal=raw.input_ordinal "
            "WHERE raw.extraction_run_id=? ORDER BY raw.input_ordinal",
            (extraction_run_id,),
        )
    ):
        if int(row[0]) != ordinal:
            raise ValueError("filing-XBRL replay raw ordinals are non-contiguous")
        raw = _JSON_OBJECT_ADAPTER.validate_json(str(row[1]))
        record = records[ordinal]
        if (
            record.input_ordinal != ordinal
            or record.source_entry_sha256 != str(row[4])
            or record.source_locator_sha256 != str(row[5])
        ):
            raise ValueError("filing-XBRL replay raw/disposition identity mismatch")
        normalized = (
            _JSON_OBJECT_ADAPTER.validate_json(record.canonical_normalized_entry_json)
            if str(row[2]) == "normalized"
            else None
        )
        verify_raw_normalized_unit_semantics(protocol, raw, normalized)
        normalized_count += normalized is not None
        replayed += 1
    if replayed != counts["filing_xbrl_raw_fact_commitments"]:
        raise ValueError("filing-XBRL replay raw/disposition population is incomplete")
    return FilingXbrlRunVerificationReceipt(
        extraction_run_id=extraction_run_id,
        document_version_id=str(run[0]),
        processor_artifact_id=str(seal[0]),
        input_member_count=counts["filing_xbrl_extraction_input_members"],
        raw_fact_count=counts["filing_xbrl_raw_fact_commitments"],
        footnote_count=counts["filing_xbrl_footnote_commitments"],
        node_count=counts["evidence_nodes"],
        disposition_count=counts["filing_xbrl_extraction_dispositions"],
        normalized_fact_count=normalized_count,
        unit_semantics="verified_v2"
        if protocol == "filing-xbrl-bridge.v2"
        else "not_proven_legacy_v1",
    )


def _audit_filing_xbrl_processor_closure(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
    *,
    extraction_run_id: str | None = None,
) -> None:
    params = {} if extraction_run_id is None else {"selected_run": extraction_run_id}

    # Only fixed query aliases enter SQL text; the selected identity is always bound.
    seal_scope = "" if extraction_run_id is None else " AND seal.extraction_run_id=:selected_run"
    raw_scope = "" if extraction_run_id is None else " AND raw.extraction_run_id=:selected_run"
    member_scope = (
        "" if extraction_run_id is None else " AND member.extraction_run_id=:selected_run"
    )
    footnote_scope = (
        "" if extraction_run_id is None else " AND footnote.extraction_run_id=:selected_run"
    )

    artifact_scope = (
        ""
        if extraction_run_id is None
        else " AND artifact.processor_artifact_id IN (SELECT processor_artifact_id "
        "FROM filing_xbrl_extraction_input_seals WHERE extraction_run_id=:selected_run)"
    )
    required = {
        "filing_xbrl_processor_artifacts",
        "filing_xbrl_extraction_input_members",
        "filing_xbrl_extraction_input_seals",
        "filing_xbrl_raw_fact_commitments",
        "filing_xbrl_footnote_commitments",
    }
    present = required & tables
    if not present:
        return
    missing = sorted(required - present)
    _add(
        findings,
        code="FILING_XBRL_PROCESSOR_SCHEMA_PARTIAL",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        count=len(missing),
        query_context="0254 filing-XBRL processor closure tables",
        samples=tuple(missing[: options.sample_limit]),
    )
    if missing:
        return
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_PROCESSOR_COORDINATES_UNQUALIFIED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT processor_artifact_id FROM filing_xbrl_processor_artifacts artifact "
            "WHERE (arelle_version<>'2.39.8' OR edgar_version<>'26.1' "
            "OR xule_version<>'30052' "
            f"OR NOT {FILING_XBRL_PROTOCOL_SQL})" + artifact_scope  # nosec B608 -- closed processor contract
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_INPUT_SEAL_INCOMPLETE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT seal.extraction_run_id FROM filing_xbrl_extraction_input_seals seal "
                    "LEFT JOIN filing_xbrl_extraction_input_members member "
                    "ON member.extraction_run_id=seal.extraction_run_id "
                    "WHERE 1=1 ",
                    seal_scope,
                    " GROUP BY seal.extraction_run_id,seal.member_count "
                    "HAVING COUNT(member.input_member_id)<>seal.member_count "
                    "OR MIN(member.member_ordinal)<>0 "
                    "OR MAX(member.member_ordinal)<>seal.member_count-1 "
                    "OR json_array_length(seal.canonical_member_set_json)<>seal.member_count "
                    "OR json_array_length(seal.canonical_network_artifact_set_json)"
                    "<>seal.network_artifact_count "
                    "OR json_array_length(seal.canonical_footnote_set_json)<>seal.footnote_count",
                )
            )
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_RESULT_SEAL_INCOMPLETE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT seal.extraction_run_id FROM filing_xbrl_extraction_input_seals seal "
                    "LEFT JOIN filing_xbrl_raw_fact_commitments raw "
                    "ON raw.extraction_run_id=seal.extraction_run_id "
                    "LEFT JOIN filing_xbrl_footnote_commitments footnote "
                    "ON footnote.extraction_run_id=raw.extraction_run_id "
                    "AND footnote.input_ordinal=raw.input_ordinal "
                    "WHERE 1=1 ",
                    seal_scope,
                    " GROUP BY seal.extraction_run_id,seal.raw_fact_count,seal.footnote_count,"
                    "seal.zero_fact_disposition "
                    "HAVING COUNT(DISTINCT raw.raw_fact_commitment_id)<>seal.raw_fact_count "
                    "OR COUNT(footnote.footnote_commitment_id)<>seal.footnote_count "
                    "OR (seal.raw_fact_count=0 "
                    "AND seal.zero_fact_disposition<>'verified_no_inline_xbrl') "
                    "OR (seal.raw_fact_count>0 AND seal.zero_fact_disposition IS NOT NULL)",
                )
            )
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_RAW_FACT_ORPHANED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT raw.raw_fact_commitment_id "
                    "FROM filing_xbrl_raw_fact_commitments raw "
                    "LEFT JOIN evidence_nodes node ON node.node_id=raw.evidence_node_id "
                    "LEFT JOIN filing_xbrl_extraction_input_members member "
                    "ON member.extraction_run_id=raw.extraction_run_id "
                    "AND member.member_ordinal=raw.package_member_ordinal "
                    "AND member.blob_sha256=raw.package_member_blob_sha256 "
                    "LEFT JOIN filing_xbrl_extraction_input_seals seal "
                    "ON seal.extraction_run_id=raw.extraction_run_id "
                    "WHERE (node.node_id IS NULL OR node.extraction_run_id<>raw.extraction_run_id "
                    "OR node.locator_sha256<>raw.source_locator_sha256 "
                    "OR member.input_member_id IS NULL "
                    "OR seal.accession_number<>raw.accession_number "
                    "OR seal.expected_cik<>raw.observed_cik)",
                    raw_scope,
                )
            )
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_FOOTNOTE_ORPHANED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT footnote.footnote_commitment_id "
                    "FROM filing_xbrl_footnote_commitments footnote "
                    "LEFT JOIN filing_xbrl_raw_fact_commitments raw "
                    "ON raw.extraction_run_id=footnote.extraction_run_id "
                    "AND raw.input_ordinal=footnote.input_ordinal "
                    "WHERE raw.raw_fact_commitment_id IS NULL",
                    footnote_scope,
                )
            )
        ),
    )
    digest_mismatches: list[str] = []

    for artifact in conn.execute(
        "".join(
            (
                "SELECT processor_artifact_id,bundle_name,arelle_version,edgar_version,"
                "xule_version,bridge_protocol_version,artifact_sha256,"
                "sandbox_launcher_sha256,bundle_python_sha256,"
                "canonical_manifest_json,manifest_sha256 "
                "FROM filing_xbrl_processor_artifacts artifact WHERE 1=1 ",
                artifact_scope,
                " ORDER BY processor_artifact_id",
            )
        ),
        params,
    ):
        artifact_id = str(artifact[0])
        try:
            manifest_json = str(artifact[9])
            manifest = _JSON_OBJECT_ADAPTER.validate_json(manifest_json)
            execution = _JSON_OBJECT_ADAPTER.validate_python(manifest["execution"])
            coordinates = _JSON_OBJECT_ADAPTER.validate_python(manifest["coordinates"])
            qualification = _JSON_OBJECT_ADAPTER.validate_python(manifest["qualification"])
            runtime_members = _JSON_OBJECT_LIST_ADAPTER.validate_python(
                execution["runtime_members"]
            )
            exact = (
                canonical_json(manifest) == manifest_json
                and hashlib.sha256(manifest_json.encode()).hexdigest() == str(artifact[10])
                and str(manifest["bundle_name"]) == str(artifact[1])
                and str(coordinates["arelle"]) == str(artifact[2])
                and str(coordinates["edgar"]) == str(artifact[3])
                and str(coordinates["xule"]) == str(artifact[4])
                and str(manifest["bridge_protocol_version"]) == str(artifact[5])
                and str(execution["sandbox_launcher_sha256"]) == str(artifact[7])
                and str(execution["bundle_python_sha256"]) == str(artifact[8])
                and str(execution["runtime_artifact_sha256"]) == str(artifact[6])
                and hashlib.sha256(canonical_json(runtime_members).encode()).hexdigest()
                == str(artifact[6])
                and qualification
                == {
                    "profile": "sec-inline-xbrl-investor-grade.v1",
                    "require_exact_coordinates": True,
                    "require_footnote_commitments": True,
                    "require_network_artifact_commitments": True,
                    "require_os_network_denial": True,
                    "require_runtime_artifact_sha256": True,
                    "require_sec_filing_identity": True,
                    "require_source_locator_commitments": True,
                    "require_zero_fact_host_verification": True,
                }
                and execution["internet_connectivity"] == "os_denied"
                and execution["sandbox_contract_version"] == "earnings-xbrl-os-sandbox.v1"
                and execution["isolated_python"] is True
            )
            if str(artifact[5]) == "filing-xbrl-bridge.v2":
                typed_manifest = ProcessorBundleManifest.model_validate_json(manifest_json)
                exact = exact and typed_manifest.canonical_json == manifest_json
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            exact = False
        if not exact:
            digest_mismatches.append(artifact_id)
    for row in conn.execute(
        "".join(
            (
                "SELECT extraction_run_id,canonical_member_set_json,member_set_sha256,"
                "canonical_network_artifact_set_json,network_artifact_set_sha256,"
                "canonical_footnote_set_json,footnote_set_sha256,"
                "canonical_execution_evidence_json,execution_evidence_sha256,"
                "raw_fact_set_sha256,accession_number,expected_cik,processor_artifact_id,"
                "issuer_id "
                "FROM filing_xbrl_extraction_input_seals seal WHERE 1=1 ",
                seal_scope,
                " ORDER BY extraction_run_id",
            )
        ),
        params,
    ):
        run_id = str(row[0])
        committed_sets = (
            (str(row[1]), str(row[2])),
            (str(row[3]), str(row[4])),
            (str(row[5]), str(row[6])),
            (str(row[7]), str(row[8])),
        )
        if any(
            hashlib.sha256(canonical.encode()).hexdigest() != expected
            for canonical, expected in committed_sets
        ):
            digest_mismatches.append(run_id)
            continue
        member_payload: list[dict[str, object]] = []
        member_mismatch = False
        for member in conn.execute(
            "SELECT member_ordinal,member_role,document_version_id,source_url,"
            "blob_sha256,byte_size,media_type,canonical_member_json,member_sha256 "
            "FROM filing_xbrl_extraction_input_members "
            "WHERE extraction_run_id=? ORDER BY member_ordinal",
            (run_id,),
        ):
            payload: dict[str, object] = {
                "blob_sha256": str(member[4]),
                "byte_size": int(member[5]),
                "document_version_id": (None if member[2] is None else str(member[2])),
                "media_type": str(member[6]),
                "member_ordinal": int(member[0]),
                "member_role": str(member[1]),
                "source_url": str(member[3]),
            }
            canonical_member = canonical_json(payload)
            if canonical_member != str(member[7]) or hashlib.sha256(
                canonical_member.encode()
            ).hexdigest() != str(member[8]):
                member_mismatch = True
            member_payload.append(payload)
        canonical_members = canonical_json(member_payload)
        try:
            sealed_network = _JSON_OBJECT_LIST_ADAPTER.validate_json(str(row[3]))
        except ValueError:
            sealed_network = None
        expected_network = sorted(
            (
                str(member["source_url"]),
                str(member["blob_sha256"]),
            )
            for member in member_payload
            if member["member_role"] in {"issuer_taxonomy", "standard_taxonomy", "network_artifact"}
        )
        network_shape_exact = sealed_network is not None and all(
            set(item) == {"source_url", "blob_sha256"} for item in sealed_network
        )
        actual_network: list[tuple[str, str]] | None = None
        if network_shape_exact and sealed_network is not None:
            actual_network = sorted(
                (str(item["source_url"]), str(item["blob_sha256"])) for item in sealed_network
            )
        raw_payload: list[dict[str, object]] = []
        source_entry_mismatch = False
        for raw in conn.execute(
            "SELECT input_ordinal,raw_fact_sha256,source_entry_sha256,"
            "source_locator_sha256,accession_number,observed_cik,"
            "package_member_ordinal,package_member_blob_sha256,"
            "canonical_raw_fact_json "
            "FROM filing_xbrl_raw_fact_commitments "
            "WHERE extraction_run_id=? ORDER BY input_ordinal",
            (run_id,),
        ):
            raw_payload.append(
                {
                    "input_ordinal": int(raw[0]),
                    "raw_fact_sha256": str(raw[1]),
                    "source_entry_sha256": str(raw[2]),
                    "source_locator_sha256": str(raw[3]),
                }
            )
            source_entry = {
                "accession_number": str(raw[4]),
                "observed_cik": str(raw[5]),
                "package_member_blob_sha256": str(raw[7]),
                "package_member_ordinal": int(raw[6]),
                "raw_fact_sha256": str(raw[1]),
                "source_locator_sha256": str(raw[3]),
            }
            canonical_entry = json.dumps(
                source_entry,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            if hashlib.sha256(canonical_entry.encode()).hexdigest() != str(raw[2]):
                source_entry_mismatch = True
            if hashlib.sha256(str(raw[8]).encode()).hexdigest() != str(raw[1]):
                source_entry_mismatch = True
        canonical_raw = json.dumps(
            raw_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        footnote_payload: list[dict[str, object]] = []
        footnote_mismatch = False
        for footnote in conn.execute(
            "SELECT input_ordinal,footnote_ordinal,canonical_footnote_json,"
            "footnote_sha256 FROM filing_xbrl_footnote_commitments "
            "WHERE extraction_run_id=? ORDER BY input_ordinal,footnote_ordinal",
            (run_id,),
        ):
            try:
                footnote_body = json.loads(str(footnote[2]))
            except json.JSONDecodeError:
                footnote_mismatch = True
                continue
            canonical_footnote = canonical_json(footnote_body)
            if canonical_footnote != str(footnote[2]) or hashlib.sha256(
                canonical_footnote.encode()
            ).hexdigest() != str(footnote[3]):
                footnote_mismatch = True
            footnote_payload.append(
                {
                    "canonical_footnote": footnote_body,
                    "footnote_ordinal": int(footnote[1]),
                    "footnote_sha256": str(footnote[3]),
                    "input_ordinal": int(footnote[0]),
                }
            )
        canonical_footnotes = canonical_json(footnote_payload)
        try:
            execution_evidence = _JSON_OBJECT_ADAPTER.validate_json(str(row[7]))
        except ValueError:
            execution_evidence = None
        artifact_runtime = conn.execute(
            "SELECT artifact_sha256 FROM filing_xbrl_processor_artifacts "
            "WHERE processor_artifact_id=?",
            (str(row[12]),),
        ).fetchone()
        execution_evidence_exact = isinstance(execution_evidence, dict) and execution_evidence == {
            "accession_number": str(row[10]),
            "expected_cik": str(row[11]),
            "internet_connectivity": "os_denied",
            "network_requests_observed": 0,
            "package_member_set_sha256": str(row[2]),
            "runtime_artifact_sha256": (
                None if artifact_runtime is None else str(artifact_runtime[0])
            ),
            "sandbox_contract_version": "earnings-xbrl-os-sandbox.v1",
        }
        if (
            member_mismatch
            or canonical_members != str(row[1])
            or actual_network != expected_network
            or source_entry_mismatch
            or hashlib.sha256(canonical_raw.encode()).hexdigest() != str(row[9])
            or footnote_mismatch
            or canonical_footnotes != str(row[5])
            or not execution_evidence_exact
        ):
            digest_mismatches.append(run_id)
    _add(
        findings,
        code="FILING_XBRL_RESULT_COMMITMENT_DIGEST_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=len(digest_mismatches),
        query_context="recomputed filing-XBRL input/network/raw-fact/footnote sets",
        samples=tuple(digest_mismatches[: options.sample_limit]),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_RAW_FACT_DISPOSITION_GAP",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT raw.extraction_run_id,raw.input_ordinal "
                    "FROM filing_xbrl_raw_fact_commitments raw "
                    "LEFT JOIN filing_xbrl_extraction_dispositions disposition "
                    "ON disposition.extraction_run_id=raw.extraction_run_id "
                    "AND disposition.input_ordinal=raw.input_ordinal "
                    "WHERE (disposition.disposition_id IS NULL "
                    "OR (raw.normalization_outcome='rejected' "
                    "AND disposition.disposition<>'quarantined'))",
                    raw_scope,
                )
            )
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_EVIDENCE_OR_CLOCK_BINDING_GAP",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT member.input_member_id "
                    "FROM filing_xbrl_extraction_input_members member "
                    "JOIN filing_xbrl_extraction_input_seals seal "
                    "ON seal.extraction_run_id=member.extraction_run_id "
                    "LEFT JOIN evidence_content_blobs blob ON blob.sha256=member.blob_sha256 "
                    "LEFT JOIN evidence_document_versions document "
                    "ON document.document_version_id=member.document_version_id "
                    "LEFT JOIN evidence_extraction_runs run "
                    "ON run.extraction_run_id=member.extraction_run_id "
                    "WHERE (blob.sha256 IS NULL OR blob.byte_size<>member.byte_size "
                    "OR blob.media_type<>member.media_type "
                    "OR julianday(blob.recorded_at)>julianday(seal.recorded_at) "
                    "OR julianday(member.recorded_at)<>julianday(seal.recorded_at) "
                    "OR run.extractor_name<>'filing-native-xbrl' OR run.outcome<>'succeeded' "
                    "OR julianday(run.started_at)<>julianday(seal.recorded_at) "
                    "OR julianday(run.completed_at)<>julianday(seal.recorded_at) "
                    "OR (member.document_version_id IS NOT NULL "
                    "AND (document.document_version_id IS NULL "
                    "OR document.blob_sha256<>member.blob_sha256 "
                    "OR (member.member_role='primary_document' "
                    "AND document.issuer_id<>seal.issuer_id) "
                    "OR julianday(document.recorded_at)>julianday(seal.recorded_at))) "
                    "OR (member.document_version_id IS NULL AND NOT EXISTS (SELECT 1 "
                    "FROM evidence_source_observations observation "
                    "WHERE observation.source_url=member.source_url "
                    "AND observation.blob_sha256=member.blob_sha256 "
                    "AND julianday(observation.retrieved_at)<=julianday(seal.recorded_at))))",
                    member_scope,
                )
            )
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_CIK_ISSUER_BINDING_GAP",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT seal.extraction_run_id "
                    "FROM filing_xbrl_extraction_input_seals seal "
                    "WHERE NOT EXISTS (SELECT 1 "
                    "FROM issuer_identifier_resolution_outcomes resolution "
                    "JOIN issuer_identifier_assertions assertion "
                    "ON assertion.assertion_id=resolution.selected_assertion_id "
                    "WHERE resolution.resolution_key='sec_cik:'||seal.expected_cik "
                    "AND resolution.outcome='selected' "
                    "AND assertion.issuer_id=seal.issuer_id "
                    "AND resolution.knowledge_at<=seal.recorded_at "
                    "AND assertion.knowledge_at<=seal.recorded_at "
                    "AND NOT EXISTS (SELECT 1 "
                    "FROM issuer_identifier_resolution_outcomes newer "
                    "WHERE newer.resolution_key=resolution.resolution_key "
                    "AND newer.knowledge_at<=seal.recorded_at "
                    "AND newer.revision>resolution.revision))",
                    seal_scope,
                )
            )
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        params=params,
        code="FILING_XBRL_PUBLICATION_CLOCK_OR_CLOSURE_GAP",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "".join(
                (
                    "SELECT seal.extraction_run_id "
                    "FROM filing_xbrl_extraction_input_seals seal "
                    "LEFT JOIN filing_xbrl_extraction_disposition_seals disposition_seal "
                    "ON disposition_seal.extraction_run_id=seal.extraction_run_id "
                    "WHERE (disposition_seal.extraction_run_id IS NULL "
                    "OR disposition_seal.entry_count<>seal.raw_fact_count "
                    "OR julianday(disposition_seal.recorded_at)<>julianday(seal.recorded_at) "
                    "OR julianday(disposition_seal.knowledge_at)<>julianday(seal.recorded_at) "
                    "OR EXISTS (SELECT 1 FROM evidence_nodes node "
                    "WHERE node.extraction_run_id=seal.extraction_run_id "
                    "AND julianday(node.recorded_at)<>julianday(seal.recorded_at)) "
                    "OR EXISTS (SELECT 1 FROM filing_xbrl_raw_fact_commitments raw "
                    "WHERE raw.extraction_run_id=seal.extraction_run_id "
                    "AND julianday(raw.recorded_at)<>julianday(seal.recorded_at)) "
                    "OR EXISTS (SELECT 1 FROM filing_xbrl_footnote_commitments footnote "
                    "WHERE footnote.extraction_run_id=seal.extraction_run_id "
                    "AND julianday(footnote.recorded_at)<>julianday(seal.recorded_at)) "
                    "OR EXISTS (SELECT 1 FROM filing_xbrl_extraction_dispositions disposition "
                    "WHERE disposition.extraction_run_id=seal.extraction_run_id "
                    "AND (julianday(disposition.recorded_at)<>julianday(seal.recorded_at) "
                    "OR julianday(disposition.knowledge_at)<>julianday(seal.recorded_at))))",
                    seal_scope,
                )
            )
        ),
    )


def audit_cutover_readiness(
    conn: sqlite3.Connection,
    options: CutoverAuditOptions,
) -> CutoverReadinessSummary:
    """Strictly verify every cutover artifact admitted at one explicit cutoff.

    Candidate enumeration is keyset-stable and fetched in bounded pages.  The
    public ledger verifiers remain the authority for commitment semantics; this
    layer owns only cutoff selection, exact coverage accounting, and bounded
    failure reporting.
    """

    original_row_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    tables = _table_names(conn)
    findings: list[IntegrityFinding] = []
    coverage: list[CutoverGateCoverage] = []
    candidate_commitments: list[CutoverGateCandidateCommitment] = []
    knowledge_cutoff = _canonical_datetime(options.knowledge_cutoff)
    observed_through = _canonical_datetime(options.observed_through)
    params = {
        "knowledge_cutoff": knowledge_cutoff,
        "observed_through": observed_through,
    }

    try:
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="source_fact_publications",
                selection_policy_id="source-fact-publications.K-created.O-recorded.v1",
                key_column="publication_id",
                query=(
                    "SELECT publication_id FROM source_fact_publications "
                    "WHERE julianday(created_at)<=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY publication_id"
                ),
            ),
            params=params,
            verifier=lambda row: verify_source_fact_publication(
                conn,
                publication_id=str(row["publication_id"]),
                cutoff=options.cutoff_at,
                observed_through=options.observed_through,
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="source_fact_publication_stream",
                selection_policy_id="source-fact-publication-stream.K-created.O-recorded.v1",
                key_column="publication_id",
                query=(
                    "SELECT publication_id FROM source_fact_publications "
                    "WHERE julianday(created_at)<=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY publication_id"
                ),
            ),
            params=params,
            verifier=lambda row: publication_event_for_publication(
                conn,
                publication_id=str(row["publication_id"]),
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="filing_xbrl_dispositions",
                selection_policy_id="filing-xbrl-dispositions.K-knowledge.O-recorded.v1",
                key_column="extraction_run_id",
                query=(
                    "SELECT DISTINCT extraction_run_id "
                    "FROM filing_xbrl_extraction_dispositions "
                    "WHERE julianday(knowledge_at)<=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY extraction_run_id"
                ),
            ),
            params=params,
            verifier=lambda row: _verify_filing_disposition_cutover(
                conn,
                extraction_run_id=str(row["extraction_run_id"]),
                cutoff_at=options.cutoff_at,
                observed_through=options.observed_through,
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="ontology_snapshots",
                selection_policy_id="ontology-snapshots.K-cutoff.O-recorded.v1",
                key_column="ontology_snapshot_id",
                query=(
                    "SELECT ontology_snapshot_id FROM ontology_snapshot_headers "
                    "WHERE julianday(cutoff_at)=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY ontology_snapshot_id"
                ),
            ),
            params=params,
            verifier=lambda row: MetricOntology(conn).verify_snapshot(
                str(row["ontology_snapshot_id"])
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="canonical_resolution_snapshots",
                selection_policy_id="canonical-resolution.K-cutoff.O-recorded.v1",
                key_column="resolution_snapshot_id",
                query=(
                    "SELECT resolution_snapshot_id "
                    "FROM canonical_fact_resolution_snapshot_seals "
                    "WHERE julianday(cutoff_at)=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY resolution_snapshot_id"
                ),
            ),
            params=params,
            verifier=lambda row: _verify_resolution_cutover(
                conn,
                resolution_snapshot_id=str(row["resolution_snapshot_id"]),
                cutoff_at=options.cutoff_at,
                observed_through=options.observed_through,
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="canonical_projection_generations",
                selection_policy_id="canonical-projection.K-cutoff.O-recorded.v1",
                key_column="generation_id",
                query=(
                    "SELECT generation_id,resolution_snapshot_id,ontology_snapshot_id "
                    "FROM canonical_fact_projection_generations "
                    "WHERE julianday(cutoff_at)=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY generation_id"
                ),
            ),
            params=params,
            verifier=lambda row: verify_canonical_projection_generation(
                conn,
                str(row["generation_id"]),
                resolution_snapshot_id=str(row["resolution_snapshot_id"]),
                ontology_snapshot_id=str(row["ontology_snapshot_id"]),
                cutoff_at=options.cutoff_at,
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="document_processing_evidence",
                selection_policy_id="document-processing-evidence.K-cutoff.O-recorded.v2",
                key_column="evidence_seal_id",
                query=(
                    "SELECT evidence_seal_id,document_version_id,processing_lane,cutoff_at "
                    "FROM document_processing_evidence_headers "
                    "WHERE julianday(cutoff_at)<=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY evidence_seal_id"
                ),
            ),
            params=params,
            verifier=lambda row: verify_document_processing_evidence(
                conn,
                str(row["evidence_seal_id"]),
                document_version_id=str(row["document_version_id"]),
                processing_lane=str(row["processing_lane"]),
                # Terminal processing dispositions retain their original native seal.
                cutoff_at=datetime.fromisoformat(str(row["cutoff_at"])),
                observed_through=options.observed_through,
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="document_processing_snapshots",
                selection_policy_id="document-processing-snapshots.K-cutoff.O-recorded.v1",
                key_column="processing_snapshot_id",
                query=(
                    "SELECT processing_snapshot_id "
                    "FROM document_processing_snapshot_headers "
                    "WHERE julianday(cutoff_at)=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY processing_snapshot_id"
                ),
            ),
            params=params,
            verifier=lambda row: verify_processing_snapshot(
                conn, str(row["processing_snapshot_id"])
            ),
        )
        _run_cutover_gate(
            conn,
            tables,
            findings,
            coverage,
            options,
            candidate_commitments=candidate_commitments,
            spec=CutoverGateQuerySpec(
                gate="research_snapshots",
                selection_policy_id="research-snapshots.K-cutoff.O-recorded.v1",
                key_column="research_snapshot_id",
                query=(
                    "SELECT research_snapshot_id FROM research_snapshot_headers "
                    "WHERE julianday(cutoff_at)=julianday(:knowledge_cutoff) "
                    "AND julianday(recorded_at)<=julianday(:observed_through) "
                    "ORDER BY research_snapshot_id"
                ),
            ),
            params=params,
            verifier=lambda row: verify_research_snapshot(conn, str(row["research_snapshot_id"])),
        )
    finally:
        conn.row_factory = original_row_factory

    findings.sort(key=lambda item: (item.severity.value, item.code))
    return CutoverReadinessSummary(
        knowledge_cutoff=options.knowledge_cutoff,
        observed_through=options.observed_through,
        generated_at=datetime.now(UTC),
        coverage=tuple(coverage),
        candidate_commitments=tuple(candidate_commitments),
        findings=tuple(findings),
        has_blockers=any(item.severity is Severity.BLOCKER for item in findings),
        tables_present=tuple(sorted(tables)),
    )


def _run_cutover_gate(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    coverage: list[CutoverGateCoverage],
    options: CutoverAuditOptions,
    *,
    candidate_commitments: list[CutoverGateCandidateCommitment],
    spec: CutoverGateQuerySpec,
    params: Mapping[str, object],
    verifier: Callable[[sqlite3.Row], object],
) -> None:
    gate = spec.gate
    required = set(_CUTOVER_GATE_TABLES[gate])
    missing = tuple(sorted(required - tables))
    if missing:
        findings.append(
            IntegrityFinding(
                code=f"CUTOVER_{gate.upper()}_SCHEMA_MISSING",
                severity=Severity.BLOCKER,
                remediation=RemediationClass.HARD_STOP,
                count=len(missing),
                query_context="sqlite_master required-table inventory",
                samples=missing[: options.sample_limit],
            )
        )
        coverage.append(
            CutoverGateCoverage(
                gate=gate,
                eligible_count=0,
                verified_count=0,
                failed_count=0,
            )
        )
        return

    scoped_query = spec.query.strip().removesuffix(";")
    count_row = conn.execute(
        f"SELECT COUNT(*) FROM ({scoped_query}) AS cutover_candidates",  # nosec B608 -- trusted internal SQL shape; values remain bound
        params,
    ).fetchone()
    eligible = 0 if count_row is None else int(count_row[0])
    verified = 0
    failed = 0
    samples: list[str] = []
    candidate_digest = hashlib.sha256()
    candidate_digest.update(
        _canonical_commitment_json(
            {
                "gate": gate,
                "selection_policy_id": spec.selection_policy_id,
            }
        ).encode()
    )
    candidate_count = 0
    after_key: str | None = None
    page_query = (
        "SELECT * FROM ("  # nosec B608 -- validated internal selector and key identifier; temporal values remain bound
        f"{scoped_query}) AS cutover_candidates "
        f"WHERE (:_cutover_after_key IS NULL OR {spec.key_column}>:_cutover_after_key) "
        f"ORDER BY {spec.key_column} LIMIT :_cutover_page_size"
    )
    while True:
        page_params = {
            **params,
            "_cutover_after_key": after_key,
            "_cutover_page_size": options.fetch_size,
        }
        rows = conn.execute(page_query, page_params).fetchall()
        if not rows:
            break
        for row in rows:
            candidate_digest.update(b"\n")
            candidate_digest.update(_canonical_commitment_json(dict(row)).encode())
            candidate_count += 1
            key = str(row[spec.key_column])
            if after_key is not None and key <= after_key:
                raise RuntimeError("cutover gate keyset is not strictly increasing")
            try:
                verifier(row)
            except (
                KeyError,
                TypeError,
                ValueError,
                RuntimeError,
                sqlite3.DatabaseError,
            ) as exc:
                failed += 1
                if len(samples) < options.sample_limit:
                    samples.append(_cutover_failure_sample(key, exc))
            else:
                verified += 1
            after_key = key
    if candidate_count != eligible:
        raise RuntimeError("cutover gate candidate count changed during verification")
    candidate_commitments.append(
        CutoverGateCandidateCommitment(
            gate=gate,
            selection_policy_id=spec.selection_policy_id,
            row_count=candidate_count,
            rows_sha256=candidate_digest.hexdigest(),
        )
    )
    coverage.append(
        CutoverGateCoverage(
            gate=gate,
            eligible_count=eligible,
            verified_count=verified,
            failed_count=failed,
        )
    )
    if eligible == 0:
        findings.append(
            IntegrityFinding(
                code=f"CUTOVER_{gate.upper()}_COVERAGE_EMPTY",
                severity=Severity.BLOCKER,
                remediation=RemediationClass.BACKFILL,
                count=1,
                query_context=spec.selection_policy_id,
                samples=(
                    _canonical_datetime(options.knowledge_cutoff)
                    + "|"
                    + _canonical_datetime(options.observed_through),
                ),
            )
        )
    if failed:
        findings.append(
            IntegrityFinding(
                code=f"CUTOVER_{gate.upper()}_VERIFICATION_FAILED",
                severity=Severity.BLOCKER,
                remediation=RemediationClass.HARD_STOP,
                count=failed,
                query_context=spec.selection_policy_id,
                samples=tuple(samples),
            )
        )


def _cutover_failure_sample(key: str, exc: BaseException) -> str:
    detail = " ".join(str(exc).replace("|", "/").split())
    return f"{key}|{type(exc).__name__}|{detail}"[:500]


def _verify_resolution_cutover(
    conn: sqlite3.Connection,
    *,
    resolution_snapshot_id: str,
    cutoff_at: datetime,
    observed_through: datetime,
) -> None:
    CanonicalFactResolutionEngine(conn).verify_snapshot(
        resolution_snapshot_id,
        cutoff_at,
        observed_through=observed_through,
    )
    verify_resolution_snapshot_watermark(
        conn,
        resolution_snapshot_id=resolution_snapshot_id,
        cutoff_at=cutoff_at,
        observed_through=observed_through,
    )


def _verify_filing_disposition_cutover(
    conn: sqlite3.Connection,
    *,
    extraction_run_id: str,
    cutoff_at: datetime,
    observed_through: datetime,
) -> None:
    seal, _ = _verify_filing_disposition_commitments(conn, extraction_run_id=extraction_run_id)
    verify_source_fact_publication(
        conn,
        publication_id=seal.publication_id,
        cutoff=cutoff_at,
        observed_through=observed_through,
    )


def _verify_filing_disposition_commitments(
    conn: sqlite3.Connection,
    *,
    extraction_run_id: str,
) -> tuple[FilingXbrlExtractionDispositionSeal, tuple[FilingXbrlExtractionDispositionRecord, ...]]:
    """Shared exact disposition population; publication replay stays with its owner."""
    seal_row = conn.execute(
        "SELECT * FROM filing_xbrl_extraction_disposition_seals WHERE extraction_run_id=?",
        (extraction_run_id,),
    ).fetchone()
    if seal_row is None:
        raise ValueError("filing-XBRL extraction has no disposition seal")
    seal_cursor = conn.execute("SELECT * FROM filing_xbrl_extraction_disposition_seals LIMIT 0")
    assert seal_cursor.description is not None
    seal_columns = [item[0] for item in seal_cursor.description]
    seal = FilingXbrlExtractionDispositionSeal.model_validate(
        dict(zip(seal_columns, seal_row, strict=True))
    )
    rows = conn.execute(
        "SELECT * FROM filing_xbrl_extraction_dispositions "
        "WHERE extraction_run_id=? ORDER BY input_ordinal",
        (extraction_run_id,),
    ).fetchall()
    record_cursor = conn.execute("SELECT * FROM filing_xbrl_extraction_dispositions LIMIT 0")
    assert record_cursor.description is not None
    record_columns = [item[0] for item in record_cursor.description]
    records = tuple(
        FilingXbrlExtractionDispositionRecord.model_validate(
            dict(zip(record_columns, row, strict=True))
        )
        for row in rows
    )
    disposition_payloads: list[dict[str, JsonValue]] = []
    for record in records:
        normalized = _JSON_OBJECT_ADAPTER.validate_json(record.canonical_normalized_entry_json)
        disposition = _JSON_OBJECT_ADAPTER.validate_json(record.canonical_disposition_json)
        if (
            record.canonical_normalized_entry_json != publication_canonical_json(normalized)
            or record.normalized_entry_sha256
            != publication_digest_text(record.canonical_normalized_entry_json)
            or record.canonical_disposition_json != publication_canonical_json(disposition)
            or record.disposition_sha256
            != publication_digest_text(record.canonical_disposition_json)
        ):
            raise ValueError("filing-XBRL disposition member commitment mismatch")
        disposition_payloads.append(disposition)
    disposition_set_json = publication_canonical_json(disposition_payloads)
    disposition_counts = {
        disposition: sum(record.disposition == disposition for record in records)
        for disposition in ("published", "duplicate", "quarantined")
    }
    if (
        seal.entry_count != len(records)
        or seal.published_count != disposition_counts["published"]
        or seal.duplicate_count != disposition_counts["duplicate"]
        or seal.quarantined_count != disposition_counts["quarantined"]
        or seal.canonical_disposition_set_json != disposition_set_json
        or seal.disposition_set_sha256 != publication_digest_text(disposition_set_json)
    ):
        raise ValueError("filing-XBRL disposition final seal mismatch")
    return seal, records


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _add(
    findings: list[IntegrityFinding],
    *,
    code: str,
    severity: Severity,
    remediation: RemediationClass,
    count: int,
    query_context: str,
    samples: tuple[str, ...],
) -> None:
    if count:
        findings.append(
            IntegrityFinding(
                code=code,
                severity=severity,
                remediation=remediation,
                count=count,
                query_context=query_context,
                samples=samples,
            )
        )


def _query_finding(
    conn: sqlite3.Connection,
    findings: list[IntegrityFinding],
    options: AuditOptions,
    *,
    code: str,
    severity: Severity,
    remediation: RemediationClass,
    query: str,
    params: Mapping[str, object] | None = None,
) -> None:
    scoped_query = query.strip().removesuffix(";")
    count_row = conn.execute(
        f"SELECT COUNT(*) FROM ({scoped_query}) AS audit_violations",  # nosec B608 -- trusted internal SQL shape; values remain bound
        params or (),
    ).fetchone()
    count = 0 if count_row is None else int(count_row[0])
    sample_parameter = ":_audit_sample_limit" if params else "?"
    sample_parameters: Mapping[str, object] | tuple[int] = (
        {**params, "_audit_sample_limit": options.sample_limit}
        if params
        else (options.sample_limit,)
    )
    rows = (
        []
        if count == 0
        else conn.execute(
            f"SELECT * FROM ({scoped_query}) AS audit_violations LIMIT {sample_parameter}",  # nosec B608 -- trusted internal SQL shape and closed placeholder; values remain bound
            sample_parameters,
        ).fetchmany(options.sample_limit)
    )
    _add(
        findings,
        code=code,
        severity=severity,
        remediation=remediation,
        count=count,
        query_context=query,
        samples=tuple(_render_row(row) for row in rows[: options.sample_limit]),
    )


append_query_finding = _query_finding


def _render_row(row: sqlite3.Row | tuple[object, ...]) -> str:
    return "|".join("NULL" if value is None else str(value) for value in row)


def _audit_sqlite_pragmas(
    conn: sqlite3.Connection, findings: list[IntegrityFinding], options: AuditOptions
) -> None:
    foreign_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    _add(
        findings,
        code="SQLITE_FOREIGN_KEY_FAILURE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        count=len(foreign_rows),
        query_context="PRAGMA foreign_key_check",
        samples=tuple(_render_row(row) for row in foreign_rows[: options.sample_limit]),
    )
    integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
    bad_rows = [row for row in integrity_rows if str(row[0]).lower() != "ok"]
    _add(
        findings,
        code="SQLITE_INTEGRITY_FAILURE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        count=len(bad_rows),
        query_context="PRAGMA integrity_check",
        samples=tuple(_render_row(row) for row in bad_rows[: options.sample_limit]),
    )


def _audit_document_parents(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    if "documents" not in tables or "parent_document_id" not in _columns(conn, "documents"):
        return
    _query_finding(
        conn,
        findings,
        options,
        code="DOCUMENT_PARENT_DANGLING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT child.id, child.parent_document_id FROM documents AS child "
            "LEFT JOIN documents AS parent ON parent.id = child.parent_document_id "
            "WHERE child.parent_document_id IS NOT NULL AND parent.id IS NULL ORDER BY child.id"
        ),
    )


def _audit_lifecycle(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    _audit_lifecycle_table(
        conn,
        tables,
        findings,
        options,
        "transcripts",
        ("ticker", "fiscal_period_type", "period_end"),
    )
    _audit_lifecycle_table(
        conn,
        tables,
        findings,
        options,
        "filing_sections",
        ("source", "source_ref", "section_key_raw", "ordinal"),
    )


def _audit_lifecycle_table(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
    table: str,
    key_columns: tuple[str, ...],
) -> None:
    if table not in tables:
        return
    columns = _columns(conn, table)
    if not {"id", "is_active", "superseded_by_id"} <= columns or not set(key_columns) <= columns:
        _add(
            findings,
            code=f"{table.upper()}_LIFECYCLE_SCHEMA_ABSENT",
            severity=Severity.ADVISORY,
            remediation=RemediationClass.BACKFILL,
            count=1,
            query_context=f"PRAGMA table_info({table})",
            samples=("missing lifecycle columns",),
        )
        return
    key_sql = ", ".join(key_columns)
    _query_finding(
        conn,
        findings,
        options,
        code=f"{table.upper()}_ACTIVE_DUPLICATE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            f"SELECT {key_sql}, COUNT(*) FROM {table} WHERE is_active = 1 "  # nosec B608 -- trusted internal SQL shape; values remain bound
            f"GROUP BY {key_sql} HAVING COUNT(*) > 1 ORDER BY {key_sql}"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code=f"{table.upper()}_SUPERSESSION_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            f"SELECT child.id, child.superseded_by_id FROM {table} AS child "  # nosec B608 -- trusted internal SQL shape; values remain bound
            f"LEFT JOIN {table} AS successor ON successor.id = child.superseded_by_id "
            "WHERE child.superseded_by_id IS NOT NULL "
            "AND (successor.id IS NULL OR child.id = child.superseded_by_id) ORDER BY child.id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code=f"{table.upper()}_ACTIVE_SUPERSEDED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            f"SELECT id, superseded_by_id FROM {table} WHERE is_active = 1 "  # nosec B608 -- trusted internal SQL shape; values remain bound
            "AND superseded_by_id IS NOT NULL ORDER BY id"
        ),
    )


def _audit_evidence_ledger(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_EVIDENCE_TABLES) & tables
    missing = set(_EVIDENCE_TABLES) - tables
    if not present:
        _add(
            findings,
            code="EVIDENCE_LEDGER_SCHEMA_ABSENT",
            severity=Severity.ADVISORY,
            remediation=RemediationClass.BACKFILL,
            count=1,
            query_context="sqlite_master evidence-ledger table inventory",
            samples=("no evidence-ledger tables present",),
        )
        return
    if missing:
        _add(
            findings,
            code="EVIDENCE_LEDGER_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master evidence-ledger table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_DOCUMENT_BLOB_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT document_version_id FROM evidence_document_versions AS document "
            "LEFT JOIN evidence_source_observations AS observation ON observation.observation_id = document.observation_id "
            "WHERE observation.observation_id IS NULL OR observation.blob_sha256 <> document.blob_sha256 "
            "ORDER BY document_version_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_DOCUMENT_REVISION_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT document.document_version_id FROM evidence_document_versions AS document "
            "LEFT JOIN evidence_document_versions AS prior "
            "ON prior.document_version_id = document.replaces_document_version_id "
            "AND prior.document_key = document.document_key "
            "AND prior.version_sequence = document.version_sequence - 1 "
            "WHERE (document.version_sequence = 1 AND document.replaces_document_version_id IS NOT NULL) "
            "OR (document.version_sequence > 1 AND prior.document_version_id IS NULL) "
            "ORDER BY document.document_version_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_EXTRACTION_INPUT_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT extraction_run_id FROM evidence_extraction_runs AS run "
            "LEFT JOIN evidence_document_versions AS document ON document.document_version_id = run.document_version_id "
            "WHERE document.document_version_id IS NULL OR document.blob_sha256 <> run.input_sha256 "
            "ORDER BY extraction_run_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_NODE_REVISION_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT node.node_id FROM evidence_nodes AS node LEFT JOIN evidence_nodes AS prior "
            "ON prior.node_id = node.supersedes_node_id AND prior.evidence_key = node.evidence_key "
            "AND prior.revision = node.revision - 1 WHERE (node.revision = 1 AND node.supersedes_node_id IS NOT NULL) "
            "OR (node.revision > 1 AND prior.node_id IS NULL) ORDER BY node.node_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_NODE_PARENT_RUN_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT node.node_id FROM evidence_nodes AS node LEFT JOIN evidence_nodes AS parent "
            "ON parent.node_id = node.parent_node_id AND parent.extraction_run_id = node.extraction_run_id "
            "WHERE node.parent_node_id IS NOT NULL AND parent.node_id IS NULL ORDER BY node.node_id"
        ),
    )
    _audit_node_locator_hashes(conn, findings, options)
    _audit_evidence_node_external_archives(conn, tables, findings, options)


def _audit_evidence_node_external_archives(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    if "evidence_node_external_archives" not in tables:
        return
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_ARCHIVE_RUN_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT archive.extraction_run_id FROM evidence_node_external_archives AS archive "
            "LEFT JOIN evidence_extraction_runs AS run "
            "ON run.extraction_run_id = archive.extraction_run_id "
            "WHERE run.extraction_run_id IS NULL "
            "OR run.output_sha256 <> archive.original_output_sha256 "
            "ORDER BY archive.extraction_run_id"
        ),
    )
    rows = conn.execute(
        "SELECT extraction_run_id, storage_relpath, archive_sha256, archived_node_count, "
        "archived_node_kinds_json, original_output_sha256, archived_at "
        "FROM evidence_node_external_archives ORDER BY extraction_run_id"
    ).fetchall()
    if not rows:
        return
    invalid_metadata: list[str] = []
    valid_receipts: list[ExternalArchiveReceipt] = []
    for (
        extraction_run_id,
        storage_relpath,
        archive_sha256,
        archived_node_count,
        archived_node_kinds_json,
        original_output_sha256,
        archived_at,
    ) in rows:
        run_id = str(extraction_run_id)
        try:
            relpath = str(storage_relpath)
            validate_archive_relpath(relpath)
            parsed_kinds: object = json.loads(str(archived_node_kinds_json))
            if (
                not isinstance(parsed_kinds, list)
                or not parsed_kinds
                or not all(
                    isinstance(kind, str) and kind for kind in cast(list[object], parsed_kinds)
                )
            ):
                raise EvidenceArchiveError("invalid archived_node_kinds_json")
            count = int(archived_node_count)
            sha_hex = str(archive_sha256)
            orig_sha = str(original_output_sha256)
            if (
                count <= 0
                or len(sha_hex) != 64
                or any(ch not in "0123456789abcdef" for ch in sha_hex)
                or len(orig_sha) != 64
                or any(ch not in "0123456789abcdef" for ch in orig_sha)
            ):
                raise EvidenceArchiveError("invalid archive receipt metadata")
            valid_receipts.append(
                ExternalArchiveReceipt(
                    extraction_run_id=run_id,
                    storage_relpath=relpath,
                    archive_sha256=sha_hex,
                    archived_node_count=count,
                    archived_node_kinds=tuple(cast(list[str], parsed_kinds)),
                    original_output_sha256=orig_sha,
                    archived_at=str(archived_at),
                )
            )
        except (EvidenceArchiveError, ValueError, TypeError, json.JSONDecodeError):
            invalid_metadata.append(run_id)
    _add(
        findings,
        code="EVIDENCE_ARCHIVE_INVALID_METADATA",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        count=len(invalid_metadata),
        query_context="evidence_node_external_archives receipt metadata validation",
        samples=tuple(invalid_metadata[: options.sample_limit]),
    )
    effective_state_root = (
        resolve_state_root_for_connection(
            conn,
            state_root=options.state_root,
            repo_root=options.repo_root,
        )
        if options.state_root is not None or options.verify_bytes
        else None
    )
    if effective_state_root is None:
        return
    invalid_files: list[str] = []
    for receipt in valid_receipts:
        try:
            verify_archive_receipt(effective_state_root, receipt)
        except EvidenceArchiveError:
            invalid_files.append(receipt.extraction_run_id)
    _add(
        findings,
        code="EVIDENCE_ARCHIVE_FILE_INVALID",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=len(invalid_files),
        query_context="evidence_node_external_archives on-disk archive verification",
        samples=tuple(invalid_files[: options.sample_limit]),
    )


def _audit_node_locator_hashes(
    conn: sqlite3.Connection, findings: list[IntegrityFinding], options: AuditOptions
) -> None:
    rows = conn.execute(
        "SELECT node_id, locator_json, locator_sha256 FROM evidence_nodes "
        "WHERE locator_json IS NOT NULL OR locator_sha256 IS NOT NULL ORDER BY node_id"
    ).fetchall()
    invalid = [
        str(node_id)
        for node_id, locator_json, locator_sha256 in rows
        if locator_json is None
        or locator_sha256 is None
        or hashlib.sha256(str(locator_json).encode("utf-8")).hexdigest() != str(locator_sha256)
    ]
    _add(
        findings,
        code="EVIDENCE_NODE_LOCATOR_HASH_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=len(invalid),
        query_context="evidence_nodes.locator_json SHA-256 equals locator_sha256",
        samples=tuple(invalid[: options.sample_limit]),
    )


def _audit_issuer_registry(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_ISSUER_REGISTRY_TABLES) & tables
    if not present:
        _add(
            findings,
            code="IDENTITY_REGISTRY_SCHEMA_ABSENT",
            severity=Severity.ADVISORY,
            remediation=RemediationClass.BACKFILL,
            count=1,
            query_context="sqlite_master issuer-registry table inventory",
            samples=("no canonical issuer-registry tables present",),
        )
        return
    missing = set(_ISSUER_REGISTRY_TABLES) - tables
    if missing:
        _add(
            findings,
            code="IDENTITY_REGISTRY_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master issuer-registry table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    evidence_count = (
        int(conn.execute("SELECT COUNT(*) FROM evidence_document_versions").fetchone()[0])
        if "evidence_document_versions" in tables
        else 0
    )
    inventory_count = (
        int(conn.execute("SELECT COUNT(*) FROM source_inventory_snapshots").fetchone()[0])
        if "source_inventory_snapshots" in tables
        else 0
    )
    entity_count = int(conn.execute("SELECT COUNT(*) FROM issuer_entities").fetchone()[0])
    if (evidence_count or inventory_count) and not entity_count:
        _add(
            findings,
            code="IDENTITY_REGISTRY_UNINITIALIZED",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.BACKFILL,
            count=1,
            query_context=(
                "issuer_entities empty while evidence_document_versions or "
                "source_inventory_snapshots is non-empty"
            ),
            samples=(f"evidence={evidence_count}|inventories={inventory_count}",),
        )
    if "evidence_document_versions" in tables:
        _query_finding(
            conn,
            findings,
            options,
            code="EVIDENCE_ISSUER_BINDING_MISSING",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.MANUAL,
            query=(
                "SELECT document.issuer_id, COUNT(*) "
                "FROM evidence_document_versions AS document "
                "LEFT JOIN issuer_entities AS canonical "
                "ON canonical.issuer_id = document.issuer_id "
                "LEFT JOIN v_legacy_issuer_bindings_current AS binding "
                "ON binding.recorded_issuer_id = document.issuer_id "
                "AND binding.outcome = 'selected' "
                "WHERE canonical.issuer_id IS NULL "
                "AND binding.canonical_issuer_id IS NULL "
                "GROUP BY document.issuer_id ORDER BY document.issuer_id"
            ),
        )
    if "source_inventory_snapshots" in tables:
        _query_finding(
            conn,
            findings,
            options,
            code="SOURCE_INVENTORY_ISSUER_NOT_CANONICAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.MANUAL,
            query=(
                "SELECT inventory.snapshot_id, inventory.issuer_id "
                "FROM source_inventory_snapshots AS inventory "
                "LEFT JOIN issuer_entities AS canonical "
                "ON canonical.issuer_id = inventory.issuer_id "
                "WHERE canonical.issuer_id IS NULL ORDER BY inventory.snapshot_id"
            ),
        )
        _query_finding(
            conn,
            findings,
            options,
            code="SOURCE_INVENTORY_AUTHORITY_SURFACE_MISSING",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.MANUAL,
            query=(
                "SELECT inventory.snapshot_id, inventory.issuer_id, inventory.source_kind "
                "FROM v_source_inventory_current AS inventory "
                "WHERE inventory.authoritative = 1 AND NOT EXISTS ("
                "SELECT 1 FROM v_issuer_authority_surfaces_current AS surface "
                "WHERE surface.issuer_id = inventory.issuer_id "
                "AND surface.status = 'verified' "
                "AND ((inventory.source_kind = 'sec_submissions' "
                "AND surface.surface_kind = 'sec_submissions' "
                "AND surface.source_url = inventory.source_url) "
                "OR (inventory.source_kind = 'ir_crawl' "
                "AND surface.surface_kind = 'ir_home' "
                "AND surface.source_url = inventory.source_url) "
                "OR (inventory.source_kind = 'earnings_events' "
                "AND surface.surface_kind IN ('earnings_feed', 'ir_events') "
                "AND surface.source_url = inventory.source_url))) "
                "ORDER BY inventory.snapshot_id"
            ),
        )
    if "expected_documents" in tables:
        _query_finding(
            conn,
            findings,
            options,
            code="EXPECTED_DOCUMENT_ISSUER_NOT_CANONICAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.MANUAL,
            query=(
                "SELECT expected.expected_document_id, expected.issuer_id "
                "FROM expected_documents AS expected "
                "LEFT JOIN issuer_entities AS canonical "
                "ON canonical.issuer_id = expected.issuer_id "
                "WHERE canonical.issuer_id IS NULL ORDER BY expected.expected_document_id"
            ),
        )
    _query_finding(
        conn,
        findings,
        options,
        code="ISSUER_IDENTIFIER_UNRESOLVED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key FROM v_issuer_identifier_resolutions_current "
            "WHERE outcome = 'unresolved' ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="ISSUER_IDENTIFIER_MATERIAL_DISSENT",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key FROM v_issuer_identifier_resolutions_current "
            "WHERE outcome = 'selected' AND material_dissent = 1 ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SECURITY_LISTING_UNRESOLVED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key FROM v_security_listing_resolutions_current "
            "WHERE outcome = 'unresolved' ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SECURITY_LISTING_MATERIAL_DISSENT",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key FROM v_security_listing_resolutions_current "
            "WHERE outcome = 'selected' AND material_dissent = 1 ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="LEGACY_ISSUER_BINDING_MATERIAL_DISSENT",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT recorded_issuer_id FROM v_legacy_issuer_bindings_current "
            "WHERE outcome = 'selected' AND material_dissent = 1 "
            "ORDER BY recorded_issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SCOPE_SEC_IDENTITY_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND scope.require_sec = 1 AND NOT EXISTS ("
            "SELECT 1 FROM v_issuer_identifiers_canonical AS identifier "
            "WHERE identifier.issuer_id = scope.issuer_id "
            "AND identifier.identifier_type = 'sec_cik') "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SCOPE_IR_AUTHORITY_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND scope.require_ir = 1 AND NOT EXISTS ("
            "SELECT 1 FROM v_issuer_authority_surfaces_current AS surface "
            "WHERE surface.issuer_id = scope.issuer_id "
            "AND surface.status = 'verified' "
            "AND surface.surface_kind IN ('ir_home', 'ir_archive', 'ir_events', "
            "'ir_presentations', 'ir_financials', 'ir_sec_filings')) "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )


def _audit_reporting_identity(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_REPORTING_IDENTITY_TABLES) & tables
    if not present:
        return
    missing = set(_REPORTING_IDENTITY_TABLES) - tables
    if missing:
        _add(
            findings,
            code="REPORTING_IDENTITY_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master reporting-identity table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    _query_finding(
        conn,
        findings,
        options,
        code="REPORTING_ENTITY_REGISTRY_UNINITIALIZED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND NOT EXISTS (SELECT 1 FROM reporting_entities AS entity "
            "WHERE entity.issuer_id = scope.issuer_id) "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="REPORTING_ENTITY_IDENTIFIER_UNRESOLVED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key "
            "FROM v_reporting_entity_identifier_resolutions_current "
            "WHERE outcome = 'unresolved' ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="REPORTING_ENTITY_IDENTIFIER_MATERIAL_DISSENT",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key "
            "FROM v_reporting_entity_identifier_resolutions_current "
            "WHERE outcome = 'selected' AND material_dissent = 1 "
            "ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SECURITY_IDENTIFIER_UNRESOLVED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key FROM v_security_identifier_resolutions_current "
            "WHERE outcome = 'unresolved' ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SECURITY_IDENTIFIER_MATERIAL_DISSENT",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution_key FROM v_security_identifier_resolutions_current "
            "WHERE outcome = 'selected' AND material_dissent = 1 "
            "ORDER BY resolution_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SCOPE_SOURCE_OBLIGATION_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND NOT EXISTS (SELECT 1 FROM v_source_obligations_current AS obligation "
            "WHERE obligation.issuer_id = scope.issuer_id "
            "AND obligation.obligation_state = 'required') "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SCOPE_REGULATOR_OBLIGATION_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND scope.require_sec = 1 AND NOT EXISTS ("
            "SELECT 1 FROM v_source_obligations_current AS obligation "
            "WHERE obligation.issuer_id = scope.issuer_id "
            "AND obligation.obligation_state = 'required' "
            "AND obligation.authority_kind IN ('sec_edgar', 'sedar_plus', 'edinet')) "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SCOPE_IR_OBLIGATION_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND scope.require_ir = 1 AND NOT EXISTS ("
            "SELECT 1 FROM v_source_obligations_current AS obligation "
            "WHERE obligation.issuer_id = scope.issuer_id "
            "AND obligation.obligation_state = 'required' "
            "AND obligation.authority_kind = 'issuer_publisher' "
            "AND obligation.document_family IN "
            "('issuer_financial_statements', 'issuer_presentations')) "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SCOPE_EARNINGS_OBLIGATION_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT scope.scope_key, scope.issuer_id "
            "FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.inclusion_state IN ('core', 'monitored') "
            "AND scope.require_earnings = 1 AND NOT EXISTS ("
            "SELECT 1 FROM v_source_obligations_current AS obligation "
            "WHERE obligation.issuer_id = scope.issuer_id "
            "AND obligation.obligation_state = 'required' "
            "AND obligation.document_family = 'issuer_earnings_materials') "
            "ORDER BY scope.scope_key, scope.issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SOURCE_OBLIGATION_ISSUER_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT obligation.obligation_revision_id "
            "FROM source_obligation_revisions AS obligation "
            "JOIN reporting_entities AS entity "
            "ON entity.reporting_entity_id = obligation.reporting_entity_id "
            "WHERE entity.issuer_id <> obligation.issuer_id "
            "ORDER BY obligation.obligation_revision_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SECURITY_REPORTING_ENTITY_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT security.security_id "
            "FROM securities AS security "
            "WHERE EXISTS (SELECT 1 FROM v_issuer_reporting_scope_current AS scope "
            "WHERE scope.issuer_id = security.issuer_id "
            "AND scope.inclusion_state IN ('core', 'monitored')) "
            "AND NOT EXISTS (SELECT 1 FROM v_security_reporting_entities_current AS relation "
            "WHERE relation.security_id = security.security_id) "
            "ORDER BY security.security_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SECURITY_REPORTING_ENTITY_ISSUER_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT relation.relationship_revision_id "
            "FROM security_reporting_entity_revisions AS relation "
            "JOIN securities AS security ON security.security_id = relation.security_id "
            "JOIN reporting_entities AS entity "
            "ON entity.reporting_entity_id = relation.reporting_entity_id "
            "WHERE security.issuer_id <> entity.issuer_id "
            "ORDER BY relation.relationship_revision_id"
        ),
    )


def _audit_evidence_subject_bindings(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    if "recorded_subject_binding_revisions" not in tables:
        return
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_SUBJECT_BINDING_UNRESOLVED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT binding.recorded_issuer_id "
            "FROM v_recorded_subject_bindings_current AS binding "
            "WHERE binding.outcome = 'unresolved' AND EXISTS ("
            "SELECT 1 FROM evidence_document_versions AS document "
            "WHERE document.issuer_id = binding.recorded_issuer_id) "
            "ORDER BY binding.recorded_issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_SUBJECT_BINDING_MATERIAL_DISSENT",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT recorded_issuer_id "
            "FROM v_recorded_subject_bindings_current "
            "WHERE outcome = 'selected' AND material_dissent = 1 "
            "ORDER BY recorded_issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_SUBJECT_BINDING_AMBIGUOUS",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT binding.recorded_issuer_id "
            "FROM v_legacy_issuer_bindings_current AS binding "
            "WHERE binding.outcome = 'selected' "
            "AND EXISTS (SELECT 1 FROM evidence_document_versions AS document "
            "WHERE document.issuer_id = binding.recorded_issuer_id) "
            "AND 1 < (SELECT COUNT(*) FROM reporting_entities AS entity "
            "WHERE entity.issuer_id = binding.canonical_issuer_id) "
            "AND NOT EXISTS ("
            "SELECT 1 FROM v_recorded_subject_bindings_current AS subject "
            "WHERE subject.recorded_issuer_id = binding.recorded_issuer_id "
            "AND subject.outcome = 'selected') "
            "ORDER BY binding.recorded_issuer_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_SUBJECT_REPORTING_ISSUER_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT binding.binding_revision_id "
            "FROM recorded_subject_binding_revisions AS binding "
            "LEFT JOIN reporting_entities AS entity "
            "ON entity.reporting_entity_id = binding.reporting_entity_id "
            "WHERE binding.reporting_entity_id IS NOT NULL "
            "AND (entity.reporting_entity_id IS NULL "
            "OR entity.issuer_id <> binding.issuer_id) "
            "ORDER BY binding.binding_revision_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_SUBJECT_SECURITY_ISSUER_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT binding.binding_revision_id "
            "FROM recorded_subject_binding_revisions AS binding "
            "LEFT JOIN securities AS security "
            "ON security.security_id = binding.security_id "
            "WHERE binding.security_id IS NOT NULL "
            "AND (security.security_id IS NULL "
            "OR security.issuer_id <> binding.issuer_id) "
            "ORDER BY binding.binding_revision_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_SUBJECT_RELATIONSHIP_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT binding.binding_revision_id "
            "FROM recorded_subject_binding_revisions AS binding "
            "WHERE binding.reporting_entity_id IS NOT NULL "
            "AND binding.security_id IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM v_security_reporting_entities_current AS relation "
            "WHERE relation.security_id = binding.security_id "
            "AND relation.reporting_entity_id = binding.reporting_entity_id) "
            "ORDER BY binding.binding_revision_id"
        ),
    )


def _audit_blob_bytes(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    if "evidence_content_blobs" not in tables:
        return
    columns = _columns(conn, "evidence_content_blobs")
    if not {"sha256", "byte_size", "storage_uri"} <= columns:
        return
    roots = (
        (() if options.repo_root is None else (options.repo_root,))
        + (() if options.state_root is None else (options.state_root,))
        + options.content_roots
    )
    assert roots
    budget = options.max_verify_bytes
    consumed = 0
    absent: list[str] = []
    mismatched: list[str] = []
    unsafe: list[str] = []
    exhausted: list[str] = []
    rows = conn.execute(
        "SELECT sha256, byte_size, storage_uri FROM evidence_content_blobs ORDER BY sha256"
    ).fetchall()
    for sha256, byte_size, storage_uri in rows:
        size = int(byte_size)
        label = str(sha256)
        if consumed + size > budget:
            exhausted.append(label)
            continue
        path = _local_storage_path(str(storage_uri), roots)
        if path is None:
            unsafe.append(label)
            continue
        if not path.is_file():
            absent.append(label)
            continue
        consumed += size
        actual_size = path.stat().st_size
        actual_sha256 = _sha256_file(path)
        if actual_size != size or actual_sha256 != label:
            mismatched.append(label)
    _add(
        findings,
        code="BLOB_STORAGE_URI_UNSAFE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        count=len(unsafe),
        query_context="file storage URI constrained to explicit content roots",
        samples=tuple(unsafe[: options.sample_limit]),
    )
    _add(
        findings,
        code="BLOB_BYTES_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=len(absent),
        query_context="evidence_content_blobs.storage_uri existence",
        samples=tuple(absent[: options.sample_limit]),
    )
    _add(
        findings,
        code="BLOB_BYTES_HASH_OR_SIZE_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=len(mismatched),
        query_context="evidence_content_blobs SHA-256 and byte_size",
        samples=tuple(mismatched[: options.sample_limit]),
    )
    _add(
        findings,
        code="BLOB_BYTE_BUDGET_EXHAUSTED",
        severity=Severity.ADVISORY,
        remediation=RemediationClass.BACKFILL,
        count=len(exhausted),
        query_context=f"max_verify_bytes={budget}",
        samples=tuple(exhausted[: options.sample_limit]),
    )


def _local_storage_path(storage_uri: str, content_roots: tuple[Path, ...]) -> Path | None:
    parsed = urlparse(storage_uri)
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
        return None
    decoded_path = unquote(parsed.path)
    # ``Path.as_uri`` serializes a Windows drive as ``/C:/...``.  Stripping
    # that URI-only leading slash is necessary before pathlib resolves it.
    if len(decoded_path) >= 3 and decoded_path[0] == "/" and decoded_path[2] == ":":
        decoded_path = decoded_path[1:]
    path = Path(decoded_path).resolve()
    for content_root in content_roots:
        try:
            path.relative_to(content_root.resolve())
        except ValueError:
            continue
        return path
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _audit_evidence_replica_links(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_REPLICA_TABLES) & tables
    if not present:
        return
    missing = set(_REPLICA_TABLES) - tables
    if missing:
        _add(
            findings,
            code="EVIDENCE_REPLICA_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master evidence-replica table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_BLOB_NO_PRESENT_LOCATION",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT blob.sha256 FROM evidence_content_blobs AS blob "
            "LEFT JOIN v_evidence_blob_locations_current AS location "
            "ON location.blob_sha256 = blob.sha256 AND location.availability_state = 'present' "
            "WHERE location.location_observation_id IS NULL ORDER BY blob.sha256"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_LOCATION_VERIFICATION_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT location.location_observation_id "
            "FROM evidence_blob_location_observations AS location "
            "JOIN evidence_content_blobs AS blob ON blob.sha256 = location.blob_sha256 "
            "WHERE (location.verified_sha256 IS NOT NULL "
            "AND location.verified_sha256 <> location.blob_sha256) "
            "OR (location.verified_byte_size IS NOT NULL "
            "AND location.verified_byte_size <> blob.byte_size) "
            "ORDER BY location.location_observation_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_LOCATION_REVISION_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT location.location_observation_id "
            "FROM evidence_blob_location_observations AS location "
            "LEFT JOIN evidence_blob_location_observations AS prior "
            "ON prior.location_observation_id = location.supersedes_location_observation_id "
            "AND prior.blob_sha256 = location.blob_sha256 "
            "AND prior.storage_uri = location.storage_uri "
            "AND prior.location_sequence = location.location_sequence - 1 "
            "WHERE (location.location_sequence = 1 "
            "AND location.supersedes_location_observation_id IS NOT NULL) "
            "OR (location.location_sequence > 1 AND prior.location_observation_id IS NULL) "
            "ORDER BY location.location_observation_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_DOCUMENT_PRIMARY_LINK_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT document.document_version_id "
            "FROM evidence_document_versions AS document "
            "LEFT JOIN evidence_document_observation_links AS link "
            "ON link.document_version_id = document.document_version_id "
            "AND link.observation_id = document.observation_id AND link.link_kind = 'primary' "
            "WHERE link.link_id IS NULL ORDER BY document.document_version_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EVIDENCE_DOCUMENT_LINK_BLOB_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT link.link_id FROM evidence_document_observation_links AS link "
            "JOIN evidence_document_versions AS document "
            "ON document.document_version_id = link.document_version_id "
            "JOIN evidence_source_observations AS observation "
            "ON observation.observation_id = link.observation_id "
            "WHERE document.blob_sha256 <> observation.blob_sha256 "
            "OR (link.link_kind = 'primary' AND document.observation_id <> link.observation_id) "
            "ORDER BY link.link_id"
        ),
    )


def _audit_source_coverage(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_SOURCE_COVERAGE_TABLES) & tables
    if not present:
        return
    missing = set(_SOURCE_COVERAGE_TABLES) - tables
    if missing:
        _add(
            findings,
            code="SOURCE_COVERAGE_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master source-coverage table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    _query_finding(
        conn,
        findings,
        options,
        code="SOURCE_COVERAGE_UNINITIALIZED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT document.document_version_id "
            "FROM evidence_document_versions AS document "
            "WHERE NOT EXISTS (SELECT 1 FROM source_inventory_snapshots) "
            "ORDER BY document.document_version_id LIMIT 1"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SOURCE_INVENTORY_INCOMPLETE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT snapshot_id, inventory_key, outcome FROM v_source_inventory_current "
            "WHERE outcome <> 'succeeded' ORDER BY inventory_key"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SOURCE_INVENTORY_REVISION_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT snapshot.snapshot_id FROM source_inventory_snapshots AS snapshot "
            "LEFT JOIN source_inventory_snapshots AS prior "
            "ON prior.snapshot_id = snapshot.supersedes_snapshot_id "
            "AND prior.inventory_key = snapshot.inventory_key "
            "AND prior.revision = snapshot.revision - 1 "
            "WHERE (snapshot.revision = 1 AND snapshot.supersedes_snapshot_id IS NOT NULL) "
            "OR (snapshot.revision > 1 AND prior.snapshot_id IS NULL) "
            "ORDER BY snapshot.snapshot_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EXPECTED_DOCUMENT_UNASSESSED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT expected.expected_document_id FROM v_expected_documents_current AS expected "
            "LEFT JOIN v_source_coverage_current AS assessment "
            "ON assessment.expected_document_id = expected.expected_document_id "
            "WHERE assessment.assessment_id IS NULL ORDER BY expected.expected_document_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SOURCE_COVERAGE_NOT_INDEXED",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT expected.expected_document_id, assessment.coverage_status "
            "FROM v_expected_documents_current AS expected "
            "JOIN v_source_coverage_current AS assessment "
            "ON assessment.expected_document_id = expected.expected_document_id "
            "WHERE assessment.coverage_status <> 'indexed' "
            "ORDER BY expected.expected_document_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="SOURCE_COVERAGE_REVISION_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT assessment.assessment_id "
            "FROM source_coverage_assessments AS assessment "
            "LEFT JOIN source_coverage_assessments AS prior "
            "ON prior.assessment_id = assessment.supersedes_assessment_id "
            "AND prior.expected_document_id = assessment.expected_document_id "
            "AND prior.revision = assessment.revision - 1 "
            "WHERE (assessment.revision = 1 "
            "AND assessment.supersedes_assessment_id IS NOT NULL) "
            "OR (assessment.revision > 1 AND prior.assessment_id IS NULL) "
            "ORDER BY assessment.assessment_id"
        ),
    )


def _audit_expectation_lifecycle(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    if "expected_document_lifecycle_revisions" not in tables:
        return
    _query_finding(
        conn,
        findings,
        options,
        code="EXPECTED_DOCUMENT_LIFECYCLE_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT expected.expected_document_id FROM expected_documents AS expected "
            "JOIN source_inventory_snapshots AS inventory "
            "ON inventory.snapshot_id = expected.snapshot_id "
            "LEFT JOIN expected_document_lifecycle_revisions AS lifecycle "
            "ON lifecycle.source_inventory_snapshot_id = inventory.snapshot_id "
            "AND lifecycle.expected_document_key = expected.expected_document_key "
            "AND lifecycle.expected_document_id = expected.expected_document_id "
            "AND lifecycle.status = 'expected' "
            "WHERE lifecycle.lifecycle_id IS NULL ORDER BY expected.expected_document_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="EXPECTED_DOCUMENT_LIFECYCLE_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT lifecycle.lifecycle_id "
            "FROM expected_document_lifecycle_revisions AS lifecycle "
            "LEFT JOIN expected_document_lifecycle_revisions AS prior "
            "ON prior.lifecycle_id = lifecycle.supersedes_lifecycle_id "
            "AND prior.inventory_key = lifecycle.inventory_key "
            "AND prior.expected_document_key = lifecycle.expected_document_key "
            "AND prior.revision = lifecycle.revision - 1 "
            "WHERE (lifecycle.revision = 1 "
            "AND lifecycle.supersedes_lifecycle_id IS NOT NULL) "
            "OR (lifecycle.revision > 1 AND prior.lifecycle_id IS NULL) "
            "ORDER BY lifecycle.lifecycle_id"
        ),
    )


def _audit_observation_resolution(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_RESOLUTION_TABLES) & tables
    if not present:
        return
    if set(_RESOLUTION_TABLES) - tables:
        _add(
            findings,
            code="OBSERVATION_RESOLUTION_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(set(_RESOLUTION_TABLES) - tables),
            query_context="sqlite_master observation-resolution table inventory",
            samples=tuple(sorted(set(_RESOLUTION_TABLES) - tables)[: options.sample_limit]),
        )
        return
    _query_finding(
        conn,
        findings,
        options,
        code="REPORTED_OBSERVATION_EVIDENCE_ANCHOR_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "SELECT observation_id FROM reported_observations AS observation LEFT JOIN evidence_nodes AS node "
            "ON node.node_id = observation.evidence_node_id WHERE node.node_id IS NULL ORDER BY observation_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="REPORTED_OBSERVATION_VALUE_OR_CLOCK_INVALID",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT observation_id FROM reported_observations WHERE "
            "(numeric_value IS NULL AND text_value IS NULL) OR (numeric_value IS NOT NULL AND text_value IS NOT NULL) "
            "OR (numeric_value IS NOT NULL AND unit IS NULL) "
            "OR (numeric_value IS NOT NULL AND unit = 'currency' AND currency IS NULL) "
            "OR recorded_at < available_at ORDER BY observation_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="RESOLUTION_SELECTED_MEMBERSHIP_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT revision.resolution_id FROM observation_resolution_revisions AS revision "
            "LEFT JOIN observation_resolution_candidates AS candidate ON candidate.resolution_id = revision.resolution_id "
            "AND candidate.observation_id = revision.selected_observation_id WHERE candidate.observation_id IS NULL ORDER BY revision.resolution_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="RESOLUTION_REVISION_CHAIN_BROKEN",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT revision.resolution_id FROM observation_resolution_revisions AS revision "
            "LEFT JOIN observation_resolution_revisions AS prior ON prior.resolution_id = revision.supersedes_resolution_id "
            "AND prior.logical_key = revision.logical_key AND prior.revision = revision.revision - 1 "
            "WHERE (revision.revision = 1 AND revision.supersedes_resolution_id IS NOT NULL) "
            "OR (revision.revision > 1 AND prior.resolution_id IS NULL) ORDER BY revision.resolution_id"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="RESOLUTION_CANDIDATE_PARENT_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        query=(
            "SELECT candidate.resolution_id, candidate.observation_id FROM observation_resolution_candidates AS candidate "
            "LEFT JOIN observation_resolution_revisions AS revision ON revision.resolution_id = candidate.resolution_id "
            "WHERE revision.resolution_id IS NULL ORDER BY candidate.resolution_id, candidate.observation_id"
        ),
    )
    expected_finality = "trg_observation_resolution_candidates_finalized"
    has_finality = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?", (expected_finality,)
    ).fetchone()
    if has_finality is None:
        _add(
            findings,
            code="RESOLUTION_CANDIDATE_FINALITY_TRIGGER_MISSING",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=1,
            query_context="sqlite_master trigger inventory",
            samples=(expected_finality,),
        )


def _audit_fact_compatibility_drift(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> FactCompatibilityAuditScope:
    effective_at = options.fact_drift_effective_at
    known_at = options.fact_drift_known_at
    if effective_at is None or known_at is None:
        raise ValueError("fact compatibility drift cutoffs are required")
    reports: list[FactCompatibilityAuditTable] = []
    conn.execute("SAVEPOINT fact_compatibility_audit_read")
    try:
        for fact_table in ("financial_facts", "kpi_facts"):
            if fact_table not in tables:
                receipt = None
            else:
                try:
                    receipt = diagnose_fact_compatibility_drift_as_known(
                        conn,
                        fact_table=fact_table,
                        effective_at=effective_at,
                        known_at=known_at,
                        sample_limit=options.sample_limit,
                    )
                except HistoricalFactAuthorityUnavailableError:
                    receipt = None
            if receipt is None:
                reports.append(
                    FactCompatibilityAuditTable(
                        fact_table=fact_table,
                        status="unavailable",
                        scanned_count=None,
                        selected_count=None,
                        drift_count=None,
                        sample_complete=None,
                    )
                )
                _add(
                    findings,
                    code=f"{fact_table.upper()}_AS_KNOWN_COMPATIBILITY_DRIFT_UNAVAILABLE",
                    severity=Severity.BLOCKER,
                    remediation=RemediationClass.HARD_STOP,
                    count=1,
                    query_context="as-known drift total unavailable; 1 audit unable to run",
                    samples=(),
                )
                continue
            reports.append(
                FactCompatibilityAuditTable(
                    fact_table=fact_table,
                    status="complete",
                    scanned_count=receipt.scanned_count,
                    selected_count=receipt.selected_count,
                    drift_count=receipt.drift_count,
                    sample_complete=receipt.sample_complete,
                )
            )
            _add(
                findings,
                code=f"{fact_table.upper()}_AS_KNOWN_COMPATIBILITY_DRIFT",
                severity=Severity.BLOCKER,
                remediation=RemediationClass.MANUAL,
                count=receipt.drift_count,
                query_context="same canonical as-known selection; drift count is complete",
                samples=tuple(sample.model_dump_json() for sample in receipt.samples),
            )
    finally:
        conn.execute("RELEASE SAVEPOINT fact_compatibility_audit_read")
    return FactCompatibilityAuditScope(
        mode="drift_only" if options.fact_drift_only else "full",
        effective_at=effective_at,
        known_at=known_at,
        sample_limit=options.sample_limit,
        tables=tuple(reports),
    )


def _audit_fact_resolution_cutover(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_FACT_RESOLUTION_CUTOVER_TABLES) & tables
    if not present:
        return
    missing = set(_FACT_RESOLUTION_CUTOVER_TABLES) - tables
    if missing:
        _add(
            findings,
            code="FACT_RESOLUTION_CUTOVER_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master fact-resolution cutover table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    for fact_table in ("financial_facts", "kpi_facts"):
        if fact_table not in tables:
            continue
        _query_finding(
            conn,
            findings,
            options,
            code=f"{fact_table.upper()}_OBSERVATION_MISSING",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.BACKFILL,
            query=(
                f"SELECT '{fact_table}:' || fact.id FROM {fact_table} AS fact "  # nosec B608 -- trusted internal SQL shape; values remain bound
                "WHERE NOT EXISTS (SELECT 1 FROM fact_observation_revisions AS link "
                f"WHERE link.fact_table = '{fact_table}' AND link.fact_row_id = fact.id) "
                "ORDER BY fact.id"
            ),
        )
        required_triggers = tuple(
            f"trg_{fact_table}_observation_{suffix}" for suffix in ("insert", "update", "delete")
        )
        absent = tuple(
            trigger
            for trigger in required_triggers
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                (trigger,),
            ).fetchone()
            is None
        )
        _add(
            findings,
            code=f"{fact_table.upper()}_CAPTURE_TRIGGER_MISSING",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(absent),
            query_context="sqlite_master fact observation capture trigger inventory",
            samples=absent[: options.sample_limit],
        )
    binding_match = (
        "AND NOT EXISTS ("
        "SELECT 1 FROM legacy_document_evidence_binding_revisions AS binding "
        "WHERE binding.legacy_document_id = link.source_document_id "
        "AND binding.document_version_id = version.document_version_id "
        "AND binding.evidence_node_id = observation.evidence_node_id)"
        if "legacy_document_evidence_binding_revisions" in tables
        else ""
    )
    _query_finding(
        conn,
        findings,
        options,
        code="FACT_OBSERVATION_EVIDENCE_DOCUMENT_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        query=(
            "SELECT link.fact_table || ':' || link.fact_row_id || ':r' || link.fact_revision "  # nosec B608 -- trusted internal SQL shape; values remain bound
            "FROM fact_observation_revisions AS link "
            "JOIN reported_observations AS observation USING (observation_id) "
            "JOIN evidence_nodes AS node ON node.node_id = observation.evidence_node_id "
            "JOIN evidence_extraction_runs AS run "
            "ON run.extraction_run_id = node.extraction_run_id "
            "JOIN evidence_document_versions AS version "
            "ON version.document_version_id = run.document_version_id "
            "WHERE (version.legacy_document_id IS NULL "
            "OR version.legacy_document_id <> link.source_document_id) "
            f"{binding_match} "
            "ORDER BY link.fact_table, link.fact_row_id, link.fact_revision"
        ),
    )
    _query_finding(
        conn,
        findings,
        options,
        code="FACT_CURRENT_CANDIDATE_SET_INCOMPLETE",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=_FACT_CURRENT_CANDIDATE_SET_INCOMPLETE_QUERY,
    )
    _query_finding(
        conn,
        findings,
        options,
        code="FACT_RESOLUTION_UNRESOLVED_MATERIAL",
        severity=Severity.WARNING,
        remediation=RemediationClass.MANUAL,
        query=(
            "SELECT resolution.logical_key FROM v_observation_resolution_current AS resolution "
            "JOIN fact_resolution_outcomes AS outcome USING (resolution_id) "
            "WHERE outcome.resolution_status = 'unresolved_material' "
            "ORDER BY resolution.logical_key"
        ),
    )
    digest_mismatch_count, digest_mismatches = fact_resolution_digest_mismatches(
        conn,
        sample_limit=options.sample_limit,
    )
    _add(
        findings,
        code="FACT_RESOLUTION_CANDIDATE_DIGEST_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=digest_mismatch_count,
        query_context="recomputed complete fact resolution candidate-set digest",
        samples=digest_mismatches,
    )


def fact_resolution_digest_mismatches(
    conn: sqlite3.Connection,
    *,
    sample_limit: int,
) -> tuple[int, tuple[str, ...]]:
    """Recompute every candidate-set digest with one ordered streaming query."""

    rows = conn.execute(
        "SELECT outcome.resolution_id, outcome.candidate_set_sha256, "
        "candidate.observation_id "
        "FROM fact_resolution_outcomes AS outcome "
        "LEFT JOIN observation_resolution_candidates AS candidate "
        "ON candidate.resolution_id = outcome.resolution_id "
        "ORDER BY outcome.resolution_id, candidate.observation_id"
    )
    current_id: str | None = None
    current_expected = ""
    current_digest = hashlib.sha256()
    has_candidate = False
    mismatch_count = 0
    samples: list[str] = []

    def finalize() -> None:
        nonlocal mismatch_count
        if current_id is None or current_digest.hexdigest() == current_expected:
            return
        mismatch_count += 1
        if len(samples) < sample_limit:
            samples.append(current_id)

    while batch := rows.fetchmany(8192):
        for row in batch:
            resolution_id = str(row[0])
            if resolution_id != current_id:
                finalize()
                current_id = resolution_id
                current_expected = str(row[1])
                current_digest = hashlib.sha256()
                has_candidate = False
            if row[2] is None:
                continue
            if has_candidate:
                current_digest.update(b"\0")
            current_digest.update(str(row[2]).encode())
            has_candidate = True
    finalize()
    return mismatch_count, tuple(samples)


def _audit_fact_match_proofs(
    conn: sqlite3.Connection,
    tables: set[str],
    findings: list[IntegrityFinding],
    options: AuditOptions,
) -> None:
    present = set(_FACT_MATCH_PROOF_TABLES) & tables
    if not present:
        return
    missing = set(_FACT_MATCH_PROOF_TABLES) - tables
    if missing:
        _add(
            findings,
            code="FACT_MATCH_PROOF_SCHEMA_PARTIAL",
            severity=Severity.BLOCKER,
            remediation=RemediationClass.HARD_STOP,
            count=len(missing),
            query_context="sqlite_master fact-match proof table inventory",
            samples=tuple(sorted(missing)[: options.sample_limit]),
        )
        return
    required_views = (
        "v_legacy_fact_evidence_matches_current",
        "v_legacy_fact_evidence_matches_accepted_current",
        "v_fact_observation_match_proofs_current_valid",
    )
    absent_views = tuple(
        view
        for view in required_views
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'view' AND name = ?",
            (view,),
        ).fetchone()
        is None
    )
    _add(
        findings,
        code="FACT_MATCH_PROOF_VIEW_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        count=len(absent_views),
        query_context="sqlite_master fact-match proof view inventory",
        samples=absent_views[: options.sample_limit],
    )
    if absent_views:
        return
    required_match_triggers = (
        "trg_legacy_fact_evidence_match_revisions_binding_current",
        "trg_legacy_fact_evidence_match_revisions_knowledge_clock",
        "trg_legacy_fact_evidence_match_revisions_accepted_candidate",
        "trg_legacy_fact_evidence_match_revisions_financial_facts_scope",
        "trg_legacy_fact_evidence_match_revisions_kpi_facts_scope",
        "trg_legacy_fact_evidence_match_revisions_financial_facts_accepted_update",
        "trg_legacy_fact_evidence_match_revisions_financial_facts_accepted_delete",
        "trg_legacy_fact_evidence_match_revisions_kpi_facts_accepted_update",
        "trg_legacy_fact_evidence_match_revisions_kpi_facts_accepted_delete",
        "trg_fact_observation_match_proofs_validate",
    )
    absent_triggers = tuple(
        trigger
        for trigger in required_match_triggers
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?",
            (trigger,),
        ).fetchone()
        is None
    )
    _add(
        findings,
        code="FACT_MATCH_PROOF_GUARD_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        count=len(absent_triggers),
        query_context="sqlite_master fact-match proof guard inventory",
        samples=absent_triggers[: options.sample_limit],
    )
    capture_gates_missing: list[str] = []
    for fact_table in ("financial_facts", "kpi_facts"):
        for suffix in ("insert", "update"):
            trigger = f"trg_{fact_table}_observation_{suffix}"
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                (trigger,),
            ).fetchone()
            sql = "" if row is None else str(row[0])
            if " WHEN " not in sql or "sec_companyfacts" not in sql:
                capture_gates_missing.append(trigger)
    _add(
        findings,
        code="COMPANYFACTS_CAPTURE_GATE_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.HARD_STOP,
        count=len(capture_gates_missing),
        query_context="CompanyFacts match-gated fact capture trigger inventory",
        samples=tuple(capture_gates_missing[: options.sample_limit]),
    )
    digest_count, digest_samples, canonical_count, canonical_samples = fact_match_json_mismatches(
        conn, sample_limit=options.sample_limit
    )
    _add(
        findings,
        code="FACT_MATCH_JSON_DIGEST_MISMATCH",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=digest_count,
        query_context="recomputed fact-match JSON digests",
        samples=digest_samples,
    )
    _add(
        findings,
        code="FACT_MATCH_JSON_NONCANONICAL",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.REINGEST,
        count=canonical_count,
        query_context="canonical fact-match JSON serialization",
        samples=canonical_samples,
    )
    _query_finding(
        conn,
        findings,
        options,
        code="COMPANYFACTS_CURRENT_OBSERVATION_MATCH_PROOF_MISSING",
        severity=Severity.BLOCKER,
        remediation=RemediationClass.BACKFILL,
        query=(
            "WITH current_links AS MATERIALIZED ("
            "SELECT link.* FROM fact_observation_revisions AS link "
            "WHERE NOT EXISTS (SELECT 1 FROM fact_observation_revisions AS newer "
            "WHERE newer.fact_table = link.fact_table "
            "AND newer.fact_row_id = link.fact_row_id "
            "AND newer.fact_revision > link.fact_revision)) "
            "SELECT link.fact_table || ':' || link.fact_row_id || ':r' || "
            "link.fact_revision FROM current_links AS link "
            "JOIN v_legacy_document_evidence_bindings_current AS binding "
            "ON binding.legacy_document_id = link.source_document_id "
            "JOIN evidence_document_versions AS document "
            "ON document.document_version_id = binding.document_version_id "
            "JOIN evidence_source_observations AS source "
            "ON source.observation_id = document.observation_id "
            "WHERE source.source_kind = 'sec_companyfacts' "
            "AND NOT EXISTS ("
            "SELECT 1 FROM v_fact_observation_match_proofs_current_valid AS proof "
            "WHERE proof.observation_id = link.observation_id) "
            "ORDER BY link.fact_table, link.fact_row_id, link.fact_revision"
        ),
    )


def fact_match_json_mismatches(
    conn: sqlite3.Connection,
    *,
    sample_limit: int,
) -> tuple[int, tuple[str, ...], int, tuple[str, ...]]:
    """Recompute every JSON-backed 0235 digest and canonical representation.

    Rows compacted via ``compact_evidence_and_coverage.py --compact-legacy-match-blobs``
    (``compacted_at IS NOT NULL`` on ``outcome = 'accepted'``) intentionally clear
    ``fact_payload_json``, ``candidate_manifest_json``, and ``original_locator_json``
    while retaining their 64-hex SHA-256 digests and ``relocated_locator_json``.
    """
    match_cols = {
        str(col[1])
        for col in conn.execute(
            "PRAGMA table_info(legacy_fact_evidence_match_revisions)"
        ).fetchall()
    }
    compacted_select = "compacted_at" if "compacted_at" in match_cols else "NULL"
    rows = conn.execute(
        "SELECT match_revision_id, fact_payload_json, "
        "fact_payload_fingerprint_sha256, original_locator_json, "
        "original_locator_sha256, relocated_locator_json, "
        "relocated_locator_sha256, candidate_manifest_json, "
        f"candidate_manifest_sha256, {compacted_select} "  # nosec B608
        "FROM legacy_fact_evidence_match_revisions "
        "ORDER BY match_revision_id"
    )
    digest_count = 0
    canonical_count = 0
    digest_samples: list[str] = []
    canonical_samples: list[str] = []
    compactable_fields = frozenset({"fact_payload", "original_locator", "candidate_manifest"})
    while batch := rows.fetchmany(8192):
        for row in batch:
            revision_id = str(row[0])
            is_compacted = row[9] is not None
            fields = (
                ("fact_payload", row[1], row[2]),
                ("original_locator", row[3], row[4]),
                ("relocated_locator", row[5], row[6]),
                ("candidate_manifest", row[7], row[8]),
            )
            row_digest_bad = False
            row_canonical_bad = False
            for field_name, raw_value, expected_value in fields:
                if raw_value is None and expected_value is None:
                    continue
                if (
                    is_compacted
                    and field_name in compactable_fields
                    and raw_value is None
                    and isinstance(expected_value, str)
                    and len(expected_value) == 64
                    and all(ch in "0123456789abcdef" for ch in expected_value)
                ):
                    continue
                if raw_value is None or expected_value is None:
                    row_digest_bad = True
                    continue
                raw = str(raw_value)
                if hashlib.sha256(raw.encode()).hexdigest() != str(expected_value):
                    row_digest_bad = True
                try:
                    decoded = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    row_canonical_bad = True
                    continue
                canonical = json.dumps(
                    decoded,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                if canonical != raw:
                    row_canonical_bad = True
            if row_digest_bad:
                digest_count += 1
                if len(digest_samples) < sample_limit:
                    digest_samples.append(revision_id)
            if row_canonical_bad:
                canonical_count += 1
                if len(canonical_samples) < sample_limit:
                    canonical_samples.append(revision_id)
    return (
        digest_count,
        tuple(digest_samples),
        canonical_count,
        tuple(canonical_samples),
    )


def _canonical_commitment_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _canonical_datetime(value: object) -> str:
    return datetime.fromisoformat(str(value)).isoformat()


def _audit_utc_datetime(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
