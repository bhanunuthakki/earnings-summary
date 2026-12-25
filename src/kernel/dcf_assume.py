"""``dcf_assume``: the LLM assumption pass for an FCFF run (legacy ``refresh_dcf_assumptions``).

One membership call through ``kernel.llm`` proposes the owner-set drivers (segment growth,
margins, tax, capex, terminal method, basis, multiple, g) from the run's reported facts and
stored consensus, with legacy's prose: the story (``narrative``), the key judgments
(``reasoning``), the gap to consensus (``consensus_comparison``) and one record per driver
(anchor class, anchor, counter-argument, confidence, observable; legacy
``DcfAssumptionRecord``). The proposal is analyst inference. Numbers in range become ``--set``
edits, each with its record beside it (``why``). Each prose piece passes the citation gate
(``artifacts.check``) or is withheld with its failures. Only the ``llm_call`` row is stored
until the owner saves the reviewed proposal (``save``): a new run whose source keeps the prose
and the records. As legacy's guard did, a proposal with a missing record for a value-deciding
driver, or an empty consensus comparison, cannot be saved. Nor can one whose near-term margin
is not clear of the GAAP operating margin: the engine subtracts stock compensation itself. For
a run whose ``margin_basis`` is ``gaap`` the call still works before stock compensation; the
run's own rates are added to the margins it reads and taken from the margins it proposes. The
rest of ``dcf.sbc_check`` (a rate the pass cannot set) is shown and does not block.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict
from typing import Any, cast

from kernel import artifacts, commitments, dcf, facts, llm, market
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


def context(store: KernelStore, ticker: str, inputs: dict[str, Any], *, on: str) -> str:
    """Reported history and management's statements with fact cites, stored consensus revenue,
    the current inputs."""
    lines, closed = _reported(store, ticker, on)
    lines += _stated(store, ticker, closed)
    for end, row in market.current_consensus(store, ticker, "revenue", on).items():
        lines.append(
            f"consensus revenue {end}: {row['value']:,.0f} {row['currency'] or ''} [s:{row['id']}]"
        )
    if inputs.get("margin_basis") == "gaap":
        inputs = {**inputs, **_moved(inputs, 1)}  # the pass works before stock compensation
    left_out = ("bull:", "bear:", "weight:", "margin_basis")
    shown = {k: v for k, v in inputs.items() if not k.startswith(left_out)}
    return "\n".join([*lines, "Current model inputs:", json.dumps(shown, sort_keys=True)])


def prompt(ticker: str, text: str, names: list[str]) -> str:
    segs = ", ".join(f'"{s}": {{"near_term_growth": 0.10, "terminal_growth": 0.03}}' for s in names)
    needed = ", ".join(f'"segments.{s}.near_term_growth"' for s in names)
    record = (
        '{"field": "near_term_op_margin", "anchor_class": "calculation", "anchor": "FY2025 '
        'operating income [f:ID] plus stock compensation [f:ID], over revenue [f:ID].", '
        '"counter_argument": "The strongest reason it is wrong, and its direction.", '
        '"confidence": "medium", "observable": "Quarterly release, segment table."}'
    )
    return f"""You are a valuation analyst setting a 10-year FCFF DCF for {ticker} in the style \
of Aswath Damodaran. Ground every driver in the reported data below. Fade growth toward a mature \
terminal rate; let margins normalize through operating leverage; converge capex toward \
maintenance (capex/D&A near 1.0x) by the terminal year. Margins exclude stock compensation: \
start from the ex-SBC operating margin below, never from GAAP operating income over revenue. The \
model subtracts stock compensation itself, from each year's cash flow and from the terminal EBIT \
and EBITDA, so a GAAP margin would charge it twice. Form your own view first, then compare with \
consensus in "consensus_comparison": the gap and its reason. Do not move a value only to close a gap.

