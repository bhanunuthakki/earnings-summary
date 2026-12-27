"""``dcf_tabs_other``: the Model and Valuation rows of every model that is not a driver model.

Each engine of ``dcf`` keeps its own math. A ``Kind`` says in words what its inputs, yearly lines
and figures are and where they go; the functions below write the same sections as
``dcf_tabs_driver`` from it. A section the model has no figure for holds one ``n/a`` row with the
reason. A carried value without a model (``legacy_value``) shows that value and nothing else.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from kernel import dcf, dcf_drivers, dcf_onon
from kernel.dcf_book import COMPARISON, FORECAST, Look, formula
from kernel.dcf_cells import X, iff, section, vmax
from kernel.dcf_draft import ACTIVE, CASE_COL, CASES, Draft, year_col
from kernel.dcf_tabs import (
    CASE_HEADS,
    UNWEIGHTED,
    Axis,
    allowed_row,
    by_case,
    change_of,
    discounted,
    headline,
    in_use,
    link,
    order_row,
    percentiles,
    scalar,
    solved,
    stored_rows,
    table,
    value_rows,
)
from kernel.dcf_terminal import FADE_YEARS, LONG_RUN_G, RONIC

__all__ = ["TITLES", "headline"]

LEGACY = "legacy_value"
TITLES = {
    "fcff": "Free cash flow to the firm after stock compensation",
    "meli_sotp": "Commerce and payments with a credit book",
    "platform_fcfe": "Customers and revenue per customer to free cash flow to equity",
    "holdco_sotp": "Net asset value of a holding company",
    "bank_excess_return": "Excess return on the equity of a bank",
    "fintech_sotp": "Sum of the parts of a lender",
    "onon_economic_fcff": "Five-year economic free cash flow",
    LEGACY: "Carried value without a model",
}
NO_MODEL = "No model is stored"
_M, _V = "Model", "Valuation"
MODEL_SECTIONS = {
    1: "1. Business drivers",
    2: "2. Revenue build",
    3: "3. Income statement",
    4: "4. Cash flow and owner free cash flow",
    5: "5. Capital structure and shares",
}


@dataclass(frozen=True)
class Given:
    """An input: a yellow cell the owner may change (``owner``), or a typed fact. ``cross`` marks
    one that only a test uses; an ``optional`` one has a row only when the run states it."""

    key: str
    label: str
    fmt: str = "n"
    note: str | None = None
    owner: bool = True
    default: Any = None
    optional: bool = False
    cross: bool = False
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Figure:
    """A line the engine works out."""

    name: str
    label: str
    fmt: str = "n"
    note: str | None = None


@dataclass(frozen=True)
class Stream:
    """A yearly flow, the row of its discount rate and the line of its present value."""

    flow: str
    words: str
    rate: str
    present: str
    kept: str = "present value"  # what that line is, in words
    note: str | None = None


@dataclass(frozen=True)
class Kind:
    market: tuple[Given, ...]
    steps: tuple[Figure, ...]
    rates: tuple[Given | Figure, ...] = ()
    ends: tuple[Given, ...] = ()  # inputs of the terminal value that all cases share
    moved: tuple[Given, ...] = ()  # base inputs of Model that the bear and bull case move
    moved_ends: tuple[Given, ...] = ()  # the same for the terminal value, on Valuation
    shared: tuple[Given, ...] = ()
    opening: tuple[Given, ...] = ()
    paths: tuple[Given, ...] = ()  # inputs each case states for each year
    own: tuple[Given, ...] = ()  # inputs each case states once
    own_ends: tuple[Given, ...] = ()
    lines: Mapping[int, tuple[Figure, ...]] = field(default_factory=dict[int, tuple[Figure, ...]])
    worked: tuple[Figure, ...] = ()  # figures of a case that Model shows once
    streams: tuple[Stream, ...] = ()
    checks: tuple[Figure, ...] = ()
    revenue: tuple[str, tuple[str, ...]] | None = None  # the line and its opening balances
    reported: Mapping[str, str] = field(default_factory=dict[str, str])  # line: reported line
    why: Mapping[str, str] = field(default_factory=dict[str, str])  # reasons for absent figures


def _fact(key: str, label: str, fmt: str = "n", note: str | None = None, **how: Any) -> Given:
    return Given(key, label, fmt, note, owner=False, **how)


_PRICE = _fact("price", "Price per share (US$)", "usd")
_ADR = _fact("adr_ratio", "Ordinary shares per quoted share", "d2", optional=True)
_FX = _fact("fx_to_usd", "US$ per unit of reporting currency", "d3", optional=True)
_TREASURY = _fact("risk_free_rate", "Treasury yield", "p2", optional=True)
_BETA = Given("beta", "Beta", "d2", optional=True)
_PREMIUM = Given("equity_risk_premium", "Equity risk premium", "p2", optional=True)
_COUNTRY = Given("country_risk_premium", "Country risk premium", "p2")
_COUNTRY_STATED = dataclasses.replace(_COUNTRY, optional=True)
_KE = Figure("ke", "Cost of equity", "p2")
_LENGTH = _fact("years", "Forecast years", "n", "A change needs a new run: it changes the rows")
_SWITCH = "1 builds the rate from the rows above; 0 uses the stated rate"
_EQUITY = Figure("equity_value_m", "Equity value")
_UNUSED = "The run holds it, but no formula of this model uses it"


def _pair(key: str, label: str, fmt: str = "p") -> tuple[Given, Given]:
    """An input with a first-year and a last-year level."""
    first, last = f"{label}, first year", f"{label}, last year"
    return Given(f"{key}_near", first, fmt), Given(f"{key}_term", last, fmt)


def _fcff(i: Mapping[str, Any]) -> Kind:
    names = dcf.segments(i)
    gaap = i.get("margin_basis") == "gaap"
    grow = [Given(f"seg:{s}:near", f"{s}: revenue growth, first year", "p") for s in names]
    fade = [Given(f"seg:{s}:term", f"{s}: revenue growth, last year", "p") for s in names]
    note = "Before stock compensation (ex_sbc), or after it (gaap)"
    added_back = "Before stock compensation; reported years are GAAP plus SBC and amortization only"
    spread = "Spread of the random trials"
    trials = (
        ("cagr", "revenue growth", "p2"),
        ("margin", "operating margin", "p2"),
        ("wacc", "cost of capital", "p2"),
        ("exit", "exit multiple", "x1"),
    )
    check_why = "Used by the tests of the exit multiple only"
    check_inputs = (
        Given(
            "ronic",
            "Return on new capital after the forecast",
            "p",
            check_why,
            default=RONIC,
            cross=True,
        ),
        Given(
            "long_run_g",
            "Growth in the long run",
            "p",
            check_why,
            default=LONG_RUN_G,
            cross=True,
        ),
        Given(
            "fade_years",
            "Years for growth to fade",
            "n",
            check_why,
            default=FADE_YEARS,
            cross=True,
        ),
    )
    has_ytd = i.get("ytd:fcf_m") is not None
    return Kind(
        market=(
            _fact("valuation_date", "Valuation date", "date", optional=True),
            _fact("balance_date", "Balance sheet date", "date", optional=True),
            _fact("fiscal_year_end", "End of the first forecast year", "date", optional=True),
            _PRICE,
            _fact("diluted_shares_m", "Diluted shares (millions)", "d1"),
            _ADR,
            _FX,
            _fact("cash_m", "Cash and investments"),
            _fact("total_debt_m", "Funded debt"),
        ),
        rates=(
            _TREASURY,
            _BETA,
            _PREMIUM,
            _COUNTRY,
            Figure("cost_of_equity", "Cost of equity", "p2"),
            _fact("cost_of_debt", "Cost of debt before tax", "p2"),
            Figure("market_cap_m", "Market value of equity"),
            Figure("equity_weight", "Equity, share of debt and market value", "p"),
            Given(
                "wacc_override",
                "Stated cost of capital",
                "p2",
                "It replaces the rate built from the rows above; 0 uses that rate",
                optional=True,
            ),
            Figure("wacc", "Weighted cost of capital", "p2"),
        ),
        ends=(
            Given(
                "terminal_method",
                "Terminal method",
                "text",
                options=("Exit multiple", "Perpetuity"),
            ),
            Given(
                "terminal_basis",
                "Measure the exit multiple is applied to",
                "text",
                optional=True,
                options=dcf.BASES,
            ),
            *check_inputs,
            *(
                _fact(f"mc_sd:{k}", f"{spread}: {words}", fmt, default=dcf.MC_SD[k], cross=True)
                for k, words, fmt in trials
            ),
        ),
        moved=(
            *grow,
            *fade,
            Given("near_op_margin", "Operating margin, first year", "p"),
            Given("terminal_op_margin", "Operating margin, last year", "p"),
        ),
        moved_ends=(
            Given("exit_multiple", "Exit multiple", "x1"),
            Given("terminal_growth_g", "Growth for ever after the forecast", "p2"),
        ),
        shared=(
            Given("growth_fade_curvature", "Curve of the growth fade", "d2", default=2.0),
            Given("consensus_years", "Year in which the margin reaches its last level"),
            Given(
                "margin_basis",
                "Basis of the operating margin",
                "text",
                note,
                default="ex_sbc",
                options=dcf.MARGIN_BASES,
            ),
            Given("near_sbc_pct", "Stock compensation, share of revenue, first year", "p"),
            Given("terminal_sbc_pct", "Stock compensation, share of revenue, last year", "p"),
            Given("tax_rate", "Tax rate", "p"),
            Given("da_ratio", "Depreciation, share of revenue", "p"),
            Given("capex_y1_m", "Capital expenditure, first year"),
            Given("terminal_capex_da", "Capital expenditure over depreciation, last year", "d2"),
            Given(
                "nwc_pct",
                "Working capital, share of added revenue",
                "p2",
                "The model's own rate unless the run states one",
                default=dcf.NWC_PCT,
            ),
        ),
        opening=(
            *(_fact(f"seg:{s}:base", f"{s}: revenue, last year") for s in names),
            _fact(
                "ytd:quarters", "Quarters of the first year already reported", "d1", optional=True
            ),
            _fact(
                "ytd:fcf_m",
                "Free cash flow already reported in the first year",
                "n",
                "Subtracted from Year-1 discounted flow",
                optional=True,
            ),
        ),
        lines={
            2: (
                *(Figure(f"revenue:{s}", s) for s in names),
                Figure("revenue", "Revenue"),
            ),
            3: (
                Figure("op_margin", "Operating margin", "p"),
                Figure("ebit", "Operating income", "n", None if gaap else added_back),
                Figure(
                    "sbc", "Stock compensation after tax", "n", "Charged once; never added back"
                ),
            ),
            4: (
                Figure("da", "Depreciation"),
                Figure("capex", "Capital expenditure"),
                Figure("fcf", "Free cash flow after stock compensation"),
            ),
        },
        worked=(
            Figure("near_sbc", "Stock compensation charged, first year", "p"),
            Figure("terminal_sbc", "Stock compensation charged, last year", "p"),
            Figure("capex_da_y1", "Capital expenditure over depreciation, first year", "d2"),
        ),
        streams=(
            Stream(
                "fcf_to_come" if has_ytd else "fcf",
                "Free cash flow still to come" if has_ytd else "Free cash flow",
                "wacc",
                "pv_fcf",
            ),
        ),
        steps=(
            Figure("pv_flows", "Present value of the ten years"),
            Figure("terminal_ebit", "Operating income after stock compensation, last year"),
            Figure("terminal_metric", "Measure the terminal value is built on"),
            Figure("terminal_multiple", "Multiple of that measure", "x1"),
            Figure("pv_terminal", "Present value of the terminal value"),
            Figure("terminal_share", "Terminal value, share of operating value", "p0"),
            Figure("operating_value_m", "Operating value"),
            Figure("equity_value_m", "Equity value", "n", "With cash, less debt"),
            Figure(
                "value_per_share_reporting", "Value per ordinary share, reporting currency", "d2"
            ),
        ),
        revenue=("revenue", tuple(f"seg:{s}:base" for s in names)),
        reported={
            "revenue": "revenue",
            "ebit": "operating_income" if gaap else "adjusted_operating_income",
            "da": "depreciation",
            "capex": "capex",
        },
        why={
            "section 1": "The model starts from revenue growth, shown in section 2",
            "section 5": "The model holds cash, debt and shares at their dates in Valuation",
        },
    )


_MELI = Kind(
    market=(
        _PRICE,
        _fact("shares", "Shares (millions)", "d1"),
        _fact("net_cash", "Net cash outside the credit book"),
        _LENGTH,
    ),
    rates=(
        _TREASURY,
        _PREMIUM,
        _COUNTRY_STATED,
        Given("beta_op", "Beta, commerce and payments", "d2", optional=True),
        Given("beta_credit", "Beta, credit book", "d2", optional=True),
        Given("derive_capm", "Build the rates from beta", "n", _SWITCH, optional=True),
        Given("wacc", "Stated cost of capital, commerce and payments", "p2"),
        Given("credit_ke", "Stated cost of equity, credit book", "p2"),
        Figure("wacc", "Cost of capital, commerce and payments", "p2"),
        Figure("credit_ke", "Cost of equity, credit book", "p2"),
    ),
    ends=(
        Given("credit_terminal_roe", "Return on equity of the credit book after the forecast", "p"),
        Given("g_term", "Growth for ever, commerce and payments", "p2", _UNUSED, cross=True),
    ),
    moved=(
        *_pair("comm_g", "Commerce revenue growth"),
        *_pair("fpay_g", "Payments revenue growth"),
        *_pair("cbg", "Credit book growth"),
        *_pair("comm_margin", "Commerce operating margin"),
        *_pair("fpay_margin", "Payments operating margin"),
        *_pair("nimal", "Credit margin after losses"),
    ),
    moved_ends=(
        Given("op_exit_ebitda_mult", "Exit multiple of EBITDA, commerce and payments", "x1"),
        Given("credit_g_term", "Growth for ever, credit book", "p2"),
    ),
    shared=(
        Given("tax", "Tax rate", "p"),
        *_pair("capex_pct", "Capital expenditure, share of revenue"),
        Given("da_pct", "Depreciation, share of revenue", "p"),
        Given("nwc_pct", "Working capital, share of added revenue", "p2"),
        Given("cap_ratio", "Equity held against the credit book", "p"),
        Given("credit_opex_ratio", "Operating cost, share of the credit book", "p"),
    ),
    opening=(
        _fact("comm_rev0", "Commerce revenue, last year"),
        _fact("fpay_rev0", "Payments revenue, last year"),
        _fact("cb0", "Credit book"),
    ),
    lines={
        1: (
            Figure("comm_g", "Commerce revenue, growth", "p"),
            Figure("fpay_g", "Payments revenue, growth", "p"),
            Figure("cbg", "Credit book, growth", "p"),
        ),
        2: (
            Figure("commerce_revenue", "Commerce revenue"),
            Figure("fintech_revenue", "Payments revenue"),
            Figure(
                "operating_revenue", "Commerce and payments revenue", "n", "Without credit revenue"
            ),
        ),
        3: (
            Figure("comm_margin", "Commerce operating margin", "p"),
            Figure("fpay_margin", "Payments operating margin", "p"),
            Figure("operating_ebit", "Operating income, commerce and payments"),
            Figure("nimal", "Credit margin after losses", "p"),
            Figure("credit_net_income", "Net income, credit book"),
        ),
        4: (
            Figure("operating_fcff", "Free cash flow, commerce and payments"),
            Figure("credit_fcfe", "Free cash flow to equity, credit book"),
        ),
        5: (Figure("credit_book", "Credit book, year end"),),
    },
    streams=(
        Stream("operating_fcff", "Commerce and payments", "wacc", "pv_operating"),
        Stream("credit_fcfe", "Credit book", "credit_ke", "pv_credit"),
    ),
    steps=(
        Figure("operating_terminal_m", "Present value of the exit, commerce and payments"),
        Figure("operating_ev_m", "Value of commerce and payments"),
        Figure("credit_terminal_m", "Present value of the terminal value, credit book"),
        Figure("credit_equity_value_m", "Value of the equity in the credit book"),
        _EQUITY,
    ),
    revenue=("operating_revenue", ("comm_rev0", "fpay_rev0")),
    why={"reverse": "The run stores no second method for this model type"},
)

_SECOND = "Used by the second method only"
_PLATFORM = Kind(
    market=(_PRICE, _fact("shares", "Shares (millions)", "d1"), _LENGTH),
    rates=(
        _TREASURY,
        _BETA,
        _PREMIUM,
        _COUNTRY_STATED,
        Given("derive_ke_capm", "Build the rate from beta", "n", _SWITCH, optional=True),
        Given("ke", "Stated cost of equity", "p2"),
        _KE,
    ),
    ends=(Given("exit_pe", "Price over earnings at the end", "x1", "A test only", cross=True),),
    moved=(
        *_pair("custg", "Customers, growth"),
        *_pair("arpacg", "Revenue per active customer, growth"),
        *_pair("gpm", "Gross margin"),
    ),
    moved_ends=(
        Given("terminal_roe", "Return on new equity after the forecast", "p"),
        Given("g_term", "Growth for ever after the forecast", "p2"),
    ),
    shared=(
        Given("activity", "Active customers, share of all", "p"),
        *_pair("opex", "Operating cost, share of revenue"),
        Given("tax", "Tax rate", "p"),
        *_pair("cbg", "Credit book growth"),
        Given("cap_ratio", "Equity held against the credit book", "p"),
    ),
    opening=(
        _fact("cust0", "Customers (millions)", "d1"),
        _fact("arpac0", "Monthly revenue per active customer (US$)", "d2"),
        _fact("cb0", "Credit book"),
        _fact("eq0", "Book equity"),
    ),
    lines={
        1: (
            Figure("custg", "Customers, growth", "p"),
            Figure("customers_m", "Customers, year end (millions)", "d1"),
            Figure("arpacg", "Revenue per active customer, growth", "p"),
            Figure("arpac", "Monthly revenue per active customer (US$)", "d2"),
        ),
        2: (Figure("revenue", "Revenue"),),
        3: (
            Figure("gpm", "Gross margin", "p"),
            Figure("gross_profit", "Gross profit"),
            Figure("opex", "Operating cost, share of revenue", "p"),
            Figure("net_income", "Net income"),
        ),
        4: (Figure("fcfe", "Free cash flow to equity"),),
        5: (
            Figure("cbg", "Credit book, growth", "p"),
            Figure("credit_book", "Credit book, year end"),
            Figure("book_equity", "Book equity, year end", "n", _SECOND),
            Figure("pv_excess", "Return over the cost of equity, present value", "n", _SECOND),
        ),
    },
    streams=(Stream("fcfe", "Free cash flow to equity", "ke", "pv_fcfe"),),
    steps=(
        Figure("pv_flows", "Present value of the forecast years"),
        Figure("pv_terminal", "Present value of the terminal value"),
        _EQUITY,
    ),
    checks=(
        Figure("pv_terminal_excess", "Present value of excess returns after the forecast"),
        Figure("by_excess", "Value per share by excess return on equity", "usd"),
        Figure("by_exit_pe", "Value per share by price over earnings at the end", "usd"),
    ),
    revenue=("revenue", ()),
    reported={"revenue": "revenue", "gross_profit": "gross_profit", "net_income": "net_income"},
)

_BANK = Kind(
    market=(
        _PRICE,
        _fact("shares", "Ordinary shares (millions)", "d1"),
        dataclasses.replace(_ADR, optional=False),
        dataclasses.replace(_FX, optional=False),
        _LENGTH,
    ),
    rates=(
        dataclasses.replace(_TREASURY, optional=False),
        dataclasses.replace(_BETA, optional=False),
        dataclasses.replace(_PREMIUM, optional=False),
        _COUNTRY,
        _KE,
    ),
    ends=(Given("exit_pe", "Price over earnings at the end", "x1", _UNUSED, cross=True),),
    moved=(*_pair("g", "Loan book growth"), *_pair("nim", "Net interest margin")),
    moved_ends=(Given("g_terminal", "Growth for ever after the forecast", "p2"),),
    shared=(
        Given("ea_mult", "Earning assets over the loan book", "d2"),
        *_pair("fee", "Fees, share of the loan book"),
        *_pair("cor", "Credit losses, share of the loan book"),
        *_pair("eff", "Operating cost, share of income"),
        *_pair("pay", "Dividends, share of net income"),
        Given("tax", "Tax rate", "p"),
    ),
    opening=(
        _fact("book", "Loan book"),
        _fact("earning_assets", "Earning assets"),
        _fact("equity", "Book equity"),
    ),
    lines={
        1: (
            Figure("g", "Loan book, growth", "p"),
            Figure("book", "Loan book, year end"),
            Figure("earning_assets", "Earning assets, year end"),
        ),
        2: (
            Figure("nim", "Net interest margin", "p"),
            Figure("net_interest_income", "Net interest income"),
            Figure("fee", "Fees, share of the loan book", "p"),
            Figure("fees", "Fees"),
        ),
        3: (
            Figure("cor", "Credit losses, share of the loan book", "p"),
            Figure("eff", "Operating cost, share of income", "p"),
            Figure("net_income", "Net income"),
            Figure("roe", "Return on average equity", "p"),
        ),
        4: (Figure("pay", "Dividends, share of net income", "p", "A bank has no owner cash flow"),),
        5: (Figure("equity", "Book equity, year end"),),
    },
    streams=(Stream("", "Return over the cost of equity", "ke", "pv_excess"),),
    steps=(
        Figure("pv_terminal", "Present value of excess returns after the forecast"),
        Figure("equity_value_m", "Equity value", "n", "Book equity with all excess returns"),
        Figure("value_per_share_reporting", "Value per ordinary share, reporting currency", "d2"),
    ),
    reported={"net_income": "net_income"},
    why={"reverse": "The run stores no second method for this model type"},
)

_PARTS = "The parts are valued by multiples, so there is no yearly forecast"
_HOLDCO = Kind(
    market=(_PRICE, _fact("shares_m", "Shares (millions)", "d1")),
    moved=(
        Given("carry_accrued_gross", "Carried interest earned, not yet paid", "d2"),
        Given("carry_haircut", "Discount on that carried interest", "p"),
        Given("carry_future_net_annual", "Future carried interest a year", "d2"),
        Given("ic_private", "Private and property investments", "d2"),
        Given("ic_re_haircut", "Discount on those investments", "p"),
    ),
    shared=(
        Given("carry_legacy_margin", "Part of earned carried interest that is kept", "p"),
        Given("carry_future_mult", "Multiple of future carried interest", "x1"),
        Given("carry_tax", "Tax on carried interest", "p"),
        Given("bam_fre", "Fee earnings of the asset manager", "d2"),
        Given("fre_mult", "Multiple of fee earnings", "x1"),
        Given("bn_own", "Share of the asset manager that is owned", "p"),
        Given("bws_de", "Insurance earnings", "d2"),
        Given("bws_mult", "Multiple of insurance earnings", "x1"),
        Given("ic_listed", "Listed investments", "d2"),
        Given("corp_recourse_debt", "Corporate debt", "d2"),
        Given("corp_preferred", "Preferred shares", "d2"),
        Given("corp_overhead_pv", "Present value of corporate costs", "d2"),
    ),
    steps=(
        Figure("asset_management_b", "Asset management (US$ billions)", "d2"),
        Figure("carry_b", "Carried interest (US$ billions)", "d2"),
        Figure("insurance_b", "Insurance (US$ billions)", "d2"),
        Figure("invested_capital_b", "Investments (US$ billions)", "d2"),
        Figure("corporate_b", "Corporate debt, preferred shares and costs (US$ billions)", "d2"),
        Figure("sotp_equity_b", "Equity value (US$ billions)", "d2"),
    ),
    why={
        **{f"section {n}": _PARTS for n in MODEL_SECTIONS},
        "cases": "No yearly lines exist; section 4 of Valuation has the parts of each case",
        "rates": "Multiples set the value of each part, so no discount rate is used",
        "flows": _PARTS,
        "reverse": "The value has no terminal value to test",
        "table": "No discount rate or exit multiple exists; section 4 has the three cases",
    },
)

_MULTIPLES = (
    ("lending", "Multiple of contribution profit, lending"),
    ("fs", "Multiple of contribution profit, financial services"),
    ("tech", "Multiple of contribution profit, technology"),
)
_FINTECH = Kind(
    market=(
        _PRICE,
        _fact("shares_m", "Shares (millions)", "d1"),
        _fact("net_corp_debt", "Net corporate debt"),
        _fact("corp_years", "Years of corporate cost", "n", _LENGTH.note),
    ),
    rates=(
        _TREASURY,
        _BETA,
        _PREMIUM,
        Given("derive_ke_capm", "Build the rate from beta", "n", _SWITCH, optional=True),
        Given("ke", "Stated cost of equity", "p2"),
        _KE,
    ),
    ends=(Given("corp_terminal_mult", "Multiple of corporate cost at the end", "x1"),),
    own_ends=tuple(Given(f"{k}_mult", words, "x1") for k, words in _MULTIPLES),
    shared=(
        Given("lending_cp", "Contribution profit, lending"),
        Given("fs_cp", "Contribution profit, financial services"),
        Given("tech_cp", "Contribution profit, technology"),
        Given("corp_cost", "Corporate cost a year"),
        Given("corp_growth", "Growth of corporate cost", "p"),
    ),
    steps=(
        Figure("lending_value_m", "Lending"),
        Figure("fs_value_m", "Financial services"),
        Figure("tech_value_m", "Technology"),
        Figure("sotp_equity_m", "Equity value", "n", "Less corporate cost and net corporate debt"),
    ),
    why={
        **{f"section {n}": _PARTS for n in MODEL_SECTIONS},
        "cases": "No yearly lines exist; section 4 of Valuation has the parts of each case",
        "reverse": "The value has no terminal value to test",
        "table": "Each part has its own multiple; section 4 has the three cases",
    },
)

_ONON = Kind(
    market=(
        _fact("valuation_date_ordinal", "Valuation date", "date"),
        _fact("forecast_start_year", "First forecast year", "year", _LENGTH.note),
        _PRICE,
        _fact("shares", "Shares (millions)", "d1"),
        _fact("chf_per_usd", "Reporting currency per US$", "d3"),
        _fact("cash", "Cash"),
        _fact("financial_debt", "Financial debt"),
        _fact("lease_liabilities", "Lease liabilities", "n", "Rent is a cost, so no debt is added"),
    ),
    rates=(
        Given("wacc", "Cost of capital", "p2"),
        Figure("stub_years", "Years from the valuation date to the year end", "d3"),
        Figure("stub_factor", "Discount divisor to the year end", "d3"),
    ),
    own_ends=(
        Given("terminal_g", "Growth for ever after the forecast", "p2"),
        Given(
            "terminal_fcf_multiple",
            "Multiple of free cash flow at the end",
            "x1",
            "Used by the second method only",
            cross=True,
        ),
    ),
    paths=(
        Given("growth", "Revenue growth", "p"),
        Given("ebitda_margin", "EBITDA margin before the costs below", "p"),
    ),
    own=(
        Given("sbc", "Stock compensation, share of revenue", "p"),
        Given("rent", "Rent, share of revenue", "p"),
        Given("nonlease_da", "Depreciation without leases, share of revenue", "p"),
        Given("capex", "Capital expenditure, share of revenue", "p"),
        Given("incremental_nwc", "Working capital, share of added revenue", "p"),
        Given("tax", "Tax rate", "p"),
    ),
    opening=(
        _fact("revenue_anchor_chf_m", "Revenue, year before the forecast"),
        *(
            _fact(f"guidance_{k}", words, fmt, "Company guidance; no formula uses it", cross=True)
            for k, words, fmt in (
                ("revenue_low_chf_m", "Guided revenue, low", "n"),
                ("revenue_high_chf_m", "Guided revenue, high", "n"),
                ("ebitda_margin_low", "Guided EBITDA margin, low", "p"),
                ("ebitda_margin_high", "Guided EBITDA margin, high", "p"),
            )
        ),
    ),
    lines={
        2: (Figure("revenue_chf_m", "Revenue"),),
        3: (Figure("nopat_chf_m", "Profit after tax, rent and stock compensation"),),
        4: (Figure("economic_fcff_chf_m", "Free cash flow after stock compensation"),),
    },
    worked=(
        Figure("cost_ratio", "Stock compensation, rent and depreciation, share of revenue", "p"),
        Figure("steady_margin", "Free cash flow margin after the forecast, before growth", "p"),
    ),
    streams=(
        Stream(
            "economic_fcff_chf_m",
            "Free cash flow",
            "wacc",
            "pv_year_usd_m",
            "value at last year end",
            "In US$, before the discount from the year end to the valuation date",
        ),
    ),
    steps=(
        Figure("steady_fcff_chf_m", "Free cash flow after the forecast, reporting currency"),
        Figure("pv_fcff_usd_m", "Present value of the five years (US$)"),
        Figure("pv_terminal_usd_m", "Present value of the terminal value (US$)"),
        Figure("terminal_share", "Terminal value, share of operating value", "p0"),
        Figure("operating_value_m", "Operating value (US$)"),
        Figure("equity_value_m", "Equity value (US$)", "n", "With cash, less financial debt"),
    ),
    checks=(Figure("by_exit_multiple", "Value per share by a multiple of free cash flow", "usd"),),
    revenue=("revenue_chf_m", ("revenue_anchor_chf_m",)),
    reported={"revenue_chf_m": "revenue"},
    why={
        "section 1": "The model starts from revenue growth, shown in section 2",
        "section 5": "The model holds cash, debt and shares at their dates in Valuation",
    },
)

KINDS = {
    "meli_sotp": _MELI,
    "platform_fcfe": _PLATFORM,
    "bank_excess_return": _BANK,
    "holdco_sotp": _HOLDCO,
    "fintech_sotp": _FINTECH,
    "onon_economic_fcff": _ONON,
}
MOVES = {
    "growth_near": ("Added to growth, first year", "p"),
    "growth_term": ("Added to growth, last year", "p"),
    "margin_near": ("Added to the margin, first year", "p"),
    "margin_term": ("Added to the margin, last year", "p"),
    "exit_multiple": ("Added to the exit multiple", "d2"),
    "terminal_g": ("Added to growth for ever", "p2"),
}
_RETURN_POINTS = "Added to the return on new equity (points)"


def kind_of(d: Draft) -> Kind:
    return _fcff(d.inputs) if d.engine == "fcff" else KINDS[d.engine]


def consensus_line(d: Draft) -> str | None:
    """The yearly line that the consensus revenue is compared with. The credit revenue of
    ``meli_sotp`` is not a line of its own, so it has none."""
    held = None if d.engine in (LEGACY, "meli_sotp") else kind_of(d).revenue
    return held[0] if held else None


UNITS = {
    "holdco_sotp": "US$ billions",
    "onon_economic_fcff": "Millions of the reporting currency",
}
_FIXED_COUNT = "The model holds the share count at its date"
_OWNERS = "The flows belong to the shareholders, so no debt is taken from the value"
_SAID: dict[str, dict[str, str]] = {
    "fcff": {
        "Stock compensation": "A real cost: charged once in operating income, never added back",
        "Debt": "Funded debt is taken from the value; operating leases stay in operating cost",
    },
    "meli_sotp": {"Debt": "Net cash outside the credit book is added to the value"},
    "platform_fcfe": {"Debt": _OWNERS},
    "bank_excess_return": {"Debt": _OWNERS},
    "holdco_sotp": {
        "Stock compensation": "Not a line of its own: fee-related earnings and corporate costs must reflect it",
        "Debt": "Corporate debt and preferred shares are taken from the parts",
    },
    "fintech_sotp": {
        "Stock compensation": "Not a line of its own: segment contribution profits and corporate costs must reflect it",
        "Debt": "Net corporate debt is taken from the parts",
    },
    "onon_economic_fcff": {
        "Stock compensation": "A real cost: charged once in each year, never added back",
        "Debt": "Financial debt is taken from the value. Rent is a cost, so leases are not debt",
    },
}


def said(d: Draft) -> dict[str, str]:
    """How the model treats the things a reader asks about first."""
    if d.engine == LEGACY:
        return {NO_MODEL: "The three values were carried over with the run and cannot be tested"}
    held = {"Stock compensation": "Not a line of its own: the stated margins must include it"}
    return held | _SAID[d.engine] | {"Buybacks": _FIXED_COUNT}


def length(d: Draft) -> int:
    """How many years the run's yearly lines have."""
    if d.engine == "onon_economic_fcff":
        return 5
    return int(d.inputs.get("years") or d.inputs.get("corp_years") or dcf.YEARS)


