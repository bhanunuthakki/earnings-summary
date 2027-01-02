"""``commitments.*``: management guidance and commitments as claim facts, judged in code (K6b).

Extraction is one membership call per issuer quarter over that quarter's call turns and
release pages. Code admits a claim only when its quote is an exact substring of the cited
passage and every number the claim carries is a figure in that quote. An admitted claim is a
``management_claim`` fact of metric ``claim:<target metric>`` for the target quarter, with
the quarter it was made in as a dimension and the quote, speaker and locator of its passage.
Its accounting basis is kept when the passage's own words bear it out (``_admitted_basis``), so a
reader need not work it out from the quote (``claim_basis``).
A claim may name only a material metric (``targets``): a core financial line, a readout formula,
or a metric one of the owner's thesis rules reads. An answer that is not JSON is a
``parse_failed`` run, never a quarter with no guidance, so a later pass asks again.

Judging keeps legacy say-do semantics (``compute/say_do.py``): ``ge``/``gt`` is met when the
reported figure reaches the target, ``le``/``lt`` mirrors it, ``eq`` is met within 5% of the
target. ``beat`` is met with 10% of the target to spare in the claim's direction. A range
(new in the kernel) is met inside its bounds, else ``below_range`` or ``above_range``: it has
no direction, so it is never a beat or a miss. No reported figure for the target quarter is ``cannot_judge``.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from kernel import artifacts, calc, facts, issuers, loop, passages, release, sweep, thesis
from kernel.issuers import kernel_ticker
from kernel.store import KernelStore

PROMPT_VERSION = "kernel-commitments@5"
EXTRACTOR = "kernel.commitments"
CLAIM = release.CLAIM
COMPARATORS = ("ge", "gt", "le", "lt", "eq", "range")
SPANS = {"quarter": "Q", "year": "FY"}  # the reported period type a claim is judged against
EQ_TOLERANCE = 0.05  # legacy say_do: "deliver about X" is met within 5% of X
BEAT_MARGIN = 0.10  # legacy say_do: a beat clears the target by 10% of it
MAX_PASSAGE_CHARS = loop.MAX_PASSAGE_CHARS
MAX_PARSE_TRIES = 3  # unreadable answers over one input before the loop stops asking
RECENT_TARGETS = 4  # past target quarters shown before the fold
MATERIAL = (
    "fin:revenue",
    "fin:gross_profit",
    "fin:operating_income",
    "fin:net_income",
    "fin:eps_diluted",
    "fin:capital_expenditure",
    "fin:net_cash_from_operating",
    "fin:common_stock_repurchased",
)
_LEGACY_OUTCOME = {"hit": "met", "beat": "beat", "miss": "missed"}
# Cash-flow outflows are stored negative in `facts`, while guidance states spend positively.
_OUTFLOW_METRICS = release.OUTFLOWS
_TOP_OFFICER = re.compile(r"(?i)\b(?:c[ef]o|chief (?:executive|financial))\b")
_CURRENCY = re.compile(r"[A-Z]{3}")
_DECK_NOTE = "deck_note"  # ``deck_notes.KIND``
_ARRAY = re.compile(r"\[\s*[{\]]")  # a JSON array of objects, or an empty one
# A model retypes a source's typographic quotes and dashes as plain ones.
_LOOKALIKES = (
    "'\N{LEFT SINGLE QUOTATION MARK}\N{RIGHT SINGLE QUOTATION MARK}",
    '"\N{LEFT DOUBLE QUOTATION MARK}\N{RIGHT DOUBLE QUOTATION MARK}',
    "-\N{HYPHEN}\N{NON-BREAKING HYPHEN}\N{FIGURE DASH}\N{EN DASH}\N{EM DASH}\N{MINUS SIGN}",
)
# Words of a KPI name that say when, how or on which plain basis it is stated, not what it is.
_QUALIFIER = re.compile(
    r"consolidated|gaap|reported|usd|bn|common|diluted|growth|rate|change|decline|expansion|"
    r"yoy|qoq|sequential|year|quarter|over|full|fy|annualized|quarterly|ttm|q[1-4]|h[12]|20\d\d|"
    r"constant|currency|cc|cer|fx|fxn|neutral"
)
# Words in a segment's or product's name that the company's own line uses too.
_GENERAL = frozenset(
    [
        "other",
        "all",
        "and",
        "the",
        "of",
        "to",
        "non",
        "us",
        "revenue",
        "income",
        "operating",
        "net",
        "total",
        "company",
        "group",
        "service",
        "product",
        "business",
        "operations",
        "margin",
        "earnings",
        "share",
        "cash",
        "capital",
    ]
)
# One wording for words any issuer may use, as ``sweep.measure_words`` returns them. An issuer's
# own name for a line belongs in its section of ``thesis_rules.json``.
_SAME_WORDS = {
    "sale": "revenue",
    "organic": "organic revenue",
    "profit": "income",
    "operation": "operating",
    "capex": "capital expenditure",
    "stock": "share",
    "buyback": "share repurchase",
    "repurchase": "share repurchase",
    "repurchased": "share repurchase",
    "nim": "interest margin",
    "tpv": "payment volume",
    "rpo": "remaining performance obligation",
    "crpo": "current remaining performance obligation",
    "rd": "r d",
    "roe": "return equity",
}
# A second name inside a KPI name: "(NRR)", but not "(% of gross bookings)", how it is computed.
_SECOND_NAME = re.compile(r"\(([^()%/]*)\)")
# The accounting basis of a figure. "core" and "underlying" are not here: "as our core business
# grows" says nothing about a margin.
_BASIS_WORD = re.compile(  # a source may print any dash
    r"\bnon\W{0,2}gaap\b|\badjusted\b|\bpro[- ]?forma\b|\bgaap\b", re.IGNORECASE
)
_FX_CC_WORD = re.compile(r"\b(?:constant[- ]currency|fx[- ]neutral|cer|organic)\b", re.IGNORECASE)
_PART = re.compile(  # a measure that names a part of the company's line, or a change in it
    r"\b(?:segments?|contribut\w+|(?:tail|head)winds?|acqui\w+|divest\w+|impact|step[- ]up|savings)\b",
    re.IGNORECASE,
)
_EXCLUDED = re.compile(r"\b(?:excluding|before|net of|ex)\b.*", re.IGNORECASE | re.DOTALL)
_CHANGE = re.compile(
    r"(\d+(?:\.\d+)?)(?:\s*(?:-|\u2013|to)\s*\d+(?:\.\d+)?)?\s*(?:basis points?|bps)\b",
    re.IGNORECASE,
)
_GLUED = re.compile(r"\d\s?(?:bn|mn|[bm])([A-Z]{3})\b")  # "50 bDKK"
Writer = Callable[[str], str]


class UnreadableAnswerError(ValueError):
    """The model's answer holds no complete JSON array (it is not an empty ``[]``)."""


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
    passage_id: int | None = None
    document_id: int | None = None
    basis: str | None = None  # the accounting basis stored with the fact


