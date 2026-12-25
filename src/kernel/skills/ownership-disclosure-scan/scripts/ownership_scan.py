"""Read-only chat helper for SEC Form 13F moves and U.S. House PTR scans.

Persists nothing to the application database. Uses official SEC EDGAR endpoints
(requiring ``EDGAR_USER_AGENT``) and official House Clerk annual ZIP/PDF files.
Senate eFD blocks scripted HTTP pulls behind a statutory prohibition-agreement
POST form and Akamai Bot Manager cookies; use browser inspection for Senate
queries, otherwise every House scan explicitly flags ``senate_status``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import statistics
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, NoReturn, cast
from xml.parsers import expat

import requests
from pypdf import PdfReader

SKILL_DIR = Path(__file__).resolve().parents[1]
WATCHLIST_PATH = SKILL_DIR / "references" / "watchlist.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}"
OPENFIGI_URL = "https://api.openfigi.com/v3/mapping"
HOUSE_ZIP_URL = "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
HOUSE_PTR_PDF_URL = "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
SENATE_EFD_URL = "https://efdsearch.senate.gov/search/"

Fetcher = Callable[[str, Mapping[str, str]], bytes]
FigiPoster = Callable[[list[dict[str, str]]], list[dict[str, Any]]]


@dataclass(frozen=True)
class Investor:
    key: str
    person: str
    firm: str
    cik: str
    style: str
    verified_period: str = ""


@dataclass(frozen=True)
class FilingRef:
    form: str
    accession: str
    filing_date: str
    report_date: str
    acceptance_time: str


@dataclass(frozen=True)
class HoldingKey:
    cusip: str
    put_call: str  # "", "Call", or "Put"
    shrs_or_prn: str  # "SH" or "PRN"


@dataclass
class Position:
    cusip: str
    issuer: str
    put_call: str
    shrs_or_prn: str
    shares: int
    value_usd: int


@dataclass(frozen=True)
class CoverMeta:
    report_period: str
    amendment_type: str  # "", "RESTATEMENT", "NEW HOLDINGS"
    entry_total: int | None
    value_total_raw: int | None
    confidential_omitted: bool
    is_notice_or_combo: bool


def load_watchlist(path: Path = WATCHLIST_PATH) -> list[Investor]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: watchlist root must be an object")
    items = cast(dict[str, object], raw).get("investors")
    if not isinstance(items, list):
        raise ValueError(f"{path}: missing investors list")
    out: list[Investor] = []
    for item in cast(list[object], items):
        if not isinstance(item, dict):
            continue
        row = cast(dict[str, Any], item)
        out.append(
            Investor(
                key=str(row["key"]),
                person=str(row["person"]),
                firm=str(row["firm"]),
                cik=str(row["cik"]).zfill(10),
                style=str(row.get("style") or ""),
                verified_period=str(row.get("verified_period") or ""),
            )
        )
    return out


def resolve_managers(
    watchlist: Sequence[Investor], queries: Sequence[str], *, select_all: bool = False
) -> list[Investor]:
    if select_all or not queries:
        return list(watchlist)
    matched: list[Investor] = []
    seen: set[str] = set()
    for q in queries:
        needle = q.strip().lower()
        if not needle:
            continue
        if needle.isdigit():
            cik = needle.zfill(10)
            hit = next((inv for inv in watchlist if inv.cik == cik), None)
            if hit is None:
                hit = Investor(key=cik, person=cik, firm=f"CIK {cik}", cik=cik, style="custom")
            if hit.cik not in seen:
                matched.append(hit)
                seen.add(hit.cik)
            continue
        found = [
            inv
            for inv in watchlist
            if needle == inv.key.lower()
            or needle in inv.person.lower()
            or needle in inv.firm.lower()
        ]
        if not found:
            raise ValueError(f"Unknown manager {q!r}; run 'watchlist' or pass a 10-digit CIK.")
        for inv in found:
            if inv.cik not in seen:
                matched.append(inv)
                seen.add(inv.cik)
    return matched


def edgar_user_agent() -> str:
    ua = os.environ.get("EDGAR_USER_AGENT", "").strip()
    if ua:
        return ua
    env_file_raw = os.environ.get("EARNINGS_SUMMARY_ENV_FILE", "").strip()
    candidates = [Path(env_file_raw).expanduser()] if env_file_raw else []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(Path(appdata) / "earnings-summary" / "secrets" / ".env")
    candidates.append(Path.home() / ".config" / "earnings-summary" / "secrets" / ".env")
    for path in candidates:
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for line in lines:
            name, sep, raw = line.strip().removeprefix("export ").partition("=")
            if sep and name.strip() == "EDGAR_USER_AGENT":
                val = raw.strip().strip("'\"")
                if val:
                    return val
    raise RuntimeError(
        "EDGAR_USER_AGENT is not set in the environment or secrets .env; SEC EDGAR requires a contact header."
    )


def _default_fetch(url: str, headers: Mapping[str, str]) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=dict(headers), timeout=30)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


class _PrologClearError(Exception):
    """Raised on the root element once the XML prolog passes without entities."""


def _forbid(*_args: object) -> NoReturn:
    raise ET.ParseError("XML entity declarations and external references are forbidden")


def _prolog_done(_name: str, _attrs: object) -> NoReturn:
    raise _PrologClearError


def parse_xml(data: bytes) -> ET.Element:
    """Parse XML, rejecting entities: the ``kernel.safe_xml`` guard, inline so this script
    also runs without ``PYTHONPATH=src``."""
    guard = expat.ParserCreate()
    guard.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    guard.EntityDeclHandler = _forbid
    guard.UnparsedEntityDeclHandler = _forbid
    guard.ExternalEntityRefHandler = _forbid
    guard.StartElementHandler = _prolog_done
    try:
        guard.Parse(data, True)
    except _PrologClearError:
        pass
    except expat.ExpatError as err:
        raise ET.ParseError(str(err)) from err
    return ET.fromstring(data)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text_of(elem: Any, names: Sequence[str]) -> str:
    wanted = {n.lower() for n in names}
    for child in elem.iter():
        if _local(str(child.tag)).lower() in wanted and child.text:
            return str(child.text).strip()
    return ""


def parse_cover_xml(xml_bytes: bytes) -> CoverMeta:
    root = parse_xml(xml_bytes)
    period = _text_of(root, ("periodOfReport",))
    amend = _text_of(root, ("amendmentType",)).upper()
    entry_raw = _text_of(root, ("tableEntryTotal",))
    val_raw = _text_of(root, ("tableValueTotal",))
    conf_raw = _text_of(root, ("isConfidentialOmitted",)).lower()
    report_type = _text_of(root, ("reportType",)).upper()
    entry_total = int(entry_raw) if entry_raw.isdigit() else None
    val_total = int(val_raw) if val_raw.isdigit() else None
    return CoverMeta(
        report_period=period,
        amendment_type=amend,
        entry_total=entry_total,
        value_total_raw=val_total,
        confidential_omitted=conf_raw in ("true", "1", "y", "yes"),
        is_notice_or_combo="NOTICE" in report_type or "COMBINATION" in report_type,
    )


def parse_info_table_xml(xml_bytes: bytes) -> tuple[list[Position], int]:
    """Parse 13F informationTable XML, returning raw positions and row count."""
    root = parse_xml(xml_bytes)
    rows: list[Position] = []
    for elem in root.iter():
        if _local(str(elem.tag)).lower() != "infotable":
            continue
        issuer = _text_of(elem, ("nameOfIssuer",))
        cusip = _text_of(elem, ("cusip",)).upper()
        val_txt = _text_of(elem, ("value",))
        shrs_txt = _text_of(elem, ("sshPrnamt",))
        kind_txt = _text_of(elem, ("sshPrnamtType",)).upper() or "SH"
        put_call = _text_of(elem, ("putCall",)).capitalize()
        if not cusip:
            continue
        value_raw = round(float(val_txt)) if val_txt else 0
        shares = round(float(shrs_txt)) if shrs_txt else 0
        rows.append(
            Position(
                cusip=cusip,
                issuer=issuer,
                put_call=put_call,
                shrs_or_prn=kind_txt,
                shares=shares,
                value_usd=value_raw,
            )
        )
    return rows, len(rows)


def detect_value_multiplier(positions: Sequence[Position]) -> tuple[int, str]:
    """Detect whether XML values are reported in $1,000s vs exact dollars.

    Empirical guardrail (Duquesne quirk): some filers still report values in
    thousands post-2023. If the median implied share price across equity lines
    is below $2.00, scale values by 1,000.
    """
    implied = [
        p.value_usd / p.shares
        for p in positions
        if not p.put_call and p.shrs_or_prn == "SH" and p.shares > 0 and p.value_usd > 0
    ]
    if not implied:
        return 1, "dollars"
    if statistics.median(implied) < 2.0:
        return 1_000, "thousands_scaled"
    return 1, "dollars"


def aggregate_positions(
    rows: Sequence[Position], *, multiplier: int = 1
) -> dict[HoldingKey, Position]:
    merged: dict[HoldingKey, Position] = {}
    for row in rows:
        key = HoldingKey(row.cusip, row.put_call, row.shrs_or_prn)
        scaled = row.value_usd * multiplier
        existing = merged.get(key)
        if existing is None:
            merged[key] = Position(
                cusip=row.cusip,
                issuer=row.issuer,
                put_call=row.put_call,
                shrs_or_prn=row.shrs_or_prn,
                shares=row.shares,
                value_usd=scaled,
            )
        else:
            existing.shares += row.shares
            existing.value_usd += scaled
    return merged


def apply_amendments(
    packages: Sequence[tuple[FilingRef, CoverMeta, Sequence[Position], int]],
) -> tuple[dict[HoldingKey, Position], dict[str, Any]]:
    """Apply original 13F-HR and chronological 13F-HR/A filings into one effective view."""
    ordered = sorted(packages, key=lambda item: (item[0].filing_date, item[0].acceptance_time))
    effective: dict[HoldingKey, Position] = {}
    warnings: list[str] = []
    partial = False
    value_unit = "dollars"
    accessions: list[str] = []
    disposition: list[str] = []

    for ref, cover, raw_rows, row_count in ordered:
        accessions.append(ref.accession)
        mult, unit_label = detect_value_multiplier(raw_rows)
        if unit_label == "thousands_scaled":
            value_unit = "thousands_scaled"
        if cover.confidential_omitted or cover.is_notice_or_combo:
            partial = True
            warnings.append(f"{ref.accession}: confidential/notice/combination report -> partial")
        if cover.entry_total is not None and cover.entry_total != row_count:
            partial = True
            warnings.append(
                f"{ref.accession}: row count {row_count} != cover tableEntryTotal {cover.entry_total}"
            )
        raw_sum = sum(r.value_usd for r in raw_rows)
        if cover.value_total_raw is not None and cover.value_total_raw > 0:
            drift = abs(raw_sum - cover.value_total_raw) / cover.value_total_raw
            if drift > 0.0001:
                warnings.append(
                    f"{ref.accession}: XML sum {raw_sum} vs cover {cover.value_total_raw} ({drift * 100:.4f}%)"
                )

        agg = aggregate_positions(raw_rows, multiplier=mult)
        if ref.form == "13F-HR" or "RESTATEMENT" in cover.amendment_type:
            effective = agg
            disposition.append(f"{ref.form}:{cover.amendment_type or 'ORIGINAL'}")
        elif "NEW" in cover.amendment_type or "ADD" in cover.amendment_type:
            for key, pos in agg.items():
                if key in effective:
                    effective[key].shares += pos.shares
                    effective[key].value_usd += pos.value_usd
                else:
                    effective[key] = pos
            disposition.append(f"{ref.form}:ADD_HOLDINGS")
        else:
            partial = True
            warnings.append(f"{ref.accession}: unclear amendmentType {cover.amendment_type!r}")
            disposition.append(f"{ref.form}:UNCLEAR")

    meta = {
        "accessions": accessions,
        "disposition": disposition,
        "value_unit": value_unit,
        "partial": partial,
        "warnings": warnings,
        "total_value_usd": sum(p.value_usd for p in effective.values()),
        "position_count": len(effective),
    }
    return effective, meta


def _looks_like_split(prev: Position, curr: Position) -> bool:
    if prev.shares <= 0 or curr.shares <= 0 or prev.value_usd <= 0 or curr.value_usd <= 0:
        return False
    ratio = curr.shares / prev.shares
    if ratio < 1.9 and ratio > 0.52:
        return False
    factor = ratio if ratio >= 1.0 else (1.0 / ratio)
    nearest = round(factor)
    if nearest < 2 or abs(factor - nearest) / nearest > 0.02:
        return False
    val_change = abs(curr.value_usd - prev.value_usd) / max(prev.value_usd, curr.value_usd)
    return val_change < 0.25


def diff_positions(
    prior: Mapping[HoldingKey, Position], current: Mapping[HoldingKey, Position]
) -> list[dict[str, Any]]:
    moves: list[dict[str, Any]] = []
    all_keys = set(prior) | set(current)
    for key in all_keys:
        p = prior.get(key)
        c = current.get(key)
        if p is None and c is not None:
            moves.append(
                {
                    "move": "new",
                    "cusip": key.cusip,
                    "issuer": c.issuer,
                    "kind": key.put_call or "Equity",
                    "shrs_or_prn": key.shrs_or_prn,
                    "prior_shares": 0,
                    "current_shares": c.shares,
                    "share_delta": c.shares,
                    "pct_change": None,
                    "value_usd": c.value_usd,
                    "prior_value_usd": 0,
                }
            )
        elif c is None and p is not None:
            moves.append(
                {
                    "move": "exit",
                    "cusip": key.cusip,
                    "issuer": p.issuer,
                    "kind": key.put_call or "Equity",
                    "shrs_or_prn": key.shrs_or_prn,
                    "prior_shares": p.shares,
                    "current_shares": 0,
                    "share_delta": -p.shares,
                    "pct_change": -100.0,
                    "value_usd": 0,
                    "prior_value_usd": p.value_usd,
                }
            )
        elif p is not None and c is not None:
            delta = c.shares - p.shares
            pct = round((delta / p.shares) * 100.0, 1) if p.shares else None
            if delta == 0:
                move = "unchanged"
            elif _looks_like_split(p, c):
                move = "ambiguous_split"
            elif delta > 0:
                move = "add"
            else:
                move = "trim"
            moves.append(
                {
                    "move": move,
                    "cusip": key.cusip,
                    "issuer": c.issuer or p.issuer,
                    "kind": key.put_call or "Equity",
                    "shrs_or_prn": key.shrs_or_prn,
                    "prior_shares": p.shares,
                    "current_shares": c.shares,
                    "share_delta": delta,
                    "pct_change": pct,
                    "value_usd": c.value_usd,
                    "prior_value_usd": p.value_usd,
                }
            )
    moves.sort(key=lambda m: -max(int(m["value_usd"]), int(m["prior_value_usd"])))
    return moves


def _default_figi_post(jobs: list[dict[str, str]]) -> list[dict[str, Any]]:
    resp = requests.post(
        OPENFIGI_URL,
        json=jobs,
        headers={"Content-Type": "application/json"},
        timeout=25,
    )
    if resp.status_code != 200:
        return []
    loaded: object = resp.json()
    return cast(list[dict[str, Any]], loaded) if isinstance(loaded, list) else []


def map_cusips_to_tickers(
    cusips: Sequence[str], *, poster: FigiPoster = _default_figi_post
) -> dict[str, str]:
    """Batch-resolve CUSIPs via OpenFIGI, retrying offshore letter-prefixed IDs as ID_CINS."""
    unique = sorted({c.upper() for c in cusips if c})
    mapping: dict[str, str] = {}

    def _query(ids: list[str], id_type: str) -> None:
        for idx in range(0, len(ids), 10):
            chunk = ids[idx : idx + 10]
            jobs = [{"idType": id_type, "idValue": cid, "exchCode": "US"} for cid in chunk]
            try:
                results = poster(jobs)
            except requests.RequestException:
                return
            for cid, item in zip(chunk, results, strict=False):
                data = item.get("data")
                if isinstance(data, list) and data:
                    first = cast(dict[str, Any], data[0])
                    ticker = first.get("ticker")
                    if isinstance(ticker, str) and ticker.strip():
                        mapping[cid] = ticker.strip().upper()
            if idx + 10 < len(ids):
                time.sleep(0.25)

    _query(unique, "ID_CUSIP")
    unresolved_offshore = [c for c in unique if c not in mapping and c[0].isalpha()]
    if unresolved_offshore:
        _query(unresolved_offshore, "ID_CINS")
    return mapping


def _discover_13f_xmls(
    cik_int: int, accession: str, headers: Mapping[str, str], fetch: Fetcher
) -> tuple[str | None, str | None]:
    base = SEC_ARCHIVE_BASE.format(cik_int=cik_int, acc_nodash=accession.replace("-", ""))
    raw = fetch(f"{base}/index.json", headers)
    payload = cast(dict[str, Any], json.loads(raw))
    items = cast(
        list[dict[str, Any]],
        cast(dict[str, Any], payload.get("directory") or {}).get("item") or [],
    )
    xml_names = [
        str(it.get("name") or "")
        for it in items
        if str(it.get("name") or "").lower().endswith(".xml")
        and not str(it.get("name") or "").lower().startswith("xsl")
    ]
    cover_url: str | None = None
    info_url: str | None = None
    for name in xml_names:
        low = name.lower()
        if "primary_doc" in low or low == "primarydoc.xml":
            cover_url = f"{base}/{name}"
        elif "infotable" in low or "13f" in low:
            info_url = f"{base}/{name}"
    if cover_url is None or info_url is None:
        for name in xml_names:
            url = f"{base}/{name}"
            if url in (cover_url, info_url):
                continue
            head = fetch(url, headers)[:1024].lower()
            if b"informationtable" in head and info_url is None:
                info_url = url
            elif b"edgarsubmission" in head and cover_url is None:
                cover_url = url
    return cover_url, info_url


def scan_manager_13f(
    investor: Investor,
    *,
    headers: Mapping[str, str],
    fetch: Fetcher = _default_fetch,
    ticker_map: Mapping[str, str] | None = None,
    top_n: int = 8,
    ticker_filter: str | None = None,
    use_figi: bool = True,
    poster: FigiPoster = _default_figi_post,
) -> dict[str, Any]:
    cik_int = int(investor.cik)
    sub_raw = fetch(SEC_SUBMISSIONS_URL.format(cik=investor.cik), headers)
    sub = cast(dict[str, Any], json.loads(sub_raw))
    recent = cast(
        dict[str, list[str]], cast(dict[str, Any], sub.get("filings") or {}).get("recent") or {}
    )
    forms = recent.get("form") or []
    accessions = recent.get("accessionNumber") or []
    filing_dates = recent.get("filingDate") or []
    report_dates = recent.get("reportDate") or []
    accept_times = recent.get("acceptanceDateTime") or []

    by_period: dict[str, list[FilingRef]] = {}
    for i, form in enumerate(forms):
        if form not in ("13F-HR", "13F-HR/A"):
            continue
        rdate = report_dates[i] if i < len(report_dates) else ""
        if not rdate:
            continue
        by_period.setdefault(rdate, []).append(
            FilingRef(
                form=form,
                accession=accessions[i],
                filing_date=filing_dates[i],
                report_date=rdate,
                acceptance_time=accept_times[i] if i < len(accept_times) else filing_dates[i],
            )
        )
    periods = sorted(by_period, reverse=True)[:2]
    if len(periods) < 2:
        return {
            "investor": asdict(investor),
            "coverage": "partial" if periods else "failed",
            "reason": f"found only {len(periods)} 13F-HR period(s) in recent submissions",
        }

    def _load_period(
        period: str,
    ) -> tuple[dict[HoldingKey, Position], dict[str, Any], list[str]]:
        loaded: list[tuple[FilingRef, CoverMeta, Sequence[Position], int]] = []
        urls: list[str] = []
        for ref in by_period[period]:
            cover_url, info_url = _discover_13f_xmls(cik_int, ref.accession, headers, fetch)
            base = SEC_ARCHIVE_BASE.format(
                cik_int=cik_int, acc_nodash=ref.accession.replace("-", "")
            )
            urls.append(f"{base}/{ref.accession}-index.htm")
            if not info_url:
                continue
            cover = (
                parse_cover_xml(fetch(cover_url, headers))
                if cover_url
                else CoverMeta(period, "", None, None, False, False)
            )
            rows, count = parse_info_table_xml(fetch(info_url, headers))
            loaded.append((ref, cover, rows, count))
            time.sleep(0.15)
        eff, meta = apply_amendments(loaded)
        return eff, meta, urls

    curr_period, prev_period = periods[0], periods[1]
    curr_pos, curr_meta, curr_urls = _load_period(curr_period)
    prev_pos, prev_meta, prev_urls = _load_period(prev_period)
    all_moves = diff_positions(prev_pos, curr_pos)

    active_moves = [m for m in all_moves if m["move"] != "unchanged"]
    candidate_cusips = [
        str(m["cusip"]) for m in (all_moves if ticker_filter else active_moves[:40])
    ]
    resolved = (
        dict(ticker_map)
        if ticker_map is not None
        else (map_cusips_to_tickers(candidate_cusips, poster=poster) if use_figi else {})
    )
    for m in all_moves:
        m["ticker"] = resolved.get(str(m["cusip"]), "")

    if ticker_filter:
        tf = ticker_filter.upper()
        filtered = [m for m in all_moves if m["ticker"] == tf or tf in str(m["issuer"]).upper()]
    else:
        filtered = active_moves

    grouped = {
        kind: [m for m in filtered if m["move"] == kind][:top_n]
        for kind in ("new", "add", "trim", "exit", "ambiguous_split")
    }
    coverage = "partial" if (curr_meta["partial"] or prev_meta["partial"]) else "complete"
    return {
        "investor": asdict(investor),
        "current_period": curr_period,
        "prior_period": prev_period,
        "current_meta": curr_meta,
        "prior_meta": prev_meta,
        "filing_urls": {"current": curr_urls, "prior": prev_urls},
        "counts": {
            k: sum(1 for m in all_moves if m["move"] == k)
            for k in ("new", "add", "trim", "exit", "unchanged", "ambiguous_split")
        },
        "moves": grouped,
        "coverage": coverage,
        "note": "13F reflects quarter-end long US-listed equities/options (45-day lag; shorts omitted; option values are underlying notional).",
    }


def parse_house_index_xml(
    xml_bytes: bytes, *, since: dt.date, member_filter: str | None = None
) -> list[dict[str, str]]:
    """Parse House Clerk {year}FD.xml and return PTR rows filed on or after ``since``."""
    root = parse_xml(xml_bytes)
    needle = (member_filter or "").strip().lower()
    rows: list[dict[str, str]] = []
    for member in root.findall(".//Member"):
        if (member.findtext("FilingType") or "").strip().upper() != "P":
            continue
        filed_raw = (member.findtext("FilingDate") or "").strip()
        try:
            month, day, year = (int(part) for part in filed_raw.split("/"))
            filed_date = dt.date(year, month, day)
        except ValueError:
            continue
        if filed_date < since:
            continue
        first = (member.findtext("First") or "").strip()
        last = (member.findtext("Last") or "").strip()
        full_name = f"{first} {last}".strip()
        if needle and needle not in full_name.lower():
            continue
        rows.append(
            {
                "member": full_name,
                "state_dst": (member.findtext("StateDst") or "").strip(),
                "filing_date": filed_date.isoformat(),
                "year": (member.findtext("Year") or str(filed_date.year)).strip(),
                "doc_id": (member.findtext("DocID") or "").strip(),
            }
        )
    rows.sort(key=lambda r: r["filing_date"], reverse=True)
    return rows


_TRADE_RE = re.compile(
    r"(?P<asset>[^\n]{3,160}?)\s*(?:\((?P<ticker>[A-Z]{1,6}(?:\.[A-Z])?)\))?\s*"
    r"\[(?P<asset_type>[A-Z]{2})\]\s+"
    r"(?P<tx_type>[PSE](?:\s*\([^)]+\))?)\s+"
    r"(?P<tx_date>\d{2}/\d{2}/\d{4})\s+"
    r"(?P<notif_date>\d{2}/\d{2}/\d{4})\s+"
    r"(?P<amount>\$[\d,]+\s*-\s*\$[\d,]+|Over\s+\$[\d,]+)",
    re.MULTILINE,
)


def parse_house_ptr_text(raw_text: str) -> tuple[str, list[dict[str, str]]]:
    """Strip NUL bytes and parse House PTR transaction lines; flag image scans (< 50 chars)."""
    cleaned = raw_text.replace("\x00", "")
    if len(cleaned.strip()) < 50:
        return "scanned_not_read", []
    trades: list[dict[str, str]] = []
    for match in _TRADE_RE.finditer(cleaned):
        raw_asset = " ".join(match.group("asset").split())
        owner = ""
        for code in ("SP", "JT", "DC"):
            if raw_asset.startswith(f"{code} "):
                owner = code
                raw_asset = raw_asset[len(code) + 1 :].strip()
                break
        trades.append(
            {
                "owner": owner or "Self",
                "asset": raw_asset,
                "ticker": (match.group("ticker") or "").upper(),
                "asset_type": match.group("asset_type"),
                "tx_type": " ".join(match.group("tx_type").split()),
                "tx_date": match.group("tx_date"),
                "notif_date": match.group("notif_date"),
                "amount_band": " ".join(match.group("amount").split()),
            }
        )
    return "parsed", trades


def extract_pdf_text(pdf_bytes: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def scan_house_ptrs(
    *,
    days: int = 60,
    today: dt.date | None = None,
    tickers: Sequence[str] = (),
    member_filter: str | None = None,
    limit: int = 120,
    fetch: Fetcher = _default_fetch,
    pdf_extractor: Callable[[bytes], str] = extract_pdf_text,
) -> dict[str, Any]:
    ref_day = today or dt.date.today()
    since = ref_day - dt.timedelta(days=days)
    years = sorted({since.year, ref_day.year})
    headers = {"User-Agent": "earnings-summary-research/1.0"}

    filings: list[dict[str, str]] = []
    zip_errors: list[str] = []
    for year in years:
        url = HOUSE_ZIP_URL.format(year=year)
        try:
            zbytes = fetch(url, headers)
            with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
                xml_name = next((n for n in zf.namelist() if n.lower().endswith(".xml")), None)
                if xml_name is None:
                    zip_errors.append(f"{year}FD.zip missing XML")
                    continue
                filings.extend(
                    parse_house_index_xml(
                        zf.read(xml_name), since=since, member_filter=member_filter
                    )
                )
        except (requests.RequestException, zipfile.BadZipFile, KeyError) as exc:
            zip_errors.append(f"{year}FD.zip failed: {type(exc).__name__}")

    dedup: dict[str, dict[str, str]] = {}
    for row in filings:
        dedup[f"{row['year']}:{row['doc_id']}"] = row
    ordered = sorted(dedup.values(), key=lambda r: r["filing_date"], reverse=True)
    truncated = len(ordered) > limit
    target_rows = ordered[:limit]

    wanted_tickers = {t.strip().upper() for t in tickers if t.strip()}
    trades_out: list[dict[str, Any]] = []
    scanned_unreadable: list[dict[str, str]] = []
    failed_pdfs: list[dict[str, str]] = []

    for row in target_rows:
        pdf_url = HOUSE_PTR_PDF_URL.format(year=row["year"], doc_id=row["doc_id"])
        try:
            pdf_bytes = fetch(pdf_url, headers)
            status, parsed = parse_house_ptr_text(pdf_extractor(pdf_bytes))
        except Exception as exc:
            failed_pdfs.append(
                {"doc_id": row["doc_id"], "url": pdf_url, "error": type(exc).__name__}
            )
            continue
        if status == "scanned_not_read":
            scanned_unreadable.append(
                {
                    "member": row["member"],
                    "state_dst": row["state_dst"],
                    "filing_date": row["filing_date"],
                    "doc_id": row["doc_id"],
                    "url": pdf_url,
                }
            )
            continue
        for trade in parsed:
            if wanted_tickers and trade["ticker"] not in wanted_tickers:
                continue
            trades_out.append(
                {
                    "member": row["member"],
                    "state_dst": row["state_dst"],
                    "filing_date": row["filing_date"],
                    "doc_id": row["doc_id"],
                    "url": pdf_url,
                    **trade,
                }
            )

    house_coverage = (
        "failed"
        if zip_errors and not target_rows
        else (
            "partial"
            if (zip_errors or scanned_unreadable or failed_pdfs or truncated)
            else "complete"
        )
    )
    return {
        "as_of": ref_day.isoformat(),
        "filing_window": {"since": since.isoformat(), "until": ref_day.isoformat(), "days": days},
        "years_checked": years,
        "house_receipt": {
            "filings_enumerated": len(ordered),
            "filings_fetched": len(target_rows),
            "scanned_not_read_count": len(scanned_unreadable),
            "failed_pdf_count": len(failed_pdfs),
            "truncated": truncated,
            "zip_errors": zip_errors,
            "coverage": house_coverage,
        },
        "senate_status": "not_checked_backend_blocked",
        "senate_note": (
            f"Senate eFD ({SENATE_EFD_URL}) requires the statutory prohibition-agreement POST form "
            "and Akamai Bot Manager cookies; use browser inspection for Senate PTRs or state "
            "'Senate not checked' explicitly."
        ),
        "trades": trades_out,
        "scanned_not_read": scanned_unreadable,
        "failed_pdfs": failed_pdfs,
    }


def _cross_fund_positioning(
    results: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split names that two or more managers moved into ``(consensus, divergences)``.

    Consensus is every mover on one side; a divergence has at least one buyer and one
    seller. A manager on both sides of one ticker (a CUSIP change, two share lines) shows
    no clear direction and is left out. Options never count as equity conviction.
    """
    by_ticker: dict[str, dict[str, dict[str, dict[str, str]]]] = {}
    for res in results:
        inv = cast(dict[str, Any], res.get("investor") or {})
        who = {k: str(inv.get(k) or "") for k in ("person", "firm", "style")}
        manager = str(inv.get("cik") or who["person"] or who["firm"])
        moves = cast(dict[str, list[dict[str, Any]]], res.get("moves") or {})
        for bucket in ("new", "add", "trim", "exit"):
            side = "buy" if bucket in ("new", "add") else "sell"
            for item in moves.get(bucket, []):
                sym = str(item.get("ticker") or item.get("cusip") or "")
                if item.get("kind") != "Equity" or not sym:
                    continue
                sides = by_ticker.setdefault(sym, {"buy": {}, "sell": {}})
                sides[side].setdefault(manager, {**who, "move": bucket})

    consensus: list[dict[str, Any]] = []
    divergences: list[dict[str, Any]] = []
    for sym, sides in by_ticker.items():
        buyers = [row for m, row in sides["buy"].items() if m not in sides["sell"]]
        sellers = [row for m, row in sides["sell"].items() if m not in sides["buy"]]
        if buyers and sellers:
            divergences.append({"ticker": sym, "buyers": buyers, "sellers": sellers})
        elif len(buyers) + len(sellers) >= 2:
            consensus.append(
                {
                    "ticker": sym,
                    "direction": "buying" if buyers else "selling",
                    "managers": buyers or sellers,
                }
            )
    consensus.sort(key=lambda row: (-len(row["managers"]), row["ticker"]))
    divergences.sort(key=lambda row: (-len(row["buyers"]) - len(row["sellers"]), row["ticker"]))
    return consensus, divergences


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("watchlist", help="list the curated top growth/tech/macro 13F investors")

    p13 = sub.add_parser("13f", help="fetch latest 2-quarter Form 13F moves from SEC EDGAR")
    p13.add_argument(
        "--manager",
        action="append",
        default=[],
        help="investor key, name substring, or 10-digit CIK (repeatable)",
    )
    p13.add_argument("--all", action="store_true", help="scan all watchlist investors")
    p13.add_argument("--ticker", help="filter moves to one ticker or issuer substring")
    p13.add_argument("--top", type=int, default=8, help="max rows per move bucket (default 8)")
    p13.add_argument("--no-figi", action="store_true", help="skip OpenFIGI CUSIP->ticker lookup")

    ph = sub.add_parser("house", help="scan recent U.S. House Clerk PTR disclosures")
    ph.add_argument("--days", type=int, default=60, help="filing-date lookback window (default 60)")
    ph.add_argument(
        "--ticker", action="append", default=[], help="filter to ticker(s) (repeatable)"
    )
    ph.add_argument("--member", help="filter to member name substring")
    ph.add_argument("--limit", type=int, default=120, help="max PTR PDFs to fetch (default 120)")

    args = parser.parse_args(argv)
    if args.command == "watchlist":
        print(json.dumps([asdict(inv) for inv in load_watchlist()], indent=2))
        return 0

    if args.command == "13f":
        watchlist = load_watchlist()
        managers = resolve_managers(watchlist, args.manager, select_all=args.all)
        headers = {"User-Agent": edgar_user_agent(), "Accept-Encoding": "gzip, deflate"}
        results: list[dict[str, Any]] = []
        for inv in managers:
            try:
                results.append(
                    scan_manager_13f(
                        inv,
                        headers=headers,
                        top_n=args.top,
                        ticker_filter=args.ticker,
                        use_figi=not args.no_figi,
                    )
                )
            except Exception as exc:
                results.append(
                    {
                        "investor": asdict(inv),
                        "coverage": "failed",
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                )
        consensus, divergences = _cross_fund_positioning(results)
        out = {
            "as_of": dt.date.today().isoformat(),
            "managers_requested": len(managers),
            "consensus": consensus,
            "divergences": divergences,
            "results": results,
        }
        print(json.dumps(out, indent=2))
        return 0

    report = scan_house_ptrs(
        days=args.days,
        tickers=args.ticker,
        member_filter=args.member,
        limit=args.limit,
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