# --- rows ------------------------------------------------------------------------------------


def _reason(d: Draft, item: Given, *keys: str) -> str | None:
    held = (d.reasons.get(k) for k in (item.key, *keys))
    return next((w for w in held if w), item.note)


def _given(d: Draft, tab: str, item: Given, names: Sequence[str] = (), col: int = 2) -> None:
    """One input in one cell. ``names`` are the figures of the engine that have rows of their
    own; a stated rate with such a name is kept apart from the rate in use."""
    if item.optional and d.inputs.get(item.key) is None:
        return
    name = f"stated:{item.key}" if item.key in names else item.key
    number = d.line(tab, item.label, note=_reason(d, item), name=name)
    how: dict[str, Any] = {"owner": item.owner and not item.cross, "cross": item.cross}
    d.input(tab, number, col, item.key, fmt=item.fmt, default=item.default, fixed=True, **how)
    if item.options:
        d.book.options[tab, number, col] = item.options
    if item.key in dcf.STRUCTURAL:  # it sets how many rows there are, so the engine needs it now
        d.refs[item.key] = d.inputs.get(item.key)


def _absent(d: Draft, tab: str, label: str, why: str) -> None:
    d.line(tab, label, {2: None}, note=why)


def _constant(d: Draft, key: str, label: str, value: Any, fmt: str, note: str) -> None:
    d.line(_V, label, {2: value}, fmt=fmt, note=note, name=key, fill=FORECAST)
    d.refs[key] = d.ref(key, fixed=True)


