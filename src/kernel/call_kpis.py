"""``call_kpis.run``: the figures thesis rules need that no extractor stored (owner, 2026-11-30).

The asks come from the thesis rules (``wanted``): for each rule that cannot be judged at a
quarter for want of data, the metrics it reads (its fact, or its calc formula's inputs, or a new
``kpi:<T>:<name>`` labelled with the rule's kpi_name when no metric is mapped) that have no value
for that quarter. ``call_kpis.json`` may sharpen a metric's search terms and question. The
quarter's release, filing and call passages that name a metric's words go to ONE membership call
per issuer quarter; a quarter with no such passage costs no call, and metrics already asked of
the same documents with the same prompt version are never sent again.

Code admits a figure only when (``admit``) its quote is an exact substring of the cited passage,
its value text is in the quote and states the value, its period words are in the passage and
name this quarter (no other quarter, year-to-date, annual or year-earlier period), the quote is
not guidance, a GAAP line is not quoted from an adjusted figure, the unit, scale and currency
agree with the metric's stored series (or the issuer's reporting currency), and a quote stating
several figures does not give one already stored for a recent quarter: the financial-narrative
grounding rule in ``directives/llm_calls.md``. A value never overwrites a stored one; a figure
the model computed has no words that state it and is refused. The loop runs this for the newest
quarter after each source fetch (``loop._pass``); ``kernel call-kpis --quarters N`` backfills.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from kernel import artifacts, calc, facts, loop, passages, release, thesis
from kernel.store import KernelStore

PROMPT_VERSION = "kernel-call-kpis@2"
EXTRACTOR = "kernel.call_kpis"
JOB = "call_kpis"
TRANSCRIPTS = ("earnings_call_transcript", "ir_transcript", "legacy:ir_transcript")
SOURCES = (  # issuer and SEC text only: no model summaries, aggregator tables or XBRL
    *TRANSCRIPTS, "sec_earnings_filing", "sec_quarterly_report", "sec_annual_report",
    "sec_filing_other", "legacy:sec_6k", "legacy:ir_press_release", "legacy:ir_presentation",
    "legacy:ir_supplement", "legacy:ir_investor_update",
)  # fmt: skip
KINDS = ("reported", "management_claim")
SPECS = Path(__file__).with_name("call_kpis.json")
MAX_CHARS = 60_000  # passage text in one prompt, about 15k tokens
PER_KPI = 6  # best passages per metric
_UNJUDGEABLE = ("not_ported", "malformed", "unit_mismatch", "unknown_", "rounded_")
_UNMAPPED = ("not_reported: no mapping", "not_reported: no kernel metric for ")
_MARKS = {"percent": ("%", "percent"), "pp": ("point", "pp"), "bps": ("bps", "basis point")}
_SCALES = {"units": 1.0, "thousands": 1e3, "millions": 1e6, "billions": 1e9}
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    ("a", "an", "and", "annualized", "bps", "cc", "change", "consolidated", "constant",
     "currency", "for", "fx", "fxn", "gaap", "growth", "in", "millions", "billions", "thousands",
     "neutral", "of", "on", "or", "over", "per", "pp", "quarterly", "the", "to", "total", "ttm",
     "usd", "vs", "yoy")
)  # fmt: skip
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_OTHER_PERIOD = re.compile(
    r"(?:six|nine|twelve|6|9|12).month|year.to.date|\bytd\b|full.year|annual|trailing|\bttm\b"
    r"|year.ago|prior|previous|\blast\b|\bnext\b|guidance|outlook",
    re.I,
)
_QUARTER_NO = re.compile(
    r"\b(first|second|third|fourth)\s+(?:fiscal\s+)?quarter|\bq([1-4])|\b([1-4])q"
)
_THIS_QUARTER = re.compile(r"\b(?:this|the|current) quarter\b|\bquarter.end")
_FISCAL = re.compile(r"\b(?:fy|fiscal(?:\s+year)?)\s?'?((?:19|20)?\d\d)\b")
_YEAR = re.compile(r"\b((?:19|20)\d\d)\b|(?:\bq[1-4]|\b[1-4]q|')\s?(\d\d)\b")
_FORWARD = re.compile(r"\b(?:expect|guid|outlook|forecast|anticipat|target|will be)", re.I)
_ADJUSTED = re.compile(r"non.?(?:gaap|ifrs)|adjusted|pro.forma", re.I)
_COMPARED = re.compile(r"\b(?:from|compared(?:\s+(?:with|to))?|versus|vs\.?)\s+(?:\S+\s+)?$", re.I)
_YEAR_AFTER = re.compile(r"\s*,?\s*(?:of\s+)?(?:fiscal\s+)?(?:year\s+)?'?(?:19|20)?\d\d\b", re.I)
_SIGN = re.compile(r"[-\u2212(]|negative|loss|declin|decreas|\bdown\b|\bfell\b|lower", re.I)
Writer = Callable[[str], str]


@dataclass(frozen=True)
class Quarter:
    end: str  # YYYY-MM-DD
    label: str  # fiscal quarter: Q1-Q4
    months: frozenset[str]  # the month names that may close it (fiscal weeks: two)
    years: frozenset[int]  # calendar and fiscal year
    fiscal: int  # the year a "fiscal" or "FY" label must name

    @classmethod
    def of(cls, end: str, fye_month: int) -> Quarter | None:
        day = dt.date.fromisoformat(end)
        label = release.period_type(3, end, fye_month)
        if label is None:
            return None
        closes = day - dt.timedelta(days=10) if day.day < 10 else day
        fiscal = closes.year + (closes.month > fye_month)
        months = frozenset(_MONTHS[d.month - 1] for d in (day, closes))
        return cls(end, label, months, frozenset({day.year, closes.year, fiscal}), fiscal)

    def named_by(self, words: str) -> bool:
        """``words`` name this quarter and no other period."""
        text = words.lower()
        if _OTHER_PERIOD.search(text):
            return False
        numbers = {
            {"first": 1, "second": 2, "third": 3, "fourth": 4}.get(a) or int(b or c)
            for a, b, c in _QUARTER_NO.findall(text)
        }
        months = {m for m in _MONTHS if re.search(rf"\b{m}", text)}
        fiscal = {int(y) % 100 + 2000 for y in _FISCAL.findall(text)}
        years = {int(a) if a else 2000 + int(b) for a, b in _YEAR.findall(_FISCAL.sub(" ", text))}
        if fiscal - {self.fiscal} or years - self.years:
            return False
        if numbers - {int(self.label[1])} or months - self.months:
            return False
        return bool(numbers or months or _THIS_QUARTER.search(text))


def overrides() -> dict[str, dict[str, Any]]:
    """Hand-sharpened terms and questions per metric key (``call_kpis.json``)."""
    loaded = cast(dict[str, Any], json.loads(SPECS.read_text("utf-8")))
    return {k: cast(dict[str, Any], v) for k, v in loaded.items() if not k.startswith("_")}


def terms(label: str) -> list[str]:
    """Search phrases from a label: its words outside brackets, and each bracketed alias."""
    parts = [re.sub(r"\([^)]*\)", " ", label), *re.findall(r"\(([^)]*)\)", label)]
    words = [
        " ".join(w for w in _WORD.findall(p.lower().replace("_", " ")) if _kept(w)) for p in parts
    ]
    return [w for w in words if w]


def _kept(word: str) -> bool:
    return word not in _STOP and len(word) > 1 and not re.fullmatch(r"\d+[a-z]+", word)


def _named(phrase: str, text: str) -> int:
    """0: the text lacks a word of ``phrase``; 2: a figure follows its last word in the same
    sentence ("retention rate was over 119%"); else 1."""
    words = phrase.split()
    if not all(re.search(rf"\b{re.escape(w)}", text) for w in words):
        return 0
    return 2 if re.search(rf"\b{re.escape(words[-1])}[^.]{{0,80}}?\d", text) else 1


def _has(series: Mapping[tuple[str, str | None], facts.ResolvedFact], end: str) -> bool:
    return any(e[:10] == end and (k or "").startswith("Q") for e, k in series)


def wanted(
    store: KernelStore, ticker: str, issuer_id: int, end: str, owner: thesis.Thesis
) -> list[dict[str, Any]]:
    """The metrics the thesis rules read that have no value for the quarter ``end`` while
    their rule cannot be judged, each with its label, unit and search terms."""
    mapping, sharpened = thesis.rule_map(), overrides()
    revenue = calc.series(store, ticker, "fin:revenue")
    currency = next(
        (f.currency for _, f in sorted(revenue.items(), reverse=True) if f.currency), None
    )
    found: dict[str, dict[str, Any]] = {}
    for rule in (r for top in owner.rules.values() for r in (top.children or (top,))):
        spec = thesis.spec(rule, ticker, mapping, lambda n: store.metric_keys(issuer_id, n))
        verdict = thesis.judge(store, ticker, rule, end, spec)
        if verdict.status != "cannot_judge" or verdict.reason.startswith(_UNJUDGEABLE):
            continue
        if verdict.reason.startswith(_UNMAPPED):  # a figure no metric holds yet: name one
            name = verdict.reason.partition("no kernel metric for ")[2] or rule.kpi_name
            if store.metric_keys(issuer_id, name):
                continue  # several metrics carry the name: the rule must map one
            slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:60]
            keys, own, label = [f"kpi:{ticker}:{slug}"], True, name
        elif "fact" in spec or "calc" in spec:
            formula = calc.formula(spec["calc"]) if "calc" in spec else None
            keys, own, label = (
                list(formula.inputs) if formula else [spec["fact"]],
                "fact" in spec,
                "",
            )
        else:
            continue
        for key in keys:
            if key in found or key.split(":")[0] not in ("fin", "kpi") or "[" in key:
                continue
            series = calc.series(store, ticker, key)
            if _has(series, end):
                continue
            stored = max(series.items(), key=lambda kv: kv[0][0])[1] if series else None
            unit = _unit(stored, key, rule.unit if own else None, currency)
            if unit is None:
                continue
            extra = sharpened.get(key, {})
            name = str(
                extra.get("label")
                or (stored.metric_label if stored else label or (rule.kpi_name if own else key))
            )
            name = name.removeprefix("fin:").replace("_", " ")
            day = dt.date.fromisoformat(end)
            found[key] = {
                "metric": key,
                "label": name,
                "unit": unit,
                "currency": currency,
                "terms": extra.get("terms") or terms(name),
                "ask": extra.get("ask") or name,
                "recent": [
                    f.value
                    for (e, _), f in series.items()
                    if f.value is not None and 0 < (day - dt.date.fromisoformat(e[:10])).days < 400
                ],
            }
    return list(found.values())


def _unit(
    stored: facts.ResolvedFact | None, key: str, rule_unit: str | None, currency: str | None
) -> str | None:
    """The metric's unit: its stored series', else the reporting currency for a statement line,
    else the rule's own (a growth or margin rule reads a percent)."""
    if stored is not None:
        if stored.unit in (*_MARKS, "ratio"):
            return stored.unit
        return stored.currency or ("count" if stored.unit == "count" else None)
    if key.startswith("fin:"):
        return currency
    if rule_unit is None:
        return None  # a formula input with no stored figure: its unit is unknown
    if rule_unit in ("pp", "bps", "percent_decel"):
        return "percent"
    return rule_unit if rule_unit in _MARKS or rule_unit == "ratio" else "amount"


