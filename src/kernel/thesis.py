"""``thesis.get``: the owner's thesis and break rules from ``micro_thesis/holdings``.

The thesis files stay where they are (spec: they are not moved into the kernel
database). A readout cites a rule threshold as ``[t:<rule_id>]``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

DEFAULT_ROOT = Path("micro_thesis/holdings")
# Share classes that share one thesis file.
FILE_TICKER = {"GOOGL": "GOOG"}


@dataclass(frozen=True)
class Rule:
    rule_id: str
    kpi_name: str
    comparator: str
    threshold: float
    unit: str
    consecutive_periods: int
    narrative: str


@dataclass(frozen=True)
class Thesis:
    ticker: str
    sha256: str
    document: dict[str, Any]
    rules: dict[str, Rule] = field(default_factory=dict[str, Rule])


def get(ticker: str, root: Path = DEFAULT_ROOT) -> Thesis | None:
    path = root / f"{FILE_TICKER.get(ticker.upper(), ticker.upper())}.json"
    if not path.is_file():
        return None
    raw = path.read_bytes()
    loaded: object = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: thesis file is not a JSON object")
    document = cast(dict[str, Any], loaded)
    rules: dict[str, Rule] = {}
    for key in ("break_rules", "business_model_rules", "break_rules_soft"):
        entries: object = document.get(key)
        if not isinstance(entries, list):
            continue
        for entry in cast(list[object], entries):
            if not isinstance(entry, dict):
                continue
            item = cast(dict[str, Any], entry)
            if "rule_id" not in item or not isinstance(item.get("threshold"), int | float):
                continue
            rules[str(item["rule_id"])] = Rule(
                rule_id=str(item["rule_id"]),
                kpi_name=str(item.get("kpi_name", "")),
                comparator=str(item.get("comparator", "")),
                threshold=float(item["threshold"]),
                unit=str(item.get("unit", "")),
                consecutive_periods=int(item.get("consecutive_periods") or 1),
                narrative=str(item.get("narrative", "")),
            )
    return Thesis(ticker.upper(), hashlib.sha256(raw).hexdigest(), document, rules)
