"""``dcf_tabs_driver``: the Model and Valuation rows of a driver model (``dcf_drivers``).

``Model`` shows the scenario in use beside the reported years, then every lever by case, the lines
the cases share, and the three cases in full. ``Valuation`` holds the market data, the discounted
cash flow of each case and the tests of its exit multiple. The engine writes the formulas; this
module only says where each line goes and adds the ratios a reader wants beside them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any, cast

from kernel import dcf, dcf_drivers
from kernel.dcf_book import COMPARISON, FORECAST, Look, formula
from kernel.dcf_cells import X, both, iff, same
from kernel.dcf_draft import (
    ACTIVE,
    CASE_COL,
    CASES,
    WEIGHTED,
    Draft,
    added,
    joined,
    text,
    weighed,
    year_col,
)
from kernel.dcf_drivers import YEARS
from kernel.dcf_terminal import FADE_YEARS, GROWTH_ROOM, LONG_RUN_G, RONIC

TITLES = {"driver:acv": "Contract value drivers to owner free cash flow"}
UNIT_FORMATS = {"pct": "p", "index": "d2", "turns": "x1"}
UNIT_WORDS = {"pct": "percent", "index": "index", "turns": "times"}
YEAR_RANGE = range(1, YEARS + 1)

# The yearly lines of a case, in the order the engine works them out.
LINES: dict[str, tuple[str, str]] = {
    "core_acv": ("Core contract value, year end", "n"),
    "overlay_acv": ("Overlay contract value, year end", "n"),
    "acv": ("Contract value, year end", "n"),
    "subscription_revenue": ("Subscription revenue", "n"),
    "overlay_revenue": ("Overlay revenue, inside subscription", "n"),
    "revenue": ("Revenue", "n"),
    "gross_profit": ("Gross profit before stock compensation", "n"),
    "deferred_revenue": ("Deferred revenue", "n"),
    "contracts_added": ("Contract value added", "n"),
    "depreciation": ("Depreciation", "n"),
    "operating_costs": ("Operating costs before stock compensation", "n"),
    "non_gaap_operating_income": ("Non-GAAP operating income", "n"),
    "sbc_cost": ("Stock compensation", "n"),
    "one_offs": ("One-off costs", "n"),
    "amortization": ("Amortization of acquired intangibles", "n"),
    "gaap_operating_income": ("GAAP operating income", "n"),
    "cash_tax": ("Cash tax", "n"),
    "capital_expenditure": ("Capital expenditure", "n"),
    "property_and_equipment": ("Property and equipment", "n"),
    "receivables": ("Receivables", "n"),
    "working_capital": ("Cash from working capital", "n"),
    "owner_unlevered_fcf": ("Owner free cash flow before interest", "n"),
    "ebitda_after_sbc": ("EBITDA after stock compensation", "n"),
    "net_interest": ("Net interest income", "n"),
    "owner_levered_fcf": ("Owner free cash flow", "n"),
    "buybacks": ("Share buybacks", "n"),
    "buyback_price": ("Buyback price per ordinary share", "d2"),
    "basic_shares": ("Basic shares, year end (millions)", "d1"),
    "floating_debt": ("Floating-rate debt", "n"),
    "diluted_shares": ("Diluted shares, average (millions)", "d1"),
    "cash": ("Cash and investments, year end", "n"),
    "owner_fcf_per_share": ("Owner free cash flow per share", "d2"),
    "non_gaap_eps": ("Non-GAAP earnings per share", "d2"),
}
_OVERLAY_LINES = ("overlay_acv", "overlay_revenue")

# The lines all cases share: key, label, format, and the engine's value for a run without one.
PATHS: tuple[tuple[str, str, str, float | None], ...] = (
    ("acquired_acv_pct", "Acquired contracts, share of opening contract value", "p", None),
    ("acv_to_revenue", "Subscription revenue per unit of average contract value", "p", 1.0),
    ("services_pct", "Services revenue, share of subscription revenue", "p", None),
    ("services_gross_margin", "Services gross margin", "p", None),
    ("depreciation_rate", "Depreciation, share of opening property and equipment", "p", None),
    ("depreciation_in_costs_pct", "Depreciation in the cost ratios, share of revenue", "p", None),
    ("one_off_pct", "One-off costs, share of revenue", "p", None),
    ("amortization_m", "Amortization of acquired intangibles", "n", None),
    ("tax_rate", "Tax rate on operating income", "p", None),
    ("deferred_tax_share", "Share of tax that is deferred", "p", None),
    ("receivables_pct", "Receivables, share of revenue", "p", None),
    ("acquired_deferred_revenue_m", "Deferred revenue that came with acquisitions", "n", None),
    ("commission_pct", "Commissions paid ahead, share of contract value added", "p", None),
    ("other_operating_pct", "Other operating cash flow, share of revenue", "p", None),
    ("floating_debt_rate", "Interest rate on floating-rate debt", "p2", None),
    ("floating_debt_repaid_m", "Floating-rate debt repaid", "n", None),
    ("cash_yield", "Yield on cash and investments", "p2", None),
    ("buyback_share", "Buybacks, share of owner free cash flow", "p", None),
    ("non_gaap_tax_rate", "Tax rate on non-GAAP earnings", "p", 0.21),
)
OPENING = (
    ("open:core_acv_m", "Core contract value"),
    ("open:overlay_acv_m", "Overlay contract value"),
    ("open:revenue_m", "Revenue"),
    ("open:deferred_revenue_m", "Deferred revenue"),
    ("open:receivables_m", "Receivables"),
    ("open:ppe_m", "Property and equipment"),
    ("open:floating_debt_m", "Floating-rate debt"),
    ("fixed_interest_m", "Yearly interest on fixed-rate notes"),
)
REPORTED = (
    ("ytd:quarters", "Quarters of the year already reported", "n"),
    ("ytd:operating_cash_flow_m", "Operating cash flow, reported part", "n"),
    ("ytd:capex_m", "Capital expenditure, reported part", "n"),
    ("ytd:sbc_m", "Stock compensation, reported part", "n"),
    ("ytd:interest_income_m", "Interest income, reported part", "n"),
    ("ytd:interest_expense_m", "Interest expense, reported part", "n"),
    ("rest_interest_expense_m", "Interest expense, rest of the year", "n"),
    ("first_year_diluted_m", "Diluted shares, average of the first year (millions)", "d1"),
)


def _levers(d: Draft) -> list[tuple[dcf_drivers.DriverLever, str, bool | None]]:
    """The run's levers with the name the company's spec gives them and if it is disclosed."""
    kind = dcf_drivers.ARCHETYPES[d.engine.removeprefix(dcf_drivers.PREFIX)]
    spec = dcf_drivers.load_spec(d.ticker)
    named = {v.key: (v.label, v.disclosed) for v in spec.levers} if spec else {}
    out: list[tuple[dcf_drivers.DriverLever, str, bool | None]] = []
    for v in kind.levers:
        if not v.overlay or d.inputs.get("overlay"):
            label, disclosed = named.get(v.key, (v.key.replace("_", " ").capitalize(), None))
            out.append((v, label, disclosed))
    return out


def _lever_note(d: Draft, v: dcf_drivers.DriverLever, disclosed: bool | None) -> str:
    scale = 100 if v.unit == "pct" else 1
    known_as = {True: "Company-disclosed", False: "Judgment", None: "Not classified"}[disclosed]
    limits = f"allowed {v.low * scale:g} to {v.high * scale:g} {UNIT_WORDS[v.unit]}"
    words = f"{known_as}; {limits}; {'higher' if v.better == 'up' else 'lower'} raises value"
    reason = d.reasons.get(v.key)
    return f"{words}. {reason}" if reason else words


# --- Model -----------------------------------------------------------------------------------


def model(d: Draft) -> None:
    _statements(d)
    _scenario_inputs(d)
    _shared_inputs(d)
    _opening(d)
    _cases(d)


def _statements(d: Draft) -> None:
    """Sections 1 to 5: the scenario in use, with the reported years where the line is reported."""
    overlay = bool(d.inputs.get("overlay"))

    def past(name: str | None) -> dict[int, Any]:
        """The five reported years of a line; the same columns as in ``Historicals``."""
        if name is None or f"hist:{name}" not in d.at:
            return dict.fromkeys(range(2, 7))
        return {c: _link(d, f"hist:{name}", c) for c in range(2, 7)}

    def shown(
        label: str,
        *,
        words: str | None = None,
        hist: str | None = None,
        opening: tuple[str, ...] = (),
        **style: Any,
    ) -> None:
        name, fmt = LINES[label]
        cells = past(hist) | {year_col(y): d.active(label, y) for y in YEAR_RANGE}
        if opening:
            cells[6] = partial(_opened, d, opening)
        d.line("Model", words or name, cells, fmt=fmt, name=label, **style)

    def ratio(
        words: str, top: str, under: str, *, hist: bool = False, note: str | None = None
    ) -> None:
        first = 2 if hist else year_col(1)
        cells = dict.fromkeys(range(2, first)) | {
            c: _ratio(d, top, under, c) for c in range(first, year_col(YEARS) + 1)
        }
        d.line("Model", words, cells, fmt="p", name=f"{top}/{under}", note=note)

    def growth(words: str, name: str, opening: str | None, *, hist: bool = False) -> None:
        cells: dict[int, Any] = {2: None} if hist else dict.fromkeys(range(2, 7))
        cells |= {c: _growth(d, name, c) for c in range(3 if hist else 8, year_col(YEARS) + 1)}
        if opening is not None:
            cells[7] = lambda: d.ref(name, 7) / d.refs[opening] - 1
        elif not hist:
            cells[7] = _growth(d, name, 7)
        d.line("Model", words, cells, fmt="p", name=f"growth:{name}")

    def lever(key: str, words: str) -> None:
        cells = dict.fromkeys(range(2, 7)) | {
            year_col(y): lambda y=y: d.ref(f"lever:{key}", year_col(y)) for y in YEAR_RANGE
        }
        d.line("Model", words, cells, fmt="p")

    d.section("Model", "1. Business drivers")
    note = "Annual value of signed contracts; the base of the forecast"
    opened = ("open:core_acv_m", "open:overlay_acv_m")
    shown("acv", opening=opened, total=True, note=note)
    growth("Contract value, growth", "acv", None)
    shown("contracts_added")
    for key, words in (
        ("lost_customers", "Lost customers, share of opening core contract value"),
        ("contraction", "Contraction, share of opening core contract value"),
        ("expansion", "Expansion and new contracts, share of opening core contract value"),
    ):
        lever(key, words)
    d.section("Model", "2. Revenue build")
    shown("core_acv", opening=opened[:1])
    if overlay:
        shown("overlay_acv", opening=opened[1:])
    shown("subscription_revenue")
    if overlay:
        shown("overlay_revenue")
    cells = dict.fromkeys(range(2, 7)) | {
        c: lambda c=c: d.ref("revenue", c) - d.ref("subscription_revenue", c)
        for c in range(year_col(1), year_col(YEARS) + 1)
    }
    d.line("Model", "Services and other revenue", cells)
    shown("revenue", hist="revenue", total=True)
    growth("Revenue, growth", "revenue", "open:revenue_m", hist=True)

    d.section("Model", "3. Income statement")
    basis = "Costs before stock compensation; the reported GAAP lines are in Historicals"
    shown("gross_profit", note=basis)
    ratio("Gross margin before stock compensation", "gross_profit", "revenue")
    shown("operating_costs")
    shown("non_gaap_operating_income", hist="adjusted_operating_income")
    ratio("Non-GAAP operating margin", "non_gaap_operating_income", "revenue", hist=True)
    shown("sbc_cost", hist="sbc", note="Charged once as a cost and never added back")
    ratio("Stock compensation, share of revenue", "sbc_cost", "revenue", hist=True)
    shown("one_offs")
    shown("amortization", hist="amortization")
    shown("gaap_operating_income", hist="operating_income", total=True)
    ratio("GAAP operating margin", "gaap_operating_income", "revenue", hist=True)
    shown("ebitda_after_sbc", note="The measure the exit multiple is applied to")
    shown("non_gaap_eps", note="Compared with consensus; it does not set the value")

    d.section("Model", "4. Cash flow and owner free cash flow")
    shown("cash_tax")
    shown("depreciation")
    shown("working_capital")
    shown("capital_expenditure", hist="capex")
    shown("owner_unlevered_fcf", total=True, note="After stock compensation, tax and investment")
    ratio("Margin before interest", "owner_unlevered_fcf", "revenue")
    shown("net_interest")
    note = "Reported years: operating cash flow less capital expenditure and stock compensation"
    shown("owner_levered_fcf", hist="owner_fcf", total=True, note=note)
    ratio("Owner free cash flow margin", "owner_levered_fcf", "revenue", hist=True)
    shown("owner_fcf_per_share")

    d.section("Model", "5. Capital structure and shares")
    note = "The value uses the balance sheet date's cash; this path is for the return table"
    shown("cash", hist="cash_total", note=note)
    shown("floating_debt")
    shown("buybacks", hist="buybacks")
    shown("buyback_price", note="An input path from today's price, not the model's own value")
    shown("basic_shares")
    shown("diluted_shares", hist="diluted_shares")
    shown("deferred_revenue", hist="deferred_revenue_total")
    shown("receivables", hist="receivables")
    shown("property_and_equipment")


def _opened(d: Draft, keys: tuple[str, ...]) -> Any:
    """The opening balance of a line; an overlay the run does not have adds nothing."""
    held = [d.refs[k] for k in keys if k in d.refs]
    return sum(held[1:], held[0]) if held else None


def _link(d: Draft, name: str, col: int) -> Callable[[], Any]:
    return lambda: x if (x := d.ref(name, col)).v is not None else None


def _ratio(d: Draft, top: str, under: str, col: int) -> Callable[[], Any]:
    def cell() -> Any:
        a, b = d.ref(top, col), d.ref(under, col)
        return a / b if a.v is not None and b.v else None

    return cell


def _growth(d: Draft, name: str, col: int) -> Callable[[], Any]:
    def cell() -> Any:
        a, b = d.ref(name, col), d.ref(name, col - 1)
        return a / b - 1 if a.v is not None and b.v else None

    return cell


def _scenario_inputs(d: Draft) -> None:
    d.section("Model", "6. Scenario inputs")
    if d.inputs.get("overlay"):
        spec = dcf_drivers.load_spec(d.ticker)
        label = f"Include {spec.overlay if spec and spec.overlay else 'the overlay product'}"
        number = d.line("Model", label, note="1 includes it and 0 leaves it out")
        d.input("Model", number, year_col(1), "overlay", owner=True, fixed=True)
    for v, label, disclosed in _levers(d):
        if not v.anchors:
            continue
        fmt = UNIT_FORMATS[v.unit]
        d.sub("Model", label)
        note = _lever_note(d, v, disclosed)
        cells = {year_col(y): _picked_lever(d, v.key, y) for y in YEAR_RANGE}
        d.line("Model", "In use", cells, fmt=fmt, note=note, name=f"lever:{v.key}")
        for case in CASES:
            number = d.line("Model", case.title(), note=d.reasons.get(f"{case}:{v.key}"))
            for y in YEAR_RANGE:
                col, key = year_col(y), f"{case}:{v.key}:y{y}"
                if y in v.anchors or key in d.inputs:
                    d.input("Model", number, col, key, fmt=fmt, owner=True, case=case, year=y)
                    d.slots[case, f"lever:{v.key}", y] = ("Model", number, col)
                else:
                    d.slot("Model", number, col, case, f"lever:{v.key}", y, Look(fmt))
                    d.entry("Model", number, col, key, fmt, case=case, year=y, linked=True)


def _picked_lever(d: Draft, key: str, year: int) -> Callable[[], Any]:
    return lambda: d.pick("Model", [d.got(c, f"lever:{key}", year) for c in CASES])


def _shared_inputs(d: Draft) -> None:
    """The lines all cases share. A run that holds one value for every year shows it once, and
    the years after it link to it."""
    d.sub("Model", "Shared by all cases")
    left_out: list[str] = []
    for key, label, fmt, default in PATHS:
        held = {y: d.inputs.get(f"{key}:{y}") for y in YEAR_RANGE}
        whole = d.inputs.get(key)
        if whole is None and default is None and not any(v is not None for v in held.values()):
            left_out.append(label[:1].lower() + label[1:])
            continue
        stated = None if whole is not None or default is None else "The model's default"
        number = d.line("Model", label, note=d.reasons.get(key) or stated)
        first: int | None = None  # the column of the value that later years link to
        for y in YEAR_RANGE:
            col, yearly = year_col(y), f"{key}:{y}"
            general = held[y] is None and (whole is not None or default is not None)
            if general and first is not None:
                d.book.set("Model", number, col, _pinned(d, number, first), Look(fmt))
                d.refs[yearly] = d.book.ref("Model", number, col)
                d.entry("Model", number, col, yearly, fmt, year=y, linked=True)
            elif general:
                first = col
                how: dict[str, Any] = {"reads": yearly, "default": default, "year": y}
                d.input("Model", number, col, key, fmt=fmt, owner=True, **how)
            else:
                d.input("Model", number, col, yearly, fmt=fmt, owner=True, year=y)
    if left_out:
        d.line("Model", "Not used by this run", note="; ".join(left_out))


def _pinned(d: Draft, number: int, col: int) -> X:
    return d.book.ref("Model", number, col, fixed=True)


def _opening(d: Draft) -> None:
    d.sub("Model", "Opening balances and the reported part of the first year")
    for key, label in OPENING:
        if d.inputs.get(key) is not None:
            number = d.line("Model", label, note=d.reasons.get(key))
            d.input("Model", number, 6, key, fixed=True)
    for key, label, fmt in REPORTED:
        if d.inputs.get(key) is not None:
            number = d.line("Model", label, note=d.reasons.get(key))
            d.input("Model", number, year_col(1), key, fmt=fmt, fixed=True)


def _cases(d: Draft) -> None:
    d.section("Model", "7. The three cases in full")
    overlay = bool(d.inputs.get("overlay"))
    for case in CASES:
        d.sub("Model", f"{case.title()} case")
        for label, (words, fmt) in LINES.items():
            if label in _OVERLAY_LINES and not overlay:
                continue
            number = d.line("Model", words, name=f"{case}:{label}")
            for y in YEAR_RANGE:
                d.slot("Model", number, year_col(y), case, label, y, Look(fmt))


# --- Valuation -------------------------------------------------------------------------------

CASE_HEADS = {2: "Bear", 3: "Base", 4: "Bull", WEIGHTED: "Weighted", ACTIVE: "In use"}
UNWEIGHTED = {k: v for k, v in CASE_HEADS.items() if k != WEIGHTED}


def market(d: Draft) -> None:
    """Sections 1 and 2: market data, the settings of each case and the discount rate."""
    v = "Valuation"

    def given(key: str, label: str, fmt: str = "n", note: str | None = None, **how: Any) -> None:
        number = d.line(v, label, note=d.reasons.get(key) or note, name=key)
        d.input(v, number, 2, key, fmt=fmt, fixed=True, **how)

    given("valuation_date", "Valuation date", "date")
    given("balance_date", "Balance sheet date", "date")
    given("fiscal_year_end", "End of the first forecast year", "date")
    given("price", "Price per share (US$)", "usd")
    given("diluted_shares_m", "Diluted shares (millions)", "d1")
    if d.inputs.get("basic_shares_m") is not None:
        given("basic_shares_m", "Basic shares (millions)", "d1")
    else:
        cells = {2: lambda: d.ref("diluted_shares_m", fixed=True)}
        note = "Not stated, so the diluted count is used"
        d.line(v, "Basic shares (millions)", cells, fmt="d1", note=note, name="basic_shares_m")
        d.refs["basic_shares_m"] = d.ref("basic_shares_m", fixed=True)
    if d.inputs.get("adr_ratio") is not None:
        given("adr_ratio", "Ordinary shares per quoted share", "d2")
    if d.inputs.get("fx_to_usd") is not None:
        given("fx_to_usd", "US$ per unit of reporting currency", "d3")
    given("cash_m", "Cash and investments")
    if d.inputs.get("strategic_investments_m") is not None:
        given("strategic_investments_m", "Strategic investments")
    given("total_debt_m", "Funded debt", note="Commercial paper in; operating leases out")
    number = d.line(
        v,
        "Company class",
        name="company_class",
        note=d.reasons.get("company_class")
        or "Growth, mature or unclassified. Growth uses the exit multiple; mature uses Gordon",
    )
    how: dict[str, Any] = {"default": "unclassified", "fixed": True, "owner": True}
    d.input(v, number, 2, "company_class", fmt="text", **how)

    d.sub(v, "Settings of each case", UNWEIGHTED)
    exit_label, exit_note = next(
        (label, _lever_note(d, x, disclosed))
        for x, label, disclosed in _levers(d)
        if x.key == "exit_multiple"
    )
    for name, label, fmt, note, default in (
        ("weight", "Probability weight", "p0", "Shares of the weighted value", dcf.WEIGHTS),
        ("exit_multiple", exit_label, "x1", exit_note, {}),
        (
            "exit_fcf_multiple",
            "Sale price, times owner free cash flow per share",
            "x1",
            "Used by the return table only",
            {},
        ),
        (
            "buyback_price_growth",
            "Yearly growth of the buyback price",
            "p",
            "Not stated: today's price in each year",
            {},
        ),
    ):
        stated = d.reasons.get(name) or (
            None if name == "buyback_price_growth" and _any_case(d, name) else note
        )
        number = d.line(v, label, note=stated, name=name)
        for case, col in CASE_COL.items():
            key = f"weight:{case}" if name == "weight" else f"{case}:{name}"
            seed = default.get(case)
            d.input(v, number, col, key, fmt=fmt, owner=True, case=case, fixed=True, default=seed)
        d.book.set(v, number, ACTIVE, partial(_in_use, d, name), Look(fmt))

    d.section(v, "2. Discount rate and terminal policy")
    mature = d.inputs.get("company_class") == "mature"
    given("risk_free_rate", "Treasury yield", "p2")
    given("beta", "Beta", "d2", owner=True)
    given("equity_risk_premium", "Equity risk premium", "p2", owner=True)
    _scalar(d, "cost_of_equity", "Cost of equity", "p2")
    if d.inputs.get("cost_of_debt") is not None:
        given("cost_of_debt", "Cost of debt before tax", "p2")
    given("long_run_tax_rate", "Tax rate in the long run", "p", owner=True)
    _scalar(d, "local_price", "Price per ordinary share, reporting currency", "d2")
    _scalar(d, "debt_weight", "Debt, share of debt and market value", "p")
    _scalar(d, "wacc", "Weighted cost of capital", "p2", total=True)
    use: dict[str, Any] = {"owner": True} if mature else {"cross": True}
    why = None if mature else "Used by the tests of the exit multiple only"
    given("ronic", "Return on new capital after the forecast", "p", why, default=RONIC, **use)
    given("long_run_g", "Growth in the long run", "p", why, default=LONG_RUN_G, **use)
    given("fade_years", "Years for growth to fade", "n", why, default=FADE_YEARS, cross=True)


def _any_case(d: Draft, name: str) -> bool:
    return any(d.inputs.get(f"{c}:{name}") is not None for c in CASES)


def _scalar(d: Draft, name: str, label: str, fmt: str, **style: Any) -> None:
    """A figure the cases share, worked out by the engine."""
    number = d.line("Valuation", label, name=name, **style)
    d.slot("Valuation", number, 2, "", name, None, Look(fmt))


def _in_use(d: Draft, name: str) -> Any:
    return d.pick("Valuation", [d.ref(name, c) for c in CASE_COL.values()])


def _by_case(
    d: Draft, name: str, label: str, fmt: str, *, active: bool = True, **style: Any
) -> int:
    """A figure of each case, worked out by the engine, and the one in use."""
    v = "Valuation"
    number = d.line(v, label, name=name, **style)
    for case, col in CASE_COL.items():
        d.slot(v, number, col, case, name, None, Look(fmt, fill=COMPARISON))
    if active:
        d.book.set(v, number, ACTIVE, partial(_in_use, d, name), Look(fmt))
    return number


def flows(d: Draft, years: Mapping[int, str]) -> None:
    """Section 3: the flows of each case and their present value."""
    v = "Valuation"
    cols = {y: y + 1 for y in YEAR_RANGE}
    d.section(v, "3. Discounted cash flow")
    d.sub(v, "The scenario in use", {cols[y]: head for y, head in years.items()})

    def picked(name: str, y: int) -> Callable[[], Any]:
        return lambda: d.pick(v, [d.got(c, name, y) for c in CASES])

    note = "The first year holds only the part not yet reported"
    cells = {c: picked("owner_fcf_to_come", y) for y, c in cols.items()}
    d.line(v, "Owner free cash flow still to come", cells, name="flows", note=note)
    number = d.line(v, "Years from the valuation date to mid-year", name="discount_years")
    for y, c in cols.items():
        d.slot(v, number, c, "", "discount_years", y, Look("d3"))
    factor = {
        c: lambda c=c: 1 / (1 + d.ref("wacc", fixed=True)) ** d.ref("discount_years", c)
        for c in cols.values()
    }
    d.line(v, "Discount factor", factor, fmt="d3", name="factor")
    present = {c: lambda c=c: d.ref("flows", c) * d.ref("factor", c) for c in cols.values()}
    d.line(v, "Present value", present, name="present", total=True)
    d.sub(v, "Each case", {cols[y]: head for y, head in years.items()})
    for label, words in (
        ("owner_fcf_to_come", "flow still to come"),
        ("pv_owner_fcf", "present value"),
    ):
        for case in CASES:
            number = d.line(v, f"{case.title()}: {words}", name=f"{case}:{label}")
            for y, c in cols.items():
                d.slot(v, number, c, case, label, y, Look("n", fill=COMPARISON))
    d.sub(v, "The reported part of the first year")
    _scalar(d, "year_part_left", "Part of the first year still to come", "p0")
    _scalar(d, "reported_levered_fcf", "Owner free cash flow already reported", "n")
    _scalar(d, "reported_unlevered_fcf", "The same before interest", "n")


def values(d: Draft) -> None:
    """Section 4: value per share, the tests of the terminal value and what each case assumes."""
    v = "Valuation"
    d.section(v, "4. Value per share")
    d.sub(v, "From cash flow to value", CASE_HEADS)
    _by_case(d, "pv_flows", "Present value of the ten years", "n")
    _by_case(d, "terminal_nopat", "Profit after tax in the last year", "n")
    _by_case(d, "exit_value", "Terminal value by the exit multiple", "n")
    _by_case(d, "gordon_value", "Terminal value by Gordon growth", "n")
    _by_case(d, "terminal_value", "Terminal value the class uses", "n")
    _by_case(d, "terminal_discount", "Discount divisor at the sale", "d3")
    _by_case(d, "pv_terminal", "Present value of the terminal value", "n")
    _by_case(d, "terminal_share", "Terminal value, share of operating value", "p0")
    _by_case(d, "operating_value", "Operating value", "n")
    _by_case(d, "equity_value_m", "Equity value", "n", note="With cash and investments, less debt")
    number = _by_case(d, "value_per_share", "Value per share (US$)", "usd", total=True)

    def weighted() -> X:
        return weighed(d.span("weight", 2, 4), d.span("value_per_share", 2, 4))

    d.book.set(v, number, WEIGHTED, weighted, Look("usd"))
    upside = {
        c: lambda c=c: d.ref("value_per_share", c) / d.ref("price", fixed=True) - 1
        for c in (2, 3, 4, WEIGHTED, ACTIVE)
    }
    d.line(v, "Against the price", upside, fmt="p", name="upside")
    _by_case(d, "cross_check_value", "Value per share by the other terminal method", "usd")
    held = {c: _stored(d, case) for case, c in CASE_COL.items()}
    d.line(v, "Value per share stored with the run", held, fmt="usd", name="stored_value")
    gap = {
        c: lambda c=c: d.ref("value_per_share", c) - d.ref("stored_value", c)
        for c in CASE_COL.values()
        if held[c] is not None
    }
    note = "Zero until an input changes"
    d.line(v, "Change since the run", gap, fmt="usd", note=note, name="since_run")

    d.sub(v, "Reverse check of the terminal value", UNWEIGHTED)
    _by_case(d, "exit_value_mid_year", "Exit value on the timing of the yearly flows", "n")
    note = "From the equation that sets Gordon growth equal to the exit value"
    _by_case(d, "growth_middle_term", "Middle term of the growth equation", "n", note=note)
    _by_case(d, "growth_last_term", "Last term of the growth equation", "n", note=note)
    note = "The growth for ever that makes Gordon growth equal the exit value"
    _by_case(d, "implied_growth", "Growth for ever that the exit value implies", "p2", note=note)
    _by_case(d, "final_revenue_growth", "Revenue growth in the last year", "p")
    _by_case(d, "final_profit_growth", "Profit growth in the last year", "p")
    fade = "The multiple that growth fading to the long-run rate supports"
    _by_case(d, "fade_from_revenue", "Multiple if revenue growth fades", "x1", note=fade)
    _by_case(d, "fade_from_profit", "Multiple if profit growth fades", "x1", note=fade)
    _by_case(d, "fade_low", "Low end of the supported range", "x1")
    _by_case(d, "fade_high", "High end of the supported range", "x1")
    _by_case(d, "treasury_value", "Terminal value at growth equal to the Treasury yield", "n")
    _by_case(d, "treasury_multiple", "Multiple at growth equal to the Treasury yield", "x1")
    note = "REVIEW when the implied growth is above the Treasury yield"
    _by_case(d, "implied_growth_check", "Implied growth test", "text", note=note)
    note = "REVIEW when the exit multiple is outside the supported range"
    _by_case(d, "fade_check", "Fade range test", "text", note=note)

    d.sub(v, "What each case assumes", UNWEIGHTED)
    last, first = year_col(YEARS), year_col(1)

    def revenue(case: str, col: int) -> X:
        return d.ref(f"{case}:revenue", col)

    rows: tuple[tuple[str, Callable[[str], Any]], ...] = (
        (
            "Revenue growth a year, first to last year",
            lambda case: formula(
                f"({{0}}/{{1}})^(1/{YEARS - 1})-1",
                _yearly,
                revenue(case, last),
                revenue(case, first),
            ),
        ),
        (
            "GAAP operating margin, last year",
            lambda case: d.ref(f"{case}:gaap_operating_income", last) / revenue(case, last),
        ),
        (
            "Stock compensation share of revenue, last year",
            lambda case: d.ref(f"{case}:sbc_cost", last) / revenue(case, last),
        ),
        (
            "Owner free cash flow margin, last year",
            lambda case: d.ref(f"{case}:owner_levered_fcf", last) / revenue(case, last),
        ),
    )
    for words, work in rows:
        cells: dict[int, Any] = {c: partial(work, case) for case, c in CASE_COL.items()}
        d.line(v, words, cells, fmt="p", fill=COMPARISON)


def _yearly(end: float, start: float) -> float:
    return (end / start) ** (1 / (YEARS - 1)) - 1


def _stored(d: Draft, case: str) -> float | None:
    held = cast(dict[str, dict[str, Any]], d.detail.get("scenarios") or {})
    return held.get(case, {}).get("value_per_share")


def returns(d: Draft, years: Mapping[int, str]) -> None:
    """Section 5: the yearly return of a purchase at today's price."""
    v = "Valuation"
    d.section(v, "5. Return if you buy at today's price")
    sold = "Sold on the owner free cash flow of that year; not a value"
    d.sub(v, "Each case", UNWEIGHTED)
    for y in dcf_drivers.RETURN_YEARS:
        _by_case(d, f"money_multiple_{y}", f"Sale price over cost, end of {years[y]}", "x")
        _by_case(d, f"return_year_{y}", f"Yearly return, sold at the end of {years[y]}", "p")
    d.sub(v, "The scenario in use by year of sale", {y + 1: h for y, h in years.items()})

    def at(y: int) -> Callable[[], Any]:
        def rate() -> Any:
            sale = d.ref("exit_fcf_multiple", ACTIVE, fixed=True)
            if sale.v is None:
                return None
            each = d.book.ref("Model", d.at["owner_fcf_per_share"][1], year_col(y))
            got = sale * each / d.ref("local_price", fixed=True)
            years_held = d.ref("discount_years", y + 1) + 0.5
            return iff(got > 0, lambda: got ** (1 / years_held) - 1, None)

        return rate

    cells = {y + 1: at(y) for y in YEAR_RANGE}
    d.line(v, "Yearly return", cells, fmt="p", note=sold, name="yearly_return")


