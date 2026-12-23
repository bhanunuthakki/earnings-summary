"""``issuers.json``: per-issuer facts legacy learned (currency, results exhibits, aliases)."""

from __future__ import annotations

import json
import re
from functools import cache
from importlib import resources
from typing import Any, cast

OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")  # root, expiry, call or put, strike


@cache
def _all() -> dict[str, dict[str, str]]:
    text = resources.files("kernel").joinpath("issuers.json").read_text("utf-8")
    loaded = cast(dict[str, Any], json.loads(text))
    return {key: cast(dict[str, str], value) for key, value in loaded.items() if key != "_doc"}


def profile(ticker: str) -> dict[str, str]:
    return _all().get(ticker.upper(), {})


def currency(ticker: str) -> str:
    """The reporting currency for a table that states none."""
    return profile(ticker).get("currency", "USD")


def exchange(ticker: str) -> str | None:
    """Verified US listing exchange (NASDAQ/NYSE) when known, else None."""
    value = profile(ticker).get("exchange")
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def results_exhibit(ticker: str, url: str) -> bool:
    """True when the exhibit filename is one the issuer uses for quarterly results."""
    pattern = profile(ticker).get("results_exhibit")
    return bool(pattern) and re.search(pattern, url.rsplit("/", 1)[-1], re.IGNORECASE) is not None


def adr_ratio(ticker: str) -> float | None:
    """Ordinary shares per share traded in USD: the depositary ratio, 1.0 when the issuer's
    ordinary shares themselves trade in USD (``listing: ordinary``), else None (unknown)."""
    held = profile(ticker)
    if held.get("adr_ratio"):
        return float(held["adr_ratio"])
    return 1.0 if held.get("listing") == "ordinary" else None


def segment_tables(ticker: str) -> list[dict[str, str]]:
    """6-K release tables that hold quarterly segment figures (``segments.table_rows``)."""
    found: object = cast(dict[str, object], profile(ticker)).get("segment_tables")
    return cast(list[dict[str, str]], found) if isinstance(found, list) else []


def results_pages(ticker: str) -> list[dict[str, str]]:
    """An issuer outside SEC: per fiscal quarter, its results page and the link to keep
    (``acquire.ir_releases``)."""
    found: object = cast(dict[str, object], profile(ticker)).get("results_pages")
    return cast(list[dict[str, str]], found) if isinstance(found, list) else []


def cadence(ticker: str) -> str:
    """How often the issuer reports: ``quarterly``, or ``semiannual`` for an interim and a
    final report a year (HKEX), which has no first or third quarter to miss."""
    return profile(ticker).get("cadence", "quarterly")


def period_months(ticker: str) -> int:
    """The months between two reports of the issuer."""
    return 6 if cadence(ticker) == "semiannual" else 3


def single_period(ticker: str, period_type: str | None) -> bool:
    """True for a figure of one reporting period: a quarter, or a half (``6M``, ``H2``) of a
    semi-annual reporter, whose balance-sheet dates keep their quarter names."""
    halves = {"6M", "H2"} if cadence(ticker) == "semiannual" else set[str]()
    return (period_type or "").startswith("Q") or period_type in halves


def thesis_file(ticker: str) -> str:
    return profile(ticker).get("thesis_file", ticker.upper())


def kernel_ticker(legacy_ticker: str) -> str:
    """The kernel's ticker for a legacy one (legacy kept GOOGL as GOOG)."""
    name = legacy_ticker.strip().upper()
    if name in _all():
        return name
    return next((key for key, value in _all().items() if value.get("thesis_file") == name), name)


def ticker_aliases(ticker: str) -> tuple[str, ...]:
    """The kernel's ticker, then the issuer's other share classes (``GOOGL``, ``GOOG``)."""
    name = kernel_ticker(ticker)
    return tuple(dict.fromkeys((name, profile(name).get("thesis_file", name))))


def is_option_symbol(ticker: str) -> bool:
    """True for an OCC option symbol (``ACME270115C00200000``, padded or not)."""
    return OCC_RE.match("".join(ticker.split()).upper()) is not None


def issuer_ticker(ticker: str) -> str:
    """``kernel_ticker`` for a symbol about to become an issuer: an option contract is refused."""
    if is_option_symbol(ticker):
        raise ValueError(f"{ticker.strip()!r} is an option contract, not an issuer")
    return kernel_ticker(ticker)
