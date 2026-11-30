"""``geography.*``: revenue by geography from the issuer's own annual report (XBRL).

Legacy ``allocation.exposure`` read segment tables filled from a paid segmentation feed and
10-K table extraction. The kernel keeps each issuer's latest 10-K or 20-F
(``acquire.sec_reports``). EDGAR publishes that filing's XBRL instance beside it
(``<primary>_htm.xml``, every inline document of the filing in one file), so ``sync`` keeps
those bytes as a document and adds one reported fact per revenue figure on an area
(metric ``seg:revenue``, ``dims_json`` ``{"geography": label}``). The axis is the geographic
one (``srt:StatementGeographicalAxis``, ``ifrs-full:GeographicalAreasAxis``); a filer that
reports revenue by country segments instead (every member an area or "Other ...") is read
from its segment axis, as legacy read "Brazil Segment".

``mix`` reads the facts back through the shared resolver (``facts.resolve``). Areas often
nest (US, Non-US and the Netherlands inside Non-US): the mix is the largest set of members
that adds to reported revenue within 1%; with no such set the year is not a mix and comes
back with its reason, never rescaled (legacy reported partial disclosures the same way).
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
from collections.abc import Sequence
from typing import Any

from kernel import acquire, facts
from kernel.store import KernelStore

METRIC = "seg:revenue"
EXTRACTOR, VERSION = "kernel.geography", "1"
KIND = "sec_xbrl_instance"
GEO_AXES = frozenset({"StatementGeographicalAxis", "GeographicalAreasAxis"})
SEGMENT_AXES = frozenset({"StatementBusinessSegmentsAxis", "SegmentsAxis"})
# A second member is allowed only when it means "all of them" (NU tags area x reportable).
TOTAL_MEMBERS = frozenset(
    {"ReportableSegmentsMember", "OperatingSegmentsMember", "ConsolidatedEntitiesMember"}
)
CONCEPTS = (  # the first concept with members on an axis wins
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenue",
    "RevenueFromContractsWithCustomers",
    "RevenuesNetOfInterestExpense",
)
FIT, MAX_MEMBERS = 0.01, 14
# A disclosed area -> its currency (legacy exposure.GEOGRAPHY_CURRENCY plus the ISO names);
# regions with no single currency stay UNMAPPED, never guessed.
CURRENCY = {
    "brazil": "BRL", "mexico": "MXN", "argentina": "ARS", "colombia": "COP", "chile": "CLP",
    "uruguay": "UYU", "united states": "USD", "u.s.": "USD", "us": "USD", "usa": "USD",
    "united states of america": "USD", "north america": "USD",
    "north america operations": "USD", "us operations": "USD",
    "united states and canada": "USD", "canada": "CAD", "israel": "ILS", "denmark": "DKK",
    "china": "CNY", "japan": "JPY", "united kingdom": "GBP", "germany": "EUR",
    "france": "EUR", "netherlands": "EUR", "ireland": "EUR", "europe": "EUR",
    "taiwan": "TWD", "south korea": "KRW", "india": "INR", "us canada": "USD",
    "australia": "AUD", "switzerland": "CHF", "spain": "EUR", "italy": "EUR",
    "singapore": "SGD", "hong kong": "HKD",
}  # fmt: skip
COUNTRY = {
    "US": "United States", "BR": "Brazil", "MX": "Mexico", "AR": "Argentina", "CO": "Colombia",
    "CL": "Chile", "UY": "Uruguay", "CA": "Canada", "GB": "United Kingdom", "CN": "China",
    "JP": "Japan", "DE": "Germany", "FR": "France", "NL": "Netherlands", "IE": "Ireland",
    "DK": "Denmark", "IL": "Israel", "TW": "Taiwan", "KR": "South Korea", "IN": "India",
    "AU": "Australia", "CH": "Switzerland", "ES": "Spain", "IT": "Italy", "SG": "Singapore",
    "HK": "Hong Kong",
}  # fmt: skip
UNMAPPED = "UNMAPPED"

_CONTEXT = re.compile(
    r"(?s)<(?:\w+:)?context\b[^>]*\bid=\"([^\"]+)\"[^>]*>(.*?)</(?:\w+:)?context>"
)
_MEMBER = re.compile(r"(?s)<(?:\w+:)?explicitMember\b[^>]*dimension=\"([^\"]+)\"[^>]*>\s*([^<\s]+)")
_DATE = re.compile(r"(?s)<(?:\w+:)?(startDate|endDate)>\s*([\d-]{10})")
_UNIT = re.compile(r"(?s)<(?:\w+:)?unit\b[^>]*\bid=\"([^\"]+)\"[^>]*>(.*?)</(?:\w+:)?unit>")
_MEASURE = re.compile(r"<(?:\w+:)?measure>\s*iso4217:([A-Z]{3})\s*<")
_FACT = re.compile(
    rf"<((?:us-gaap|ifrs-full):(?:{'|'.join(CONCEPTS)}))\b([^>]*)>\s*(-?[\d.]+)\s*</\1>"
)
_ATTR = re.compile(r"(\w+)=\"([^\"]*)\"")


def label(member: str) -> str:
    """``country:BR`` -> Brazil; ``meli:BrazilSegmentMember`` -> Brazil Segment;
    ``nu:CountryOfMexicoMember`` -> Mexico."""
    prefix, _, local = member.rpartition(":")
    if prefix == "country":
        return COUNTRY.get(local, local)
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", local)
    return words.removesuffix(" Member").removeprefix("Country Of ").strip()


def currency_of(name: str) -> str:
    key = " ".join(name.lower().split()).removesuffix(" segment").strip()
    return CURRENCY.get(key, UNMAPPED)


def _area_like(name: str) -> bool:
    return currency_of(name) != UNMAPPED or name.lower().startswith("other")


def parse(content: bytes) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Annual (330 to 380 days) revenue points grouped by (axis kind, concept); each group
    also holds the concept's undimensioned totals (``member`` None)."""
    text = content.decode("utf-8", "replace")
    contexts: dict[str, tuple[str, str, str | None, str | None, str | None]] = {}
    for cid, body in _CONTEXT.findall(text):
        dates = dict(_DATE.findall(body))
        if "startDate" not in dates or "typedMember" in body:
            continue
        days = (
            dt.date.fromisoformat(dates["endDate"]) - dt.date.fromisoformat(dates["startDate"])
        ).days
        if not 330 <= days <= 380:
            continue
        members = [(d.rpartition(":")[2], m) for d, m in _MEMBER.findall(body)]
        area = [(d, m) for d, m in members if m.rpartition(":")[2] not in TOTAL_MEMBERS]
        kind = (
            None
            if not area
            else "geo"
            if area[0][0] in GEO_AXES
            else "segment"
            if area[0][0] in SEGMENT_AXES
            else "other"
        )
        if len(area) <= 1 and kind != "other":
            contexts[cid] = (
                dates["startDate"],
                dates["endDate"],
                kind,
                area[0][1] if area else None,
                next((m for _, m in members if m.rpartition(":")[2] in TOTAL_MEMBERS), None),
            )
    units = {u: m.group(1) for u, body in _UNIT.findall(text) if (m := _MEASURE.search(body))}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    totals: list[dict[str, Any]] = []
    for concept, attrs, raw in _FACT.findall(text):
        a = dict(_ATTR.findall(attrs))
        found = contexts.get(a.get("contextRef", ""))
        if found is None:
            continue
        start, end, kind, member, scope = found
        point = {"concept": concept, "start": start, "end": end, "member": member,
                 "scope": scope, "value": float(raw), "raw": raw, "currency": units.get(a.get("unitRef", "")),
                 "context": a.get("contextRef"), "fact": a.get("id")}  # fmt: skip
        if kind is None:
            totals.append(point)
        else:
            groups.setdefault((kind, concept), []).append(point)
    for (_, concept), points in groups.items():
        points += [t for t in totals if t["concept"] == concept]
    return groups


