"""``prebrief.*``: the pre-earnings brief, written before each expected print (legacy
``earnings_brief`` parity: portfolio names, a 7-day window, at most one refresh on changed
evidence, and only the day before the print).

The expected print is last year's same-quarter SEC acceptance + 364 days (the same weekday a
year on). The brief is due 3 days before it. Evidence is the last readout's bundle without its
full passages: the facts and code verdicts the next quarter must clear, the last readout's
"What to verify next quarter" and "What management said", guidance passages, six quarters of
KPI history and the owner's open watch items and questions. The kernel has no consensus or
valuation yet (K7), and the brief says so. The body goes through the same gate as a readout,
with the rule verdicts of the last judged quarter.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, cast

from kernel import (
    artifacts,
    ask,
    commitments,
    extract,
    issuers,
    loop,
    passages,
    thesis,
    valuation,
)
from kernel.store import KernelStore

KIND = "pre_earnings_brief"
PROMPT_VERSION = "kernel-prebrief@10"  # 10: plain-spoken voice, prose/absence checks; 9: fact tokens; 8: 3-lane DCF model drivers table; 7: dated valuation in evidence, price-implied setup, grounding rules
PRINT_LAG_DAYS = 364  # a year on, the same weekday
MAX_RELEASE_LAG_DAYS = 150  # ignore late backfilled fetch timestamps as proxy filing dates
DUE_DAYS = 3  # the brief exists this many days before the print
WINDOW_DAYS = 7  # it is first written this many days before (legacy BRIEF_WINDOW_DAYS)
REFRESH_DAYS = 1  # changed evidence rewrites it only this close (legacy REFRESH_WINDOW_DAYS)
GUIDANCE_LIMIT = 12
DECK_SOURCE = "slide deck"
GUIDANCE_TERMS = "guidance outlook expect expects expected forecast target"
NO_TONE = (
    "call tone: the kernel holds fewer than two call transcripts, so the brief draws no tone change"
)
NO_CONSENSUS = (
    "consensus: the kernel holds no consensus estimate for this quarter, so the brief sets no "
    "beat or miss bar from consensus"
)
TONE_CALLS, TONE_PER_CALL = 5, 6  # the last call and up to four before it, as legacy compared
TONE_TERMS = "confident demand pressure headwind tailwind uncertain expect momentum cautious"
_SECTIONS = ("What to verify next quarter", "What management said")
RELEASE_KINDS = (
    "sec_earnings_filing",
    "ir_press_release",
    "ir_earnings_release",
    "legacy:ir_press_release",
)


@dataclass(frozen=True)
class Schedule:
    ticker: str
    period_end: str  # the quarter the coming print reports
    last_period: str  # the last judged quarter, whose verdicts the brief cites
    year_ago_accepted: str
    expected_print: str
    due: str


@dataclass
class BriefResult:
    ticker: str
    status: str  # saved | reused | kept | refused | refused_unchanged | not_due | printed | ...
    period_end: str | None = None
    expected_print: str | None = None
    artifact_id: int | None = None
    revisions: int = 0
    failures: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    reason: str | None = None


def _period_after(ticker: str, period_end: str) -> str:
    return loop.quarter_before(period_end, -issuers.period_months(ticker))


def quarters(store: KernelStore, ticker: str) -> tuple[str, str, str] | None:
    """(last judged quarter, the coming quarter, the coming quarter a year earlier); a half for
    a semi-annual reporter. Accepts both SEC earnings filings and non-SEC IR press releases."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return None
    filed = [
        str(doc["period_end"])[:10]
        for doc in store.documents(issuer_id=issuer_id, kinds=list(RELEASE_KINDS))
        if doc["period_end"]
    ]
    last = ask.latest_period(store, issuer_id) or (max(filed) if filed else None)
    if last is None:
        return None
    upcoming = _period_after(ticker, last)
    return last, upcoming, loop.quarter_before(upcoming, 12)


