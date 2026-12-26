"""``onon_economic_fcff``: ON's five-year economic FCFF, with cash rent and SBC expensed.

Port of legacy ``src/dcf/onon_model.py`` (engine ``onon_economic_fcff_v1``). CHF-million
operating inputs become USD-million values at ``chf_per_usd``. Rent is inside FCFF, so the
equity bridge leaves leases out. The value per share is the base case with a Gordon terminal
on a sustainable steady-state flow; every flow is discounted from the prior year end back to
the valuation date (the stub). ``price`` is the USD quote (legacy ``price_usd``).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

from kernel.dcf_cells import iff, line, num, same, section, sym

SCENARIOS = ("bear", "base", "bull")
SCALARS = ("sbc", "rent", "nonlease_da", "capex", "incremental_nwc", "tax")
TERMINAL = ("terminal_fcf_multiple", "terminal_g")
KEYS = frozenset(
    {"shares", "cash", "financial_debt", "lease_liabilities", "price", "chf_per_usd"}
    | {"revenue_anchor_chf_m", "wacc", "valuation_date_ordinal", "forecast_start_year"}
    | {f"guidance_{k}" for k in ("revenue_low_chf_m", "revenue_high_chf_m")}
    | {f"guidance_{k}" for k in ("ebitda_margin_low", "ebitda_margin_high")}
    | {f"{s}_{f}_{y}" for s in SCENARIOS for f in ("growth", "ebitda_margin") for y in range(1, 6)}
    | {f"{s}_{f}" for s in SCENARIOS for f in (*SCALARS, *TERMINAL)}
)
GRID_RATES, GRID_G = (0.095, 0.105, 0.12), (0.02, 0.03, 0.04)


DAYS_IN_YEAR = 365.25


def _check(i: Mapping[str, Any]) -> tuple[dict[str, Any], Any]:
    """The numeric inputs and the stub in years; a bad set fails closed (legacy rules)."""
    missing = KEYS - set(i)
    if missing:
        raise ValueError(f"onon inputs missing: {', '.join(sorted(missing))}")
    f = {k: num(i[k]) for k in KEYS}
    if sym(*f.values()):  # a sheet: the same stub from its date cells, checks left to the kernel
        stub = (i["anchor_year_end"] - f["valuation_date_ordinal"]) / i["days_in_year"]
        return f, line("stub_years", None, stub)
    if min(f[k] for k in ("shares", "price", "chf_per_usd", "revenue_anchor_chf_m", "wacc")) <= 0:
        raise ValueError("onon_positive_baseline_required")
    if min(f[k] for k in ("cash", "financial_debt", "lease_liabilities")) < 0:
        raise ValueError("onon_negative_reported_pool")
    year, ordinal = f["forecast_start_year"], f["valuation_date_ordinal"]
    if year != int(year) or ordinal != int(ordinal):
        raise ValueError("onon_integer_schedule_required")
    at, year_end = dt.date.fromordinal(int(ordinal)), dt.date(int(year) - 1, 12, 31)
    if at.year != year_end.year:
        raise ValueError("onon_valuation_clock_outside_anchor_year")
    for s in SCENARIOS:
        if not 0 <= f[f"{s}_terminal_g"] < f["wacc"] or f[f"{s}_terminal_fcf_multiple"] <= 0:
            raise ValueError("onon_terminal_invalid")
        if any(not 0 <= f[f"{s}_{k}"] < 1 for k in SCALARS):
            raise ValueError("onon_invalid_ratio")
    return f, (year_end - at).days / DAYS_IN_YEAR


def case(
    f: Mapping[str, Any],
    s: Mapping[str, Any],
    stub: Any,
    *,
    rate: Any = None,
    g: Any = None,
    cash_haircut: float = 0.0,
    fx: Any = None,
) -> dict[str, Any]:
    """One scenario ``s`` (keys without the scenario prefix) valued in USD per share."""
    r = f["wacc"] if rate is None else rate
    fx = f["chf_per_usd"] if fx is None else fx
    g = s["terminal_g"] if g is None else g
    if not sym(r, g, fx) and (not r > g >= 0 or fx <= 0):
        raise ValueError("onon_terminal_or_translation_invalid")
    cost = line("cost_ratio", None, s["sbc"] + s["rent"] + s["nonlease_da"])
    revenue, rows = f["revenue_anchor_chf_m"], list[dict[str, Any]]()
    for y in range(1, 6):
        previous, revenue = revenue, line("revenue_chf_m", y, revenue * (1 + s[f"growth_{y}"]))
        nopat = line("nopat_chf_m", y, revenue * (s[f"ebitda_margin_{y}"] - cost) * (1 - s["tax"]))
        fcff = (
            nopat
            + revenue * (s["nonlease_da"] - s["capex"])
            - (revenue - previous) * s["incremental_nwc"]
        )
        rows.append({"year": f["forecast_start_year"] + y - 1, "revenue_chf_m": revenue})
        rows[-1] |= {
            "nopat_chf_m": nopat,
            "economic_fcff_chf_m": line("economic_fcff_chf_m", y, fcff),
        }
    steady = (s["ebitda_margin_5"] - cost) * (1 - s["tax"]) + s["nonlease_da"] - s["capex"]
    steady = line("steady_margin", None, steady)
    sustainable = revenue * (1 + g) * steady - revenue * g * s["incremental_nwc"]
    sustainable = line("steady_fcff_chf_m", None, sustainable)
    stub_factor = line("stub_factor", None, (1 + r) ** stub)
    flows = [row["economic_fcff_chf_m"] / fx for row in rows]
    pv = sum(line("pv_year_usd_m", k, v / (1 + r) ** k) for k, v in enumerate(flows, 1))
    pv = line("pv_fcff_usd_m", None, pv / stub_factor)
    exit_pv = rows[-1]["economic_fcff_chf_m"] / fx * s["terminal_fcf_multiple"]
    exit_pv /= (1 + r) ** 5 * stub_factor
    gordon_pv = line(
        "pv_terminal_usd_m", None, sustainable / fx / (r - g) / (1 + r) ** 5 / stub_factor
    )
    bridge = (f["cash"] - cash_haircut) / fx - f["financial_debt"] / fx
    bridge = line("net_cash_usd_m", None, bridge)
    operating = line("operating_value_m", None, pv + gordon_pv)
    equity = line("equity_value_m", None, operating + bridge)
    share = iff(same(operating, 0), 0.0, lambda: gordon_pv / operating)
    by_multiple = (pv + exit_pv + bridge) / f["shares"]
    return {
        "value_per_share": line("value_per_share", None, equity / f["shares"]),
        "exit_multiple_value_per_share": line("by_exit_multiple", None, by_multiple),
        "operating_value_m": operating,
        "equity_value_m": equity,
        "terminal_share": line("terminal_share", None, share),
        "rows": rows,
    }


def _scenario(f: Mapping[str, Any], name: str) -> dict[str, Any]:
    return {k.removeprefix(f"{name}_"): v for k, v in f.items() if k.startswith(f"{name}_")}


def onon(i: Mapping[str, Any]) -> dict[str, Any]:
    """The base case, its own bear/base/bull scenarios, the Gordon grid and the stresses."""
    f, stub = _check(i)
    base = _scenario(f, "base")
    out = case(f, base, stub)
    own: dict[str, Any] = {}
    for n in SCENARIOS:  # the base case is the one just valued
        with section(n.title()):
            own[n] = (
                out["value_per_share"]
                if n == "base"
                else case(f, _scenario(f, n), stub)["value_per_share"]
            )
    out["scenarios"] = own
    with section("Grid", labelled=False):
        out["grid"] = {
            "rate_axis": list(GRID_RATES),
            "g_axis": list(GRID_G),
            "values": [
                [case(f, base, stub, rate=r, g=g)["value_per_share"] for r in GRID_RATES]
                for g in GRID_G
            ],
        }
    margins = tuple(f"ebitda_margin_{y}" for y in range(1, 6))
    moved: dict[str, dict[str, Any]] = {
        "ebitda_margin_minus_200bp": {k: base[k] - 0.02 for k in margins},
        "rent_plus_100bp": {"rent": base["rent"] + 0.01},
        "tax_plus_200bp": {"tax": base["tax"] + 0.02},
        "incremental_nwc_plus_3pp": {"incremental_nwc": base["incremental_nwc"] + 0.03},
    }
    moved["combined_margin_rent_nwc"] = (
        moved["ebitda_margin_minus_200bp"]
        | moved["rent_plus_100bp"]
        | moved["incremental_nwc_plus_3pp"]
    )
    with section("Stresses", labelled=False):
        stresses = {k: case(f, base | d, stub)["value_per_share"] for k, d in moved.items()}
        stresses["cash_haircut_chf_500m"] = case(f, base, stub, cash_haircut=500)["value_per_share"]
        for name, factor in (("plus", 1.1), ("minus", 0.9)):
            fx = f["chf_per_usd"] * factor
            stresses[f"translation_chf_per_usd_{name}_10pct"] = case(f, base, stub, fx=fx)[
                "value_per_share"
            ]
    out["stresses"] = stresses
    out["stub_years"] = stub
    return out


def growth_lever(i: Mapping[str, Any], x: Any) -> dict[str, Any]:
    """Legacy reverse DCF: one constant base growth rate for all five years."""
    return {**i, **{f"base_growth_{y}": x for y in range(1, 6)}}


def margin_lever(i: Mapping[str, Any], x: Any) -> dict[str, Any]:
    """Legacy reverse DCF: a parallel shift of the five base EBITDA margins."""
    return {
        **i,
        **{f"base_ebitda_margin_{y}": num(i[f"base_ebitda_margin_{y}"]) + x for y in range(1, 6)},
    }