def _in_each(d: Draft, tab: str, item: Given, key: str) -> None:
    """An input every case states for itself; ``key`` holds the case as ``{}``."""
    keys = {c: item.key if d.engine == "fintech_sotp" and c == "base" else key for c in CASES}
    keys = {c: k.format(c) for c, k in keys.items()}
    number = d.line(tab, item.label, note=_reason(d, item, *keys.values()), name=item.key)
    seeds: dict[str, float] = {}
    if d.engine == "fintech_sotp":
        at = [f"{s}_mult" for s in dcf.FINTECH_SEGMENTS].index(item.key)
        seeds = {c: held[at] for c, held in dcf.FINTECH_CASES.items()}
    for case, col in CASE_COL.items():
        how: dict[str, Any] = {"owner": not item.cross, "cross": item.cross}
        how |= {"case": case, "default": seeds.get(case), "fixed": True}
        d.input(tab, number, col, keys[case], fmt=item.fmt, **how)
    d.book.set(tab, number, ACTIVE, partial(in_use, d, item.key), Look(item.fmt))


def _shifted(d: Draft, case: str, key: str) -> Any:
    deltas = {k: d.refs.get(f"{case}:{k}", 0.0) for k in dcf.LEVERS}
    return dcf.shift(d.engine, d.refs, case, deltas)[key]