def implied(d: Draft) -> None:
    """Section 6 and 7: what the price needs."""
    v = "Valuation"
    d.section(v, "6. What today's price implies")
    d.sub(v, "Exit multiple", UNWEIGHTED)

    def needed(col: int) -> Callable[[], Any]:
        def cell() -> Any:
            case = CASES[col - 2]
            paid = d.ref("local_price", fixed=True) * d.ref("diluted_shares_m", fixed=True)
            held = paid - d.ref("net_cash", fixed=True) - d.ref("pv_flows", col)
            earned = d.ref(f"{case}:ebitda_after_sbc", year_col(YEARS))
            sold = held * d.ref("terminal_discount", col)
            return iff(earned > 0, lambda: sold / earned, None)

        return cell

    net = {
        2: lambda: (
            _sum(d, ("cash_m", "strategic_investments_m")) - d.ref("total_debt_m", fixed=True)
        )
    }
    d.line(v, "Cash and investments less debt", net, name="net_cash")
    note = "Everything else as in the case"
    cells = {c: needed(c) for c in CASE_COL.values()}
    d.line(v, "Exit multiple that gives the price", cells, fmt="x1", note=note, fill=COMPARISON)
    solved = cast(list[dict[str, Any]], d.detail.get("levers") or [])
    levers = [x for x in solved if x.get("id") != "exit_multiple"]
    d.sub(v, "One lever at a time, base case, stored with the run", {2: "Base", 3: "Implied"})
    for x in levers:
        fmt = UNIT_FORMATS.get(str(x.get("unit")), "n")
        cells = {2: x.get("base_value"), 3: x.get("implied_value")}
        note = {"solved": None, "unreachable": "No value in the tested range gives the price"}.get(
            str(x.get("status")), "Not solved"
        )
        d.line(v, str(x["label"]), cells, fmt=fmt, note=note)
    if not levers:
        d.line(v, "No other lever was solved", {2: None, 3: None})
    percentiles(d)

    d.section(v, "7. Owner free cash flow margin the price needs")
    note = "Sale at the end of the last year; the holder earns the cost of equity"
    axis = {2 + n: m for n, m in enumerate((15.0, 20.0, 25.0, 30.0, 35.0))}
    d.line(v, "Sale price, times owner free cash flow", axis, fmt="x1", name="sale", note=note)

    def margin(col: int) -> Callable[[], Any]:
        def cell() -> X:
            years_held = d.ref("discount_years", YEARS + 1, fixed=True) + 0.5
            grown = (1 + d.ref("cost_of_equity", fixed=True)) ** years_held
            shares = d.ref("diluted_last", fixed=True)
            cost = d.ref("local_price", fixed=True) * grown * shares
            return cost / (d.ref("sale", col) * d.ref("revenue_last", fixed=True))

        return cell

    d.line(v, "Margin needed in the last year", {c: margin(c) for c in axis}, fmt="p")
    for words, name, source, fmt in (
        (
            "Margin in the scenario in use, last year",
            "margin_last",
            "owner_levered_fcf/revenue",
            "p",
        ),
        ("Revenue, last year", "revenue_last", "revenue", "n"),
        ("Diluted shares, last year (millions)", "diluted_last", "diluted_shares", "d1"),
        ("EBITDA after stock compensation, last year", "ebitda_last", "ebitda_after_sbc", "n"),
    ):
        cells = {2: _link(d, source, year_col(YEARS))}
        d.line(v, words, cells, fmt=fmt, name=name)


