"""``kernel research``: one gated research memo on a company from its own SEC reports.

The evidence is the issuer's latest annual report and any later quarterly filing, as passages by
section (``filings`` routes each form's business, risk factors and MD&A), its admitted annual
and quarterly facts, the segment economics and margin bridge calculated from them, and its dated
valuation rows. Each calculated figure is a stored ``calc:`` fact with its own cite: the gate
refuses a percentage that cites only the amounts behind it. One membership call writes the memo;
``artifacts.save`` gates it (one revision); the valuation section is code-written, as in readouts.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from kernel import (
    acquire,
    artifacts,
    calc,
    dcf,
    drivers,
    extract,
    facts,
    filings,
    issuers,
    loop,
    market,
    segments,
    thesis,
    valuation,
)
from kernel.store import KernelStore

KIND = "research_memo"
# 10: non-GAAP guidance says so in the Drivers and owner DCF tables;
# 9: valuation before sections and full driver:* forecast bridge; 8: the currency of every figure,
# peers by name, an old DCF flagged, how products are priced and funded, owner return; 7: the
# owner's DCF assumptions, marked estimates; 6: sections by filing regime, the case verdict;
# 5: segment economics, margin bridge, breaks
PROMPT_VERSION = "kernel-research@10"
YEARS, QUARTERS, CALL_TURNS = 5, 8, 20
Writer = Callable[[str, str], str]  # (prompt, ticker) -> Markdown
Period = tuple[str, str]  # (period end, period type)
Lines = dict[str, facts.ResolvedFact]  # member name -> its figure

REVENUE, GROSS, OPERATING = "fin:revenue", "fin:gross_profit", "fin:operating_income"
RND, SBC = "fin:research_and_development", "fin:stock_based_compensation"
SGA = ("fin:sga", "fin:selling_general_and_administrative")
OCF, CAPEX = "fin:net_cash_from_operating", "fin:capital_expenditure"
CASH_LINES = (OCF, CAPEX, "fin:acquisitions_net")
SEGMENT_MARGINS = {
    "gross_margin_pct": "segment:gross_profit",
    "operating_margin_pct": segments.OPERATING,
}
# The names rows stored before ``segments.TOTAL_MEMBERS`` give the total of all segments.
CONTAINERS = frozenset(segments.label(member) for member in segments.TOTAL_MEMBERS)
RATIOS = {
    "gross_margin_pct": "gross_margin@1",
    "research_and_development_pct": f"ratio@1:{RND}/{REVENUE}",
    "sga_pct": f"ratio@1:{SGA[0]}/{REVENUE}",
    "other_opex_pct": "other_opex_pct_revenue@1",
    "operating_margin_pct": "operating_margin@1",
    "sbc_pct": "sbc_pct_revenue@1",
}
CASH_RATIOS = {
    "headline_fcf_margin_pct": "headline_fcf_margin@1",
    "post_sbc_fcf_margin_pct": "post_sbc_fcf_margin@1",
}
CASH = {"headline_fcf": "headline_fcf@1", "post_sbc_fcf": "post_sbc_fcf@1"}
# A lender's profitability line -> the KPI names its figures are stored under.
LENDER_KPIS = {
    "risk_adjusted_nim": ("risk_adjusted_nim", "nimal"),
    "npl_15_90d": ("npl_15_90", "npl_15_90d"),
    "npl_90d": ("npl_90", "npl_90d"),
    "roe": ("roe", "roe_annualized_consolidated"),
    "car": ("capital_adequacy_ratio",),
}
CREDIT_LINES = ("risk_adjusted_nim", "npl_15_90d", "npl_90d")  # any of them marks a lender
# Stored figures only the calculated blocks may show: a break recorded later withholds one
# there, and the stored fact stays admitted.
BLOCK_ROWS = (
    "calc:yoy:segment:",
    "calc:ratio:segment:",
    "calc:headline_fcf",
    "calc:post_sbc_fcf",
    "calc:other_opex_pct_revenue",
    "calc:change_bps_2y:",
    "calc:change_bps:calc:",
)


def _formula(
    inputs: tuple[str, ...], display: str, combine: Callable[[list[float]], float]
) -> calc.Formula:
    """One period's ``combine`` of the inputs, as a percent of revenue when that comes last."""

    def compute(
        series: Sequence[calc.Series], period_end: str, period_type: str | None
    ) -> tuple[float, calc.Inputs] | str:
        used: calc.Inputs = []
        for metric, level in zip(inputs, series, strict=True):
            fact = level.get((period_end, period_type))
            if fact is None or fact.value is None:
                return f"no_{metric.removeprefix('fin:')}"
            used.append((metric.removeprefix("fin:"), fact))
        values = [float(fact.value or 0.0) for _, fact in used]
        if inputs[-1] != REVENUE:
            return combine(values), used
        if values[-1] <= 0:
            return "nonpositive_denominator"
        return combine(values) / values[-1] * 100.0, used

    return calc.Formula(
        inputs, "percent" if inputs[-1] == REVENUE else calc.CURRENCY, display, compute
    )


