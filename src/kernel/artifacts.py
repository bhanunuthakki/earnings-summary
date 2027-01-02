"""``artifact.save``: the verification gate every generated artifact passes through.

Rules (spec P2, with one tightening):

- Every financial figure in the body sits in a sentence that carries a cite token: ``[f:<fact id>]``
  for an admitted fact (derived facts included), ``[p:<passage id>]`` for source text, or
  ``[t:<rule id>]`` for a threshold in the owner's thesis file, or ``[s:<series id>]`` for a
  dated market or model observation (a price, a consensus estimate, a valuation multiple, a
  DCF value), which is never a company-reported fact. Non-financial prose digits (years, dates,
  quarters, form numbers, standards, ordinals, process nodes, tickers, plain counts) are ignored.
- The number must match a cited object. A fact matches when its value equals the number
  at the number's shown precision (``64.6 billion`` covers 64.55-64.65 billion). A
  passage matches when the same number appears in its text. In a statement printed as text,
  the nearest scale heading before a bare number ("(in millions)", "($ billions)") scales it.
- Tightening: an ``Inference:`` label marks a claim as the analyst's, but a number inside
  it still needs a citation. Every figure comes from ``facts.get`` or ``calc.*``.
- A ``[p:]`` cite of a release table matches a cell, not the table text. When the number
  sits in more than one row, the sentence must name the row label
  (``table_cell_ambiguous`` otherwise). An amount printed inside a row label is source text
  too, and the digits of a row label quoted in full are part of its name.
- A sentence that cites ``[t:<rule>]`` and states a verdict must state the one ``thesis.check``
  stored for that rule and quarter: ``met``, ``on watch``, ``broken`` or ``cannot be judged``
  (``verdict_mismatch``). Each cited rule has its verdict stated at least once
  (``verdict_not_stated``); other sentences may cite the threshold alone, and a conditional
  sentence ("would", "if") claims no verdict.
- The body states the code's case verdict with ``[t:case]``: ``intact``, ``pressured`` or
  ``broken`` (``case_verdict_missing``). When the holding has soft rules the kernel has not
  ported, that sentence says they were not judged (``case_unported_not_stated``).
  When the rule was also judged excluding disclosed one-time items (``[t:<rule>@ex_items]``),
  a body that cites the rule must state that verdict too (``ex_items_verdict_missing``).
- An ``[s:]`` cite of a DCF run also supports the assumptions the run used and its fair values,
  each in its own kind: a rate as a percent, a multiple as ``14.0x``, money as money. Each figure
  is held against every cite of its sentence, so the model's 12% may stand beside a consensus of
  15%. The gate checks the value, never the wording: the skills teach the writer to say whose a
  figure is, and the owner's bar judges it.
- The analyst's own estimate, which matches no source, has ``[e:<kind>@<period>]`` straight after
  the figure: ``9.0% [e:scenario@FY2028]``. The kind is ``estimate`` or ``scenario``, and the
  writer declares the period: the gate never reads it, or a tense, from the prose. One token after
  a range written with a dash (``9.0%-10.5%``) marks both ends. A figure without the token needs
  its source like any other, in a ``Scenario:`` sentence too. A marked figure is admitted only when:

  - its token declares a period (``estimate_period_missing``) in a form the gate knows
    (``estimate_period_invalid``): ``FY2028``, ``2028``, ``Q4-2026`` or ``H1-2027``, read in the
    issuer's fiscal calendar, or a forecast horizon, ``Y1`` to ``Y10`` or ``terminal``;
  - a dated period ends after the last reported quarter, never judged against today
    (``estimate_of_ended_period``);
  - it sits under a forward heading (``## Forward scenarios``, ``## Forecast``, ``## Valuation
    drivers``) or in a sentence that opens with ``Estimate:`` or ``Scenario:``
    (``estimate_outside_forward_lane``);
  - its sentence or line cites a source on file, the baseline (``estimate_without_baseline``);
  - the caller keeps the citation list, which records each one (``lane: analyst_estimate``).
    ``save`` does; ``check`` alone refuses them (``estimate_not_recorded``) unless its caller
    names the last reported quarter (``reported``).

  A token with no figure straight before it is refused (``estimate_marks_no_figure``): it would
  show the reader an estimate where there is none.

- A writer may leave a figure to the code: ``{f:<fact id>}`` becomes the stored value with its
  sign, currency, scale and cite (``render_facts``: ``$64.6 billion [f:12]``). A token of no fact
  with a value (``unknown_fact``), of a fact not admitted (``unadmitted_fact``) or of another issuer
  stays as written and is refused.
- A figure is in the currency written straight against it: its sign (``$38 billion``), a code
  before it (``TWD 989.9 billion``) or a code after it (``50.9% (USD)``). When its cited fact is in
  another one it is refused (``currency_basis_mismatch``), also when the number is right: growth in
  the reporting currency and in US dollars are two figures. ``¥`` is right on yen and yuan. Any other
  mention of a currency is not read, and the text is never changed.
- A text about one issuer (``issuer_id``, which ``save`` always gives) cites no fact of another
  (``issuer_mismatch``). Peers are compared on ``[s:]`` rows.

Only financial figures require support: numbers with a currency sign or ISO currency code
(``$64.6 billion``, ``TWD 920 billion``, ``100 EUR``), a financial unit or scale (``%``, ``pp``,
``bps``, ``x``, ``thousand/million/billion/trillion/k/m/b``), parenthesized percents (``(5.2)%``),
range partners of financial figures (``$135-145 billion``, ``6-8%``), or figures marked with
``[e:...]``. Non-financial prose digits (years, dates, quarters, form numbers, accounting standards,
ordinals, process nodes, tickers, counts) are ignored without blocklist regexes.
A refused save returns every failure, so the writer can fix them all in one revision.
Saving is idempotent on ``input_sha256``: unchanged inputs return the existing artifact, whatever
the new body says. A caller that keeps another version of the same evidence puts what differs (the
body, or a forced run's time) in the hash.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import math
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from kernel import calc, dcf, facts
from kernel.store import KernelStore
from kernel.thesis import CASE, EX_ITEMS_BASIS, UNPORTED_NOTE, Rule, Thesis

GATE_VERSION = "gate-v24"  # v24: scale-relative IEEE-754 epsilon in _matches() and stated_in() so exact half-way billion rounding (e.g. 8.54B vs 8,545M) is never rejected by ULP noise; v23: inverted uncited-number rule — only financial figures (currency, %, pp, bps, x, scale, [e:]) require gate verification, deleting prose-digit blocklist regexes; v22: the name of a concentration measure (top-1 weight) is not a figure; v21: named facility, generation and tier ordinals (Fab 2, Gen 4, Tier 1) are not figures; v20: parenthesized negative percents, prose dates, hyphenated scales, percentile series metadata, split scale headings, negative estimate ranges, tightened prose/absence checks; v19: currency-qualified/bare scale headings and Kpcs, split-chunk scale carry-over, process-node/wafer specs (2-nanometer, 12-inch) are not figures; v18: {f:<id>} tokens written out by code; only a currency straight against a figure is read, and no label is corrected; v17: a text about one issuer cites no fact of another; v16: a figure's currency label is held against its fact's currency; a DCF run's implied growth; v15: a DCF run's own assumptions, estimates marked [e:<kind>@<period>], forecast years (Year-10); v14: numeric Asian exchange tickers (7974.T, 2330.TW) are not figures; v13: short period labels (Q3-26, Sep-24) and trial phases are not figures; v12: scale headings in statement text, usd_m and usd_b series, amounts and marks in row labels, HTML codes; v11: a 52/53-week filer's verdicts are read at its own quarter end; v10: a look-back window is not a figure; v9: a series key's date digits support no figure; v8: a currency code glued to a number (TWD920) is read; v7: [s:] series cites, ISO dates; v6: accounting-standard names (IAS 34) are not figures; v5: a number in a cited fact's metric name; v4: [t:] verdicts stated once, both one-time bases; v3: table rows
ISSUER_MISMATCH = "issuer_mismatch"
_CITE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")
_ESTIMATE = re.compile(r"\[e:([^\]]*)\]")  # names no source: the figure before it is an estimate
ESTIMATE_KINDS = ("estimate", "scenario")
_SCALE = {
    "cent": 0.01,
    "cents": 0.01,
    "\u00a2": 0.01,
    "thousand": 1e3,
    "k": 1e3,
    "million": 1e6,
    "mn": 1e6,
    "m": 1e6,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "trillion": 1e12,
    "tn": 1e12,
}
_SIGNS = "$€£¥"  # each makes the number after it an amount of money
_ISO_CURRENCIES = (
    "USD|EUR|GBP|JPY|CNY|RMB|TWD|NTD|DKK|SEK|NOK|CHF|CAD|AUD|HKD|SGD|INR|KRW|BRL|MXN|ARS"
    "|COP|CLP|ZAR"
)
# Multi-letter units and symbols allow an optional space; single-letter scale/multiple markers
# (x, k, m, b) attach directly to digits so spaced acronyms ("Q3-26 M&A", "2026 K-12") stay prose.
_WORD_UNIT = (
    r"%|¢|(?:percent|pct|percentage points?|bps?|basis points?|cents?|"
    r"thousand|million|billion|trillion|mn|bn|tn)(?![\w])|pp(?![\w&])"
)
_ATTACHED_UNIT = r"(?:x(?![\w])|[kmb](?![\w&]))"
# Non-financial tokens carrying an attached scale letter (M/B): multi-month labels ("3M", "6M",
# "9M", "12M" without a currency sign/code) and lettered names ("Fab 18B", "Item 1B", "Phase 2b").
_NON_FINANCIAL_TOKEN = re.compile(
    rf"(?<![{_SIGNS}\w])(?<!(?:{_ISO_CURRENCIES})\s)(?:3|6|9|12)M\b"
    r"|\b(?i:Fab|Item|Phase|Part|Note|Section)[-\u2011\s]+\d+[A-Za-z]\b"
)
# Unambiguous non-financial source tokens blanked ONLY when reading cited source passages
# (financial_only=False) so dates, forms, standards, periods, tickers, and ordinals never act as
# hallucination wildcards in stated_in() or _headed_figures().
_SOURCE_NON_FIGURES = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b"
    r"|\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+"
    r"(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?,?\s+(?:19|20)\d{2}\b"
    r"|\b\d{1,2}-(?:K|Q|F)\b"
    r"|\b(?:IAS|IFRS|ASC|SFAS|FAS|Topic)\s+\d+\b"
    r"|\b(?:Q[1-4]|[1-4]Q|H[12]|[12]H|FY|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)"
    r"[-\u2011\u2013'\u2019]\d{2}\b"
    rf"|(?<![\w{_SIGNS}.,])\d{{4,6}}\.(?:HK|TW|TWO|T|KS|KQ|SS|SZ)\b"
    rf"|(?<![\w{_SIGNS}.,])\d+(?:\.\d+)?(?:[-\u2011\s](?:nanomet(?:er|re)s?|nm|angstroms?)|"
    r"[-\u2011]inch(?:es)?)\b"
    r"|\b(?:Fab|Gen|Tier|Phase|Year)[-\u2011\s]+\d+(?![.,]\d|\s?(?:%|"
    r"(?:percent|pct|pp|bps?|x|thousand|million|billion|trillion|mn|bn|tn)\b))\b"
    r"|\b(?:over|past|last|prior|within)\s+(?:the\s+)?(?:(?:last|past|prior)\s+)?\d+\s+"
    r"(?:days?|weeks?|months?)\b",
    re.IGNORECASE,
)
_NUMBER = re.compile(
    rf"(?<![\w.:\[])(?P<currency>[{_SIGNS}])?"
    r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<dec>\d+))?"
    rf"(?:(?P<attached_unit>{_ATTACHED_UNIT})|\s?(?P<unit>{_WORD_UNIT})"
    r"|-(?P<hyphen_unit>thousand|million|billion|trillion))?(?![\w])",
    re.IGNORECASE,
)
_RANGE_JOIN = re.compile(r"^\s*(?:\u2013|\u2014|-|to)\s*[-\u2212]?\s*$")
_TIGHT_RANGE_JOIN = re.compile(r"^\s*(?:\u2013|-|to)\s*[-\u2212]?\s*$")
_PRE_NON_RANGE = re.compile(
    r"(?:\b(?:Year|FY|Q[1-4]|[1-4]Q|H[12]|[12]H|Fab|Tier|Gen|phase|"
    r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"[-\u2011\u2013'\u2019\s]+)$",
    re.IGNORECASE,
)
# "TWD920 billion" (TSM's transcripts): an ISO code glued to the number is a currency.
_GLUED_CURRENCY = re.compile(rf"\b({_ISO_CURRENCIES})(?=\d)")
_LABEL_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_CURRENCY_MARK = rf"(?:(?:(?-i:U\.?S\.?|[A-Z]{{1,3}})\s?)?[{_SIGNS}]\s?|(?-i:{_ISO_CURRENCIES})\s+)"
_HEADING_SCALE = {
    "thousand": 1e3,
    "thousands": 1e3,
    "million": 1e6,
    "millions": 1e6,
    "billion": 1e9,
    "billions": 1e9,
    "kpcs": 1e3,
}
_CURRENCY_SYMBOL_MARK = rf"(?:(?:(?-i:U\.?S\.?|[A-Z]{{1,3}})\s?)?[{_SIGNS}])"
_SCALE_OF_CURRENCY = (
    rf"(?:{_CURRENCY_SYMBOL_MARK}"
    rf"|(?-i:{_ISO_CURRENCIES})\b"
    rf"|(?:[A-Za-z.]+\s+){{0,2}}"
    rf"(?:dollars?|euros?|pounds?(?:\s+sterling)?|yen|yuan|renminbi|kron(?:a|e|er|or|ur)|francs?|"
    rf"reais|real|pesos?|rupees?|won|ringgit|baht|rand|shekels?|zloty(?:s|ch)?|lira|riyals?|"
    rf"dirhams?)\b)"
)
_BARE_SCALE_TAIL = (
    rf"(?:\s*(?:[,;]|\b(?:unless|except)\b)[^()]{{0,80}}"
    rf"|\s+(?:of\s+)?{_SCALE_OF_CURRENCY}[^()]{{0,80}}|\s*)"
)
# "(in millions, except per share data)", "(In NT$ billions)", "(US$ millions, except ...)",
# "(MILLIONS)", "(DKK million)", "(Unit:NT$ million)", "(Kpcs, ...)", "amounts in thousands":
# the scale of the bare numbers after it, up to the next one (one release passage can hold both
# kinds of table). Never matches a parenthetical figure like "($35.5 million)" or a prose
# parenthetical like "(millions of users)" / "(thousands of customers)".
_SCALE_HEADING = re.compile(
    rf"\((?:[^()\n]{{0,60}}\b)?in\s+(?:{_CURRENCY_MARK})?(?P<s1>thousands?|millions?|billions?|kpcs)\b"
    rf"(?!\s+of\s+(?!{_SCALE_OF_CURRENCY}))(?P<t1>[^()]{{0,80}})\)"
    rf"|\(\s*(?:unit\s*:\s*)?(?:{_CURRENCY_MARK}(?:in\s+)?(?P<s2a>thousands?|millions?|billions?|kpcs)\b(?P<t2a>[^()]{{0,80}})"
    rf"|(?P<s2b>kpcs)\b(?P<t2b>[^()]{{0,80}})"
    rf"|(?P<s2c>thousands?|millions?|billions?)\b(?P<t2c>{_BARE_SCALE_TAIL}))\)"
    rf"|\b(?:amounts?|figures?|dollars)\s+(?:are\s+)?in\s+(?:{_CURRENCY_MARK})?(?P<s3>thousands?|millions?|billions?)\b"
    rf"(?!\s+of\s+(?!{_SCALE_OF_CURRENCY}))",
    re.IGNORECASE,
)
_SERIES_SCALE = {"usd_m": 1e6, "usd_b": 1e9}  # DCF parts are stored in millions or billions
_DIGIT = re.compile(r"\d")
_SENTENCE = re.compile(r"(?<!^\d\.)(?<!\n\d\.)(?<=[.!?])\s+(?=[A-Z(*\"\u201c])|\n+")


@dataclass(frozen=True)
class Figure:
    text: str
    value: float
    tolerance: float
    scale: float
    percent_like: bool


class Written(str):
    """A writer's text with the model that answered, which can be a fallback for the one asked."""

    model: str | None

    def __new__(cls, text: str, model: str | None) -> Written:
        made = super().__new__(cls, text)
        made.model = model
        return made


