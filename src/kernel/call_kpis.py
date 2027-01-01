"""``call_kpis.extract``: KPIs an issuer states only on its earnings call (owner, 2026-11-30).

``call_kpis.json`` names the KPIs per issuer. One membership call per call transcript reads
the turns that name a KPI's terms; a transcript with no such turn costs no call. Code admits
a figure only when its quote is an exact substring of the cited passage and its value text
(``"over 119%"``) is in that quote and states the value.
An admitted figure is a fact for the transcript's quarter with the speaker, passage and quote. The model labels it ``reported`` (a figure
stated for the quarter) or ``management_claim`` (a bound or an approximation: "over",
"about"). A transcript read once (same prompt version and KPI set) is never sent again;
the loop runs this after each transcript fetch (``loop._pass``). An answer that is not JSON
is a ``parse_failed`` run, never a call that states no figure, so a later pass asks again.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import artifacts, commitments, facts, harness, llm, loop, passages, release
from kernel.extract import TRANSCRIPT_KINDS
from kernel.store import KernelStore
from kernel.transcripts import is_call

PROMPT_VERSION = "kernel-call-kpis@1"
EXTRACTOR = "kernel.call_kpis"
JOB = "call_kpis"
KINDS = ("reported", "management_claim")
SPECS = Path(__file__).with_name("call_kpis.json")
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
Writer = Callable[[str], str]


def specs(ticker: str) -> list[dict[str, Any]]:
    loaded = cast(dict[str, Any], json.loads(SPECS.read_text("utf-8")))
    return cast(list[dict[str, Any]], loaded.get(ticker.upper(), []))


def transcripts(store: KernelStore, issuer_id: int, quarters: int) -> list[Any]:
    """The newest call transcript per quarter: full calls before prepared remarks, copied
    bytes before uncopied stubs, issuer copies before aggregator copies."""
    best: dict[str, Any] = {}
    for doc in store.documents(issuer_id=issuer_id, kinds=sorted(TRANSCRIPT_KINDS)):
        end = str(doc["period_end"] or "")[:10]
        full = is_call(str(doc["url"] or ""))
        copied = doc["bytes_status"] == "copied"
        issuer = not str(doc["source"] or "").startswith("aggregator") and doc["quality_tier"] in (
            None,
            "issuer",
        )
        rank = (full, copied, issuer, int(doc["id"]))
        if end and (end not in best or rank > best[end][0]):
            best[end] = (rank, doc)
    return [best[end][1] for end in sorted(best, reverse=True)[:quarters]]


def prompt(
    ticker: str,
    period_end: str,
    wanted: Sequence[Mapping[str, Any]],
    texts: Sequence[passages.Passage],
) -> str:
    asks = [{"metric": s["metric"], "what": s["ask"]} for s in wanted]
    shown = [{"passage_id": p.passage_id, "speaker": p.speaker, "text": p.text} for p in texts]
    return (
        f"From {ticker}'s earnings call for the quarter ended {period_end}, find each figure "
        "below as management stated it for that quarter. Skip analysts' words, earlier "
        "quarters, forecasts and targets. Return only a JSON array, at most one item per "
        'metric: {"metric": key, "passage_id": int, "quote": exact words copied from that '
        'passage, "value_text": the exact words in the quote that state the figure, such as '
        '"over 119%", "value": the number, "kind": "reported" for a figure stated outright or '
        '"management_claim" for a bound or an approximation (over, more than, about)}. A '
        "figure that is not stated is left out; [] when none is.\n\n"
        f"<metrics>\n{json.dumps(asks, indent=1)}\n</metrics>\n\n"
        f"<passages>\n{json.dumps(shown, indent=1)}\n</passages>"
    )


def admit(
    raw: Mapping[str, Any], texts: Mapping[int, passages.Passage], metrics: set[str]
) -> tuple[dict[str, Any] | None, str | None]:
    """A grounded figure, or the reason it is rejected."""
    try:
        passage = texts[int(raw["passage_id"])]
        quote, said = str(raw["quote"]).strip(), str(raw["value_text"]).strip()
        value = float(raw["value"])
    except (KeyError, TypeError, ValueError):
        return None, "malformed"
    kind, metric = str(raw.get("kind")), str(raw.get("metric"))
    if metric not in metrics:
        return None, "unknown_metric"
    if kind not in KINDS:
        return None, "bad_kind"
    if passage.speaker_role == "analyst":
        return None, "analyst_words"
    if not quote or quote not in passage.text:
        return None, "quote_not_in_passage"
    if not said or said not in quote:
        return None, "value_not_in_quote"
    if [float(n.replace(",", "")) for n in _NUMBER.findall(said)] != [value]:
        return None, "value_text_disagrees"
    return {
        "metric": metric,
        "value": value,
        "said": said,
        "quote": quote,
        "kind": kind,
        "passage": passage,
    }, None


def parse(text: str) -> list[dict[str, Any]]:
    """``commitments.parse`` for ``deck_notes``, which handles an unreadable answer as a failed
    model call: ``LLMError("bad_output")``."""
    try:
        return commitments.parse(text)
    except commitments.UnreadableAnswerError as error:
        raise llm.LLMError("bad_output") from error


def _tried(store: KernelStore, head: Mapping[str, Any]) -> list[str]:
    """The outcome of each earlier call for this transcript, prompt version and KPI set. An
    ``ok`` run that does not prove its answer was readable is left out, so it is asked again."""
    same = ("document_id", "prompt", "metrics")
    runs = [(str(r["status"]), json.loads(r["detail_json"] or "{}")) for r in store.runs(JOB)]
    return [
        status
        for status, detail in runs
        if all(detail.get(k) == head[k] for k in same)
        and (status != "ok" or commitments.was_read(detail))
    ]


def _record(store: KernelStore, status: str, stamp: str, detail: Mapping[str, Any]) -> None:
    store.insert_one(
        "runs",
        {"job": JOB, "started_at": stamp, "ended_at": stamp, "status": status,
         "detail_json": json.dumps(detail, sort_keys=True)},
    )  # fmt: skip


def _asked_of(
    store: KernelStore, ticker: str, end: str, document_id: int
) -> tuple[str, list[passages.Passage]] | None:
    """The prompt for one transcript and the turns it shows; ``None`` when no turn names a KPI."""
    wanted = specs(ticker)
    texts = [
        p
        for p in passages.document(store, document_id)
        if any(term.lower() in p.text.lower() for s in wanted for term in s["terms"])
    ]
    return (prompt(ticker, end, wanted, texts), texts) if texts else None


def _input_key(ticker: str, end: str, asked: str) -> str:
    return artifacts.input_hash([PROMPT_VERSION, ticker, end, asked])


def answered(store: KernelStore) -> list[harness.Case]:
    """Each transcript a cloud model read under this prompt, newest first, with the figures it
    gave. One whose prompt would differ now is left out."""
    out: dict[int, harness.Case] = {}
    for row in reversed(store.runs(JOB)):
        ran = json.loads(row["detail_json"] or "{}")
        if (
            row["status"] != "ok"
            or ran.get("prompt") != PROMPT_VERSION
            or ran["document_id"] in out
            or llm.is_ollama(str(ran.get("model") or ""))
        ):
            continue
        ticker, end, document_id = str(ran["ticker"]), str(ran["period_end"]), ran["document_id"]
        now, issuer_id = _asked_of(store, ticker, end, document_id), store.issuer_id(ticker)
        if now is None or _input_key(ticker, end, now[0]) != ran["input_sha256"] or not issuer_id:
            continue
        gave = {
            str(fact["metric_key"]): float(fact["value"])
            for fact in store.release_facts(issuer_id, (EXTRACTOR,))
            if fact["document_id"] == document_id and fact["extractor_version"] == PROMPT_VERSION
        }
        out[document_id] = harness.Case(f"{ticker} {end} d{document_id}", now[0], gave)
    return list(out.values())


def figures(asked: str, answer: str) -> dict[str, float] | None:
    """The figures code admits from an answer to ``asked``; ``None`` when it refuses any."""
    shown = json.loads(asked.partition("<passages>")[2].rpartition("</passages>")[0])
    asks = json.loads(asked.partition("<metrics>")[2].partition("</metrics>")[0])
    texts = {
        int(p["passage_id"]): passages.Passage(
            int(p["passage_id"]), 0, "transcript_turn", p["speaker"], None, None, None, p["text"]
        )
        for p in shown
    }
    try:
        returned = commitments.parse(answer)
    except commitments.UnreadableAnswerError:
        return None
    out: dict[str, float] = {}
    for raw in returned:
        found, _ = admit(raw, texts, {str(a["metric"]) for a in asks})
        if found is None:
            return None
        out.setdefault(found["metric"], found["value"])
    return out


def extract(
    store: KernelStore, ticker: str, document: Any, writer: Writer, *, model: str | None
) -> dict[str, Any]:
    """The configured KPIs from one transcript, once per transcript, prompt version and KPI
    set: a transcript already read is never sent again, and an unreadable answer is asked again
    up to ``commitments.MAX_PARSE_TRIES`` times. The figures are dated at the issuer's own
    quarter end, not the calendar one a transcript is filed under."""
    issuer_id = int(document["issuer_id"])
    end = facts.fact_end(store, issuer_id, str(document["period_end"])[:10])
    wanted = specs(ticker)
    metrics = sorted(str(s["metric"]) for s in wanted)
    head = {"ticker": ticker, "period_end": end, "document_id": int(document["id"]),
            "prompt": PROMPT_VERSION, "metrics": metrics}  # fmt: skip
    tried = _tried(store, head)
    if "ok" in tried:
        return head | {"status": "reused"}
    if tried.count("parse_failed") >= commitments.MAX_PARSE_TRIES:
        return head | {"status": "parse_failed_unchanged"}
    found_turns = _asked_of(store, ticker, end, int(document["id"]))
    if found_turns is None:
        return head | {"status": "no_passage"}
    asked, texts = found_turns
    head |= {"input_sha256": _input_key(ticker, end, asked)}
    answer = writer(asked)
    model = artifacts.answered_by(answer, model)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    try:
        returned = commitments.parse(answer)
    except commitments.UnreadableAnswerError as error:
        failed = head | {"reason": str(error), "answer": answer[:500], "model": model}
        if own:
            store.begin()
        _record(store, "parse_failed", stamp, failed)
        if own:
            store.commit()
        return failed | {"status": "parse_failed"}
    by_id = {p.passage_id: p for p in texts}
    admitted: dict[str, dict[str, Any]] = {}
    rejected: dict[str, int] = {}
    refused: list[dict[str, Any]] = []  # kept whole, so a pattern in them can be seen
    for raw in returned:
        found, reason = admit(raw, by_id, {str(s["metric"]) for s in wanted})
        if found is None or found["metric"] in admitted:
            why = reason or "duplicate"
            rejected[why] = rejected.get(why, 0) + 1
            refused.append({"reason": why, "claim": raw})
        else:
            admitted[found["metric"]] = found
    kind = release.period_type(3, end, store.fiscal_year_end_month(issuer_id))
    labels = {str(s["metric"]): s for s in wanted}
    if own:
        store.begin()
    store.ensure_metrics(
        [
            {"key": m, "issuer_id": issuer_id, "family": "kpi", "label": labels[m]["label"],
             "unit": labels[m]["unit"], "cadence": "quarterly", "origin": EXTRACTOR}
            for m in sorted(admitted)
        ]
    )  # fmt: skip
    rows = [
        {
            "issuer_id": issuer_id,
            "metric_key": m,
            "period_end": end,
            "period_type": kind,
            "dims_json": "{}",
            "value": f["value"],
            "unit": labels[m]["unit"],
            "scope": "segment_or_kpi",
            "raw_label": labels[m]["label"],
            "raw_value_text": f["said"],
            "excerpt": f["quote"],
            "speaker": f["passage"].speaker,
            "kind": f["kind"],
            "document_id": int(document["id"]),
            "passage_id": f["passage"].passage_id,
            "locator_json": json.dumps({"passage": f["passage"].passage_id}),
            "extractor": EXTRACTOR,
            "extractor_version": PROMPT_VERSION,
            "captured_at": stamp,
            "status": "admitted",
        }
        for m, f in sorted(admitted.items())
    ]
    if rows:
        store.insert_rows("facts", rows)
    detail = head | {
        "returned": len(returned),
        "admitted": len(rows),
        "rejected": rejected,
        "refused": refused,
        "model": model,
    }
    if not returned:
        detail["answer"] = answer[:500]  # the proof ``commitments.was_read`` looks for
    _record(store, "ok", stamp, detail)
    if own:
        store.commit()
    return detail | {"status": "extracted"}


def run(
    store: KernelStore,
    ticker: str,
    writer: Writer,
    *,
    quarters: int = 8,
    model: str | None,
    now: Callable[[], dt.datetime] = dt.datetime.now,
) -> list[dict[str, Any]]:
    """Each of the last ``quarters`` call transcripts; a failed call is recorded and skipped."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None or not specs(ticker):
        return [{"ticker": ticker, "status": "no_call_kpis"}]
    done: list[dict[str, Any]] = []
    for doc in transcripts(store, issuer_id, quarters):
        if loop.protected(now()):  # the protected windows, checked before each call
            done.append({"ticker": ticker, "period_end": str(doc["period_end"])[:10],
                         "status": "protected_window"})  # fmt: skip
            continue
        try:
            done.append(extract(store, ticker, doc, writer, model=model))
        except Exception as error:  # one failed call never stops the other quarters
            if store.in_transaction:
                store.rollback()
            done.append({"ticker": ticker, "period_end": str(doc["period_end"])[:10],
                         "status": "failed", "reason": type(error).__name__})  # fmt: skip
    return done
