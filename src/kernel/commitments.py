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

from kernel import artifacts, calc, facts, issuers, loop, passages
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
# Cash-flow outflows are stored negative in `facts`, while guidance states spend positively.
_OUTFLOW_METRICS = frozenset({"fin:capital_expenditure", "fin:common_stock_repurchased"})
_LEGACY_METRICS: dict[str, dict[str, dict[str, str]]] = {
    "*": {
        "revenue": {"fact": "fin:revenue"},
        "total revenue": {"fact": "fin:revenue"},
        "total revenues": {"fact": "fin:revenue"},
        "revenue (gaap)": {"fact": "fin:revenue"},
        "total net sales": {"fact": "fin:revenue"},
        "net sales": {"fact": "fin:revenue"},
        "revenue growth": {"calc": "revenue_yoy@1"},
        "revenue growth year-over-year": {"calc": "revenue_yoy@1"},
        "revenue growth yoy": {"calc": "revenue_yoy@1"},
        "revenue yoy growth": {"calc": "revenue_yoy@1"},
        "total revenue growth": {"calc": "revenue_yoy@1"},
        "total revenue yoy growth": {"calc": "revenue_yoy@1"},
        "gross margin": {"calc": "gross_margin@1"},
        "operating income": {"fact": "fin:operating_income"},
        "operating profit": {"fact": "fin:operating_income"},
        "operating income growth": {"calc": "operating_income_yoy@1"},
        "operating income growth (reported)": {"calc": "operating_income_yoy@1"},
        "operating income yoy growth": {"calc": "operating_income_yoy@1"},
        "operating margin": {"calc": "operating_margin@1"},
        "free cash flow": {"calc": "free_cash_flow@1"},
        "free cash flow (usd)": {"calc": "free_cash_flow@1"},
        "free cash flow margin": {"calc": "fcf_margin@1"},
        "fcf margin": {"calc": "fcf_margin@1"},
        "capital expenditures": {"fact": "fin:capital_expenditure"},
        "quarterly capex": {"fact": "fin:capital_expenditure"},
        "depreciation expense yoy growth": {"calc": "yoy@1:fin:depreciation_and_amortization"},
    },
    "AMZN": {
        "aws revenue growth (yoy)": {"calc": "yoy@1:kpi:AMZN:aws_net_sales"},
        "advertising services revenue growth (yoy)": {"calc": "yoy@1:kpi:AMZN:advertising_revenue"},
    },
    "BKNG": {
        "room nights growth": {"fact": "kpi:BKNG:room_nights_growth"},
        "room night growth": {"fact": "kpi:BKNG:room_nights_growth"},
        "room nights growth year-over-year": {"fact": "kpi:BKNG:room_nights_growth"},
        "room night growth year-over-year": {"fact": "kpi:BKNG:room_nights_growth"},
        "gross bookings growth (constant currency)": {"fact": "kpi:BKNG:gross_bookings_growth_cc"},
        "gross bookings growth constant currency": {"fact": "kpi:BKNG:gross_bookings_growth_cc"},
        "gross bookings growth": {"calc": "yoy@1:kpi:BKNG:gross_bookings"},
        "gross bookings growth year-over-year": {"calc": "yoy@1:kpi:BKNG:gross_bookings"},
        "adjusted ebitda": {"fact": "kpi:BKNG:adjusted_ebitda"},
        "adjusted ebitda growth": {"calc": "yoy@1:kpi:BKNG:adjusted_ebitda"},
        "adjusted ebitda growth year-over-year": {"calc": "yoy@1:kpi:BKNG:adjusted_ebitda"},
    },
    "NU": {
        "risk-adjusted net interest margin": {"fact": "kpi:NU:risk_adjusted_nim"},
    },
    "RBRK": {
        "subscription arr": {"fact": "kpi:RBRK:subscription_arr"},
    },
    "UBER": {
        "constant currency gross bookings growth": {"fact": "kpi:UBER:gross_bookings_growth_cc"},
        "gross bookings growth": {"calc": "yoy@1:kpi:UBER:gross_bookings"},
        "gross bookings year-over-year growth": {"calc": "yoy@1:kpi:UBER:gross_bookings"},
        "adjusted ebitda growth": {"calc": "yoy@1:kpi:UBER:adjusted_ebitda"},
        "trips growth": {"calc": "yoy@1:kpi:UBER:trips"},
        "trips year-over-year growth": {"calc": "yoy@1:kpi:UBER:trips"},
    },
    "VEEV": {
        "r&d and quality solutions subscription revenue": {
            "fact": "kpi:VEEV:rd_quality_subscription_revenue"
        },
        "subscription services revenue": {
            "fact": "segment:revenue[product=Subscription And Circulation]"
        },
    },
}
_PERIOD_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\s*\((?:fy|full[- ]year|q[1-4])(?:\s*20\d{2})?\)\s*$", re.I), ""),
    (re.compile(r",\s*(?:fy|full[- ]year|q[1-4])(?:\s*20\d{2})?\s*\)\s*$", re.I), ")"),
    (re.compile(r",\s*(?:fy|full[- ]year|q[1-4])(?:\s*20\d{2})?\s*$", re.I), ""),
)
_ANNUAL_TAG = re.compile(r"\b(?:fy(?:\s*20\d{2})?|full[- ]year)\b", re.I)
_QUARTER_TAG = re.compile(r"\b(?:q[1-4](?:\s*20\d{2})?|quarterly)\b", re.I)
_ANNUAL_NARRATIVE = re.compile(
    r"\b(?:full[- ]year|fiscal(?:\s+year)?\s+20\d{2}|fy\s*20\d{2})\b", re.I
)
_QUARTER_NARRATIVE = re.compile(r"\b(?:q[1-4]|(?:first|second|third|fourth)[- ]quarter)\b", re.I)
# Non-USD dollar prefixes (NT$, R$, MX$, CA$, HK$) must match before bare `$`,
# and bare `$` excludes any letter prefix so foreign currencies never misclassify as USD.
_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TWD", re.compile(r"\bTWD(?=\b|\d)|\bNT\$")),
    ("BRL", re.compile(r"\bBRL(?=\b|\d)|\bR\$")),
    ("MXN", re.compile(r"\bMXN(?=\b|\d)|\bMX\$")),
    ("CAD", re.compile(r"\bCAD(?=\b|\d)|\bCA\$")),
    ("HKD", re.compile(r"\bHKD(?=\b|\d)|\bHK\$")),
    ("EUR", re.compile(r"\bEUR(?=\b|\d)|€")),
    ("DKK", re.compile(r"\bDKK(?=\b|\d)")),
    ("USD", re.compile(r"\b(?:USD|US\$)(?=\b|\d)|(?<![A-Za-z])\$")),
)
_SHARED_SCALE_RANGE = re.compile(
    r"(?:USD|US\$|EUR|DKK|TWD|NT\$|BRL|R\$|MXN|MX\$|CAD|CA\$|HKD|HK\$|(?<![A-Za-z])\$|€)\s*"
    r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?:to|and|-|\u2013)\s*"
    r"(?:USD|US\$|EUR|DKK|TWD|NT\$|BRL|R\$|MXN|MX\$|CAD|CA\$|HKD|HK\$|(?<![A-Za-z])\$|€)?\s*"
    r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(billion|million|bn|mn|b|m)\b",
    re.I,
)
_SCALE_WORD = {"million": 1e6, "mn": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9, "b": 1e9}
_MIN_FULL_UNIT_MONETARY = 1e6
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
            (f for f in (*loop.FORMULAS, *calc.FORMULAS) if calc.metric_key(f) == claim.metric_key),
            None,
        )
        spec = calc.formula(formula) if formula else None
        probe_key, probe_dims = calc.member(spec.inputs[0]) if spec else ("fin:revenue", "{}")
        spans = [
            f.period_type
            for f in facts.get(store, ticker, [probe_key], periods=[claim.target]).facts
            if f.dims == probe_dims and (f.period_type or "").startswith(prefix)
        ]
        if formula is None or not spans:
            return f"no reported {claim.span} for the period"
        got = calc.derive(store, ticker, formula, claim.target, spans[0])
        if isinstance(got, calc.Failure):
            return f"no reported figure: {got.reason}"
        found_unit, value, fact_id = got[1].unit, got[1].value, got[0]
    else:
        key, dims = calc.member(claim.metric_key)
        found = [
            f
            for f in facts.get(store, ticker, [key], periods=[claim.target]).facts
            if f.dims == dims and f.value is not None and (f.period_type or "").startswith(prefix)
        ]
        if not found:
            return f"no reported {claim.span} figure for the period"
        found_unit = found[0].currency or found[0].unit
        value, fact_id = float(found[0].value or 0.0), found[0].fact_id
        if key in _OUTFLOW_METRICS and claim.low > 0 and value < 0:
            value = -value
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


