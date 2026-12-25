"""``segments.*``: quarterly segment, product and area history from the issuer's own filings.

Legacy read quarterly segment figures from a vendor's segmentation feed and its 10-Q JSON
(``compute/segment_quarterly_10q.py``), derived Q4 as FY minus Q1-Q3 and read three foreign
filers' 6-K notes with an LLM. The kernel reads the filings:

- 10-Q, 10-K, 20-F, 40-F: EDGAR's XBRL instance of the filing (``acquire.sec_instances``).
  ``instance_rows`` adds one reported fact per revenue or operating-income figure on a
  business-segment, product or geographic axis (``AXES``) over 3, 6, 9 or 12 months, and
  per product or area within one segment (``{"product": ..., "segment": ...}``).
  ``dims_json`` is ``{axis kind: member label}``; ``raw_label`` keeps the concept, axis and
  member QNames; the locator keeps the context and fact ids. Any other member must mean
  "all segments" (``TOTAL_MEMBERS``) or qualify a concentration disclosure
  (``NEUTRAL_AXES``); the same figure in two contexts is kept once.
- 6-K (no XBRL): the release tables an issuer names in ``issuers.json``
  (``segment_tables``: axis, metric and a pattern for the table's section), one fact per row.
- ``derive``: a quarter given only as year-to-date (Q4 = FY - 9M, Q3 = 9M - 6M, Q2 = 6M - Q1),
  as ``release.derive_quarters``, for a member both spans list. When a member of the
  shorter span is gone from the longer one, a quarter is derived only when the longer filing
  presents its earlier years with the figures earlier filings gave (no recast).
- ``record_breaks``: when the members a filing presents for its own quarter differ from those
  of the filing before, one ``segment:break`` fact at that quarter says how. A filing that
  presents an earlier period on the new members, beside one that presented it on the old,
  supplies the mapping: rename, merge or split when the figures agree within 0.5%, else
  ``added``, ``removed`` or ``redefined``. A filing that restates the same members'
  earlier figures with the same total (``recast``: figures moved between members) is a break
  at the first quarter on its basis. A break that no longer holds is withdrawn by a
  superseding row.
- ``history``: the last quarters per axis and metric through ``facts.resolve``. A quarter
  shows the members of the latest filing that presents it; nothing missing is shown as zero.
- Owner decisions hold in all of these: a rejected figure is a gap, a quarter derived from
  one does not count, and a member with every figure rejected is no member.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Any

from kernel import facts, issuers, release
from kernel.store import KernelStore
from kernel.tables import Table

EXTRACTOR, VERSION = "kernel.segments", "1"
TOTALS_EXTRACTOR = "kernel.segments.xbrl_instance_totals"
TABLE_EXTRACTOR = "kernel.segments.release_table"
DERIVE_FORMULA, BREAK_FORMULA = "segment_quarter_from_ytd@1", "segment_break@1"
REVENUE, OPERATING, BREAK = "segment:revenue", "segment:operating_income", "segment:break"
BASIS_BREAK = "basis:break"
METRICS = (REVENUE, OPERATING)
METRIC_ROWS = [
    {"key": REVENUE, "family": "financial", "label": "segment revenue", "origin": EXTRACTOR},
    {"key": OPERATING, "family": "financial", "label": "segment operating income",
     "origin": EXTRACTOR},
    {"key": BREAK, "family": "financial", "label": "segment break", "origin": EXTRACTOR},
    {"key": BASIS_BREAK, "family": "financial", "label": "accounting or definition break",
     "origin": EXTRACTOR},
]  # fmt: skip
_ONE_OFF_MEMBER = re.compile(
    r"(?i)\b(?:matter|settlement|litigation|regulatory|fine|penalty|restructuring|ftc)\b"
)


def is_one_off_member(name: str) -> bool:
    """Whether a product-axis member names a one-off legal/regulatory item, not a product line."""
    return bool(_ONE_OFF_MEMBER.search(name))


AXES = {
    "StatementBusinessSegmentsAxis": "segment",
    "SegmentsAxis": "segment",
    "ProductOrServiceAxis": "product",
    "ProductsAndServicesAxis": "product",
    "StatementGeographicalAxis": "geography",
    "GeographicalAreasAxis": "geography",
}
AXIS_ORDER = ("segment", "product", "geography")
# Axes that qualify a concentration-of-risk disclosure; on a revenue amount they change nothing.
NEUTRAL_AXES = frozenset({"ConcentrationRiskByBenchmarkAxis", "ConcentrationRiskByTypeAxis"})
TOTAL_MEMBERS = frozenset(  # filers and taxonomies spell the same total in both numbers
    {
        "ReportableSegmentsMember",
        "ReportableSegmentMember",
        "ReportableSegmentAggregationBeforeOtherOperatingSegmentMember",
        "OperatingSegmentsMember",
        "OperatingSegmentMember",
        "ConsolidatedEntitiesMember",
    }
)
CONCEPTS = {  # per axis, the first concept with members in the filing is read
    REVENUE: (
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "Revenue",
        "RevenueFromContractsWithCustomers",
        "RevenuesNetOfInterestExpense",
    ),
    OPERATING: ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities"),
}
TOLERANCE = facts.AGREEMENT_TOLERANCE
COUNTRY = {
    "US": "United States", "BR": "Brazil", "MX": "Mexico", "AR": "Argentina", "CO": "Colombia",
    "CL": "Chile", "UY": "Uruguay", "CA": "Canada", "GB": "United Kingdom", "CN": "China",
    "JP": "Japan", "DE": "Germany", "FR": "France", "NL": "Netherlands", "IE": "Ireland",
    "DK": "Denmark", "IL": "Israel", "TW": "Taiwan", "KR": "South Korea", "IN": "India",
    "AU": "Australia", "CH": "Switzerland", "ES": "Spain", "IT": "Italy", "SG": "Singapore",
    "HK": "Hong Kong",
}  # fmt: skip
_XBRLI = "{http://www.xbrl.org/2003/instance}"
_XBRLDI = "{http://xbrl.org/2006/xbrldi}"
_SPAN_MONTHS = {"6M": 6, "9M": 9, "FY": 12}
_SPAN_OF_QUARTER = {"Q2": "6M", "Q3": "9M", "Q4": "FY"}
_QUARTER_OF_SPAN = {
    6: ("Q2", "Q1"),
    9: ("Q3", "6M"),
    12: ("Q4", "9M"),
}  # (quarter, the shorter span)
_TAG = re.compile(r"\[(?:[^]=]*:)?([^]=:]+)=(?:[^]=]*:)?([^]=:]+)\]")  # raw_label's [axis=member]
_MARKS = re.compile(r"(?<=[a-z®)])\d(?:,\d)*$|\s*\*+$|\s*\((?:\d{1,2}|[a-z]|[iv]{1,3})\)$")


def label(member: str) -> str:
    """``country:BR`` -> Brazil; ``meli:BrazilSegmentMember`` -> Brazil;
    ``nu:CountryOfMexicoMember`` -> Mexico. The QName stays in ``raw_label``."""
    prefix, _, local = member.rpartition(":")
    if prefix == "country":
        return COUNTRY.get(local, local)
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", local)
    words = words.removesuffix(" Member").removeprefix("Country Of ").strip()
    return re.sub(r" (?:Reportable |Operating )?Segments?$", "", words) or words


def _months(start: str | None, end: str) -> int | None:
    if start is None:
        return None
    days = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
    for months, (low, high) in {3: (80, 100), 6: (170, 200), 9: (260, 290), 12: (350, 380)}.items():
        if low <= days <= high:
            return months
    return None


@dataclass(frozen=True)
class Point:
    """One numeric fact of an XBRL instance."""

    concept: str  # us-gaap:Revenues
    start: str | None
    end: str
    members: tuple[tuple[str, str], ...]  # (axis QName, member QName)
    unit: str | None  # ISO currency code, else the measure
    value: float
    raw: str
    context: str
    fact: str | None


def _prefix(uri: str) -> str | None:
    if "fasb.org/us-gaap" in uri:
        return "us-gaap"
    if "xbrl.ifrs.org" in uri:
        return "ifrs-full"
    return None


def instance(content: bytes, concepts: frozenset[str] | None = None) -> list[Point]:
    """Numeric us-gaap and ifrs-full facts of an XBRL instance (pure). ``concepts`` limits
    them by local name. Contexts with a typed member are left out."""
    from kernel import safe_xml

    root = safe_xml.fromstring(content)
    contexts: dict[str, tuple[str | None, str, tuple[tuple[str, str], ...]]] = {}
    for ctx in root.iter(f"{_XBRLI}context"):
        if next(ctx.iter(f"{_XBRLDI}typedMember"), None) is not None:
            continue
        start = ctx.findtext(f"{_XBRLI}period/{_XBRLI}startDate")
        end = ctx.findtext(f"{_XBRLI}period/{_XBRLI}endDate") or ctx.findtext(
            f"{_XBRLI}period/{_XBRLI}instant"
        )
        if end is None:
            continue
        members = tuple(
            (str(m.get("dimension", "")), (m.text or "").strip())
            for m in ctx.iter(f"{_XBRLDI}explicitMember")
        )
        contexts[str(ctx.get("id"))] = (start.strip() if start else None, end.strip(), members)
    units: dict[str, str] = {}
    for unit in root.iter(f"{_XBRLI}unit"):
        div = unit.find(f"{_XBRLI}divide")
        if div is not None:
            num = [
                (m.text or "").strip()
                for m in div.findall(f"{_XBRLI}unitNumerator/{_XBRLI}measure")
            ]
            den = [
                (m.text or "").strip()
                for m in div.findall(f"{_XBRLI}unitDenominator/{_XBRLI}measure")
            ]
            if len(num) == 1 and len(den) == 1:
                units[str(unit.get("id"))] = (
                    f"{num[0].removeprefix('iso4217:')}/{den[0].removeprefix('xbrli:')}"
                )
            continue
        measures = [(m.text or "").strip() for m in unit.iter(f"{_XBRLI}measure")]
        if len(measures) == 1:
            units[str(unit.get("id"))] = measures[0].removeprefix("iso4217:").removeprefix("xbrli:")
    out: list[Point] = []
    for node in root:
        ref = node.get("contextRef")
        found = contexts.get(ref) if ref else None
        uri, _, local = str(node.tag).removeprefix("{").partition("}")
        prefix = _prefix(uri)
        if found is None or prefix is None or (concepts is not None and local not in concepts):
            continue
        raw = (node.text or "").strip()
        try:
            value = float(raw)
        except ValueError:
            continue
        start, end, members = found
        out.append(
            Point(
                f"{prefix}:{local}",
                start,
                end,
                members,
                units.get(str(node.get("unitRef"))),
                value,
                raw,
                str(ref),
                node.get("id"),
            )
        )
    return out


def _axis_member(point: Point) -> tuple[str, str, str | None] | None:
    """(axis kind, member QName, business segment QName) for a figure on one read axis, or
    on a product or geographic axis within one business segment. Any further member must
    mean "all segments"."""
    read: list[tuple[str, str]] = []
    for dimension, member in point.members:
        local = member.rpartition(":")[2]
        if local in TOTAL_MEMBERS or dimension.rpartition(":")[2] in NEUTRAL_AXES:
            continue
        if dimension.rpartition(":")[2] not in AXES:
            return None
        read.append((AXES[dimension.rpartition(":")[2]], member))
    if len(read) == 1:
        return read[0][0], read[0][1], None
    kinds = sorted(kind for kind, _ in read)
    if len(read) == 2 and kinds in (["product", "segment"], ["geography", "segment"]):
        inner = next(r for r in read if r[0] != "segment")
        return inner[0], inner[1], next(m for k, m in read if k == "segment")
    return None


def instance_rows(
    content: bytes,
    *,
    issuer_id: int,
    document_id: int,
    fye_month: int,
    captured_at: str,
    accession: str | None = None,
) -> list[dict[str, Any]]:
    """Segment, product and area facts of one XBRL instance (pure)."""
    wanted = frozenset(c for names in CONCEPTS.values() for c in names)
    points = sorted(instance(content, wanted), key=lambda p: len(p.members))
    chosen: dict[tuple[str, str], str] = {}  # (metric, axis kind) -> the concept read
    for metric, names in CONCEPTS.items():
        for name in names:
            for point in points:
                read = _axis_member(point)
                if read and point.concept.endswith(f":{name}"):
                    chosen.setdefault((metric, read[0]), point.concept)
    first: dict[tuple[str, str, str, str | None, str, str], float] = {}
    rows: list[dict[str, Any]] = []
    for point in points:  # one-axis figures first
        read = _axis_member(point)
        if read is None or point.unit is None or not re.fullmatch(r"[A-Z]{3}", point.unit):
            continue
        axis, member, within = read
        metric = next((m for (m, a), c in chosen.items() if a == axis and c == point.concept), None)
        months = _months(point.start, point.end)
        kind = release.period_type(months, point.end, fye_month) if months else None
        if metric is None or kind is None:
            continue
        inside = label(within) if within else None
        key = (metric, axis, label(member), inside, point.end, kind)
        held = first.get(key)
        alone = first.get((*key[:3], None, *key[4:])) if inside else None
        same = [v for v in (held, alone) if v is not None]
        if any(abs(v - point.value) <= 1e-9 * max(1.0, abs(point.value)) for v in same):
            continue  # the same figure in another context
        first.setdefault(key, point.value)
        member_label = label(member)
        dims: dict[str, Any] = {axis: member_label, **({"segment": inside} if inside else {})}
        if axis == "product" and is_one_off_member(member_label):
            dims["one_off"] = True
        raw_label = point.concept + "".join(f" [{d}={m}]" for d, m in point.members)
        rows.append(
            {
                "issuer_id": issuer_id,
                "metric_key": metric,
                "period_start": point.start,
                "period_end": point.end,
                "period_type": kind,
                "dims_json": json.dumps(dims),
                "value": point.value,
                "unit": point.unit,
                "currency": point.unit,
                "scale": "1",
                "basis": "IFRS" if point.concept.startswith("ifrs") else "GAAP",
                "scope": axis,
                "raw_label": raw_label,
                "raw_value_text": point.raw,
                "kind": "reported",
                "document_id": document_id,
                "locator_json": json.dumps(
                    {"context": point.context, "fact": point.fact, "accession": accession},
                    sort_keys=True,
                ),
                "extractor": EXTRACTOR,
                "extractor_version": VERSION,
                "captured_at": captured_at,
                "status": "admitted" if held is None else "candidate",
                "reason_code": None if held is None else "conflicting_context_in_document",
            }
        )
    return rows


# ------------------------------------------------------------------ 6-K release tables


def table_rows(
    tables: Sequence[Table],
    passage_ids: Sequence[int],
    *,
    ticker: str,
    issuer_id: int,
    document_id: int,
    captured_at: str,
    fye_month: int,
) -> list[dict[str, Any]]:
    """Facts from the release tables ``issuers.json`` names for the issuer (pure): every
    money row of a table whose section or context matches, one member per row label."""
    specs = issuers.segment_tables(ticker)
    if not specs:
        return []
    rows: list[dict[str, Any]] = []
    first: dict[tuple[str, str, str, str, str], float] = {}
    for table, passage_id, scale in zip(
        tables, passage_ids, release.table_scales(tables), strict=True
    ):
        currency = table.currency or issuers.currency(ticker)
        currency = release.CURRENCIES.get(currency, currency)
        for spec in specs:
            for _, _, cells in table.rows:
                for cell in cells:
                    where = f"{table.context} {cell.section}"
                    if not re.search(spec["section"], where, re.IGNORECASE | re.DOTALL):
                        continue
                    if cell.percent or cell.change or cell.forecast or cell.instant:
                        continue
                    if cell.period_end is None or cell.months is None or scale is None:
                        continue
                    member = release.normalize(cell.label)
                    skip = spec.get("skip")
                    if not member or (skip and re.search(skip, member, re.IGNORECASE)):
                        continue
                    kind = release.period_type(cell.months, cell.period_end, fye_month)
                    if kind is None:
                        continue
                    factor = cell.scale if cell.scale != 1.0 else scale
                    value = cell.value * factor
                    metric = OPERATING if spec.get("metric") == "operating_income" else REVENUE
                    name = _MARKS.sub("", cell.label.strip()).lstrip("-\u2013 ").strip()
                    key = (metric, spec["axis"], member, cell.period_end, kind)
                    held = first.get(key)
                    if held is not None and abs(held - value) <= 1e-9 * max(1.0, abs(value)):
                        continue
                    first.setdefault(key, value)
                    rows.append(
                        {
                            "issuer_id": issuer_id,
                            "metric_key": metric,
                            "period_start": None,
                            "period_end": cell.period_end,
                            "period_type": kind,
                            "dims_json": json.dumps({spec["axis"]: name}),
                            "value": value,
                            "unit": currency,
                            "currency": currency,
                            "scale": f"{factor:g}",
                            "basis": spec.get("basis"),
                            "scope": spec["axis"],
                            "raw_label": f"{cell.section} > {cell.label}"
                            if cell.section
                            else cell.label,
                            "raw_value_text": cell.raw,
                            "kind": "reported",
                            "document_id": document_id,
                            "passage_id": passage_id,
                            "locator_json": json.dumps(
                                {
                                    "table": table.index,
                                    "source": table.source,
                                    "row": cell.row,
                                    "col": cell.col,
                                    "header": cell.header,
                                },
                                sort_keys=True,
                            ),
                            "extractor": TABLE_EXTRACTOR,
                            "extractor_version": VERSION,
                            "captured_at": captured_at,
                            "status": "admitted" if held is None else "candidate",
                            "reason_code": None if held is None else "conflicting_row_in_document",
                        }
                    )
    return rows


# ------------------------------------------------------------------ quarters and breaks


@dataclass
class _Series:
    """Admitted segment facts of one issuer, with each filing's presentation."""

    rows: list[Any]
    resolved: dict[tuple[str, str, str, str], facts.ResolvedFact]  # (metric, dims, end, type)
    # key -> doc -> label -> row, or None for a figure the owner rejected
    shown: dict[tuple[str, str, str, str], dict[int, dict[str, Any]]]
    filed: dict[int, str]  # document id -> filed or fetched time
    dims: dict[tuple[str, str], str] = field(default_factory=dict[tuple[str, str], str])
    ends: dict[tuple[str, str, str], list[str]] = field(
        default_factory=dict[tuple[str, str, str], list[str]]
    )  # (metric, dims, type) -> period ends


