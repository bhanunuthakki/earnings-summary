"""The code-written ``## Drivers`` section of a readout, a pre-earnings brief or a research memo.

The owner's bar asks for a compact trend-to-bar table so the reader can audit the trend
instead of trusting prose. The writer never builds it (no arithmetic in prose): code lays out
the last five quarters of the core financial lines and of every thesis KPI, each cell with
its cite, and the thesis threshold as the bar. A missing quarter shows ``n/a``, never zero. A
row the save gate would refuse is dropped, so the table cannot cause a refusal. The guidance
shown is what management had given by the table's last quarter, never a later call's.

A row names the currency its figures are in (``calc.basis_currencies``) when that is not USD. A
thesis rule called ``Revenue YoY Growth (USD)`` is judged on reporting-currency growth, so its
row says TWD, and a USD row stands beside it when two quarters of USD figures are on file. When
the quarters of a row are in more than one currency, each growth rate names its own. A rule that
rests on a core row's own facts adds its bar there instead of a second row. A rule the text cites
keeps its bar also when its name is taken: on the row of that name when the figures are the same,
else on a row of its own.

Under it, ``dcf_drivers_section`` sets up to three fiscal years, the latest quarter and the
guidance beside what the owner's DCF run assumes: near term, last forecast year, discount rate,
exit multiple and the growth it implies, terminal growth, and the bear, base and bull values
against the market price. The three lanes keep their names (``ACTUALS``, ``GUIDANCE``,
``OWNER``) so no estimate reads as a result.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from kernel import artifacts, calc, dcf, dcf_drivers, facts, issuers, thesis
from kernel.store import KernelStore

if TYPE_CHECKING:
    from kernel.commitments import Claim

HEADING = "## Drivers"
MODEL_HEADING = "### Owner DCF model drivers"
WORKING_MODEL_HEADING = "### Owner DCF model drivers (working model — fair value withheld)"
ACTUALS, GUIDANCE, OWNER = "Historical Actuals", "Company Guidance", "Owner Model Assumptions"
_HEADING_RE = re.compile(rf"^{re.escape(HEADING)}[ \t]*$", re.MULTILINE)
QUARTERS, FISCAL_YEARS = 5, 3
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
# A currency beside one of these moves the rate or describes a market: the rate is not in it.
_FX_EFFECT = re.compile(
    r"\b(?:tailwinds?|headwinds?|strong\w*|weak\w*|stable|impact|adds?|markets?)\b", re.IGNORECASE
)
_PNL_WORDS = {  # a row of GAAP actuals -> how a call names its measure
    "fin:gross_profit": r"gross profit",
    "calc:gross_margin": r"gross margins?",
    "fin:operating_income": r"operating (?:income|profit|loss)|(?:income|loss) from operations",
    "calc:operating_margin": r"operating margins?",
    "fin:net_income": r"net (?:income|profit|earnings|loss)(?! per\b)",
    "fin:eps_diluted": r"eps|(?:earnings|net income|loss) per (?:diluted )?share",
}
_GAAP_PNL_KEYS = frozenset(_PNL_WORDS)
_NON = r"non\W?gaap"  # a source may print any dash
# "Unless otherwise noted, all financial measures we discuss today are non-GAAP, except for
# revenues": the basis of every figure of a call that names none, and what it leaves out.
_NON_GAAP_DEFAULT = re.compile(
    r"\bunless otherwise (?:noted|stated|specified|indicated)\b(?:(?!\bgaap\b).){0,160}?"
    rf"\b(?:are|is|be|on an?|refer(?:ring)? to|discuss(?:ing)?) {_NON}\b"
    r"|\ball\b(?! (?:of )?(?:these|those|such)\b).{0,80}"
    r"\b(?:measures?|metrics?|margins?|figures?|results?)\b(?:(?!\bgaap\b).){0,40}"
    rf"\b(?:are|on an?) {_NON}\b",
    re.IGNORECASE,
)
_EXCEPT = r"\b(?:except|exception|other than)\b"
_CARVED_OUT = re.compile(rf"{_EXCEPT}.*", re.IGNORECASE)
_CARVED_FIRST = re.compile(  # "Other than revenue, all margins are non-GAAP": only revenue
    rf"{_EXCEPT}.*?(?=, (?:all|our|the|financial)\b| (?:are|is|be|on|refer|discuss)\b)",
    re.IGNORECASE,
)
_OPENING = 8  # passages at the start of a call that can hold that statement
# A soft rule names the stored metrics it reads: "marketing_expense, gross_bookings", "revenue".
_STORED_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_ACRONYMS = frozenset({"arr", "nrr", "rpo", "crpo", "npl", "gmv", "tpv", "fcf", "ebitda", "roe"})
_SHAPES = {  # a soft rule's calculation over one such metric -> what its row shows
    "level": "{}",
    "yoy_growth": "{} growth, year over year",
    "yoy_pp": "Change in {} from a year earlier",
    "delta": "Change in {} from the quarter before",
}
AS_READ = "as the thesis line reads it"  # tells a rule's own figures from a row of the same name
# Words of a KPI name that say how or in which currency it is stated, not what it measures.
_STATED = re.compile(
    r"yoy|y|year|over|on|growth|rate|change|gaap|reported|quarterly|net|total|in|terms|basis"
    r"|us|u|s|nt|dollars?|usd|twd|eur|dkk|chf|jpy|brl|cad|gbp|cny"
)
Cell = tuple[float, str, str | None]  # value, cite, unit or currency
Period = tuple[str, str | None]  # period end, period type


@dataclass
class Row:
    """One driver: its cells by quarter end, forward guidance, the thesis bar, the ``CORE_ROWS``
    source it holds (none for a thesis KPI), and the currency behind each rate, by quarter end,
    when the row has more than one."""

    label: str
    cells: dict[str, Cell]
    guided: str = ""
    bar: str = ""
    source: str = ""
    mixed: dict[str, str] = field(default_factory=dict[str, str])


_GROWTH, _GROSS, _OPERATING = ("revenue_yoy@1",), ("gross_margin@1",), ("operating_margin@1",)
_FCF_MARGIN, _CAPEX_PCT = ("fcf_margin@1",), ("capex_intensity@1",)
_DELTA_WORDS = re.compile(
    r"\b(?:change|delta|additions?|net adds?|growth|qoq|yoy|bps|pp)\b", re.IGNORECASE
)
# Each DCF engine's paired assumptions: (label, near-term input, last-year input, where the same
# measure's actuals are: the source with the most recent figure, the first of two as recent, with
# {T} for the ticker). Empty when the issuer reports no such measure. A starting level or a multiple
# has one input only. The MELI and NU keys are those on file (2026-12-26; NU has no credit book
# total there); no holding uses the bank engine, so its loss and cost keys are only expected.
_PATHS: dict[str, tuple[tuple[str, str, str, tuple[str, ...]], ...]] = {
    "fcff": (
        (
            "Operating margin (the model's is before stock compensation)",
            "near_op_margin",
            "terminal_op_margin",
            _OPERATING,
        ),
        (
            "Stock compensation, share of revenue",
            "near_sbc_pct",
            "terminal_sbc_pct",
            ("sbc_pct_revenue@1",),
        ),
    ),
    "meli_sotp": (
        ("Commerce revenue growth", "comm_g_near", "comm_g_term", ()),
        ("Payments revenue growth", "fpay_g_near", "fpay_g_term", ()),
        ("Commerce operating margin", "comm_margin_near", "comm_margin_term", ()),
        ("Payments operating margin", "fpay_margin_near", "fpay_margin_term", ()),
        ("Credit book growth", "cbg_near", "cbg_term", ("yoy@1:kpi:{T}:total_credit_portfolio",)),
        (
            "Credit margin after losses",
            "nimal_near",
            "nimal_term",
            ("kpi:{T}:nimal", "kpi:{T}:nimal_net_interest_margin_after_losses"),
        ),
        ("Operating multiple at the end of the forecast (EBITDA)", "", "op_exit_ebitda_mult", ()),
    ),
    "platform_fcfe": (
        (
            "Customer growth",
            "custg_near",
            "custg_term",
            ("yoy@1:kpi:{T}:total_customers_millions",),
        ),
        (
            "Monthly revenue per active customer, starting level",
            "arpac0",
            "",
            ("kpi:{T}:arpac", "kpi:{T}:monthly_arpac_usd"),
        ),
        (
            "Growth in revenue per active customer",
            "arpacg_near",
            "arpacg_term",
            ("yoy@1:kpi:{T}:arpac", "yoy@1:kpi:{T}:monthly_arpac_usd"),
        ),
        ("Gross margin", "gpm_near", "gpm_term", (*_GROSS, "kpi:{T}:gross_margin")),
        ("Operating costs, share of revenue", "opex_near", "opex_term", ()),
        ("Credit book growth", "cbg_near", "cbg_term", ("yoy@1:kpi:{T}:total_credit_portfolio",)),
        (
            "Return on equity after the forecast",
            "",
            "terminal_roe",
            ("kpi:{T}:roe", "kpi:{T}:roe_annualized_consolidated", "roe_ttm_avg@1"),
        ),
    ),
    "bank_excess_return": (
        ("Loan book growth", "g_near", "g_term", ("yoy@1:kpi:{T}:total_credit_portfolio",)),
        (
            "Net interest margin",
            "nim_near",
            "nim_term",
            ("kpi:{T}:net_interest_margin", "kpi:{T}:nim"),
        ),
        ("Credit losses, share of loans", "cor_near", "cor_term", ("kpi:{T}:cost_of_risk",)),
        ("Costs, share of income", "eff_near", "eff_term", ("kpi:{T}:efficiency_ratio",)),
    ),
    "onon_economic_fcff": (
        ("Revenue growth", "base_growth_1", "base_growth_5", _GROWTH),
        (
            "EBITDA margin",
            "base_ebitda_margin_1",
            "base_ebitda_margin_5",
            ("kpi:{T}:adjusted_ebitda_margin", "kpi:{T}:ebitda_margin"),
        ),
    ),
    "fintech_sotp": (
        ("Lending, multiple of contribution profit", "lending_mult", "", ()),
        ("Financial services, multiple of contribution profit", "fs_mult", "", ()),
        ("Technology platform, multiple of contribution profit", "tech_mult", "", ()),
    ),
    "holdco_sotp": (
        ("Asset management, multiple of fee earnings", "fre_mult", "", ()),
        ("Insurance, multiple of earnings", "bws_mult", "", ()),
        ("Discount on accrued carried interest", "carry_haircut", "", ()),
        ("Discount on private real estate", "ic_re_haircut", "", ()),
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
_FORECAST_YEARS = {  # the rest hold a ``years`` input
    "fcff": dcf.YEARS,
    "onon_economic_fcff": 5,
    **dict.fromkeys(dcf_drivers.ENGINES, dcf_drivers.YEARS),
}


@dataclass
class OwnerModel:
    """What one DCF run assumes, each figure as text the gate reads, with no cite. A path is
    (label, near term, last year, the sources of its actuals)."""

    run_id: int
    set_on: str
    last_year: str  # "Year-10"
    paths: list[tuple[str, str, str, tuple[str, ...]]] = field(
        default_factory=list[tuple[str, str, str, tuple[str, ...]]]
    )
    values: dict[str, str] = field(default_factory=dict[str, str])  # bear, base, bull
    wacc: str = ""
    cost_of_equity: str = ""  # the discount rate of a model with no WACC
    exit_multiple: str = ""
    implied_growth: str = ""  # the growth for ever that the exit multiple needs
    working: bool = False  # True when run is not yet cleared (operating paths only, no FV)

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
    if unit == "bps":
        return f"{value:,.0f} bps"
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


def _claim_currency(claim: Claim) -> str | None:
    """The currency guidance is given in: its unit, or the one currency its quote names beside no
    other rate ("growth of 30% in US dollar terms"), never one named as an effect on the rate."""
    if claim.unit and len(claim.unit) == 3 and claim.unit.isupper():
        return claim.unit
    named = artifacts.currencies_named(claim.quote)
    rates = sum(figure.percent_like for figure in artifacts.figures(claim.quote))
    if len(named) != 1 or rates > 1 + (claim.high is not None) or _FX_EFFECT.search(claim.quote):
        return None
    return named.pop()


def _non_gaap_default(store: KernelStore, document_id: int) -> tuple[bool, str]:
    """Whether a call opens by calling its figures non-GAAP, and its words for those that are
    not."""
    for passage in store.passages(document_id=document_id)[:_OPENING]:
        for sentence in artifacts.sentences(" ".join(str(passage["text"]).split())):
            if stated := _NON_GAAP_DEFAULT.search(sentence):
                first = _CARVED_FIRST.search(sentence, 0, stated.end())
                carved = (first, _CARVED_OUT.search(sentence, stated.end()))
                return True, " ".join(m[0] for m in carved if m)
    return False, ""


def _is_non_gaap_claim(
    store: KernelStore, claim: Claim, doc_defaults: dict[int, tuple[bool, str]]
) -> bool:
    """Whether guidance on a GAAP profit line is a non-GAAP figure: by its own basis, and only when
    it has none by the call's opening statement."""
    from kernel import commitments  # commitments builds on loop, which imports drivers

    said = commitments.claim_basis(claim)
    if said is not None or claim.document_id is None:
        return said == "non_gaap"
    if claim.document_id not in doc_defaults:
        doc_defaults[claim.document_id] = _non_gaap_default(store, claim.document_id)
    default, carved = doc_defaults[claim.document_id]
    words = _PNL_WORDS.get(claim.metric_key) or "|".join(_PNL_WORDS.values())
    return default and not re.search(rf"\b(?:{words})\b", carved, re.IGNORECASE)