def _two_year_bps(
    series: Sequence[calc.Series], period_end: str, period_type: str | None
) -> tuple[float, calc.Inputs] | str:
    ends = [end for end, kind in series[0] if kind == period_type]
    back = facts.nearest_end(ends, facts.months_back(period_end, 24))
    now, then = (series[0].get((end or "", period_type)) for end in (period_end, back))
    if now is None or now.value is None or then is None or then.value is None:
        return "no_two_years_ago_value"
    return (now.value - then.value) * 100.0, [("value", now), ("two_years_ago", then)]


# The bridge's own formulas join the registry, so ``calc.derive`` stores and cites them.
_FCF, _AFTER_SBC = "operating cash flow - |capital expenditure|", " - stock-based compensation"
calc.FORMULAS.update(
    {
        "headline_fcf@1": _formula((OCF, CAPEX), _FCF, lambda v: v[0] - abs(v[1])),
        "headline_fcf_margin@1": _formula(
            (OCF, CAPEX, REVENUE), f"({_FCF}) / revenue x 100", lambda v: v[0] - abs(v[1])
        ),
        "post_sbc_fcf@1": _formula(
            (OCF, CAPEX, SBC), _FCF + _AFTER_SBC, lambda v: v[0] - abs(v[1]) - v[2]
        ),
        "post_sbc_fcf_margin@1": _formula(
            (OCF, CAPEX, SBC, REVENUE),
            f"({_FCF}{_AFTER_SBC}) / revenue x 100",
            lambda v: v[0] - abs(v[1]) - v[2],
        ),
        "other_opex_pct_revenue@1": _formula(
            (GROSS, RND, OPERATING, REVENUE),
            "(gross profit - R&D - operating income) / revenue x 100: all other operating expense",
            lambda v: v[0] - v[1] - v[2],
        ),
    }
)
calc.FORMULAS.update(
    {
        f"change_bps_2y@1:{calc.metric_key(ratio)}": calc.Formula(
            (calc.metric_key(ratio),),
            "bps",
            "(value - value two years earlier) x 100",
            _two_year_bps,
        )
        for ratio in (*RATIOS.values(), *CASH_RATIOS.values(), f"ratio@1:{SGA[1]}/{REVENUE}")
    }
)


@dataclass
class Memo:
    ticker: str
    status: str  # saved | reused | refused | no_source
    artifact_id: int | None = None
    period_end: str | None = None
    acquired: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    failures: list[dict[str, str]] = field(default_factory=list[dict[str, str]])