def _norm(dims: object) -> str:
    return json.dumps(json.loads(str(dims or "{}")), sort_keys=True)


def _dim(dims: str) -> tuple[str, str]:
    """(axis kind, member label); a product or area within a segment is ``X · segment``."""
    loaded: dict[str, Any] = json.loads(dims)
    loaded.pop("one_off", None)
    within = loaded.pop("segment") if len(loaded) > 1 else None
    kind, name = next(iter(loaded.items()))
    return str(kind), f"{name} · {within}" if within else str(name)


def _slot(row: Any) -> tuple[object, ...]:
    dims = _norm(row["dims_json"])
    return row["document_id"], row["metric_key"], row["period_end"], row["period_type"], dims


def _total_name(row: Any) -> str | None:
    """The segment a stored figure names for what ``TOTAL_MEMBERS`` now reads as the total."""
    tags = _TAG.findall(str(row["raw_label"] or ""))
    if any(AXES.get(axis) == "segment" and member in TOTAL_MEMBERS for axis, member in tags):
        return json.loads(str(row["dims_json"] or "{}")).get("segment")
    return None


def _without_totals(found: Sequence[Any], picked: Collection[int]) -> list[Any]:
    """Stored rows as ``instance_rows`` reads them now: rows kept before a total member was
    known name it as a segment. The total is no row; a product within it is the product, and
    gives way to the product's own figure in the same filing unless the owner picked it."""
    totals = {_total_name(row) for row in found} - {None}
    own = {_slot(row) for row in found if row["kind"] == "reported"}
    out: list[Any] = []
    for row in found:
        dims: dict[str, str] = json.loads(str(row["dims_json"] or "{}"))
        derived = row["kind"] == "derived"  # it has no QName, only the label of its inputs
        if dims.get("segment") in totals and (derived or _total_name(row)):
            del dims["segment"]
            if not dims:
                continue
            row = {**dict(row), "dims_json": json.dumps(dims)}
            if not derived and int(row["id"]) not in picked and _slot(row) in own:
                continue
        out.append(row)
    return out


