"""``dcf_archetypes``: what makes each kind of company, as levers and yearly lines (``dcf_drivers``).

- ``acv``: a company that sells yearly contracts. Contract value less lost customers, plus
  expansion, with an optional overlay product.
- ``capacity_capex``: two to four segments on one capital base. Revenue by segment, one gross
  margin, and heavy investment whose depreciation is a cost of its own.
- ``take_rate``: up to three marketplaces that keep a share of their gross volume, with an optional
  payments and credit business.
- ``wafer``: a foundry. Wafers shipped times price for each group of nodes.
- ``units_dtc``: a brand that sells through up to three channels, each with its own gross margin,
  and holds inventory.

An archetype gives revenue, gross profit and the balances that belong to them; ``dcf_drivers`` does
the rest the same way for each. A segment is a slot (``seg_a`` to ``seg_d``): the company's spec
names it, and code here never does. Its volume path grows revenue, gross volume or units; a price
path beside it makes the segment units times price.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

YEARS = 10
ANCHORS = (1, 2, 5, 10)  # the forecast years a lever is set for
ALLOWANCE_YEAR_KEYS = frozenset(f"credit_allowance_pct:{y}" for y in range(1, YEARS + 1))
DAYS = 365
SLOTS = ("seg_a", "seg_b", "seg_c", "seg_d")
OVERLAY, SUPPORT, EXIT_Y5 = "overlay", "support", "exit_y5"  # parts a company can be without
REVENUE_DRIVERS = ("growth_rate", "volume_x_price", "volume_x_take_rate", "arr_rollforward")

Numbers = Mapping[str, Any]
Paths = Mapping[str, list[Any]]


@dataclass(frozen=True)
class DriverLever:
    """One case input. ``better`` is the direction that raises value; the range is a wide sanity
    limit of the arithmetic, not a view on any company. ``part`` is the piece of the model it
    belongs to when a company can be without that piece."""

    key: str
    unit: str  # pct, index, days or turns
    better: str  # up or down
    low: float
    high: float
    group: str
    part: str = ""
    anchors: tuple[int, ...] = ANCHORS


@dataclass(frozen=True)
class Archetype:
    """The levers of one kind of company and the function that turns them into yearly lines."""

    levers: tuple[DriverLever, ...]
    opening: tuple[str, ...]  # the balances the business lines start from
    lines: Callable[[Numbers, Paths], list[dict[str, Any]]]
    growth: tuple[str, ...]  # the levers a reverse DCF shifts together
    paths: tuple[str, ...] = ()  # the shared yearly lines that only this kind reads
    needed_paths: tuple[str, ...] = ()  # those that every forecast year needs
    balances: tuple[tuple[str, str], ...] = ()  # an opening figure and the path that carries it on
    segments: tuple[int, int] = (0, 0)  # the fewest and the most
    volume: str = "revenue"  # what a segment's volume path starts from: revenue or volume
    priced: bool = False  # every segment is units times price
    overlay_opening: tuple[str, ...] = ()  # the balances an overlay needs
    depreciates: bool = False  # depreciation is a cost beside the ratios, not inside them
    capital: bool = False  # the return on new capital is tested

    def parts(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(v.part for v in self.levers if v.part))


def yearly(f: Numbers, key: str, year: int, default: float = 0.0) -> Any:
    """A shared line's input for a forecast year: its own, else the one for every year."""
    return f.get(f"{key}:{year}", f.get(key, default))


# --- levers ----------------------------------------------------------------------------------

