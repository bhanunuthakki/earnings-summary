"""``dcf_assume``: the LLM assumption pass (legacy ``refresh_dcf_assumptions``).

One membership call through ``kernel.llm`` (or two passes in ``review=True`` mode: blind levers
followed by deterministic diagnostics review) proposes the owner-set drivers from the run's
reported facts and stored consensus. The method is the live skill ``skills/dcf``; the evidence,
the margin basis and the answer's shape are built here, because they follow the engine.

The answer holds the story (``narrative``), the key judgments (``reasoning``), the gap to
consensus (``consensus_comparison``) and one record per driver (anchor class, anchor,
counter-argument, confidence, observable). Each prose piece and record passes ``artifacts.settled``
(with ``issuer_id``) or is withheld with its failures. Any withheld prose, record, or conflict
fails closed and cannot be saved. Only the ``llm_call`` row is stored until the owner saves the
reviewed proposal through the unified atomic gated ``dcf.edit``/``dcf.save`` path.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
import statistics
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from itertools import pairwise
from typing import Any, cast

from kernel import (
    artifacts,
    commitments,
    dcf,
    dcf_archetypes,
    dcf_check,
    dcf_diagnostics,
    dcf_drivers,
    dcf_history,
    dcf_readiness,
    facts,
    issuers,
    llm,
    loop,
    market,
    valuation,
)
from kernel.store import KernelStore

PURPOSE = "dcf_assumptions"
REVENUE, OPERATING, SBC = "fin:revenue", "fin:operating_income", "fin:stock_based_compensation"
HISTORY = tuple(
    f"fin:{k}"
    for k in (
        "revenue",
        "operating_income",
        "depreciation_and_amortization",
        "capital_expenditure",
        "stock_based_compensation",
    )
)
HISTORY_EXTRA = tuple(
    f"fin:{k}"
    for k in (
        "cost_of_revenue",
        "gross_profit",
        "research_and_development",
        "sales_and_marketing",
        "general_and_administrative",
        "selling_general_and_administrative",
        "sga",
        "provision_for_doubtful_accounts",
    )
)
HISTORY_YEARS = 6  # fiscal years shown for every metric
CLAIMED = ("fin:capital_expenditure", "fin:revenue")  # management statements the pass reads
MAX_CLAIMS = 24
BOUNDS = {  # a proposal outside these is refused, never clipped
    "near": (-0.5, 1.0),
    "term": (-0.05, 0.08),
    "near_op_margin": (-0.5, 0.8),
    "terminal_op_margin": (-0.5, 0.8),
    "tax_rate": (0.0, 0.5),
    "capex_pct_revenue": (0.0, 0.6),
    "terminal_capex_da": (0.3, 3.0),
    "exit_multiple": (0.5, 75.0),
    "exit_multiple_y5": (0.5, 75.0),
    "terminal_growth_g": (-0.02, 0.06),
}
Y5_GROWTH_GAP = 0.03  # Year-5 growth this far above Year-10 growth asks for its own exit multiple
METHODS, BASES = ("Exit multiple", "Perpetuity"), ("EV/EBITDA", "EV/Sales", "EV/EBIT", "EV/FCF")
CLASSES = ("reported_fact", "management_statement", "calculation", "external_estimate", "judgment")
CONFIDENCE = ("high", "medium", "low")
PROSE = {"narrative": 6_000, "reasoning": 8_000, "consensus_comparison": 3_500}
RECORD_TEXT = {"anchor": 800, "counter_argument": 600, "observable": 400}
CONFLICT_TEXT = 600
REVIEW_TEXT = 1_500  # review_reasons & revision_reason caps
_FIELD = {  # a record's field (the response key) -> the run input it explains
    "near_term_op_margin": "near_op_margin",
    "terminal_op_margin": "terminal_op_margin",
    "tax_rate": "tax_rate",
    "capex_pct_revenue": "capex_y1_m",
    "terminal_capex_da": "terminal_capex_da",
    "terminal_method": "terminal_method",
    "exit_basis": "terminal_basis",
    "exit_multiple": "exit_multiple",
    "exit_multiple_y5": "exit_multiple_y5",
    "terminal_growth_g": "terminal_growth_g",
}


def _years_before(day: str, years: int) -> str:
    return f"{int(day[:4]) - years:04d}{day[4:10]}"


def _recent_metric_facts(
    store: KernelStore, ticker: str, key: str, on: str
) -> tuple[list[facts.ResolvedFact], str]:
    """Latest ``HISTORY_YEARS`` fiscal years plus newer quarterly/YTD facts for one metric."""
    found = sorted(
        (f for f in facts.get(store, ticker, [key]).facts if f.dims == "{}"),
        key=lambda f: (f.period_end, f.period_type or ""),
    )
    years = [f for f in found if f.period_type == "FY" and f.value is not None]
    closed = max([_years_before(on, 2), *(f.period_end for f in years)])
    first = _years_before(years[-1].period_end, HISTORY_YEARS) if years else ""
    newer = [
        f for f in found if f.period_type != "FY" and f.value is not None and f.period_end > closed
    ]
    return [f for f in years if f.period_end > first] + newer, closed


def _fmt_fact_val(value: float) -> str:
    return f"{value:,.0f}" if abs(value) >= 1_000 else f"{value:,.4f}".rstrip("0").rstrip(".")


def _reported(store: KernelStore, ticker: str, on: str) -> tuple[list[str], dict[str, str]]:
    """For every ``HISTORY`` metric: its latest fiscal years, then the quarters and year-to-date
    figures after the last one, then the operating margin before stock compensation (the model's
    margin basis) of each period that has all three figures."""
    lines: list[str] = []
    periods: dict[tuple[str, str], dict[str, facts.ResolvedFact]] = {}
    closed: dict[str, str] = {}
    stale_cutoff = _years_before(on, 3)

    def _fmt_line(key: str, f: facts.ResolvedFact) -> str:
        stale = (
            " [STALE — older than 3 years; do not cite as recent]"
            if f.period_end < stale_cutoff
            else ""
        )
        return (
            f"{key} {f.period_type or 'period'} {f.period_end}: "
            f"{f.value:,.0f} {f.unit or ''} {f.cite}{stale}"
        )

    for key in HISTORY:
        shown, closed[key] = _recent_metric_facts(store, ticker, key, on)
        for f in shown:
            periods.setdefault((f.period_end, f.period_type or "period"), {})[key] = f
        lines += [_fmt_line(key, f) for f in shown] or [f"{key}: no reported figure on file"]
    for key in HISTORY_EXTRA:
        shown, _ = _recent_metric_facts(store, ticker, key, on)
        lines += [_fmt_line(key, f) for f in shown]
    for (end, kind), got in sorted(periods.items()):
        if {REVENUE, OPERATING, SBC} <= got.keys() and got[REVENUE].value:
            op, sbc, rev = got[OPERATING], got[SBC], got[REVENUE]
            margin = (float(op.value or 0) + abs(float(sbc.value or 0))) / float(rev.value or 1)
            lines.append(
                f"ex-SBC operating margin {kind} {end}: {margin:.1%} = (operating income {op.cite} "
                f"+ stock compensation {sbc.cite}) / revenue {rev.cite}"
            )
    return lines, closed


def _stated(
    store: KernelStore,
    ticker: str,
    closed: Mapping[str, str],
    on: str,
    ranges: Sequence[_GuideRange],
) -> list[str]:
    """Management's stored forward guidance statements (all metrics, quarterly and annual) about
    periods after the last reported fiscal year, newest first."""
    remaining = {g.cite: g for g in ranges}
    latest_closed = max(closed.values(), default=_years_before(on, 2))
    found = [
        c
        for c in commitments.claims(store, ticker)
        if not c.legacy and c.made <= on and c.target > closed.get(c.metric_key, latest_closed)
    ]
    found.sort(key=lambda c: (c.made, c.target, c.metric_key), reverse=True)
    lines: list[str] = []
    for c in found[:MAX_CLAIMS]:
        cite = f"[f:{c.fact_id}]"
        if (guided := remaining.pop(cite, None)) is not None:
            statement = f"range {guided.bounds()}"
        else:
            high = "" if c.high is None else f" to {c.high:,.15g}"
            basis_tag = f" ({c.basis})" if c.basis else ""
            statement = (
                f'{c.comparator} {c.low:,.15g}{high} {c.unit or ""}{basis_tag} {cite} "{c.quote}"'
            )
        lines.append(
            f"management statement on {c.metric_key} for the {c.span} ending {c.target}, made in "
            f"the quarter ended {c.made} by {c.speaker or 'the company (no speaker recorded)'}: "
            f"{statement}"
        )
    return [*lines, *(g.line() for g in remaining.values())]


def _thesis_and_readout_lines(store: KernelStore, ticker: str, on: str) -> list[str]:
    """Active thesis rules and a blind-safe excerpt of the latest readout (stripping Valuation,
    Drivers, and any [s:] series cites so spot price / prior fair value never leaks)."""
    from kernel import thesis

    lines: list[str] = []
    owner = thesis.get(ticker)
    if owner is not None and owner.rules:
        lines.append("ACTIVE THESIS RULES (align scenario debates and kill thresholds):")
        for rule in list(owner.rules.values())[:10]:
            kind = "watch" if rule.soft else "break"
            lines.append(
                f"  - {rule.rule_id} ({kind}): {rule.kpi_name} {rule.comparator} "
                f"{rule.threshold:g} {rule.unit}".rstrip()
            )
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return lines
    eligible = [
        art
        for row in store.artifacts_for(issuer_id, "post_earnings_readout")
        if str(row["created_at"] or "")[:10] <= on
        and (art := store.artifact_by_id(int(row["id"]))) is not None
        and art["body_md"]
    ]
    if not eligible:
        return lines
    latest = max(eligible, key=lambda r: (str(r["period_end"] or "")[:10], int(r["id"])))
    body = str(latest["body_md"])
    cut = re.search(r"(?m)^#{1,3}\s+(?:Valuation|Drivers)\b", body)
    head = body[: cut.start()] if cut else body
    series_cite = re.compile(r"\[[^\]]*\bs:[^\]]*\]")
    strip_cites = re.compile(r"\s*\[[^\]]+\]")
    kept: list[str] = []
    total = 0
    for raw_para in re.split(r"\n\s*\n", head):
        para = raw_para.strip()
        if not para or series_cite.search(para):
            continue
        plain = strip_cites.sub("", para).strip()
        if not plain or total + len(plain) + 2 > 1_800:
            if total > 0:
                break
            continue
        kept.append(plain)
        total += len(plain) + 2
    if kept:
        period = str(latest["period_end"] or "")[:10]
        lines.append(
            f"LATEST READOUT CONTEXT ({period}; directional debates only — cite stored facts, "
            "not this summary):"
        )
        lines.extend(f"  {p}" for p in kept)
    return lines


_MARGINS = {"near_op_margin": "near_sbc_pct", "terminal_op_margin": "terminal_sbc_pct"}


def _moved(inputs: Mapping[str, Any], sign: int) -> dict[str, float]:
    """The run's margins with its stock compensation rates added (+1) or taken away (-1)."""
    return {
        m: round(float(inputs[m]) + sign * float(inputs.get(s, 0.0)), 10)
        for m, s in _MARGINS.items()
    }


def _with_basis(
    why: Mapping[str, dict[str, Any]], inputs: Mapping[str, Any], changes: Mapping[str, str]
) -> dict[str, dict[str, Any]]:
    """The records, a GAAP run's two margins with the basis the run stores: the pass argues for a
    margin before stock compensation, which is not the number saved."""
    out = dict(why)
    if inputs.get("margin_basis") != "gaap":
        return out
    after = {**inputs, **{m: float(changes[m]) for m in _MARGINS if m in changes}}
    for margin in _MARGINS.keys() & out.keys():
        out[margin] = out[margin] | {
            "basis_note": f"The run stores a GAAP margin of {after[margin]:.1%}, after stock "
            f"compensation. Before it, the margin is {_moved(after, 1)[margin]:.1%}."
        }
    return out


def _owner_lines(held: Mapping[str, Any], reasons: Mapping[str, Any]) -> list[str]:
    return [
        f"owner override (keep it): {key} = {value}"
        + (f"; the owner's reason: {reasons[key]}" if reasons.get(key) else "")
        for key, value in held.items()
    ]


def _history_lines(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    on: str,
) -> list[str]:
    """Compact like-for-like historicals from ``dcf_history.model_history`` (FYs, LTM, and
    matching YTD vs prior_YTD), plus accounting breaks."""
    if "fiscal_year_end" not in inputs:
        return []
    try:
        hist = dcf_history.model_history(store, ticker, engine, inputs, on=on, spec=spec)
    except (KeyError, ValueError, TypeError):
        return []
    lines: list[str] = [
        f"Historical table ({hist['currency']}; millions except pct; compare like-for-like FY vs FY "
        "or YTD vs prior_YTD; cite single-fact [f:ID] tokens in prose, not [derived] ratios):"
    ]
    for brk in hist.get("breaks") or ():
        lines.append(f"accounting break {brk['date']} {brk['cite']}: {brk['summary']}")
    cols = [*dcf_history.FY_COLS, "ltm", "prior_ytd", "ytd"]
    for row in hist.get("rows") or ():
        cells = cast(dict[str, Any], row.get("cells") or {})
        parts: list[str] = []
        for col in cols:
            cell = cells.get(col)
            if not cell or cell.get("value") is None:
                continue
            val = float(cell["value"])
            unit = str(row.get("unit") or "")
            if unit == "pct":
                fmt = f"{val:.1%}"
            elif unit in ("", "m", "usd_m", "millions", "currency"):
                fmt = f"{val:,.1f}m"
            else:
                fmt = f"{val:,.2f} {unit}".strip()
            raw_cites = cast(list[str], cell.get("cites") or ())
            cites = "[derived]" if (unit == "pct" or len(raw_cites) != 1) else raw_cites[0]
            end_str = str(cell.get("end") or "")[:7]
            label_col = (
                f"{col}({end_str})" if col in ("ytd", "prior_ytd", "ltm") and end_str else col
            )
            parts.append(f"{label_col}={fmt} {cites}".strip())
        if parts:
            lines.append(f"history {row['key']} ({row['label']}): " + "; ".join(parts))
    return lines


def _is_stale_prose_gap(key: str) -> bool:
    """Legacy run-specific workbook waiver notes used prose sentences with spaces as keys
    (e.g. 'the parts of the $88.11 step from the earlier run'), unlike structural input keys."""
    return " " in key.strip()


_CARRIED_BALANCE_KEYS: tuple[str, ...] = (
    "strategic_investments_m",
    "total_debt_m",
    "cash_m",
    "diluted_shares_m",
    "overlay_acv_m",
)
_PRIMARY_CITE_RE = re.compile(r"\[[fp]:\d+\]")
_SERIES_ONLY_CITE_RE = re.compile(r"\[s:\d+\]")


_PROVENANCE_MAX_DAYS = 550  # ~18 months
_PROVENANCE_VALUE_TOL = 0.10  # 10% agreement required before auto-attaching a filing cite


def _recent_fact(period_end: str, on: str) -> bool:
    try:
        age = (dt.date.fromisoformat(on[:10]) - dt.date.fromisoformat(period_end[:10])).days
    except ValueError:
        return False
    return 0 <= age <= _PROVENANCE_MAX_DAYS


def _close_value(actual: float, expected: float) -> bool:
    if expected <= 0:
        return False
    return abs(actual - expected) <= _PROVENANCE_VALUE_TOL * abs(expected)


_STRATEGIC_NOTE_RE = re.compile(r"\b(?:strategic[\s_-]+investments?|equity[\s_-]+stakes?)\b", re.I)
_STRATEGIC_METRIC_KEYS = frozenset(
    {
        "fin:strategic_investments",
        "fin:long_term_investments",
        "fin:equity_method_investments",
        "fin:marketable_securities_non_current",
    }
)
_PROVENANCE_MAX_ANCESTOR_HOPS = 10
_EDITABLE_GATE_IDS = frozenset(
    {
        "T1",
        "T2",
        "T3",
        "T4",
        "T5",
        "T6",
        "R1",
        "R2",
        "R3",
        "R4",
        "R5",
        "R6",
        "K2",
        "K6",
        "N1",
        "N2",
        "N3",
        "N4",
        "X1",
        "X2",
        "X3",
        "X4",
    }
)


def _verify_primary_cites(
    store: KernelStore,
    issuer_id: int | None,
    raw: str,
    *,
    allowed_metrics: frozenset[str] | None = None,
) -> str | None:
    """Return deduplicated admitted ``[f:id]`` / ``[p:id]`` cites from ``raw`` that resolve in
    ``store`` for ``issuer_id``."""
    cites = list(dict.fromkeys(_PRIMARY_CITE_RE.findall(raw)))
    if not cites or issuer_id is None:
        return None
    pids = [int(c[3:-1]) for c in cites if c.startswith("[p:")]
    fids = [int(c[3:-1]) for c in cites if c.startswith("[f:")]
    valid_p: set[int] = store.issuer_passage_ids(issuer_id, pids) if pids else set()
    valid_f: set[int] = (
        {
            int(r["id"])
            for r in store.resolution_rows(fids)
            if r["issuer_id"] is not None
            and int(r["issuer_id"]) == issuer_id
            and str(r["status"] or "") == "admitted"
            and (allowed_metrics is None or str(r["metric_key"] or "") in allowed_metrics)
        }
        if fids
        else set()
    )
    kept = [
        c
        for c in cites
        if (c.startswith("[p:") and int(c[3:-1]) in valid_p)
        or (c.startswith("[f:") and int(c[3:-1]) in valid_f)
    ]
    return " ".join(kept) if kept else None


def _scan_source_cites(
    store: KernelStore,
    issuer_id: int | None,
    src: Mapping[str, Any],
    keys: set[str],
) -> dict[str, str]:
    found: dict[str, str] = {}
    for bucket in (
        cast(Mapping[str, Any], src.get("from_facts") or {}),
        cast(Mapping[str, Any], src.get("refreshed") or {}),
        cast(Mapping[str, Any], src.get("reasons") or {}),
    ):
        for key in keys:
            if key in found:
                continue
            raw = bucket.get(key) or (
                bucket.get("open:overlay_acv_m") if key == "overlay_acv_m" else None
            )
            if isinstance(raw, str) and (verified := _verify_primary_cites(store, issuer_id, raw)):
                found[key] = verified
    for entry in cast(list[dict[str, Any]], src.get("overrides") or []):
        k = str(entry.get("key") or "")
        k_norm = "overlay_acv_m" if k == "open:overlay_acv_m" else k
        if (
            k_norm in keys
            and k_norm not in found
            and (
                verified := _verify_primary_cites(store, issuer_id, str(entry.get("reason") or ""))
            )
        ):
            found[k_norm] = verified
    if "strategic_investments_m" in keys and "strategic_investments_m" not in found:
        ap = cast(Mapping[str, Any], src.get("assumption_pass") or {})
        texts: list[str] = []
        for field_name in ("prose", "why", "records", "review_reasons", "narrative", "reasoning"):
            val = ap.get(field_name)
            if isinstance(val, str):
                texts.append(val)
            elif isinstance(val, Mapping):
                for child in cast(Mapping[str, Any], val).values():
                    if isinstance(child, str):
                        texts.append(child)
                    elif isinstance(child, Mapping):
                        texts.extend(
                            str(sub)
                            for sub in cast(Mapping[str, Any], child).values()
                            if isinstance(sub, str)
                        )
            elif isinstance(val, list):
                for item in cast(list[object], val):
                    if isinstance(item, str):
                        texts.append(item)
                    elif isinstance(item, Mapping):
                        texts.extend(
                            str(sub)
                            for sub in cast(Mapping[str, Any], item).values()
                            if isinstance(sub, str)
                        )
        if isinstance(src.get("note"), str):
            texts.append(str(src["note"]))
        for blob in texts:
            for sentence in re.split(r"[;\n]|\.\s+", blob):
                if _STRATEGIC_NOTE_RE.search(sentence) and (
                    verified := _verify_primary_cites(
                        store,
                        issuer_id,
                        sentence,
                        allowed_metrics=_STRATEGIC_METRIC_KEYS,
                    )
                ):
                    found["strategic_investments_m"] = verified
                    break
            if "strategic_investments_m" in found:
                break
    return found


