"""Cross-Artifact Cohesion Layer: audits consistency across DCF, pre-earnings brief,
post-earnings readout, and research memo for one ticker without altering brief formats.

Tier-1 (``check_cohesion``) runs purely deterministic code checks (``C1``–``C6``, ``C10``)
with zero LLM calls and zero raw SQL (all reads/writes go through ``KernelStore``).
Tier-2 (``grade_cohesion``) builds a compact, blind cross-artifact packet (``packet_cohesion``),
fails fast on Tier-1 blocks without calling the LLM, grades the 5 weighted facets (0.00–1.00,
0.85 pass threshold, 0.50 facet floor) against ``evals/rubrics/cohesion.md`` via
``judge.run_blind_judge`` (verifying verbatim quotes from both cited artifacts and downgrading
same-family judges so they never emit ``coherent``), and stores a ``runs`` row
(``job = "cohesion_grade"``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from kernel import (
    artifacts,
    dcf,
    dcf_history,
    dcf_judge,
    judge,
    loop,
    modeleval,
    prebrief,
    valuation,
)
from kernel.issuers import kernel_ticker
from kernel.judge import Ask, is_number
from kernel.store import KernelStore

JOB = "cohesion_grade"
RUBRIC = Path(__file__).resolve().parent / "evals" / "rubrics" / "cohesion.md"
PASS_MARK = judge.PASS_MARK
SEVERITIES = judge.SEVERITIES
STALE_PRICE_DAYS = 7
ARTIFACT_CHAR_BUDGET = 25_000
PACKET_CHARS = 180_000
BRIEF_KINDS = ("pre_earnings_brief", "post_earnings_readout", "research_memo")
ALL_ARTIFACTS = ("dcf", *BRIEF_KINDS)
_ARTIFACT_ALIASES = {
    "dcf": "dcf",
    "model": "dcf",
    "pre_earnings_brief": "pre_earnings_brief",
    "prebrief": "pre_earnings_brief",
    "pre_brief": "pre_earnings_brief",
    "post_earnings_readout": "post_earnings_readout",
    "readout": "post_earnings_readout",
    "research_memo": "research_memo",
    "research": "research_memo",
    "memo": "research_memo",
}
RELEASE_DOC_KINDS = frozenset(prebrief.RELEASE_KINDS)
CALL_DOC_KINDS = frozenset({"earnings_call", "ir_transcript", "ir_presentation"})
_SERIES_CITE = re.compile(r"\[s:(\d+)\]")
_FACT_CITE = re.compile(r"\[f:(\d+)\]")
_PASSAGE_CITE = re.compile(r"\[p:(\d+)\]")
# Only an explicit header marker on the opening lines marks a retrospective brief; a mid-prose
# mention of "hindsight" or "retrospective" must never disable C5.
_RETROSPECTIVE_TAG = re.compile(
    r"^\s*(?:\[retrospective\]|retrospective\s*:)", re.IGNORECASE | re.MULTILINE
)
_VALUATION_PRICE_DATE = re.compile(r"\(price of (\d{4}-\d{2}-\d{2})\)")
_BASIS_DISCLOSURE = re.compile(
    r"\b(?:basis[- ]break|basis\s+(?:change|shift|mismatch|difference|disclosure)|"
    r"definition\s+(?:change|break|shift)|reclassif\w+|not\s+(?:directly\s+)?comparable|"
    r"non[- ]comparable|reconcil\w+|different\s+bas(?:is|es)|separate\s+bas(?:is|es)|"
    r"accounting\s+break|bridge\s+(?:from|between)|(?:sbc|d&a)\s+bridge|"
    r"excluding\s+(?:sbc|d&a|stock[- ]based)\s+of|difference\s+is\s+(?:sbc|d&a|stock))\b",
    re.IGNORECASE,
)
_INLINE_BASIS_TAG = re.compile(
    r"\((?:non[- ]?gaap|gaap|adjusted|ex[- ]?(?:sbc|d&a))\)", re.IGNORECASE
)
_COMPARISON_VERB = re.compile(
    r"\b(?:from\b.{0,80}\bto\b|expanded\s+from|contracted\s+from|rose\s+from|fell\s+from|"
    r"increased\s+from|decreased\s+from|grew\s+from|declined\s+from|up\s+from|down\s+from|"
    r"improved\s+from|dropped\s+from|jumped\s+from|compared\s+(?:to|with)|versus|vs\.?)\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT = re.compile(r"(?<!\bvs\.)(?<=[.!?])\s+|\n+", re.IGNORECASE)


def rubric() -> tuple[str, float, dict[str, float]]:
    """The cohesion rubric text, pass threshold, and facet weights."""
    return judge.weighted_rubric(RUBRIC)


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _iso_date(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()[:10]
    try:
        dt.date.fromisoformat(s)
        return s
    except ValueError:
        return None


def _parse_citations_json(raw: Any) -> list[dict[str, Any]]:
    try:
        loaded: object = json.loads(str(raw or "[]"))
    except ValueError:
        return []
    if not isinstance(loaded, list):
        return []
    return [cast(dict[str, Any], x) for x in cast(list[Any], loaded) if isinstance(x, dict)]


# --- Tier-1 deterministic types --------------------------------------------------------------


@dataclass(frozen=True)
class CohesionFinding:
    id: str  # C1..C6, C10
    severity: str  # block, banner, flag
    artifacts: tuple[str, ...]
    words: str
    detail: Mapping[str, Any] = field(default_factory=lambda: dict[str, Any]())

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "severity": self.severity,
            "artifacts": list(self.artifacts),
            "words": self.words,
        }
        return out | ({"detail": dict(self.detail)} if self.detail else {})

    def __str__(self) -> str:
        where = ", ".join(self.artifacts[:4]) + (
            f" and {n} more" if (n := len(self.artifacts) - 4) > 0 else ""
        )
        return f"{self.severity} {self.id}: {self.words}" + (f" ({where})" if where else "")


@dataclass(frozen=True)
class CohesionReport:
    ticker: str
    as_of: str
    findings: tuple[CohesionFinding, ...]
    artifacts_checked: Mapping[str, Any] = field(default_factory=lambda: dict[str, Any]())

    @property
    def blocks(self) -> list[CohesionFinding]:
        return [f for f in self.findings if f.severity == "block"]

    @property
    def banners(self) -> list[CohesionFinding]:
        return [f for f in self.findings if f.severity == "banner"]

    @property
    def flags(self) -> list[CohesionFinding]:
        return [f for f in self.findings if f.severity == "flag"]

    @property
    def ok(self) -> bool:
        return not self.blocks

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "as_of": self.as_of,
            "ok": self.ok,
            "counts": {
                "block": len(self.blocks),
                "banner": len(self.banners),
                "flag": len(self.flags),
            },
            "artifacts_checked": dict(self.artifacts_checked),
            "findings": [f.as_dict() for f in self.findings],
        }


# --- Helpers for loading artifacts and citations ---------------------------------------------


def _latest_briefs(store: KernelStore, issuer_id: int | None) -> dict[str, sqlite3.Row]:
    if issuer_id is None:
        return {}
    out: dict[str, sqlite3.Row] = {}
    for kind in BRIEF_KINDS:
        listed = store.artifacts_for(issuer_id, kind)
        if listed and (row := store.artifact_by_id(int(listed[0]["id"]))) is not None:
            out[kind] = row
    return out


def _art_label(art: sqlite3.Row) -> str:
    return f"{art['kind']}:{int(art['id'])}"


def _series_ids_in_artifact(art: sqlite3.Row) -> tuple[list[int], dict[int, dict[str, Any]]]:
    ids: list[int] = [int(m) for m in _SERIES_CITE.findall(str(art["body_md"] or ""))]
    meta: dict[int, dict[str, Any]] = {}
    for entry in _parse_citations_json(art["citations_json"]):
        for m in _SERIES_CITE.findall(str(entry.get("cite") or "")):
            ids.append(sid := int(m))
            meta[sid] = entry
    return list(dict.fromkeys(ids)), meta


def _artifact_cite_ids(art: sqlite3.Row, pattern: re.Pattern[str]) -> list[int]:
    body_ids = [int(m) for m in pattern.findall(str(art["body_md"] or ""))]
    meta_ids = [
        int(m)
        for entry in _parse_citations_json(art["citations_json"])
        for m in pattern.findall(str(entry.get("cite") or ""))
    ]
    return list(dict.fromkeys([*body_ids, *meta_ids]))


def _dcf_ids_in_artifact(
    art: sqlite3.Row,
    series_map: Mapping[int, sqlite3.Row],
    cite_meta: Mapping[int, dict[str, Any]],
) -> tuple[list[int], list[int]]:
    """Return ``(direct_dcf_run_ids, dcf_derived_series_ids)`` cited by ``art``."""
    ids, _ = _series_ids_in_artifact(art)
    direct: list[int] = []
    derived: list[int] = []
    for sid in ids:
        row = series_map.get(sid)
        key = str(
            row["series_key"] if row is not None else cite_meta.get(sid, {}).get("series_key") or ""
        )
        kind = str(row["kind"]) if row is not None else ""
        if kind == "dcf" or key.startswith("dcf:"):
            direct.append(sid)
        elif kind == "valuation" and ":dcf_" in key:
            derived.append(sid)
            if row is not None:
                detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
                for inp in cast(list[Any], detail.get("inputs") or []):
                    for m in _SERIES_CITE.findall(str(inp)):
                        inp_row = series_map.get(int(m))
                        if inp_row is not None and (
                            inp_row["kind"] == "dcf"
                            or str(inp_row["series_key"]).startswith("dcf:")
                        ):
                            direct.append(int(m))
    return list(dict.fromkeys(direct)), list(dict.fromkeys(derived))


def _split_valuation_section(body: str) -> tuple[str, str]:
    if (found := valuation.HEADING_RE.search(body)) is None:
        return body, ""
    head, rest = body[: found.start()], body[found.end() :]
    nxt = rest.find("\n## ")
    val_sec, tail = (rest[:nxt], rest[nxt:]) if nxt >= 0 else (rest, "")
    return (head + "\n" + tail).strip(), val_sec.strip()


def _normalize_basis(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if low in {"gaap", "ifrs", "us_gaap", "reported_gaap", "statutory"}:
        return "gaap"
    tokens = ("non_gaap", "nongaap", "adjusted", "ex_sbc", "ex_da", "ex_d&a", "owner")
    return "non_gaap" if any(t in low for t in tokens) else None


def _metric_family(metric_key: str) -> str | None:
    low = metric_key.lower()
    for fam, needles in (
        ("gross_margin", ("gross_margin", "gross_profit")),
        ("free_cash_flow", ("free_cash_flow", "fcf")),
        ("operating_margin", ("operating_margin", "operating_income")),
        ("eps", ("eps",)),
        ("ebitda", ("ebitda",)),
    ):
        if any(n in low for n in needles):
            return fam
    return "operating_margin" if low.endswith(":ebit") else None


def _mixed_fact_families(
    fids: Sequence[int],
    facts_map: Mapping[int, sqlite3.Row],
    *,
    skip_tagged_claims: bool = False,
    row_text: str = "",
) -> list[str]:
    has_inline_tag = skip_tagged_claims and bool(_INLINE_BASIS_TAG.search(row_text))
    by_family: dict[str, set[str]] = {}
    for fid in fids:
        frow = facts_map.get(fid)
        if frow is None or (has_inline_tag and str(frow["kind"] or "") == "management_claim"):
            continue
        fam, basis = (
            _metric_family(str(frow["metric_key"])),
            _normalize_basis(str(frow["basis"] or "")),
        )
        if fam and basis:
            by_family.setdefault(fam, set()).add(basis)
    return [fam for fam, bset in by_family.items() if len(bset) > 1]


# --- Tier-1 checks (C1-C6, C10) --------------------------------------------------------------


def _strip_working_model_section(body: str) -> str:
    """Remove only the code-rendered working-model operating-drivers section (fair value
    withheld) so C1 still hard-blocks any ungraded DCF citation in prose or approved tables."""
    from kernel import drivers as _drivers

    marker = _drivers.WORKING_MODEL_HEADING
    if marker not in body:
        return body
    pattern = re.compile(rf"(?m)^{re.escape(marker)}[ \t]*$.*?(?=^#{{1,3}}\s|\Z)", re.DOTALL)
    return pattern.sub("", body)


def _check_c1_ungraded_dcf(
    store: KernelStore,
    ticker: str,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
    cite_meta_by_art: Mapping[int, dict[int, dict[str, Any]]],
) -> list[CohesionFinding]:
    """C1 (block): Ungraded/not-cleared DCF run cited in current brief prose or citations.
    Excludes code-rendered operating paths under ``drivers.WORKING_MODEL_HEADING`` (where fair
    value per share is explicitly withheld)."""
    cleared_cache: dict[int, bool] = {}

    def run_cleared(sid: int) -> bool:
        if sid not in cleared_cache:
            cleared_cache[sid] = dcf_judge.is_run_cleared(store, ticker, sid)
        return cleared_cache[sid]

    ro_period = (
        str(briefs["post_earnings_readout"]["period_end"] or "")[:10]
        if "post_earnings_readout" in briefs
        else ""
    )
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        aid = int(art["id"])
        direct, derived = _dcf_ids_in_artifact(art, series_map, cite_meta_by_art.get(aid, {}))
        body = str(art["body_md"] or "")
        body_outside_working = _strip_working_model_section(body)
        has_working_block = body_outside_working != body
        ungraded = (
            [
                sid
                for sid in direct
                if not run_cleared(sid)
                and (not has_working_block or f"[s:{sid}]" in body_outside_working)
            ]
            if direct
            else (derived if derived and not dcf_judge.is_cleared(store, ticker) else [])
        )
        if not ungraded:
            continue
        tokens = ", ".join(f"[s:{i}]" for i in ungraded)
        pre_period = str(art["period_end"] or "")[:10]
        historical_pre = (
            str(art["kind"]) == "pre_earnings_brief"
            and bool(ro_period)
            and bool(pre_period)
            and pre_period <= ro_period
        )
        findings.append(
            CohesionFinding(
                "C1",
                "flag" if historical_pre else "block",
                (_art_label(art), *(f"dcf:[s:{i}]" for i in ungraded)),
                f"{art['kind']} ({art['period_end']}) cites ungraded/not-cleared DCF {tokens}",
                detail={"artifact_id": aid, "cited_dcf_ids": ungraded},
            )
        )
    return findings


def _check_c2_snapshot_parity(
    ticker: str,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
    cite_meta_by_art: Mapping[int, dict[int, dict[str, Any]]],
) -> list[CohesionFinding]:
    """C2 (block): Structured single-snapshot parity within each artifact (DCF, spot price, peers)."""
    findings: list[CohesionFinding] = []
    price_key = f"price:{ticker}"

    def is_peer(row: sqlite3.Row) -> bool:
        skey = str(row["series_key"])
        return "peer_forward_pe_median" in skey or (
            skey.endswith(":forward_pe") and str(row["ticker"]) != ticker
        )

    def rows_for(sids: Sequence[int]) -> list[sqlite3.Row]:
        return [
            series_map[s] for s in sids if s in series_map and is_number(series_map[s]["value"])
        ]

    for art in briefs.values():
        aid, label = int(art["id"]), _art_label(art)
        direct_dcf, _ = _dcf_ids_in_artifact(art, series_map, cite_meta_by_art.get(aid, {}))
        if len(direct_dcf) > 1:
            desc = ", ".join(
                f"[s:{sid}]"
                + (
                    f" ({float(series_map[sid]['value']):,.2f} on {series_map[sid]['observed_on']})"
                    if sid in series_map and is_number(series_map[sid]["value"])
                    else ""
                )
                for sid in direct_dcf
            )
            findings.append(
                CohesionFinding(
                    "C2",
                    "block",
                    (label,),
                    f"{art['kind']} cites multiple conflicting DCF runs in one artifact: {desc}",
                    detail={"artifact_id": aid, "dcf_ids": direct_dcf},
                )
            )

        main_body, val_sec = _split_valuation_section(str(art["body_md"] or ""))
        if not val_sec:
            continue
        body_rows = rows_for(list(dict.fromkeys(int(m) for m in _SERIES_CITE.findall(main_body))))
        val_rows = rows_for(list(dict.fromkeys(int(m) for m in _SERIES_CITE.findall(val_sec))))

        body_prices = [
            r for r in body_rows if r["kind"] == "price" and r["series_key"] == price_key
        ]
        val_prices = [r for r in val_rows if r["kind"] == "price" and r["series_key"] == price_key]
        price_pair = next(
            (
                (bp, vp)
                for bp in body_prices
                for vp in val_prices
                if int(bp["id"]) != int(vp["id"])
                and float(vp["value"]) > 0
                and abs(float(bp["value"]) - float(vp["value"])) / float(vp["value"]) > 0.005
            ),
            None,
        )
        if price_pair is not None:
            bp, vp = price_pair
            bv, vv = float(bp["value"]), float(vp["value"])
            findings.append(
                CohesionFinding(
                    "C2",
                    "block",
                    (label,),
                    f"{art['kind']} cites conflicting spot prices: body {bv:,.2f} "
                    f"[s:{bp['id']}] vs Valuation section {vv:,.2f} [s:{vp['id']}]",
                    detail={"body_price": bv, "valuation_price": vv},
                )
            )

        peer_pair = next(
            (
                (brow, vrow)
                for vrow in val_rows
                if is_peer(vrow)
                for brow in body_rows
                if is_peer(brow)
                and str(brow["series_key"]) == str(vrow["series_key"])
                and int(brow["id"]) != int(vrow["id"])
                and abs(float(brow["value"]) - float(vrow["value"])) > 0.1
            ),
            None,
        )
        if peer_pair is not None:
            brow, vrow = peer_pair
            bv, vv = float(brow["value"]), float(vrow["value"])
            skey = str(vrow["series_key"])
            findings.append(
                CohesionFinding(
                    "C2",
                    "block",
                    (label,),
                    f"{art['kind']} cites conflicting peer multiple for {skey}: "
                    f"body {bv:.1f}x [s:{brow['id']}] vs Valuation {vv:.1f}x [s:{vrow['id']}]",
                    detail={"series_key": skey, "body_value": bv, "valuation_value": vv},
                )
            )
    return findings


def _check_c3_superseded_lineage(
    latest_dcf: sqlite3.Row | None,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
    cite_meta_by_art: Mapping[int, dict[int, dict[str, Any]]],
) -> list[CohesionFinding]:
    """C3 (banner): Brief cites an older DCF run [s:old_id] when a newer DCF run exists."""
    if latest_dcf is None or not is_number(latest_dcf["value"]):
        return []
    latest_id, latest_val = int(latest_dcf["id"]), float(latest_dcf["value"])
    latest_date = str(latest_dcf["observed_on"])[:10]
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        meta = cite_meta_by_art.get(int(art["id"]), {})
        direct_dcf, _ = _dcf_ids_in_artifact(art, series_map, meta)
        for old_id in direct_dcf:
            if old_id == latest_id:
                continue
            old_row, old_entry = series_map.get(old_id), meta.get(old_id, {})
            old_date = (
                str(old_row["observed_on"])[:10]
                if old_row is not None
                else _iso_date(old_entry.get("observed_on")) or "unknown"
            )
            if old_row is not None and (old_date, old_id) > (latest_date, latest_id):
                continue
            raw_old_val = old_row["value"] if old_row is not None else old_entry.get("value")
            old_val = float(raw_old_val) if is_number(raw_old_val) else None
            drift_pct = (
                round(((latest_val - old_val) / old_val) * 100.0, 2)
                if old_val is not None and old_val != 0.0
                else None
            )
            findings.append(
                CohesionFinding(
                    "C3",
                    "banner",
                    (_art_label(art), f"dcf:[s:{old_id}]", f"dcf:[s:{latest_id}]"),
                    f"{art['kind']} cites superseded DCF [s:{old_id}] "
                    f"({f'{old_val:,.2f}' if old_val is not None else 'n/a'} on {old_date}) "
                    f"vs latest DCF [s:{latest_id}] ({latest_val:,.2f} on {latest_date}; "
                    f"value drift {f'{drift_pct:+.2f}%' if drift_pct is not None else 'n/a'})",
                    detail={
                        "cited_run_id": old_id,
                        "latest_run_id": latest_id,
                        "cited_date": old_date,
                        "latest_date": latest_date,
                        "cited_value": old_val,
                        "latest_value": latest_val,
                        "drift_pct": drift_pct,
                    },
                )
            )
    return findings


def _table_footnote(lines: Sequence[str], row_idx: int) -> str:
    j = row_idx + 1
    while j < len(lines) and lines[j].strip().startswith("|"):
        j += 1
    if j < len(lines) and not lines[j].strip():
        j += 1
    notes: list[str] = []
    while j < len(lines) and (s := lines[j].strip()) and not s.startswith(("#", "|")):
        notes.append(s)
        j += 1
    return " ".join(notes)


def _check_c4_basis_mixing(
    store: KernelStore,
    latest_dcf: sqlite3.Row | None,
    briefs: Mapping[str, sqlite3.Row],
) -> list[CohesionFinding]:
    """C4 (block): Structured basis-mixing check across DCF history rows and brief facts."""
    findings: list[CohesionFinding] = []
    if latest_dcf is not None:
        hist = cast(dict[str, Any], json.loads(latest_dcf["detail_json"] or "{}")).get("history")
        if isinstance(hist, dict):
            hist_dict = cast(dict[str, Any], hist)
            breaks = cast(list[dict[str, Any]], hist_dict.get("breaks") or [])
            rows = cast(list[dict[str, Any]], hist_dict.get("rows") or [])
            disclosed = [r for r in rows if any(dcf_history.break_names_row(b, r) for b in breaks)]
            # A ratio or growth row also cites the disclosed row's facts; only those are excused.
            disclosed_metrics = {str(r["metric"]) for r in disclosed if r.get("metric")}
            hist_fids = sorted(
                {
                    int(m)
                    for r in rows
                    for cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values()
                    for cite in cast(list[str], cell.get("cites") or [])
                    for m in _FACT_CITE.findall(str(cite))
                }
            )
            hist_facts = (
                {int(f["id"]): f for f in store.facts_by_id(hist_fids)} if hist_fids else {}
            )
            for r in rows:
                rkey = str(r.get("key") or "")
                if r in disclosed:
                    continue
                cells = [
                    c
                    for c in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values()
                    if c.get("value") is not None
                ]
                bases = {b for c in cells if (b := _normalize_basis(str(c.get("basis") or "")))} | {
                    fb
                    for c in cells
                    for cite in cast(list[str], c.get("cites") or [])
                    for m in _FACT_CITE.findall(str(cite))
                    if (frow := hist_facts.get(int(m))) is not None
                    and str(frow["metric_key"]) not in disclosed_metrics
                    and (fb := _normalize_basis(str(frow["basis"] or "")))
                }
                defs = {str(c["definition_id"]) for c in cells if c.get("definition_id")}
                if len(bases) > 1 or len(defs) > 1:
                    why = (
                        f"bases {sorted(bases)}"
                        if len(bases) > 1
                        else f"definitions {sorted(defs)}"
                    )
                    findings.append(
                        CohesionFinding(
                            "C4",
                            "block",
                            (f"dcf:[s:{int(latest_dcf['id'])}]", f"run:history:{rkey}"),
                            f"DCF history row {rkey!r} mixes incompatible {why} without a basis-break disclosure",
                            detail={"row": rkey, "bases": sorted(bases), "defs": sorted(defs)},
                        )
                    )

    brief_fids = sorted(
        {int(m) for a in briefs.values() for m in _FACT_CITE.findall(str(a["body_md"] or ""))}
    )
    brief_facts = {int(f["id"]): f for f in store.facts_by_id(brief_fids)} if brief_fids else {}
    for art in briefs.values():
        lines, label = str(art["body_md"] or "").splitlines(), _art_label(art)
        art_flagged = False
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if _BASIS_DISCLOSURE.search(stripped + " " + _table_footnote(lines, idx)):
                continue
            mixed = _mixed_fact_families(
                [int(m) for m in _FACT_CITE.findall(stripped)],
                brief_facts,
                skip_tagged_claims=True,
                row_text=" ".join(cells[1:]),
            )
            if mixed:
                findings.append(
                    CohesionFinding(
                        "C4",
                        "block",
                        (label,),
                        f"{art['kind']} table row mixes GAAP and non-GAAP/adjusted facts for "
                        f"{', '.join(mixed)} without a basis-break disclosure",
                        detail={"artifact_id": int(art["id"]), "metrics": mixed},
                    )
                )
                art_flagged = True
                break
        if art_flagged:
            continue
        prose = "\n".join(ln for ln in lines if not ln.strip().startswith("|"))
        for sent in _SENTENCE_SPLIT.split(prose):
            s = sent.strip()
            if not s or _BASIS_DISCLOSURE.search(s) or not _COMPARISON_VERB.search(s):
                continue
            sent_fids = [int(m) for m in _FACT_CITE.findall(s)]
            if len(sent_fids) >= 2 and (mixed := _mixed_fact_families(sent_fids, brief_facts)):
                findings.append(
                    CohesionFinding(
                        "C4",
                        "block",
                        (label,),
                        f"{art['kind']} compares mixed-basis facts ({', '.join(mixed)}) "
                        "in one sentence without a basis-break disclosure",
                        detail={"artifact_id": int(art["id"]), "metrics": mixed},
                    )
                )
                break
    return findings


def _release_cutoff_for_period(store: KernelStore, issuer_id: int, period_end: str) -> str | None:
    """Earliest earnings release date for ``period_end``, aligned with ``prebrief._release_cutoff``."""
    dates: list[str] = []
    if rel_day := prebrief._release_cutoff(store, issuer_id, period_end):  # pyright: ignore[reportPrivateUsage]
        dates.append(rel_day.isoformat())
    for doc in store.period_documents(issuer_id, period_end):
        if str(doc["kind"] or "") in CALL_DOC_KINDS and (d := _iso_date(doc["filed_at"])):
            dates.append(d)
    if dates:
        return min(dates)
    for ro in store.artifacts_for(issuer_id, "post_earnings_readout"):
        if str(ro["period_end"] or "")[:10] == period_end[:10] and (
            d := _iso_date(ro["created_at"])
        ):
            return d
    return None


def _check_c5_prebrief_cutoff(
    store: KernelStore,
    issuer_id: int | None,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
) -> list[CohesionFinding]:
    """C5 (block on active pre-brief; flag on superseded prior-quarter pre-brief):
    pre_earnings_brief cites facts/documents/prices dated after earnings release."""
    if issuer_id is None:
        return []
    active_pre = briefs.get("pre_earnings_brief")
    active_pre_id = int(active_pre["id"]) if active_pre is not None else None
    active_pre_period = str(active_pre["period_end"] or "")[:10] if active_pre is not None else None
    ro_period = (
        str(briefs["post_earnings_readout"]["period_end"] or "")[:10]
        if "post_earnings_readout" in briefs
        else ""
    )
    active_already_printed = bool(
        ro_period and active_pre_period and active_pre_period <= ro_period
    )
    candidates: list[tuple[sqlite3.Row, str]] = (
        [(active_pre, "flag" if active_already_printed else "block")]
        if active_pre is not None
        else []
    )
    if ro_period and ro_period != active_pre_period:
        for row in store.artifacts_for(issuer_id, "pre_earnings_brief"):
            if str(row["period_end"] or "")[:10] == ro_period and int(row["id"]) != active_pre_id:
                if (full := store.artifact_by_id(int(row["id"]))) is not None:
                    candidates.append((full, "flag"))
                break

    findings: list[CohesionFinding] = []
    for pre, severity in candidates:
        body = str(pre["body_md"] or "")
        if _RETROSPECTIVE_TAG.search("\n".join(body.splitlines()[:3])):
            continue
        period = _iso_date(pre["period_end"])
        if (
            period is None
            or (cutoff := _release_cutoff_for_period(store, issuer_id, period)) is None
        ):
            continue
        offenders: list[str] = []
        sids, cite_meta = _series_ids_in_artifact(pre)
        missing_sids = [sid for sid in sids if sid not in series_map]
        extra_series = (
            {int(r["id"]): r for r in store.series_by_id(missing_sids)} if missing_sids else {}
        )
        for sid in sids:
            srow = series_map.get(sid) or extra_series.get(sid)
            obs = _iso_date(
                srow["observed_on"]
                if srow is not None
                else cite_meta.get(sid, {}).get("observed_on")
            )
            if obs is not None and obs > cutoff:
                offenders.append(f"[s:{sid}] observed {obs}")

        fids, pids = _artifact_cite_ids(pre, _FACT_CITE), _artifact_cite_ids(pre, _PASSAGE_CITE)
        facts_map = {int(f["id"]): f for f in store.facts_by_id(fids)} if fids else {}
        passages_map = {int(p["id"]): p for p in store.passages(ids=pids)} if pids else {}
        doc_ids = sorted(
            {
                int(r["document_id"])
                for r in (*facts_map.values(), *passages_map.values())
                if r["document_id"] is not None
            }
        )
        docs_map = {int(d["id"]): d for d in store.documents_by_id(doc_ids)} if doc_ids else {}

        for fid in fids:
            if (frow := facts_map.get(fid)) is None:
                continue
            doc = (
                docs_map.get(int(frow["document_id"])) if frow["document_id"] is not None else None
            )
            filed = _iso_date(doc["filed_at"]) if doc is not None else None
            if filed is not None and filed > cutoff:
                offenders.append(f"[f:{fid}] filed {filed}")
            elif _iso_date(frow["period_end"]) == period and str(frow["kind"]) == "reported":
                offenders.append(f"[f:{fid}] reported for {period}")
        for pid in pids:
            prow = passages_map.get(pid)
            doc = docs_map.get(int(prow["document_id"])) if prow is not None else None
            if doc is None:
                continue
            filed, d_kind = _iso_date(doc["filed_at"]), str(doc["kind"] or "")
            if filed is not None and filed > cutoff:
                offenders.append(f"[p:{pid}] doc filed {filed}")
            elif _iso_date(doc["period_end"]) == period and d_kind in (
                RELEASE_DOC_KINDS | CALL_DOC_KINDS
            ):
                offenders.append(f"[p:{pid}] {d_kind} for {period}")
        if offenders:
            findings.append(
                CohesionFinding(
                    "C5",
                    severity,
                    (_art_label(pre),),
                    f"pre_earnings_brief ({period}) cites evidence dated after release cutoff "
                    f"{cutoff}: {', '.join(offenders[:5])}",
                    detail={"period_end": period, "release_cutoff": cutoff, "offenders": offenders},
                )
            )
    return findings


def _is_non_trading_day(day: dt.date, *, currency: str = "USD") -> str | None:
    if day.weekday() in (5, 6):
        return "Saturday" if day.weekday() == 5 else "Sunday"
    holidays = {(1, 1): "New Year's Day", (12, 25): "Christmas Day"}
    if currency.upper() == "USD":
        holidays[(7, 4)] = "US Independence Day"
    return holidays.get((day.month, day.day))


def _dcf_price_date(
    store: KernelStore, latest_dcf: sqlite3.Row, series_map: Mapping[int, sqlite3.Row]
) -> tuple[str | None, str]:
    detail = cast(dict[str, Any], json.loads(latest_dcf["detail_json"] or "{}"))
    inputs, source = (
        cast(dict[str, Any], detail.get("inputs") or {}),
        cast(dict[str, Any], detail.get("source") or {}),
    )
    currency = str(latest_dcf["currency"] or inputs.get("currency") or "USD")
    for candidate in (source.get("price_observed_on"), inputs.get("price_date")):
        if d := _iso_date(candidate):
            return d, currency
    for sid_str in _SERIES_CITE.findall(json.dumps(source)):
        row = series_map.get(sid := int(sid_str)) or next(iter(store.series_by_id([sid])), None)
        if row is not None and row["kind"] == "price" and (d := _iso_date(row["observed_on"])):
            return d, str(row["currency"] or currency)
    return _iso_date(latest_dcf["observed_on"]), currency


def _brief_price_date(
    ticker: str, art: sqlite3.Row, series_map: Mapping[int, sqlite3.Row]
) -> tuple[str | None, str]:
    sids, _ = _series_ids_in_artifact(art)
    price_key = f"price:{ticker}"
    for sid in sids:
        row = series_map.get(sid)
        if (
            row is not None
            and row["kind"] == "price"
            and row["series_key"] == price_key
            and (d := _iso_date(row["observed_on"]))
        ):
            return d, str(row["currency"] or "USD")
    if m := _VALUATION_PRICE_DATE.search(str(art["body_md"] or "")):
        return m.group(1), "USD"
    val_dates = [
        d
        for sid in sids
        if (row := series_map.get(sid)) is not None
        and row["kind"] == "valuation"
        and (d := _iso_date(row["observed_on"])) is not None
    ]
    return (max(val_dates), "USD") if val_dates else (None, "USD")


def _check_c6_price_dates(
    store: KernelStore,
    ticker: str,
    as_of: str,
    latest_dcf: sqlite3.Row | None,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
) -> list[CohesionFinding]:
    """C6 (flag): Weekend/non-trading-day price date or >7-day divergence DCF vs brief snapshot."""
    findings: list[CohesionFinding] = []
    seen_bad: set[tuple[str, str]] = set()

    def check_day(where: str, date_str: str | None, currency: str) -> None:
        if not date_str or (where, date_str) in seen_bad:
            return
        if reason := _is_non_trading_day(dt.date.fromisoformat(date_str), currency=currency):
            seen_bad.add((where, date_str))
            findings.append(
                CohesionFinding(
                    "C6",
                    "flag",
                    (where,),
                    f"Price date {date_str} falls on a non-trading day ({reason})",
                    detail={"date": date_str, "reason": reason},
                )
            )

    for prow in store.series(f"price:{ticker}", end=as_of, latest_only=True):
        check_day(
            f"price:[s:{int(prow['id'])}]",
            _iso_date(prow["observed_on"]),
            str(prow["currency"] or "USD"),
        )

    dcf_date: str | None = None
    if latest_dcf is not None:
        dcf_date, dcf_ccy = _dcf_price_date(store, latest_dcf, series_map)
        check_day(f"dcf:[s:{int(latest_dcf['id'])}]", dcf_date, dcf_ccy)

    for art in briefs.values():
        b_date, b_ccy = _brief_price_date(ticker, art, series_map)
        label = _art_label(art)
        check_day(label, b_date, b_ccy)
        if (
            dcf_date
            and b_date
            and (gap := abs((dt.date.fromisoformat(b_date) - dt.date.fromisoformat(dcf_date)).days))
            > STALE_PRICE_DAYS
        ):
            findings.append(
                CohesionFinding(
                    "C6",
                    "flag",
                    (f"dcf:[s:{int(latest_dcf['id'])}]" if latest_dcf else "dcf", label),
                    f"Stale price date divergence of {gap} calendar days between DCF "
                    f"({dcf_date}) and {art['kind']} valuation snapshot ({b_date})",
                    detail={
                        "dcf_price_date": dcf_date,
                        "brief_price_date": b_date,
                        "gap_days": gap,
                    },
                )
            )
    return findings


def _dcf_prose_texts(latest_dcf: sqlite3.Row) -> list[str]:
    """Every prose, ``why`` record, and ``review_reasons`` string on ``latest_dcf``."""
    detail = cast(dict[str, Any], json.loads(latest_dcf["detail_json"] or "{}"))
    ap = cast(
        dict[str, Any],
        cast(dict[str, Any], detail.get("source") or {}).get("assumption_pass") or {},
    )
    prose = cast(dict[str, Any], ap.get("prose") or {})
    parts = [
        str(val)
        for k in ("narrative", "reasoning", "consensus_comparison", "main_risks")
        if isinstance(val := (prose.get(k) or ap.get(k)), str) and val.strip()
    ]
    if isinstance(ap.get("review_reasons"), dict):
        parts += [
            v
            for v in cast(dict[str, Any], ap["review_reasons"]).values()
            if isinstance(v, str) and v.strip()
        ]
    if isinstance(ap.get("why"), dict):
        parts += [
            v
            for rec in cast(dict[str, Any], ap["why"]).values()
            if isinstance(rec, dict)
            for v in cast(dict[str, Any], rec).values()
            if isinstance(v, str) and v.strip()
        ]
    return parts


def _check_c10_hygiene(
    latest_dcf: sqlite3.Row | None, briefs: Mapping[str, sqlite3.Row]
) -> list[CohesionFinding]:
    """C10 (block): Hygiene scan across briefs and DCF prose/why/review_reasons via ``artifacts``."""
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        if leaks := artifacts.hygiene_leaks(
            str(art["body_md"] or ""), check_headings_and_tables=True
        ):
            findings.append(
                CohesionFinding(
                    "C10",
                    "block",
                    (_art_label(art),),
                    f"{art['kind']} leaks internal tokens/artifacts into rendered prose: {', '.join(leaks[:6])}",
                    detail={"artifact_id": int(art["id"]), "leaks": leaks},
                )
            )
    if (
        latest_dcf is not None
        and (parts := _dcf_prose_texts(latest_dcf))
        and (leaks := artifacts.hygiene_leaks("\n".join(parts), check_headings_and_tables=False))
    ):
        findings.append(
            CohesionFinding(
                "C10",
                "block",
                (f"dcf:[s:{int(latest_dcf['id'])}]",),
                f"DCF assumption prose leaks internal tokens/artifacts: {', '.join(leaks[:6])}",
                detail={"dcf_id": int(latest_dcf["id"]), "leaks": leaks},
            )
        )
    return findings


def check_cohesion(store: KernelStore, ticker: str, *, on: str | None = None) -> CohesionReport:
    """Run all Tier-1 deterministic cross-artifact cohesion checks (``C1``–``C6``, ``C10``)."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    issuer_id = store.issuer_id(ticker)
    latest_dcf = dcf.latest(store, ticker, end=as_of)
    briefs = _latest_briefs(store, issuer_id)

    all_sids: set[int] = set()
    cite_meta_by_art: dict[int, dict[int, dict[str, Any]]] = {}
    for art in briefs.values():
        sids, meta = _series_ids_in_artifact(art)
        all_sids.update(sids)
        cite_meta_by_art[int(art["id"])] = meta
    series_map = {int(r["id"]): r for r in store.series_by_id(sorted(all_sids))} if all_sids else {}
    extra_sids = {
        int(m)
        for row in series_map.values()
        if row["kind"] == "valuation" and ":dcf_" in str(row["series_key"])
        for inp in cast(list[Any], json.loads(row["detail_json"] or "{}").get("inputs") or [])
        for m in _SERIES_CITE.findall(str(inp))
        if int(m) not in series_map
    }
    for r in store.series_by_id(sorted(extra_sids)) if extra_sids else ():
        series_map[int(r["id"])] = r

    findings: list[CohesionFinding] = [
        *_check_c1_ungraded_dcf(store, ticker, briefs, series_map, cite_meta_by_art),
        *_check_c2_snapshot_parity(ticker, briefs, series_map, cite_meta_by_art),
        *_check_c3_superseded_lineage(latest_dcf, briefs, series_map, cite_meta_by_art),
        *_check_c4_basis_mixing(store, latest_dcf, briefs),
        *_check_c5_prebrief_cutoff(store, issuer_id, briefs, series_map),
        *_check_c6_price_dates(store, ticker, as_of, latest_dcf, briefs, series_map),
        *_check_c10_hygiene(latest_dcf, briefs),
    ]
    checked: dict[str, Any] = {
        "dcf": (
            {
                "id": int(latest_dcf["id"]),
                "observed_on": str(latest_dcf["observed_on"])[:10],
                "value": float(latest_dcf["value"]) if is_number(latest_dcf["value"]) else None,
                "cleared": dcf_judge.is_run_cleared(store, ticker, int(latest_dcf["id"])),
            }
            if latest_dcf is not None
            else None
        ),
        **{
            k: (
                {"id": int(briefs[k]["id"]), "period_end": _iso_date(briefs[k]["period_end"])}
                if k in briefs
                else None
            )
            for k in BRIEF_KINDS
        },
    }
    return CohesionReport(ticker, as_of, tuple(findings), checked)