def acquire_sources(store: KernelStore, ticker: str, today: dt.date) -> list[dict[str, Any]]:
    """The latest SEC reports and companyfacts, extracted; prices and consensus synced."""
    got = acquire.sec_reports(store, ticker=ticker, today=today)
    got.append(acquire.sec_sync(store, ticker=ticker, period_end=today.isoformat()))
    out = [
        asdict(a) | {"extract": a.document_id and extract.document(store, a.document_id).status}
        for a in got
    ]
    synced = market.sync(store, ticker, market.Yahoo(), today=today)
    return [*out, {"market": synced.status, "reasons": synced.reasons}]


def _cell(fact: facts.ResolvedFact) -> dict[str, Any]:
    return {"cite": fact.cite, "value": fact.value, "unit": fact.unit}


def _calculated(
    store: KernelStore, ticker: str, formula_id: str, period: Period
) -> dict[str, Any] | str:
    """A stored calculation as a cited cell, or why there is none."""
    got = calc.derive(store, ticker, formula_id, *period)
    if isinstance(got, calc.Failure):
        return got.reason
    return {"cite": f"[f:{got[0]}]", "value": round(got[1].value, 4), "unit": got[1].unit}


def _ratio(top: str, bottom: str) -> str:
    """The ``ratio@1`` formula id of two series, registered whole: a member name may hold the
    ``/`` that the parametric form splits its inputs on."""
    formula_id = f"ratio@1:{top}/{bottom}"
    compute = calc.FORMULAS["operating_margin@1"].compute
    calc.FORMULAS.setdefault(
        formula_id, calc.Formula((top, bottom), "percent", f"{top} / {bottom} x 100", compute)
    )
    return formula_id


def _segment(fact: facts.ResolvedFact) -> tuple[str, str] | None:
    """(axis, member) of a plain segment, product or area line. None for the total of all
    segments, a member within one segment (its parent holds it) and a one-off item."""
    dims: dict[str, Any] = json.loads(fact.dims)
    if dims.get("segment") in CONTAINERS:
        del dims["segment"]
    if len(dims) != 1:
        return None
    axis, name = next(iter(dims.items()))
    one_off = axis == "product" and segments.is_one_off_member(str(name))
    return None if one_off or name in CONTAINERS else (str(axis), str(name))


def _segment_figures(
    store: KernelStore, ticker: str
) -> tuple[list[facts.ResolvedFact], list[facts.ResolvedFact]]:
    """The stored segment figures, and the derived quarters ``segments.history`` withholds: an
    input was rejected, restated or regrouped since, and ``facts.get`` still gives the old one."""
    shown = {
        cell.cite
        for table in segments.history(store, ticker)
        for _, cells in table.rows
        for cell in cells
        if cell.value is not None
    }
    usable: list[facts.ResolvedFact] = []
    withheld: list[facts.ResolvedFact] = []
    for fact in facts.get(store, ticker, [segments.REVENUE, *SEGMENT_MARGINS.values()]).facts:
        stale = fact.formula_id == segments.DERIVE_FORMULA and fact.cite not in shown
        if fact.value is not None:
            (withheld if stale else usable).append(fact)
    return usable, withheld


def _axes(ticker: str, found: Sequence[facts.ResolvedFact]) -> dict[str, dict[Period, Lines]]:
    """The revenue lines of each year and single period, by axis."""
    axes: dict[str, dict[Period, Lines]] = {}
    for fact in sorted(found, key=lambda f: len(f.dims)):  # a plain line before one in a total
        member, kind = _segment(fact), fact.period_type or ""
        if member is None or fact.metric_key != segments.REVENUE:
            continue
        if kind == "FY" or issuers.single_period(ticker, kind, REVENUE):
            lines = axes.setdefault(member[0], {}).setdefault((fact.period_end, kind), {})
            lines.setdefault(member[1], fact)
    return axes


