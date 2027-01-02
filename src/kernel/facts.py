"""``facts.get``: the one resolver. Resolution is computed on each read, never stored.

Policy ``resolve-v2.3`` picks one admitted fact per (metric, period, period type, dims):

0. An owner decision comes first (``fact_decisions``, ``kernel facts override``): a picked
   fact wins its group, even one the extractor left out; a rejected fact never competes.
   Each decision carries the owner's reason and stays until the owner clears it.
   A fact that another admitted fact supersedes (``supersedes_id``) does not compete, unless
   the owner picked it or rejected its correction.
1. What the issuer wrote (SEC filings, releases, decks) outranks what was transcribed from its
   call (owner, 2027-01-01), then vendor data, then facts without a document. Kernel-derived
   facts compete only with other derived facts.
2. Within a tier, the latest document wins, so a restatement replaces the original.
3. Then the latest capture, then the highest id. A kernel derivation has no document, and its
   capture clock is its inputs' clock, not the time it was derived: the newest derivation
   (the highest id) wins, so a derivation from replaced inputs never outranks the current one.

Every competing admitted fact is returned as an alternate. ``agreement`` says whether
the alternates hold the same value (within 0.5%, the rounding of an issuer table) or
conflict, so a conflict stays visible instead of being merged away.

A 52/53-week filer's quarter carries more than one date: SEC's own (2026-11-01) and the
calendar month end an issuer table or call is filed under (2026-10-31). ``get`` reads dates
within ``FISCAL_WEEK_DAYS`` as one period, at the quarter end most facts use (``fact_end``).
Stored rows keep the date they were given.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from kernel.store import FISCAL_WEEK_DAYS, KernelStore

POLICY_VERSION = "resolve-v2.3"  # 2.3: a written document outranks a call transcript
ACTIONS = ("pick", "reject", "clear")
AGREEMENT_TOLERANCE = 0.005
_ISSUER_SOURCES = frozenset({"sec_xbrl", "sec_edgar", "ir_doc"})
_VENDOR_SOURCES = frozenset({"fmp"})
# ``ex_items:<metric>``: the release's own figure for ``<metric>`` excluding the one-time items it
# discloses ("Excluding this charge, income from operations ... would have been $22.88 billion").
EX_ITEMS = "ex_items:"
# M-69: canonical metric alias registry (duplicate legacy/synonym keys -> canonical key).
METRIC_ALIASES: dict[str, str] = {
    "fin:operating_cash_flow": "fin:net_cash_from_operating",
    "fin:investments_in_ppe": "fin:capital_expenditure",
}


def canonical_metric(key: str) -> str:
    """Canonical kernel metric key for ``key`` (mapping known duplicate/legacy synonyms)."""
    return METRIC_ALIASES.get(key, key)


def metric_aliases(key: str) -> tuple[str, ...]:
    """Canonical key followed by all known duplicate/legacy aliases sharing its meaning."""
    canon = canonical_metric(key)
    extras = [alias for alias, target in METRIC_ALIASES.items() if target == canon]
    return tuple(dict.fromkeys((canon, *extras)))


Agreement = Literal["single", "agree", "conflict"]
Ends = tuple[tuple[str, int], ...]  # (quarter end, admitted facts): ``KernelStore.fiscal_ends``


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
    fx_basis: str = "reported"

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


# --- the fiscal calendar: which dates name one quarter end -----------------------------------


def _day(text: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def same_quarter(one: str, other: str) -> bool:
    """Two dates that name one fiscal quarter end (within ``FISCAL_WEEK_DAYS``)."""
    a, b = _day(one), _day(other)
    return a is not None and b is not None and abs((a - b).days) <= FISCAL_WEEK_DAYS


def quarters(days: Iterable[str]) -> list[list[str]]:
    """The dates grouped by the fiscal quarter end they name, oldest first."""
    out: list[list[str]] = []
    for day in sorted(set(days)):
        if out and same_quarter(out[-1][0], day):
            out[-1].append(day)
        else:
            out.append([day])
    return out


def effective_month_end(end: str) -> dt.date:
    """The calendar month end a period end stands for. A 52/53-week period that closes in a
    month's first days (2026-11-01) belongs to the month before (2026-10-31)."""
    day = dt.date.fromisoformat(end[:10])
    if day.day < 10:
        day -= dt.timedelta(days=10)
    following = dt.date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    return following - dt.timedelta(days=1)