def documents(store: KernelStore, issuer_id: int, end: str) -> list[Any]:
    """The quarter's source documents: one call transcript (the issuer's copy before an
    aggregator's, then the newest) and every release and filing."""
    found = [d for d in store.period_documents(issuer_id, end) if d["kind"] in SOURCES]
    calls = [d for d in found if d["kind"] in TRANSCRIPTS]
    best = max(
        calls,
        key=lambda d: (not str(d["source"] or "").startswith("aggregator"), int(d["id"])),
        default=None,
    )
    return [d for d in found if d["kind"] not in TRANSCRIPTS or d is best]


def candidates(
    store: KernelStore, documents: Sequence[Any], want: Sequence[Mapping[str, Any]]
) -> tuple[list[passages.Passage], list[Mapping[str, Any]]]:
    """Each metric's best passages (a figure stated right after its words, then those naming
    most metrics), in turns, to ``MAX_CHARS``; and the metrics with a passage shown."""
    pool = [p for d in documents for p in passages.document(store, int(d["id"]))]
    named = {
        (s["metric"], p.passage_id): max(
            (_named(t.lower(), p.text.lower()) for t in s["terms"]), default=0
        )
        for s in want
        for p in pool
    }
    hits = {p.passage_id: sum(named[s["metric"], p.passage_id] > 0 for s in want) for p in pool}
    ranked = [
        sorted(
            (p for p in pool if named[s["metric"], p.passage_id]),
            key=lambda p, m=s["metric"]: (
                -named[m, p.passage_id],
                -hits[p.passage_id],
                p.passage_id,
            ),
        )[:PER_KPI]
        for s in want
    ]
    shown: dict[int, passages.Passage] = {}
    used = 0
    for rank in range(PER_KPI):
        for best in ranked:
            if rank < len(best) and best[rank].passage_id not in shown:
                if used + len(best[rank].text) > MAX_CHARS:
                    continue
                shown[best[rank].passage_id] = best[rank]
                used += len(best[rank].text)
    asked = [s for s in want if any(named[s["metric"], i] for i in shown)]
    return sorted(shown.values(), key=lambda p: p.passage_id), asked