def _strip_period_tag(name: str) -> tuple[str, str | None]:
    raw = name.strip()
    for pattern, replacement in _PERIOD_PATTERNS:
        match = pattern.search(raw)
        if match:
            tag = match.group(0)
            span = (
                "year"
                if _ANNUAL_TAG.search(tag)
                else "quarter"
                if _QUARTER_TAG.search(tag)
                else None
            )
            return pattern.sub(replacement, raw).strip(), span
    return raw, None


def _legacy_span(name: str, narrative: str) -> str:
    _, hint = _strip_period_tag(name)
    if hint is not None:
        return hint
    if _QUARTER_TAG.search(name):
        return "quarter"
    if _ANNUAL_TAG.search(name):
        return "year"
    if _ANNUAL_NARRATIVE.search(narrative) and not _QUARTER_NARRATIVE.search(narrative):
        return "year"
    return "quarter"


def _detect_currency(text: str) -> str | None:
    found = [code for code, pattern in _CURRENCY_PATTERNS if pattern.search(text)]
    return found[0] if len(found) == 1 else None


def _legacy_scale_and_unit(
    raw_unit: str, target_value: float, name: str, narrative: str
) -> tuple[float, str]:
    currency = _detect_currency(narrative) or _detect_currency(name)
    if raw_unit in _LEGACY_SCALE:
        return _LEGACY_SCALE[raw_unit], currency or "actual"
    if raw_unit != "actual":
        return 1.0, raw_unit
    if currency is None:
        return 1.0, "actual"
    amount = abs(target_value)
    if amount == 0:
        return 1.0, currency
    # Only match against non-percent, million/billion-scale figures so bare numbers like "195"
    # or "20%" never fall through to scale=1.0 and misgrade against full-unit reported USD.
    figure_values = [
        figure.value
        for figure in artifacts.figures(narrative)
        if not figure.percent_like and figure.value >= _MIN_FULL_UNIT_MONETARY
    ]
    for match in _SHARED_SCALE_RANGE.finditer(narrative):
        factor = _SCALE_WORD[match.group(3).lower()]
        figure_values.append(float(match.group(1).replace(",", "")) * factor)
        figure_values.append(float(match.group(2).replace(",", "")) * factor)
    for scale in (1e9, 1e6, 1.0):
        scaled = amount * scale
        if scaled < _MIN_FULL_UNIT_MONETARY:
            continue
        if any(abs(fv - scaled) <= max(1e-6, 0.005 * max(fv, scaled)) for fv in figure_values):
            return scale, currency
    return 1.0, "actual"


