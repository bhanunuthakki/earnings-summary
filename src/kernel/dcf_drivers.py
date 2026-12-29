"""``dcf_drivers``: DCF engines built on business drivers, one archetype for each kind of company.

An archetype (``dcf_archetypes``) forecasts the lines that make a business what it is: contract
value and customer loss, segments on one capital base, gross volume and take rate, wafers and
price, or channels and inventory. The shared code does the rest the same way for each: a GAAP
income statement that charges stock compensation once, tax, reinvestment, owner free cash flow,
WACC, the terminal policy (``dcf_terminal``), the equity bridge, buybacks and three parallel
cases. Money is in millions, rates are decimals and forecast year 1 is the fiscal year in
progress, of which only the part not yet reported is valued.

``dcf_specs/<TICKER>.json`` names an issuer's archetype, segments, levers and checks, never a
figure or a view: the repository is public, so values, debates and class reasons stay in the
stored run. A new company is a new spec; code here never names one.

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

from kernel import dcf_exit
from kernel.dcf_archetypes import (
    ARCHETYPES,
    DAYS,
    EXIT_Y5,
    OVERLAY,
    SLOTS,
    SUPPORT,
    YEARS,
    Archetype,
    DriverLever,
    Numbers,
    yearly,
)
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
OPENING_GAP = 0.01  # how far the opening parts of revenue may be from the whole
SHARE_FLOOR = 0.5  # buybacks stop when this part of today's shares is left
CREDIT_CASH = "ytd:credit_cash_m"  # the cash of a credit book in the reported part of year 1
GRID_WACC = (-0.01, -0.005, 0.0, 0.005, 0.01)
GRID_TURNS = (-4, -2, 0, 2, 4)
# The forecast lines of year 1 that a company's guidance can be tested against.
GUIDANCE_LINES = (
    "subscription_revenue",
    "revenue",
    "gaap_operating_margin",
    "non_gaap_operating_margin",
    "adjusted_ebitda_margin",
    "capital_expenditure",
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
class Segment:
    """What a segment slot is called; ``units`` and ``price`` when it is built from them."""

    key: str
    label: str
    units: str | None
    price: str | None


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
    segments: tuple[Segment, ...] = ()
    historical_metrics: tuple[tuple[str, str], ...] = ()


class SpecError(ValueError):
    """A spec that the loader refuses."""


_SPEC_KEYS = frozenset(
    {"ticker", "schema", "archetype", "margin_basis", "overlay", "levers", "cross_checks"}
    | {"guidance_tests", "not_modeled"}
)
_OPTIONAL_SPEC_KEYS = frozenset({"historical_metrics"})
_HISTORY_SLOTS = frozenset(
    {
        *(f"{s}_volume" for s in SLOTS),
        *(f"{s}_revenue" for s in SLOTS),
        "payment_volume",
        "overlay_revenue",
        "credit_book",
        "adjusted_fcf",
        "opex_provision",
    }
)
_LEVER_KEYS = frozenset({"key", "label", "unit", "better", "disclosed"})
_SEGMENT_KEYS = frozenset({"key", "label", "units", "price"})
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


def _segments(value: Any, kind: Archetype) -> tuple[Segment, ...]:
    """The named segments of a spec: the archetype's slots in order, none left out."""
    out: list[Segment] = []
    for n, item in enumerate(_items("segments", value)):
        where = f"segments[{n}]"
        got = _fields(where, item, _SEGMENT_KEYS)
        if n >= len(SLOTS) or got["key"] != SLOTS[n]:
            raise SpecError(f"{where}: the keys are {', '.join(SLOTS)}, in that order")
        if (got["units"] is None) != (got["price"] is None):
            raise SpecError(f"{where}: units and price are both named or both null")
        if kind.priced and got["units"] is None:
            raise SpecError(f"{where}: this archetype needs the units and the price of a segment")
        named = [_text(f"{where} {k}", got[k]) if got[k] else None for k in ("units", "price")]
        out.append(Segment(SLOTS[n], _text(f"{where} label", got["label"]), *named))
    low, high = kind.segments
    if not low <= len(out) <= high:
        raise SpecError(f"segments: {low} to {high} are needed, not {len(out)}")
    return tuple(out)