def answered_by(text: str, asked: str | None) -> str | None:
    """The model that wrote ``text``; ``asked`` when its writer did not say."""
    return text.model if isinstance(text, Written) else asked


@dataclass(frozen=True)
class GateFailure:
    figure: str
    sentence: str
    reason: str
    detail: str = ""  # what the source says instead: "[f:12] is TWD, not USD"


@dataclass
class SaveResult:
    saved: bool
    artifact_id: int | None = None
    reused: bool = False
    failures: list[GateFailure] = field(default_factory=list[GateFailure])
    citations: list[dict[str, object]] = field(default_factory=list[dict[str, object]])


def _match_unit(match: re.Match[str]) -> str | None:
    return match.group("attached_unit") or match.group("unit") or match.group("hyphen_unit")


def _figure(match: re.Match[str], unit_override: str | None = None) -> Figure:
    digits = match.group("int").replace(",", "")
    decimals = match.group("dec") or ""
    unit = (unit_override or _match_unit(match) or "").lower()
    scale = _SCALE.get(unit, 1.0)
    value = float(f"{digits}.{decimals}" if decimals else digits)
    tolerance = 0.5 * 10 ** (-len(decimals))
    return Figure(
        text=match.group(0).strip(),
        value=value * scale,
        tolerance=tolerance * scale,
        scale=scale,
        percent_like=unit
        in {
            "%",
            "percent",
            "pct",
            "pp",
            "percentage point",
            "percentage points",
            "bp",
            "bps",
            "basis point",
            "basis points",
        },
    )


def _is_bare_year(match: re.Match[str]) -> bool:
    return (
        not match.group("currency")
        and not _match_unit(match)
        and not match.group("dec")
        and len(match.group("int")) == 4
        and match.group("int")[:2] in {"19", "20"}
    )


def _has_currency(match: re.Match[str], sentence: str, bare_year: bool) -> bool:
    if match.group("currency"):
        return True
    start, end = match.start(), match.end()
    if start > 0 and sentence[start - 1] in _SIGNS:
        return True  # prefixed currency signs: HK$100, A$50, S$80, MX$20, US$38
    if _CODE_BEFORE.search(sentence, 0, start) or _CODE_BEFORE_SIGN.search(sentence, 0, start):
        return True
    return not bare_year and bool(
        _CODE_AFTER.match(sentence, end)
        or (sentence[end : end + 1] == ")" and _CODE_AFTER.match(sentence, end + 1))
    )


def _placed(sentence: str, *, financial_only: bool = True) -> list[tuple[Figure, int, int]]:
    """Each figure that needs support, and its span in ``sentence``.

    When ``financial_only=True`` (the default for prose verification), uses the inverted allowlist
    rule: only numbers carrying a currency sign or ISO code, a financial unit/scale (``%``, ``pp``,
    ``bps``, ``x``, ``thousand/million/billion/trillion/k/m/b``), a parenthesized percent
    ``(5.2)%``, a ``[e:...]`` estimate mark, or paired in a range with a financial figure are
    returned. When ``financial_only=False`` (reading cited source passages/tables), bare non-year
    numbers are also returned (after blanking unambiguous dates/forms/standards/periods/tickers)
    so scale-headed table values match financial figures in prose.
    """
    text = sentence
    blanks = (
        (_ESTIMATE, _CITE, _NON_FINANCIAL_TOKEN)
        if financial_only
        else (_ESTIMATE, _CITE, _NON_FINANCIAL_TOKEN, _SOURCE_NON_FIGURES)
    )
    for name in blanks:
        text = name.sub(lambda found: " " * len(found[0]), text)
    text = _GLUED_CURRENCY.sub(lambda code: code[0][:-1] + " ", text)
    matches = list(_NUMBER.finditer(text))
    bare_years = [_is_bare_year(m) for m in matches]
    ccys = [_has_currency(m, sentence, by) for m, by in zip(matches, bare_years, strict=True)]
    out: list[tuple[Figure, int, int]] = []
    prev_bare_ccy = False
    prev_end = 0
    for index, match in enumerate(matches):
        unit = _match_unit(match)
        bare_year = bare_years[index]
        has_ccy = ccys[index]
        if (
            unit is None
            and match.start() > 0
            and text[match.start() - 1] == "("
            and text[match.end() : match.end() + 2] == ")%"
        ):
            unit = "%"
        inherited_ccy = False
        if unit is None and not bare_year and index + 1 < len(matches):
            following = matches[index + 1]
            following_unit = _match_unit(following)
            between = sentence[match.end() : following.start()]
            cited = bool(_CITE.search(between) or _ESTIMATE.search(between))
            joined = _RANGE_JOIN.match(text[match.end() : following.start()])
            pre_non_range = not has_ccy and bool(_PRE_NON_RANGE.search(sentence, 0, match.start()))
            if joined and not cited and not pre_non_range:
                if following_unit and (has_ccy or not ccys[index + 1]):
                    unit = following_unit
                elif (
                    not has_ccy
                    and not bare_years[index + 1]
                    and _TIGHT_RANGE_JOIN.match(text[match.end() : following.start()])
                    and _CODE_AFTER.match(sentence, following.end())
                ):
                    inherited_ccy = True
        between_prev = sentence[prev_end : match.start()]
        range_partner = (
            prev_bare_ccy
            and not bare_year
            and not _CITE.search(between_prev)
            and not _ESTIMATE.search(between_prev)
            and bool(_TIGHT_RANGE_JOIN.match(text[prev_end : match.start()]))
        )
        marked = bool(_MARK.match(sentence, match.end()))
        if (
            has_ccy
            or inherited_ccy
            or unit
            or range_partner
            or marked
            or (not financial_only and not bare_year)
        ):
            out.append((_figure(match, unit), match.start(), match.end()))
        prev_bare_ccy = has_ccy and unit is None
        prev_end = match.end()
    return out


