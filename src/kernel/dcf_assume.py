"""``dcf_assume``: the LLM assumption pass (legacy ``refresh_dcf_assumptions``).

One membership call through ``kernel.llm`` proposes the owner-set drivers from the run's reported
facts and stored consensus. The method is the live skill ``skills/dcf``; the evidence, the margin
basis and the answer's shape are built here, because they follow the engine. An FCFF run sets
segment growth, margins, tax, capex and the terminal method, basis, multiple and g. A driver run
sets each lever of the issuer's spec (``dcf_specs``) for three cases.

The answer also holds the story (``narrative``), the key judgments (``reasoning``), the gap to
consensus (``consensus_comparison``) and one record per driver (anchor class, anchor,
counter-argument, confidence, observable; legacy ``DcfAssumptionRecord``). The proposal is analyst
inference. Numbers in range become ``--set`` edits, each with its record beside it (``why``). An
explicit null keeps the current value (``unproposed``). A number the owner set is never changed: a
different one is shown as a conflict and stored with the run. Each prose piece passes the citation
gate (``artifacts.check``) or is withheld with its failures. Only the ``llm_call`` row is stored
until the owner saves the reviewed proposal (``save``): a new run whose source keeps the prose and
the records. As legacy's guard did, a proposal with a missing record for a value-deciding driver,
or an empty consensus comparison, cannot be saved. Nor can one whose margins look like GAAP ones
although the model charges stock compensation itself. For an FCFF run whose ``margin_basis`` is
``gaap`` the call still works before stock compensation; the run's own rates are added to the
margins it reads and taken from the margins it proposes. The rest of ``dcf.sbc_check`` (a rate the
pass cannot set) is shown and does not block.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, cast

from kernel import (
    artifacts,
    commitments,
    dcf,
    dcf_archetypes,
    dcf_check,
    dcf_drivers,
    dcf_readiness,
    facts,
    issuers,
    llm,
    loop,
    market,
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
    "terminal_growth_g": (-0.02, 0.06),
}
METHODS, BASES = ("Exit multiple", "Perpetuity"), ("EV/EBITDA", "EV/Sales", "EV/EBIT", "EV/FCF")
CLASSES = ("reported_fact", "management_statement", "calculation", "external_estimate", "judgment")
CONFIDENCE = ("high", "medium", "low")
PROSE = {"narrative": 4_000, "reasoning": 4_000, "consensus_comparison": 1_500}  # legacy caps
RECORD_TEXT = {"anchor": 800, "counter_argument": 600, "observable": 400}
CONFLICT_TEXT = 600
_FIELD = {  # a record's field (the response key) -> the run input it explains
    "near_term_op_margin": "near_op_margin",
    "terminal_op_margin": "terminal_op_margin",
    "tax_rate": "tax_rate",
    "capex_pct_revenue": "capex_y1_m",
    "terminal_capex_da": "terminal_capex_da",
    "terminal_method": "terminal_method",
    "exit_basis": "terminal_basis",
    "exit_multiple": "exit_multiple",
    "terminal_growth_g": "terminal_growth_g",
}


def _years_before(day: str, years: int) -> str:
    return f"{int(day[:4]) - years:04d}{day[4:10]}"


def _reported(store: KernelStore, ticker: str, on: str) -> tuple[list[str], dict[str, str]]:
    """For every ``HISTORY`` metric: its latest fiscal years, then the quarters and year-to-date
    figures after the last one, then the operating margin before stock compensation (the model's
    margin basis) of each period that has all three figures. Also the day each metric's fiscal
    years stop, so a metric with a long history never pushes out another."""
    lines: list[str] = []
    periods: dict[tuple[str, str], dict[str, facts.ResolvedFact]] = {}
    closed: dict[str, str] = {}
    for key in HISTORY:
        found = sorted(
            (f for f in facts.get(store, ticker, [key]).facts if f.dims == "{}"),
            key=lambda f: (f.period_end, f.period_type or ""),
        )
        years = [f for f in found if f.period_type == "FY" and f.value is not None]
        # With no fiscal year of the last two years on file, only two years of quarters show.
        closed[key] = max([_years_before(on, 2), *(f.period_end for f in years)])
        first = _years_before(years[-1].period_end, HISTORY_YEARS) if years else ""
        newer = [
            f
            for f in found
            if f.period_type != "FY" and f.value is not None and f.period_end > closed[key]
        ]
        shown = [f for f in years if f.period_end > first] + newer
        for f in shown:
            periods.setdefault((f.period_end, f.period_type or "period"), {})[key] = f
        lines += [
            f"{key} {f.period_type or 'period'} {f.period_end}: {f.value:,.0f} {f.unit or ''} {f.cite}"
            for f in shown
        ] or [f"{key}: no reported figure on file"]
    for key in HISTORY_EXTRA:
        found = sorted(
            (f for f in facts.get(store, ticker, [key]).facts if f.dims == "{}"),
            key=lambda f: (f.period_end, f.period_type or ""),
        )
        years = [f for f in found if f.period_type == "FY" and f.value is not None]
        if not years and not found:
            continue
        extra_closed = max([_years_before(on, 2), *(f.period_end for f in years)])
        first = _years_before(years[-1].period_end, HISTORY_YEARS) if years else ""
        newer = [
            f
            for f in found
            if f.period_type != "FY" and f.value is not None and f.period_end > extra_closed
        ]
        shown = [f for f in years if f.period_end > first] + newer
        lines += [
            f"{key} {f.period_type or 'period'} {f.period_end}: {f.value:,.0f} {f.unit or ''} {f.cite}"
            for f in shown
        ]
    for (end, kind), got in sorted(periods.items()):
        if {REVENUE, OPERATING, SBC} <= got.keys() and got[REVENUE].value:
            op, sbc, rev = got[OPERATING], got[SBC], got[REVENUE]
            margin = (float(op.value or 0) + abs(float(sbc.value or 0))) / float(rev.value or 1)
            lines.append(
                f"ex-SBC operating margin {kind} {end}: {margin:.1%} = (operating income {op.cite} "
                f"+ stock compensation {sbc.cite}) / revenue {rev.cite}"
            )
    return lines, closed


def _stated(store: KernelStore, ticker: str, closed: Mapping[str, str]) -> list[str]:
    """Management's stored statements on ``CLAIMED`` about a period after the last reported
    fiscal year, newest first. A carried legacy claim has no recorded scale (73 for $73
    billion), so it is left out."""
    found = [
        c
        for c in commitments.claims(store, ticker)
        if c.metric_key in CLAIMED and not c.legacy and c.target > closed[c.metric_key]
    ]
    found.sort(key=lambda c: (c.made, c.target, c.metric_key), reverse=True)
    return [
        f"management statement on {c.metric_key} for the {c.span} ending {c.target}, made in the "
        f"quarter ended {c.made} by {c.speaker or 'the company (no speaker recorded)'}: "
        f"{c.comparator} {c.low:,.0f}{'' if c.high is None else f' to {c.high:,.0f}'} "
        f'{c.unit or ""} [f:{c.fact_id}] "{c.quote}"'
        for c in found[:MAX_CLAIMS]
    ]


_MARGINS = {"near_op_margin": "near_sbc_pct", "terminal_op_margin": "terminal_sbc_pct"}


def _moved(inputs: Mapping[str, Any], sign: int) -> dict[str, float]:
    """The run's margins with its stock compensation rates added (+1) or taken away (-1)."""
    return {
        m: round(float(inputs[m]) + sign * float(inputs.get(s, 0.0)), 10)
        for m, s in _MARGINS.items()
    }


