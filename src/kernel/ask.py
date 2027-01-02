"""``kernel ask``: one owner question, answered from kernel evidence through the readout gate.

Tool-less by design: the evidence is the readout bundle for the quarter (``loop.evidence``) with
only those of its passages that best match the question, every admitted fact of the last
``QUARTERS`` quarters, one line a metric, and the best matches from the issuer's other documents. One membership call writes the answer, or first asks for up to ``FOLLOW_UPS`` searches of
the stored passages (``SEARCH: <query>``), each answered by one more call;
``artifacts.check`` verifies every figure and verdict; a refused answer gets one revision, then the failures are shown above the unverified draft.
Each exchange is stored in ``conversations``/``messages``; a follow-up turn names its
conversation and sees the earlier turns. The ``PORTFOLIO`` scope answers next-dollar and swap
questions from ``portfolio.evidence`` (weights, posture, valuation and case verdicts) plus the
owner's current tenets as soft priors, never cited as facts (legacy Ask's Worldview anchor rode
the portfolio scope only).
"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from kernel import artifacts, facts, issuers, loop, passages, portfolio, tenets, thesis
from kernel.store import FISCAL_WEEK_DAYS, KernelStore

PROMPT_VERSION = "kernel-ask@7"  # 7: a line a metric, matching tables only; 6: follow-up searches, calculation tokens; 5: fact tokens
PORTFOLIO = "PORTFOLIO"
HISTORY_TURNS = 6  # earlier messages a follow-up shows the writer
NO_EVIDENCE = "Not in the evidence:"
QUARTERS = 6  # quarterly history offered to the writer
SEARCH_LIMIT = 12
TABLE_CHARS = 12_000  # the quarter's number tables: most of their figures are facts already
TABLE_DIGITS = 0.15  # prose measured under this share of digits, tables over it
FOLLOW_UPS, FOLLOW_UP_PASSAGES = 2, 8  # searches the writer may ask for, new passages of each
_SEARCH = re.compile(r"[\s`*]*SEARCH(?:\s+([A-Za-z0-9.-]+))?\s*:[ \t]*([^\n`]*)")
_STOP = frozenset(
    [
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "in",
        "on",
        "for",
        "to",
        "was",
        "were",
        "is",
        "are",
        "what",
        "how",
        "did",
        "does",
        "do",
        "its",
        "it",
        "their",
        "with",
        "from",
        "by",
        "at",
        "as",
        "this",
        "that",
        "which",
        "who",
        "whom",
        "why",
        "when",
        "q1",
        "q2",
        "q3",
        "q4",
        "quarter",
        "year",
    ]
)
Writer = Callable[[str], str]  # prompt -> Markdown answer


@dataclass
class Answer:
    ticker: str
    question: str
    status: str  # answered | no_evidence | refused | unknown_issuer | no_evidence_period
    body: str = ""
    period_end: str | None = None
    conversation_id: int | None = None
    revisions: int = 0
    citations: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    failures: list[dict[str, str]] = field(default_factory=list[dict[str, str]])


def latest_period(store: KernelStore, issuer_id: int) -> str | None:
    """The newest quarter with a readout, else the newest with a code verdict."""
    readouts = store.artifacts_for(issuer_id, loop.KIND)
    if readouts:
        return max(str(row["period_end"])[:10] for row in readouts)
    periods = store.thesis_periods(issuer_id)
    return periods[0] if periods else None


def metric_history(
    store: KernelStore,
    ticker: str,
    issuer_id: int,
    period_end: str,
    cited: set[str],
) -> list[str]:
    """Six recent single-period quarters of non-cited metrics for ``ticker`` through ``period_end``."""
    found = facts.get(store, ticker, store.issuer_metric_keys(issuer_id))
    quarters = sorted(
        {
            f.period_end
            for f in found.facts
            if issuers.single_period(ticker, f.period_type) and f.period_end <= period_end
        },
        reverse=True,
    )[:QUARTERS]
    lines: dict[str, list[str]] = {}
    for f in sorted(found.facts, key=lambda f: f.period_end, reverse=True):
        if (
            f.period_end in quarters
            and f.dims == "{}"
            and f.cite not in cited
            and f.value is not None
        ):
            head = f"{f.metric_key} ({f.metric_label}), {f.unit}, {f.basis}"
            cell = f"{f.period_end} {f.period_type} {round(f.value, 4):.15g} {f.cite}"
            lines.setdefault(head, []).append(cell)
    return [f"{head}: " + "; ".join(cells) for head, cells in lines.items()]


def bundle(
    store: KernelStore, ticker: str, question: str, period_end: str, *, as_of: dt.date | None = None
) -> dict[str, Any]:
    issuer_id = store.issuer_id(ticker)
    assert issuer_id is not None
    evidence = loop.evidence(store, ticker, period_end, as_of=as_of)
    cited = {row["cite"] for row in evidence["facts"]}
    evidence["history"] = metric_history(store, ticker, issuer_id, period_end, cited)
    terms = _terms(question)
    evidence["passages"] = _trimmed(store, evidence["passages"], terms, issuer_id, period_end)
    shown = {
        row["cite"]
        for name in ("passages", "later_announcements")
        for row in evidence.get(name, ())
    }
    allowed_docs = (
        {
            int(d["id"])
            for d in store.documents(issuer_id=issuer_id)
            if not d["period_end"] or str(d["period_end"])[:10] <= period_end
        }
        if as_of is not None
        else None
    )
    evidence["question_passages"] = [
        {"cite": p.cite, "speaker": p.speaker, "kind": p.kind, "text": p.text}
        for p in passages.search(store, terms, ticker=ticker, limit=SEARCH_LIMIT, any_term=True)
        if p.cite not in shown and (allowed_docs is None or p.document_id in allowed_docs)
    ]
    return evidence


def short_book(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """The book with one line a figure. What most holdings share of a figure (unit, date,
    publisher, formula) is said once under ``figures``; a line names only what differs."""
    holdings = evidence.get("holdings", ())
    rows = [{"weight": h["weight"], **h.get("valuation", {})} for h in holdings]
    usual: dict[str, dict[str, Any]] = {}
    for name in dict.fromkeys(name for held in rows for name in held):
        given = [held[name] for held in rows if name in held]
        usual[name] = {
            key: Counter(row[key] for row in given if key in row).most_common(1)[0][0]
            for key in ("unit", "observed_on", "publisher", "formula", "label", "currency")
            if any(key in row for row in given)
        }

    def line(name: str, row: Mapping[str, Any], usual: Mapping[str, Any]) -> str:
        own = dict(row)
        value, cite = own.pop("value"), own.pop("cite")
        peers = {
            key: "; ".join(f"{p['ticker']} {p['forward_pe']:.6g} {p['cite']}" for p in own.pop(key))
            for key in ("peers", "beside_the_median")
            if key in own
        }
        rest = {k: v for k, v in own.items() if usual.get(k) != v} | peers
        shown = "unavailable" if value is None else f"{value:.6g}"
        more = "".join(
            f", {k} {v if isinstance(v, str) else json.dumps(v)}" for k, v in rest.items()
        )
        return f"{name} {shown} {cite}{more}"

    return dict(evidence) | {
        "figures": usual,
        "posture": [line(name, row, {}) for name, row in evidence.get("posture", {}).items()],
        "zones": dict(h["zone"] for h in holdings),
        "holdings": [
            {k: v for k, v in h.items() if k not in {"weight", "valuation"}}
            | {"zone": h["zone"][0], "rows": [line(n, row, usual[n]) for n, row in held.items()]}
            for h, held in zip(holdings, rows, strict=True)
        ],
    }


def _is_table(text: str) -> bool:
    shown = [c for c in html.unescape(text) if not c.isspace()]
    return sum(c.isdigit() for c in shown) >= TABLE_DIGITS * max(1, len(shown))


def _trimmed(
    store: KernelStore,
    given: list[dict[str, Any]],
    terms: str,
    issuer_id: int,
    period_end: str,
) -> list[dict[str, Any]]:
    """All that was said and written in the quarter, and the number tables that best match the
    question, up to ``TABLE_CHARS``, in source order."""
    match = passages.match_expression(terms, any_term=True)
    day = dt.date.fromisoformat(period_end[:10])
    first, last = (
        (day + dt.timedelta(days=days)).isoformat()
        for days in (-FISCAL_WEEK_DAYS, FISCAL_WEEK_DAYS)
    )
    ranked = store.search_issuer_passages(match, issuer_id, first, last, limit=200) if match else []
    size = {row["cite"]: len(row["text"]) for row in given if _is_table(row["text"])}
    kept, used = set[str](), 0
    for row in ranked:
        cite = f"[p:{row['id']}]"
        if cite in size and used + size[cite] <= TABLE_CHARS:
            kept.add(cite)
            used += size[cite]
    return [row for row in given if row["cite"] not in size or row["cite"] in kept]


def _terms(question: str) -> str:
    return " ".join(w for w in question.lower().split() if w.strip("?.,'s") not in _STOP)


def _follow_up(
    store: KernelStore, wanted: re.Match[str], scope: str, evidence: Mapping[str, Any]
) -> dict[str, Any]:
    """One search the writer asked for, with the passages it adds to the evidence. It reads the
    named issuer, else the question's own; a question about the book searches every issuer."""
    ticker, query = (wanted[1] or scope).upper(), wanted[2].strip()
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None and ticker != PORTFOLIO:
        return {"search": query, "ticker": ticker, "passages": [], "note": "unknown ticker"}
    match = passages.match_expression(_terms(query), any_term=True)
    limit = SEARCH_LIMIT + FOLLOW_UP_PASSAGES  # the best matches are often in the evidence
    found = store.search_passages(match, issuer_id=issuer_id, limit=limit) if match else []
    given = json.dumps(evidence, default=str)
    new = [
        {
            "cite": f"[p:{row['id']}]",
            "ticker": store.ticker(int(row["issuer_id"])),
            "period_end": row["doc_period_end"],
            "speaker": row["speaker"],
            "kind": row["doc_kind"],
            "text": row["text"],
        }
        for row in found
        if f"[p:{row['id']}]" not in given
    ]
    return {"search": query, "ticker": ticker, "passages": new[:FOLLOW_UP_PASSAGES]}


