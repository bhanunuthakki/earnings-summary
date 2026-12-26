"""``artifact.save``: the verification gate every generated artifact passes through.

Rules (spec P2, with one tightening):

- Every number in the body sits in a sentence that carries a cite token: ``[f:<fact id>]``
  for an admitted fact (derived facts included), ``[p:<passage id>]`` for source text, or
  ``[t:<rule id>]`` for a threshold in the owner's thesis file, or ``[s:<series id>]`` for a
  dated market or model observation (a price, a consensus estimate, a valuation multiple, a
  DCF value), which is never a company-reported fact.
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
  each in its own kind: a rate as a percent, a multiple as ``14.0x``, money as money. The sentence
  must name the owner's model (a table row has its headings for that), and the figure's clause must
  not tell a past result, guidance or consensus. "The model was set at 12%" tells an assumption.
- The forward lane holds the analyst's own estimates, which match no source. It is open in
  ``save``, which keeps each one in the saved citations (``lane: forward_estimate``); ``check``
  alone refuses them unless its caller names the last reported quarter (``reported``). A figure
  that no cite supports is admitted only when all of these hold:

  - its sentence opens with ``Estimate:`` or ``Scenario:``, or names itself an estimate, scenario,
    stress or sensitivity under a forward heading (``## Forward scenarios``, ``## Forecast &
    valuation drivers``);
  - the sentence states its baseline: another of its figures is the value of a valid cite;
  - the figure's own clause supposes it ("would", "could", "if", "the bear case takes") or names a
    year that had not begun at the last reported quarter;
  - it is not put as a baseline ("from 8.3%", "the current 8.3%"), as guidance or consensus, or as
    a figure of a period already reported. Quarters and years are read in the issuer's fiscal
    calendar, against the artifact's own quarter and never against today's date.

Years, forecast years (``Year-10``), ISO dates (``2026-11-28``), quarter names (``Q3``,
``FY2026``, ``Q3-26``), SEC form names (``10-K``), accounting-standard names (``IAS 34``, ``ASC 606``), trial phases (``phase 3``),
numeric Asian exchange tickers (``7974.T``, ``2330.TW``) and numbers inside cite tokens are not
figures.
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
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from kernel import facts
from kernel.store import KernelStore
from kernel.thesis import CASE, EX_ITEMS_BASIS, UNPORTED_NOTE, Rule, Thesis

GATE_VERSION = "gate-v15"  # v15: a DCF run's own assumptions, the forward-estimate lane, forecast years (Year-10); v14: numeric Asian exchange tickers (7974.T, 2330.TW) are not figures; v13: short period labels (Q3-26, Sep-24) and trial phases are not figures; v12: scale headings in statement text, usd_m and usd_b series, amounts and marks in row labels, HTML codes; v11: a 52/53-week filer's verdicts are read at its own quarter end; v10: a look-back window is not a figure; v9: a series key's date digits support no figure; v8: a currency code glued to a number (TWD920) is read; v7: [s:] series cites, ISO dates; v6: accounting-standard names (IAS 34) are not figures; v5: a number in a cited fact's metric name; v4: [t:] verdicts stated once, both one-time bases; v3: table rows
_CITE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# A look-back window ("over 90 days", "the past 12 months") is a period, not a figure;
# "DSO was 45 days" and a "30-day" NPL bucket still need support.
_WINDOW = re.compile(
    r"\b(?:over|past|last|prior|within)\s+(?:the\s+)?(?:(?:last|past|prior)\s+)?\d+\s+"
    r"(?:days?|weeks?|months?)\b",
    re.IGNORECASE,
)
_SCALE = {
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
_UNIT = (
    r"%|percent|percentage points?|pp|bps|basis points|x|"
    r"thousand|million|billion|trillion|mn|bn|tn|[kmb](?![a-z])"
)
# "Q3-26", "3Q'26", "FY'28", "Sep-24" (how slides print a period), "phase 3", "phase 2/3" and
# "Year-10" (a model's forecast year); not "Q3-50 Million", a figure, but still "Q3-26 PP&E", "M&A", "B2B" or "Xbox", which hold no unit.
_PERIOD_OR_PHASE = re.compile(
    r"\b(?:(?:Q[1-4]|[1-4]Q|H[12]|[12]H|FY|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)"
    r"[-\u2011\u2013'\u2019]\d{2}|[Pp]hase\s[1-4](?:/[1-4])?"
    r"|Year[- ](?:10|[1-9]))\b"
    rf"(?![.,]\d|\s?(?!(?i:pp&?e|m&a|b2b|x[a-z]))(?i:{_UNIT}|points?))"
)
# Numeric Asian exchange tickers ("7974.T", "2330.TW", "2269.HK", "005930.KS") are names, not figures.
_NUMERIC_TICKER = re.compile(r"(?<![\w$€£.,])\d{4,6}\.(?:HK|TW|TWO|T|KS|KQ|SS|SZ)\b")
_NUMBER = re.compile(
    r"(?<![\w.:\[])(?P<currency>[$€£])?(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<dec>\d+))?"
    rf"(?:\s?(?P<unit>{_UNIT}))?(?![\w])",
    re.IGNORECASE,
)
_RANGE_JOIN = re.compile(r"^\s*(?:\u2013|\u2014|-|to)\s*$")  # en dash, em dash, hyphen
_FORM = re.compile(r"-(?:K|Q|F)\b")
# "TWD920 billion" (TSM's transcripts): an ISO code glued to the number is a currency.
_GLUED_CURRENCY = re.compile(
    r"\b(USD|EUR|GBP|JPY|CNY|RMB|TWD|NTD|DKK|SEK|NOK|CHF|CAD|AUD|HKD|SGD|INR|KRW|BRL|MXN|ARS"
    r"|COP|CLP|ZAR)(?=\d)"
)
# "IAS 34", "IFRS 15", "ASC 606", "Topic 842": a standard's number is part of its name.
_STANDARD = re.compile(r"\b(?:IAS|IFRS|ASC|SFAS|FAS|Topic)\s*$")
_LABEL_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# "(in millions, except per share data)", "($ billions)", "amounts in thousands": the scale of the
# bare numbers after it, up to the next one (one release passage can hold both kinds of table).
_SCALE_HEADING = re.compile(
    r"\((?:[^()\n]{0,60}\b)?in\s+(thousand|million|billion)s\b([^()]{0,80})\)"
    r"|\(\s*(?:U\.?S\.?)?\s*[$€£]\s?(?:in\s+)?(thousand|million|billion)s?\s*\)"
    r"|\b(?:amounts?|figures?|dollars)\s+(?:are\s+)?in\s+(thousand|million|billion)s\b",
    re.IGNORECASE,
)
_SERIES_SCALE = {"usd_m": 1e6, "usd_b": 1e9}  # DCF parts are stored in millions or billions
_DIGIT = re.compile(r"\d")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(*\"\u201c])|\n+")


@dataclass(frozen=True)
class Figure:
    text: str
    value: float
    tolerance: float
    scale: float
    percent_like: bool


@dataclass(frozen=True)
class GateFailure:
    figure: str
    sentence: str
    reason: str


@dataclass
class SaveResult:
    saved: bool
    artifact_id: int | None = None
    reused: bool = False
    failures: list[GateFailure] = field(default_factory=list[GateFailure])
    citations: list[dict[str, object]] = field(default_factory=list[dict[str, object]])


def _figure(match: re.Match[str], unit_override: str | None = None) -> Figure:
    digits = match.group("int").replace(",", "")
    decimals = match.group("dec") or ""
    unit = (unit_override or match.group("unit") or "").lower()
    scale = _SCALE.get(unit, 1.0)
    value = float(f"{digits}.{decimals}" if decimals else digits)
    tolerance = 0.5 * 10 ** (-len(decimals))
    return Figure(
        text=match.group(0).strip(),
        value=value * scale,
        tolerance=tolerance * scale,
        scale=scale,
        percent_like=unit
        in {"%", "percent", "pp", "percentage point", "percentage points", "bps", "basis points"},
    )


def _is_year(match: re.Match[str]) -> bool:
    return (
        not match.group("currency")
        and not match.group("unit")
        and not match.group("dec")
        and len(match.group("int")) == 4
        and match.group("int")[:2] in {"19", "20"}
    )


def figures(sentence: str) -> Iterator[Figure]:
    """Numbers that need support, with a range like ``$135-145 billion`` sharing its unit."""
    text = _PERIOD_OR_PHASE.sub(" ", _NUMERIC_TICKER.sub(" ", _CITE.sub(" ", sentence)))
    text = _GLUED_CURRENCY.sub(r"\1 ", _WINDOW.sub(" ", _ISO_DATE.sub(" ", text)))
    matches = [
        m
        for m in _NUMBER.finditer(text)
        if not _is_year(m)
        and not _FORM.match(text, m.end())  # "10-K", "20-F" are names
        and not _STANDARD.search(text, 0, m.start())
    ]
    for index, match in enumerate(matches):
        unit = match.group("unit")
        if unit is None and index + 1 < len(matches):
            following = matches[index + 1]
            if _RANGE_JOIN.match(text[match.end() : following.start()]) and following.group("unit"):
                unit = following.group("unit")
        yield _figure(match, unit)


def sentences(body: str) -> list[str]:
    return [part.strip() for part in _SENTENCE.split(body) if part and part.strip()]


def _matches(figure: Figure, value: float) -> bool:
    return abs(value - figure.value) <= figure.tolerance + 1e-9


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
_DCF_SKIPPED = re.compile(r"^(?:derive_|mc_sd:)|(?:_ordinal|start_year)$")  # switches, dates
_DCF_UNITS = (  # the first match wins; any other number is an amount of money
    ("amount", re.compile(r"^seg:.*:base$")),
    ("per_share", re.compile(r"^(?:price|arpac0|bear|bull)$|(?:^|_)value_per_share")),
    ("count", re.compile(r"^(?:shares|shares_m|diluted_shares_m|cust0)$")),
    (
        "multiple",
        re.compile(
            r"(?:mult|multiple|_pe|beta(?:_\w+)?|years|curvature|_per_usd|fx_to_usd|adr_ratio"
            r"|capex_da)$"
        ),
    ),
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
    """``rate``, ``multiple``, ``per_share``, ``count`` or ``amount`` for a DCF run's key."""
    if _DCF_SKIPPED.search(key):
        return None
    return next((unit for unit, pattern in _DCF_UNITS if pattern.search(key)), "amount")