def _owner_lines(held: Mapping[str, Any], reasons: Mapping[str, Any]) -> list[str]:
    return [
        f"owner override (keep it): {key} = {value}"
        + (f"; the owner's reason: {reasons[key]}" if reasons.get(key) else "")
        for key, value in held.items()
    ]


def context(
    store: KernelStore,
    ticker: str,
    inputs: dict[str, Any],
    *,
    on: str,
    spec: dcf_drivers.Spec | None = None,
    source: Mapping[str, Any] | None = None,
) -> str:
    """Reported history and management's statements with fact cites, stored consensus revenue, a
    driver model's own evidence, the owner's overrides, the current inputs."""
    lines, closed = _reported(store, ticker, on)
    lines += _stated(store, ticker, closed)
    for measure, label in (("revenue", "revenue"), ("eps", "EPS"), ("ebit", "EBIT")):
        for end, row in market.current_consensus(store, ticker, measure, on).items():
            val = float(row["value"])
            fmt = f"{val:,.2f}" if measure == "eps" or abs(val) < 1_000 else f"{val:,.0f}"
            lines.append(f"consensus {label} {end}: {fmt} {row['currency'] or ''} [s:{row['id']}]")
    if spec is not None:
        lines += _driver_evidence(store, ticker, inputs, spec, on)
    if spec is None and inputs.get("margin_basis") == "gaap":
        inputs = {**inputs, **_moved(inputs, 1)}  # the pass works before stock compensation
    stored = cast(list[dict[str, Any]], (source or {}).get("overrides") or [])
    held = {k: inputs.get(k, v) for k, v in dcf.owned(source or {}).items()}
    lines += _owner_lines(held, {str(x["key"]): x.get("reason") for x in stored})
    left_out = (
        ("weight:", "margin_basis") if spec else ("bull:", "bear:", "weight:", "margin_basis")
    )
    shown = {k: v for k, v in inputs.items() if not k.startswith(left_out)}
    return "\n".join([*lines, "Current model inputs:", json.dumps(shown, sort_keys=True)])