_HOLDCO_ZERO = {
    "carry_accrued_gross": "The bear case counts none of it",
    "carry_future_net_annual": "The bear case counts none of it",
    "ic_private": "The bear case counts none of it",
    "carry_haircut": "The bull case has no discount",
    "ic_re_haircut": "The bull case has no discount",
}


def _moved(d: Draft, tab: str, item: Given) -> None:
    """A base input with the bear and bull levels the engine gives it."""
    note = _reason(d, item) or (_HOLDCO_ZERO.get(item.key) if d.engine == "holdco_sotp" else None)
    number = d.line(tab, item.label, note=note, name=item.key)
    d.input(tab, number, CASE_COL["base"], item.key, fmt=item.fmt, owner=True, fixed=True)
    for case in ("bear", "bull"):
        cell = partial(_shifted, d, case, item.key)
        d.book.set(tab, number, CASE_COL[case], cell, Look(item.fmt, fill=COMPARISON))
    d.book.set(tab, number, ACTIVE, partial(in_use, d, item.key), Look(item.fmt))


# --- Valuation, sections 1 and 2 -------------------------------------------------------------


def market(d: Draft) -> None:
    """Sections 1 and 2: market data, the settings of each case and the discount rate."""
    if d.engine == LEGACY:
        _given(d, _V, _PRICE)
        _absent(d, _V, "Balance sheet", NO_MODEL)
        d.section(_V, "2. Discount rate and terminal policy")
        _absent(d, _V, "Discount rate", NO_MODEL)
        return
    kind = kind_of(d)
    for item in kind.market:
        _given(d, _V, item)
    if d.engine == "onon_economic_fcff":
        end = dt.date(int(d.inputs["forecast_start_year"]) - 1, 12, 31)
        note = "It follows from the first forecast year"
        _constant(d, "anchor_year_end", "End of the year before the forecast", end, "date", note)
        words, note = "Days in a year", "With leap years"
        _constant(d, "days_in_year", words, dcf_onon.DAYS_IN_YEAR, "d2", note)
    if d.engine == "holdco_sotp":
        _constant(d, "m_per_b", "Millions in a billion", dcf.M_PER_B, "n", "A unit, not a judgment")
    d.sub(_V, "Settings of each case", UNWEIGHTED)
    note = _reason(d, Given("weight", "", note="Shares of the weighted value"))
    number = d.line(_V, "Probability weight", note=note, name="weight")
    for case, col in CASE_COL.items():
        how: dict[str, Any] = {"owner": True, "case": case, "default": dcf.WEIGHTS[case]}
        d.input(_V, number, col, f"weight:{case}", fmt="p0", fixed=True, **how)
    d.book.set(_V, number, ACTIVE, partial(in_use, d, "weight"), Look("p0"))
    for item in kind.own_ends:
        key = f"{{}}:{item.key}" if d.engine == "fintech_sotp" else f"{{}}_{item.key}"
        _in_each(d, _V, item, key)

    d.section(_V, "2. Discount rate and terminal policy")
    figures = [x.name for x in kind.rates if isinstance(x, Figure)]
    for item in kind.rates:
        if isinstance(item, Given):
            _given(d, _V, item, figures)
        else:
            scalar(d, item.name, item.label, item.fmt, note=item.note)
    if not kind.rates:
        _absent(d, _V, "Discount rate", kind.why["rates"])
    if kind.ends or kind.moved_ends:
        d.sub(_V, "After the forecast", {2: "Value"})
    for item in kind.ends:
        _given(d, _V, item)
    if d.engine == "platform_fcfe":
        note = "Growth stays this far under the cost of equity and the return on new equity"
        _constant(d, "rate_room", "Smallest gap between rate and growth", 0.01, "p", note)
        note = "The case moves of the return are in points of a percent"
        _constant(d, "points", "Points in the whole", 100.0, "n", note)
    if kind.moved_ends:
        d.sub(_V, "After the forecast, by case", UNWEIGHTED)
    for item in kind.moved_ends:
        _moved(d, _V, item)