def _yahoo_earnings_date(store: KernelStore, ticker: str, after: str) -> str | None:
    """Stored Yahoo earnings date as a labelled estimated fallback when no prior filing or
    issuer calendar exists."""
    for key in (f"earnings_date:{ticker}", f"multiples:{ticker}"):
        rows = store.series(key, latest_only=True)
        if not rows:
            continue
        detail = json.loads(rows[0]["detail_json"] or "{}")
        cand = str(detail.get("earnings_date") or detail.get("next_earnings_date") or "")[:10]
        if cand and cand > after:
            return cand
    return None


def _plausible_release_date(doc: Any, period_end: str) -> str | None:
    """Return ``filed_at`` when present, else ``fetched_at`` only if it falls within
    ``MAX_RELEASE_LAG_DAYS`` after ``period_end`` (avoiding late backfill dates)."""
    filed = doc["filed_at"]
    if filed:
        return str(filed)
    fetched = doc["fetched_at"]
    if not fetched:
        return None
    lag = (dt.date.fromisoformat(str(fetched)[:10]) - dt.date.fromisoformat(period_end[:10])).days
    return str(fetched) if 0 <= lag <= MAX_RELEASE_LAG_DAYS else None


def schedule(store: KernelStore, ticker: str) -> Schedule | None:
    found = quarters(store, ticker)
    issuer_id = store.issuer_id(ticker)
    if found is None or issuer_id is None:
        return None
    last, upcoming, year_ago = found
    # 1. Explicit issuer calendar in issuers.json when configured
    cal_date = issuers.calendar(ticker).get(upcoming)
    if cal_date:
        printed_day = dt.date.fromisoformat(cal_date[:10])
        due = printed_day - dt.timedelta(days=DUE_DAYS)
        return Schedule(
            ticker, upcoming, last, "issuer_calendar", printed_day.isoformat(), due.isoformat()
        )
    # 2. Same-quarter release a year earlier (SEC filing or non-SEC IR press release)
    accepted = sorted(
        date
        for doc in store.period_documents(issuer_id, year_ago)
        if doc["kind"] in RELEASE_KINDS and (date := _plausible_release_date(doc, year_ago))
    )
    if not accepted:
        # Fall back to prior-year SEC annual report filing date when no year-ago release exists
        accepted = sorted(
            str(doc["filed_at"])
            for doc in store.period_documents(issuer_id, year_ago)
            if doc["kind"] == "sec_annual_report"
            and doc["filed_at"]
            and 0
            <= (
                dt.date.fromisoformat(str(doc["filed_at"])[:10])
                - dt.date.fromisoformat(year_ago[:10])
            ).days
            <= MAX_RELEASE_LAG_DAYS
        )
    if accepted:
        printed_day = dt.date.fromisoformat(accepted[0][:10]) + dt.timedelta(days=PRINT_LAG_DAYS)
        due = printed_day - dt.timedelta(days=DUE_DAYS)
        return Schedule(
            ticker, upcoming, last, accepted[0], printed_day.isoformat(), due.isoformat()
        )
    # 3. Labelled Yahoo estimated earnings date fallback
    est = _yahoo_earnings_date(store, ticker, last)
    if est:
        printed_day = dt.date.fromisoformat(est)
        due = printed_day - dt.timedelta(days=DUE_DAYS)
        return Schedule(
            ticker, upcoming, last, "yahoo_estimated", printed_day.isoformat(), due.isoformat()
        )
    return None


def _section(body: str, title: str) -> str:
    found = re.search(rf"(?ms)^## {re.escape(title)}\s*$(.*?)(?=^## |\Z)", body)
    return found.group(1).strip() if found else ""


def _release_cutoff(store: KernelStore, issuer_id: int, period_end: str) -> dt.date | None:
    """Earliest plausible release date for ``period_end`` (so a pre-earnings brief can never
    retrieve post-release evidence rows even if run or backfilled after the release)."""
    dates = sorted(
        date[:10]
        for doc in store.period_documents(issuer_id, period_end)
        if doc["kind"] in RELEASE_KINDS and (date := _plausible_release_date(doc, period_end))
    )
    return dt.date.fromisoformat(dates[0]) if dates else None