def _driver_evidence(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], spec: dcf_drivers.Spec, on: str
) -> list[str]:
    """What a driver model's levers are read against: the newest cross-check measures, company
    guidance, the multiples of the peers and the company's own, and what the spec names."""
    lines = [
        f"lever {v.key}: {v.label} ({v.unit}; {'' if v.disclosed else 'not '}disclosed by the company)"
        for v in spec.levers
    ]
    lines += [f"not modeled: {text}" for text in spec.not_modeled]
    for label, metric in spec.cross_checks:
        found = [
            f
            for f in facts.get(store, ticker, [metric]).facts
            if f.dims == "{}" and f.value is not None and f.period_end <= on
        ]
        newest = sorted(found, key=lambda f: f.period_end)[-4:]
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
        found = [
            f
            for f in facts.get(store, ticker, [metric]).facts
            if f.dims == "{}" and f.value is not None and f.period_end <= on
        ]
        newest = sorted(found, key=lambda f: f.period_end)[-6:]
        lines += [
            f"historical metric, {row_key} ({metric}), {f.period_type or 'period'} {f.period_end}: "
            f"{(f'{f.value:,.0f}' if abs(f.value) >= 1_000 else f'{f.value:,.4f}'.rstrip('0').rstrip('.'))} "
            f"{f.unit or ''} {f.cite}"
            for f in newest
            if f.value is not None
        ]
    end = dt.date.fromordinal(int(inputs["fiscal_year_end"]))
    for g in dcf_readiness.guidance(store, ticker, end).values():
        unit = "" if g.line.endswith(("_margin", "_eps")) else " million"
        lines.append(
            f"company guidance for the year to {end}, {g.line}: {g.low:g} to {g.high:g}{unit} {g.cite}"
        )
    median, beside = dcf_readiness.peers(store, ticker, on)
    for p in (*median, *beside):
        shown = "no multiple on file" if p.multiple is None else f"{p.multiple:.1f}x {p.cite}"
        lines.append(
            f"peer forward P/E, {p.ticker}: {shown}"
            + (f" (outside the median: {p.reason})" if p.reason else "")
        )
    own = dcf_readiness.own_multiple(store, ticker, on)
    if own.now is not None:
        usual = "" if own.usual is None else f"; median of its history {own.usual:.1f}x"
        lines.append(f"own forward P/E: {own.now:.1f}x {own.cite}{usual} ({own.span})")
    if (past := dcf_readiness.own_trailing(store, ticker, on)) is not None:
        words = f"own trailing GAAP P/E, another basis than forward: {past.now:.1f}x {past.cite}"
        for name, value in (("low", past.low), ("median", past.usual), ("high", past.high)):
            words += "" if value is None else f"; {name} {value:.1f}x"
        words += "" if past.share is None else f"; at or above {past.share:.0%} of them"
        lines.append(f"{words} ({past.span}) {past.history}".rstrip())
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


def _asked(title: str, basis: str, text: str, shape: str) -> str:
    return (
        f"{title}\n\n<skill>\n{loop.skill('dcf')}\n</skill>\n\n<basis>\n{basis}\n</basis>\n\n"
        f"<evidence>\n{text}\n</evidence>\n\n{shape}"
    )


