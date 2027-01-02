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
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, cast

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
# 13: claim-first voice, call Q&A ordering, prose/absence checks;
# 12: company announcements after the latest quarter; 11: fact tokens; 10: non-GAAP guidance says so in the Drivers and owner DCF tables;
# 9: valuation before sections and full driver:* forecast bridge; 8: the currency of every figure,
# peers by name, an old DCF flagged, how products are priced and funded, owner return; 7: the
# owner's DCF assumptions, marked estimates; 6: sections by filing regime, the case verdict;
# 5: segment economics, margin bridge, breaks
PROMPT_VERSION = "kernel-research@13"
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
    "risk_adjusted_nim": (
        "risk_adjusted_nim",
        "risk_adjusted_nim_nim_minus_cost_of_risk",
        "nimal",
        "nimal_net_interest_margin_after_losses",
    ),
    "npl_15_90d": ("credit_portfolio_15_90_day_npl", "npl_15_90", "npl_15_90d"),
    "npl_90d": ("credit_portfolio_90_day_npl", "npl_90", "npl_90d"),
    "roe": ("roe", "roe_annualized_consolidated"),
    "car": ("capital_adequacy_ratio", "capital_adequacy_ratio_cet1_basel_iii_total"),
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


def _working_dcf_scenarios(
    store: KernelStore, ticker: str, today: dt.date
) -> dict[str, Any] | None:
    """Read-only operating scenario paths from the latest working (not-yet-cleared) DCF.

    Exposed without ``[s:ID]`` cites or approved fair value so ``research_memo`` can keep
    bull/base/bear operating trajectories coherent with the model (preventing ``X2`` drift)
    while preserving ``C1`` (never citing an ungraded/not-cleared DCF as an approved valuation).
    """
    row = dcf.latest(store, ticker, today.isoformat())
    if row is None:
        return None
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    engine = str(detail.get("engine") or "")
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    out: dict[str, Any] = {
        "status": "unapproved_working_model_do_not_cite_as_approved_fv",
        "engine": engine,
        "as_of": str(row["observed_on"] or "")[:10],
        "note": (
            "Working (not-yet-cleared) DCF operating paths for scenario direction and consistency "
            "only. Do NOT quote these uncited numeric lever values directly in prose (mark any "
            "scenario numbers of your own with [e:scenario@<period>]), and do NOT quote a DCF "
            "fair value or cite any DCF snapshot. Align bull/base/bear operating trajectories with "
            "these directions or explicitly state why your memo diverges."
        ),
    }
    if engine.startswith("driver:"):
        scenarios: dict[str, dict[str, dict[str, Any]]] = {}
        for case in ("bear", "base", "bull"):
            prefix = f"{case}:"
            grouped: dict[str, dict[str, Any]] = {}
            for k, v in sorted(inputs.items()):
                if not k.startswith(prefix) or not isinstance(v, (int, float)):
                    continue
                parts = k.split(":")
                if len(parts) == 3 and parts[2] in ("y1", "y3", "y5", "y10"):
                    grouped.setdefault(parts[1], {})[parts[2]] = round(float(v), 4)
            if grouped:
                scenarios[case] = grouped
        if scenarios:
            out["lever_paths"] = scenarios
    else:
        key_inputs: dict[str, Any] = {
            k: round(float(v), 4)
            for k, v in sorted(inputs.items())
            if isinstance(v, (int, float))
            and not isinstance(v, bool)
            and (
                k.startswith("seg:")
                or k
                in (
                    "near_op_margin",
                    "terminal_op_margin",
                    "near_sbc_pct",
                    "terminal_sbc_pct",
                    "capex_y1_m",
                    "da_ratio",
                )
            )
        }
        raw_mb = inputs.get("margin_basis")
        key_inputs["margin_basis"] = (
            str(raw_mb).strip() if isinstance(raw_mb, str) and raw_mb.strip() else "ex_sbc"
        )
        if key_inputs:
            out["key_inputs"] = key_inputs
            out["note"] = (
                str(out["note"])
                + " Check key_inputs.margin_basis (ex_sbc vs gaap) and near_sbc_pct/terminal_sbc_pct "
                "before comparing DCF operating margins to GAAP reported margins."
            )
    return out if ("lever_paths" in out or "key_inputs" in out) else None


