"""``kernel lens``: on-request research lenses, each one membership call through the gate.

- ``bear_case`` (legacy ``generate_bear_case``): the short side for one issuer from its SEC
  reports, latest quarter, thesis and tenets, saved as a gated artifact (``/r/<id>``).
- ``red_team`` (legacy ``src/redteam``): one falsifiable attack on a held name through the lens
  the legacy rotation gives that name this month, or, for the book, the three cross-book attacks
  (factor block, style drift, human capital). Each attack is an open journal ``question`` the
  owner answers with ``respond``: refute (a reason), accept (records a decision follow-up) or
  defer (once).
- ``exec_pay`` (legacy ``exec_comp_alignment``): does pay reward what the thesis tracks? From
  the latest DEF 14A (``acquire.sec_proxy``), the thesis rules and the year's insider Form 4
  lines (``insiders``), ranked by the legacy conviction score.

Evidence is assembled in code; the LLM only judges. ``artifacts.save`` gates every body (one
revision); a lens is never scheduled (owner decision: on request only).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import itertools
import json
import math
import re
import statistics
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, cast

from kernel import (
    acquire,
    artifacts,
    ask,
    decisions,
    extract,
    insiders,
    issuers,
    journal,
    loop,
    market,
    passages,
    portfolio,
    research,
    style,
    tenets,
    thesis,
    valuation,
)
from kernel.store import KernelStore

KINDS = {"bear_case": "bear-case", "red_team": "red-team", "exec_pay": "exec-pay"}  # -> skill
PROMPT_VERSION = "kernel-lens@1"
# Legacy LENS_NAMES, in order: the rotation index must match legacy for parity.
RED_TEAM_LENSES = (
    "shared_factor",
    "fx_translation",
    "competitive_encroachment",
    "model_vs_market",
    "missed_upside",
)
BOOK_LENSES = ("factor_block", "style_drift", "human_capital")
MIN_WEIGHT = 0.005  # legacy: the per-name pass skips names under 0.5% of the book
# Legacy engine.py static config: the owner's income factor and the names that share it.
OWNER_INCOME_FACTOR = "Big Tech / AI (compensation tied to a large-cap AI/tech employer)"
AI_LINKED = frozenset({"META", "GOOGL", "GOOG", "MSFT", "AMZN", "NVDA", "NOW", "VEEV", "RBRK"})
STRATEGY = (
    "GARP (growth-at-a-reasonable-price) core of concentrated, high-conviction single-name "
    "bets, sized well above an index weight; a passive-index sleeve (VTI/SPY/VOO) for "
    "diversification; a smaller momentum/thematic sleeve. Deliberately NOT broadly "
    "diversified: concentration is the strategy, not a bug."
)
CORRELATED, MIN_DAYS = 0.70, 60  # legacy crowding clusters: daily-return correlation >= 0.70
OWNER_KEYS = ("thesis", "key_driver", "tier_1_kpis", "thesis_breakers_qualitative")
OWNER_KEYS += ("competitive_watchlist",)
PROXY_TERMS = (
    "compensation incentive bonus performance metric goal target payout PSU RSU vesting "
    "salary peer group clawback hedging pledging say-on-pay pay versus performance"
)
PROXY_PASSAGES, PROXY_CHARS = 30, 50_000
CALL_PASSAGES = 12
_ITEM = re.compile(r"^##\s+(?P<lens>[^:\n]+):\s*(?P<title>.+)$", re.MULTILINE)
_LINE = re.compile(r"^\s*\**(Severity|Attack|Question|Proposed change)\**:\s*(.+)$", re.IGNORECASE)
Writer = Callable[[str, str], str]  # (prompt, ticker) -> Markdown


@dataclass
class Lensed:
    kind: str
    ticker: str
    status: str  # saved | reused | refused | no_source | skipped
    artifact_id: int | None = None
    period_end: str | None = None
    lens: str | None = None
    items: list[int] = field(default_factory=list[int])
    failures: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    reason: str | None = None
    relabelled: list[dict[str, object]] = field(default_factory=list[dict[str, object]])


def lens_for(ticker: str, day: dt.date) -> str:
    """Legacy ``lens_for``: sha256 of the ticker plus a month counter, so a name never gets
    the same lens two months running and the choice is reproducible."""
    seed = int(hashlib.sha256(ticker.upper().encode("utf-8")).hexdigest(), 16)
    return RED_TEAM_LENSES[(seed + day.year * 12 + day.month) % len(RED_TEAM_LENSES)]


def _roster_status(store: KernelStore, ticker: str) -> str | None:
    """Live holding status from the kernel roster, never from a thesis file's stale ``_status``."""
    sym = issuers.kernel_ticker(ticker)
    if sym in store.portfolio_tickers():
        return "portfolio"
    for name in ("evaluation", "watchlist"):
        if any(str(row["ticker"]).upper() == sym for row in store.owner_list(name)):
            return name
    return None


