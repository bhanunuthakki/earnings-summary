"""``call_kpis.run``: the figures thesis rules need that no extractor stored (owner, 2026-11-30).

The asks come from the thesis rules (``wanted``): for each rule that cannot be judged at a
quarter for want of data, the metrics it reads (its fact, its calc formula's inputs, or a new
``kpi:<T>:<name>`` labelled with the rule's kpi_name) that have no value for that quarter and no
owner decision. A ``fin:`` line is asked only of an issuer with no quarterly XBRL companyfacts,
and never from a call transcript (call figures are rounded). ``call_kpis.json`` may sharpen a
metric's terms and question. The quarter's passages that name a metric go to ONE membership
call per issuer quarter; a quarter with no such passage costs no call, and metrics already asked
of the same documents with the same prompt version are not sent again.

``admit`` stores a figure only when code checks pass: the quote is in the passage, and its
sentence names the metric, this quarter and no other period, basis or currency; the sign, unit
and scale are stated; the figure is not a comparison, a table row, a range or (for a statement
line or a calc input) an approximation. A value never overwrites a stored one; a figure the model
computed has no words that state it and is refused. The loop runs this for the newest quarter
after each source fetch (``loop._pass``); ``kernel call-kpis --quarters N`` backfills.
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
from kernel import extract as extraction
from kernel.store import KernelStore

PROMPT_VERSION = "kernel-call-kpis@3"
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
_MARKS = {"percent": r"%|\bpercent\b", "pp": r"\bpoints?\b|\bpp\b|\bpts\b",
          "bps": r"\bbps\b|\bbasis points?\b"}  # fmt: skip
_POINTS = r"\s*(?:percentage\s+)?(?:points?|pts?|pp|bps|basis\s+points?)\b"
_SCALES = {"units": 1.0, "thousands": 1e3, "millions": 1e6, "billions": 1e9}
_PHRASE = re.compile(r"\bin\s+(?:[A-Za-z$]+\s+){0,2}(thousands|millions|billions)\b", re.I)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    ("a", "an", "and", "annualized", "bps", "cc", "change", "consolidated", "constant",
     "currency", "for", "fx", "fxn", "gaap", "growth", "in", "millions", "billions", "thousands",
     "neutral", "of", "on", "or", "over", "per", "pp", "quarterly", "the", "to", "total", "ttm",
     "usd", "vs", "yoy")
)  # fmt: skip
_BULLET = re.compile(r"[•●▪◦‣■]")
_ALIAS = {"growth": r"\b(?:grew|growth|increase|up\b)"}
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_FILLER = frozenset(("a", "an", "and", "as", "at", "by", "for", "in", "of", "on", "or", "over", "per", "the", "to", "vs"))  # fmt: skip
_MONTH = re.compile(
    r"\b(january|february|march|april|june|july|august|september|october|november|december"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)\.?(?=\s+\d))"
)
_OTHER_PERIOD = re.compile(
    r"(?:six|nine|twelve|6|9|12).month|year.to.date|\bytd\b|full.year|annual|year.ended"
    r"|years.ended|trailing|\bttm\b|year.ago|\bprior\b|\bprevious|\blast\b|\bnext\b"
    r"|\b(?:expect|guid|outlook|forecast|anticipat|target|will be)",
    re.I,
)
_QUARTER_NO = re.compile(
    r"\b(first|second|third|fourth)\s+(?:fiscal\s+)?quarter|\bq([1-4])|\b([1-4])q"
)
_THIS_QUARTER = re.compile(r"\b(?:this|the|current) quarter\b|\bquarter.end")
_FISCAL = re.compile(r"\b(?:fy|fiscal(?:\s+year)?)\s?'?((?:19|20)?\d\d)\b")
_YEAR = re.compile(r"\b((?:19|20)\d\d)\b|(?:\bq[1-4]|\b[1-4]q|')\s?(\d\d)\b")
_COMPARED = re.compile(
    r"\b(?:from|compared(?:\s+(?:with|to))?|versus|vs\.?|against)\s+(?:\S+\s+)?$", re.I
)
_CUT = re.compile(  # after the figure, what follows is the comparison, not the period
    r"\b(?:from|compared\s+(?:with|to)|versus|vs\.?|against|year.ago|prior.year|last.year"
    r"|a\s+year\s+earlier)\b",
    re.I,
)
_BREAK = re.compile(r"[.!?;]\s|\n")
_FIG = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d{3,})"
_ROW = re.compile(rf"\b{_FIG}%?\)?\s+\(?[$€£]?{_FIG}")  # a flattened table row: adjacent figures
_QUALIFIERS = {
    "adjusted": r"adjusted|non.?(?:gaap|ifrs)",
    "cc": r"constant.currency|\bcc\b|fx.neutral|\bfxn\b|currency.neutral",
    "organic": r"organic",
    "ttm": r"\bttm\b|trailing|\bltm\b|last.twelve",
    "proforma": r"pro.forma",
    "excl": r"\bex\b|\bex-|excl",
}
_NEG = re.compile(r"[-\u2212]\s*(?:[A-Za-z$€£¥]+\s*)?\d|\(\s*(?:[A-Za-z$€£¥]+\s*)?\d")
_LOSS = re.compile(
    r"\b(?:loss|losses|declin\w*|decreas\w*|down|fell|lower|negative|deficit)\b", re.I
)
_CURRENCY = r"(?:[A-Z]{1,2}\$|\$|[€£¥])"
_BOUND = re.compile(
    rf"\b(?:over|more than|at least|up to|less than|under|above|exceeding|below)\s*{_CURRENCY}?\s*$",
    re.I,
)
_APPROX = re.compile(
    rf"(?:\b(?:about|approximately|approx\.?|roughly|nearly|almost|around)|[~≈])\s*{_CURRENCY}?\s*$",
    re.I,
)
_TEENS = re.compile(r"teens\b|(?:single|double)[- ]digit", re.I)
_LINK = rf"\s*(?:to|through|[-\u2013\u2014])\s*{_CURRENCY}?\s*"
_RANGE = re.compile(rf"{_LINK}\d[\d.,]*\s*(%|percent|billion|million|thousand)?", re.I)
_RANGE_BACK = re.compile(rf"\d[\d.,]*\s*(%|percent|billion|million|thousand)?{_LINK}$", re.I)
_CURRENCIES = re.compile(
    r"[A-Z]{1,2}\$|\$|[€£¥]|\b(?:USD|TWD|EUR|GBP|CHF|JPY|CNY|RMB|CAD|AUD|BRL|MXN|INR|KRW|SEK|NOK"
    r"|DKK|HKD|SGD|ILS|ZAR|NZD|PLN)(?![A-Za-z])"
)
_ISO = {"$": "USD", "US$": "USD", "NT$": "TWD", "HK$": "HKD", "R$": "BRL", "C$": "CAD",
        "A$": "AUD", "S$": "SGD", "€": "EUR", "£": "GBP", "¥": "JPY", "RMB": "CNY"}  # fmt: skip
_PER_SHARE = re.compile(r"\s*(?:\w+\s+)?(?:per|/)\s*\w*\s*(?:share|adr|ads)\b", re.I)
_PER_SHARE_METRIC = re.compile(r"per.share|\beps\b|\badr|\bads\b", re.I)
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
        other, this = self._read(words)
        return this and not other

    def other(self, words: str) -> bool:
        """``words`` name an annual, year-to-date, forward or other quarter's period."""
        return self._read(words)[0]

    def _read(self, words: str) -> tuple[bool, bool]:
        """(an other period is named, this quarter is)."""
        text = words.lower()
        numbers = {
            {"first": 1, "second": 2, "third": 3, "fourth": 4}.get(a) or int(b or c)
            for a, b, c in _QUARTER_NO.findall(text)
        }
        months = {m[:3] for m in _MONTH.findall(text)}
        fiscal = {int(y) % 100 + 2000 for y in _FISCAL.findall(text)}
        years = {int(a) if a else 2000 + int(b) for a, b in _YEAR.findall(_FISCAL.sub(" ", text))}
        named = bool(numbers or months or _THIS_QUARTER.search(text))
        other = (
            bool(_OTHER_PERIOD.search(text))
            or bool(fiscal - {self.fiscal} or years - self.years)
            or bool(numbers - {int(self.label[1])} or months - self.months)
            or (not named and bool(re.search(r"fiscal.year|\bfy\b", text)))
        )
        return other, named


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