def _pricing_days(
    store: KernelStore, issuer_id: int, period_end: str, as_of: dt.date
) -> tuple[dt.date, dt.date]:
    """``(capped_as_of, priced_day)`` capped before any stored release for ``period_end``."""
    cutoff = _release_cutoff(store, issuer_id, period_end)
    capped_as_of = min(as_of, cutoff - dt.timedelta(days=1)) if cutoff is not None else as_of
    return capped_as_of, min(capped_as_of, dt.date.today())


def bundle(store: KernelStore, plan: Schedule, as_of: dt.date) -> dict[str, Any]:
    issuer_id = store.issuer_id(plan.ticker)
    assert issuer_id is not None
    thesis.require_if_checked(store, plan.ticker, thesis.get(plan.ticker))
    capped_as_of, priced_day = _pricing_days(store, issuer_id, plan.period_end, as_of)
    evidence = ask.bundle(store, plan.ticker, GUIDANCE_TERMS, plan.last_period, as_of=priced_day)
    evidence.pop("passages")  # the full last-quarter text: only its guidance passages stay
    evidence.pop("question_passages")
    recent = {int(doc["id"]) for doc in store.period_documents(issuer_id, plan.last_period)}

    def guidance(decks: bool) -> list[dict[str, Any]]:
        found = passages.search(
            store, GUIDANCE_TERMS, ticker=plan.ticker, limit=200, any_term=True, decks=decks
        )
        found.sort(key=lambda p: p.kind != "deck_note")  # checked notes before raw page text
        return [
            {"cite": p.cite, "speaker": p.speaker, "kind": p.kind, "text": p.text}
            for p in found
            if p.document_id in recent  # the last quarter's guidance, not an older outlook
        ][:GUIDANCE_LIMIT]

    slides = [p | {"source": DECK_SOURCE} for p in guidance(decks=True)]
    evidence["guidance_passages"] = guidance(decks=False) + slides
    readouts = [
        row
        for row in store.artifacts_for(issuer_id, loop.KIND)
        if str(row["period_end"])[:10] == plan.last_period
    ]
    last = store.artifact_by_id(max(int(r["id"]) for r in readouts)) if readouts else None
    evidence["last_readout"] = (
        {"artifact_id": int(last["id"])}
        | {title: _section(str(last["body_md"]), title) for title in _SECTIONS}
        if last is not None
        else None
    )
    from kernel import lenses

    open_questions = [
        row
        for row in store.journal(issuer_id=issuer_id, status="open")
        if row["kind"] == "question"
    ]
    stale_rt = [
        row for row in open_questions if lenses.is_earlier_quarter(dict(row), plan.last_period)
    ]
    stale_ids = {int(row["id"]) for row in stale_rt}
    evidence["owner_open_items"] = [
        {"kind": row["kind"], "body": row["body"], "created_at": row["created_at"]}
        for row in open_questions
        if int(row["id"]) not in stale_ids
    ] + [
        {
            "kind": "decision",
            "body": str(row["notes"]),
            "created_at": str(row["decided_on"]),
        }
        for row in store.decisions(issuer_id=issuer_id, status="active")[:1]
        if row["notes"]
    ]
    if stale_rt:
        evidence["earlier_red_team_count"] = len(stale_rt)
    evidence["open_claims"] = commitments.open_claims(store, plan.ticker, plan.period_end)
    evidence["print"] = asdict(plan) | {"days_until": (_date(plan.expected_print) - as_of).days}
    evidence["consensus"] = [
        {
            "cite": f"[s:{row['id']}]",
            "measure": measure,
            "value": row["value"],
            "currency": row["currency"],
            "observed_on": row["observed_on"],
            "publisher": row["publisher"],
            "class": "third_party_consensus",
        }
        for measure in ("eps", "revenue")
        if (
            found := store.series(
                f"consensus:{plan.ticker}:{measure}_q:{plan.period_end}",
                end=capped_as_of.isoformat(),
                latest_only=True,
            )
        )
        for row in found
        if row["value"] is not None
    ]
    evidence["call_tone"] = call_tone(store, plan.ticker, issuer_id, through=plan.last_period)
    from kernel import drivers as _drivers

    if model := _drivers.owner_model(store, plan.ticker, priced_day.isoformat()):
        evidence["owner_dcf"] = _drivers.owner_dcf_evidence(model)
    evidence["gaps"] = ([] if evidence["consensus"] else [NO_CONSENSUS]) + (
        [] if len(evidence["call_tone"]) >= 2 else [NO_TONE]
    )
    return evidence