_SALES = DriverLever("sales_marketing", "pct", "down", 0.0, 2.0, "operating_expenses")
_RESEARCH = DriverLever("research_development", "pct", "down", 0.0, 2.0, "operating_expenses")
_ADMIN = DriverLever("general_admin", "pct", "down", 0.0, 2.0, "operating_expenses")
# A cost line some companies report between gross profit and marketing: fulfilment, support.
_SUPPORT = DriverLever("operations", "pct", "down", 0.0, 2.0, "operating_expenses", SUPPORT)
_END = (
    DriverLever("sbc", "pct", "down", 0.0, 1.0, "stock_compensation"),
    DriverLever("capex", "pct", "down", 0.0, 2.0, "capital_expenditure"),
    DriverLever(
        "exit_multiple_y5", "turns", "up", 0.1, 100.0, "exit_multiple", EXIT_Y5, anchors=()
    ),
    DriverLever("exit_multiple", "turns", "up", 0.1, 100.0, "exit_multiple", anchors=()),
)
_COSTS = (_SUPPORT, _SALES, _RESEARCH, _ADMIN, *_END)
_MARGIN = DriverLever("gross_margin", "pct", "up", -1.0, 1.0, "gross_margin")
_ACV = (
    DriverLever("lost_customers", "pct", "down", 0.0, 1.0, "core_growth"),
    DriverLever("contraction", "pct", "down", 0.0, 1.0, "core_growth"),
    DriverLever("expansion", "pct", "up", -1.0, 3.0, "core_growth"),
    DriverLever("overlay_penetration", "pct", "up", 0.0, 1.0, "overlay", OVERLAY),
    DriverLever("overlay_uplift", "pct", "up", 0.0, 5.0, "overlay", OVERLAY),
    DriverLever("overlay_usage", "index", "up", 0.0, 100.0, "overlay", OVERLAY),
    DriverLever("core_gross_margin", "pct", "up", -1.0, 1.0, "gross_margin"),
    DriverLever("overlay_gross_margin", "pct", "up", -1.0, 1.0, "gross_margin", OVERLAY),
    DriverLever("deferred_revenue", "pct", "up", 0.0, 3.0, "deferred_revenue"),
)
# Payments volume, its price, and a credit book that earns a yield and loses a share of itself.
_SLEEVE = (
    DriverLever("payment_volume", "pct", "up", -1.0, 5.0, "sleeve", OVERLAY),
    DriverLever("payment_take_rate", "pct", "up", 0.0, 1.0, "sleeve", OVERLAY),
    DriverLever("credit_book", "pct", "up", -1.0, 5.0, "sleeve", OVERLAY),
    DriverLever("credit_yield", "pct", "up", 0.0, 3.0, "sleeve", OVERLAY),
    DriverLever("credit_losses", "pct", "down", 0.0, 2.0, "credit_losses", OVERLAY),
    DriverLever("sleeve_gross_margin", "pct", "up", -1.0, 1.0, "gross_margin", OVERLAY),
)


def _segment_levers(count: int, *more: tuple[str, str, float, float, str]) -> list[DriverLever]:
    """For each slot its volume path, an optional price path, and what else the kind sets."""
    out: list[DriverLever] = []
    for slot in SLOTS[:count]:
        out.append(DriverLever(f"{slot}_volume", "pct", "up", -1.0, 5.0, "segment_growth", slot))
        price = f"{slot}_price"
        out.append(DriverLever(price, "pct", "up", -0.9, 5.0, "segment_growth", price))
        out += [
            DriverLever(f"{slot}_{key}", unit, "up", low, high, group, slot)
            for key, unit, low, high, group in more
        ]
    return out


def _volumes(count: int) -> tuple[str, ...]:
    return tuple(f"{slot}_volume" for slot in SLOTS[:count])


# --- yearly lines ----------------------------------------------------------------------------


def _acv_lines(f: Numbers, lever: Paths) -> list[dict[str, Any]]:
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
        acquired = before * yearly(f, "acquired_acv_pct", y)
        core = core * kept + acquired
        overlay = 0.0
        if sold:
            price = lever["overlay_uplift"][k] * lever["overlay_usage"][k]
            on_core = core * lever["overlay_penetration"][k] * price
            overlay = on_core if f["overlay"] == 1 else 0.0
        acv = core + overlay
        earned = yearly(f, "acv_to_revenue", y, 1.0)
        subscription = earned * (before + acv) / 2
        services_pct = yearly(f, "services_pct", y)
        margin = lever["core_gross_margin"][k]
        gross = subscription * (margin + services_pct * yearly(f, "services_gross_margin", y))
        if sold:
            overlay_revenue = earned * (overlay_before + overlay) / 2
            gross = gross - overlay_revenue * (margin - lever["overlay_gross_margin"][k])
        rows.append(
            {
                "acv": acv,
                "subscription_revenue": subscription,
                "revenue": subscription * (1 + services_pct),
                # before stock compensation, amortization and one-offs
                "gross_profit": gross,
                "deferred_revenue": lever["deferred_revenue"][k] * acv,
                "contracts_added": acv - before,
            }
        )
    return rows