# --- Model -----------------------------------------------------------------------------------


def model(d: Draft) -> None:
    if d.engine == LEGACY:
        for title in (*MODEL_SECTIONS.values(), "6. Scenario inputs", "7. The three cases in full"):
            d.section(_M, title)
            _absent(d, _M, "Lines", NO_MODEL)
        return
    kind = kind_of(d)
    for n, title in MODEL_SECTIONS.items():
        d.section(_M, title)
        for item in kind.lines.get(n, ()):
            _shown(d, kind, item)
        if n not in kind.lines:
            _absent(d, _M, "Lines", kind.why.get(f"section {n}") or "This model has no such lines")
    _scenario_inputs(d, kind)
    _cases(d, kind)


def _shown(d: Draft, kind: Kind, item: Figure) -> None:
    """A yearly line of the scenario in use, after the reported years where one matches."""
    past = f"hist:{kind.reported.get(item.name)}"
    cells: dict[int, Any] = dict.fromkeys(range(2, 7))
    if past in d.at:
        cells = {c: link(d, past, c) for c in range(2, 7)}
    n = length(d)
    cells |= dict.fromkeys(range(year_col(n + 1), year_col(dcf.YEARS) + 1))
    cells |= {year_col(y): d.active(item.name, y) for y in range(1, n + 1)}
    total = kind.revenue is not None and item.name == kind.revenue[0]
    d.line(_M, item.label, cells, fmt=item.fmt, name=item.name, note=item.note, total=total)
    if not total or kind.revenue is None:
        return

    def first() -> Any:
        held = [d.refs[k] for k in kind.revenue[1]] if kind.revenue else []
        return d.ref(item.name, 7) / sum(held[1:], held[0]) - 1 if held else None

    grown: dict[int, Any] = dict.fromkeys(range(2, year_col(dcf.YEARS) + 1))
    if past in d.at:
        grown |= {c: change_of(d, item.name, c) for c in range(3, 7)}
    grown |= {year_col(y): change_of(d, item.name, year_col(y)) for y in range(2, n + 1)}
    grown[7] = first
    d.line(_M, f"{item.label}, growth", grown, fmt="p", name=f"growth:{item.name}")