def figures(sentence: str, *, financial_only: bool = True) -> Iterator[Figure]:
    """Numbers that need support, with a range like ``$135-145 billion`` sharing its unit."""
    return (figure for figure, _, _ in _placed(sentence, financial_only=financial_only))


def sentences(body: str) -> list[str]:
    return [part.strip() for part in _SENTENCE.split(body) if part and part.strip()]


_PRINTED = re.compile(r"(?<![\d.,])(\d[\d,]*(?:\.\d+)?|\.\d+)")
_SCALE_WORD = re.compile(
    rf"[\s-]*((?:mn|bn|[bm])(?=(?-i:{_ISO_CURRENCIES})\b)|"
    r"(?:thousand|million|billion|trillion|percent|cent|basis point|mn|bn|tn|bps|[kmb\u00a2%])"
    r"(?=s?(?![a-z])))",
    re.IGNORECASE,
)
_SCALES_OF = {word: {size} for word, size in _SCALE.items()} | {
    "cent": {0.01}, "\u00a2": {0.01}, "bps": {1.0, 0.01}, "basis point": {1.0, 0.01},
    "percent": {1.0}, "%": {1.0},
}  # fmt: skip


def _named_scales(text: str) -> set[float]:
    found = _SCALE_WORD.finditer(text)
    words = (m[1].lower() for m in found if not text[m.start(1) - 1 : m.start(1)].isalpha())
    return set[float]().union(*(_SCALES_OF[word] for word in words))


def states(value: float, quote: str, source: str) -> bool:
    """Whether ``quote`` prints the value. The word on a number is its scale ("$7.5 billion",
    "60 cents"). A number without one takes any scale the quote names ("between $7.0 and $7.5
    billion"), else any its source names ("2,050,000" under "million yen"), or none."""
    near = _named_scales(quote) - {1.0}
    loose = {1.0} | (near or {size for size in _named_scales(source) if size > 1.0})
    for number in _PRINTED.finditer(quote):
        size = float(number[1].replace(",", ""))
        word = _SCALE_WORD.match(quote, number.end())
        for scale in _SCALES_OF[word[1].lower()] if word else loose:
            if math.isclose(size * scale, abs(value), rel_tol=1e-6):
                return True
    return False


def _matches(figure: Figure, value: float) -> bool:
    eps = 1e-9 * max(1.0, abs(value), abs(figure.value))
    return abs(value - figure.value) <= figure.tolerance + eps


def _fact_supports(figure: Figure, row: sqlite3.Row, name: str = "metric_key") -> bool:
    value = row["value"]
    if value is None:
        return False
    raw_values: list[float] = [abs(float(value))]
    if name == "metric_key" and "text_value" in tuple(row.keys()) and row["text_value"]:
        try:
            loaded: object = json.loads(str(row["text_value"]))
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            meta = cast(dict[str, Any], loaded)
            for bound in ("low", "high"):
                bound_val = meta.get(bound)
                if isinstance(bound_val, (int, float)) and not isinstance(bound_val, bool):
                    raw_values.append(abs(float(bound_val)))
    candidates: list[float] = []
    scale = _SERIES_SCALE.get(str(row["unit"])) if not figure.percent_like else None
    for raw in raw_values:
        candidates.append(raw)
        if scale:
            candidates.append(raw * scale)
        if figure.percent_like and (raw <= 1.5 or row["unit"] == "ratio"):
            candidates.append(raw * 100.0)  # a fraction shown as a percent
        if figure.scale == 1.0 and not figure.percent_like:
            # "$64.6 billion" and "$64,601 million" both match 64,601,000,000; a bare number
            # may be the value in thousands, millions or billions, or part of the metric's name
            # (the 15 and 90 of ``kpi:NU:npl_15_90``).
            candidates += [raw / factor for factor in (1e3, 1e6, 1e9)]
    if figure.scale == 1.0 and not figure.percent_like and name == "metric_key":
        # a series key's digits are its dates, never a value
        candidates += [float(n) for n in _LABEL_NUMBER.findall(str(row[name]))]
    return any(_matches(figure, candidate) for candidate in candidates)


# What each number of a DCF run is, read from its key: how a figure may state it.
_DCF_SKIPPED = re.compile(  # switches, dates, lengths and shapes: "10x" is no forecast of 10 years
    r"^(?:derive_|mc_sd:)|(?:_ordinal|start_year|years|curvature)$"
)
_DCF_UNREAD = {"meli_sotp": ("g_term",), "bank_excess_return": ("exit_pe",)}  # moves no value
_DCF_UNITS = (  # the first match wins; any other number is an amount of money
    ("amount", re.compile(r"^seg:.*:base$")),
    ("per_share", re.compile(r"^(?:price|arpac0|bear|bull)$|(?:^|_)value_per_share")),
    ("count", re.compile(r"^(?:shares|shares_m|diluted_shares_m|cust0)$")),
    ("multiple", re.compile(r"(?:mult|multiple|_pe|capex_da)$")),
    ("plain", re.compile(r"(?:beta(?:_\w+)?|_per_usd|fx_to_usd|adr_ratio)$")),  # never "1.1x"
    (
        "rate",
        re.compile(
            r"(?:^|[_:])(?:near|term|g|growth|margin|rate|pct|ratio|premium|tax|wacc|ke|roe"
            r"|haircut|own|activity|weight|terminal_share|cost_of_debt)(?:$|[_:])"
            r"|^(?:bear|base|bull)_(?:sbc|rent|nonlease_da|capex|incremental_nwc)$"
        ),
    ),
)


def dcf_unit(key: str) -> str | None:
    """``rate``, ``multiple``, ``plain``, ``per_share``, ``count`` or ``amount`` for a run's key."""
    if _DCF_SKIPPED.search(key):
        return None
    return next((unit for unit, pattern in _DCF_UNITS if pattern.search(key)), "amount")


def dcf_held(detail: Mapping[str, Any]) -> dict[str, Any]:
    """The inputs and outputs a DCF run used, by key. A rate the run worked out stands in place of
    the typed one. An exit multiple is left out when the value rests on a perpetuity, and so is an
    input the engine never reads."""
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    held = inputs | outputs
    capm = [inputs.get(key) for key in ("risk_free_rate", "beta", "equity_risk_premium")]
    if inputs.get("derive_ke_capm") and "ke" not in outputs and None not in capm:
        free, beta, premium = (float(part or 0.0) for part in capm)
        held["ke"] = free + beta * premium  # ``fintech_sotp`` stores no rate of its own
    if inputs.get("terminal_method") == "Perpetuity":
        held.pop("exit_multiple", None)
        if detail.get("engine") == "fcff":
            held.pop("exit_multiple_y5", None)
    for unread in _DCF_UNREAD.get(str(detail.get("engine")), ()):
        held.pop(unread, None)
    raw_rows: object = outputs.get("rows")
    rows = cast(list[object], raw_rows) if isinstance(raw_rows, list) else []
    if (
        str(detail.get("engine") or "").startswith("driver:")
        and len(rows) >= 2
        and isinstance(rows[0], dict)
        and isinstance(rows[-1], dict)
    ):
        y1 = cast(dict[str, Any], rows[0])
        y10 = cast(dict[str, Any], rows[-1])
        r1, r10 = y1.get("revenue"), y10.get("revenue")
        open_rev = inputs.get("open:revenue_m")
        if isinstance(r1, (int, float)) and r1 > 0:
            if isinstance(open_rev, (int, float)) and open_rev > 0:
                held["driver_rev_growth_y1"] = float(r1) / float(open_rev) - 1.0
            elif isinstance(rows[1], dict):
                y2_rev = cast(dict[str, Any], rows[1]).get("revenue")
                if isinstance(y2_rev, (int, float)) and not isinstance(y2_rev, bool):
                    held["driver_rev_growth_y1"] = float(y2_rev) / float(r1) - 1.0
            for key, field in (
                ("driver_gross_margin_y1", "gross_profit"),
                ("driver_op_margin_y1", "ebit"),
                ("driver_capex_pct_y1", "capex"),
                ("driver_fcf_margin_y1", "owner_fcf"),
            ):
                val = y1.get(field)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    held[key] = float(val) / float(r1)
        if isinstance(r10, (int, float)) and r10 > 0:
            for key, field in (
                ("driver_gross_margin_y10", "gross_profit"),
                ("driver_op_margin_y10", "ebit"),
                ("driver_capex_pct_y10", "capex"),
                ("driver_fcf_margin_y10", "owner_fcf"),
            ):
                val = y10.get(field)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    held[key] = float(val) / float(r10)
    return held


def dcf_implied_growth(detail: Mapping[str, Any]) -> float | None:
    """The growth for ever that a run's exit multiple needs (``dcf.terminal_checks``); None for
    a run that ends on a perpetuity or holds too little to work it out."""
    try:
        found = (dcf.terminal_checks(detail) or {}).get("implied_g")
    except (KeyError, TypeError, ValueError, ZeroDivisionError):  # a carried legacy run
        return None
    return float(found) if isinstance(found, (int, float)) else None


def _dcf_numbers(row: sqlite3.Row) -> list[tuple[str, float]]:
    """(unit, size) of each assumption, summary output and scenario value a DCF run used, and of
    the growth its exit multiple implies. Its yearly rows, sensitivity grid and simulation are
    left out: so many numbers would support almost any figure."""
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    big = 1e9 if detail.get("engine") == "holdco_sotp" else 1e6
    named: list[tuple[str, Any]] = [*dcf_held(detail).items()]
    named.append(("terminal_growth", dcf_implied_growth(detail)))
    for case in cast(dict[str, Any], detail.get("scenarios") or {}).values():
        worth = (
            cast(dict[str, Any], case).get("value_per_share") if isinstance(case, dict) else case
        )
        named.append(("value_per_share", worth))
    out: list[tuple[str, float]] = []
    for key, value in named:
        unit = dcf_unit(key)
        if unit and isinstance(value, (int, float)) and not isinstance(value, bool):
            out.append((unit, abs(value) * (big if unit in {"amount", "count"} else 1.0)))
        if key.startswith("seg:"):  # a digit in a segment's name is part of the name
            out += [("name", float(n)) for n in _LABEL_NUMBER.findall(key.split(":")[1])]
    return out