def dcf_held(detail: Mapping[str, Any]) -> dict[str, Any]:
    """The inputs and outputs a DCF run used, by key. A rate the run worked out stands in place of
    the typed one, and an exit multiple is left out when the value rests on a perpetuity."""
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    outputs = cast(dict[str, Any], detail.get("outputs") or {})
    held = inputs | outputs
    capm = [inputs.get(key) for key in ("risk_free_rate", "beta", "equity_risk_premium")]
    if inputs.get("derive_ke_capm") and "ke" not in outputs and None not in capm:
        free, beta, premium = (float(part or 0.0) for part in capm)
        held["ke"] = free + beta * premium  # ``fintech_sotp`` stores no rate of its own
    if inputs.get("terminal_method") == "Perpetuity":
        held.pop("exit_multiple", None)
    return held


def _dcf_numbers(row: sqlite3.Row) -> list[tuple[str, float]]:
    """(unit, size) of each assumption, summary output and scenario value a DCF run used.
    Its yearly rows, sensitivity grid and simulation are left out: so many numbers would
    support almost any figure."""
    detail = cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))
    big = 1e9 if detail.get("engine") == "holdco_sotp" else 1e6
    named: list[tuple[str, Any]] = [*dcf_held(detail).items()]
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


def _dcf_supports(figure: Figure, numbers: Sequence[tuple[str, float]]) -> bool:
    """Whether a DCF run stores the figure, stated as what it is: 14.0x is no price of $14.00."""
    text, factor = figure.text.lower(), 1.0
    money = text[0] in "$€£"
    if figure.percent_like:
        units, factor = {"rate"}, 1e4 if text.endswith(("bps", "basis points")) else 1e2
    elif text.endswith("x"):
        units = {"multiple"}
    elif figure.scale > 1.0:
        units = {"amount"} if money else {"amount", "count"}
    elif money:
        units = {"per_share"}
    else:
        units = {"per_share", "multiple", "name"}
        if figure.tolerance <= 0.005:  # a rate as a decimal: "0.12", never a bare "0"
            units.add("rate")
    return any(unit in units and _matches(figure, size * factor) for unit, size in numbers)