def months_back(end: str, months: int) -> str:
    """The month end ``months`` before the one ``end`` stands for (after it, when negative)."""
    day = effective_month_end(end)
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return effective_month_end(dt.date(year, month + 1, 28).isoformat()).isoformat()


def nearest_end(ends: Iterable[str], target: str) -> str | None:
    """The period end closest to ``target`` that names the same quarter end, or None."""
    day = dt.date.fromisoformat(target)
    found = [end for end in ends if same_quarter(end, target)]
    return min(found, key=lambda e: abs((dt.date.fromisoformat(e) - day).days), default=None)


@functools.lru_cache(maxsize=256)
def _anchors(ends: Ends) -> dict[str, str]:
    """Each stored quarter end -> the end that stands for its quarter: the one most facts use
    (the later of two equals)."""
    out: dict[str, str] = {}
    for _, end in sorted(((used, end) for end, used in ends), reverse=True):
        if end not in out:
            out |= {near: end for near, _ in ends if near not in out and same_quarter(near, end)}
    return out


@functools.lru_cache(maxsize=4096)
def canonical_end(ends: Ends, wanted: str) -> str:
    """The stored quarter end that stands for ``wanted``; with none near, ``wanted`` stands."""
    anchors = _anchors(ends)
    if wanted in anchors:
        return anchors[wanted]
    near = [(used, end) for end, used in ends if same_quarter(end, wanted)]
    return anchors[max(near)[1]] if near else wanted


def near_ends(
    store: KernelStore, issuer_id: int, wanted: str, days: int = FISCAL_WEEK_DAYS
) -> list[str]:
    """The issuer's stored quarter ends within ``days`` of ``wanted``, the most used first."""
    day = dt.date.fromisoformat(wanted[:10])
    near = [
        (used, end)
        for end, used in store.fiscal_ends(issuer_id)
        if abs((dt.date.fromisoformat(end) - day).days) <= days
    ]
    return [end for _, end in sorted(near, reverse=True)]


def fact_end(store: KernelStore, issuer_id: int, wanted: str) -> str:
    """The stored quarter end that stands for a calendar quarter end: a 52/53-week filer's
    September quarter can end on the 27th. Of the ends within ``FISCAL_WEEK_DAYS``, the one
    most facts use wins; with none, the wanted end stands."""
    return canonical_end(store.fiscal_ends(issuer_id), wanted)


def _dims(text: str | None) -> str:
    if not text:
        return "{}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text
    # Legacy financial facts store "no dimensions" as [] and KPI facts as {}.
    return json.dumps(parsed, sort_keys=True) if parsed else "{}"


def spoken(document_kind: object) -> bool:
    """A call transcript: words someone heard and typed, not a document the issuer wrote."""
    return "transcript" in str(document_kind or "")


def _tier(row: sqlite3.Row) -> int:
    if row["kind"] == "derived":
        return 1
    source = row["doc_source"]
    if spoken(row["doc_kind"]):
        return 1
    if source in _ISSUER_SOURCES or "presentation" in str(row["doc_kind"]):
        return 0  # a deck is the company's own, wherever its link was found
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


_NON_GAAP_BASES = frozenset(
    {
        "non_gaap",
        "adjusted",
        "pro_forma",
        "ex_sbc",
        "ex_sbc_da",
        "non_gaap_adjusted",
        "other_disclosed",
    }
)


def basis_lane(basis: object) -> str:
    """Epistemic accounting lane: ``non_gaap`` vs ``gaap``. Unspecified/unknown facts stay in the
    ``gaap`` lane so legacy/XBRL rows without an explicit tag still deduplicate against GAAP."""
    low = str(basis or "").strip().lower().replace("-", "_").replace(" ", "_")
    return "non_gaap" if low in _NON_GAAP_BASES or low.startswith("non_gaap") else "gaap"


def fx_lane(basis: object, dims: str) -> str:
    """FX basis lane: ``constant_currency`` vs ``reported``."""
    low_b = str(basis or "").strip().lower().replace("-", "_")
    low_d = dims.lower()
    if any(tok in low_b for tok in ("constant_currency", "fx_neutral", "cer")):
        return "constant_currency"
    if '"fx_basis": "constant_currency"' in low_d or '"fx_basis":"constant_currency"' in low_d:
        return "constant_currency"
    return "reported"