def call_tone(
    store: KernelStore, ticker: str, issuer_id: int, through: str | None = None
) -> list[dict[str, Any]]:
    """The same topics' passages from each recent call, newest first, for the tone change."""
    calls = sorted(
        (
            d
            for d in store.documents(issuer_id=issuer_id, kinds=sorted(extract.TRANSCRIPT_KINDS))
            if through is None or not d["period_end"] or str(d["period_end"])[:10] <= through
        ),
        key=lambda d: str(d["period_end"]),
        reverse=True,
    )[:TONE_CALLS]
    period = {int(d["id"]): str(d["period_end"])[:10] for d in calls}
    found = passages.search(
        store,
        f"{GUIDANCE_TERMS} {TONE_TERMS}",
        ticker=ticker,
        limit=500,
        any_term=True,
        decks=False,
    )
    by_call: dict[int, list[dict[str, Any]]] = {i: [] for i in period}
    for p in found:
        if p.document_id in by_call and len(by_call[p.document_id]) < TONE_PER_CALL:
            by_call[p.document_id].append({"cite": p.cite, "speaker": p.speaker, "text": p.text})
    return [{"period_end": period[i], "passages": rows} for i, rows in by_call.items() if rows]


def printed(store: KernelStore, plan: Schedule) -> bool:
    """The coming quarter's earnings filing or IR press release is in."""
    issuer_id = store.issuer_id(plan.ticker)
    return issuer_id is not None and any(
        str(doc["period_end"])[:10] == plan.period_end
        for doc in store.documents(issuer_id=issuer_id, kinds=list(RELEASE_KINDS))
    )


def _date(text: str) -> dt.date:
    return dt.date.fromisoformat(text[:10])


_PROMPT_ORDER = (
    "ticker",
    "period_end",
    "print",
    "valuation",
    "valuation_gaps",
    "consensus",
    "case",
    "rules",
    "facts",
    "open_claims",
    "owner_open_items",
    "gaps",
    "history",
    "last_readout",
    "sources",
)


def prompt(evidence: dict[str, Any]) -> str:
    shown = loop.compact_json(
        evidence, priority=_PROMPT_ORDER, tail=("guidance_passages", "call_tone")
    )
    return (
        "You write one pre-earnings brief. Follow the skill below, but you cannot run "
        "commands: the evidence is already gathered in the JSON that follows it. Cite only the "
        "exact cite tokens in that JSON (never invent [t:case] or [t:universal_*] tokens absent "
        "from the JSON); every number sits in a sentence with a cite whose value matches it at "
        "the precision you show. Return only the Markdown body.\n\n"
        f"<skill>\n{loop.skill('prebrief')}\n</skill>\n\n<evidence>\n{shown}\n"
        "</evidence>"
    )