def prompt(
    question: str,
    evidence: Mapping[str, Any],
    history: Sequence[Mapping[str, str]] = (),
    skill: str = "ask",
    searches: int = 0,
) -> str:
    """``searches`` is how many follow-up searches the writer may still ask for."""
    earlier = (
        "<conversation>\n"
        + "\n\n".join(f"{m['role']}: {m['body']}" for m in history)
        + "\n</conversation>\n\n"
        if history
        else ""
    )
    return (
        f"<skill>\n{loop.skill(skill)}\n</skill>\n\n<evidence>\n{json.dumps(evidence, default=str, ensure_ascii=False)}\n"
        f"</evidence>\n\n{earlier}<question>\n{question}\n</question>\n\nReturn only the answer in Markdown"
        + (
            f", or one line to search the stored passages first ({searches} left): "
            "SEARCH: <query> or SEARCH <TICKER>: <query>"
            if searches
            else ". No search is left"
        )
        + "."
    )


def history(
    store: KernelStore, conversation_id: int | None
) -> tuple[str | None, list[dict[str, str]]]:
    """The scope and the last answered turns of a conversation (gate refusals are left out)."""
    if conversation_id is None:
        return None, []
    found = [c for c in store.conversations() if int(c["id"]) == conversation_id]
    if not found:
        raise ValueError(f"no conversation {conversation_id}")
    turns = [
        {"role": str(m["role"]), "body": str(m["body"])}
        for m in store.messages(conversation_id)
        if m["role"] in {"user", "assistant"}
    ]
    return str(found[0]["scope"]), turns[-HISTORY_TURNS:]