def _norm(text: str) -> str:
    return re.sub(r"y/y|year[- ]over[- ]year", "yoy", text.lower())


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
    decided = facts.owner_decisions(store, issuer_id)  # an owner's pick or reject stands
    blocked = {
        (r["metric_key"], str(r["period_end"])[:10])
        for r in store.facts_by_id([*decided[0], *decided[1]])
    }
    xbrl = store.has_quarterly_facts(issuer_id, extraction.COMPANYFACTS_EXTRACTOR)
    found: dict[str, dict[str, Any]] = {}
    for rule in (r for top in owner.rules.values() for r in (top.children or (top,))):
        spec = thesis.spec(rule, ticker, mapping, lambda n: store.metric_keys(issuer_id, n))
        verdict = thesis.judge(store, ticker, rule, end, spec)
        if verdict.status != "cannot_judge" or verdict.reason.startswith(_UNJUDGEABLE):
            continue
        made = inputs = False
        if verdict.reason.startswith(_UNMAPPED):  # a figure no metric holds yet: name one
            name = verdict.reason.partition("no kernel metric for ")[2] or rule.kpi_name
            if store.metric_keys(issuer_id, name):
                continue  # several metrics carry the name: the rule must map one
            slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:60]
            keys, own, label, made = [f"kpi:{ticker}:{slug}"], True, name, True
        elif "fact" in spec or "calc" in spec:
            formula = calc.formula(spec["calc"]) if "calc" in spec else None
            keys, own, label = (
                list(formula.inputs) if formula else [spec["fact"]],
                "fact" in spec,
                "",
            )
            inputs = formula is not None
        else:
            continue
        for key in keys:
            if key in found or key.split(":")[0] not in ("fin", "kpi") or "[" in key:
                continue
            if (key, end) in blocked or (key.startswith("fin:") and xbrl):
                continue  # decided by the owner; or a filer whose XBRL gives statement lines
            series = calc.series(store, ticker, key)
            if _has(series, end):
                continue
            stored = max(series.items(), key=lambda kv: kv[0][0])[1] if series else None
            unit = _unit(stored, key, rule.unit if own else None, currency)
            if unit is None:
                continue
            extra = sharpened.get(key, {})
            name = str(extra.get("label") or (stored.metric_label if stored else label or key))
            name = name.removeprefix("fin:").replace("_", " ")
            strict = [  # a metric named from a rule: every word of its name must be stated
                w[:-1] if len(w) > 3 and w.endswith("s") else w
                for w in _WORD.findall(_norm(re.sub(r"\([^)]*\)", " ", rule.kpi_name)))
                if w not in _FILLER
            ]
            found[key] = {
                "metric": key,
                "label": name,
                "unit": unit,
                "currency": currency,
                "terms": extra.get("terms") or terms(name),
                "ask": extra.get("ask") or name,
                "strict": strict if made and not extra else [],
                "input": inputs,
                "listed": bool(extra),
            }
    return list(found.values())