Give one record in "assumption_records" for each of these fields: {needed}, \
"near_term_op_margin", "terminal_op_margin", and "exit_multiple" (exit-multiple method) or \
"terminal_growth_g" (perpetuity). You may add records for the other fields. anchor_class is \
"reported_fact" or "calculation" only when the value or its inputs appear in the data below; \
"management_statement" needs the speaker and date; "external_estimate" needs the publisher and \
date; anything else is "judgment" and cannot have high confidence. "counter_argument" is the \
strongest reason the value is wrong and its direction. "observable" is the disclosure that will \
test it, or "none".

Prose rules (narrative, reasoning, consensus_comparison and each record's text): a code gate \
checks every figure. Cite each reported figure with the [f:ID] or [s:ID] shown beside it. Do not \
restate a value you propose (the owner sees it beside your text): write "the proposed margin", \
not a number. A text with an uncited figure is withheld.

{text}

Return ONLY a JSON object with exactly these keys:
{{"segments": {{{segs}}}, "near_term_op_margin": 0.20, "terminal_op_margin": 0.25,
"tax_rate": 0.21, "capex_pct_revenue": 0.05, "terminal_capex_da": 1.05,
"terminal_method": "Exit multiple", "exit_basis": "EV/EBITDA", "exit_multiple": 15.0,
"terminal_growth_g": 0.03, "narrative": "The story.", "reasoning": "The key judgments.",
"consensus_comparison": "The gap to consensus and its reason.",
"assumption_records": [{record}]}}
terminal_method is "Exit multiple" or "Perpetuity"; exit_basis is one of {", ".join(BASES)}."""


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
    store: KernelStore, got: Mapping[str, Any], names: list[str], method: str
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Each valid record keyed by the input it explains (its text gated), and the issues."""
    raw = got.get("assumption_records")
    why: dict[str, dict[str, Any]] = {}
    issues: list[str] = [] if isinstance(raw, list) else ["assumption_records is not a list"]
    fields: list[str] = []
    for item in cast(list[object], raw) if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            issues.append("a record is not an object")
            continue
        rec = cast(dict[str, Any], item)
        field = str(rec.get("field") or "")
        key, bad = _key(field, names), []
        if key is None:
            bad.append(f"record for unknown field {field!r}")
        elif field in fields:
            bad.append(f"duplicate record for {field}")
        if rec.get("anchor_class") not in CLASSES or rec.get("confidence") not in CONFIDENCE:
            bad.append(f"{field}: anchor_class or confidence is not an allowed value")
        elif rec["anchor_class"] == "judgment" and rec["confidence"] == "high":
            bad.append(f"{field}: a judgment anchor cannot carry high confidence")
        for name, cap in RECORD_TEXT.items():
            text = rec.get(name)
            if not isinstance(text, str) or not text.strip() or len(text) > cap:
                bad.append(f"{field}: {name} is empty or longer than {cap} characters")
        fields.append(field)
        if bad or key is None:
            issues += bad
            continue
        kept = {k: rec[k] for k in ("field", "anchor_class", "confidence")}
        texts = {name: str(rec[name]).strip() for name in RECORD_TEXT}
        failed = _gate(store, "\n".join(texts.values()))
        why[key] = kept | ({"withheld": failed} if failed else texts)
    terminal = "exit_multiple" if method == "Exit multiple" else "terminal_growth_g"
    needed = [f"segments.{s}.near_term_growth" for s in names]
    needed += ["near_term_op_margin", "terminal_op_margin", terminal]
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


def propose(
    store: KernelStore,
    ticker: str,
    *,
    on: str,
    complete: Callable[[str], llm.Completion] = llm.complete,
) -> dict[str, Any]:
    """One call: the proposed ``--set`` edits with their records, the gated prose, the refused
    fields and a valued preview."""
    base = dcf.latest(store, ticker)
    if base is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    if detail["engine"] != "fcff":
        raise dcf.DcfError(f"{ticker}: the assumption pass covers FCFF runs only")
    inputs = cast(dict[str, Any], detail["inputs"])
    names = dcf.segments(inputs)
    asked = prompt(ticker, context(store, ticker, inputs, on=on), names)
    try:
        outcome: llm.Completion | llm.LLMError = complete(asked)
    except llm.LLMError as error:
        outcome = error
    llm.record(store, outcome, ticker=ticker, purpose=PURPOSE, prompt=asked)
    if isinstance(outcome, llm.LLMError):
        raise dcf.DcfError(f"assumption pass failed: {outcome.reason}")
    got = _parse(outcome.text)
    wanted: dict[str, tuple[object, tuple[float, float]]] = {}
    segs = cast(dict[str, dict[str, object]], got.get("segments") or {})
    for s in names:
        for field, part in (("near_term_growth", "near"), ("terminal_growth", "term")):
            wanted[f"seg:{s}:{part}"] = ((segs.get(s) or {}).get(field), BOUNDS[part])
    wanted["near_op_margin"] = (got.get("near_term_op_margin"), BOUNDS["near_op_margin"])
    for key in ("terminal_op_margin", "tax_rate", "terminal_capex_da", "exit_multiple"):
        wanted[key] = (got.get(key), BOUNDS[key])
    wanted["terminal_growth_g"] = (got.get("terminal_growth_g"), BOUNDS["terminal_growth_g"])
    changes: dict[str, str] = {}
    refused: dict[str, object] = {}
    for key, (value, bound) in wanted.items():
        number = _num(value, bound)
        if number is None:
            refused[key] = value
            continue
        if key in _MARGINS and inputs.get("margin_basis") == "gaap":
            number = _moved({**inputs, key: number}, -1)[key]
        changes[key] = repr(number)
    year1 = float(detail["outputs"]["rows"][0]["revenue"])
    capex = _num(got.get("capex_pct_revenue"), BOUNDS["capex_pct_revenue"])
    if capex is None:
        refused["capex_pct_revenue"] = got.get("capex_pct_revenue")
    else:
        changes["capex_y1_m"] = repr(capex * year1)
    for key, field, allowed in (
        ("terminal_method", "terminal_method", METHODS),
        ("terminal_basis", "exit_basis", BASES),
    ):
        if got.get(field) in allowed:
            changes[key] = str(got[field])
        else:
            refused[key] = got.get(field)
    changes = {k: v for k, v in changes.items() if str(inputs.get(k)) != v}
    checks: dict[str, Any] = {}
    try:
        preview = cast(dict[str, Any], dcf.edit(store, ticker, changes, on=on, preview=True))
        valued: dict[str, Any] = {k: v["value_per_share"] for k, v in preview["scenarios"].items()
                                  if isinstance(v, dict)}  # fmt: skip
        checks = cast(dict[str, Any], preview["source"])
    except dcf.DcfError as error:
        valued = {"error": str(error)}
    method = str(changes.get("terminal_method", inputs.get("terminal_method")))
    why, issues = _records(store, got, names, method)
    issues += _sbc_issues(store, ticker, got, float(inputs.get("near_sbc_pct", 0.0)), on)
    issues += _gaap_issues(store, ticker, inputs, on)
    shown, withheld, prose_issues = _prose(store, got)
    return {
        "from_run": f"[s:{base['id']}]",
        "changes": changes,
        "why": why,
        "refused": refused,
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
    texts = [str(v) for k, v in prose.items() if k in PROSE] + [
        str(r[n]) for r in why.values() for n in RECORD_TEXT if n in r
    ]
    if any(_gate(store, text) for text in texts):
        raise dcf.DcfError(f"{ticker}: a released text no longer passes the gate")
    note = {k: proposal.get(k) for k in ("why", "prose", "withheld", "model", "prompt_sha256")}
    note |= {"kept_for_owner": kept} if kept else {}
    return cast(
        sqlite3.Row,
        dcf.edit(store, ticker, changes, on=on, note={"assumption_pass": note}),
    )