# --- Tier-2 Cross-Artifact LLM Judge ---------------------------------------------------------


@dataclass(frozen=True)
class CohesionPacket:
    ticker: str
    as_of: str
    text: str
    artifact_texts: Mapping[str, str]
    artifacts_checked: Mapping[str, Any]
    report: CohesionReport | None


def _active_tier2_briefs(briefs: Mapping[str, sqlite3.Row]) -> dict[str, sqlite3.Row]:
    """Briefs evaluated by Tier-2 blind judging: omits already-printed historical pre-briefs
    (``pre_period <= readout_period`` when no upcoming pre-brief exists) so dead prior-quarter
    pre-briefs stay surfaced as Tier-1 flags without triggering false active Tier-2 P0s."""
    ro = briefs.get("post_earnings_readout")
    pre = briefs.get("pre_earnings_brief")
    ro_period = str(ro["period_end"] or "")[:10] if ro is not None else ""
    pre_period = str(pre["period_end"] or "")[:10] if pre is not None else ""
    drop_pre = bool(ro_period and pre_period and pre_period <= ro_period)
    return {k: v for k, v in briefs.items() if not (drop_pre and k == "pre_earnings_brief")}


def _artifact_authorship(
    store: KernelStore, ticker: str, *, on: str | None = None
) -> tuple[list[str], bool]:
    """Return ``(known_author_models, has_unknown_author)`` across the latest DCF and briefs."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    found: list[str] = []
    has_unknown = False
    if (latest_dcf := dcf.latest(store, ticker, end=as_of)) is not None:
        if dcf_wrote := dcf_judge.authors(store, latest_dcf):
            found.extend(dcf_wrote)
        else:
            has_unknown = True
    for art in _active_tier2_briefs(_latest_briefs(store, store.issuer_id(ticker))).values():
        model = str(art["model"] or "").strip()
        if model and judge.family(model) in judge.ORDER:
            found.append(model)
        else:
            has_unknown = True
    return list(dict.fromkeys(found)), has_unknown


def artifact_authors(store: KernelStore, ticker: str, *, on: str | None = None) -> list[str]:
    """Every known author model recorded on the latest DCF and latest briefs for ``ticker``."""
    return _artifact_authorship(store, ticker, on=on)[0]


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2 - 40
    return (
        text[:half].rstrip() + "\n\n[... trimmed for packet budget ...]\n\n" + text[-half:].lstrip()
    )


def _dcf_summary_text(
    store: KernelStore, ticker: str, row: sqlite3.Row, strip_list: Sequence[str]
) -> str:
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    scenarios = cast(dict[str, Any], detail.get("scenarios") or {})
    source = cast(dict[str, Any], detail.get("source") or {})
    cleared = dcf_judge.is_run_cleared(store, ticker, int(row["id"]))

    def dump(obj: object) -> str:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True)

    lines: list[str] = [
        f"DCF run: [s:{int(row['id'])}], engine={detail.get('engine')}, "
        f"observed_on={str(row['observed_on'])[:10]}, inputs_as_of={dcf.inputs_as_of(row)}, "
        f"clearance={'cleared' if cleared else 'ungraded_or_pending'}",
        f"Headline value per share: {row['value']} {row['currency'] or ''}".strip(),
    ]
    if scenarios:
        lines.append("Scenarios: " + dump(scenarios))
    out_keys = (
        "value_per_share",
        "wacc",
        "cost_of_equity",
        "pv_flows_m",
        "pv_terminal_m",
        "operating_value_m",
        "equity_value_m",
    )
    if key_outputs := {k: outputs[k] for k in out_keys if k in outputs}:
        lines.append("Key outputs: " + dump(key_outputs))
    if isinstance(outputs.get("exit"), dict):
        exit_keys = ("irr", "irr_reason", "exit_multiple", "holding_years", "exit_equity_m")
        exit_summary = {
            case: {
                h: {k: v for k, v in cast(dict[str, Any], e).items() if k in exit_keys}
                for h, e in sorted(cast(dict[str, Any], horizons).items())
                if isinstance(e, dict)
            }
            for case, horizons in sorted(cast(dict[str, Any], outputs["exit"]).items())
            if isinstance(horizons, dict)
        }
        lines.append("Exit IRR (Y5/Y10): " + dump(exit_summary))
    if key_inputs := {k: inputs[k] for k in sorted(inputs) if not k.startswith("_")}:
        lines.append("Key levers & inputs: " + dump(key_inputs))
    if isinstance(detail.get("history"), dict):
        hist = cast(dict[str, Any], detail["history"])
        cols = cast(list[str], hist.get("columns") or [])
        hist_rows = [
            {
                "key": r.get("key"),
                "unit": r.get("unit"),
                "cells": {
                    c: cast(dict[str, Any], r.get("cells") or {})[c].get("value")
                    for c in cols
                    if c in cast(dict[str, Any], r.get("cells") or {})
                },
            }
            for r in cast(list[dict[str, Any]], hist.get("rows") or [])[:15]
        ]
        lines.append(
            "Historicals summary: "
            + json.dumps(
                {"columns": cols, "breaks": hist.get("breaks") or [], "rows": hist_rows},
                ensure_ascii=False,
            )
        )
    ap = cast(dict[str, Any], source.get("assumption_pass") or {})
    prose = cast(dict[str, Any], ap.get("prose") or {})
    for k in ("narrative", "reasoning", "consensus_comparison", "main_risks"):
        if isinstance(val := (prose.get(k) or ap.get(k)), str) and val.strip():
            lines.append(f"Assumption {k}: {_norm_ws(val)}")
    return _trim(judge.strip_models("\n".join(lines), strip_list), ARTIFACT_CHAR_BUDGET)


def packet_cohesion(
    store: KernelStore,
    ticker: str,
    *,
    on: str | None = None,
    gate: bool = True,
    judge_model: str | None = None,
) -> CohesionPacket:
    """Build a compact, blind cross-artifact packet combining DCF + 3 briefs + Tier-1 findings."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    strip_list = [
        *artifact_authors(store, ticker, on=as_of),
        *([judge_model] if judge_model else []),
    ]
    latest_dcf = dcf.latest(store, ticker, end=as_of)
    briefs = _latest_briefs(store, store.issuer_id(ticker))
    tier2_briefs = _active_tier2_briefs(briefs)
    report = check_cohesion(store, ticker, on=as_of) if gate else None

    artifact_texts: dict[str, str] = {}
    sections: list[str] = [f"Company: {ticker}. Cross-artifact cohesion review date: {as_of}."]
    if latest_dcf is not None:
        artifact_texts["dcf"] = dcf_txt = _dcf_summary_text(store, ticker, latest_dcf, strip_list)
        sections += ["", "## Artifact: dcf", dcf_txt]
    for kind in BRIEF_KINDS:
        if (art := tier2_briefs.get(kind)) is None:
            continue
        artifact_texts[kind] = cleaned = _trim(
            judge.strip_models(str(art["body_md"] or ""), strip_list), ARTIFACT_CHAR_BUDGET
        )
        sections += [
            "",
            f"## Artifact: {kind} (id={int(art['id'])}, period_end={_iso_date(art['period_end'])})",
            cleaned,
        ]
    if report is not None:
        sections += ["", "## Tier-1 deterministic findings (facts from code)"]
        sections.extend(f"- {f}" for f in report.findings) if report.findings else sections.append(
            "- No Tier-1 findings."
        )
    checked = (
        report.artifacts_checked
        if report is not None
        else {
            "dcf": int(latest_dcf["id"]) if latest_dcf is not None else None,
            **{k: int(briefs[k]["id"]) if k in briefs else None for k in BRIEF_KINDS},
        }
    )
    return CohesionPacket(ticker, as_of, "\n".join(sections), artifact_texts, checked, report)