def _row_currency(row: sqlite3.Row) -> str | None:
    ccy, unit = str(row["currency"] or ""), str(row["unit"] or "")
    return ccy or (unit if len(unit) == 3 and unit.isupper() else None)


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


def _period_ends(rows: Sequence[sqlite3.Row], ends: Ends) -> list[str | None]:
    """Each row's period end, a sibling date as the quarter end that stands for it. A document
    that gives another figure for that quarter end itself means two dates (a balance on the day
    after year end), so its sibling-dated row keeps its own."""
    raw = [iso_date(row["period_end"]) for row in rows]
    to = {day: canonical_end(ends, day) for day in set(raw) if day}
    if all(day == end for day, end in to.items()):
        return raw

    def slot(row: sqlite3.Row, day: str) -> tuple[object, ...]:
        dims = _dims(row["dims_json"])
        return (row["document_id"], row["metric_key"], row["period_type"], dims, day)

    own = {
        slot(row, day): row["value"]
        for row, day in zip(rows, raw, strict=True)
        if day and to[day] == day and row["document_id"] is not None
    }
    out: list[str | None] = []
    for row, day in zip(rows, raw, strict=True):
        key = slot(row, to[day]) if day else None
        apart = key in own and _agreement([own[key], row["value"]]) == "conflict"
        out.append(day if not day or apart else to[day])
    return out


def _superseded(
    rows: Sequence[sqlite3.Row], picked: Collection[int], rejected: Collection[int]
) -> set[int]:
    """The facts an admitted correction in ``rows`` replaces, directly or down its chain. A
    correction the owner rejected replaces nothing, and an owner pick is never replaced."""
    before = {int(row["id"]): row["supersedes_id"] for row in rows}
    out: set[int] = set()
    for row in rows:
        if row["status"] != "admitted" or int(row["id"]) in rejected:
            continue
        old = row["supersedes_id"]
        while old is not None and int(old) not in out:
            out.add(int(old))
            old = before.get(int(old))
    return out - set(picked) - set(rejected)


