"""``commitments.*``: management guidance and commitments as claim facts, judged in code (K6b).

Extraction is one membership call per issuer quarter over that quarter's call turns and
release pages. Code admits a claim only when its quote is an exact substring of the cited
passage and every number the claim carries is a figure in that quote. An admitted claim is a
``management_claim`` fact of metric ``claim:<target metric>`` for the target quarter, with
the quarter it was made in as a dimension and the quote, speaker and locator of its passage.

Judging keeps legacy say-do semantics (``compute/say_do.py``): ``ge``/``gt`` is met when the
reported figure reaches the target, ``le``/``lt`` mirrors it, ``eq`` is met within 5% of the
target. ``beat`` is met with 10% of the target to spare in the claim's direction. A range
(new in the kernel) is met inside its bounds, else ``below_range`` or ``above_range``: it has
no direction, so it is never a beat or a miss. No reported figure for the target quarter is ``cannot_judge``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from kernel import artifacts, calc, facts, loop, passages
from kernel.store import KernelStore

PROMPT_VERSION = "kernel-commitments@2"
EXTRACTOR = "kernel.commitments"
CLAIM = "claim:"
COMPARATORS = ("ge", "gt", "le", "lt", "eq", "range")
SPANS = {"quarter": "Q", "year": "FY"}  # the reported period type a claim is judged against
EQ_TOLERANCE = 0.05  # legacy say_do: "deliver about X" is met within 5% of X
BEAT_MARGIN = 0.10  # legacy say_do: a beat clears the target by 10% of it
MAX_CLAIMS = 25
_LEGACY_OUTCOME = {"hit": "met", "beat": "beat", "miss": "missed"}
_LEGACY_SCALE = {"millions": 1e6, "billions": 1e9}
Writer = Callable[[str], str]


@dataclass(frozen=True)
class Claim:
    fact_id: int
    metric_key: str  # the metric the claim is about, e.g. fin:revenue or calc:revenue_yoy
    made: str  # the quarter whose call or release made it
    target: str  # the quarter it is about
    comparator: str
    low: float
    high: float | None
    unit: str | None
    quote: str
    speaker: str | None
    formula: str | None = None  # the calc formula of a derived metric
    span: str = "quarter"  # quarter | year
    legacy: Mapping[str, Any] | None = None  # a carried-over legacy outcome and realized value


@dataclass(frozen=True)
class Outcome:
    claim: Claim
    status: str  # met | beat | missed | below_range | above_range | cannot_judge
    reported: float | None = None
    reported_fact_id: int | None = None
    reason: str | None = None


def _texts(store: KernelStore, issuer_id: int, period_end: str) -> list[passages.Passage]:
    found: list[passages.Passage] = []
    for doc in store.period_documents(issuer_id, period_end):
        if doc["kind"] in loop.SOURCE_KINDS:
            found += passages.document(store, int(doc["id"]))
    return found


def targets(store: KernelStore, issuer_id: int) -> list[str]:
    """Metric keys a claim may name: the issuer's own metrics and the readout formulas."""
    own = [k for k in store.issuer_metric_keys(issuer_id) if not k.startswith(CLAIM)]
    return sorted({*own, *(calc.metric_key(f) for f in loop.FORMULAS)})


def prompt(
    ticker: str, period_end: str, keys: Sequence[str], texts: Sequence[passages.Passage]
) -> str:
    shown = [{"passage_id": p.passage_id, "speaker": p.speaker, "text": p.text} for p in texts]
    return (
        f"List the forward-looking numeric guidance and commitments {ticker}'s management gave "
        f"in the quarter ended {period_end}: revenue or growth ranges, margin targets, unit or "
        "user goals, capital return amounts. Skip anything without a number, anything about a "
        "quarter already reported, and analysts' words. Return only a JSON array, at most "
        f"{MAX_CLAIMS} items, each: "
        '{"passage_id": int, "quote": exact words copied from that passage containing every '
        'number, "metric": one key from the list, "comparator": one of ge gt le lt eq range, '
        '"low": number, "high": number or null (range only), "unit": "percent" or a currency '
        'code or "count", "span": "quarter" or "year" (a full fiscal-year figure or growth), '
        '"target_period_end": YYYY-MM-DD of the quarter or fiscal-year end it is about}. '
        "Write money in units (1.3 billion = 1300000000) and percents as 12.5. "
        "A metric that fits no key is left out.\n\n"
        f"<metrics>\n{json.dumps(list(keys))}\n</metrics>\n\n"
        f"<passages>\n{json.dumps(shown, indent=1)}\n</passages>"
    )