def _series(store: KernelStore, issuer_id: int) -> _Series:
    picked, rejected = facts.owner_decisions(store, issuer_id)
    calendar = store.fiscal_ends(issuer_id)
    found = store.admitted_facts(issuer_id, list(METRICS))
    have = {int(r["id"]) for r in found}
    found += [  # a pick can be a fact the extractor left out
        r for r in store.resolution_rows(sorted(set(picked) - have)) if r["metric_key"] in METRICS
    ]
    rows = _without_totals(found, picked)
    for row in rows:
        if row["formula_id"] == DERIVE_FORMULA and int(row["id"]) not in picked:
            inputs = {int(i["fact_id"]) for i in json.loads(row["inputs_json"] or "[]")}
            if inputs & rejected.keys():
                rejected.setdefault(int(row["id"]), "derived from a rejected figure")
    resolved = {
        (f.metric_key, f.dims, f.period_end, f.period_type or ""): f
        for f in facts.resolve(
            rows, store.ticker(issuer_id), picked=picked, rejected=rejected, ends=calendar
        )
    }
    live = {(metric, *_dim(dims)) for metric, dims, _, _ in resolved}
    shown: dict[tuple[str, str, str, str], dict[int, dict[str, Any]]] = {}
    filed: dict[int, str] = {}
    for row in rows:
        if row["kind"] != "reported" or row["document_id"] is None:
            continue
        axis, name = _dim(str(row["dims_json"]))
        if (row["metric_key"], axis, name) not in live:
            continue
        doc = int(row["document_id"])
        filed[doc] = str(row["doc_filed_at"] or row["doc_fetched_at"] or "")
        end = facts.canonical_end(calendar, str(row["period_end"])[:10])
        key = (str(row["metric_key"]), axis, end, str(row["period_type"]))
        names = shown.setdefault(key, {}).setdefault(doc, {})
        if int(row["id"]) in rejected:
            names.setdefault(name, None)
        else:
            names[name] = row
    named = {_dim(f.dims): f.dims for f in resolved.values()}
    ends: dict[tuple[str, str, str], list[str]] = {}
    for metric, dims, end, kind in resolved:
        ends.setdefault((metric, dims, kind), []).append(end)
    return _Series(rows, resolved, shown, filed, named, ends)