def _owner(store: KernelStore, ticker: str) -> dict[str, Any]:
    held = thesis.get(ticker)
    out = {k: held.document[k] for k in OWNER_KEYS if held and k in held.document}
    if out:
        status = _roster_status(store, ticker)
        if status is not None:
            out["roster_status"] = status
    return out


def _quarter(store: KernelStore, ticker: str) -> tuple[str | None, dict[str, Any]]:
    """The latest judged quarter's rules, case verdict, due claims and call turns."""
    issuer_id = store.issuer_id(ticker)
    period = ask.latest_period(store, issuer_id) if issuer_id is not None else None
    if period is None:
        return None, {}
    got = loop.evidence(store, ticker, period)
    keep = {k: got[k] for k in ("period_end", "rules", "case") if k in got}
    calls = [p for p in got["passages"] if p.get("speaker")] or got["passages"]
    return period, keep | {"claims_due": got.get("claims_due", []), "said": calls[:CALL_PASSAGES]}


def _proxy(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any] | None:
    issuer_id = store.issuer_id(ticker)
    docs = store.documents(issuer_id=issuer_id, kinds=[acquire.PROXY_KIND]) if issuer_id else []
    if not docs:
        return None
    doc = docs[0]
    owner = thesis.get(ticker)
    rules = list(owner.rules.values()) if owner else []
    words = " ".join([PROXY_TERMS, *(r.kpi_name for r in rules)])
    hits = [
        p
        for p in passages.search(store, words, ticker=ticker, limit=400, any_term=True, decks=False)
        if p.document_id == int(doc["id"])
    ]
    kept: list[passages.Passage] = []
    used = 0
    for p in hits[:PROXY_PASSAGES]:
        if used + len(p.text) > PROXY_CHARS:
            break
        used += len(p.text)
        kept.append(p)
    return {
        "proxy": {k: doc[k] for k in ("id", "url", "period_end", "filed_at")},
        "passages": [
            {"cite": p.cite, "text": p.text} for p in sorted(kept, key=lambda p: p.passage_id)
        ],
        "thesis_rules": [
            {"cite": f"[t:{r.rule_id}]", "kpi": r.kpi_name, "comparator": r.comparator}
            | {"threshold": r.threshold, "unit": r.unit}
            for r in rules
        ],
        "insider_activity": _insiders(store, ticker, today),
    }


def _insiders(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any]:
    """Legacy executive-pay evidence: the year's Form 4 lines ranked by conviction, plus the
    open-market tallies and signals, each line with its passage cite."""
    year = insiders.activity(store, ticker, today=today, days=365)
    ranked = insiders.signals(store, ticker, today=today)
    issuer_id = store.issuer_id(ticker)
    filed = store.documents(issuer_id=issuer_id, kinds=[extract.FORM4_KIND]) if issuer_id else []
    return {
        "window_days": 365,
        "form4_filings_on_file": len(filed),
        "open_market_buys": year["buys"],
        "open_market_sells": year["sells"],
        "signals": year["signals"],
        "ranked": ranked,
        "note": None if filed else "no Form 4 or 5 filing is on file for this issuer",
    }


def evidence(store: KernelStore, kind: str, ticker: str, today: dt.date) -> dict[str, Any]:
    ticker = ticker.upper()
    if kind == "exec_pay":
        got = _proxy(store, ticker, today)
        return {} if got is None else {"ticker": ticker, "as_of": today.isoformat()} | got
    _, quarter = _quarter(store, ticker)
    out: dict[str, Any] = {"ticker": ticker, "as_of": today.isoformat()}
    out |= {
        "quarter": quarter,
        "owner_thesis": _owner(store, ticker),
        "tenets": tenets.anchor(store),
    }
    if kind == "bear_case":
        company = research.evidence(store, ticker, today)
        return out | {"company": company} if company["sections"] or quarter else {}
    if not out["owner_thesis"] and not quarter:
        return {}  # legacy: no thesis on file, nothing to attack
    held = portfolio.book(store, today.isoformat())["weights"]
    v = valuation.compute(store, ticker, today)
    lens = lens_for(ticker, today)
    return out | {
        "lens": lens,
        "month": today.isoformat()[:7],
        "weight": valuation.cited(held[ticker]) if ticker in held else None,
        "other_holdings": [
            {"ticker": t, "weight": valuation.cited(r)}
            for t, r in sorted(held.items())
            if t != ticker and t not in portfolio.CASH_LIKE
        ],
        "valuation": v.evidence(),
        "valuation_gaps": v.gaps,
    }


