"""``dcf_drivers``: DCF engines built on business drivers, one archetype for each kind of company.

An archetype forecasts the lines that make a business what it is (``acv``: contract value,
customer loss, expansion, one overlay product); the shared code does the rest the same way for
each: a GAAP income statement that charges stock compensation once, tax, reinvestment, owner
free cash flow, WACC, the terminal policy (``dcf_terminal``), the equity bridge, buybacks and
three parallel cases. Money is in millions, rates are decimals and forecast year 1 is the fiscal
year in progress, of which only the part not yet reported is valued.

``dcf_specs/<TICKER>.json`` names an issuer's archetype, levers and checks, never a figure or a
view: the repository is public, so values, debates and class reasons stay in the stored run.
A new company is a new spec; code here never names one.

Input keys (one flat set, as every engine): ``<case>:<lever>:<anchor>`` for the levers (a
straight line joins the anchor years), ``<path>:<year>`` or one ``<path>`` for the lines every
case shares, ``open:*`` for the last reported year and ``ytd:*`` for the reported part of year 1.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from importlib import resources
from itertools import pairwise
from typing import Any, cast

from kernel.dcf_cells import both, iff, known, line, num, same, section, sym, vmax, vmin
from kernel.dcf_terminal import (
    CLASSES,
    FADE_YEARS,
    GROWTH_ROOM,
    LONG_RUN_G,
    RONIC,
    fade_check,
    fade_range,
    gordon_value,
    growth_check,
    implied_growth,
)

PREFIX = "driver:"
CASES = ("bear", "base", "bull")
YEARS = 10
ANCHORS = (1, 2, 5, 10)  # the forecast years a lever is set for
RETURN_YEARS = (6, 10)
SHARE_FLOOR = 0.5  # buybacks stop when this part of today's shares is left
GRID_WACC = (-0.01, -0.005, 0.0, 0.005, 0.01)
GRID_TURNS = (-4, -2, 0, 2, 4)
DAYS = 365

Numbers = Mapping[str, Any]


# --- archetypes ------------------------------------------------------------------------------


@dataclass(frozen=True)
class DriverLever:
    """One case input. ``better`` is the direction that raises value; the range is a wide sanity
    limit of the arithmetic, not a view on any company."""

    key: str
    unit: str  # pct, index or turns
    better: str  # up or down
    low: float
    high: float
    group: str
    overlay: bool = False
    anchors: tuple[int, ...] = ANCHORS


@dataclass(frozen=True)
class Archetype:
    """The levers of one kind of company and the function that turns them into yearly lines."""

    levers: tuple[DriverLever, ...]
    opening: tuple[str, ...]  # the balances the business lines start from
    lines: Callable[[Numbers, Mapping[str, list[Any]]], list[dict[str, Any]]]


# The levers any archetype has: operating cost, stock compensation, investment and the exit.
_SHARED = (
    DriverLever("sales_marketing", "pct", "down", 0.0, 2.0, "operating_expenses"),
    DriverLever("research_development", "pct", "down", 0.0, 2.0, "operating_expenses"),
    DriverLever("general_admin", "pct", "down", 0.0, 2.0, "operating_expenses"),
    DriverLever("sbc", "pct", "down", 0.0, 1.0, "stock_compensation"),
    DriverLever("capex", "pct", "down", 0.0, 1.0, "capital_expenditure"),
    DriverLever("exit_multiple", "turns", "up", 0.1, 100.0, "exit_multiple", anchors=()),
)
_ACV = (
    DriverLever("lost_customers", "pct", "down", 0.0, 1.0, "core_growth"),
    DriverLever("contraction", "pct", "down", 0.0, 1.0, "core_growth"),
    DriverLever("expansion", "pct", "up", -1.0, 3.0, "core_growth"),
    DriverLever("overlay_penetration", "pct", "up", 0.0, 1.0, "overlay", overlay=True),
    DriverLever("overlay_uplift", "pct", "up", 0.0, 5.0, "overlay", overlay=True),
    DriverLever("overlay_usage", "index", "up", 0.0, 100.0, "overlay", overlay=True),
    DriverLever("core_gross_margin", "pct", "up", -1.0, 1.0, "gross_margin"),
    DriverLever("overlay_gross_margin", "pct", "up", -1.0, 1.0, "gross_margin", overlay=True),
    DriverLever("deferred_revenue", "pct", "up", 0.0, 3.0, "deferred_revenue"),
)


def _path(f: Numbers, key: str, year: int, default: float = 0.0) -> Any:
    """A shared line's input for a forecast year: its own, else the one for every year."""
    return f.get(f"{key}:{year}", f.get(key, default))