def _safe_fold_token(text: str, rendered: str, fid: int) -> str:
    """Replace exact ``rendered`` spans with ``{f:<fid>}`` only when boundaries are not warped."""
    out: list[str] = []
    pos = 0
    step = len(rendered)
    token = f"{{f:{fid}}}"
    while (idx := text.find(rendered, pos)) != -1:
        end = idx + step
        out.append(text[pos:idx])
        if artifacts.token_warped(text[:idx], text[end:]):
            out.append(rendered)
        else:
            out.append(token)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _latest_readout_notes(
    store: KernelStore,
    issuer_id: int,
    today: dt.date,
    allowed_pids: Collection[int] | None = None,
) -> tuple[dict[str, Any] | None, list[int]]:
    """Carry forward the newest post-earnings readout on or before ``today`` without dropping
    paragraphs whose verified facts were outside ``research.evidence()``'s default window.

    Returns ``(notes_dict, carried_fact_ids)``. Exact code-rendered ``amount_text [f:id]`` strings
    are folded back to ``{f:id}`` so recited verified figures skip regex matching; any fact
    superseded by a different value since the readout was written is flagged with its replacement
    ID, and both valid carried IDs and replacement IDs are returned for inclusion in evidence.
    """
    cutoff = today.isoformat()
    eligible: list[Any] = []
    for row in store.artifacts_for(issuer_id, "post_earnings_readout"):
        if (
            str(row["created_at"] or "")[:10] <= cutoff
            and (art := store.artifact_by_id(int(row["id"]))) is not None
            and art["body_md"]
        ):
            eligible.append(art)
    if not eligible:
        return None, []
    art = max(eligible, key=lambda r: (str(r["period_end"] or "")[:10], int(r["id"])))
    body = str(art["body_md"])
    cut_match = re.search(r"(?m)^#{1,3}\s+(?:Valuation|Drivers)\b", body)
    head = body[: cut_match.start()] if cut_match else body
    series_cite = re.compile(r"\[[^\]]*\bs:[^\]]*\]")
    strip_te = re.compile(r"\s*\[[^\]]*\b(?:t|e):[^\]]*\]")
    all_fids = sorted(
        {int(m) for grp in re.findall(r"\[[^\]]*\]", head) for m in re.findall(r"\bf:(\d+)\b", grp)}
    )
    all_pids = sorted(
        {int(m) for grp in re.findall(r"\[[^\]]*\]", head) for m in re.findall(r"\bp:(\d+)\b", grp)}
    )
    fact_rows = {int(r["id"]): r for r in store.facts_by_id(all_fids)}
    states = facts.slot_state(store, all_fids, as_of=cutoff) if all_fids else {}
    if allowed_pids is not None:
        valid_pids: set[int] = set(allowed_pids)
    elif all_pids:
        marks = ", ".join("?" for _ in all_pids)
        rows = store.conn.execute(
            f"SELECT p.id FROM passages AS p JOIN documents AS d ON d.id = p.document_id "  # nosec B608
            f"WHERE d.issuer_id = ? AND p.id IN ({marks})",
            (issuer_id, *all_pids),
        ).fetchall()
        valid_pids = {int(r["id"]) for r in rows}
    else:
        valid_pids = set()
    kept: list[str] = []
    total = 0
    for raw_para in re.split(r"\n\s*\n", head):
        para = raw_para.strip()
        if not para or series_cite.search(para):
            continue
        groups = re.findall(r"\[[^\]]*\]", para)
        para_fids = [int(m) for grp in groups for m in re.findall(r"\bf:(\d+)\b", grp)]
        para_pids = [int(m) for grp in groups for m in re.findall(r"\bp:(\d+)\b", grp)]
        if any(
            (row := fact_rows.get(fid)) is None
            or int(row["issuer_id"]) != issuer_id
            or row["status"] != "admitted"
            or (fid in states and states[fid].status in {"rejected", "not_yet_published"})
            for fid in para_fids
        ):
            continue
        if any(pid not in valid_pids for pid in para_pids):
            continue
        cleaned = strip_te.sub("", para).strip()
        if not cleaned:
            continue
        if total + len(cleaned) + 2 > 2_200:
            break
        kept.append(cleaned)
        total += len(cleaned) + 2
    if not any(any(not ln.strip().startswith("#") for ln in p.splitlines()) for p in kept):
        return None, []
    excerpt = "\n\n".join(kept)
    cited_fids = sorted(
        {
            int(m)
            for grp in re.findall(r"\[[^\]]*\]", excerpt)
            for m in re.findall(r"\bf:(\d+)\b", grp)
        }
    )
    carried_ids: list[int] = []
    for fid in cited_fids:
        st = states.get(fid)
        row = fact_rows.get(fid)
        if st is None or row is None:
            continue
        if st.status in {"valid", "same_value_superseded"}:
            carried_ids.append(fid)
            if row["value"] is not None:
                rendered = f"{artifacts.amount_text(row, float(row['value']))} [f:{fid}]"
                excerpt = _safe_fold_token(excerpt, rendered, fid)
        elif st.status == "superseded" and st.replacement_id is not None:
            carried_ids.append(st.replacement_id)
            excerpt = re.sub(
                rf"(\[[^\]]*\bf:{fid}\b[^\]]*\])",
                rf"\1 ([f:{fid}] superseded by {{f:{st.replacement_id}}})",
                excerpt,
            )
    return (
        {
            "period_end": str(art["period_end"] or "")[:10],
            "note": (
                "Context carried from the latest verified post-earnings readout. Valid cited "
                "figures are folded to {f:<id>} tokens (and included in financials) so they "
                "re-cite cleanly without re-typing."
            ),
            "excerpt": excerpt,
        },
        sorted(set(carried_ids)),
    )


