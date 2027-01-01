"""``geography.*``: revenue by geography from the issuer's own annual report (XBRL).

Legacy ``allocation.exposure`` read segment tables filled from a paid segmentation feed and
10-K table extraction. The kernel keeps each issuer's latest 10-K or 20-F
(``acquire.sec_reports``). EDGAR publishes that filing's XBRL instance beside it
(``<primary>_htm.xml``, every inline document of the filing in one file), the same document
``acquire.sec_instances`` keeps for segment history. ``extract.document`` reads it with
``segments.instance`` and adds one reported fact per annual revenue figure on an area
(metric ``seg:revenue``, ``dims_json`` ``{"geography": segments.label}``); ``sync`` keeps
the newest annual instance when the loop has not. The axis is the geographic one
(``srt:StatementGeographicalAxis``, ``ifrs-full:GeographicalAreasAxis``); a filer that
reports revenue by country segments instead (every member an area or "Other ...") is read
from its segment axis (legacy's "Brazil Segment" is "Brazil").

``mix`` reads the facts back through the shared resolver (``facts.get``), so owner picks and
rejects hold here too. Areas often nest (US, Non-US and the Netherlands inside Non-US): the
mix is the largest set of members that adds to reported revenue within 1%; with no such set
the year is not a mix and comes back with its reason, never rescaled (legacy reported
partial disclosures the same way).
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
from collections.abc import Sequence
from typing import Any

from kernel import acquire, facts, segments
from kernel.store import KernelStore

METRIC = "seg:revenue"
EXTRACTOR, VERSION = "kernel.geography", "2"
METRIC_ROW = {"key": METRIC, "family": "financial", "label": "revenue by geography",
              "origin": EXTRACTOR}  # fmt: skip
GEO_AXES = frozenset(a for a, kind in segments.AXES.items() if kind == "geography")
SEGMENT_AXES = frozenset(a for a, kind in segments.AXES.items() if kind == "segment")
# A second member is allowed only when it means "all of them" (NU tags area x reportable).
TOTAL_MEMBERS = segments.TOTAL_MEMBERS
CONCEPTS = segments.CONCEPTS[segments.REVENUE]  # the first concept with members on an axis wins
FIT, MAX_MEMBERS = 0.01, 14
# A disclosed area -> its currency (legacy exposure.GEOGRAPHY_CURRENCY plus the ISO names);
# regions with no single currency stay UNMAPPED, never guessed.
CURRENCY = {
    "brazil": "BRL", "mexico": "MXN", "argentina": "ARS", "colombia": "COP", "chile": "CLP",
    "uruguay": "UYU", "united states": "USD", "u.s.": "USD", "us": "USD", "usa": "USD",
    "united states of america": "USD", "north america": "USD",
    "north america operations": "USD", "us operations": "USD",
    "united states and canada": "USD", "us & canada": "USD", "canada": "CAD", "israel": "ILS",
    "denmark": "DKK", "china": "CNY", "mainland china": "CNY", "greater china": "CNY",
    "prc": "CNY", "japan": "JPY", "united kingdom": "GBP", "uk": "GBP", "u.k.": "GBP",
    "britain": "GBP", "great britain": "GBP", "germany": "EUR", "france": "EUR",
    "netherlands": "EUR", "ireland": "EUR", "europe": "EUR", "austria": "EUR", "belgium": "EUR",
    "finland": "EUR", "portugal": "EUR", "sweden": "SEK", "norway": "NOK", "poland": "PLN",
    "taiwan": "TWD", "south korea": "KRW", "korea": "KRW", "republic of korea": "KRW",
    "india": "INR", "us canada": "USD", "australia": "AUD", "new zealand": "NZD",
    "switzerland": "CHF", "spain": "EUR", "italy": "EUR", "singapore": "SGD", "hong kong": "HKD",
    # M-72: multi-currency regional disclosures mapped honestly as named regional baskets.
    "emea": "EMEA_BASKET", "europe, middle east and africa": "EMEA_BASKET",
    "europe, middle east, and africa": "EMEA_BASKET",
    "latin america": "LATAM_BASKET", "latam": "LATAM_BASKET",
    "asia-pacific": "APAC_BASKET", "asia pacific": "APAC_BASKET", "apac": "APAC_BASKET",
    "asia": "APAC_BASKET", "americas": "AMERICAS_BASKET",
    "international": "INTL_BASKET", "rest of world": "ROW_BASKET",
    "rest of the world": "ROW_BASKET",
}  # fmt: skip
UNMAPPED = "UNMAPPED"


def currency_of(name: str) -> str:
    key = " ".join(name.lower().split()).removesuffix(" segment").strip()
    return CURRENCY.get(key, UNMAPPED)


def _area_like(name: str) -> bool:
    return currency_of(name) != UNMAPPED or name.lower().startswith("other")


def parse(content: bytes) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Annual (330 to 380 days) revenue points grouped by (axis kind, concept); each group
    also holds the concept's undimensioned totals (``member`` None)."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    totals: list[dict[str, Any]] = []
    for p in segments.instance(content, frozenset(CONCEPTS)):
        if p.start is None:
            continue
        days = (dt.date.fromisoformat(p.end) - dt.date.fromisoformat(p.start)).days
        members = [(d.rpartition(":")[2], m) for d, m in p.members]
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
        if not 330 <= days <= 380 or len(area) > 1 or kind == "other":
            continue
        point = {"concept": p.concept, "start": p.start, "end": p.end,
                 "member": area[0][1] if area else None,
                 "scope": next((m for _, m in members if m.rpartition(":")[2] in TOTAL_MEMBERS), None),
                 "value": p.value, "raw": p.raw, "currency": p.unit, "context": p.context,
                 "fact": p.fact}  # fmt: skip
        if kind is None:
            totals.append(point)
        else:
            groups.setdefault((kind, p.concept), []).append(point)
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
    values = {
        segments.label(p["member"]): p["value"] for p in points if p["end"] == end and p["member"]
    }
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
        members = {segments.label(p["member"]) for p in points if p["member"]}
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
                "dims_json": json.dumps({"geography": segments.label(p["member"])}),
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


def sync(store: KernelStore, tickers: Sequence[str], *, get: Any = acquire.get) -> dict[str, Any]:
    """Geography facts from each name's newest annual report. Its XBRL
    instance is the document ``acquire.sec_instances`` keeps, and ``extract.document`` reads
    the segment and the geography facts from it, each extractor once, so neither order loses
    the other's facts. Each name's document and its facts commit together (inside a
    caller's transaction, the caller commits)."""
    from kernel import extract  # extract reads this module's rows

    added, failed = 0, list[str]()
    for t in tickers:
        issuer_id = store.issuer_id(t)
        reports = (
            store.documents(issuer_id=issuer_id, kinds=["sec_annual_report"]) if issuer_id else []
        )
        if issuer_id is None or not reports:
            continue
        report = max(reports, key=lambda d: (str(d["filed_at"] or ""), int(d["id"])))
        url = acquire.instance_url(str(report["url"] or ""))
        known = store.document_by_url(url)
        if known is not None and all(
            store.document_has_content(int(known["id"]), x) for x in extract.INSTANCE_EXTRACTORS
        ):
            continue
        blob = store.blob(str(known["sha256"])) if known is not None and known["sha256"] else None
        document_id = int(known["id"]) if known is not None else None
        if blob is None or not blob.is_file():  # kept bytes are parsed again, not fetched
            acquire.prescribed(store, t, acquire.INSTANCE_KIND)
            try:
                content = get(url)
            except Exception as error:  # one filing's failure is that name's alone
                failed.append(f"{t}:fetch_failed:{type(error).__name__}")
                continue
            own = not store.in_transaction
            if own:
                store.begin()
            document_id = acquire.store_bytes(
                store, ticker=t, source="sec_edgar", kind=acquire.INSTANCE_KIND, url=url,
                content=content, period_end=report["period_end"], filed_at=report["filed_at"],
                accession=report["accession"],
            ).document_id  # fmt: skip
            if own:
                store.commit()
        if document_id is None:
            failed.append(f"{t}:not_stored")
            continue
        before = store.fact_count(document_id, EXTRACTOR)
        extract.document(store, document_id)
        after = store.fact_count(document_id, EXTRACTOR)
        added += after - before
        failed += [] if after else [f"{t}:no_geographic_revenue"]
    return {"facts": added, "failed": failed}


def mix(store: KernelStore, ticker: str) -> dict[str, Any] | None:
    """The latest fiscal year's revenue shares by area, or ``None`` with no facts; a year
    that is not a mix comes back with ``reason`` and no shares."""
    found = facts.get(store, ticker, [METRIC]).facts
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
