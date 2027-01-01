"""``dcf_terminal``: the terminal value policy by company class, and the checks of an exit multiple.

An exit multiple is a price, not a forecast, so two checks say what it assumes. ``implied_growth``
is the growth for ever that a Gordon value with reinvestment (``g / RONIC`` of profit) needs to
equal it. ``fade_range`` is the multiple that growth from today's terminal rate, fading over
``fade_years`` to a long-run rate, would support (the H-model). Neither moves a value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CLASSES = ("growth", "mature", "financial", "unclassified")
GROWTH_ROOM = 0.01  # terminal growth further than this above the risk-free rate suggests growth
BEAR_IMPLIED_G_TOLERANCE = 0.002
RONIC = 0.30  # the return on new capital a check assumes for a run that states none
LONG_RUN_G = 0.035  # the same for the growth a fade ends at
FADE_YEARS = 10


@dataclass(frozen=True)
class Policy:
    """Which terminal value sets the price of a class, and what checks it."""

    primary: str  # exit_multiple, gordon, engine (its own method) or stored (the run's method)
    checks: tuple[str, ...]


_POLICIES = {
    "growth": Policy("exit_multiple", ("implied_g", "fade_range")),
    "mature": Policy("gordon", ("exit_multiple",)),
    "financial": Policy("engine", ()),
    "unclassified": Policy("stored", ("implied_g", "fade_range")),
}


def terminal_policy(company_class: str | None) -> Policy:
    """The policy of a company's class. The class belongs to the company, not to a scenario; a
    run that states none is ``unclassified`` and keeps the method and the value it has."""
    name = company_class or "unclassified"
    if name not in _POLICIES:
        raise ValueError(f"unknown company_class {name!r}; one of {', '.join(CLASSES)}")
    return _POLICIES[name]


def _mid(wacc: float, mid_year: bool) -> float:
    """A mid-year model discounts the flows half a year less than an exit value."""
    return (1 + wacc) ** 0.5 if mid_year else 1.0


def gordon_value(
    nopat: float, g: float, wacc: float, ronic: float, mid_year: bool = True
) -> float | None:
    """The terminal value of profit after tax ``nopat`` that grows at ``g`` for ever and reinvests
    ``g / ronic`` of itself. None without a positive spread."""
    if not (wacc > g):
        return None
    return nopat * (1 + g) * (1 - g / ronic) / (wacc - g) * _mid(wacc, mid_year)


def implied_growth(
    tv: float, nopat: float, wacc: float, ronic: float, mid_year: bool = True
) -> float | None:
    """The growth at which ``gordon_value`` equals the exit value ``tv``: the smaller root of
    ``(N/R)g^2 - (Y + N(1 - 1/R))g + (Y*W - N) = 0``. None when profit or the exit value is not
    positive, new capital earns no more than its cost, or no real growth rate gives ``tv``."""
    if not (nopat > 0 and tv > 0 and ronic > wacc):
        return None
    y = tv / _mid(wacc, mid_year)
    a = nopat / ronic
    b = y + nopat * (1 - 1 / ronic)
    c = y * wacc - nopat
    disc = b * b - 4 * a * c
    if not (disc >= 0):
        return None
    return (b - max(disc, 0.0) ** 0.5) / (2 * a)


def fade_multiple(
    nopat: float,
    start_g: float,
    long_run_g: float,
    fade_years: float,
    wacc: float,
    ronic: float,
    terminal_metric: float,
    mid_year: bool = True,
) -> float | None:
    """The multiple of ``terminal_metric`` that growth fading in a straight line from ``start_g``
    to ``long_run_g`` supports; growth above the long-run rate is worth its spread over WACC."""
    if not (nopat > 0 and terminal_metric > 0 and wacc > long_run_g and ronic > 0):
        return None
    steady = (1 + long_run_g) * (1 - long_run_g / ronic)
    faded = fade_years / 2 * (start_g - long_run_g) * (1 - wacc / ronic)
    value = nopat * (steady + faded) / (wacc - long_run_g) * _mid(wacc, mid_year)
    return value / terminal_metric


def fade_range(
    nopat: float,
    terminal_rev_growth: float,
    terminal_profit_growth: float,
    long_run_g: float,
    fade_years: float,
    wacc: float,
    ronic: float,
    terminal_metric: float,
    mid_year: bool = True,
) -> tuple[Any, Any]:
    """The low and high exit multiple a fade supports: one starts at the terminal year's revenue
    growth, the other at its profit growth. ``(None, None)`` when no fade can be valued."""
    first = fade_multiple(
        nopat, terminal_rev_growth, long_run_g, fade_years, wacc, ronic, terminal_metric, mid_year
    )
    second = fade_multiple(
        nopat,
        terminal_profit_growth,
        long_run_g,
        fade_years,
        wacc,
        ronic,
        terminal_metric,
        mid_year,
    )
    if first is None or second is None:
        return None, None
    return min(first, second), max(first, second)


def growth_check(implied: float | None, risk_free_rate: float) -> str:
    """``REVIEW`` when an exit value needs growth for ever above the Treasury yield."""
    if implied is None:
        return "UNAVAILABLE"
    return "OK" if implied <= risk_free_rate else "REVIEW"


def fade_check(multiple: float, low: float | None, high: float | None) -> str:
    """``REVIEW`` when an exit multiple is outside the range a fade supports."""
    if low is None or high is None:
        return "UNAVAILABLE"
    return "OK" if low <= multiple <= high else "REVIEW"