@dataclass(frozen=True)
class Outcome:
    claim: Claim
    status: str  # met | beat | missed | below_range | above_range | cannot_judge
    reported: float | None = None
    reported_fact_id: int | None = None
    reason: str | None = None


def _rank(passage: passages.Passage) -> int:
    """Reading order: what the company wrote (release prose, a deck's guidance), then management's
    call turns, then the operator's and analysts' turns and the tables of figures."""
    if passage.speaker_role in {"analyst", "operator"} or passage.kind == "table":
        return 2
    if _spoken(passage):
        return 1
    words = passage.text.split()
    dense = sum(any(c.isdigit() for c in w) for w in words) > 0.3 * len(words)
    return 2 if dense and passage.kind != _DECK_NOTE else 0


def _spoken(passage: passages.Passage) -> bool:
    return passage.kind == "transcript_turn" or bool(passage.speaker)


def _texts(store: KernelStore, issuer_id: int, period_end: str) -> list[passages.Passage]:
    """The quarter's passages in reading order, cut at ``MAX_PASSAGE_CHARS``. Of a slide deck,
    the guidance and targets ``deck_notes`` admitted."""
    from kernel import deck_notes  # it builds on this module

    found: list[passages.Passage] = []
    for doc in store.period_documents(issuer_id, period_end):
        if doc["kind"] in loop.SOURCE_KINDS:
            found += passages.document(store, int(doc["id"]))
    ahead = {
        note["cite"]
        for note in deck_notes.evidence(store, issuer_id, period_end)
        if note["kind"] in {"guidance", "target"}
    }
    for doc in store.period_documents(issuer_id, period_end) if ahead else ():
        if doc["kind"] in deck_notes.DECK_KINDS:
            found += [p for p in passages.document(store, int(doc["id"])) if p.cite in ahead]
    out: list[passages.Passage] = []
    room = MAX_PASSAGE_CHARS
    for passage in sorted(found, key=_rank):
        if room <= 0:
            break
        out.append(replace(passage, text=passage.text[:room]))
        room -= len(passage.text)
    return out


def _material(store: KernelStore, issuer_id: int, root: Path) -> dict[str, str | None]:
    """Each metric key a claim may name, with its formula when it is calculated."""
    own = set(store.issuer_metric_keys(issuer_id))
    found: dict[str, str | None] = {calc.metric_key(f): f for f in loop.FORMULAS}
    named = [k for k in MATERIAL if k in own]
    ticker = store.ticker(issuer_id)
    owner = thesis.get(ticker, root)

    def labels(name: str) -> list[str]:
        return store.metric_keys(issuer_id, name)

    for rule in owner.rules.values() if owner else ():
        for leaf in rule.children or (rule,):
            spec = thesis.spec(leaf, ticker, thesis.rule_map(), labels)
            formula = calc.formula(spec["calc"]) if "calc" in spec else None
            if formula is not None:
                found.setdefault(calc.metric_key(spec["calc"]), spec["calc"])
                # management guides the KPI itself, not a formula over it
                named += [m for m in formula.inputs if not m.startswith("fin:")]
            named += [spec["fact"]] if "fact" in spec else []
    return found | {k: None for k in named if calc.member(k)[0] in own}


def targets(store: KernelStore, issuer_id: int, root: Path = thesis.DEFAULT_ROOT) -> list[str]:
    """Metric keys a claim may name: the core financial lines the issuer reports, the readout
    formulas and what the owner's thesis rules read. Other stored lines are noise here."""
    return sorted(_material(store, issuer_id, root))


def _calendar(store: KernelStore, issuer_id: int) -> tuple[list[str], int]:
    stored = store.fiscal_ends(issuer_id)
    ticker = store.ticker(issuer_id)
    ends = sorted(
        {
            facts.canonical_end(stored, end)
            for end in (*[end for end, _ in stored], *issuers.calendar(ticker))
        }
    )
    return ends, store.fiscal_year_end_month(issuer_id)


def prompt(
    ticker: str,
    period_end: str,
    keys: Sequence[str],
    texts: Sequence[passages.Passage],
    ends: Sequence[str] = (),
    year_end_month: int = 12,
    *,
    template: str | None = None,
) -> str:
    shown = [
        {"passage_id": p.passage_id, "source": "call" if _spoken(p) else "written",
         "speaker": p.speaker, "text": p.text}
        for p in texts
    ]  # fmt: skip
    step = issuers.period_months(ticker)

    def coming(months: int) -> str:
        wanted = facts.months_back(period_end, -months)
        return facts.nearest_end(ends, wanted) or wanted

    known = {end for end in ends if end > period_end and not facts.same_quarter(end, period_end)}
    quarters = sorted(known | {coming(months) for months in range(step, 13, step)})
    offset = (year_end_month - facts.effective_month_end(period_end).month) % 12 or 12
    years = [coming(offset), coming(offset + 12)]
    body = loop.skill_body(
        "commitments", {"ticker": ticker, "period_end": period_end}, text=template
    )
    return (
        f"{body}\n\n"
        f"Coming fiscal {'half' if step == 6 else 'quarter'} ends: {', '.join(quarters)}.\n"
        f"Coming fiscal year ends: {', '.join(years)}.\n\n"
        f"<metrics>\n{json.dumps(list(keys))}\n</metrics>\n\n"
        f"<passages>\n{json.dumps(shown, indent=1)}\n</passages>"
    )


def parse(text: str) -> list[dict[str, Any]]:
    """The answer's claims; ``[]`` only when the answer says so. Raises
    ``UnreadableAnswerError`` for prose, a refusal or an array cut short."""
    start = _ARRAY.search(text)
    if start is None:
        raise UnreadableAnswerError("no JSON array in the answer")
    try:
        loaded: object = json.JSONDecoder().raw_decode(text, start.start())[0]
    except ValueError as error:
        raise UnreadableAnswerError(f"broken JSON array: {error}") from error
    return [
        cast(dict[str, Any], item) for item in cast(list[object], loaded) if isinstance(item, dict)
    ]