def prompt(
    ticker: str,
    quarter: Quarter,
    want: Sequence[Mapping[str, Any]],
    texts: Sequence[passages.Passage],
    kinds: Mapping[int, str],
) -> str:
    plain = (*_MARKS, "ratio", "count", "amount")
    asks = [
        {"metric": s["metric"], "what": s["ask"]}
        | ({"unit": s["unit"]} if s["unit"] in plain else {"unit": "amount", "currency": s["unit"]})
        for s in want
    ]
    shown = [
        {"passage_id": p.passage_id, "source": kinds[p.document_id], "speaker": p.speaker,
         "text": p.text}
        for p in texts
    ]  # fmt: skip
    return (
        f"From {ticker}'s earnings release, filings and call for fiscal quarter "
        f"{quarter.label} ended {quarter.end}, find each figure below as the company stated it "
        "for that quarter alone. Skip analysts' words, year-earlier and other comparison "
        "figures, year-to-date, annual and trailing figures, guidance, forecasts and targets. "
        "Never compute a figure: one counts only when words in a passage state it. Return only "
        'a JSON array, at most one item per metric: {"metric": key, "passage_id": int, '
        '"quote": exact words copied from that passage, "value_text": the exact words in the '
        'quote that state the figure, such as "$1,234.5" or "over 119%", "value": the number in '
        'value_text (negative for a loss or a decline), "period_text": exact words in the same '
        'passage that name the period of the figure, such as "third quarter" or "Three Months '
        'Ended September 30, 2026", "unit": "percent", "pp", "bps", "ratio", "count" or '
        '"amount", "scale": "units", "thousands", "millions" or "billions" as the passage '
        'states it, "currency": the ISO code of an amount (such as "USD") or null, "kind": '
        '"reported" for a figure stated outright or "management_claim" for a bound or an '
        "approximation (over, more than, about)}. A figure that is not stated is left out; [] "
        "when none is.\n\n"
        f"<metrics>\n{json.dumps(asks, indent=1)}\n</metrics>\n\n"
        f"<passages>\n{json.dumps(shown, indent=1)}\n</passages>"
    )


