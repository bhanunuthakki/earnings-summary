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

- A writer may leave a figure to the code: ``{f:<fact id>}`` becomes the stored value with its
  sign, currency, scale and cite (``render_facts``: ``$64.6 billion [f:12]``). A token of no fact
  with a value (``unknown_fact``), of a fact not admitted (``unadmitted_fact``) or of another issuer
  stays as written and is refused.
- Or a calculation on two facts of one issuer in one unit: ``{c:pct(f:12,f:40)}``, ``ratio``,
  ``diff`` or ``pct_change`` (from the second fact to the first) becomes ``24.5% [f:12][f:40]``. The
  gate works such a figure out again from the two facts beside it. One it cannot calculate is refused
  (``invalid_calculation``, ``non_numeric_fact``, ``incompatible_units``, ``division_by_zero``).
- A figure is in the currency written straight against it: its sign (``$38 billion``), a code
  before it (``TWD 989.9 billion``) or a code after it (``50.9% (USD)``). When its cited fact is in
  another one it is refused (``currency_basis_mismatch``), also when the number is right: growth in
  the reporting currency and in US dollars are two figures. ``¥`` is right on yen and yuan. Any other
  mention of a currency is not read, and the text is never changed.
- A text about one issuer (``issuer_id``, which ``save`` always gives) cites no fact of another
  (``issuer_mismatch``). Peers are compared on ``[s:]`` rows.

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
import math
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from kernel import calc, dcf, facts
from kernel.store import KernelStore
from kernel.thesis import CASE, EX_ITEMS_BASIS, UNPORTED_NOTE, Rule, Thesis

GATE_VERSION = "gate-v18"  # v18: {f:<id>} and {c:<op>(f:<id>,f:<id>)} tokens written out by code; only a currency straight against a figure is read, and no label is corrected; v17: a text about one issuer cites no fact of another; v16: a figure's currency label is held against its fact's currency; a DCF run's implied growth; v15: a DCF run's own assumptions, estimates marked [e:<kind>@<period>], forecast years (Year-10); v14: numeric Asian exchange tickers (7974.T, 2330.TW) are not figures; v13: short period labels (Q3-26, Sep-24) and trial phases are not figures; v12: scale headings in statement text, usd_m and usd_b series, amounts and marks in row labels, HTML codes; v11: a 52/53-week filer's verdicts are read at its own quarter end; v10: a look-back window is not a figure; v9: a series key's date digits support no figure; v8: a currency code glued to a number (TWD920) is read; v7: [s:] series cites, ISO dates; v6: accounting-standard names (IAS 34) are not figures; v5: a number in a cited fact's metric name; v4: [t:] verdicts stated once, both one-time bases; v3: table rows
ISSUER_MISMATCH = "issuer_mismatch"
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
_SIGNS = "$€£¥"  # each makes the number after it an amount of money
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
_NUMERIC_TICKER = re.compile(rf"(?<![\w{_SIGNS}.,])\d{{4,6}}\.(?:HK|TW|TWO|T|KS|KQ|SS|SZ)\b")
_NUMBER = re.compile(
    rf"(?<![\w.:\[])(?P<currency>[{_SIGNS}])?"
    r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<dec>\d+))?"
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
    rf"|\(\s*(?:U\.?S\.?)?\s*[{_SIGNS}]\s?(?:in\s+)?(thousand|million|billion)s?\s*\)"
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

    @property
    def relabelled(self) -> list[dict[str, object]]:
        return corrections(self.citations)


def corrections(citations: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    """The sentences whose currency label the code corrected; none since gate-v18."""
    return [c for c in citations if c.get("lane") == "currency_label"]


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
            # each end of "$900.00 [f:1] to $1.2 million [f:2]" has its own cite and scale
            cited = "[f:" in sentence[match.end() : following.start()]
            joined = _RANGE_JOIN.match(text[match.end() : following.start()])
            if joined and not cited and following.group("unit"):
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
        (found.value, float(cell.get("scale") or 1.0) if found.text[0] in _SIGNS else 1.0)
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
    **{code: (code, "(?!)") for code in ("HKD", "KRW", "SEK", "NOK", "AUD", "SGD", "INR", "MXN")},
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


def _per_share(row: sqlite3.Row) -> bool:
    return any(_PER_SHARE.search(str(row[name] or "")) for name in ("unit", "metric_key"))


def _written(row: sqlite3.Row, value: float) -> str:
    """A value of the fact as the gate reads it: ``-$1.25 billion``, ``TWD 12.35``, ``45.2%``."""
    unit = str(row["unit"] or "").strip()
    size, before, after = abs(value), "", ""
    if unit.lower() in _WRITTEN:
        factor, after = _WRITTEN[unit.lower()]
        number = _printed(size * factor, 0 if unit.lower() == "bps" else 1, 2)
    else:
        code = "USD" if unit in _SERIES_SCALE else str(row["currency"] or unit[:3])
        per_share = _per_share(row)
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


_CALC_TOKEN = re.compile(r"\{c:([^{}\n]*)\}")
_CALC = re.compile(r"(pct|ratio|diff|pct_change)\(\s*f:(\d+)\s*,\s*f:(\d+)\s*\)")
_CALC_CITES = re.compile(r" \[f:(\d+)\]\[f:(\d+)\]")


def _counted_in(row: sqlite3.Row) -> tuple[object, ...]:
    """What two facts must share before one is set against the other."""
    unit = str(row["unit"] or "").strip()
    return _WRITTEN.get(unit.lower()) or (unit, row["currency"] or unit[:3], _per_share(row))


def _calculated(op: str, a: sqlite3.Row, b: sqlite3.Row) -> tuple[str, str]:
    """The figure ``op`` gives for two admitted facts, or ``""`` and why there is none."""
    x, y = a["value"], b["value"]
    if a["issuer_id"] != b["issuer_id"]:
        return "", f"{ISSUER_MISMATCH}: [f:{a['id']}] and [f:{b['id']}] are of two issuers"
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y)):
        return "", "non_numeric_fact"
    if _counted_in(a) != _counted_in(b):
        return "", "incompatible_units"
    if op == "diff":  # two percentages differ by percentage points
        return _written(a, x - y).replace("%", " pp"), ""
    if not y:
        return "", "division_by_zero"
    if op == "ratio":
        return f"{x / y:z,.2f}x", ""
    return (f"{x / y * 100:z,.1f}%" if op == "pct" else f"{(x - y) / abs(y) * 100:+z,.1f}%"), ""