def _canonical_artifact(name: Any, available: Mapping[str, str]) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    raw = name.strip().lower()
    mapped = _ARTIFACT_ALIASES.get(raw) or _ARTIFACT_ALIASES.get(raw.split(":", 1)[0])
    return mapped if mapped in available else None


def _quote_in_text(text: str, quote: str) -> bool:
    needle = _norm_ws(quote)
    return len(needle) >= 3 and needle in _norm_ws(text)


def parse_cohesion(
    p: CohesionPacket, text: str, dimensions: Sequence[str]
) -> tuple[dict[str, Any], list[str]]:
    """Parse and verify judge JSON reply (0-1 weighted facets + verbatim-quoted contradictions)."""
    if (reply := judge.parse_json(text)) is None:
        return {}, ["The reply is not one JSON object"]
    scores, faults = judge.validate_facets(reply.get("scores"), dimensions)
    raw_contras = reply.get("contradictions")
    if not isinstance(raw_contras, list):
        return {}, [*faults, "contradictions is not a list"]
    verified: list[dict[str, Any]] = []
    for idx, item in enumerate(cast(list[Any], raw_contras), 1):
        if not isinstance(item, dict):
            faults.append(f"Contradiction {idx} is not an object")
            continue
        c = cast(dict[str, Any], item)
        sev, dim_val = c.get("severity"), c.get("dimension")
        if sev not in SEVERITIES:
            faults.append(f"Contradiction {idx} has invalid severity {sev!r}; use P0, P1 or P2")
        if dim_val not in dimensions:
            faults.append(f"Contradiction {idx} has missing or unknown dimension {dim_val!r}")
        raw_arts = c.get("artifacts")
        if not isinstance(raw_arts, list) or len(cast(list[Any], raw_arts)) != 2:
            faults.append(f"Contradiction {idx} must name exactly two artifacts")
            continue
        arts_list = cast(list[Any], raw_arts)
        art_a = _canonical_artifact(arts_list[0], p.artifact_texts)
        art_b = _canonical_artifact(arts_list[1], p.artifact_texts)
        if art_a is None:
            faults.append(f"Contradiction {idx} names unavailable artifact {arts_list[0]!r}")
        if art_b is None:
            faults.append(f"Contradiction {idx} names unavailable artifact {arts_list[1]!r}")
        for qkey, art_name in (("quote_a", art_a), ("quote_b", art_b)):
            qv = c.get(qkey)
            if not isinstance(qv, str) or not qv.strip():
                faults.append(f"Contradiction {idx} has no {qkey}")
            elif art_name is not None and not _quote_in_text(p.artifact_texts[art_name], qv):
                faults.append(
                    f"Contradiction {idx} {qkey} {qv!r} was not found verbatim in {art_name}"
                )
        for fld in ("defect", "resolution"):
            if not isinstance(c.get(fld), str) or not str(c[fld]).strip():
                faults.append(f"Contradiction {idx} has no {fld}")
        if not faults:
            verified.append(
                {
                    "severity": str(sev),
                    "dimension": str(dim_val),
                    "artifacts": [art_a, art_b],
                    "quote_a": _norm_ws(str(c["quote_a"])),
                    "quote_b": _norm_ws(str(c["quote_b"])),
                    "defect": str(c["defect"]).strip(),
                    "resolution": str(c["resolution"]).strip(),
                }
            )
    if faults:
        return {}, faults
    return {
        "scores": scores,
        "contradictions": verified,
        "summary": str(reply.get("summary") or "").strip(),
    }, []