def evidence(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any]:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    thesis.require_if_checked(store, ticker, thesis.get(ticker))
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
    elif working_dcf := _working_dcf_scenarios(store, ticker, today):
        out["working_dcf_scenarios"] = working_dcf
    v = valuation.compute(store, ticker, today)
    if lender and v.rows.pop("fcf_yield", None) is not None:  # its own test misses the sector
        v.gaps.append("FCF yield: not_meaningful_for_a_lender")
    out["valuation"] = v.evidence()
    out["valuation_gaps"] = v.gaps
    if routed.period_end and (case := _case(store, ticker, issuer_id, routed.period_end)):
        out["thesis_checks"] = case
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
    if (since := routed.period_end) and (
        later := filings.later_announcements(store, issuer_id, since, today.isoformat())
    ):
        out["later_announcements"] = later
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
    bundle_pids = {int(m) for m in re.findall(r"\[p:(\d+)\]", json.dumps(out, default=str))}
    ro_notes, carried_ids = _latest_readout_notes(store, issuer_id, today, allowed_pids=bundle_pids)
    if ro_notes is not None:
        out["latest_readout_notes"] = ro_notes
        have_fids = {f.fact_id for f in given_facts}
        extra_fids = [fid for fid in carried_ids if fid not in have_fids]
        if extra_fids:
            extra_rows = store.facts_by_id(extra_fids)
            extra_ccy = calc.basis_currencies(store, extra_fids)
            for row in extra_rows:
                fid = int(row["id"])
                out["financials"].append(
                    {
                        "cite": f"[f:{fid}]",
                        "metric": row["metric_label"] or row["metric_key"],
                        "period_end": facts.iso_date(row["period_end"]),
                        "period_type": row["period_type"],
                        "value": row["value"],
                        "unit": row["unit"],
                        "currency": extra_ccy.get(fid),
                        "basis": row["basis"] or "unknown",
                    }
                )
    return out


_PROMPT_ORDER = (
    "ticker",
    "as_of",
    "valuation",
    "valuation_gaps",
    "owner_dcf_drivers",
    "working_dcf_scenarios",
    "latest_readout_notes",
    "financials",
    "segments",
    "margin_bridge",
    "accounting_breaks",
    "later_announcements",
    "sources",
)


def _compact_bundle(bundle: dict[str, Any]) -> str:
    """Serialize ``bundle`` via shared ``loop.compact_json`` with ``None`` values stripped from
    ``financials`` rows and high-signal structured blocks placed before bulky Q&A and sections."""
    trimmed = dict(bundle)
    fin = trimmed.get("financials")
    if isinstance(fin, list) and fin:
        rows_fin = cast(list[dict[str, Any]], fin)
        trimmed["financials"] = [
            {k: v for k, v in row.items() if v is not None} for row in rows_fin
        ]
    return loop.compact_json(trimmed, priority=_PROMPT_ORDER, tail=("call_qa", "sections"))