def _series_meta_supports(figure: Figure, row: sqlite3.Row) -> bool:
    """Support distribution metadata stored inside ``valuation:*_percentile`` ``detail_json``
    (month count as a bare integer, and low/median/high multiples with ``x``)."""
    if (
        str(row["kind"] or "") != "valuation"
        or not str(row["series_key"] or "").endswith("_percentile")
        or not row["detail_json"]
    ):
        return False
    try:
        loaded: object = json.loads(str(row["detail_json"]))
    except ValueError:
        return False
    if not isinstance(loaded, dict):
        return False
    meta = cast(dict[str, Any], loaded)
    text = figure.text.lower()
    if figure.percent_like or text[0] in _SIGNS or figure.scale > 1.0:
        return False
    if text.endswith("x"):
        vals = [meta.get(k) for k in ("low", "median", "high")]
    else:
        vals = [meta.get("months")]
    return any(
        isinstance(v, (int, float)) and not isinstance(v, bool) and _matches(figure, abs(float(v)))
        for v in vals
    )


def _dcf_supports(figure: Figure, numbers: Sequence[tuple[str, float]]) -> bool:
    """Whether a DCF run stores the figure, stated as what it is: 14.0x is no price of $14.00."""
    text, factor = figure.text.lower(), 1.0
    money = text[0] in _SIGNS
    if figure.percent_like:
        units, factor = {"rate"}, 1e4 if text.endswith(("bps", "basis points")) else 1e2
    elif text.endswith("x"):
        units = {"multiple"}
    elif figure.scale > 1.0:
        units = {"amount"} if money else {"amount", "count"}
    elif money:
        units = {"per_share"}
    else:
        units = {"per_share", "multiple", "plain", "name"}
        if figure.tolerance <= 0.005:  # a rate as a decimal: "0.12", never a bare "0"
            units.add("rate")
    return any(unit in units and _matches(figure, size * factor) for unit, size in numbers)


def _heading_info(heading: re.Match[str]) -> tuple[float, bool]:
    word = str(
        heading["s1"] or heading["s2a"] or heading["s2b"] or heading["s2c"] or heading["s3"]
    ).lower()
    tail = str(heading["t1"] or heading["t2a"] or heading["t2b"] or heading["t2c"] or "").lower()
    return _HEADING_SCALE[word], "per share" in tail


def _headed_figures(text: str, prefix: str = "") -> Iterator[tuple[float, str]]:
    """Each bare number under a scale heading, scaled, with the line around it. Under "except
    per share" a number with decimals may be a per-share amount, so it is left out. When
    ``prefix`` (earlier chunks of a split page) carries a heading still open at the chunk
    boundary, it scales only bare numbers before ``text``'s first heading."""
    headings = list(_SCALE_HEADING.finditer(text))
    if prefix:
        first_end = headings[0].start() if headings else len(text)
        joined = f"{prefix} {text[:first_end]}"
        carried = [m for m in _SCALE_HEADING.finditer(joined) if m.start() < len(prefix)]
        if carried:
            last = carried[-1]
            scale, per_share = _heading_info(last)
            start = max(0, last.end() - len(prefix) - 1)
            for found in figures(text[start:first_end], financial_only=False):
                bare = found.scale == 1.0 and not found.percent_like
                if bare and not (per_share and "." in found.text):
                    yield found.value * scale, f"{last[0]} … {found.text}"
    for heading, following in zip(headings, [*headings, None][1:], strict=True):
        scale, per_share = _heading_info(heading)
        under = text[heading.end() : following.start() if following else len(text)]
        for found in figures(under, financial_only=False):
            bare = found.scale == 1.0 and not found.percent_like
            if bare and not (per_share and "." in found.text):
                yield found.value * scale, f"{heading[0]} … {found.text}"


def stated_in(figure: Figure, text: str, *, prefix: str = "") -> str | None:
    """The part of a source text that states the figure, or ``None``."""
    text = html.unescape(text)  # older extractions kept codes: "3.64&#160;billion"
    for sentence in sentences(text) or [text]:
        for found in figures(sentence, financial_only=False):
            eps = 1e-9 * max(1.0, abs(found.value), abs(figure.value))
            if abs(found.value - figure.value) <= max(figure.tolerance, found.tolerance) + eps:
                return sentence
    if figure.scale == 1.0 or figure.percent_like:
        return None
    pre = html.unescape(prefix) if prefix else ""
    return next(
        (line for value, line in _headed_figures(text, pre) if _matches(figure, value)), None
    )


def _preceding_text(store: KernelStore, row: sqlite3.Row) -> str:
    """Earlier chunks of the same split page or section, for carrying an open scale heading."""
    if row["kind"] != "document_text":
        return ""
    loc = cast(dict[str, Any], json.loads(row["locator_json"] or "{}"))
    part = loc.get("part")
    if not isinstance(part, int) or part <= 0:
        raw = str(row["text"] or "")
        if re.match(r"^\s*[^(\n]{1,80}\)", raw) and row["document_id"] is not None:
            pid = int(row["id"])
            prev = max(
                (
                    s
                    for s in store.passages(document_id=int(row["document_id"]))
                    if int(s["id"]) < pid
                ),
                key=lambda s: int(s["id"]),
                default=None,
            )
            if prev is not None and prev["text"]:
                tail = str(prev["text"])[-160:]
                pos = tail.rfind("(")
                if pos != -1 and ")" not in tail[pos:]:
                    cand = tail[pos:] + " " + raw[:120]
                    if _SCALE_HEADING.search(cand):
                        return tail[pos:]
        return ""
    slot = (loc.get("page"), loc.get("item"))
    earlier: list[tuple[int, str]] = []
    for sibling in store.passages(document_id=int(row["document_id"])):
        if sibling["kind"] != "document_text" or int(sibling["id"]) == int(row["id"]):
            continue
        sloc = cast(dict[str, Any], json.loads(sibling["locator_json"] or "{}"))
        spart = sloc.get("part")
        if (sloc.get("page"), sloc.get("item")) == slot and isinstance(spart, int) and spart < part:
            earlier.append((spart, str(sibling["text"])))
    return " ".join(text for _, text in sorted(earlier))


def _without_row_labels(sentence: str, cells: Sequence[Mapping[str, Any]]) -> str:
    """The sentence without the row labels it quotes in full: the 1 of "Margin(1)" is a mark."""
    labels = {str(cell["label"]) for cell in cells}
    for label in sorted(labels, key=len, reverse=True):
        if re.search(r"\d", label) and re.search(r"[A-Za-z]{3}", label):
            sentence = re.sub(
                rf"(?<!\w){re.escape(label)}(?!\w)", " ", sentence, flags=re.IGNORECASE
            )
    return sentence


def _label_states(figure: Figure, cells: Sequence[Mapping[str, Any]]) -> bool:
    """An amount printed in a row label ("less allowance of $61,114"), at the row's scale."""
    if figure.percent_like:
        return False
    amounts = {
        (found.value, float(cell.get("scale") or 1.0) if found.text[0] in _SIGNS else 1.0)
        for cell in cells
        for found in figures(html.unescape(str(cell["label"])), financial_only=False)
        if found.scale == 1.0 and not found.percent_like and len(_DIGIT.findall(found.text)) >= 4
    }
    return any(_matches(figure, v) or _matches(figure, v * scale) for v, scale in amounts)


_PERCENT_UNITS = {"percent", "percentage_points", "bps"}


def _table_support(figure: Figure, cells: Sequence[Mapping[str, Any]], sentence: str) -> str | None:
    """``None`` when one table row holds the number (or the sentence names its row)."""
    rows: dict[str, str] = {}
    for cell in cells:
        value = abs(float(cell["value"]))
        if "unit" in cell and figure.percent_like != (cell["unit"] in _PERCENT_UNITS):
            continue  # a deck note's row states its unit: a count of 120 is not 120%
        if any(_matches(figure, c) for c in (value, value * float(cell.get("scale") or 1.0))):
            label = str(cell["label"])
            rows[f"{cell.get('section', '')} > {label}"] = label
    if not rows:
        return None if _label_states(figure, cells) else "figure_not_in_cited_source"
    if len(rows) == 1:
        return None
    lowered = re.sub(r"\s+", " ", sentence.lower())
    named = any(re.sub(r"\s+", " ", label.lower()) in lowered for label in rows.values())
    return None if named else "table_cell_ambiguous"


_VERDICT_WORDS = {
    "met": re.compile(r"\bmet\b", re.IGNORECASE),
    "watch": re.compile(r"\bon watch\b", re.IGNORECASE),
    "broken": re.compile(r"\bbroken\b", re.IGNORECASE),
    "cannot_judge": re.compile(r"\bcannot be judged\b", re.IGNORECASE),
}
_CASE_WORDS = {
    "intact": re.compile(r"\bintact\b", re.IGNORECASE),
    "pressured": re.compile(r"\bpressured\b", re.IGNORECASE),
    "broken": re.compile(r"\bbroken\b", re.IGNORECASE),
}
_NOT_JUDGED = re.compile(r"\bnot (?:yet )?(?:judged|ported)\b", re.IGNORECASE)
# A conditional sentence ("a second quarter below 18% would make it broken") claims no verdict.
_CONDITIONAL = re.compile(r"\b(would|could|if|unless|until)\b", re.IGNORECASE)


def _stated_verdicts(sentence: str, *, case: bool = False) -> set[str]:
    """The verdict words a sentence states ("not met" counts as its own claim)."""
    if _CONDITIONAL.search(_CITE.sub(" ", sentence)):
        return set()
    words = _CASE_WORDS if case else _VERDICT_WORDS
    stated = {name for name, word in words.items() if word.search(sentence)}
    if not case and re.search(r"\bnot met\b", sentence, re.IGNORECASE):
        stated.add("not_met")
    return stated


_HEADING_LINE = re.compile(r"^\s*(#{1,6})\s+(.+?)[\s#]*$")
_FORWARD_HEADING = re.compile(
    r"(?:forecasts?|forward[- ](?:scenarios|estimates))"
    r"(?:\s+(?:&|and)\s+(?:valuation drivers|sensitivit(?:y|ies)))?|valuation drivers",
    re.IGNORECASE,
)
_ESTIMATE_LABEL = re.compile(r"^(?:[-*+>]\s+)?[*_]{0,2}(?:Estimate|Scenario)[*_]{0,2}:")
_MARK = re.compile(rf"[\s*_]*\[e:({'|'.join(ESTIMATE_KINDS)})(?:@([^\]]*))?\]")
# A range is written with a dash (including negative upper bounds like "-8.0%--2.0%"):
# "8.3% to 9.0%" may start from an actual.
_DASH = re.compile(r"[-\N{NON-BREAKING HYPHEN}\N{EN DASH}]{1,2}")
# The period a token declares: a forecast horizon, or a fiscal year, half or quarter.
_HORIZON = re.compile(r"Y(?:[1-9]|10)|terminal", re.IGNORECASE)
_DATED = re.compile(
    r"(?:FY|Q(?P<quarter>[1-4])-|H(?P<half>[12])-)?(?P<year>[0-9]{4})", re.IGNORECASE
)


@dataclass(frozen=True)
class Reported:
    """The last quarter an artifact reports, and the month the issuer's fiscal year ends."""

    period_end: str
    year_end_month: int = 12


def _laned(body: str) -> Iterator[tuple[str, str, bool]]:
    """Each sentence of the body, its line, and whether it sits under a forward heading."""
    depth = 0  # of the open forward heading
    for line in body.split("\n"):
        if found := _HEADING_LINE.match(line):
            level = len(found[1])
            if _FORWARD_HEADING.fullmatch(found[2]):
                depth = level
            elif level <= depth:
                depth = 0
        for sentence in sentences(line):
            yield sentence, line, depth > 0