def _guided(
    store: KernelStore,
    forward: Sequence[Claim],
    keys: set[str],
    label: str,
    currency: str | None,
    doc_defaults: dict[int, tuple[bool, str]],
) -> str:
    """Most recent forward management guidance claim for a driver row, cited. ``currency`` is
    that of the row's actuals: guidance in another one says so, as does non-GAAP guidance on a
    row of GAAP actuals. ``doc_defaults`` keeps what each call's opening said."""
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
    tags = " (CC)" if (keys & _REPORTED_GROWTH_KEYS) and _CC_QUOTE.search(best.quote) else ""
    if keys & _GAAP_PNL_KEYS and _is_non_gaap_claim(store, best, doc_defaults):
        tags += " (non-GAAP)"
    said = _claim_currency(best) if currency else None
    jump = f" ({said} guidance vs {currency} actuals)" if said and said != currency else ""
    if best.comparator == "range":
        if best.high is None or best.passage_id is None:
            return ""
        return (
            f"{prefix}{shown(best.low, best.unit)}-{shown(best.high, best.unit)}"
            f"{tags} [p:{best.passage_id}]{jump}"
        )
    if best.comparator not in _GUIDE:
        return ""
    return (
        f"{prefix}{_GUIDE[best.comparator]}{shown(best.low, best.unit)}{tags} "
        f"[f:{best.fact_id}]{jump}"
    )


