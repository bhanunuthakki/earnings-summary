"""Cross-Artifact Cohesion Layer: audits consistency across DCF, pre-earnings brief,
post-earnings readout, and research memo for one ticker without altering brief formats.

Tier-1 (``check_cohesion``) runs purely deterministic code checks (``C1``–``C7``, ``C10``)
with zero LLM calls and zero raw SQL (all reads/writes go through ``KernelStore``).
Tier-2 (``grade_cohesion``) builds a compact, blind cross-artifact packet (``packet_cohesion``),
grades ``X1``–``X6`` against ``evals/rubrics/cohesion.md``, verifies verbatim quotes from both
cited artifacts (retrying once on malformed JSON or unverified quotes, else ``hold``), and
stores a ``runs`` row (``job = "cohesion_grade"``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from kernel import dcf, dcf_judge, judge, llm, loop, modeleval, valuation
from kernel.dcf_check import is_number
from kernel.issuers import kernel_ticker
from kernel.store import KernelStore

JOB = "cohesion_grade"
RUBRIC = Path(__file__).resolve().parent / "evals" / "rubrics" / "cohesion.md"
PASS_MARK = 4.0
SEVERITIES = ("P0", "P1", "P2")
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
RELEASE_DOC_KINDS = frozenset(
    {
        "sec_earnings_filing",
        "ir_press_release",
        "ir_earnings_release",
        "legacy:ir_press_release",
    }
)
CALL_DOC_KINDS = frozenset({"earnings_call", "ir_transcript", "ir_presentation"})
_DIMENSION = re.compile(r"^## Dimension: (\w+)", re.MULTILINE)
_CITE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")
_SERIES_CITE = re.compile(r"\[s:(\d+)\]")
_FACT_CITE = re.compile(r"\[f:(\d+)\]")
_PASSAGE_CITE = re.compile(r"\[p:(\d+)\]")
_RULE_CITE = re.compile(r"\[t:([A-Za-z0-9_.@-]+)\]")
_RETROSPECTIVE = re.compile(
    r"\[retrospective\]|\b(?:retrospective(?:ly)?|post[- ]hoc|hindsight)\b",
    re.IGNORECASE,
)
_VALUATION_PRICE_DATE = re.compile(r"\(price of (\d{4}-\d{2}-\d{2})\)")
_CURRENCY_PREFIX = r"(?:[$€£]|(?:USD|EUR|GBP|CHF|DKK|TWD|JPY|BRL|CAD|CNY|HKD)\s+)"
_CURRENCY_SUFFIX = r"(?:\s+(?:USD|EUR|GBP|CHF|DKK|TWD|JPY|BRL|CAD|CNY|HKD)\b)"
_NOT_MULT_OR_SCALE = (
    r"(?!\s*(?:%|x\b|times\b|bps\b|billion\b|million\b|trillion\b|bn\b|mn\b|[mb]\b))"
)
_SPOT_PRICE_PROSE = re.compile(
    rf"\b(?:trades?|trading)\s+at\s+(?:{_CURRENCY_PREFIX}(\d+(?:,\d{{3}})*(?:\.\d+)?){_NOT_MULT_OR_SCALE}|(\d+(?:,\d{{3}})*(?:\.\d+)?){_CURRENCY_SUFFIX})"
    rf"|\b(?:current|spot|live)\s+(?:stock\s+|share\s+)?price(?:\s+of|\s+is|\s+at)?\s+"
    rf"(?:{_CURRENCY_PREFIX}(\d+(?:,\d{{3}})*(?:\.\d+)?){_NOT_MULT_OR_SCALE}|(\d+(?:,\d{{3}})*(?:\.\d+)?){_CURRENCY_SUFFIX})",
    re.IGNORECASE,
)
_PEER_MEDIAN_PROSE = re.compile(
    r"\bpeer(?:s)?(?:\s+forward\s+p/e|\s+group)?\s+median(?:\s+(?:is|of|at|stands\s+at))?\s+"
    r"(\d+(?:\.\d+)?)x\b"
    r"|\bmedian\s+(?:of\s+)?(\d+(?:\.\d+)?)x\s+(?:for\s+)?peers?\b",
    re.IGNORECASE,
)
_VAL_MEDIAN_LINE = re.compile(
    r"Peers on their aligned years:\s+median\s+(\d+(?:\.\d+)?)x\b", re.IGNORECASE
)
_BASIS_DISCLOSURE = re.compile(
    r"\b(?:basis[- ]break|basis\s+(?:change|shift|mismatch|difference|disclosure)|"
    r"definition\s+(?:change|break|shift)|reclassif\w+|not\s+(?:directly\s+)?comparable|"
    r"non[- ]comparable|reconcil\w+|different\s+bas(?:is|es)|separate\s+bas(?:is|es)|"
    r"accounting\s+break|bridge\s+(?:from|between)|(?:sbc|d&a)\s+bridge|"
    r"excluding\s+(?:sbc|d&a|stock[- ]based)\s+of|difference\s+is\s+(?:sbc|d&a|stock))\b",
    re.IGNORECASE,
)
_GAAP_WORD = re.compile(r"\bgaap\b", re.IGNORECASE)
_NON_GAAP_WORD = re.compile(
    r"\b(?:non[- ]?gaap|ex[- ]?(?:sbc|d&a|da|stock[- ]based)|adjusted|owner\s+fcf|"
    r"economic\s+fcf|cash\s+gross\s+margin)\b",
    re.IGNORECASE,
)
_DIRECT_MIXED_COMPARISON = re.compile(
    r"\b(?:from\b[^;]{0,80}\bgaap\b[^;]{0,80}\bto\b[^;]{0,80}"
    r"(?:non[- ]?gaap|ex[- ]?(?:sbc|d&a|da|stock[- ]based)|adjusted|owner\s+fcf|economic\s+fcf)"
    r"|from\b[^;]{0,80}(?:non[- ]?gaap|ex[- ]?(?:sbc|d&a|da|stock[- ]based)|adjusted|owner\s+fcf|economic\s+fcf)"
    r"[^;]{0,80}\bto\b[^;]{0,80}\bgaap\b"
    r"|\bgaap\b[^;,]{0,40}\b(?:versus|vs\.?|compared\s+(?:to|with))\b[^;,]{0,40}"
    r"(?:non[- ]?gaap|ex[- ]?(?:sbc|d&a|da|stock[- ]based)|adjusted|owner\s+fcf|economic\s+fcf)"
    r"|(?:non[- ]?gaap|ex[- ]?(?:sbc|d&a|da|stock[- ]based)|adjusted|owner\s+fcf|economic\s+fcf)"
    r"[^;,]{0,40}\b(?:versus|vs\.?|compared\s+(?:to|with))\b[^;,]{0,40}\bgaap\b)",
    re.IGNORECASE,
)
_METRIC_GROUPS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gross_margin", re.compile(r"\bgross\s+(?:margin|profit)s?\b", re.IGNORECASE)),
    (
        "free_cash_flow",
        re.compile(r"\b(?:free\s+cash\s+flow|fcf)(?:\s+margin)?\b", re.IGNORECASE),
    ),
    ("operating_margin", re.compile(r"\boperating\s+(?:margin|income|profit)s?\b", re.IGNORECASE)),
    ("eps", re.compile(r"\b(?:diluted\s+)?eps\b|\bearnings\s+per\s+share\b", re.IGNORECASE)),
    ("ebitda", re.compile(r"\bebitda(?:\s+margin)?\b", re.IGNORECASE)),
)
_COMPARISON_VERB = re.compile(
    r"\b(?:from\b.{0,80}\bto\b|expanded\s+from|contracted\s+from|rose\s+from|fell\s+from|"
    r"increased\s+from|decreased\s+from|grew\s+from|declined\s+from|up\s+from|down\s+from|"
    r"improved\s+from|dropped\s+from|jumped\s+from|compared\s+(?:to|with)|versus|vs\.?)\b",
    re.IGNORECASE,
)
_RAW_BRACE_TOKEN = re.compile(r"\{(?:f|p|s|t):[^}\n]*\}")
_BACKTICK_CITE = re.compile(r"`\[(?:f|p|s|t):[^`\n]*\]`")
_ESCAPED_OR_MALFORMED_CITE = re.compile(
    r"\\\[(?:f|p|s|t):[^\]]*\\\]|\[\[(?:f|p|s|t):[^\]]+\]\]|"
    r"\[(?:f|p|s|t):\s+\d+\]|\[(?:f|p|s|t):\]"
)
_PR_NUMBER = re.compile(r"\bPR\s*#\s*\d+\b", re.IGNORECASE)
_CODE_FILENAME = re.compile(r"\b[a-zA-Z0-9_-]+\.(?:py|sql|tsx?|jsx?|sh|bat|lock)\b")
_STATUS_ENUM = re.compile(
    r"\b(?:not_cleared|review_note|cannot_judge|judge_degraded|packet_not_blind|"
    r"same_family_override|unresolved_cite|unknown_author|issuer_mismatch|verdict_mismatch)\b"
)
_FENCED_CODE = re.compile(r"```[\s\S]*?```")
_MODEL_LINE = re.compile(
    r"^(?:written\s+by|authored\s+by|model|generated\s+by)\s*[:\-].*$",
    re.IGNORECASE | re.MULTILINE,
)
_MODEL_ID_ANY = re.compile(
    r"\b(?:claude-[a-z0-9.-]+|gemini-[0-9][a-z0-9.-]*|gpt-[0-9][a-z0-9.-]*|"
    r"opus\s+\d+(?:\.\d+)?|sonnet\s+\d+(?:\.\d+)?|haiku\s+\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_TRIGGER_HEADING = re.compile(
    r"(?:trigger|watch|post[- ]print|asymmetry|what\s+to\s+verify|numbers\s+to\s+check)",
    re.IGNORECASE,
)
_TRIGGER_STOPWORDS = frozenset(
    {
        "about",
        "above",
        "after",
        "again",
        "against",
        "also",
        "around",
        "because",
        "before",
        "below",
        "between",
        "both",
        "check",
        "clear",
        "company",
        "could",
        "does",
        "down",
        "during",
        "each",
        "either",
        "even",
        "from",
        "guidance",
        "have",
        "here",
        "high",
        "into",
        "just",
        "keep",
        "last",
        "less",
        "like",
        "line",
        "look",
        "lower",
        "make",
        "management",
        "more",
        "most",
        "much",
        "must",
        "need",
        "next",
        "only",
        "open",
        "other",
        "over",
        "post",
        "print",
        "quarter",
        "re-underwrite",
        "reunderwrite",
        "remains",
        "report",
        "reported",
        "revisit",
        "risk",
        "same",
        "should",
        "show",
        "shows",
        "since",
        "some",
        "still",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "thesis",
        "they",
        "this",
        "those",
        "through",
        "trigger",
        "triggers",
        "under",
        "underwrite",
        "until",
        "verify",
        "watch",
        "well",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "within",
        "without",
        "would",
        "year",
    }
)
Ask = Callable[[str], str]


def rubric() -> tuple[str, tuple[str, ...]]:
    """The cohesion rubric text and its dimensions (``X1``–``X6``)."""
    text = RUBRIC.read_text("utf-8")
    return text, tuple(_DIMENSION.findall(text))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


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
    return [
        cast(dict[str, Any], item) for item in cast(list[Any], loaded) if isinstance(item, dict)
    ]


# --- Tier-1 deterministic types --------------------------------------------------------------


@dataclass(frozen=True)
class CohesionFinding:
    id: str  # C1..C7, C10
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
        if self.detail:
            out["detail"] = dict(self.detail)
        return out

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
        if not listed:
            continue
        row = store.artifact_by_id(int(listed[0]["id"]))
        if row is not None:
            out[kind] = row
    return out


def _art_label(art: sqlite3.Row) -> str:
    return f"{art['kind']}:{int(art['id'])}"


def _series_ids_in_artifact(art: sqlite3.Row) -> tuple[list[int], dict[int, dict[str, Any]]]:
    body = str(art["body_md"] or "")
    ids: list[int] = [int(m) for m in _SERIES_CITE.findall(body)]
    meta: dict[int, dict[str, Any]] = {}
    for entry in _parse_citations_json(art["citations_json"]):
        cite = str(entry.get("cite") or "")
        for m in _SERIES_CITE.findall(cite):
            sid = int(m)
            ids.append(sid)
            meta[sid] = entry
    return list(dict.fromkeys(ids)), meta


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
        entry = cite_meta.get(sid, {})
        key = str(row["series_key"] if row is not None else entry.get("series_key") or "")
        kind = str(row["kind"]) if row is not None else ""
        if kind == "dcf" or key.startswith("dcf:"):
            direct.append(sid)
        elif kind == "valuation" and ":dcf_" in key:
            derived.append(sid)
            if row is not None:
                detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
                for inp in cast(list[Any], detail.get("inputs") or []):
                    for m in _SERIES_CITE.findall(str(inp)):
                        inp_id = int(m)
                        inp_row = series_map.get(inp_id)
                        if inp_row is not None and (
                            inp_row["kind"] == "dcf"
                            or str(inp_row["series_key"]).startswith("dcf:")
                        ):
                            direct.append(inp_id)
    return list(dict.fromkeys(direct)), list(dict.fromkeys(derived))


def _split_valuation_section(body: str) -> tuple[str, str]:
    found = valuation.HEADING_RE.search(body)
    if found is None:
        return body, ""
    head = body[: found.start()]
    rest = body[found.end() :]
    nxt = rest.find("\n## ")
    val_sec = rest[:nxt] if nxt >= 0 else rest
    tail = rest[nxt:] if nxt >= 0 else ""
    return (head + "\n" + tail).strip(), val_sec.strip()


def _normalize_basis(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if low in {"gaap", "ifrs", "us_gaap", "reported_gaap", "statutory"}:
        return "gaap"
    if any(
        tok in low
        for tok in ("non_gaap", "nongaap", "adjusted", "ex_sbc", "ex_da", "ex_d&a", "owner")
    ):
        return "non_gaap"
    return None


def _metric_family(metric_key: str) -> str | None:
    low = metric_key.lower()
    if "gross_margin" in low or "gross_profit" in low:
        return "gross_margin"
    if "free_cash_flow" in low or "fcf" in low:
        return "free_cash_flow"
    if "operating_margin" in low or "operating_income" in low or low.endswith(":ebit"):
        return "operating_margin"
    if "eps" in low:
        return "eps"
    if "ebitda" in low:
        return "ebitda"
    return None


# --- Tier-1 checks (C1-C7, C10) --------------------------------------------------------------


def _check_c1_ungraded_dcf(
    store: KernelStore,
    ticker: str,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
    cite_meta_by_art: Mapping[int, dict[int, dict[str, Any]]],
) -> list[CohesionFinding]:
    """C1 (block): Ungraded/not-cleared DCF cited in current brief prose or citations."""
    if dcf_judge.is_cleared(store, ticker):
        return []
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        aid = int(art["id"])
        direct, derived = _dcf_ids_in_artifact(art, series_map, cite_meta_by_art.get(aid, {}))
        cited = direct or derived
        if not cited:
            continue
        tokens = ", ".join(f"[s:{i}]" for i in cited)
        findings.append(
            CohesionFinding(
                "C1",
                "block",
                (_art_label(art), *(f"dcf:[s:{i}]" for i in cited)),
                f"{art['kind']} ({art['period_end']}) cites ungraded/not-cleared DCF {tokens}",
                detail={"artifact_id": aid, "cited_dcf_ids": cited},
            )
        )
    return findings


def _check_c2_snapshot_parity(
    ticker: str,
    briefs: Mapping[str, sqlite3.Row],
    series_map: Mapping[int, sqlite3.Row],
    cite_meta_by_art: Mapping[int, dict[int, dict[str, Any]]],
) -> list[CohesionFinding]:
    """C2 (block): Single-snapshot parity within each artifact (DCF runs, spot price, peers)."""
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        aid = int(art["id"])
        body = str(art["body_md"] or "")
        label = _art_label(art)
        meta = cite_meta_by_art.get(aid, {})

        # 2a. Multiple conflicting DCF run [s:id] citations inside the same brief
        direct_dcf, _ = _dcf_ids_in_artifact(art, series_map, meta)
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

        # 2b & 2c. Body vs ## Valuation spot price and peer multiple parity
        main_body, val_sec = _split_valuation_section(body)
        if not val_sec:
            continue
        body_sids = [int(m) for m in _SERIES_CITE.findall(main_body)]
        val_sids = [int(m) for m in _SERIES_CITE.findall(val_sec)]

        # Spot price comparison via series rows
        price_key = f"price:{ticker}"
        body_prices = [
            series_map[sid]
            for sid in body_sids
            if sid in series_map
            and (series_map[sid]["kind"] == "price" and series_map[sid]["series_key"] == price_key)
            and is_number(series_map[sid]["value"])
        ]
        val_prices = [
            series_map[sid]
            for sid in val_sids
            if sid in series_map
            and (series_map[sid]["kind"] == "price" and series_map[sid]["series_key"] == price_key)
            and is_number(series_map[sid]["value"])
        ]
        price_conflict = False
        if body_prices and val_prices:
            bp, vp = body_prices[0], val_prices[0]
            bv, vv = float(bp["value"]), float(vp["value"])
            if int(bp["id"]) != int(vp["id"]) and vv > 0 and abs(bv - vv) / vv > 0.005:
                price_conflict = True
                findings.append(
                    CohesionFinding(
                        "C2",
                        "block",
                        (label,),
                        f"{art['kind']} cites conflicting spot prices: body {bv:,.2f} [s:{bp['id']}] "
                        f"vs Valuation section {vv:,.2f} [s:{vp['id']}]",
                        detail={"body_price": bv, "valuation_price": vv},
                    )
                )
        if not price_conflict:
            # Prose spot price in body vs Valuation section spot price
            val_price_val: float | None = float(val_prices[0]["value"]) if val_prices else None
            if val_price_val is None:
                m_val_p = _SPOT_PRICE_PROSE.search(val_sec)
                if m_val_p:
                    raw_num = next((g for g in m_val_p.groups() if g), "").replace(",", "")
                    val_price_val = float(raw_num) if raw_num else None
            if val_price_val and val_price_val > 0:
                for m_bp in _SPOT_PRICE_PROSE.finditer(main_body):
                    raw_num = next((g for g in m_bp.groups() if g), "").replace(",", "")
                    if not raw_num:
                        continue
                    bv = float(raw_num)
                    if abs(bv - val_price_val) / val_price_val > 0.01:
                        findings.append(
                            CohesionFinding(
                                "C2",
                                "block",
                                (label,),
                                f"{art['kind']} states conflicting spot price {bv:,.2f} in body "
                                f"vs {val_price_val:,.2f} in Valuation section",
                                detail={"body_price": bv, "valuation_price": val_price_val},
                            )
                        )
                        break

        # Peer median / peer multiples comparison via series rows and prose
        body_peers = {
            str(series_map[sid]["series_key"]): series_map[sid]
            for sid in body_sids
            if sid in series_map
            and (
                "peer_forward_pe_median" in str(series_map[sid]["series_key"])
                or (
                    str(series_map[sid]["series_key"]).endswith(":forward_pe")
                    and str(series_map[sid]["ticker"]) != ticker
                )
            )
            and is_number(series_map[sid]["value"])
        }
        val_peers = {
            str(series_map[sid]["series_key"]): series_map[sid]
            for sid in val_sids
            if sid in series_map
            and (
                "peer_forward_pe_median" in str(series_map[sid]["series_key"])
                or (
                    str(series_map[sid]["series_key"]).endswith(":forward_pe")
                    and str(series_map[sid]["ticker"]) != ticker
                )
            )
            and is_number(series_map[sid]["value"])
        }
        peer_conflict = False
        for skey, vrow in val_peers.items():
            if skey in body_peers:
                brow = body_peers[skey]
                bv, vv = float(brow["value"]), float(vrow["value"])
                if int(brow["id"]) != int(vrow["id"]) and abs(bv - vv) > 0.1:
                    peer_conflict = True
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
                    break
        if not peer_conflict:
            val_med: float | None = None
            for skey, vrow in val_peers.items():
                if "peer_forward_pe_median" in skey:
                    val_med = float(vrow["value"])
                    break
            if val_med is None and (m_vm := _VAL_MEDIAN_LINE.search(val_sec)):
                val_med = float(m_vm.group(1))
            if val_med is not None:
                for m_bm in _PEER_MEDIAN_PROSE.finditer(main_body):
                    raw_m = m_bm.group(1) or m_bm.group(2)
                    if not raw_m:
                        continue
                    bm = float(raw_m)
                    if abs(bm - val_med) > 0.2:
                        findings.append(
                            CohesionFinding(
                                "C2",
                                "block",
                                (label,),
                                f"{art['kind']} states conflicting peer median {bm:.1f}x in body "
                                f"vs {val_med:.1f}x in Valuation section",
                                detail={"body_peer_median": bm, "valuation_peer_median": val_med},
                            )
                        )
                        break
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
    latest_id = int(latest_dcf["id"])
    latest_val = float(latest_dcf["value"])
    latest_date = str(latest_dcf["observed_on"])[:10]
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        aid = int(art["id"])
        meta = cite_meta_by_art.get(aid, {})
        direct_dcf, _ = _dcf_ids_in_artifact(art, series_map, meta)
        for old_id in direct_dcf:
            if old_id == latest_id:
                continue
            old_row = series_map.get(old_id)
            old_entry = meta.get(old_id, {})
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
            drift_txt = f"{drift_pct:+.2f}%" if drift_pct is not None else "n/a"
            old_val_txt = f"{old_val:,.2f}" if old_val is not None else "n/a"
            findings.append(
                CohesionFinding(
                    "C3",
                    "banner",
                    (_art_label(art), f"dcf:[s:{old_id}]", f"dcf:[s:{latest_id}]"),
                    f"{art['kind']} cites superseded DCF [s:{old_id}] ({old_val_txt} on {old_date}) "
                    f"vs latest DCF [s:{latest_id}] ({latest_val:,.2f} on {latest_date}; "
                    f"value drift {drift_txt})",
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


def _check_c4_basis_mixing(
    store: KernelStore,
    latest_dcf: sqlite3.Row | None,
    briefs: Mapping[str, sqlite3.Row],
) -> list[CohesionFinding]:
    """C4 (block): Brief or DCF driver table mixes incompatible metric bases without disclosure."""
    findings: list[CohesionFinding] = []

    # 4a. Check DCF historicals / driver table rows
    if latest_dcf is not None:
        detail = cast(dict[str, Any], json.loads(latest_dcf["detail_json"] or "{}"))
        hist = detail.get("history")
        if isinstance(hist, dict):
            hist_dict = cast(dict[str, Any], hist)
            breaks = cast(list[Any], hist_dict.get("breaks") or [])
            break_keys: set[str] = set()
            break_text_parts: list[str] = []
            for brk in breaks:
                if isinstance(brk, dict):
                    bdict = cast(dict[str, Any], brk)
                    for k in ("row", "key", "metric", "series"):
                        if bdict.get(k):
                            break_keys.add(str(bdict[k]))
                    break_text_parts.append(json.dumps(bdict))
                else:
                    break_text_parts.append(str(brk))
            break_blob = " ".join(break_text_parts).lower()

            rows = cast(list[dict[str, Any]], hist_dict.get("rows") or [])
            all_hist_fids: set[int] = set()
            for r in rows:
                for cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values():
                    for cite in cast(list[str], cell.get("cites") or []):
                        for m in _FACT_CITE.findall(str(cite)):
                            all_hist_fids.add(int(m))
            hist_facts = (
                {int(f["id"]): f for f in store.facts_by_id(sorted(all_hist_fids))}
                if all_hist_fids
                else {}
            )
            for r in rows:
                rkey = str(r.get("key") or r.get("label") or "")
                row_note = str(r.get("note") or r.get("basis_break") or "")
                disclosed = (
                    rkey in break_keys
                    or (rkey and rkey.lower() in break_blob)
                    or bool(_BASIS_DISCLOSURE.search(row_note))
                )
                if disclosed:
                    continue
                bases_seen: set[str] = set()
                defs_seen: set[str] = set()
                for cell in cast(dict[str, dict[str, Any]], r.get("cells") or {}).values():
                    if cell.get("value") is None:
                        continue
                    if b := _normalize_basis(str(cell.get("basis") or "")):
                        bases_seen.add(b)
                    if cell.get("definition_id"):
                        defs_seen.add(str(cell["definition_id"]))
                    for cite in cast(list[str], cell.get("cites") or []):
                        for m in _FACT_CITE.findall(str(cite)):
                            frow = hist_facts.get(int(m))
                            if frow is not None and (
                                fb := _normalize_basis(str(frow["basis"] or ""))
                            ):
                                bases_seen.add(fb)
                if len(bases_seen) > 1 or len(defs_seen) > 1:
                    why = (
                        f"bases {sorted(bases_seen)}"
                        if len(bases_seen) > 1
                        else f"definitions {sorted(defs_seen)}"
                    )
                    findings.append(
                        CohesionFinding(
                            "C4",
                            "block",
                            (f"dcf:[s:{int(latest_dcf['id'])}]", f"run:history:{rkey}"),
                            f"DCF history row {rkey!r} mixes incompatible {why} without a "
                            "basis-break disclosure",
                            detail={
                                "row": rkey,
                                "bases": sorted(bases_seen),
                                "defs": sorted(defs_seen),
                            },
                        )
                    )

    # 4b. Check brief markdown tables and comparison sentences
    all_brief_fids: set[int] = set()
    for art in briefs.values():
        for m in _FACT_CITE.findall(str(art["body_md"] or "")):
            all_brief_fids.add(int(m))
    brief_facts = (
        {int(f["id"]): f for f in store.facts_by_id(sorted(all_brief_fids))}
        if all_brief_fids
        else {}
    )

    for art in briefs.values():
        body = str(art["body_md"] or "")
        label = _art_label(art)
        lines = body.splitlines()
        art_flagged = False

        # Check pipe-table rows for mixed fact bases or mixed prose basis labels
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            # Skip markdown separator rows
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            # Check neighboring footnote line for basis-break disclosure
            context = stripped + " " + (lines[idx + 1] if idx + 1 < len(lines) else "")
            if _BASIS_DISCLOSURE.search(context):
                continue
            row_fids = [int(m) for m in _FACT_CITE.findall(stripped)]
            by_family: dict[str, set[str]] = {}
            for fid in row_fids:
                frow = brief_facts.get(fid)
                if frow is None:
                    continue
                fam = _metric_family(str(frow["metric_key"]))
                basis = _normalize_basis(str(frow["basis"] or ""))
                if fam and basis:
                    by_family.setdefault(fam, set()).add(basis)
            mixed_fams = [fam for fam, bset in by_family.items() if len(bset) > 1]
            if mixed_fams:
                findings.append(
                    CohesionFinding(
                        "C4",
                        "block",
                        (label,),
                        f"{art['kind']} table row mixes GAAP and non-GAAP/adjusted facts for "
                        f"{', '.join(mixed_fams)} without a basis-break disclosure",
                        detail={"artifact_id": int(art["id"]), "metrics": mixed_fams},
                    )
                )
                art_flagged = True
                break
            # Check textual GAAP vs non-GAAP/ex-D&A/ex-SBC mixing within one table row's value cells
            val_cells = " ".join(cells[1:])
            if _GAAP_WORD.search(val_cells) and _NON_GAAP_WORD.search(val_cells):
                findings.append(
                    CohesionFinding(
                        "C4",
                        "block",
                        (label,),
                        f"{art['kind']} table row {cells[0]!r} mixes GAAP and non-GAAP/adjusted "
                        "values without a basis-break disclosure",
                        detail={"artifact_id": int(art["id"]), "row": cells[0]},
                    )
                )
                art_flagged = True
                break

        if art_flagged:
            continue

        # Check prose sentences for direct comparisons mixing incompatible metric bases
        prose_lines = [ln for ln in lines if not ln.strip().startswith("|")]
        prose = "\n".join(prose_lines)
        for sent in re.split(r"(?<=[.!?])\s+|\n+", prose):
            s = sent.strip()
            if not s or _BASIS_DISCLOSURE.search(s):
                continue
            if not _COMPARISON_VERB.search(s):
                continue
            # Check explicit prose mixing (e.g. "from 78% GAAP gross margin to 82% ex-SBC gross margin")
            if _DIRECT_MIXED_COMPARISON.search(s):
                matched_metric = next((name for name, pat in _METRIC_GROUPS if pat.search(s)), None)
                if matched_metric is not None:
                    findings.append(
                        CohesionFinding(
                            "C4",
                            "block",
                            (label,),
                            f"{art['kind']} compares incompatible {matched_metric} bases "
                            "(GAAP vs non-GAAP/adjusted/ex-SBC/ex-D&A) without a basis-break disclosure",
                            detail={"artifact_id": int(art["id"]), "metric": matched_metric},
                        )
                    )
                    break
            # Check fact-backed mixing inside a comparison sentence
            sent_fids = [int(m) for m in _FACT_CITE.findall(s)]
            if len(sent_fids) >= 2:
                by_fam: dict[str, set[str]] = {}
                for fid in sent_fids:
                    frow = brief_facts.get(fid)
                    if frow is None:
                        continue
                    fam = _metric_family(str(frow["metric_key"]))
                    basis = _normalize_basis(str(frow["basis"] or ""))
                    if fam and basis:
                        by_fam.setdefault(fam, set()).add(basis)
                mixed = [fam for fam, bset in by_fam.items() if len(bset) > 1]
                if mixed:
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
    """Earliest earnings release date for ``period_end`` (from release docs or readout)."""
    docs = store.period_documents(issuer_id, period_end)
    release_dates: list[str] = []
    for doc in docs:
        kind = str(doc["kind"] or "")
        if kind not in RELEASE_DOC_KINDS and kind not in CALL_DOC_KINDS:
            continue
        if d := _iso_date(doc["filed_at"]):
            release_dates.append(d)
    if release_dates:
        return min(release_dates)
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
    """C5 (block): pre_earnings_brief cites facts/documents/prices dated after earnings release."""
    if issuer_id is None:
        return []
    pre_candidates: list[sqlite3.Row] = []
    seen_ids: set[int] = set()
    if "pre_earnings_brief" in briefs:
        art = briefs["pre_earnings_brief"]
        pre_candidates.append(art)
        seen_ids.add(int(art["id"]))
    # Also check any pre_earnings_brief sharing period_end with the latest readout
    if "post_earnings_readout" in briefs:
        ro_period = str(briefs["post_earnings_readout"]["period_end"] or "")[:10]
        for row in store.artifacts_for(issuer_id, "pre_earnings_brief"):
            if str(row["period_end"] or "")[:10] == ro_period and int(row["id"]) not in seen_ids:
                full = store.artifact_by_id(int(row["id"]))
                if full is not None:
                    pre_candidates.append(full)
                    seen_ids.add(int(full["id"]))
                break

    findings: list[CohesionFinding] = []
    for pre in pre_candidates:
        body = str(pre["body_md"] or "")
        if _RETROSPECTIVE.search(body):
            continue
        period = _iso_date(pre["period_end"])
        if period is None:
            continue
        cutoff = _release_cutoff_for_period(store, issuer_id, period)
        if cutoff is None:
            continue

        offenders: list[str] = []
        sids, cite_meta = _series_ids_in_artifact(pre)
        for sid in sids:
            srow = series_map.get(sid)
            obs = (
                _iso_date(srow["observed_on"])
                if srow is not None
                else _iso_date(cite_meta.get(sid, {}).get("observed_on"))
            )
            if obs is not None and obs > cutoff:
                offenders.append(f"[s:{sid}] observed {obs}")

        fids = list(
            dict.fromkeys(
                [int(m) for m in _FACT_CITE.findall(body)]
                + [
                    int(m)
                    for e in _parse_citations_json(pre["citations_json"])
                    for m in _FACT_CITE.findall(str(e.get("cite") or ""))
                ]
            )
        )
        pids = list(
            dict.fromkeys(
                [int(m) for m in _PASSAGE_CITE.findall(body)]
                + [
                    int(m)
                    for e in _parse_citations_json(pre["citations_json"])
                    for m in _PASSAGE_CITE.findall(str(e.get("cite") or ""))
                ]
            )
        )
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
            frow = facts_map.get(fid)
            if frow is None:
                continue
            doc = (
                docs_map.get(int(frow["document_id"])) if frow["document_id"] is not None else None
            )
            filed = _iso_date(doc["filed_at"]) if doc is not None else None
            f_period = _iso_date(frow["period_end"])
            if filed is not None and filed > cutoff:
                offenders.append(f"[f:{fid}] filed {filed}")
            elif f_period == period and str(frow["kind"]) == "reported":
                offenders.append(f"[f:{fid}] reported for {period}")

        for pid in pids:
            prow = passages_map.get(pid)
            if prow is None:
                continue
            doc = docs_map.get(int(prow["document_id"]))
            if doc is None:
                continue
            filed = _iso_date(doc["filed_at"])
            d_period = _iso_date(doc["period_end"])
            d_kind = str(doc["kind"] or "")
            if filed is not None and filed > cutoff:
                offenders.append(f"[p:{pid}] doc filed {filed}")
            elif d_period == period and (d_kind in RELEASE_DOC_KINDS or d_kind in CALL_DOC_KINDS):
                offenders.append(f"[p:{pid}] {d_kind} for {period}")

        if offenders:
            findings.append(
                CohesionFinding(
                    "C5",
                    "block",
                    (_art_label(pre),),
                    f"pre_earnings_brief ({period}) cites evidence dated after release cutoff "
                    f"{cutoff}: {', '.join(offenders[:5])}",
                    detail={"period_end": period, "release_cutoff": cutoff, "offenders": offenders},
                )
            )
    return findings


def _is_non_trading_day(day: dt.date, *, currency: str = "USD") -> str | None:
    if day.weekday() == 5:
        return "Saturday"
    if day.weekday() == 6:
        return "Sunday"
    if (day.month, day.day) == (1, 1):
        return "New Year's Day"
    if (day.month, day.day) == (12, 25):
        return "Christmas Day"
    if currency.upper() == "USD" and (day.month, day.day) == (7, 4):
        return "US Independence Day"
    return None


def _dcf_price_date(
    store: KernelStore, latest_dcf: sqlite3.Row, series_map: Mapping[int, sqlite3.Row]
) -> tuple[str | None, str]:
    """Return ``(price_date, currency)`` for ``latest_dcf``."""
    detail = cast(dict[str, Any], json.loads(latest_dcf["detail_json"] or "{}"))
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    source = cast(dict[str, Any], detail.get("source") or {})
    currency = str(latest_dcf["currency"] or inputs.get("currency") or "USD")
    for candidate in (source.get("price_observed_on"), inputs.get("price_date")):
        if d := _iso_date(candidate):
            return d, currency
    # Look for a cited price series in source
    for sid_str in _SERIES_CITE.findall(json.dumps(source)):
        sid = int(sid_str)
        row = series_map.get(sid)
        if row is None:
            found = store.series_by_id([sid])
            row = found[0] if found else None
        if row is not None and row["kind"] == "price" and (d := _iso_date(row["observed_on"])):
            return d, str(row["currency"] or currency)
    return _iso_date(latest_dcf["observed_on"]), currency


def _brief_price_date(
    ticker: str, art: sqlite3.Row, series_map: Mapping[int, sqlite3.Row]
) -> tuple[str | None, str]:
    """Return ``(snapshot_price_date, currency)`` for a brief's valuation snapshot."""
    body = str(art["body_md"] or "")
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
    if m := _VALUATION_PRICE_DATE.search(body):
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
        day = dt.date.fromisoformat(date_str)
        if reason := _is_non_trading_day(day, currency=currency):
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

    # Check latest stored price row for ticker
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
        if dcf_date and b_date:
            gap = abs((dt.date.fromisoformat(b_date) - dt.date.fromisoformat(dcf_date)).days)
            if gap > STALE_PRICE_DAYS:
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


