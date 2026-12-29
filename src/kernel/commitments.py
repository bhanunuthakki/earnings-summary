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

from kernel import artifacts, calc, facts, loop, passages, sweep, thesis
from kernel.issuers import kernel_ticker
from kernel.store import KernelStore

PROMPT_VERSION = "kernel-commitments@4"
EXTRACTOR = "kernel.commitments"
CLAIM = "claim:"
COMPARATORS = ("ge", "gt", "le", "lt", "eq", "range")
SPANS = {"quarter": "Q", "year": "FY"}  # the reported period type a claim is judged against
EQ_TOLERANCE = 0.05  # legacy say_do: "deliver about X" is met within 5% of X
BEAT_MARGIN = 0.10  # legacy say_do: a beat clears the target by 10% of it
MAX_CLAIMS = 10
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
_OUTFLOW_METRICS = frozenset({"fin:capital_expenditure", "fin:common_stock_repurchased"})
_TOP_OFFICER = re.compile(r"(?i)\b(?:c[ef]o|chief (?:executive|financial))\b")
_CURRENCY = re.compile(r"[A-Z]{3}")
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
}
# A second name inside a KPI name: "(NRR)", but not "(% of gross bookings)", how it is computed.
_SECOND_NAME = re.compile(r"\(([^()%/]*)\)")
# The accounting basis of a figure. "core" and "underlying" are not here: "as our core business
# grows" says nothing about a margin.
_BASIS = r"(?:\bnon-?\s?gaap\b|\badjusted\b|\bpro[- ]?forma\b|\bgaap\b)"
_BASIS_WORD = re.compile(_BASIS, re.IGNORECASE)
_MEASURE = re.compile(r"\b(?:margins?|eps|earnings|income|profits?|loss(?:es)?)\b", re.IGNORECASE)
_TURN = r"(?:and|or|versus|vs|from|to|against|compared|than|with|while|whereas|but)\b"
_ON = rf"(?: (?!{_TURN})[a-z-]+)"  # a word that goes on about the same figure
_BASIS_AFTER = re.compile(
    rf"\s?\((?:on an? )?({_BASIS}){_ON}{{0,4}}\)"  # "31% (non-GAAP)"
    # "31% on a non-GAAP basis", "31%, on a non-GAAP basis."
    rf"|{_ON}{{0,5}}? (?:on an?|in) ({_BASIS}) (?:basis|terms)\b"
    rf"|, (?:on an?|in) ({_BASIS}) (?:basis|terms)\b(?=[),;.](?!\W*\d)|$| {_TURN})"
    # "31% non-GAAP", "14% GAAP operating margin and", not "14% non-GAAP operating margin 31%"
    rf"|(?: in)? ({_BASIS}){_ON}{{0,4}}?(?=[),;.]|$| {_TURN})",
    re.IGNORECASE,
)
# Joins two bases of one label: "GAAP and non-GAAP", "on a GAAP basis and a non-GAAP basis".
_JOIN = r"(?: basis)?,? ?(?:/|&|(?:and|or|versus|vs|as well as)\b\.?),? ?(?:on )?(?:an? )?"
_JOINED = re.compile(_JOIN, re.IGNORECASE)
_LABEL = rf"(?:{_BASIS}{_JOIN})?{_BASIS}"
# A basis that is no figure's: "GAAP profitable", "profitable on a GAAP basis", "we don't guide to
# GAAP, but", "we don't guide on a GAAP basis"; not the first half of a label, as in "we do not
# expect GAAP and non-GAAP margin".
_NO_FIGURE = re.compile(
    rf"{_LABEL} profitab(?:le\b|ility\b(?! (?:margins?|of|at|is)\b))"
    rf"|\bprofitab(?:le{_ON}{{0,4}}?|ility) (?:on|in)(?: both)?(?: an?)? {_LABEL} (?:basis|terms)\b"
    r"(?! (?:of|at|is)\b)"
    rf"|(?:n[{_LOOKALIKES[0]}]t|not)(?: [a-z]+){{1,3}}(?: guidance on an?)? {_LABEL}(?: (?:basis|terms))?"
    rf"(?=[),;.]| guidance\b|(?!{_JOIN}{_BASIS}) {_TURN})",
    re.IGNORECASE,
)
# From a basis to its figure with no measure between them: "non-GAAP of about 31%".
_STRAIGHT = re.compile(r"(?: [a-z]+){0,4}:? ?[$€£(-]*$", re.IGNORECASE)
_MEASURE_AFTER = re.compile(rf"{_ON}{{0,3}}? {_MEASURE.pattern}", re.IGNORECASE)
_TO = re.compile(r"\s*(?:-|to)\s*-?")  # joins the two ends of a range
_BETWEEN = re.compile(r"\b(?:between|from)\W*$", re.IGNORECASE)
_PAIRED = re.compile(  # joins two figures that share one name: "14% and 31%"
    r"(?:\W|\b(?:and|or|versus|vs|about|approximately|around|roughly)\b)*", re.IGNORECASE
)
_RESPECTIVELY = re.compile(r",? respectively\b", re.IGNORECASE)
_AND = re.compile(r"\band\b", re.IGNORECASE)
# What follows the second of two figures that has no name of its own: "$50 million and 31% for the
# year", not "31% and $4 billion of cash" or "31% and 35% growth".
_UNNAMED = re.compile(
    rf"[),;.]|$| {_TURN}| (?:for|at|as|by|during|this|next|excluding|including)\b"
    r"| in (?:the|our|fiscal|fy\s?\d+|q[1-4]|h[12]|20\d\d)\b",
    re.IGNORECASE,
)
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
    """Reading order: management's call turns, then release prose, then the operator's and
    analysts' turns and the tables of figures."""
    if passage.speaker_role in {"analyst", "operator"} or passage.kind == "table":
        return 2
    if passage.kind == "transcript_turn" or passage.speaker:
        return 0
    words = passage.text.split()
    return 2 if sum(any(c.isdigit() for c in w) for w in words) > 0.3 * len(words) else 1