def resolve(
    rows: Sequence[sqlite3.Row],
    ticker: str,
    *,
    picked: Mapping[int, str] | None = None,
    rejected: Mapping[int, str] | None = None,
    ends: Ends = (),
) -> list[ResolvedFact]:
    """Pure resolution over admitted rows (``KernelStore.admitted_facts`` shape). ``picked``
    and ``rejected`` map a fact id to the owner's decision note. ``ends`` are the issuer's
    quarter ends: a sibling date of one resolves at it."""
    picked = picked or {}
    rejected = rejected or {}
    replaced = _superseded(rows, picked, rejected)
    rows = [row for row in rows if int(row["id"]) not in replaced]
    groups: dict[tuple[str, str | None, str | None, str, str, str], list[sqlite3.Row]] = {}
    for row, day in zip(rows, _period_ends(rows, ends), strict=True):
        dims = _dims(row["dims_json"])
        key = (
            str(row["metric_key"]),
            day,
            row["period_type"],
            dims,
            basis_lane(row["basis"]),
            fx_lane(row["basis"], dims),
        )
        groups.setdefault(key, []).append(row)
    resolved: list[ResolvedFact] = []
    for (metric_key, period_end, period_type, dims, _b_lane, f_lane), group in groups.items():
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
                fx_basis=f_lane,
            )
        )
    resolved.sort(
        key=lambda fact: (
            fact.metric_key,
            fact.period_end,
            fact.period_type or "",
            fact.dims,
            0 if basis_lane(fact.basis) == "gaap" else 1,
            0 if fact.fx_basis == "reported" else 1,
        )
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
    currency: str | None = None,
    basis: str | None = None,
    fx_basis: str | None = None,
) -> FactsResult:
    """Resolve admitted facts for metric keys or labels. Gaps come back as typed ``Missing``.

    ``currency`` resolves among the facts stated in that currency only: an issuer that reports in
    TWD and also states USD figures keeps both, and without it one of them wins the period.

    ``basis`` filters accounting lanes (``"gaap"``, ``"non_gaap"``, or ``"all"``). When omitted,
    facts still resolve per lane (so GAAP and Non-GAAP never conflict) and each slot keeps its
    primary lane (owner pick, else ``gaap`` over ``non_gaap``, ``reported`` over
    ``constant_currency``). ``fx_basis`` mirrors this for ``"reported"``, ``"constant_currency"``,
    or ``"all"``.

    ``as_of`` drops facts captured after that instant. Facts with no capture clock stay
    in and keep ``captured_at=None``, so a caller can see the knowledge clock is unknown.
    A period may be named by any date of its quarter end; its facts carry the issuer's own.
    """
    result = FactsResult()
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        result.missing = [Missing(metric, None, "unknown_issuer") for metric in metrics]
        return result
    keys: list[str] = []
    alias_target: dict[str, str] = {}
    for metric in metrics:
        matched: list[str] = []
        for candidate in dict.fromkeys((metric, *metric_aliases(metric))):
            matched.extend(store.metric_keys(issuer_id, candidate))
        matched = list(dict.fromkeys(matched))
        if not matched:
            result.missing.append(Missing(metric, None, "unknown_metric"))
        else:
            preferred = (
                metric
                if metric in METRIC_ALIASES or metric in matched
                else canonical_metric(metric)
            )
            for k in matched:
                if k != preferred and canonical_metric(k) == canonical_metric(preferred):
                    alias_target.setdefault(k, preferred)
        keys += matched
    keys = list(dict.fromkeys(keys))
    picked, rejected = owner_decisions(store, issuer_id, as_of=as_of)
    found = store.admitted_facts(issuer_id, keys)
    have = {int(row["id"]) for row in found}
    found += [
        row
        for row in store.resolution_rows(sorted(set(picked) - have))
        if row["metric_key"] in keys
    ]
    known = [
        row
        for row in found
        if as_of is None or not row["captured_at"] or str(row["captured_at"]) <= as_of
    ]
    replaced = _superseded(known, picked, rejected)  # a correction can sit in another period
    rows = [
        row
        for row in known
        if (period_type is None or row["period_type"] == period_type)
        and (currency is None or _row_currency(row) == currency)
        and int(row["id"]) not in replaced
    ]
    ends = store.fiscal_ends(issuer_id)
    wanted = (
        {day: canonical_end(ends, day) for p in periods if (day := iso_date(p))}
        if periods
        else None
    )
    if wanted is not None:
        near = set(wanted.values())
        rows = [r for r in rows if canonical_end(ends, iso_date(r["period_end"]) or "") in near]
    resolved = resolve(rows, ticker.upper(), picked=picked, rejected=rejected, ends=ends)
    if basis in {"gaap", "non_gaap"}:
        resolved = [f for f in resolved if basis_lane(f.basis) == basis]
    if fx_basis in {"reported", "constant_currency"}:
        resolved = [f for f in resolved if f.fx_basis == fx_basis]
    if basis is None and fx_basis is None:
        primary: dict[tuple[str, str, str | None, str], ResolvedFact] = {}
        for fact in resolved:
            slot = (fact.metric_key, fact.period_end, fact.period_type, fact.dims)
            prev = primary.get(slot)
            if prev is None or (fact.override and not prev.override):
                primary[slot] = fact
        resolved = sorted(
            primary.values(),
            key=lambda f: (f.metric_key, f.period_end, f.period_type or "", f.dims),
        )
    if alias_target:
        # Prefer canonical / directly requested facts over alias duplicates for the same slot.
        by_slot: dict[tuple[str, str, str | None, str, str, str], ResolvedFact] = {}
        for fact in resolved:
            target = alias_target.get(fact.metric_key, fact.metric_key)
            slot = (
                target,
                fact.period_end,
                fact.period_type,
                fact.dims,
                basis_lane(fact.basis),
                fact.fx_basis,
            )
            prev = by_slot.get(slot)
            if prev is None or (prev.metric_key != target and fact.metric_key == target):
                by_slot[slot] = (
                    fact if fact.metric_key == target else replace(fact, metric_key=target)
                )
        resolved = sorted(
            by_slot.values(),
            key=lambda f: (
                f.metric_key,
                f.period_end,
                f.period_type or "",
                f.dims,
                0 if basis_lane(f.basis) == "gaap" else 1,
                0 if f.fx_basis == "reported" else 1,
            ),
        )
    result.facts = resolved
    if wanted is not None:
        result.facts = [fact for fact in result.facts if fact.period_end in wanted.values()]
        for metric in metrics:
            metric_keys = set[str]()
            for candidate in dict.fromkeys((metric, *metric_aliases(metric))):
                metric_keys.update(store.metric_keys(issuer_id, candidate))
            if metric in METRIC_ALIASES or metric in metric_keys:
                metric_keys.add(metric)
            for period, end in sorted(wanted.items()):
                if metric_keys and not any(
                    fact.metric_key in metric_keys and fact.period_end == end
                    for fact in result.facts
                ):
                    result.missing.append(Missing(metric, period, "no_admitted_fact"))
    return result