def _known_by(last: str) -> str:
    """The last date that still names the quarter ``last``: a 52/53-week quarter can end a few
    days before the calendar quarter end."""
    return (dt.date.fromisoformat(last) + dt.timedelta(days=facts.FISCAL_WEEK_DAYS)).isoformat()


def _given(claim: Claim, last: str) -> bool:
    """Whether a claim looks past ``last`` and was made by then (a claim uses calendar quarter
    ends for ``made`` and ``target``). An undated claim is left out."""
    known = _known_by(last)
    return claim.target > known and "" < claim.made[:10] <= known


def quarter_ends(store: KernelStore, ticker: str, period_end: str) -> list[str]:
    """The table's quarters, oldest first, as the issuer's own quarter ends."""
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    step = issuers.period_months(ticker)
    wanted = [facts.months_back(period_end, step * n) if n else period_end for n in range(QUARTERS)]
    return [facts.fact_end(store, issuer_id, end) for end in reversed(wanted)]


def owner_model(
    store: KernelStore, ticker: str, on: str | None = None, *, include_working: bool = False
) -> OwnerModel | None:
    """The newest DCF run on or before ``on`` as plain-English assumptions, or None.

    By default only cleared runs are returned. Pass ``include_working=True`` to also return a
    not-yet-cleared working run's operating paths with ``working=True`` and ``values={}`` (fair
    value per share withheld)."""
    from kernel import valuation

    run = dcf.latest(store, ticker, on)
    if run is None:
        return None
    withheld = valuation.dcf_withheld_reason(store, ticker, run)
    if withheld is not None and not include_working:
        return None
    is_working = withheld is not None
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
    model = OwnerModel(
        int(run["id"]), dcf.inputs_as_of(run), last or "last forecast year", working=is_working
    )

    def add(label: str, near: str, term: str, actual: tuple[str, ...] = ()) -> None:
        if near or term:
            model.paths.append((label, near, term, actual))

    names = dcf.segments(inputs)
    # the whole company's actual beside its parts
    if engine == "meli_sotp" or (names and names != ["Total company"]):
        add("Revenue growth, total company", "by segment", "by segment", _GROWTH)
    if engine == "meli_sotp":
        add("Operating margin, total company", "by segment", "by segment", _OPERATING)
    for name in names:
        whole = name == "Total company"
        plain = " ".join(re.sub(r"[_|]", " ", name).split())
        add(
            "Revenue growth" if whole else f"Revenue growth, {plain}",
            text(f"seg:{name}:near"),
            text(f"seg:{name}:term"),
            _GROWTH if whole else (),
        )
    for label, near, term, actual in _PATHS.get(engine, ()):
        add(label, text(near), text(term), actual)
    by_drivers = engine in dcf_drivers.ENGINES
    if by_drivers:
        add("Revenue growth", text("driver_rev_growth_y1"), text("terminal_growth"), _GROWTH)
        add(
            "Gross margin",
            text("driver_gross_margin_y1"),
            text("driver_gross_margin_y10"),
            _GROSS,
        )
        add(
            "Operating margin (GAAP)",
            text("driver_op_margin_y1"),
            text("driver_op_margin_y10"),
            _OPERATING,
        )
        add(
            "Capital spending, share of revenue",
            text("driver_capex_pct_y1"),
            text("driver_capex_pct_y10"),
            _CAPEX_PCT,
        )
        add(
            "Free cash flow margin",
            text("driver_fcf_margin_y1"),
            text("driver_fcf_margin_y10"),
            _FCF_MARGIN,
        )
    if rate := text("wacc"):
        model.wacc = rate
        add("Discount rate (WACC)", rate, rate)
        add("Discount rate, credit book (cost of equity)", text("credit_ke"), text("credit_ke"))
    else:
        rate = model.cost_of_equity = text("ke")
        add("Discount rate (cost of equity, used in place of WACC)", rate, rate)
    by_multiple = engine == "fcff" and inputs.get("terminal_method") == "Exit multiple"
    if by_multiple:
        basis = str(inputs.get("terminal_basis") or "").strip()
        model.exit_multiple = text("exit_multiple")
        add(f"Multiple at the end of the forecast{f' ({basis})' if basis else ''}", "",
            model.exit_multiple)  # fmt: skip
    elif by_drivers:
        mature = inputs.get("company_class") == "mature"  # its value rests on growth for ever
        model.exit_multiple = text("base:exit_multiple")
        add(
            "Multiple at the end of the forecast (EBITDA after stock compensation"
            f"{', for reference' if mature else ''})",
            "",
            model.exit_multiple,
        )
        add("Terminal growth after the forecast", "", text("long_run_g") if mature else "")
    elif engine == "meli_sotp":
        model.exit_multiple = text("op_exit_ebitda_mult")
    if (implied := artifacts.dcf_implied_growth(detail)) is not None:
        model.implied_growth = shown(implied, "ratio")
        add("Implied perpetual growth (what the multiple needs)", "", model.implied_growth)
    key, note = _TERMINAL_G.get(engine, ("", ""))
    note = " (for reference: the value rests on the multiple)" if by_multiple else note
    add(f"Terminal growth after the forecast{note}", "", text(key))
    if not is_working:
        cases = cast(dict[str, dict[str, Any] | None], detail.get("scenarios") or {})
        for case in ("bear", "base", "bull"):  # the base case is the run's own value
            value = (
                run["value"] if case == "base" else (cases.get(case) or {}).get("value_per_share")
            )
            if value is not None:
                model.values[case] = shown(float(value), currency)
    return model