def prompt_cohesion(p: CohesionPacket) -> str:
    return f"{loop.skill('cohesion-judge')}\n\n{rubric()[0]}\n\n# Packet\n\n{p.text}\n"


def _again(first: str, reply: str, faults: Sequence[str]) -> str:
    listed = "\n".join(f"- {f}" for f in faults)
    return (
        f"{first}\n# Your last reply\n\n{reply}\n\n# Faults that code found in it\n\n{listed}\n\n"
        "Return the full JSON object again. Fix each quote to be an exact verbatim substring of "
        "its named artifact in the packet, or remove any contradiction the packet does not prove. "
        "Change nothing else.\n"
    )


def compute_verdict(
    scores: Mapping[str, float],
    contradictions: Sequence[Mapping[str, Any]],
    blocks: Sequence[Mapping[str, Any]],
    *,
    weights: Mapping[str, float] | None = None,
    pass_threshold: float | None = None,
) -> tuple[str, str]:
    """Return ``('coherent' | 'contradictions_found', reason)``.

    When ``weights`` is provided, enforces the weighted 0-1 scale (``weighted_score >= pass_threshold``
    and every facet ``>= 0.50``); otherwise preserves legacy 1-5 ``X1``–``X6`` thresholds.
    """
    detail: dict[str, Any] = {
        "scores": dict(scores),
        "contradictions": list(contradictions),
        "tier1": {"blocks": list(blocks)},
    }
    if weights is not None:
        detail |= {
            "rubric_version": judge.WEIGHTED_RUBRIC,
            "weighted_score": judge.weighted_score(scores, weights),
            "pass_threshold": pass_threshold if pass_threshold is not None else 0.85,
        }
    return verdict(detail)


