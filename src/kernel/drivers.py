"""The code-written ``## Drivers`` section of a readout, a pre-earnings brief or a research memo.

The owner's bar asks for a compact trend-to-bar table so the reader can audit the trend
instead of trusting prose. The writer never builds it (no arithmetic in prose): code lays out
the last five quarters of the core financial lines and of every thesis KPI, each cell with
its cite, and the thesis threshold as the bar. A missing quarter shows ``n/a``, never zero. A
row the save gate would refuse is dropped, so the table cannot cause a refusal. The guidance
shown is what management had given by the table's last quarter, never a later call's.

Under it, ``dcf_drivers_section`` sets the latest actual and the guidance beside what the
owner's DCF run assumes: near term, last forecast year, discount rate, terminal growth, and
the bear, base and bull values against the market price. The three lanes keep their names
(``ACTUALS``, ``GUIDANCE``, ``OWNER``) so no estimate reads as a result.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from kernel import artifacts, calc, dcf, facts, issuers, thesis
from kernel.store import KernelStore

if TYPE_CHECKING:
    from kernel.commitments import Claim

HEADING = "## Drivers"
MODEL_HEADING = "### Owner DCF model drivers"
ACTUALS, GUIDANCE, OWNER = "Historical Actuals", "Company Guidance", "Owner Model Assumptions"
_HEADING_RE = re.compile(rf"^{re.escape(HEADING)}[ \t]*$", re.MULTILINE)
QUARTERS = 5
CORE_ROWS = (
    ("Revenue", "fin:revenue"),
    ("Revenue growth, year over year", "revenue_yoy@1"),
    ("Gross margin", "gross_margin@1"),
    ("Operating income", "fin:operating_income"),
    ("Operating margin", "operating_margin@1"),
    ("Diluted EPS", "fin:eps_diluted"),
    ("Free cash flow", "free_cash_flow@1"),
    ("FCF margin", "fcf_margin@1"),
)
_SIGN = {"USD": "$", "EUR": "€", "GBP": "£"}
_WORD = {"lt": "below", "gt": "above"}
_GUIDE = {"gt": "above ", "ge": "at least ", "lt": "below ", "le": "at most ", "eq": ""}
_CC_QUOTE = re.compile(r"\b(?:constant[- ]currency|fx[- ]neutral|cer|organic)\b", re.IGNORECASE)
_REPORTED_GROWTH_KEYS = frozenset({"calc:revenue_yoy", "calc:operating_income_yoy"})
Cell = tuple[float, str, str | None]  # value, cite, unit or currency
Row = tuple[str, dict[str, Cell], str, str]  # label, cells by quarter end, guidance, bar
_GROWTH, _GROSS, _OPERATING = "Revenue growth, year over year", "Gross margin", "Operating margin"
# Each DCF engine's paired assumptions: (label, near-term input, last-year input, the driver row
# that holds the same measure's actuals). A starting level or a multiple has one input only.
_PATHS: dict[str, tuple[tuple[str, str, str, str], ...]] = {
    "fcff": (
        (
            "Operating margin (the model's is before stock compensation)",
            "near_op_margin",
            "terminal_op_margin",
            _OPERATING,
        ),
        ("Stock compensation, share of revenue", "near_sbc_pct", "terminal_sbc_pct", ""),
    ),
    "meli_sotp": (
        ("Commerce revenue growth", "comm_g_near", "comm_g_term", ""),
        ("Payments revenue growth", "fpay_g_near", "fpay_g_term", ""),
        ("Commerce operating margin", "comm_margin_near", "comm_margin_term", ""),
        ("Payments operating margin", "fpay_margin_near", "fpay_margin_term", ""),
        ("Credit book growth", "cbg_near", "cbg_term", ""),
        ("Credit margin after losses", "nimal_near", "nimal_term", ""),
        ("Operating multiple at the end of the forecast (EBITDA)", "", "op_exit_ebitda_mult", ""),
    ),
    "platform_fcfe": (
        ("Customer growth", "custg_near", "custg_term", ""),
        ("Monthly revenue per active customer, starting level", "arpac0", "", ""),
        ("Growth in revenue per active customer", "arpacg_near", "arpacg_term", ""),
        ("Gross margin", "gpm_near", "gpm_term", _GROSS),
        ("Operating costs, share of revenue", "opex_near", "opex_term", ""),
        ("Credit book growth", "cbg_near", "cbg_term", ""),
        ("Return on equity after the forecast", "", "terminal_roe", ""),
    ),
    "bank_excess_return": (
        ("Loan book growth", "g_near", "g_term", ""),
        ("Net interest margin", "nim_near", "nim_term", ""),
        ("Credit losses, share of loans", "cor_near", "cor_term", ""),
        ("Costs, share of income", "eff_near", "eff_term", ""),
    ),
    "onon_economic_fcff": (
        ("Revenue growth", "base_growth_1", "base_growth_5", _GROWTH),
        ("EBITDA margin", "base_ebitda_margin_1", "base_ebitda_margin_5", ""),
    ),
    "fintech_sotp": (
        ("Lending, multiple of contribution profit", "lending_mult", "", ""),
        ("Financial services, multiple of contribution profit", "fs_mult", "", ""),
        ("Technology platform, multiple of contribution profit", "tech_mult", "", ""),
    ),
    "holdco_sotp": (
        ("Asset management, multiple of fee earnings", "fre_mult", "", ""),
        ("Insurance, multiple of earnings", "bws_mult", "", ""),
        ("Discount on accrued carried interest", "carry_haircut", "", ""),
        ("Discount on private real estate", "ic_re_haircut", "", ""),
    ),
}
# The growth each engine's terminal value uses, and what it covers. One name means different things
# in two engines (a bank's ``g_term`` is last-year loan growth). An engine not listed has none.
_TERMINAL_G = {
    "fcff": ("terminal_growth_g", ""),
    "meli_sotp": ("credit_g_term", " (credit business only: the rest ends on the multiple)"),
    "platform_fcfe": ("g_term", ""),
    "bank_excess_return": ("g_terminal", ""),
    "onon_economic_fcff": ("base_terminal_g", ""),
}
_FORECAST_YEARS = {"fcff": dcf.YEARS, "onon_economic_fcff": 5}  # the rest hold a ``years`` input


@dataclass
class OwnerModel:
    """What one DCF run assumes, each figure as text the gate reads, with no cite."""

    run_id: int
    set_on: str
    last_year: str  # "Year-10"
    paths: list[tuple[str, str, str, str]] = field(default_factory=list[tuple[str, str, str, str]])
    values: dict[str, str] = field(default_factory=dict[str, str])  # bear, base, bull

    @property
    def cite(self) -> str:
        return f"[s:{self.run_id}]"


def shown(value: float, unit: str | None) -> str:
    """One value as the gate reads it: ``$4.17bn``, ``BRL5.2bn``, ``83.7%``, ``3.34``."""
    if unit in {"percent", "pct", "%"}:
        return f"{value:.1f}%"
    if unit == "ratio":
        return f"{value * 100:.1f}%"
    if unit == "pp":
        return f"{value:.1f}pp"
    if unit is None or len(unit) != 3 or not unit.isupper():
        return f"{value:,.2f}".rstrip("0").rstrip(".")
    size = abs(value)
    scaled = (
        f"{size / 1e9:.2f}bn"
        if size >= 1e9
        else f"{size / 1e6:.1f}mn"
        if size >= 1e6
        else f"{size:,.2f}"
    )
    return ("-" if value < 0 else "") + _SIGN.get(unit, unit) + scaled


def _guided(forward: Sequence[Claim], keys: set[str], label: str) -> str:
    """Most recent forward management guidance claim for a driver row, cited."""
    matched = [
        c
        for c in forward
        if c.metric_key in keys
        or (c.legacy is not None and str(c.legacy.get("kpi_name") or "").lower() == label.lower())
    ]
    if not matched:
        return ""
    top = max((c.made, c.span == "quarter") for c in matched)
    best = min(
        (c for c in matched if (c.made, c.span == "quarter") == top),
        key=lambda c: (c.target, -c.fact_id),
    )
    prefix = f"FY {best.target}: " if best.span == "year" else f"{best.target}: "
    cc_tag = " (CC)" if (keys & _REPORTED_GROWTH_KEYS) and _CC_QUOTE.search(best.quote) else ""
    if best.comparator == "range":
        if best.high is None or best.passage_id is None:
            return ""
        return (
            f"{prefix}{shown(best.low, best.unit)}-{shown(best.high, best.unit)}"
            f"{cc_tag} [p:{best.passage_id}]"
        )
    if best.comparator not in _GUIDE:
        return ""
    return (
        f"{prefix}{_GUIDE[best.comparator]}{shown(best.low, best.unit)}{cc_tag} [f:{best.fact_id}]"
    )


def _given(claim: Claim, last: str) -> bool:
    """Whether a claim looks past ``last`` and was made by then (a 52/53-week quarter can end a
    few days before the calendar quarter end a claim uses for ``made`` and ``target``). An
    undated claim is left out."""
    known = (dt.date.fromisoformat(last) + dt.timedelta(days=facts.FISCAL_WEEK_DAYS)).isoformat()
    return claim.target > known and "" < claim.made[:10] <= known


def quarter_ends(store: KernelStore, ticker: str, period_end: str) -> list[str]:
    """The table's quarters, oldest first, as the issuer's own quarter ends."""
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    step = issuers.period_months(ticker)
    wanted = [facts.months_back(period_end, step * n) if n else period_end for n in range(QUARTERS)]
    return [facts.fact_end(store, issuer_id, end) for end in reversed(wanted)]


def owner_model(store: KernelStore, ticker: str, on: str | None = None) -> OwnerModel | None:
    """The newest DCF run on or before ``on`` as plain-English assumptions, or None."""
    run = dcf.latest(store, ticker, on)
    if run is None:
        return None
    detail = cast(dict[str, Any], json.loads(run["detail_json"] or "{}"))
    engine, currency = str(detail.get("engine") or ""), str(run["currency"] or "USD")
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    held = artifacts.dcf_held(detail)  # as the gate reads the run

    def text(key: str) -> str:
        value, unit = held.get(key), artifacts.dcf_unit(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return ""
        if unit == "multiple":
            return f"{value:.1f}x"
        return shown(float(value), "ratio" if unit == "rate" else currency)

    years = _FORECAST_YEARS.get(engine, inputs.get("years"))
    last = f"Year-{years:.0f}" if isinstance(years, (int, float)) and 1 < years <= 10 else ""
    model = OwnerModel(int(run["id"]), dcf.inputs_as_of(run), last or "last forecast year")

    def add(label: str, near: str, term: str, actual: str = "") -> None:
        if near or term:
            model.paths.append((label, near, term, actual))

    names = dcf.segments(inputs)
    if names and names != ["Total company"]:  # the whole company's actual beside its parts
        model.paths.append(("Revenue growth, total company", "by segment", "by segment", _GROWTH))
    for name in names:
        whole = name == "Total company"
        plain = " ".join(re.sub(r"[_|]", " ", name).split())
        add(
            "Revenue growth" if whole else f"Revenue growth, {plain}",
            text(f"seg:{name}:near"),
            text(f"seg:{name}:term"),
            _GROWTH if whole else "",
        )
    for label, near, term, actual in _PATHS.get(engine, ()):
        add(label, text(near), text(term), actual)
    if rate := text("wacc"):
        add("Discount rate (WACC)", rate, rate)
        add("Discount rate, credit book (cost of equity)", text("credit_ke"), text("credit_ke"))
    else:
        rate = text("ke")
        add("Discount rate (cost of equity, used in place of WACC)", rate, rate)
    by_multiple = engine == "fcff" and inputs.get("terminal_method") == "Exit multiple"
    if by_multiple:
        basis = str(inputs.get("terminal_basis") or "").strip()
        add(f"Multiple at the end of the forecast{f' ({basis})' if basis else ''}", "",
            text("exit_multiple"))  # fmt: skip
    key, note = _TERMINAL_G.get(engine, ("", ""))
    note = " (for reference: the value rests on the multiple)" if by_multiple else note
    add(f"Terminal growth after the forecast{note}", "", text(key))
    cases = cast(dict[str, dict[str, Any] | None], detail.get("scenarios") or {})
    for case in ("bear", "base", "bull"):  # the base case is the run's own value
        value = run["value"] if case == "base" else (cases.get(case) or {}).get("value_per_share")
        if value is not None:
            model.values[case] = shown(float(value), currency)
    return model


def _table(
    store: KernelStore,
    owner: thesis.Thesis | None,
    heads: Sequence[str],
    rows: Sequence[Sequence[Sequence[str]]],
) -> list[str]:
    """A table of the rows the save gate admits under these headings, or nothing. Each row is
    given as its versions; the first that passes is shown."""
    top = ["| " + " | ".join(heads) + " |", "|" + " --- |" * len(heads)]
    kept: list[str] = []
    for versions in rows:
        for cells in versions:
            row = "| " + " | ".join(cells) + " |"
            text = "\n".join([*top, row])  # the heading says whose a figure is
            if not artifacts.check(store, text, owner, require_case=False)[0]:
                kept.append(row)
                break
    return ["", *top, *kept] if kept else []


def dcf_drivers_section(
    store: KernelStore, ticker: str, ends: Sequence[str], rows: Sequence[Row], on: str | None = None
) -> str:
    """The owner's DCF assumptions beside the latest actual and the guidance in ``rows``, and the
    bear, base and bull values beside the market price, all as of ``on``; ``""`` with no run."""
    model = owner_model(store, ticker, on)
    if model is None:
        return ""
    owner, actuals = thesis.get(ticker), {label: (cells, guide) for label, cells, guide, _ in rows}

    def assumed(text: str) -> str:
        return f"{text} {model.cite}" if re.search(r"\d", text) else text or "n/a"

    lines: list[list[tuple[str, ...]]] = []
    for label, near, term, actual in model.paths:
        cells, guide = actuals.get(actual, ({}, ""))
        end = max((e for e in cells if e in ends), default="")
        last = f"{shown(cells[end][0], cells[end][2])} {cells[end][1]} ({end})" if end else "n/a"
        model_cells = (assumed(near), assumed(term))
        lines.append([(label, last, said, *model_cells) for said in (guide or "n/a", "n/a")])
    out = [
        MODEL_HEADING,
        f"{OWNER} are forecasts in the owner's DCF, set on {model.set_on}: not results and not "
        f"company guidance. {ACTUALS} show the latest quarter on file. n/a means not available or "
        "not applicable, never zero.",
    ]
    model_heads = (f"{OWNER}: near term", f"{OWNER}: {model.last_year}")
    out += _table(store, owner, ("Assumption", ACTUALS, GUIDANCE, *model_heads), lines)
    quoted = store.series(f"price:{issuers.kernel_ticker(ticker)}", end=on, latest_only=True)
    price = quoted[0] if quoted and quoted[0]["value"] is not None else None
    market = "n/a"
    if price is not None:
        market = (
            f"{shown(float(price['value']), str(price['currency'] or 'USD'))} [s:{price['id']}]"
        )
    day = f" ({price['observed_on']})" if price is not None else ""
    worth = [assumed(model.values.get(case, "")) for case in ("bear", "base", "bull")]
    if model.values:
        heads = ("Fair value per share", "Bear", "Base", "Bull", f"Market price{day}")
        out += _table(store, owner, heads, [[(OWNER, *worth, market)]])
    return "\n".join(out) if len(out) > 2 else ""


def _rows(store: KernelStore, ticker: str, ends: Sequence[str], body: str) -> list[Row]:
    """Each driver as (label, cells by quarter end, forward guidance, bar)."""
    from kernel import commitments  # commitments builds on loop, which imports drivers

    said = commitments.claims(store, ticker, every=True)  # a later restatement hides none
    forward = [c for c in said if ends and _given(c, ends[-1])]
    out: list[Row] = []
    found = facts.get(
        store, ticker, [k for _, k in CORE_ROWS if "@" not in k], periods=list(ends)
    ).facts
    quarters = [
        f
        for f in found
        if f.dims == "{}"
        and issuers.single_period(ticker, f.period_type, f.metric_key)
        and f.value is not None
    ]
    period_types = {f.period_end: str(f.period_type) for f in reversed(quarters)}
    for label, key in CORE_ROWS:
        if "@" not in key:
            cells = {
                f.period_end: (float(f.value or 0.0), f.cite, f.currency or f.unit)
                for f in quarters
                if f.metric_key == key
            }
            out.append((label, cells, _guided(forward, {key}, label), ""))
        else:
            derived: dict[str, Cell] = {
                end: (got[1].value, f"[f:{got[0]}]", got[1].unit)
                for end, ptype in period_types.items()
                if not isinstance(got := calc.derive(store, ticker, key, end, ptype), calc.Failure)
            }
            out.append((label, derived, _guided(forward, {calc.metric_key(key)}, label), ""))
    owner = thesis.get(ticker)
    kpis: dict[str, tuple[dict[str, Cell], list[str], set[int]]] = {}
    for end in ends if owner else ():
        for verdict in thesis.check(store, ticker, end, owner, write=False):
            rule = owner.rules.get(verdict.rule_id) if owner else None
            if rule is None or rule.children:
                continue
            held, bars, fids = kpis.setdefault(rule.kpi_name, ({}, [], set()))
            for quarter, _, value, fact_id in verdict.quarters:
                held.setdefault(quarter, (value, f"[f:{fact_id}]", verdict.unit))
                fids.add(fact_id)
            cite = f"[t:{rule.rule_id}]"
            word = _WORD.get(rule.comparator, rule.comparator)
            bar = f"{word} {shown(rule.threshold, rule.unit)} {cite}"
            if cite in body and bar not in bars:  # the writer states that rule's verdict
                bars.append(bar)
    all_fids = sorted({fid for _, _, fids in kpis.values() for fid in fids})
    key_by_id = (
        {int(row["id"]): str(row["metric_key"]) for row in store.facts_by_id(all_fids)}
        if all_fids
        else {}
    )
    for name, (held, bars, fids) in kpis.items():
        keys = {key_by_id[fid] for fid in fids if fid in key_by_id}
        out.append((name, held, _guided(forward, keys, name), "; ".join(bars)))
    return out


def _priced_on(store: KernelStore, ticker: str, ends: Sequence[str]) -> dt.date | None:
    """The day a readout of the last quarter is priced (``loop.priced_on``), so a past quarter's
    table never shows a later model or price. None: the print date is not on file."""
    from kernel import loop  # loop imports drivers

    issuer_id, today = store.issuer_id(ticker), dt.date.today()
    return loop.priced_on(store, issuer_id, ends[-1], today) if issuer_id and ends else today


def section(
    store: KernelStore,
    ticker: str,
    ends: Sequence[str],
    body: str = "",
    *,
    as_of: dt.date | None = None,
) -> str:
    """The driver table for the quarters ``ends`` (oldest first) and the owner's DCF drivers, or
    ``""`` when no driver holds two quarters and no DCF is stored. A threshold is shown only for
    a rule ``body`` already cites. The DCF and price are those of ``as_of``, by default the day
    a readout of the last quarter is priced."""
    owner = thesis.get(ticker)
    rows = _rows(store, ticker, ends, body)
    day = as_of or _priced_on(store, ticker, ends)
    model = dcf_drivers_section(store, ticker, ends, rows, day.isoformat()) if day else ""
    kept: list[tuple[str, list[str], str, str]] = []
    for label, cells, guided, bar in rows:
        if sum(end in cells for end in ends) < 2:
            continue
        marks = [
            f"{shown(cells[e][0], cells[e][2])} {cells[e][1]}" if e in cells else "n/a"
            for e in ends
        ]
        if (
            guided
            and artifacts.check(store, f"| {label} | {guided} |", owner, require_case=False)[0]
        ):
            guided = ""
        row = f"| {label} | " + " | ".join(marks) + f" | {bar} |"
        if not artifacts.check(store, row, owner, require_case=False)[0]:
            kept.append((label, marks, guided, bar))
    if not kept:
        return f"{HEADING}\n{model}" if model else ""
    show_guided = any(g for _, _, g, _ in kept)
    lines = [
        f"| {label} | " + " | ".join([*marks, *([guided] if show_guided else []), bar]) + " |"
        for label, marks, guided, bar in kept
    ]
    cols = [*ends, *([GUIDANCE] if show_guided else []), "Thesis line"]
    head = "| Driver | " + " | ".join(cols) + " |"
    rule = "|" + " --- |" * (len(cols) + 1)
    note = f"{ACTUALS} by quarter. Reported and derived figures; n/a means unavailable, not zero."
    if show_guided:
        note += f" {GUIDANCE} is what management said, not a result."
    from kernel import segments

    breaks = segments.breaks_overlapping(store, ticker, start=ends[0], end=ends[-1]) if ends else []
    break_lines: list[str] = []
    if breaks:
        parts = [
            f"{'basis break' if b['type'] == segments.BASIS_BREAK else 'segment break'} "
            f"({b['period_end']}, {b['metric']}) {b['cite']}"
            for b in breaks
        ]
        break_lines = [
            "",
            "Active breaks in window (do not smooth across boundary): " + "; ".join(parts) + ".",
        ]
    model_lines = ["", model] if model else []
    return "\n".join([HEADING, note, "", head, rule, *lines, *break_lines, *model_lines])


def with_table(body: str, table: str) -> str:
    """``body`` with its drivers section replaced by ``table`` (appended when absent)."""
    found = _HEADING_RE.search(body)
    head = body[: found.start()] if found else body
    rest = body[found.end() :] if found else ""
    tail = rest[rest.find("\n## ") :] if found and "\n## " in rest else ""
    return head.rstrip() + ("\n\n" + table.strip() if table else "") + "\n" + tail