def _table(
    store: KernelStore,
    owner: thesis.Thesis | None,
    heads: Sequence[str],
    rows: Sequence[Sequence[Sequence[str]]],
) -> list[str]:
    """A table of the rows the save gate admits, or nothing. Each row is given as its versions;
    the first that passes is shown."""
    top = ["| " + " | ".join(heads) + " |", "|" + " --- |" * len(heads)]
    kept: list[str] = []
    for versions in rows:
        for cells in versions:
            row = "| " + " | ".join(cells) + " |"
            if not artifacts.check(store, row, owner, require_case=False)[0]:
                kept.append(row)
                break
    return ["", *top, *kept] if kept else []


def _cells(
    store: KernelStore,
    ticker: str,
    source: str,
    periods: Iterable[Period],
    currency: str | None = None,
) -> dict[str, Cell]:
    """The figures of a formula or metric for the periods it has, by period end; those stated in
    ``currency`` when one is given."""
    if "@" in source:
        derived = {
            end: calc.derive(store, ticker, source, end, kind, currency=currency)
            for end, kind in periods
        }
        return {
            end: (got[1].value, f"[f:{got[0]}]", got[1].unit)
            for end, got in derived.items()
            if not isinstance(got, calc.Failure)
        }
    held = calc.series(store, ticker, source, currency)
    return {
        end: (f.value, f.cite, calc.measure(f.unit, f.currency))
        for end, kind in periods
        if (f := held.get((end, kind))) is not None and f.value is not None
    }