def _extract_triggers(body: str) -> list[str]:
    """Extract watch triggers from a pre_earnings_brief body."""
    triggers: list[str] = []
    in_trigger_sec = False
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("## "):
            in_trigger_sec = bool(_TRIGGER_HEADING.search(s))
            continue
        if not s:
            continue
        is_bullet = bool(re.match(r"^(?:[-*]|\d+[.)])\s+", s))
        clean = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", s).strip()
        if in_trigger_sec and is_bullet and len(clean) >= 12:
            if not clean.lower().startswith("gap:"):
                triggers.append(clean)
        elif re.match(r"^(?:\*\*)?If the print shows\b", clean, re.IGNORECASE):
            triggers.append(clean)
    return triggers


def _salient_tokens(text: str) -> list[str]:
    clean = _CITE.sub(" ", text)
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", clean.lower())
    out: list[str] = []
    for w in words:
        if len(w) < 3 or w in _TRIGGER_STOPWORDS:
            continue
        if len(w) == 3 and w not in {
            "arr",
            "nrr",
            "rpo",
            "gmv",
            "tpv",
            "fcf",
            "npl",
            "eps",
            "sbc",
            "acv",
            "cap",
        }:
            continue
        out.append(w)
    return list(dict.fromkeys(out))


def _token_present(token: str, haystack: str) -> bool:
    if token in haystack:
        return True
    stem = token[:-1] if len(token) >= 5 and token.endswith("s") else token
    return len(stem) >= 4 and stem in haystack