def _headed_figures(text: str) -> Iterator[tuple[float, str]]:
    """Each bare number under a scale heading, scaled, with the line around it. Under "except
    per share" a number with decimals may be a per-share amount, so it is left out."""
    headings = list(_SCALE_HEADING.finditer(text))
    for heading, following in zip(headings, [*headings, None][1:], strict=True):
        scale = _SCALE[str(heading[1] or heading[3] or heading[4]).lower()]
        per_share = "per share" in (heading[2] or "").lower()
        under = text[heading.end() : following.start() if following else len(text)]
        for found in figures(under):
            bare = found.scale == 1.0 and not found.percent_like
            if bare and not (per_share and "." in found.text):
                yield found.value * scale, f"{heading[0]} … {found.text}"


def stated_in(figure: Figure, text: str) -> str | None:
    """The part of a source text that states the figure, or ``None``."""
    text = html.unescape(text)  # older extractions kept codes: "3.64&#160;billion"
    for sentence in sentences(text) or [text]:
        for found in figures(sentence):
            if abs(found.value - figure.value) <= max(figure.tolerance, found.tolerance) + 1e-9:
                return sentence
    if figure.scale == 1.0 or figure.percent_like:
        return None
    return next((line for value, line in _headed_figures(text) if _matches(figure, value)), None)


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
        (found.value, float(cell.get("scale") or 1.0) if found.text[0] in "$€£" else 1.0)
        for cell in cells
        for found in figures(html.unescape(str(cell["label"])))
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
_ESTIMATE_TAG = re.compile(r"^(?:[-*+>]\s+)?[*_]{0,2}(Estimate|Scenario)[*_]{0,2}:")
_ESTIMATE_WORD = re.compile(
    r"\b(?:estimate[sd]?|scenarios?|stress(?:es|ed)?|sensitivit(?:y|ies)|forecasts?|projections?"
    r"|(?:bear|base|bull) case)\b",
    re.IGNORECASE,
)
# A figure is read in its own clause. A spaced dash cuts one too, and an "if" opens one.
_CLAUSE = re.compile(
    r"[,;]\s|[()]|\s(?:and|but|while|whereas|after|before|because|since|although|though|which|that"
    r"|when|where|whose|so|yet|[^\w\s])\s|\s(?=if\s)"
)
_VERB = re.compile(  # "may" in lower case only: May is a month
    r"\b(?:(?P<if>[Ii]f|[Uu]nless|[Ww]ere to|[Aa]ssum(?:e|es|ing)|[Ss]uppos(?:e|es|ing))"
    r"|(?P<modal>[Ww]ould|[Cc]ould|[Ss]hould|[Ww]ill|may|[Mm]ight"
    r"|(?:[Ss]cenario|[Ss]tress|[Ss]ensitivity|(?:[Bb]ear|[Bb]ase|[Bb]ull) case)"
    r" (?:takes|puts|lifts|raises|cuts|lowers|moves|halves|doubles))"
    r"|(?P<state>(?i:is|are|remains?))"
    r"|(?P<date>(?i:currently|to date|last (?:quarter|year)|year ago|actuals?))"
    r"|(?P<past>(?i:was|were|had|did|reported|posted|recorded|booked|delivered|generated|earned"
    r"|achieved|grew|rose|fell|sank|slid|shrank|declined|dropped|climbed|jumped|surged|soared"
    r"|plunged|slumped|increased|decreased|accelerated|decelerated|slowed|eased|faded|expanded"
    r"|contracted|improved|worsened|deteriorated|recovered|rebounded|narrowed|widened|doubled"
    r"|tripled|halved|reached|hit|peaked|gained|lost|added|totall?ed|came (?:in|to)|went|stood"
    r"|stands|held|stayed|remained|ran|landed|finished|ended|closed|beat|missed|topped|exceeded"
    r"|(?:has|have)\s+(?:\w+ly\s+)?(?:been|\w+(?:ed|en|wn))"
    r"|(?!(?:estimat|project|assum|expect|compar|discount|valu|impli|capp|modell?|stress|pric)ed)"
    r"\w{3,}ed (?:to|by|at))))\b"  # any other verb told of a figure
)
_AFTER_MODAL = re.compile(  # "would have reached", "could be cut to": not past
    r"\b(?:be|been|get|have|would|could|should|will|may|might|to|not)\s+(?:\w+ly\s+)?$",
    re.IGNORECASE,
)
# A figure told as guidance or consensus belongs to those sources, never to the analyst.
_SOURCED = re.compile(
    r"\bguid(?:ed|es)\b|\bguidance (?:of|is|for|calls)\b|\bconsensus (?:of|is|at|for)\b"
    r"|\b(?:management|the company|consensus|analysts|the street)\s+(?:\w+ly\s+)?"
    r"(?:expect|forecast|target|project|estimate|say|said|state)",
    re.IGNORECASE,
)
_SOURCE_NAME = re.compile(r"\b(?:guidance|consensus|(?:management|the street)\Ws)\b", re.IGNORECASE)
_BASELINE = re.compile(
    r"\b(?:from|versus|vs\.?|against|compared (?:with|to)|reported|actual|current|latest|existing"
    r"|today\Ws)(?!\w)",
    re.IGNORECASE,
)
_SOURCE_AFTER = re.compile(  # "12% growth guidance", not "12% above guidance"
    r"\s*(?:(?!(?:above|below|under|over|against|versus|vs|than|and|or)\b)\w+\s+)?"
    r"(?:guidance|consensus)\b",
    re.IGNORECASE,
)
_BASELINE_AFTER = re.compile(
    r"\s*(?:reported|actual|today|now|currently|last (?:quarter|year)|a year (?:ago|earlier))\b",
    re.IGNORECASE,
)
_ONWARD = re.compile(r"\b(?:to|by|at|model\w*)\b", re.IGNORECASE)
_OWNER_MODEL = re.compile(
    r"\b(?:owner|model\w*|DCF|assum\w+|fair value|scenario|(?:bear|base|bull) case|discount rate"
    r"|WACC|cost of equity|terminal|Year-\d+)\b",
    re.IGNORECASE,
)
_MODEL_SET = re.compile(  # "the owner's model was set at", "the base case assumed"
    r"\b(?:owner|model|DCF|scenario|(?:bear|base|bull) case)\s+(?:\w+ly\s+)?"
    r"(?:(?:is|was) (?:set|run|built)|assume[sd]|use[sd]|sets?)\b",
    re.IGNORECASE,
)
_JOINED = re.compile(r"\s*(?:in|at|for|during|by|on|over|through)\b")  # "7.3% in Q3 2026"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_NTH = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_NAMED_PERIOD = re.compile(  # "Q3 2026", "third quarter of fiscal 2026", "September 2026", "FY28"
    r"\b(?P<iso>20\d{2}-\d{2})-\d{2}\b"
    r"|(?P<part>\b(?:Q(?P<q>[1-4])|(?P<nq>[1-4])Q|H(?P<h>[12])|(?P<nh>[12])H"
    r"|(?P<nth>(?i:first|second|third|fourth))[- ](?P<span>quarter|half)"
    rf"|(?P<month>{'|'.join(_MONTHS)})(?:uary|ruary|ch|il|e|y|ust|tember|t|ober|ember)?"
    r"(?:\s\d{1,2},)?)(?:\s+of)?(?:\s+the)?\W{0,2})?"
    r"(?:\b(?P<fy>FY|[Ff]iscal(?:\s[Yy]ear)?)\W{0,2})?"
    rf"(?<![\d$€£,.])(?P<year>20\d{{2}}|\d{{2}})(?!\w|[.,]\d|\s?(?i:{_UNIT}))"
)