def admit(
    raw: Mapping[str, Any],
    texts: Mapping[int, passages.Passage],
    want: Mapping[str, Mapping[str, Any]],
    quarter: Quarter,
) -> tuple[dict[str, Any] | None, str | None]:
    """A grounded figure for the quarter, or the reason it is refused."""
    try:
        passage = texts[int(raw["passage_id"])]
        quote, said, when = (str(raw[k]).strip() for k in ("quote", "value_text", "period_text"))
        number = float(raw["value"])
    except (KeyError, TypeError, ValueError):
        return None, "malformed"
    spec, kind = want.get(str(raw.get("metric"))), str(raw.get("kind"))
    unit, scale = str(spec["unit"]) if spec else "", str(raw.get("scale") or "units")
    currency = raw.get("currency") or None
    lowered = (said + " " + passage.text).lower()
    if spec is None:
        return None, "unknown_metric"
    if kind not in KINDS:
        return None, "bad_kind"
    if passage.speaker_role == "analyst":
        return None, "analyst_words"
    if not quote or quote not in passage.text:
        return None, "quote_not_in_passage"
    if not said or said not in quote:
        return None, "value_not_in_quote"
    if [float(n.replace(",", "")) for n in _NUMBER.findall(said)] != [abs(number)]:
        return None, "value_text_disagrees"
    if number < 0 and not _SIGN.search(quote):
        return None, "sign_not_stated"
    if _COMPARED.search(quote[: quote.index(said)]):
        return None, "comparison_figure"
    if not when or when not in passage.text:
        return None, "period_not_in_passage"
    at = passage.text.index(quote) + quote.index(said)  # the period words nearest the figure,
    near = min(  # with a year that directly follows them ("third quarter" of 2025)
        re.finditer(re.escape(when), passage.text),
        key=lambda m: min(abs(m.start() - at), abs(m.end() - at)),
    )
    year = _YEAR_AFTER.match(passage.text, near.end())
    if not quarter.named_by(when + (year.group(0) if year else "")):
        return None, "period_not_this_quarter"
    if _FORWARD.search(quote):
        return None, "forward_looking"
    if spec["metric"].startswith("fin:") and _ADJUSTED.search(quote):
        return None, "adjusted_figure_for_reported_line"
    if unit in (*_MARKS, "ratio"):
        if raw.get("unit") != unit or scale != "units" or currency:
            return None, "unit_disagrees"
        if unit in _MARKS and not any(m in said.lower() for m in _MARKS[unit]):
            return None, "unit_not_stated"
        stored, value, factor = unit, number, None
    else:
        money = currency is not None and currency == (
            spec["currency"] if unit == "amount" else unit
        )
        count = currency is None and unit in ("count", "amount")
        if raw.get("unit") != ("amount" if money else "count") or not (money or count):
            return None, "unit_disagrees"
        if scale not in _SCALES or (scale != "units" and scale[:-1] not in lowered):
            return None, "scale_not_stated"
        stored, value, factor = str(currency or "count"), number * _SCALES[scale], _SCALES[scale]
    numbers = _NUMBER.findall(quote)
    if len(numbers) > 1 and any(abs(v - value) <= 1e-9 * max(1.0, abs(v)) for v in spec["recent"]):
        return None, "equals_a_recent_quarter"
    return {
        "metric": spec["metric"], "value": value, "unit": stored, "currency": currency,
        "scale": None if factor is None else f"{factor:g}", "said": said, "quote": quote,
        "when": when, "kind": kind, "passage": passage,
    }, None  # fmt: skip