def _sum(d: Draft, names: tuple[str, ...]) -> Any:
    held = [d.ref(n, fixed=True) for n in names if n in d.at]
    return held[0] + held[1] if len(held) > 1 else held[0]


def percentiles(d: Draft) -> None:
    v = "Valuation"
    ran = cast(dict[str, Any], d.detail.get("monte_carlo") or {})
    held = cast(dict[str, float], ran.get("percentiles") or {})
    names = ("5", "25", "50", "75", "95")
    d.sub(v, "Range of values, stored with the run", {n + 2: f"P{p}" for n, p in enumerate(names)})
    cells = {n + 2: held.get(p) for n, p in enumerate(names)}
    note = (
        f"Percentiles of {int(ran.get('trials') or 0):,} random trials around the base inputs"
        if held
        else "This model type has no random trials"
    )
    d.line(v, "Value per share (US$)", cells, fmt="usd", note=note)


def grids(d: Draft) -> None:
    """Section 8: two tables of direct formulas, the scenario in use at the centre."""
    v, mid = "Valuation", 5
    d.section(v, "8. Sensitivity of the scenario in use")
    d.sub(v, "Table settings", {2: "Value", 3: "Step"})
    traded = lambda: _traded(d) / d.ref("diluted_shares_m", fixed=True)  # noqa: E731
    d.line(v, "Value per share of each million", {2: traded}, fmt="d6", name="each")
    d.line(
        v,
        "Weighted cost of capital",
        {2: lambda: d.ref("wacc", fixed=True), 3: 0.005},
        fmt="p2",
        name="axis_wacc",
    )
    d.line(
        v,
        "Exit multiple",
        {2: lambda: d.ref("exit_multiple", ACTIVE), 3: 2.0},
        fmt="x1",
        name="axis_exit",
    )
    d.line(
        v,
        "Owner free cash flow margin, last year",
        {2: lambda: d.ref("margin_last"), 3: 0.02},
        fmt="p",
        name="axis_margin",
    )
    sale = lambda: (  # noqa: E731
        d.ref("exit_fcf_multiple", ACTIVE) if _any_case(d, "exit_fcf_multiple") else 20.0
    )
    note = None if _any_case(d, "exit_fcf_multiple") else "Not stated by the run; for this table"
    d.line(
        v,
        "Sale price, times owner free cash flow",
        {2: sale, 3: 3.0},
        fmt="x1",
        name="axis_sale",
        note=note,
    )

    def axis(name: str, n: int) -> Callable[[], Any]:
        return lambda: d.ref(name, 2, fixed=True) + (n - mid) * d.ref(name, 3, fixed=True)

    def table(
        title: str,
        across: tuple[str, str],
        down: tuple[str, str],
        fmts: tuple[str, str, str],
        cell: Callable[[X, X], Any],
        note: str,
    ) -> None:
        d.sub(v, title)
        top = d.line(
            v,
            f"Across: {across[1]}",
            {n: axis(across[0], n) for n in range(3, 8)},
            fmt=fmts[0],
            note=note,
        )
        for n in range(3, 8):
            number = d.line(v, f"Down: {down[1]}" if n == 3 else "")
            d.book.set(v, number, 2, axis(down[0], n), Look(fmts[1]))
            for col in range(3, 8):
                fill = COMPARISON if (n, col) == (mid, mid) else None
                spot = lambda number=number, col=col: cell(  # noqa: E731
                    d.book.ref(v, top, col, fixed="row"), d.book.ref(v, number, 2, fixed="col")
                )
                d.book.set(v, number, col, spot, Look(fmts[2], fill=fill))
            if n == mid and across[0] == "axis_wacc":
                d.name("centre", v, number)

    def worth(wacc: X, multiple: X) -> X:
        flow, when = (d.span(k, 2, YEARS + 1, fixed=True) for k in ("flows", "discount_years"))
        last = d.ref("discount_years", YEARS + 1, fixed=True)
        ended = d.ref("ebitda_last", fixed=True) * multiple / (1 + wacc) ** (last + 0.5)
        total = _discounted(flow, wacc, when) + ended + d.ref("net_cash", fixed=True)
        return total * d.ref("each", fixed=True)

    def earned(margin: X, multiple: X) -> Any:
        whole = margin * multiple * d.ref("revenue_last", fixed=True)
        whole = whole / d.ref("diluted_last", fixed=True) / d.ref("local_price", fixed=True)
        years_held = d.ref("discount_years", YEARS + 1, fixed=True) + 0.5
        return iff(margin > 0, lambda: whole ** (1 / years_held) - 1, None)

    table(
        "Value per share by exit multiple and cost of capital",
        ("axis_wacc", "cost of capital"),
        ("axis_exit", "exit multiple"),
        ("p2", "x1", "usd"),
        worth,
        "The exit multiple method, also for a mature company",
    )
    table(
        "Yearly return by last-year margin and sale price",
        ("axis_margin", "owner free cash flow margin"),
        ("axis_sale", "sale price, times owner free cash flow"),
        ("p", "x1", "p"),
        earned,
        "Bought at today's price and sold at the end of the last year",
    )