@dataclass(frozen=True)
class Reported:
    """The last quarter an artifact reports, and the month the issuer's fiscal year ends."""

    period_end: str
    year_end_month: int = 12


@dataclass(frozen=True)
class _Read:
    """A figure, and how its clause puts it."""

    figure: Figure
    told: bool = True  # as a past result, guidance or consensus
    supposed: bool = False  # as the analyst's estimate
    assumed: bool = False  # as what the owner's model sets


def _laned(body: str) -> Iterator[tuple[str, bool]]:
    """Each sentence of the body, and whether it sits under a forward heading."""
    depth = 0  # of the open forward heading
    for line in body.split("\n"):
        if found := _HEADING_LINE.match(line):
            level = len(found[1])
            if _FORWARD_HEADING.fullmatch(found[2]):
                depth = level
            elif level <= depth:
                depth = 0
        for sentence in sentences(line):
            yield sentence, depth > 0


def _signs(text: str, *skipped: str) -> Iterator[bool]:
    """Each sign that a text tells a result (True) or supposes one (False), in order, without the
    ``skipped`` kinds of ``_VERB``. "If" rules the verbs after it ("if NPL rose to"); "would"
    rules only its own verb."""
    supposed = False
    for verb in _VERB.finditer(text):
        if verb.lastgroup in {"if", "modal"}:
            supposed = supposed or verb.lastgroup == "if"
            yield False
        elif verb.lastgroup in skipped or (supposed and verb.lastgroup != "date"):
            continue
        elif not _AFTER_MODAL.search(text, 0, verb.start()):
            yield True