def fit(values: dict[str, float], total: float | None) -> tuple[dict[str, float], str | None]:
    """The largest set of members adding to ``total`` within 1% (all of them with no
    total); else no shares and the reason."""
    placed = {k: v for k, v in values.items() if v > 0}
    if not placed:
        return {}, "no positive member values"
    if total is None or abs(sum(placed.values()) / total - 1) <= FIT:
        return placed, None
    names = sorted(placed, key=lambda k: -placed[k])[:MAX_MEMBERS]
    for size in range(len(names) - 1, 0, -1):
        for combo in itertools.combinations(names, size):
            if abs(sum(placed[k] for k in combo) / total - 1) <= FIT:
                return {k: placed[k] for k in combo}, None
    return {}, f"members sum to {sum(placed.values()) / total:.0%} of reported revenue"


def _total(points: Sequence[dict[str, Any]], end: str) -> float | None:
    """Reported revenue for the members' own scope: members tagged with a total member (NU's
    countries x reportable segments) add to that total, not to consolidated revenue."""
    scopes = [p["scope"] for p in points if p["end"] == end and p["member"]]
    scope = max(set(scopes), key=scopes.count) if scopes else None
    tops = {p["scope"]: p["value"] for p in points if p["end"] == end and not p["member"]}
    return tops.get(scope, tops.get(None))


def _latest_fit(points: Sequence[dict[str, Any]]) -> tuple[dict[str, float], str | None]:
    end = max(p["end"] for p in points if p["member"])
    values = {label(p["member"]): p["value"] for p in points if p["end"] == end and p["member"]}
    return fit(values, _total(points, end))