def _segment_rows(f: Numbers, lever: Paths, volume: str) -> list[dict[str, Any]]:
    """Each segment's yearly revenue by slot, and its units. A take rate turns gross volume into
    revenue."""
    rows: list[dict[str, Any]] = [{} for _ in range(YEARS)]
    for slot in SLOTS:
        if f"{slot}_volume" not in lever:
            continue
        amount = f[f"open:{slot}_{volume}_m"]
        priced, keeps = f"{slot}_price" in lever, f"{slot}_take_rate" in lever
        units = f[f"open:{slot}_units_m"] if priced else 0.0
        price = amount / units if priced else 0.0
        for k, r in enumerate(rows):
            grown = 1 + lever[f"{slot}_volume"][k]
            r[f"{slot}_volume_growth"] = lever[f"{slot}_volume"][k]
            if priced:
                units = units * grown
                price = price * (1 + lever[f"{slot}_price"][k])
                amount = units * price
                r["units"] = r.get("units", 0.0) + units
            else:
                amount = amount * grown
            kept = amount
            if keeps:
                r["volume"] = r.get("volume", 0.0) + amount
                kept = amount * lever[f"{slot}_take_rate"][k]
            r[slot] = kept
    return rows


def _segments_of(r: Mapping[str, Any]) -> Any:
    """The revenue of a year's segments together."""
    return sum(r[slot] for slot in SLOTS if slot in r)


def _other(f: Numbers, year: int, own: Any) -> Any:
    """The revenue of no segment, as a share of theirs; a run without an opening one has none."""
    if "open:other_revenue_m" not in f:
        return 0.0
    return own * yearly(f, "other_revenue_pct", year)


def _capacity_lines(f: Numbers, lever: Paths) -> list[dict[str, Any]]:
    """Segments that share one cost base: their revenue adds up and one gross margin holds."""
    rows = _segment_rows(f, lever, "revenue")
    for k, r in enumerate(rows):
        y, own = k + 1, _segments_of(r)
        other = _other(f, y, own)
        r["revenue"] = own + other
        r["gross_profit"] = r["revenue"] * lever["gross_margin"][k]
    return rows


def _wafer_lines(f: Numbers, lever: Paths) -> list[dict[str, Any]]:
    """Wafers times price by group of nodes, with the shipments and the blended price of all."""
    rows = _segment_rows(f, lever, "revenue")
    for k, r in enumerate(rows):
        y, own = k + 1, _segments_of(r)
        other = _other(f, y, own)
        r["revenue"] = own + other
        r["gross_profit"] = r["revenue"] * lever["gross_margin"][k]
    return rows