def _latest_filing(store: KernelStore, lines: Lines) -> tuple[Lines, list[str]]:
    """The lines the newest filing presents, and the names of the others: one only an older
    filing named may sit in others now. The filing presents a line whichever figure won, so an
    owner's pick or rejection does not take the line out."""
    names = {
        fact_id: name
        for name, f in lines.items()
        for fact_id in (f.fact_id, *(a.fact_id for a in f.alternates), *f.rejected)
    }
    filed = {
        int(r["id"]): (str(r["doc_filed_at"] or r["doc_fetched_at"] or ""), int(r["document_id"]))
        for r in store.resolution_rows(sorted(names))
        if r["document_id"] is not None
    }
    if len(set(filed.values())) < 2:
        return lines, []
    newest = max(filed.values())
    given = {names[fact_id] for fact_id, filing in filed.items() if filing == newest}
    return {n: f for n, f in lines.items() if n in given}, sorted(lines.keys() - given)


def segment_economics(store: KernelStore, ticker: str) -> dict[str, Any]:
    """Each segment, product and area line of the latest period on its axis: amount, share of
    revenue, year-over-year growth (none across a break) and margin when stored.
    ``undisclosed`` names every split, line and figure left out."""
    usable, stale = _segment_figures(store, ticker)
    axes, withheld = _axes(ticker, usable), _axes(ticker, stale)
    held = {(f.metric_key, f.dims, f.period_end, f.period_type) for f in usable}
    ends = [e for (e, _), f in calc.series(store, ticker, REVENUE).items() if f.value is not None]
    newest = max([*ends, *(e for periods in axes.values() for e, _ in periods)], default="")
    break_axis = {
        f.cite: json.loads(f.dims).get("axis")
        for f in facts.get(store, ticker, [segments.BREAK]).facts
    }
    rows: list[dict[str, Any]] = []
    undisclosed: list[str] = [] if axes or withheld else ["segment revenue: not stored"]
    for axis in (a for a in segments.AXIS_ORDER if a in axes or a in withheld):
        periods = axes.get(axis, {})
        end = max((e for e, _ in periods), default="")
        for (e, k), lines in sorted(withheld.get(axis, {}).items()):
            names = sorted(lines.keys() - periods.get((e, k), {}).keys())
            if names and (e >= end or facts.same_quarter(e, facts.months_back(end, 12))):
                undisclosed.append(
                    f"{axis} split for {k} {e}: withheld for {', '.join(names)}; the derived "
                    "quarter no longer holds (an input was rejected, restated or regrouped)"
                )
        if not end:
            continue
        year_back = facts.months_back(newest, 12)
        if end < year_back and not facts.same_quarter(end, year_back):
            undisclosed.append(
                f"{axis} split: last stored for {end}, more than a year before the latest figures "
                f"({newest}); left out as not current"
            )
            continue
        at_end = {k: _latest_filing(store, lines) for (e, k), lines in periods.items() if e == end}
        kind = max(at_end, key=lambda k: k != "FY")
        if "FY" in at_end and (short := sorted(at_end["FY"][0].keys() - at_end[kind][0].keys())):
            undisclosed.append(
                f"{axis} split for {kind} {end}: unavailable for {', '.join(short)}; the full-year "
                "lines are given"
            )
            kind = "FY"
        period, (lines, older) = (end, kind), at_end[kind]
        if older:
            undisclosed.append(
                f"{axis} lines for {kind} {end}: {', '.join(older)} left out; the newest filing "
                "for the period does not give them"
            )
        prior = facts.nearest_end([e for e, k in periods if k == kind], facts.months_back(end, 12))
        broken = [
            b
            for b in segments.breaks_overlapping(
                store, ticker, metrics={segments.REVENUE, REVENUE}, start=prior or end, end=end
            )
            if break_axis.get(b["cite"]) in (None, axis)
        ]
        absent: dict[str, list[str]] = {}
        shown: list[dict[str, Any]] = []
        for name, fact in sorted(lines.items(), key=lambda kv: -(kv[1].value or 0.0)):
            named = json.loads(fact.dims)
            dims = ";".join(f"{k}={v}" for k, v in named.items())
            readable = dims.count(";") == len(named) - 1  # ``calc.member`` splits a name at ";"
            own = f"{segments.REVENUE}[{dims}]"
            row = {"axis": axis, "name": name, "period_end": end, "period_type": kind}
            row |= _cell(fact) | {"share_pct": None, "yoy_pct": None}
            wanted = {"share_pct": (_ratio(own, REVENUE), True)}  # formula, its input is usable
            if broken:
                row["yoy_note"] = f"not comparable: {segments.format_break_warning(broken)}"
            else:
                then = (segments.REVENUE, fact.dims, prior, kind)
                wanted["yoy_pct"] = (f"yoy@1:{own}", then in held)
            for key, metric in SEGMENT_MARGINS.items():
                known = (metric, fact.dims, end, kind) in held
                wanted[key] = (_ratio(f"{metric}[{dims}]", own), known)
            for key, (formula_id, known) in wanted.items():
                got = _calculated(store, ticker, formula_id, period) if known and readable else ""
                if isinstance(got, str):
                    absent.setdefault(key, []).append(name)
                else:
                    row |= {key: got["value"], key.replace("_pct", "_cite"): got["cite"]}
            shown.append(row)
        if sum(row["share_pct"] or 0.0 for row in shown) > 100.0 * (1.0 + segments.TOLERANCE):
            for row in shown:  # a subtotal beside its parts, or sales between segments
                row["share_note"] = (
                    f"the {axis} lines overlap: together they exceed total revenue; never add them"
                )
        rows += shown
        undisclosed += [
            f"{axis} {key}: none for {', '.join(names)} ({kind} {end}); unavailable, not zero"
            for key, names in absent.items()
        ]
    return {"segments": rows, "undisclosed": undisclosed}