def resolve_carried_provenance(
    store: KernelStore,
    ticker: str,
    inputs: Mapping[str, Any],
    source: Mapping[str, Any] | None,
    on: str,
) -> dict[str, str]:
    """Resolve primary filing ``[f:id]`` / ``[p:id]`` citations for carried balance-sheet inputs
    (``strategic_investments_m``, ``total_debt_m``, ``cash_m``, ``diluted_shares_m``,
    ``overlay_acv_m``) instead of citing ``[s:prior_run_id]``.

    Preserves verified ``[p:id]`` / ``[f:id]`` cites across carried runs (including
    ``assumption_pass`` and ancestor ``from_run`` chains while the carried value is unchanged
    and the passage/fact still resolves in ``store``). Only auto-attaches a primary fact
    ``[f:id]`` matching the issuer, reporting currency, recent filing window (~18 months), and
    within 10% of the carried value; never attaches unverified keyword-search passages so
    unverified carried numbers remain visible to ``K4``.
    """
    src = source or {}
    issuer_id = store.issuer_id(ticker)
    present = {
        k
        for k in _CARRIED_BALANCE_KEYS
        if k in inputs or (k == "overlay_acv_m" and "open:overlay_acv_m" in inputs)
    }
    found = _scan_source_cites(store, issuer_id, src, present)

    # Walk ancestor runs / inputs_from when value is unchanged so [p:id] footnote provenance
    # survives price refreshes, owner edits, and re-runs.
    still_missing = present - set(found)
    if still_missing:
        seen_ids: set[int] = set()
        cursor_src: Mapping[str, Any] = src
        for _ in range(_PROVENANCE_MAX_ANCESTOR_HOPS):
            if not still_missing:
                break
            next_src: Mapping[str, Any] | None = None
            match = _SERIES_ONLY_CITE_RE.search(str(cursor_src.get("from_run") or ""))
            if match:
                rid = int(match.group(0)[3:-1])
                if rid not in seen_ids:
                    seen_ids.add(rid)
                    anc_rows = store.series_by_id([rid])
                    if anc_rows and issuers.kernel_ticker(
                        str(anc_rows[0]["ticker"])
                    ) == issuers.kernel_ticker(ticker):
                        anc_detail = cast(
                            dict[str, Any], json.loads(anc_rows[0]["detail_json"] or "{}")
                        )
                        anc_inputs = cast(Mapping[str, Any], anc_detail.get("inputs") or {})
                        eligible: set[str] = set()
                        changed: set[str] = set()
                        for k in still_missing:
                            in_k = (
                                "open:overlay_acv_m"
                                if k == "overlay_acv_m" and k not in inputs
                                else k
                            )
                            cur_v = _number(inputs.get(in_k))
                            anc_v = _number(anc_inputs.get(in_k))
                            if (
                                cur_v is not None
                                and anc_v is not None
                                and math.isclose(cur_v, anc_v, rel_tol=1e-6, abs_tol=1e-6)
                            ):
                                eligible.add(k)
                            else:
                                changed.add(k)
                        anc_src = cast(Mapping[str, Any], anc_detail.get("source") or {})
                        if eligible:
                            found |= _scan_source_cites(store, issuer_id, anc_src, eligible)
                        still_missing -= changed | set(found)
                        next_src = anc_src
            if (
                next_src is None
                and cursor_src.get("kind") == "price_refresh"
                and isinstance(cursor_src.get("inputs_from"), Mapping)
            ):
                next_src = cast(Mapping[str, Any], cursor_src["inputs_from"])
                found |= _scan_source_cites(store, issuer_id, next_src, still_missing)
                still_missing -= set(found)
            if next_src is None:
                break
            cursor_src = next_src

    missing = present - set(found)
    if not missing:
        return found

    rep_ccy = issuers.currency(ticker).upper()
    if missing & {"cash_m", "total_debt_m", "diluted_shares_m"}:
        with suppress(KeyError, ValueError, TypeError, dcf.DcfError):
            bridge = dcf.balance_sheet_bridge(store, ticker, on)
            bridge_end = bridge.get("period_end")
            bridge_cites = cast(dict[str, tuple[str, ...]], bridge.get("cites") or {})
            if isinstance(bridge_end, str) and _recent_fact(bridge_end, on):
                for k in ("cash_m", "total_debt_m", "diluted_shares_m"):
                    b_val = _number(bridge.get(k))
                    i_val = _number(inputs.get(k))
                    if (
                        k in missing
                        and bridge_cites.get(k)
                        and b_val is not None
                        and i_val is not None
                        and _close_value(b_val, i_val)
                    ):
                        found[k] = " ".join(bridge_cites[k])

    strat_in = _number(inputs.get("strategic_investments_m"))
    if "strategic_investments_m" in missing and strat_in is not None and strat_in > 0:
        strat_keys = [
            "fin:strategic_investments",
            "fin:long_term_investments",
            "fin:equity_method_investments",
            "fin:marketable_securities_non_current",
        ]
        strat_facts = sorted(
            (
                f
                for f in facts.get(store, ticker, strat_keys, as_of=on).facts
                if f.dims == "{}"
                and f.value is not None
                and f.value > 0
                and _recent_fact(f.period_end, on)
                and (not f.currency or f.currency.upper() == rep_ccy)
                and _close_value(dcf_history.scale_millions(f), strat_in)
            ),
            key=lambda f: f.period_end,
        )
        if strat_facts:
            found["strategic_investments_m"] = strat_facts[-1].cite

    ov_in = _number(inputs.get("overlay_acv_m", inputs.get("open:overlay_acv_m")))
    if "overlay_acv_m" in missing and ov_in is not None and ov_in > 0:
        ov_facts = sorted(
            (
                f
                for f in facts.get(
                    store, ticker, ["kpi:overlay_acv", "segment:acv", "fin:acv"], as_of=on
                ).facts
                if f.value is not None
                and f.value > 0
                and _recent_fact(f.period_end, on)
                and (not f.currency or f.currency.upper() == rep_ccy)
                and _close_value(dcf_history.scale_millions(f), ov_in)
            ),
            key=lambda f: f.period_end,
        )
        if ov_facts:
            found["overlay_acv_m"] = ov_facts[-1].cite
    return found


def _carried_source_lines(
    source: Mapping[str, Any],
    *,
    hide_price: bool = False,
    provenance: Mapping[str, str] | None = None,
) -> list[str]:
    lines: list[str] = []
    reasons = cast(dict[str, Any], source.get("reasons") or {})
    prov = provenance or {}
    for key in sorted(reasons):
        if hide_price and "price" in key.lower():
            continue
        if not key.startswith(("base:", "bear:", "bull:")):
            text = str(reasons[key])
            p_key = "overlay_acv_m" if key == "open:overlay_acv_m" else key
            if p_key in prov and not _PRIMARY_CITE_RE.search(text):
                cleaned = _SERIES_ONLY_CITE_RE.sub("", text).strip()
                text = f"{cleaned} {prov[p_key]}".strip()
            lines.append(f"carried input note {key}: {text}")
    for key, text in sorted(cast(dict[str, Any], source.get("missing_facts") or {}).items()):
        if _is_stale_prose_gap(str(key)):
            continue
        if hide_price and "price" in key.lower():
            continue
        lines.append(f"known disclosure limit ({key}): {text}")
    return lines


_EPS, _NET_INCOME, _DILUTED = (
    "fin:eps_diluted",
    "fin:net_income",
    "fin:weighted_avg_shares_diluted",
)
_CFO = "fin:net_cash_from_operating"
_CASES = ("bear", "base", "bull")


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _relative(value: float | None, reference: float | None) -> float | None:
    return (value - reference) / abs(reference) if value is not None and reference else None


def _near_end(left: str, right: dt.date) -> bool:
    return abs((dt.date.fromisoformat(left[:10]) - right).days) <= dcf_readiness.SAME_END_DAYS


def _nine_months(
    store: KernelStore, ticker: str, metric: str, end: dt.date, on: str
) -> tuple[list[facts.ResolvedFact], list[facts.ResolvedFact]]:
    """The GAAP facts for the first nine months of the year to ``end``: the one that spans them,
    and the three standalone quarters (none unless all three are on file)."""
    found = [
        f
        for f in facts.get(store, ticker, [metric]).facts
        if f.dims == "{}"
        and f.value is not None
        and f.period_end <= on
        and f.basis.lower() not in ("adjusted", "non_gaap", "non-gaap")
    ]
    periods = dcf_history.spans(end)
    ends = [periods[dcf_history.THIS_YEAR + q].end for q in range(3)]
    whole = [
        f for f in found if f.period_type in ("9M", "YTD") and _near_end(f.period_end, ends[2])
    ]
    quarters = [
        max(near, key=lambda f: f.period_end)
        for q, day in enumerate(ends, 1)
        if (
            near := [
                f for f in found if f.period_type in (f"Q{q}", "Q") and _near_end(f.period_end, day)
            ]
        )
    ]
    return (
        [max(whole, key=lambda f: f.period_end)] if whole else [],
        quarters if len(quarters) == 3 else [],
    )


def _diluted_millions(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], end: dt.date, on: str
) -> tuple[float, str] | None:
    """Diluted shares over the nine months and their cite: reported, else the model's own."""
    whole, quarters = _nine_months(store, ticker, _DILUTED, end, on)
    if held := whole or quarters:
        # Share counts are stored in shares; explicitly scaled counts use the normal unit scale.
        counts = [
            float(f.value or 0.0) / 1e6
            if f.unit in ("shares", "count", None)
            else dcf_history.scale_millions(f)
            for f in held
        ]
        label = "diluted shares" if whole else "average diluted shares"
        count, cite = sum(counts) / len(counts), f"{label} {' '.join(f.cite for f in held)}"
    else:
        count = next(
            (
                n
                for key in ("first_year_diluted_m", "shares_m", "diluted_shares_m")
                if (n := _number(inputs.get(key)))
            ),
            0.0,
        )
        cite = f"model diluted shares {count:,.15g}m"
    return (count, cite) if count > 0 else None


def _consensus_basis(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], end: dt.date, on: str
) -> str:
    """Whether the consensus EPS of the year to ``end``, which is not printed yet though ``on`` may
    be past it, is on the GAAP basis of the nine months reported plus the Q4 estimate."""
    annual = market.current_consensus(store, ticker, "eps", on)
    quarterly = market.current_consensus(store, ticker, "eps_q", on)
    fy = next((row for day, row in annual.items() if _near_end(day, end)), None)
    q4 = next((row for day, row in quarterly.items() if _near_end(day, end)), None)
    if fy is None or q4 is None:
        return ""
    eps_9m, eps_q = _nine_months(store, ticker, _EPS, end, on)
    ni_9m, ni_q = _nine_months(store, ticker, _NET_INCOME, end, on)
    began = (end - dt.timedelta(days=371)).isoformat()  # a 53-week year
    if any(day > began for day, _ in market.splits(store, ticker)):
        eps_q = []  # quarters before and after a split do not add
    stated = eps_9m or ni_9m or eps_q or ni_q
    if not stated:
        return ""
    currencies = {
        str(c) for c in (*(f.currency for f in stated), fy["currency"], q4["currency"]) if c
    }
    if len(currencies) > 1:
        return ""
    cite = " + ".join(f.cite for f in stated)
    if stated is eps_9m or stated is eps_q:
        eps = sum(float(f.value or 0.0) for f in stated)
    else:
        if (shares := _diluted_millions(store, ticker, inputs, end, on)) is None:
            return ""
        eps = sum(dcf_history.scale_millions(f) for f in stated) / shares[0]
        cite += f" / {shares[1]}"
    q4_eps, fy_eps = float(q4["value"]), float(fy["value"])
    implied = eps + q4_eps
    gap = _relative(implied, fy_eps)
    within = abs(implied - fy_eps) <= 0.05 * abs(fy_eps) + 1e-12
    label = "reconciles_to_GAAP" if within else "non_GAAP_divergent"
    gap_text = f"{gap:+.6%}" if gap is not None else "undefined (zero FY consensus)"
    return (
        f"CONSENSUS EPS BASIS {label} (FY ending {end}): 9M GAAP EPS {eps:.15g} ({cite}) "
        f"+ Q4 consensus EPS {q4_eps:.15g} [s:{q4['id']}] = implied FY GAAP EPS {implied:.15g}; "
        f"FY consensus EPS {fy_eps:.15g} [s:{fy['id']}]; gap {gap_text}"
    )