def _correlated(store: KernelStore, names: list[str], day: str) -> list[list[str]]:
    """Groups of held names whose daily log returns correlate at or above 0.70 (legacy
    ``portfolio_correlation`` crowding clusters). Names only: the writer states no figure."""
    returns: dict[str, dict[str, float]] = {}
    for name in names:
        closes = market.adjusted(store, name, day)  # legacy: FMP dividend-adjusted closes
        returns[name] = {d: math.log(c / p) for (_, p), (d, c) in itertools.pairwise(closes)}
    links: dict[str, set[str]] = {n: set() for n in names}
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            days = sorted(set(returns[a]) & set(returns[b]))
            if (
                len(days) >= MIN_DAYS
                and _corr([returns[a][d] for d in days], [returns[b][d] for d in days])
                >= CORRELATED
            ):
                links[a].add(b)
                links[b].add(a)
    groups: list[list[str]] = []
    seen: set[str] = set()
    for start in names:
        if start in seen or not links[start]:
            continue
        group: set[str] = set()
        todo = [start]
        while todo:
            n = todo.pop()
            if n not in group:
                group.add(n)
                todo += sorted(links[n] - group)
        seen |= group
        groups.append(sorted(group))
    return groups


def _corr(xs: list[float], ys: list[float]) -> float:
    try:
        return statistics.correlation(xs, ys)
    except statistics.StatisticsError:  # a constant series correlates with nothing
        return 0.0


def book_evidence(
    store: KernelStore, today: dt.date
) -> tuple[dict[str, Any], dict[str, str], set[str]]:
    """``portfolio.evidence`` plus correlated groups, the style loadings, the stated strategy
    and the income factor."""
    bundle, verdicts, unported = portfolio.evidence(store, on=today)
    names = [h["ticker"] for h in bundle["holdings"] if h["ticker"] not in portfolio.CASH_LIKE]
    bundle |= {
        "lenses": list(BOOK_LENSES),
        "moved_together": _correlated(store, names, today.isoformat()),
        "style_loadings": style.book(store, today.isoformat()),
        "stated_strategy": STRATEGY,
        "owner_income_factor": OWNER_INCOME_FACTOR,
        "income_linked": [h for h in bundle["holdings"] if h["ticker"] in AI_LINKED],
        "tenets": tenets.anchor(store),
    }
    return bundle, verdicts, unported


def prompt(kind: str, bundle: Mapping[str, Any]) -> str:
    return (
        f"<skill>\n{loop.skill(KINDS[kind])}\n</skill>\n\n<evidence>\n"
        f"{json.dumps(bundle, indent=1, default=str)}\n</evidence>\n\nReturn only the Markdown body."
    )


def items(body: str) -> list[dict[str, str]]:
    """The ``## lens: title`` attacks of a red-team body with their four labelled lines."""
    marks = list(_ITEM.finditer(body))
    found: list[dict[str, str]] = []
    for n, mark in enumerate(marks):
        block = body[mark.end() : marks[n + 1].start() if n + 1 < len(marks) else len(body)]
        lines = {
            m.group(1).lower(): m.group(2).strip()
            for m in map(_LINE.match, block.splitlines())
            if m
        }
        if {"attack", "question", "proposed change"} <= set(lines):
            severity = lines.get("severity", "med").lower().strip("*. ")
            found.append(
                {"lens": mark.group("lens").strip().lower().replace(" ", "_")}
                | {"title": mark.group("title").strip(), "attack": lines["attack"]}
                | {"question": lines["question"], "proposed_change": lines["proposed change"]}
                | {"severity": severity if severity in {"high", "med", "low"} else "med"}
            )
    return found