def parse(text: str) -> list[dict[str, Any]]:
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = body.find("["), body.rfind("]")
    try:
        loaded: object = json.loads(body[start : end + 1]) if start >= 0 else []
    except ValueError:
        return []
    if not isinstance(loaded, list):
        return []
    return [
        cast(dict[str, Any], item) for item in cast(list[object], loaded) if isinstance(item, dict)
    ]


def _in_quote(value: float, quote: str) -> bool:
    for sentence in artifacts.sentences(quote) or [quote]:
        for figure in artifacts.figures(sentence):
            if abs(figure.value - abs(value)) <= figure.tolerance + 1e-9:
                return True
    return False


def admit(
    raw: Mapping[str, Any],
    texts: Mapping[int, passages.Passage],
    keys: set[str],
    period_end: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """A claim the source supports, normalised, or the reason it is not admitted."""
    try:
        passage = texts[int(raw["passage_id"])]
        quote = str(raw["quote"]).strip()
        low = float(raw["low"])
        high = None if raw.get("high") is None else float(raw["high"])
        target = dt.date.fromisoformat(str(raw["target_period_end"])[:10]).isoformat()
    except (KeyError, TypeError, ValueError):
        return None, "malformed"
    comparator, metric = str(raw.get("comparator")), str(raw.get("metric"))
    span = str(raw.get("span") or "quarter")
    if span not in SPANS:
        return None, "bad_span"
    if comparator not in COMPARATORS or (comparator == "range") != (high is not None):
        return None, "bad_comparator"
    if metric not in keys:
        return None, "unknown_metric"
    if not quote or quote not in passage.text:
        return None, "quote_not_in_passage"
    if not all(_in_quote(v, quote) for v in (low, high) if v is not None):
        return None, "number_not_in_quote"
    if target <= period_end:
        return None, "not_forward_looking"
    claim = {
        "metric": metric,
        "target": target,
        "comparator": comparator,
        "span": span,
        "low": low,
        "high": high,
        "unit": str(raw.get("unit") or "") or None,
        "quote": quote,
        "passage": passage,
    }
    return claim, None


def _row(issuer_id: int, made: str, claim: Mapping[str, Any], stamp: str) -> dict[str, Any]:
    passage = cast(passages.Passage, claim["passage"])
    bounds = {
        "comparator": claim["comparator"],
        "low": claim["low"],
        "high": claim["high"],
        "span": claim["span"],
    }
    return {
        "issuer_id": issuer_id,
        "metric_key": CLAIM + str(claim["metric"]),
        "period_end": claim["target"],
        "dims_json": json.dumps({"made": made, "span": claim["span"]}),
        "value": claim["low"],
        "text_value": json.dumps(bounds, sort_keys=True),
        "unit": claim["unit"],
        "raw_value_text": claim["quote"],
        "excerpt": claim["quote"],
        "speaker": passage.speaker,
        "kind": "management_claim",
        "document_id": passage.document_id,
        "passage_id": passage.passage_id,
        "extractor": EXTRACTOR,
        "extractor_version": PROMPT_VERSION,
        "captured_at": stamp,
        "status": "admitted",
    }


def extract(
    store: KernelStore, ticker: str, period_end: str, writer: Writer, *, model: str | None
) -> dict[str, Any]:
    """Claims made in one quarter. Idempotent on the quarter's passages and prompt version."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return {"ticker": ticker, "period_end": period_end, "status": "unknown_issuer"}
    texts = _texts(store, issuer_id, period_end)
    if not texts:
        return {"ticker": ticker, "period_end": period_end, "status": "no_source"}
    keys = targets(store, issuer_id)
    asked = prompt(ticker, period_end, keys, texts)
    key = artifacts.input_hash([PROMPT_VERSION, ticker, period_end, asked])
    head = {"ticker": ticker, "period_end": period_end, "input_sha256": key}
    if any(
        json.loads(r["detail_json"] or "{}").get("input_sha256") == key
        for r in store.runs("commitments")
    ):
        return head | {"status": "reused"}
    by_id = {p.passage_id: p for p in texts}
    admitted: list[dict[str, Any]] = []
    rejected: dict[str, int] = {}
    returned = parse(writer(asked))
    for raw in returned[:MAX_CLAIMS]:
        claim, reason = admit(raw, by_id, set(keys), period_end)
        if claim is None:
            rejected[str(reason)] = rejected.get(str(reason), 0) + 1
        else:
            admitted.append(claim)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    store.ensure_metrics(
        [
            {
                "key": CLAIM + m,
                "family": "kpi",  # a claim on a financial line is shared across issuers
                "label": f"guidance: {m}",
                "origin": EXTRACTOR,
            }
            for m in sorted({str(c["metric"]) for c in admitted})
        ]
    )
    rows = [_row(issuer_id, period_end, c, stamp) for c in admitted]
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
        {
            "job": "commitments",
            "started_at": stamp,
            "ended_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "status": "ok",
            "detail_json": json.dumps(detail, sort_keys=True),
        },
    )
    if own:
        store.commit()
    return detail | {"status": "extracted"}


def claims(store: KernelStore, ticker: str, *, target: str | None = None) -> list[Claim]:
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    keys = [k for k in store.issuer_metric_keys(issuer_id) if k.startswith(CLAIM)]
    found = facts.get(store, ticker, keys, periods=[target] if target else None).facts
    latest: dict[str, str] = {}  # a re-extracted quarter replaces its earlier claims
    for fact in found:
        if fact.extractor == EXTRACTOR:
            made = str(json.loads(fact.dims or "{}").get("made", ""))
            latest[made] = max(latest.get(made, ""), str(fact.captured_at or ""))
    out: list[Claim] = []
    for fact in found:
        if fact.extractor == EXTRACTOR:
            made = str(json.loads(fact.dims or "{}").get("made", ""))
            if str(fact.captured_at or "") != latest[made]:
                continue
        bounds = cast(dict[str, Any], json.loads(fact.text_value or "{}"))
        made = cast(dict[str, Any], json.loads(fact.dims or "{}")).get("made", "")
        out.append(
            Claim(
                fact.fact_id,
                fact.metric_key.removeprefix(CLAIM),
                str(made),
                fact.period_end,
                str(bounds.get("comparator")),
                float(bounds.get("low") or 0.0),
                None if bounds.get("high") is None else float(bounds["high"]),
                fact.unit,
                fact.excerpt or "",
                fact.speaker,
                formula=bounds.get("formula"),
                legacy=bounds.get("legacy"),
                span=str(bounds.get("span") or "quarter"),
            )
        )
    return sorted(out, key=lambda c: (c.target, c.made, c.metric_key))


def judge_value(claim: Claim, reported: float) -> str:
    target = claim.low
    margin = BEAT_MARGIN * abs(target)
    if claim.comparator in {"ge", "gt"}:
        met = reported > target if claim.comparator == "gt" else reported >= target
        return "missed" if not met else "beat" if reported >= target + margin else "met"
    if claim.comparator in {"le", "lt"}:
        met = reported < target if claim.comparator == "lt" else reported <= target
        return "missed" if not met else "beat" if reported <= target - margin else "met"
    if claim.comparator == "range" and claim.high is not None:
        # A range carries no direction (revenue over the top is good, capex over it is not).
        if reported < claim.low:
            return "below_range"
        return "above_range" if reported > claim.high else "met"
    return "met" if abs(reported - target) <= EQ_TOLERANCE * abs(target) else "missed"


def judge(store: KernelStore, ticker: str, period_end: str) -> list[Outcome]:
    """Every claim about ``period_end`` against the reported (or derived) figure."""
    out: list[Outcome] = []
    for claim in claims(store, ticker, target=period_end):
        reported = _reported(store, ticker, claim)
        if (
            isinstance(reported, str)
            and claim.legacy
            and claim.legacy.get("outcome") in _LEGACY_OUTCOME
        ):
            status = _LEGACY_OUTCOME[str(claim.legacy["outcome"])]
            realized = claim.legacy.get("realized")
            value = None if realized is None else float(realized)
            out.append(Outcome(claim, status, value, reason="legacy outcome (say-do matcher)"))
            continue
        if isinstance(reported, str):
            out.append(Outcome(claim, "cannot_judge", reason=reported))
            continue
        value, fact_id = reported
        out.append(Outcome(claim, judge_value(claim, value), value, fact_id))
    return out


def _reported(store: KernelStore, ticker: str, claim: Claim) -> tuple[float, int] | str:
    """The reported figure a claim is judged against, or why there is none."""
    prefix = SPANS.get(claim.span, "Q")
    if claim.metric_key.startswith("calc:"):
        formula = claim.formula or next(
            (f for f in loop.FORMULAS if calc.metric_key(f) == claim.metric_key), None
        )
        spans = [
            f.period_type
            for f in facts.get(store, ticker, ["fin:revenue"], periods=[claim.target]).facts
            if (f.period_type or "").startswith(prefix)
        ]
        if formula is None or not spans:
            return f"no reported {claim.span} for the period"
        got = calc.derive(store, ticker, formula, claim.target, spans[0])
        if isinstance(got, calc.Failure):
            return f"no reported figure: {got.reason}"
        found_unit, value, fact_id = got[1].unit, got[1].value, got[0]
    else:
        found = [
            f
            for f in facts.get(store, ticker, [claim.metric_key], periods=[claim.target]).facts
            if f.dims == "{}" and f.value is not None and (f.period_type or "").startswith(prefix)
        ]
        if not found:
            return f"no reported {claim.span} figure for the period"
        found_unit = found[0].currency or found[0].unit
        value, fact_id = float(found[0].value or 0.0), found[0].fact_id
    if claim.unit and found_unit and _unit(claim.unit) != _unit(found_unit):
        return f"guided in {claim.unit}, reported in {found_unit}"
    return value, fact_id


def _unit(unit: str) -> str:
    lowered = unit.strip().lower()
    return {"%": "percent", "pct": "percent", "actual": "", "count": ""}.get(lowered, lowered)


def evidence(outcomes: Sequence[Outcome]) -> list[dict[str, Any]]:
    """Claims for a readout or brief bundle, with cites."""
    return [
        {
            "cite": f"[f:{o.claim.fact_id}]",
            "metric": o.claim.metric_key,
            "made_in_quarter": o.claim.made,
            "about_quarter": o.claim.target,
            "comparator": o.claim.comparator,
            "low": o.claim.low,
            "high": o.claim.high,
            "unit": o.claim.unit,
            "quote": o.claim.quote,
            "speaker": o.claim.speaker,
            "outcome": o.status,
            "reported": (
                {"cite": f"[f:{o.reported_fact_id}]", "value": o.reported}
                if o.reported_fact_id is not None
                else None
            ),
        }
        for o in outcomes
    ]


def open_claims(store: KernelStore, ticker: str, target: str) -> list[dict[str, Any]]:
    """Claims about a coming quarter (for the pre-earnings brief): no outcome yet."""
    return [
        {k: v for k, v in row.items() if k not in {"outcome", "reported"}}
        for row in evidence([Outcome(c, "open") for c in claims(store, ticker, target=target)])
    ]


def _legacy_metric(
    store: KernelStore, issuer_id: int, ticker: str, name: str, mapping: Mapping[str, Any]
) -> tuple[str, str | None]:
    """(kernel metric key, calc formula) for a legacy KPI name, as thesis rules resolve it."""
    lowered = name.strip().lower()
    issuer = cast(dict[str, dict[str, str]], mapping.get(ticker, {}))
    common = cast(dict[str, dict[str, str]], mapping.get("*", {}))
    mapped = issuer.get(lowered) or common.get(lowered) or {}
    if "calc" in mapped:
        return calc.metric_key(mapped["calc"]), mapped["calc"]
    if "fact" in mapped:
        return mapped["fact"], None
    keys = store.metric_keys(issuer_id, name)
    if len(keys) == 1:
        return keys[0], None
    slug = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    return f"legacy:{ticker}:{slug}", None


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy ``management_commitments`` once (read-only source). Each row keeps the
    management words of its source turn, the speaker, the legacy outcome and its id; a KPI
    name with no kernel metric keeps a ``legacy:`` key so nothing is dropped."""
    from kernel import legacy_sync, thesis

    source = legacy_sync.open_legacy_read_only(legacy_db)
    mapping = thesis.rule_map()
    copied = {"copied": 0, "kept_legacy_metric": 0}
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        rows = legacy_sync.legacy_rows(source, "management_commitments")
        segments = legacy_sync.legacy_segments(
            source, sorted({int(r["transcript_segment_id"]) for r in rows})
        )
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        for row in rows:
            ref = f"management_commitments:{row['id']}"
            if store.fact_by_legacy_ref(ref) is not None:
                continue
            ticker = str(row["ticker"]).upper()
            issuer_id = store.ensure_issuer(ticker)
            name = str(row["kpi_name"])
            metric, formula = _legacy_metric(store, issuer_id, ticker, name, mapping)
            copied["kept_legacy_metric"] += metric.startswith("legacy:")
            scale = _LEGACY_SCALE.get(str(row["unit"]), 1.0)
            unit = "actual" if str(row["unit"]) in _LEGACY_SCALE else str(row["unit"])
            segment = segments.get(int(row["transcript_segment_id"]), {})
            realized = row["realized_value"]
            bounds = {
                "comparator": str(row["comparator"]),
                "low": float(row["target_value"]) * scale,
                "high": None,
                "formula": formula,
                "legacy": {
                    "outcome": row["outcome"],
                    "realized": None if realized is None else float(realized) * scale,
                    "narrative": row["narrative"],
                    "kpi_name": name,
                },
            }
            store.ensure_metrics(
                [{"key": CLAIM + metric, "family": "kpi", "label": f"guidance: {name}"}]
            )
            store.insert_one(
                "facts",
                {
                    "issuer_id": issuer_id,
                    "metric_key": CLAIM + metric,
                    "period_end": str(row["period_target"])[:10],
                    "dims_json": json.dumps(
                        {"made": str(row["period_made"])[:10], "legacy": int(row["id"])}
                    ),
                    "value": bounds["low"],
                    "text_value": json.dumps(bounds, sort_keys=True),
                    "unit": unit,
                    "raw_label": name,
                    "raw_value_text": row["narrative"],
                    "excerpt": segment.get("text") or row["narrative"],
                    "speaker": segment.get("speaker"),
                    "kind": "management_claim",
                    "evidence_ref": f"legacy:transcript_segments:{row['transcript_segment_id']}",
                    "extractor": "legacy.say_do",
                    "captured_at": str(row["created_at"] or stamp),
                    "status": "admitted",
                    "legacy_ref": ref,
                },
            )
            copied["copied"] += 1
    except Exception:
        if own:
            store.rollback()
        raise
    finally:
        source.close()
    if own:
        store.commit()
    return copied