def _scenario_inputs(d: Draft, kind: Kind) -> None:
    d.section(_M, "6. Scenario inputs")
    if d.engine in dcf.SHIFTED:
        d.sub(_M, "How far each case moves the base", {2: "Bear", 4: "Bull"})
        for key, (label, fmt) in MOVES.items():
            if key == "exit_multiple" and d.engine == "platform_fcfe":
                label = _RETURN_POINTS
            note = _reason(d, Given(key, label), f"bear:{key}", f"bull:{key}")
            number = d.line(_M, label, note=note, name=f"move:{key}")
            for case, seed in (("bear", dcf.BEAR_SEED), ("bull", dcf.BULL_SEED)):
                how: dict[str, Any] = {"owner": True, "case": case, "default": seed[key]}
                d.input(_M, number, CASE_COL[case], f"{case}:{key}", fmt=fmt, fixed=True, **how)
    if kind.moved:
        d.sub(_M, "Inputs the cases move", UNWEIGHTED)
    for item in kind.moved:
        _moved(d, _M, item)
    for item in kind.paths:
        _path(d, item)
    if kind.own:
        d.sub(_M, "Inputs of each case", UNWEIGHTED)
    for item in kind.own:
        _in_each(d, _M, item, f"{{}}_{item.key}")
    if kind.worked:
        d.sub(_M, "Figures that follow from the inputs", UNWEIGHTED)
    for item in kind.worked:
        by_case(d, item.name, item.label, item.fmt, tab=_M, note=item.note)
    if kind.shared:
        d.sub(_M, "Shared by all cases", {2: "Value"})
    for item in kind.shared:
        _given(d, _M, item)
    if kind.opening:
        d.sub(_M, "Opening balances", {2: "Value"})
    for item in kind.opening:
        _given(d, _M, item, [x.name for held in kind.lines.values() for x in held])


def _path(d: Draft, item: Given) -> None:
    """An input with one value for each case and year, and the row in use."""
    d.sub(_M, item.label)
    years = range(1, length(d) + 1)

    def picked(y: int) -> Any:
        return d.pick(_M, [d.refs[f"{c}_{item.key}_{y}"] for c in CASES])

    cells = {year_col(y): partial(picked, y) for y in years}
    d.line(_M, "In use", cells, fmt=item.fmt, name=f"path:{item.key}")
    for case in CASES:
        note = d.reasons.get(f"{case}_{item.key}")
        number = d.line(_M, case.title(), note=note)
        for y in years:
            how: dict[str, Any] = {"owner": True, "case": case, "year": y}
            d.input(_M, number, year_col(y), f"{case}_{item.key}_{y}", fmt=item.fmt, **how)


def _cases(d: Draft, kind: Kind) -> None:
    d.section(_M, "7. The three cases in full")
    if not kind.lines:
        _absent(d, _M, "Lines", kind.why["cases"])
        return
    for case in CASES:
        d.sub(_M, f"{case.title()} case")
        for item in (x for held in kind.lines.values() for x in held):
            number = d.line(_M, item.label, name=f"{case}:{item.name}")
            for y in range(1, length(d) + 1):
                d.slot(_M, number, year_col(y), case, item.name, y, Look(item.fmt))


# --- Valuation, sections 3 to 8 --------------------------------------------------------------


def flows(d: Draft, years: Mapping[int, str]) -> None:
    """Section 3: the yearly flows and their present value."""
    d.section(_V, "3. Discounted cash flow")
    if d.engine == LEGACY:
        _absent(d, _V, "Cash flow", NO_MODEL)
        return
    kind, span = kind_of(d), range(1, length(d) + 1)
    heads = {y + 1: years[y] for y in span}
    if d.engine == "fintech_sotp":
        d.sub(_V, "Corporate cost", {y + 1: f"Year {y}" for y in span})
        number = d.line(_V, "Present value", name="corporate_pv")
        for y in span:
            d.slot(_V, number, y + 1, "", "corporate_pv", y, Look("n"))
        scalar(d, "corporate_terminal_m", "Present value of the cost after those years", "n")
        scalar(d, "corporate_drag_m", "Corporate cost taken from the value", "n", total=True)
        return
    if not kind.streams:
        _absent(d, _V, "Cash flow", kind.why["flows"])
        return
    d.sub(_V, "The scenario in use", heads)
    onon = d.engine == "onon_economic_fcff"
    dated = (
        d.engine == "fcff"
        and d.inputs.get("valuation_date") is not None
        and d.inputs.get("fiscal_year_end") is not None
    )
    count: dict[int, Any] = {
        y + 1: lambda y=y: d.ref("discount_years", y) + 1 for y in span if y > 1
    }
    if dated:
        count[2] = lambda: vmax(
            (d.ref("fiscal_year_end", fixed=True) - d.ref("valuation_date", fixed=True))
            / dcf_drivers.DAYS,
            0.0,
        )
        note = "Years from the valuation date to the end of each forecast year"
    else:
        count[2] = (lambda: 1 + d.ref("stub_years")) if onon else 1
        note = "Each flow is counted at the end of its year"
    d.line(_V, "Years to the flow", count, fmt="d3", name="discount_years", note=note)
    for n, stream in enumerate(kind.streams):
        _stream(d, stream, span, "flows" if n == 0 else f"flows:{stream.flow}")
    d.sub(_V, "Each case", heads)
    if d.engine == "fcff" and d.inputs.get("ytd:fcf_m") is not None:
        for case in CASES:
            number = d.line(
                _V,
                f"{case.title()}: flow still to come",
                name=f"{case}:fcf_to_come",
                note="First year less free cash flow already reported",
            )
            for y in span:
                d.slot(_V, number, y + 1, case, "fcf_to_come", y, Look("n", fill=COMPARISON))
    for stream in kind.streams:
        for case in CASES:
            flow = stream.words[:1].lower() + stream.words[1:]
            words = f"{case.title()}: {flow}, {stream.kept}"
            number = d.line(_V, words, name=f"{case}:{stream.present}", note=stream.note)
            for y in span:
                look = Look("n", fill=COMPARISON)
                d.slot(_V, number, y + 1, case, stream.present, y, look)