def rows(
    groups: dict[tuple[str, str], list[dict[str, Any]]], *, issuer_id: int, document_id: int
) -> list[dict[str, Any]]:
    """Facts for the first group (geographic axis, then area-like segments; concepts in
    ``CONCEPTS`` order) whose latest year forms a mix."""
    order = [("geo", f"{p}:{c}") for c in CONCEPTS for p in ("us-gaap", "ifrs-full")]
    order += [("segment", c) for _, c in order]
    chosen: list[dict[str, Any]] = []
    for key in order:
        points = groups.get(key, [])
        members = {label(p["member"]) for p in points if p["member"]}
        if not members or (key[0] == "segment" and not all(map(_area_like, members))):
            continue
        if _latest_fit(points)[0]:
            chosen = points
            break
    totals = {p["end"]: _total(chosen, p["end"]) for p in chosen if p["member"]}
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for p in chosen:
        if not p["member"] or (p["end"], p["member"]) in seen:
            continue
        seen.add((p["end"], p["member"]))
        out.append(
            {
                "issuer_id": issuer_id,
                "metric_key": METRIC,
                "period_start": p["start"],
                "period_end": p["end"],
                "period_type": "FY",
                "dims_json": json.dumps({"geography": label(p["member"])}),
                "value": p["value"],
                "unit": p["currency"],
                "currency": p["currency"],
                "basis": "IFRS" if p["concept"].startswith("ifrs") else "GAAP",
                "scope": "geography",
                "raw_label": f"{p['concept']} [{p['member']}]",
                "raw_value_text": p["raw"],
                "kind": "reported",
                "document_id": document_id,
                "locator_json": json.dumps(
                    {"context": p["context"], "fact": p["fact"], "total": totals.get(p["end"])},
                    sort_keys=True,
                ),
                "extractor": EXTRACTOR,
                "extractor_version": VERSION,
                "captured_at": stamp,
                "status": "admitted",
            }
        )
    return out


def instance_url(report_url: str) -> str:
    """EDGAR's extracted XBRL instance beside a primary document."""
    return re.sub(r"\.htm$", "_htm.xml", report_url)


def sync(store: KernelStore, tickers: Sequence[str], *, get: Any = acquire.get) -> dict[str, Any]:
    """Geography facts from each name's newest annual report that has none yet. Each
    name's instance document and facts commit together (inside a caller's transaction, the
    caller commits)."""
    added, failed = 0, list[str]()
    own = not store.in_transaction
    if own:
        store.begin()
    store.ensure_metrics(
        [
            {
                "key": METRIC,
                "family": "financial",
                "label": "revenue by geography",
                "origin": EXTRACTOR,
            }
        ]
    )
    if own:
        store.commit()
    for t in tickers:
        issuer_id = store.issuer_id(t)
        reports = (
            store.documents(issuer_id=issuer_id, kinds=["sec_annual_report"]) if issuer_id else []
        )
        if issuer_id is None or not reports:
            continue
        report = max(reports, key=lambda d: (str(d["filed_at"] or ""), int(d["id"])))
        url = instance_url(str(report["url"] or ""))
        known = store.document_by_url(url)
        if known is not None and store.document_has_content(int(known["id"])):
            continue
        blob = store.blob(str(known["sha256"])) if known is not None and known["sha256"] else None
        try:  # an instance kept without facts is parsed again, not fetched again
            content = blob.read_bytes() if blob is not None and blob.exists() else get(url)
        except Exception as error:  # one filing's failure is that name's alone
            failed.append(f"{t}:fetch_failed:{type(error).__name__}")
            continue
        if own:
            store.begin()
        doc = acquire.store_bytes(
            store, ticker=t, source="sec_edgar", kind=KIND, url=url, content=content,
            period_end=report["period_end"], filed_at=report["filed_at"], accession=report["accession"],
        )  # fmt: skip
        found = (
            rows(parse(content), issuer_id=issuer_id, document_id=doc.document_id)
            if doc.document_id is not None
            else []
        )
        added += store.insert_rows("facts", found) if found else 0
        if own:
            store.commit()
        failed += [] if found else [f"{t}:no_geographic_revenue"]
    return {"facts": added, "failed": failed}


def mix(store: KernelStore, ticker: str) -> dict[str, Any] | None:
    """The latest fiscal year's revenue shares by area, or ``None`` with no facts; a year
    that is not a mix comes back with ``reason`` and no shares."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return None
    found = list(facts.resolve(store.admitted_facts(issuer_id, [METRIC]), ticker))
    if not found:
        return None
    end = max(f.period_end for f in found)
    year = [f for f in found if f.period_end == end]
    total = json.loads(year[0].locator or "{}").get("total")
    values = {json.loads(f.dims)["geography"]: float(f.value or 0) for f in year}
    placed, reason = fit(values, total)
    grand = sum(placed.values())
    return {
        "ticker": ticker,
        "period_end": end,
        "basis": "annual",
        "currency": year[0].currency,
        "cites": [f"[f:{f.fact_id}]" for f in year if json.loads(f.dims)["geography"] in placed],
        "shares": {k: v / grand for k, v in placed.items()},
        "reason": reason,
    }


def currencies(shares: dict[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for name, share in shares.items():
        out[currency_of(name)] = out.get(currency_of(name), 0.0) + share
    return out