def prompt(bundle: dict[str, Any]) -> str:
    return (
        f"<skill>\n{loop.skill('research')}\n</skill>\n\n<evidence>\n"
        f"{_compact_bundle(bundle)}\n</evidence>\n\nReturn only the memo in Markdown."
    )


def _claim_plan_prompt(bundle: dict[str, Any]) -> str:
    """Pass 1 prompt for 2-pass memos: select the 2-3 load-bearing debates, segment billing/moat
    claims, margin-bridge thesis, and exact ``call_qa`` / financial cites BEFORE drafting prose."""
    return (
        "You are planning an MBI-style deep-dive research memo BEFORE writing prose. "
        "Do NOT write the memo yet. Return ONLY a concise JSON object:\n"
        '{"deciding_question": "one sentence tying operating drivers to price",\n'
        ' "debates": [{"topic": "...", "driver": "...", "cites": ["[f:...]", "[p:...]"], "implication": "..."}],\n'
        ' "segment_billing_and_moat": [{"segment": "...", "billing_mechanic": "...", "moat_or_copyable": "...", "cites": ["[p:...]"]}],\n'
        ' "margin_bridge_thesis": {"primary_driver": "...", "tapped_out": "...", "runway": "...", "cites": ["[f:...]"]},\n'
        ' "call_qa_points": [{"speaker": "...", "concession_or_tension": "...", "cite": "[p:...]"}],\n'
        ' "price_inversion": {"implied_path": "...", "low_confidence": ["..."], "upside_imagination": "...", "cites": ["[s:...]"]}}\n\n'
        "Rules: Pick 2-3 debates max. Include call_qa_points whenever `call_qa` is present in the "
        "evidence. Cite ONLY real tokens from `<evidence>`.\n\n"
        f"<evidence>\n{_compact_bundle(bundle)}\n</evidence>"
    )


def _present_topics(bundle: dict[str, Any]) -> dict[str, str]:
    topics: dict[str, str] = {}
    if bundle.get("call_qa"):
        cites = ", ".join(r["cite"] for r in bundle["call_qa"][:4])
        topics["call_qa"] = f"{len(bundle['call_qa'])} earnings-call Q&A turns ({cites}...)"
    bridge = cast(dict[str, Any], bundle.get("margin_bridge") or {})
    lender = cast(dict[str, Any], bridge.get("lender") or {})
    if "npl_90d" in lender:
        npl = cast(dict[str, Any], lender["npl_90d"])
        topics["npl_90d"] = f"90+ day NPL {npl['value']} {npl['cite']}"
    if isinstance(bundle.get("owner_dcf_drivers"), dict):
        topics["owner_dcf"] = drivers.owner_dcf_topic_hint(
            cast(dict[str, Any], bundle["owner_dcf_drivers"])
        )
    return topics


MAX_WORDS = 3_200
REVISIONS = 1


def last_attempt(attempt: int, _: Sequence[artifacts.GateFailure] = ()) -> bool:
    """Whether a refused memo gets no more revisions."""
    return attempt >= REVISIONS