def forward_paragraphs(paragraphs: Sequence[str]) -> list[bool]:
    """For each paragraph in order, whether any body line sits under a forward heading
    or opens with an ``Estimate:`` / ``Scenario:`` label."""
    depth = 0
    flags: list[bool] = []
    for para in paragraphs:
        in_forward = False
        for line in para.split("\n"):
            if found := _HEADING_LINE.match(line):
                level = len(found[1])
                if _FORWARD_HEADING.fullmatch(found[2]):
                    depth = level
                elif level <= depth:
                    depth = 0
            elif depth > 0 or _ESTIMATE_LABEL.match(line.strip()):
                in_forward = True
        flags.append(in_forward)
    return flags


def _marked(sentence: str) -> tuple[list[tuple[Figure, tuple[str, str] | None]], list[str]]:
    """Each figure of a sentence with the kind and period of the ``[e:]`` token straight after it,
    and the tokens that mark no figure."""
    placed = _placed(sentence)
    marks: dict[int, tuple[str, str]] = {}
    used: set[int] = set()
    for n, (_, start, end) in enumerate(placed):
        found = _MARK.match(sentence, end)
        if found is None:
            continue
        marks[n] = found[1], found[2] or ""
        if n > 0 and _DASH.fullmatch(sentence, placed[n - 1][2], start):
            marks[n - 1] = marks[n]
        used.add(found.end())
    stray = [
        token[0]
        for token in _ESTIMATE.finditer(sentence)
        if token[1].partition("@")[0] in ESTIMATE_KINDS and token.end() not in used
    ]
    return [(figure, marks.get(n)) for n, (figure, _, _) in enumerate(placed)], stray


def _period_fault(period: str, reported: Reported) -> str | None:
    """Why the period a token declares is not one still to come, or ``None`` when it is. A fiscal
    year is named for the calendar year it ends in."""
    if not period:
        return "estimate_period_missing"
    if _HORIZON.fullmatch(period):
        return None
    found = _DATED.fullmatch(period)
    if found is None:
        return "estimate_period_invalid"
    quarter = int(found["quarter"] or 2 * int(found["half"] or 2))
    end = int(found["year"]) * 12 + reported.year_end_month - 3 * (4 - quarter)
    last = facts.effective_month_end(reported.period_end)
    return "estimate_of_ended_period" if end <= last.year * 12 + last.month else None


# --- The currency written against a figure ----------------------------------------------------

CURRENCY_MISMATCH = "currency_basis_mismatch"
_CURRENCIES = {  # ISO code -> its marks, read as they are written, and the words prose has for it
    "USD": (r"USD|US\$", r"u\.?s\.?[- ]dollars?"),
    "TWD": (r"TWD|NTD|NT\$", r"(?:nt|new taiwan|taiwan)[- ]dollars?"),
    "EUR": (r"EUR|\N{EURO SIGN}", r"euros?"),
    "DKK": (r"DKK", r"danish kron(?:er?|or)"),
    "CHF": (r"CHF", r"swiss francs?"),
    "JPY": (r"JPY", r"(?:japanese )?yen"),
    "BRL": (r"BRL|R\$", r"(?:brazilian )?reais|brazilian real"),
    "CAD": (r"CAD|C\$", r"canadian dollars?"),
    "GBP": (r"GBP|\N{POUND SIGN}", r"pounds? sterling|sterling|british pounds?"),
    "CNY": (r"CNY|RMB|CN\N{YEN SIGN}", r"renminbi|(?:chinese )?yuan"),
    "HKD": (r"HKD|HK\$", "(?!)"),
    "AUD": (r"AUD|A\$", "(?!)"),
    "SGD": (r"SGD|S\$", "(?!)"),
    "MXN": (r"MXN|MX\$", "(?!)"),
    **{
        code: (code, "(?!)")
        for code in (
            "KRW",
            "SEK",
            "NOK",
            "INR",
            "ARS",
            "COP",
            "CLP",
            "ZAR",
        )
    },
}
_SYMBOLS = {  # the yen and the yuan have one sign
    "$": ("USD",),
    "\N{EURO SIGN}": ("EUR",),
    "\N{POUND SIGN}": ("GBP",),
    "\N{YEN SIGN}": ("JPY", "CNY"),
}
_CODE = "|".join(f"(?P<{code}>{marks})" for code, (marks, _) in _CURRENCIES.items())
_CODE = f"(?<![A-Za-z])(?:{_CODE})(?![A-Za-z])"
_CODE_BEFORE = re.compile(rf"{_CODE}\s?$")  # "TWD 989.9 billion", "US$38 billion"
_CODE_BEFORE_SIGN = re.compile(rf"{_CODE}\s?[+\-\u2212(]\s?$")  # "USD -100", "USD (100)"
_CODE_AFTER = re.compile(rf"\s?(\()?{_CODE}(?(1)\)|(?!\s?[\d{_SIGNS}]))")  # "50.9% (USD)"
_CURRENCY_NAME = re.compile(
    "(?<![A-Za-z])(?:"
    + "|".join(f"(?P<{code}>{m}|(?i:{words}))" for code, (m, words) in _CURRENCIES.items())
    + ")(?![A-Za-z])"
)
_TOLD = re.compile(r"\[f:(\d+)\] is ([A-Z]{3}), not ([A-Z]{3})")


def currency_told(failure: GateFailure) -> tuple[int, str, str] | None:
    """(fact id, the currency it is in, the currency the text gave it) of a refused label."""
    found = _TOLD.fullmatch(failure.detail) if failure.reason == CURRENCY_MISMATCH else None
    return (int(found[1]), found[2], found[3]) if found else None


def currencies_named(text: str) -> set[str]:
    """The ISO code of each currency a text names; a bare ``$`` names none."""
    return {str(found.lastgroup) for found in _CURRENCY_NAME.finditer(text)}


def in_currency(text: str, before: str, after: str) -> str:
    """``text`` with every name of the currency ``before`` written as the code ``after``."""
    return _CURRENCY_NAME.sub(lambda m: after if m.lastgroup == before else m[0], text)


def _attached(sentence: str, start: int, end: int, own: Collection[str]) -> set[str]:
    """The currencies written straight against a figure. A sign two currencies share is read as
    the one in ``own``."""
    signs = _SYMBOLS.get(sentence[start], ())
    codes = (_CODE_BEFORE.search(sentence, 0, start), _CODE_AFTER.match(sentence, end))
    return {next((code for code in signs if code in own), sign) for sign in signs[:1]} | {
        str(found.lastgroup) for found in codes if found
    }


# --- Figures the code writes ------------------------------------------------------------------

_FACT_TOKEN = re.compile(r"\{f:([^{}\n]*)\}(?:\s?\[f:\1\])?")  # with the cite a writer may add
_GATE_TOKEN = re.compile(r"\x00\[f:(\d+)\]")
_WARPED_BEFORE = re.compile(
    rf"(?:\d[.,]?|[{_SIGNS}]\s?|(?:^|[\s(\[/\u201c])(?:[+\-\u2013]|\u2212\s?)|"
    rf"(?<![A-Za-z])(?:{_ISO_CURRENCIES})\s?)$"
)
_WARPED_AFTER = re.compile(
    rf"^(?:[.,]?\d|\s?[{_SIGNS}]|[\s-]?(?:%|(?i:percent|percentage points?|pp|bps?|basis points|x|"
    rf"thousand|million|billion|trillion|mm|mn|bn|tn)\b|(?i:[kmb])(?![A-Za-z0-9&/-])|"
    rf"(?:{_ISO_CURRENCIES})(?![A-Za-z-])))"
)


def token_warped(before: str, after: str) -> bool:
    """Whether surrounding text attaches a digit, unary sign, currency, scale, or unit to a token."""
    b = before[-24:].replace("*", "").replace("_", "")
    a = after[:24].replace("*", "").replace("_", "")
    return bool(_WARPED_BEFORE.search(b) or _WARPED_AFTER.match(a))


_WRITTEN = {  # unit -> what the value is multiplied by, and what follows the number
    **dict.fromkeys(("percent", "pct", "%"), (1.0, "%")),
    "ratio": (100.0, "%"),
    **dict.fromkeys(("pp", "percentage_points"), (1.0, " pp")),
    "bps": (1.0, " bps"),
    **dict.fromkeys(("x", "multiple"), (1.0, "x")),
}
_COUNTS = {"", "shares", "count", "actual"}  # "actual": a carried legacy unit that says nothing
_PER_SHARE = re.compile(r"per_share|/shares?$|(?:^|[:_])eps(?:_|$)")


def _printed(size: float, places: int, digits: int) -> str:
    """``size`` with ``places`` decimals, or as many more as show ``digits`` figures of it."""
    most = max(places, min(6, digits - 1 - math.floor(math.log10(size)))) if size else places
    whole, _, part = f"{size:,.{most}f}".partition(".")
    part = part[:places] + part[places:].rstrip("0")
    return f"{whole}.{part}" if part else whole


def amount_text(row: sqlite3.Row, value: float) -> str:
    """An amount in a fact's own unit as the gate reads it: ``-$1.25 billion``, ``TWD 12.35``,
    ``45.2%``."""
    unit = str(row["unit"] or "").strip()
    size, before, after = abs(value), "", ""
    if unit.lower() in _WRITTEN:
        factor, after = _WRITTEN[unit.lower()]
        number = _printed(size * factor, 0 if unit.lower() == "bps" else 1, 2)
    else:
        code = "USD" if unit in _SERIES_SCALE else str(row["currency"] or unit[:3])
        per_share = _PER_SHARE.search(unit) or _PER_SHARE.search(str(row["metric_key"]))
        size *= _SERIES_SCALE.get(unit, 1.0)
        if (per_share or unit in {code, "", *_SERIES_SCALE}) and re.fullmatch("[A-Z]{3}", code):
            before = "$" if code == "USD" else f"{code} "
        elif not per_share and unit.lower() not in _COUNTS:
            after = f" {unit.replace('_', ' ')}"  # "45 days"
        words = () if per_share else ("trillion", "billion", "million")
        if word := next((w for w in words if size >= 0.99995 * _SCALE[w]), None):
            number = f"{_printed(size / _SCALE[word], 1, 3)} {word}"
        elif before:
            number = _printed(size, 2 if per_share or size < 1e3 else 0, 2)
        else:
            number = _printed(size, 0, 3)
    sign = "-" if value < 0 and re.search("[1-9]", number) else ""
    return f"{sign}{before}{number}{after}"


def _foreign(store: KernelStore, row: sqlite3.Row, issuer_id: int | None) -> str | None:
    """Why a text about ``issuer_id`` may not cite a fact, when it is another issuer's."""
    if issuer_id is None or int(row["issuer_id"]) == issuer_id:
        return None
    return (
        f"{ISSUER_MISMATCH}: [f:{row['id']}] is a fact of {store.ticker(int(row['issuer_id']))} "
        f"(issuer {row['issuer_id']}), not of the text's issuer ({issuer_id})"
    )