def _acv_lines(f: Numbers, lever: Mapping[str, list[Any]]) -> list[dict[str, Any]]:
    """Annual contract value to revenue and gross profit. The core loses customers and seats and
    gains expansion, new and acquired contracts; an optional overlay product is sold on top of
    it (the share of the core that has it, its price uplift and an index of its use)."""
    core, overlay = f["open:core_acv_m"], f.get("open:overlay_acv_m", 0.0)
    acv = core + overlay
    sold = bool(lever.get("overlay_penetration"))
    rows: list[dict[str, Any]] = []
    for k in range(YEARS):
        y, before, overlay_before = k + 1, acv, overlay
        kept = 1 - lever["lost_customers"][k] - lever["contraction"][k] + lever["expansion"][k]
        acquired = before * _path(f, "acquired_acv_pct", y)
        core = line("core_acv", y, core * kept + acquired)
        overlay = 0.0
        if sold:
            price = lever["overlay_uplift"][k] * lever["overlay_usage"][k]
            on_core = core * lever["overlay_penetration"][k] * price
            overlay = line("overlay_acv", y, iff(same(f["overlay"], 1), on_core, 0.0))
        acv = line("acv", y, core + overlay)
        earned = _path(f, "acv_to_revenue", y, 1.0)
        subscription = line("subscription_revenue", y, earned * (before + acv) / 2)
        services_pct = _path(f, "services_pct", y)
        margin = lever["core_gross_margin"][k]
        gross = subscription * (margin + services_pct * _path(f, "services_gross_margin", y))
        if sold:
            overlay_revenue = earned * (overlay_before + overlay) / 2
            overlay_revenue = line("overlay_revenue", y, overlay_revenue)
            gross = gross - overlay_revenue * (margin - lever["overlay_gross_margin"][k])
        rows.append(
            {
                "acv": acv,
                "subscription_revenue": subscription,
                "revenue": line("revenue", y, subscription * (1 + services_pct)),
                # before stock compensation, amortization and one-offs
                "gross_profit": line("gross_profit", y, gross),
                "deferred_revenue": line("deferred_revenue", y, lever["deferred_revenue"][k] * acv),
                "contracts_added": line("contracts_added", y, acv - before),
            }
        )
    return rows


ARCHETYPES: dict[str, Archetype] = {
    "acv": Archetype(
        levers=(*_ACV, *_SHARED),
        opening=("core_acv_m", "revenue_m", "deferred_revenue_m"),
        lines=_acv_lines,
    ),
}
# The forecast lines of year 1 that a company's guidance can be tested against.
GUIDANCE_LINES = (
    "subscription_revenue",
    "revenue",
    "gaap_operating_margin",
    "non_gaap_operating_margin",
    "free_cash_flow_margin",
    "non_gaap_eps",
)


# --- specs -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SpecLever:
    key: str
    label: str
    unit: str
    better: str
    disclosed: bool


@dataclass(frozen=True)
class Spec:
    """An issuer's model structure: names and links only."""

    ticker: str
    archetype: str
    margin_basis: str
    overlay: str | None  # the overlay product's name; None without one
    levers: tuple[SpecLever, ...]
    cross_checks: tuple[tuple[str, str], ...]  # label and stored metric; never feeds the value
    guidance_tests: tuple[str, ...]
    not_modeled: tuple[str, ...]


class SpecError(ValueError):
    """A spec that the loader refuses."""


_SPEC_KEYS = frozenset(
    {"ticker", "schema", "archetype", "margin_basis", "overlay", "levers", "cross_checks"}
    | {"guidance_tests", "not_modeled"}
)
_LEVER_KEYS = frozenset({"key", "label", "unit", "better", "disclosed"})
_TEXT = 80  # a heading, not an argument
_METRIC = re.compile(r"[a-z][a-z0-9_]*(?::([A-Z][A-Z0-9.\-]*))?(?::[a-z0-9_]+)+")