def _answer(reply: str) -> str:
    """The answer in a reply; one that still asks for a search has none."""
    if _SEARCH.match(reply):
        return f"{NO_EVIDENCE} the follow-up searches did not find it."
    return reply.strip()


def purpose(store: KernelStore, ticker: str, conversation_id: int | None = None) -> str:
    """What ``harness.ROUTES`` calls this question: one about the whole portfolio shows what the
    owner holds, and a conversation keeps the subject it began with."""
    scope, _ = history(store, conversation_id)
    return "portfolio" if (scope or ticker).upper() == PORTFOLIO else "ask"


def ask(
    store: KernelStore,
    ticker: str,
    question: str,
    writer: Writer,
    *,
    period_end: str | None = None,
    model: str | None = None,
    conversation_id: int | None = None,
    today: dt.date | None = None,
) -> Answer:
    scope, earlier = history(store, conversation_id)
    ticker = (scope or ticker).upper()
    issuer_id = store.issuer_id(ticker)
    owner: thesis.Thesis | None = None
    if ticker == PORTFOLIO:
        evidence, verdicts, unported = portfolio.evidence(store, on=today or dt.date.today())
        evidence = short_book(evidence)
        evidence["tenets"] = tenets.anchor(store)
        period = evidence["as_of"]
        if period is None:
            return Answer(
                ticker,
                question,
                "no_evidence_period",
                f"{NO_EVIDENCE} no portfolio weights stored.",
            )
    elif issuer_id is None:
        return Answer(
            ticker, question, "unknown_issuer", f"{NO_EVIDENCE} the kernel has no {ticker}."
        )
    else:
        period = period_end or latest_period(store, issuer_id)
        if period is None:
            return Answer(
                ticker, question, "no_evidence_period", f"{NO_EVIDENCE} no quarter for {ticker}."
            )
        evidence = bundle(store, ticker, question, period)
        owner = thesis.get(ticker)
        verdicts, unported = artifacts.stored_verdicts(store, issuer_id, period, owner)
    skill = "portfolio" if ticker == PORTFOLIO else "ask"
    asked = prompt(question, evidence, earlier, skill, FOLLOW_UPS)
    reply = writer(asked)
    for left in reversed(range(FOLLOW_UPS)):
        if (wanted := _SEARCH.match(reply)) is None:
            break
        found = _follow_up(store, wanted, ticker, evidence)
        evidence.setdefault("follow_up_searches", []).append(found)
        asked = prompt(question, evidence, earlier, skill, left)
        reply = writer(asked)
    body = _answer(reply)
    failures: Sequence[artifacts.GateFailure] = ()
    citations: list[dict[str, object]] = []
    revisions = 0
    for attempt in range(2):
        body, failures, citations = artifacts.settled(
            store,
            body,
            owner,
            verdicts,
            unported,
            require_case=False,
            issuer_id=None if ticker == PORTFOLIO else issuer_id,
        )
        if not failures:
            break
        if attempt == 0:
            revisions = 1
            reply = writer(loop.revision(body, list(failures), asked, store=store))
            body = _answer(reply)
    model = artifacts.answered_by(reply, model)
    if failures:
        status = "refused"
    elif body.startswith(NO_EVIDENCE):
        status = "no_evidence"
    else:
        status = "answered"
    shown = [asdict(f) for f in failures][:20]
    answer = Answer(
        ticker,
        question,
        status,
        body,
        period,
        revisions=revisions,
        citations=citations if not failures else [],
        failures=shown,
    )
    said = (
        {"role": "assistant", "body": body, "citations_json": json.dumps(citations)}
        if not failures
        else {
            "role": "gate",
            "body": "The gate refused the answer:\n"
            + "\n".join(f"- {f['reason']}: {f['figure']}" for f in shown)
            + f"\n\n---\nUnverified draft (gate refused the figures above):\n\n{body}",
            "citations_json": json.dumps({"failures": shown, "refused_body": body}),
        }
    )
    answer.conversation_id = store.add_conversation(
        ticker,
        [
            {
                "role": "user",
                "body": question,
                "citations_json": json.dumps(
                    {"period_end": period, "model": model, "prompt_version": PROMPT_VERSION}
                ),
            },
            said,
        ],
        conversation_id,
    )
    return answer