def _take_rate_lines(f: Numbers, lever: Paths) -> list[dict[str, Any]]:
    """Gross volume times take rate, and the payments and credit business of a company that has
    one: its credit losses (full provision) are a cost line of their own, the interest on its
    funding lowers gross profit, and ``credit_cash`` equals the change in unfunded net loans
    (gross book less allowance, less outside funding). When ``credit_allowance_pct`` or
    ``open:credit_allowance_m`` is set, the non-cash allowance build is added back inside
    ``credit_cash`` so EBITDA's full provision + gross book growth never double-charges the
    allowance build. The opening book is at the funded share of year 1."""
    rows = _segment_rows(f, lever, "volume")
    sleeve = "payment_volume" in lever

    def held(v: Any) -> Any:
        return v if f["overlay"] == 1 else 0.0

    paid = held(f["open:payment_volume_m"]) if sleeve else 0.0
    book = held(f["open:credit_book_m"]) if sleeve else 0.0
    funded = yearly(f, "credit_funded_share", 1)
    has_allowance = sleeve and (
        "open:credit_allowance_m" in f
        or "credit_allowance_pct" in f
        or any(k in ALLOWANCE_YEAR_KEYS for k in f)
    )
    allowance = (
        held(f["open:credit_allowance_m"])
        if has_allowance and "open:credit_allowance_m" in f
        else (book * yearly(f, "credit_allowance_pct", 1) if has_allowance else 0.0)
    )
    for k, r in enumerate(rows):
        y, own = k + 1, _segments_of(r)
        other = _other(f, y, own)
        core = own + other
        revenue, gross = core, core * lever["gross_margin"][k]
        if sleeve:
            paid = paid * (1 + lever["payment_volume"][k])
            r["payment_volume_growth"] = lever["payment_volume"][k]
            fees = paid * lever["payment_take_rate"][k]
            before, book = book, book * (1 + lever["credit_book"][k])
            r["credit_book"] = book
            average = (before + book) / 2
            earned = average * lever["credit_yield"][k]
            was, funded = funded, yearly(f, "credit_funded_share", y)
            interest = average * funded * yearly(f, "credit_funding_cost", y)
            r["credit_losses"] = average * lever["credit_losses"][k]
            if has_allowance:
                prev_allow = allowance
                allowance = book * yearly(f, "credit_allowance_pct", y)
                r["credit_allowance"] = allowance
                own_cash = before * (1 - was) - book * (1 - funded) + (allowance - prev_allow)
            else:
                own_cash = before * (1 - was) - book * (1 - funded)
            r["credit_cash"] = own_cash
            revenue = core + fees + earned
            gross = gross + (fees + earned) * lever["sleeve_gross_margin"][k] - interest
        r["revenue"] = revenue
        r["gross_profit"] = gross
    return rows


def _modular_levers() -> list[DriverLever]:
    """Composable levers for the unified ``modular`` operating chassis: any segment slot may use
    ``growth_rate``, ``volume_x_price``, ``volume_x_take_rate``, or ``arr_rollforward``, with
    either shared or per-segment gross margin and optional payments/credit overlay."""
    out: list[DriverLever] = []
    for slot in SLOTS:
        out.append(
            DriverLever(f"{slot}_volume", "pct", "up", -1.0, 5.0, "segment_growth", f"{slot}_vol")
        )
        out.append(
            DriverLever(f"{slot}_price", "pct", "up", -0.9, 5.0, "segment_growth", f"{slot}_price")
        )
        out.append(
            DriverLever(
                f"{slot}_take_rate", "pct", "up", 0.0, 2.0, "take_rate", f"{slot}_take_rate"
            )
        )
        out.append(
            DriverLever(f"{slot}_churn", "pct", "down", 0.0, 1.0, "core_growth", f"{slot}_arr")
        )
        out.append(
            DriverLever(f"{slot}_expansion", "pct", "up", -1.0, 3.0, "core_growth", f"{slot}_arr")
        )
        out.append(
            DriverLever(
                f"{slot}_gross_margin", "pct", "up", -1.0, 1.0, "gross_margin", f"{slot}_gm"
            )
        )
    out.append(DriverLever("gross_margin", "pct", "up", -1.0, 1.0, "gross_margin", "shared_gm"))
    out.extend(_SLEEVE)
    out.extend(_COSTS)
    return out