def _lender_lines(store: KernelStore, ticker: str) -> dict[str, dict[str, Any]]:
    """The latest and year-earlier figure of each ``LENDER_KPIS`` line on file."""
    out: dict[str, dict[str, Any]] = {}
    for name, suffixes in LENDER_KPIS.items():
        levels = {
            key: {
                (end, kind or ""): fact
                for (end, kind), fact in calc.series(store, ticker, key).items()
                if fact.value is not None and issuers.single_period(ticker, kind)
            }
            for key in (f"kpi:{ticker}:{suffix}" for suffix in suffixes)
        }
        key = max(levels, key=lambda k: max(levels[k], default=("", "")))  # the one kept current
        level = levels[key]
        if not level:
            continue
        end, kind = latest = max(level)
        prior = facts.nearest_end([e for e, k in level if k == kind], facts.months_back(end, 12))
        out[name] = {"metric": level[latest].metric_label, "period_end": end, "period_type": kind}
        out[name] |= _cell(level[latest])
        if prior is not None:
            out[name]["year_ago"] = {"period_end": prior} | _cell(level[(prior, kind)])
            if level[latest].unit == level[(prior, kind)].unit == "percent":
                change = _calculated(store, ticker, f"change_bps@1:{key}", latest)
                if not isinstance(change, str):
                    out[name]["delta_bps"] = change
    return out