def _as_shown(cell: Cell) -> str:
    return shown(cell[0], cell[2])


def _written(cell: Cell | None, basis: str | None = None) -> str:
    named = f" ({basis})" if basis else ""
    return f"{_as_shown(cell)}{named} {cell[1]}" if cell else "n/a"


def dcf_drivers_section(
    store: KernelStore, ticker: str, ends: Sequence[str], rows: Sequence[Row], on: str | None = None
) -> str:
    """The owner's DCF assumptions beside the last fiscal years, the latest quarter and the
    guidance in ``rows``, and (for cleared runs) the bear, base and bull values beside the market
    price, all as of ``on``; ``""`` with no run. Working (not-yet-cleared) runs show operating
    paths only under ``WORKING_MODEL_HEADING`` with fair value withheld."""
    model = owner_model(store, ticker, on) or owner_model(store, ticker, on, include_working=True)
    if model is None:
        return ""
    owner, core = thesis.get(ticker), {row.source: row for row in rows if row.source}
    revenue = calc.series(store, ticker, "fin:revenue")
    quarters = [(e, k) for e, k in revenue if e in ends and issuers.single_period(ticker, k)]
    last_known = _known_by(ends[-1]) if ends else on or dt.date.today().isoformat()
    years = sorted(p for p in revenue if p[1] == "FY" and p[0] <= last_known)[-FISCAL_YEARS:]

    def assumed(text: str) -> str:
        return f"{text} {model.cite}" if re.search(r"\d", text) else text or "n/a"

    def actuals(sources: Sequence[str]) -> tuple[dict[str, Cell], dict[str, Cell], str]:
        """The quarters and fiscal years of the source with the most recent figure; of two as
        recent, the first named. A name no longer reported never hides the one in use. Guidance
        needs no figure on file: the first source that has some gives it."""
        best: tuple[dict[str, Cell], dict[str, Cell]] = ({}, {})
        newest = guide = ""
        for source in (s.replace("{T}", issuers.kernel_ticker(ticker)) for s in sources):
            row = core.get(source)
            found = row.cells if row else _cells(store, ticker, source, quarters)
            annual = _cells(store, ticker, source, years)
            guide = guide or (row.guided if row else "")
            if (last := max((*found, *annual), default="")) > newest:
                best, newest = (found, annual), last
        return *best, guide

    held = [(path, *actuals(path[3])) for path in model.paths]
    years = [year for year in years if any(year[0] in annual for _, _, annual, _ in held)]
    lines: list[list[tuple[str, ...]]] = []
    for (label, near, term, _), cells, annual, guide in held:
        end = max((e for e in cells if e in ends), default="")
        last = f"{_written(cells[end])} ({end})" if end else "n/a"
        past = tuple(_written(annual.get(year)) for year, _ in years)
        model_cells = (assumed(near), assumed(term))
        lines.append(
            [
                (label, *before, last, said, *model_cells)
                for before in dict.fromkeys((past, ("n/a",) * len(past)))
                for said in dict.fromkeys((guide or "n/a", "n/a"))
            ]
        )
    sales = core["fin:revenue"].cells if "fin:revenue" in core else {}
    currency = sales[max(sales)][2] if sales else None
    heading = WORKING_MODEL_HEADING if model.working else MODEL_HEADING
    lead = (
        f"Working model (not yet cleared by independent review; fair value per share is withheld), "
        f"set on {model.set_on}: operating paths are shown for directional audit against "
        f"{ACTUALS} and {GUIDANCE} only."
        if model.working
        else f"{OWNER} are forecasts in the owner's DCF, set on {model.set_on}: not results and "
        "not company guidance."
    )
    out = [
        heading,
        f"{lead} {ACTUALS} show {'fiscal years, then ' if years else ''}the latest "
        "quarter on file"
        f"{f', in {currency}, the reporting currency' if currency not in {None, 'USD'} else ''}. "
        "n/a means not available or not applicable, never zero.",
    ]
    if ends and model.set_on < ends[-1]:
        out[1] += (
            f" Note: the owner's DCF was last updated on {model.set_on}, before the {ends[-1]} "
            "quarter."
        )
    model_heads = (f"{OWNER}: near term", f"{OWNER}: {model.last_year}")
    year_heads = (f"FY{facts.effective_month_end(end).year} actual" for end, _ in years)
    out += _table(store, owner, ("Assumption", *year_heads, ACTUALS, GUIDANCE, *model_heads), lines)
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