def _latest(series: _Series, key: tuple[str, str, str, str]) -> tuple[int, dict[str, Any]] | None:
    docs = series.shown.get(key)
    if not docs:
        return None
    doc = max(docs, key=lambda d: (series.filed.get(d, ""), d))
    return doc, docs[doc]


def _same_basis(
    series: _Series, metric: str, axis: str, doc: int, kind: str, end: str, members: set[str]
) -> bool:
    """Whether filing ``doc`` presents its other ``kind`` periods with the figures earlier
    filings gave ``members`` (no recast). No such comparison is not evidence of one basis."""
    seen: list[bool] = []
    for (m, a, other_end, k), docs in series.shown.items():
        if (m, a, k) != (metric, axis, kind) or other_end == end or doc not in docs:
            continue
        mine = docs[doc]
        for other, names in docs.items():
            if other != doc and series.filed[other] < series.filed[doc]:
                seen += [
                    _near(float(mine[n]["value"]), float(names[n]["value"]))
                    for n in members
                    if mine.get(n) is not None and names.get(n) is not None
                ]
    return bool(seen) and all(seen)


def _spans(
    series: _Series, metric: str, dims: str, end: str, kind: str
) -> tuple[facts.ResolvedFact, str] | str:
    """The shorter span (and its end) that the ``kind`` span ending ``end`` derives a quarter
    from, or why the two are not on one basis. The facts may change after a derivation, so
    ``history`` asks again."""
    later = series.resolved.get((metric, dims, end, kind))
    if later is None or later.kind != "reported":
        return "no reported year-to-date figure"
    shorter = _QUARTER_OF_SPAN[_SPAN_MONTHS[kind]][1]
    # 52/53-week years end on a weekday, so the shorter span ends near the month end
    back = facts.nearest_end(
        series.ends.get((metric, dims, shorter), []), facts.months_back(end, 3)
    )
    earlier = series.resolved.get((metric, dims, back or "", shorter))
    if back is None or earlier is None or earlier.kind != "reported":
        return "no reported shorter span"
    axis, _ = _dim(dims)
    late = _latest(series, (metric, axis, end, kind))
    early = _latest(series, (metric, axis, back, shorter))
    if late is None or early is None:
        return "no presentation"
    if series.filed[early[0]] > series.filed[late[0]] and earlier.agreement == "conflict":
        return "the shorter span was recast after the year"
    kept = set(late[1]) & set(early[1])
    if set(early[1]) - set(late[1]) and not _same_basis(
        series, metric, axis, late[0], kind, end, kept
    ):
        return "a member left and the basis is unconfirmed"  # its figures may sit in others
    return earlier, back