def _fields(where: str, body: Any, wanted: frozenset[str]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise SpecError(f"{where}: an object is needed")
    got = cast(dict[str, Any], body)
    if unknown := sorted(set(got) - wanted):
        raise SpecError(f"{where}: unknown key {unknown[0]!r}")
    if missing := sorted(wanted - set(got)):
        raise SpecError(f"{where}: missing {', '.join(missing)}")
    return got


def _text(where: str, value: Any) -> str:
    """A name or heading. A digit is refused: a figure in a public spec would be a private view."""
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{where}: text is needed")
    if len(value) > _TEXT:
        raise SpecError(f"{where}: longer than {_TEXT} characters; an argument stays in the run")
    if re.search(r"\d", value):
        raise SpecError(f"{where}: {value!r} holds a figure; values stay in the stored run")
    return value


def _items(where: str, value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise SpecError(f"{where}: a list is needed")
    return cast(list[Any], value)


def _no_figures(where: str, value: Any) -> None:
    """Refuse a number anywhere in a spec: an assumption's value belongs to the private run."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raise SpecError(f"{where}: {value} is a figure; values stay in the stored run")
    if isinstance(value, dict):
        for key, inner in cast(dict[str, Any], value).items():
            _no_figures(f"{where}.{key}", inner)
    if isinstance(value, list):
        for n, inner in enumerate(cast(list[Any], value)):
            _no_figures(f"{where}[{n}]", inner)


def _spec_lever(body: Any, known: Mapping[str, DriverLever]) -> SpecLever:
    name = str(cast(dict[str, Any], body).get("key")) if isinstance(body, dict) else "?"
    got = _fields(f"lever {name}", body, _LEVER_KEYS)
    if name not in known:
        raise SpecError(f"lever {name}: the archetype has no such lever")
    for key in ("unit", "better"):
        if got[key] != getattr(known[name], key):
            raise SpecError(f"lever {name}: {key} is {getattr(known[name], key)!r}")
    if not isinstance(got["disclosed"], bool):
        raise SpecError(f"lever {name}: disclosed is true or false")
    label = _text(f"lever {name} label", got["label"])
    return SpecLever(name, label, got["unit"], got["better"], got["disclosed"])


def parse_spec(body: Any) -> Spec:
    """A spec from its JSON body. It must hold every lever of its archetype once (the overlay's
    only when it sells one) and no figure except the schema number."""
    got = _fields("spec", body, _SPEC_KEYS)
    if got["schema"] != 1:
        raise SpecError(f"unknown schema {got['schema']!r}")
    _no_figures("spec", {k: v for k, v in got.items() if k != "schema"})
    if not isinstance(got["ticker"], str) or not re.fullmatch(r"[A-Z0-9.\-]{1,12}", got["ticker"]):
        raise SpecError("spec: ticker is not a symbol")
    if got["archetype"] not in ARCHETYPES:
        raise SpecError(f"unknown archetype {got['archetype']!r}; one of {', '.join(ARCHETYPES)}")
    if got["margin_basis"] != "gaap":
        raise SpecError("margin_basis must be gaap: a driver model charges stock compensation once")
    overlay = _fields("overlay", got["overlay"], frozenset({"enabled", "label"}))
    if not isinstance(overlay["enabled"], bool):
        raise SpecError("overlay: enabled is true or false")
    if not overlay["enabled"] and overlay["label"] is not None:
        raise SpecError("overlay: a label without an enabled overlay")
    named = _text("overlay label", overlay["label"]) if overlay["enabled"] else None
    known = {v.key: v for v in ARCHETYPES[got["archetype"]].levers if named or not v.overlay}
    levers = tuple(_spec_lever(v, known) for v in _items("levers", got["levers"]))
    keys = [v.key for v in levers]
    if len(set(keys)) != len(keys) or set(keys) != set(known):
        wrong = sorted(set(known) - set(keys)) or sorted(k for k in keys if keys.count(k) > 1)
        raise SpecError(f"levers: each lever of the archetype once; see {', '.join(wrong)}")
    checks: list[tuple[str, str]] = []
    for n, item in enumerate(_items("cross_checks", got["cross_checks"])):
        check = _fields(f"cross_checks[{n}]", item, frozenset({"label", "metric", "feeds_value"}))
        label = _text(f"cross_checks[{n}] label", check["label"])
        if check["feeds_value"] is not False:
            raise SpecError(f"cross-check {label!r}: feeds_value must be false")
        metric = _METRIC.fullmatch(check["metric"]) if isinstance(check["metric"], str) else None
        if metric is None or metric[1] not in (None, got["ticker"]):
            raise SpecError(
                f"cross-check {label!r}: metric is not a stored metric key of the issuer"
            )
        checks.append((label, check["metric"]))
    tests = [
        str(_fields(f"guidance_tests[{n}]", item, frozenset({"line"}))["line"])
        for n, item in enumerate(_items("guidance_tests", got["guidance_tests"]))
    ]
    if unknown := [t for t in tests if t not in GUIDANCE_LINES]:
        raise SpecError(f"guidance_tests: no line {unknown[0]!r}")
    gaps = [_text("not_modeled", v) for v in _items("not_modeled", got["not_modeled"])]
    return Spec(
        ticker=got["ticker"],
        archetype=got["archetype"],
        margin_basis=got["margin_basis"],
        overlay=named,
        levers=levers,
        cross_checks=tuple(checks),
        guidance_tests=tuple(tests),
        not_modeled=tuple(gaps),
    )


def load_spec(ticker: str) -> Spec | None:
    """The reviewed spec of ``ticker``, or None. A file whose ticker differs is refused."""
    path = resources.files("kernel").joinpath("dcf_specs", f"{ticker.upper()}.json")
    if not path.is_file():
        return None
    spec = parse_spec(json.loads(path.read_text("utf-8")))
    if spec.ticker != ticker.upper():
        raise SpecError(f"{ticker.upper()}.json is the spec of {spec.ticker}")
    return spec


def spec_check(spec: Spec, engine: str, inputs: Mapping[str, Any]) -> None:
    """Refuse a run whose engine or overlay is not the one its issuer's spec states."""
    if engine != PREFIX + spec.archetype:
        raise SpecError(f"{spec.ticker}: the spec's engine is {PREFIX + spec.archetype}")
    if bool(inputs.get("overlay")) != (spec.overlay is not None):
        raise SpecError(f"{spec.ticker}: the run's overlay switch differs from the spec")


# --- inputs ----------------------------------------------------------------------------------

_MARKET = ("price", "diluted_shares_m", "cash_m", "total_debt_m")
_RATES = ("risk_free_rate", "beta", "equity_risk_premium", "long_run_tax_rate")
_DATES = ("valuation_date", "balance_date", "fiscal_year_end")  # date ordinals
_POSITIVE = ("price", "diluted_shares_m", "open:revenue_m")


def _lever_inputs(kind: Archetype, overlay: bool) -> Iterable[tuple[str, DriverLever]]:
    for case in CASES:
        for v in kind.levers:
            if v.overlay and not overlay:
                continue
            for a in v.anchors:
                yield f"{case}:{v.key}:y{a}", v
            if not v.anchors:
                yield f"{case}:{v.key}", v


def lever_of(engine: str, key: str) -> DriverLever | None:
    """The lever an input of a case belongs to, or None for another input."""
    kind = ARCHETYPES.get(engine.removeprefix(PREFIX)) if engine in ENGINES else None
    case, _, rest = key.partition(":")
    if kind is None or case not in CASES:
        return None
    return next((v for v in kind.levers if v.key == rest.partition(":")[0]), None)


def lever_year(engine: str, key: str) -> tuple[str, DriverLever, int] | None:
    """The case, lever and forecast year of a yearly lever input, or None for another input. A
    run needs the anchor years only; it can state a year between them, which the straight line
    then gives way to."""
    lever, year = lever_of(engine, key), key.rpartition(":y")[2]
    if lever is None or not lever.anchors or not year.isdecimal() or not 1 <= int(year) <= YEARS:
        return None
    return key.partition(":")[0], lever, int(year)


def between_anchors(engine: str, key: str) -> bool:
    """Whether an input is a lever's year between its anchors: one a run may leave out."""
    got = lever_year(engine, key)
    return got is not None and got[2] not in got[1].anchors


def _path_keys(case: str, v: DriverLever) -> list[str]:
    """Every input that can state the lever's path in a case."""
    whole = [f"{case}:{v.key}"]
    return [f"{whole[0]}:y{y}" for y in range(1, YEARS + 1)] if v.anchors else whole


def _check(i: Mapping[str, Any], kind: Archetype) -> dict[str, Any]:
    """The numeric inputs of a run; a missing or impossible one fails closed. On a sheet only
    their presence is checked: the kernel checks the values when it reads the sheet back."""
    f = {k: num(v) for k, v in i.items() if not isinstance(v, (str, dict, list, type(None)))}
    f.setdefault("overlay", 0.0)
    f.setdefault("basic_shares_m", f.get("diluted_shares_m"))
    on = sym(f["overlay"]) or bool(f["overlay"])
    # a sheet of a run without an overlay has no overlay cells, so its switch stays off
    on = on and (not sym(f["overlay"]) or "base:overlay_penetration:y1" in f)
    levers = dict(_lever_inputs(kind, on))
    needed = [*_MARKET, *_RATES, *_DATES, *(f"open:{k}" for k in kind.opening), "tax_rate:1"]
    missing = [k for k in (*needed, *levers) if k not in f and k.partition(":")[0] not in f]
    if missing:
        raise ValueError(f"driver inputs missing: {', '.join(missing[:8])}")
    f["overlay_built"] = on
    if sym(*f.values()):
        return f
    if (stated := i.get("company_class")) is not None and stated not in CLASSES:
        raise ValueError(f"unknown company_class {stated!r}; one of {', '.join(CLASSES)}")
    if stated == "financial":
        raise ValueError("a financial company needs a financial engine, not a driver model")
    if f["overlay"] not in (0, 1):
        raise ValueError("overlay is a switch: 0 or 1")
    if not f["overlay"] and f.get("open:overlay_acv_m"):
        raise ValueError("open:overlay_acv_m is set but the overlay is off: count it in the core")
    if bad := [k for k in _POSITIVE if f[k] <= 0]:
        raise ValueError(f"{bad[0]} must be positive")
    if bad := [k for k in ("cash_m", "total_debt_m") if f[k] < 0]:
        raise ValueError(f"{bad[0]} cannot be negative")
    if f["total_debt_m"] > 0 and "cost_of_debt" not in f:
        raise ValueError("driver inputs missing: cost_of_debt (the run has debt)")
    if not f["balance_date"] <= f["valuation_date"] <= f["fiscal_year_end"]:
        raise ValueError("the balance date, valuation date and fiscal year end must be in order")
    if f["fiscal_year_end"] - f["balance_date"] > DAYS + 1:
        raise ValueError("the balance sheet is more than a year before the fiscal year end")
    stated = {k: v for x, v in levers.items() for k in _path_keys(x.partition(":")[0], v) if k in f}
    for key, v in stated.items():
        if not v.low <= f[key] <= v.high:
            raise ValueError(f"{key} is outside {v.low:g} to {v.high:g}")
    return f


def _levers(f: Numbers, kind: Archetype, case: str) -> dict[str, list[Any]]:
    """Each lever's ten yearly values: straight lines between its anchor years, and the year's
    own value where the run states one between them."""
    out: dict[str, list[Any]] = {}
    for v in kind.levers:
        if not v.anchors or (v.overlay and not f["overlay_built"]):
            continue
        at = [f[f"{case}:{v.key}:y{a}"] for a in v.anchors]
        years = [at[0]]
        for (a, b), (low, high) in zip(pairwise(v.anchors), pairwise(at), strict=True):
            years += [low + (high - low) * n / (b - a) for n in range(1, b - a)] + [high]
        path = zip(_path_keys(case, v), years, strict=True)
        out[v.key] = [line(f"lever:{v.key}", k + 1, f.get(*x)) for k, x in enumerate(path)]
    return out


# --- shared valuation ------------------------------------------------------------------------


def _local_price(f: Numbers) -> Any:
    """The quote per ordinary share in the reporting currency."""
    traded = f.get("adr_ratio", 1.0) * f.get("fx_to_usd", 1.0)
    return line("local_price", None, f["price"] / traded)


def driver_wacc(f: Numbers) -> Any:
    """CAPM WACC with market-value weights; without debt it is the cost of equity."""
    cap = _local_price(f) * f["diluted_shares_m"]
    debt = line("debt_weight", None, f["total_debt_m"] / (f["total_debt_m"] + cap))
    equity_cost = f["risk_free_rate"] + f["beta"] * f["equity_risk_premium"]
    equity_cost = line("cost_of_equity", None, equity_cost)
    after_tax = f.get("cost_of_debt", 0.0) * (1 - f["long_run_tax_rate"])
    return (1 - debt) * equity_cost + debt * after_tax


def _discount_years(f: Numbers) -> list[Any]:
    """Years from the valuation date to the middle of each forecast year. Year 1 holds only the
    flow after the balance date; its middle is not before the valuation date."""
    left = f["fiscal_year_end"] - f["valuation_date"]
    middle = (f["balance_date"] + f["fiscal_year_end"]) / 2 - f["valuation_date"]
    times = [vmax(middle / DAYS, 0.0), *(k - 0.5 + left / DAYS for k in range(1, YEARS))]
    return [line("discount_years", k + 1, t) for k, t in enumerate(times)]


def _statement(f: Numbers, kind: Archetype, case: str) -> list[dict[str, Any]]:
    """The yearly forecast of a case down to owner free cash flow before interest. Stock
    compensation is a cost of GAAP operating income and is never added back."""
    lever = _levers(f, kind, case)
    rows = kind.lines(f, lever)
    ppe, deferred = f.get("open:ppe_m", 0.0), f["open:deferred_revenue_m"]
    receivables = f.get("open:receivables_m", 0.0)
    for k, r in enumerate(rows):
        y, rev = k + 1, r["revenue"]
        dep = line("depreciation", y, _path(f, "depreciation_rate", y) * ppe)
        # The cost ratios hold a normal charge for depreciation; a heavier path adds its excess.
        within = f"depreciation_in_costs_pct:{y}", "depreciation_in_costs_pct"
        held = _path(f, within[1], y) * rev if any(w in f for w in within) else dep
        opex = lever["sales_marketing"][k] + lever["research_development"][k]
        opex = line("operating_costs", y, rev * (opex + lever["general_admin"][k]))
        before_sbc = r["gross_profit"] - opex - dep + held
        r["non_gaap_operating_income"] = line("non_gaap_operating_income", y, before_sbc)
        r["sbc"] = line("sbc_cost", y, rev * lever["sbc"][k])
        r["one_offs"] = line("one_offs", y, rev * _path(f, "one_off_pct", y))
        r["amortization"] = line("amortization", y, _path(f, "amortization_m", y))
        ebit = before_sbc - r["sbc"] - r["one_offs"] - r["amortization"]
        r["ebit"] = ebit = line("gaap_operating_income", y, ebit)
        r["tax_rate"] = _path(f, "tax_rate", y)
        cash_tax = r["tax_rate"] * (1 - _path(f, "deferred_tax_share", y))
        r["cash_tax"] = line("cash_tax", y, vmax(ebit, 0.0) * cash_tax)
        r["capex"] = line("capital_expenditure", y, rev * lever["capex"][k])
        r["depreciation"] = dep
        ppe = line("property_and_equipment", y, ppe - dep + r["capex"])
        owed = line("receivables", y, _path(f, "receivables_pct", y) * rev)
        working = r["deferred_revenue"] - deferred - _path(f, "acquired_deferred_revenue_m", y)
        working = working - (owed - receivables)
        working = working - _path(f, "commission_pct", y) * r["contracts_added"]
        deferred, receivables = r["deferred_revenue"], owed
        working = working + _path(f, "other_operating_pct", y) * rev
        r["working_capital"] = line("working_capital", y, working)
        flow = ebit - r["cash_tax"] + dep + r["amortization"] + r["working_capital"] - r["capex"]
        r["owner_ufcf"] = line("owner_unlevered_fcf", y, flow)
        r["profit"] = ebit + r["amortization"]
        r["ebitda"] = line("ebitda_after_sbc", y, r["profit"] + dep)
    return rows


def _elapsed(f: Numbers) -> Any:
    """The part of year 1 not yet reported: whole quarters after the year-to-date figures."""
    return line("year_part_left", None, 1 - f.get("ytd:quarters", 0.0) / 4)


def _interest_expense(f: Numbers, year: int, floating: Any) -> Any:
    """Year 1 is the reported part plus the rest at the run rate; then the fixed cost of notes
    plus the floating debt still owed."""
    whole = f.get("fixed_interest_m", 0.0) + floating * _path(f, "floating_debt_rate", year)
    if year > 1:
        return whole
    rest = f.get("rest_interest_expense_m")
    return f.get("ytd:interest_expense_m", 0.0) + (_elapsed(f) * whole if rest is None else rest)


def _reported(f: Numbers) -> tuple[Any, Any]:
    """The owner free cash flow already reported in year 1, before and after interest."""
    levered = f.get("ytd:operating_cash_flow_m", 0.0) - f.get("ytd:capex_m", 0.0)
    levered = levered - f.get("ytd:sbc_m", 0.0)
    interest = f.get("ytd:interest_income_m", 0.0) - f.get("ytd:interest_expense_m", 0.0)
    levered = line("reported_levered_fcf", None, levered)
    unlevered = levered - interest * (1 - _path(f, "tax_rate", 1))
    return line("reported_unlevered_fcf", None, unlevered), levered


def _equity(f: Numbers, enterprise: Any) -> Any:
    held = f["cash_m"] + f.get("strategic_investments_m", 0.0)
    return enterprise + held - f["total_debt_m"]


def _per_share(f: Numbers, equity: Any) -> Any:
    traded = f.get("adr_ratio", 1.0) * f.get("fx_to_usd", 1.0)
    return equity / f["diluted_shares_m"] * traded


def _flows(f: Numbers, rows: list[dict[str, Any]]) -> list[Any]:
    """The flows that are still to come: year 1 without its reported part."""
    flows = [rows[0]["owner_ufcf"] - _reported(f)[0], *(r["owner_ufcf"] for r in rows[1:])]
    return [line("owner_fcf_to_come", k + 1, v) for k, v in enumerate(flows)]


def _valued(
    f: Numbers, rows: list[dict[str, Any]], multiple: Any, wacc: Any, mature: Any
) -> dict[str, Any]:
    """A case's value from its flows and a terminal value: the exit multiple of EBITDA after
    stock compensation, or for a mature company Gordon growth with reinvestment. The other
    method is its cross-check."""
    years, last = _discount_years(f), rows[-1]
    present = sum(
        line("pv_owner_fcf", k + 1, v / (1 + wacc) ** t)
        for k, (v, t) in enumerate(zip(_flows(f, rows), years, strict=True))
    )
    present = line("pv_flows", None, present)
    nopat = line("terminal_nopat", None, last["profit"] * (1 - f["long_run_tax_rate"]))
    exit_tv = line("exit_value", None, last["ebitda"] * multiple)
    g, ronic = f.get("long_run_g", LONG_RUN_G), f.get("ronic", RONIC)
    gordon_tv = line("gordon_value", None, gordon_value(nopat, g, wacc, ronic))
    if gordon_tv is None and mature is True:
        raise ValueError("a mature company needs WACC above long_run_g")
    to_now = line("terminal_discount", None, (1 + wacc) ** (years[-1] + 0.5))

    def valued(tv: Any) -> Any:
        return _per_share(f, _equity(f, present + tv / to_now))

    tv = line("terminal_value", None, iff(mature, gordon_tv, exit_tv))
    ended = line("pv_terminal", None, tv / to_now)
    enterprise = line("operating_value", None, present + ended)
    equity = line("equity_value_m", None, _equity(f, enterprise))
    share = iff(same(enterprise, 0), 0.0, lambda: ended / enterprise)
    by_gordon = iff(known(gordon_tv), lambda: valued(gordon_tv), None)
    other = iff(mature, lambda: valued(exit_tv), by_gordon)
    return {
        "value_per_share": line("value_per_share", None, _per_share(f, equity)),
        "equity_value_m": equity,
        "operating_value_m": enterprise,
        "pv_flows_m": present,
        "terminal_share": line("terminal_share", None, share),
        "terminal_ebitda_m": last["ebitda"],
        "terminal_nopat_m": nopat,
        "terminal_value_m": tv,
        "cross_check_value": line("cross_check_value", None, other),
    }


def _terminal_checks(
    f: Numbers, rows: list[dict[str, Any]], got: Mapping[str, Any], multiple: Any, wacc: Any
) -> dict[str, Any]:
    """What the case's exit multiple assumes (``dcf_terminal``), against the Treasury yield and
    the range a fade supports. Never an input to the value."""
    last, prior = rows[-1], rows[-2]
    nopat, metric = got["terminal_nopat_m"], last["ebitda"]
    g, ronic = f.get("long_run_g", LONG_RUN_G), f.get("ronic", RONIC)
    treasury, years = f["risk_free_rate"], f.get("fade_years", float(FADE_YEARS))
    implied = line("implied_growth", None, implied_growth(metric * multiple, nopat, wacc, ronic))
    growth = last["revenue"] / prior["revenue"] - 1
    profit = iff(prior["profit"] > 0, lambda: last["profit"] / prior["profit"] - 1, growth)
    growth = line("final_revenue_growth", None, growth)
    profit = line("final_profit_growth", None, profit)
    low, high = fade_range(nopat, growth, profit, g, years, wacc, ronic, metric)
    low, high = line("fade_low", None, low), line("fade_high", None, high)
    at_treasury = line("treasury_value", None, gordon_value(nopat, treasury, wacc, ronic))
    usable = both(known(at_treasury), nopat > 0, metric > 0)
    supported = iff(usable, lambda: at_treasury / metric, None)
    return {
        "implied_g": implied,
        "treasury_g_multiple": line("treasury_multiple", None, supported),
        "fade_low": low,
        "fade_high": high,
        "implied_g_check": line("implied_growth_check", None, growth_check(implied, treasury)),
        "fade_check": line("fade_check", None, fade_check(multiple, low, high)),
    }


def _owners(f: Numbers, rows: list[dict[str, Any]], case: str) -> dict[str, Any]:
    """Cash, floating debt and the share count after buybacks, then per-share figures and the
    yearly return on today's price. Interest uses opening balances and buybacks a price path
    set by input, so nothing here is circular and none of it moves the value. Buybacks stop at
    ``SHARE_FLOOR``; the cash they do not spend stays in the company."""
    elapsed, floating = _elapsed(f), f.get("open:floating_debt_m", 0.0)
    cash, shares = f["cash_m"], f["basic_shares_m"]
    dilutive = f["diluted_shares_m"] - shares
    rise, price = f.get(f"{case}:buyback_price_growth", 0.0), _local_price(f)
    for k, r in enumerate(rows):
        y = k + 1
        income = cash * _path(f, "cash_yield", y)
        if y == 1:
            income = f.get("ytd:interest_income_m", 0.0) + elapsed * income
        interest = line("net_interest", y, income - _interest_expense(f, y, floating))
        flow = r["owner_ufcf"] + interest * (1 - r["tax_rate"])
        r["owner_fcf"] = flow = line("owner_levered_fcf", y, flow)
        average = shares + dilutive
        if y == 1:
            cash = cash + flow - _reported(f)[1]
            average = f.get("first_year_diluted_m", average)
        else:
            repaid = _path(f, "floating_debt_repaid_m", y)
            paid = line("buyback_price", y, price * (1 + rise) ** (y - 1.5))
            room = (shares - f["basic_shares_m"] * SHARE_FLOOR) * paid
            spent = line("buybacks", y, vmin(_path(f, "buyback_share", y) * flow, room))
            before, shares = shares, line("basic_shares", y, shares - spent / paid)
            cash, floating = cash + flow - spent - repaid, floating - repaid
            average = (before + shares) / 2 + dilutive
        floating = line("floating_debt", y, floating)
        average = line("diluted_shares", y, average)
        r["cash"] = cash = line("cash", y, cash)
        r["shares"] = shares = line("basic_shares", y, shares)
        r["owner_fcf_per_share"] = line("owner_fcf_per_share", y, flow / average)
        after_tax = 1 - _path(f, "non_gaap_tax_rate", y, 0.21)
        adjusted = (r["non_gaap_operating_income"] + interest) * after_tax / average
        r["non_gaap_eps"] = line("non_gaap_eps", y, adjusted)
    first = rows[0]
    out: dict[str, Any] = {
        "guidance": {
            "subscription_revenue": first.get("subscription_revenue", first["revenue"]),
            "revenue": first["revenue"],
            "gaap_operating_margin": first["ebit"] / first["revenue"],
            "non_gaap_operating_margin": first["non_gaap_operating_income"] / first["revenue"],
            "free_cash_flow_margin": (first["owner_fcf"] + first["sbc"]) / first["revenue"],
            "non_gaap_eps": first["non_gaap_eps"],
        }
    }
    times, sale = _discount_years(f), f.get(f"{case}:exit_fcf_multiple")
    for y in RETURN_YEARS if sale is not None else ():
        sold = rows[y - 1]["owner_fcf_per_share"] * sale / price
        sold = line(f"money_multiple_{y}", None, sold)
        rate = iff(sold > 0, lambda s=sold, y=y: s ** (1 / (times[y - 1] + 0.5)) - 1, None)
        out[f"return_year_{y}"] = line(f"return_year_{y}", None, rate)
    return out


def _class(i: Mapping[str, Any]) -> Any:
    stated = i.get("company_class")
    return "unclassified" if stated is None else stated


def _mature(i: Mapping[str, Any]) -> Any:
    """Whether the class policy (``terminal_policy``) puts Gordon growth first."""
    return same(_class(i), "mature")


def value(engine: str, i: Mapping[str, Any]) -> Any:
    """The base value per share alone: what a reverse DCF solves on."""
    kind = ARCHETYPES[engine.removeprefix(PREFIX)]
    f = _check(i, kind)
    rows = _statement(f, kind, "base")
    wacc = line("wacc", None, driver_wacc(f))
    return _valued(f, rows, f["base:exit_multiple"], wacc, _mature(i))["value_per_share"]


def _run(i: Mapping[str, Any], kind: Archetype) -> dict[str, Any]:
    """The base case, the checks of all three and the class test."""
    f, mature = _check(i, kind), _mature(i)
    wacc = line("wacc", None, driver_wacc(f))
    done: dict[str, dict[str, Any]] = {}

    def case(name: str) -> None:
        rows, multiple = _statement(f, kind, name), f[f"{name}:exit_multiple"]
        got = _valued(f, rows, multiple, wacc, mature)
        got |= _terminal_checks(f, rows, got, multiple, wacc) | _owners(f, rows, name)
        done[name] = got | {"rows": rows}

    case("base")
    for name in ("bear", "bull"):
        with section(name.title()):
            case(name)
    base = done["base"]
    out: dict[str, Any] = {"value_per_share": base["value_per_share"], "wacc": wacc}
    whole = ("equity_value_m", "operating_value_m", "pv_flows_m", "terminal_share")
    out |= {k: base[k] for k in whole}
    each = ("terminal_ebitda_m", "terminal_nopat_m", "implied_g", "treasury_g_multiple")
    each += ("fade_low", "fade_high", "implied_g_check", "fade_check", "cross_check_value")
    each += tuple(f"return_year_{y}" for y in RETURN_YEARS if f"return_year_{y}" in base)
    out |= {k: {c: done[c].get(k) for c in CASES} for k in each}
    out["guidance"] = base["guidance"]
    last, prior = base["rows"][-1]["revenue"], base["rows"][-2]["revenue"]
    out["terminal_growth"] = last / prior - 1
    grows = out["terminal_growth"] - f["risk_free_rate"] > f.get("growth_room", GROWTH_ROOM)
    out["class_suggested"] = iff(grows, "growth", "mature")
    stated = _class(i)
    out["class_check"] = iff(
        same(stated, "unclassified"),
        "UNCLASSIFIED",
        lambda: iff(same(stated, out["class_suggested"]), "OK", "REVIEW"),
    )
    out["rows"] = [{"year": k + 1, **r} for k, r in enumerate(base["rows"])]
    out["scenarios"] = {c: done[c]["value_per_share"] for c in CASES}
    return out


def acv(i: Mapping[str, Any]) -> dict[str, Any]:
    """A company that sells yearly contracts: ``_acv_lines`` on the shared valuation."""
    return _run(i, ARCHETYPES["acv"])


ENGINES: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {PREFIX + "acv": acv}


# --- sensitivity -----------------------------------------------------------------------------


def grid(engine: str, i: Mapping[str, Any]) -> dict[str, Any]:
    """The base value over WACC and the exit multiple."""
    kind = ARCHETYPES[engine.removeprefix(PREFIX)]
    f = _check(i, kind)
    rows, wacc = _statement(f, kind, "base"), driver_wacc(f)
    turns = [f["base:exit_multiple"] + d for d in GRID_TURNS]
    return {
        "wacc_axis": [wacc + d for d in GRID_WACC],
        "multiple_axis": turns,
        "values": [
            [_valued(f, rows, m, wacc + d, False)["value_per_share"] for d in GRID_WACC]
            for m in turns
        ],
    }


def ranking(engine: str, i: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What each group of levers is worth in dollars per share: the base case with that group
    alone at its bear and at its bull path, widest range first. Groups interact, so the lines
    do not add up to the bear or bull value."""
    kind = ARCHETYPES[engine.removeprefix(PREFIX)]
    start, out = value(engine, i), list[dict[str, Any]]()
    groups = dict.fromkeys(v.group for v in kind.levers if i.get("overlay") or not v.overlay)
    for group in groups:
        levers = [v for v in kind.levers if v.group == group]
        held = {k for v in levers for k in _path_keys("base", v)}
        rest = {k: x for k, x in i.items() if k not in held}
        moved = {
            case: value(
                engine,
                rest
                | {
                    f"base:{k.partition(':')[2]}": i[k]
                    for v in levers
                    for k in _path_keys(case, v)
                    if k in i
                },
            )
            - start
            for case in ("bear", "bull")
        }
        swing = max(*moved.values(), 0.0) - min(*moved.values(), 0.0)
        out.append({"group": group, **moved, "swing": swing})
    return sorted(out, key=lambda r: -r["swing"])


def growth_lever(i: Mapping[str, Any], x: Any) -> dict[str, Any]:
    """Reverse DCF: a parallel shift of the base expansion path."""
    keys = [k for k in i if k.startswith("base:expansion:")]
    return {**i, **{k: num(i[k]) + x for k in keys}}


def ordinal(day: str) -> int:
    """A date as the engines read it."""
    return dt.date.fromisoformat(day).toordinal()