def _modular_lines(f: Numbers, lever: Paths) -> list[dict[str, Any]]:
    """Composable segment revenue + gross profit over the 4 standard revenue primitives."""
    rows: list[dict[str, Any]] = [{} for _ in range(YEARS)]
    active_slots: list[str] = []
    for slot in SLOTS:
        is_arr = f"{slot}_churn" in lever or f"{slot}_expansion" in lever
        is_vol = f"{slot}_volume" in lever
        if not is_arr and not is_vol:
            continue
        active_slots.append(slot)
        if is_arr:
            arr = f[f"open:{slot}_arr_m"]
            for k, r in enumerate(rows):
                y, before = k + 1, arr
                kept = 1.0 - lever[f"{slot}_churn"][k] + lever[f"{slot}_expansion"][k]
                arr = arr * kept
                r[f"{slot}_arr"] = arr
                earned = yearly(f, "acv_to_revenue", y, 1.0)
                svc = yearly(f, "services_pct", y, 0.0)
                r[slot] = earned * (before + arr) / 2.0 * (1.0 + svc)
        elif f"{slot}_take_rate" in lever:
            vol = f[f"open:{slot}_volume_m"]
            for k, r in enumerate(rows):
                vol = vol * (1.0 + lever[f"{slot}_volume"][k])
                r[f"{slot}_volume_growth"] = lever[f"{slot}_volume"][k]
                r["volume"] = r.get("volume", 0.0) + vol
                r[slot] = vol * lever[f"{slot}_take_rate"][k]
        elif f"{slot}_price" in lever:
            units = f[f"open:{slot}_units_m"]
            price = f[f"open:{slot}_revenue_m"] / units
            for k, r in enumerate(rows):
                units = units * (1.0 + lever[f"{slot}_volume"][k])
                price = price * (1.0 + lever[f"{slot}_price"][k])
                r[f"{slot}_volume_growth"] = lever[f"{slot}_volume"][k]
                r["units"] = r.get("units", 0.0) + units
                r[slot] = units * price
        else:
            rev = f[f"open:{slot}_revenue_m"]
            for k, r in enumerate(rows):
                rev = rev * (1.0 + lever[f"{slot}_volume"][k])
                r[f"{slot}_volume_growth"] = lever[f"{slot}_volume"][k]
                r[slot] = rev

    sleeve = "payment_volume" in lever
    paid = (f["open:payment_volume_m"] if f.get("overlay") == 1 else 0.0) if sleeve else 0.0
    book = (f["open:credit_book_m"] if f.get("overlay") == 1 else 0.0) if sleeve else 0.0
    funded = yearly(f, "credit_funded_share", 1) if sleeve else 0.0
    per_seg_gm = bool(active_slots) and all(f"{s}_gross_margin" in lever for s in active_slots)

    for k, r in enumerate(rows):
        y, own = k + 1, _segments_of(r)
        other = _other(f, y, own)
        core = own + other
        if per_seg_gm:
            gross = sum(r[s] * lever[f"{s}_gross_margin"][k] for s in active_slots)
            if other and "gross_margin" in lever:
                gross += other * lever["gross_margin"][k]
        else:
            gross = core * lever["gross_margin"][k]
        revenue = core
        if sleeve:
            paid = paid * (1.0 + lever["payment_volume"][k])
            r["payment_volume_growth"] = lever["payment_volume"][k]
            fees = paid * lever["payment_take_rate"][k]
            before, book = book, book * (1.0 + lever["credit_book"][k])
            r["credit_book"] = book
            average = (before + book) / 2.0
            earned = average * lever["credit_yield"][k]
            was, funded = funded, yearly(f, "credit_funded_share", y)
            interest = average * funded * yearly(f, "credit_funding_cost", y)
            r["credit_losses"] = average * lever["credit_losses"][k]
            r["credit_cash"] = before * (1.0 - was) - book * (1.0 - funded)
            revenue = core + fees + earned
            gross = gross + (fees + earned) * lever["sleeve_gross_margin"][k] - interest
        r["revenue"] = revenue
        r["gross_profit"] = gross
    return rows


def _channel_lines(f: Numbers, lever: Paths) -> list[dict[str, Any]]:
    """Channels with their own gross margins, and inventory in days of the cost of what is sold."""
    rows = _segment_rows(f, lever, "revenue")
    for k, r in enumerate(rows):
        earned = [r[s] * lever[f"{s}_gross_margin"][k] for s in SLOTS if s in r]
        r["revenue"] = _segments_of(r)
        r["gross_profit"] = sum(earned)
        cost = r["revenue"] - r["gross_profit"]
        r["inventory"] = cost * lever["inventory_days"][k] / DAYS
    return rows


# --- the archetypes --------------------------------------------------------------------------

