"""``facts.get``: the one resolver. Resolution is computed on each read, never stored.

Policy ``resolve-v2.1`` picks one admitted fact per (metric, period, period type, dims):

0. An owner decision comes first (``fact_decisions``, ``kernel facts override``): a picked
   fact wins its group, even one the extractor left out; a rejected fact never competes.
   Each decision carries the owner's reason and stays until the owner clears it.
1. Issuer documents (SEC, IR, transcripts) outrank vendor data, which outranks facts
   without a document. Kernel-derived facts compete only with other derived facts.
2. Within a tier, the latest document wins, so a restatement replaces the original.
3. Then the latest capture, then the highest id. A kernel derivation has no document, and its
   capture clock is its inputs' clock, not the time it was derived: the newest derivation
   (the highest id) wins, so a derivation from replaced inputs never outranks the current one.

Every competing admitted fact is returned as an alternate. ``agreement`` says whether
the alternates hold the same value (within 0.5%, the rounding of an issuer table) or
conflict, so a conflict stays visible instead of being merged away.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from kernel.store import KernelStore

POLICY_VERSION = "resolve-v2.1"
ACTIONS = ("pick", "reject", "clear")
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
    override: str | None = None  # "owner pick fd:<id>: <reason>" when the owner chose it
    rejected: tuple[int, ...] = ()  # facts of this group the owner rejected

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


def _capture(row: sqlite3.Row) -> str:
    """The capture clock a fact ranks on: none for a kernel derivation (policy step 3)."""
    derived = row["kind"] == "derived" and row["document_id"] is None
    return "" if derived else str(row["captured_at"] or "")


def _ordered(group: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    """Latest document, capture and id first; then a stable sort by source tier."""
    ordered = sorted(
        group,
        key=lambda row: (
            str(row["doc_filed_at"] or row["doc_fetched_at"] or ""),
            _capture(row),
            int(row["id"]),
        ),
        reverse=True,
    )
    ordered.sort(key=_tier)
    return ordered


def _row_currency(row: sqlite3.Row) -> str | None:
    if row["currency"]:
        return str(row["currency"])
    unit = str(row["unit"] or "")
    return unit if len(unit) == 3 and unit.isupper() else None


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


def resolve(
    rows: Sequence[sqlite3.Row],
    ticker: str,
    *,
    picked: Mapping[int, str] | None = None,
    rejected: Mapping[int, str] | None = None,
) -> list[ResolvedFact]:
    """Pure resolution over admitted rows (``KernelStore.admitted_facts`` shape). ``picked``
    and ``rejected`` map a fact id to the owner's decision note."""
    picked = picked or {}
    rejected = rejected or {}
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
        out = tuple(int(row["id"]) for row in group if int(row["id"]) in rejected)
        ordered = _ordered([row for row in group if int(row["id"]) not in rejected])
        if not ordered:
            continue  # the owner rejected every fact of this group: a gap, not a value
        chosen = [row for row in ordered if int(row["id"]) in picked][:1]
        ordered = chosen + [row for row in ordered if row not in chosen]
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
                agreement=(
                    "conflict"
                    if len({c for row in ordered if (c := _row_currency(row)) is not None}) > 1
                    else _agreement([row["value"] for row in ordered])
                ),
                alternates=tuple(
                    Alternate(int(row["id"]), row["value"], row["document_id"], row["extractor"])
                    for row in ordered[1:]
                ),
                override=picked.get(int(winner["id"])),
                rejected=out,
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
    picked, rejected = owner_decisions(store, issuer_id, as_of=as_of)
    found = store.admitted_facts(issuer_id, keys)
    have = {int(row["id"]) for row in found}
    found += [
        row
        for row in store.resolution_rows(sorted(set(picked) - have))
        if row["metric_key"] in keys
    ]
    rows = [
        row
        for row in found
        if (period_type is None or row["period_type"] == period_type)
        and (as_of is None or not row["captured_at"] or str(row["captured_at"]) <= as_of)
    ]
    wanted = {iso_date(period) for period in periods} if periods else None
    if wanted is not None:
        rows = [row for row in rows if iso_date(row["period_end"]) in wanted]
    result.facts = resolve(rows, ticker.upper(), picked=picked, rejected=rejected)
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