def render_facts(
    store: KernelStore, body: str, *, issuer_id: int | None = None
) -> tuple[str, list[GateFailure]]:
    """``body`` with each ``{f:<id>}`` token written out from its fact, cite included, and the
    tokens that cannot be, which stay as they are. Adjacent sign/currency/unit corruption fails."""
    if "{f:" not in body:
        return body, []
    named = {token for token in _FACT_TOKEN.findall(body) if token.isdecimal()}
    rows = {str(row["id"]): row for row in store.facts_by_id(sorted(map(int, named)))}
    shown: dict[str, str] = {}
    failures: list[GateFailure] = []
    for sentence in sentences(body):
        if "{f:" not in sentence:
            continue
        for match in _FACT_TOKEN.finditer(sentence):
            if token_warped(sentence[: match.start()], sentence[match.end() :]):
                failures.append(
                    GateFailure(
                        match[0],
                        sentence,
                        "warped_fact_token",
                        "do not add sign, currency, scale, or unit beside {f:<id>}",
                    )
                )
        for token in dict.fromkeys(_FACT_TOKEN.findall(sentence)):
            row, detail = rows.get(token), ""
            if row is None or row["value"] is None:
                reason = "unknown_fact"
            elif foreign := _foreign(store, row, issuer_id):
                reason = foreign
            elif row["status"] != "admitted":
                reason, detail = "unadmitted_fact", f"status={row['status']}"
            else:
                shown[token] = f"{amount_text(row, float(row['value']))} [f:{row['id']}]"
                continue
            failures.append(GateFailure(f"{{f:{token}}}", sentence, reason, detail))
    return _FACT_TOKEN.sub(lambda found: shown.get(found[1], found[0]), body), failures


def _ids(body: str, kind: str) -> list[int]:
    return sorted({int(i) for k, i in _CITE.findall(body) if k == kind and i.isdigit()})


def _rule_supports(figure: Figure, rule: Rule) -> bool:
    """The rule's (or a compound's children's) threshold, or a number in its KPI label."""
    values = [abs(r.threshold) for r in (rule, *rule.children)]
    values += [float(n) for n in _LABEL_NUMBER.findall(rule.kpi_name)]
    return any(abs(value - figure.value) <= figure.tolerance + 1e-9 for value in values)


_RAW_BRACE_TOKEN = re.compile(r"\{(?:f|p|s|t):[^}\n]*\}")
_RAW_NON_FACT_BRACE = re.compile(r"\{(?:p|s|t):[^}\n]*\}")
_BACKTICK_CITE = re.compile(r"`\[(?:f|p|s|t):[^`\n]*\]`")
_ESCAPED_OR_MALFORMED_CITE = re.compile(
    r"\\\[(?:f|p|s|t):[^\]]*\\\]|\[\[(?:f|p|s|t):[^\]]+\]\]|"
    r"\[(?:f|p|s|t):\s+\d+\]|\[(?:f|p|s|t):\]"
)
_FENCED_CODE = re.compile(r"```[\s\S]*?```")
_PR_NUMBER = re.compile(r"\bPR\s*#\s*\d+\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+|\bwww\.[^\s)]+", re.IGNORECASE)
_CODE_FILENAME = re.compile(
    r"(?<![.\w])(?P<stem>[a-zA-Z0-9][a-zA-Z0-9_-]*)\.(?P<ext>py|sql|tsx?|jsx?|sh|bat|lock)\b(?!\.[a-zA-Z0-9])"
)
_JS_FRAMEWORKS = frozenset(
    {
        "node",
        "next",
        "nuxt",
        "react",
        "vue",
        "express",
        "angular",
        "ember",
        "svelte",
        "three",
        "d3",
        "chart",
        "electron",
        "nest",
    }
)
_STATUS_ENUM = re.compile(
    r"\b(?:not_cleared|review_note|cannot_judge|judge_degraded|packet_not_blind|"
    r"same_family_override|unresolved_cite|unknown_author|issuer_mismatch|verdict_mismatch)\b"
)


def hygiene_leaks(
    text: str, *, check_headings_and_tables: bool = True, include_raw_f: bool = True
) -> list[str]:
    """Presentation hygiene leaks (C10) that must never reach saved prose: unrendered
    ``{f/p/s/t:...}`` tokens, backticked/escaped/malformed cites, raw cites in fenced code
    blocks, headings, or table headers, PR numbers, code filenames (excluding URLs/ccTLDs),
    and internal status enums."""
    leaks: list[str] = []
    brace_re = _RAW_BRACE_TOKEN if include_raw_f else _RAW_NON_FACT_BRACE
    for m in brace_re.findall(text):
        leaks.append(f"raw token {m}")
    for m in _BACKTICK_CITE.findall(text):
        leaks.append(f"raw cite token {m}")
    for m in _ESCAPED_OR_MALFORMED_CITE.findall(text):
        leaks.append(f"malformed cite token {m}")
    for block in _FENCED_CODE.findall(text):
        for m in _CITE.finditer(block):
            leaks.append(f"raw cite token {m.group(0)} in code block")
    if check_headings_and_tables:
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            s = line.strip()
            if _HEADING_LINE.match(line):
                for m in _CITE.finditer(s):
                    leaks.append(f"raw cite token {m.group(0)} in heading")
            elif (
                s.startswith("|")
                and idx + 1 < len(lines)
                and lines[idx + 1].strip().startswith("|")
                and all(
                    set(c.strip()) <= set("-: ")
                    for c in lines[idx + 1].strip().strip("|").split("|")
                )
            ):
                for m in _CITE.finditer(s):
                    leaks.append(f"raw cite token {m.group(0)} in table header")
    prose = _URL_RE.sub(" ", _CITE.sub("", text))
    for m in _PR_NUMBER.findall(prose):
        leaks.append(f"PR number {m}")
    for found in _CODE_FILENAME.finditer(prose):
        if (
            found["ext"].lower() == "js"
            and found["stem"].lower() in _JS_FRAMEWORKS
            and (found.start() == 0 or prose[found.start() - 1] != "/")
        ):
            continue
        leaks.append(f"filename {found.group(0)}")
    for m in _STATUS_ENUM.findall(prose):
        leaks.append(f"status enum {m}")
    return list(dict.fromkeys(leaks))


def check(
    store: KernelStore,
    body: str,
    thesis: Thesis | None = None,
    verdicts: Mapping[str, str] | None = None,
    unported: Collection[str] = (),
    *,
    require_case: bool = True,
    reported: Reported | None = None,
    issuer_id: int | None = None,
    as_of: str | None = None,
) -> tuple[list[GateFailure], list[dict[str, object]]]:
    """Verify every figure in ``body``. Returns failures and the frozen citation list, each
    admitted estimate after the sources.

    ``reported`` lets marked estimates in. Only a caller that stores the citation list may pass
    it: that list is the record of what was taken on the analyst's word.

    ``verdicts`` maps a rule id to the status ``thesis.check`` stored for this quarter.
    ``unported`` names the case lines whose holding has soft rules the kernel cannot judge
    yet; the sentence stating such a case must say they were not judged. A readout must
    state the case verdict (``require_case``); an Ask answer states it only when it cites it.
    ``issuer_id`` is the one issuer the text is about; without it, any issuer's facts may be cited.
    ``as_of`` caps supersession checks at that publication date (for historical/pre-brief checks).
    """
    _, failures, citations = settled(
        store,
        body,
        thesis,
        verdicts,
        unported,
        require_case=require_case,
        reported=reported,
        issuer_id=issuer_id,
        as_of=as_of,
    )
    return failures, citations