def parse_spec(body: Any) -> Spec:
    """A spec from its JSON body. It must hold every lever of its archetype once (those of an
    overlay, a segment, a segment's price or a support cost only when the company has one) and no
    figure except the schema number."""
    stated = str(cast(dict[str, Any], body).get("archetype")) if isinstance(body, dict) else ""
    segmented = stated in ARCHETYPES and ARCHETYPES[stated].segments[1] > 0
    required = _SPEC_KEYS | {"segments"} if segmented else _SPEC_KEYS
    present_opt: frozenset[str] = (
        frozenset(_OPTIONAL_SPEC_KEYS & set(cast(dict[str, Any], body)))
        if isinstance(body, dict)
        else frozenset()
    )
    got = _fields("spec", body, required | present_opt)
    if got["schema"] != 1:
        raise SpecError(f"unknown schema {got['schema']!r}")
    _no_figures("spec", {k: v for k, v in got.items() if k != "schema"})
    if not isinstance(got["ticker"], str) or not re.fullmatch(r"[A-Z0-9.\-]{1,12}", got["ticker"]):
        raise SpecError("spec: ticker is not a symbol")
    if not isinstance(got["archetype"], str) or got["archetype"] not in ARCHETYPES:
        raise SpecError(f"unknown archetype {got['archetype']!r}; one of {', '.join(ARCHETYPES)}")
    if got["margin_basis"] != "gaap":
        raise SpecError("margin_basis must be gaap: a driver model charges stock compensation once")
    overlay = _fields("overlay", got["overlay"], frozenset({"enabled", "label"}))
    if not isinstance(overlay["enabled"], bool):
        raise SpecError("overlay: enabled is true or false")
    if not overlay["enabled"] and overlay["label"] is not None:
        raise SpecError("overlay: a label without an enabled overlay")
    named = _text("overlay label", overlay["label"]) if overlay["enabled"] else None
    kind = ARCHETYPES[got["archetype"]]
    segments = _segments(got["segments"], kind) if segmented else ()
    parts = {"", *(v.key for v in segments), *(f"{v.key}_price" for v in segments if v.units)}
    parts |= {OVERLAY} if named else set()
    listed = _items("levers", got["levers"])
    for optional in (SUPPORT, EXIT_Y5):
        names = {v.key for v in kind.levers if v.part == optional}
        if any(isinstance(v, dict) and cast(dict[str, Any], v).get("key") in names for v in listed):
            parts.add(optional)
    known = {v.key: v for v in kind.levers if v.part in parts}
    levers = tuple(_spec_lever(v, known) for v in listed)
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
    hist_metrics: list[tuple[str, str]] = []
    if "historical_metrics" in got:
        raw_hm = got["historical_metrics"]
        if not isinstance(raw_hm, dict):
            raise SpecError("historical_metrics: an object is needed")
        for slot_key, metric_val in cast(dict[str, Any], raw_hm).items():
            if slot_key not in _HISTORY_SLOTS:
                raise SpecError(f"historical_metrics: unknown slot {slot_key!r}")
            m = _METRIC.fullmatch(metric_val) if isinstance(metric_val, str) else None
            if m is None or m[1] not in (None, got["ticker"]):
                raise SpecError(
                    f"historical_metrics.{slot_key}: metric is not a stored metric key of the issuer"
                )
            hist_metrics.append((slot_key, metric_val))
    return Spec(
        ticker=got["ticker"],
        archetype=got["archetype"],
        margin_basis=got["margin_basis"],
        overlay=named,
        levers=levers,
        cross_checks=tuple(checks),
        guidance_tests=tuple(tests),
        not_modeled=tuple(gaps),
        segments=segments,
        historical_metrics=tuple(hist_metrics),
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
    """Refuse a run whose engine, overlay or segments are not those its issuer's spec states."""
    if engine != PREFIX + spec.archetype:
        raise SpecError(f"{spec.ticker}: the spec's engine is {PREFIX + spec.archetype}")
    if bool(inputs.get("overlay")) != (spec.overlay is not None):
        raise SpecError(f"{spec.ticker}: the run's overlay switch differs from the spec")
    stated, used = {v.key for v in spec.levers}, {v.key for v in levers_in_use(engine, inputs)}
    if differ := sorted((stated ^ used) - {"exit_multiple_y5"}):
        raise SpecError(f"{spec.ticker}: the run and the spec differ on {', '.join(differ[:4])}")


# --- inputs ----------------------------------------------------------------------------------

_MARKET = ("price", "diluted_shares_m", "cash_m", "total_debt_m")
_RATES = ("risk_free_rate", "beta", "equity_risk_premium", "long_run_tax_rate")
_DATES = ("valuation_date", "balance_date", "fiscal_year_end")  # date ordinals
_POSITIVE = ("price", "diluted_shares_m", "open:revenue_m")


def _in_use(kind: Archetype, i: Mapping[str, Any]) -> tuple[DriverLever, ...]:
    """The levers a run has: those of every company and those of each part it states. A part is
    stated by any of its inputs; the overlay by its switch."""
    fewest = SLOTS[: kind.segments[0]]
    parts = {"", *fewest}
    for v in kind.levers:
        if v.part and any(k in i for case in CASES for k in _path_keys(case, v)):
            parts.add(v.part)
    switch = i.get("overlay")
    if not sym(switch):  # a sheet has overlay cells only when its run has the overlay
        parts = parts | {OVERLAY} if switch else parts - {OVERLAY}
    if kind.priced:
        parts |= {f"{slot}_price" for slot in SLOTS if slot in parts}
    return tuple(v for v in kind.levers if v.part in parts)


def levers_in_use(engine: str, i: Mapping[str, Any]) -> tuple[DriverLever, ...]:
    """The levers of a run, in the archetype's order."""
    return _in_use(ARCHETYPES[engine.removeprefix(PREFIX)], i)


def _lever_inputs(levers: Iterable[DriverLever]) -> Iterable[tuple[str, DriverLever]]:
    levers = tuple(levers)
    for case in CASES:
        for v in levers:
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


def optional_lever(engine: str, key: str) -> bool:
    """Whether an input is an optional driver lever (such as ``exit_multiple_y5``) or optional
    overlay credit-allowance input (``open:credit_allowance_m``, ``credit_allowance_pct``) a run
    may add or drop."""
    if engine == f"{PREFIX}take_rate":
        if key in ("open:credit_allowance_m", "credit_allowance_pct"):
            return True
        head, sep, tail = key.partition(":")
        if sep and head == "credit_allowance_pct" and tail.isdigit() and 1 <= int(tail) <= YEARS:
            return True
    lever = lever_of(engine, key)
    if lever is None or lever.part != EXIT_Y5:
        return False
    case, _, rest = key.partition(":")
    return case in CASES and rest == lever.key


def _path_keys(case: str, v: DriverLever) -> list[str]:
    """Every input that can state the lever's path in a case."""
    whole = [f"{case}:{v.key}"]
    return [f"{whole[0]}:y{y}" for y in range(1, YEARS + 1)] if v.anchors else whole


def _needed(f: Numbers, kind: Archetype, parts: set[str]) -> list[str]:
    """The balances and yearly lines a run needs beside its levers. A yearly line that carries
    an opening figure on, and that figure, come together."""
    out = [f"open:{k}" for k in kind.opening]
    for slot in (s for s in SLOTS if s in parts):
        out += [f"open:{slot}_{k}_m" for k in dict.fromkeys(("revenue", kind.volume))]
        out += [f"open:{slot}_units_m"] if f"{slot}_price" in parts else []
    if OVERLAY in parts:
        out += [f"open:{k}" for k in kind.overlay_opening]
    paths = list(kind.needed_paths)
    for opening, path in kind.balances:
        if f"open:{opening}" in f:
            paths.append(path)
        elif any(k in f for k in (path, *(f"{path}:{y}" for y in range(1, YEARS + 1)))):
            out.append(f"open:{opening}")
    return out + [f"{path}:{y}" for path in dict.fromkeys(paths) for y in range(1, YEARS + 1)]


def _opening_adds_up(f: Numbers, parts: set[str]) -> None:
    """The segments must be the whole company, or the forecast would start from another one."""
    keys = [f"open:{slot}_revenue_m" for slot in SLOTS if slot in parts]
    if bad := [k for k in f if k.startswith("open:seg_") and f[k] <= 0]:
        raise ValueError(f"{bad[0]} must be positive")
    if keys:
        whole = sum(f[k] for k in keys) + f.get("open:other_revenue_m", 0.0)
        whole += f["open:overlay_revenue_m"] if OVERLAY in parts else 0.0
        if abs(whole / f["open:revenue_m"] - 1) > OPENING_GAP:
            raise ValueError(
                f"the opening revenue of the parts adds up to {whole:,.0f}m, "
                f"not to open:revenue_m ({f['open:revenue_m']:,.0f}m)"
            )


def _check(i: Mapping[str, Any], kind: Archetype) -> dict[str, Any]:
    """The numeric inputs of a run; a missing or impossible one fails closed. On a sheet only
    their presence is checked: the kernel checks the values when it reads the sheet back."""
    f = {k: num(v) for k, v in i.items() if not isinstance(v, (str, dict, list, type(None)))}
    f.setdefault("overlay", 0.0)
    f.setdefault("basic_shares_m", f.get("diluted_shares_m"))
    used = _in_use(kind, f)
    parts, levers = {v.part for v in used}, dict(_lever_inputs(used))
    needed = [*_MARKET, *_RATES, *_DATES, *_needed(f, kind, parts), "tax_rate:1"]
    missing = [k for k in (*needed, *levers) if k not in f and k.partition(":")[0] not in f]
    if missing:
        raise ValueError(f"driver inputs missing: {', '.join(missing[:8])}")
    f["levers"] = used
    if sym(*f.values()):
        return f
    if (stated := i.get("company_class")) is not None and stated not in CLASSES:
        raise ValueError(f"unknown company_class {stated!r}; one of {', '.join(CLASSES)}")
    if stated == "financial":
        raise ValueError("a financial company needs a financial engine, not a driver model")
    if f["overlay"] not in (0, 1):
        raise ValueError("overlay is a switch: 0 or 1")
    for key in ("open:overlay_acv_m", *(f"open:{k}" for k in kind.overlay_opening)):
        if not f["overlay"] and f.get(key):
            raise ValueError(f"{key} is set but the overlay is off: count it in the core")
    has_allow_keys = (
        "open:credit_allowance_m" in f
        or "credit_allowance_pct" in f
        or any(k.startswith("credit_allowance_pct:") for k in f)
    )
    if f["overlay"] and "credit_book_m" in kind.overlay_opening:
        if CREDIT_CASH not in f and any(f[k] for k in f if k.startswith("ytd:")):
            raise ValueError(
                f"driver inputs missing: {CREDIT_CASH} (the owners' cash that the credit book has "
                "taken in the reported part of the year, below zero when it took cash)"
            )
        open_allow = f.get("open:credit_allowance_m")
        if has_allow_keys and "credit_allowance_pct" not in f and "credit_allowance_pct:1" not in f:
            raise ValueError(
                "driver inputs missing: credit_allowance_pct (required whenever "
                "open:credit_allowance_m or a yearly credit_allowance_pct path is set)"
            )
        if open_allow is not None:
            if open_allow < 0 or open_allow > f["open:credit_book_m"]:
                raise ValueError(
                    "open:credit_allowance_m must sit between 0 and open:credit_book_m"
                )
            y1_funded = yearly(f, "credit_funded_share", 1)
            if (
                f["open:credit_book_m"] > 0
                and (open_allow / f["open:credit_book_m"]) + y1_funded > 1.0 + 1e-9
            ):
                raise ValueError(
                    "open:credit_allowance_m / open:credit_book_m + credit_funded_share:1 "
                    "exceeds 100% of gross loans (opening debt would exceed net loans)"
                )
        for y in range(1, YEARS + 1):
            allow = yearly(f, "credit_allowance_pct", y)
            funded = yearly(f, "credit_funded_share", y)
            if not 0.0 <= allow <= 1.0:
                raise ValueError(f"credit_allowance_pct:{y} must sit between 0 and 1")
            if allow + funded > 1.0 + 1e-9:
                raise ValueError(
                    f"credit_allowance_pct ({allow:.2%}) + credit_funded_share ({funded:.2%}) "
                    f"in year {y} exceeds 100% of gross loans (debt would exceed net loans)"
                )
    else:
        if f.get(CREDIT_CASH):
            raise ValueError(f"{CREDIT_CASH} is set but the run has no credit book")
        if has_allow_keys:
            raise ValueError("credit allowance inputs are set but the run has no credit book")
    slots = [slot in parts for slot in SLOTS]
    if slots != sorted(slots, reverse=True):
        raise ValueError(f"the segments are {', '.join(SLOTS)}, in that order")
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
    _opening_adds_up(f, parts)
    return f


def _levers(f: Numbers, case: str) -> dict[str, list[Any]]:
    """Each lever's ten yearly values: straight lines between its anchor years, and the year's
    own value where the run states one between them."""
    out: dict[str, list[Any]] = {}
    for v in (v for v in f["levers"] if v.anchors):
        at = [f[f"{case}:{v.key}:y{a}"] for a in v.anchors]
        years = [at[0]]
        for (a, b), (low, high) in zip(pairwise(v.anchors), pairwise(at), strict=True):
            years += [low + (high - low) * n / (b - a) for n in range(1, b - a)] + [high]
        stated = zip(_path_keys(case, v), years, strict=True)
        out[v.key] = [line(f"lever:{v.key}", k + 1, f.get(*x)) for k, x in enumerate(stated)]
    return out


# --- shared valuation ------------------------------------------------------------------------


def _local_price(f: Numbers) -> Any:
    """The quote per ordinary share in the reporting currency."""
    traded = f.get("adr_ratio", 1.0) * f.get("fx_to_usd", 1.0)
    return line("local_price", None, f["price"] / traded)


def cost_of_equity(f: Numbers) -> Any:
    """CAPM cost of equity with full country risk premium."""
    equity_cost = f["risk_free_rate"] + f["beta"] * f["equity_risk_premium"]
    return equity_cost + f.get("country_risk_premium", 0.0)


def driver_wacc(f: Numbers) -> Any:
    """CAPM WACC with market-value weights; without debt it is the cost of equity."""
    cap = _local_price(f) * f["diluted_shares_m"]
    debt = line("debt_weight", None, f["total_debt_m"] / (f["total_debt_m"] + cap))
    equity_cost = line("cost_of_equity", None, cost_of_equity(f))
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
    lever = _levers(f, case)
    rows = kind.lines(f, lever)
    costs = [v.key for v in f["levers"] if v.group == "operating_expenses"]
    ppe, receivables = f.get("open:ppe_m", 0.0), f.get("open:receivables_m", 0.0)
    deferred = f.get("open:deferred_revenue_m", 0.0)
    held_stock, payables = (f.get(f"open:{k}_m", 0.0) for k in ("inventory", "payables"))
    for k, r in enumerate(rows):
        y, rev = k + 1, r["revenue"]
        dep = line("depreciation", y, yearly(f, "depreciation_rate", y) * ppe)
        # The part of depreciation the cost ratios already hold; what is above it is a cost. By
        # default that is all of it, or none where the archetype sets depreciation apart.
        within = f"depreciation_in_costs_pct:{y}", "depreciation_in_costs_pct"
        held = 0.0 if kind.depreciates else dep
        held = yearly(f, within[1], y) * rev if any(w in f for w in within) else held
        opex = line("operating_costs", y, rev * sum(lever[c][k] for c in costs))
        before_sbc = r["gross_profit"] - opex - r.get("credit_losses", 0.0) - dep + held
        r["non_gaap_operating_income"] = line("non_gaap_operating_income", y, before_sbc)
        r["sbc"] = line("sbc_cost", y, rev * lever["sbc"][k])
        r["one_offs"] = line("one_offs", y, rev * yearly(f, "one_off_pct", y))
        r["amortization"] = line("amortization", y, yearly(f, "amortization_m", y))
        ebit = before_sbc - r["sbc"] - r["one_offs"] - r["amortization"]
        r["ebit"] = ebit = line("gaap_operating_income", y, ebit)
        r["tax_rate"] = yearly(f, "tax_rate", y)
        cash_tax = r["tax_rate"] * (1 - yearly(f, "deferred_tax_share", y))
        r["cash_tax"] = line("cash_tax", y, vmax(ebit, 0.0) * cash_tax)
        r["capex"] = line("capital_expenditure", y, rev * lever["capex"][k])
        r["depreciation"] = dep
        ppe = line("property_and_equipment", y, ppe - dep + r["capex"])
        owed = line("receivables", y, yearly(f, "receivables_pct", y) * rev)
        for name in ("deferred_revenue", "inventory", "payables"):
            if name not in r and f"open:{name}_m" in f:
                r[name] = line(name, y, yearly(f, f"{name}_pct", y) * rev)
        now_deferred, now_stock = r.get("deferred_revenue", 0.0), r.get("inventory", 0.0)
        working = now_deferred - deferred - yearly(f, "acquired_deferred_revenue_m", y)
        working = working + (receivables - owed) + (held_stock - now_stock)
        working = working + (r.get("payables", 0.0) - payables) + r.get("credit_cash", 0.0)
        working = working - yearly(f, "commission_pct", y) * r.get("contracts_added", 0.0)
        deferred, receivables, held_stock = now_deferred, owed, now_stock
        payables = r.get("payables", 0.0)
        working = working + yearly(f, "other_operating_pct", y) * rev
        r["working_capital"] = line("working_capital", y, working)
        flow = ebit - r["cash_tax"] + dep + r["amortization"] + r["working_capital"] - r["capex"]
        r["owner_ufcf"] = line("owner_unlevered_fcf", y, flow)
        r["profit"] = ebit + r["amortization"]
        r["ebitda"] = line("ebitda_after_sbc", y, r["profit"] + dep)
        if kind.capital:
            r["capital"] = ppe + receivables + held_stock - payables - deferred
    return rows


def _over(part: Any, whole: Any) -> Any:
    """``part / whole``, or nothing when there is no positive whole to divide by."""
    return iff(whole > 0, lambda: part / whole, None)


def _capital_check(f: Numbers, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """What the forecast's investment earns: the yearly return on operating capital, and the
    profit added for each unit of capital added, against the return the terminal value assumes
    (``ronic``). Capital is equipment and working balances, without goodwill. It never feeds the
    value."""
    kept = 1 - f["long_run_tax_rate"]
    opening = f["open:ppe_m"] + f.get("open:receivables_m", 0.0) + f.get("open:inventory_m", 0.0)
    opening = opening - f.get("open:payables_m", 0.0) - f.get("open:deferred_revenue_m", 0.0)
    opening = line("opening_capital", None, opening)
    held = [opening, *(r["capital"] for r in rows)]
    for k, r in enumerate(rows):
        y, before = k + 1, held[k]
        nopat = r["nopat"] = line("nopat", y, r["profit"] * kept)
        r["return_on_capital"] = line("return_on_capital", y, _over(nopat, before))
        held[y] = r["capital"] = line("operating_capital", y, r["capital"])
    added, more = held[-2] - opening, rows[-1]["nopat"] - rows[0]["nopat"]
    got = line("new_capital_return", None, _over(more, added))
    low = lambda: iff(got < f.get("ronic", RONIC), "REVIEW", "OK")  # noqa: E731
    check = line("new_capital_check", None, iff(known(got), low, "UNAVAILABLE"))
    return {"new_capital_return": got, "new_capital_check": check}


def _elapsed(f: Numbers) -> Any:
    """The part of year 1 not yet reported: whole quarters after the year-to-date figures."""
    return line("year_part_left", None, 1 - f.get("ytd:quarters", 0.0) / 4)


def _interest_expense(f: Numbers, year: int, floating: Any) -> Any:
    """Year 1 is the reported part plus the rest at the run rate; then the fixed cost of notes
    plus the floating debt still owed."""
    whole = f.get("fixed_interest_m", 0.0) + floating * yearly(f, "floating_debt_rate", year)
    if year > 1:
        return whole
    rest = f.get("rest_interest_expense_m")
    return f.get("ytd:interest_expense_m", 0.0) + (_elapsed(f) * whole if rest is None else rest)


def _reported(f: Numbers) -> tuple[Any, Any]:
    """The owner free cash flow already reported in year 1, before and after interest. The cash a
    credit book took is not in operating cash flow, so it is an input of its own, with the sign of
    the ``credit_cash`` line."""
    levered = f.get("ytd:operating_cash_flow_m", 0.0) - f.get("ytd:capex_m", 0.0)
    levered = levered - f.get("ytd:sbc_m", 0.0) + f.get(CREDIT_CASH, 0.0)
    interest = f.get("ytd:interest_income_m", 0.0) - f.get("ytd:interest_expense_m", 0.0)
    levered = line("reported_levered_fcf", None, levered)
    unlevered = levered - interest * (1 - yearly(f, "tax_rate", 1))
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
        "pv_terminal_m": ended,
        "terminal_share": line("terminal_share", None, share),
        "terminal_ebitda_m": last["ebitda"],
        "terminal_nopat_m": nopat,
        "terminal_value_m": tv,
        "cross_check_value": line("cross_check_value", None, other),
    }


def _terminal_checks(
    f: Numbers,
    rows: list[dict[str, Any]],
    got: Mapping[str, Any],
    multiple: Any,
    wacc: Any,
    capital_check: Any = None,
) -> dict[str, Any]:
    """What the case's exit multiple assumes (``dcf_terminal``), against the Treasury yield and
    the range a fade supports. Never an input to the value. When the case's own forecast return
    on new capital is below the assumed terminal return (``capital_check == "REVIEW"``), neither
    terminal test can clear as OK."""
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
    ig_check = growth_check(implied, treasury)
    f_check = fade_check(multiple, low, high)
    if capital_check is not None:
        ig_check = iff(same(capital_check, "REVIEW"), "REVIEW", ig_check)
        f_check = iff(same(capital_check, "REVIEW"), "REVIEW", f_check)
    return {
        "implied_g": implied,
        "treasury_g_multiple": line("treasury_multiple", None, supported),
        "fade_low": low,
        "fade_high": high,
        "implied_g_check": line("implied_growth_check", None, ig_check),
        "fade_check": line("fade_check", None, f_check),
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
        income = cash * yearly(f, "cash_yield", y)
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
            repaid = yearly(f, "floating_debt_repaid_m", y)
            paid = line("buyback_price", y, price * (1 + rise) ** (y - 1.5))
            room = (shares - f["basic_shares_m"] * SHARE_FLOOR) * paid
            spent = line("buybacks", y, vmin(yearly(f, "buyback_share", y) * flow, room))
            before, shares = shares, line("basic_shares", y, shares - spent / paid)
            cash, floating = cash + flow - spent - repaid, floating - repaid
            average = (before + shares) / 2 + dilutive
        floating = line("floating_debt", y, floating)
        average = line("diluted_shares", y, average)
        r["cash"] = cash = line("cash", y, cash)
        r["shares"] = shares = line("basic_shares", y, shares)
        r["owner_fcf_per_share"] = line("owner_fcf_per_share", y, flow / average)
        after_tax = 1 - yearly(f, "non_gaap_tax_rate", y, 0.21)
        adjusted = (r["non_gaap_operating_income"] + interest) * after_tax / average
        r["non_gaap_eps"] = line("non_gaap_eps", y, adjusted)
    first = rows[0]
    out: dict[str, Any] = {
        "guidance": {
            "subscription_revenue": first.get("subscription_revenue", first["revenue"]),
            "revenue": first["revenue"],
            "gaap_operating_margin": first["ebit"] / first["revenue"],
            "non_gaap_operating_margin": first["non_gaap_operating_income"] / first["revenue"],
            "adjusted_ebitda_margin": (first["non_gaap_operating_income"] + first["depreciation"])
            / first["revenue"],
            "capital_expenditure": first["capex"],
            "free_cash_flow_margin": (first["owner_fcf"] + first["sbc"]) / first["revenue"],
            "non_gaap_eps": first["non_gaap_eps"],
        }
    }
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
        cap = _capital_check(f, rows) if kind.capital else {}
        checks = _terminal_checks(f, rows, got, multiple, wacc, cap.get("new_capital_check"))
        got |= checks | _owners(f, rows, name) | cap
        done[name] = got | {"rows": rows}

    case("base")
    for name in ("bear", "bull"):
        with section(name.title()):
            case(name)
    base = done["base"]
    out: dict[str, Any] = {
        "value_per_share": base["value_per_share"],
        "wacc": wacc,
        "cost_of_equity": cost_of_equity(f),
    }
    whole = ("equity_value_m", "operating_value_m", "pv_flows_m", "pv_terminal_m", "terminal_share")
    out |= {k: base[k] for k in whole}
    if not sym(*f.values()):
        out["exit"] = {c: dcf_exit.paid_out(f, done[c]["rows"], c, float(wacc)) for c in CASES}
    each = ("terminal_ebitda_m", "terminal_nopat_m", "implied_g", "treasury_g_multiple")
    each += ("fade_low", "fade_high", "implied_g_check", "fade_check", "cross_check_value")
    each += ("new_capital_return", "new_capital_check") if kind.capital else ()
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


def _engine(kind: Archetype) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    return lambda i: _run(i, kind)


ENGINES = {PREFIX + name: _engine(kind) for name, kind in ARCHETYPES.items()}
acv = ENGINES[PREFIX + "acv"]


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
    start, out = value(engine, i), list[dict[str, Any]]()
    used = levers_in_use(engine, i)
    for group in dict.fromkeys(v.group for v in used):
        levers = [v for v in used if v.group == group]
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


_GROWTH = frozenset(key for kind in ARCHETYPES.values() for key in kind.growth)


def growth_lever(i: Mapping[str, Any], x: Any) -> dict[str, Any]:
    """Reverse DCF: a parallel shift of the base growth paths (for contracts, of expansion)."""
    keys = [k for k in i if k.startswith("base:") and k.split(":")[1] in _GROWTH and ":y" in k]
    return {**i, **{k: num(i[k]) + x for k in keys}}


def ordinal(day: str) -> int:
    """A date as the engines read it."""
    return dt.date.fromisoformat(day).toordinal()