# --- the Ask set (K6 exit check) -------------------------------------------------------------


def score(answer: Answer, expect: Mapping[str, Any]) -> tuple[bool, str]:
    """Pass rule: a must-refuse question is refused; any other is answered through the gate
    with a cite (a fact, passage or rule), states each expected value, and states the expected
    verdict word."""
    if expect.get("refuse"):
        ok = answer.status in {"no_evidence", "unknown_issuer"}
        return ok, "refused" if ok else f"should refuse, got {answer.status}"
    if answer.status != "answered":
        return False, answer.status
    if not answer.citations and "[t:" not in answer.body:  # a gated rule cite counts
        return False, "no cite"
    stated = [
        f for sentence in artifacts.sentences(answer.body) for f in artifacts.figures(sentence)
    ]
    for value in expect.get("values", []):
        if not any(abs(f.value - float(value)) <= f.tolerance * 1.0001 for f in stated):
            return False, f"missing value {value}"
    verdict = expect.get("verdict")
    if verdict and verdict.replace("_", " ") not in answer.body.lower():
        return False, f"missing verdict {verdict}"
    return True, "ok"


def evaluate(
    store: KernelStore, items: Sequence[Mapping[str, Any]], writer: Writer, *, model: str | None
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for item in items:
        answer = ask(
            store,
            str(item["ticker"]),
            str(item["question"]),
            writer,
            period_end=item.get("period_end"),
            model=model,
        )
        ok, why = score(answer, item.get("expect", {}))
        results.append(
            {
                "id": item["id"],
                "pass": ok,
                "why": why,
                "status": answer.status,
                "conversation_id": answer.conversation_id,
                "revisions": answer.revisions,
                "failures": answer.failures[:3],
            }
        )
    passed = sum(r["pass"] for r in results)
    return {
        "passed": passed,
        "total": len(results),
        "rate": passed / max(len(results), 1),
        "results": results,
    }
