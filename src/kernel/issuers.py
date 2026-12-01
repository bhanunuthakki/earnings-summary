"""``issuers.json``: per-issuer facts legacy learned (currency, results exhibits, aliases)."""

from __future__ import annotations

import json
import re
from functools import cache
from importlib import resources
from typing import Any, cast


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


def thesis_file(ticker: str) -> str:
    return profile(ticker).get("thesis_file", ticker.upper())


def kernel_ticker(legacy_ticker: str) -> str:
    """The kernel's ticker for a legacy one (legacy kept GOOGL as GOOG)."""
    name = legacy_ticker.strip().upper()
    if name in _all():
        return name
    return next((key for key, value in _all().items() if value.get("thesis_file") == name), name)