def was_read(detail: Mapping[str, Any]) -> bool:
    """Whether an ``ok`` run's record proves its answer was readable. A run that returned nothing
    keeps the answer; without it, the run may be an unreadable answer from before ``parse``
    refused those."""
    return bool(detail.get("returned")) or "answer" in detail


def _source_words(quote: str, text: str, *, whole_words: bool = False) -> str | None:
    """The words of ``text`` that ``quote`` copies, exactly as the source prints them; typographic
    quotes, dashes and any run of white space match their plain form."""
    if not whole_words and quote in text:
        return quote

    def either(char: str) -> str:
        return next((f"[{re.escape(c)}]" for c in _LOOKALIKES if char in c), re.escape(char))

    words = ("".join(either(c) for c in word) for word in quote.split())
    pattern = r"\s+".join(words)
    if whole_words:
        edge = rf"[\w{re.escape(_LOOKALIKES[2])}]"
        pattern = rf"(?<!{edge}){pattern}(?!{edge})"
    found = re.search(pattern, text)
    return found.group(0) if found else None


SHOWN_QUOTE = 600  # characters; a carried legacy claim keeps a whole call section instead


@functools.lru_cache(maxsize=64)  # many claims carry the same call section
def _sentences(text: str) -> tuple[str, ...]:
    return tuple(artifacts.sentences(text))


def _as_printed(value: float) -> re.Pattern[str]:
    """The number as a source prints it: 60000000000 as 60,000,000,000, 60 (billion) or 60.0."""
    forms: set[str] = set()
    for scale in (1.0, 1e3, 1e6, 1e9):
        whole, _, part = f"{abs(value) / scale:.4f}".rstrip("0").partition(".")
        if int(whole) == 0 and scale > 1.0:
            continue
        lead = f"(?:{whole}|{int(whole):,})" if int(whole) else "0?" if part else "0"
        forms.add(lead + (rf"\.{part}0*" if part else r"(?:\.0+)?"))
    return re.compile(rf"(?<![\d.,])(?:{'|'.join(sorted(forms))})(?![\d]|[.,]\d)")


def stating(claim: Claim) -> str:
    """The words to show beside a claim: its quote or, from a longer passage, up to three
    sentences that hold its figures, nearest to its metric's name first. Empty when no sentence
    does. The claim's source page has the full text."""
    if len(claim.quote) <= SHOWN_QUOTE:
        return claim.quote
    shown = [_as_printed(v) for v in (claim.low, claim.high) if v is not None]
    if not all(number.search(claim.quote) for number in shown):
        return ""
    named = set(re.findall(r"[a-z]{3,}", claim.metric_key.lower()))
    hits = [
        " ".join(sentence.split())
        for sentence in _sentences(claim.quote)
        if all(number.search(sentence) for number in shown)
    ]
    hits.sort(key=lambda s: -len(named & set(re.findall(r"[a-z]{3,}", s.lower()))))
    return " … ".join(hits[:3])[:SHOWN_QUOTE]


def _bases(text: str) -> set[str]:
    """Each accounting basis a text names, ``gaap`` or ``non_gaap``."""
    return {"gaap" if w.lower() == "gaap" else "non_gaap" for w in _BASIS_WORD.findall(text)}


def _admitted_basis(said: object, measure: str, quote: str, text: str) -> str | None:
    """The model's basis if supported by the measure, then the quote, its sentences or a
    passage-wide statement with no figure of its own."""
    named = re.sub(r"[\s_-]+", "_", str(said or "").strip().lower())
    first = text.find(quote)
    around: list[str] = []
    general: list[str] = []
    at = 0
    for sentence in artifacts.sentences(text):
        at = text.index(sentence, at)
        if at < first + len(quote) and first < at + len(sentence):
            around.append(sentence)
        elif next(artifacts.figures(sentence), None) is None:
            general.append(sentence)
        at += len(sentence)
    named_in = measure if measure in quote else ""
    scopes = (_bases(words) for words in (named_in, quote, " ".join(around), " ".join(general)))
    return named if named in next(filter(None, scopes), set[str]()) else None


def claim_basis(claim: Claim) -> str | None:
    """The accounting basis of a claim's figure, ``gaap`` or ``non_gaap``: the one stored with the
    fact, else the only one its quote names; None when neither says. A lone "GAAP" beside figures
    that are not the claim's may be theirs ("margin of 31%, and GAAP shares of 1.04 billion")."""
    quote = stating(claim)
    said = _bases((claim.basis or "").replace("_", "-"))
    if not said:
        said = _bases(quote)
        if said == {"gaap"} and len([*artifacts.figures(quote)]) > 1 + (claim.high is not None):
            return None
    return said.pop() if len(said) == 1 else None


def _formula_id(metric: str) -> str:
    family, _, args = metric.removeprefix("calc:").partition(":")
    return f"{family}@1" + (f":{args}" if args else "")


def parts(store: KernelStore, issuer_id: int) -> frozenset[str]:
    """The words in the names of the issuer's own segments, products and regions."""
    said = [
        json.loads(dims)
        for key in store.issuer_metric_keys(issuer_id)
        if key.startswith("segment:")
        for dims in set(store.metric_dims(issuer_id, key))
    ]
    names = {
        str(d[kind]) for d in said for kind in ("segment", "product", "geography") if kind in d
    }
    return frozenset(word for name in names for word in _subject(name)) - _GENERAL


def _of_part(measure: str, before: str, metric: str, members: Collection[str]) -> bool:
    """Whether the words that name a company-level figure name only a part of the company:
    "semiconductor revenue", "revenue contribution". ``before`` is the text right before them."""
    family, _, name = metric.partition(":")
    if family not in {"fin", "calc"} or ":" in name:
        return False  # a KPI, a segment line or a formula over one names its own subject
    measure = _EXCLUDED.sub("", measure)  # "operating income before acquisition costs"
    near = re.split(r"[^\w\s-]", before)[-1].split()[-2:]
    own = _subject(name.replace("_", " "))
    words = _subject(_BASIS_WORD.sub(" ", " ".join([*near, measure]))) - own
    return bool(_PART.search(measure) or words & set(members))