def _discounted(flows: X, rate: X, years: X) -> X:
    """The present value of a row of flows in one formula."""

    def present(flow: Sequence[float], r: float, when: Sequence[float]) -> float:
        return sum(v / (1 + r) ** t for v, t in zip(flow, when, strict=True))

    return formula("SUMPRODUCT({0}/(1+{1})^{2})", present, flows, rate, years)


def _traded(d: Draft) -> Any:
    """What a quoted share is worth in US$ for each unit of value per ordinary share."""
    held = [d.ref(k, fixed=True) for k in ("adr_ratio", "fx_to_usd") if k in d.at]
    if not held:
        return 1.0
    return held[0] * held[1] if len(held) > 1 else held[0]


def tests(d: Draft) -> None:
    """The arithmetic tests of the model, one row each."""
    v = "Valuation"
    heads = {2: "Bear", 3: "Base", 4: "Bull"}
    d.sub(v, "Arithmetic tests", heads)
    first, last = year_col(1), year_col(YEARS)

    def whole(case: str, name: str) -> X:
        return added(d.span(f"{case}:{name}", first, last))

    def small(gap: Callable[[str], X]) -> dict[int, Any]:
        return {
            c: lambda case=case: iff(abs(gap(case)) < 0.5, "OK", "REVIEW")
            for case, c in CASE_COL.items()
        }

    def once(case: str) -> X:
        costs = ("sbc_cost", "one_offs", "amortization", "gaap_operating_income")
        left = whole(case, "non_gaap_operating_income")
        for name in costs:
            left = left - whole(case, name)
        return left

    def bridge(case: str) -> X:
        got = whole(case, "gaap_operating_income") - whole(case, "cash_tax")
        got = got + whole(case, "depreciation") + whole(case, "amortization")
        got = got + whole(case, "working_capital") - whole(case, "capital_expenditure")
        return got - whole(case, "owner_unlevered_fcf")

    def parity(case: str) -> X:
        """The shares taken out times their price, less the cash spent."""
        shares = d.span(f"{case}:basic_shares", first, last - 1)
        after, price, spent = (
            d.span(f"{case}:{k}", first + 1, last)
            for k in ("basic_shares", "buyback_price", "buybacks")
        )
        return formula("SUMPRODUCT({0}-{1},{2})", _taken_out, shares, after, price) - added(spent)

    if d.inputs.get("buyback_share") is None and not any(
        d.inputs.get(f"buyback_share:{y}") is not None for y in YEAR_RANGE
    ):
        parity_cells: dict[int, Any] = dict.fromkeys(CASE_COL.values())
        parity_note = "The run has no buybacks"
    else:
        parity_cells = small(parity)
        parity_note = "Shares bought back times their price equal the cash spent"
    d.line(
        v,
        "Stock compensation is charged once",
        small(once),
        fmt="text",
        note="Non-GAAP less GAAP operating income equals stock compensation and the other costs",
        name="test:sbc",
    )
    note = "The parts of owner free cash flow add up to it"
    d.line(v, "Cash flow bridge", small(bridge), fmt="text", note=note, name="test:bridge")
    d.line(v, "Buyback parity", parity_cells, fmt="text", note=parity_note, name="test:parity")
    d.sub(v, "Tests of the whole model", {2: "Result"})
    allowed = "Largest difference the table test allows (US$)"
    note = "Half a cent, so the shown figures agree"
    d.line(v, allowed, {2: 0.005}, fmt="d3", note=note, name="allowed", fill=FORECAST)
    room = "Growth over the Treasury yield that marks a growth company"
    note = "Revenue growth in the last year of the base case is tested against it"
    d.line(v, room, {2: GROWTH_ROOM}, fmt="p", note=note, name="growth_room", fill=FORECAST)
    d.refs["growth_room"] = d.ref("growth_room", fixed=True)

    def order() -> Any:
        low, base, high = (d.ref("value_per_share", c) for c in CASE_COL.values())
        return iff(both(low < base, base < high), "OK", "REVIEW")

    def centre() -> Any:
        """Both tables use the exit multiple, which is the other method of a mature company."""
        mature = same(d.ref("company_class", fixed=True), "mature")
        by_exit = iff(mature, d.ref("cross_check_value", ACTIVE), d.ref("value_per_share", ACTIVE))
        return iff(abs(d.ref("centre", 5) - by_exit) < d.ref("allowed"), "OK", "REVIEW")

    d.line(
        v, "Bear is below base and base is below bull", {2: order}, fmt="text", name="test:order"
    )
    note = "The centre of the value table equals the value by the exit multiple"
    d.line(v, "Sensitivity table", {2: centre}, fmt="text", note=note, name="test:centre")
    note = "The class against growth in the last year less the Treasury yield"
    d.line(
        v,
        "Company class fits the growth test",
        {2: lambda: d.out["class_check"]},
        fmt="text",
        note=note,
        name="test:class",
    )