def _last_sign(text: str, *skipped: str) -> bool | None:
    return next(reversed([*_signs(text, *skipped)]), None)


def _placed(clause: str) -> list[tuple[Figure, int, int]]:
    """Each figure of a clause, and where it stands."""
    out: list[tuple[Figure, int, int]] = []
    at = 0
    for figure in figures(clause):
        found = re.compile(rf"(?<![\w.,]){re.escape(figure.text)}").search(clause, at)
        start = found.start() if found else max(clause.find(figure.text, at), at)
        at = start + len(figure.text)
        out.append((figure, start, at))
    return out


def _periods(clause: str, reported: Reported) -> Iterator[tuple[int, int, bool, bool]]:
    """Each period a clause names: where it stands, whether it had ended by the last reported
    quarter, and whether its whole year was still to begin. A fiscal year is named for the
    calendar year it ends in."""
    last = facts.effective_month_end(reported.period_end)
    known, close = last.year * 12 + last.month, reported.year_end_month
    for found in _NAMED_PERIOD.finditer(clause):
        if found["iso"]:
            end = int(found["iso"][:4]) * 12 + int(found["iso"][5:])
            yield found.start(), found.end(), end <= known, False
            continue
        text, spaced = found["year"], clause[: found.start("year")].endswith(" ")
        if len(text) == 2 and not found["fy"] and (spaced or not found["part"]):
            continue  # a plain number, as the 26 of "Q3 26 stores" and not of "Q3-26"
        year = int(text) if len(text) == 4 else 2000 + int(text)
        nth = _NTH[found["nth"].lower()] if found["nth"] else 0
        quarter = int(found["q"] or found["nq"] or (nth if found["span"] == "quarter" else 0))
        half = int(found["h"] or found["nh"] or (nth if found["span"] == "half" else 0))
        end = year * 12 + close
        if found["month"]:
            end = year * 12 + _MONTHS.index(found["month"]) + 1
        elif quarter or half:
            end -= 3 * (4 - quarter) if quarter else 6 * (2 - half)
        yield found.start(), found.end(), end <= known, (year - 1) * 12 + close >= known


