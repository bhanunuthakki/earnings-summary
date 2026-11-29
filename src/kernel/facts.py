"""``facts.get``: the one resolver. Resolution is computed on each read, never stored.

Policy ``resolve-v1`` picks one admitted fact per (metric, period, period type, dims):

1. Issuer documents (SEC, IR, transcripts) outrank vendor data, which outranks facts
   without a document. Kernel-derived facts compete only with other derived facts.
2. Within a tier, the latest document wins, so a restatement replaces the original.
3. Then the latest capture, then the highest id.

Every competing admitted fact is returned as an alternate. ``agreement`` says whether
the alternates hold the same value (within 0.5%, the rounding of an issuer table) or
conflict, so a conflict stays visible instead of being merged away.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from kernel.store import KernelStore

POLICY_VERSION = "resolve-v1"
AGREEMENT_TOLERANCE = 0.005
_ISSUER_SOURCES = frozenset({"sec_xbrl", "sec_edgar", "ir_doc", "transcript_audio"})
_VENDOR_SOURCES = frozenset({"fmp"})
# ``ex_items:<metric>``: the release's own figure for ``<metric>`` excluding the one-time items it
# discloses ("Excluding this charge, income from operations ... would have been $22.88 billion").
EX_ITEMS = "ex_items:"

Agreement = Literal["single", "agree", "conflict"]


@dataclass(frozen=True)
class Alternate:
    fact_id: int
    value: float | None
    document_id: int | None
    extractor: str | None


@dataclass(frozen=True)
class ResolvedFact:
    fact_id: int
    ticker: str
    metric_key: str
    metric_label: str
    period_end: str
    period_type: str | None
    dims: str
    value: float | None
    text_value: str | None
    unit: str | None
    currency: str | None
    scale: str | None
    basis: str
    scope: str
    kind: str
    document_id: int | None
    locator: str | None
    excerpt: str | None
    speaker: str | None
    extractor: str | None
    captured_at: str | None
    formula_id: str | None
    inputs: str | None
    agreement: Agreement
    alternates: tuple[Alternate, ...] = ()
    policy_version: str = POLICY_VERSION

    @property
    def cite(self) -> str:
        return f"[f:{self.fact_id}]"


@dataclass(frozen=True)
class Missing:
    metric: str
    period_end: str | None
    reason: str


@dataclass
class FactsResult:
    facts: list[ResolvedFact] = field(default_factory=list[ResolvedFact])
    missing: list[Missing] = field(default_factory=list[Missing])

    def one(
        self, metric_key: str, period_end: str, period_type: str | None = None
    ) -> ResolvedFact | None:
        for fact in self.facts:
            if (
                fact.metric_key == metric_key
                and fact.period_end == period_end
                and (period_type is None or fact.period_type == period_type)
            ):
                return fact
        return None


def iso_date(text: str | None) -> str | None:
    """The kernel's period form: ``YYYY-MM-DD``."""
    return text[:10] if text else None


def _dims(text: str | None) -> str:
    if not text:
        return "{}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text
    # Legacy financial facts store "no dimensions" as [] and KPI facts as {}.
    return json.dumps(parsed, sort_keys=True) if parsed else "{}"


def _tier(row: sqlite3.Row) -> int:
    if row["kind"] == "derived":
        return 1
    source = row["doc_source"]
    if source in _ISSUER_SOURCES:
        return 0
    if source in _VENDOR_SOURCES:
        return 2
    return 1 if source else 3