def settled(
    store: KernelStore,
    body: str,
    thesis: Thesis | None = None,
    verdicts: Mapping[str, str] | None = None,
    unported: Collection[str] = (),
    *,
    require_case: bool = True,
    reported: Reported | None = None,
    issuer_id: int | None = None,
    as_of: str | None = None,
) -> tuple[str, list[GateFailure], list[dict[str, object]]]:
    """``check``, with the text it is about: ``body`` with its fact tokens written out once.
    When ``as_of`` is omitted, slot supersession is evaluated against the latest facts on file."""
    raw_body = body
    body, failures = render_facts(store, body, issuer_id=issuer_id)
    if "{f:" in raw_body:
        failed_tokens = {f.figure for f in failures if f.reason != "warped_fact_token"}
        gate_body = _FACT_TOKEN.sub(
            lambda m: (
                f"\x00[f:{m[1]}]"
                if m[1].isdecimal() and f"{{f:{m[1]}}}" not in failed_tokens
                else m[0]
            ),
            raw_body,
        )
    else:
        gate_body = body
    for leak in hygiene_leaks(body, check_headings_and_tables=True, include_raw_f=False):
        failures.append(GateFailure(leak, "", "presentation_hygiene", leak))
    fact_ids = _ids(body, "f")
    passage_ids = _ids(body, "p")
    series_rows = {int(row["id"]): row for row in store.series_by_id(_ids(body, "s"))}
    rules = thesis.rules if thesis is not None else {}
    rule_ids = sorted({i for k, i in _CITE.findall(body) if k == "t"})
    fact_rows = {int(row["id"]): row for row in store.facts_by_id(fact_ids)}
    passage_rows = {int(row["id"]): row for row in store.passages(ids=passage_ids)}
    tables = {
        i: cast(list[dict[str, Any]], json.loads(row["cells_json"]))
        for i, row in passage_rows.items()
        if row["kind"] in {"table", "deck_note"} and row["cells_json"]
    }
    dcf_runs = {i: _dcf_numbers(row) for i, row in series_rows.items() if row["kind"] == "dcf"}
    estimates: list[dict[str, object]] = []
    admitted_fids: list[int] = []
    for fact_id in fact_ids:
        row = fact_rows.get(fact_id)
        if row is None:
            failures.append(GateFailure(f"[f:{fact_id}]", "", "unknown_citation"))
        elif foreign := _foreign(store, row, issuer_id):
            failures.append(GateFailure(f"[f:{fact_id}]", "", foreign))
        elif row["status"] != "admitted":
            failures.append(GateFailure(f"[f:{fact_id}]", "", f"citation_{row['status']}"))
        else:
            admitted_fids.append(fact_id)
    if admitted_fids:
        states = facts.slot_state(store, admitted_fids, as_of=as_of)
        sent_cites = [
            {int(i) for k, i in _CITE.findall(sent) if k == "f" and i.isdigit()}
            for sent, _, _ in _laned(gate_body)
        ]
        for fid in admitted_fids:
            st = states.get(fid)
            if st is None or st.status in {"valid", "same_value_superseded"}:
                continue
            if st.status == "not_yet_published":
                failures.append(
                    GateFailure(f"[f:{fid}]", "", "future_fact", f"filed after {as_of}")
                )
                continue
            if st.status == "rejected":
                rej_detail = (
                    f"owner rejected; use [f:{st.replacement_id}]"
                    if st.replacement_id is not None
                    else "owner rejected"
                )
                failures.append(GateFailure(f"[f:{fid}]", "", "superseded_fact", rej_detail))
                continue
            # Allow citing a superseded fact ONLY when EVERY sentence citing it co-cites its
            # replacement (e.g., "restated from [f:old] to [f:new]").
            citing = [sc for sc in sent_cites if fid in sc]
            if (
                st.replacement_id is not None
                and citing
                and all(st.replacement_id in sc for sc in citing)
            ):
                continue
            detail = (
                f"superseded by [f:{st.replacement_id}]"
                if st.replacement_id is not None
                else "superseded"
            )
            failures.append(GateFailure(f"[f:{fid}]", "", "superseded_fact", detail))
    for series_id in _ids(body, "s"):
        if series_id not in series_rows:
            failures.append(GateFailure(f"[s:{series_id}]", "", "unknown_citation"))
    for passage_id in passage_ids:
        if passage_id not in passage_rows:
            failures.append(GateFailure(f"[p:{passage_id}]", "", "unknown_citation"))
    for rule_id in rule_ids:
        if rule_id.removesuffix(EX_ITEMS_BASIS) not in {*rules, CASE, *(verdicts or {})}:
            failures.append(GateFailure(f"[t:{rule_id}]", "", "unknown_citation"))
        excluded = rule_id + EX_ITEMS_BASIS
        if verdicts and excluded in verdicts and excluded not in rule_ids:
            failures.append(GateFailure(f"[t:{excluded}]", "", "ex_items_verdict_missing"))
    if require_case and verdicts and CASE in verdicts and CASE not in rule_ids:
        failures.append(GateFailure(f"[t:{CASE}]", "", f"case_verdict_missing: {verdicts[CASE]}"))
    for kind, i in _CITE.findall(body):
        if kind in {"f", "p", "s"} and not i.isdigit():
            failures.append(GateFailure(f"[{kind}:{i}]", "", "unknown_citation"))
    for ref in dict.fromkeys(_ESTIMATE.findall(body)):
        if ref.partition("@")[0] not in ESTIMATE_KINDS:
            failures.append(GateFailure(f"[e:{ref}]", "", "unknown_citation"))

    def baseline(kind: str, i: str) -> bool:
        """Whether a cite can anchor an estimate: a source on file with a value or text."""
        if kind == "t":
            return i.removesuffix(EX_ITEMS_BASIS) in rules
        if not i.isdigit():
            return False
        if kind == "f":
            return int(i) in fact_rows and fact_rows[int(i)]["status"] == "admitted"
        if kind == "s":
            return int(i) in series_rows and series_rows[int(i)]["value"] is not None
        return int(i) in passage_rows

    prefixes: dict[int, str] = {}

    def unsupported(figure: Figure, sentence: str, cites: Sequence[tuple[str, str]]) -> str | None:
        """Why no cite of the sentence supports the figure, or ``None`` when one does."""
        reason = "figure_not_in_cited_source" if cites else "uncited_figure"
        for kind, i in cites:
            if kind == "t":
                rule = rules.get(i.removesuffix(EX_ITEMS_BASIS))
                if rule is not None and _rule_supports(figure, rule):
                    return None
            elif not i.isdigit():
                continue
            elif kind == "f" and int(i) in fact_rows:
                row = fact_rows[int(i)]
                if row["status"] == "admitted" and _fact_supports(figure, row):
                    return None
            elif kind == "s" and int(i) in series_rows:
                if _fact_supports(figure, series_rows[int(i)], "series_key"):
                    return None
                if _series_meta_supports(figure, series_rows[int(i)]):
                    return None
                if _dcf_supports(figure, dcf_runs.get(int(i), ())):
                    return None
            elif kind == "p" and int(i) in tables:
                found = _table_support(figure, tables[int(i)], sentence)
                if found is None:
                    return None
                reason = found if found == "table_cell_ambiguous" else reason
            elif kind == "p" and int(i) in passage_rows:
                pid = int(i)
                text = str(passage_rows[pid]["text"])
                if stated_in(figure, text):
                    return None
                if figure.scale > 1.0 and not figure.percent_like:
                    if pid not in prefixes:
                        prefixes[pid] = _preceding_text(store, passage_rows[pid])
                    if prefixes[pid] and stated_in(figure, text, prefix=prefixes[pid]):
                        return None
        return reason

    behind = calc.basis_currencies(
        store,
        [
            i
            for i, row in fact_rows.items()
            if row["status"] == "admitted"
            and calc.currency_sensitive(str(row["metric_key"]), row["unit"])
        ]
        if _CURRENCY_NAME.search(body) or any(symbol in body for symbol in _SYMBOLS)
        else [],
    )
    bases = {i: next(iter(currencies_named(code)), code) for i, code in behind.items()}  # RMB: CNY

    def mislabelled(sentence: str, cites: Sequence[tuple[str, str]]) -> Iterator[GateFailure]:
        """Each figure written against a currency its fact is not in. One with a single currency
        that another cite of the sentence states is left alone: that cite may be in it."""
        based = [int(i) for k, i in cites if k == "f" and i.isdigit() and int(i) in bases]
        for figure, start, end in _placed(sentence) if based else ():
            held = [i for i in based if _fact_supports(figure, fact_rows[i])]
            if not held or _MARK.match(sentence, end):
                continue
            right = {bases[i] for i in held}
            said = _attached(sentence, start, end, right)
            rest = [c for c in cites if c not in {("f", str(i)) for i in held}]
            elsewhere = unsupported(figure, sentence, rest) in {None, "table_cell_ambiguous"}
            if (wrong := sorted(said - right)) and not (elsewhere and len(said) == 1):
                told = f"[f:{held[0]}] is {bases[held[0]]}, not {wrong[0]}"
                yield GateFailure(figure.text, sentence, CURRENCY_MISMATCH, told)

    stated_rules: set[str] = set()
    for sentence, line, forward in _laned(gate_body):
        cites = _CITE.findall(sentence)
        for kind, i in cites:
            if kind != "t" or not verdicts or i not in verdicts:
                continue
            stated = _stated_verdicts(
                sentence, case=i.removesuffix(EX_ITEMS_BASIS).rsplit(".", 1)[-1] == CASE
            )
            if not stated:
                continue  # a sentence may cite a threshold without stating a verdict
            if stated == {verdicts[i]}:
                stated_rules.add(i)
                if i in unported and not _NOT_JUDGED.search(sentence):
                    failures.append(GateFailure(f"[t:{i}]", sentence, "case_unported_not_stated"))
            else:
                failures.append(
                    GateFailure(f"[t:{i}]", sentence, f"verdict_mismatch: {verdicts[i]}")
                )
        quoted = [
            cell for k, i in cites if k == "p" and i.isdigit() for cell in tables.get(int(i), ())
        ]
        read, stray = _marked(_without_row_labels(sentence, quoted))
        failures += [GateFailure(token, sentence, "estimate_marks_no_figure") for token in stray]
        failures += mislabelled(sentence, cites)
        anchors = [f"[{k}:{i}]" for k, i in _CITE.findall(line) if baseline(k, i)]
        for figure, mark in read:
            if mark is None:
                reason = unsupported(figure, sentence, cites)
            elif reported is None:
                reason = "estimate_not_recorded"
            elif fault := _period_fault(mark[1], reported):
                reason = fault
            elif not forward and _ESTIMATE_LABEL.match(sentence) is None:
                reason = "estimate_outside_forward_lane"
            elif not anchors:
                reason = "estimate_without_baseline"
            else:
                reason = None
                estimates.append(
                    {
                        "cite": " ".join(dict.fromkeys(anchors)),
                        "lane": "analyst_estimate",
                        "kind": mark[0],
                        "period": mark[1],
                        "figure": figure.text,
                        "sentence": sentence,
                    }
                )
            if reason:
                failures.append(GateFailure(figure.text, sentence, reason))

    def _restore(text: str) -> str:
        if "\x00" not in text:
            return text
        return _GATE_TOKEN.sub(
            lambda m: (
                f"{amount_text(fact_rows[int(m[1])], float(fact_rows[int(m[1])]['value']))} [f:{m[1]}]"
                if int(m[1]) in fact_rows and fact_rows[int(m[1])]["value"] is not None
                else f"[f:{m[1]}]"
            ),
            text,
        )

    for rule_id in rule_ids:
        if verdicts and rule_id in verdicts and rule_id not in stated_rules:
            failures.append(
                GateFailure(f"[t:{rule_id}]", "", f"verdict_not_stated: {verdicts[rule_id]}")
            )
    if "\x00" in gate_body:
        failures = [
            GateFailure(f.figure, _restore(f.sentence), f.reason, f.detail)
            if "\x00" in f.sentence
            else f
            for f in failures
        ]
        for est in estimates:
            if isinstance(est.get("sentence"), str) and "\x00" in str(est["sentence"]):
                est["sentence"] = _restore(str(est["sentence"]))
    fact_citations: list[dict[str, object]] = [
        {
            "cite": f"[f:{i}]",
            "metric_key": row["metric_key"],
            "period_end": facts.iso_date(row["period_end"]),
            "value": row["value"],
            "unit": row["unit"],
            "status": row["status"],
        }
        for i, row in sorted(fact_rows.items())
    ]
    passage_citations: list[dict[str, object]] = [
        {
            "cite": f"[p:{i}]",
            "document_id": row["document_id"],
            "speaker": row["speaker"],
            "text_sha256": hashlib.sha256(str(row["text"]).encode()).hexdigest(),
        }
        for i, row in sorted(passage_rows.items())
    ]
    rule_citations: list[dict[str, object]] = [
        {
            "cite": f"[t:{i}]",
            "threshold": rules[i.removesuffix(EX_ITEMS_BASIS)].threshold,
            "unit": rules[i.removesuffix(EX_ITEMS_BASIS)].unit,
            "thesis_sha256": thesis.sha256 if thesis is not None else None,
        }
        for i in rule_ids
        if i.removesuffix(EX_ITEMS_BASIS) in rules
    ]
    series_citations: list[dict[str, object]] = [
        {
            "cite": f"[s:{i}]",
            "series_key": row["series_key"],
            "observed_on": row["observed_on"],
            "value": row["value"],
            "unit": row["unit"],
            "publisher": row["publisher"],
        }
        for i, row in sorted(series_rows.items())
    ]
    return (
        body,
        failures,
        [
            *fact_citations,
            *passage_citations,
            *rule_citations,
            *series_citations,
            *estimates,
        ],
    )