def _taken_out(before: Sequence[float], after: Sequence[float], price: Sequence[Any]) -> float:
    return sum((a - b) * p for a, b, p in zip(before, after, price, strict=True) if p is not None)


def headline(d: Draft) -> dict[str, Callable[[], Any]]:
    """The live sentences of ``How to Use``."""

    def per_share() -> X:
        low, base, high = (text(d.ref("value_per_share", c), "$#,##0.00") for c in (2, 3, 4))
        return joined(["Bear ", low, ", base ", base, ", bull ", high, " per share"])

    def against() -> X:
        price, gap = text(d.ref("price"), "$#,##0.00"), text(d.ref("upside", 3), "0.0%")
        weighted = text(d.ref("value_per_share", WEIGHTED), "$#,##0.00")
        parts = ["The price is ", price, "; the base value differs from it by ", gap]
        return joined([*parts, "; the weighted value is ", weighted])

    def multiple() -> X:
        turns, growth = text(d.ref("exit_multiple", 3), "0.0"), d.ref("implied_growth_check", 3)
        parts = ["The base case ends at ", turns, " times EBITDA after stock compensation"]
        parts += ["; implied growth test: ", growth, "; fade range test: "]
        return joined([*parts, d.ref("fade_check", 3)])

    def sold() -> X:
        rate = text(d.ref(f"return_year_{YEARS}", 3), "0.0%")
        return joined(["The base case returns ", rate, " a year on the sale price in section 5"])

    said = {"Value": per_share, "Price": against, "Exit multiple": multiple}
    return said | ({"Return": sold} if _any_case(d, "exit_fcf_multiple") else {})