def margin_bridge(store: KernelStore, ticker: str) -> dict[str, Any]:
    """What moved the operating margin over up to three fiscal years and over the year to the
    latest quarter: each line as a percent of revenue, its change in basis points, and free
    cash flow before and after stock pay. A lender gets its credit lines, and no free cash
    flow. ``gaps`` names every absent line."""
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    stored = set(store.issuer_metric_keys(issuer_id))
    credit = _lender_lines(store, ticker)
    lender = (  # the rule that refuses an FCFF model: named issuer, DCF engine or stored sector
        dcf._is_credit_issuer(store, ticker)  # pyright: ignore[reportPrivateUsage]
        or any(name in credit for name in CREDIT_LINES)
    )
    sga = next((key for key in SGA if key in stored), SGA[0])
    ratios = RATIOS | {"sga_pct": f"ratio@1:{sga}/{REVENUE}"} | ({} if lender else CASH_RATIOS)
    metrics = (REVENUE, GROSS, RND, sga, OPERATING, SBC, *(() if lender else CASH_LINES))
    held = {metric: calc.series(store, ticker, metric) for metric in metrics}
    dated = sorted((end, kind or "") for (end, kind), f in held[REVENUE].items() if f.value)
    years = [p for p in dated if p[1] == "FY"][-3:]
    latest = [p for p in dated if issuers.single_period(ticker, p[1], REVENUE)][-1:]
    if latest:
        end, kind = latest[0]
        prior = facts.nearest_end([e for e, k in dated if k == kind], facts.months_back(end, 12))
        latest = [(prior, kind), *latest] if prior else latest
    out: dict[str, Any] = {}
    gaps: list[str] = []
    absent: dict[str, list[str]] = {}  # a reported line -> the shown periods without it
    for view, periods in (("annual", years), ("latest_quarter", latest)):
        if not periods:
            gaps.append(f"{view}: no revenue stored")
            continue
        shown: list[dict[str, Any]] = []
        for period in periods:
            when = f"{period[1]} {period[0]}"
            reported = {m: f for m in metrics if (f := held[m].get(period)) and f.value is not None}
            for metric in (m for m in metrics if m not in reported):
                absent.setdefault(metric.removeprefix("fin:"), []).append(when)
            row: dict[str, Any] = {"period_end": period[0], "period_type": period[1]}
            row["currency"] = calc.basis_currency(store, held[REVENUE][period].fact_id)
            row["reported"] = {m.removeprefix("fin:"): _cell(f) for m, f in reported.items()}
            for block, formulas in (("pct_of_revenue", ratios), ("cash", {} if lender else CASH)):
                cells = {n: _calculated(store, ticker, f, period) for n, f in formulas.items()}
                row[block] = {n: c for n, c in cells.items() if not isinstance(c, str)}
                gaps += [  # an absent input is named in ``absent``, any other reason here
                    f"{n}: unavailable for {when} ({c})"
                    for n, c in cells.items()
                    if isinstance(c, str) and not c.startswith("no_")
                ]
            shown.append(row)
        out[view] = {"periods": shown}
        if len(periods) < 2:
            gaps.append(f"{view}: no earlier period to compare with")
            continue
        first, last = shown[0]["pct_of_revenue"], shown[-1]["pct_of_revenue"]
        family = "change_bps_2y@1" if len(periods) == 3 else "change_bps@1"
        changes: dict[str, Any] = {}
        for name in (n for n in ratios if n in first and n in last):
            got = _calculated(
                store, ticker, f"{family}:{calc.metric_key(ratios[name])}", periods[-1]
            )
            if isinstance(got, str):
                gaps.append(f"{name}: no {view} change ({got})")
            else:
                changes[name] = got
        out[view] |= {"from": periods[0][0], "to": periods[-1][0], "delta_bps": changes}
        broken = [
            b
            for b in segments.breaks_overlapping(
                store, ticker, metrics=metrics, start=periods[0][0], end=periods[-1][0]
            )
            if b["type"] == segments.BASIS_BREAK
        ]
        if broken:
            out[view]["break_note"] = segments.format_break_warning(broken)
    if not any(key.startswith("fin:") and "marketing" in key for key in stored):
        gaps.append("sales and marketing vs general and administrative: no separate lines stored")
    if lender:
        out["lender"] = credit
        gaps.append(
            "fcf_not_applicable_lender: a credit or financial business runs loans, deposits or "
            "client money through operating cash flow, so no free cash flow is calculated"
        )
        absent |= {name: ["any quarter"] for name in LENDER_KPIS if name not in credit}
    gaps += [
        f"{name}: not stored for {', '.join(when)}; unavailable, not zero"
        for name, when in absent.items()
    ]
    return out | {"gaps": gaps}