def parse(text: str) -> list[dict[str, Any]]:
    start, end = text.find("["), text.rfind("]")
    try:
        loaded: object = json.loads(text[start : end + 1]) if start >= 0 else []
    except ValueError:
        return []
    items = cast(list[object], loaded) if isinstance(loaded, list) else []
    return [cast(dict[str, Any], item) for item in items if isinstance(item, dict)]


def _read_before(store: KernelStore, head: Mapping[str, Any]) -> bool:
    """These metrics were already asked of these documents with this prompt version."""
    for row in store.runs(JOB):
        done = json.loads(row["detail_json"] or "{}")
        if (done.get("ticker"), done.get("period_end"), done.get("prompt")) == (
            head["ticker"], head["period_end"], PROMPT_VERSION,
        ) and set(head["metrics"]) <= set(done.get("metrics", ())) and set(
            head["documents"]
        ) <= set(done.get("documents", ())):  # fmt: skip
            return True
    return False


def extract(
    store: KernelStore,
    ticker: str,
    end: str,
    owner: thesis.Thesis,
    writer: Writer | None,
    *,
    model: str | None,
) -> dict[str, Any]:
    """One issuer quarter: its unfilled thesis metrics in one call, or no call (``writer``
    None plans only: ``would_call``)."""
    issuer_id = cast(int, store.issuer_id(ticker))
    head: dict[str, Any] = {"ticker": ticker, "period_end": end, "prompt": PROMPT_VERSION}
    quarter = Quarter.of(end, store.fiscal_year_end_month(issuer_id))
    want = wanted(store, ticker, issuer_id, end, owner) if quarter else []
    if quarter is None or not want:
        return head | {"status": "nothing_unfilled"}
    sources = documents(store, issuer_id, end)
    texts, asked = candidates(store, sources, want)
    head |= {
        "metrics": sorted(str(s["metric"]) for s in asked),
        "documents": sorted({p.document_id for p in texts}),
        "unasked": sorted(str(s["metric"]) for s in want if s not in asked),
    }
    if not texts:
        return head | {"status": "no_passage"}
    if _read_before(store, head):
        return head | {"status": "reused"}
    kinds = {int(d["id"]): str(d["kind"]) for d in sources}
    asked_text = prompt(ticker, quarter, asked, texts, kinds)
    head |= {"chars": len(asked_text)}
    if writer is None:
        return head | {"status": "would_call"}
    head |= {"input_sha256": artifacts.input_hash([PROMPT_VERSION, ticker, end, asked_text])}
    returned = parse(writer(asked_text))
    by_id = {p.passage_id: p for p in texts}
    by_metric = {str(s["metric"]): s for s in asked}
    admitted: dict[str, dict[str, Any]] = {}
    rejected: dict[str, int] = {}
    for raw in returned:
        found, reason = admit(raw, by_id, by_metric, quarter)
        if found is None or found["metric"] in admitted:
            why = reason or "duplicate"
            rejected[why] = rejected.get(why, 0) + 1
        else:
            admitted[found["metric"]] = found
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    store.ensure_metrics(
        [
            {"key": m, "issuer_id": None if m.startswith("fin:") else issuer_id,
             "family": "financial" if m.startswith("fin:") else "kpi",
             "label": by_metric[m]["label"], "unit": admitted[m]["unit"], "cadence": "quarterly",
             "origin": EXTRACTOR}
            for m in sorted(admitted)
        ]
    )  # fmt: skip
    rows = [
        {"issuer_id": issuer_id, "metric_key": m, "period_end": end, "period_type": quarter.label,
         "dims_json": "{}", "value": f["value"], "unit": f["unit"], "currency": f["currency"],
         "scale": f["scale"], "scope": "consolidated" if m.startswith("fin:") else "segment_or_kpi",
         "raw_label": by_metric[m]["label"], "raw_value_text": f["said"], "excerpt": f["quote"],
         "speaker": f["passage"].speaker, "kind": f["kind"],
         "document_id": f["passage"].document_id, "passage_id": f["passage"].passage_id,
         "locator_json": json.dumps({"passage": f["passage"].passage_id, "period": f["when"]}),
         "extractor": EXTRACTOR, "extractor_version": PROMPT_VERSION, "captured_at": stamp,
         "status": "admitted"}
        for m, f in sorted(admitted.items())
        if not _has(calc.series(store, ticker, m), end)  # never beside a value stored meanwhile
    ]  # fmt: skip
    if rows:
        store.insert_rows("facts", rows)
    detail = head | {"returned": len(returned), "admitted": len(rows), "rejected": rejected,
                     "model": model}  # fmt: skip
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
    writer: Writer | None,
    *,
    quarters: int = 1,
    model: str | None,
    root: Path = thesis.DEFAULT_ROOT,
    now: Callable[[], dt.datetime] = dt.datetime.now,
) -> list[dict[str, Any]]:
    """The newest ``quarters`` quarters with stored facts; a failed call is recorded and
    skipped. ``writer`` None plans without a call."""
    issuer_id = store.issuer_id(ticker)
    owner = thesis.get(ticker, root)
    if issuer_id is None or owner is None:
        return [{"ticker": ticker, "status": "no_thesis"}]
    done: list[dict[str, Any]] = []
    for end, _ in store.quarter_ends(issuer_id)[:quarters]:
        if writer is not None and loop.protected(now()):  # checked before each call
            done.append({"ticker": ticker, "period_end": end, "status": "protected_window"})
            continue
        try:
            done.append(extract(store, ticker, end, owner, writer, model=model))
        except Exception as error:  # one failed call never stops the other quarters
            if store.in_transaction:
                store.rollback()
            done.append({"ticker": ticker, "period_end": end, "status": "failed",
                         "reason": type(error).__name__})  # fmt: skip
    return done