def stored_verdicts(
    store: KernelStore, issuer_id: int, period_end: str, thesis: Thesis | None
) -> tuple[dict[str, str], set[str]]:
    """The code verdicts stored for this quarter and thesis version, and the unported cases.
    A 52/53-week filer's verdicts sit at its own quarter end (``thesis.check`` runs there), or
    at a sibling date that stood for the quarter when they were judged."""
    own = facts.fact_end(store, issuer_id, period_end)
    rows: list[sqlite3.Row] = []
    for end in dict.fromkeys((own, period_end, *facts.near_ends(store, issuer_id, period_end))):
        rows = rows or [
            row
            for row in store.thesis_checks(issuer_id, end)
            if thesis is not None and row["thesis_sha256"] == thesis.sha256
        ]
    verdicts = {str(row["line_key"]): str(row["status"]) for row in rows}
    unported = {
        str(row["line_key"])
        for row in rows
        if str(row["line_key"]).startswith(CASE) and UNPORTED_NOTE in str(row["reason"])
    }
    rule_statuses = [v for k, v in verdicts.items() if thesis is not None and k in thesis.rules]
    if rule_statuses and all(s == "cannot_judge" for s in rule_statuses):
        for key in [k for k in verdicts if k == CASE or k.startswith(CASE + EX_ITEMS_BASIS)]:
            verdicts.pop(key, None)
            unported.discard(key)
    return verdicts, unported


def save(
    store: KernelStore,
    *,
    kind: str,
    ticker: str,
    period_end: str,
    body_md: str,
    input_sha256: str,
    model: str | None = None,
    prompt_version: str | None = None,
    thesis: Thesis | None = None,
    verdict_period: str | None = None,
    as_of: str | None = None,
) -> SaveResult:
    """Gate and store an artifact of one issuer, which cites no other issuer's facts. Nothing is
    written when any figure fails. Rule cites are
    checked against the verdicts of ``verdict_period`` (default: the artifact's own quarter;
    a pre-earnings brief cites the last judged quarter), and an estimate may not be of a period
    that had ended by it. The stored body has the fact tokens of ``body_md`` written out, and the
    row names the model that wrote it (``Written``), or ``model`` when the text does not say."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return SaveResult(False, failures=[GateFailure(ticker, "", "unknown_issuer")])
    existing = store.artifact(
        kind=kind, issuer_id=issuer_id, period_end=period_end, input_sha256=input_sha256
    )
    if existing is not None:
        return SaveResult(
            True, int(existing["id"]), reused=True, citations=json.loads(existing["citations_json"])
        )
    answered = answered_by(body_md, model)
    verdicts, unported = stored_verdicts(store, issuer_id, verdict_period or period_end, thesis)
    reported = Reported(verdict_period or period_end, store.fiscal_year_end_month(issuer_id))
    body_md, failures, citations = settled(
        store,
        body_md,
        thesis,
        verdicts,
        unported,
        reported=reported,
        issuer_id=issuer_id,
        as_of=as_of,
    )
    if failures:
        return SaveResult(False, failures=failures, citations=citations)
    previous = store.artifact(kind=kind, issuer_id=issuer_id, period_end=period_end)
    own_transaction = not store.in_transaction
    if own_transaction:
        store.begin()
    store.insert_rows(
        "artifacts",
        [
            {
                "issuer_id": issuer_id,
                "kind": kind,
                "period_end": period_end,
                "body_md": body_md,
                "citations_json": json.dumps(citations, sort_keys=True),
                "input_sha256": input_sha256,
                "policy_version": facts.POLICY_VERSION,
                "model": answered,
                "prompt_version": prompt_version,
                "verification": GATE_VERSION,
                "created_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "supersedes_id": int(previous["id"]) if previous is not None else None,
                "legacy_ref": None,
            }
        ],
    )
    if own_transaction:
        store.commit()
    saved = store.artifact(
        kind=kind, issuer_id=issuer_id, period_end=period_end, input_sha256=input_sha256
    )
    return SaveResult(True, int(saved["id"]) if saved is not None else None, citations=citations)


def input_hash(parts: Sequence[str]) -> str:
    """Stable hash of the evidence a writer used, for idempotent saves."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode())
        digest.update(b"\0")
    return digest.hexdigest()


_ABSENT_END = (
    r"(?=\s*(?:[.,;:)]|$)|\s+(?:is|are|was|were|exists?|available|stored|on\s+file|here|yet|"
    r"in\s+(?:the\s+|this\s+)?(?:evidence|brief|memo|readout|report|bundle|packet|package|file|record)|"
    r"for\s+this\s+(?:issuer|name|company|ticker|quarter|period))\b)"
)
_DOC_SUBJECT = r"(?:brief|memo|readout|report|evidence|bundle|packet|package)"
_TOPIC_ABSENCE: Mapping[str, re.Pattern[str]] = {
    "call_qa": re.compile(
        rf"\b(?:no|without|lacks?|missing)\s+(?:an?\s+)?(?:stored\s+|available\s+)?"
        rf"(?:earnings[- ]call(?:\s+(?:transcript|q&a))?|call\s+q&a|q&a\s+transcript|transcript){_ABSENT_END}"
        r"|\b(?:earnings[- ]call(?:\s+(?:transcript|q&a))?|call\s+q&a|q&a\s+transcript|transcript)\s+"
        r"(?:is|are|was|were)\s+(?:not\s+(?:available|provided|included|covered|stored|on\s+file)|missing|absent|unavailable)\b"
        rf"|\b{_DOC_SUBJECT}\s+does\s+not\s+(?:cover|include|contain)\s+(?:the\s+)?"
        r"(?:earnings[- ]call(?:\s+(?:transcript|q&a))?|call\s+q&a|q&a(?:\s+transcript)?|transcript)\b",
        re.IGNORECASE,
    ),
    "npl_90d": re.compile(
        rf"\b(?:no|without|lacks?|missing)\s+(?:stored\s+|available\s+|separate\s+)?"
        rf"(?:90\+|ninety[- ]day|over[- ]90[- ]day)(?:\s+day)?\s+"
        rf"(?:npls?|delinquenc\w*|past[- ]due)(?:\s+(?:ratio|rate|balance|loans|figure|figures|data))?{_ABSENT_END}"
        r"|\b(?:90\+|ninety[- ]day|over[- ]90[- ]day)(?:\s+day)?\s+"
        r"(?:npls?|delinquenc\w*|past[- ]due)(?:\s+(?:ratio|rate|balance|loans|figure|figures))?\s+"
        r"(?:is|are|was|were)\s+(?:not\s+(?:disclosed|reported|provided|tabulated|available|shown|on\s+file)|omitted|missing|absent|unavailable)\b"
        rf"|\b{_DOC_SUBJECT}\s+does\s+not\s+(?:cover|include|disclose|report)\b[^.]{{0,60}}(?:\b90\+(?!\w)|\bbeyond\s+ninety\s+days\b|\bover\s+90\s+days\b)",
        re.IGNORECASE,
    ),
    "owner_dcf": re.compile(
        rf"\b(?:no|without|lacks?|missing)\s+(?:an?\s+)?(?:stored\s+|available\s+|owner\s+)?dcf(?:\s+(?:model|valuation))?{_ABSENT_END}"
        r"|\b(?:owner\s+)?dcf(?:\s+(?:model|valuation))?\s+(?:is|was)\s+(?:not\s+(?:available|stored|provided|included|on\s+file)|unavailable|absent|missing)\b",
        re.IGNORECASE,
    ),
}
_UNCLEARED_DCF_EXEMPT = re.compile(
    r"\b(?:withheld|under\s+review|pending\s+review|uncleared|not\s+cleared|ungraded)\b",
    re.IGNORECASE,
)
_CODE_SECTION_HEADING = re.compile(r"(?m)^## (?:Drivers|Valuation)\s*$")


def prose_body(body: str) -> str:
    """The writer's prose alone, stripping code-appended ``## Drivers`` and ``## Valuation``."""
    cut = _CODE_SECTION_HEADING.split(body, maxsplit=1)[0]
    return cut.strip()


def has_trailing_prose(body: str) -> bool:
    """Whether writer-authored sections appear after the first ``## Drivers`` or ``## Valuation``
    heading, so cutting at ``prose_body`` would drop trailing text."""
    found = _CODE_SECTION_HEADING.search(body)
    if found is None:
        return False
    tail = body[found.start() :]
    headings = re.findall(r"(?m)^(#{1,2})\s+(.+?)\s*$", tail)
    seen: set[str] = set()
    for hashes, title in headings:
        if hashes != "##" or title not in {"Drivers", "Valuation"} or title in seen:
            return True
        seen.add(title)
    return False


_RAW_SLIDE_LABEL = re.compile(
    r"(?:['\"`])?(?:P&L|KPIs?|Balance Sheet|Cash Flow|Segment):\s+[A-Z][A-Za-z0-9 &/\-]+\s*"
    r"\((?:[%$x]|[$€£][MBK]|bps|YoY %|FXN %)\)(?:['\"`])?",
)
_ANY_CITE = re.compile(r"(?:\[(?:f|p|t|s|e):[A-Za-z0-9_.@-]+\]|\{f:\d+\})")


def prose_checks(
    body: str,
    *,
    max_words: int | None = None,
    present_topics: Mapping[str, str] | None = None,
    store: KernelStore | None = None,
    check_voice: bool = False,
) -> list[GateFailure]:
    """Deterministic brief-quality checks:
    - ``prose_too_long`` when writer prose exceeds ``max_words`` (prevents evidence dumps).
    - ``false_absence_claim`` when prose directly claims a present topic is absent.
    - ``raw_table_label`` / ``evidence_dump_sentence`` (when ``check_voice=True``) to push
      dense citation-stacked prose and raw slide labels into plain-spoken synthesis.
    """
    prose = prose_body(body)
    if store is not None and "{f:" in prose:
        prose, _ = render_facts(store, prose)
    failures: list[GateFailure] = []
    if max_words is not None:
        words = len(prose.split())
        if words > max_words:
            failures.append(
                GateFailure(
                    f"{words} words",
                    f"Prose length is {words} words (limit {max_words}).",
                    "prose_too_long",
                    f"Cut figure-stacked recaps and redundant bullets to stay under {max_words} words.",
                )
            )
    if present_topics:
        for sentence in sentences(prose):
            for topic, hint in present_topics.items():
                pat = _TOPIC_ABSENCE.get(topic)
                if pat is None or not pat.search(sentence):
                    continue
                if topic == "owner_dcf" and _UNCLEARED_DCF_EXEMPT.search(sentence):
                    continue
                failures.append(
                    GateFailure(
                        topic,
                        sentence[:240],
                        "false_absence_claim",
                        f"Evidence includes {topic}: {hint}",
                    )
                )
    if check_voice:
        dense: list[str] = []
        for line in prose.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "|", ">", "- ", "* ", "+ ")):
                continue
            for sentence in sentences(stripped):
                if m := _RAW_SLIDE_LABEL.search(sentence):
                    failures.append(
                        GateFailure(
                            m.group(0),
                            sentence[:240],
                            "raw_table_label",
                            "Replace raw slide/table label jargon with plain English prose.",
                        )
                    )
                if len(_ANY_CITE.findall(sentence)) >= 5:
                    dense.append(sentence[:220])
        if len(dense) >= 3:
            failures.append(
                GateFailure(
                    f"{len(dense)} dense sentences",
                    dense[0],
                    "evidence_dump_sentence",
                    f"{len(dense)} prose sentences stack 5+ citations in one sentence; split "
                    "figure-stacked sentences and lead each paragraph with the operating driver.",
                )
            )
    return failures