def _stream(d: Draft, stream: Stream, span: range, name: str) -> None:
    def picked(label: str, y: int) -> Any:
        return d.pick(_V, [d.got(c, label, y) for c in CASES])

    def flow(y: int) -> Any:
        if d.engine == "onon_economic_fcff":
            return picked(stream.flow, y) / d.ref("chf_per_usd", fixed=True)
        return picked(stream.flow, y)

    def excess(y: int) -> Any:
        return (d.ref("roe_used", y + 1) - d.ref("ke", fixed=True)) * d.ref("equity_used", y + 1)

    cells = {y + 1: partial(flow, y) for y in span}
    words = f"{stream.words} (US$)" if d.engine == "onon_economic_fcff" else stream.words
    if not stream.flow:  # a bank: the return over the cost of equity on the opening equity
        rates = {y + 1: partial(picked, "roe", y) for y in span}
        d.line(_V, "Return on average equity", rates, fmt="p", name="roe_used")
        held: dict[int, Any] = {y + 1: partial(picked, "equity", y - 1) for y in span if y > 1}
        held[2] = lambda: d.refs["equity"]
        d.line(_V, "Book equity at the start of the year", held, name="equity_used")
        cells = {y + 1: partial(excess, y) for y in span}
    d.line(_V, words, cells, name=name)

    def present(col: int) -> Any:
        rate, when = d.ref(stream.rate, fixed=True), d.ref("discount_years", col)
        return d.ref(name, col) / (1 + rate) ** when

    held = {y + 1: partial(present, y + 1) for y in span}
    d.line(_V, f"{stream.words}, present value", held, name=f"present:{name}", total=True)


def values(d: Draft) -> None:
    """Section 4: from the parts to the value per share, and the second method."""
    d.section(_V, "4. Value per share")
    d.sub(_V, "From cash flow to value", CASE_HEADS)
    if d.engine == LEGACY:
        _carried(d)
        d.sub(_V, "Reverse check of the terminal value", UNWEIGHTED)
        _absent(d, _V, "Second method", NO_MODEL)
        return
    kind = kind_of(d)
    if d.engine == "onon_economic_fcff":
        scalar(d, "net_cash_usd_m", "Cash less financial debt (US$)", "n")
    for item in kind.steps:
        by_case(d, item.name, item.label, item.fmt, note=item.note)
    value_rows(d)
    stored_rows(d)
    d.sub(_V, "Reverse check of the terminal value", UNWEIGHTED)
    for item in kind.checks:
        by_case(d, item.name, item.label, item.fmt, note=item.note)
    if d.engine == "fcff":
        _terminal_checks(d)
    elif not kind.checks:
        _absent(d, _V, "Second method", kind.why["reverse"])


def _carried(d: Draft) -> None:
    """The three values that came with the run. No formula stands behind them."""
    note = f"{NO_MODEL}: these are the values the run was carried over with"
    number = d.line(_V, "Value per share (US$)", note=note, name="value_per_share", total=True)
    for case, col in CASE_COL.items():
        key = "value_per_share" if case == "base" else case
        d.input(_V, number, col, key, fmt="usd", case=case)
    d.book.set(_V, number, ACTIVE, partial(in_use, d, "value_per_share"), Look("usd"))

    def over(col: int) -> Any:
        worth, price = d.ref("value_per_share", col), d.ref("price", fixed=True)
        return worth / price - 1 if worth.v is not None and price.v else None

    cells = {c: partial(over, c) for c in (*CASE_COL.values(), ACTIVE)}
    d.line(_V, "Against the price", cells, fmt="p", name="upside")


def _terminal_checks(d: Draft) -> None:
    """Live reverse checks of the exit multiple across bear, base and bull cases."""
    if "risk_free_rate" not in d.inputs:
        _absent(d, _V, "Exit multiple test", "The run has no Treasury yield to test against")
        return
    by_case(d, "terminal_nopat", "Profit after tax in the last year", "n")
    by_case(d, "exit_value_mid_year", "Exit value", "n")
    note = "From the equation that sets Gordon growth equal to the exit value"
    by_case(d, "growth_middle_term", "Middle term of the growth equation", "n", note=note)
    by_case(d, "growth_last_term", "Last term of the growth equation", "n", note=note)
    note = "The growth for ever that makes Gordon growth equal the exit value"
    by_case(d, "implied_growth", "Growth for ever that the exit value implies", "p2", note=note)
    by_case(d, "final_revenue_growth", "Revenue growth in the last year", "p")
    by_case(d, "final_profit_growth", "Profit growth in the last year", "p")
    fade = "The multiple that growth fading to the long-run rate supports"
    by_case(d, "fade_from_revenue", "Multiple if revenue growth fades", "x1", note=fade)
    by_case(d, "fade_from_profit", "Multiple if profit growth fades", "x1", note=fade)
    same_note = "Equals high end when operating margin is flat in the last year"
    by_case(d, "fade_low", "Low end of the supported range", "x1", note=same_note)
    by_case(d, "fade_high", "High end of the supported range", "x1")
    by_case(d, "treasury_value", "Terminal value at growth equal to the Treasury yield", "n")
    by_case(d, "treasury_multiple", "Multiple at growth equal to the Treasury yield", "x1")
    note = "REVIEW when the implied growth is above the Treasury yield"
    by_case(d, "implied_growth_check", "Implied growth test", "text", note=note)
    note = "REVIEW when the exit multiple is outside the supported range"
    by_case(d, "fade_check", "Fade range test", "text", note=note)


def returns(d: Draft, years: Mapping[int, str]) -> None:
    del years
    d.section(_V, "5. Return if you buy at today's price")
    why = NO_MODEL if d.engine == LEGACY else "The model has no sale price of a later year"
    _absent(d, _V, "Yearly return", why)


def implied(d: Draft) -> None:
    """Sections 6 and 7: what the price needs, as solved with the run."""
    d.section(_V, "6. What today's price implies")
    solved(d)
    percentiles(d)
    d.section(_V, "7. Owner free cash flow margin the price needs")
    why = NO_MODEL if d.engine == LEGACY else "The model has no sale price of a later year"
    _absent(d, _V, "Margin needed", why)