def _unit(
    stored: facts.ResolvedFact | None, key: str, rule_unit: str | None, currency: str | None
) -> str | None:
    """The metric's unit: its stored series', else the reporting currency for a statement line,
    else the rule's own level (a percent or ratio; never a change in points)."""
    if stored is not None:
        if stored.unit in (*_MARKS, "ratio"):
            return stored.unit
        return stored.currency or ("count" if stored.unit == "count" else None)
    if key.startswith("fin:"):
        return currency
    if rule_unit is None or rule_unit in ("pp", "bps", "percent_decel"):
        return None  # an unknown unit, or a change a level must not stand for
    return rule_unit if rule_unit in ("percent", "ratio") else "amount"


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


def _calls(documents: Sequence[Any]) -> frozenset[int]:
    return frozenset(int(d["id"]) for d in documents if d["kind"] in TRANSCRIPTS)


def candidates(
    store: KernelStore, documents: Sequence[Any], want: Sequence[Mapping[str, Any]]
) -> tuple[list[passages.Passage], list[Mapping[str, Any]]]:
    """Each metric's best passages (a figure stated right after its words, then those naming
    most metrics), in turns, to ``MAX_CHARS``; and the metrics with a passage shown."""
    pool = [p for d in documents for p in passages.document(store, int(d["id"]))]
    calls = _calls(documents)
    named = {
        (s["metric"], p.passage_id): 0
        if s["metric"].startswith("fin:") and p.document_id in calls
        else max((_named(t.lower(), p.text.lower()) for t in s["terms"]), default=0)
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


def _cut(text: str) -> str:
    """``text`` up to the comparison that follows a figure."""
    found = _CUT.search(text)
    return text[: found.start()] if found else text


def _basis(text: str) -> frozenset[str]:
    return frozenset(k for k, pattern in _QUALIFIERS.items() if re.search(pattern, text, re.I))


def admit(
    raw: Mapping[str, Any],
    texts: Mapping[int, passages.Passage],
    want: Mapping[str, Mapping[str, Any]],
    quarter: Quarter,
    calls: frozenset[int] = frozenset(),
) -> tuple[dict[str, Any] | None, str | None]:
    """A grounded figure for the quarter, or the reason it is refused."""
    try:
        passage = texts[int(raw["passage_id"])]
        quote, said, when = (str(raw[k]).strip() for k in ("quote", "value_text", "period_text"))
        number = float(raw["value"])
    except (KeyError, TypeError, ValueError):
        return None, "malformed"
    spec, kind = want.get(str(raw.get("metric"))), str(raw.get("kind"))
    if spec is None:
        return None, "unknown_metric"
    unit, text = str(spec["unit"]), passage.text
    scale, currency = str(raw.get("scale") or "units"), raw.get("currency") or None
    if kind not in KINDS:
        return None, "bad_kind"
    if passage.speaker_role == "analyst":
        return None, "analyst_words"
    if spec["metric"].startswith("fin:") and passage.document_id in calls:
        return None, "call_figure_for_statement_line"
    if not quote or quote not in text:
        return None, "quote_not_in_passage"
    if not said or said not in quote:
        return None, "value_not_in_quote"
    if [float(n.replace(",", "")) for n in _NUMBER.findall(said)] != [abs(number)]:
        return None, "value_text_disagrees"
    if quote.count(said) > 1 or text.count(quote) > 1:
        return None, "ambiguous_value"
    inside = quote.index(said)
    at = text.index(quote) + inside
    lo = max((m.end() for m in _BREAK.finditer(text, 0, at)), default=0)
    stop = _BREAK.search(text, at + len(said))
    before, after = text[lo:at], text[at + len(said) : stop.start() + 1 if stop else len(text)]
    marked, lost = bool(_NEG.search(said)), bool(_LOSS.search(before[-25:]))
    if number < 0 and not (marked or lost):
        return None, "sign_not_stated"
    if number > 0 and (marked or lost):
        return None, "sign_disagrees"
    if _COMPARED.search(text[:at][-60:]):
        return None, "comparison_figure"
    sentence = before + said + _cut(after)  # the words that state the figure, to its comparison
    phrase = quote[:inside] + said + _cut(quote[inside + len(said) :])
    if _ROW.search(sentence) or _ROW.search(phrase):
        return None, "ambiguous_column"
    heading = _BULLET.search(before) and quarter.named_by(text)  # a bulleted list under a heading
    if not when or (when not in sentence and not heading):
        return None, "period_not_in_sentence"
    if (
        quarter.other(sentence.replace(said, " "))
        or quarter.other(phrase.replace(said, " "))
        or not quarter.named_by(when)
    ):
        return None, "period_not_this_quarter"
    spoken = _norm(sentence)
    if not any(_named(t.lower(), spoken) for t in spec["terms"]):
        return None, "metric_not_named"
    if any(not re.search(_ALIAS.get(w) or rf"\b{re.escape(w)}", spoken) for w in spec["strict"]):
        return None, "metric_not_named"
    if _basis(spec["label"]) != _basis(sentence):
        return None, "basis_mismatch"
    lead = before + said[: next(i for i, c in enumerate(said) if c.isdigit())]
    marks = {m.lower() for m in re.findall(r"%|percent|billion|million|thousand", said, re.I)}
    for other in (_RANGE.match(after), _RANGE_BACK.search(lead)):
        if other and ((other.group(1) or "").lower() in marks or not (marks or other.group(1))):
            return None, "range_figure"
    if re.search(r"\bbetween\s*" + _CURRENCY + r"?\s*$", lead, re.I):
        return None, "range_figure"
    bound = _BOUND.search(lead)
    if bound or _APPROX.search(lead) or _TEENS.search(sentence):
        if spec["metric"].startswith("fin:") or spec["input"] or (bound and not spec["listed"]):
            return None, "approximate_figure"
        kind = "management_claim"
    if unit in _MARKS or unit == "ratio":
        if raw.get("unit") != unit or scale != "units" or currency:
            return None, "unit_disagrees"
        if unit == "ratio" and re.search(r"%|percent|point|\bpp\b", said + after[:12], re.I):
            return None, "unit_disagrees"
        if unit != "ratio" and not re.search(_MARKS[unit], said, re.I):
            return None, "unit_not_stated"
        if unit == "percent" and re.match(_POINTS, after, re.I):
            return None, "unit_not_stated"
        stored, value, factor = unit, number, None
    else:
        money = currency is not None and currency == (
            spec["currency"] if unit == "amount" else unit
        )
        count = currency is None and unit in ("count", "amount")
        if raw.get("unit") != ("amount" if money else "count") or not (money or count):
            return None, "unit_disagrees"
        near = text[max(0, at - 6) : at] + said  # a currency other than the metric's
        if any(_ISO.get(t, t) != (currency if money else None) for t in _CURRENCIES.findall(near)):
            return None, "unit_disagrees"
        if not _PER_SHARE_METRIC.search(spec["metric"] + spec["label"]) and (
            _PER_SHARE.match(after) or re.search(r"\beps\b", before[-30:], re.I)
        ):
            return None, "per_share_figure"
        words = {w for w in _SCALES if w != "units" and re.search(rf"\b{w[:-1]}", said, re.I)}
        words = words or {m.lower() for m in _PHRASE.findall(text)}
        if len(words) > 1 or scale != next(iter(words), "units"):
            return None, "scale_not_stated"
        stored, value, factor = str(currency or "count"), number * _SCALES[scale], _SCALES[scale]
    return {
        "metric": spec["metric"], "value": value, "unit": stored, "currency": currency,
        "scale": None if factor is None else f"{factor:g}", "said": said, "quote": quote,
        "when": when, "kind": kind, "passage": passage,
    }, None  # fmt: skip


def parse(text: str) -> list[dict[str, Any]] | None:
    """The answer's JSON array of items, or None when it is not readable."""
    start, end = text.find("["), text.rfind("]")
    try:
        loaded: object = json.loads(text[start : end + 1]) if start >= 0 else None
    except ValueError:
        return None
    if not isinstance(loaded, list):
        return None
    return [
        cast(dict[str, Any], item) for item in cast(list[object], loaded) if isinstance(item, dict)
    ]


def _read_before(store: KernelStore, head: Mapping[str, Any]) -> bool:
    """These metrics were already asked of these documents with this prompt version."""
    for row in store.runs(JOB):
        if row["status"] != "ok":
            continue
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
    if returned is None:  # not a completed read: no run is recorded, a later pass asks again
        return head | {"status": "failed", "reason": "unparsed"}
    by_id = {p.passage_id: p for p in texts}
    by_metric = {str(s["metric"]): s for s in asked}
    grounded: dict[str, list[dict[str, Any]]] = {}
    rejected: dict[str, int] = {}
    for raw in returned:
        found, reason = admit(raw, by_id, by_metric, quarter, _calls(sources))
        if found is None:
            rejected[reason or "malformed"] = rejected.get(reason or "malformed", 0) + 1
        else:
            grounded.setdefault(found["metric"], []).append(found)
    admitted: dict[str, dict[str, Any]] = {}
    for metric, answers in grounded.items():
        same = all(
            (a["value"], a["unit"], a["currency"])
            == (answers[0]["value"], answers[0]["unit"], answers[0]["currency"])
            for a in answers
        )
        extra = len(answers) - 1 if same else len(answers)
        if extra:
            why = "duplicate" if same else "conflicting_answers"
            rejected[why] = rejected.get(why, 0) + extra
        if same:
            admitted[metric] = answers[0]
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
    try:  # one issuer's malformed thesis file or read fault never stops the pass
        issuer_id = store.issuer_id(ticker)
        owner = thesis.get(ticker, root)
        ends = [end for end, _ in store.quarter_ends(issuer_id)[:quarters]] if issuer_id else []
    except Exception as error:
        return [{"ticker": ticker, "status": "failed", "reason": type(error).__name__}]
    if issuer_id is None or owner is None:
        return [{"ticker": ticker, "status": "no_thesis"}]
    done: list[dict[str, Any]] = []
    for end in ends:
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
