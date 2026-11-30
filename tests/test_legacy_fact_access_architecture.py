"""Freeze legacy fact mutation seams while the v2 plane takes ownership.

The allowlists are migration debt, not approved extension points.  Removing an
entry is always allowed; adding one requires an explicit architecture decision.
Migrations are excluded because their historical data-shaping SQL is separately
versioned and reviewed.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_ROOTS = (ROOT / "src", ROOT / "execution")
# The kernel (src/kernel) is independent of legacy and enforces its own SQL boundary
# in src/kernel/tests; these legacy scanners skip it.
KERNEL = ROOT / "src" / "kernel"

_DIRECT_MUTATION = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)"
    r"\s+(financial_facts|kpi_facts)\b",
    re.IGNORECASE,
)
_DYNAMIC_MUTATION = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)"
    r"\s+\{(?:table|fact_table)\}",
    re.IGNORECASE,
)
_LEGACY_RESTATEMENT_HELPERS = re.compile(
    r"\b(?:insert_with_restatement_detection|"
    r"insert_kpi_with_restatement_detection)\b"
)
_DIRECT_READ = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:financial_facts|kpi_facts)\b",
    re.IGNORECASE,
)

# Pre-v2 mutation debt. New general production code must use SourceFactRepository.
_DIRECT_MUTATION_DEBT = frozenset(
    {
        "execution/db_gc.py",
        "src/ir_pipeline/ingest.py",
        "src/pipeline/kpi_persistence.py",
        "src/pipeline/restatement_detector.py",
    }
)


@dataclass(frozen=True)
class _GovernedRepairMutationSurface:
    function_name: str
    mutation_count: int
    retirement_criterion: str


# One exact, append-only correction seam remains at the legacy boundary until
# canonical source facts own KPI persistence. It is not a general extension
# point: the test below freezes its function, write count, and retirement gate.
_GOVERNED_REPAIR_MUTATION_SURFACES = {
    "src/pipeline/kpi_source_review.py": _GovernedRepairMutationSurface(
        function_name="insert_source_reviewed_kpi_supersession",
        mutation_count=1,
        retirement_criterion=(
            "Retire after source-reviewed KPI corrections write directly to the canonical "
            "source-fact plane and the legacy kpi_facts projection is trigger-owned."
        ),
    )
}
_DYNAMIC_MUTATION_DEBT = frozenset({"src/pipeline/confidence.py"})
_RESTATEMENT_HELPER_DEBT = frozenset(
    {
        "src/compute/_common.py",
        "src/compute/fmp_derived_kpis.py",
        "src/compute/metrics_engine/io.py",
        "src/pipeline/kpi_persistence.py",
        "src/pipeline/restatement_detector.py",
        "src/pipeline/sec_fpi_ingest.py",
        "src/pipeline/sec_xbrl.py",
    }
)
AUDITED_LEGACY_FACT_READS = {
    # The source-reviewed repair executor deliberately checks the old row,
    # supersession head, exact inserted successor, replay head, crash-recovery
    # postcondition, and quarantined-old invariant at the legacy boundary. These are repair guards,
    # not an analytical/product reader, and remain frozen here until cutover.
    "execution/apply_kpi_semantic_refresh.py": 7,
    "execution/daily_fetch_and_brief.py": 2,
    # The eighth literal is an EXPLAIN QUERY PLAN safety probe that proves the
    # supersedes self-FK lookup uses the migration-owned index before deletion;
    # it does not fetch domain rows.
    # The ninth read is the surviving-fact NOT EXISTS guard on the
    # attempts-grid cascade (2026-08-03 adversarial review, #7): a period
    # keeping ANY fact keeps its grid row.
    "execution/db_gc.py": 9,
    "execution/fix_kpi_series.py": 1,
    "execution/fmp_backpop.py": 1,
    "execution/mark_kpi_cadence.py": 2,
    "execution/onboard_pending_tickers.py": 2,
    "execution/pressure_test_thesis.py": 1,
    "execution/retype_misfiled_sec_ir_docs.py": 2,
    # Promoted from scratch/: lists recent KPI observations for prompt seeding.
    "execution/seed_kpi_registry.py": 1,
    "src/allocation/eligibility.py": 1,
    "src/bear_case_grader.py": 1,
    "src/competitive/holdings_sync.py": 1,
    "src/compute/kpi_extract_summaries.py": 1,
    "src/compute/metrics_engine/io.py": 6,
    "src/credibility/observations.py": 3,
    "src/decision_conditions.py": 2,
    "src/pipeline/confidence.py": 2,
    "src/pipeline/explore_panel.py": 1,
    # Includes the pre-0059 logical-index duplicate guard and the reviewed
    # scale guard, which excludes superseded neighbors. The duplicate guard
    # preserves an existing source's semantic context on an ignored insert.
    # These write-boundary checks retire with the legacy KPI projection.
    "src/pipeline/kpi_persistence.py": 6,
    # Exact predecessor/head reads guard the one governed append-only repair
    # write. They are not product analytics and retire with that write seam.
    "src/pipeline/kpi_source_review.py": 2,
    "src/pipeline/peeks.py": 3,
    "src/pipeline/reader_tier_audit.py": 1,
    "src/pipeline/restatement_detector.py": 8,
    "src/pipeline/issuer_document_coverage.py": 3,
    "src/pipeline/restatements_panel.py": 4,
    "src/pipeline/validation_engine.py": 5,
    # Canonical cutover resolution inspects exact legacy candidates and
    # supersession links. Its historical selector also checks one exact KPI
    # row's declared inputs before admitting the selected observation, and the
    # as-known lineage check walks declared inputs to bound the history it
    # rebuilds. These are resolver-boundary reads, not product-consumer fallbacks.
    "src/provenance/financial_fact_resolution.py": 6,
    "src/synthesis/lenses/_shared.py": 1,
    # Admitted semantic persistence validates the exact legacy projection row's
    # stored unit before appending context. This is a write-boundary guard, not
    # an analytical reader, and retires with the legacy KPI projection.
    "src/pipeline/kpi_semantics.py": 1,
    # The KPI pick-pair read joins raw kpi_facts to the per-connection
    # materialized pick of guarded, admitted winners.
    "src/timeseries/loaders.py": 1,
    "src/triggers/kpi_inflection.py": 1,
    "src/user_state/kpi_catalog.py": 1,
    "src/viewspec/engine.py": 1,
}


@dataclass(frozen=True)
class _TransitionalReadExemption:
    function_name: str
    read_count: int
    retirement_criterion: str
    sql_constant_name: str | None = None


# This is migration repair, not a product read path: it enumerates only the
# exact legacy rows owned by one already-governed FMP document so missing
# immutable observations can be captured atomically. Keep it outside the
# frozen reader-debt count, but make both its scope and deletion gate executable.
_TRANSITIONAL_READ_EXEMPTIONS = {
    # The existing Ask name discovery moved to the shared financial catalogue.
    # It enumerates names and coverage only; it cannot supply financial values.
    "src/sources/canonical_financial_series.py": (
        _TransitionalReadExemption(
            function_name="financial_metric_catalog",
            read_count=1,
            retirement_criterion=(
                "Retire after the canonical catalogue can enumerate unresolved legacy "
                "metric names and coverage without reading the legacy projection."
            ),
        ),
    ),
    "src/pipeline/kpi_source_review.py": (
        _TransitionalReadExemption(
            function_name="bind_source_reviewed_kpi_definition",
            read_count=2,
            retirement_criterion=(
                "Retire after source-reviewed KPI binding uses the immutable canonical "
                "projection instead of legacy identity and head guards."
            ),
        ),
    ),
    "src/compute/kpi_resolver.py": (
        _TransitionalReadExemption(
            function_name="_resolve_revision_aware_kpi_series",
            read_count=1,
            retirement_criterion=(
                "Retire after the shadow revision resolver consumes an immutable canonical "
                "KPI projection carrying the exact definition and semantic context binding."
            ),
        ),
    ),
    "src/timeseries/kpi_revision_shadow.py": (
        _TransitionalReadExemption(
            function_name="read_revision_kpi_points",
            read_count=2,
            retirement_criterion=(
                "Retire after the immutable canonical KPI projection carries values with "
                "effective-time and knowledge-time definition and semantic-context lineage."
            ),
        ),
    ),
    "src/compute/kpi_revision_shadow_census.py": (
        _TransitionalReadExemption(
            function_name="_current_membership",
            read_count=2,
            retirement_criterion=(
                "Retire after the immutable canonical projection can enumerate the complete "
                "KPI population, including unresolved legacy rows, and census parity supports "
                "legacy read retirement."
            ),
        ),
        _TransitionalReadExemption(
            function_name="_out_of_scope_facts",
            read_count=2,
            retirement_criterion=(
                "Retire after the immutable canonical projection can enumerate the complete "
                "KPI population, including unresolved legacy rows, and census parity supports "
                "legacy read retirement."
            ),
        ),
        _TransitionalReadExemption(
            function_name="_invalid_in_scope_facts",
            read_count=2,
            retirement_criterion=(
                "Retire after the immutable canonical projection can enumerate the complete "
                "KPI population, including unresolved legacy rows, and census parity supports "
                "legacy read retirement."
            ),
        ),
    ),
    "src/pipeline/kpi_semantics.py": (
        _TransitionalReadExemption(
            function_name="_validate_definition_binding",
            read_count=1,
            retirement_criterion=(
                "Retire after KPI semantic admission validates definition bindings against "
                "the canonical source-fact projection instead of the legacy compatibility row."
            ),
        ),
    ),
    "src/pipeline/kpi_batch_admission.py": (
        _TransitionalReadExemption(
            function_name="_load_active_fact_rows",
            read_count=1,
            retirement_criterion=(
                "Retire after legacy kpi_facts rows are cut over into the immutable canonical "
                "observation plane and batch semantic admission reads canonical source facts "
                "directly."
            ),
        ),
        _TransitionalReadExemption(
            function_name="read_unreviewed_kpi_fallback_rows",
            read_count=1,
            retirement_criterion=(
                "Retire after observation-resolution cutover and semantic admission cover active "
                "KPIs so non-strict brief, readout, and Ask readers no longer need an unreviewed "
                "legacy fallback."
            ),
        ),
    ),
    "src/pipeline/kpi_semantic_review.py": (
        _TransitionalReadExemption(
            function_name="build_quarantined_kpi_correction_review",
            read_count=1,
            retirement_criterion=(
                "Retire after observation-less legacy KPI predecessors are either "
                "source-reviewed into the canonical source-fact plane or dispositioned "
                "without a raw kpi_facts repair seam."
            ),
        ),
    ),
    "src/pipeline/kpi_legacy_disposition_capture.py": (
        _TransitionalReadExemption(
            function_name="read_legacy_kpi_disposition_capture",
            read_count=2,
            retirement_criterion=(
                "Retire after all unresolved noncanonical legacy heads have immutable "
                "disposition captures or governed source corrections. This seam seals "
                "raw repair evidence and never supplies an admitted financial reader."
            ),
        ),
    ),
    "src/pipeline/issuer_fact_manifest.py": (
        _TransitionalReadExemption(
            function_name="_assert_kpi_replays_compatible",
            read_count=1,
            retirement_criterion=(
                "Retire after issuer fact manifest KPI capture publishes exact value, unit, "
                "currency, locator, and excerpt provenance to the canonical source-fact plane "
                "and receipt validation reads that projection without kpi_facts fallback."
            ),
            sql_constant_name="_ISSUER_MANIFEST_KPI_REPLAY_SQL",
        ),
    ),
    "src/provenance/financial_fact_resolution.py": (
        _TransitionalReadExemption(
            function_name="rehydrate_document_fact_observations",
            read_count=1,
            retirement_criterion=(
                "Retire after the governed FMP corpus backfill proves zero legacy "
                "financial_facts rows without fact_observation_revisions."
            ),
            sql_constant_name="DOCUMENT_FACT_REHYDRATION_SQL",
        ),
        _TransitionalReadExemption(
            function_name="prepare_reviewed_kpi_native_projection",
            read_count=2,
            retirement_criterion=(
                "Retire after reviewed KPI capture writes native currency, duration, and "
                "business dimensions directly and existing source-bound captures have "
                "verified native projections."
            ),
        ),
    ),
    "src/report/sections/financials.py": (
        _TransitionalReadExemption(
            function_name="_query_facts_rows",
            read_count=1,
            retirement_criterion=(
                "Retire after all active FMP and SEC FPI financial_facts rows are resolved into "
                "v_financial_facts_resolved_current."
            ),
        ),
    ),
}


def _matching_files(pattern: re.Pattern[str]) -> set[str]:
    return {
        path.relative_to(ROOT).as_posix()
        for production_root in PRODUCTION_ROOTS
        for path in production_root.rglob("*.py")
        if not path.is_relative_to(KERNEL) and pattern.search(path.read_text(encoding="utf-8"))
    }


def _dynamic_legacy_mutation_files() -> set[str]:
    result: set[str] = set()
    for production_root in PRODUCTION_ROOTS:
        for path in production_root.rglob("*.py"):
            if path.is_relative_to(KERNEL):
                continue
            text = path.read_text(encoding="utf-8")
            if _DYNAMIC_MUTATION.search(text) and "financial_facts" in text and "kpi_facts" in text:
                result.add(path.relative_to(ROOT).as_posix())
    return result


def _read_count(node: ast.AST) -> int:
    return sum(
        len(_DIRECT_READ.findall(child.value))
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and isinstance(child.value, str)
        and re.search(r"\bSELECT\b", child.value, re.IGNORECASE)
    )


def _named_assignment_value(node: ast.stmt, name: str) -> ast.AST | None:
    if (
        isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == name
    ):
        return node.value
    if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == name for target in node.targets
    ):
        return node.value
    return None


def _legacy_read_count(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    relative = path.relative_to(ROOT).as_posix()
    return _legacy_read_count_for_tree(relative, tree)


def _legacy_read_count_for_tree(relative: str, tree: ast.Module) -> int:
    count = _read_count(tree)
    for exemption in _TRANSITIONAL_READ_EXEMPTIONS.get(relative, ()):
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == exemption.function_name
        ]
        assert len(functions) == 1, f"transitional reader moved or disappeared: {relative}"
        if exemption.sql_constant_name is None:
            actual = _read_count(functions[0])
        else:
            constant_name = exemption.sql_constant_name
            loads = sum(
                1
                for node in ast.walk(functions[0])
                if isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id == constant_name
            )
            assert loads == 1, (
                f"transitional reader must load {constant_name} exactly once: "
                f"{relative}:{exemption.function_name}"
            )
            assert _read_count(functions[0]) == 0, (
                f"transitional reader duplicated its named SQL constant: "
                f"{relative}:{exemption.function_name}"
            )
            constants: list[ast.AST] = []
            for node in tree.body:
                constant_value = _named_assignment_value(node, constant_name)
                if constant_value is not None:
                    constants.append(constant_value)
            assert len(constants) == 1, (
                f"transitional reader SQL constant moved or duplicated: {relative}:{constant_name}"
            )
            actual = _read_count(constants[0])
        assert actual == exemption.read_count, (
            f"transitional reader scope changed: {relative}:{exemption.function_name}"
        )
        count -= actual
    return count


def test_no_new_direct_legacy_fact_mutation_surface() -> None:
    governed = frozenset(_GOVERNED_REPAIR_MUTATION_SURFACES)
    assert _matching_files(_DIRECT_MUTATION) <= _DIRECT_MUTATION_DEBT | governed
    assert _dynamic_legacy_mutation_files() <= _DYNAMIC_MUTATION_DEBT


def test_governed_repair_mutation_surface_is_narrow_and_retirable() -> None:
    assert _GOVERNED_REPAIR_MUTATION_SURFACES
    for relative, surface in _GOVERNED_REPAIR_MUTATION_SURFACES.items():
        path = ROOT / relative
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == surface.function_name
        ]
        assert len(functions) == 1, f"governed repair writer moved: {relative}"
        mutation_count = sum(
            len(_DIRECT_MUTATION.findall(child.value))
            for child in ast.walk(functions[0])
            if isinstance(child, ast.Constant) and isinstance(child.value, str)
        )
        assert mutation_count == surface.mutation_count
        assert surface.retirement_criterion.startswith("Retire after ")


def test_no_new_legacy_restatement_helper_consumers() -> None:
    assert _matching_files(_LEGACY_RESTATEMENT_HELPERS) <= _RESTATEMENT_HELPER_DEBT


def test_no_new_legacy_fact_readers_before_canonical_cutover() -> None:
    """Freeze every legacy reader so the cutover debt can only shrink."""

    actual = Counter(
        path.relative_to(ROOT).as_posix()
        for production_root in PRODUCTION_ROOTS
        for path in production_root.rglob("*.py")
        if not path.is_relative_to(KERNEL)
        for _ in range(_legacy_read_count(path))
    )
    assert dict(actual) == AUDITED_LEGACY_FACT_READS


def test_legacy_fact_reader_inventory_names_live_files() -> None:
    missing = [path for path in AUDITED_LEGACY_FACT_READS if not (ROOT / path).is_file()]
    assert missing == []


def test_transitional_legacy_reader_exemptions_are_narrow_and_retirable() -> None:
    assert _TRANSITIONAL_READ_EXEMPTIONS
    for relative, exemptions in _TRANSITIONAL_READ_EXEMPTIONS.items():
        assert (ROOT / relative).is_file()
        if relative == "src/compute/kpi_revision_shadow_census.py":
            assert len(exemptions) == 3
        elif relative in {
            "src/provenance/financial_fact_resolution.py",
            "src/pipeline/kpi_batch_admission.py",
        }:
            assert len(exemptions) == 2
        else:
            assert len(exemptions) == 1
        for exemption in exemptions:
            if relative == "src/pipeline/kpi_source_review.py":
                assert exemption.function_name == "bind_source_reviewed_kpi_definition"
                assert exemption.read_count == 2
            elif relative == "src/pipeline/kpi_legacy_disposition_capture.py":
                assert exemption.function_name == "read_legacy_kpi_disposition_capture"
                assert exemption.read_count == 2
            elif relative == "src/timeseries/kpi_revision_shadow.py":
                assert exemption.function_name == "read_revision_kpi_points"
                assert exemption.read_count == 2
            elif exemption.function_name == "prepare_reviewed_kpi_native_projection":
                assert exemption.read_count == 2
            elif relative != "src/compute/kpi_revision_shadow_census.py":
                assert exemption.read_count == 1
            assert exemption.retirement_criterion.startswith("Retire after ")
        # _legacy_read_count also proves the exact named top-level function
        # still owns precisely the approved read count.
        _legacy_read_count(ROOT / relative)


def test_shadow_census_raw_reads_are_exact_and_extra_reads_remain_debt() -> None:
    relative = "src/compute/kpi_revision_shadow_census.py"
    exemptions = _TRANSITIONAL_READ_EXEMPTIONS[relative]
    retirement = (
        "Retire after the immutable canonical projection can enumerate the complete KPI "
        "population, including unresolved legacy rows, and census parity supports legacy "
        "read retirement."
    )
    assert tuple((item.function_name, item.read_count) for item in exemptions) == (
        ("_current_membership", 2),
        ("_out_of_scope_facts", 2),
        ("_invalid_in_scope_facts", 2),
    )
    assert {item.retirement_criterion for item in exemptions} == {retirement}

    path = ROOT / relative
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    assert _read_count(tree) == 6
    with_unapproved_read = ast.parse(
        source + "\ndef _unapproved_reader():\n    return 'SELECT id FROM kpi_facts'\n",
        filename=str(path),
    )
    assert _legacy_read_count_for_tree(relative, with_unapproved_read) == 1


def test_shadow_reader_raw_reads_are_exact_and_extra_reads_remain_debt() -> None:
    relative = "src/timeseries/kpi_revision_shadow.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert _read_count(tree) == 2
    assert _legacy_read_count_for_tree(relative, tree) == 0
    with_unapproved_read = ast.parse(
        source + "\ndef _unapproved_reader():\n    return 'SELECT id FROM kpi_facts'\n"
    )
    assert _legacy_read_count_for_tree(relative, with_unapproved_read) == 1


def test_financial_catalogue_compatibility_is_name_only_and_extra_reads_remain_debt() -> None:
    relative = "src/sources/canonical_financial_series.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    tree = ast.parse(source)
    catalogue = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "financial_metric_catalog"
    )
    legacy_sql = [
        node.value
        for node in ast.walk(catalogue)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _DIRECT_READ.search(node.value)
    ]
    assert len(legacy_sql) == 1
    assert legacy_sql[0].startswith(
        "SELECT line_item,COUNT(DISTINCT upper(ticker)) FROM financial_facts "
    )
    assert _legacy_read_count_for_tree(relative, tree) == 0
    with_unapproved_read = ast.parse(
        source + "\ndef _unapproved_reader():\n    return 'SELECT value FROM financial_facts'\n"
    )
    assert _legacy_read_count_for_tree(relative, with_unapproved_read) == 1


def test_kpi_batch_admission_transitional_reads_are_exact() -> None:
    batch_rel = "src/pipeline/kpi_batch_admission.py"
    batch_src = (ROOT / batch_rel).read_text(encoding="utf-8")
    batch_tree = ast.parse(batch_src)
    assert _read_count(batch_tree) == 2
    assert _legacy_read_count_for_tree(batch_rel, batch_tree) == 0
    with_extra_batch_read = ast.parse(
        batch_src + "\ndef _unapproved_reader():\n    return 'SELECT id FROM kpi_facts'\n"
    )
    assert _legacy_read_count_for_tree(batch_rel, with_extra_batch_read) == 1