def grids(d: Draft) -> None:
    """Section 8: one table of direct formulas over the discount rate and the end value."""
    d.section(_V, "8. Sensitivity of the scenario in use")
    if d.engine == LEGACY:
        _absent(d, _V, "Table", NO_MODEL)
        return
    kind = kind_of(d)
    if d.engine not in _TABLES:
        _absent(d, _V, "Table", kind.why["table"])
        return
    rate, end, step, worth = _TABLES[d.engine]
    last = length(d) + 1
    d.sub(_V, "Table settings", {2: "Value", 3: "Step"})
    label = "Cost of capital" if rate == "wacc" else "Cost of equity"
    cells: dict[int, Any] = {2: lambda: d.ref(rate, fixed=True), 3: 0.005}
    d.line(_V, label, cells, fmt="p2", name="axis_rate")
    multiple = step >= 1
    label, fmt = ("Exit multiple", "x1") if multiple else ("Growth for ever", "p2")
    cells = {2: lambda: d.ref(end, ACTIVE), 3: step}
    d.line(_V, label, cells, fmt=fmt, name="axis_end")
    for words, name, cell in _last_year(d, last):
        d.line(_V, words, {2: cell}, fmt="p" if "margin" in words else "n", name=name)

    def spot(r: X, e: X) -> Any:
        flow = d.span("flows", 2, last, fixed=True)
        when = d.span("discount_years", 2, last, fixed=True)
        ends = d.ref("discount_years", last, fixed=True)
        if multiple:
            return worth(d, r, e, flow, when, ends)
        return iff(r > e, lambda: worth(d, r, e, flow, when, ends), None)

    table(
        d,
        f"Value per share by {'exit multiple' if multiple else 'growth for ever'} and discount rate",
        Axis("axis_rate", "discount rate", "p2"),
        Axis("axis_end", "exit multiple" if multiple else "growth for ever", fmt),
        "usd",
        spot,
        "Everything else as in the scenario in use",
        centre="centre",
    )


def _last_year(d: Draft, last: int) -> list[tuple[str, str, Callable[[], Any]]]:
    """The figures of the last year that the table formulas need on this tab."""

    def pick(label: str) -> Callable[[], Any]:
        return lambda: d.pick(_V, [d.got(c, label, last - 1) for c in CASES])

    def once(label: str) -> Callable[[], Any]:
        return lambda: d.pick(_V, [d.got(c, label) for c in CASES])

    def of_model(key: str) -> Callable[[], Any]:
        return lambda: d.ref(key, ACTIVE)

    if d.engine == "meli_sotp":

        def ebitda() -> Any:
            return d.ref("ebit_last") + d.ref("revenue_last") * d.refs["da_pct"]

        return [
            ("Operating income, last year", "ebit_last", pick("operating_ebit")),
            ("Commerce and payments revenue, last year", "revenue_last", pick("operating_revenue")),
            ("EBITDA, last year", "ebitda_last", ebitda),
        ]
    if d.engine == "platform_fcfe":
        return [("Net income, last year", "net_income_last", pick("net_income"))]
    if d.engine == "bank_excess_return":
        return [("Book equity, last year", "equity_last", pick("equity"))]
    if d.engine == "onon_economic_fcff":
        return [
            ("Revenue, last year", "revenue_last", pick("revenue_chf_m")),
            ("Free cash flow margin after the forecast", "steady_last", once("steady_margin")),
            ("Working capital margin of growth", "nwc_last", of_model("incremental_nwc")),
        ]
    return []


def _fcff_worth(d: Draft, r: X, e: X, flow: X, when: X, end: X) -> Any:
    sold = d.ref("terminal_metric", ACTIVE, fixed=True) * e / (1 + r) ** end
    total = discounted(flow, r, when) + sold + d.ref("cash_m", fixed=True)
    each = (total - d.ref("total_debt_m", fixed=True)) / d.ref("diluted_shares_m", fixed=True)
    for key in ("adr_ratio", "fx_to_usd"):
        each = each * d.ref(key, fixed=True) if key in d.at else each
    return each


def _meli_worth(d: Draft, r: X, e: X, flow: X, when: X, end: X) -> Any:
    sold = d.ref("ebitda_last", fixed=True) * e / (1 + r) ** end
    total = discounted(flow, r, when) + sold + d.ref("net_cash", fixed=True)
    credit = d.ref("credit_equity_value_m", ACTIVE, fixed=True)
    return (total + credit) / d.ref("shares", fixed=True)


def _platform_worth(d: Draft, r: X, e: X, flow: X, when: X, end: X) -> Any:
    kept = 1 - e / d.ref("terminal_roe", ACTIVE, fixed=True)
    steady = d.ref("net_income_last", fixed=True) * (1 + e) * kept / (r - e) / (1 + r) ** end
    return (discounted(flow, r, when) + steady) / d.ref("shares", fixed=True)


def _bank_worth(d: Draft, r: X, e: X, flow: X, when: X, end: X) -> Any:
    last = length(d) + 1
    rates, held = (d.span(k, 2, last, fixed=True) for k in ("roe_used", "equity_used"))

    def excess(roe: Sequence[float], k: float, equity: Sequence[float], t: Sequence[float]) -> Any:
        return sum((a - k) * b / (1 + k) ** n for a, b, n in zip(roe, equity, t, strict=True))

    del flow
    earned = formula("SUMPRODUCT(({0}-{1})*{2}/(1+{1})^{3})", excess, rates, r, held, when)
    after = (d.ref("roe_used", last, fixed=True) - r) * d.ref("equity_last", fixed=True)
    total = d.ref("equity_used", 2, fixed=True) + earned + after / (r - e) / (1 + r) ** end
    each = total / d.ref("shares", fixed=True) * d.ref("adr_ratio", fixed=True)
    return each * d.ref("fx_to_usd", fixed=True)


def _onon_worth(d: Draft, r: X, e: X, flow: X, when: X, end: X) -> Any:
    revenue = d.ref("revenue_last", fixed=True)
    steady = (1 + e) * d.ref("steady_last", fixed=True) - e * d.ref("nwc_last", fixed=True)
    after = revenue * steady / d.ref("chf_per_usd", fixed=True) / (r - e) / (1 + r) ** end
    total = discounted(flow, r, when) + after + d.ref("net_cash_usd_m", fixed=True)
    return total / d.ref("shares", fixed=True)


# the discount rate, the end-value input, its step and the formula of a cell
_TABLES: dict[str, tuple[str, str, float, Callable[..., Any]]] = {
    "fcff": ("wacc", "terminal_multiple", 1.0, _fcff_worth),
    "meli_sotp": ("wacc", "op_exit_ebitda_mult", 1.0, _meli_worth),
    "platform_fcfe": ("ke", "g_term", 0.005, _platform_worth),
    "bank_excess_return": ("ke", "g_terminal", 0.005, _bank_worth),
    "onon_economic_fcff": ("wacc", "terminal_g", 0.005, _onon_worth),
}


def tests(d: Draft) -> None:
    d.sub(_V, "Tests of the whole model", {2: "Result"})
    order_row(d)
    if d.engine not in _TABLES:
        return
    allowed_row(d)

    def centre() -> Any:
        gap = abs(d.ref("centre", 5) - d.ref("value_per_share", ACTIVE))
        return iff(gap < d.ref("allowed"), "OK", "REVIEW")

    note = "The centre of the table equals the value of the scenario in use"
    d.line(_V, "Sensitivity table", {2: centre}, fmt="text", note=note, name="test:centre")


# --- the engine ------------------------------------------------------------------------------


def run(d: Draft) -> dict[str, Any]:
    """Run the engine over the input cells, once for each case; the answer of the base case."""
    if d.engine == LEGACY:
        return {}
    if d.engine == "onon_economic_fcff":
        with section("Model"):
            return dcf_onon.onon(d.refs)
    kind, out = kind_of(d), dict[str, Any]()
    moved = [x.key for x in (*kind.moved, *kind.moved_ends, *kind.own_ends)]
    for title, case in (("Bear", "bear"), ("Bull", "bull"), ("Base", "base")):
        own = {k: d.ref(k, CASE_COL[case], fixed=True) for k in moved}
        with section(title):
            out = dcf.ENGINES[d.engine]({**d.refs, **own})
    return out