def _without_calculations(sentence: str, facts_cited: Mapping[int, sqlite3.Row]) -> str:
    """The sentence with each figure blanked that a calculation on the two facts cited straight
    after it gives, as printed."""
    for cites in _CALC_CITES.finditer(sentence):
        a, b = (facts_cited.get(int(i)) for i in cites.groups())
        if a is None or b is None or not a["status"] == b["status"] == "admitted":
            continue
        for op in ("pct", "ratio", "diff", "pct_change"):
            text, _ = _calculated(op, a, b)
            start = cites.start() - len(text)
            whole = not re.match(rf"[\w.,+{_SIGNS}-]", sentence[max(start - 1, 0) : start])
            if text and whole and sentence.endswith(text, 0, cites.start()):
                sentence = sentence[:start] + " " * len(text) + sentence[cites.start() :]
    return sentence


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
    """``body`` with each ``{f:<id>}`` and ``{c:<op>(f:<id>,f:<id>)}`` token written out from its
    facts, cites included, and the tokens that cannot be, which stay as they are."""
    asked = {token: _CALC.fullmatch(token) for token in _CALC_TOKEN.findall(body)}
    named = {token for token in _FACT_TOKEN.findall(body) if token.isdecimal()}
    named |= {i for found in asked.values() if found for i in found.groups()[1:]}
    rows = {str(row["id"]): row for row in store.facts_by_id(sorted(map(int, named)))}

    def fault(fact_id: str) -> tuple[str, str] | None:
        """Why a fact's value may not be written, with the detail."""
        row = rows.get(fact_id)
        if row is None or row["value"] is None:
            return "unknown_fact", ""
        if foreign := _foreign(store, row, issuer_id):
            return foreign, ""
        return (
            None if row["status"] == "admitted" else ("unadmitted_fact", f"status={row['status']}")
        )

    def calculation(token: str) -> tuple[str, str, str]:
        """The text of a ``{c:}`` token, or ``""``, why there is none and the detail."""
        if (found := asked[token]) is None:
            return "", "invalid_calculation", "use pct, ratio, diff or pct_change(f:<id>,f:<id>)"
        op, *ids = found.groups()
        for i in ids:
            if wrong := fault(i):
                return "", wrong[0], f"f:{i} {wrong[1]}".strip()
        text, reason = _calculated(op, *(rows[i] for i in ids))
        return f"{text} [f:{ids[0]}][f:{ids[1]}]", reason, ""

    shown: dict[str, str] = {}
    failures: list[GateFailure] = []
    for sentence in sentences(body) if "{f:" in body or asked else ():
        for token in dict.fromkeys(_FACT_TOKEN.findall(sentence)):
            if wrong := fault(token):
                failures.append(GateFailure(f"{{f:{token}}}", sentence, *wrong))
            else:
                shown[token] = f"{_written(rows[token], float(rows[token]['value']))} [f:{token}]"
        for token in dict.fromkeys(_CALC_TOKEN.findall(sentence)):
            text, reason, detail = calculation(token)
            if reason:
                failures.append(GateFailure(f"{{c:{token}}}", sentence, reason, detail))
            else:
                shown[token] = text
    for pattern in (_FACT_TOKEN, _CALC_TOKEN):
        body = pattern.sub(lambda found: shown.get(found[1], found[0]), body)
    return body, failures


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
    issuer_id: int | None = None,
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
    """
    body, failures = render_facts(store, body, issuer_id=issuer_id)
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
    for fact_id in fact_ids:
        row = fact_rows.get(fact_id)
        if row is None:
            failures.append(GateFailure(f"[f:{fact_id}]", "", "unknown_citation"))
        elif foreign := _foreign(store, row, issuer_id):
            failures.append(GateFailure(f"[f:{fact_id}]", "", foreign))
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
        stated = _without_calculations(sentence, fact_rows)
        read, stray = _marked(_without_row_labels(stated, quoted))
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
    issuer_id: int | None = None,
) -> tuple[str, list[GateFailure], list[dict[str, object]]]:
    """``check``, with the text it is about: ``body`` with its fact tokens written out.
    ``relabel`` does nothing: no currency label is corrected any more."""
    body, _ = render_facts(store, body, issuer_id=issuer_id)  # ``check`` reports what is left
    failures, citations = check(
        store,
        body,
        thesis,
        verdicts,
        unported,
        require_case=require_case,
        reported=reported,
        issuer_id=issuer_id,
    )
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
    """Gate and store an artifact of one issuer, which cites no other issuer's facts. Nothing is
    written when any figure fails. Rule cites are
    checked against the verdicts of ``verdict_period`` (default: the artifact's own quarter;
    a pre-earnings brief cites the last judged quarter), and an estimate may not be of a period
    that had ended by it. The stored body has the fact tokens of ``body_md`` written out, and the
    row names the model that wrote it (``Written``), or ``model`` when the text does not say.
    ``relabel`` does nothing, as in ``settled``."""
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