def prompt(ticker: str, text: str, names: list[str]) -> str:
    """The FCFF task. Its margins are always before stock compensation, whatever the run's basis."""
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
1.0x) by the terminal year."""
    shape = f"""Give one record in "assumption_records" for each of these fields: {needed}, \
"near_term_op_margin", "terminal_op_margin", and "exit_multiple" (exit-multiple method) or \
"terminal_growth_g" (perpetuity). You may add records for the other fields. The model has one \
value for each field: propose the base case.

Return ONLY a JSON object with exactly these keys ("owner_conflicts" is [] without a conflict):
{{"segments": {{{segs}}}, "near_term_op_margin": 0.20, "terminal_op_margin": 0.25,
"tax_rate": 0.21, "capex_pct_revenue": 0.05, "terminal_capex_da": 1.05,
"terminal_method": "Exit multiple", "exit_basis": "EV/EBITDA", "exit_multiple": 15.0,
"terminal_growth_g": 0.03, {_TEXTS},
"assumption_records": [{record}]}}
terminal_method is "Exit multiple" or "Perpetuity"; exit_basis is one of {", ".join(BASES)}."""
    title = f"You are a valuation analyst setting a 10-year FCFF DCF for {ticker} in the style of "
    return _asked(title + "Aswath Damodaran.", basis, text, shape)


# What the levers of each archetype mean, where their names do not say it.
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
    """What this kind of company's levers mean, with the names of its segments."""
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
        own += " and before depreciation, which the model charges itself from the capex you propose"
    basis = f"""Margin basis of this task: gaap. The model builds a GAAP income statement and \
charges stock compensation once, through the lever "sbc". The gross margin and operating cost \
levers are before {own}: do not put it in them as well. Never add it back to \
operating income, to cash flow or to the terminal EBITDA. The exit multiple applies to EBITDA after \
stock compensation.{_build(spec)}"""
    record = _RECORD % (keys[0], "FY2025 figure [f:ID] over revenue [f:ID].")
    shape = f"""Give each lever for bear, base and bull. A list holds the values of forecast years \
{years}; the model draws a straight line between them. Rates are decimals. Use null for a value \
that no evidence supports. Give one record in "assumption_records" for each of these fields: \
{", ".join(f'"{k}"' for k in keys)}. A record covers all three cases.

Citation hygiene for all text fields and assumption_records: place cited historical/peer/consensus \
figures in sentences with their [f:ID] or [s:ID] tokens, and state your own proposed forecast \
assumptions or exit multiples in a separate sentence without a cite token (so the citation gate \
never mistakes a proposed model input for a misquoted source figure).

Return ONLY a JSON object with exactly these keys ("owner_conflicts" is [] without a conflict). \
The values here show the shape only:
{{"levers": {{{levers}}},
{_TEXTS},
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


def _gate(store: KernelStore, text: str) -> list[dict[str, str]]:
    """The gate's failures, without the sentence: withheld prose is not shown or stored."""
    failures, _ = artifacts.check(store, text, require_case=False)
    return [{k: v for k, v in asdict(f).items() if k != "sentence"} for f in failures]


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
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each valid record keyed by the input or lever it explains (its text gated), and the issues.
    ``keys`` gives that key for a record's field; each field of ``needed`` must have a record.
    A ``driver`` model's reported or calculated anchor must also cite its figure."""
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
            and not re.search(r"\[[fs]:\d+\]", str(rec.get("anchor")))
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
        texts = {part: str(rec[part]).strip() for part in RECORD_TEXT}
        failed = _gate(store, "\n".join(texts.values()))
        why[key] = kept | ({"withheld": failed} if failed else texts)
    issues += [f"missing record for {f}" for f in needed if f not in fields]
    return why, issues


def _prose(
    store: KernelStore, got: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, list[dict[str, str]]], list[str]]:
    """The prose that passed the gate, the failures of what was withheld, and the issues."""
    shown: dict[str, str] = {}
    withheld: dict[str, list[dict[str, str]]] = {}
    issues: list[str] = []
    for name, cap in PROSE.items():
        text = got.get(name)
        if not isinstance(text, str) or not text.strip() or len(text) > cap:
            issues.append(f"{name} is empty or longer than {cap} characters")
        elif failed := _gate(store, text.strip()):
            withheld[name] = failed
        else:
            shown[name] = text.strip()
    return shown, withheld, issues