def _texts(store: KernelStore, issuer_id: int, period_end: str) -> list[passages.Passage]:
    """The quarter's passages in reading order, cut at ``MAX_PASSAGE_CHARS``."""
    found: list[passages.Passage] = []
    for doc in store.period_documents(issuer_id, period_end):
        if doc["kind"] in loop.SOURCE_KINDS:
            found += passages.document(store, int(doc["id"]))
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


def prompt(
    ticker: str, period_end: str, keys: Sequence[str], texts: Sequence[passages.Passage]
) -> str:
    shown = [{"passage_id": p.passage_id, "speaker": p.speaker, "text": p.text} for p in texts]
    return (
        f"List the forward-looking numeric guidance and commitments {ticker}'s management gave "
        f"in the quarter ended {period_end}: revenue or growth ranges, margin targets, unit or "
        "user goals, capital return amounts. Skip anything without a number, anything about a "
        "quarter already reported, and analysts' words. Return only a JSON array ([] when there "
        f"is none), at most {MAX_CLAIMS} items, the most material first, each: "
        '{"passage_id": int, "quote": exact words copied from that passage containing every '
        'number, "metric": one key from the list, "comparator": one of ge gt le lt eq range, '
        '"low": number, "high": number or null (range only), "unit": "percent" or a currency '
        'code or "count", "span": "quarter" or "year" (a full fiscal-year figure or growth), '
        '"target_period_end": YYYY-MM-DD of the quarter or fiscal-year end it is about, '
        '"basis": "gaap" or "non_gaap" when that passage says which one this figure is on '
        "(adjusted, or before a charge or stock compensation, is non_gaap), else null}. "
        "Write money in units (1.3 billion = 1300000000) and percents as 12.5. "
        "A metric that fits no key is left out.\n\n"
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


def _source_words(quote: str, text: str) -> str | None:
    """The words of ``text`` that ``quote`` copies, exactly as the source prints them; typographic
    quotes, dashes and any run of white space match their plain form."""
    if quote in text:
        return quote

    def either(char: str) -> str:
        return next((f"[{re.escape(c)}]" for c in _LOOKALIKES if char in c), re.escape(char))

    words = ("".join(either(c) for c in word) for word in quote.split())
    found = re.search(r"\s+".join(words), text)
    return found.group(0) if found else None


def _in_quote(value: float, quote: str) -> bool:
    for sentence in artifacts.sentences(quote) or [quote]:
        for figure in artifacts.figures(sentence):
            if abs(figure.value - abs(value)) <= figure.tolerance + 1e-9:
                return True
    return False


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


def _one_basis(words: Collection[str]) -> str | None:
    """The basis all of ``words`` name; None for none or for both."""
    said = {"gaap" if word.lower() == "gaap" else "non_gaap" for word in words}
    return said.pop() if len(said) == 1 else None


def _plain(text: str) -> str:
    """``text`` on one line, with one kind of dash."""
    return re.sub(f"[{_LOOKALIKES[2]}]", "-", " ".join(text.split()))


def _placed_figures(quote: str) -> list[tuple[int, int, list[artifacts.Figure]]]:
    """Where each figure of a quote starts and ends; a range is one place with two figures."""
    out: list[tuple[int, int, list[artifacts.Figure]]] = []
    for figure, start, end in artifacts._placed(quote):  # pyright: ignore[reportPrivateUsage]
        if out:
            first, last, held = out[-1]
            link = quote[last:start]
            between = link.strip().lower() == "and" and _BETWEEN.search(quote, 0, first)
            if len(held) == 1 and (_TO.fullmatch(link) or between):
                out[-1] = first, end, [*held, figure]
                continue
        out.append((start, end, [figure]))
    return out


def _off(figure: artifacts.Figure, value: float) -> float | None:
    """How far a printed figure is from ``value``; None when it does not state it. A figure can
    leave out its scale ("in millions"), and a claim can hold more decimals than its quote."""
    apart = min(abs(figure.value * scale - abs(value)) for scale in (1, 1e3, 1e6, 1e9))
    return apart if apart <= max(5e-4 * abs(value), figure.tolerance) + 1e-9 else None


def _basis(quote: str, value: float) -> str | None:
    """Whether a quote states ``value`` as a ``gaap`` figure or a ``non_gaap`` one; None when it
    does not say. The words right after the figure decide first ("31% (non-GAAP)"), else the last
    basis named before it. The search goes back over earlier figures only until some words name a
    measure or a basis: "operating margin of 30%, and GAAP shares of 1.04 billion" names no basis
    for the 30%. A basis that is no figure's ("GAAP profitable") does not count."""
    quote = _NO_FIGURE.sub("", _plain(quote))
    placed = _placed_figures(quote)
    offs = [[off for f in held if (off := _off(f, value)) is not None] for *_, held in placed]
    if not any(offs):
        return _one_basis(_BASIS_WORD.findall(quote))
    after = [_BASIS_AFTER.match(quote, end) for _, end, _ in placed]
    # The words before each figure, less those that belong to the figure before them.
    starts = [0, *(m.end() if m else p[1] for m, p in zip(after, placed, strict=True))]
    leads = [quote[start : p[0]] for start, p in zip(starts, placed, strict=False)]

    def paired(n: int) -> bool:
        """Whether figure ``n`` and the next one share the words before them."""
        return n + 1 < len(placed) and bool(
            _PAIRED.fullmatch(quote, placed[n][1], placed[n + 1][0])
        )

    def read(n: int) -> str | None:
        if own := after[n]:
            return _one_basis([word for word in own.groups() if word])
        at = n
        while not (said := list(_BASIS_WORD.finditer(leads[at]))):
            named = _MEASURE.search(leads[at])
            if at == 0 or named or (at == n and _MEASURE_AFTER.match(quote, placed[n][1])):
                return None
            at -= 1
        basis = _one_basis([m[0] for m in said])
        if basis is not None:
            return basis
        lead, (before, last) = leads[at], said[-2:]
        between = lead[before.end() : last.start()]
        joined = _JOINED.fullmatch(between)
        first, named = _MEASURE.search(between), _MEASURE.search(lead, last.end())
        again = first and named and first[0].lower() == named[0].lower()
        if n - at < 2 and paired(at):
            end = placed[at + 1][1]
            # "GAAP operating income and non-GAAP operating margin of $50 million and 31%"
            two = first and named and _UNNAMED.match(quote, end) and not paired(at + 1)
            # "GAAP and non-GAAP operating margin of 14% and 31%", or the same with the measure
            # said twice: each figure has the basis in its place. Two names need an "and" between
            # the figures: "31% versus 29% in the prior year" is one measure at two times.
            linked = _AND.search(quote[placed[at][1] : placed[at + 1][0]])
            if joined or (linked and (again or two)) or _RESPECTIVELY.match(quote, end):
                return _one_basis([(before, last)[n - at][0]])
        if joined:
            return _one_basis([before[0], last[0]])
        # "From GAAP operating margin to non-GAAP operating margin of 31%": the last one.
        return _one_basis([last[0]]) if named or _STRAIGHT.match(lead, last.end()) else None

    nearest = min(min(off) for off in offs if off)
    found = {read(n) for n, off in enumerate(offs) if off and min(off) == nearest} - {None}
    return found.pop() if len(found) == 1 else None


def _bounds_basis(text: str, low: float, high: float | None) -> str | None:
    """The basis a text gives a claim's figure, or the top of its range."""
    said = _basis(text, low)
    return _basis(text, high) if said is None and high is not None else said


def _admitted_basis(
    said: object, quote: str, text: str, low: float, high: float | None
) -> str | None:
    """The basis the model read, when its passage bears it out: by the words about the figure, in
    the quote or in its whole sentences, else by a statement with no figure of its own ("All our
    guidance is non-GAAP."). None when nothing there names it, or something names the other."""
    named = re.sub(r"[\s_-]+", "_", str(said or "").strip().lower())
    if named not in {"gaap", "non_gaap"}:
        return None
    first = text.find(quote)
    around: list[str] = []
    rest: list[str] = []
    at = 0
    for sentence in artifacts.sentences(text):
        at = text.index(sentence, at)
        apart = at + len(sentence) <= first or at >= first + len(quote)
        (rest if apart else around).append(sentence)
        at += len(sentence)
    read = _bounds_basis(quote, low, high) or _bounds_basis(" ".join(around), low, high)
    if read is None:
        general = (_plain(s) for s in rest if next(artifacts.figures(s), None) is None)
        read = _one_basis(_BASIS_WORD.findall(_NO_FIGURE.sub("", " ".join(general))))
    return named if read == named else None


def claim_basis(claim: Claim) -> str | None:
    """The accounting basis of a claim's figure, ``gaap`` or ``non_gaap``: the one stored with the
    fact, else the one its quote gives that figure; None when neither says."""
    stored = _one_basis(_BASIS_WORD.findall((claim.basis or "").replace("_", "-")))
    if stored is not None:
        return stored
    return _bounds_basis(stating(claim), claim.low, claim.high)  # not a whole carried call section


def admit(
    raw: Mapping[str, Any],
    texts: Mapping[int, passages.Passage],
    keys: set[str],
    period_end: str,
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
        "basis": _admitted_basis(raw.get("basis"), quote, passage.text, low, high),
        "passage": passage,
    }
    return claim, None


def _distinct(admitted: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One claim per metric, target and span: the CEO's or CFO's words before another speaker's,
    then a range before a point before a bound, then the first given."""

    def strength(claim: Mapping[str, Any]) -> tuple[bool, bool, bool]:
        passage = cast(passages.Passage, claim["passage"])
        named = f"{passage.speaker or ''} {passage.speaker_title or ''}"
        return (
            bool(_TOP_OFFICER.search(named)),
            claim["high"] is not None,
            claim["comparator"] == "eq",
        )

    best: dict[tuple[str, str, str], dict[str, Any]] = {}
    for claim in admitted:
        key = (str(claim["metric"]), str(claim["target"]), str(claim["span"]))
        if key not in best or strength(claim) > strength(best[key]):
            best[key] = claim
    return list(best.values())


def _row(issuer_id: int, made: str, claim: Mapping[str, Any], stamp: str) -> dict[str, Any]:
    passage = cast(passages.Passage, claim["passage"])
    bounds = {
        "comparator": claim["comparator"],
        "low": claim["low"],
        "high": claim["high"],
        "span": claim["span"],
        "formula": claim["formula"],
    }
    return {
        "issuer_id": issuer_id,
        "metric_key": CLAIM + str(claim["metric"]),
        "period_end": claim["target"],
        "dims_json": json.dumps({"made": made, "span": claim["span"]}),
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


def extract(
    store: KernelStore, ticker: str, period_end: str, writer: Writer, *, model: str | None
) -> dict[str, Any]:
    """Claims made in one quarter. Idempotent on the quarter's passages and prompt version: a read
    answer is reused, an unreadable one is asked again up to ``MAX_PARSE_TRIES`` times. An ``ok``
    run that does not prove its answer was readable (``was_read``) is asked once more."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return {"ticker": ticker, "period_end": period_end, "status": "unknown_issuer"}
    texts = _texts(store, issuer_id, period_end)
    if not texts:
        return {"ticker": ticker, "period_end": period_end, "status": "no_source"}
    keys = _material(store, issuer_id, thesis.DEFAULT_ROOT)
    asked = prompt(ticker, period_end, sorted(keys), texts)
    key = artifacts.input_hash([PROMPT_VERSION, ticker, period_end, asked])
    head = {"ticker": ticker, "period_end": period_end, "input_sha256": key}
    runs = [
        (str(r["status"]), json.loads(r["detail_json"] or "{}")) for r in store.runs("commitments")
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
    answer = writer(asked)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    try:
        returned = parse(answer)
    except UnreadableAnswerError as error:
        failed = head | {"reason": str(error), "answer": answer[:500], "model": model}
        if own:
            store.begin()
        _record(store, "parse_failed", stamp, failed)
        if own:
            store.commit()
        return failed | {"status": "parse_failed"}
    by_id = {p.passage_id: p for p in texts}
    supported: list[dict[str, Any]] = []
    rejected: dict[str, int] = {}
    for raw in returned:
        claim, reason = admit(raw, by_id, set(keys), period_end)
        if claim is None:
            rejected[str(reason)] = rejected.get(str(reason), 0) + 1
        else:
            supported.append(claim | {"formula": keys[str(claim["metric"])]})
    distinct = _distinct(supported)
    admitted = distinct[:MAX_CLAIMS]
    if len(supported) > len(distinct):
        rejected["duplicate"] = len(supported) - len(distinct)
    if len(distinct) > len(admitted):
        rejected["over_cap"] = len(distinct) - len(admitted)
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
    if not returned:
        detail["answer"] = answer[:500]  # the proof ``was_read`` looks for
    _record(store, "ok", stamp, detail)
    if own:
        store.commit()
    return detail | {"status": "extracted"}


def _standing(found: Sequence[tuple[Claim, bool]]) -> list[Claim]:
    """The one claim that stands per metric, target and span: the kernel's own extraction (the
    flag) before a carried legacy claim, then the latest quarter that made it. A figure in
    another currency is another statement, so it stays."""

    def currency(claim: Claim) -> str | None:
        return claim.unit if claim.unit and _CURRENCY.fullmatch(claim.unit) else None

    kept: dict[tuple[str, str, str], list[Claim]] = {}
    ordered = sorted(found, key=lambda f: (f[1], f[0].made, f[0].fact_id), reverse=True)
    for claim, _ in ordered:
        held = kept.setdefault((claim.metric_key, claim.target, claim.span), [])
        mine = currency(claim)
        if not held or (mine and all(currency(h) not in {None, mine} for h in held)):
            held.append(claim)
    return [claim for held in kept.values() for claim in held]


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
    """The issuer's claims, one per metric, target and span (``_standing``). ``every`` keeps the
    earlier statements of the same guidance too, for a caller that reads when each was made."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return []
    keys = [k for k in store.issuer_metric_keys(issuer_id) if k.startswith(CLAIM)]
    found = facts.get(store, ticker, keys, periods=[target] if target else None).facts
    stored = {int(row["id"]): row for row in store.facts_by_id([f.fact_id for f in found])}
    reads = _last_reads(store, ticker) if found else {}
    out: list[tuple[Claim, bool]] = []
    for fact in found:
        made = str(json.loads(fact.dims or "{}").get("made", ""))
        # A re-read quarter replaces its earlier claims, whatever it found. A read's own claims
        # carry its time, so at an equal time only a read that found none replaces them.
        read = (str(fact.captured_at or ""), False)
        if fact.extractor == EXTRACTOR and made in reads and read < reads[made]:
            continue
        bounds = cast(dict[str, Any], json.loads(fact.text_value or "{}"))
        row = stored[fact.fact_id]
        claim = Claim(
            fact.fact_id,
            fact.metric_key.removeprefix(CLAIM),
            made,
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
            passage_id=row["passage_id"],
            document_id=row["document_id"],
            basis=row["basis"],
        )
        out.append((claim, fact.extractor == EXTRACTOR))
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


def open_claims(store: KernelStore, ticker: str, target: str) -> list[dict[str, Any]]:
    """Material claims about a coming quarter (for the pre-earnings brief): no outcome yet."""
    said = [Outcome(c, "open") for c in claims(store, ticker, target=target)]
    return [
        {k: v for k, v in row.items() if k not in {"outcome", "reported"}}
        for row in evidence(_for_prompt(store, ticker, said))
    ]