def _legacy_metric(
    store: KernelStore, issuer_id: int, ticker: str, name: str, mapping: Mapping[str, Any]
) -> tuple[str, str | None]:
    """(kernel metric key, calc formula) for a legacy KPI name, as thesis rules resolve it."""
    lowered = name.strip().lower()
    stripped, _ = _strip_period_tag(name)
    candidates = [lowered]
    if stripped.lower() != lowered:
        candidates.append(stripped.lower())
    for table in (mapping, _LEGACY_METRICS):
        issuer = cast(dict[str, dict[str, str]], table.get(ticker, {}))
        common = cast(dict[str, dict[str, str]], table.get("*", {}))
        for candidate in candidates:
            mapped = issuer.get(candidate) or common.get(candidate) or {}
            if "calc" in mapped:
                return calc.metric_key(mapped["calc"]), mapped["calc"]
            if "fact" in mapped:
                return mapped["fact"], None
    for candidate in candidates:
        keys = store.metric_keys(issuer_id, candidate)
        if len(keys) == 1:
            return keys[0], None
    slug = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    return f"legacy:{ticker}:{slug}", None


def import_legacy(store: KernelStore, legacy_db: Path) -> dict[str, int]:
    """Copy legacy ``management_commitments`` once (read-only source). Each row keeps the
    management words of its source turn, the speaker, the legacy outcome and its id; a KPI
    name with no kernel metric keeps a ``legacy:`` key so nothing is dropped."""
    from kernel import legacy, thesis

    source = legacy.open_legacy_read_only(legacy_db)
    mapping = thesis.rule_map()
    copied = {"copied": 0, "kept_legacy_metric": 0}
    own = not store.in_transaction
    if own:
        store.begin()
    try:
        rows = legacy.legacy_rows(source, "management_commitments")
        segments = legacy.legacy_segments(
            source, sorted({int(r["transcript_segment_id"]) for r in rows})
        )
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        for row in rows:
            ref = f"management_commitments:{row['id']}"
            if store.fact_by_legacy_ref(ref) is not None:
                continue
            ticker = issuers.kernel_ticker(str(row["ticker"]))
            issuer_id = store.ensure_issuer(ticker)
            name = str(row["kpi_name"])
            narrative = str(row["narrative"] or "")
            metric, formula = _legacy_metric(store, issuer_id, ticker, name, mapping)
            copied["kept_legacy_metric"] += metric.startswith("legacy:")
            target_value = float(row["target_value"])
            scale, unit = _legacy_scale_and_unit(str(row["unit"]), target_value, name, narrative)
            span = _legacy_span(name, narrative)
            segment = segments.get(int(row["transcript_segment_id"]), {})
            realized = row["realized_value"]
            bounds = {
                "comparator": str(row["comparator"]),
                "low": target_value * scale,
                "high": None,
                "formula": formula,
                "span": span,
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
                        {
                            "made": str(row["period_made"])[:10],
                            "legacy": int(row["id"]),
                            "span": span,
                        }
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