def _sbc_issues(
    store: KernelStore, ticker: str, got: Mapping[str, Any], sbc_pct: float, on: str
) -> list[str]:
    """The issue when the proposed near-term margin is a GAAP margin: it is not clear of the
    reported one, or its anchor cites operating income without stock compensation and the value
    is nearer the GAAP margin than the margin before stock compensation."""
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
    """The issue when a ``gaap`` run's own stock compensation rate is not the reported one, so a
    margin proposed before stock compensation cannot be put on the run's basis."""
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
        """Keep a number in range. An explicit null keeps the current value; anything else is
        refused, never clipped."""
        number = _num(value, bound)
        if number is not None:
            self.changes[key] = repr(number)
        elif value is None:
            self.unproposed.append(key)
        else:
            self.refused[key] = value
        return number


_ABSENT = "no value given"  # a field the answer leaves out is refused; a null is a stated gap


def _read_fcff(got: Mapping[str, Any], inputs: Mapping[str, Any], year1: float) -> _Read:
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
    return out


def _read_drivers(got: Mapping[str, Any], engine: str, spec: dcf_drivers.Spec) -> _Read:
    """Each lever of the spec for each case at the anchor years. A list of another length is
    refused whole: its years are not known."""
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
            assert lever is not None  # the loader holds a spec to its archetype's levers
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
            for year, at in zip(lever.anchors, years, strict=True):
                out.take(f"{key}:y{year}", at, bound)
    return out