def _put_as(name: re.Pattern[str], before: str) -> bool:
    """Whether the words before a figure put it as ``name``: "from the reported 8.3%", but not
    "if the reported ratio rose to 9.0%"."""
    return any(
        not _VERB.search(before, word.end()) and not _ONWARD.search(before, word.end())
        for word in name.finditer(before)
    )


def _read_clause(clause: str, told: bool, reported: Reported | None) -> Iterator[_Read]:
    """Each figure of a clause as the words around it put it: the last verb before it, or else
    the first one after it. ``told`` is how the clause before reads, for one with no verb."""
    placed, sourced = _placed(clause), _SOURCED.search(clause) is not None
    named: dict[int, list[tuple[bool, bool]]] = {}  # each period goes with one figure
    for start, end, ended, ahead in _periods(clause, reported) if reported and placed else ():
        earlier = [n for n, (_, _, stop) in enumerate(placed) if stop <= start]
        later = [n for n, (_, begin, _) in enumerate(placed) if begin >= end]
        between = clause[placed[earlier[-1]][2] : start] if earlier else ""
        for n in earlier[-1:] if _JOINED.match(between) or not later else later[:1]:
            named.setdefault(n, []).append((ended, ahead))
    since = 0
    for n, (figure, start, stop) in enumerate(placed):
        before, after = clause[since:start], clause[stop:]
        since = stop
        source = sourced or _put_as(_SOURCE_NAME, before) or _SOURCE_AFTER.match(after) is not None
        baseline = _put_as(_BASELINE, before) or _BASELINE_AFTER.match(after) is not None
        later_sign = next(_signs(after, "date", "state"), None)
        sign = later_sign if (own := _last_sign(clause[:start], "state")) is None else own
        # An assumption may be stated as it stands ("the discount rate is 9%"), an estimate not.
        stated = later_sign if (own := _last_sign(clause[:start])) is None else own
        periods = named.get(n, [])
        model = next(reversed([*_MODEL_SET.finditer(clause[:start])]), None)
        yield _Read(
            figure,
            told=source or (told if sign is None else sign),
            supposed=reported is not None
            and (stated is False or (stated is None and any(ahead for _, ahead in periods)))
            and not (source or baseline or any(ended for ended, _ in periods)),
            assumed=model is not None
            and not source
            and _last_sign(clause[model.end() : start], "state") is not True,
        )