def _fact_id(row: sqlite3.Row) -> int | None:
    try:
        loaded: object = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:
        return None
    given = cast(dict[str, Any], loaded).get("fact_id") if isinstance(loaded, dict) else None
    return given if isinstance(given, int) else None


def active_decisions(store: KernelStore, issuer_id: int) -> list[sqlite3.Row]:
    """The owner's live pick and reject decisions (carried legacy rows are records only)."""
    return [
        row
        for row in store.fact_decisions(issuer_id)
        if row["action"] in {"pick", "reject"} and row["retired_at"] is None
    ]


def owner_decisions(
    store: KernelStore, issuer_id: int, *, as_of: str | None = None
) -> tuple[dict[int, str], dict[int, str]]:
    """(picked, rejected): fact id to "owner pick fd:<id>: <reason>". With ``as_of``, a
    decision made after that instant is left out, as a later capture is."""
    picked: dict[int, str] = {}
    rejected: dict[int, str] = {}
    for row in active_decisions(store, issuer_id):
        fact_id = _fact_id(row)
        if fact_id is None or (as_of is not None and str(row["decided_at"] or "") > as_of):
            continue
        note = f"owner {row['action']} fd:{row['id']}: {row['rationale']}"
        (picked if row["action"] == "pick" else rejected)[fact_id] = note
    return picked, rejected


def _group(row: sqlite3.Row) -> tuple[object, ...]:
    return (
        row["metric_key"],
        iso_date(row["period_end"]),
        row["period_type"],
        _dims(row["dims_json"]),
    )


def override(
    store: KernelStore, fact_id: int, action: str, reason: str, *, by: str = "owner"
) -> dict[str, Any]:
    """Record the owner's decision on one fact: ``pick`` it to win its group, ``reject`` it,
    or ``clear`` the decisions on it. One pick per group: a new pick retires the old one.
    The fact itself never changes."""
    if action not in ACTIONS:
        raise ValueError(f"unknown override {action!r}; one of {', '.join(ACTIONS)}")
    reason = reason.strip()
    if not reason:
        raise ValueError("an override needs the owner's reason")
    found = store.facts_by_id([fact_id])
    if not found:
        raise ValueError(f"no fact {fact_id}")
    fact = found[0]
    issuer_id = int(fact["issuer_id"])
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    live = active_decisions(store, issuer_id)
    picks = [_fact_id(row) for row in live if row["action"] == "pick"]
    same_group = {
        int(row["id"])
        for row in store.facts_by_id(sorted(i for i in picks if i is not None))
        if _group(row) == _group(fact)
    }
    own = not store.in_transaction
    if own:
        store.begin()
    retired: list[int] = []
    for row in live:
        target = _fact_id(row)
        if target == fact_id or (
            action == "pick" and row["action"] == "pick" and target in same_group
        ):
            store.retire_fact_decision(int(row["id"]), now)
            retired.append(int(row["id"]))
    decision_id = None
    if action != "clear":
        decision_id = store.insert_one(
            "fact_decisions",
            {
                "issuer_id": issuer_id,
                "metric_key": fact["metric_key"],
                "period_end": fact["period_end"],
                "period_type": fact["period_type"],
                "action": action,
                "value": fact["value"],
                "unit": fact["unit"],
                "rationale": reason,
                "status": "active",
                "decided_by": by,
                "decided_at": now,
                "payload_json": json.dumps({"fact_id": fact_id, "fact_status": fact["status"]}),
            },
        )
    if own:
        store.commit()
    return {"fact": f"[f:{fact_id}]", "action": action, "decision": decision_id, "retired": retired}


FISCAL_WEEK_DAYS = 10  # a 52/53-week quarter ends up to a week from the calendar month end


def fact_end(store: KernelStore, issuer_id: int, wanted: str) -> str:
    """The stored quarter end that stands for a calendar quarter end: a 52/53-week filer's
    September quarter can end on the 27th. Of the ends within ``FISCAL_WEEK_DAYS``, the one
    most facts use wins; with none, the wanted end stands."""
    day = dt.date.fromisoformat(wanted)
    near = [
        (used, end)
        for end, used in store.quarter_ends(issuer_id)
        if abs((dt.date.fromisoformat(end) - day).days) <= FISCAL_WEEK_DAYS
    ]
    return max(near)[1] if near else wanted