def _named(stored: str) -> str:
    """A stored metric name in plain words: ``marketing_expense`` as ``marketing expense``."""
    return " ".join(w.upper() if w in _ACRONYMS else w for w in stored.split("_"))


def _rule_label(rule: thesis.Rule) -> str:
    """The name of a rule's row. The owner's own KPI name stands. A soft rule that names only the
    stored metrics it reads gets words for what it works out of them, or ``""`` for none."""
    parts = [part.strip() for part in rule.kpi_name.split(",")]
    if not all(_STORED_NAME.fullmatch(part) for part in parts):
        return rule.kpi_name
    operation = str((rule.expression or {}).get("operation") or "level")
    names = [_named(part) for part in parts]
    if operation == "ttm_ratio" and len(names) == 2:
        label = f"{names[0]} as a share of {names[1]}, last four quarters"
    elif len(names) == 1 and operation in _SHAPES:
        label = _SHAPES[operation].format(names[0])
    else:
        return ""
    return label[:1].upper() + label[1:]


@dataclass
class _Judged:
    """The quarters the thesis rules of one KPI were judged on, and the bars the text cites."""

    rule: thesis.Rule
    label: str
    cells: dict[str, Cell] = field(default_factory=dict[str, Cell])
    bars: list[str] = field(default_factory=list[str])


def _judged(
    store: KernelStore, ticker: str, ends: Sequence[str], owner: thesis.Thesis | None, body: str
) -> list[_Judged]:
    out: dict[str, _Judged] = {}
    for end in ends if owner else ():
        for verdict in thesis.check(store, ticker, end, owner, write=False):
            rule = owner.rules.get(verdict.rule_id) if owner else None
            if rule is None or rule.children:
                continue
            label = _rule_label(rule)
            kpi = out.setdefault(label or rule.rule_id, _Judged(rule, label))
            for quarter, _, value, fact_id in verdict.quarters:
                kpi.cells.setdefault(quarter, (value, f"[f:{fact_id}]", verdict.unit))
            cite = f"[t:{rule.rule_id}]"
            word = _WORD.get(rule.comparator, rule.comparator)
            bar = f"{word} {shown(rule.threshold, rule.unit)} {cite}"
            if cite in body and bar not in kpi.bars:  # the writer states that rule's verdict
                kpi.bars.append(bar)
    return list(out.values())


def reconcile_currency_label(label: str, currency: str | None) -> tuple[str, str | None]:
    """``label`` naming the currency its figures are in, and the other currency it named, if any:
    ``Revenue YoY Growth (USD)`` over TWD growth gives ``Revenue YoY Growth (TWD)`` and USD."""
    named = artifacts.currencies_named(label)
    if currency is None or len(named) != 1 or currency in named:
        return label, None
    said = named.pop()
    return artifacts.in_currency(label, said, currency), said


def _fact_ids(cells: Mapping[str, Cell]) -> list[int]:
    return [int(cite.strip("[]").partition(":")[2]) for _, cite, _ in cells.values()]


def _measures(name: str) -> tuple[frozenset[str], bool]:
    """What a KPI name measures, without its currency or how it is stated, and whether it is a
    growth rate."""
    words = re.findall(r"[a-z]+", name.lower())
    what = {"revenue" if w == "sales" else w for w in words if not _STATED.fullmatch(w)}
    return frozenset(what), not {"growth", "yoy"}.isdisjoint(words)