def admit(
    raw: Mapping[str, Any],
    texts: Mapping[int, passages.Passage],
    keys: set[str],
    period_end: str,
    *,
    ends: Sequence[str] = (),
    members: Collection[str] = (),
) -> tuple[dict[str, Any] | None, str | None]:
    """A claim the source supports, normalised, or the reason it is not admitted."""
    try:
        passage = texts[int(raw["passage_id"])]
        said = str(raw["quote"]).strip()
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
    quote = _source_words(said, passage.text) if said else None
    if quote is None:
        return None, "quote_not_in_passage"
    measure = raw.get("measure")
    if not isinstance(measure, str) or not measure.strip():
        return None, "missing_measure"
    printed = _source_words(measure.strip(), passage.text, whole_words=True)
    if printed is not None:
        scope = quote if printed in quote else passage.text
        before = scope[: scope.index(printed)]
    else:  # "revenue growth", of "Revenue is expected ..., representing growth of 17.7%"
        printed = measure.strip()
        words = [re.escape(word) for word in printed.lower().split()]
        at = [re.search(rf"\b{word}\b", quote.lower()) for word in words]
        if at[0] is None or None in at:
            return None, "measure_not_in_passage"
        before = quote[: at[0].start()]
    if _of_part(printed, before, metric, members):
        raw_seg = str(raw.get("segment") or "").strip()
        if not raw_seg:
            return None, "part_of_company"
        if _source_words(raw_seg, passage.text) is None:
            return None, "segment_not_in_passage"
        segment = raw_seg
    else:
        raw_seg = str(raw.get("segment") or "").strip()
        if raw_seg and _source_words(raw_seg, passage.text) is None:
            return None, "segment_not_in_passage"
        segment = raw_seg
    if not all(artifacts.states(v, quote, passage.text) for v in (low, high) if v is not None):
        return None, "number_not_in_quote"
    printed_in = set(_GLUED.findall(quote))
    if printed_in and _CURRENCY.fullmatch(unit := str(raw.get("unit"))) and unit not in printed_in:
        return None, "currency_not_in_quote"
    points = {float(n) / 100 for n in _CHANGE.findall(quote)}
    if metric.endswith("_margin") and low in points:
        return None, "change_not_level"  # "80 basis points of margin expansion"
    target = facts.nearest_end(ends, target) or target
    if target <= period_end or facts.same_quarter(target, period_end):
        return None, "not_forward_looking"
    raw_fx = str(raw.get("fx_basis") or "").strip().lower().replace("-", "_")
    fx_basis = (
        "constant_currency"
        if raw_fx in {"constant_currency", "fx_neutral", "cer"}
        or _FX_CC_WORD.search(quote)
        or _FX_CC_WORD.search(printed)
        else "reported"
    )
    claim = {
        "metric": metric,
        "target": target,
        "comparator": comparator,
        "span": span,
        "low": low,
        "high": high,
        "unit": str(raw.get("unit") or "") or None,
        "quote": quote,
        "measure": printed,
        "basis": _admitted_basis(raw.get("basis"), printed, quote, passage.text),
        "fx_basis": fx_basis,
        "segment": segment,
        "passage": passage,
    }
    return claim, None