def _check_c7_trigger_handshake(store: KernelStore, issuer_id: int | None) -> list[CohesionFinding]:
    """C7 (banner): Pre-brief -> Readout trigger handshake for the same period_end."""
    if issuer_id is None:
        return []
    pre_rows = store.artifacts_for(issuer_id, "pre_earnings_brief")
    ro_rows = store.artifacts_for(issuer_id, "post_earnings_readout")
    if not pre_rows or not ro_rows:
        return []

    ro_by_period: dict[str, int] = {}
    for r in ro_rows:
        p = _iso_date(r["period_end"])
        if p and p not in ro_by_period:
            ro_by_period[p] = int(r["id"])

    pair: tuple[str, int, int] | None = None
    for pr in pre_rows:
        p = _iso_date(pr["period_end"])
        if p and p in ro_by_period:
            pair = (p, int(pr["id"]), ro_by_period[p])
            break
    if pair is None:
        return []

    period, pre_id, ro_id = pair
    pre = store.artifact_by_id(pre_id)
    ro = store.artifact_by_id(ro_id)
    if pre is None or ro is None:
        return []

    triggers = _extract_triggers(str(pre["body_md"] or ""))
    if not triggers:
        return []
    ro_body = str(ro["body_md"] or "")
    ro_low = ro_body.lower()
    ro_rules = set(_RULE_CITE.findall(ro_body))

    open_triggers: list[str] = []
    for trig in triggers:
        trig_rules = set(_RULE_CITE.findall(trig))
        if trig_rules and (trig_rules & ro_rules):
            continue
        tokens = _salient_tokens(trig)
        if not tokens:
            continue
        hits = sum(1 for tok in tokens if _token_present(tok, ro_low))
        needed = 1 if len(tokens) == 1 else min(2, max(1, (len(tokens) + 1) // 2))
        if hits < needed:
            open_triggers.append(trig)

    if not open_triggers:
        return []
    resolved = len(triggers) - len(open_triggers)
    preview = "; ".join(t[:100] for t in open_triggers[:3])
    return [
        CohesionFinding(
            "C7",
            "banner",
            (_art_label(pre), _art_label(ro)),
            f"Readout ({period}) leaves {len(open_triggers)} of {len(triggers)} pre-brief "
            f"watch trigger(s) open ({resolved} resolved): {preview}",
            detail={
                "period_end": period,
                "total_triggers": len(triggers),
                "resolved_triggers": resolved,
                "open_triggers": open_triggers,
            },
        )
    ]


def _hygiene_leaks(text: str, *, check_headings_and_tables: bool) -> list[str]:
    leaks: list[str] = []
    # 1. Unrendered {f:...} / {s:...} / {p:...} / {t:...} tokens
    for m in _RAW_BRACE_TOKEN.findall(text):
        leaks.append(f"raw token {m}")
    # 2. Backticked or escaped/malformed raw cite tokens
    for m in _BACKTICK_CITE.findall(text):
        leaks.append(f"raw cite token {m}")
    for m in _ESCAPED_OR_MALFORMED_CITE.findall(text):
        leaks.append(f"malformed cite token {m}")
    # 3. Raw cite tokens inside fenced code blocks
    for block in _FENCED_CODE.findall(text):
        for m in _CITE.finditer(block):
            leaks.append(f"raw cite token {m.group(0)} in code block")
    # 4. Raw cite tokens in markdown headings or table headers (not linkified by reader)
    if check_headings_and_tables:
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            s = line.strip()
            if s.startswith("#"):
                for m in _CITE.finditer(s):
                    leaks.append(f"raw cite token {m.group(0)} in heading")
            elif (
                s.startswith("|")
                and idx + 1 < len(lines)
                and lines[idx + 1].strip().startswith("|")
                and all(
                    set(c.strip()) <= set("-: ")
                    for c in lines[idx + 1].strip().strip("|").split("|")
                )
            ):
                for m in _CITE.finditer(s):
                    leaks.append(f"raw cite token {m.group(0)} in table header")
    # Strip valid [t:...] rule tokens before checking PR#, filenames, status enums
    prose = _CITE.sub("", text)
    for m in _PR_NUMBER.findall(prose):
        leaks.append(f"PR number {m}")
    for m in _CODE_FILENAME.findall(prose):
        leaks.append(f"filename {m}")
    for m in _STATUS_ENUM.findall(prose):
        leaks.append(f"status enum {m}")
    return list(dict.fromkeys(leaks))


def _check_c10_hygiene(
    latest_dcf: sqlite3.Row | None,
    briefs: Mapping[str, sqlite3.Row],
) -> list[CohesionFinding]:
    """C10 (block): Hygiene scan across briefs and DCF assumption prose."""
    findings: list[CohesionFinding] = []
    for art in briefs.values():
        leaks = _hygiene_leaks(str(art["body_md"] or ""), check_headings_and_tables=True)
        if leaks:
            findings.append(
                CohesionFinding(
                    "C10",
                    "block",
                    (_art_label(art),),
                    f"{art['kind']} leaks internal tokens/artifacts into rendered prose: "
                    f"{', '.join(leaks[:6])}",
                    detail={"artifact_id": int(art["id"]), "leaks": leaks},
                )
            )
    if latest_dcf is not None:
        detail = cast(dict[str, Any], json.loads(latest_dcf["detail_json"] or "{}"))
        ap = cast(
            dict[str, Any],
            cast(dict[str, Any], detail.get("source") or {}).get("assumption_pass") or {},
        )
        prose_parts: list[str] = []
        prose = cast(dict[str, Any], ap.get("prose") or {})
        for k in ("narrative", "reasoning", "consensus_comparison", "main_risks"):
            val = prose.get(k) or ap.get(k)
            if isinstance(val, str) and val.strip():
                prose_parts.append(val)
        if prose_parts:
            leaks = _hygiene_leaks("\n".join(prose_parts), check_headings_and_tables=False)
            if leaks:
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
    """Run all Tier-1 deterministic cross-artifact cohesion checks (``C1``–``C7``, ``C10``)."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    issuer_id = store.issuer_id(ticker)
    latest_dcf = dcf.latest(store, ticker, end=as_of)
    briefs = _latest_briefs(store, issuer_id)

    # Batch-load all series rows referenced by any brief (and any inputs of DCF-derived rows)
    all_sids: set[int] = set()
    cite_meta_by_art: dict[int, dict[int, dict[str, Any]]] = {}
    for art in briefs.values():
        sids, meta = _series_ids_in_artifact(art)
        all_sids.update(sids)
        cite_meta_by_art[int(art["id"])] = meta
    series_map: dict[int, sqlite3.Row] = (
        {int(r["id"]): r for r in store.series_by_id(sorted(all_sids))} if all_sids else {}
    )
    # Also fetch underlying DCF runs referenced inside valuation:*:dcf_* series inputs
    extra_sids: set[int] = set()
    for row in series_map.values():
        if row["kind"] == "valuation" and ":dcf_" in str(row["series_key"]):
            d = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
            for inp in cast(list[Any], d.get("inputs") or []):
                for m in _SERIES_CITE.findall(str(inp)):
                    if int(m) not in series_map:
                        extra_sids.add(int(m))
    if extra_sids:
        for r in store.series_by_id(sorted(extra_sids)):
            series_map[int(r["id"])] = r

    findings: list[CohesionFinding] = []
    findings += _check_c1_ungraded_dcf(store, ticker, briefs, series_map, cite_meta_by_art)
    findings += _check_c2_snapshot_parity(ticker, briefs, series_map, cite_meta_by_art)
    findings += _check_c3_superseded_lineage(latest_dcf, briefs, series_map, cite_meta_by_art)
    findings += _check_c4_basis_mixing(store, latest_dcf, briefs)
    findings += _check_c5_prebrief_cutoff(store, issuer_id, briefs, series_map)
    findings += _check_c6_price_dates(store, ticker, as_of, latest_dcf, briefs, series_map)
    findings += _check_c7_trigger_handshake(store, issuer_id)
    findings += _check_c10_hygiene(latest_dcf, briefs)

    checked: dict[str, Any] = {
        "dcf": (
            {
                "id": int(latest_dcf["id"]),
                "observed_on": str(latest_dcf["observed_on"])[:10],
                "value": float(latest_dcf["value"]) if is_number(latest_dcf["value"]) else None,
                "cleared": dcf_judge.is_cleared(store, ticker),
            }
            if latest_dcf is not None
            else None
        ),
        **{
            kind: (
                {
                    "id": int(briefs[kind]["id"]),
                    "period_end": _iso_date(briefs[kind]["period_end"]),
                }
                if kind in briefs
                else None
            )
            for kind in BRIEF_KINDS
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


def artifact_authors(store: KernelStore, ticker: str, *, on: str | None = None) -> list[str]:
    """Every author model recorded on the latest DCF and latest briefs for ``ticker``."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    found: list[str] = []
    latest_dcf = dcf.latest(store, ticker, end=as_of)
    if latest_dcf is not None:
        found.extend(dcf_judge.authors(store, latest_dcf))
    for art in _latest_briefs(store, store.issuer_id(ticker)).values():
        model = str(art["model"] or "").strip()
        if model and modeleval.family(model) in judge.ORDER:
            found.append(model)
    return list(dict.fromkeys(found))


def _strip_models(text: str, extra_models: Iterable[str] = ()) -> str:
    """Strip author/judge model identifiers so the cohesion packet stays strictly blind."""
    cleaned = _MODEL_LINE.sub("", text)
    cleaned = _MODEL_ID_ANY.sub("[redacted-model]", cleaned)
    for name in extra_models:
        bare = name.strip().lower().rpartition("/")[2]
        if len(bare) >= 4:
            cleaned = re.sub(re.escape(bare), "[redacted-model]", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2 - 40
    return (
        text[:half].rstrip() + "\n\n[... trimmed for packet budget ...]\n\n" + text[-half:].lstrip()
    )


def _dcf_summary_text(
    store: KernelStore, ticker: str, row: sqlite3.Row, authors: Sequence[str]
) -> str:
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    scenarios = cast(dict[str, Any], detail.get("scenarios") or {})
    source = cast(dict[str, Any], detail.get("source") or {})
    cleared = dcf_judge.is_cleared(store, ticker)

    lines: list[str] = [
        f"DCF run: [s:{int(row['id'])}], engine={detail.get('engine')}, "
        f"observed_on={str(row['observed_on'])[:10]}, inputs_as_of={dcf.inputs_as_of(row)}, "
        f"clearance={'cleared' if cleared else 'ungraded_or_pending'}",
        f"Headline value per share: {row['value']} {row['currency'] or ''}".strip(),
    ]
    if scenarios:
        lines.append("Scenarios: " + json.dumps(scenarios, ensure_ascii=False, sort_keys=True))
    key_outputs = {
        k: outputs[k]
        for k in (
            "value_per_share",
            "wacc",
            "cost_of_equity",
            "pv_flows_m",
            "pv_terminal_m",
            "operating_value_m",
            "equity_value_m",
        )
        if k in outputs
    }
    if key_outputs:
        lines.append("Key outputs: " + json.dumps(key_outputs, ensure_ascii=False, sort_keys=True))
    if isinstance(outputs.get("exit"), dict):
        exit_summary: dict[str, dict[str, Any]] = {}
        for case, horizons in sorted(cast(dict[str, Any], outputs["exit"]).items()):
            if not isinstance(horizons, dict):
                continue
            exit_summary[case] = {
                h: {
                    k: v
                    for k, v in cast(dict[str, Any], entry).items()
                    if k in ("irr", "irr_reason", "exit_multiple", "holding_years", "exit_equity_m")
                }
                for h, entry in sorted(cast(dict[str, Any], horizons).items())
                if isinstance(entry, dict)
            }
        lines.append(
            "Exit IRR (Y5/Y10): " + json.dumps(exit_summary, ensure_ascii=False, sort_keys=True)
        )
    key_inputs = {k: inputs[k] for k in sorted(inputs) if not k.startswith("_")}
    if key_inputs:
        lines.append(
            "Key levers & inputs: " + json.dumps(key_inputs, ensure_ascii=False, sort_keys=True)
        )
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
        val = prose.get(k) or ap.get(k)
        if isinstance(val, str) and val.strip():
            lines.append(f"Assumption {k}: {_norm_ws(val)}")
    return _trim(_strip_models("\n".join(lines), authors), ARTIFACT_CHAR_BUDGET)


def packet_cohesion(
    store: KernelStore,
    ticker: str,
    *,
    on: str | None = None,
    gate: bool = True,
) -> CohesionPacket:
    """Build a compact, blind cross-artifact packet combining DCF + 3 briefs + Tier-1 findings."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    authors = artifact_authors(store, ticker, on=as_of)
    latest_dcf = dcf.latest(store, ticker, end=as_of)
    briefs = _latest_briefs(store, store.issuer_id(ticker))
    report = check_cohesion(store, ticker, on=as_of) if gate else None

    artifact_texts: dict[str, str] = {}
    sections: list[str] = [f"Company: {ticker}. Cross-artifact cohesion review date: {as_of}."]

    if latest_dcf is not None:
        dcf_txt = _dcf_summary_text(store, ticker, latest_dcf, authors)
        artifact_texts["dcf"] = dcf_txt
        sections += ["", "## Artifact: dcf", dcf_txt]

    for kind in BRIEF_KINDS:
        art = briefs.get(kind)
        if art is None:
            continue
        cleaned = _trim(_strip_models(str(art["body_md"] or ""), authors), ARTIFACT_CHAR_BUDGET)
        artifact_texts[kind] = cleaned
        sections += [
            "",
            f"## Artifact: {kind} (id={int(art['id'])}, period_end={_iso_date(art['period_end'])})",
            cleaned,
        ]

    if report is not None:
        sections += ["", "## Tier-1 deterministic findings (facts from code)"]
        if report.findings:
            sections.extend(f"- {f}" for f in report.findings)
        else:
            sections.append("- No Tier-1 findings.")

    checked = (
        report.artifacts_checked
        if report is not None
        else {
            "dcf": int(latest_dcf["id"]) if latest_dcf is not None else None,
            **{k: int(briefs[k]["id"]) if k in briefs else None for k in BRIEF_KINDS},
        }
    )
    return CohesionPacket(
        ticker=ticker,
        as_of=as_of,
        text="\n".join(sections),
        artifact_texts=artifact_texts,
        artifacts_checked=checked,
        report=report,
    )


def _canonical_artifact(name: Any, available: Mapping[str, str]) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    raw = name.strip().lower()
    head = raw.split(":", 1)[0]
    mapped = _ARTIFACT_ALIASES.get(raw) or _ARTIFACT_ALIASES.get(head)
    return mapped if mapped in available else None


def _quote_in_text(text: str, quote: str) -> bool:
    needle = _norm_ws(quote)
    haystack = _norm_ws(text)
    return len(needle) >= 3 and needle in haystack


def parse_cohesion(
    p: CohesionPacket, text: str, dimensions: Sequence[str]
) -> tuple[dict[str, Any], list[str]]:
    """Parse and verify judge JSON reply (scores + verbatim-quoted contradictions)."""
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0].strip() if "\n" in body else body[3:]
    start, end = body.find("{"), body.rfind("}")
    try:
        loaded: object = json.loads(body[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        return {}, ["The reply is not one JSON object"]
    reply = cast(dict[str, Any], loaded)
    faults: list[str] = []

    raw_scores = reply.get("scores")
    scores = cast(dict[str, Any], raw_scores) if isinstance(raw_scores, dict) else {}
    for dim in dimensions:
        if not is_number(val := scores.get(dim)) or not 1.0 <= float(val) <= 5.0:
            faults.append(f"scores.{dim} is not a number from 1 to 5")
    for k in scores:
        if k not in dimensions:
            faults.append(f"scores.{k} is not a dimension of the rubric")

    raw_contras = reply.get("contradictions")
    if not isinstance(raw_contras, list):
        return {}, [*faults, "contradictions is not a list"]
    verified_contras: list[dict[str, Any]] = []
    for idx, item in enumerate(cast(list[Any], raw_contras), 1):
        if not isinstance(item, dict):
            faults.append(f"Contradiction {idx} is not an object")
            continue
        c = cast(dict[str, Any], item)
        sev = c.get("severity")
        if sev not in SEVERITIES:
            faults.append(f"Contradiction {idx} has invalid severity {sev!r}; use P0, P1 or P2")
        dim_val = c.get("dimension")
        if dim_val is not None and dim_val not in dimensions:
            faults.append(f"Contradiction {idx} has unknown dimension {dim_val!r}")
        raw_arts = c.get("artifacts")
        if not isinstance(raw_arts, list):
            faults.append(f"Contradiction {idx} must name exactly two artifacts")
            continue
        arts_list = cast(list[Any], raw_arts)
        if len(arts_list) != 2:
            faults.append(f"Contradiction {idx} must name exactly two artifacts")
            continue
        art_a = _canonical_artifact(arts_list[0], p.artifact_texts)
        art_b = _canonical_artifact(arts_list[1], p.artifact_texts)
        if art_a is None:
            faults.append(f"Contradiction {idx} names unavailable artifact {arts_list[0]!r}")
        if art_b is None:
            faults.append(f"Contradiction {idx} names unavailable artifact {arts_list[1]!r}")
        qa = c.get("quote_a")
        qb = c.get("quote_b")
        if not isinstance(qa, str) or not qa.strip():
            faults.append(f"Contradiction {idx} has no quote_a")
        elif art_a is not None and not _quote_in_text(p.artifact_texts[art_a], qa):
            faults.append(f"Contradiction {idx} quote_a {qa!r} was not found verbatim in {art_a}")
        if not isinstance(qb, str) or not qb.strip():
            faults.append(f"Contradiction {idx} has no quote_b")
        elif art_b is not None and not _quote_in_text(p.artifact_texts[art_b], qb):
            faults.append(f"Contradiction {idx} quote_b {qb!r} was not found verbatim in {art_b}")
        for fld in ("defect", "resolution"):
            if not isinstance(c.get(fld), str) or not str(c[fld]).strip():
                faults.append(f"Contradiction {idx} has no {fld}")
        if not faults:
            entry: dict[str, Any] = {
                "severity": str(sev),
                "artifacts": [art_a, art_b],
                "quote_a": _norm_ws(str(qa)),
                "quote_b": _norm_ws(str(qb)),
                "defect": str(c["defect"]).strip(),
                "resolution": str(c["resolution"]).strip(),
            }
            if dim_val is not None:
                entry["dimension"] = str(dim_val)
            verified_contras.append(entry)

    if faults:
        return {}, faults
    summary = str(reply.get("summary") or "").strip()
    return {
        "scores": {dim: float(scores[dim]) for dim in dimensions},
        "contradictions": verified_contras,
        "summary": summary,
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
) -> tuple[str, str]:
    """Return ``('coherent' | 'contradictions_found', reason)``."""
    why: list[str] = []
    if blocks:
        why.append(f"{len(blocks)} Tier-1 block(s)")
    sevs = [
        str(c.get("severity") or "") for c in contradictions if c.get("severity") in ("P0", "P1")
    ]
    for s in ("P0", "P1"):
        if count := sevs.count(s):
            why.append(f"{count} {s} contradiction(s)")
    for dim, val in scores.items():
        if val < PASS_MARK:
            why.append(f"{dim} scored {val:g}, below {PASS_MARK:g}")
    if why:
        return "contradictions_found", "; ".join(why)
    return "coherent", "all Tier-1 checks, quote-verified contradictions, and X1-X6 scores pass"


def _save_run(store: KernelStore, started: str, detail: dict[str, Any]) -> dict[str, Any]:
    own = not store.in_transaction
    if own:
        store.begin()
    run_id = store.insert_one(
        "runs",
        {
            "job": JOB,
            "started_at": started,
            "ended_at": _now(),
            "status": "failed" if detail["verdict"] == "hold" else "ok",
            "reason_code": detail.get("reason_code"),
            "detail_json": json.dumps(detail, ensure_ascii=False, default=str),
        },
    )
    if own:
        store.commit()
    return {"id": run_id, **detail}


def grade_cohesion(
    store: KernelStore,
    ticker: str,
    judge_model: str,
    ask: Ask,
    *,
    on: str,
    gate: bool = True,
) -> dict[str, Any]:
    """Run Tier-2 blind cross-artifact cohesion judge and persist a ``cohesion_grade`` run."""
    ticker = kernel_ticker(ticker)
    as_of = _iso_date(on) or dt.date.today().isoformat()
    started = _now()
    p = packet_cohesion(store, ticker, on=as_of, gate=gate)
    rubric_text, dimensions = rubric()
    wrote = artifact_authors(store, ticker, on=as_of)
    judge_fam = modeleval.family(judge_model)
    wrote_fams = {modeleval.family(m) for m in wrote}
    independence = (
        "unknown_author"
        if not wrote
        else ("same_family" if judge_fam in wrote_fams else modeleval.CROSS)
    )
    tier1_blocks = [f.as_dict() for f in p.report.blocks] if p.report is not None else []
    tier1_banners = [f.as_dict() for f in p.report.banners] if p.report is not None else []
    tier1_flags = [f.as_dict() for f in p.report.flags] if p.report is not None else []

    detail: dict[str, Any] = {
        "ticker": ticker,
        "judged_on": as_of,
        "judge_model": judge_model,
        "judge_independence": independence,
        "author_models": wrote,
        "rubric_sha256": _sha(rubric_text),
        "skill_sha256": _sha(loop.skill("cohesion-judge")),
        "artifacts_checked": dict(p.artifacts_checked),
        "tier1": {
            "blocks": tier1_blocks,
            "banners": tier1_banners,
            "flags": tier1_flags,
        },
        "scores": {},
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
        return _save_run(store, started, detail)
    if len(p.text) > PACKET_CHARS:
        detail |= {
            "verdict": "hold",
            "reason_code": "packet_too_long",
            "reason": f"packet length {len(p.text):,} exceeds limit {PACKET_CHARS:,}",
        }
        return _save_run(store, started, detail)

    first = asked = prompt_cohesion(p)
    retried: list[str] = []
    parsed: dict[str, Any] = {}
    faults: list[str] = []
    for attempt in (1, 2):
        try:
            reply = ask(asked)
        except llm.LLMError as error:
            detail |= {
                "retried": retried,
                "verdict": "hold",
                "reason_code": "judge_failed",
                "reason": f"the judge call failed: {error.reason}",
            }
            return _save_run(store, started, detail)
        parsed, faults = parse_cohesion(p, reply, dimensions)
        if not faults:
            break
        if attempt == 1:
            retried = faults
            asked = _again(first, reply, faults)

    detail["retried"] = retried
    if faults:
        detail |= {
            "verdict": "hold",
            "reason_code": "judge_degraded",
            "reason": f"two replies failed verification: {'; '.join(faults)}",
        }
        return _save_run(store, started, detail)

    detail |= parsed
    v, reason = compute_verdict(
        cast(dict[str, float], parsed["scores"]),
        cast(list[dict[str, Any]], parsed["contradictions"]),
        tier1_blocks,
    )
    detail |= {"verdict": v, "reason_code": None, "reason": reason}
    return _save_run(store, started, detail)