def _other_currency(
    store: KernelStore,
    ticker: str,
    name: str,
    source: str | None,
    periods: Sequence[Period],
    currency: str,
) -> dict[str, Cell]:
    """The measure ``name`` in ``currency``, for two quarters or more: calculated from the
    figures the issuer states in it, else a KPI it states under that name and currency."""
    found = _cells(store, ticker, source, periods, currency) if source else {}
    if len(found) >= 2:
        return found
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    for key, label in store.metric_labels(issuer_id, "kpi:"):
        text = f"{key.rpartition(':')[2].replace('_', ' ')} {label}"
        stated = currency in artifacts.currencies_named(text.upper())
        if stated and _measures(text) == _measures(name):
            found = _cells(store, ticker, key, periods)
            if len(found) >= 2:
                return found
    return {}


def _rows(store: KernelStore, ticker: str, ends: Sequence[str], body: str) -> list[Row]:
    """The core rows, each with the row in a second currency that a rule asks for, then the
    thesis KPIs no core row holds."""
    from kernel import commitments  # commitments builds on loop, which imports drivers

    claims = commitments.claims(store, ticker, every=True)  # a later restatement hides none
    forward = [c for c in claims if ends and _given(c, ends[-1])]
    doc_defaults: dict[int, tuple[bool, str]] = {}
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
    periods: list[Period] = [*period_types.items()]
    core = [
        Row(
            label,
            _cells(store, ticker, key, periods)
            if "@" in key
            else {
                f.period_end: (float(f.value or 0.0), f.cite, calc.measure(f.unit, f.currency))
                for f in quarters
                if f.metric_key == key
            },
            source=key,
        )
        for label, key in CORE_ROWS
    ]
    kpis = _judged(store, ticker, ends, thesis.get(ticker), body)
    ids = [i for held in (*core, *kpis) for i in _fact_ids(held.cells)]
    bases = calc.basis_currencies(store, sorted(set(ids)))
    stored = {int(row["id"]): row for row in store.facts_by_id(sorted(set(ids)))}

    def currencies(cells: Mapping[str, Cell]) -> tuple[str | None, dict[str, str]]:
        """The one currency the figures of a row are in or grow in; None for a margin. With more
        than one, the currency of each rate by quarter end: an amount shows its own."""
        known = {
            end: bases[i]
            for end, i in zip(cells, _fact_ids(cells), strict=True)
            if i in bases
            and calc.currency_sensitive(str(stored[i]["metric_key"]), stored[i]["unit"])
        }
        if len(set(known.values())) < 2:
            return next(iter(known.values()), None), {}
        return None, {end: c for end, c in known.items() if cells[end][2] in calc.PROPORTIONS}

    beside: dict[str, dict[str, Row]] = {}  # core source -> its rows in another currency
    thesis_rows: list[Row] = []
    plain = {row.source: row.label for row in core}
    for row in core:
        currency, row.mixed = currencies(row.cells)
        key = calc.metric_key(row.source) if "@" in row.source else row.source
        row.guided = _guided(store, forward, {key}, row.label, currency, doc_defaults)
        if currency not in {None, "USD"}:
            row.label += f" ({currency})"
    named = {label: row for row in core for label in (plain[row.source], row.label)}

    def join(held: Row, row: Row) -> None:
        held.bar = "; ".join(filter(None, (held.bar, row.bar)))
        held.guided = held.guided or row.guided

    def place(row: Row) -> None:
        """A thesis row of its own, unless the row that has its name shows the same figures: that
        one takes its bar. Other figures under a name in use are shown only for a cited bar."""
        held = named.get(row.label)
        if held is None:
            named[row.label] = row
            thesis_rows.append(row)
        elif all(
            end in held.cells and _as_shown(held.cells[end]) == _as_shown(cell)
            for end, cell in row.cells.items()
            if end in ends
        ):
            join(held, row)
        elif row.bar:
            place(replace(row, label=f"{row.label}, {AS_READ}"))

    for kpi in kpis:
        held = [stored[i] for i in _fact_ids(kpi.cells)]
        name, (currency, mixed) = kpi.label, currencies(kpi.cells)
        keys, guided_as = {str(row["metric_key"]) for row in held}, kpi.rule.kpi_name
        guided = _guided(store, forward, keys, guided_as, currency, doc_defaults)
        bar = "; ".join(kpi.bars)
        shared = [end for end in ends if end in kpi.cells]
        twin = next(
            (
                row
                for row in core
                if shared
                and all(e in row.cells and row.cells[e][1] == kpi.cells[e][1] for e in shared)
            ),
            None,
        )
        if bar and not name and kpi.rule.kpi_name:  # no words for its calculation, yet cited
            read = " and ".join(_named(part.strip()) for part in kpi.rule.kpi_name.split(","))
            name = f"{read[:1].upper()}{read[1:]}, {AS_READ}"
        if name and keys and not _DELTA_WORDS.search(name):
            if all(k.startswith("calc:delta:") or ":delta@1:" in k for k in keys):
                name = f"{name}, QoQ change"
            elif all(k.startswith("calc:yoy_delta:") or ":yoy_delta@1:" in k for k in keys):
                name = f"{name}, YoY change"
        label, said = reconcile_currency_label(name, currency)
        row = Row(label, kpi.cells, guided, bar, mixed=mixed)
        if twin is not None:  # one figure, one row
            join(twin, row)
        elif name:
            place(row)
        else:
            continue
        if said is None:
            continue
        formulas = {str(row["formula_id"]) for row in held if row["formula_id"]}
        source = twin.source if twin else formulas.pop() if len(formulas) == 1 else None
        cells = _other_currency(store, ticker, name, source, periods, said)
        if cells:
            if twin is None:
                place(Row(name, cells))
            else:
                label = f"{plain[twin.source]} ({said})"
                beside.setdefault(twin.source, {}).setdefault(label, Row(label, cells))
    out = [r for row in core for r in (row, *beside.get(row.source, {}).values())]
    return [*out, *thesis_rows]