def _read_figures(sentence: str, reported: Reported | None) -> list[_Read]:
    """Each figure of a sentence as its clause puts it. For ``told``, a clause with no sign takes
    the one before it, and an opening one takes the first sign there is; no clause lends another
    the right to suppose. The cells of a table row are read apart."""
    out: list[_Read] = []
    for cell in sentence.split("|"):
        clauses = [_CITE.sub(" ", clause) for clause in _CLAUSE.split(cell)]
        signs = [True if _SOURCED.search(c) else _last_sign(c, "state") for c in clauses]
        told = next((sign for sign in signs if sign is not None), False)
        for clause, sign in zip(clauses, signs, strict=True):
            out += _read_clause(clause, told, reported)
            told = told if sign is None else sign
    whole = list(figures(sentence))
    if whole == [read.figure for read in out]:
        return out
    return [_Read(figure) for figure in whole]  # a cut between clauses changed a figure


def _ids(body: str, kind: str) -> list[int]:
    return sorted({int(i) for k, i in _CITE.findall(body) if k == kind and i.isdigit()})


def _rule_supports(figure: Figure, rule: Rule) -> bool:
    """The rule's (or a compound's children's) threshold, or a number in its KPI label."""
    values = [abs(r.threshold) for r in (rule, *rule.children)]
    values += [float(n) for n in _LABEL_NUMBER.findall(rule.kpi_name)]
    return any(abs(value - figure.value) <= figure.tolerance + 1e-9 for value in values)