@dataclass(frozen=True)
class SlotState:
    """Validity of one cited fact ID as of ``as_of``: computed over ``facts.resolve``."""

    fact_id: int
    status: Literal[
        "valid", "same_value_superseded", "superseded", "rejected", "not_yet_published", "unknown"
    ]
    replacement_id: int | None = None


_ISO_MONEY_UNITS = frozenset(
    {
        "usd",
        "eur",
        "gbp",
        "jpy",
        "cny",
        "rmb",
        "twd",
        "ntd",
        "dkk",
        "sek",
        "nok",
        "chf",
        "cad",
        "aud",
        "hkd",
        "sgd",
        "inr",
        "krw",
        "brl",
        "mxn",
        "ars",
        "cop",
        "clp",
        "zar",
    }
)


def _published_day(row: sqlite3.Row) -> str:
    """Filing/publication date for ``as_of`` time-travel; empty when the document has no ``filed_at``
    so backfilled historical rows are not mistaken for post-cutoff publications."""
    filed = row["doc_filed_at"] if "doc_filed_at" in row.keys() else None  # noqa: SIM118
    raw = str(filed or "")
    return raw[:10] if len(raw) >= 10 else raw


def _comparable_value(value: float | None, unit: str | None) -> tuple[str, float | None]:
    """Normalize ``(value, unit)`` into ``(dimension, scaled_value)`` for slot agreement."""
    if value is None:
        return ("none", None)
    low = str(unit or "").strip().lower()
    if low in {"%", "percent", "pct"}:
        return ("pct", float(value))
    if low == "ratio":
        return ("pct", float(value) * 100.0)
    if low == "bps":
        return ("pct", float(value) / 100.0)
    if low == "per_share" or low.endswith(("/share", "/shares")):
        return ("per_share", float(value))
    if low in {"usd_m", "millions", "million"}:
        return ("money", float(value) * 1e6)
    if low in {"usd_b", "billions", "billion"}:
        return ("money", float(value) * 1e9)
    if low in _ISO_MONEY_UNITS:
        return ("money", float(value))
    return (low, float(value))


def _same_value(row: sqlite3.Row, win: ResolvedFact) -> bool:
    """Whether ``row`` and ``win`` represent the same value in compatible unit and currency."""
    row_ccy = _row_currency(row)
    if row_ccy and win.currency and row_ccy != win.currency:
        return False
    d1, v1 = _comparable_value(row["value"], row["unit"])
    d2, v2 = _comparable_value(win.value, win.unit)
    if d1 != d2 and d1 != "" and d2 != "":
        return False
    return _agreement([v1, v2]) == "agree"