_UNIT_OF = {
    **dict.fromkeys(("k", "thousand"), "k"),
    **dict.fromkeys(("m", "mn", "million"), "m"),
    **dict.fromkeys(("b", "bn", "billion"), "b"),
    **dict.fromkeys(("t", "tn", "trillion"), "t"),
    **dict.fromkeys(("%", "percent"), "%"),
}
_SCALE = {"": 1.0, "%": 1.0, "k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}


def _range_end(name: str) -> str:
    return (
        rf"(?P<{name}_sign>US\$|[$€£¥]|(?-i:[A-Z]{{3}})\s?)?\s?(?P<{name}>\d[\d,]*(?:\.\d+)?)"
        rf"(?:\s?(?P<{name}_unit>%|(?:thousand|million|billion|trillion|percent|[mbt]n|[kmbt])\b))?"
    )


_RANGE = re.compile(  # "$130-145B", "3% to 4%"; "and" joins two ends only after "between"
    rf"(?<![\w.,])(?P<between>between\s+)?{_range_end('low')}"
    rf"\s*(?(between)(?:and|to|[-\u2013\u2014])|(?:to|[-\u2013\u2014]))\s*"
    rf"{_range_end('high')}(?!\w|[.,]\d)",
    re.IGNORECASE,
)


def _stated_high(sentence: str, low: float, unit_of_claim: str) -> float | None:
    """The high end of a range whose low end is ``low``. The ends share a unit or state the same
    one, so "$2 million to $3 billion" and "$130 to $145 billion of sales and 3%" do not mix."""
    for found in _RANGE.finditer(sentence):
        unit = _UNIT_OF.get((found["high_unit"] or "").lower(), "")
        own = _UNIT_OF.get((found["low_unit"] or "").lower(), "")
        signs = {s.strip() for s in (found["low_sign"], found["high_sign"]) if s}
        if (own and own != unit) or len(signs) > 1:
            continue
        scale = 0.01 if unit == "%" and unit_of_claim == "ratio" else _SCALE[unit]
        a, b = (float(found[end].replace(",", "")) * scale for end in ("low", "high"))
        if b > a and math.isclose(a, low, rel_tol=1e-9):
            return b
    return None


def _own_sentences(quote: str, passage: str) -> list[str]:
    """The sentences of a passage that a claim's quote is from; none when it fits several."""
    said = artifacts.sentences(passage)
    holding = [s for s in said if quote and quote in s]
    return holding if len(holding) == 1 else [] if holding else [s for s in said if s in quote]


@dataclass(frozen=True)
class _GuideRange:
    """A current guidance claim with two ends. ``text`` is the range with its cites, as the code
    writes it out for a ``{f:ID}`` token."""

    metric: str
    low: float
    high: float
    unit: str
    fact_id: int
    target: str
    quote: str
    passage: str  # the passage cite, when only the passage states the high end
    text: str

    @property
    def cite(self) -> str:
        return f"[f:{self.fact_id}]"

    def bounds(self) -> str:
        cites = f"{self.cite} {self.passage}".strip()
        return f'{self.low:,.15g} to {self.high:,.15g} {self.unit} {cites} "{self.quote}"'

    def line(self) -> str:
        return f"guidance range, {self.metric} through {self.target}: {self.bounds()}"


def _guidance_ranges(store: KernelStore, ticker: str, on: str) -> tuple[_GuideRange, ...]:
    """The issuer's standing guidance that has a low and a high end. Superseded guidance is left
    out. A carried claim can hold the low end alone: its high end is read from its own words."""
    since = _years_before(on, 1)
    claims = [
        c
        for c in commitments.claims(store, ticker)
        if c.made and c.made <= on and c.target >= since
    ]
    ids = [c.passage_id for c in claims if c.high is None and c.passage_id is not None]
    passages = {int(p["id"]): str(p["text"]) for p in store.passages(ids=ids)} if ids else {}
    rows = {int(r["id"]): r for r in store.facts_by_id([c.fact_id for c in claims])}
    out: list[_GuideRange] = []
    for c in claims:
        high, quote, passage = c.high, c.quote, ""
        if high is None and c.passage_id in passages:
            quote = commitments.stating(c)
            for sentence in _own_sentences(quote, passages[c.passage_id]):
                if (high := _stated_high(sentence, c.low, c.unit or "")) is not None:
                    quote, passage = sentence, f"[p:{c.passage_id}]"
                    break
        if high is None or high <= c.low:
            continue
        ends = " to ".join(artifacts.amount_text(rows[c.fact_id], v) for v in (c.low, high))
        out.append(
            _GuideRange(
                c.metric_key,
                c.low,
                high,
                c.unit or "",
                c.fact_id,
                c.target,
                quote,
                passage,
                f"{ends} [f:{c.fact_id}] {passage}".rstrip(),
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class _Peer:
    evidence: dcf_readiness.Peer
    period: str

    def multiple(self) -> str:
        p = self.evidence
        return "no multiple on file" if p.multiple is None else f"{p.multiple:.15g}x"

    def line(self) -> str:
        p = self.evidence
        return f"peer forward P/E, {p.ticker}: {self.multiple()} ({self.period}) {p.cite}" + (
            f" (outside the median: {p.reason})" if p.reason else ""
        )


def _peers(store: KernelStore, ticker: str, on: str) -> tuple[_Peer, ...]:
    median, outside = dcf_readiness.peers(store, ticker, on)
    peers = (*median, *outside)
    rows = store.series_by_id([int(p.cite[3:-1]) for p in peers if p.multiple is not None])
    period_by_cite = {
        f"[s:{row['id']}]": row["period_end"]
        or json.loads(row["detail_json"] or "{}").get("fiscal_year_end")
        for row in rows
    }
    return tuple(
        _Peer(
            p, f"FY ending {end}" if (end := period_by_cite.get(p.cite)) else "FY period not stored"
        )
        for p in peers
    )


def _balance_evidence(
    store: KernelStore,
    ticker: str,
    inputs: Mapping[str, Any],
    end: dt.date,
    on: str,
    equity_m: float | None,
    *,
    hide_price: bool = False,
    provenance: Mapping[str, str] | None = None,
) -> list[str]:
    """What the balance sheet holds beside the business, and year-to-date cash flow that the
    reported quarters do not bear out. ``hide_price`` keeps the prior value out of a blind pass:
    a share of equity value would give it away."""
    lines: list[str] = []
    if (strategic := _number(inputs.get("strategic_investments_m"))) is not None:
        shares = _number(inputs.get("diluted_shares_m"))
        scale = float(inputs.get("adr_ratio", 1)) * float(inputs.get("fx_to_usd", 1))
        equity = per_share = ""
        if equity_m and not hide_price:
            equity = f"{strategic / equity_m:.8%} of base model equity value"
        if shares and not hide_price:
            per_share = f"${strategic / shares * scale:.15g} per traded share"
        cite = (provenance or {}).get("strategic_investments_m")
        label = (
            f"strategic_investments_m: {strategic:,.15g}m {cite}"
            if cite
            else f"strategic_investments_m: {strategic:,.15g}m"
        )
        lines.append("; ".join(filter(None, (label, equity, per_share))))
    ytd = inputs.get("ytd")
    model = (
        _number(cast(Mapping[str, Any], ytd).get("operating_cash_flow_m"))
        if isinstance(ytd, Mapping)
        else None
    )
    if model is None:
        model = _number(inputs.get("ytd:operating_cash_flow_m"))
    if model is None:
        return lines
    credit_sleeve = (
        bool(inputs.get("overlay"))
        and float(_number(inputs.get("open:credit_book_m")) or 0.0) > 0
        and _number(inputs.get(dcf_drivers.CREDIT_CASH)) is not None
    )
    if credit_sleeve:
        return lines
    cutoff = (
        dt.date.fromordinal(int(inputs["balance_date"])).isoformat()
        if inputs.get("balance_date")
        else on
    )
    periods = dcf_history.spans(end)
    this_year = {q: periods[dcf_history.THIS_YEAR + q] for q in range(3)}
    expected = [
        q
        for q, span in this_year.items()
        if span.end.isoformat() <= cutoff or _near_end(cutoff, span.end)
    ]
    cfo = [
        f
        for f in facts.get(store, ticker, [_CFO]).facts
        if f.dims == "{}" and f.value is not None and f.period_end <= min(cutoff, on)
    ]
    held = dcf_history.facts_by_column(cfo, this_year, balance=False)
    if expected and all(q in held for q in expected):
        reported = sum(dcf_history.scale_millions(held[q]) for q in expected)
        gap = _relative(model, reported)
        if (gap is not None and abs(gap) > 0.15 + 1e-12) or (reported == 0 and model != 0):
            cites = " ".join(held[q].cite for q in expected)
            shown = f"{gap:+.6%}" if gap is not None else "undefined (zero reported CFO)"
            lines.append(
                f"YTD CFO GAP through {held[expected[-1]].period_end}: model {model:,.15g}m vs "
                f"summed reported quarterly CFO {reported:,.15g}m {cites}; gap {shown}"
            )
    return lines


@dataclass(frozen=True)
class _Evidence:
    consensus_basis: str
    guidance: tuple[_GuideRange, ...]
    peers: tuple[_Peer, ...]


def _evidence(
    store: KernelStore,
    ticker: str,
    end: dt.date,
    on: str,
    inputs: Mapping[str, Any] | None = None,
) -> _Evidence:
    return _Evidence(
        _consensus_basis(store, ticker, inputs or {}, end, on),
        _guidance_ranges(store, ticker, on),
        _peers(store, ticker, on),
    )


def _window_label(first_day: str, last_day: str) -> str:
    days = (dt.date.fromisoformat(last_day[:10]) - dt.date.fromisoformat(first_day[:10])).days
    if days >= 300:
        years = max(1, round(days / 365.25))
        return f"{years}Y"
    months = max(1, round(days / 30.4375))
    return f"{months}M"


def _own_historical_multiples(
    store: KernelStore,
    ticker: str,
    inputs: Mapping[str, Any],
    on: str,
) -> list[str]:
    """Own forward P/E, trailing GAAP P/E, and historical P/E & EV/EBITDA median/min/max with
    exact window length (e.g., 3Y/5Y) computed from stored price + filing history."""
    lines: list[str] = []
    sym = issuers.kernel_ticker(ticker)
    own = dcf_readiness.own_multiple(store, sym, on)
    if own.now is not None:
        usual = "" if own.usual is None else f"; median of its history {own.usual:.1f}x"
        lines.append(f"own forward P/E: {own.now:.1f}x {own.cite}{usual} ({own.span})")

    has_trailing_stats = False
    if (past := dcf_readiness.own_trailing(store, sym, on)) is not None:
        words = f"own trailing GAAP P/E, another basis than forward: {past.now:.1f}x {past.cite}"
        for name, value in (("low", past.low), ("median", past.usual), ("high", past.high)):
            words += "" if value is None else f"; {name} {value:.1f}x"
        words += "" if past.share is None else f"; at or above {past.share:.0%} of them"
        lines.append(f"{words} ({past.span}) {past.history}".rstrip())
        if past.usual is not None and past.low is not None and past.high is not None:
            has_trailing_stats = True
            m = re.search(r"(\d{4}-\d{2}(?:-\d{2})?)\s+to\s+(\d{4}-\d{2}(?:-\d{2})?)", past.span)
            if m:
                d0 = m[1] if len(m[1]) == 10 else f"{m[1]}-01"
                d1 = m[2] if len(m[2]) == 10 else f"{m[2]}-01"
                win = _window_label(d0, d1)
            else:
                win = f"{valuation.PERCENTILE_YEARS}Y"
            lines.append(
                f"own historical P/E ({win} window): median {past.usual:.1f}x, "
                f"min {past.low:.1f}x, max {past.high:.1f}x {past.history}".rstrip()
            )

    raw_prices = store.series(f"price:{sym}", end=on)
    prices = sorted(
        (
            dt.date.fromisoformat(str(r["observed_on"])[:10]),
            float(r["value"]),
            str(r["currency"] or "USD").upper(),
        )
        for r in raw_prices
        if r["value"] is not None and float(r["value"]) > 0
    )
    if not prices:
        return lines

    rep_ccy = issuers.currency(sym).upper()
    adr = float(inputs.get("adr_ratio") or issuers.adr_ratio(sym) or 1.0)
    if adr <= 0:
        adr = 1.0
    fallback_fx = float(inputs.get("fx_to_usd") or 0.0)
    splits = market.splits(store, sym)

    def _nearest_bar(target: dt.date, max_days: int = 45) -> tuple[float, str] | None:
        best: tuple[int, float, str] | None = None
        for day, px, ccy in prices:
            delta = abs((day - target).days)
            if delta <= max_days and (best is None or delta < best[0]):
                best = (delta, px, ccy)
        return (best[1], best[2]) if best is not None else None

    def _local_price_at(px: float, px_ccy: str, end_str: str) -> float | None:
        per_ord = px / adr if px_ccy == "USD" and rep_ccy != "USD" else px
        if px_ccy == rep_ccy:
            return per_ord
        conv = market.to_currency(store, per_ord, px_ccy, rep_ccy, end_str)
        if conv is not None and conv[0] > 0:
            return float(conv[0])
        if px_ccy == "USD" and fallback_fx > 0:
            return per_ord / fallback_fx
        return None

    def _shares_millions(f: facts.ResolvedFact) -> float:
        if f.unit in ("shares", "count", None):
            return float(f.value or 0.0) / 1e6
        return dcf_history.scale_millions(f)

    def _split_factor_after(end_str: str) -> float:
        factor = 1.0
        for day, ratio in splits:
            if end_str < day <= on and ratio > 0:
                factor *= ratio
        return factor

    # Compute own historical P/E and EV/EBITDA from FY filings + historical price & FX
    metric_keys = [
        "fin:operating_income",
        "fin:depreciation_and_amortization",
        "fin:net_income",
        "fin:eps_diluted",
        "fin:weighted_avg_shares_diluted",
        "fin:common_shares_outstanding",
        "fin:total_debt",
        "fin:long_term_debt",
        "fin:short_term_debt",
        "fin:cash_and_equivalents",
        "fin:short_term_investments",
        "fin:cash_and_short_term_investments",
    ]
    plain = [
        f
        for f in facts.get(store, sym, metric_keys, as_of=on).facts
        if f.dims == "{}"
        and f.value is not None
        and f.period_end <= on
        and (
            f.metric_key in ("fin:weighted_avg_shares_diluted", "fin:common_shares_outstanding")
            or not f.currency
            or f.currency.upper() == rep_ccy
        )
    ]
    by_end: dict[str, dict[str, facts.ResolvedFact]] = {}
    for f in plain:
        if f.period_type == "FY":
            by_end.setdefault(f.period_end, {})[f.metric_key] = f

    # Detect unrecorded stock-split jumps (>1.8x single-year share jump) so split-distorted years are skipped
    ordered_ends = sorted(by_end)
    raw_sh_by_end: dict[str, float] = {}
    for end_str in ordered_ends:
        sh_f = by_end[end_str].get("fin:weighted_avg_shares_diluted") or by_end[end_str].get(
            "fin:common_shares_outstanding"
        )
        if sh_f is not None and sh_f.value and float(sh_f.value) > 0:
            raw_sh_by_end[end_str] = _shares_millions(sh_f) * _split_factor_after(end_str)
    latest_sh = (
        raw_sh_by_end[ordered_ends[-1]]
        if ordered_ends and ordered_ends[-1] in raw_sh_by_end
        else None
    )

    def _split_clean(end_str: str) -> bool:
        sh_here = raw_sh_by_end.get(end_str)
        if sh_here is None or latest_sh is None or sh_here <= 0 or latest_sh <= 0:
            return True
        ratio = max(sh_here, latest_sh) / min(sh_here, latest_sh)
        return ratio <= 1.8

    if not has_trailing_stats:
        pe_pts: list[tuple[str, float]] = []
        for end_str in ordered_ends:
            if not _split_clean(end_str):
                continue
            row_f = by_end[end_str]
            bar = _nearest_bar(dt.date.fromisoformat(end_str[:10]))
            if bar is None:
                continue
            local_px = _local_price_at(bar[0], bar[1], end_str)
            if local_px is None or local_px <= 0:
                continue
            pe: float | None = None
            sh_m = raw_sh_by_end.get(end_str)
            if "fin:net_income" in row_f and sh_m is not None and sh_m > 0:
                ni_m = dcf_history.scale_millions(row_f["fin:net_income"])
                if ni_m > 0:
                    mcap_m = local_px * sh_m
                    pe = mcap_m / ni_m
            elif "fin:eps_diluted" in row_f and float(row_f["fin:eps_diluted"].value or 0.0) > 0:
                eps_adj = float(row_f["fin:eps_diluted"].value or 0.0) / _split_factor_after(
                    end_str
                )
                if eps_adj > 0:
                    pe = local_px / eps_adj
            if pe is not None and 1.0 <= pe <= 200.0:
                pe_pts.append((end_str, pe))
        if pe_pts:
            vals = [v for _, v in pe_pts]
            win = _window_label(pe_pts[0][0], pe_pts[-1][0]) if len(pe_pts) >= 2 else "1Y"
            lines.append(
                f"own historical P/E ({win} window, {pe_pts[0][0][:7]} to {pe_pts[-1][0][:7]}, "
                f"n={len(pe_pts)}): median {statistics.median(vals):.1f}x, "
                f"min {min(vals):.1f}x, max {max(vals):.1f}x"
            )

    # Own historical EV/EBITDA: check stored valuation series first, else compute from price + FY filings
    ev_series = [
        (str(r["observed_on"])[:10], float(r["value"]))
        for r in store.series(f"valuation:{sym}:ev_ebitda", end=on)
        if r["value"] is not None and 0.5 <= float(r["value"]) <= 200.0
    ]
    if len(ev_series) >= 2:
        vals = [v for _, v in ev_series]
        win = _window_label(ev_series[0][0], ev_series[-1][0])
        lines.append(
            f"own historical EV/EBITDA ({win} window, {ev_series[0][0][:7]} to "
            f"{ev_series[-1][0][:7]}, n={len(ev_series)}): median {statistics.median(vals):.1f}x, "
            f"min {min(vals):.1f}x, max {max(vals):.1f}x"
        )
    else:
        ev_pts: list[tuple[str, float]] = []
        for end_str in ordered_ends:
            if not _split_clean(end_str):
                continue
            row_f = by_end[end_str]
            ebit_f = row_f.get("fin:operating_income")
            da_f = row_f.get("fin:depreciation_and_amortization")
            sh_m = raw_sh_by_end.get(end_str)
            if ebit_f is None or sh_m is None or sh_m <= 0:
                continue
            ebitda_m = dcf_history.scale_millions(ebit_f) + (
                abs(dcf_history.scale_millions(da_f)) if da_f is not None else 0.0
            )
            if ebitda_m <= 0:
                continue
            bar = _nearest_bar(dt.date.fromisoformat(end_str[:10]))
            if bar is None:
                continue
            local_px = _local_price_at(bar[0], bar[1], end_str)
            if local_px is None or local_px <= 0:
                continue
            mcap_m = local_px * sh_m
            if "fin:total_debt" in row_f:
                debt_m = dcf_history.scale_millions(row_f["fin:total_debt"])
            else:
                lt_f = row_f.get("fin:long_term_debt")
                st_f = row_f.get("fin:short_term_debt")
                debt_m = dcf_history.scale_millions(lt_f) if lt_f is not None else 0.0
                debt_m += dcf_history.scale_millions(st_f) if st_f is not None else 0.0
            if "fin:cash_and_equivalents" in row_f and "fin:short_term_investments" in row_f:
                cash_m = dcf_history.scale_millions(
                    row_f["fin:cash_and_equivalents"]
                ) + dcf_history.scale_millions(row_f["fin:short_term_investments"])
            elif "fin:cash_and_short_term_investments" in row_f:
                cash_m = dcf_history.scale_millions(row_f["fin:cash_and_short_term_investments"])
            elif "fin:cash_and_equivalents" in row_f:
                cash_m = dcf_history.scale_millions(row_f["fin:cash_and_equivalents"])
            else:
                cash_m = 0.0
            ev_m = mcap_m + debt_m - cash_m
            if ev_m > 0:
                mult = ev_m / ebitda_m
                if 1.0 <= mult <= 200.0:
                    ev_pts.append((end_str, mult))
        if ev_pts:
            vals = [v for _, v in ev_pts]
            win = _window_label(ev_pts[0][0], ev_pts[-1][0]) if len(ev_pts) >= 2 else "1Y"
            lines.append(
                f"own historical EV/EBITDA ({win} window, {ev_pts[0][0][:7]} to "
                f"{ev_pts[-1][0][:7]}, n={len(ev_pts)}): median {statistics.median(vals):.1f}x, "
                f"min {min(vals):.1f}x, max {max(vals):.1f}x"
            )
    return lines


def refresh_ytd_changes(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    held_owner: Collection[str],
    on: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Auto-refresh stale ``ytd:*`` inputs directly from admitted YTD filing facts (skipping
    owner-overridden keys and skipping raw GAAP OCF equality on credit-sleeve issuers)."""
    raw_q = _number(inputs.get("ytd:quarters"))
    raw_fye = _number(inputs.get("fiscal_year_end"))
    if raw_q is None or raw_fye is None or round(raw_q) not in (1, 2, 3):
        return {}, {}
    ytd_q = round(raw_q)
    rep_ccy = issuers.currency(ticker).upper()
    credit_sleeve = (
        engine == "driver:take_rate"
        and bool(inputs.get("overlay"))
        and float(inputs.get("open:credit_book_m") or 0.0) > 0
        and _number(inputs.get(dcf_drivers.CREDIT_CASH)) is not None
    )
    first_end = dt.date.fromordinal(int(raw_fye))
    periods = dcf_history.spans(first_end)
    this_yr = {q: periods[dcf_history.THIS_YEAR + q] for q in range(ytd_q)}
    bal_ord = _number(inputs.get("balance_date"))
    cutoff_d = (
        dt.date.fromordinal(int(bal_ord)) + dt.timedelta(days=10)
        if bal_ord is not None
        else dt.date.fromisoformat(on[:10])
    )
    cutoff = min(cutoff_d.isoformat(), on)
    ytd_specs = (
        ("ytd:revenue_m", "fin:revenue", False),
        ("ytd:operating_cash_flow_m", "fin:net_cash_from_operating", False),
        ("ytd:capex_m", "fin:capital_expenditure", True),
        ("ytd:sbc_m", "fin:stock_based_compensation", True),
    )
    changes: dict[str, str] = {}
    reasons: dict[str, str] = {}
    for in_key, metric_key, use_abs in ytd_specs:
        if in_key in held_owner or in_key not in inputs:
            continue
        if in_key == "ytd:operating_cash_flow_m" and credit_sleeve:
            continue
        cur_val = _number(inputs.get(in_key))
        if cur_val is None:
            continue
        mf = [
            f
            for f in facts.get(store, ticker, [metric_key], as_of=on).facts
            if f.dims == "{}"
            and f.value is not None
            and f.period_end <= cutoff
            and (not f.currency or f.currency.upper() == rep_ccy)
        ]
        held = dcf_history.facts_by_column(mf, this_yr, balance=False)
        if len(held) != ytd_q:
            continue
        rep_tot = sum(
            abs(dcf_history.scale_millions(held[q]))
            if use_abs
            else dcf_history.scale_millions(held[q])
            for q in range(ytd_q)
        )
        if abs(cur_val - rep_tot) > 0.01 * max(abs(rep_tot), 1.0):
            cites = " ".join(held[q].cite for q in range(ytd_q))
            changes[in_key] = repr(round(rep_tot, 3))
            reasons[in_key] = f"Refreshed from admitted {ytd_q}Q YTD filing facts ({cites})."
    return changes, reasons


def _has_verified_cash_passage_cite(
    store: KernelStore,
    ticker: str,
    inputs: Mapping[str, Any],
    source: Mapping[str, Any] | None,
    on: str,
) -> bool:
    """Whether ``cash_m`` carries a verified primary footnote ``[p:id]`` citation in ``source``,
    carried ``why["cash_m"]``, or its ancestor provenance chain."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return False
    src = source or {}
    blobs: list[str] = []
    for bucket_name in ("from_facts", "refreshed", "reasons"):
        raw = cast(Mapping[str, Any], src.get(bucket_name) or {}).get("cash_m")
        if isinstance(raw, str):
            blobs.append(raw)
    for entry in cast(list[dict[str, Any]], src.get("overrides") or []):
        if str(entry.get("key") or "") == "cash_m" and isinstance(entry.get("reason"), str):
            blobs.append(str(entry["reason"]))
    ap = cast(Mapping[str, Any], src.get("assumption_pass") or {})
    for why_holder in (src.get("why"), ap.get("why")):
        why_cash = cast(Mapping[str, Any], why_holder or {}).get("cash_m")
        if isinstance(why_cash, str):
            blobs.append(why_cash)
        elif isinstance(why_cash, Mapping):
            blobs.extend(
                str(v) for v in cast(Mapping[str, Any], why_cash).values() if isinstance(v, str)
            )
    prov_cash = resolve_carried_provenance(store, ticker, inputs, src, on).get("cash_m")
    if isinstance(prov_cash, str):
        blobs.append(prov_cash)
    pids = list(
        dict.fromkeys(
            int(tok[3:-1])
            for blob in blobs
            for tok in _PRIMARY_CITE_RE.findall(blob)
            if tok.startswith("[p:")
        )
    )
    return bool(pids and store.issuer_passage_ids(issuer_id, pids))


def refresh_cash_changes(
    store: KernelStore,
    ticker: str,
    inputs: Mapping[str, Any],
    source: Mapping[str, Any] | None,
    held_owner: Collection[str],
    on: str,
    *,
    engine: str = "",
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Auto-refresh stale carried ``cash_m`` from admitted filing liquid cash facts.

    - On ``driver:*`` runs (which carry a coupled ``balance_date`` / ``total_debt_m`` /
      ``open:*`` / ``ytd:*`` balance sheet), restricts auto-refresh to same-period reconciliation
      (when carried ``cash_m > 1.05 * filing_liquid_cash`` with no verified ``[p:id]`` citation)
      so cash is never advanced ahead of debt or ``ytd:quarters`` without a full ``dcf.refresh``.
    - On ``fcff`` runs (no coupled ``balance_date``, resolved via ``source["balance_as_of"]``),
      refreshes when the filing is strictly newer than ``balance_as_of`` (>1% diff) or
      same-period and carried ``cash_m > 1.05 * filing_liquid_cash`` with no verified ``[p:id]``
      citation; never clobbers a post-IPO rolled-forward ``balance_as_of``.
    """
    if "cash_m" in held_owner or "cash_m" not in inputs:
        return {}, {}, {}
    cur_cash = _number(inputs.get("cash_m"))
    if cur_cash is None:
        return {}, {}, {}
    try:
        bridge = dcf.balance_sheet_bridge(store, ticker, on)
    except (KeyError, ValueError, TypeError, dcf.DcfError):
        return {}, {}, {}
    period_end = bridge.get("period_end")
    if not isinstance(period_end, str) or not period_end:
        return {}, {}, {}
    rep_ccy = issuers.currency(ticker).upper()
    bridge_ccy = str(bridge.get("currency") or "").upper()
    if bridge_ccy and rep_ccy and bridge_ccy != rep_ccy:
        return {}, {}, {}

    src = source or {}
    ap = cast(Mapping[str, Any], src.get("assumption_pass") or {})
    cites_map = cast(Mapping[str, tuple[str, ...]], bridge.get("cites") or {})
    filed_cash = _number(bridge.get("cash_m"))
    liq_cash = _number(bridge.get("liquid_cash_m"))
    mkt_nc = float(bridge.get("marketable_securities_nc_m") or 0.0)
    strategic = float(_number(inputs.get("strategic_investments_m")) or 0.0)

    target_cash: float | None = liq_cash if liq_cash is not None else filed_cash
    target_cites: tuple[str, ...] = (
        cites_map.get("liquid_cash_m") or cites_map.get("cash_m") or ()
        if liq_cash is not None
        else cites_map.get("cash_m") or ()
    )
    if strategic > 0 and mkt_nc > 0 and target_cash is not None:
        mkt_cites = cites_map.get("marketable_securities_nc_m") or ()
        strat_parts: list[str] = [
            *(
                str(cast(Mapping[str, Any], src.get(b) or {}).get("strategic_investments_m") or "")
                for b in ("from_facts", "refreshed", "reasons")
            ),
            *(
                str(entry.get("reason") or "")
                for entry in cast(list[dict[str, Any]], src.get("overrides") or [])
                if str(entry.get("key") or "") == "strategic_investments_m"
            ),
        ]
        for why_holder in (src.get("why"), ap.get("why")):
            why_strat = cast(Mapping[str, Any], why_holder or {}).get("strategic_investments_m")
            if isinstance(why_strat, str):
                strat_parts.append(why_strat)
            elif isinstance(why_strat, Mapping):
                strat_parts.extend(
                    str(v)
                    for v in cast(Mapping[str, Any], why_strat).values()
                    if isinstance(v, str)
                )
        prov_strat = resolve_carried_provenance(store, ticker, inputs, src, on).get(
            "strategic_investments_m"
        )
        if isinstance(prov_strat, str):
            strat_parts.append(prov_strat)
        strat_refs = " ".join(strat_parts)
        if any(str(c) in strat_refs for c in mkt_cites):
            mkt_set = set(mkt_cites)
            if filed_cash is not None and filed_cash >= target_cash - mkt_nc - 1e-6:
                target_cash = filed_cash
                target_cites = cites_map.get("cash_m") or tuple(
                    c for c in target_cites if c not in mkt_set
                )
            else:
                target_cash = max(0.0, target_cash - mkt_nc)
                target_cites = tuple(c for c in target_cites if c not in mkt_set)

    if target_cash is None or target_cash <= 0 or not target_cites:
        return {}, {}, {}

    is_driver = engine.startswith("driver:") or ("balance_date" in inputs)
    prior_date: dt.date | None = None
    bal_ord = _number(inputs.get("balance_date"))
    if bal_ord is not None:
        with suppress(ValueError, OverflowError):
            prior_date = dt.date.fromordinal(int(bal_ord))
    elif isinstance(src.get("balance_as_of"), str) and src["balance_as_of"]:
        with suppress(ValueError):
            prior_date = dt.date.fromisoformat(str(src["balance_as_of"])[:10])

    if prior_date is not None:
        prior_bal_iso = prior_date.isoformat()
        near_prior = _near_end(period_end, prior_date)
        strictly_fresher = period_end > prior_bal_iso and not near_prior
        same_or_newer = period_end >= prior_bal_iso or near_prior
    else:
        near_prior = True
        strictly_fresher = False
        same_or_newer = True

    if is_driver:
        # Coupled balance-sheet driver runs must not advance cash_m alone ahead of balance_date,
        # total_debt_m, open:*, or ytd:quarters (would distort net debt / double-count stub FCF).
        needs_refresh = (
            near_prior
            and cur_cash > 1.05 * target_cash
            and not _has_verified_cash_passage_cite(store, ticker, inputs, src, on)
        )
    else:
        needs_refresh = (
            strictly_fresher and abs(cur_cash - target_cash) > 0.01 * max(abs(target_cash), 1.0)
        ) or (
            same_or_newer
            and cur_cash > 1.05 * target_cash
            and not _has_verified_cash_passage_cite(store, ticker, inputs, src, on)
        )
    if not needs_refresh:
        return {}, {}, {}
    cites_str = " ".join(target_cites)
    return (
        {"cash_m": repr(round(target_cash, 3))},
        {"cash_m": f"Refreshed from admitted {period_end} filing liquid cash ({cites_str})."},
        {"cash_m": cites_str},
    )


def _enforce_fcff_perpetuity_floor(
    changes: dict[str, str],
    inputs: Mapping[str, Any],
    held_owner: Collection[str] = (),
) -> float | None:
    """Enforce ``terminal_capex_da >= 1.05`` and KVD reinvestment floor (implied RONIC <= 60%)
    when proposing ``fcff`` Perpetuity with terminal growth above 0.5%, even when
    ``terminal_capex_da`` or ``terminal_growth_g`` is carried unchanged from a prior run.
    Returns the applied floor when ``changes["terminal_capex_da"]`` is updated, else ``None``."""
    if "terminal_capex_da" in held_owner:
        return None

    def _eff_str(key: str) -> str:
        val = changes[key] if (key in changes and key not in held_owner) else inputs.get(key)
        return str(val or "").strip().lower()

    def _eff_num(key: str) -> float | None:
        if key in changes and key not in held_owner:
            return float(changes[key])
        return _number(inputs.get(key))

    if _eff_str("terminal_method") != "perpetuity":
        return None
    g_raw = _eff_num("terminal_growth_g")
    if g_raw is None or g_raw <= 0.005:
        return None
    cur_tcd = _eff_num("terminal_capex_da")
    floor = 1.05
    # When ronic is explicitly set on fcff Perpetuity, KVD TV enforces RR = g / ronic analytically.
    if _number(inputs.get("ronic")) is None:
        da_ratio = _number(inputs.get("da_ratio"))
        term_margin = _eff_num("terminal_op_margin")
        tax = _eff_num("tax_rate")
        if (
            da_ratio is not None
            and da_ratio > 0
            and term_margin is not None
            and term_margin > 0
            and tax is not None
        ):
            term_sbc = (
                0.0
                if inputs.get("margin_basis") == "gaap"
                else float(_number(inputs.get("terminal_sbc_pct")) or 0.0)
            )
            ebit_post = term_margin - term_sbc
            nopat_pct = ebit_post * (1.0 - tax)
            if nopat_pct > 0:
                nwc_raw = _number(inputs.get("nwc_pct"))
                nwc_pct = dcf.NWC_PCT if nwc_raw is None else float(nwc_raw)
                seg_terms: list[float] = []
                for s in dcf.segments(inputs):
                    sv = _eff_num(f"seg:{s}:term")
                    if sv is not None:
                        seg_terms.append(sv)
                g_nwc = min(seg_terms) if seg_terms else g_raw
                min_reinv_pct = (g_raw * nopat_pct) / 0.60
                nwc_reinv_pct = (g_nwc / (1.0 + g_nwc)) * nwc_pct if g_nwc > -0.99 else 0.0
                needed_tcd = 1.0 + max(0.0, (min_reinv_pct - nwc_reinv_pct) / da_ratio)
                floor = min(
                    BOUNDS["terminal_capex_da"][1],
                    max(floor, math.ceil(needed_tcd * 10_000) / 10_000),
                )
    if cur_tcd is None or cur_tcd < floor - 1e-9:
        changes["terminal_capex_da"] = repr(floor)
        return floor
    return None


def _stub_fraction(inputs: Mapping[str, Any]) -> float | None:
    """Remaining un-reported fraction of Year 1 when ``ytd:quarters`` is 1, 2, or 3."""
    raw = _number(inputs.get("ytd:quarters"))
    if raw is None:
        return None
    q = round(raw)
    return (4 - q) / 4.0 if q in (1, 2, 3) else None


_STUB_GROWTH_KEYS = frozenset({"expansion", "lost_customers", "contraction", "credit_book"})


def bound_stub_y1_shocks(
    changes: Mapping[str, str],
    inputs: Mapping[str, Any],
    engine: str,
    spec: dcf_drivers.Spec | None,
) -> dict[str, str]:
    """When ``ytd:quarters`` is 1, 2, or 3, bound newly proposed Year-1 bear/bull growth lever
    shocks proportionally to ``(4 - ytd_quarters) / 4`` so reported YTD actuals are never shifted."""
    frac = _stub_fraction(inputs)
    if frac is None or spec is None or engine not in dcf_drivers.ENGINES:
        return dict(changes)
    out = dict(changes)
    for v in spec.levers:
        base_lev = dcf_drivers.lever_of(engine, f"base:{v.key}")
        if base_lev is None or not base_lev.anchors or 1 not in base_lev.anchors:
            continue
        is_growth_lever = v.key in _STUB_GROWTH_KEYS or v.key.endswith(
            ("_growth", "_volume", "_price")
        )
        if not is_growth_lever or base_lev.unit != "pct":
            continue
        base_y1_key = f"base:{v.key}:y1"
        base_y1 = _number(
            float(out[base_y1_key]) if base_y1_key in out else inputs.get(base_y1_key)
        )
        if base_y1 is None:
            continue
        base_y2_key = f"base:{v.key}:y2"
        base_y2 = _number(
            float(out[base_y2_key]) if base_y2_key in out else inputs.get(base_y2_key)
        )
        for case in ("bear", "bull"):
            c_y1_key = f"{case}:{v.key}:y1"
            if c_y1_key not in out:
                continue
            c_y1 = float(out[c_y1_key])
            # Never mutate an unchanged carried value
            cur_y1 = _number(inputs.get(c_y1_key))
            if cur_y1 is not None and math.isclose(c_y1, cur_y1, rel_tol=1e-9, abs_tol=1e-9):
                continue
            c_y2_key = f"{case}:{v.key}:y2"
            c_y2 = _number(float(out[c_y2_key]) if c_y2_key in out else inputs.get(c_y2_key))
            y2_spread = abs(c_y2 - base_y2) if (c_y2 is not None and base_y2 is not None) else 0.0
            max_delta = min(frac * 0.25, frac * max(y2_spread, 0.20))
            delta = c_y1 - base_y1
            if abs(delta) > max_delta + 1e-9:
                bounded = round(base_y1 + math.copysign(max_delta, delta), 6)
                bounded = max(base_lev.low, min(base_lev.high, bounded))
                out[c_y1_key] = repr(bounded)
    return out


def context(
    store: KernelStore,
    ticker: str,
    inputs: dict[str, Any],
    *,
    on: str,
    spec: dcf_drivers.Spec | None = None,
    source: Mapping[str, Any] | None = None,
    engine: str = "fcff",
    hide_price: bool = False,
    evidence: _Evidence | None = None,
    equity_m: float | None = None,
) -> str:
    """Reported history and management's statements with fact cites, stored consensus,
    structured model historicals, a driver model's own evidence, carried input notes,
    the owner's overrides, and the current inputs."""
    lines, closed = _reported(store, ticker, on)
    end = dcf_history.first_forecast_end(inputs, on)
    evidence = evidence or _evidence(store, ticker, end, on, inputs)
    provenance = resolve_carried_provenance(store, ticker, inputs, source, on)
    lines += _stated(store, ticker, closed, on, evidence.guidance)
    if evidence.consensus_basis:
        lines.append(evidence.consensus_basis)
    lines += [p.line() for p in evidence.peers]
    lines += _own_historical_multiples(store, ticker, inputs, on)
    rep_ccy = issuers.currency(ticker).upper()
    rf_val, rf_cite = dcf.risk_free_rate_for(store, ticker, rep_ccy, on=on)
    rf_src = rf_cite if rf_cite else "default US 10Y"
    lines.append(f"base 10Y risk-free rate (+ country risk premium): {rf_val:.2%} ({rf_src})")
    if (stub_frac := _stub_fraction(inputs)) is not None:
        q_ytd = round(float(inputs["ytd:quarters"]))
        rem_q = 4 - q_ytd
        lines.append(
            f"YTD STUB CONSTRAINT: {q_ytd} of 4 quarters of Year 1 are already reported "
            f"(immutable actuals). Only the remaining {rem_q}/4 ({stub_frac:.0%}) of Year 1 is "
            f"un-reported; keep Year-1 bear and bull growth shocks proportional to {stub_frac:.0%} "
            "of the full-year shock band so reported YTD actuals are never shifted."
        )
    if equity_m is None and not hide_price and "strategic_investments_m" in inputs:
        model = engine if spec is None else dcf_drivers.PREFIX + spec.archetype
        with suppress(KeyError, ValueError, dcf.DcfError):
            equity_m = _number(dcf.ENGINES[model](inputs).get("equity_value_m"))
    lines += _balance_evidence(
        store, ticker, inputs, end, on, equity_m, hide_price=hide_price, provenance=provenance
    )
    for measure, label in (("revenue", "revenue"), ("eps", "EPS"), ("ebit", "EBIT")):
        for period, row in market.current_consensus(store, ticker, measure, on).items():
            val = float(row["value"])
            fmt = f"{val:,.2f}" if measure == "eps" or abs(val) < 1_000 else f"{val:,.0f}"
            detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
            ago = cast(dict[str, Any], detail.get("trend") or {}).get("90")
            trend = (
                f" (90d change {val / float(ago) - 1.0:+.1%} [derived])"
                if isinstance(ago, (int, float)) and ago > 0
                else ""
            )
            lines.append(
                f"consensus {label} {period}: {fmt} {row['currency'] or ''} [s:{row['id']}]{trend}"
            )
    if spec is not None:
        lines += _history_lines(store, ticker, engine, inputs, spec, on)
        lines += _driver_evidence(store, ticker, end, spec, on, evidence.guidance)
    if source:
        lines += _carried_source_lines(source, hide_price=hide_price, provenance=provenance)
    lines += _thesis_and_readout_lines(store, ticker, on)
    if spec is None and inputs.get("margin_basis") == "gaap":
        lines.append(
            "Stored FCFF margin basis: GAAP. The margins in the current inputs below are shown "
            "before stock compensation, the basis to propose on; code stores yours as GAAP."
        )
        inputs = {**inputs, **_moved(inputs, 1)}  # the pass works before stock compensation
    stored = cast(list[dict[str, Any]], (source or {}).get("overrides") or [])
    held = {
        k: inputs.get(k, v)
        for k, v in dcf.owned(source or {}).items()
        if not (hide_price and k == "price")
    }
    lines += _owner_lines(held, {str(x["key"]): x.get("reason") for x in stored})
    left_out: tuple[str, ...] = (
        ("weight:", "margin_basis") if spec else ("bull:", "bear:", "weight:", "margin_basis")
    )
    if hide_price:
        left_out = (*left_out, "price")
    shown = {k: v for k, v in inputs.items() if not k.startswith(left_out)}
    return "\n".join([*lines, "Current model inputs:", json.dumps(shown, sort_keys=True)])


def _driver_evidence(
    store: KernelStore,
    ticker: str,
    end: dt.date,
    spec: dcf_drivers.Spec,
    on: str,
    ranges: Sequence[_GuideRange],
) -> list[str]:
    """Cross-check measures, spec historical metrics, company guidance, peers, and own multiples."""
    lines = [
        f"lever {v.key}: {v.label} ({v.unit}; {'' if v.disclosed else 'not '}disclosed by the company)"
        for v in spec.levers
    ]
    lines += [f"not modeled: {text}" for text in spec.not_modeled]

    def _ordered_facts(metric: str) -> list[facts.ResolvedFact]:
        return sorted(
            (
                f
                for f in facts.get(store, ticker, [metric]).facts
                if f.dims == "{}" and f.value is not None and f.period_end <= on
            ),
            key=lambda f: (f.period_end, f.period_type or ""),
        )

    for label, metric in spec.cross_checks:
        found = _ordered_facts(metric)
        by_year: dict[str, facts.ResolvedFact] = {}
        for f in found:
            if f.period_type in ("FY", "Q4"):
                yr = f.period_end[:4]
                if yr not in by_year or f.period_type == "FY":
                    by_year[yr] = f
        annuals = [by_year[yr] for yr in sorted(by_year)][-3:]
        picked_map = {(f.period_end, f.period_type or ""): f for f in (*annuals, *found[-3:])}
        newest = [picked_map[k] for k in sorted(picked_map)]
        lines += [
            f"cross-check, {label}, {f.period_type or 'period'} {f.period_end}: {f.value:g} "
            f"{f.unit or ''} {f.cite}"
            for f in newest
        ] or [f"cross-check, {label}: no figure on file"]
    seen_metrics = set(HISTORY) | set(HISTORY_EXTRA) | {m for _, m in spec.cross_checks}
    for row_key, metric in sorted(spec.historical_metrics):
        if metric in seen_metrics:
            continue
        seen_metrics.add(metric)
        lines += [
            f"historical metric, {row_key} ({metric}), {f.period_type or 'period'} {f.period_end}: "
            f"{_fmt_fact_val(float(f.value))} {f.unit or ''} {f.cite}"
            for f in _ordered_facts(metric)[-6:]
            if f.value is not None
        ]
    for g in dcf_readiness.guidance(store, ticker, end).values():
        if any(r.cite == g.cite for r in ranges):
            lines.append(
                f"company guidance for the year to {end}, {g.line}: see {g.cite} range above"
            )
            continue
        unit = "" if g.line.endswith(("_margin", "_eps")) else " million"
        lines.append(
            f"company guidance for the year to {end}, {g.line}: {g.low:g} to {g.high:g}{unit} {g.cite}"
        )
    return lines


_RECORD = (
    '{"field": "%s", "anchor_class": "calculation", "anchor": "%s", '
    '"counter_argument": "The strongest reason it is wrong, and its direction.", '
    '"confidence": "medium", "observable": "Quarterly release, segment table."}'
)
_CONFLICT = (
    '"owner_conflicts": [{"input": "the overridden input, as listed", "proposed": 0.1, '
    '"conflict": "Why the evidence disagrees."}]'
)
_TEXTS = (
    '"narrative": "The story.", "reasoning": "The key judgments.",\n'
    '"consensus_comparison": "The gap to consensus and its reason.",\n' + _CONFLICT
)
_PROSE_TASK = (
    "Python also stores and renders a factual summary beside your text: the headline values, the "
    "ranked sensitivities, the cross-check, the cash floors and the change from the prior run. "
    "Still write every item the skill asks for, each number once and the same as the computed "
    "one. Explain the business logic, the driver calibration and the peer "
    'judgment. In "reasoning", briefly justify the scenario weights (default 25/50/25 '
    "bear/base/bull) and state the probability-weighted expected value. Compare the peers that "
    "have a multiple on file, in prose or in an exit multiple record, explicitly name curated "
    "peers lacking multiples on file when peer coverage is partial, note when own multiple "
    'history is too short to test, and give a short rationale in "excluded_peers" for any you set '
    "aside. When rolling an IPO's balance_date past the latest 10-Q, keep cash_m and open:ppe_m "
    "consistent with that same balance date. Use the precomputed EPS basis when one is shown. "
    "When you cite guidance that is a range, state both ends: a {f:ID} token of a range writes "
    "out both."
)


def _asked(title: str, basis: str, text: str, shape: str) -> str:
    return (
        f"{title}\n\n<skill>\n{loop.skill('dcf')}\n</skill>\n\n<basis>\n{basis}\n</basis>\n\n"
        f"<evidence>\n{text}\n</evidence>\n\n{shape}"
    )


def prompt(ticker: str, text: str, names: list[str], *, gaap: bool = False) -> str:
    """The FCFF task. Its margins are always before stock compensation, whatever the run's basis.
    A ``gaap`` run stores them after it, so its prose must call them that."""
    segs = ", ".join(f'"{s}": {{"near_term_growth": 0.10, "terminal_growth": 0.03}}' for s in names)
    needed = ", ".join(f'"segments.{s}.near_term_growth"' for s in names)
    record = _RECORD % (
        "near_term_op_margin",
        "FY2025 operating income [f:ID] plus stock compensation [f:ID], over revenue [f:ID].",
    )
    basis = """Margin basis of this task: ex_sbc. Margins exclude stock compensation: start from \
the ex-SBC operating margin below, never from GAAP operating income over revenue. The model \
subtracts stock compensation itself, from each year's cash flow and from the terminal EBIT and \
EBITDA, so a GAAP margin would charge it twice. Converge capex toward maintenance (capex/D&A near \
1.0x) by the terminal year; under "Perpetuity" with positive growth, keep terminal_capex_da >= 1.05 \
so reinvestment obeys g = RR * RONIC. If strategic_investments_m appears in <evidence>, cite its \
footnote [p:ID] or filing [f:ID] directly alongside "strategic investments" and the dollar amount \
(never invent a cite ID)."""
    if gaap:
        basis += """ This run stores its margins as GAAP: code takes the run's stock compensation \
rates away from the two margins you return, and the model then subtracts no more. So the JSON \
margins are before stock compensation, but the saved model's margins are GAAP. In the prose and \
the records, call the model's margins GAAP, after stock compensation, and name the other basis \
each time you discuss a margin before it."""
    shape = f"""Give one record in "assumption_records" for each of these fields: {needed}, \
"near_term_op_margin", "terminal_op_margin", and "exit_multiple_y5" and "exit_multiple" \
(exit-multiple method) or "terminal_growth_g" (perpetuity). You may add records for the other \
fields. The model has one value for each field: propose the base case.

Set two exit multiples on the one exit_basis, each for the business a buyer would see in that \
year. "exit_multiple_y5" prices a sale at the end of Year 5: tie it to Year-5 revenue and EBITDA \
growth and to the lifecycle stage the company has reached by then. "exit_multiple" prices the \
mature business at the end of Year 10: tie it to Year-10 growth. Never copy one to the other. \
When growth still fades between the two years, the multiples normally differ; if yours are \
equal, say why in the "exit_multiple_y5" record. The Year-5 multiple sets the Year-5 exit return \
only, not the fair value. The bear and bull cases move both multiples by the same turns. Under \
"Perpetuity" the model uses neither, so give null for "exit_multiple_y5".

{_PROSE_TASK}

Return ONLY a JSON object with these keys ("owner_conflicts" is [] without a conflict):
{{"segments": {{{segs}}}, "near_term_op_margin": 0.20, "terminal_op_margin": 0.25,
"tax_rate": 0.21, "capex_pct_revenue": 0.05, "terminal_capex_da": 1.05,
"terminal_method": "Exit multiple", "exit_basis": "EV/EBITDA", "exit_multiple_y5": 18.0,
"exit_multiple": 15.0, "terminal_growth_g": 0.03, "excluded_peers": {{}}, {_TEXTS},
"assumption_records": [{record}]}}
terminal_method is "Exit multiple" or "Perpetuity"; exit_basis is one of {", ".join(BASES)}."""
    title = f"You are a valuation analyst setting a 10-year FCFF DCF for {ticker} in the style of "
    return _asked(title + "Aswath Damodaran.", basis, text, shape)


_BUILDS = {
    "capacity_capex": "The segments share one gross margin and one capital base. Capex and the "
    "growth of the segments must fit each other: say what capacity the growth needs.",
    "take_rate": "Revenue is the gross volume of a segment times its take rate. Volume growth and "
    "the take rate are separate judgments: incentives and mix move the take rate.",
    "wafer": "Revenue is wafers shipped times the price of a wafer, for each group of nodes. "
    "Shipments need capacity, and the move to newer nodes shows in the price.",
    "units_dtc": "Each channel has its own growth and gross margin, so the mix of channels moves "
    "the company's margin. Inventory is in days of the cost of goods sold before stock compensation "
    "and depreciation, the cost this model has. The reported days use the full cost, which is "
    "higher, so work the days out again on this cost: copied days give too little inventory.",
}
_SLEEVE = """ The payments and credit business adds payments volume times its take rate and the \
average credit book times its yield. Its credit losses are a cost line of their own: do not put \
them in the gross margin of that business. The debt that funds the credit book is part of that \
business and not of the company's total debt. The owners' cash in the book is the part that others \
do not fund: a lower funded share takes cash for the whole book, not only for its growth."""


def _build(spec: dcf_drivers.Spec) -> str:
    if spec.archetype not in _BUILDS:
        return ""
    named = "; ".join(
        f'"{s.key}" is {s.label}' + (f" ({s.units} times {s.price})" if s.units else "")
        for s in spec.segments
    )
    return f"\n{_BUILDS[spec.archetype]}{_SLEEVE if spec.overlay else ''} Segments: {named}."


def driver_prompt(ticker: str, text: str, engine: str, spec: dcf_drivers.Spec) -> str:
    """The task of a driver model: each lever of the spec, for each case, on the GAAP basis."""
    keys = [v.key for v in spec.levers]
    rows: list[str] = []
    for key in keys:
        lever = dcf_drivers.lever_of(engine, f"base:{key}")
        one = "[0.1, 0.1, 0.1, 0.1]" if lever and lever.anchors else "12.0"
        cases = ", ".join(f'"{case}": {one}' for case in dcf_drivers.CASES)
        rows.append(f'"{key}": {{{cases}}}')
    levers = ",\n".join(rows)
    years = ", ".join(str(y) for y in dcf_archetypes.ANCHORS)
    own = "stock compensation"
    if dcf_archetypes.ARCHETYPES[spec.archetype].depreciates:
        own += (
            " and before depreciation (each forecast year's depreciation equals "
            "depreciation_rate * beginning-of-year PP&E, so Y1 D&A = depreciation_rate:1 * "
            "open:ppe_m; same-year CapEx enters PP&E at year-end and begins depreciating the "
            "following year, matching CIP / placed-in-service lag)"
        )
    basis = f"""Margin basis of this task: gaap. The model builds a GAAP income statement and \
charges stock compensation once, through the lever "sbc". The gross margin and operating cost \
levers are before {own}: do not put it in them as well. Never add it back to \
operating income, to cash flow or to the terminal EBITDA. The exit multiple applies to EBITDA after \
stock compensation. If strategic_investments_m appears in <evidence>, cite its footnote [p:ID] or \
filing [f:ID] directly alongside "strategic investments" and the dollar amount (never invent a cite ID).{_build(spec)}"""
    record = _RECORD % (keys[0], "FY2025 figure [f:ID] over revenue [f:ID].")
    shape = f"""Give each lever for bear, base and bull. A list holds the values of forecast years \
{years}; the model draws a straight line between them. Rates are decimals. Use null for a value \
that no evidence supports. Give one record in "assumption_records" for each of these fields: \
{", ".join(f'"{k}"' for k in keys)}. A record covers all three cases.

Put cited source figures ([f:ID]/[s:ID] or {{f:ID}}) in their own sentences; state proposed \
forecast inputs in separate sentences without cite tokens.

{_PROSE_TASK}

Return ONLY a JSON object with these keys ("owner_conflicts" is [] without a conflict). \
The values here show the shape only:
{{"levers": {{{levers}}},
"excluded_peers": {{}}, {_TEXTS},
"assumption_records": [{record}]}}"""
    title = f"You are a valuation analyst setting the levers of a 10-year driver DCF for {ticker}."
    return _asked(title, basis, text, shape)


def _parse(text: str) -> dict[str, Any]:
    body = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    start, end = body.find("{"), body.rfind("}")
    try:
        raw: object = json.loads(body[start : end + 1])
    except ValueError as error:
        raise dcf.DcfError("the assumption pass returned no JSON object") from error
    if not isinstance(raw, dict):
        raise dcf.DcfError("the assumption pass returned no JSON object")
    return cast(dict[str, Any], raw)


def _num(value: object, bound: tuple[float, float]) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value) if bound[0] <= float(value) <= bound[1] else None


def _states(figure: artifacts.Figure, bound: float) -> bool:
    """Whether a figure is this end of a range, on the scales the citation gate reads."""
    sizes = [abs(bound)]
    if figure.percent_like:
        sizes += [abs(bound) * 100.0] if abs(bound) <= 1.5 else []
    elif figure.scale == 1.0:
        sizes += [abs(bound) / _SCALE[unit] for unit in ("k", "m", "b")]
    return any(abs(size - figure.value) <= figure.tolerance + 1e-9 for size in sizes)


def _cut_ranges(text: str, guidance: Sequence[_GuideRange]) -> list[dict[str, str]]:
    """Each cited range whose citing sentences state one of its ends and not the other."""
    out: list[dict[str, str]] = []
    for guide in guidance:
        citing = [s for s in artifacts.sentences(text) if guide.cite in s]
        figures = [figure for sentence in citing for figure in artifacts.figures(sentence)]
        low, high = (
            next((f for f in figures if _states(f, end)), None) for end in (guide.low, guide.high)
        )
        if (stated := low or high) and not (low and high):
            out.append(
                {
                    "figure": stated.text,
                    "reason": "guidance_range_truncated",
                    "detail": f"state both ends: {guide.text}",
                }
            )
    return out


def _settle(
    store: KernelStore,
    text: str,
    *,
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> tuple[str, list[dict[str, str]]]:
    """Render ``{f:id}`` tokens, a guidance range with both ends, and return ``(rendered_text,
    failures)`` without sentences. A rendered text settles to itself, so ``save`` reads what
    ``propose`` passed in the same way."""
    for guide in guidance:
        token = rf"\{{f:{guide.fact_id}\}}(?:\s?\[f:{guide.fact_id}\])?"
        if guide.passage:
            token += rf"(?:\s?{re.escape(guide.passage)})?"
        text = re.sub(token, guide.text, text)
    rendered, failures, _ = artifacts.settled(store, text, require_case=False, issuer_id=issuer_id)
    failed = [{k: v for k, v in asdict(f).items() if k != "sentence"} for f in failures]
    return rendered, failed + _cut_ranges(rendered, guidance)


def _gate(
    store: KernelStore,
    text: str,
    *,
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> list[dict[str, str]]:
    """The gate's failures on rendered text, without the sentence: withheld prose is not stored."""
    return _settle(store, text, issuer_id=issuer_id, guidance=guidance)[1]


def _failed_gate(name: str, failure: Mapping[str, str]) -> str:
    detail = f" ({failure['detail']})" if failure.get("detail") else ""
    return f"{name} failed gate: {failure['reason']} on {failure['figure']!r}{detail}"


def _key(field: str, names: list[str]) -> str | None:
    if field in _FIELD:
        return _FIELD[field]
    part = field.split(".")
    ends = {"near_term_growth": "near", "terminal_growth": "term"}
    if len(part) == 3 and part[0] == "segments" and part[1] in names and part[2] in ends:
        return f"seg:{part[1]}:{ends[part[2]]}"
    return None


def _records(
    store: KernelStore,
    got: Mapping[str, Any],
    keys: Callable[[str], str | None],
    needed: list[str],
    *,
    driver: bool = False,
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each valid record keyed by the input or lever it explains (its text settled & gated)."""
    raw = got.get("assumption_records")
    why: dict[str, dict[str, Any]] = {}
    issues: list[str] = [] if isinstance(raw, list) else ["assumption_records is not a list"]
    fields: list[str] = []
    for item in cast(list[object], raw) if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            issues.append("a record is not an object")
            continue
        rec = cast(dict[str, Any], item)
        name = str(rec.get("field") or "")
        key, bad = keys(name), []
        if key is None:
            bad.append(f"record for unknown field {name!r}")
        elif name in fields:
            bad.append(f"duplicate record for {name}")
        if rec.get("anchor_class") not in CLASSES or rec.get("confidence") not in CONFIDENCE:
            bad.append(f"{name}: anchor_class or confidence is not an allowed value")
        elif rec["anchor_class"] == "judgment" and rec["confidence"] == "high":
            bad.append(f"{name}: a judgment anchor cannot carry high confidence")
        elif (
            driver
            and rec["anchor_class"] in ("reported_fact", "calculation")
            and not re.search(r"\[[fs]:\d+\]|\{f:\d+\}", str(rec.get("anchor")))
        ):
            bad.append(f"{name}: a {rec['anchor_class']} anchor needs the cite of its figure")
        for part, cap in RECORD_TEXT.items():
            text = rec.get(part)
            if not isinstance(text, str) or not text.strip() or len(text) > cap:
                bad.append(f"{name}: {part} is empty or longer than {cap} characters")
        fields.append(name)
        if bad or key is None:
            issues += bad
            continue
        kept = {k: rec[k] for k in ("field", "anchor_class", "confidence")}
        rendered_texts: dict[str, str] = {}
        rec_failed: list[dict[str, str]] = []
        for part in RECORD_TEXT:
            rendered, failed = _settle(
                store, str(rec[part]).strip(), issuer_id=issuer_id, guidance=guidance
            )
            rendered_texts[part] = rendered
            rec_failed += failed
        if rec_failed:
            why[key] = kept | {"withheld": rec_failed}
            issues.append(f"{name}: withheld by citation gate ({rec_failed[0]['reason']})")
        else:
            why[key] = kept | rendered_texts
    issues += [f"missing record for {f}" for f in needed if f not in fields]
    return why, issues


def _prose(
    store: KernelStore,
    got: Mapping[str, Any],
    *,
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> tuple[dict[str, str], dict[str, list[dict[str, str]]], list[str]]:
    """The prose that passed the gate, the failures of what was withheld, and the issues."""
    shown: dict[str, str] = {}
    withheld: dict[str, list[dict[str, str]]] = {}
    issues: list[str] = []
    limits = PROSE | ({"peer_comparison": 3_500} if "peer_comparison" in got else {})
    for name, cap in limits.items():
        text = got.get(name)
        if not isinstance(text, str) or not text.strip() or len(text) > cap:
            issues.append(f"{name} is empty or longer than {cap} characters")
        else:
            rendered, failed = _settle(store, text.strip(), issuer_id=issuer_id, guidance=guidance)
            if failed:
                withheld[name] = failed
                issues.append(f"{name}: withheld by citation gate ({failed[0]['reason']})")
            else:
                shown[name] = rendered
    return shown, withheld, issues


def _sbc_issues(
    store: KernelStore, ticker: str, got: Mapping[str, Any], sbc_pct: float, on: str
) -> list[str]:
    margin = _num(got.get("near_term_op_margin"), BOUNDS["near_op_margin"])
    reported, _ = dcf.sbc_basis(store, ticker, on)
    if margin is None or reported is None or sbc_pct <= dcf.SBC_MATERIAL:
        return []
    gaap = reported.value
    found = [f for f in facts.get(store, ticker, [OPERATING, SBC]).facts if f.dims == "{}"]
    raw = got.get("assumption_records")
    items = cast(list[object], raw) if isinstance(raw, list) else []
    records = [cast(dict[str, Any], r) for r in items if isinstance(r, dict)]
    anchor = " ".join(
        str(r.get("anchor")) for r in records if r.get("field") == "near_term_op_margin"
    )
    cited = {f.metric_key for f in found if f.cite in anchor}
    on_gaap = OPERATING in cited and SBC not in cited and margin < gaap + sbc_pct / 2
    if not on_gaap and not dcf.charges_sbc_twice(margin, gaap, sbc_pct):
        return []
    return [
        f"near_term_op_margin {margin:.1%} is not clear of the GAAP operating margin {gaap:.1%}, "
        "so stock compensation looks charged twice: propose the margin before stock compensation, "
        "or set a lower margin on purpose with kernel dcf edit"
    ]


def _gaap_issues(store: KernelStore, ticker: str, inputs: Mapping[str, Any], on: str) -> list[str]:
    if inputs.get("margin_basis") != "gaap":
        return []
    _, sbc = dcf.sbc_basis(store, ticker, on)
    rate = float(inputs.get("near_sbc_pct", 0.0))
    if sbc is not None and abs(rate - min(1.0, abs(sbc.value))) <= dcf.SBC_MATERIAL:
        return []
    reported = "no reported rate is on file" if sbc is None else f"reported {abs(sbc.value):.1%}"
    return [
        f"near_sbc_pct {rate:.1%} is not the reported stock compensation rate ({reported}), so a "
        "margin before stock compensation cannot be put on this run's gaap basis: set "
        "near_sbc_pct and terminal_sbc_pct with kernel dcf edit first"
    ]


@dataclass
class _Read:
    """The numbers of an answer, by run input: in range, out of range, and left as they are."""

    changes: dict[str, str] = field(default_factory=dict[str, str])
    refused: dict[str, object] = field(default_factory=dict[str, object])
    unproposed: list[str] = field(default_factory=list[str])

    def take(self, key: str, value: object, bound: tuple[float, float]) -> float | None:
        number = _num(value, bound)
        if number is not None:
            self.changes[key] = repr(number)
        elif value is None:
            self.unproposed.append(key)
        else:
            self.refused[key] = value
        return number


_ABSENT = "no value given"


def _terminal_fields(method: str) -> list[str]:
    """The terminal inputs an FCFF answer must explain under its terminal method."""
    return (
        ["exit_multiple_y5", "exit_multiple"]
        if method == "Exit multiple"
        else ["terminal_growth_g"]
    )


def _read_fcff(
    got: Mapping[str, Any],
    inputs: Mapping[str, Any],
    year1: float,
    *,
    held_owner: Collection[str] = (),
) -> _Read:
    out = _Read()
    segs = cast(dict[str, dict[str, object]], got.get("segments") or {})
    for s in dcf.segments(inputs):
        for name, part in (("near_term_growth", "near"), ("terminal_growth", "term")):
            out.take(f"seg:{s}:{part}", (segs.get(s) or {}).get(name, _ABSENT), BOUNDS[part])
    out.take("near_op_margin", got.get("near_term_op_margin", _ABSENT), BOUNDS["near_op_margin"])
    for key in (
        "terminal_op_margin",
        "tax_rate",
        "terminal_capex_da",
        "exit_multiple_y5",
        "exit_multiple",
        "terminal_growth_g",
    ):
        out.take(key, got.get(key, _ABSENT), BOUNDS[key])
    if inputs.get("margin_basis") == "gaap":
        for key in _MARGINS.keys() & out.changes.keys():
            moved = _moved({**inputs, key: float(out.changes[key])}, -1)
            out.changes[key] = repr(moved[key])
    capex = got.get("capex_pct_revenue", _ABSENT)
    share = _num(capex, BOUNDS["capex_pct_revenue"])
    if share is not None:
        out.changes["capex_y1_m"] = repr(share * year1)
    elif capex is None:
        out.unproposed.append("capex_y1_m")
    else:
        out.refused["capex_pct_revenue"] = capex
    for key, name, allowed in (
        ("terminal_method", "terminal_method", METHODS),
        ("terminal_basis", "exit_basis", BASES),
    ):
        if got.get(name) in allowed:
            out.changes[key] = str(got[name])
        elif got.get(name, _ABSENT) is None:
            out.unproposed.append(key)
        else:
            out.refused[key] = got.get(name, _ABSENT)
    applied_floor = _enforce_fcff_perpetuity_floor(out.changes, inputs, held_owner=held_owner)
    if applied_floor is not None:
        if "terminal_capex_da" in out.unproposed:
            out.unproposed.remove("terminal_capex_da")
        refused_tcd = out.refused.get("terminal_capex_da")
        if refused_tcd == _ABSENT or (
            isinstance(refused_tcd, (int, float))
            and not isinstance(refused_tcd, bool)
            and float(refused_tcd) < applied_floor
        ):
            out.refused.pop("terminal_capex_da", None)
    return out


def _read_drivers(
    got: Mapping[str, Any],
    engine: str,
    spec: dcf_drivers.Spec,
    inputs: Mapping[str, Any] | None = None,
    held_owner: Collection[str] = (),
) -> _Read:
    """Each lever of the spec for each case at the anchor years. Also linearly interpolates any
    pre-existing non-anchor year keys (e.g. ``y3``/``y4``/``y6``-``y9``) present in ``inputs``
    (unless owner-overridden) so stale intermediate years never leave cliffs behind."""
    out = _Read()
    raw = got.get("levers")
    levers = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    for unknown in sorted(set(levers) - {v.key for v in spec.levers}):
        out.refused[unknown] = levers[unknown]
    for v in spec.levers:
        body = levers.get(v.key)
        cases = cast(dict[str, object], body) if isinstance(body, dict) else {}
        for case in dcf_drivers.CASES:
            key = f"{case}:{v.key}"
            lever = dcf_drivers.lever_of(engine, key)
            assert lever is not None
            bound, value = (lever.low, lever.high), cases.get(case, _ABSENT)
            if not lever.anchors:
                out.take(key, value, bound)
                continue
            years = cast(list[object], value) if isinstance(value, list) else []
            if value is None:
                years = [None] * len(lever.anchors)
            if len(years) != len(lever.anchors):
                out.refused[key] = value
                continue
            anchor_eff: list[tuple[float | None, bool, bool]] = []
            for year, at in zip(lever.anchors, years, strict=True):
                a_key = f"{key}:y{year}"
                taken = out.take(a_key, at, bound)
                cur = inputs.get(a_key) if inputs is not None else None
                cur_num = (
                    float(cur)
                    if isinstance(cur, (int, float)) and not isinstance(cur, bool)
                    else None
                )
                if inputs is not None and a_key in held_owner:
                    eff = cur_num if cur_num is not None else taken
                elif taken is not None:
                    eff = taken
                else:
                    eff = cur_num
                changed = eff is not None and (cur_num is None or eff != cur_num)
                anchor_eff.append((eff, changed, taken is not None))
            if inputs is not None:
                for (a, b), ((low, low_chg, low_prop), (high, high_chg, high_prop)) in zip(
                    pairwise(lever.anchors), pairwise(anchor_eff), strict=True
                ):
                    if low is None or high is None:
                        continue
                    lo_b, hi_b = min(low, high), max(low, high)
                    for mid_y in range(a + 1, b):
                        mid_key = f"{key}:y{mid_y}"
                        if mid_key in inputs and mid_key not in held_owner:
                            mid_raw = inputs.get(mid_key)
                            mid_num = (
                                float(mid_raw)
                                if isinstance(mid_raw, (int, float))
                                and not isinstance(mid_raw, bool)
                                else None
                            )
                            out_of_band = mid_num is not None and (
                                mid_num < lo_b - 1e-9 or mid_num > hi_b + 1e-9
                            )
                            if low_chg or high_chg or (low_prop and high_prop and out_of_band):
                                interp = round(low + (high - low) * (mid_y - a) / (b - a), 6)
                                out.changes[mid_key] = repr(interp)
    if inputs is not None:
        out.changes = bound_stub_y1_shocks(out.changes, inputs, engine, spec)
    return out


def _conflicts(
    store: KernelStore,
    got: Mapping[str, Any],
    changes: Mapping[str, str],
    inputs: Mapping[str, Any],
    source: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    *,
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    held = {k: inputs.get(k, v) for k, v in dcf.owned(source).items()}
    out: dict[str, dict[str, Any]] = {
        k: {"owner": held[k], "proposed": v} for k, v in changes.items() if k in held
    }
    issues: list[str] = []
    raw = got.get("owner_conflicts")
    for item in cast(list[object], raw) if isinstance(raw, list) else []:
        told = cast(dict[str, Any], item) if isinstance(item, dict) else {}
        key, text = str(told.get("input") or ""), told.get("conflict")
        if key not in held:
            issues.append(f"owner conflict for {key!r}, which is not a number the owner set")
            continue
        if not isinstance(text, str) or not text.strip() or len(text) > CONFLICT_TEXT:
            issues.append(f"{key}: conflict is empty or longer than {CONFLICT_TEXT} characters")
            continue
        value = told.get("proposed")
        if key in _MARGINS and spec is None and inputs.get("margin_basis") == "gaap":
            number = _num(value, BOUNDS[key])
            value = None if number is None else _moved({**inputs, key: number}, -1)[key]
        entry = out.setdefault(key, {"owner": held[key], "proposed": value})
        rendered, failed = _settle(store, text.strip(), issuer_id=issuer_id, guidance=guidance)
        if failed:
            entry |= {"withheld": failed}
            issues.append(
                f"owner conflict {key}: withheld by citation gate ({failed[0]['reason']})"
            )
        else:
            entry |= {"conflict": rendered}
    return out, issues


def _driver_sbc_issues(
    store: KernelStore, ticker: str, preview: Mapping[str, Any], on: str
) -> list[str]:
    rows = cast(list[dict[str, Any]], (preview.get("outputs") or {}).get("rows") or [])
    reported, _ = dcf.sbc_basis(store, ticker, on)
    if not rows or reported is None or not rows[0]["revenue"]:
        return []
    first = rows[0]
    margin = first["non_gaap_operating_income"] / first["revenue"]
    if not dcf.charges_sbc_twice(margin, reported.value, first["sbc"] / first["revenue"]):
        return []
    return [
        f"the operating margin before stock compensation in year 1 is {margin:.1%}, not clear of "
        f"the GAAP operating margin {reported.value:.1%}, so stock compensation looks charged "
        "twice: propose the margin and cost levers before stock compensation"
    ]


def _spec(ticker: str, engine: str, inputs: Mapping[str, Any]) -> dcf_drivers.Spec:
    try:
        spec = dcf_drivers.load_spec(issuers.kernel_ticker(ticker))
        if spec is None:
            raise dcf.DcfError(f"{ticker}: a driver run needs a spec in dcf_specs for this pass")
        dcf_drivers.spec_check(spec, engine, inputs)
    except dcf_drivers.SpecError as error:
        raise dcf.DcfError(str(error)) from error
    return spec


def covers(engine: str) -> bool:
    """Whether the pass can propose the inputs of a run of ``engine``."""
    return engine == "fcff" or engine in dcf_drivers.ENGINES


def _case_inputs(detail: Mapping[str, Any], case: str) -> Mapping[str, Any]:
    """The inputs that make ``case`` the base case of the run's engine."""
    engine, inputs = str(detail["engine"]), cast(Mapping[str, Any], detail["inputs"])
    if case == "base":
        return inputs
    if engine in dcf.SHIFTED:
        return dcf.shift(engine, inputs, case, detail["scenarios"][case]["deltas"])
    return dcf_readiness._base_as(inputs, case)  # pyright: ignore[reportPrivateUsage]


def _cross_check(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any], case: str
) -> tuple[str | None, float | None]:
    """The terminal method that is not the headline of a case, and its value per share."""
    if engine == "fcff":
        on_growth = inputs.get("terminal_method") == "Perpetuity"
        method, name = (
            ("exit_multiple", "Exit multiple") if on_growth else ("perpetuity", "Perpetuity")
        )
        return method, dcf.value_of(engine, {**inputs, "terminal_method": name})
    if engine in dcf_drivers.ENGINES:
        method = "exit_multiple" if inputs.get("company_class") == "mature" else "perpetuity"
        return method, _number(_mapping(outputs.get("cross_check_value")).get(case))
    return None, None


def _cash_floor(
    engine: str, inputs: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    """The lowest year-end cash of a case. A driver model has a levered cash schedule, after
    interest and buybacks. FCFF has none: its cash is the opening balance plus free cash flow
    before debt, net of what the year has reported. Another engine has neither."""
    if engine in dcf_drivers.ENGINES:
        basis, balances = "levered", [(int(r["year"]), float(r["cash"])) for r in rows]
    elif engine == "fcff" and (cash := _number(inputs.get("cash_m"))) is not None:
        basis, balances = "unlevered", list[tuple[int, float]]()
        cash -= float(inputs.get("ytd:fcf_m", 0))
        for row in rows:
            cash += float(row["fcf"])
            balances.append((int(row["year"]), cash))
    else:
        return None
    if not balances:
        return None
    year, floor = min(balances, key=lambda pair: pair[1])
    return {"year": year, "cash_m": floor, "basis": basis}


def _mapping(value: object) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else {}


def build_factual_summary(
    detail: Mapping[str, Any], *, prior_run: Mapping[str, Any] | sqlite3.Row | None = None
) -> dict[str, Any]:
    """Summarize evaluated scenarios and diagnostics without reusing any writer text.

    A live price, when supplied, is in the traded share currency; None leaves the upsides out.
    All ``*_pct`` fields are fractional changes (0.10 means 10%). Cash is in reporting-currency
    millions. A case the engine cannot value has no cross-check and no cash floor.
    """
    engine = str(detail["engine"])
    inputs = cast(Mapping[str, Any], detail["inputs"])
    outputs = cast(Mapping[str, Any], detail["outputs"])
    scenarios = cast(Mapping[str, Any], detail["scenarios"])
    values = {
        case: _number(_mapping(scenarios.get(case)).get("value_per_share")) for case in _CASES
    }
    expected = _number(scenarios.get("expected"))
    price = _number(detail.get("live_price", inputs.get("price")))
    cross_checks: dict[str, Any] = {}
    floors: dict[str, Any] = {}
    for case in _CASES:
        cross_checks[case] = floors[case] = None
        if values[case] is None:
            continue
        with suppress(dcf.DcfError, ZeroDivisionError, OverflowError, ValueError):
            case_inputs = _case_inputs(detail, case)
            run = outputs if case == "base" else dcf.ENGINES[engine](case_inputs)
            floors[case] = _cash_floor(engine, case_inputs, run.get("rows") or [])
            method, other = _cross_check(engine, case_inputs, outputs, case)
            if method and other is not None:
                cross_checks[case] = {
                    "method": method,
                    "value_per_share": other,
                    "gap_pct": _relative(other, values[case]),
                }
    diagnostics = cast(Mapping[str, Any], detail.get("diagnostics") or {})
    summary: dict[str, Any] = {
        "headline": {
            **values,
            "expected": expected,
            "price": price,
            "base_upside_pct": _relative(values["base"], price) if price and price > 0 else None,
            "expected_upside_pct": _relative(expected, price) if price and price > 0 else None,
        },
        "ranked_sensitivities": [
            (r["rank"], r["label"], r["effect_per_share"])
            for r in diagnostics.get("largest_judgments_per_share") or ()
        ],
        "cross_check": cross_checks,
        "cash_floors": floors,
    }
    if prior_run is not None:
        prior, base = _number(prior_run["value"]), values["base"]
        summary["prior_bridge"] = {
            "run_id": prior_run["id"],
            "base_value": prior,
            "delta_per_share": base - prior if base is not None and prior is not None else None,
            "delta_pct": _relative(base, prior),
        }
    return summary


def _share_currency(ticker: str, run: sqlite3.Row, inputs: Mapping[str, Any]) -> str:
    """The currency of a model's value per share: that of the listing once ``fx_to_usd`` converts
    it, else the reporting currency. ``adr_ratio`` changes the share, never the currency."""
    if float(inputs.get("fx_to_usd") or 1.0) != 1.0:
        return str(run["currency"] or "USD")
    history = _mapping(dcf.detail_of(run).get("history"))
    return str(history.get("currency") or issuers.currency(ticker))


def _live_quote(
    store: KernelStore, ticker: str, run: sqlite3.Row, inputs: Mapping[str, Any], on: str
) -> tuple[sqlite3.Row | None, bool]:
    """The latest quote, and whether it is in the currency of the model's value per share.
    ``inputs`` are those of ``run`` or of a proposal made from it."""
    quote = store.series(f"price:{issuers.kernel_ticker(ticker)}", end=on, latest_only=True)
    if not quote or quote[0]["value"] is None:
        return None, True
    q_ccy = str(quote[0]["currency"] or "").strip()
    return quote[0], not q_ccy or q_ccy == _share_currency(ticker, run, inputs)


def _summarize(
    store: KernelStore,
    ticker: str,
    on: str,
    preview: dict[str, Any],
    diagnostics: Mapping[str, Any],
    prior: sqlite3.Row,
) -> dict[str, Any]:
    quote, comparable = _live_quote(store, ticker, prior, preview["inputs"], on)
    live = preview["inputs"].get("price") if quote is None else quote["value"]
    preview["live_price"] = live if comparable else None
    preview["diagnostics"] = diagnostics
    return build_factual_summary(preview, prior_run=prior)


def _y5_exit_notes(engine: str, preview: Mapping[str, Any]) -> list[str]:
    """What looks wrong in an FCFF preview's Year-5 exit multiples: the base one equals Year 10's
    while growth still fades, or the cases run out of order. Advice, never a reason to refuse."""
    if engine != "fcff" or not preview:
        return []
    exits = _mapping(_mapping(preview.get("outputs")).get("exit"))
    at5, at10 = (_mapping(_mapping(exits.get("base")).get(str(year))) for year in (5, 10))
    notes: list[str] = []
    multiple = _number(at5.get("exit_multiple"))
    early, late = (_number(at.get("revenue_growth")) for at in (at5, at10))
    if (
        multiple is not None
        and multiple == _number(at10.get("exit_multiple"))
        and early is not None
        and late is not None
        and early - late > Y5_GROWTH_GAP
    ):
        notes.append(
            f"Year 5 exits at the Year-10 multiple ({multiple:g}x), yet revenue still grows "
            f"{early:.1%} in Year 5 against {late:.1%} in Year 10"
        )
    cases = [
        _number(_mapping(_mapping(exits.get(case)).get("5")).get("exit_multiple"))
        for case in ("bear", "base", "bull")
    ]
    held = [x for x in cases if x is not None]
    if held != sorted(held):
        notes.append(
            "the Year-5 exit multiples do not rise from bear to base to bull: "
            + ", ".join(f"{x:g}x" for x in held)
        )
    return notes


def _case_cash_floors(preview: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Compute per-case cash floors for base and bear from a valued preview."""
    engine = str(preview.get("engine") or "")
    outputs = _mapping(preview.get("outputs"))
    if not engine or engine not in dcf.ENGINES or not outputs:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for case in ("base", "bear"):
        with suppress(dcf.DcfError, KeyError, ZeroDivisionError, OverflowError, ValueError):
            case_inputs = _case_inputs(preview, case)
            run = outputs if case == "base" else dcf.ENGINES[engine](case_inputs)
            floor = _cash_floor(engine, case_inputs, run.get("rows") or [])
            if floor is not None:
                out[case] = floor
    return out


def _review_flags(
    preview: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
    base_flags: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """Augment diagnostics review flags with Pass-2 driver guardrails and explicit warnings.

    Returns ``(flags, warnings)``:
    - Triggers ``negative_cash_floor`` when either ``base`` or ``bear`` has ``min_cash < 0``,
      warning Pass 2 NOT to claim "eliminated negative cash years" unless recomputed cash floor >= 0.
    - Triggers ``bear_capital_efficiency_inversion`` when Bear ``late_capital_return`` exceeds
      Base ``late_capital_return`` by > 0.5pp (0.005), prompting Pass 2 to verify whether Bear
      models genuine lower utilization / stranded capacity.
    """
    flags = list(dict.fromkeys(base_flags))
    warnings: list[str] = []

    floors = _case_cash_floors(preview)
    neg_cases: list[tuple[str, int, float]] = []
    for case in ("base", "bear"):
        fl = floors.get(case)
        if fl is not None and float(fl["cash_m"]) < 0.0:
            neg_cases.append((case, int(fl["year"]), float(fl["cash_m"])))
    if not any(c == "base" for c, _, _ in neg_cases):
        base_min = _mapping(diagnostics.get("base_min_cash"))
        if (bm := _number(base_min.get("cash_m"))) is not None and bm < 0.0:
            neg_cases.append(("base", int(base_min.get("year") or 0), bm))
    if not any(c == "bear" for c, _, _ in neg_cases):
        bear_min = _mapping(diagnostics.get("bear_min_cash"))
        if (bm_b := _number(bear_min.get("cash_m"))) is not None and bm_b < 0.0:
            neg_cases.append(("bear", int(bear_min.get("year") or 0), bm_b))
        else:
            bear_neg = diagnostics.get("bear_negative_cash_years")
            if isinstance(bear_neg, list) and bear_neg:
                worst = min(
                    (
                        (int(_mapping(e).get("year") or 0), float(_mapping(e)["cash_m"]))
                        for e in cast(list[object], bear_neg)
                        if _number(_mapping(e).get("cash_m")) is not None
                    ),
                    key=lambda pair: pair[1],
                    default=None,
                )
                if worst is not None and worst[1] < 0.0:
                    neg_cases.append(("bear", worst[0], worst[1]))

    if neg_cases:
        if "negative_cash_floor" not in flags:
            flags.append("negative_cash_floor")
        detail = ", ".join(f"{c} year {yr}: {val:,.1f}m" for c, yr, val in neg_cases)
        warnings.append(
            f"Negative cash floor detected ({detail}). Do NOT claim in prose or review_reasons "
            'that you "eliminated negative cash years" unless the recomputed cash floor is >= 0 '
            "for every cited case."
        )

    outputs = _mapping(preview.get("outputs"))
    lcr = _mapping(outputs.get("late_capital_return")) or _mapping(
        _mapping(diagnostics.get("terminal_checks")).get("late_capital_return")
    )
    bear_lcr = _number(lcr.get("bear"))
    base_lcr = _number(lcr.get("base"))
    if bear_lcr is not None and base_lcr is not None and bear_lcr > base_lcr + 0.005:
        if "bear_capital_efficiency_inversion" not in flags:
            flags.append("bear_capital_efficiency_inversion")
        gap_pp = (bear_lcr - base_lcr) * 100.0
        warnings.append(
            f"Bear capital-efficiency inversion: bear late_capital_return ({bear_lcr:.1%}) "
            f"exceeds base ({base_lcr:.1%}) by {gap_pp:.1f}pp (> 0.5pp). Verify whether Bear "
            "models genuine lower utilization / stranded capacity rather than paradoxically "
            "earning higher incremental capital returns than Base."
        )

    return flags, warnings


def _review_prompt(
    ticker: str,
    first_prompt: str,
    pass1_got: Mapping[str, Any],
    diagnostics: Mapping[str, Any],
    review_flags: Sequence[str],
    evidence: _Evidence,
    check_flags: Sequence[dcf_check.Finding] = (),
    exit_notes: Sequence[str] = (),
    review_warnings: Sequence[str] = (),
) -> str:
    """Pass 2 prompt: inspect computed preview diagnostics, optionally apply ONE consistency
    revision (never solving backward to market price), and write final prose, records, and
    keyed ``review_reasons``."""
    derived_flags, derived_warnings = _review_flags({}, diagnostics, review_flags)
    effective_flags = list(dict.fromkeys([*review_flags, *derived_flags]))
    effective_warnings = list(review_warnings) if review_warnings else derived_warnings
    flags_line = ", ".join(f'"{k}"' for k in effective_flags) if effective_flags else "none"
    notes: list[str] = [f"- WARNING: {w}\n" for w in effective_warnings]
    if missing := _missing_peers(pass1_got, evidence.peers):
        notes.append(f"- Advisory: Pass 1 does not discuss these peers: {', '.join(missing)}.\n")
    no_mult_peers = [p.evidence.ticker for p in evidence.peers if p.evidence.multiple is None]
    if no_mult_peers:
        notes.append(
            "- Advisory: peer coverage is partial; explicitly name these curated peers lacking "
            f"multiples on file: {', '.join(no_mult_peers)}.\n"
        )
    if evidence.consensus_basis:
        notes.append(
            "- Advisory: when you compare EPS or a P/E with consensus, use this basis: "
            f"{evidence.consensus_basis}.\n"
        )
    if check_flags:
        # Deduplicate legacy W5/W6/W7 bullets when Damodaran N3/T6/X3 cover the same cells
        n3_cells = {f.cells for f in check_flags if f.id == "N3" and "implied_g" in f.words}
        t6_cells = {f.cells for f in check_flags if f.id == "T6"}
        x3_cells = {f.cells for f in check_flags if f.id == "X3"}
        deduped_flags = [
            f
            for f in check_flags
            if not (
                (f.id == "W5" and f.cells in n3_cells)
                or (f.id == "W6" and f.cells in t6_cells)
                or (f.id == "W7" and f.cells in x3_cells)
            )
        ]
        notes.append(
            "- The checks on the saved run would flag the Pass 1 draft as listed here. "
            "BLOCK findings MUST be fixed in the model levers/inputs (prose cannot clear a BLOCK); "
            "ESCALATE and FLAG findings can be resolved with a lever fix or justified quantitatively "
            'in "reasoning". Leave the check codes out of the text.\n'
            + "".join(f"  - [{f.severity.upper()}] {f.id}: {f.words}.\n" for f in deduped_flags)
        )
    if any(f.id == "W8" for f in check_flags):
        strat_cite = diagnostics.get("strategic_investments_cite")
        if strat_cite:
            notes.append(
                '  For W8, state the amount and the words "strategic investments" in one sentence, '
                f"with its primary filing cite, {strat_cite}.\n"
            )
        else:
            notes.append(
                '  For W8, state the amount and the words "strategic investments" in one sentence, '
                f"with the cite of the prior run that holds it, {diagnostics.get('prior_run_cite')}.\n"
            )
    notes += [
        f"- Advisory: {note}. Fix the multiple, or justify it in its assumption record.\n"
        for note in exit_notes
    ]
    return (
        f"You are completing Pass 2 (post-preview audit and final narrative) of the DCF assumption "
        f"pass for {ticker}.\n\n"
        "Rules for Pass 2:\n"
        "- Do NOT solve backward to market price or to the prior DCF value. Revise levers ONLY to "
        "fix a factual or internal-consistency defect (e.g. non_monotonic_levers, "
        "bear_implied_g_above_base, negative_cash_floor, bear_capital_efficiency_inversion, "
        "implied_q4, or terminal economics). "
        'Explain any lever change in "revision_reason"; otherwise set it to null and keep Pass 1 levers.\n'
        f"- {_PROSE_TASK}\n"
        '- Lead "narrative" and "reasoning" with rank 1 in largest_judgments_per_share (keep the '
        "exact rank order), state the gap to the live price and to cross_check_value (follow "
        "terminal_checks.cross_check_formula), and note the direction against the prior run "
        "([s:ID]). implied_exit_pe is on GAAP net income after stock compensation: compare it, or "
        "any multiple, with a peer only on the same period and earnings basis, or state the gap.\n"
        "- If you revise a lever, describe the direction; do not quote superseded Pass 1 values.\n"
        '- In "consensus_comparison", cover BOTH revenue and EPS using consensus [s:ID] cites '
        "(label non_gaap_eps vs gaap_eps accurately).\n"
        '- Explain every open REVIEW flag in "review_reasons" '
        f"(required keys if still triggered: {flags_line}).\n"
        "- Length caps: narrative/reasoning <= 3500 (max 4000), consensus_comparison <= 2500, "
        "anchor <= 650 (max 800), counter_argument <= 500, observable <= 350, review_reasons <= 600.\n"
        "- Citations: put cited [f:ID]/[s:ID] or {f:ID} figures in their own sentences; state "
        "proposed inputs and preview/derived directions in separate sentences without cite tokens.\n"
        + "".join(notes)
        + f"\n<pass1_proposal>\n{json.dumps(pass1_got, indent=1)}\n</pass1_proposal>\n\n"
        f"<computed_diagnostics>\n{json.dumps(diagnostics, indent=1)}\n</computed_diagnostics>\n\n"
        "Return ONLY one JSON object with the same keys as Pass 1 plus:\n"
        '  "revision_reason": null or "short explanation of any lever consistency fix",\n'
        '  "review_reasons": {"<flag_key>": "business explanation"}\n\n'
        f"Reference Pass 1 context:\n{first_prompt}"
    )


def _needs_prose_reconcile(
    got2: Mapping[str, Any],
    before_valued: Mapping[str, Any],
    after_valued: Mapping[str, Any],
    after_flags: Sequence[str],
) -> bool:
    """Whether Pass-2 prose quotes a superseded Pass-1 fair value or misses a post-Pass-2 flag."""
    raw_rr = got2.get("review_reasons")
    explained: set[str] = (
        {str(k) for k in cast(dict[str, Any], raw_rr)} if isinstance(raw_rr, dict) else set()
    )
    if any(flag not in explained for flag in after_flags):
        return True
    prose_blob = " ".join(
        str(got2.get(k) or "") for k in ("narrative", "reasoning", "consensus_comparison")
    )
    for case in ("bear", "base", "bull"):
        b_v, a_v = before_valued.get(case), after_valued.get(case)
        if (
            isinstance(b_v, (int, float))
            and isinstance(a_v, (int, float))
            and abs(float(b_v) - float(a_v)) >= 0.05
        ):
            for tok in (f"{float(b_v):.2f}", f"{float(b_v):,.2f}"):
                if tok in prose_blob:
                    return True
    return False


def _introduces(
    before: tuple[Mapping[str, Sequence[object]], Sequence[str]],
    after: tuple[Mapping[str, Sequence[object]], Sequence[str]],
) -> bool:
    """Whether reconciled text fails the gate somewhere, or in a way, that the text it would
    replace does not. Each side is ``(withheld prose, issues)``."""
    (old_wh, old), (new_wh, new) = before, after
    return (
        any(len(failed) > len(old_wh.get(k, ())) for k, failed in new_wh.items())
        or len(new) > len(old)
        or not {i.split(":")[0] for i in new} <= {i.split(":")[0] for i in old}
    )


def _reconcile_prose_prompt(
    ticker: str,
    revised_keys: Sequence[str],
    pass2_got: Mapping[str, Any],
    final_diagnostics: Mapping[str, Any],
    facts_summary: Mapping[str, Any],
    final_flags: Sequence[str],
    warnings: Sequence[str] = (),
) -> str:
    """Compact prose-only reconciliation after Pass 2 edits levers so narrative/reasoning/
    review_reasons cite the FINAL post-Pass-2 diagnostics rather than superseded Pass-1 outputs."""
    current_prose = {
        k: pass2_got.get(k)
        for k in (
            "narrative",
            "reasoning",
            "consensus_comparison",
            "revision_reason",
            "review_reasons",
        )
        if pass2_got.get(k) is not None
    }
    flags_line = ", ".join(f'"{k}"' for k in final_flags) if final_flags else "none"
    warn_block = "".join(f"- WARNING: {w}\n" for w in warnings)
    return (
        f"You are reconciling ONLY the prose summaries for {ticker} after Pass 2 revised levers "
        f"{list(revised_keys)}. Do NOT change any numeric levers or assumption_records.\n"
        "Update ONLY narrative, reasoning, consensus_comparison, revision_reason, and "
        "review_reasons so every fair value, upside, sensitivity rank, cross-check, implied exit "
        "P/E and open REVIEW flag matches <final_diagnostics> and <facts_summary> exactly.\n"
        f"- Required review_reasons keys for open flags: {flags_line}.\n"
        f"{warn_block}"
        "- Preserve all valid [f:ID]/[s:ID]/[p:ID] cite tokens; state model outputs/derived "
        "directions in separate sentences without cite tokens.\n"
        "- Respect length caps: narrative/reasoning <= 3500, consensus_comparison <= 2500, "
        "revision_reason/review_reasons <= 600.\n\n"
        f"<current_prose>\n{json.dumps(current_prose, indent=1)}\n</current_prose>\n\n"
        f"<final_diagnostics>\n{json.dumps(final_diagnostics, indent=1)}\n</final_diagnostics>\n\n"
        f"<facts_summary>\n{json.dumps(facts_summary, indent=1)}\n</facts_summary>\n\n"
        "Return ONLY a JSON object containing ONLY those updated prose keys."
    )


def _named(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)", text) is not None


def _missing_peers(got: Mapping[str, Any], peers: Sequence[_Peer]) -> list[str]:
    """Each peer with a multiple on file that the answer neither names nor sets aside. This is
    advice for the next pass and the owner, never a reason to refuse a proposal."""
    parts = [got.get(k) for k in ("narrative", "reasoning", "peer_comparison")]
    records = got.get("assumption_records")
    for item in cast(list[object], records) if isinstance(records, list) else []:
        record = _mapping(item)
        if str(record.get("field")).startswith("exit_multiple"):
            parts += [record.get(k) for k in RECORD_TEXT]
    told = " ".join(part for part in parts if isinstance(part, str))
    aside = _mapping(got.get("excluded_peers"))

    def covered(ticker: str) -> bool:
        names = (*issuers.ticker_aliases(ticker), valuation.peer_name(ticker))
        return ticker in aside or any(name and _named(told, name) for name in names)

    return [
        f"{p.evidence.ticker} ({p.multiple()}, {p.period})"
        for p in peers
        if p.evidence.multiple is not None and not covered(p.evidence.ticker)
    ]


def _failing_excluded_peers(
    store: KernelStore,
    got: Mapping[str, Any],
    issuer_id: int | None,
    guidance: Sequence[_GuideRange],
) -> dict[str, list[dict[str, str]]]:
    """Each ``excluded_peers`` entry that fails length or citation-gate checks."""
    failing: dict[str, list[dict[str, str]]] = {}
    for ticker, text in _mapping(got.get("excluded_peers")).items():
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.strip()) > RECORD_TEXT["anchor"]
        ):
            failing[str(ticker)] = [
                {
                    "reason": "empty_or_too_long",
                    "detail": f"needs a short rationale (<= {RECORD_TEXT['anchor']} chars)",
                }
            ]
            continue
        _, failed = _settle(store, text.strip(), issuer_id=issuer_id, guidance=guidance)
        if failed:
            failing[str(ticker)] = failed
    return failing


def _exclusions(
    store: KernelStore,
    got: Mapping[str, Any],
    issuer_id: int | None,
    guidance: Sequence[_GuideRange],
) -> tuple[dict[str, str], list[str]]:
    """The rationales that passed the gate, and a note on each one left out. They are optional,
    so a bad one never blocks a proposal."""
    kept: dict[str, str] = {}
    notes: list[str] = []
    for ticker, text in _mapping(got.get("excluded_peers")).items():
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.strip()) > RECORD_TEXT["anchor"]
        ):
            notes.append(f"excluded_peers.{ticker} was left out: it needs a short rationale")
            continue
        rendered, failed = _settle(store, text.strip(), issuer_id=issuer_id, guidance=guidance)
        if failed:
            notes.append(_failed_gate(f"excluded_peers.{ticker} was left out: it", failed[0]))
        else:
            kept[ticker] = rendered
    return kept, notes


def _review_issues(
    store: KernelStore,
    got: Mapping[str, Any],
    review_flags: Sequence[str],
    *,
    revised_levers: Sequence[str] = (),
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> tuple[dict[str, str], str | None, list[str]]:
    open_set = set(review_flags)
    raw = got.get("review_reasons")
    kept: dict[str, str] = {}
    issues: list[str] = []
    if isinstance(raw, dict):
        for k, v in cast(dict[str, Any], raw).items():
            key = str(k)
            if key not in open_set:
                continue
            if not isinstance(v, str) or not v.strip() or len(v.strip()) > REVIEW_TEXT:
                issues.append(
                    f"review_reasons.{key} is empty or longer than {REVIEW_TEXT} characters"
                )
                continue
            rendered, failed = _settle(store, v.strip(), issuer_id=issuer_id, guidance=guidance)
            if failed:
                issues.append(_failed_gate(f"review_reasons.{key}", failed[0]))
            else:
                kept[key] = rendered
    for flag in review_flags:
        if flag not in kept:
            issues.append(f"missing review_reasons explanation for REVIEW flag {flag!r}")
    rendered_rev: str | None = None
    rev_reason = got.get("revision_reason")
    if revised_levers:
        if not isinstance(rev_reason, str) or not rev_reason.strip():
            issues.append(
                f"Pass 2 revised levers {list(revised_levers)} without a non-empty revision_reason"
            )
        elif len(rev_reason.strip()) > REVIEW_TEXT:
            issues.append(f"revision_reason is longer than {REVIEW_TEXT} characters")
        else:
            rev_text, failed_rev = _settle(
                store, rev_reason.strip(), issuer_id=issuer_id, guidance=guidance
            )
            if failed_rev:
                issues.append(_failed_gate("revision_reason", failed_rev[0]))
            else:
                rendered_rev = rev_text
    elif (
        isinstance(rev_reason, str)
        and rev_reason.strip()
        and len(rev_reason.strip()) <= REVIEW_TEXT
    ):
        rev_text, failed_rev = _settle(
            store, rev_reason.strip(), issuer_id=issuer_id, guidance=guidance
        )
        if not failed_rev:
            rendered_rev = rev_text
    return kept, rendered_rev, issues


def _gate_text(
    store: KernelStore,
    ticker: str,
    got: Mapping[str, Any],
    inputs: Mapping[str, Any],
    changes: Mapping[str, str],
    preview: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
    review_flags: Sequence[str],
    on: str,
    *,
    is_review: bool,
    revised_levers: Sequence[str] = (),
    issuer_id: int | None = None,
    guidance: Sequence[_GuideRange] = (),
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, list[dict[str, str]]],
    dict[str, str],
    str | None,
    list[str],
    list[str],
]:
    issues: list[str] = []
    review_reasons: dict[str, str] = {}
    rendered_rev: str | None = None
    if is_review:
        review_reasons, rendered_rev, rev_issues = _review_issues(
            store,
            got,
            review_flags,
            revised_levers=revised_levers,
            issuer_id=issuer_id,
            guidance=guidance,
        )
        issues += rev_issues
    if spec is None:
        names = dcf.segments(inputs)
        method = str(changes.get("terminal_method", inputs.get("terminal_method")))
        needed = [f"segments.{s}.near_term_growth" for s in names]
        needed += ["near_term_op_margin", "terminal_op_margin", *_terminal_fields(method)]
        why, wrong = _records(
            store,
            got,
            lambda name: _key(name, names),
            needed,
            issuer_id=issuer_id,
            guidance=guidance,
        )
        issues += wrong
        issues += _sbc_issues(store, ticker, got, float(inputs.get("near_sbc_pct", 0.0)), on)
        issues += _gaap_issues(store, ticker, inputs, on)
    else:
        levers = [v.key for v in spec.levers]
        why, wrong = _records(
            store,
            got,
            {k: k for k in levers}.get,
            levers,
            driver=True,
            issuer_id=issuer_id,
            guidance=guidance,
        )
        issues += wrong + _driver_sbc_issues(store, ticker, preview, on)
    shown, withheld, prose_issues = _prose(store, got, issuer_id=issuer_id, guidance=guidance)
    return why, shown, withheld, review_reasons, rendered_rev, prose_issues, issues


def _quote_for_sync(
    store: KernelStore, ticker: str, run: sqlite3.Row, inputs: Mapping[str, Any], on: str
) -> tuple[str | None, str | None, str | None]:
    """Latest quote price, cite, and reason when it is in the currency of the value per share."""
    row, comparable = _live_quote(store, ticker, run, inputs, on)
    if row is None or not comparable:
        return None, None, None
    latest_price = float(row["value"])
    if inputs.get("price") == latest_price:
        return None, None, None
    cite = f"[s:{row['id']}]"
    return repr(latest_price), cite, f"Market close on {row['observed_on']} {cite}."


def _ask(
    store: KernelStore,
    ticker: str,
    purpose: str,
    prompt: str,
    complete: Callable[[str], llm.Completion] | None,
    *,
    record_calls: bool = True,
) -> llm.Completion | llm.LLMError:
    """One recorded call: the model ``harness.route`` names, or ``complete``."""
    try:
        if complete is None:
            return llm.call(store, prompt, ticker=ticker, purpose=purpose)
        done = complete(prompt)
    except llm.LLMError as error:
        if complete is None:
            return error  # the gateway has recorded it
        if record_calls:
            llm.record(store, error, ticker=ticker, purpose=purpose, prompt=prompt)
        return error
    if record_calls:
        llm.record(store, done, ticker=ticker, purpose=purpose, prompt=prompt)
    return done


def propose(
    store: KernelStore,
    ticker: str,
    *,
    on: str,
    complete: Callable[[str], llm.Completion] | None = None,
    review: bool = False,
    record_calls: bool = True,
) -> dict[str, Any]:
    """Propose ``--set`` edits with records, gated prose, conflicts, and a valued preview.
    When ``review=True``, runs a 2-pass blind-levers -> computed-diagnostics -> review pass."""
    base = dcf.latest(store, ticker)
    if base is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    engine = str(detail["engine"])
    if not covers(engine):
        raise dcf.DcfError(f"{ticker}: the assumption pass covers FCFF and driver runs only")
    inputs = cast(dict[str, Any], detail["inputs"])
    source = cast(dict[str, Any], detail.get("source") or {})
    spec = None if engine == "fcff" else _spec(ticker, engine, inputs)
    issuer_id = store.issuer_id(ticker)
    end = dcf_history.first_forecast_end(inputs, on)
    evidence = _evidence(store, ticker, end, on, inputs)
    held_owner = dcf.owned(source)
    synced_changes: dict[str, str] = {}
    sync_reasons: dict[str, str] = {}
    sync_from_facts: dict[str, str] = {}
    sync_price_cite: str | None = None
    cash_changes, cash_reasons, cash_ff = refresh_cash_changes(
        store, ticker, inputs, source, held_owner, on, engine=engine
    )
    synced_changes |= cash_changes
    sync_reasons |= cash_reasons
    sync_from_facts |= cash_ff
    ytd_changes, ytd_reasons = refresh_ytd_changes(store, ticker, engine, inputs, held_owner, on)
    synced_changes |= ytd_changes
    sync_reasons |= ytd_reasons
    context_inputs = (
        {**inputs, "cash_m": float(cash_changes["cash_m"])} if "cash_m" in cash_changes else inputs
    )
    context_source: Mapping[str, Any] = (
        {
            **source,
            "from_facts": {**cast(dict[str, Any], source.get("from_facts") or {}), **cash_ff},
            "reasons": {**cast(dict[str, Any], source.get("reasons") or {}), **cash_reasons},
        }
        if cash_changes
        else source
    )
    text = context(
        store,
        ticker,
        context_inputs,
        on=on,
        spec=spec,
        source=context_source,
        engine=engine,
        hide_price=review,
        evidence=evidence,
        equity_m=_number(detail["outputs"].get("equity_value_m")),
    )
    asked = (
        prompt(ticker, text, dcf.segments(inputs), gaap=inputs.get("margin_basis") == "gaap")
        if spec is None
        else driver_prompt(ticker, text, engine, spec)
    )
    outcome = _ask(store, ticker, PURPOSE, asked, complete, record_calls=record_calls)
    if isinstance(outcome, llm.LLMError):
        raise dcf.DcfError(f"assumption pass failed: {outcome.reason}")
    got = _parse(outcome.text)
    final_prompt = asked
    pass_provenance: dict[str, dict[str, str]] = {
        "pass1": {
            "model": outcome.model,
            "prompt_sha256": hashlib.sha256(asked.encode()).hexdigest(),
        }
    }

    if review:
        if "price" not in held_owner:
            sync_price, sync_price_cite, price_reason = _quote_for_sync(
                store, ticker, base, inputs, on
            )
            if sync_price and price_reason:
                synced_changes["price"] = sync_price
                sync_reasons["price"] = price_reason
        on_ord = dt.date.fromisoformat(on).toordinal()
        bal_ord = inputs.get("balance_date")
        fye_ord = inputs.get("fiscal_year_end")
        val_ord = inputs.get("valuation_date")
        if (
            isinstance(val_ord, (int, float))
            and "valuation_date" not in held_owner
            and isinstance(bal_ord, (int, float))
            and isinstance(fye_ord, (int, float))
            and int(bal_ord) <= on_ord <= int(fye_ord)
            and int(val_ord) < on_ord
        ):
            synced_changes["valuation_date"] = repr(on_ord)
            sync_reasons["valuation_date"] = f"Review date {on}."

    def _evaluate(
        candidate: Mapping[str, Any],
    ) -> tuple[
        _Read,
        dict[str, str],
        dict[str, dict[str, Any]],
        list[str],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
    ]:
        if spec is None:
            rd = _read_fcff(
                candidate,
                inputs,
                float(detail["outputs"]["rows"][0]["revenue"]),
                held_owner=held_owner,
            )
        else:
            rd = _read_drivers(candidate, engine, spec, inputs=inputs, held_owner=held_owner)
        moved = {k: v for k, v in rd.changes.items() if str(inputs.get(k)) != v}
        confs, iss = _conflicts(
            store,
            candidate,
            moved,
            inputs,
            source,
            spec,
            issuer_id=issuer_id,
            guidance=evidence.guidance,
        )
        chgs = {k: v for k, v in moved.items() if k not in confs}
        preview_chgs = {**synced_changes, **chgs}
        chk: dict[str, Any] = {}
        prv: dict[str, Any] = {}
        try:
            prv = cast(
                dict[str, Any],
                dcf.edit(
                    store, ticker, preview_chgs, on=on, preview=True, note={"assumption_pass": {}}
                ),
            )
            val: dict[str, Any] = {
                k: v["value_per_share"] for k, v in prv["scenarios"].items() if isinstance(v, dict)
            }
            chk = cast(dict[str, Any], prv["source"])
        except dcf.DcfError as error:
            val = {"error": str(error)}
        return rd, chgs, confs, iss, prv, val, chk

    read, changes, conflicts, issues, preview, valued, checks = _evaluate(got)

    def _diagnose() -> tuple[dict[str, Any], list[str], dict[str, str], list[str]]:
        preview_inputs = cast(dict[str, Any], preview["inputs"])
        diag, flags = dcf_diagnostics.compute(
            store, ticker, engine, base, preview_inputs, preview, spec, on
        )
        floors = _case_cash_floors(preview)
        bear_fl = floors.get("bear")
        if bear_fl is not None and float(bear_fl["cash_m"]) < 0.0 and "bear_min_cash" not in diag:
            diag["bear_min_cash"] = {
                "year": int(bear_fl["year"]),
                "cash_m": round(float(bear_fl["cash_m"]), 1),
            }
        flags, warnings = _review_flags(preview, diag, flags)
        prov = (
            resolve_carried_provenance(store, ticker, preview_inputs, source, on) | sync_from_facts
        )
        balance = _balance_evidence(
            store,
            ticker,
            preview_inputs,
            end,
            on,
            _number(preview["outputs"].get("equity_value_m")),
            provenance=prov,
        )
        if balance:
            diag["balance_evidence"] = balance
        if "strategic_investments_m" in prov:
            diag["strategic_investments_cite"] = prov["strategic_investments_m"]
        return diag, flags, prov, warnings

    audit: dict[str, Any] = {}
    diagnostics: dict[str, Any] = {}
    review_flags: list[str] = []
    review_warnings: list[str] = []
    revised_keys: list[str] = []
    if review:
        if not preview or "error" in valued:
            issues.append(
                f"Pass 1 preview failed; review pass did not run: {valued.get('error', 'unknown')}"
            )
        else:
            diagnostics, review_flags, prov, review_warnings = _diagnose()
            drafted_ff = {
                **cast(dict[str, Any], source.get("from_facts") or {}),
                **prov,
                **sync_from_facts,
            }
            drafted = {
                **checks,
                **({"from_facts": drafted_ff} if drafted_ff else {}),
                "reasons": sync_reasons
                | dcf.reasons_kept(source, {**synced_changes, **changes}, fresh_pass=True),
                "assumption_pass": {
                    "prose": {k: got.get(k) for k in PROSE},
                    "records": got.get("assumption_records"),
                },
            }
            quote_ccy = str(source.get("quote_currency") or base["currency"] or "USD")
            check_flags = dcf_check.preview_flags(
                ticker, engine, {**preview, "source": drafted}, quote_currency=quote_ccy
            )
            exit_notes = _y5_exit_notes(engine, preview)
            pass2_prompt = _review_prompt(
                ticker,
                asked,
                got,
                diagnostics,
                review_flags,
                evidence,
                check_flags,
                exit_notes,
                review_warnings=review_warnings,
            )
            outcome2 = _ask(store, ticker, f"{PURPOSE}_review", pass2_prompt, complete)
            if isinstance(outcome2, llm.LLMError):
                raise dcf.DcfError(f"assumption review pass failed: {outcome2.reason}")
            pass_provenance["pass2"] = {
                "model": outcome2.model,
                "prompt_sha256": hashlib.sha256(pass2_prompt.encode()).hexdigest(),
            }
            got2 = _parse(outcome2.text)
            before_valued = dict(valued)
            before_changes = dict(changes)
            # no lever discloses an amount, so W8 alone is no reason to revise one
            before_flags = [
                *review_flags,
                *(f.id for f in check_flags if f.id != "W8"),
                *exit_notes,
            ]
            read, changes, conflicts, issues, preview, valued, checks = _evaluate(got2)
            revised_keys = sorted(
                k
                for k in set(before_changes) | set(changes)
                if before_changes.get(k) != changes.get(k)
            )
            if revised_keys and not before_flags:
                issues.append(
                    f"Pass 2 revised levers {revised_keys} without any open consistency flag"
                )
            audit = {
                "before_preview": before_valued,
                "after_preview": valued,
                "revised_levers": revised_keys,
                "revision_reason": None,
                "passes": pass_provenance,
            }
            if preview and "error" not in valued:
                # Deterministic post-Pass-2 gate repair: 1-shot retry if actionable BLOCK/ESCALATE
                # findings (e.g. T2/T3/T6/R4/X3/X4/N2 Q4 spread) survived Pass 2.
                def _post_preview_flags(
                    cand_got: Mapping[str, Any],
                    cand_preview: Mapping[str, Any],
                    cand_changes: Mapping[str, str],
                    cand_checks: Mapping[str, Any],
                ) -> list[dcf_check.Finding]:
                    cand_inputs = cast(dict[str, Any], cand_preview["inputs"])
                    cand_prov = resolve_carried_provenance(store, ticker, cand_inputs, source, on)
                    cand_ff = {
                        **cast(dict[str, Any], source.get("from_facts") or {}),
                        **cand_prov,
                        **sync_from_facts,
                    }
                    cand_src = {
                        **cand_checks,
                        **({"from_facts": cand_ff} if cand_ff else {}),
                        "reasons": sync_reasons
                        | dcf.reasons_kept(
                            source, {**synced_changes, **cand_changes}, fresh_pass=True
                        ),
                        "assumption_pass": {
                            "prose": {k: cand_got.get(k) for k in PROSE},
                            "records": cand_got.get("assumption_records"),
                            "review_reasons": cand_got.get("review_reasons"),
                        },
                    }
                    return [
                        f
                        for f in dcf_check.preview_flags(
                            ticker,
                            engine,
                            {**cand_preview, "source": cand_src},
                            quote_currency=quote_ccy,
                        )
                        if f.severity in ("block", "escalate")
                        and f.id in _EDITABLE_GATE_IDS
                        and (f.id != "N2" or "spread" in f.words or "stub" in f.words)
                    ]

                post_flags = _post_preview_flags(got2, preview, changes, checks)
                if post_flags:
                    before_score = (
                        sum(1 for f in post_flags if f.severity == "block"),
                        sum(1 for f in post_flags if f.severity == "escalate"),
                    )
                    t3_r4_hint = ""
                    if any(f.id in ("T3", "R4") for f in post_flags):
                        t3_r4_hint = (
                            "- For T3/R4 on FCFF, adjust terminal_capex_da (steady-state CapEx/D&A "
                            ">= 1.05x) and/or capex_pct_revenue so reinvestment supports projected "
                            "revenue growth.\n"
                            if spec is None
                            else "- For T3/R4 on a driver model, adjust capex intensity anchors "
                            "so terminal CapEx/D&A >= 1.0x and cumulative reinvestment supports "
                            "projected revenue growth.\n"
                        )
                    repair_prompt = (
                        f"Your Pass 2 DCF proposal for {ticker} still triggers the corporate-finance "
                        "checks below. Fix ONLY the levers needed to clear every BLOCK (mandatory) "
                        "and ESCALATE finding without altering unrelated levers or solving backward "
                        "to market price. Update revision_reason to explain your fix.\n\n"
                        + "".join(
                            f"- [{f.severity.upper()}] {f.id}: {f.words}.\n" for f in post_flags
                        )
                        + t3_r4_hint
                        + f"\n<pass2_proposal>\n{json.dumps(got2, indent=1)}\n</pass2_proposal>\n\n"
                        "Return ONLY one JSON object with the exact same keys as Pass 2."
                    )
                    fix_out = _ask(
                        store,
                        ticker,
                        f"{PURPOSE}_gate_repair",
                        repair_prompt,
                        complete,
                        record_calls=record_calls,
                    )
                    fix_status = "error"
                    after_score = before_score
                    if not isinstance(fix_out, llm.LLMError):
                        got3: dict[str, Any] = {}
                        p3: dict[str, Any] = {}
                        v3: dict[str, Any] = {"error": "parse_error"}
                        r3 = read
                        c3 = changes
                        cf3 = conflicts
                        is3 = issues
                        ck3 = checks
                        try:
                            got3 = _parse(fix_out.text)
                            r3, c3, cf3, is3, p3, v3, ck3 = _evaluate(got3)
                        except dcf.DcfError:
                            p3, v3 = {}, {"error": "parse_error"}
                        if p3 and "error" not in v3:
                            cand_flags = _post_preview_flags(got3, p3, c3, ck3)
                            after_score = (
                                sum(1 for f in cand_flags if f.severity == "block"),
                                sum(1 for f in cand_flags if f.severity == "escalate"),
                            )
                            # Require strictly fewer (blocks, escalates) and zero quality regressions
                            _, _, base_wh, _, _, base_pi, base_ti = _gate_text(
                                store,
                                ticker,
                                got2,
                                inputs,
                                changes,
                                preview,
                                spec,
                                review_flags,
                                on,
                                is_review=True,
                                revised_levers=revised_keys,
                                issuer_id=issuer_id,
                                guidance=evidence.guidance,
                            )
                            cand_rev = sorted(
                                k
                                for k in set(before_changes) | set(c3)
                                if before_changes.get(k) != c3.get(k)
                            )
                            _, _, cand_wh, _, _, cand_pi, cand_ti = _gate_text(
                                store,
                                ticker,
                                got3,
                                inputs,
                                c3,
                                p3,
                                spec,
                                review_flags,
                                on,
                                is_review=True,
                                revised_levers=cand_rev,
                                issuer_id=issuer_id,
                                guidance=evidence.guidance,
                            )
                            no_regress = (
                                len(is3) <= len(issues)
                                and len(r3.refused) <= len(read.refused)
                                and len(cf3) <= len(conflicts)
                                and not _introduces(
                                    (base_wh, base_pi + base_ti), (cand_wh, cand_pi + cand_ti)
                                )
                            )
                            if after_score < before_score and no_regress:
                                got2 = got3
                                read, changes, conflicts, issues, preview, valued, checks = (
                                    r3,
                                    c3,
                                    cf3,
                                    list(is3),
                                    p3,
                                    v3,
                                    ck3,
                                )
                                revised_keys = cand_rev
                                if revised_keys and not before_flags:
                                    issues.append(
                                        f"Pass 2 revised levers {revised_keys} without any open consistency flag"
                                    )
                                audit["after_preview"] = valued
                                audit["revised_levers"] = revised_keys
                                fix_status = "applied"
                            else:
                                fix_status = "rejected"
                        else:
                            fix_status = "rejected"
                        pass_provenance["pass2_gate_repair"] = {
                            "model": fix_out.model,
                            "status": fix_status,
                            "before_blocks": str(before_score[0]),
                            "before_escalates": str(before_score[1]),
                            "after_blocks": str(after_score[0]),
                            "after_escalates": str(after_score[1]),
                            "prompt_sha256": hashlib.sha256(repair_prompt.encode()).hexdigest(),
                        }
                    else:
                        pass_provenance["pass2_gate_repair"] = {
                            "model": fix_out.model,
                            "status": fix_status,
                            "prompt_sha256": hashlib.sha256(repair_prompt.encode()).hexdigest(),
                        }
                if revised_keys:
                    diagnostics, review_flags, _, review_warnings = _diagnose()
                    if _needs_prose_reconcile(got2, before_valued, valued, review_flags):
                        rec_prompt = _reconcile_prose_prompt(
                            ticker,
                            revised_keys,
                            got2,
                            diagnostics,
                            _summarize(store, ticker, on, preview, diagnostics, base),
                            review_flags,
                            review_warnings,
                        )
                        rec_out = _ask(store, ticker, f"{PURPOSE}_reconcile", rec_prompt, complete)
                        rec_status = "error"
                        if not isinstance(rec_out, llm.LLMError):
                            try:
                                rec_got = _parse(rec_out.text)
                            except dcf.DcfError:
                                rec_got = {}
                            if rec_got:
                                candidate = dict(got2)
                                for k in (
                                    "narrative",
                                    "reasoning",
                                    "consensus_comparison",
                                    "revision_reason",
                                ):
                                    if isinstance(rec_got.get(k), str) and str(rec_got[k]).strip():
                                        candidate[k] = rec_got[k]
                                raw_rec_rr = rec_got.get("review_reasons")
                                if isinstance(raw_rec_rr, dict):
                                    old_rr = (
                                        dict(cast(dict[str, Any], got2["review_reasons"]))
                                        if isinstance(got2.get("review_reasons"), dict)
                                        else {}
                                    )
                                    merged_rr = {
                                        **old_rr,
                                        **{
                                            str(rk): str(rv)
                                            for rk, rv in cast(dict[str, Any], raw_rec_rr).items()
                                            if str(rk) in review_flags
                                            and isinstance(rv, str)
                                            and rv.strip()
                                        },
                                    }
                                    candidate["review_reasons"] = merged_rr
                                # Gate-check candidate before adopting; fall back to Pass-2 prose on regression
                                _, _, base_wh, _, _, base_pi, base_ti = _gate_text(
                                    store,
                                    ticker,
                                    got2,
                                    inputs,
                                    changes,
                                    preview,
                                    spec,
                                    review_flags,
                                    on,
                                    is_review=True,
                                    revised_levers=revised_keys,
                                    issuer_id=issuer_id,
                                    guidance=evidence.guidance,
                                )
                                _, _, cand_wh, _, _, cand_pi, cand_ti = _gate_text(
                                    store,
                                    ticker,
                                    candidate,
                                    inputs,
                                    changes,
                                    preview,
                                    spec,
                                    review_flags,
                                    on,
                                    is_review=True,
                                    revised_levers=revised_keys,
                                    issuer_id=issuer_id,
                                    guidance=evidence.guidance,
                                )
                                if not _introduces(
                                    (base_wh, base_pi + base_ti), (cand_wh, cand_pi + cand_ti)
                                ):
                                    got2 = candidate
                                    rec_status = "applied"
                                else:
                                    rec_status = "rejected"
                            pass_provenance["pass2_reconcile"] = {
                                "model": rec_out.model,
                                "status": rec_status,
                                "prompt_sha256": hashlib.sha256(rec_prompt.encode()).hexdigest(),
                            }
                        else:
                            pass_provenance["pass2_reconcile"] = {
                                "model": rec_out.model,
                                "status": "error",
                                "prompt_sha256": hashlib.sha256(rec_prompt.encode()).hexdigest(),
                            }
            else:
                diagnostics = {}
                review_flags = []
                issues.append(f"Pass 2 preview failed: {valued.get('error', 'unknown')}")
            got = got2
            outcome = outcome2
            final_prompt = pass2_prompt

    facts_summary: dict[str, Any] = {}
    if preview:
        if not review:
            diagnostics, _, _, _ = _diagnose()
        facts_summary = _summarize(store, ticker, on, preview, diagnostics, base)
    why, shown, withheld, review_reasons, rendered_rev, prose_issues, text_issues = _gate_text(
        store,
        ticker,
        got,
        inputs,
        changes,
        preview,
        spec,
        review_flags if preview and "error" not in valued else (),
        on,
        is_review=bool(review and audit),
        revised_levers=revised_keys,
        issuer_id=issuer_id,
        guidance=evidence.guidance,
    )
    # Lean 1-shot text-only gate repair when review=True hits a stray uncited_figure or withheld field
    withheld_rec_fields = {
        str(v.get("field") or k): cast(list[dict[str, str]], v["withheld"])
        for k, v in why.items()
        if isinstance(v.get("withheld"), list)
    }
    rev_failed = any(i.startswith(("review_reasons.", "revision_reason ")) for i in text_issues)
    failing_excluded = _failing_excluded_peers(store, got, issuer_id, evidence.guidance)
    if review and audit and (withheld or withheld_rec_fields or rev_failed or failing_excluded):
        failing_prose = set(withheld)
        failing_rr = {
            i.split(".", 1)[1].split(" ", 1)[0]
            for i in text_issues
            if i.startswith("review_reasons.")
        }
        repair_rev = any(i.startswith("revision_reason ") for i in text_issues)
        failing_recs: list[dict[str, Any]] = []
        raw_recs_obj = got.get("assumption_records")
        if isinstance(raw_recs_obj, list):
            for rec_item in cast(list[object], raw_recs_obj):
                if isinstance(rec_item, dict):
                    rec_d = cast(dict[str, Any], rec_item)
                    if str(rec_d.get("field") or "") in withheld_rec_fields:
                        failing_recs.append(rec_d)
        rep_payload: dict[str, Any] = {
            "failing_prose": {k: got.get(k) for k in sorted(failing_prose)},
            "failing_review_reasons": {
                k: cast(dict[str, Any], got.get("review_reasons") or {}).get(k)
                for k in sorted(failing_rr)
            },
            "failing_revision_reason": got.get("revision_reason") if repair_rev else None,
            "failing_records": failing_recs,
            "failing_excluded_peers": {
                k: _mapping(got.get("excluded_peers")).get(k) for k in sorted(failing_excluded)
            },
            "failures": {
                "withheld_prose": dict(withheld),
                "withheld_records": withheld_rec_fields,
                "excluded_peers": failing_excluded,
                "text_issues": [
                    i for i in text_issues if i.startswith(("review_reasons.", "revision_reason "))
                ],
            },
        }
        rep_prompt = (
            f"Repair ONLY the failing citation-gate text fields below for {ticker}. "
            "Do NOT alter any numeric levers, anchor_class, or confidence values. "
            "Every numeric digit in a sentence must match a stored [f:ID] or [s:ID] cite in that "
            "same sentence; rewrite uncited digits (like Year 1 or model-derived numbers) in words "
            "(e.g. 'first forecast year', 'mid-horizon') or cite the stored row. For "
            "guidance_range_truncated, state both ends of the cited range as its detail gives them.\n\n"
            f"<repair_input>\n{json.dumps(rep_payload, indent=1)}\n</repair_input>\n\n"
            "Return ONLY one JSON object with optional keys: prose (dict), review_reasons (dict), "
            "revision_reason (str or null), repaired_records (list of record dicts for failing "
            "fields), excluded_peers (dict of peer ticker to repaired short rationale)."
        )
        rep_out = _ask(store, ticker, f"{PURPOSE}_repair", rep_prompt, complete)
        if not isinstance(rep_out, llm.LLMError):
            pass_provenance["repair"] = {
                "model": rep_out.model,
                "prompt_sha256": hashlib.sha256(rep_prompt.encode()).hexdigest(),
            }
            try:
                fixed = _parse(rep_out.text)
                cand = dict(got)
                if isinstance(fixed.get("prose"), dict):
                    for k in failing_prose:
                        nv = cast(dict[str, Any], fixed["prose"]).get(k)
                        if isinstance(nv, str) and nv.strip():
                            cand[k] = nv
                if failing_rr and isinstance(fixed.get("review_reasons"), dict):
                    rr_new = dict(cast(dict[str, Any], got.get("review_reasons") or {}))
                    for k in failing_rr:
                        nv = cast(dict[str, Any], fixed["review_reasons"]).get(k)
                        if isinstance(nv, str) and nv.strip():
                            rr_new[k] = nv
                    cand["review_reasons"] = rr_new
                if repair_rev and isinstance(fixed.get("revision_reason"), str):
                    cand["revision_reason"] = fixed["revision_reason"]
                if failing_excluded and isinstance(fixed.get("excluded_peers"), dict):
                    ep_new = dict(_mapping(got.get("excluded_peers")))
                    for k in failing_excluded:
                        nv = cast(dict[str, Any], fixed["excluded_peers"]).get(k)
                        if isinstance(nv, str) and nv.strip():
                            ep_new[k] = nv
                    cand["excluded_peers"] = ep_new
                if withheld_rec_fields and isinstance(fixed.get("repaired_records"), list):
                    by_f: dict[str, dict[str, Any]] = {}
                    for r_item in cast(list[object], fixed["repaired_records"]):
                        if isinstance(r_item, dict):
                            rd = cast(dict[str, Any], r_item)
                            fld_s = str(rd.get("field") or "")
                            if fld_s in withheld_rec_fields:
                                by_f[fld_s] = rd
                    updated_recs: list[object] = []
                    for item in cast(list[object], got.get("assumption_records") or []):
                        if isinstance(item, dict):
                            rec_c = dict(cast(dict[str, Any], item))
                            fld_c = str(rec_c.get("field") or "")
                            if fld_c in by_f:
                                for tk in RECORD_TEXT:
                                    nv_t: Any = by_f[fld_c].get(tk)
                                    if isinstance(nv_t, str) and nv_t.strip():
                                        rec_c[tk] = nv_t
                            updated_recs.append(rec_c)
                        else:
                            updated_recs.append(item)
                    cand["assumption_records"] = updated_recs
                c_why, c_shown, c_w, c_rr, c_rev, c_pi, c_ti = _gate_text(
                    store,
                    ticker,
                    cand,
                    inputs,
                    changes,
                    preview,
                    spec,
                    review_flags if preview and "error" not in valued else (),
                    on,
                    is_review=True,
                    revised_levers=revised_keys,
                    issuer_id=issuer_id,
                    guidance=evidence.guidance,
                )
                c_w_recs = sum(1 for v in c_why.values() if isinstance(v.get("withheld"), list))
                c_fail_ex = _failing_excluded_peers(store, cand, issuer_id, evidence.guidance)
                before_bad = (
                    len(withheld)
                    + len(withheld_rec_fields)
                    + len(prose_issues)
                    + len(text_issues)
                    + len(failing_excluded)
                )
                after_bad = len(c_w) + c_w_recs + len(c_pi) + len(c_ti) + len(c_fail_ex)
                if after_bad < before_bad:
                    got = cand
                    (
                        why,
                        shown,
                        withheld,
                        review_reasons,
                        rendered_rev,
                        prose_issues,
                        text_issues,
                    ) = (
                        c_why,
                        c_shown,
                        c_w,
                        c_rr,
                        c_rev,
                        c_pi,
                        c_ti,
                    )
            except dcf.DcfError:
                pass
    why = _with_basis(why, inputs, changes)
    if audit:
        audit["revision_reason"] = rendered_rev
    excluded_peers, advisories = _exclusions(store, got, issuer_id, evidence.guidance)
    if missing := _missing_peers(got, evidence.peers):
        advisories.append(f"peers with a multiple on file not discussed: {', '.join(missing)}")
    advisories += _y5_exit_notes(engine, preview)
    out: dict[str, Any] = {
        "from_run": f"[s:{base['id']}]",
        "changes": changes,
        "why": why,
        "refused": read.refused,
        "unproposed": read.unproposed,
        "conflicts": conflicts,
        "prose": shown,
        "withheld": withheld,
        "record_issues": prose_issues + issues + text_issues,
        "preview": valued,
        **checks,
        "label": "analyst inference: a model proposal for the owner to review, not saved",
        "model": outcome.model,
        "prompt_sha256": hashlib.sha256(final_prompt.encode()).hexdigest(),
    }
    if synced_changes:
        out["synced_changes"] = synced_changes
    if sync_reasons:
        out["sync_reasons"] = sync_reasons
    if sync_from_facts:
        out["sync_from_facts"] = sync_from_facts
    if sync_price_cite:
        out["sync_price_cite"] = sync_price_cite
    if diagnostics:
        out["diagnostics"] = diagnostics
    if facts_summary:
        out["assumption_pass"] = {"facts_summary": facts_summary}
    if excluded_peers:
        out["excluded_peers"] = excluded_peers
    if advisories:
        out["advisories"] = advisories
    if review_flags:
        out["review_flags"] = review_flags
    if review_reasons:
        out["review_reasons"] = review_reasons
    if audit:
        out["audit"] = audit
    return out


def save(store: KernelStore, ticker: str, proposal: Mapping[str, Any], *, on: str) -> sqlite3.Row:
    """Store a reviewed proposal atomically as a new run of the run it was made from.
    Fails closed on any withheld or missing required prose/record, re-gates every released
    text against ``issuer_id``, propagates ``price_cite``, and enforces ``dcf_check.check_run``
    inside the unified ``dcf.edit``/``dcf.save`` savepoint."""
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        base = dcf.latest(store, ticker)
        if base is None or proposal.get("from_run") != f"[s:{base['id']}]":
            raise dcf.DcfError(f"{ticker}: the run changed since this proposal; run the pass again")
        if proposal.get("record_issues"):
            raise dcf.DcfError(
                f"{ticker}: the proposal cannot be saved: {proposal['record_issues']}"
            )
        base_detail = json.loads(base["detail_json"])
        engine = str(base_detail.get("engine") or "")
        base_inputs = cast(dict[str, Any], base_detail.get("inputs") or {})
        base_source = cast(dict[str, Any], base_detail.get("source") or {})
        edits = cast(dict[str, Any], proposal.get("changes") or {})
        if not edits:
            raise dcf.DcfError(f"{ticker}: the proposal changes no input")
        held = dcf.owned(base_source)
        kept = {str(k): v for k, v in edits.items() if k in held}
        changes = {str(k): str(v) for k, v in edits.items() if k not in held}
        if not changes:
            raise dcf.DcfError(f"{ticker}: the proposal changes only numbers the owner set")
        withheld = cast(dict[str, Any], proposal.get("withheld") or {})
        if withheld:
            raise dcf.DcfError(
                f"{ticker}: proposal has withheld prose: {', '.join(sorted(withheld))}"
            )
        prose = cast(dict[str, Any], proposal.get("prose") or {})
        why = cast(dict[str, dict[str, Any]], proposal.get("why") or {})
        is_full_proposal = bool(set(proposal) - {"from_run", "changes"})
        if is_full_proposal:
            missing_prose = [k for k in PROSE if not str(prose.get(k) or "").strip()]
            if missing_prose:
                raise dcf.DcfError(
                    f"{ticker}: proposal is missing required prose: {', '.join(missing_prose)}"
                )
            if engine == "fcff":
                names = dcf.segments(base_inputs)
                method = str(changes.get("terminal_method", base_inputs.get("terminal_method")))
                needed_keys = [
                    *(f"seg:{s}:near" for s in names),
                    "near_op_margin",
                    "terminal_op_margin",
                    *_terminal_fields(method),
                ]
            elif engine in dcf_drivers.ENGINES:
                spec = dcf_drivers.load_spec(issuers.kernel_ticker(ticker))
                needed_keys = [v.key for v in spec.levers] if spec is not None else []
            else:
                needed_keys = []
            missing_records = [k for k in needed_keys if k not in why]
            if missing_records:
                raise dcf.DcfError(
                    f"{ticker}: proposal is missing required records: {', '.join(missing_records)}"
                )
        bad_records = [
            k
            for k, rec in why.items()
            if rec.get("withheld") or any(not str(rec.get(n) or "").strip() for n in RECORD_TEXT)
        ]
        if bad_records:
            raise dcf.DcfError(
                f"{ticker}: proposal has withheld or incomplete records: {', '.join(sorted(bad_records))}"
            )
        conflicts = cast(dict[str, dict[str, Any]], proposal.get("conflicts") or {})
        withheld_conflicts = [k for k, c in conflicts.items() if c.get("withheld")]
        if withheld_conflicts:
            raise dcf.DcfError(
                f"{ticker}: proposal has withheld owner conflicts: {', '.join(sorted(withheld_conflicts))}"
            )
        synced = cast(dict[str, Any], proposal.get("synced_changes") or {})
        for k, v in synced.items():
            if k not in held and k not in changes:
                changes[str(k)] = str(v)
        review_flags = cast(list[str], proposal.get("review_flags") or [])
        review_reasons = cast(dict[str, str], proposal.get("review_reasons") or {})
        missing_flags = [f for f in review_flags if not str(review_reasons.get(f) or "").strip()]
        if missing_flags:
            raise dcf.DcfError(
                f"{ticker}: open REVIEW flags lack explanations: {', '.join(missing_flags)}"
            )
        audit = cast(dict[str, Any], proposal.get("audit") or {})
        rev_reason = audit.get("revision_reason")
        if audit.get("revised_levers") and (
            not isinstance(rev_reason, str) or not rev_reason.strip()
        ):
            raise dcf.DcfError(f"{ticker}: Pass 2 revised levers without a revision_reason")
        labeled_texts: list[tuple[str, str]] = [
            (f"prose.{k}", str(v)) for k, v in prose.items() if k in (*PROSE, "peer_comparison")
        ]
        labeled_texts += [
            (f"why.{rk}.{n}", str(r[n])) for rk, r in why.items() for n in RECORD_TEXT if n in r
        ]
        labeled_texts += [
            (f"conflicts.{ck}", str(c["conflict"]))
            for ck, c in conflicts.items()
            if "conflict" in c
        ]
        labeled_texts += [(f"review_reasons.{fk}", str(v)) for fk, v in review_reasons.items()]
        if isinstance(rev_reason, str) and rev_reason.strip():
            labeled_texts.append(("revision_reason", rev_reason.strip()))
        issuer_id = store.issuer_id(ticker)
        guidance = _guidance_ranges(store, ticker, on)
        # Optional excluded_peers rationales that fail _gate() are dropped cleanly instead of
        # crashing save() on a valid numerical proposal.
        raw_excluded = cast(dict[str, object], proposal.get("excluded_peers") or {})
        excluded = {
            str(pt): val
            for pt, val in raw_excluded.items()
            if isinstance(val, str)
            and val.strip()
            and not _gate(store, val, issuer_id=issuer_id, guidance=guidance)
        }
        gate_failures: list[str] = []
        for field_name, text in labeled_texts:
            failed = _gate(store, text, issuer_id=issuer_id, guidance=guidance)
            if failed:
                reasons = ", ".join(
                    f"{f.get('reason', 'unknown')}"
                    + (f" ({f['figure']})" if f.get("figure") else "")
                    for f in failed
                )
                gate_failures.append(f"{field_name}: {reasons}")
        if gate_failures:
            raise dcf.DcfError(
                f"{ticker}: a released text no longer passes the gate: {'; '.join(gate_failures)}"
            )
        note: dict[str, Any] = {
            k: proposal.get(k) for k in ("why", "prose", "withheld", "model", "prompt_sha256")
        }
        if why:
            note["why"] = _with_basis(why, base_inputs, changes)
        if proposal.get("diagnostics"):
            note["diagnostics"] = proposal["diagnostics"]
        if is_full_proposal and covers(engine):
            preview = cast(
                dict[str, Any],
                dcf.edit(
                    store,
                    ticker,
                    changes,
                    on=on,
                    preview=True,
                    note={"assumption_pass": {}},
                ),
            )
            spec = None if engine == "fcff" else _spec(ticker, engine, base_inputs)
            diag, _ = dcf_diagnostics.compute(
                store, ticker, engine, base, preview["inputs"], preview, spec, on
            )
            note["diagnostics"] = diag
            note["facts_summary"] = _summarize(store, ticker, on, preview, diag, base)
        if excluded:
            note["excluded_peers"] = excluded
        if review_reasons:
            note["review_reasons"] = review_reasons
        if audit:
            note["audit"] = audit
        note |= {"kept_for_owner": kept} if kept else {}
        note |= {"owner_conflicts": conflicts} if conflicts else {}
        edit_note: dict[str, Any] = {"assumption_pass": note}
        carried_prov = resolve_carried_provenance(store, ticker, base_inputs, base_source, on)
        existing_ff = cast(dict[str, str], dict(base_source.get("from_facts") or {}))
        # Drop dead or cross-issuer cites for carried balance keys before merging verified provenance.
        issuer_id_save = store.issuer_id(ticker)
        clean_ff = {
            k: v
            for k, v in existing_ff.items()
            if k not in _CARRIED_BALANCE_KEYS
            or _verify_primary_cites(store, issuer_id_save, str(v)) is not None
        }
        raw_sync_ff = cast(dict[str, Any], proposal.get("sync_from_facts") or {})
        verified_sync_ff: dict[str, str] = {}
        for k, v in raw_sync_ff.items():
            if str(k) not in held and (
                verified := _verify_primary_cites(store, issuer_id_save, str(v))
            ):
                verified_sync_ff[str(k)] = verified
        merged_ff = clean_ff | carried_prov | verified_sync_ff
        if merged_ff:
            edit_note["from_facts"] = merged_ff
        # Drop stale run-specific prose missing_facts carried from superseded runs (keep structural keys)
        old_missing = base_source.get("missing_facts")
        if isinstance(old_missing, dict):
            old_missing_map = cast(dict[str, Any], old_missing)
            kept_missing = {
                str(k): str(v)
                for k, v in old_missing_map.items()
                if not _is_stale_prose_gap(str(k))
            }
            if len(kept_missing) != len(old_missing_map):
                edit_note["missing_facts"] = kept_missing
        sync_reasons = cast(dict[str, str], proposal.get("sync_reasons") or {})
        if sync_reasons:
            edit_note["reasons"] = dict(sync_reasons)
        sync_price_cite = (
            str(proposal["sync_price_cite"]) if proposal.get("sync_price_cite") else None
        )
        row = cast(
            sqlite3.Row,
            dcf.edit(
                store,
                ticker,
                changes,
                on=on,
                note=edit_note,
                price_cite=sync_price_cite,
                enforce_gate=True,
            ),
        )
    except Exception:
        if own and store.in_transaction:
            store.rollback()
        raise
    if own and store.in_transaction:
        store.commit()
    return row