def _ordered(group: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    """Latest document, capture and id first; then a stable sort by source tier."""
    ordered = sorted(
        group,
        key=lambda row: (
            str(row["doc_filed_at"] or row["doc_fetched_at"] or ""),
            str(row["captured_at"] or ""),
            int(row["id"]),
        ),
        reverse=True,
    )
    ordered.sort(key=_tier)
    return ordered


def _agreement(values: Sequence[float | None]) -> Agreement:
    if len(values) == 1:
        return "single"
    numbers = [value for value in values if value is not None]
    if len(numbers) != len(values):
        return "conflict"
    base = numbers[0]
    scale = max(abs(base), 1e-12)
    if all(abs(value - base) <= AGREEMENT_TOLERANCE * scale for value in numbers):
        return "agree"
    return "conflict"


def resolve(rows: Sequence[sqlite3.Row], ticker: str) -> list[ResolvedFact]:
    """Pure resolution over admitted rows (``KernelStore.admitted_facts`` shape)."""
    groups: dict[tuple[str, str | None, str | None, str], list[sqlite3.Row]] = {}
    for row in rows:
        key = (
            str(row["metric_key"]),
            iso_date(row["period_end"]),
            row["period_type"],
            _dims(row["dims_json"]),
        )
        groups.setdefault(key, []).append(row)
    resolved: list[ResolvedFact] = []
    for (metric_key, period_end, period_type, dims), group in groups.items():
        ordered = _ordered(group)
        winner = ordered[0]
        resolved.append(
            ResolvedFact(
                fact_id=int(winner["id"]),
                ticker=ticker,
                metric_key=metric_key,
                metric_label=str(winner["metric_label"]),
                period_end=period_end or "",
                period_type=period_type,
                dims=dims,
                value=winner["value"],
                text_value=winner["text_value"],
                unit=winner["unit"],
                currency=winner["currency"],
                scale=winner["scale"],
                basis=winner["basis"] or "unknown",
                scope=winner["scope"] or "unknown",
                kind=str(winner["kind"]),
                document_id=winner["document_id"],
                locator=winner["locator_json"],
                excerpt=winner["excerpt"],
                speaker=winner["speaker"],
                extractor=winner["extractor"],
                captured_at=winner["captured_at"],
                formula_id=winner["formula_id"],
                inputs=winner["inputs_json"],
                agreement=_agreement([row["value"] for row in ordered]),
                alternates=tuple(
                    Alternate(int(row["id"]), row["value"], row["document_id"], row["extractor"])
                    for row in ordered[1:]
                ),
            )
        )
    resolved.sort(
        key=lambda fact: (fact.metric_key, fact.period_end, fact.period_type or "", fact.dims)
    )
    return resolved


def get(
    store: KernelStore,
    ticker: str,
    metrics: Sequence[str],
    *,
    periods: Sequence[str] | None = None,
    period_type: str | None = None,
    as_of: str | None = None,
) -> FactsResult:
    """Resolve admitted facts for metric keys or labels. Gaps come back as typed ``Missing``.

    ``as_of`` drops facts captured after that instant. Facts with no capture clock stay
    in and keep ``captured_at=None``, so a caller can see the knowledge clock is unknown.
    """
    result = FactsResult()
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        result.missing = [Missing(metric, None, "unknown_issuer") for metric in metrics]
        return result
    keys: list[str] = []
    for metric in metrics:
        found = store.metric_keys(issuer_id, metric)
        if not found:
            result.missing.append(Missing(metric, None, "unknown_metric"))
        keys += found
    rows = [
        row
        for row in store.admitted_facts(issuer_id, keys)
        if (period_type is None or row["period_type"] == period_type)
        and (as_of is None or not row["captured_at"] or str(row["captured_at"]) <= as_of)
    ]
    wanted = {iso_date(period) for period in periods} if periods else None
    if wanted is not None:
        rows = [row for row in rows if iso_date(row["period_end"]) in wanted]
    result.facts = resolve(rows, ticker.upper())
    if wanted is not None:
        for metric in metrics:
            metric_keys = set(store.metric_keys(issuer_id, metric))
            for period in sorted(p for p in wanted if p):
                if metric_keys and not any(
                    fact.metric_key in metric_keys and fact.period_end == period
                    for fact in result.facts
                ):
                    result.missing.append(Missing(metric, period, "no_admitted_fact"))
    return result