def slot_state(
    store: KernelStore,
    fact_ids: Sequence[int],
    *,
    as_of: str | None = None,
) -> dict[int, SlotState]:
    """Batched validity check over ``facts.resolve()`` for a set of cited fact IDs.

    Returns each ID's state as of ``as_of`` (using ``doc_filed_at`` when present; active owner
    picks and rejections always apply to facts filed on or before ``as_of``):
    - ``valid``: the fact is the active resolved winner of its slot.
    - ``same_value_superseded``: a newer/higher-tier fact won the slot with an agreeing value.
    - ``superseded``: a newer/higher-tier fact won the slot with a *different* value
      (``replacement_id`` names the winner).
    - ``rejected``: the owner rejected this fact.
    - ``not_yet_published``: the fact's ``doc_filed_at`` is strictly after ``as_of``.
    - ``unknown``: ID does not exist.
    """
    unique_ids = sorted(set(fact_ids))
    if not unique_ids:
        return {}
    cited_rows = {int(r["id"]): r for r in store.resolution_rows(unique_ids)}
    out: dict[int, SlotState] = {}
    by_issuer: dict[int, list[int]] = {}
    for fid in unique_ids:
        row = cited_rows.get(fid)
        if row is None:
            out[fid] = SlotState(fid, "unknown")
        else:
            by_issuer.setdefault(int(row["issuer_id"]), []).append(fid)

    cutoff = as_of[:10] if as_of else None
    for issuer_id, fids in by_issuer.items():
        ticker = store.ticker(issuer_id)
        ends = store.fiscal_ends(issuer_id)
        # Active owner picks and rejections correct data quality; post-cutoff facts are still
        # excluded by the ``known`` doc_filed_at filter below.
        picked, rejected = owner_decisions(store, issuer_id)
        keys = sorted({str(cited_rows[fid]["metric_key"]) for fid in fids})
        found = list(store.admitted_facts(issuer_id, keys))
        have = {int(r["id"]) for r in found}
        extras = sorted((set(picked) | set(fids)) - have)
        if extras:
            found += [
                r
                for r in store.resolution_rows(extras)
                if int(r["issuer_id"]) == issuer_id
                and str(r["metric_key"]) in keys
                and (r["status"] == "admitted" or int(r["id"]) in picked)
            ]
        known = [
            r for r in found if cutoff is None or not (pub := _published_day(r)) or pub <= cutoff
        ]
        known_days = {
            int(r["id"]): day for r, day in zip(known, _period_ends(known, ends), strict=True)
        }
        resolved = resolve(known, ticker, picked=picked, rejected=rejected, ends=ends)
        winners: dict[tuple[str, str | None, str | None, str, str, str], ResolvedFact] = {
            (
                f.metric_key,
                f.period_end,
                f.period_type,
                f.dims,
                basis_lane(f.basis),
                f.fx_basis,
            ): f
            for f in resolved
        }
        for fid in fids:
            row = cited_rows[fid]
            dims = _dims(row["dims_json"])
            day = known_days.get(fid, canonical_end(ends, iso_date(row["period_end"]) or ""))
            slot = (
                str(row["metric_key"]),
                day,
                row["period_type"],
                dims,
                basis_lane(row["basis"]),
                fx_lane(row["basis"], dims),
            )
            win = winners.get(slot)
            if fid in rejected:
                out[fid] = SlotState(fid, "rejected", win.fact_id if win else None)
                continue
            if fid not in known_days:
                pub = _published_day(row)
                if cutoff is not None and pub and pub > cutoff and row["status"] == "admitted":
                    out[fid] = SlotState(fid, "not_yet_published", None)
                else:
                    out[fid] = SlotState(
                        fid, "valid" if row["status"] == "admitted" else "superseded", None
                    )
            elif win is None:
                out[fid] = SlotState(
                    fid, "valid" if row["status"] == "admitted" else "superseded", None
                )
            elif win.fact_id == fid:
                out[fid] = SlotState(fid, "valid", None)
            elif _same_value(row, win):
                out[fid] = SlotState(fid, "same_value_superseded", win.fact_id)
            else:
                out[fid] = SlotState(fid, "superseded", win.fact_id)
    return out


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
        decided = str(row["decided_at"] or "")
        if fact_id is None or (
            as_of is not None and (decided[:10] > as_of if len(as_of) == 10 else decided > as_of)
        ):
            continue
        note = f"owner {row['action']} fd:{row['id']}: {row['rationale']}"
        (picked if row["action"] == "pick" else rejected)[fact_id] = note
    return picked, rejected


def _group(row: sqlite3.Row, ends: Ends) -> tuple[object, ...]:
    return (
        row["metric_key"],
        canonical_end(ends, iso_date(row["period_end"]) or ""),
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
    live, ends = active_decisions(store, issuer_id), store.fiscal_ends(issuer_id)
    picks = [_fact_id(row) for row in live if row["action"] == "pick"]
    same_group = {
        int(row["id"])
        for row in store.facts_by_id(sorted(i for i in picks if i is not None))
        if _group(row, ends) == _group(fact, ends)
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