def _case(store: KernelStore, ticker: str, issuer_id: int, period_end: str) -> list[dict[str, Any]]:
    """The case verdicts the gate holds the memo to (``artifacts.save`` reads the same rows)."""
    verdicts, unported = artifacts.stored_verdicts(store, issuer_id, period_end, thesis.get(ticker))
    return [
        {"cite": f"[t:{key}]", "period_end": period_end, "case": status}
        | ({"note": "the soft rules were not judged"} if key in unported else {})
        for key, status in sorted(verdicts.items())
        if key.removesuffix(thesis.EX_ITEMS_BASIS) == thesis.CASE
    ]


def _owner_dcf(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any] | None:
    """What the owner's DCF assumes, as the code-written drivers section will show it, and
    whether a quarter has ended since it was set."""
    model = drivers.owner_model(store, ticker, today.isoformat())
    if model is None:
        return None
    ends = [
        end
        for end, kind in calc.series(store, ticker, REVENUE)
        if issuers.single_period(ticker, kind, REVENUE) and end <= today.isoformat()
    ]
    stated = {
        "wacc": model.wacc,
        "cost_of_equity": model.cost_of_equity,
        "exit_multiple": model.exit_multiple,
        "implied_perpetual_growth": model.implied_growth,
    }
    return {
        "cite": model.cite,
        "lane": drivers.OWNER,
        "set_on": model.set_on,
        "stale_vs_latest_quarter": model.set_on < max(ends, default=""),
        "last_year": model.last_year,
        **{name: value for name, value in stated.items() if value},
        "assumptions": [
            {"driver": label}
            | ({"near_term": near} if near else {})
            | ({"in_last_year": term} if term else {})
            for label, near, term, _ in model.paths
        ],
        "fair_value_per_share": model.values,
    }


def evidence(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any]:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    routed = filings.route_research(store, issuer_id)
    out: dict[str, Any] = {"ticker": ticker, "as_of": today.isoformat()}
    # The calculated blocks come first: a judge that sees only the head of the prompt sees them,
    # and ``financials`` leaves out the calculated rows they own.
    if breaks := segments.breaks_overlapping(store, ticker, end=today.isoformat()):
        out["accounting_breaks"] = breaks
    economics, bridge = segment_economics(store, ticker), margin_bridge(store, ticker)
    given, lender = json.dumps([economics, bridge]), "lender" in bridge
    out |= {"segment_economics": economics, "margin_bridge": bridge}
    if owner_dcf := _owner_dcf(store, ticker, today):
        out["owner_dcf_drivers"] = owner_dcf
    v = valuation.compute(store, ticker, today)
    if lender and v.rows.pop("fcf_yield", None) is not None:  # its own test misses the sector
        v.gaps.append("FCF yield: not_meaningful_for_a_lender")
    out["valuation"] = v.evidence()
    out["valuation_gaps"] = v.gaps
    if routed.period_end and (case := _case(store, ticker, issuer_id, routed.period_end)):
        out["thesis_checks"] = case
    out |= {"sources": routed.sources, "sections": routed.sections}
    if routed.gaps:
        out["source_gaps"] = routed.gaps
    found = [
        f
        for f in facts.get(store, ticker, store.issuer_metric_keys(issuer_id)).facts
        if not f.metric_key.startswith("calc:")
        or not (
            f.metric_key.startswith(BLOCK_ROWS)
            or f.cite in given
            or (lender and ("fcf" in f.metric_key or "free_cash_flow" in f.metric_key))
        )
    ]
    ends = {
        prefix: sorted({f.period_end for f in found if (f.period_type or "").startswith(prefix)})[
            -n:
        ]
        for prefix, n in (("FY", YEARS), ("Q", QUARTERS))
    }
    given_facts = [
        f
        for f in found
        if f.dims == "{}"
        and f.value is not None
        and f.period_end in ends["FY" if (f.period_type or "").startswith("FY") else "Q"]
    ]
    currencies = calc.basis_currencies(store, [f.fact_id for f in given_facts])
    out["financials"] = [
        {
            "cite": f.cite,
            "metric": f.metric_label or f.metric_key,
            "period_end": f.period_end,
            "period_type": f.period_type,
            "value": f.value,
            "unit": f.unit,
            "currency": currencies.get(f.fact_id),
            "basis": f.basis,
        }
        for f in given_facts
    ]
    calls = sorted(
        store.documents(issuer_id=issuer_id, kinds=["ir_transcript", "earnings_call_transcript"]),
        key=lambda d: (str(d["period_end"] or ""), int(d["id"])),
        reverse=True,
    )
    qa: list[dict[str, Any]] = []
    for doc in calls[:2]:
        turns = sorted(
            (r for r in store.passages(document_id=int(doc["id"])) if r["speaker"]),
            key=lambda r: int(r["id"]),
        )
        for row in turns[-CALL_TURNS:]:  # Q&A sits at the tail of an earnings call
            qa.append(
                {
                    "cite": f"[p:{row['id']}]",
                    "period_end": doc["period_end"],
                    "speaker": row["speaker"],
                    "text": row["text"],
                }
            )
    if qa:
        out["call_qa"] = qa
    return out


