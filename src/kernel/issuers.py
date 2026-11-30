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


def results_exhibit(ticker: str, url: str) -> bool:
    """True when the exhibit filename is one the issuer uses for quarterly results."""
    pattern = profile(ticker).get("results_exhibit")
    return bool(pattern) and re.search(pattern, url.rsplit("/", 1)[-1], re.IGNORECASE) is not None


def segment_tables(ticker: str) -> list[dict[str, str]]:
    """6-K release tables that hold quarterly segment figures (``segments.table_rows``)."""
    found: object = cast(dict[str, object], profile(ticker)).get("segment_tables")
    return cast(list[dict[str, str]], found) if isinstance(found, list) else []


def thesis_file(ticker: str) -> str:
    return profile(ticker).get("thesis_file", ticker.upper())