def derive(store: KernelStore, issuer_id: int) -> int:
    """Quarters the filings give only as year-to-date. Returns the number of rows written."""
    series = _series(store, issuer_id)
    done = {
        (str(r["metric_key"]), _norm(r["dims_json"]), str(r["inputs_json"]))
        for r in series.rows
        if r["formula_id"] == DERIVE_FORMULA
    }
    out: list[dict[str, Any]] = []
    for (metric, dims, end, kind), later in sorted(series.resolved.items()):
        months = _SPAN_MONTHS.get(kind)
        if months is None or later.kind != "reported":
            continue
        quarter, shorter = _QUARTER_OF_SPAN[months]
        reported = series.resolved.get((metric, dims, end, quarter))
        if reported is not None and reported.kind == "reported":
            continue
        spans = _spans(series, metric, dims, end, kind)
        if isinstance(spans, str):
            continue
        earlier, back = spans
        inputs = json.dumps([{"fact_id": later.fact_id}, {"fact_id": earlier.fact_id}])
        if (metric, dims, inputs) in done:
            continue
        done.add((metric, dims, inputs))
        out.append(
            {
                "issuer_id": issuer_id,
                "metric_key": metric,
                "period_start": (dt.date.fromisoformat(back) + dt.timedelta(days=1)).isoformat(),
                "period_end": end,
                "period_type": quarter,
                "dims_json": dims,
                "value": float(later.value or 0) - float(earlier.value or 0),
                "unit": later.unit,
                "currency": later.currency,
                "scale": later.scale,
                "basis": later.basis,
                "scope": later.scope,
                "raw_label": f"{kind} - {shorter}",
                "raw_value_text": f"{later.value} - {earlier.value}",
                "kind": "derived",
                "formula_id": DERIVE_FORMULA,
                "inputs_json": inputs,
                "document_id": later.document_id,
                "locator_json": later.locator,
                "extractor": DERIVE_FORMULA,
                "extractor_version": VERSION,
                "captured_at": max(str(later.captured_at), str(earlier.captured_at)),
                "status": "admitted",
                "reason_code": None,
            }
        )
    if out:
        store.insert_rows("facts", out)
    return len(out)


def _quarter_sets(series: _Series, metric: str, axis: str) -> dict[str, tuple[str, set[str]]]:
    """Quarter end -> (type, members) as the latest filing presents it; a quarter no filing
    presents shows the members with a derived figure."""
    out: dict[str, tuple[str, set[str]]] = {}
    for (m, a, end, kind), _ in series.shown.items():
        if m == metric and a == axis and kind.startswith("Q"):
            latest = _latest(series, (m, a, end, kind))
            if latest:
                out[end] = (kind, set(latest[1]))
    made: dict[str, tuple[str, set[str]]] = {}
    for (m, dims, end, kind), fact in series.resolved.items():
        a, name = _dim(dims)
        if m == metric and a == axis and kind.startswith("Q") and fact.kind == "derived":
            made.setdefault(end, (kind, set()))[1].add(name)
    return {**made, **out}


def _near(x: float, y: float) -> bool:
    return abs(x - y) <= TOLERANCE * max(abs(x), abs(y), 1e-12)


def _mapping(
    series: _Series, metric: str, axis: str, before: set[str], after: set[str]
) -> dict[str, Any]:
    """How ``before`` became ``after``: a later filing that presents an earlier period with
    the new members, beside an earlier filing that presented it with the old ones."""
    gone, came = sorted(before - after), sorted(after - before)
    plain = "added" if not gone else "removed" if not came else "redefined"
    for (m, a, _, _), docs in sorted(series.shown.items(), key=lambda kv: kv[0][2], reverse=True):
        if m != metric or a != axis:
            continue
        old = [d for d, names in docs.items() if set(names) == before]
        new = [d for d, names in docs.items() if set(names) == after]
        pairs = [
            (o, n)
            for o in old
            for n in new
            if series.filed[n] > series.filed[o]
            and None not in [*(docs[o][k] for k in gone), *(docs[n][k] for k in came)]
        ]
        if not pairs:
            continue
        o, n = pairs[0]
        was = {k: float(docs[o][k]["value"]) for k in gone}
        now = {k: float(docs[n][k]["value"]) for k in came}
        inputs = [int(docs[o][k]["id"]) for k in gone] + [int(docs[n][k]["id"]) for k in came]
        same = {g: [c for c in came if _near(was[g], now[c])] for g in gone}
        renamed = [same[g][0] for g in gone if len(same[g]) == 1]
        if gone and len(gone) == len(came) == len(set(renamed)) == len(renamed):
            return {
                "kind": "rename",
                "before": gone,
                "after": renamed,
                "inputs": inputs,
            }  # after[i] was before[i]
        kind = plain
        if len(came) == 1 and len(gone) > 1 and _near(sum(was.values()), now[came[0]]):
            kind = "merge"
        elif len(gone) == 1 and len(came) > 1 and _near(was[gone[0]], sum(now.values())):
            kind = "split"
        return {"kind": kind, "before": gone, "after": came, "inputs": inputs}
    return {"kind": plain, "before": gone, "after": came, "inputs": []}