def _conflicts(
    store: KernelStore,
    got: Mapping[str, Any],
    changes: Mapping[str, str],
    inputs: Mapping[str, Any],
    source: Mapping[str, Any],
    spec: dcf_drivers.Spec | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Where the evidence disagrees with a number the owner set: that number, the pass's and its
    reason (gated). A value the pass changed without a stated conflict is one too. The run is
    never moved by it. Also the issues of the conflicts the answer states."""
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
        failed = _gate(store, text.strip())
        entry |= {"withheld": failed} if failed else {"conflict": text.strip()}
    return out, issues


def _driver_sbc_issues(
    store: KernelStore, ticker: str, preview: Mapping[str, Any], on: str
) -> list[str]:
    """The issue when a driver model's first year before stock compensation is not clear of the
    reported GAAP margin: its cost levers then hold the charge that the ``sbc`` lever makes."""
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


def propose(
    store: KernelStore,
    ticker: str,
    *,
    on: str,
    complete: Callable[[str], llm.Completion] = llm.complete,
) -> dict[str, Any]:
    """One call: the proposed ``--set`` edits with their records, the gated prose, the refused
    fields, the conflicts with the owner's numbers and a valued preview."""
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
    text = context(store, ticker, inputs, on=on, spec=spec, source=source)
    if spec is None:
        asked = prompt(ticker, text, dcf.segments(inputs))
    else:
        asked = driver_prompt(ticker, text, engine, spec)
    try:
        outcome: llm.Completion | llm.LLMError = complete(asked)
    except llm.LLMError as error:
        outcome = error
    llm.record(store, outcome, ticker=ticker, purpose=PURPOSE, prompt=asked)
    if isinstance(outcome, llm.LLMError):
        raise dcf.DcfError(f"assumption pass failed: {outcome.reason}")
    got = _parse(outcome.text)
    if spec is None:
        read = _read_fcff(got, inputs, float(detail["outputs"]["rows"][0]["revenue"]))
    else:
        read = _read_drivers(got, engine, spec)
    moved = {k: v for k, v in read.changes.items() if str(inputs.get(k)) != v}
    conflicts, issues = _conflicts(store, got, moved, inputs, source, spec)
    changes = {k: v for k, v in moved.items() if k not in conflicts}
    checks: dict[str, Any] = {}
    preview: dict[str, Any] = {}
    try:
        preview = cast(dict[str, Any], dcf.edit(store, ticker, changes, on=on, preview=True,
                                                note={"assumption_pass": {}}))  # fmt: skip
        valued: dict[str, Any] = {k: v["value_per_share"] for k, v in preview["scenarios"].items()
                                  if isinstance(v, dict)}  # fmt: skip
        checks = cast(dict[str, Any], preview["source"])
    except dcf.DcfError as error:
        valued = {"error": str(error)}
    if spec is None:
        names = dcf.segments(inputs)
        method = str(changes.get("terminal_method", inputs.get("terminal_method")))
        terminal = "exit_multiple" if method == "Exit multiple" else "terminal_growth_g"
        needed = [f"segments.{s}.near_term_growth" for s in names]
        needed += ["near_term_op_margin", "terminal_op_margin", terminal]
        why, wrong = _records(store, got, lambda name: _key(name, names), needed)
        issues += wrong
        issues += _sbc_issues(store, ticker, got, float(inputs.get("near_sbc_pct", 0.0)), on)
        issues += _gaap_issues(store, ticker, inputs, on)
    else:
        levers = [v.key for v in spec.levers]
        why, wrong = _records(store, got, {k: k for k in levers}.get, levers, driver=True)
        issues += wrong + _driver_sbc_issues(store, ticker, preview, on)
    shown, withheld, prose_issues = _prose(store, got)
    return {
        "from_run": f"[s:{base['id']}]",
        "changes": changes,
        "why": why,
        "refused": read.refused,
        "unproposed": read.unproposed,
        "conflicts": conflicts,
        "prose": shown,
        "withheld": withheld,
        "record_issues": prose_issues + issues,
        "preview": valued,
        **checks,
        "label": "analyst inference: a model proposal for the owner to review, not saved",
        "model": outcome.model,
        "prompt_sha256": hashlib.sha256(asked.encode()).hexdigest(),
    }


def save(store: KernelStore, ticker: str, proposal: Mapping[str, Any], *, on: str) -> sqlite3.Row:
    """Store a reviewed proposal as a new run of the run it was made from. The run's source
    keeps the prose and the records; the gate runs again on every released text."""
    base = dcf.latest(store, ticker)
    if base is None or proposal.get("from_run") != f"[s:{base['id']}]":
        raise dcf.DcfError(f"{ticker}: the run changed since this proposal; run the pass again")
    if proposal.get("record_issues"):
        raise dcf.DcfError(f"{ticker}: the proposal cannot be saved: {proposal['record_issues']}")
    edits = cast(dict[str, Any], proposal.get("changes") or {})
    if not edits:
        raise dcf.DcfError(f"{ticker}: the proposal changes no input")
    held = dcf.owned(json.loads(base["detail_json"]).get("source") or {})
    kept = {str(k): v for k, v in edits.items() if k in held}
    changes = {str(k): str(v) for k, v in edits.items() if k not in held}
    if not changes:
        raise dcf.DcfError(f"{ticker}: the proposal changes only numbers the owner set")
    prose = cast(dict[str, Any], proposal.get("prose") or {})
    why = cast(dict[str, dict[str, Any]], proposal.get("why") or {})
    conflicts = cast(dict[str, dict[str, Any]], proposal.get("conflicts") or {})
    texts = [str(v) for k, v in prose.items() if k in PROSE] + [
        str(r[n]) for r in why.values() for n in RECORD_TEXT if n in r
    ]
    texts += [str(c["conflict"]) for c in conflicts.values() if "conflict" in c]
    if any(_gate(store, text) for text in texts):
        raise dcf.DcfError(f"{ticker}: a released text no longer passes the gate")
    note = {k: proposal.get(k) for k in ("why", "prose", "withheld", "model", "prompt_sha256")}
    note |= {"kept_for_owner": kept} if kept else {}
    note |= {"owner_conflicts": conflicts} if conflicts else {}
    own = not store.in_transaction
    if own:
        store.begin()
    sp = "dcf_assume_save"
    store.savepoint(sp)
    try:
        row = cast(
            sqlite3.Row,
            dcf.edit(store, ticker, changes, on=on, note={"assumption_pass": note}),
        )
        report = dcf_check.check_run(store, row, on=on)
        if report.blocks:
            raise dcf.DcfError(
                f"{ticker}: blocked by DCF gate: {'; '.join(str(b) for b in report.blocks)}"
            )
    except Exception:
        store.rollback_to(sp)
        if own and store.in_transaction:
            store.rollback()
        raise
    store.release_savepoint(sp)
    if own and store.in_transaction:
        store.commit()
    return row