def write(
    store: KernelStore,
    ticker: str,
    writer: loop.Writer,
    *,
    as_of: dt.date,
    model: str | None,
    window: bool = True,
    force: bool = False,
) -> BriefResult:
    """Write the brief when it is due. ``window=False`` writes it whatever the date (``--as-of``
    runs ahead of the season). ``force=True`` regenerates when the saved brief for the same
    evidence was written by a different/legacy model (idempotent per ``(evidence, model)``, and
    subsequent ``force=False`` runs resolve to the forced row)."""
    ticker = ticker.upper()
    plan = schedule(store, ticker)
    if plan is None:
        return BriefResult(ticker, "no_schedule", reason="no quarter or no year-ago SEC filing")
    head: dict[str, Any] = {"period_end": plan.period_end, "expected_print": plan.expected_print}
    days = max((_date(plan.expected_print) - as_of).days, 0)  # a late print is still due
    if printed(store, plan):
        return BriefResult(ticker, "printed", **head)
    if window and days > WINDOW_DAYS:
        return BriefResult(ticker, "not_due", **head)
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    evidence = bundle(store, plan, as_of)
    # A daily consensus sync stores a new row (new id and date) for the same number, so the
    # hash sees each estimate's measure, value and currency only.
    stable = {
        k: v
        for k, v in evidence.items()
        if k not in {"print", "consensus", "valuation", "valuation_gaps", "owner_dcf"}
    } | {
        "plan": asdict(plan),
        # a deck is read late and on its own schedule: it informs a brief and never causes one
        "guidance_passages": [
            p for p in evidence["guidance_passages"] if p.get("source") != DECK_SOURCE
        ],
        "consensus": [(c["measure"], c["value"], c["currency"]) for c in evidence["consensus"]],
    }
    key = artifacts.input_hash([json.dumps(stable, sort_keys=True, default=str)])
    forced_key = artifacts.input_hash([key, model]) if model else None
    if forced_key is not None:
        forced = store.artifact(
            kind=KIND, issuer_id=issuer_id, period_end=plan.period_end, input_sha256=forced_key
        )
        if forced is not None:
            return BriefResult(ticker, "reused", artifact_id=int(forced["id"]), **head)
    same = store.artifact(
        kind=KIND, issuer_id=issuer_id, period_end=plan.period_end, input_sha256=key
    )
    replacing = False
    if same is not None:
        if not force or not model or str(same["model"] or "").strip() == model:
            return BriefResult(ticker, "reused", artifact_id=int(same["id"]), **head)
        assert forced_key is not None
        key = forced_key
        replacing = True
    earlier = store.artifact(kind=KIND, issuer_id=issuer_id, period_end=plan.period_end)
    period_rows = [
        full
        for a in store.artifacts_for(issuer_id, KIND)
        if str(a["period_end"]) == plan.period_end
        and (full := store.artifact_by_id(int(a["id"]))) is not None
    ]
    period_keys = {str(r["input_sha256"]) for r in period_rows}
    written = sum(
        1
        for r in period_rows
        if not (
            r["model"]
            and any(
                str(r["input_sha256"]) == artifacts.input_hash([k, str(r["model"])])
                for k in period_keys
            )
        )
    )
    # One brief, then at most one refresh in the last REFRESH_DAYS (a late print stays at 0).
    if earlier is not None and window and not replacing and (days > REFRESH_DAYS or written >= 2):
        return BriefResult(ticker, "kept", artifact_id=int(earlier["id"]), **head)
    # A new gate, prompt or model tries again at once; unchanged ones wait, then stop.
    gate = f"{artifacts.GATE_VERSION}/{PROMPT_VERSION}/{model}"
    if store.refused(KIND, key, gate):
        return BriefResult(ticker, "refused_unchanged", **head)
    owner = thesis.require_if_checked(store, ticker, thesis.get(ticker))
    asked = prompt(evidence)
    # code-written, capped at the same pre-release snapshot as bundle() so ## Drivers and
    # ## Valuation share one price/DCF date (preventing C2/C5 conflicts).
    release_day = _release_cutoff(store, issuer_id, plan.period_end)
    capped_as_of, priced_day = _pricing_days(store, issuer_id, plan.period_end, as_of)
    # Cap supersession/look-ahead only when a stored release exists for the upcoming quarter
    # (historical pre-brief); live runs omit as_of so next-day international filings stay valid.
    cutoff = capped_as_of.isoformat() if release_day is not None else None
    priced = valuation.section(store, ticker, plan.last_period, priced_day)
    body = loop.assembled(
        store, ticker, plan.last_period, writer(asked, ticker), priced, as_of=priced_day
    )
    result = artifacts.SaveResult(saved=False)
    from kernel import drivers as _drivers

    present_topics: dict[str, str] = {}
    if isinstance(evidence.get("owner_dcf"), dict):
        present_topics["owner_dcf"] = _drivers.owner_dcf_topic_hint(
            cast(dict[str, Any], evidence["owner_dcf"])
        )
    verdicts, unported = artifacts.stored_verdicts(store, issuer_id, plan.last_period, owner)
    reported = artifacts.Reported(plan.last_period, store.fiscal_year_end_month(issuer_id))
    blocking_prose: list[artifacts.GateFailure] = []
    failed_targeted_sig: tuple[tuple[str, str, str], ...] | None = None
    fallback: str | None = None
    for attempt in range(2):
        prose_fails = artifacts.prose_checks(
            body,
            max_words=1_300 if attempt == 0 else None,
            present_topics=present_topics,
            store=store,
            check_voice=(attempt == 0),
        )
        blocking_prose = [f for f in prose_fails if f.reason == "false_absence_claim"]
        if prose_fails and attempt == 0:
            _, gate_fails, _ = artifacts.settled(
                store,
                body,
                owner,
                verdicts,
                unported,
                reported=reported,
                issuer_id=issuer_id,
                as_of=cutoff,
            )
            if not gate_fails and not blocking_prose:
                fallback = body
            rev_prompt = (
                loop.style_revision(body, prose_fails)
                if not gate_fails and not blocking_prose
                else loop.revision(
                    body,
                    [*prose_fails, *gate_fails],
                    asked,
                    evidence["guidance_passages"],
                    store=store,
                )
            )
            revised = writer(rev_prompt, ticker)
            body = loop.assembled(
                store, ticker, plan.last_period, revised, priced, as_of=priced_day
            )
            continue
        if blocking_prose:
            result = artifacts.SaveResult(saved=False, failures=blocking_prose)
            break
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=plan.period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=owner,
            verdict_period=plan.last_period,
            as_of=cutoff,
        )
        if result.saved:
            return BriefResult(
                ticker, "saved", artifact_id=result.artifact_id, revisions=attempt, **head
            )
        if attempt == 0:
            comb = [*prose_fails, *result.failures]
            repaired = loop.targeted_repair(
                body,
                comb,
                writer,
                ticker,
                evidence["guidance_passages"],
                store=store,
                extra_hints=list(present_topics.values()),
            )
            if repaired is None:
                failed_targeted_sig = loop.failure_sig(comb)
            revised = (
                repaired
                if repaired is not None
                else writer(
                    loop.revision(
                        body,
                        comb,
                        asked,
                        evidence["guidance_passages"],
                        store=store,
                    ),
                    ticker,
                )
            )
            body = loop.assembled(
                store, ticker, plan.last_period, revised, priced, as_of=priced_day
            )
    if (
        not result.saved
        and not blocking_prose
        and result.failures
        and loop.failure_sig(result.failures) != failed_targeted_sig
    ):
        rescued = loop.targeted_repair(
            body,
            result.failures,
            writer,
            ticker,
            evidence["guidance_passages"],
            store=store,
            extra_hints=list(present_topics.values()),
            max_paragraphs=4,
        )
        if rescued is not None:
            body = loop.assembled(
                store, ticker, plan.last_period, rescued, priced, as_of=priced_day
            )
            result = artifacts.save(
                store,
                kind=KIND,
                ticker=ticker,
                period_end=plan.period_end,
                body_md=body,
                input_sha256=key,
                model=model,
                prompt_version=PROMPT_VERSION,
                thesis=owner,
                verdict_period=plan.last_period,
                as_of=cutoff,
            )
            if result.saved:
                return BriefResult(
                    ticker, "saved", artifact_id=result.artifact_id, revisions=2, **head
                )
    if not result.saved and fallback is not None:
        body = fallback
        result = artifacts.save(
            store,
            kind=KIND,
            ticker=ticker,
            period_end=plan.period_end,
            body_md=body,
            input_sha256=key,
            model=model,
            prompt_version=PROMPT_VERSION,
            thesis=owner,
            verdict_period=plan.last_period,
            as_of=cutoff,
        )
        if result.saved:
            return BriefResult(ticker, "saved", artifact_id=result.artifact_id, revisions=1, **head)
    failures = [asdict(f) for f in result.failures][:20]
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    detail = head | {"ticker": ticker, "input_sha256": key, "gate": gate, "failures": failures}
    detail |= {"body_md": body}
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {
            "job": KIND,
            "started_at": stamp,
            "ended_at": stamp,
            "status": "refused",
            "reason_code": "gate_refused",
            "detail_json": json.dumps(detail),
        },
    )
    if own:
        store.commit()
    return BriefResult(ticker, "refused", revisions=1, failures=failures, **head)