def prompt(bundle: dict[str, Any]) -> str:
    return (
        f"<skill>\n{loop.skill('research')}\n</skill>\n\n<evidence>\n"
        f"{json.dumps(bundle, indent=1, default=str)}\n</evidence>\n\nReturn only the memo in Markdown."
    )


REVISIONS = 2


def last_attempt(attempt: int, failures: Sequence[artifacts.GateFailure]) -> bool:
    """Whether a refused memo gets no more revisions: one, and a second when a figure still has
    the wrong currency beside it. After that the label is corrected in code, so a finished memo
    is not lost to a label."""
    mislabelled = any(f.reason == artifacts.CURRENCY_MISMATCH for f in failures)
    return attempt == REVISIONS or (attempt == 1 and not mislabelled)


def write(
    store: KernelStore, ticker: str, writer: Writer, *, today: dt.date, model: str | None
) -> Memo:
    ticker = ticker.upper()
    bundle = evidence(store, ticker, today)
    if not bundle["sections"]:
        return Memo(ticker, "no_source")
    period_end = str(max(s["period_end"] for s in bundle["sources"]))[:10]
    key = artifacts.input_hash([PROMPT_VERSION, json.dumps(bundle, sort_keys=True, default=str)])
    issuer_id = int(store.issuer_id(ticker) or 0)
    same = store.artifact(kind=KIND, issuer_id=issuer_id, period_end=period_end, input_sha256=key)
    if same is not None:  # unchanged evidence (it is dated today): no new call
        return Memo(ticker, "reused", int(same["id"]), period_end)
    asked = prompt(bundle)
    priced = valuation.section(store, ticker, period_end, today)
    # Today's DCF, as in the evidence, even when a later quarter than the newest report is on file.
    body = loop.assembled(store, ticker, period_end, writer(asked, ticker), priced, as_of=today)
    result = artifacts.SaveResult(saved=False)
    for attempt in range(REVISIONS + 1):
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=thesis.get(ticker),
            relabel=attempt == REVISIONS,
        )
        if result.saved:
            status = "reused" if result.reused else "saved"
            return Memo(ticker, status, result.artifact_id, period_end)
        if last_attempt(attempt, result.failures):
            break
        revised = writer(loop.revision(body, result.failures, asked, store=store), ticker)
        body = loop.assembled(store, ticker, period_end, revised, priced, as_of=today)
    return Memo(
        ticker, "refused", None, period_end, failures=[asdict(f) for f in result.failures][:20]
    )
