"""``issuers.json``: per-issuer facts legacy learned (currency, results exhibits, aliases)."""

from __future__ import annotations

import json
import re
from functools import cache
from importlib import resources
from typing import Any, cast

# root (optionally dotted like BRK.B or adjusted numeric suffix like NVO1), expiry, call/put, strike
OCC_RE = re.compile(r"^[A-Z]{1,6}(?:\.[A-Z])?\d?\d{6}[CP]\d{8}$")


@cache
def _all() -> dict[str, dict[str, Any]]:
    text = resources.files("kernel").joinpath("issuers.json").read_text("utf-8")
    loaded = cast(dict[str, Any], json.loads(text))
    return {key: cast(dict[str, Any], value) for key, value in loaded.items() if key != "_doc"}


def profile(ticker: str) -> dict[str, Any]:
    return _all().get(ticker.upper(), {})


def currency(ticker: str) -> str:
    """The reporting currency for a table that states none."""
    return str(profile(ticker).get("currency", "USD"))


def exchange(ticker: str) -> str | None:
    """Verified US listing exchange (NASDAQ/NYSE) when known, else None."""
    value = profile(ticker).get("exchange")
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def is_sec_filer(ticker: str) -> bool:
    """Whether the issuer files with SEC EDGAR (False for OTC/HKEX non-SEC reporters)."""
    return bool(profile(ticker).get("sec_filer", True))


def calendar(ticker: str) -> dict[str, str]:
    """Optional issuer-published print calendar: ``{period_end: expected_print_date}``."""
    found = profile(ticker).get("calendar")
    return (
        {str(k): str(v) for k, v in cast(dict[object, object], found).items()}
        if isinstance(found, dict)
        else {}
    )


def results_exhibit(ticker: str, url: str) -> bool:
    """True when the exhibit filename is one the issuer uses for quarterly results."""
    pattern = profile(ticker).get("results_exhibit")
    return (
        bool(pattern) and re.search(str(pattern), url.rsplit("/", 1)[-1], re.IGNORECASE) is not None
    )


def adr_ratio(ticker: str) -> float | None:
    """Ordinary shares per share traded in USD: the depositary ratio, 1.0 when the issuer's
    ordinary shares themselves trade in USD (``listing: ordinary``), else None (unknown)."""
    held = profile(ticker)
    if held.get("adr_ratio"):
        return float(held["adr_ratio"])
    return 1.0 if held.get("listing") == "ordinary" else None


def segment_tables(ticker: str) -> list[dict[str, str]]:
    """6-K release tables that hold quarterly segment figures (``segments.table_rows``)."""
    found: object = profile(ticker).get("segment_tables")
    return cast(list[dict[str, str]], found) if isinstance(found, list) else []


def results_pages(ticker: str) -> list[dict[str, str]]:
    """An issuer outside SEC: per fiscal quarter, its results page and the link to keep
    (``acquire.ir_releases``)."""
    found: object = profile(ticker).get("results_pages")
    return cast(list[dict[str, str]], found) if isinstance(found, list) else []


_FOREIGN_REGIMES = frozenset(
    {
        "foreign",
        "foreign_private_issuer",
        "fpi",
        "20-f",
        "40-f",
        "non_us",
        "non-us",
        "sedi",
        "canadian",
        "hkex",
        "otc",
        "ir_only",
    }
)
_DOMESTIC_REGIMES = frozenset({"us", "domestic", "domestic_us", "sec_domestic", "10-k", "10k"})


def is_foreign(ticker: str, filing_regime: str | None = None) -> bool:
    """True when an issuer files outside US domestic Form 10-K / Form 4/5 scope.

    Checks an explicit ``filing_regime`` first (avoiding substring traps such as
    ``"us" in "non_us"``), then falls back to ``issuers.json`` foreign markers
    (non-USD currency, ``adr_ratio``, ``results_exhibit`` for 6-K, ``results_pages``,
    or non-US exchange suffixes like ``.HK``).
    """
    regime = (filing_regime or "").strip().lower()
    if regime:
        if regime in _DOMESTIC_REGIMES:
            return False
        if regime in _FOREIGN_REGIMES or any(
            tok in regime for tok in ("foreign", "non_us", "non-us", "20-f", "40-f", "sedi", "fpi")
        ):
            return True
    sym = kernel_ticker(ticker)
    if "." in sym:
        return True
    held = profile(sym)
    if not held:
        return False
    return bool(
        str(held.get("currency", "USD")).upper() != "USD"
        or held.get("adr_ratio")
        or held.get("results_exhibit")
        or held.get("results_pages")
    )


def cadence(ticker: str, metric: str | None = None) -> str:
    """How often the issuer reports: ``quarterly``, or ``semiannual`` for an interim and a
    final report a year (HKEX, or LVMH profit lines while revenue is quarterly)."""
    held = profile(ticker)
    if metric is not None:
        overrides = held.get("metric_cadence")
        if isinstance(overrides, dict) and metric in overrides:
            return str(cast(dict[object, object], overrides)[metric])
    return str(held.get("cadence", "quarterly"))


def period_months(ticker: str, metric: str | None = None) -> int:
    """The months between two reports of the issuer."""
    return 6 if cadence(ticker, metric) == "semiannual" else 3


def single_period(ticker: str, period_type: str | None, metric: str | None = None) -> bool:
    """True for a figure of one reporting period: a quarter, or a half (``6M``, ``H2``) of a
    semi-annual reporter (or a semi-annual metric of a mixed reporter)."""
    halves = {"6M", "H2"} if cadence(ticker, metric) == "semiannual" else set[str]()
    return (period_type or "").startswith("Q") or period_type in halves


def thesis_file(ticker: str) -> str:
    return str(profile(ticker).get("thesis_file", ticker.upper()))


def _raw_aliases(entry: dict[str, Any]) -> list[str]:
    out: list[str] = []
    if isinstance(entry.get("thesis_file"), str):
        out.append(entry["thesis_file"].upper())
    raw = entry.get("aliases")
    if isinstance(raw, list):
        out.extend(str(a).strip().upper() for a in cast(list[object], raw) if str(a).strip())
    return out


def kernel_ticker(legacy_ticker: str) -> str:
    """The kernel's ticker for any known share class or foreign-exchange alias."""
    name = legacy_ticker.strip().upper()
    if name in _all():
        return name
    return next((key for key, value in _all().items() if name in _raw_aliases(value)), name)


def ticker_aliases(ticker: str) -> tuple[str, ...]:
    """The kernel's ticker, then all known share-class and exchange aliases."""
    name = kernel_ticker(ticker)
    return tuple(dict.fromkeys((name, *_raw_aliases(profile(name)))))


def is_option_symbol(ticker: str) -> bool:
    """True for an OCC option symbol (``ACME270115C00200000``, padded or not)."""
    return OCC_RE.match("".join(ticker.split()).upper()) is not None


def issuer_ticker(ticker: str) -> str:
    """``kernel_ticker`` for a symbol about to become an issuer: an option contract is refused."""
    if is_option_symbol(ticker):
        raise ValueError(f"{ticker.strip()!r} is an option contract, not an issuer")
    return kernel_ticker(ticker)