def _filing_sets(series: _Series, metric: str, axis: str) -> list[tuple[str, str, set[str]]]:
    """(quarter end, type, members) of each filing's own latest quarter, in filing order.
    Comparatives that a filing recasts onto its new basis are not a separate change. One-off
    legal/regulatory items on a product axis never trigger a segment break."""
    own: dict[int, tuple[str, str, set[str]]] = {}
    for (m, a, end, kind), docs in series.shown.items():
        if m != metric or a != axis or not kind.startswith("Q"):
            continue
        for doc, names in docs.items():
            clean = {
                n
                for n, row in names.items()
                if not (
                    a == "product"
                    and (
                        is_one_off_member(n)
                        or (
                            row is not None
                            and json.loads(str(row["dims_json"] or "{}")).get("one_off")
                        )
                    )
                )
            }
            if doc not in own or end > own[doc][0]:
                own[doc] = (end, kind, clean)
    return [own[d] for d in sorted(own, key=lambda d: (series.filed[d], d))]


def breaks_now(series: _Series) -> dict[tuple[str, str, str], dict[str, Any]]:
    """(period end, type, dims) -> break, for every filing whose members differ from the
    filing before it."""
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    axes = {(m, _dim(d)[0]) for (m, d, _, _) in series.resolved}
    for metric, axis in sorted(axes):
        dims = json.dumps({"axis": axis, "metric": metric}, sort_keys=True)
        filings = _filing_sets(series, metric, axis)
        for (_, _, before), (end, kind, after) in itertools.pairwise(filings):
            if before != after:
                out[(end, kind, dims)] = _mapping(series, metric, axis, before, after)
        recast = _recast(series, metric, axis)
        if recast is not None:
            out.setdefault((recast[0], recast[1], dims), recast[2])
    return out


def _recast(series: _Series, metric: str, axis: str) -> tuple[str, str, dict[str, Any]] | None:
    """The latest filing that restates an earlier filing's figures for the same members
    with the same total (figures moved between members), and the first quarter on its
    basis, when older quarters stay on the earlier one."""
    best: tuple[str, int, str, dict[str, Any]] | None = None
    for (m, a, end, _), docs in series.shown.items():
        if m != metric or a != axis or len(docs) < 2:
            continue
        new = max(docs, key=lambda d: (series.filed[d], d))
        for old in docs:
            if old == new or set(docs[old]) != set(docs[new]):
                continue
            if None in [*docs[old].values(), *docs[new].values()]:
                continue  # with a rejected figure there is no total to compare
            was = {k: float(r["value"]) for k, r in docs[old].items()}
            now = {k: float(r["value"]) for k, r in docs[new].items()}
            moved = sorted(k for k in now if not _near(was[k], now[k]))
            if not moved or not _near(sum(was.values()), sum(now.values())):
                continue
            inputs = [int(docs[d][k]["id"]) for k in moved for d in (old, new)]
            found = {"kind": "recast", "before": moved, "after": moved, "period": end,
                     "inputs": inputs}  # fmt: skip
            if best is None or (series.filed[new], new) > best[:2]:
                best = (series.filed[new], new, end, found)
    if best is None:
        return None
    quarters = {
        end: (kind, _latest(series, (metric, axis, end, kind)))
        for (m, a, end, kind) in series.shown
        if m == metric and a == axis and kind.startswith("Q")
    }
    newer = sorted(e for e, (_, got) in quarters.items() if got and series.filed[got[0]] >= best[0])
    if not newer or not any(e < newer[0] for e in quarters):
        return None
    return newer[0], quarters[newer[0]][0], best[3]


def record_breaks(store: KernelStore, issuer_id: int) -> int:
    """Store the breaks that hold now; withdraw stored ones that no longer hold. A break the
    owner picked stays, and one the owner rejected is not stored again."""
    series = _series(store, issuer_id)
    now = breaks_now(series)
    stored = {
        (f.period_end, f.period_type or "", f.dims): f
        for f in facts.get(store, store.ticker(issuer_id), [BREAK]).facts
    }
    _, rejected = facts.owner_decisions(store, issuer_id)
    calendar = store.fiscal_ends(issuer_id)
    refused = {
        (
            facts.canonical_end(calendar, str(r["period_end"])[:10]),
            str(r["period_type"] or ""),
            _norm(r["dims_json"]),
            str(r["text_value"]),
        )
        for r in store.admitted_facts(issuer_id, [BREAK])
        if int(r["id"]) in rejected
    }
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    out: list[dict[str, Any]] = []
    for key in sorted(set(now) | set(stored)):
        held = stored.get(key)
        found = now.get(key)
        body = None if found is None else {k: v for k, v in found.items() if k != "inputs"}
        text = json.dumps(body or {"kind": "withdrawn"}, sort_keys=True)
        if held is not None and (held.text_value == text or held.override):
            continue
        if (*key, text) in refused:
            continue
        out.append(
            {
                "issuer_id": issuer_id,
                "metric_key": BREAK,
                "period_end": key[0],
                "period_type": key[1],
                "dims_json": key[2],
                "text_value": text,
                "scope": json.loads(key[2])["axis"],
                "raw_label": "members presented changed",
                "kind": "derived",
                "formula_id": BREAK_FORMULA,
                "inputs_json": json.dumps(found["inputs"] if found else []),
                "extractor": BREAK_FORMULA,
                "extractor_version": VERSION,
                "captured_at": stamp,
                "status": "admitted",
                "supersedes_id": held.fact_id if held else None,
            }
        )
    if out:
        store.insert_rows("facts", out)
    return len(out)


