"""§2 Thesis & tier-1 KPI ledger.

Reads the holdings JSON for narrative + break conditions, then joins to
kpi_definitions / kpi_facts in the DB to render historical KPI values where
they're tracked. KPIs without facts in the DB show empty history with a
status='unknown' — the holdings JSON remains the contract.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import JsonValue, TypeAdapter

from compute.kpi_resolver import (
    ANNUAL_FACT_PERIOD_TYPES,
    normalize_kpi_name,
    reporting_cadence_for,
    resolve_kpi_definition_name,
    semantic_series_identity_sql,
)
from compute.thesis_evaluation_episodes import episode_history_source
from identity import DEFAULT_USER_ID
from models.kpis import KpiMetricNature
from pipeline.kpi_report_reference_resolver import (
    report_kpi_reference_at,
    verified_report_kpi_reference_definition,
)
from pipeline.kpi_semantics import semantic_admission_sql
from provenance.financial_fact_resolution import canonical_fact_relation
from provenance.overrides import KPI as OVERRIDE_KPI
from provenance.overrides import active_scalar_override_map
from report.file_capture import read_captured_text
from report.kpi_naming import kpi_qualifier
from report.models import (
    BreakRuleEvaluation,
    BreakRuleObservation,
    KpiLedgerRow,
    SectionStatus,
    SoftRuleEvaluation,
    ThesisSection,
)
from report.sections._common import has_table, missing, open_repo_db
from report.sections._kpi_comparability import (
    LedgerKpiComparability,
    resolve_ledger_kpi_comparability,
)
from report.sections._ts_signals import (
    format_signals_as_prompt_block,
    load_signals_for_metrics,
)

_EVALUATION_ROWS = TypeAdapter(list[dict[str, JsonValue]])


def _extract_str_list(d: dict[str, object], key: str) -> list[str]:
    raw = d.get(key)
    if not isinstance(raw, list):
        return []
    items = cast("list[object]", raw)
    return [str(x) for x in items if isinstance(x, (str, int, float))]


def build(
    ticker: str,
    repo_root: Path,
    *,
    conn: sqlite3.Connection | None = None,
    ledger_comparability: bool = True,
) -> ThesisSection:
    """Build the thesis section.

    ``ledger_comparability=False`` skips the comparability-aligned KPI history and leaves
    the plain resolved history. Only the Company Desk passes it: the as-known lineage read
    behind comparability costs seconds per KPI, and the desk shows the latest value only.
    """
    holdings_path = repo_root / "micro_thesis" / "holdings" / f"{ticker.upper()}.json"
    try:
        raw_text = read_captured_text(repo_root, holdings_path)
    except FileNotFoundError:
        return ThesisSection(
            status=SectionStatus.MISSING_DATA,
            missing=missing(
                stage="INGEST(holdings)",
                fix_command=f"create {holdings_path.relative_to(repo_root)}",
            ),
        )
    try:
        holdings = cast("dict[str, object]", json.loads(raw_text))
    except (json.JSONDecodeError, OSError):
        return ThesisSection(
            status=SectionStatus.MISSING_DATA,
            missing=missing(
                stage="INGEST(holdings)",
                fix_command=f"create {holdings_path.relative_to(repo_root)}",
            ),
        )

    overall, evaluations, soft_evaluations, evaluated_at = _load_break_rule_state(
        ticker, repo_root, conn=conn
    )
    ledger = _build_ledger(
        ticker,
        repo_root,
        holdings,
        evaluations,
        conn=conn,
        ledger_comparability=ledger_comparability,
    )
    thesis_text, stub_warning = _split_stub_warning(holdings)

    return ThesisSection(
        status=SectionStatus.OK if ledger else SectionStatus.PARTIAL,
        thesis_full=thesis_text,
        last_updated=_parse_date(holdings.get("last_updated")),
        stub_warning=stub_warning,
        break_conditions=_extract_str_list(holdings, "break_conditions"),
        competitive_watchlist=_extract_str_list(holdings, "competitive_watchlist"),
        qualitative_breakers=_extract_str_list(holdings, "thesis_breakers_qualitative"),
        kpi_ledger=ledger,
        overall_breach_status=overall,
        break_rule_evaluations=evaluations,
        soft_rule_evaluations=soft_evaluations,
        last_evaluated_at=evaluated_at,
        ts_context_md=_ts_context_md(ticker, repo_root, holdings, conn=conn),
    )


def _ts_context_md(
    ticker: str,
    repo_root: Path,
    holdings: dict[str, object],
    *,
    conn: sqlite3.Connection | None = None,
) -> str:
    """Render persisted signals for tier-1 KPIs + headline P&L lines.

    The block is the high-leverage TS surface for §2: the thesis
    statement should respect the current trend state of every Tier-1 KPI
    and the universal revenue / OI / FCF cuts. Empty string when no
    signals have been computed for any of the requested metrics.
    """
    names: list[str] = ["revenue", "operating_income", "free_cash_flow"]
    seen: set[str] = set(names)
    raw_kpis = holdings.get("tier_1_kpis")
    if isinstance(raw_kpis, list):
        for k in cast("list[object]", raw_kpis):
            if not isinstance(k, dict):
                continue
            name = cast("dict[str, object]", k).get("name")
            if isinstance(name, str) and name.strip() and name not in seen:
                names.append(name.strip())
                seen.add(name)
    grouped = load_signals_for_metrics(ticker, names, repo_root=repo_root, conn=conn)
    flat = [s for metric in grouped.values() for s in metric]
    return format_signals_as_prompt_block(flat, heading="Time-Series Context (last computed)")


_STUB_STATUS_VALUES = frozenset(
    {
        "stub_regenerated_from_corruption",
        "needs_user_review",
        "stub",
    }
)

# Stale inline marker from commit 7b56cae's repair pass — strip it from the thesis
# text and lift it into a separate banner so the thesis paragraph reads cleanly.
_INLINE_STUB_MARKER_RX = re.compile(
    r"\s*\.?\s*STUB(?:\s+regenerated\s+from\s+corrupted\s+source)?\s*(?:[—-]\s*)?"
    r"needs?\s+user\s+review\.?\s*$",
    re.IGNORECASE,
)


def _split_stub_warning(holdings: dict[str, object]) -> tuple[str | None, str | None]:
    """Return (clean_thesis, banner) extracting any stub-status marker.

    Looks at (a) the explicit `_status` field, (b) any trailing
    `STUB ... needs user review.` sentence inlined into the thesis text. The
    cleaned thesis is what § renders; the banner is what shows above it.
    """
    status_field = holdings.get("_status")
    explicit = (
        str(status_field).strip()
        if isinstance(status_field, str)
        and str(status_field).strip().lower() in _STUB_STATUS_VALUES
        else None
    )

    raw_thesis = holdings.get("thesis")
    if not isinstance(raw_thesis, str):
        return (None, _stub_banner(explicit) if explicit else None)

    cleaned = _INLINE_STUB_MARKER_RX.sub("", raw_thesis).rstrip()
    if cleaned and not cleaned.endswith("."):
        cleaned += "."
    inline_match = cleaned != raw_thesis.rstrip()

    if explicit or inline_match:
        return (cleaned, _stub_banner(explicit or "stub_regenerated_from_corruption"))
    return (raw_thesis, None)


split_stub_warning = _split_stub_warning


def _stub_banner(status_value: str) -> str:
    """Human-readable banner text for the stub-warning callout."""
    if status_value == "stub_regenerated_from_corruption":
        return (
            "This thesis was regenerated as a stub after the original holdings JSON "
            "was committed corrupt. KPI names, break thresholds, and tier ordering "
            "are placeholders — please review and replace before treating as ground truth."
        )
    if status_value == "needs_user_review":
        return "This thesis is a stub pending user review."
    return "This thesis is a stub — review before treating as ground truth."


def _parse_date(s: object) -> date | None:
    if not isinstance(s, str):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _build_ledger(
    ticker: str,
    repo_root: Path,
    holdings: dict[str, object],
    evaluations: list[BreakRuleEvaluation],
    *,
    conn: sqlite3.Connection | None = None,
    ledger_comparability: bool = True,
) -> list[KpiLedgerRow]:
    """Tier order preserved (1 → 2 → 3); within each tier sorted alphabetically.

    KPI status sources, in priority order:
      1. Matching break-rule evaluation (by kpi_name) — propagate ok→green,
         warn→yellow, breach→red.
      2. Has kpi_facts history → green (data is flowing, but no rule fired).
      3. Otherwise → unknown.
    """
    # Index break-rule evaluations by KPI name for O(1) lookup. Worst status wins
    # if multiple rules name the same KPI.
    by_kpi: dict[str, str] = {}  # kpi_name (lowercased) → worst status seen
    rank = {"ok": 0, "warn": 1, "breach": 2}
    for ev in evaluations:
        key = ev.kpi_name.strip().lower()
        prev = by_kpi.get(key)
        if prev is None or rank.get(ev.status, 0) > rank.get(prev, 0):
            by_kpi[key] = ev.status

    # One DB connection for the whole ledger: each KPI needs both its fact
    # history and its definition metadata (notes / unit), which resolve through
    # the same connection. None when the DB is absent — the ledger still renders
    # from the holdings JSON with empty history and a name-derived definition.
    db_conn = open_repo_db(repo_root, conn)
    try:
        tier_specs: tuple[tuple[str, Literal["tier_1", "tier_2", "tier_3"]], ...] = (
            ("tier_1_kpis", "tier_1"),
            ("tier_2_kpis", "tier_2"),
            ("tier_3_kpis", "tier_3"),
        )
        rows: list[KpiLedgerRow] = []
        for tier_key, tier_label in tier_specs:
            raw_kpis = holdings.get(tier_key)
            if not isinstance(raw_kpis, list):
                continue
            tier_rows: list[KpiLedgerRow] = []
            for index, k in enumerate(cast("list[object]", raw_kpis)):
                if not isinstance(k, dict):
                    continue
                kd = cast("dict[str, object]", k)
                name = str(kd.get("name", ""))
                if db_conn is not None:
                    reference = report_kpi_reference_at(
                        repo_root,
                        ticker=ticker,
                        json_pointer=f"/{tier_key}/{index}/name",
                    )
                    if reference is not None and reference.requested_label != name.strip():
                        reference = None
                    verified = (
                        None
                        if reference is None
                        else verified_report_kpi_reference_definition(
                            db_conn,
                            repo_root=repo_root,
                            user_id=DEFAULT_USER_ID,
                            reference=reference,
                        )
                    )
                    resolved_name = None if verified is None else verified.definition_name
                    ledger_comp: LedgerKpiComparability | None = None
                    if resolved_name is None:
                        history, latest_excerpt, def_id, notes, db_unit = (
                            [],
                            None,
                            None,
                            None,
                            None,
                        )
                    else:
                        history, latest_excerpt = _kpi_history_for_resolved(
                            db_conn,
                            ticker,
                            resolved_name,
                        )
                        def_id, notes, db_unit = _kpi_definition_meta_for_resolved(
                            db_conn,
                            ticker,
                            name,
                            resolved_name,
                        )
                        if def_id is not None and ledger_comparability:
                            is_annual = (
                                reporting_cadence_for(db_conn, ticker, resolved_name) == "annual"
                            )
                            ledger_comp = resolve_ledger_kpi_comparability(
                                db_conn,
                                kpi_definition_id=def_id,
                                is_annual=is_annual,
                            )
                            if ledger_comp is not None and ledger_comp.history:
                                history = ledger_comp.history
                else:
                    history, latest_excerpt, def_id, notes, db_unit = [], None, None, None, None
                    ledger_comp = None
                raw_nature = kd.get("metric_nature")
                valid_natures = {item.value for item in KpiMetricNature}
                metric_nature = (
                    str(raw_nature).strip()
                    if isinstance(raw_nature, str) and str(raw_nature).strip() in valid_natures
                    else None
                )
                current_status = _status_for(name, history, by_kpi)
                definition = _derive_definition(name, notes, db_unit)
                non_scalar_display_natures = {
                    KpiMetricNature.QUALITATIVE_OR_WEAKLY_QUANTIFIED.value,
                    KpiMetricNature.BINARY_OR_ADHOC_MILESTONE.value,
                }
                if (
                    metric_nature in non_scalar_display_natures
                    and not history
                    and name.strip().lower() not in by_kpi
                ):
                    raw_status = kd.get("status")
                    if isinstance(raw_status, str):
                        normalized_status = raw_status.strip().lower()
                        if normalized_status == "green":
                            current_status = "green"
                        elif normalized_status == "yellow":
                            current_status = "yellow"
                        elif normalized_status == "red":
                            current_status = "red"
                    if latest_excerpt is None:
                        fallback_excerpt = kd.get("source_excerpt") or kd.get("current")
                        if isinstance(fallback_excerpt, str) and fallback_excerpt.strip():
                            latest_excerpt = fallback_excerpt.strip()
                    if definition is None:
                        fallback_def = kd.get("note") or kd.get("break_condition")
                        if isinstance(fallback_def, str) and fallback_def.strip():
                            definition = fallback_def.strip()
                holdings_unit = str(kd.get("unit")) if kd.get("unit") else None
                tier_rows.append(
                    KpiLedgerRow(
                        name=name,
                        tier=tier_label,
                        kpi_definition_id=def_id,
                        # Backfill the unit from the resolved definition when the
                        # holdings JSON declares none (schema-v2 tickers like NU
                        # leave it blank) so the Unit column stops rendering empty.
                        unit=holdings_unit or _unit_label(db_unit),
                        metric_nature=metric_nature,
                        source_hint=str(kd.get("source")) if kd.get("source") else None,
                        # Schema-v2 holdings JSONs key this `break_condition`; older
                        # ones use `break`. Accept either so the ledger's Break column
                        # isn't silently empty for v2 tickers (NU, MELI, BN).
                        break_condition=str(kd.get("break") or kd.get("break_condition") or "")
                        or None,
                        history=history,
                        current_status=current_status,
                        latest_source_excerpt=latest_excerpt,
                        definition=definition,
                        comparability_status=(None if ledger_comp is None else ledger_comp.status),
                        segments=[] if ledger_comp is None else ledger_comp.segments,
                        breaks=[] if ledger_comp is None else ledger_comp.breaks,
                        comparable_yoy_delta=(
                            None if ledger_comp is None else ledger_comp.comparable_yoy_delta
                        ),
                        comparable_yoy_pct=(
                            None if ledger_comp is None else ledger_comp.comparable_yoy_pct
                        ),
                        comparable_yoy_status=(
                            None if ledger_comp is None else ledger_comp.comparable_yoy_status
                        ),
                        comparable_yoy_bridge_kind=(
                            None if ledger_comp is None else ledger_comp.comparable_yoy_bridge_kind
                        ),
                        comparable_yoy_reason=(
                            None if ledger_comp is None else ledger_comp.comparable_yoy_reason
                        ),
                    )
                )
            tier_rows.sort(key=lambda r: r.name.lower())
            rows.extend(tier_rows)
        return rows
    finally:
        if db_conn is not None and conn is None:
            db_conn.close()


def _status_for(
    name: str,
    history: list[tuple[str, float | None]],
    by_kpi: dict[str, str],
) -> Literal["green", "yellow", "red", "unknown"]:
    """Classify a tier-N KPI by (a) break-rule outcome if one names it, else (b) data presence."""
    rule_status = by_kpi.get(name.strip().lower())
    if rule_status == "breach":
        return "red"
    if rule_status == "warn":
        return "yellow"
    if rule_status == "ok":
        return "green"
    # No matching break rule: signal whether we have any data at all.
    if any(v is not None for _, v in history):
        return "green"
    return "unknown"


# kpi_definitions.unit enum value → short Unit-column label. 'actual' (the
# non-descriptive catch-all unit) maps to None so it never fills the column
# with a meaningless token; those KPIs carry their real unit in the name's
# parenthetical (e.g. "Monthly ARPAC (USD)").
_UNIT_LABEL: dict[str, str] = {
    "percent": "%",
    "bps": "bps",
    "ratio": "ratio",
    "count": "count",
    "millions": "M",
    "thousands": "K",
    "billions": "B",
}

# Longer-form unit gloss used only as a last resort, when a KPI has neither
# curator notes nor a parenthetical qualifier to define it.
_UNIT_DESCRIPTOR: dict[str, str] = {
    "percent": "percentage",
    "bps": "basis points",
    "ratio": "ratio",
    "count": "count",
    "millions": "millions",
    "thousands": "thousands",
    "billions": "billions",
}


def _unit_label(db_unit: str | None) -> str | None:
    """Short Unit-column label for a kpi_definitions.unit value, or None."""
    return _UNIT_LABEL.get((db_unit or "").strip().lower())


def _derive_definition(name: str, notes: str | None, db_unit: str | None) -> str | None:
    """Short gloss of what a KPI measures, in priority order:

    1. Curator ``notes`` on the kpi_definitions row (verbatim) — richest, but
       empty for ~every ticker today.
    2. The name's own parenthetical qualifier (``"Risk-adjusted NIM (NIM minus
       cost of risk)"`` → ``"NIM minus cost of risk"``) — the de-facto
       definition in the current holdings JSONs.
    3. A bare unit descriptor, when the name carries no qualifier — a weak last
       resort so the row still says *something* about how it's measured.

    Returns None when none of the above yields text.
    """
    if notes and notes.strip():
        return notes.strip()
    qualifier = kpi_qualifier(name)
    if qualifier:
        return qualifier
    return _UNIT_DESCRIPTOR.get((db_unit or "").strip().lower())


def _kpi_definition_meta_for_resolved(
    conn: sqlite3.Connection,
    ticker: str,
    kpi_name: str,
    resolved_name: str | None,
) -> tuple[int | None, str | None, str | None]:
    """Read definition metadata without repeating canonical name resolution."""
    if not kpi_name or not has_table(conn, "kpi_definitions"):
        return None, None, None
    # Defensive: `notes` (and, on minimal fixtures, `unit`) may not exist on
    # older / test DBs. Detect columns and alias missing ones to NULL so the
    # query never references a phantom column — same pattern as `_kpi_history_conn`
    # guarding `source_excerpt`. `id` is the PK, always present.
    cols = {c["name"] for c in conn.execute("PRAGMA table_info(kpi_definitions)").fetchall()}
    notes_sel = "notes" if "notes" in cols else "NULL AS notes"
    unit_sel = "unit" if "unit" in cols else "NULL AS unit"
    meta_cols = f"id, {notes_sel}, {unit_sel}"
    for candidate in (resolved_name, kpi_name):
        if candidate is None:
            continue
        row = conn.execute(
            f"SELECT {meta_cols} FROM kpi_definitions WHERE ticker = ? AND name = ?",
            (ticker.upper(), candidate),
        ).fetchone()
        if row is not None:
            return _coerce_int(row["id"]), row["notes"], row["unit"]
    want = normalize_kpi_name(kpi_name)
    for row in conn.execute(
        f"SELECT name, {meta_cols} FROM kpi_definitions WHERE ticker = ?",
        (ticker.upper(),),
    ):
        if normalize_kpi_name(str(row["name"])) == want:
            return _coerce_int(row["id"]), row["notes"], row["unit"]
    return None, None, None


def _coerce_int(raw: object) -> int | None:
    """A kpi_definitions.id (an INTEGER PK) coerced to int, or None — defensive
    against the NULL-aliased ``id`` a phantom-column schema could yield."""
    if raw is None:
        return None
    try:
        return int(cast("int", raw))
    except (TypeError, ValueError):
        return None


_BreachStatusLiteral = Literal["ok", "warn", "breach", "unresolved", "unknown"]


def _load_break_rule_state(
    ticker: str,
    repo_root: Path,
    *,
    conn: sqlite3.Connection | None = None,
) -> tuple[
    _BreachStatusLiteral,
    list[BreakRuleEvaluation],
    list[SoftRuleEvaluation],
    datetime | None,
]:
    """Pull the most recent thesis_evaluations row for `ticker` and parse it.

    Returns ('unknown', [], [], None) when the evaluator has never run for this
    ticker — the report still renders, the section just shows the missing-data
    callout for break-rules.

    `soft_rule_results_json` was added in migration 0053. On a DB that predates
    the migration the column is absent; we detect that and treat soft results
    as empty so the §2 renderer continues to work.
    """
    db_conn = open_repo_db(repo_root, conn)
    if db_conn is None or not has_table(db_conn, "thesis_evaluations"):
        if db_conn is not None and conn is None:
            db_conn.close()
        return ("unknown", [], [], None)
    cursor = db_conn.cursor()
    source = episode_history_source(db_conn)
    has_soft_col = any(
        c["name"] == "soft_rule_results_json"
        for c in cursor.execute(f"PRAGMA table_info({source.relation})").fetchall()
    )
    soft_select = ", soft_rule_results_json" if has_soft_col else ""
    cursor.execute(
        f"""
        SELECT {source.latest_checked_column} AS evaluated_at,
               overall_status, rule_evaluations_json{soft_select}
        FROM {source.relation}
        WHERE ticker = ?
        ORDER BY {source.latest_checked_column} DESC
        LIMIT 1
        """,  # nosec B608 -- source is selected from a closed trusted helper
        (ticker.upper(),),
    )
    row = cursor.fetchone()
    if conn is None:
        db_conn.close()
    if row is None:
        return ("unknown", [], [], None)
    overall = _coerce_status(str(row["overall_status"]))
    evaluated_at = _parse_datetime(row["evaluated_at"])
    payload = _EVALUATION_ROWS.validate_json(row["rule_evaluations_json"])
    evaluations = [_parse_evaluation(item) for item in payload]
    soft_evaluations: list[SoftRuleEvaluation] = []
    if has_soft_col:
        soft_raw = row["soft_rule_results_json"]
        if soft_raw:
            try:
                soft_payload = _EVALUATION_ROWS.validate_json(soft_raw)
            except (TypeError, ValueError):
                soft_payload = []
            soft_evaluations = [_parse_soft_evaluation(item) for item in soft_payload]
    return (overall, evaluations, soft_evaluations, evaluated_at)


def _parse_soft_evaluation(raw: dict[str, JsonValue]) -> SoftRuleEvaluation:
    """Parse one persisted soft-rule result row. Status defaults to green for
    forward-compatibility: any status string this renderer doesn't recognize
    is treated as 'not fired' so a brief generated against a newer schema
    never silently shows a YELLOW/UNRESOLVED banner without explicit opt-in.
    'unresolved' (a soft rule that couldn't be evaluated — no data, or a
    data-quality guard tripped) is recognized explicitly: red-team PR2's
    "never silently green" contract requires it stay visible, not collapse
    into the green default."""
    status_raw = str(raw.get("status", "green")).lower()
    status: Literal["green", "yellow", "unresolved"]
    if status_raw == "yellow":
        status = "yellow"
    elif status_raw == "unresolved":
        status = "unresolved"
    else:
        status = "green"
    details_raw = raw.get("details")
    details = cast("dict[str, object]", details_raw) if isinstance(details_raw, dict) else {}
    return SoftRuleEvaluation(
        rule_name=str(raw.get("rule_name", "")),
        status=status,
        evidence=str(raw.get("evidence", "")),
        details=details,
    )


def _coerce_status(s: str) -> _BreachStatusLiteral:
    s = s.lower()
    if s in ("ok", "warn", "breach", "unresolved"):
        return s
    return "unknown"


def _parse_datetime(v: object) -> datetime | None:
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v)
        except ValueError:
            return None
    return None


def _parse_evaluation(raw: dict[str, JsonValue]) -> BreakRuleEvaluation:
    obs_raw = raw.get("observations") or []
    observation_rows = (
        [cast("dict[str, JsonValue]", item) for item in obs_raw if isinstance(item, dict)]
        if isinstance(obs_raw, list)
        else []
    )
    observations = [
        BreakRuleObservation(
            period_end=str(o.get("period_end", ""))[:10],
            value=float(str(o.get("value", "0"))),
            unit=str(o.get("unit", "")),
        )
        for o in observation_rows
    ]
    status = _coerce_status(str(raw.get("status", "unknown")))
    if status == "unknown":
        raise ValueError("break-rule evaluation has an unknown status")
    return BreakRuleEvaluation(
        rule_id=str(raw.get("rule_id", "")),
        kpi_name=str(raw.get("kpi_name", "")),
        comparator=str(raw.get("comparator", "")),
        threshold=float(str(raw.get("threshold", "0"))),
        consecutive_periods=int(str(raw.get("consecutive_periods", 1) or 1)),
        tier=_coerce_tier(raw.get("tier")),
        status=status,
        detail=str(raw.get("detail", "")),
        narrative=str(raw.get("narrative", "")),
        observations=observations,
    )


def _coerce_tier(v: object) -> Literal["universal", "business_model"]:
    """Map a persisted tier value to the literal enum.

    Pre-tier rows (written before this field existed) come back as None or
    missing. Treat them as business_model so the existing per-ticker overlay
    keeps rendering until a new evaluator run re-persists with explicit tiers.
    """
    if v == "universal":
        return "universal"
    return "business_model"


def _kpi_history_conn(
    conn: sqlite3.Connection, ticker: str, kpi_name: str
) -> tuple[list[tuple[str, float | None]], str | None]:
    """Return ([(period, value), ...], latest_source_excerpt or None) for one KPI.

    The history list is chronological (oldest → newest) so the brief's
    sparkline renders left-to-right. The latest_source_excerpt is pulled
    from the row with the most recent period_end whose source_excerpt is
    non-null — gives the reader provenance for the headline value without
    surfacing per-period quotes. Does not close ``conn`` (the caller owns it);
    ``_build_ledger`` shares one connection across the whole ledger.

    Cadence-aware: an annual-cadence KPI (e.g. NU's 20-F capital adequacy ratio)
    reads only fiscal-year-end (``FY``) rows, so the ledger sparkline/latest-value
    is a clean annual series and the year-over-year delta compares year-end to
    year-end — never a year-end value against a sparse interim print. Quarterly
    KPIs are unchanged.
    """
    if not kpi_name:
        return [], None
    if not (has_table(conn, "kpi_facts") and has_table(conn, "kpi_definitions")):
        return [], None
    # Resolve the holdings/break-rule label to the canonical definition name so a
    # short label ("Monthly ARPAC") reaches the richest definition ("Monthly
    # ARPAC (USD)") instead of an exact-name miss or a sparse fragmented
    # duplicate — same resolver the §3 chart loader uses. No match → empty ledger
    # history (status falls back to "unknown"), exactly as an exact-name miss did.
    resolved_name = resolve_kpi_definition_name(conn, ticker, kpi_name)
    return _kpi_history_for_resolved(conn, ticker, resolved_name)


def _kpi_history_for_resolved(
    conn: sqlite3.Connection,
    ticker: str,
    resolved_name: str | None,
) -> tuple[list[tuple[str, float | None]], str | None]:
    """Read one already-resolved KPI series without rescanning definition counts."""
    if resolved_name is None:
        return [], None
    if not (has_table(conn, "kpi_facts") and has_table(conn, "kpi_definitions")):
        return [], None
    cursor = conn.cursor()
    if active_scalar_override_map(
        conn, ticker=ticker, fact_kind=OVERRIDE_KPI, fact_key=resolved_name
    ):
        return [], None
    # Defensive: source_excerpt may not exist on pre-0033 DBs. Detect column.
    has_excerpt_col = any(
        c["name"] == "source_excerpt"
        for c in cursor.execute("PRAGMA table_info(kpi_facts)").fetchall()
    )
    cols = "f.period_end, f.value" + (
        ", f.source_excerpt" if has_excerpt_col else ", NULL AS source_excerpt"
    )
    fact_relation = canonical_fact_relation(conn, "kpi_facts").sql
    semantic_join, semantic_where = semantic_admission_sql(
        conn, fact_alias="f", context_alias="ksc", fail_closed=True
    )
    semantic_identity = semantic_series_identity_sql(
        conn,
        fact_alias="f",
        context_alias="ksc",
        fact_relation=fact_relation,
    )
    # Annual-cadence KPI → read FY rows only (clean annual sparkline + YoY).
    period_filter = ""
    params: list[object] = [ticker.upper(), resolved_name]
    if reporting_cadence_for(conn, ticker, resolved_name) == "annual":
        placeholders = ",".join("?" * len(ANNUAL_FACT_PERIOD_TYPES))
        period_filter = f" AND f.fiscal_period_type IN ({placeholders})"
        params.extend(ANNUAL_FACT_PERIOD_TYPES)
    # Dedup coexisting rows for the same period (e.g. an LLM brief value plus the
    # issuer's later IR-spreadsheet restatement): keep only the latest-ingested
    # source per logical key so break-rule evaluation sees one observation per
    # quarter, matching the §3 chart loader and purge_duplicate_kpi_facts.
    cursor.execute(
        f"""
        SELECT {cols}
        FROM {fact_relation} f
        JOIN kpi_definitions d ON d.id = f.kpi_definition_id
        {semantic_join}
        WHERE d.ticker = ? AND d.name = ?{period_filter}
          AND {semantic_where} AND {semantic_identity}
        ORDER BY f.period_end ASC
        """,
        params,
    )
    out: list[tuple[str, float | None]] = []
    latest_excerpt: str | None = None
    for row in cursor.fetchall():
        period = str(row["period_end"])[:10]
        out.append((period, row["value"]))
        excerpt = row["source_excerpt"] if has_excerpt_col else None
        if excerpt:
            # Last non-null excerpt wins since rows are ASC by period_end —
            # the analyst's most-recent supplied quote is the most relevant
            # context for the headline value.
            latest_excerpt = excerpt
    return out, latest_excerpt