def _priced_on(store: KernelStore, ticker: str, ends: Sequence[str]) -> dt.date | None:
    """The day a readout of the last quarter is priced (``loop.priced_on``), so a past quarter's
    table never shows a later model or price. None: the print date is not on file."""
    from kernel import loop  # loop imports drivers

    issuer_id, today = store.issuer_id(ticker), dt.date.today()
    return loop.priced_on(store, issuer_id, ends[-1], today) if issuer_id and ends else today


def owner_dcf_evidence(model: OwnerModel) -> dict[str, Any]:
    """Compact owner-DCF evidence block shared by readouts and pre-briefs."""
    return {
        "cite": model.cite,
        "set_on": model.set_on,
        "last_year": model.last_year,
        "wacc": model.wacc,
        "cost_of_equity": model.cost_of_equity,
        "paths": [{"label": lbl, "near": near, "term": term} for lbl, near, term, _ in model.paths],
        "values": dict(model.values),
        "exit_multiple": model.exit_multiple,
        "implied_growth": model.implied_growth,
    }


def owner_dcf_topic_hint(od: Mapping[str, Any]) -> str:
    """Accurate false-absence hint for both ``owner_dcf_evidence`` and ``research._owner_dcf``."""
    vals = od.get("values") or od.get("fair_value_per_share")
    return f"owner DCF {od.get('cite')} is stored (cleared: {vals})"


def _next_quarter_consensus(
    store: KernelStore, ticker: str, ends: Sequence[str], day: dt.date | None
) -> tuple[str, dict[str, str]]:
    """Dated third-party Q+1 consensus revenue cell keyed by ``CORE_ROWS`` source.
    Consensus EPS is intentionally omitted here so non-GAAP Street EPS never mixes into the
    GAAP diluted-EPS row; revenue is omitted when its currency is unknown."""
    if not ends or day is None:
        return "", {}
    next_end = facts.months_back(ends[-1], -issuers.period_months(ticker))
    as_of = day.isoformat()
    out: dict[str, str] = {}
    found = store.series(
        f"consensus:{issuers.kernel_ticker(ticker)}:revenue_q:{next_end}",
        end=as_of,
        latest_only=True,
    )
    if found and found[0]["value"] is not None and found[0]["currency"]:
        row = found[0]
        out["fin:revenue"] = f"{shown(float(row['value']), str(row['currency']))} [s:{row['id']}]"
    return (next_end, out) if out else ("", {})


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
    next_q_end, next_q_cons = _next_quarter_consensus(store, ticker, ends, day)
    kept: list[tuple[str, list[str], str, str, str]] = []

    def admitted(*cells: str) -> bool:
        line = "| " + " | ".join(cells) + " |"
        return not artifacts.check(store, line, owner, require_case=False)[0]

    for row in rows:
        if sum(end in row.cells for end in ends) < 2:
            continue
        marks = [_written(row.cells.get(end), row.mixed.get(end)) for end in ends]
        guided = row.guided if row.guided and admitted(row.label, row.guided) else ""
        cons_raw = next_q_cons.get(row.source, "")
        cons = cons_raw if cons_raw and admitted(row.label, cons_raw) else ""
        for bar in dict.fromkeys((row.bar, "")):  # a refused bar never costs a row its figures
            if admitted(row.label, *marks, bar):
                kept.append((row.label, marks, cons, guided, bar))
                break
    if not kept:
        return f"{HEADING}\n{model}" if model else ""
    show_cons = any(c for _, _, c, _, _ in kept)
    show_guided = any(g for _, _, _, g, _ in kept)
    lines = [
        f"| {label} | "
        + " | ".join(
            [
                *marks,
                *([cons or "n/a"] if show_cons else []),
                *([guided] if show_guided else []),
                bar,
            ]
        )
        + " |"
        for label, marks, cons, guided, bar in kept
    ]
    cons_col = f"Consensus ({next_q_end})"
    cols = [
        *ends,
        *([cons_col] if show_cons else []),
        *([GUIDANCE] if show_guided else []),
        "Thesis line",
    ]
    head = "| Driver | " + " | ".join(cols) + " |"
    rule = "|" + " --- |" * (len(cols) + 1)
    note = f"{ACTUALS} by quarter. Reported and derived figures; n/a means unavailable, not zero."
    if show_cons:
        note += f" {cons_col} is third-party consensus, not a result or guidance."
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