def write(
    store: KernelStore,
    ticker: str,
    writer: Writer,
    *,
    today: dt.date,
    model: str | None,
    plan_first: bool = False,
    force: bool = False,
) -> Memo:
    ticker = ticker.upper()
    owner = thesis.require_if_checked(store, ticker, thesis.get(ticker))
    bundle = evidence(store, ticker, today)
    if not bundle["sections"]:
        return Memo(ticker, "no_source")
    ends = [str(s["period_end"])[:10] for s in bundle["sources"] if s["period_end"]]
    period_end = max(ends, default=today.isoformat())
    key = artifacts.input_hash([PROMPT_VERSION, json.dumps(bundle, sort_keys=True, default=str)])
    issuer_id = int(store.issuer_id(ticker) or 0)
    forced_key = artifacts.input_hash([key, model]) if model else None
    if forced_key is not None:
        forced = store.artifact(
            kind=KIND, issuer_id=issuer_id, period_end=period_end, input_sha256=forced_key
        )
        if forced is not None:
            return Memo(ticker, "reused", int(forced["id"]), period_end)
    same = store.artifact(kind=KIND, issuer_id=issuer_id, period_end=period_end, input_sha256=key)
    if same is not None:  # unchanged evidence (it is dated today): no new call
        if not force or not model or str(same["model"] or "").strip() == model:
            return Memo(ticker, "reused", int(same["id"]), period_end)
        assert forced_key is not None
        key = forced_key
    asked = prompt(bundle)
    draft_prompt = asked
    if plan_first:
        plan_text = writer(_claim_plan_prompt(bundle), ticker)
        draft_prompt = (
            f"{asked}\n\n<claim_plan>\n{plan_text}\n</claim_plan>\n\n"
            "Draft the memo strictly around `<claim_plan>`. Lead every paragraph with the operating "
            "claim (never an inventory dump of figures), weave the planned `call_qa` tensions into "
            "the business and margin analysis, cite stored facts accurately with `[f:id]` (or "
            "`{f:id}` using the integer fact ID only), and stay "
            f"under {MAX_WORDS} words."
        )
    priced = valuation.section(store, ticker, period_end, today)
    present = _present_topics(bundle)
    # Today's DCF, as in the evidence, even when a later quarter than the newest report is on file.
    body = loop.assembled(
        store, ticker, period_end, writer(draft_prompt, ticker), priced, as_of=today
    )
    result = artifacts.SaveResult(saved=False)
    verdicts, unported = artifacts.stored_verdicts(store, issuer_id, period_end, owner)
    reported = artifacts.Reported(period_end, store.fiscal_year_end_month(issuer_id))
    revisions = 2 if plan_first else REVISIONS
    blocking_prose: list[artifacts.GateFailure] = []
    failed_targeted_sig: tuple[tuple[str, str, str], ...] | None = None
    fallback: str | None = None
    for attempt in range(revisions + 1):
        prose_fails = artifacts.prose_checks(
            body,
            max_words=MAX_WORDS if attempt == 0 else None,
            present_topics=present,
            store=store,
            check_voice=(attempt == 0),
        )
        blocking_prose = [f for f in prose_fails if f.reason == "false_absence_claim"]
        if prose_fails and attempt < revisions:
            _, gate_fails, _ = artifacts.settled(
                store,
                body,
                owner,
                verdicts,
                unported,
                reported=reported,
                issuer_id=issuer_id,
            )
            if not gate_fails and not blocking_prose and fallback is None:
                fallback = body
            rev_prompt = (
                loop.style_revision(body, prose_fails)
                if not gate_fails and not blocking_prose
                else loop.revision(body, [*prose_fails, *gate_fails], asked, store=store)
            )
            revised = writer(rev_prompt, ticker)
            body = loop.assembled(store, ticker, period_end, revised, priced, as_of=today)
            continue
        if blocking_prose:
            result = artifacts.SaveResult(saved=False, failures=blocking_prose)
            break
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=owner,
        )
        if result.saved:
            status = "reused" if result.reused else "saved"
            return Memo(ticker, status, result.artifact_id, period_end)
        if attempt >= revisions:
            break
        comb = [*prose_fails, *result.failures]
        repaired = loop.targeted_repair(
            body,
            comb,
            writer,
            ticker,
            store=store,
            extra_hints=list(present.values()),
        )
        if repaired is None:
            failed_targeted_sig = loop.failure_sig(comb)
        revised = (
            repaired
            if repaired is not None
            else writer(loop.revision(body, comb, asked, store=store), ticker)
        )
        body = loop.assembled(store, ticker, period_end, revised, priced, as_of=today)
    if (
        not result.saved
        and not blocking_prose
        and result.failures
        and loop.failure_sig(result.failures) != failed_targeted_sig
    ):
        rescued = loop.targeted_repair(
            body,
            result.failures,
            writer,
            ticker,
            store=store,
            extra_hints=list(present.values()),
            max_paragraphs=4,
        )
        if rescued is not None:
            body = loop.assembled(store, ticker, period_end, rescued, priced, as_of=today)
            result = artifacts.save(
                store,
                kind=KIND,
                ticker=ticker,
                period_end=period_end,
                body_md=body,
                input_sha256=key,
                model=model,
                prompt_version=PROMPT_VERSION,
                thesis=owner,
            )
            if result.saved:
                status = "reused" if result.reused else "saved"
                return Memo(ticker, status, result.artifact_id, period_end)
    if not result.saved and fallback is not None:
        body = fallback
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=owner,
        )
        if result.saved:
            status = "reused" if result.reused else "saved"
            return Memo(ticker, status, result.artifact_id, period_end)
    return Memo(
        ticker, "refused", None, period_end, failures=[asdict(f) for f in result.failures][:20]
    )