# ------------------------------------------------------------------ reading


@dataclass(frozen=True)
class Cell:
    value: float | None
    cite: str | None = None
    note: str | None = None  # derived | restated | as <old member> | why it is unavailable


@dataclass
class History:
    axis: str
    metric: str
    currency: str | None
    periods: list[tuple[str, str]]  # (period end, type), oldest first
    rows: list[tuple[str, list[Cell]]] = field(default_factory=list[tuple[str, list[Cell]]])
    breaks: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])


def history(store: KernelStore, ticker: str, quarters: int = 8) -> list[History]:
    """The last ``quarters`` quarters per axis and metric (segment axis first)."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    series = _series(store, issuer_id)
    stored = [
        f
        for f in facts.get(store, ticker, [BREAK]).facts
        if f.text_value and json.loads(f.text_value).get("kind") != "withdrawn"
    ]
    out: list[History] = []
    pairs = {(m, _dim(d)[0]) for (m, d, _, k) in series.resolved if k.startswith("Q")}
    for metric, axis in sorted(pairs, key=lambda p: (AXIS_ORDER.index(p[1]), METRICS.index(p[0]))):
        sets = _quarter_sets(series, metric, axis)
        ends = sorted(sets)[-quarters:]
        if not ends:
            continue
        shown_breaks = {
            f.period_end: {**json.loads(f.text_value or "{}"), "cite": f.cite}
            for f in stored
            if json.loads(f.dims) == {"axis": axis, "metric": metric} and f.period_end in ends
        }
        renamed: dict[str, tuple[str, str]] = {}  # new member -> (old member, break end)
        for end, found in shown_breaks.items():
            if found.get("kind") == "rename":
                for old, new in zip(found["before"], found["after"], strict=True):
                    renamed[new] = (old, end)
        members = sorted({name for e in ends for name in sets[e][1]})
        members = [m for m in members if m not in {old for old, _ in renamed.values()}]
        winners = {f.fact_id for f in series.resolved.values()}
        table = History(axis, metric, None, [(e, sets[e][0]) for e in ends], breaks=shown_breaks)
        for name in members:
            cells: list[Cell] = []
            for end in ends:
                kind, present = sets[end]
                use, note = name, None
                if name not in present and name in renamed and end < renamed[name][1]:
                    use, note = renamed[name][0], f"as {renamed[name][0]}"
                fact = series.resolved.get((metric, series.dims.get((axis, use), ""), end, kind))
                if fact is None:
                    why = "rejected by the owner" if use in present else "not presented"
                    cells.append(Cell(None, note=why))
                    continue
                if use not in present:
                    note = "earlier basis"  # the latest filing recast this quarter without it
                if fact.kind == "derived":
                    ids = [int(i["fact_id"]) for i in json.loads(fact.inputs or "[]")]
                    spans = _spans(series, metric, fact.dims, end, _SPAN_OF_QUARTER[kind])
                    if isinstance(spans, str) or not set(ids) <= winners:
                        why = spans if isinstance(spans, str) else "inputs restated since derived"
                        cells.append(Cell(None, fact.cite, why))
                        continue
                    note = note or "derived"
                elif fact.agreement == "conflict":
                    note = note or "restated"
                table.currency = table.currency or fact.currency
                cells.append(Cell(fact.value, fact.cite, note))
            table.rows.append((name, cells))
        latest = len(ends) - 1
        table.rows.sort(key=lambda r: -(r[1][latest].value or float("-inf")))
        out.append(table)
    return out


def active_breaks(
    store: KernelStore, ticker: str, *, metric: str | None = None
) -> list[dict[str, Any]]:
    """Admitted ``segment:break`` and ``basis:break`` records for ``ticker`` (honoring owner
    rejects, excluding withdrawn rows), optionally filtered to a target ``metric``."""
    out: list[dict[str, Any]] = []
    for fact in facts.get(store, ticker, [BREAK, BASIS_BREAK]).facts:
        dims: dict[str, Any] = json.loads(fact.dims or "{}")
        target_metric = str(dims.get("metric") or "")
        if metric is not None and target_metric and target_metric != metric:
            continue
        if fact.metric_key == BREAK:
            body: dict[str, Any] = json.loads(fact.text_value or "{}")
            if body.get("kind") == "withdrawn":
                continue
            summary = f"{body.get('kind', 'break')} on {dims.get('axis', 'segment')}"
            if body.get("before") or body.get("after"):
                summary += (
                    f" ({', '.join(body.get('before', []))} -> {', '.join(body.get('after', []))})"
                )
            out.append(
                {
                    "type": BREAK,
                    "metric": target_metric or REVENUE,
                    "period_end": fact.period_end,
                    "period_type": fact.period_type,
                    "kind": str(body.get("kind") or "break"),
                    "summary": summary,
                    "cite": fact.cite,
                }
            )
        else:
            out.append(
                {
                    "type": BASIS_BREAK,
                    "metric": target_metric or "fin:revenue",
                    "period_end": str(dims.get("first_period") or fact.period_end),
                    "period_type": fact.period_type,
                    "kind": str(dims.get("kind") or "accounting_basis"),
                    "summary": str(fact.text_value or ""),
                    "passage_id": dims.get("passage_id"),
                    "cite": fact.cite,
                }
            )
    return out


def one_off_revenue(
    store: KernelStore, ticker: str, period_end: str, period_type: str | None = None
) -> list[tuple[str, float, str]]:
    """Admitted one-off product-axis revenue items for ``ticker`` in one quarter:
    ``(member_name, value, cite)``. When ``period_type`` is omitted, identical
    ``(member, value)`` rows across overlapping spans are deduplicated, preferring
    quarterly spans (``Q1``-``Q4``) over ``6M``/``9M``/``FY``."""
    found: list[tuple[str, float, str]] = []
    seen: dict[tuple[str, float], tuple[int, bool]] = {}
    for fact in facts.get(store, ticker, [REVENUE], periods=[period_end]).facts:
        if period_type and fact.period_type and fact.period_type != period_type:
            continue
        if fact.value is None:
            continue
        dims: dict[str, Any] = json.loads(fact.dims or "{}")
        member = str(dims.get("product") or "")
        if not (member and (dims.get("one_off") or is_one_off_member(member))):
            continue
        val = float(fact.value)
        if period_type is not None:
            found.append((member, val, fact.cite))
            continue
        key = (member, round(val, 2))
        is_q = str(fact.period_type or "") in {"Q1", "Q2", "Q3", "Q4"}
        if key not in seen:
            seen[key] = (len(found), is_q)
            found.append((member, val, fact.cite))
        elif is_q and not seen[key][1]:
            idx = seen[key][0]
            seen[key] = (idx, True)
            found[idx] = (member, val, fact.cite)
    return found


def breaks_overlapping(
    store: KernelStore,
    ticker: str,
    *,
    metrics: Collection[str] | None = None,
    start: str | None = None,
    end: str | None = None,
) -> list[dict[str, Any]]:
    """Admitted ``segment:break`` and ``basis:break`` records overlapping ``(start, end]``
    (or ``<= end`` when ``start`` is omitted), optionally filtered to ``metrics``."""
    metric_set = set(metrics) if metrics is not None else None
    hits: list[dict[str, Any]] = []
    for item in active_breaks(store, ticker):
        b_end = str(item.get("period_end") or "")[:10]
        if not b_end:
            continue
        if start is not None and b_end <= start[:10]:
            continue
        if end is not None and b_end > end[:10]:
            continue
        if metric_set is not None:
            b_metric = str(item.get("metric") or "")
            if (
                b_metric
                and b_metric not in metric_set
                and not (
                    item["type"] == BREAK and b_metric == REVENUE and "fin:revenue" in metric_set
                )
            ):
                continue
        hits.append(item)
    return hits


def format_break_warning(breaks: Sequence[dict[str, Any]]) -> str:
    """Compact deterministic warning string for overlapping breaks."""
    parts: list[str] = []
    for item in breaks:
        label_prefix = "basis break" if item.get("type") == BASIS_BREAK else "segment break"
        period = str(item.get("period_end") or "")[:10]
        summary = str(item.get("summary") or item.get("kind") or "break").strip()
        cite = str(item.get("cite") or "")
        part = f"{label_prefix} ({period}): {summary}"
        if cite:
            part += f" {cite}"
        parts.append(part)
    return "; ".join(parts)


def company_total_rows(
    content: bytes,
    *,
    issuer_id: int,
    document_id: int,
    fye_month: int,
    captured_at: str,
    accession: str | None = None,
) -> list[dict[str, Any]]:
    """M-59: undimensioned entity-total facts from one XBRL instance XML mapped through
    ``xbrl_ladders.json``, used as a fallback only for periods/metrics missing from SEC
    ``companyfacts``."""
    from kernel import extract

    ladders = extract.ladders()
    wanted = frozenset(tag for lad in ladders for _, tag in lad["rungs"])
    plain = [p for p in instance(content, wanted) if not p.members]
    if not plain:
        return []
    by_concept: dict[str, list[Point]] = {}
    for pt in plain:
        by_concept.setdefault(pt.concept, []).append(pt)
    rows: list[dict[str, Any]] = []
    for lad in ladders:
        metric = f"fin:{lad['line_item']}"
        kind_unit = lad["kind"]
        sign = float(lad["sign"])
        magnitude = bool(lad.get("magnitude"))
        claimed: set[tuple[str, str]] = set()
        for taxonomy, tag in lad["rungs"]:
            pts = by_concept.get(f"{taxonomy}:{tag}")
            if not pts:
                continue
            basis = {"us-gaap": "GAAP", "ifrs-full": "IFRS"}.get(taxonomy)
            for pt in pts:
                unit = pt.unit or ""
                if kind_unit == "shares" and unit != "shares":
                    continue
                if kind_unit == "per_share" and not unit.endswith("/shares"):
                    continue
                if kind_unit == "monetary" and not re.fullmatch(r"[A-Z]{3}", unit):
                    continue
                if pt.start is not None:
                    months = _months(pt.start, pt.end)
                    ptype = release.period_type(months, pt.end, fye_month) if months else None
                else:
                    ptype = release.period_type(3, pt.end, fye_month)
                if ptype is None:
                    continue
                key = (pt.end, ptype)
                if key in claimed:
                    continue
                claimed.add(key)
                value = abs(pt.value) * sign if magnitude else pt.value * sign
                currency = unit.split("/")[0] if unit != "shares" else None
                rows.append(
                    {
                        "issuer_id": issuer_id,
                        "metric_key": metric,
                        "period_start": pt.start,
                        "period_end": pt.end,
                        "period_type": ptype,
                        "dims_json": "{}",
                        "value": value,
                        "unit": unit,
                        "currency": currency,
                        "basis": basis,
                        "scope": "consolidated",
                        "raw_label": pt.concept,
                        "raw_value_text": pt.raw,
                        "kind": "reported",
                        "document_id": document_id,
                        "locator_json": json.dumps(
                            {
                                "context": pt.context,
                                **({"id": pt.fact} if pt.fact else {}),
                                **({"accn": accession} if accession else {}),
                            },
                            sort_keys=True,
                        ),
                        "extractor": TOTALS_EXTRACTOR,
                        "extractor_version": VERSION,
                        "captured_at": captured_at,
                        "status": "admitted",
                    }
                )
    return rows