def verdict(detail: Mapping[str, Any]) -> tuple[str, str]:
    """Evaluate a stored cohesion grade dict (weighted 0-1 or legacy 1-5) into a verdict."""
    tier1 = cast(Mapping[str, Any], detail.get("tier1") or {})
    blocks = cast(Sequence[Mapping[str, Any]], tier1.get("blocks") or ())
    contradictions = cast(Sequence[Mapping[str, Any]], detail.get("contradictions") or ())
    why: list[str] = [f"{len(blocks)} Tier-1 block(s)"] if blocks else []
    sevs = [
        str(c.get("severity") or "") for c in contradictions if c.get("severity") in ("P0", "P1")
    ]
    why += [f"{n} {s} contradiction(s)" for s in ("P0", "P1") if (n := sevs.count(s))]
    why += judge.score_faults(detail)
    if why:
        return "contradictions_found", "; ".join(why)
    return "coherent", "all Tier-1 checks, quote-verified contradictions, and facet scores pass"


def _record_cohesion(store: KernelStore, started: str, detail: dict[str, Any]) -> dict[str, Any]:
    row = {
        "job": JOB,
        "started_at": started,
        "status": "failed" if detail["verdict"] == "hold" else "ok",
        "reason_code": detail.get("reason_code"),
    }
    return {"id": judge.record(store, row, detail), **detail}


