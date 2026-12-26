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

- A figure is in the currency its words give it. ``Revenue growth (USD)`` beside a cite whose
  growth is measured in TWD is refused (``currency_basis_mismatch``), also when the number is
  right: growth in the reporting currency and in US dollars are two figures. The rule reads only
  words attached to the figure (``50.9% in US dollars``, ``USD revenue grew 50.9%``, ``$38
  billion``, a table row's own label), and passes a figure that another cite of its sentence
  states. A figure whose own labels disagree (``TWD989.9 billion (USD)``) is refused too. Words
  that put a clause in a currency (``In US dollars, third quarter revenue ...``) count for its
  figure whatever stands between them.
  ``save(relabel=True)``, a writer's last attempt, corrects such labels instead of refusing the
  text: each one names the cited fact's own currency. A label that another figure may share
  stays, and the one wrong figure is marked as the exception (``50.9% (TWD, not USD)``). The
  citation list records each corrected sentence (``lane: currency_label``).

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

from kernel import calc, dcf, facts
from kernel.store import KernelStore
from kernel.thesis import CASE, EX_ITEMS_BASIS, UNPORTED_NOTE, Rule, Thesis

GATE_VERSION = "gate-v16"  # v16: a figure's currency label is held against its fact's currency; a DCF run's implied growth; v15: a DCF run's own assumptions, estimates marked [e:<kind>@<period>], forecast years (Year-10); v14: numeric Asian exchange tickers (7974.T, 2330.TW) are not figures; v13: short period labels (Q3-26, Sep-24) and trial phases are not figures; v12: scale headings in statement text, usd_m and usd_b series, amounts and marks in row labels, HTML codes; v11: a 52/53-week filer's verdicts are read at its own quarter end; v10: a look-back window is not a figure; v9: a series key's date digits support no figure; v8: a currency code glued to a number (TWD920) is read; v7: [s:] series cites, ISO dates; v6: accounting-standard names (IAS 34) are not figures; v5: a number in a cited fact's metric name; v4: [t:] verdicts stated once, both one-time bases; v3: table rows
_CITE = re.compile(r"\[(f|p|t|s):([A-Za-z0-9_.@-]+)\]")
_ESTIMATE = re.compile(r"\[e:([^\]]*)\]")  # names no source: the figure before it is an estimate
ESTIMATE_KINDS = ("estimate", "scenario")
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
    detail: str = ""  # what the source says instead: "[f:12] is TWD, not USD"


@dataclass
class SaveResult:
    saved: bool
    artifact_id: int | None = None
    reused: bool = False
    failures: list[GateFailure] = field(default_factory=list[GateFailure])
    citations: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    @property
    def relabelled(self) -> list[dict[str, object]]:
        return corrections(self.citations)


def corrections(citations: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    """Each sentence of a citation list whose currency label the code corrected: before, after."""
    return [c for c in citations if c.get("lane") == CURRENCY_LABEL]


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


def _placed(sentence: str) -> list[tuple[Figure, int, int]]:
    """Each number that needs support, and where it starts and ends in the sentence. What is no
    figure is blanked at its full length, so the places hold."""
    text = sentence
    for name in (_ESTIMATE, _CITE, _NUMERIC_TICKER, _PERIOD_OR_PHASE, _ISO_DATE, _WINDOW):
        text = name.sub(lambda found: " " * len(found[0]), text)
    text = _GLUED_CURRENCY.sub(lambda code: code[0][:-1] + " ", text)
    matches = [
        m
        for m in _NUMBER.finditer(text)
        if not _is_year(m)
        and not _FORM.match(text, m.end())  # "10-K", "20-F" are names
        and not _STANDARD.search(text, 0, m.start())
    ]
    out: list[tuple[Figure, int, int]] = []
    for index, match in enumerate(matches):
        unit = match.group("unit")
        if unit is None and index + 1 < len(matches):
            following = matches[index + 1]
            if _RANGE_JOIN.match(text[match.end() : following.start()]) and following.group("unit"):
                unit = following.group("unit")
        out.append((_figure(match, unit), match.start(), match.end()))
    return out


def figures(sentence: str) -> Iterator[Figure]:
    """Numbers that need support, with a range like ``$135-145 billion`` sharing its unit."""
    return (figure for figure, _, _ in _placed(sentence))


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
    for unread in _DCF_UNREAD.get(str(detail.get("engine")), ()):
        held.pop(unread, None)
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
        units = {"per_share", "multiple", "plain", "name"}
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
_ESTIMATE_LABEL = re.compile(r"^(?:[-*+>]\s+)?[*_]{0,2}(?:Estimate|Scenario)[*_]{0,2}:")
_MARK = re.compile(rf"[\s*_]*\[e:({'|'.join(ESTIMATE_KINDS)})(?:@([^\]]*))?\]")
# A range is written with a dash: "8.3% to 9.0%" may start from an actual.
_DASH = re.compile(r"[-\N{NON-BREAKING HYPHEN}\N{EN DASH}]")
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


# --- The currency a figure is said to be in ---------------------------------------------------

CURRENCY_MISMATCH = "currency_basis_mismatch"
CURRENCY_LABEL = "currency_label"  # the lane of a corrected sentence in the citation list
_CURRENCIES = {  # ISO code -> how prose names it; a code is read as it is written, in capitals
    "USD": r"USD|US\$|(?i:u\.?s\.?[- ]dollars?)",
    "TWD": r"TWD|NTD|NT\$|(?i:(?:nt|new taiwan|taiwan)[- ]dollars?)",
    "EUR": r"EUR|\N{EURO SIGN}|(?i:euros?)",
    "DKK": r"DKK|(?i:danish kron(?:er?|or))",
    "CHF": r"CHF|(?i:swiss francs?)",
    "JPY": r"JPY|(?i:(?:japanese )?yen)",
    "BRL": r"BRL|R\$|(?i:(?:brazilian )?reais|brazilian real)",
    "CAD": r"CAD|C\$|(?i:canadian dollars?)",
    "GBP": r"GBP|\N{POUND SIGN}|(?i:pounds? sterling|sterling|british pounds?)",
    "CNY": r"CNY|RMB|(?i:renminbi|(?:chinese )?yuan)",
    **{code: code for code in ("HKD", "KRW", "SEK", "NOK", "AUD", "SGD", "INR", "MXN")},
}
_SYMBOLS = {"$": "USD", "\N{EURO SIGN}": "EUR", "\N{POUND SIGN}": "GBP"}
# The group that matched names the currency, so no other group of these patterns captures.
_NAMED = (
    "(?<![A-Za-z])(?:"
    + "|".join(f"(?P<{code}>{names})" for code, names in _CURRENCIES.items())
    + ")(?![A-Za-z])"
)
_CURRENCY_NAME = re.compile(_NAMED)
_UNNAMED = re.sub(r"\?P<\w+>", "?:", _NAMED)
_OR = r"\s*(?i:and|or|/|versus|vs\.?|against)\s*(?i:in\s+)?"
# "in NT dollars and US dollars, 50.9% and 41.2%": the words do not say which figure is in which.
_PAIRED_BEFORE = re.compile(rf"{_UNNAMED}{_OR}$")
_PAIRED_AFTER = re.compile(rf"{_OR}{_UNNAMED}(?!\s?\d)")
_MEASURE = (  # "third quarter revenue", "net sales": what a currency before a figure can qualify
    r"(?:(?i:denominated|based|reported|quarterly|annual|year[- ]over[- ]year|yoy|y/y|net|total"
    r"|gross|operating|free|revenues?|sales|cash|flow|growth|income|profit|earnings"
    r"|first|second|third|fourth|quarter|half|full|fiscal|year|q[1-4]|h[12]|(?:fy)?20\d\d)[\s-]+)"
)
_MEASURED = rf"{_MEASURE}*"
_MOVED = (  # "rose by about": the words between that and its figure
    r"(?:(?i:was|were|is|of|at|up|down|rose|grew|fell|declined|increased|decreased|climbed"
    r"|jumped|expanded|shrank|accelerated|slowed|reached|hit|came|in|by|to|about|roughly"
    r"|nearly|around|approximately|just|over)\s+)*"
)
_WORD = r"[\w'\N{RIGHT SINGLE QUOTATION MARK}-]+"
_SPAN = (  # "for the third quarter" between what is measured and "rose 50.9%"
    rf"(?i:for|in|during|from|of)\s+(?:(?!(?i:and|but|while|that|which)\b){_WORD}\s+){{1,5}}?"
    r"(?=(?i:was|were|rose|grew|fell|declined|increased|decreased|climbed|jumped|reached|came)\s)"
)
_CURRENCY_BEFORE = (  # each runs up to the figure
    re.compile(rf"{_NAMED}\s?$"),  # "TWD 989.9 billion", "US$38 billion"
    # "USD revenue rose 50.9%", "(USD) - 50.9%", but not "41.2% in USD - 50.9%", nor a currency
    # that is itself the subject: "a weaker euro of 2%", "with a stable euro: growth of 6%"
    re.compile(
        rf"{_NAMED}(?:\)[\s:=-]+|(?<![a-rt-z])[\s:=]+|[\s-](?=[A-Za-z])(?!{_MOVED}$))"
        rf"(?:{_MEASURED}|{_MEASURE}+{_SPAN}){_MOVED}$"
    ),
)
# "in euro markets", "in US dollar-denominated sales": the currency describes the next word, not
# the figure. "in yen", "in yen and", "in US dollars" stand alone.
_DESCRIBES = (
    r"(?:(?<=[a-rt-z])[\s-]+|-)(?!(?i:terms|basis|and|or|but|while|which|as|at|by|for|from|in|on"
    r"|over|to|with|when|this|last|versus|against|compared)\b)[a-z]"
)
# What a correction writes after a figure's own currency when the label must stay: ", not USD".
_DENIED = rf"(?:,\s+not\s+(?P<denied>{_UNNAMED}(?:\s+or\s+{_UNNAMED})*))?"
_CURRENCY_AFTER = (  # each starts where the figure ends
    re.compile(  # "50.9% (USD)", "50.9% [f:1] (USD)", "50.9% (TWD, not USD)"
        r"\s*(?:\[[a-z]:[^\]]*\]\s*)*"
        rf"(?P<tag>\(\s*{_NAMED}(?:[\s-]+(?i:terms|basis|growth))?{_DENIED}\s*\))"
    ),
    re.compile(rf"\s?{_NAMED}(?=\s*(?:$|[\[.,;|)]|(?i:growth|terms|basis|revenue|sales)\b))"),
    # "50.9% year over year [f:1] in US dollars", but not where the words introduce another figure:
    # "50.9% [f:1] (in US dollars, 41.2% [p:1])", "50.9% [f:1], in US dollars growth was 41.2%".
    re.compile(
        r"[\s,]*(?:(?i:growth|year[- ]over[- ]year|yoy|y/y|higher|lower|on the year"
        r"|from a year (?:earlier|ago))[\s,]*)*(?:\[[a-z]:[^\]]*\]\s*)*"
        r"(?:\((?!(?:\[[^\]]*\]|[^)\[\d])*\d))?"  # a parenthesis with no figure of its own
        r"(?i:(?:(?:when\s+)?(?:measured|expressed|stated|reported)\s+)?in"
        r"|on\s+an?(?=\s[^,;()\[\]\d]{2,30}?[\s-](?:terms|basis)\b))\s+"
        rf"{_NAMED}(?!{_DESCRIBES})(?:[\s-]+(?i:terms|basis))?+"
        rf"(?![\s,:=]*(?:(?i:an?|the|its|it|that)\s+)?{_MEASURED}{_MOVED}"
        rf"(?:{_UNNAMED}\s?|[$\u20ac\u00a3])?\d)"
        r"(?![\s,]+(?:(?!(?i:and|or|but|while|which)\b)\w+\s+){0,3}"
        r"(?i:was|were|is|rose|grew|fell|came)\b)"
    ),
)
# Words that say which currency a clause speaks in ("in US dollars", "(USD)", "on a USD basis") put
# its figure in it whatever stands between them (``_spoken``, ``_standing``).
_TERMS = re.compile(r"[\s-]+(?:terms|basis)\b", re.IGNORECASE)
_RESTATED = r"(?:converted|translated|restated)\s+(?:in)?to"
_SPOKEN = re.compile(rf"\b(?:in|{_RESTATED})\s+$", re.IGNORECASE)
# "in USD contracts": as _DESCRIBES, after a code too, but not "in USD we expect", "in USD revenue".
_QUALIFIES = re.compile(
    r"-(?!(?i:terms|basis)\b)[a-z]|\s+denominated\b"
    rf"|(?<![s$])\s+(?!{_MEASURE}|(?i:terms|basis|and|or|but|while|which|as|at|by|for|from"
    r"|in|on|over|to|with|when|this|last|versus|against|compared|we|our|it|its|the|an?|management"
    r"|was|were|is|rose|grew|fell|came)\b)[a-z]"
)
_NOT_SPOKEN = re.compile(  # "bills most customers in USD", "weakness in yen", "not in US dollars"
    r"\b(?:not|than|instead\s+of|unlike|weakness|strength|moves?|swings?|billed|billing|invoiced"
    r"|invoicing|priced|pricing|denominated|settled|issued|borrowed|charged|traded|trading|listed"
    r"|sold|paid|paying|(?:bills?|invoices?|prices?|settles?|borrows?|charges?|trades?|sells?"
    rf"|pays?)(?:\s+{_WORD}){{0,3}})\s+(?:in|on\s+an?)\s+$",
    re.IGNORECASE,
)
_OPENS = re.compile(  # "In US dollars, ...", "Revenue, in US dollars, ...": leads to a figure
    r"(?:^\W*|[,;:(\N{EN DASH}\N{EM DASH}]\s*)(?:(?:when\s+)?"
    rf"(?:(?:(?:measured|expressed|stated|reported)\s+)?(?:in|on\s+an?)|{_RESTATED})\s+)?$",
    re.IGNORECASE,
)
_CLOSES = re.compile(r"(?:[\s-]+(?:terms|basis))?\s*\)", re.IGNORECASE)
_ASIDE = re.compile(  # "50.9% last quarter, in US dollars, beating the 41.2% guide": leads to none
    r"\W*(?:\w+ing|helped|driven|led|compared|against|versus|above|below|ahead|well)\b",
    re.IGNORECASE,
)
# Where another clause starts, on the way from such words to a figure after or before them. Words
# that lead to a figure hold past an "and": "In US dollars, revenue, profit, and cash flow grew".
_TURN = r";|\b(?:but|while|whereas|although|though|because)\b|,\s+yet\b"
_TURNS_LED = re.compile(_TURN, re.IGNORECASE)
_TURNS_AHEAD = re.compile(
    rf"{_TURN}|^\s+(?:and|or)\b|,\s+(?:and|or|so)\b|\b(?:and|or)\s+(?:its|it|they|we)\b",
    re.IGNORECASE,
)
_TURNS_BACK = re.compile(  # not "50.9% in Asia and Europe in US dollars"
    rf"{_TURN}|,\s+(?:and|or|so)\b"
    rf"|\b(?:and|or)\s+(?:(?:in|on|its|the|it|they|we|also)\b|{_MEASURE})",
    re.IGNORECASE,
)
_ALSO_MOVED = re.compile(  # "US$52.3 billion, up 50.9%": in the same words' currency
    rf"[\s,(]*(?i:up|down|an?\s+(?:rise|gain|increase|decline|drop)\s+of)\s+{_MOVED}"
)
# "in US dollars and operating cash flow 21.5%": a figure after a label that may share it.
_SHARES_LABEL = re.compile(
    rf"(?:[\s-]+(?i:terms|basis))?\s*(?:,?\s*(?i:and|or)\b|,\s*{_MEASURED}{_MOVED}$)"
)
# Beside a label on the figure itself, these name another thing: "US dollar-denominated sales were
# TWD989.9 billion" and, with another currency on the figure, a rate: "USD rose to TWD32.5".
_BILLED = re.compile(r"[\s-]+denominated\b", re.IGNORECASE)
# Neither is the end of another figure: "41.2% in US dollars to TWD989.9 billion".
_RATE = re.compile(rf"(?:(?<![Ii]n\s){_UNNAMED}\s+(?=[a-z]){_MOVED}|{_UNNAMED}\s+to\s+)$")
_TWICE = re.compile(r"\b([A-Z]{3}) \1(?=\d)")  # "USD $989.9 billion" corrected
_TOLD = re.compile(r"\[f:(\d+)\] is ([A-Z]{3}), not ([A-Z]{3})")
Span = tuple[int, int]
Fix = tuple[int, int, str]  # the span of a sentence to replace, and what with
Fixes = dict[str, list[tuple[Fix, str]]]  # sentence -> its corrections, each with the fact's cite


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


def _named_at(found: re.Match[str]) -> tuple[str, Span]:
    """The currency a pattern found, and where it is named."""
    code = next(code for code in _CURRENCIES if found[code])
    return code, found.span(code)


def _blanked(text: str, span: Span) -> str:
    """``text`` without the label at ``span`` and its brackets, every other place kept."""
    a, b = span
    if text[a - 1 : a] == "(" and text[b : b + 1] == ")":
        a, b = a - 1, b + 1
    return text[:a] + " " * (b - a) + text[b:]


def _labels_after(sentence: str, end: int, last: int) -> list[tuple[str, Span]]:
    """The labels that follow the figure ending at ``end``, in the text up to ``last``."""
    out: list[tuple[str, Span]] = []
    text = sentence[:last]
    while found := next(filter(None, (p.match(text, end) for p in _CURRENCY_AFTER)), None):
        code, span = _named_at(found)
        if not _PAIRED_AFTER.match(sentence, span[1]):
            out.append((code, span))
        text = _blanked(text, span)
    return out


def _cell(row: str, start: int, end: int) -> Span:
    """Where the table cell around a place of ``row`` starts and ends."""
    last = row.find("|", end)
    return row.rfind("|", 0, start) + 1, last if last >= 0 else len(row)


def _attached(sentence: str, start: int, end: int, money: bool) -> list[tuple[str, Span]]:
    """The labels a figure has in its own sentence or table cell."""
    row = sentence.startswith("|")
    first, last = _cell(sentence, start, end) if row else (0, len(sentence))
    said: list[tuple[str, Span]] = []
    if money and (symbol := _SYMBOLS.get(sentence[start])):
        said.append((symbol, (start, start + 1)))
    said += _labels_after(sentence, end, last)
    loose: list[tuple[str, Span]] = []  # another figure's or thing's, when this one has its own
    text = sentence[first:start]
    for pattern in _CURRENCY_BEFORE[0 if money else 1 :]:
        while found := pattern.search(text):
            code, (a, b) = _named_at(found)
            span = (first + a, first + b)
            if pattern is not _CURRENCY_BEFORE[0]:
                if _PAIRED_BEFORE.search(text[:a]):
                    break
                earlier = [e for _, s, e in _placed(sentence) if first <= s and e <= span[0]]
                others = [label for e in earlier for label in _labels_after(sentence, e, last)]
                rate = _RATE.search(text) and any(code != own for own, _ in said)
                if rate or _BILLED.match(text, b) or (code, span) in others:
                    loose.append((code, span))
                    break
            said.append((code, span))
            text = _blanked(text, (a, b))
    return said or loose


def _row_labels(row: str, start: int, end: int, money: bool) -> list[tuple[str, Span]]:
    """Where the row label names the currency of the figure at ``start``. A cell that names another
    one is an exception to the label, unless the label covers no other figure of the row."""
    labels = [_named_at(m) for m in _CURRENCY_NAME.finditer(row, 0, max(row.find("|", 1), 0))]
    codes = {code for code, _ in labels}
    if len(codes) != 1:
        return []

    def named(a: int, b: int, money: bool) -> tuple[set[str], set[str]]:
        """The currencies of the figure at ``a``, and those its cell names besides."""
        first, last = _cell(row, a, b)
        return {c for c, _ in _attached(row, a, b, money)}, currencies_named(row[first:last])

    own, cell = named(start, end, money)
    if own | cell <= codes:
        return labels
    rest = [named(a, b, not f.percent_like) for f, a, b in _placed(row) if a > labels[-1][1][1]]
    return [] if any(not own or codes <= own | cell for own, cell in rest) else labels


def _spoken(sentence: str) -> Iterator[tuple[str, Span]]:
    """Each place a sentence names a currency as the one it speaks in, not as a thing ("a weaker
    US dollar", "bills in USD") or as one of a pair ("USD against TWD")."""
    for found in _CURRENCY_NAME.finditer(sentence):
        before, end = sentence[: found.start()], found.end()
        if (
            _PAIRED_BEFORE.search(before)
            or _PAIRED_AFTER.match(sentence, end)
            or _NOT_SPOKEN.search(before)
        ):
            continue
        bracketed = before.rstrip().endswith("(") and _CLOSES.match(sentence, end)
        named = _SPOKEN.search(before) and not _QUALIFIES.match(sentence, end)
        if bracketed or named or _TERMS.match(sentence, end):
            yield _named_at(found)


def _standing(sentence: str, start: int, end: int) -> list[tuple[str, Span]]:
    """The labels that stand apart from the figure, or the range, at ``start`` and are attached to
    no other: "In US dollars, third quarter revenue grew 50.9%", "50.9% in the quarter (USD)". Each
    counts for one figure of its clause: the next one when it leads to it, else the one before."""
    first, last = _cell(sentence, start, end) if sentence.startswith("|") else (0, len(sentence))
    spoken = [label for label in _spoken(sentence) if first <= label[1][0] < last]
    if not spoken:
        return []
    placed = [
        (figure, a, b, _attached(sentence, a, b, not figure.percent_like))
        for figure, a, b in _placed(sentence)
        if first <= a < last
    ]
    taken = {label for *_, said in placed for label in said}
    placed = [  # a bare count ("the top 10 customers") is in no currency
        (f, a, b, said)
        for f, a, b, said in placed
        if said or f.percent_like or f.scale > 1 or f.tolerance < 0.5
    ]
    out: list[tuple[str, Span]] = []
    for code, (a, b) in spoken:
        if (code, (a, b)) in taken:
            continue
        leads = _OPENS.search(sentence[:a]) and not _CLOSES.match(sentence, b)
        ahead = [(s, e, said) for _, s, e, said in placed if s >= b]
        turns = _TURNS_LED if leads else _TURNS_AHEAD
        if ahead and turns.search(sentence[b : ahead[0][0]]):
            ahead = []
        behind = [(s, e) for _, s, e, _ in placed if e <= a][-1:]
        if behind and _TURNS_BACK.search(sentence[behind[0][1] : a]):
            behind = []
        if behind and not (ahead and leads and not _ASIDE.match(sentence, b)):
            covered = behind
        else:
            covered = [(s, e) for s, e, _ in ahead[:1]]
            for s, e, said in ahead[1:]:
                between = _CITE.sub("", sentence[covered[-1][1] : s])
                if said or not _ALSO_MOVED.fullmatch(between):
                    break
                covered.append((s, e))
        if any(start <= s and e <= end for s, e in covered):
            out.append((code, (a, b)))
    return out


def _said_currency(sentence: str, start: int, end: int, money: bool) -> dict[str, list[Span]]:
    """Each currency the words of a figure put it in, and every place they name it: those attached
    to it, and those that stand apart in its clause (``_standing``). In a table row the row label
    counts too (``_row_labels``). A currency the figure is said not to be in ("(TWD, not USD)") is
    left out."""
    said = _attached(sentence, start, end, money) + _standing(sentence, start, end)
    if sentence.startswith("|"):
        said += _row_labels(sentence, start, end, money)
    tag = _CURRENCY_AFTER[0].match(sentence, end)
    denied = currencies_named(tag["denied"] or "") if tag else set[str]()
    out: dict[str, list[Span]] = {}
    for code, span in dict.fromkeys(said):
        if code not in denied:
            out.setdefault(code, []).append(span)
    return out


def rate_currency(text: str, low: float, high: float | None = None) -> str | None:
    """The currency a source text puts the percentage ``low``, or the range ``low`` to ``high``,
    in. Only words attached to the figure count: one that is just mentioned ("two points of
    tailwind from the euro") is not its currency. None when the text gives no one answer."""
    wanted = [abs(value) for value in (low, high) if value is not None]
    said: set[str | None] = set()
    for sentence in sentences(text):
        placed = _placed(sentence)
        for n in range(len(placed) - len(wanted) + 1):
            run = placed[n : n + len(wanted)]
            if not all(
                figure.percent_like and _matches(figure, value)
                for (figure, _, _), value in zip(run, wanted, strict=True)
            ):
                continue
            start, end = run[0][1], run[-1][2]
            said |= {*_said_currency(sentence, start, end, money=False)} or {None}
    return said.pop() if len(said) == 1 else None


def _may_share(sentence: str, label: Span, mine: Span, other: Figure, place: Span) -> bool:
    """Whether the currency named at ``label``, which the figure at ``mine`` takes, may be read
    as that of the ``other`` figure too. In doubt it may."""
    said = _said_currency(sentence, *place, money=not other.percent_like)
    spans = [span for named in said.values() for span in named]
    if label in spans:
        return True
    if any(span != (place[0], place[0] + 1) for span in spans):
        return False  # words of its own; a bare "$" may still lean on this label
    (a, b), (start, end) = label, mine
    if sentence.startswith("|") and "|" in sentence[min(b, place[1]) : max(a, place[0])]:
        return a < sentence.find("|", 1)  # a row label covers every cell
    between = sentence[b:start] if a < start else sentence[end:a]
    if not _CITE.sub("", between).strip(" ("):  # "US$38 billion", "38 billion USD", "50.9% (USD)"
        return False
    if a < start:  # "In US dollars, revenue grew 50.9% and operating cash flow 21.5%"
        return place[0] > b
    if place[1] <= a:  # "Operating cash flow grew 21.5% and revenue 50.9% in US dollars"
        return ";" not in sentence[place[1] : start]
    return _SHARES_LABEL.match(_CITE.sub("", sentence[b : place[0]])) is not None


def relabelled(body: str, fixes: Fixes) -> tuple[str, list[dict[str, object]]]:
    """``body`` with the corrections ``check`` found for its currency labels, and a record of
    each corrected sentence. Figures and cites stay: the fact says which currency it is in."""
    fixed: dict[str, str] = {}
    for sentence, found in fixes.items():
        text = sentence
        for a, b, words in sorted({fix for fix, _ in found}, reverse=True):
            text = text[:a] + words + text[b:]
        fixed[sentence] = _TWICE.sub(r"\1 ", text)
    lines: list[str] = []
    for line in body.split("\n"):
        out, at = "", 0
        for sentence in sentences(line):
            start = line.index(sentence, at)
            out += line[at:start] + fixed.get(sentence, sentence)
            at = start + len(sentence)
        lines.append(out + line[at:])
    return "\n".join(lines), [
        {
            "cite": " ".join(dict.fromkeys(cite for _, cite in fixes[before])),
            "lane": CURRENCY_LABEL,
            "before": before,
            "after": after,
        }
        for before, after in fixed.items()
    ]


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
    fixes: Fixes | None = None,
) -> tuple[list[GateFailure], list[dict[str, object]]]:
    """Verify every figure in ``body``. Returns failures and the frozen citation list, each
    admitted estimate after the sources.

    ``reported`` lets marked estimates in. Only a caller that stores the citation list may pass
    it: that list is the record of what was taken on the analyst's word.

    ``verdicts`` maps a rule id to the status ``thesis.check`` stored for this quarter.
    ``unported`` names the case lines whose holding has soft rules the kernel cannot judge
    yet; the sentence stating such a case must say they were not judged. A readout must
    state the case verdict (``require_case``); an Ask answer states it only when it cites it.
    ``fixes`` is filled with the correction of each currency label refused (``relabelled``).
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
                if _dcf_supports(figure, dcf_runs.get(int(i), ())):
                    return None
            elif kind == "p" and int(i) in tables:
                found = _table_support(figure, tables[int(i)], sentence)
                if found is None:
                    return None
                reason = found if found == "table_cell_ambiguous" else reason
            elif (
                kind == "p"
                and int(i) in passage_rows
                and stated_in(figure, str(passage_rows[int(i)]["text"]))
            ):
                return None
        return reason

    bases = calc.basis_currencies(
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

    def known_in(
        currency: str, figure: Figure, sentence: str, cites: Sequence[tuple[str, str]]
    ) -> bool:
        """Whether a label may name ``currency`` over the figure: only facts state it, each in
        that currency or, like a margin, in none. A passage's or a price's currency is not known."""
        held = [
            int(i)
            for k, i in cites
            if k == "f" and i.isdigit() and int(i) in fact_rows
            if _fact_supports(figure, fact_rows[int(i)])
        ]
        rest = [c for c in cites if c not in {("f", str(i)) for i in held}]
        return (
            bool(held)
            and all(
                bases.get(i) == currency
                or not calc.currency_sensitive(
                    str(fact_rows[i]["metric_key"]), fact_rows[i]["unit"]
                )
                for i in held
            )
            and unsupported(figure, sentence, rest) not in {None, "table_cell_ambiguous"}
        )

    def mislabelled(sentence: str, cites: Sequence[tuple[str, str]]) -> Iterator[GateFailure]:
        """Each figure said to be in a currency its fact is not in, also beside the right one. A
        figure with one currency that any other cite of the sentence states is left alone: that
        cite may be the one in that currency."""
        based = [int(i) for k, i in cites if k == "f" and i.isdigit() and int(i) in bases]
        placed = _placed(sentence) if based else []
        for figure, start, end in placed:
            held = [i for i in based if _fact_supports(figure, fact_rows[i])]
            if not held or _MARK.match(sentence, end):
                continue
            money = any(fact_rows[i]["unit"] not in calc.PROPORTIONS for i in held)
            said = _said_currency(sentence, start, end, money)
            wrong = sorted(said.keys() - {bases[i] for i in held})
            if not wrong:
                continue
            rest = [c for c in cites if c not in {("f", str(i)) for i in held}]
            stated = unsupported(figure, sentence, rest) in {None, "table_cell_ambiguous"}
            if stated and len(said) == 1:
                continue
            own = bases[held[0]]
            told = f"[f:{held[0]}] is {own}, not {wrong[0]}"
            if fixes is not None:
                others = [
                    (other, (a, b))
                    for other, a, b in placed
                    if a != start and not known_in(own, other, sentence, cites)
                ]
                found: list[Fix] = []
                shared: set[str] = set()
                for code, span in [(name, span) for name in wrong for span in said[name]]:
                    if any(_may_share(sentence, span, (start, end), *other) for other in others):
                        shared.add(code)
                    else:
                        found.append((*span, own))
                # Words that still speak in the wrong currency, and are no other figure's.
                taken = [span for spans in said.values() for span in spans]
                for other, a, b in placed:
                    named = _said_currency(sentence, a, b, not other.percent_like)
                    taken += [span for spans in named.values() for span in spans]
                shared |= {c for c, span in _spoken(sentence) if c in wrong and span not in taken}
                if shared:  # that label stays, and the figure says it is the exception
                    words = f"({own}, not {' or '.join(sorted(shared))})"
                    if tag := _CURRENCY_AFTER[0].match(sentence, end):
                        a, b = tag.span("tag")
                        found = [fix for fix in found if not a <= fix[0] < b] + [(a, b, words)]
                    else:
                        found.append((end, end, f" {words}"))
                fixes.setdefault(sentence, []).extend((fix, f"[f:{held[0]}]") for fix in found)
            yield GateFailure(figure.text, sentence, CURRENCY_MISMATCH, told)

    stated_rules: set[str] = set()
    for sentence, line, forward in _laned(body):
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


def settled(
    store: KernelStore,
    body: str,
    thesis: Thesis | None = None,
    verdicts: Mapping[str, str] | None = None,
    unported: Collection[str] = (),
    *,
    require_case: bool = True,
    reported: Reported | None = None,
    relabel: bool = False,
) -> tuple[str, list[GateFailure], list[dict[str, object]]]:
    """``check``, with the text it is about. ``relabel`` corrects a wrong currency label
    (``relabelled``) and checks the text again: for a writer's last attempt, so a label alone
    never loses a finished text. The citation list then ends with what was corrected."""

    def checked(
        text: str, fixes: Fixes | None = None
    ) -> tuple[list[GateFailure], list[dict[str, object]]]:
        return check(
            store,
            text,
            thesis,
            verdicts,
            unported,
            require_case=require_case,
            reported=reported,
            fixes=fixes,
        )

    fixes: Fixes = {}
    failures, citations = checked(body, fixes)
    if relabel and fixes:
        body, corrected = relabelled(body, fixes)
        failures, citations = checked(body)
        citations += corrected
    return body, failures, citations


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
    relabel: bool = False,
) -> SaveResult:
    """Gate and store an artifact. Nothing is written when any figure fails. Rule cites are
    checked against the verdicts of ``verdict_period`` (default: the artifact's own quarter;
    a pre-earnings brief cites the last judged quarter), and an estimate may not be of a period
    that had ended by it. ``relabel`` is that of ``settled``: the stored body may then differ from
    ``body_md`` in a currency label, and the result says where (``relabelled``)."""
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
    body_md, failures, citations = settled(
        store, body_md, thesis, verdicts, unported, reported=reported, relabel=relabel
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