_RECEIVABLES, _DEFERRED = (
    ("receivables_m", "receivables_pct"),
    ("deferred_revenue_m", "deferred_revenue_pct"),
)
_INVENTORY, _PAYABLES = ("inventory_m", "inventory_pct"), ("payables_m", "payables_pct")
_OTHER = ("other_revenue_m", "other_revenue_pct")
_BALANCES = (_RECEIVABLES, _DEFERRED, _INVENTORY, _PAYABLES, _OTHER)
_SHEET = ("revenue_m", "ppe_m", "receivables_m")
_EVERY_YEAR = ("depreciation_rate", "receivables_pct")
_SEGMENT_PATHS = ("other_revenue_pct", "deferred_revenue_pct", "inventory_pct", "payables_pct")

ARCHETYPES: dict[str, Archetype] = {
    "acv": Archetype(
        levers=(*_ACV, _SALES, _RESEARCH, _ADMIN, *_END),
        opening=("core_acv_m", "revenue_m", "deferred_revenue_m"),
        lines=_acv_lines,
        growth=("expansion",),
        paths=(
            *("acquired_acv_pct", "acv_to_revenue", "services_pct", "services_gross_margin"),
            *("acquired_deferred_revenue_m", "commission_pct"),
        ),
    ),
    "capacity_capex": Archetype(
        levers=(*_segment_levers(4), _MARGIN, *_COSTS),
        opening=_SHEET,
        lines=_capacity_lines,
        growth=_volumes(4),
        paths=_SEGMENT_PATHS,
        needed_paths=_EVERY_YEAR,
        balances=_BALANCES,
        segments=(2, 4),
        depreciates=True,
        capital=True,
    ),
    "take_rate": Archetype(
        levers=(
            *_segment_levers(3, ("take_rate", "pct", 0.0, 2.0, "take_rate")),
            *_SLEEVE,
            _MARGIN,
            *_COSTS,
        ),
        opening=_SHEET,
        lines=_take_rate_lines,
        growth=(*_volumes(3), "payment_volume"),
        paths=(
            *_SEGMENT_PATHS,
            "credit_funded_share",
            "credit_funding_cost",
            "credit_allowance_pct",
        ),
        needed_paths=_EVERY_YEAR,
        balances=_BALANCES,
        segments=(1, 3),
        volume="volume",
        overlay_opening=("payment_volume_m", "credit_book_m", "overlay_revenue_m"),
        depreciates=True,
    ),
    "wafer": Archetype(
        levers=(*_segment_levers(3), _MARGIN, *_COSTS),
        opening=_SHEET,
        lines=_wafer_lines,
        growth=_volumes(3),
        paths=_SEGMENT_PATHS,
        needed_paths=_EVERY_YEAR,
        balances=_BALANCES,
        segments=(1, 3),
        priced=True,
        depreciates=True,
        capital=True,
    ),
    "units_dtc": Archetype(
        levers=(
            *_segment_levers(3, ("gross_margin", "pct", -1.0, 1.0, "gross_margin")),
            DriverLever("inventory_days", "days", "down", 0.0, 2000.0, "inventory"),
            *(_SUPPORT, _SALES, _ADMIN, *_END),
        ),
        opening=(*_SHEET, "inventory_m"),
        lines=_channel_lines,
        growth=_volumes(3),
        paths=("deferred_revenue_pct", "payables_pct"),
        needed_paths=_EVERY_YEAR,
        balances=(_RECEIVABLES, _DEFERRED, _PAYABLES),
        segments=(1, 3),
        depreciates=True,
        capital=True,
    ),
    "modular": Archetype(
        levers=tuple(_modular_levers()),
        opening=_SHEET,
        lines=_modular_lines,
        growth=(*_volumes(4), *(f"{s}_expansion" for s in SLOTS), "payment_volume"),
        paths=(
            *_SEGMENT_PATHS,
            "acv_to_revenue",
            "services_pct",
            "credit_funded_share",
            "credit_funding_cost",
            "credit_allowance_pct",
        ),
        needed_paths=_EVERY_YEAR,
        balances=_BALANCES,
        segments=(1, 4),
        overlay_opening=("payment_volume_m", "credit_book_m", "overlay_revenue_m"),
        depreciates=True,
        capital=True,
    ),
}