def grade_cohesion(
    store: KernelStore,
    ticker: str,
    judge_model: str,
    ask: Ask,
    *,
    on: str,
    gate: bool = True,
) -> dict[str, Any]:
    """Run Tier-2 blind cross-artifact cohesion judge and persist a ``cohesion_grade`` run.

    Fails fast on Tier-1 blocks without calling the LLM, enforces versioned ``judge_model`` IDs
    and strict packet blindness, and downgrades same-family judges so they can never emit
    ``"verdict": "coherent"``.
    """
    if not judge.full_model_id(judge_model):
        raise ValueError(
            f"{judge_model!r} is not a full model ID, so code cannot prove that the judge is not "
            "the author; name the version with --judge, for example claude-<family>-<version>"
        )
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    started = judge.utc_now()
    p = packet_cohesion(store, ticker, on=as_of, gate=gate, judge_model=judge_model)
    rubric_text, threshold, weights = rubric()
    facets = tuple(weights)
    wrote, has_unknown_author = _artifact_authorship(store, ticker, on=as_of)
    same_fam = judge.same_family(judge_model, wrote)
    tier1_blocks = [f.as_dict() for f in p.report.blocks] if p.report is not None else []
    detail: dict[str, Any] = {
        "ticker": ticker,
        "judged_on": as_of,
        "rubric_version": judge.WEIGHTED_RUBRIC,
        "pass_threshold": threshold,
        "weights": dict(weights),
        "judge_model": judge_model,
        "judge_independence": "same_family"
        if same_fam
        else (judge.UNKNOWN_AUTHOR if (has_unknown_author or not wrote) else modeleval.CROSS),
        "author_models": wrote,
        "has_unknown_author": has_unknown_author,
        "rubric_sha256": judge.sha256_text(rubric_text),
        "skill_sha256": judge.sha256_text(loop.skill("cohesion-judge")),
        "artifacts_checked": dict(p.artifacts_checked),
        "tier1": {
            "blocks": tier1_blocks,
            "banners": [f.as_dict() for f in p.report.banners] if p.report is not None else [],
            "flags": [f.as_dict() for f in p.report.flags] if p.report is not None else [],
        },
        "scores": {},
        "weighted_score": None,
        "contradictions": [],
        "summary": "",
        "retried": [],
    }
    if not p.artifact_texts:
        detail |= {
            "verdict": "hold",
            "reason_code": "no_artifacts",
            "reason": f"no DCF or brief artifacts stored for {ticker}",
        }
        return _record_cohesion(store, started, detail)

    run = judge.run_blind_judge(
        packet_text=p.text,
        packet_limit=PACKET_CHARS,
        models=(judge_model, *wrote),
        prompt_text=prompt_cohesion(p),
        ask=ask,
        parse_reply=lambda reply: parse_cohesion(p, reply, facets),
        retry_prompt=_again,
        tier1_blocks=tier1_blocks,
        store=store,
        job=JOB,
        queue_detail=detail | {"verdict": "hold"},
    )
    if run.queued is not None:
        return run.queued
    detail["retried"] = run.retried
    if run.answered_model:
        detail["judge_model"] = run.answered_model
        if run.fallback_from or run.answered_model != judge_model:
            detail["judge_fallback_from"] = run.fallback_from or judge_model
    effective_model = str(detail["judge_model"])
    effective_same_fam = same_fam or (
        run.answered_model is not None and judge.same_family(run.answered_model, wrote)
    )
    unproven_independence = has_unknown_author or not wrote
    detail["judge_independence"] = (
        "same_family"
        if effective_same_fam
        else (judge.UNKNOWN_AUTHOR if unproven_independence else modeleval.CROSS)
    )
    if run.hold_reason is not None:
        code, words = run.hold_reason
        if code == "tier1_blocked":
            detail |= {
                "verdict": "contradictions_found",
                "reason_code": "tier1_blocked",
                "reason": f"{len(tier1_blocks)} Tier-1 block(s)",
            }
        else:
            detail |= {"verdict": "hold", "reason_code": code, "reason": words}
        return _record_cohesion(store, started, detail)

    detail |= run.parsed
    detail["weighted_score"] = judge.weighted_score(
        cast(dict[str, float], run.parsed["scores"]), weights
    )
    v, reason = verdict(detail)
    if (effective_same_fam or unproven_independence) and v == "coherent":
        note_code = "same_family_override" if effective_same_fam else judge.UNKNOWN_AUTHOR
        note_why = (
            "not independently graded"
            if effective_same_fam
            else "one or more artifact authors are unknown"
        )
        detail |= {
            "verdict": "review_note",
            "reason_code": note_code,
            "reason": f"Reviewed by {effective_model} ({note_why}); {reason}",
        }
    else:
        detail |= {"verdict": v, "reason_code": None, "reason": reason}
    return _record_cohesion(store, started, detail)