def record_items(
    store: KernelStore,
    ticker: str | None,
    found: list[dict[str, str]],
    artifact_id: int | None,
    month: str,
    extra: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[int]:
    """One open journal question per attack; ``extra`` adds detail per lens (the style
    loadings the style-drift attack was judged from)."""
    return [
        journal.add(
            store,
            body=item["question"],
            kind="question",
            ticker=ticker,
            author="agent",
            detail=item
            | {"source": "red_team", "run_key": f"red_team_{month.replace('-', '_')}"}
            | {"artifact_id": artifact_id, "defer_count": 0}
            | dict((extra or {}).get(item["lens"], {})),
        )
        for item in found
    ]


def attacked(store: KernelStore, ticker: str | None, month: str) -> bool:
    key = f"red_team_{month.replace('-', '_')}"
    issuer_id = store.issuer_id(ticker) if ticker else None
    return any(
        r["kind"] == "question"
        and r["ticker"] == ticker
        and json.loads(r["detail_json"] or "{}").get("run_key") == key
        for r in store.journal(issuer_id=issuer_id)
    )


def write(
    store: KernelStore,
    kind: str,
    ticker: str,
    writer: Writer,
    *,
    today: dt.date,
    model: str | None,
    force: bool = False,
) -> Lensed:
    ticker = ticker.upper()
    if kind == "red_team" and not force and attacked(store, ticker, today.isoformat()[:7]):
        return Lensed(kind, ticker, "skipped", reason="this month's attack is on file")
    if store.issuer_id(ticker) is None:
        return Lensed(kind, ticker, "no_source", reason="unknown issuer")
    bundle = evidence(store, kind, ticker, today)
    if not bundle:
        return Lensed(kind, ticker, "no_source")
    weight = bundle.get("weight")
    if kind == "red_team" and weight and float(weight["value"] or 0) < MIN_WEIGHT:
        return Lensed(kind, ticker, "skipped", reason="under 0.5% of the book")
    if kind == "exec_pay":
        period = str(bundle["proxy"]["period_end"])[:10]
    else:
        sources = bundle.get("company", {}).get("sources") or [{"period_end": today.isoformat()}]
        period = (
            bundle["quarter"].get("period_end") or str(max(s["period_end"] for s in sources))[:10]
        )
    key = artifacts.input_hash([json.dumps(bundle, sort_keys=True, default=str)])
    issuer_id = int(store.issuer_id(ticker) or 0)
    same = store.artifact(kind=kind, issuer_id=issuer_id, period_end=period, input_sha256=key)
    if same is not None and not force:  # unchanged evidence: no new call
        return Lensed(kind, ticker, "reused", int(same["id"]), period, bundle.get("lens"))
    if same is not None:  # a forced run keeps its own version of the same evidence
        key = artifacts.input_hash([key, dt.datetime.now(dt.UTC).isoformat()])
    asked = prompt(kind, bundle)
    body = writer(asked, ticker).strip()
    if not body:
        return Lensed(kind, ticker, "refused", None, period, reason="empty reply")
    result = artifacts.SaveResult(saved=False)
    for attempt in range(2):
        result = artifacts.save(
            store,
            kind=kind,
            ticker=ticker,
            period_end=period,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=thesis.get(ticker),
            relabel=attempt == 1,
        )
        if result.saved or attempt:
            break
        body = writer(loop.revision(body, result.failures, asked, store=store), ticker).strip()
    if not result.saved:
        failures = [asdict(f) for f in result.failures][:20]
        return Lensed(kind, ticker, "refused", None, period, bundle.get("lens"), failures=failures)
    done = Lensed(kind, ticker, "reused" if result.reused else "saved", result.artifact_id, period)
    done.lens, done.relabelled = bundle.get("lens"), result.relabelled
    if result.reused or result.artifact_id is None:
        return done
    if kind == "red_team":
        saved = store.artifact_by_id(result.artifact_id)  # a currency label may be corrected in it
        attacks = items(str(saved["body_md"]) if saved is not None else body)
        done.items = record_items(store, ticker, attacks, result.artifact_id, today.isoformat()[:7])
    return done


def write_book(
    store: KernelStore, writer: Writer, *, today: dt.date, force: bool = False
) -> Lensed:
    """The cross-book red team: one call for the three book lenses, checked by the gate.
    The attacks are journal questions with no ticker (there is no book issuer to save under)."""
    month = today.isoformat()[:7]
    if not force and attacked(store, None, month):
        return Lensed("red_team", "BOOK", "skipped", reason="this month's attacks are on file")
    bundle, verdicts, unported = book_evidence(store, today)
    if bundle["as_of"] is None:
        return Lensed("red_team", "BOOK", "no_source", reason="no portfolio weights stored")
    asked = prompt("red_team", bundle | {"lens": "book"})
    body = writer(asked, "BOOK").strip()
    failures: list[artifacts.GateFailure] = []
    citations: list[dict[str, object]] = []
    for attempt in range(2):
        body, failures, citations = artifacts.settled(
            store, body, None, verdicts, unported, require_case=False, relabel=attempt == 1
        )
        if not failures or attempt:
            break
        body = writer(loop.revision(body, failures, asked, store=store), "BOOK").strip()
    if failures:
        shown = [asdict(f) for f in failures][:20]
        return Lensed("red_team", "BOOK", "refused", period_end=bundle["as_of"], failures=shown)
    found = items(body)
    done = Lensed("red_team", "BOOK", "saved", period_end=bundle["as_of"], lens="book")
    done.relabelled = artifacts.corrections(citations)
    style_read = {"style": bundle["style_loadings"]}
    done.items = record_items(store, None, found, None, month, {"style_drift": style_read})
    return done


def acquire_proxy(store: KernelStore, ticker: str, today: dt.date) -> dict[str, Any]:
    got = acquire.sec_proxy(store, ticker=ticker.upper(), today=today)
    done = extract.document(store, got.document_id) if got.document_id is not None else None
    return asdict(got) | {"extract": done.status if done else None}


RESPONSES = ("refute", "accept", "defer")
EARLIER_QUARTER_TAG = "from an earlier quarter"


def is_earlier_quarter(item: Mapping[str, Any], latest_period_end: str | None) -> bool:
    """Whether an open red-team question predates the latest reported quarter end (never auto-closed)."""
    if not latest_period_end:
        return False
    raw_detail = item.get("detail_json")
    detail: dict[str, Any] = (
        json.loads(str(raw_detail))
        if isinstance(raw_detail, str) and raw_detail.strip()
        else dict(cast(Mapping[str, Any], raw_detail))
        if isinstance(raw_detail, Mapping)
        else {}
    )
    if detail.get("source") != "red_team":
        return False
    created = str(item.get("created_at") or "")[:10]
    if not created and detail.get("month"):
        created = f"{str(detail['month'])[:7]}-28"
    return bool(created) and created <= latest_period_end[:10]


def annotate_quarter_age(
    items_list: list[Any] | tuple[Any, ...], latest_period_end: str | None
) -> list[dict[str, Any]]:
    """Return open red-team items with an explicit ``quarter_age`` tag for earlier-quarter items,
    keeping every open item open until the owner responds."""
    out: list[dict[str, Any]] = []
    for row in items_list:
        entry = dict(row)
        entry["quarter_age"] = (
            EARLIER_QUARTER_TAG if is_earlier_quarter(entry, latest_period_end) else None
        )
        out.append(entry)
    return out


def respond(
    store: KernelStore, item_id: int, action: str, note: str | None = None
) -> dict[str, Any]:
    """Legacy forced response: refute needs the owner's reason; accept opens a follow-up
    intent; defer is allowed once (a second defer is refused and the item stays escalated)."""
    rows = store.journal(ids=[item_id])
    if not rows or rows[0]["kind"] != "question" or rows[0]["status"] != "open":
        raise ValueError(f"no open red-team item {item_id}")
    row = rows[0]
    detail: dict[str, Any] = json.loads(row["detail_json"] or "{}")
    if detail.get("source") != "red_team":
        raise ValueError(f"journal entry {item_id} is not a red-team item")
    if action not in RESPONSES:
        raise ValueError(f"action must be one of {', '.join(RESPONSES)}")
    if action == "refute" and not (note or "").strip():
        raise ValueError("refute needs your reason")
    if action == "defer" and detail.get("defer_count", 0) >= 1:
        raise ValueError("already deferred once: refute or accept it now")
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    follow_up = None
    if action == "defer":
        detail |= {"defer_count": 1, "deferred_at": stamp}
        fields: dict[str, Any] = {}
    else:
        if action == "accept" and row["ticker"]:
            follow_up = decisions.record(
                store,
                ticker=str(row["ticker"]),
                action="hold",
                note=f"Red-team accepted: {detail.get('proposed_change', row['body'])}",
            )
        detail |= {"response": action, "response_note": note, "responded_at": stamp}
        fields = {"status": "resolved"}
    store.update_journal(item_id, fields | {"detail_json": json.dumps(detail), "updated_at": stamp})
    if own:
        store.commit()
    return {"id": item_id, "action": action, "follow_up": follow_up}
