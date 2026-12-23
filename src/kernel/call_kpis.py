"""``call_kpis.extract``: KPIs an issuer states only on its earnings call (owner, 2026-11-30).

``call_kpis.json`` names the KPIs per issuer. One membership call per call transcript reads
the turns that name a KPI's terms; a transcript with no such turn costs no call. Code admits
a figure only when its quote is an exact substring of the cited passage and its value text
(``"over 119%"``) is in that quote and states the value: the financial-narrative grounding
rule in ``directives/llm_calls.md``. An admitted figure is a fact for the transcript's
quarter with the speaker, passage and quote. The model labels it ``reported`` (a figure
stated for the quarter) or ``management_claim`` (a bound or an approximation: "over",
"about"). A transcript read once (same prompt version and KPI set) is never sent again;
the loop runs this after each transcript fetch (``loop._pass``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from kernel import artifacts, facts, loop, passages, release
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
    start, end = text.find("["), text.rfind("]")
    try:
        loaded: object = json.loads(text[start : end + 1]) if start >= 0 else []
    except ValueError:
        return []
    items = cast(list[object], loaded) if isinstance(loaded, list) else []
    return [cast(dict[str, Any], item) for item in items if isinstance(item, dict)]


def extract(
    store: KernelStore, ticker: str, document: Any, writer: Writer, *, model: str | None
) -> dict[str, Any]:
    """The configured KPIs from one transcript, once per transcript, prompt version and KPI
    set: a transcript already read is never sent again. The figures are dated at the issuer's
    own quarter end, not the calendar one a transcript is filed under."""
    issuer_id = int(document["issuer_id"])
    end = facts.fact_end(store, issuer_id, str(document["period_end"])[:10])
    wanted = specs(ticker)
    metrics = sorted(str(s["metric"]) for s in wanted)
    head = {"ticker": ticker, "period_end": end, "document_id": int(document["id"]),
            "prompt": PROMPT_VERSION, "metrics": metrics}  # fmt: skip
    if any(
        {
            k: json.loads(r["detail_json"] or "{}").get(k)
            for k in ("document_id", "prompt", "metrics")
        }
        == {k: head[k] for k in ("document_id", "prompt", "metrics")}
        for r in store.runs(JOB)
    ):
        return head | {"status": "reused"}
    texts = [
        p
        for p in passages.document(store, int(document["id"]))
        if any(term.lower() in p.text.lower() for s in wanted for term in s["terms"])
    ]
    if not texts:
        return head | {"status": "no_passage"}
    asked = prompt(ticker, end, wanted, texts)
    key = artifacts.input_hash([PROMPT_VERSION, ticker, end, asked])
    head |= {"input_sha256": key}
    returned = parse(writer(asked))
    by_id = {p.passage_id: p for p in texts}
    admitted: dict[str, dict[str, Any]] = {}
    rejected: dict[str, int] = {}
    for raw in returned:
        found, reason = admit(raw, by_id, {str(s["metric"]) for s in wanted})
        if found is None or found["metric"] in admitted:
            why = reason or "duplicate"
            rejected[why] = rejected.get(why, 0) + 1
        else:
            admitted[found["metric"]] = found
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    kind = release.period_type(3, end, store.fiscal_year_end_month(issuer_id))
    labels = {str(s["metric"]): s for s in wanted}
    own = not store.in_transaction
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
        "model": model,
    }
    store.insert_one(
        "runs",
        {"job": JOB, "started_at": stamp, "ended_at": stamp, "status": "ok",
         "detail_json": json.dumps(detail, sort_keys=True)},
    )  # fmt: skip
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
