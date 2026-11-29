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
from importlib import resources
from typing import Any

from kernel import artifacts, ask, commitments, loop, passages, thesis
from kernel.store import KernelStore

KIND = "pre_earnings_brief"
PROMPT_VERSION = "kernel-prebrief@3"
PRINT_LAG_DAYS = 364  # a year on, the same weekday
DUE_DAYS = 3  # the brief exists this many days before the print
WINDOW_DAYS = 7  # it is first written this many days before (legacy BRIEF_WINDOW_DAYS)
REFRESH_DAYS = 1  # changed evidence rewrites it only this close (legacy REFRESH_WINDOW_DAYS)
GUIDANCE_LIMIT = 12
GUIDANCE_TERMS = "guidance outlook expect expects expected forecast target"
GAPS = (
    "consensus: the kernel holds no dated consensus estimate yet, so the brief sets no beat or "
    "miss bar from consensus",
    "valuation: the kernel holds no valuation yet, so the brief states no price or multiple view",
)
_SECTIONS = ("What to verify next quarter", "What management said")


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


def _quarter_after(period_end: str) -> str:
    return loop.quarter_before(period_end, -3)


def quarters(store: KernelStore, ticker: str) -> tuple[str, str, str] | None:
    """(last judged quarter, the coming quarter, the coming quarter a year earlier). The last
    quarter is the newest readout's, else the newest quarter an SEC earnings filing reports
    (a new holding before its first kernel readout)."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return None
    filed = [
        str(doc["period_end"])[:10]
        for doc in store.documents(issuer_id=issuer_id, kinds=["sec_earnings_filing"])
        if doc["period_end"]
    ]
    last = ask.latest_period(store, issuer_id) or (max(filed) if filed else None)
    if last is None:
        return None
    upcoming = _quarter_after(last)
    return last, upcoming, loop.quarter_before(upcoming, 12)


def schedule(store: KernelStore, ticker: str) -> Schedule | None:
    found = quarters(store, ticker)
    issuer_id = store.issuer_id(ticker)
    if found is None or issuer_id is None:
        return None
    last, upcoming, year_ago = found
    accepted = sorted(
        str(doc["filed_at"])
        for doc in store.period_documents(issuer_id, year_ago)
        if doc["kind"] == "sec_earnings_filing" and doc["filed_at"]
    )
    if not accepted:
        return None
    printed = dt.date.fromisoformat(accepted[0][:10]) + dt.timedelta(days=PRINT_LAG_DAYS)
    due = printed - dt.timedelta(days=DUE_DAYS)
    return Schedule(ticker, upcoming, last, accepted[0], printed.isoformat(), due.isoformat())


def _section(body: str, title: str) -> str:
    found = re.search(rf"(?ms)^## {re.escape(title)}\s*$(.*?)(?=^## |\Z)", body)
    return found.group(1).strip() if found else ""


def bundle(store: KernelStore, plan: Schedule, as_of: dt.date) -> dict[str, Any]:
    issuer_id = store.issuer_id(plan.ticker)
    assert issuer_id is not None
    evidence = ask.bundle(store, plan.ticker, GUIDANCE_TERMS, plan.last_period)
    evidence.pop("passages")  # the full last-quarter text: only its guidance passages stay
    evidence.pop("question_passages")
    recent = {int(doc["id"]) for doc in store.period_documents(issuer_id, plan.last_period)}
    found = passages.search(store, GUIDANCE_TERMS, ticker=plan.ticker, limit=200, any_term=True)
    evidence["guidance_passages"] = [
        {"cite": p.cite, "speaker": p.speaker, "kind": p.kind, "text": p.text}
        for p in found
        if p.document_id in recent  # the last quarter's guidance, not an older outlook
    ][:GUIDANCE_LIMIT]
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
    evidence["owner_open_items"] = [
        {"kind": row["kind"], "body": row["body"], "created_at": row["created_at"]}
        for row in store.journal(issuer_id=issuer_id, status="open")
        if row["kind"] in {"watch", "question"}
    ]
    evidence["open_claims"] = commitments.open_claims(store, plan.ticker, plan.period_end)
    evidence["print"] = asdict(plan) | {"days_until": (_date(plan.expected_print) - as_of).days}
    evidence["gaps"] = list(GAPS)
    return evidence


def printed(store: KernelStore, plan: Schedule) -> bool:
    """The coming quarter's SEC earnings filing is in. The expected date is only an estimate
    (VEEV printed 2025-11-20 but 2026-12-03), so a passed date alone is not a print."""
    issuer_id = store.issuer_id(plan.ticker)
    return issuer_id is not None and any(
        str(doc["period_end"])[:10] == plan.period_end
        for doc in store.documents(issuer_id=issuer_id, kinds=["sec_earnings_filing"])
    )


def _date(text: str) -> dt.date:
    return dt.date.fromisoformat(text[:10])


def _skill() -> str:
    return resources.files("kernel").joinpath("skills/prebrief/SKILL.md").read_text("utf-8")


def prompt(evidence: dict[str, Any]) -> str:
    return (
        "You write one pre-earnings brief. Follow the skill below, but you cannot run "
        "commands: the evidence is already gathered in the JSON that follows it. Cite only the "
        "cite tokens in that JSON; every number sits in a sentence with a cite whose value "
        "matches it at the precision you show. Return only the Markdown body.\n\n"
        f"<skill>\n{_skill()}\n</skill>\n\n<evidence>\n{json.dumps(evidence, indent=1)}\n"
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
) -> BriefResult:
    """Write the brief when it is due. ``window=False`` writes it whatever the date (``--as-of``
    runs ahead of the season)."""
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
    stable = {k: v for k, v in evidence.items() if k != "print"} | {"plan": asdict(plan)}
    key = artifacts.input_hash([json.dumps(stable, sort_keys=True, default=str)])
    same = store.artifact(
        kind=KIND, issuer_id=issuer_id, period_end=plan.period_end, input_sha256=key
    )
    if same is not None:
        return BriefResult(ticker, "reused", artifact_id=int(same["id"]), **head)
    earlier = store.artifact(kind=KIND, issuer_id=issuer_id, period_end=plan.period_end)
    if earlier is not None and window and days > REFRESH_DAYS:
        return BriefResult(ticker, "kept", artifact_id=int(earlier["id"]), **head)
    gate = f"{artifacts.GATE_VERSION}/{PROMPT_VERSION}"
    if store.refused(KIND, key, gate):  # retry when the evidence, gate or prompt changes
        return BriefResult(ticker, "refused_unchanged", **head)
    owner = thesis.get(ticker)
    asked = prompt(evidence)
    body = writer(asked, ticker)
    result = artifacts.SaveResult(saved=False)
    for attempt in range(2):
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
        )
        if result.saved:
            return BriefResult(
                ticker, "saved", artifact_id=result.artifact_id, revisions=attempt, **head
            )
        if attempt == 0:
            body = writer(loop.revision(body, list(result.failures), asked), ticker)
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
