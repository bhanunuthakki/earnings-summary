"""``dcf_terminal``: the terminal value policy by company class, and the checks of an exit multiple.

An exit multiple is a price, not a forecast, so two checks say what it assumes. ``implied_growth``
is the growth for ever that a Gordon value with reinvestment (``g / RONIC`` of profit) needs to
equal it. ``fade_range`` is the multiple that growth from today's terminal rate, fading over
``fade_years`` to a long-run rate, would support (the H-model). Neither moves a value. All of it
runs on numbers and on sheet cells (``dcf_cells``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kernel.dcf_cells import both, call, iff, sym, vmax, vmin

CLASSES = ("growth", "mature", "financial", "unclassified")
GROWTH_ROOM = 0.01  # terminal growth further than this above the risk-free rate suggests growth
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


def known(value: Any) -> Any:
    """Whether a check has a figure: None in numbers, ``#N/A`` on a sheet."""
    return call("ISNUMBER", value) if sym(value) else value is not None


def _mid(wacc: Any, mid_year: bool) -> Any:
    """A mid-year model discounts the flows half a year less than an exit value."""
    return (1 + wacc) ** 0.5 if mid_year else 1.0


def gordon_value(nopat: Any, g: Any, wacc: Any, ronic: Any, mid_year: bool = True) -> Any:
    """The terminal value of profit after tax ``nopat`` that grows at ``g`` for ever and reinvests
    ``g / ronic`` of itself. None without a positive spread."""
    return iff(
        wacc > g,
        lambda: nopat * (1 + g) * (1 - g / ronic) / (wacc - g) * _mid(wacc, mid_year),
        None,
    )


def implied_growth(tv: Any, nopat: Any, wacc: Any, ronic: Any, mid_year: bool = True) -> Any:
    """The growth at which ``gordon_value`` equals the exit value ``tv``: the smaller root of
    ``(N/R)g^2 - (Y + N(1 - 1/R))g + (Y*W - N) = 0``. None when profit or the exit value is not
    positive, new capital earns no more than its cost, or no real growth rate gives ``tv``."""

    def root() -> Any:
        y = tv / _mid(wacc, mid_year)
        a, b, c = nopat / ronic, y + nopat * (1 - 1 / ronic), y * wacc - nopat
        disc = b * b - 4 * a * c
        return iff(disc >= 0, lambda: (b - vmax(disc, 0.0) ** 0.5) / (2 * a), None)

    return iff(both(both(nopat > 0, tv > 0), ronic > wacc), root, None)


def fade_multiple(
    nopat: Any,
    start_g: Any,
    long_run_g: Any,
    fade_years: Any,
    wacc: Any,
    ronic: Any,
    terminal_metric: Any,
    mid_year: bool = True,
) -> Any:
    """The multiple of ``terminal_metric`` that growth fading in a straight line from ``start_g``
    to ``long_run_g`` supports; growth above the long-run rate is worth its spread over WACC."""

    def multiple() -> Any:
        steady = (1 + long_run_g) * (1 - long_run_g / ronic)
        faded = fade_years / 2 * (start_g - long_run_g) * (1 - wacc / ronic)
        value = nopat * (steady + faded) / (wacc - long_run_g) * _mid(wacc, mid_year)
        return value / terminal_metric

    usable = both(both(nopat > 0, terminal_metric > 0), both(wacc > long_run_g, ronic > 0))
    return iff(usable, multiple, None)


def fade_range(
    nopat: Any,
    terminal_rev_growth: Any,
    terminal_profit_growth: Any,
    long_run_g: Any,
    fade_years: Any,
    wacc: Any,
    ronic: Any,
    terminal_metric: Any,
    mid_year: bool = True,
) -> tuple[Any, Any]:
    """The low and high exit multiple a fade supports: one starts at the terminal year's revenue
    growth, the other at its profit growth. ``(None, None)`` when no fade can be valued."""
    ends = [
        fade_multiple(nopat, g, long_run_g, fade_years, wacc, ronic, terminal_metric, mid_year)
        for g in (terminal_rev_growth, terminal_profit_growth)
    ]
    if any(e is None for e in ends):
        return None, None
    return vmin(*ends), vmax(*ends)


def growth_check(implied: Any, risk_free_rate: Any) -> Any:
    """``REVIEW`` when an exit value needs growth for ever above the Treasury yield."""
    return iff(
        known(implied),
        lambda: iff(implied <= risk_free_rate, "OK", "REVIEW"),
        "UNAVAILABLE",
    )


def fade_check(multiple: Any, low: Any, high: Any) -> Any:
    """``REVIEW`` when an exit multiple is outside the range a fade supports."""
    return iff(
        known(low),
        lambda: iff(both(low <= multiple, multiple <= high), "OK", "REVIEW"),
        "UNAVAILABLE",
    )