def check(
    store: KernelStore,
    body: str,
    thesis: Thesis | None = None,
    verdicts: Mapping[str, str] | None = None,
    unported: Collection[str] = (),
    *,
    require_case: bool = True,
    reported: Reported | None = None,
) -> tuple[list[GateFailure], list[dict[str, object]]]:
    """Verify every figure in ``body``. Returns failures and the frozen citation list, each
    admitted forward estimate after the sources.

    ``reported`` opens the forward lane. Only a caller that stores the citation list may pass
    it: an estimate admitted with no record cannot be told from a sourced figure later.

    ``verdicts`` maps a rule id to the status ``thesis.check`` stored for this quarter.
    ``unported`` names the case lines whose holding has soft rules the kernel cannot judge
    yet; the sentence stating such a case must say they were not judged. A readout must
    state the case verdict (``require_case``); an Ask answer states it only when it cites it.
    """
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
    failures: list[GateFailure] = []
    estimates: list[dict[str, object]] = []
    for fact_id in fact_ids:
        row = fact_rows.get(fact_id)
        if row is None:
            failures.append(GateFailure(f"[f:{fact_id}]", "", "unknown_citation"))
        elif row["status"] != "admitted":
            failures.append(GateFailure(f"[f:{fact_id}]", "", f"citation_{row['status']}"))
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

    def refusal(read: _Read, sentence: str, cites: Sequence[tuple[str, str]]) -> str | None:
        """Why no cite of the sentence supports the figure, or ``None`` when one does."""
        figure, reason = read.figure, "figure_not_in_cited_source"
        modelled = (read.assumed or not read.told) and (
            sentence.startswith("|") or _OWNER_MODEL.search(sentence) is not None
        )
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
                if modelled and _dcf_supports(figure, dcf_runs.get(int(i), ())):
                    return None
            elif kind == "p" and int(i) in tables:
                found = _table_support(figure, tables[int(i)], sentence)
                if found is None:
                    return None
                reason = found if found == "table_cell_ambiguous" else reason
            elif kind == "p" and int(i) in passage_rows:
                if stated_in(figure, str(passage_rows[int(i)]["text"])):
                    return None
        return reason

    def states_value(figure: Figure, cites: Sequence[tuple[str, str]]) -> bool:
        """Whether a supported figure is a source's value and not a number in a name: the 90 of
        "90-day NPL" is no baseline."""
        if figure.percent_like or figure.scale > 1.0 or not figure.text.isdigit():
            return True
        rows = [
            (fact_rows if kind == "f" else series_rows).get(int(i))
            for kind, i in cites
            if kind in {"f", "s"} and i.isdigit()
        ]
        return any(row is not None and _fact_supports(figure, row, "") for row in rows)

    stated_rules: set[str] = set()
    for sentence, forward in _laned(body):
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
        tag = _ESTIMATE_TAG.match(sentence)
        labelled = tag is not None or (forward and _ESTIMATE_WORD.search(sentence) is not None)
        anchors = [f"[{k}:{i}]" for k, i in cites if labelled and baseline(k, i)]
        grounded = False  # whether the sentence states a baseline as its source does
        unsupported: list[tuple[_Read, str]] = []
        for read in _read_figures(_without_row_labels(sentence, quoted), reported):
            if not cites:
                unsupported.append((read, "uncited_figure"))
            elif reason := refusal(read, sentence, cites):
                unsupported.append((read, reason))
            else:
                grounded = grounded or states_value(read.figure, cites)
        for read, reason in unsupported:
            if anchors and grounded and read.supposed:
                estimates.append(
                    {
                        "cite": " ".join(dict.fromkeys(anchors)),
                        "lane": "forward_estimate",
                        "label": tag[1] if tag else "Forward section",
                        "figure": read.figure.text,
                        "sentence": sentence,
                    }
                )
            else:
                failures.append(GateFailure(read.figure.text, sentence, reason))
    for rule_id in rule_ids:
        if verdicts and rule_id in verdicts and rule_id not in stated_rules:
            failures.append(
                GateFailure(f"[t:{rule_id}]", "", f"verdict_not_stated: {verdicts[rule_id]}")
            )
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
    return failures, [
        *fact_citations,
        *passage_citations,
        *rule_citations,
        *series_citations,
        *estimates,
    ]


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
) -> SaveResult:
    """Gate and store an artifact. Nothing is written when any figure fails. Rule cites are
    checked against the verdicts of ``verdict_period`` (default: the artifact's own quarter;
    a pre-earnings brief cites the last judged quarter), and a forward estimate must look past
    that quarter."""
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
    verdicts, unported = stored_verdicts(store, issuer_id, verdict_period or period_end, thesis)
    reported = Reported(verdict_period or period_end, store.fiscal_year_end_month(issuer_id))
    failures, citations = check(store, body_md, thesis, verdicts, unported, reported=reported)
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
                "model": model,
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