def _distinct(admitted: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One claim per metric, segment, target, span, basis and fx_basis, preferring what the
    company wrote, then top officers and ranges."""

    def strength(claim: Mapping[str, Any]) -> tuple[bool, bool, bool, bool]:
        passage = cast(passages.Passage, claim["passage"])
        named = f"{passage.speaker or ''} {passage.speaker_title or ''}"
        return (
            not _spoken(passage),
            bool(_TOP_OFFICER.search(named)),
            claim["high"] is not None,
            claim["comparator"] == "eq",
        )

    def slot(claim: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
        return (
            str(claim["metric"]),
            str(claim.get("segment") or ""),
            str(claim["target"]),
            str(claim["span"]),
            str(claim.get("fx_basis") or "reported"),
        )

    def figure(claim: Mapping[str, Any]) -> tuple[object, ...]:
        return (*slot(claim), *(claim[k] for k in ("comparator", "low", "high", "unit")))

    best: dict[tuple[str, str, str, str, str, str | None], dict[str, Any]] = {}
    for claim in admitted:
        key = (*slot(claim), cast(str | None, claim["basis"]))
        if key not in best or strength(claim) > strength(best[key]):
            best[key] = claim
    based = {figure(c) for c in best.values() if c["basis"] is not None}
    return [c for c in best.values() if c["basis"] is not None or figure(c) not in based]


def _row(issuer_id: int, made: str, claim: Mapping[str, Any], stamp: str) -> dict[str, Any]:
    passage = cast(passages.Passage, claim["passage"])
    bounds = {
        "comparator": claim["comparator"],
        "low": claim["low"],
        "high": claim["high"],
        "span": claim["span"],
        "formula": claim["formula"],
        "measure": claim["measure"],
    }
    dims: dict[str, str] = {"made": made, "span": claim["span"]}
    if claim["basis"] is not None:
        dims["basis"] = claim["basis"]  # facts resolve separately by dimensions
    if claim.get("segment"):
        dims["segment"] = str(claim["segment"])
    if claim.get("fx_basis") == "constant_currency":
        dims["fx_basis"] = "constant_currency"
    return {
        "issuer_id": issuer_id,
        "metric_key": CLAIM + str(claim["metric"]),
        "period_end": claim["target"],
        "dims_json": json.dumps(dims),
        "value": claim["low"],
        "text_value": json.dumps(bounds, sort_keys=True),
        "unit": claim["unit"],
        "basis": claim["basis"],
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


def _guidance_basis(raw: object) -> str:
    low = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if low in {"gaap", "ifrs", "non_gaap", "ex_sbc", "other_disclosed"}:
        return low
    if low in {"adjusted", "non_gaap_adjusted", "ex_sbc_da"}:
        return "non_gaap"
    return "unspecified"


def _guidance_row(
    issuer_id: int, made: str, claim: Mapping[str, Any], stamp: str, fact_id: int | None
) -> dict[str, Any]:
    passage = cast(passages.Passage, claim["passage"])
    unit = str(claim.get("unit") or "")
    ccy = unit if _CURRENCY.fullmatch(unit) else None
    span = str(claim.get("span") or "quarter")
    if span not in {"quarter", "half", "year", "multi_year"}:
        span = "quarter"
    return {
        "issuer_id": issuer_id,
        "metric_key": str(claim["metric"]),
        "segment_dim": str(claim.get("segment") or ""),
        "made_period_end": made,
        "made_at": stamp,
        "target_period_end": str(claim["target"]),
        "target_span": span,
        "comparator": str(claim["comparator"]),
        "low": float(claim["low"]),
        "high": None if claim.get("high") is None else float(claim["high"]),
        "unit": unit,
        "currency": ccy,
        "accounting_basis": _guidance_basis(claim.get("basis")),
        "fx_basis": str(claim.get("fx_basis") or "reported"),
        "document_id": passage.document_id,
        "passage_id": passage.passage_id,
        "speaker": passage.speaker,
        "quote": str(claim["quote"]),
        "fact_id": fact_id,
        "status": "active",
        "supersedes_id": None,
        "created_at": stamp,
    }


def _record(store: KernelStore, status: str, started: str, detail: Mapping[str, Any]) -> None:
    store.insert_one(
        "runs",
        {
            "job": "commitments",
            "started_at": started,
            "ended_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "status": status,
            "detail_json": json.dumps(detail, sort_keys=True),
        },
    )


def _slot(metric: object, target: object, span: object) -> tuple[str, str, str]:
    return str(metric), str(target)[:10], str(span)


def _earlier(store: KernelStore, issuer_id: int, made: str) -> list[dict[str, Any]]:
    """What earlier reads of the quarter admitted, newest first, as an answer states it, for
    ``admit`` to check again. Claims are append-only (owner, 2027-01-01): a model names a
    different few of them on each read, so one it leaves out this time is not withdrawn. One the
    owner rejected, or kept before ``measure`` was, does not come back."""
    keys = [k for k in store.issuer_metric_keys(issuer_id) if k.startswith(CLAIM)]
    _, rejected = facts.owner_decisions(store, issuer_id)
    found: list[tuple[int, dict[str, Any]]] = []
    for row in sorted(store.admitted_facts(issuer_id, keys), key=lambda r: -int(r["id"])):
        if row["extractor"] != EXTRACTOR:
            continue
        dims = json.loads(row["dims_json"] or "{}")
        if dims.get("made") != made:
            continue
        bounds = cast(dict[str, Any], json.loads(row["text_value"] or "{}"))
        said = {k: bounds.get(k) for k in ("comparator", "low", "high", "span", "measure")}
        said |= {
            "passage_id": row["passage_id"], "quote": row["raw_value_text"],
            "metric": str(row["metric_key"]).removeprefix(CLAIM), "unit": row["unit"],
            "target_period_end": str(row["period_end"]), "basis": row["basis"],
            "segment": dims.get("segment") or "",
            "fx_basis": dims.get("fx_basis") or "reported",
        }  # fmt: skip
        found.append((int(row["id"]), said))

    def figure(said: Mapping[str, Any]) -> tuple[object, ...]:
        slot = _slot(said["metric"], said["target_period_end"], said["span"])
        return (*slot, said["low"], said["high"])

    refused = {figure(said) for fact_id, said in found if fact_id in rejected}
    return [said for _, said in found if figure(said) not in refused]


def read(
    ticker: str,
    period_end: str,
    texts: Sequence[passages.Passage],
    keys: Mapping[str, str | None],
    writer: Writer,
    *,
    ends: Sequence[str] = (),
    year_end_month: int = 12,
    members: Collection[str] = (),
    model: str | None = None,
    template: str | None = None,
    asked: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run one commitments read and admission check with no database access."""
    prompt_text = (
        prompt(ticker, period_end, sorted(keys), texts, ends, year_end_month, template=template)
        if asked is None
        else asked
    )
    key = artifacts.input_hash([PROMPT_VERSION, ticker, period_end, prompt_text])
    head: dict[str, Any] = {"ticker": ticker, "period_end": period_end, "input_sha256": key}
    answer = writer(prompt_text)
    answered_model = artifacts.answered_by(answer, model)
    try:
        returned = parse(answer)
    except UnreadableAnswerError as error:
        return [], head | {
            "status": "parse_failed",
            "reason": str(error),
            "answer": answer[:500],
            "model": answered_model,
        }
    by_id = {p.passage_id: p for p in texts}
    supported: list[dict[str, Any]] = []
    rejected: dict[str, int] = {}
    refused: list[dict[str, Any]] = []  # kept whole, so a pattern in them can be seen
    allowed = set(keys)
    for raw in returned:
        claim, reason = admit(raw, by_id, allowed, period_end, ends=ends, members=members)
        if claim is None:
            rejected[str(reason)] = rejected.get(str(reason), 0) + 1
            refused.append({"reason": reason, "claim": raw})
        else:
            supported.append(claim | {"formula": keys[str(claim["metric"])]})
    admitted = _distinct(supported)
    if len(supported) > len(admitted):
        rejected["duplicate"] = len(supported) - len(admitted)
    detail: dict[str, Any] = head | {
        "status": "extracted",
        "returned": len(returned),
        "admitted": len(admitted),
        "rejected": rejected,
        "refused": refused,
        "model": answered_model,
    }
    if not returned:
        detail["answer"] = answer[:500]  # the proof ``was_read`` looks for
    return admitted, detail


def store(
    store_db: KernelStore,
    issuer_id: int,
    period_end: str,
    admitted: Sequence[dict[str, Any]],
    detail: Mapping[str, Any],
    *,
    texts: Sequence[passages.Passage],
    keys: Mapping[str, str | None],
    ends: Sequence[str] = (),
    members: Collection[str] = (),
    stamp: str | None = None,
) -> dict[str, Any]:
    """Persist admitted claims (carrying forward append-only earlier ones) and the run row."""
    stamp = stamp or dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")
    own = not store_db.in_transaction
    if detail.get("status") == "parse_failed":
        failed = {k: v for k, v in detail.items() if k != "status"}
        if own:
            store_db.begin()
        _record(store_db, "parse_failed", stamp, failed)
        if own:
            store_db.commit()
        return failed | {"status": "parse_failed"}
    by_id = {p.passage_id: p for p in texts}
    allowed = set(keys)
    told = {_slot(c["metric"], c["target"], c["span"]) for c in admitted}
    still: list[dict[str, Any]] = []
    for raw in _earlier(store_db, issuer_id, period_end):
        claim, _ = admit(raw, by_id, allowed, period_end, ends=ends, members=members)
        if claim and _slot(claim["metric"], claim["target"], claim["span"]) not in told:
            still.append(claim | {"formula": keys[str(claim["metric"])]})
    kept = _distinct(still)
    combined = list(admitted) + kept
    if own:
        store_db.begin()
    store_db.ensure_metrics(
        [
            {
                "key": CLAIM + m,
                "family": "kpi",  # a claim on a financial line is shared across issuers
                "label": f"guidance: {m}",
                "origin": EXTRACTOR,
            }
            for m in sorted({str(c["metric"]) for c in combined})
        ]
    )
    rows = [_row(issuer_id, period_end, c, stamp) for c in combined]
    if rows:
        fact_ids = [store_db.insert_one("facts", r) for r in rows]
        seen_guidance = {
            (
                str(g["metric_key"]),
                str(g["segment_dim"]),
                str(g["made_period_end"]),
                str(g["target_period_end"]),
                str(g["target_span"]),
                str(g["accounting_basis"]),
                str(g["fx_basis"]),
                float(g["low"]),
                None if g["high"] is None else float(g["high"]),
            )
            for g in store_db.guidance_rows(issuer_id, status="active")
        }
        g_rows: list[dict[str, Any]] = []
        for c, fid in zip(combined, fact_ids, strict=True):
            g_row = _guidance_row(issuer_id, period_end, c, stamp, fid)
            g_sig = (
                str(g_row["metric_key"]),
                str(g_row["segment_dim"]),
                str(g_row["made_period_end"]),
                str(g_row["target_period_end"]),
                str(g_row["target_span"]),
                str(g_row["accounting_basis"]),
                str(g_row["fx_basis"]),
                float(g_row["low"]),
                None if g_row["high"] is None else float(g_row["high"]),
            )
            if g_sig not in seen_guidance:
                seen_guidance.add(g_sig)
                g_rows.append(g_row)
        if g_rows:
            store_db.insert_rows("guidance", g_rows)
    saved = {k: v for k, v in detail.items() if k != "status"} | {
        "admitted": len(rows),
        "kept": len(kept),
    }
    _record(store_db, "ok", stamp, saved)
    if own:
        store_db.commit()
    return saved | {"status": "extracted"}


def extract(
    store_db: KernelStore, ticker: str, period_end: str, writer: Writer, *, model: str | None
) -> dict[str, Any]:
    """Claims made in one quarter. Idempotent on the quarter's passages and prompt version: a read
    answer is reused, an unreadable one is asked again up to ``MAX_PARSE_TRIES`` times. An ``ok``
    run that does not prove its answer was readable (``was_read``) is asked once more."""
    issuer_id = store_db.issuer_id(ticker)
    if issuer_id is None:
        return {"ticker": ticker, "period_end": period_end, "status": "unknown_issuer"}
    texts = _texts(store_db, issuer_id, period_end)
    if not texts:
        return {"ticker": ticker, "period_end": period_end, "status": "no_source"}
    keys = _material(store_db, issuer_id, thesis.DEFAULT_ROOT)
    ends, year_end_month = _calendar(store_db, issuer_id)
    asked = prompt(ticker, period_end, sorted(keys), texts, ends, year_end_month)
    key = artifacts.input_hash([PROMPT_VERSION, ticker, period_end, asked])
    head = {"ticker": ticker, "period_end": period_end, "input_sha256": key}
    runs = [
        (str(r["status"]), json.loads(r["detail_json"] or "{}"))
        for r in store_db.runs("commitments")
    ]
    tried = [
        status
        for status, detail in runs
        if detail.get("input_sha256") == key and (status != "ok" or was_read(detail))
    ]
    if "ok" in tried:
        return head | {"status": "reused"}
    if tried.count("parse_failed") >= MAX_PARSE_TRIES:
        return head | {"status": "parse_failed_unchanged"}
    members = parts(store_db, issuer_id)
    admitted, detail = read(
        ticker,
        period_end,
        texts,
        keys,
        writer,
        ends=ends,
        year_end_month=year_end_month,
        members=members,
        model=model,
        asked=asked,
    )
    return store(
        store_db,
        issuer_id,
        period_end,
        admitted,
        detail,
        texts=texts,
        keys=keys,
        ends=ends,
        members=members,
    )


def _source_rank(row: Any) -> int:
    """3 for a claim in a release's or deck's own words, 2 in a release's table, 1 from a call,
    0 for a carried legacy claim."""
    if row["extractor"] == release.EXTRACTOR:
        return 2
    if row["extractor"] != EXTRACTOR:
        return 0
    return 1 if facts.spoken(row["doc_kind"]) else 3


def _standing(found: Sequence[tuple[Claim, int]]) -> list[Claim]:
    """The standing claim per metric, target, span, basis and currency: kernel before legacy
    (0), then the newest quarter. Within a quarter what the company wrote, in prose (3) or a
    table (2), stands over its call (1) (owner, 2027-01-01): a lower one counts only where it
    names a basis or currency of its own."""

    def currency(claim: Claim) -> str | None:
        return claim.unit if claim.unit and _CURRENCY.fullmatch(claim.unit) else None

    def told(claim: Claim) -> tuple[str, ...]:
        return claim.metric_key, claim.target, claim.span, claim.made

    def own(claim: Claim, over: Claim) -> bool:
        pairs = ((claim_basis(claim), claim_basis(over)), (currency(claim), currency(over)))
        return any(mine is not None and mine != theirs for mine, theirs in pairs)

    kept: dict[tuple[str, str, str, str | None], list[Claim]] = {}
    quarter: dict[tuple[str, ...], list[tuple[Claim, int]]] = {}
    for claim, rank in found:
        quarter.setdefault(told(claim), []).append((claim, rank))
    found = [
        (claim, rank)
        for claim, rank in found
        if not rank or all(own(claim, over) for over, above in quarter[told(claim)] if above > rank)
    ]
    ordered = sorted(found, key=lambda f: (f[1] > 0, f[0].made, f[1], f[0].fact_id), reverse=True)
    for claim, _ in ordered:
        held = kept.setdefault((claim.metric_key, claim.target, claim.span, claim.basis), [])
        mine = currency(claim)
        if not held or (mine and all(currency(h) not in {None, mine} for h in held)):
            held.append(claim)

    def figure(claim: Claim) -> tuple[object, ...]:
        bound = (claim.comparator, claim.low, claim.high, claim.unit)
        return (claim.metric_key, claim.target, claim.span, *bound)

    standing = [claim for held in kept.values() for claim in held]
    based = {figure(c) for c in standing if c.basis is not None}
    return [c for c in standing if c.basis is not None or figure(c) not in based]


def _last_reads(store: KernelStore, ticker: str) -> dict[str, tuple[str, bool]]:
    """Each quarter's newest read: its time, and whether it admitted no claim. A failed or
    unreadable run is not a read."""
    found: dict[str, tuple[str, bool]] = {}
    issuer = kernel_ticker(ticker)
    for run in store.runs("commitments"):
        detail = cast(dict[str, Any], json.loads(run["detail_json"] or "{}"))
        if kernel_ticker(str(detail.get("ticker"))) != issuer:
            continue
        if run["status"] == "ok" and was_read(detail):
            found[str(detail.get("period_end"))] = (
                str(run["started_at"]),
                not detail.get("admitted"),
            )
    return found


def claims(
    store: KernelStore, ticker: str, *, target: str | None = None, every: bool = False
) -> list[Claim]:
    """The issuer's standing claims (``_standing``). ``every`` keeps the
    earlier statements of the same guidance too, for a caller that reads when each was made."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    keys = [k for k in store.issuer_metric_keys(issuer_id) if k.startswith(CLAIM)]
    periods = [target] if target else []
    if target and (
        published := facts.nearest_end(issuers.calendar(store.ticker(issuer_id)), target)
    ):
        periods.append(published)
    found = facts.get(store, ticker, keys, periods=periods or None).facts
    groups = {f.fact_id: [f.fact_id, *(a.fact_id for a in f.alternates)] for f in found}
    stored = {
        int(r["id"]): r for r in store.resolution_rows([i for g in groups.values() for i in g])
    }
    reads = _last_reads(store, ticker) if found else {}
    out: list[tuple[Claim, int]] = []

    def replaced(row: Any, made: str) -> bool:
        # A re-read quarter replaces its earlier claims: it took over those that still hold
        # (``_earlier``). A read's own claims
        # carry its time, so at an equal time only a read that found none replaces them.
        read = (str(row["captured_at"] or ""), False)
        return row["extractor"] == EXTRACTOR and made in reads and read < reads[made]

    for fact in found:
        made = str(json.loads(fact.dims or "{}").get("made", ""))
        same = [stored[i] for i in groups[fact.fact_id]]
        same = [r for r in (same[:1] if fact.override else same) if not replaced(r, made)]
        if not same:
            continue
        row = max(same, key=_source_rank)  # the first of equals: the resolver's order
        bounds = cast(dict[str, Any], json.loads(row["text_value"] or "{}"))
        claim = Claim(
            int(row["id"]),
            fact.metric_key.removeprefix(CLAIM),
            made,
            fact.period_end,
            str(bounds.get("comparator")),
            float(bounds.get("low") or 0.0),
            None if bounds.get("high") is None else float(bounds["high"]),
            row["unit"],
            row["excerpt"] or "",
            row["speaker"],
            formula=bounds.get("formula"),
            legacy=bounds.get("legacy"),
            span=str(bounds.get("span") or "quarter"),
            passage_id=row["passage_id"],
            document_id=row["document_id"],
            basis=row["basis"],
        )
        out.append((claim, _source_rank(row)))
    kept = [claim for claim, _ in out] if every else _standing(out)
    return sorted(kept, key=lambda c: (c.target, c.made, c.metric_key))


def material_claims(
    said: Sequence[Claim], keys: Collection[str], today: str
) -> tuple[list[Claim], list[Claim]]:
    """(shown, folded): claims on a material metric about a coming period or one of the last
    ``RECENT_TARGETS`` past ones, and the older or minor rest."""
    past = sorted({c.target for c in said if c.metric_key in keys and c.target <= today})
    recent = set(past[-RECENT_TARGETS:])
    shown = [c for c in said if c.metric_key in keys and (c.target > today or c.target in recent)]
    ids = {c.fact_id for c in shown}
    return shown, [c for c in said if c.fact_id not in ids]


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
    said = [(claim, claim_basis(claim)) for claim in claims(store, ticker, target=period_end)]
    based = {(c.metric_key, c.target, c.span) for c, basis in said if basis}
    for claim, basis in said:
        if basis is None and (claim.metric_key, claim.target, claim.span) in based:
            out.append(Outcome(claim, "cannot_judge", reason="guidance does not name its basis"))
            continue
        reported = _reported(store, ticker, claim, basis)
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


def _other_basis(claimed: str | None, key: str, stated: str | None) -> bool:
    """Whether a reported figure is on another basis than the claim. A ``fin:`` line is the
    statutory one unless it says otherwise; a company KPI carries its own definition."""
    held = _bases((stated or "").replace("_", "-"))
    if claimed == "non_gaap":
        return held == {"gaap"} or (not held and key.startswith("fin:"))
    return "non_gaap" in held


def _reported(
    store: KernelStore, ticker: str, claim: Claim, basis: str | None
) -> tuple[float, int] | str:
    """The reported figure a claim is judged against, or why there is none."""
    prefix = SPANS.get(claim.span, "Q")
    no_basis_match = f"no reported figure on the {basis or 'unstated'} basis"
    if claim.metric_key.startswith("calc:"):
        formula = claim.formula or _formula_id(claim.metric_key)
        spec = calc.formula(formula)
        if spec is None:
            return "no reported figure: unknown_formula"
        probe_key, probe_dims = calc.member(spec.inputs[0])
        spans = [
            f.period_type
            for f in facts.get(store, ticker, [probe_key], periods=[claim.target]).facts
            if f.dims == probe_dims and (f.period_type or "").startswith(prefix)
        ]
        if not spans:
            return f"no reported {claim.span} for the period"
        got = calc.derive(store, ticker, formula, claim.target, spans[0])
        if isinstance(got, calc.Failure):
            return f"no reported figure: {got.reason}"
        if any(_other_basis(basis, f.metric_key, f.basis) for _, f in got[1].inputs):
            return no_basis_match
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
        if _other_basis(basis, key, found[0].basis):
            return no_basis_match
        found_unit = calc.measure(found[0].unit, found[0].currency)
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
            "basis": claim_basis(o.claim),
            "quote": stating(o.claim) or None,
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


def _subject(name: str) -> frozenset[str]:
    """The words of a KPI name that say what it measures. "Revenue growth (Q4)", "Total Revenue"
    and ``revenue_yoy`` are all about revenue; "Non-GAAP Operating Income" is its own subject."""
    said = re.findall(r"[a-z0-9]+", name.lower())
    words = sweep.measure_words(" ".join(said)) | ({"other"} & set(said))  # not "Other income"
    same = " ".join(_SAME_WORDS.get(word, word) for word in words)
    return frozenset(w for w in same.split() if not _QUALIFIER.fullmatch(w))


def _material_subjects(ticker: str, keys: Collection[str]) -> set[frozenset[str]]:
    """What the material metrics measure: by their keys, by the names ``thesis_rules.json`` maps
    to them, and by the KPI names of the owner's rules, each with and without its parenthetical."""
    # a formula over other metrics (calc:ratio:a/b) is known by its rule's name, not by its key
    names = {key.rsplit(":", 1)[-1] for key in keys if not re.match(r"calc:\w+:", key)}
    for section in ("*", ticker):
        for name, mapped in thesis.rule_map().get(section, {}).items():
            key = calc.metric_key(mapped["calc"]) if "calc" in mapped else mapped.get("fact")
            if key in keys:
                names.add(name)
    owner = thesis.get(ticker, thesis.DEFAULT_ROOT)
    for rule in owner.rules.values() if owner else ():
        for leaf in rule.children or (rule,):
            names |= {leaf.kpi_name, *leaf.kpi_name.split(", ")}  # a soft rule joins its metrics
    for name in tuple(names):
        names |= {re.sub(r"\([^()]*\)", " ", name), *_SECOND_NAME.findall(name)}
    return {_subject(name) for name in names} - {frozenset[str]()}


def _for_prompt(store: KernelStore, ticker: str, outcomes: Sequence[Outcome]) -> list[Outcome]:
    """Without the claims on minor lines. A carried legacy claim can have a metric key of its
    own, so the KPI it names is matched too: by subject or by a metric's label."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None or not outcomes:
        return []
    keys = set(targets(store, issuer_id, thesis.DEFAULT_ROOT))
    subjects = _material_subjects(store.ticker(issuer_id), keys)

    def material(claim: Claim) -> bool:
        if claim.metric_key in keys:
            return True
        if claim.legacy is None:
            return False
        name = str(claim.legacy.get("kpi_name") or claim.metric_key.rsplit(":", 1)[-1])
        return _subject(name) in subjects or not keys.isdisjoint(store.metric_keys(issuer_id, name))

    return [o for o in outcomes if material(o.claim)]


def due(store: KernelStore, ticker: str, period_end: str) -> list[dict[str, Any]]:
    """The judged material claims about ``period_end``, for a readout's evidence."""
    return evidence(_for_prompt(store, ticker, judge(store, ticker, period_end)))


def standing_guidance(
    store: KernelStore,
    ticker: str,
    as_of: str | None = None,
    *,
    include_segments: bool = True,
    max_made_period: str | None = None,
) -> list[dict[str, Any]]:
    """Standing management guidance from the dedicated ``guidance`` table as of ``as_of``.

    Keeps the newest active row per ``(metric_key, segment_dim, target_period_end, target_span,
    accounting_basis, fx_basis, currency)``, preferring written releases/decks over call
    transcripts within the same ``made_period_end``. ``max_made_period`` caps ``made_period_end``
    (allowing 52/53-week same-quarter drift) *before* slot deduplication so an undated future
    release cannot evict the prior quarter's guidance.
    """
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    rows = store.guidance_rows(issuer_id, status="active", as_of=as_of)
    if not include_segments:
        rows = [r for r in rows if not str(r["segment_dim"] or "").strip()]
    if max_made_period is not None:
        cap = max_made_period[:10]
        rows = [
            r
            for r in rows
            if str(r["made_period_end"] or "")[:10] <= cap
            or facts.same_quarter(str(r["made_period_end"] or "")[:10], cap)
        ]
    ordered = sorted(
        rows,
        key=lambda r: (
            str(r["made_period_end"] or ""),
            0 if facts.spoken(r["doc_kind"]) else 1,
            int(r["id"]),
        ),
        reverse=True,
    )
    kept: dict[tuple[str, str, str, str, str, str, str | None], Any] = {}
    for row in ordered:
        slot = (
            str(row["metric_key"]),
            str(row["segment_dim"] or ""),
            str(row["target_period_end"]),
            str(row["target_span"]),
            str(row["accounting_basis"]),
            str(row["fx_basis"]),
            str(row["currency"]) if row["currency"] else None,
        )
        kept.setdefault(slot, row)
    result = [
        {
            "guidance_id": int(r["id"]),
            "fact_id": r["fact_id"],
            "cite": (
                f"[f:{r['fact_id']}]"
                if r["fact_id"] is not None and r["fact_status"] == "admitted"
                else f"[p:{r['passage_id']}]"
                if r["passage_id"] is not None
                else None
            ),
            "metric_key": str(r["metric_key"]),
            "segment_dim": str(r["segment_dim"] or ""),
            "made_period_end": str(r["made_period_end"]),
            "target_period_end": str(r["target_period_end"]),
            "target_span": str(r["target_span"]),
            "comparator": str(r["comparator"]),
            "low": float(r["low"]),
            "high": None if r["high"] is None else float(r["high"]),
            "unit": str(r["unit"] or ""),
            "currency": r["currency"],
            "accounting_basis": str(r["accounting_basis"]),
            "fx_basis": str(r["fx_basis"]),
            "speaker": r["speaker"],
            "quote": str(r["quote"]),
            "document_id": r["document_id"],
            "passage_id": r["passage_id"],
        }
        for r in kept.values()
    ]
    return sorted(
        result,
        key=lambda g: (
            g["target_period_end"],
            g["metric_key"],
            g["segment_dim"],
            g["accounting_basis"],
            g["fx_basis"],
        ),
    )


def open_claims(store: KernelStore, ticker: str, target: str) -> list[dict[str, Any]]:
    """Material claims about a coming quarter (for the pre-earnings brief): no outcome yet."""
    said = [Outcome(c, "open") for c in claims(store, ticker, target=target)]
    return [
        {k: v for k, v in row.items() if k not in {"outcome", "reported"}}
        for row in evidence(_for_prompt(store, ticker, said))
    ]
