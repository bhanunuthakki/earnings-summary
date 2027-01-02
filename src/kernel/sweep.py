"""``sweep.run``: disclosure changes found in code, kept as ``alerts`` the owner can dismiss.

The detectors of legacy ``run_disclosure_change_sweep``; all but the tone score are code.
Each alert says what changed with the source's own words and cites it, so it reads on its own:

- ``metric_discontinued``: an XBRL tag in the latest companyfacts snapshot that stopped
  appearing in the issuer's filings for longer than its own longest earlier gap (annual and
  quarterly filings counted apart). A tag continues when another rung of its facts ladder, a
  new tag with matching label words or a new tag with an equal value for the same period
  carries it on; that is a rename, not a finding. A stop is kept only for a material tag: an
  owner KPI, a facts-ladder or release line, or a segment or revenue line. The alert gives the
  label, the last value and period (``[f:]`` when the kernel holds it) and how long it ran.
- ``definition_changed``: a material line (an owner KPI, a thesis-rule input, a facts-ladder
  or release line, a segment or revenue line) whose earlier figure one of the issuer's last
  eight filings restates by more than 1% (``restated``: one alert per filing, the largest
  moves quoted; a share split or a return to the first value is not one), or a filing
  sentence saying a material measure was redefined ("the definition of free cash flow has
  been updated"). It replaces the reader's unfiltered same-tag restatement table. Segment
  recasts stay with ``segments.record_breaks``.
- ``item_added`` / ``item_removed`` / ``item_reworded``: an annual-report item new, gone or cut
  to a short statement, or a quarter or more of its wording new, against the prior annual
  report. Each names the item's title and quotes the source: a removed item's opening
  sentences, a rewording's most consequential added and removed sentences (the longest novel
  ones with a figure, a risk or outlook word or a named product or regulator). Boilerplate
  ("None", "Not applicable", a proxy cross-reference) is never a finding, nor is an item the
  SEC reserved or a Part III item moved to the proxy statement (``no_content``). Risk factors
  and MD&A belong to ``section_similarity_shift``.
- ``executive_speaker_change``: on complete transcripts only (question and answer turns
  held), an executive who answered on each of the two calls before the latest and does not
  speak on it, or one who answers on the latest and spoke on neither call before.
- ``transcript_topic_disappeared``: an owner-curated KPI named on each of the two calls before
  the latest and not on the latest.
- ``guidance_withdrawn`` / ``guidance_resumed``: management claims (``commitments``) stopped
  for longer than the issuer's own longest earlier gap, with four or more guided quarters on
  file; three or more other held names stopping in the same window make it a wave. The MD&A
  lane does the same over capitalized Outlook, Guidance and Forecast phrases.
- ``section_similarity_shift``: risk factors or MD&A whose word overlap with the prior filing
  of the same form changed more than 80% of the other held names' filings for that quarter
  (three or more peers). Cohen, Malloy and Nguyen (2020, "Lazy Prices") found that 10-K and
  10-Q text changes predict returns, most of all in risk factors.
- ``abnormal_tone_shift``: an executive's answer tone (Q&A only: Price, Doran, Peterson and
  Bliss 2012 found answers more informative than prepared remarks), scored by an LLM against a
  written rubric (``score_tone``, one call per call transcript), less the book-wide
  least-squares fit on the published EPS surprise. The baseline is the executive's own mean
  residual over the earlier calls on file (Davis, Ge, Matsumoto and Zhang 2015: managers keep a
  personal tone style). A move of 0.35 or more is a finding; under ten book observations or
  without a surprise, no shift is claimed. A rise is worded as a caution: Huang, Teoh and Zhang
  (2014) found tone above what fundamentals explain predicts weaker later earnings and returns.
  Re-scoring the same call moved a score by 0.06 on average and 0.2 at most (2026-11, 34
  answers), so 0.35 sits above the scorer's own noise.
- ``non_answer_rise``: refusals to answer ("not going to comment", "too early to say", "we
  don't guide to" ...), counted in code per executive per call, rising against the
  executive's own history (Hollander, Pronk and Roelofsen 2010; Gow, Larcker and Zakolyukina
  2021 link non-answers to worse news).

These effects are modest and noisy, found across thousands of firms. For one name an alert is
a prompt to read the source, not a trade signal; ``DEFINITIONS`` says so beside each kind.

Each alert body starts with a stable sentence, cites its evidence (``[f:]``, ``[d:]`` or
``[p:]``) and ends with ``[q:<period end>]``, the quarter it belongs to. A finding already
stored is not added again, and a dismissed one stays dismissed. ``hygiene`` ends each pass: it
closes cut kinds, rows from before the mark, item alerts today's rules would not raise, alerts
past ``EXPIRE_DAYS`` and those a newer quarter's alert of the same kind replaces. A
``definition_changed`` alert is the only record of a restated or redefined measure, so it stays
open until the owner dismisses it. Views read alerts through ``grouped``: ranked by ``rank``,
five per name and quarter before a "more" fold.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import itertools
import json
import re
import sqlite3
import statistics
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any, NamedTuple, cast

import requests

from kernel import acquire, extract, market, thesis
from kernel.filings import SWEEP_SECTIONS, form_layout
from kernel.store import KernelStore

ANNUAL_FORMS = {"10-K", "20-F", "40-F", "10-K/A", "20-F/A"}
QUARTERLY_FORMS = {"10-Q", "10-Q/A", "6-K"}
RECENT_FILINGS = 8  # a stop older than two years of filings is history, not news
RESTATED_SHARE = 0.01  # a restated comparative past 1% (backtest 2026-11-30, PR body)
RESTATED_SHOWN = 3  # restated lines quoted in one alert, largest change first
MIN_APPEARANCES = 6
SAME_LABEL, SAME_VALUE = 0.6, 0.001  # label-word overlap and relative value gap of a rename
SHINGLE = 8
NEW_SHARE = 0.35  # most items change 5-25% a year; past a third is a rewrite
MIN_SHINGLES = 300  # short items (Other information) change wholesale every year
NUMBERS_ITEMS = {"8", "15", "16", "18", "19"}  # statements and exhibits: facts cover them
PARSED_SHARE = 0.8  # fewer items than this share of the other filing's is a parse gap
SHORT_ITEM = extract.MIN_SECTION  # characters: under this an item is a short statement
CUT_SHARE = 0.5  # an item cut short keeps at most this share of its earlier length
QUOTE_CHARS = 280
TOPIC_CALLS = 2  # calls in a row that named the KPI before the silent one
GUIDED_MIN, SILENT_MIN, WAVE_OTHERS = 4, 2, 3
TOP_CHANGE, MIN_PEERS = 0.8, 3
TONE_SHIFT, TONE_MIN_OBS, TONE_CHARS, SURPRISE_CAP = 0.35, 10, 2500, 50.0
CALL_TURNS = 20  # fewer turns: a summary or prepared-remarks copy, not the whole call
SPEAKER_TURNS = 3  # answer turns that make an executive (an analyst's follow-up is two)
TONE_PROMPT = "kernel-tone@2"
NON_ANSWER_MIN, NON_ANSWER_RISE = 3, 2  # a rise: at least three, two above the own mean
VIEW_CAP = 5  # alerts shown per name and quarter before the "more" fold
EXPIRE_DAYS = 180  # an open alert older than about two quarters is history
RESERVED_ITEMS = {"Part II Item 6"}  # Selected Financial Data, which the SEC removed in 2021
PROXY_ITEMS = {f"Part III Item {n}" for n in range(10, 15)}  # a 10-K may leave to its proxy
HIDDEN = {"disclosure:analyst_roster_change", "disclosure:metric_relabeled"}  # cut kinds
ITEM_KINDS = {"disclosure:item_added", "disclosure:item_removed"}  # rechecked by ``hygiene``
REWRITTEN = {  # kinds whose stored rows before the [q:] rewrite are superseded by the new text
    "disclosure:metric_discontinued",
    "disclosure:item_added",
    "disclosure:item_removed",
    "disclosure:item_reworded",
    "disclosure:section_similarity_shift",
    "disclosure:abnormal_tone_shift",
    "disclosure:executive_speaker_change",
}
_LIMIT = (
    " The effect is modest and noisy across thousands of firms: for one name it is a prompt "
    "to read the source, not a trade signal."
)
DEFINITIONS = {
    "metric_discontinued": "A material XBRL line (an owner KPI, a facts-ladder or release "
    "line, or a segment or revenue line) that stopped being filed for longer than its own "
    "longest earlier gap, with no renamed tag carrying it on. Renames and label edits are "
    "not shown.",
    "definition_changed": "A material line (an owner KPI, a thesis-rule input, a facts-ladder "
    "or release line, or a segment or revenue line) whose earlier figure a newer filing "
    "restates by more than 1%, or that a filing says has a new definition. Comparisons across "
    "the change are not like for like.",
    "item_added": "An annual-report item that is new against the prior annual report, "
    "quoted from its opening.",
    "item_removed": "An annual-report item that is gone, or cut to a short statement, "
    "against the prior annual report; the quote is what the prior report said.",
    "item_reworded": "An annual-report item (not risk factors or MD&A) with a third or more "
    "of its wording new, and the most consequential sentences added and removed.",
    "executive_speaker_change": "An executive who answered analysts on each of the two "
    "calls before the latest and does not speak on it, or a new one who answers on the "
    "latest. Only complete transcripts count; an absence can be a schedule matter.",
    "transcript_topic_disappeared": "An owner KPI named on each of the two calls before the "
    "latest and not on the latest.",
    "guidance_withdrawn": "Management gave no guidance for longer than its own longest "
    "earlier gap, after four or more guided quarters.",
    "guidance_resumed": "Management gave guidance again after a stop longer than its own "
    "longest earlier gap.",
    "section_similarity_shift": "Risk factors or MD&A whose wording changed more than 80% "
    "of the other held names' filings that quarter. Cohen, Malloy and Nguyen (2020, Lazy "
    "Prices) found such changes predict returns, most in risk factors." + _LIMIT,
    "abnormal_tone_shift": "What is scored: each executive's answers to analysts (not "
    "prepared remarks), judged by an LLM from -1 (evasive, hedged) to +1 (specific, "
    "committal) on language, not results. Baseline: the executive's own earlier calls, after "
    "removing what the book-wide EPS surprise explains. A shift is 0.35 or more on that "
    "scale. A rise is a caution: tone above what results explain has preceded weaker later "
    "earnings (Huang, Teoh and Zhang 2014)." + _LIMIT,
    "non_answer_rise": "What is counted: phrases where an executive declines to answer "
    '("not going to comment", "too early to say", "we don\'t guide to"), found in code per '
    "call. Baseline: the executive's own earlier calls. A rise is three or more and two above "
    "that mean. Non-answers have been linked to worse news (Hollander, Pronk and Roelofsen "
    "2010; Gow, Larcker and Zakolyukina 2021)." + _LIMIT,
}
_RANK = {
    "disclosure:definition_changed": 2,
    "disclosure:guidance_withdrawn": 2,
    "disclosure:abnormal_tone_shift": 3,
    "disclosure:non_answer_rise": 3,
    "disclosure:executive_speaker_change": 5,
    "disclosure:transcript_topic_disappeared": 6,
}
_WORD = re.compile(r"[a-z0-9]+")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_STOP = {"and", "of", "the", "for", "to", "from", "with", "in", "on", "by", "at", "a", "an"}
_STOP |= {"per", "or", "net", "total", "other", "member", "amount", "value"}
_LABEL_NOTE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_GENERIC = {"net", "gross", "current", "cash", "total", "other", "revenue", "income", "margin"}
_GENERIC |= {"growth", "value", "expense", "expenses", "assets", "liabilities", "balance"}
_SEGMENT = re.compile(r"(?i)segment|disaggregat|revenue|sales")
_NOT_SEGMENT = re.compile(
    r"(?i)deferred|unearned|cost|receivable|tax|payable|performance obligation|recogni|"
    r"allowance|proceeds|gain|loss|marketable|securities|treasury|stock|shares|share-based"
)
_OUTLOOK = re.compile(
    r"(?:[A-Z][\w&-]*\s+(?:(?:and|of|for|the)\s+)?){0,5}(?:Outlook|Guidance|Forecast)\b"
)
_ACCOUNTING = re.compile(
    r"account\w*\s+guidance|\bAS[UC]\b|\bFASB\b|recently\s+(adopted|issued)", re.I
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"(“])")
_BOILERPLATE = re.compile(
    r"(?i)^\W*(?:none|not applicable|n/?a|omitted|\[?reserved\]?|not required)\b"
)
_CROSS_REFERENCE = re.compile(r"(?i)incorporated\s+(?:herein\s+)?by\s+reference")
_RESERVED = re.compile(r"(?i)^\W*(?:reserved|not applicable|n/a)\b")
_INCORPORATED = re.compile(r"(?i)\bincorporated\b.{0,120}?\bby\s+(?:this\s+)?reference\b")
_PROXY = re.compile(r"(?i)\bproxy\s+statement|\b(?:DEF|schedule|regulation)\s*14A\b")
_WEIGHTY = re.compile(
    r"(?i)\d|risk|uncertain|adverse|litigation|investigat|regulat|tariff|sanction|impair|"
    r"declin|breach|penalt|antitrust|competit|expect|anticipat|outlook|guidance|forecast|"
    r"intend|plan to|will (?:likely|continue|begin|no longer)"
)
_TABLE = re.compile(r"(?i)following table|\(in millions|in thousands\)|square metres")
_NAMED = re.compile(r"\b[A-Z]{2,6}s?\b|(?<=[a-z,] )[A-Z][a-z]+(?: [A-Z][a-z]+)*")
_REFUSALS = re.compile(
    r"(?i)\b(?:(?:we|i)(?:'re| are|'m| am)? (?:not|never) going to "
    r"(?:comment|speculate|guide|get into|go into|give|provide|break|share|disclose)"
    r"|(?:we|i) (?:do not|don't|won't|will not|can't|cannot|wouldn't|would not) "
    r"(?:guide|comment|speculate|get into|go into|break (?:that|it|those) out|break out|"
    r"disclose|give (?:guidance|specifics|a number)|provide (?:guidance|specifics|a number)|"
    r"want to (?:get ahead|speculate|comment|get into))"
    r"|too early to (?:say|tell|comment|know|call|talk|predict)"
    r"|(?:prefer|rather) not (?:to )?(?:say|comment|get into|speculate)"
    r"|no comment"
    r"|not (?:something|a number|a metric|a figure) (?:that )?(?:we|we're|we are) "
    r"(?:going to )?(?:disclose|share|break out|provide|guide)"
    r"|we(?:'ll| will) (?:share|say|talk about) more (?:on that |about that )?"
    r"(?:at|when|later|in the future|next))"
)
_CALLING = re.compile(
    r"(?i)question\w*\b.{0,60}\b(?:from|line of)\b|\bgo ahead\b"
    r"|\bopen the line\b|\bnext (?:question|participant|caller)\b"
)
_SENTENCE_END = re.compile(r"(?<!\bMr\.)(?<!\bMs\.)(?<!\bMrs\.)(?<!\bDr\.)(?<=[.!?])\s+")
_TO_OPERATOR = re.compile(r"(?i)(?:^|[,.!?]\s*)operator\b")
_QA_START = re.compile(
    r"(?i)\bq&a (?:session|portion)|question[- ]and[- ]answer|first question|open the (?:floor|line)"
)
_NOT_PERSON = re.compile(
    r"(?i)transcript|operator|analyst|unidentified|participant|corporate|company|moderator"
)
_MARK = re.compile(r"\s*\[q:(\d{4}-\d{2}-\d{2})\]\s*$")
_CITED = re.compile(r"\[p:(\d+)\]")
_ITEM_KEY = re.compile(r"Part \S+ Item \w+")
_CUT_SHORT, _PRIOR_SAID = "is cut to a short statement in", "The prior annual report said:"
_MEASURE = r"([A-Za-z][\w&'/ -]{2,60}?)"
_REDEFINED = re.compile(
    rf"(?i)\bdefinitions? of {_MEASURE},? (?:has|have|was|were|is|are) (?:been )?"
    r"(?:updated|changed|revised|modified|amended)\b"
    rf"|\b(?:updated|changed|revised|modified|amended) (?:the|our|its) definitions? of {_MEASURE}"
    r"(?=[,.;:(]| to | for | and | in |$)"
)
_BASIS_CHANGE = re.compile(
    r"(?i)\b(?:business model change|principal[- ]to[- ]agent|agent[- ]to[- ]principal|"
    r"revenue recognition change|change in (?:our |the )?accounting (?:basis|policy|treatment)|"
    r"(?:shift(?:ed|ing)?|transition(?:ed|ing)?|chang(?:e|ed|ing)|mov(?:e|ed|ing)|from)"
    r"\b.{0,30}\b(?:gross[- ]to[- ]net|net[- ]to[- ]gross)|"
    r"(?:gross[- ]to[- ]net|net[- ]to[- ]gross)\s+"
    r"(?:revenue\s+recognition|accounting|reporting|basis|transition|shift|change|model))\b"
)
_PHARMA_GTN = re.compile(
    r"(?i)\bgross[- ]to[- ]net\s+(?:sales\s+)?(?:adjustments?|rebates?|discounts?|deductions?|"
    r"provisions?|accruals?|pricing|price|impacts?|headwinds?|tailwinds?|dynamics?)\b"
)
_ABBREVIATED = {"free cash flow": "fcf", "earnings per share": "eps"}
FILING_KINDS = ("sec_earnings_filing", "sec_filing_other", *sorted(extract.REPORT_KINDS))


def _alert(
    store: KernelStore, issuer_id: int, kind: str, key: str, detail: str, period: str
) -> int:
    """One alert; ``key`` is the stable first sentence a repeat finding is matched on and
    ``period`` the quarter end it belongs to (the ``[q:]`` mark views group on)."""
    if store.alert_exists(issuer_id, kind, key):
        return 0
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    body = f"{key} {detail}".strip() + f" [q:{period[:10]}]"
    store.insert_one(
        "alerts", {"issuer_id": issuer_id, "kind": kind, "body": body, "created_at": stamp}
    )
    return 1


def quote(text: str, cap: int = QUOTE_CHARS) -> str:
    """A sentence for quoting, cut at a word near ``cap``."""
    text = " ".join(text.split()).strip()
    return text if len(text) <= cap else text[:cap].rsplit(" ", 1)[0] + " ..."


def month(day: str) -> str:
    """``2026-09-30`` -> ``Sep'26``: one call or filing in a short history."""
    stamp = dt.date.fromisoformat(day[:10])
    return f"{stamp:%b}'{stamp:%y}"


# --- XBRL tag lifecycle ---------------------------------------------------------------------


def label_words(label: str) -> set[str]:
    """The content words of a tag label, or of the tag name split at its capitals."""
    words = _WORD.findall(label.lower()) if " " in label else _CAMEL.findall(label)
    return {w.lower().rstrip("s") for w in words if w.lower() not in _STOP}


def _same_label(a: str, b: str) -> bool:
    x, y = label_words(a), label_words(b)
    return bool(x and y) and len(x & y) / len(x | y) >= SAME_LABEL


def _equal_periods(
    mine: Mapping[tuple[str, str], float], rows: Iterable[tuple[str, str, float, str]]
) -> int:
    """Periods another tag reports at the same value: two, or one with a shared label word,
    is the same line under a new name (one equal number alone is often chance)."""
    return len(
        {
            (end, unit)
            for _, end, value, unit in rows
            if mine.get((end, unit))
            and abs(value - mine[(end, unit)]) <= SAME_VALUE * abs(mine[(end, unit)])
        }
    )


def lifecycle(
    payload: dict[str, Any], ladders: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Stopped tags in one companyfacts payload (pure): the tag, its label and axis, its last
    filing, value and period, how many filings it ran, and the tag that continues it when one
    does (another rung of its ``ladders`` line, matching label words or an equal value)."""
    ladders = ladders or {}
    # axis -> tag -> (filing, "start/end", value, unit)
    seen: dict[str, dict[str, list[tuple[str, str, float, str]]]] = {"annual": {}, "quarterly": {}}
    labels: dict[str, str] = {}
    for taxonomy, concepts in cast(dict[str, dict[str, Any]], payload.get("facts") or {}).items():
        for tag, concept in concepts.items():
            key = f"{taxonomy}:{tag}"
            labels[key] = str(concept.get("label") or tag)
            units = cast(dict[str, list[dict[str, Any]]], concept.get("units", {}))
            for unit, entries in units.items():
                for entry in entries:
                    form = str(entry.get("form", ""))
                    axis = (
                        "annual"
                        if form in ANNUAL_FORMS
                        else "quarterly"
                        if form in QUARTERLY_FORMS
                        else None
                    )
                    if axis and entry.get("accn") and entry.get("filed"):
                        seen[axis].setdefault(key, []).append(
                            (
                                f"{entry['filed']}|{entry['accn']}",
                                f"{entry.get('start') or ''}/{entry.get('end') or ''}",
                                float(entry["val"]),
                                unit,
                            )
                        )
    last_filed: dict[str, str] = {}
    for tags in seen.values():
        for tag, rows in tags.items():
            last_filed[tag] = max([last_filed.get(tag, ""), *(f for f, *_ in rows)])
    found: list[dict[str, Any]] = []
    stopped_on: dict[str, set[str]] = defaultdict(set)
    for axis, tags in seen.items():
        filings = sorted({f for rows in tags.values() for f, *_ in rows})
        order = {f: i for i, f in enumerate(filings)}
        last_mark = {tag: max(order[f] for f, *_ in rows) for tag, rows in tags.items()}
        for tag, rows in tags.items():
            marks = sorted({order[f] for f, *_ in rows})
            if len(marks) < MIN_APPEARANCES:
                continue
            gap = max((b - a - 1 for a, b in itertools.pairwise(marks)), default=0)
            silence = len(filings) - 1 - marks[-1]
            if silence <= max(gap, 1) or silence > RECENT_FILINGS:
                continue
            stopped_on[tag].add(axis)
            last_filing = filings[marks[-1]]
            _, span, last_value, unit = max(
                (r for r in rows if r[0] == last_filing), key=lambda r: (r[1].split("/")[1], r)
            )
            last_end = span.split("/")[1]
            taxonomy = tag.split(":")[0]
            mine = {(end, u): v for _, end, v, u in rows if end}
            continued: tuple[str, str] | None = next(
                (
                    (other, "ladder")  # another rung of its line, filed later on either axis
                    for other, filed in sorted(last_filed.items())
                    if other != tag
                    and ladders.get(tag)
                    and ladders.get(other) == ladders[tag]
                    and filed > last_filing
                ),
                None,
            )
            for other, other_rows in sorted(tags.items()):
                if continued:
                    break
                if (
                    other == tag
                    or not other.startswith(taxonomy + ":")
                    or last_mark[other] <= marks[-1]
                ):
                    continue  # a continuation is filed after the stop
                if _equal_periods(mine, other_rows) >= (
                    1 if label_words(labels[tag]) & label_words(labels[other]) else 2
                ):
                    continued = (other, "value")
                elif _same_label(labels[tag], labels[other]):
                    continued = (other, "label")
                if continued:
                    break
            as_of = max(
                span.split("/")[1]
                for f, span, *_ in itertools.chain(*tags.values())
                if f == filings[-1]
            )
            found.append(
                {
                    "tag": tag,
                    "label": labels[tag],
                    "axis": axis,
                    "last_filed": last_filing.split("|")[0],
                    "accession": last_filing.split("|")[1],
                    "first_filed": filings[marks[0]].split("|")[0],
                    "last_value": last_value,
                    "last_end": last_end,
                    "unit": unit,
                    "ran": len(marks),
                    "silent_filings": silence,
                    "longest_gap": gap,
                    "as_of": as_of,
                    "continued_by": continued[0] if continued else None,
                    "continued_how": continued[1] if continued else None,
                }
            )
    alive = {tag for axis, tags in seen.items() for tag in tags if axis not in stopped_on[tag]}
    return [f for f in found if f["tag"] not in alive]  # still filed on another axis


def _resource(name: str) -> Any:
    return json.loads(resources.files("kernel").joinpath(name).read_text(encoding="utf-8"))


def ladder_lines() -> dict[str, str]:
    """``taxonomy:tag`` -> the facts-ladder line it is a rung of (``xbrl_ladders.json``)."""
    return {
        f"{taxonomy}:{tag}": str(line["line_item"])
        for line in cast(list[dict[str, Any]], _resource("xbrl_ladders.json"))
        for taxonomy, tag in line["rungs"]
    }


def owner_phrases(store: KernelStore, ticker: str, root: Path) -> list[str]:
    """The spoken forms of the owner's KPIs: thesis rules, tier-1 KPIs and curated metrics."""
    names: list[str] = []
    owner = thesis.get(ticker, root)
    if owner is not None:
        names += [r.kpi_name for r in owner.rules.values() if r.kpi_name]
        tier: object = owner.document.get("tier_1_kpis")
        for entry in cast(list[object], tier) if isinstance(tier, list) else []:
            if isinstance(entry, dict) and cast(dict[str, Any], entry).get("name"):
                names.append(str(cast(dict[str, Any], entry)["name"]))
    issuer_id = store.issuer_id(ticker)
    if issuer_id is not None:
        names += [label for _, label in store.metric_labels(issuer_id, f"kpi:{ticker}:")]
    return sorted({p.lower() for name in names for p in kpi_phrases(name)})


def materiality(
    tag: str, label: str, *, ladders: Mapping[str, str], release: Sequence[str], kpis: Sequence[str]
) -> str | None:
    """Why a stopped tag matters, or ``None``: an owner KPI, a ladder or release line, or a
    segment or revenue line."""
    spoken = " ".join(sorted(label_words(label) | label_words(tag.split(":")[-1])))
    text = f"{label.lower()} {spoken}"
    for phrase in kpis:
        if re.search(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])", text):
            return f"an owner KPI ({phrase})"
    if tag in ladders:
        return f"the {ladders[tag].replace('_', ' ')} line the facts ladders use"
    if any(re.fullmatch(pattern, label.lower().strip()) for pattern in release):
        return "a release line the facts read"
    if _SEGMENT.search(f"{tag} {label}") and not _NOT_SEGMENT.search(f"{tag} {label}"):
        return "a segment or revenue line"
    return None


def _amount(value: float, unit: str) -> str:
    shown = f"{value:,.0f}" if abs(value) >= 1000 else f"{value:g}"
    return f"{shown} {unit}"


def _snapshot(store: KernelStore, issuer_id: int) -> tuple[sqlite3.Row, dict[str, Any]] | None:
    """The issuer's latest companyfacts snapshot document and its parsed bytes."""
    docs = store.documents(issuer_id=issuer_id, kinds=["sec_companyfacts_snapshot"])
    if not docs or not docs[0]["sha256"] or not store.blob(str(docs[0]["sha256"])).is_file():
        return None
    loaded: object = json.loads(store.blob(str(docs[0]["sha256"])).read_bytes())
    return (docs[0], cast(dict[str, Any], loaded)) if isinstance(loaded, dict) else None


def _release_labels(ticker: str) -> list[str]:
    lines = cast(dict[str, list[dict[str, Any]]], _resource("release_lines.json"))
    return [str(r["label"]) for r in [*lines["*"], *lines.get(ticker, [])] if r.get("label")]


def stopped_tags(store: KernelStore, issuer_id: int, ticker: str, root: Path) -> int:
    held = _snapshot(store, issuer_id)
    if held is None:
        return 0
    doc, loaded = held
    ladders = ladder_lines()
    release = _release_labels(ticker)
    kpis = owner_phrases(store, ticker, root)
    added = 0
    for item in lifecycle(loaded, ladders):
        why = materiality(item["tag"], item["label"], ladders=ladders, release=release, kpis=kpis)
        if item["continued_by"] or why is None:
            continue  # a rename, or a line nobody reads: not a finding
        fact = store.fact_for_label(issuer_id, item["tag"], item["last_end"])
        cite = f"[f:{fact}]" if fact is not None else f"[d:{doc['id']}]"
        added += _alert(
            store,
            issuer_id,
            "disclosure:metric_discontinued",
            f"{item['label']} ({item['tag']}) stopped after the {item['axis']} filing of "
            f"{item['last_filed']}.",
            f"Its last value was {_amount(item['last_value'], item['unit'])} for the period "
            f"ending {item['last_end']} {cite}. It ran {item['ran']} {item['axis']} filings "
            f"from {item['first_filed']}, and no tag with matching label words or an equal "
            f"value continues it. It is {why}.",
            item["as_of"] or item["last_end"],
        )
    return added


# --- definition changes: restated comparatives and stated redefinitions ---------------------


def split(was: float, now: float, unit: str) -> bool:
    """A share count or per-share value moved by a whole-number ratio: a stock split restates
    the history, not the business."""
    if not was or not now or not (unit == "shares" or unit.endswith("/shares")):
        return False
    ratio = max(abs(was / now), abs(now / was))
    return ratio >= 2 and abs(ratio - round(ratio)) <= 0.02 * round(ratio)


def restated(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Earlier figures a later filing restated (pure). Per tag, unit and period, each filing's
    value against the one before it, past ``RESTATED_SHARE``. A return to the first reported
    value, a value already flagged and a share split are not findings."""
    out: list[dict[str, Any]] = []
    periodic = ANNUAL_FORMS | QUARTERLY_FORMS
    for taxonomy, concepts in cast(dict[str, dict[str, Any]], payload.get("facts") or {}).items():
        for tag, concept in concepts.items():
            units = cast(dict[str, list[dict[str, Any]]], concept.get("units", {}))
            for unit, entries in units.items():
                spans: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
                for e in entries:
                    if e.get("form") in periodic and e.get("filed") and e.get("accn"):
                        spans[(str(e.get("start") or ""), str(e["end"]))].append(e)
                for (start, end), filed in spans.items():
                    filed.sort(key=lambda e: (str(e["filed"]), str(e["accn"])))
                    first = filed[0]
                    was, said = float(first["val"]), {float(first["val"])}
                    for e in filed[1:]:
                        now = float(e["val"])
                        moved = abs(now - was) > RESTATED_SHARE * abs(was)
                        if moved and now not in said and not split(was, now, unit):
                            said.add(now)
                            out.append(
                                {"tag": f"{taxonomy}:{tag}", "unit": unit, "start": start,
                                 "end": end, "was": was, "now": now, "filed": str(e["filed"]),
                                 "accn": str(e["accn"]), "form": str(e["form"])}
                            )  # fmt: skip
                        was = now
    return out


def filings(payload: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """Periodic filings in a companyfacts payload: accession -> (filed, latest period end). The
    cover's share count and some balances are dated between the period end and the filing, so a
    flow gives the period first, then a balance, and a cover fact only when the filing has no
    other; a date after the filing never does."""
    out: dict[str, tuple[str, int, str]] = {}  # filed, rank of the fact (2 is a flow), end
    periodic = ANNUAL_FORMS | QUARTERLY_FORMS
    counts = {tag for tag, line in ladder_lines().items() if line == "common_shares_outstanding"}
    for taxonomy, concepts in cast(dict[str, dict[str, Any]], payload.get("facts") or {}).items():
        for tag, concept in concepts.items():
            inside = taxonomy != "dei" and f"{taxonomy}:{tag}" not in counts
            for entries in cast(dict[str, list[dict[str, Any]]], concept.get("units", {})).values():
                for e in entries:
                    if e.get("form") in periodic and e.get("filed") and e.get("accn"):
                        held = out.setdefault(str(e["accn"]), (str(e["filed"]), 0, ""))
                        rank, end = inside + bool(e.get("start")), str(e["end"])[:10]
                        if end <= held[0]:
                            out[str(e["accn"])] = max(held, (held[0], rank, end))
    return {accn: (filed, end) for accn, (filed, _, end) in out.items()}


def measure_words(text: str) -> set[str]:
    lowered = text.lower()
    for long, short in _ABBREVIATED.items():
        lowered = lowered.replace(long, short)
    return label_words(lowered if " " in lowered else f"{lowered} ")


def material_measure(measure: str, kpis: Sequence[str], ladders: Mapping[str, str]) -> str | None:
    """Why a measure a filing redefines matters: an owner KPI or thesis-rule input whose words
    hold it (or it holds theirs), or a facts-ladder line of the same words."""
    words = measure_words(measure)
    if not words:
        return None
    for phrase in kpis:
        theirs = measure_words(phrase)
        if theirs and (words <= theirs or theirs <= words):
            return f"an owner KPI ({phrase})"
    for line in sorted(set(ladders.values())):
        if measure_words(line.replace("_", " ")) == words:
            return f"the {line.replace('_', ' ')} line the facts ladders use"
    return None


def definition_changes(store: KernelStore, issuer_id: int, ticker: str, root: Path) -> int:
    """``definition_changed``: one alert per recent filing that restates earlier figures of
    material lines, and one per material measure a filing says it redefined."""
    kpis, ladders = owner_phrases(store, ticker, root), ladder_lines()
    added = 0
    held = _snapshot(store, issuer_id)
    if held is not None:
        doc, payload = held
        concepts = cast(dict[str, dict[str, Any]], payload.get("facts") or {})
        labels = {
            f"{taxonomy}:{tag}": str(concept.get("label") or tag)
            for taxonomy, tags in concepts.items()
            for tag, concept in tags.items()
        }
        release = _release_labels(ticker)
        known = filings(payload)
        recent = set(sorted(known, key=lambda a: known[a][0])[-RECENT_FILINGS:])
        groups: dict[str, list[tuple[dict[str, Any], str]]] = defaultdict(list)
        for row in restated(payload):
            label = labels[row["tag"]]
            why = materiality(row["tag"], label, ladders=ladders, release=release, kpis=kpis)
            if row["accn"] in recent and why is not None:
                groups[row["accn"]].append(({**row, "label": label}, why))
        for accn, rows in groups.items():
            rows.sort(key=lambda r: -abs(r[0]["now"] - r[0]["was"]) / abs(r[0]["was"] or 1.0))
            lines: list[str] = []
            for row, why in rows[:RESTATED_SHOWN]:
                fact = store.fact_for_label(issuer_id, row["tag"], row["end"])
                cite = f"[f:{fact}]" if fact is not None else f"[d:{doc['id']}]"
                span = f"{row['start']} to {row['end']}" if row["start"] else row["end"]
                lines.append(
                    f"{row['label']} for {span}: {_amount(row['was'], row['unit'])} before, "
                    f"{_amount(row['now'], row['unit'])} now {cite} ({why})"
                )
            first = rows[0][0]
            more = (
                f" {len(rows) - RESTATED_SHOWN} more lines moved."
                if len(rows) > RESTATED_SHOWN
                else ""
            )
            added += _alert(
                store,
                issuer_id,
                "disclosure:definition_changed",
                f"The {first['form']} filed {first['filed']} restated {len(rows)} earlier "
                f"figure{'s' if len(rows) > 1 else ''} of material lines by more than "
                f"{RESTATED_SHARE:.0%}.",
                "; ".join(lines) + "." + more,
                known[accn][1] or first["end"],
            )
    found = store.search_passages(
        "definition OR definitions", issuer_id=issuer_id, limit=500, decks=False
    )
    for passage in sorted(found, key=lambda p: (str(p["doc_period_end"] or ""), int(p["id"]))):
        if passage["doc_kind"] not in FILING_KINDS or not passage["doc_period_end"]:
            continue
        text = " ".join(str(passage["text"]).split())
        for hit in _REDEFINED.finditer(text):
            measure = " ".join(str(hit.group(1) or hit.group(2)).split())
            why = material_measure(measure, kpis, ladders)
            if why is None:
                continue
            said = next((s for s, _ in sentences([(text, 0)]) if hit.group(0) in s), hit.group(0))
            added += _alert(
                store,
                issuer_id,
                "disclosure:definition_changed",
                f"A filing says the definition of {measure.lower()} changed.",
                f'"{quote(said)}" [p:{passage["id"]}]. It is {why}.',
                str(passage["doc_period_end"]),
            )
    return added


def propose_basis_breaks(store: KernelStore, issuer_id: int) -> int:
    """Propose ``basis:break`` candidate facts from filings or call passages that describe an
    accounting-basis, business-model, or gross/net recognition change. Candidates stay
    unadmitted until the owner confirms them."""
    from kernel import segments

    found = store.search_passages(
        '"business model change" OR "accounting basis" OR "revenue recognition" OR "gross-to-net" OR "net-to-gross" OR "principal to agent" OR "agent to principal"',
        issuer_id=issuer_id,
        limit=200,
        decks=False,
    )
    existing = {
        (
            int(json.loads(dims_text).get("passage_id") or 0),
            str(json.loads(dims_text).get("metric") or ""),
        )
        for dims_text in store.metric_dims(issuer_id, segments.BASIS_BREAK)
    }
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    rows: list[dict[str, Any]] = []
    for passage in sorted(found, key=lambda p: (str(p["doc_period_end"] or ""), int(p["id"]))):
        period = str(passage["doc_period_end"] or "")[:10]
        if not period:
            continue
        text = " ".join(str(passage["text"]).split())
        hit = _BASIS_CHANGE.search(text)
        if hit is None:
            continue
        pid = int(passage["id"])
        metric = "fin:revenue"
        if (pid, metric) in existing:
            continue
        existing.add((pid, metric))
        said = next((s for s, _ in sentences([(text, 0)]) if hit.group(0) in s), hit.group(0))
        matched_low = hit.group(0).lower()
        if _PHARMA_GTN.search(said) and ("gross" in matched_low or "net" in matched_low):
            continue
        dims = {
            "metric": metric,
            "first_period": period,
            "kind": "accounting_basis",
            "passage_id": pid,
        }
        rows.append(
            {
                "issuer_id": issuer_id,
                "metric_key": segments.BASIS_BREAK,
                "period_end": period,
                "period_type": None,
                "dims_json": json.dumps(dims, sort_keys=True),
                "value": None,
                "text_value": quote(said),
                "kind": "reported",
                "document_id": int(passage["document_id"]),
                "passage_id": pid,
                "extractor": "kernel.sweep.basis_break",
                "extractor_version": "1",
                "captured_at": stamp,
                "status": "candidate",
                "reason_code": "awaiting_owner_confirmation",
            }
        )
    if rows:
        store.ensure_metrics(segments.METRIC_ROWS)
        store.insert_rows("facts", rows)
    return len(rows)


# --- annual-report items --------------------------------------------------------------------


class Item(NamedTuple):
    title: str
    text: str
    first: int
    parts: list[tuple[str, int]]  # (passage text, passage id)


def _shingles(text: str) -> set[str]:
    """Eight-word runs with figures and years masked, so this year's numbers in an
    unchanged sentence are not new wording."""
    words = ["#" if w[0].isdigit() else w for w in _WORD.findall(text.lower())]
    return {" ".join(words[i : i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def _items(store: KernelStore, document_id: int) -> dict[str, Item]:
    """``Part <p> Item <n>`` -> the item of one filing. Titles are left out of the key:
    filers change their case and wording year to year."""
    out: dict[str, Item] = {}
    for row in store.passages(document_id=document_id):
        locator = json.loads(row["locator_json"] or "{}")
        if not locator.get("item") or locator.get("item") == "cover":
            continue
        key = f"Part {locator.get('part') or '-'} Item {locator['item']}"
        held = out.get(key) or Item(
            str(locator.get("title") or "").strip(" ."), "", int(row["id"]), []
        )
        held.parts.append((str(row["text"]), int(row["id"])))
        out[key] = held._replace(text=f"{held.text} {row['text']}".strip())
    return out


def sentences(parts: Iterable[tuple[str, int]]) -> list[tuple[str, int]]:
    return [
        (s.strip(), pid)
        for text, pid in parts
        for s in _SENTENCE.split(text)
        if 40 <= len(s.strip()) <= 1200
    ]


def boilerplate(text: str) -> bool:
    """A statement with nothing to read: "None", "Not applicable", a proxy cross-reference."""
    text = text.strip()
    return (
        len(text) < 40
        or bool(_BOILERPLATE.match(text) and len(text) < SHORT_ITEM)
        or bool(_CROSS_REFERENCE.search(text) and len(text) < 2 * SHORT_ITEM)
    )


def no_content(key: str, item: Item) -> bool:
    """An item the form leaves empty, which is no disclosure change: reserved, not applicable,
    or incorporated by reference from the proxy statement (a Part III item at any length)."""
    text = item.text.strip()
    if _RESERVED.match(item.title) or (_RESERVED.match(text) and len(text) < SHORT_ITEM):
        return True
    to_proxy = bool(_INCORPORATED.search(text) and _PROXY.search(text))
    return to_proxy and (key in PROXY_ITEMS or len(text) < 2 * SHORT_ITEM)


def left_empty(key: str, now: Item | None, before: Item | None) -> bool:
    """The form, not the company, empties the item in either filing. The parser keeps no text
    for a bare "Item 6. [Reserved]" heading."""
    if now is None and before is not None and key in RESERVED_ITEMS:
        return True
    return any(item is not None and no_content(key, item) for item in (now, before))


def cut_short(now: Item | None, before: Item) -> bool:
    """A substantive item that lost most of its text, or all of it (``None``). An item already
    short a year earlier was not cut."""
    kept = len(now.text) if now is not None else 0
    return len(before.text) >= SHORT_ITEM and kept <= CUT_SHARE * len(before.text)


def consequential(sentence: str) -> bool:
    """Prose (not a flattened table) with a figure, a risk or outlook word, or a named
    product or regulator."""
    words = sentence.split()
    figures = sum(bool(re.fullmatch(r"[$(]?[\d.,%)]+|\$|—|-", w)) for w in words)
    tabular = figures > 0.15 * len(words) or bool(_TABLE.search(sentence))
    return not tabular and bool(_WEIGHTY.search(sentence) or _NAMED.search(sentence))


def picks(
    now: list[tuple[str, int]], before: list[tuple[str, int]], added_max: int = 2
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """The most consequential added and removed sentences: novel against the other text,
    consequential, longest first."""

    def novel(side: list[tuple[str, int]], other: list[tuple[str, int]]) -> list[tuple[str, int]]:
        theirs = _shingles(" ".join(s for s, _ in other))
        plain = {" ".join(_WORD.findall(s.lower())) for s, _ in other}
        out: list[tuple[str, int]] = []
        for sentence, pid in side:
            mine = _shingles(sentence)
            new = len(mine - theirs) / len(mine) if mine else 0.0
            fresh = new >= 0.6 if mine else " ".join(_WORD.findall(sentence.lower())) not in plain
            if fresh and consequential(sentence):
                out.append((sentence, pid))
        # longest first, a sentence short enough to quote whole ahead of a longer one
        return sorted(out, key=lambda item: (len(item[0]) > 2 * QUOTE_CHARS, -len(item[0])))

    return novel(now, before)[:added_max], novel(before, now)[:1]


def _quoted(found: list[tuple[str, int]]) -> str:
    return " ".join(f'"{quote(s)}" [p:{pid}]' for s, pid in found)


def items(
    current: Mapping[str, Item],
    prior: Mapping[str, Item],
    *,
    end: str,
    listed: str = "",
    owned: Collection[str] = frozenset(),
) -> list[tuple[str, str, str]]:
    """(kind, stable sentence, detail with quotes and cites) for items added, removed, cut to
    a short statement or reworded (pure). ``listed`` is the current filing's contents table:
    an item it lists but the parser kept no text for is a short statement, not a removal.
    ``owned`` items (risk factors, MD&A) are left to ``section_similarity_shift``."""
    out: list[tuple[str, str, str]] = []

    def name(key: str, item: Item) -> str:
        return f"{key}, {item.title}," if item.title else key

    for key, item in current.items():
        if key in prior or boilerplate(item.text) or key.rsplit(" ", 1)[-1] in NUMBERS_ITEMS:
            continue
        if no_content(key, item):
            continue
        opening = sentences(item.parts)[:2]
        out.append(
            (
                "item_added",
                f"{name(key, item)} is new in the annual report for {end}.",
                f"It opens: {_quoted(opening)}" if opening else f"[p:{item.first}]",
            )
        )
    for key, before in prior.items():
        number, now = key.rsplit(" ", 1)[-1], current.get(key)
        if boilerplate(before.text) or number in NUMBERS_ITEMS or left_empty(key, now, before):
            continue
        said = sentences(before.parts)[:2] or [(before.text, before.first)]
        if now is not None and len(now.text) >= SHORT_ITEM and not boilerplate(now.text):
            continue
        title = before.title.lower()
        present = now is not None or bool(title and title in listed.lower())
        if present and not cut_short(now, before):
            continue
        line = f"{name(key, before)} {_CUT_SHORT} the annual report for {end}."
        if now is not None:
            detail = f'It now reads: "{quote(now.text)}" [p:{now.first}]. '
        elif present:
            detail = "Its contents still list it, but its text is under 300 characters. "
        else:
            line = f"{name(key, before)} is no longer in the annual report for {end}."
            detail = ""
        out.append(("item_removed", line, f"{detail}{_PRIOR_SAID} {_quoted(said)}"))
    for key, item in current.items():
        if key not in prior or key in owned or key.rsplit(" ", 1)[-1] in NUMBERS_ITEMS:
            continue
        now, before = _shingles(item.text), _shingles(prior[key].text)
        new = len(now - before) / len(now) if len(now) >= MIN_SHINGLES else 0.0
        if new < NEW_SHARE:
            continue
        added, removed = picks(sentences(item.parts), sentences(prior[key].parts))
        if not added and not removed:
            continue  # reworded without a sentence that carries news
        detail = f"{round(100 * new)} percent of its wording is new."
        detail += f" Added: {_quoted(added)}" if added else ""
        detail += f" Removed: {_quoted(removed)}" if removed else ""
        out.append(
            (
                "item_reworded",
                f"{name(key, item)} is reworded in the annual report for {end}.",
                detail,
            )
        )
    return out


def _prior(
    store: KernelStore,
    ticker: str,
    issuer_id: int,
    kind: str = "sec_annual_report",
    forms: frozenset[str] = frozenset({"10-K", "20-F", "40-F"}),
) -> list[Any]:
    """The reports of one kind held, newest first; the prior one is fetched once when only
    one is held."""
    held = store.documents(issuer_id=issuer_id, kinds=[kind])
    if len(held) != 1 or not held[0]["accession"]:
        return held
    acquire.prescribed(store, ticker, kind)
    cik = acquire.cik_for(ticker)
    if cik is None:
        return held
    loaded = acquire.submissions_index(cik)
    submissions = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
    recent = cast(dict[str, list[str]], submissions.get("filings", {}).get("recent", {}))
    same = [i for i, form in enumerate(recent.get("form", [])) if form in forms]
    older = [i for i in same if recent["accessionNumber"][i] != held[0]["accession"]]
    if not older:
        return held
    i = older[0]
    folder = acquire.SEC_ARCHIVE_URL.format(
        cik=int(cik), folder=recent["accessionNumber"][i].replace("-", "")
    )
    got = acquire.store_bytes(
        store,
        ticker=ticker,
        source="sec_edgar",
        kind=kind,
        url=folder + recent["primaryDocument"][i],
        content=acquire.get(folder + recent["primaryDocument"][i]),
        period_end=recent["reportDate"][i] or recent["filingDate"][i],
        accession=recent["accessionNumber"][i],
    )
    if got.document_id is not None:
        extract.document(store, got.document_id)
    return store.documents(issuer_id=issuer_id, kinds=[kind])


def _annual(store: KernelStore, ticker: str, issuer_id: int) -> int | str:
    held = _prior(store, ticker, issuer_id)
    if len(held) < 2:
        return 0
    current, prior = _items(store, int(held[0]["id"])), _items(store, int(held[1]["id"]))
    if min(len(current), len(prior)) < PARSED_SHARE * max(len(current), len(prior)):
        return "sections_unparsed"  # one filing's items were not found: no change is claimed
    places = {(k.split(" ")[1], k.split(" ")[3]) for k in current}
    form = form_layout(places, "sec_annual_report")
    owned = {f"Part {p} Item {i}" for (f, p, i) in SWEEP_SECTIONS if f == form}
    listed = " ".join(
        str(r["text"])
        for r in store.passages(document_id=int(held[0]["id"]))
        if json.loads(r["locator_json"] or "{}").get("item") == "cover"
    )
    end = str(held[0]["period_end"] or "")[:10]
    found = items(current, prior, end=end, listed=listed, owned=owned)
    return sum(
        _alert(store, issuer_id, f"disclosure:{kind}", line, detail, end)
        for kind, line, detail in found
    )


# --- call speakers --------------------------------------------------------------------------


def calls_held(store: KernelStore, issuer_id: int) -> dict[str, list[Any]]:
    """Period end -> passages of each full call held, oldest first. Prepared remarks are left
    out: they name only the speakers who read them."""
    calls: dict[str, list[Any]] = {}
    for doc in store.documents(issuer_id=issuer_id, kinds=sorted(extract.TRANSCRIPT_KINDS)):
        rows = store.passages(document_id=int(doc["id"]))
        end = str(doc["period_end"] or "")[:10]
        # of several copies of one call, the one whose speakers were parsed best
        if (
            rows
            and end
            and "remarks" not in str(doc["url"] or "").lower()
            and (end not in calls or _named(rows) > _named(calls[end]))
        ):
            calls[end] = rows
    return dict(sorted(calls.items()))


def _named(rows: list[Any]) -> int:
    return len({str(r["speaker"]) for r in rows if r["speaker"]})


def names(name: str) -> set[str]:
    """A speaker's name words, folded: transcripts spell one person "MARTÍN DE LOS SANTOS",
    "Martin de los Santos", "Glenn D. Fogel" or "Lisa T."."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z]+", plain) if len(w) > 1}


def person(name: str) -> str:
    """A speaker's surname, folded (see ``names``)."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = [w for w in re.findall(r"[a-z]+", plain) if len(w) > 1]
    return words[-1] if words else ""


def same_person(a: str, b: str) -> bool:
    return person(a) in names(b) or person(b) in names(a)


def analysts(rows: list[Any]) -> dict[str, int]:
    """Analysts of one call -> their first passage id: titled analysts, else the speakers a
    host (the operator or an investor-relations officer) names while calling a question, else
    the speakers who first appear after the operator opens the question session."""
    asked = [
        r for r in rows if json.loads(r["locator_json"] or "{}").get("speaker_role") == "analyst"
    ]
    for operator_only in (True, False):
        if asked:
            break
        calling = {
            person(word)
            for r in rows
            if str(r["speaker"] or "").lower() == "operator" or (r["speaker"] and not operator_only)
            for sentence in _calls_in(str(r["text"]))
            for word in sentence.split()
        }
        asked = [
            r
            for r in rows
            if str(r["speaker"] or "").lower() not in {"operator", ""}
            and (person(str(r["speaker"])) in calling or "analyst" in str(r["speaker"]).lower())
        ]
    if not asked:
        start = next(
            (
                i
                for i, r in enumerate(rows)
                if str(r["speaker"] or "").lower() == "operator" and _QA_START.search(r["text"])
            ),
            None,
        )
        if start is not None:
            before = {str(r["speaker"]) for r in rows[:start]}
            asked = [
                r
                for r in rows[start:]
                if str(r["speaker"] or "").lower() not in {"operator", ""}
                and str(r["speaker"]) not in before
            ]
    out: dict[str, int] = {}
    for row in asked:
        out.setdefault(str(row["speaker"]), int(row["id"]))
    return out


def _calls_in(text: str) -> list[str]:
    """The sentences of one turn that name who asks next: those that call a question, or the
    whole of a short turn that says "go ahead" ("Next one, Laura Chen, Citi. Go ahead.")."""
    if len(text) < 200 and re.search(r"(?i)\bgo ahead\b", text):
        return [text]
    return [s for s in _SENTENCE_END.split(text) if _CALLING.search(s)]


def complete(rows: list[Any]) -> bool:
    """A call transcript with its question and answer turns: enough turns, and executives
    who answer. A summary or prepared-remarks-only copy names only some speakers."""
    return len(rows) >= CALL_TURNS and bool(answer_rows(rows))


def speaker_changes(store: KernelStore, issuer_id: int, calls: dict[str, list[Any]]) -> int:
    """An executive who answered on each of the two complete calls before the latest and does
    not speak on it, or one who answers on the latest and spoke on neither before."""
    ends = [end for end, rows in calls.items() if complete(rows)]
    if len(ends) < 3 or ends[-1] != list(calls)[-1]:
        return 0
    first, second, latest = ends[-3:]
    spoke = {e: {str(r["speaker"]) for r in calls[e] if r["speaker"]} for e in ends[-3:]}
    answered = {
        e: {
            n: said
            for n, said in answer_rows(calls[e]).items()
            if len(said) >= SPEAKER_TURNS and not _NOT_PERSON.search(n)
        }
        for e in ends[-3:]
    }

    def held(name: str, among: Collection[str]) -> bool:
        return any(same_person(name, other) for other in among)

    changed = [
        (
            f"{name}, who answered analysts on the {first} and {second} calls, did not speak "
            f"on the {latest} call.",
            int(answered[second][name][0]["id"]),
        )
        for name in sorted(answered[second])
        if held(name, answered[first]) and not held(name, spoke[latest])
    ]
    changed += [
        (
            f"{name} answered analysts on the {latest} call and spoke on neither of the two "
            "calls before it.",
            int(answered[latest][name][0]["id"]),
        )
        for name in sorted(answered[latest])
        if not held(name, spoke[first] | spoke[second])
    ]
    return sum(
        _alert(
            store,
            issuer_id,
            "disclosure:executive_speaker_change",
            line,
            f"[p:{pid}] An absence can be a schedule matter; a release or 8-K names a role change.",
            latest,
        )
        for line, pid in changed
    )


# --- KPI topics on calls --------------------------------------------------------------------


def kpi_phrases(label: str) -> list[str]:
    """The short spoken forms of one KPI label: its clauses without notes or a lone generic
    word (legacy ``longitudinal._split_kpi_phrases``)."""
    out: list[str] = []
    for clause in re.split(r"[;,]", _LABEL_NOTE.sub("", label).replace("_", " ")):
        phrase = " ".join(clause.split()).strip(" -")
        lone_generic = " " not in phrase and phrase.lower() in _GENERIC
        if 2 <= len(phrase) <= 40 and re.search(r"[A-Za-z]{3,}", phrase) and not lone_generic:
            out.append(phrase)
    return out


def mention(rows: list[Any], phrases: list[str]) -> int | None:
    """The first passage of a call that names one of the phrases."""
    found = re.compile(
        "|".join(r"(?<![A-Za-z])" + re.escape(p) + r"(?![A-Za-z])" for p in phrases), re.I
    )
    return next((int(r["id"]) for r in rows if found.search(str(r["text"]))), None)


def _topics(store: KernelStore, issuer_id: int, ticker: str, calls: dict[str, list[Any]]) -> int:
    ends = [end for end, rows in calls.items() if complete(rows)][-TOPIC_CALLS - 1 :]
    if len(ends) <= TOPIC_CALLS or ends[-1] != list(calls)[-1]:
        return 0  # a summary copy of the latest call leaves topics out: no claim
    added = 0
    asked: set[tuple[str, ...]] = set()  # two KPI labels with the same spoken form: one check
    for _, label in store.metric_labels(issuer_id, f"kpi:{ticker}:"):
        phrases = kpi_phrases(label)
        if tuple(phrases) in asked:
            continue
        asked.add(tuple(phrases))
        seen = [mention(calls[end], phrases) for end in ends] if phrases else []
        if seen and seen[-1] is None and all(seen[:-1]):
            added += _alert(
                store,
                issuer_id,
                "disclosure:transcript_topic_disappeared",
                f"{label} was named on the {ends[0]} and {ends[-2]} calls and not on the "
                f"{ends[-1]} call.",
                f"[p:{seen[-2]}]",
                ends[-1],
            )
    return added


# --- guidance practice ----------------------------------------------------------------------


def _quarter(day: str) -> int:
    return int(day[:4]) * 4 + (int(day[5:7]) - 1) // 3


def _quarter_end(quarter: int) -> str:
    year, index = divmod(quarter, 4)
    following = dt.date(year + (index == 3), (index + 1) % 4 * 3 + 1, 1)
    return (following - dt.timedelta(days=1)).isoformat()


def cadence(present: list[int], as_of: int) -> tuple[int, int] | None:
    """(quarters silent since the last present one, longest earlier gap) over sorted
    quarters; ``None`` under four (legacy ``metric_lifecycle.gap_calibration``)."""
    if len(present) < GUIDED_MIN:
        return None
    return as_of - present[-1], max([b - a for a, b in itertools.pairwise(present)] + [1])


def stopped(found: tuple[int, int] | None) -> bool:
    return found is not None and found[0] >= SILENT_MIN and found[0] > found[1]


def guided(store: KernelStore, ticker: str) -> tuple[dict[int, tuple[int, str]], int] | None:
    """Quarter -> (a claim fact id, the call's period end) for each quarter whose call made a
    claim, and the last quarter commitments were looked for in."""
    from kernel import commitments  # commitments imports loop, which imports this module

    made: dict[int, tuple[int, str]] = {}
    for claim in commitments.claims(store, ticker, every=True):
        if claim.made:
            made.setdefault(_quarter(claim.made), (claim.fact_id, claim.made[:10]))
    looked = [
        _quarter(str(d["period_end"]))
        for r in store.runs("commitments")
        if r["status"] == "ok"  # an unreadable answer looked at nothing
        for d in [json.loads(r["detail_json"] or "{}")]
        if d.get("ticker") == ticker and d.get("period_end")
    ]
    return (dict(sorted(made.items())), max([*made, *looked])) if made else None


def _guidance(store: KernelStore, issuer_id: int, ticker: str) -> int:
    got = guided(store, ticker)
    if got is None:
        return 0
    made, as_of = got
    present = list(made)
    fact_id, last = made[present[-1]]
    added = 0
    found = cadence(present, as_of)
    if found is not None and stopped(found):
        others = 0
        for other in store.portfolio_tickers():
            them = guided(store, other) if other != ticker else None
            if them and stopped(cadence(list(them[0]), them[1])):
                others += abs(max(them[0]) - present[-1]) <= 1
        wave = (
            f" {others} other held names stopped in the same window: a wave, not one company's choice."
            if others >= WAVE_OTHERS
            else ""
        )
        added += _alert(
            store,
            issuer_id,
            "disclosure:guidance_withdrawn",
            f"Management gave no guidance after the call for the quarter ending {last}.",
            f"It guided on {len(present)} calls; none in the {found[0]} quarters since, longer "
            f"than its longest earlier gap of {found[1]}.{wave} [f:{fact_id}]",
            _quarter_end(as_of),
        )
    earlier = cadence(present[:-1], present[-1]) if as_of == present[-1] else None
    if earlier is not None and stopped(earlier):
        added += _alert(
            store,
            issuer_id,
            "disclosure:guidance_resumed",
            f"Management gave guidance again on the call for the quarter ending {last}.",
            f"It had given none for {earlier[0]} quarters, longer than its longest earlier gap "
            f"of {earlier[1]}. [f:{fact_id}]",
            last,
        )
    return added


def _sections(store: KernelStore, doc: Any) -> tuple[dict[str, list[Any]], int]:
    """Risk factors and MD&A passages of one annual or quarterly report, and how many items
    the filing parsed into."""
    rows = [
        (r, json.loads(r["locator_json"] or "{}"))
        for r in store.passages(document_id=int(doc["id"]))
    ]
    places = {
        (str(loc.get("part") or "-"), str(loc["item"]))
        for _, loc in rows
        if loc.get("item") and loc.get("item") != "cover"
    }
    form = form_layout(places, str(doc["kind"]))
    out: dict[str, list[Any]] = defaultdict(list)
    for row, loc in rows:
        section = SWEEP_SECTIONS.get((form, str(loc.get("part") or "-"), str(loc.get("item"))))
        if section:
            out[section].append(row)
    return out, len(places)


def outlooks(text: str) -> set[str]:
    """Capitalized Outlook, Guidance and Forecast phrases, accounting guidance left out."""
    return {
        " ".join(m.group().split())
        for m in _OUTLOOK.finditer(text)
        if not _ACCOUNTING.search(m.group())
    }


def _mdna(store: KernelStore, issuer_id: int, docs: list[Any]) -> int:
    seen: dict[str, dict[int, int]] = defaultdict(dict)  # phrase -> quarter -> passage id
    filed: list[int] = []
    for doc in docs:
        rows = _sections(store, doc)[0].get("MD&A", [])
        if rows and doc["period_end"]:
            quarter = _quarter(str(doc["period_end"]))
            filed.append(quarter)
            for row in rows:
                for phrase in outlooks(str(row["text"])):
                    seen[phrase].setdefault(quarter, int(row["id"]))
    added = 0
    for phrase, quarters in sorted(seen.items()):
        present = sorted(quarters)
        found = cadence(present, max(filed))
        if found is not None and stopped(found):
            added += _alert(
                store,
                issuer_id,
                "disclosure:guidance_withdrawn",
                f"The MD&A heading {phrase!r} has not appeared since the filing for quarter "
                f"{present[-1] // 4}Q{present[-1] % 4 + 1}.",
                f"It is absent from {found[0]} quarters of filings, longer than its longest "
                f"earlier gap of {found[1]}. [p:{quarters[present[-1]]}]",
                _quarter_end(max(filed)),
            )
    return added


# --- section similarity ---------------------------------------------------------------------


def overlap(a: str, b: str) -> float:
    """Word-set Jaccard of two texts (legacy ``item_diff._similarity``)."""
    x, y = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    return len(x & y) / len(x | y) if x and y else 0.0


def bucket(day: str) -> str:
    """The calendar quarter a filing period belongs to; a January year end joins December."""
    shifted = dt.date.fromisoformat(day[:10]) - dt.timedelta(days=31)
    return f"{shifted.year}Q{(shifted.month - 1) // 3 + 1}"


def _pairs(store: KernelStore, issuer_id: int) -> list[tuple[str, str, Any, list[Any], list[Any]]]:
    """(section, kind, current document, its passages, the prior filing's passages) for each
    report kind with two filings held."""
    out: list[tuple[str, str, Any, list[Any], list[Any]]] = []
    for kind in ("sec_annual_report", "sec_quarterly_report"):
        held = store.documents(issuer_id=issuer_id, kinds=[kind])
        if len(held) < 2 or not held[0]["period_end"]:
            continue
        (now, parsed), (before, parsed_before) = (
            _sections(store, held[0]),
            _sections(store, held[1]),
        )
        if min(parsed, parsed_before) < PARSED_SHARE * max(parsed, parsed_before):
            continue  # one filing's items were not found: no change is claimed
        for section, rows in now.items():
            if section in before:
                out.append((section, kind, held[0], rows, before[section]))
    return out


def _texts(rows: list[Any]) -> list[tuple[str, int]]:
    return [(str(r["text"]), int(r["id"])) for r in rows]


def similarity(store: KernelStore) -> dict[str, int]:
    """Section shifts across the held book, run once a pass after every issuer's reports are
    fetched, so each name is ranked against all its peers."""
    found: list[tuple[int, str, str, Any, list[Any], list[Any], float]] = []
    changes: dict[tuple[str, str, str], dict[int, float]] = defaultdict(dict)
    for ticker in store.portfolio_tickers():
        issuer_id = store.ensure_issuer(ticker)
        for section, kind, doc, rows, prior in _pairs(store, issuer_id):
            change = 1 - overlap(
                " ".join(str(r["text"]) for r in rows), " ".join(str(r["text"]) for r in prior)
            )
            changes[(section, kind, bucket(str(doc["period_end"])))][issuer_id] = change
            found.append((issuer_id, section, kind, doc, rows, prior, change))
    added: dict[str, int] = {}
    for issuer_id, section, kind, doc, rows, prior, change in found:
        period = bucket(str(doc["period_end"]))
        peers = [c for i, c in changes[(section, kind, period)].items() if i != issuer_id]
        rank_ = (sum(p < change for p in peers) + 0.5 * sum(p == change for p in peers)) / max(
            len(peers), 1
        )
        if len(peers) < MIN_PEERS or rank_ < TOP_CHANGE:
            continue
        new, gone = picks(sentences(_texts(rows)), sentences(_texts(prior)))
        if not new and not gone:
            continue  # changed words, no sentence that carries news
        report = "annual" if kind == "sec_annual_report" else "quarterly"
        ticker = store.ticker(issuer_id)
        end = str(doc["period_end"])[:10]
        detail = (
            f"{round(100 * (1 - change))} percent of its words are shared with the prior one; "
            f"more change than {round(100 * rank_)} percent of {len(peers)} other held names "
            f"in {period}."
        )
        detail += f" Added: {_quoted(new)}" if new else ""
        detail += f" Removed: {_quoted(gone)}" if gone else ""
        added[ticker] = added.get(ticker, 0) + _alert(
            store,
            issuer_id,
            "disclosure:section_similarity_shift",
            f"The {section} section of the {report} report for {end} was rewritten more than "
            "most held names' filings.",
            detail,
            end,
        )
    return added


# --- answers: tone and non-answers ----------------------------------------------------------


def answer_rows(rows: list[Any]) -> dict[str, list[Any]]:
    """Executive -> their turns after the first question. An executive answers: of the other
    speakers after the first question, the four with the most turns and at least two (legacy
    ``longitudinal.classify_roles``)."""
    asked = analysts(rows)
    turns: dict[str, list[Any]] = defaultdict(list)
    started = False
    for row in rows:
        name = str(row["speaker"] or "")
        started = started or name in asked
        if started and name and name.lower() != "operator" and name not in asked:
            turns[name].append(row)
    for name in [n for n, said in turns.items() if _moderates(said)]:
        del turns[name]  # an investor-relations host who calls the questions
    ranked = sorted(turns, key=lambda n: -len(turns[n]))[:4]
    return {name: turns[name] for name in ranked if len(turns[name]) >= 2}


def _moderates(said: list[Any]) -> bool:
    """Most of the speaker's turns call a question, or one of them addresses the operator."""
    return sum(bool(_CALLING.search(str(r["text"]))) for r in said) * 2 >= len(said) or any(
        _TO_OPERATOR.search(str(r["text"])) for r in said
    )


def answers(rows: list[Any]) -> dict[str, tuple[str, int]]:
    """Executive -> (their answer words, capped, and first answer passage)."""
    return {
        name: (" ".join(str(r["text"]) for r in said)[:TONE_CHARS], int(said[0]["id"]))
        for name, said in answer_rows(rows).items()
    }


def non_answers(said: list[Any]) -> list[tuple[str, int]]:
    """Sentences of one executive's answers that decline to answer, with their passages."""
    return [
        (sentence, pid)
        for sentence, pid in sentences((str(r["text"]), int(r["id"])) for r in said)
        if _REFUSALS.search(sentence)
    ] + [  # short refusals ("No comment.") fall under the sentence floor
        (str(r["text"]).strip(), int(r["id"]))
        for r in said
        if len(str(r["text"]).strip()) < 40 and _REFUSALS.search(str(r["text"]))
    ]


def tone_prompt(
    ticker: str, end: str, said: dict[str, tuple[str, int]], *, template: str | None = None
) -> str:
    from kernel import loop

    lines = "\n".join(f'- {name}: "{text}"' for name, (text, _) in sorted(said.items()))
    body = loop.skill_body("tone", {"ticker": ticker, "period_end": end}, text=template)
    return (
        f"{body}\n<answers>\n{lines}\n</answers>\n"
        'Return JSON only: {"tone": {"<speaker name>": {"score": <number>, "rationale": '
        '"<one sentence>", "quote": "<8 to 25 words copied exactly from that speaker\'s '
        'answers that most drove the score>"}}}'
    )


def parse_tone(text: str) -> dict[str, tuple[float, str, str]]:
    try:
        loaded: object = json.loads(text)
    except ValueError:
        return {}
    tone: object = cast(dict[str, Any], loaded).get("tone") if isinstance(loaded, dict) else None
    rows = cast(dict[str, Any], tone) if isinstance(tone, dict) else {}
    out: dict[str, tuple[float, str, str]] = {}
    for name, row in rows.items():
        entry = cast(dict[str, Any], row) if isinstance(row, dict) else {}
        score: object = entry.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            why = str(entry.get("rationale") or "")[:300]
            said = str(entry.get("quote") or "")[:400]
            out[name] = (max(-1.0, min(1.0, float(score))), why, said)
    return out


def locate(said: list[Any], words: str) -> int | None:
    """The passage of one speaker's answers that holds ``words`` verbatim (case and spacing
    aside): a model's quote is kept only where the source says it."""
    wanted = " ".join(words.lower().split()).strip(" \"'.")
    if len(wanted) < 12:
        return None
    return next(
        (int(r["id"]) for r in said if wanted in " ".join(str(r["text"]).lower().split())), None
    )


def read_tone(
    ticker: str,
    end: str,
    said: dict[str, tuple[str, int]],
    turns: Mapping[str, list[Any]],
    writer: Callable[[str], str],
    *,
    model: str | None = None,
    template: str | None = None,
    asked: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Score one call's executive answers and locate quotes with no database access."""
    from kernel import artifacts

    prompt_text = tone_prompt(ticker, end, said, template=template) if asked is None else asked
    key = hashlib.sha256(f"{TONE_PROMPT}\n{prompt_text}".encode()).hexdigest()
    answer = writer(prompt_text)
    answered_model = artifacts.answered_by(answer, model)
    scores = parse_tone(answer)
    kept: dict[str, dict[str, Any]] = {}
    rejected = 0
    for name, (score, why, words) in scores.items():
        if name not in said:
            rejected += 1
            continue
        found = locate(turns[name], words)
        kept[name] = {
            "score": score,
            "rationale": why,
            "passage_id": found if found is not None else said[name][1],
            "quote": quote(words, 200) if found is not None else None,
        }
    detail: dict[str, Any] = {
        "ticker": ticker,
        "period_end": end,
        "input_sha256": key,
        "prompt_version": TONE_PROMPT,
        "returned": len(scores),
        "admitted": len(kept),
        "rejected": rejected,
        "quotes_located": sum(1 for v in kept.values() if v.get("quote") is not None),
        "scores": kept,
    }
    if answered_model is not None:
        detail["model"] = answered_model
    return kept, detail


def store_tone(store: KernelStore, detail: Mapping[str, Any]) -> None:
    """Persist one tone-scoring run row."""
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {
            "job": "tone",
            "started_at": stamp,
            "ended_at": stamp,
            "status": "ok",
            "detail_json": json.dumps(dict(detail) | {"prompt_version": TONE_PROMPT}),
        },
    )
    if own:
        store.commit()


def score_tone(
    store: KernelStore,
    ticker: str,
    writer: Callable[[str], str],
    *,
    model: str | None = None,
) -> dict[str, str]:
    """One LLM score per executive for each call on file not yet scored on its current text
    and prompt (cached by input hash). Scores are model judgments, kept in ``runs`` (job
    ``tone``)."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        return {}
    done = {json.loads(r["detail_json"] or "{}").get("input_sha256") for r in store.runs("tone")}
    out: dict[str, str] = {}
    for end, rows in calls_held(store, issuer_id).items():
        turns = answer_rows(rows)
        said = answers(rows)
        asked = tone_prompt(ticker, end, said)
        key = hashlib.sha256(f"{TONE_PROMPT}\n{asked}".encode()).hexdigest()
        if not said or key in done:
            out[end] = "no_answers" if not said else "reused"
            continue
        try:
            kept, detail = read_tone(ticker, end, said, turns, writer, model=model, asked=asked)
        except Exception as error:  # one call's failure must not stop the pass
            out[end] = f"failed:{type(error).__name__}"
            continue
        store_tone(store, detail)
        out[end] = f"scored:{len(kept)}"
    return out


def surprise(store: KernelStore, ticker: str, end: str) -> float | None:
    """The published EPS surprise, in percent, for the quarter ending within 45 days of ``end``,
    capped at 50 points: a near-zero estimate makes the percent meaningless past that. None for
    a surprise that sets GAAP EPS against an adjusted estimate (``market.mixed_basis``), so a
    false miss never enters the book-wide fit; a row stored before the mark is checked here."""
    day = dt.date.fromisoformat(end[:10])
    for key in store.series_keys(ticker, "consensus"):
        head, _, quarter = key.rpartition(":")
        if (
            head == f"surprise:{ticker}:eps_pct"
            and abs((dt.date.fromisoformat(quarter) - day).days) <= 45
        ):
            got = store.series(key, latest_only=True)
            if got and got[0]["value"] is not None:
                cut, detail = float(got[0]["value"]), json.loads(got[0]["detail_json"] or "{}")
                if detail.get("basis_mismatch") or market.mixed_basis(
                    detail.get("actual"),
                    cut,
                    functools.partial(market.gaap_eps, store, ticker, quarter),
                ):
                    return None
                return max(-SURPRISE_CAP, min(SURPRISE_CAP, cut))
    return None


def fit(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Least squares ``y = a + b x``; ``None`` under ten points or with no spread in x."""
    if len(points) < TONE_MIN_OBS:
        return None
    mx, my = (sum(p[i] for p in points) / len(points) for i in (0, 1))
    spread = sum((x - mx) ** 2 for x, _ in points)
    if spread == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in points) / spread
    return my - slope * mx, slope


def scored_calls(store: KernelStore) -> dict[tuple[str, str], dict[str, Any]]:
    """(ticker, period end) -> executive scores, from the latest scoring of each call on the
    current tone prompt: scores from another rubric are not comparable."""
    scored: dict[tuple[str, str], dict[str, Any]] = {}
    for r in store.runs("tone"):
        d = json.loads(r["detail_json"] or "{}")
        if d.get("prompt_version") == TONE_PROMPT:
            scored[(str(d["ticker"]), str(d["period_end"]))] = cast(dict[str, Any], d["scores"])
    return scored


class ToneHistory(NamedTuple):
    name: str
    calls: list[tuple[str, float, float | None, float | None]]  # end, score, surprise, residual
    shift: float  # latest residual less the mean of the earlier ones
    baseline: int  # earlier calls in that mean


def tone_histories(
    store: KernelStore, ticker: str, calls: Mapping[str, list[Any]]
) -> tuple[list[ToneHistory], dict[str, Any]] | str:
    """Each executive's residual tone history over the calls on file, and the book context
    (median score, observations, fit). A string says why no shift can be claimed."""
    scored = scored_calls(store)
    ends = [end for end in calls if (ticker, end) in scored]
    if len(ends) < 2:
        return "too_few_calls"
    cuts = {k: surprise(store, *k) for k in scored}
    points = [
        (cut, float(v["score"]))
        for k, s in scored.items()
        for cut in [cuts[k]]
        if cut is not None
        for v in s.values()
    ]
    line = fit(points)
    if line is None:
        return "too_few_observations"
    if cuts[(ticker, ends[-1])] is None:
        return "no_surprise"
    out: list[ToneHistory] = []
    for name in sorted(scored[(ticker, ends[-1])]):
        rows: list[tuple[str, float, float | None, float | None]] = []
        for end in ends:
            got = scored[(ticker, end)].get(name)
            if got is None:
                continue
            cut = cuts[(ticker, end)]
            score = float(got["score"])
            rows.append((end, score, cut, None if cut is None else score - line[0] - line[1] * cut))
        earlier = [r[3] for r in rows[:-1] if r[3] is not None]
        latest = rows[-1][3] if rows and rows[-1][0] == ends[-1] else None
        if earlier and latest is not None:
            out.append(ToneHistory(name, rows, latest - statistics.fmean(earlier), len(earlier)))
    book = {
        "median": statistics.median(y for _, y in points),
        "observations": len(points),
        "slope": line[1],
    }
    return out, book


def tone_shift(
    store: KernelStore, issuer_id: int, ticker: str, calls: dict[str, list[Any]]
) -> int | str:
    got = tone_histories(store, ticker, calls)
    if isinstance(got, str):
        return 0 if got == "too_few_calls" else got
    histories, book = got
    scored = scored_calls(store)
    added = 0
    for history in histories:
        if abs(history.shift) < TONE_SHIFT:
            continue
        end = history.calls[-1][0]
        before = history.calls[-2][0]
        rise = history.shift > 0
        trail = ", ".join(f"{month(e)} {s:+.1f}" for e, s, _, _ in history.calls)
        cut = history.calls[-1][2]
        verdict = (
            "rose above what the earnings surprise and the executive's own history explain: "
            "a caution, not good news"
            if rise
            else "fell below what the earnings surprise and the executive's own history "
            "explain: more hedged than usual"
        )
        said: list[str] = []
        for e in (before, end):
            entry = scored[(ticker, e)][history.name]
            words = entry.get("quote") or ""
            said.append(
                f'{month(e)}: "{words}" [p:{entry["passage_id"]}]'
                if words
                else f"[p:{entry['passage_id']}]"
            )
        added += _alert(
            store,
            issuer_id,
            "disclosure:abnormal_tone_shift",
            f"{history.name}'s answer tone on the {end} call {verdict}.",
            f"Scores by call: {trail} (LLM judgment, {TONE_PROMPT}: -1 evasive to +1 specific "
            f"and committal). Book median {book['median']:+.1f} over {book['observations']} "
            f"scored answers; EPS surprise {cut:+.1f}% on this call. Residual move "
            f"{history.shift:+.2f} against the mean of {history.baseline} earlier calls."
            + (
                " Tone above what results explain has preceded weaker later earnings."
                if rise
                else ""
            )
            + " "
            + " ".join(said),
            end,
        )
    return added


def non_answer_rises(store: KernelStore, issuer_id: int, calls: dict[str, list[Any]]) -> int:
    """A rise in one executive's non-answers on the latest call against the earlier calls."""
    ends = list(calls)
    if len(ends) < 2:
        return 0
    counted: dict[str, dict[str, list[tuple[str, int]]]] = defaultdict(dict)
    for end in ends:
        for name, said in answer_rows(calls[end]).items():
            counted[name][end] = non_answers(said)
    added = 0
    for name, by_call in sorted(counted.items()):
        if ends[-1] not in by_call or len(by_call) < 2:
            continue
        now = by_call[ends[-1]]
        mean = statistics.fmean(len(v) for e, v in by_call.items() if e != ends[-1])
        if len(now) < NON_ANSWER_MIN or len(now) < mean + NON_ANSWER_RISE:
            continue
        trail = ", ".join(f"{month(e)} {len(v)}" for e, v in sorted(by_call.items()))
        added += _alert(
            store,
            issuer_id,
            "disclosure:non_answer_rise",
            f"{name} declined to answer more often on the {ends[-1]} call than on earlier calls.",
            f'Non-answers by call: {trail} (phrases such as "not going to comment" or "too '
            f'early to say", counted in code); the earlier mean is {mean:.1f}. ' + _quoted(now[:2]),
            ends[-1],
        )
    return added


def _reports(store: KernelStore, ticker: str, issuer_id: int) -> None:
    """The latest annual report and 10-Q, looked for at most once a day while the newest held
    report ends more than 135 days ago (a quarter plus the filing window)."""
    today = dt.date.today()
    held = store.documents(issuer_id=issuer_id, kinds=sorted(extract.REPORT_KINDS))
    newest = max((str(d["period_end"] or "")[:10] for d in held), default="")
    looked = {
        (d.get("ticker"), d.get("day"))
        for r in store.runs("sweep_reports")
        for d in [json.loads(r["detail_json"] or "{}")]
    }
    if newest >= (today - dt.timedelta(days=135)).isoformat() or (ticker, str(today)) in looked:
        return
    for got in acquire.sec_reports(store, ticker=ticker, today=today):
        if got.document_id is not None and not got.reused:
            extract.document(store, got.document_id)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    detail = json.dumps({"ticker": ticker, "day": str(today)})
    store.insert_one(
        "runs", {"job": "sweep_reports", "started_at": stamp, "status": "ok", "detail_json": detail}
    )


def run(store: KernelStore, ticker: str, root: Path = thesis.DEFAULT_ROOT) -> dict[str, int | str]:
    """Every code detector for one issuer (tone uses stored scores only); a fetch failure
    stops only the filing detectors."""
    issuer_id = store.ensure_issuer(ticker)
    calls = calls_held(store, issuer_id)
    done: dict[str, int | str] = {
        "tags": stopped_tags(store, issuer_id, ticker, root),
        "definitions": definition_changes(store, issuer_id, ticker, root),
        "basis_breaks": propose_basis_breaks(store, issuer_id),
        "speakers": speaker_changes(store, issuer_id, calls),
        "topics": _topics(store, issuer_id, ticker, calls),
        "guidance": _guidance(store, issuer_id, ticker),
        "tone": tone_shift(store, issuer_id, ticker, calls),
        "non_answers": non_answer_rises(store, issuer_id, calls),
    }
    try:
        _reports(store, ticker, issuer_id)
        done["items"] = _annual(store, ticker, issuer_id)
        _prior(store, ticker, issuer_id, "sec_quarterly_report", frozenset({"10-Q"}))
        reports = store.documents(
            issuer_id=issuer_id, kinds=["sec_annual_report", "sec_quarterly_report"]
        )
        done["guidance"] = int(done["guidance"]) + _mdna(store, issuer_id, reports)
    except (requests.RequestException, ValueError) as error:
        done["items"] = f"fetch_failed:{type(error).__name__}"
    closed = hygiene(store)
    if closed:
        done["closed"] = closed
    return done


def _cited_item(
    store: KernelStore, key: str, text: str, read: dict[int, dict[str, Item]]
) -> Item | None:
    """The whole item ``key`` of the filing that ``text`` cites: the cited passage itself can
    be only its first words. ``read`` holds the filings this pass has loaded."""
    cited = store.passages(ids=[int(n) for n in _CITED.findall(text)])
    if not cited:
        return None
    doc = int(cited[0]["document_id"])
    if doc not in read:
        read[doc] = _items(store, doc)
    return read[doc].get(key)


def stale_item(store: KernelStore, row: sqlite3.Row, read: dict[int, dict[str, Item]]) -> bool:
    """A stored item alert that ``items`` no longer raises: an item the form leaves empty
    (``left_empty``), or a "cut" of one already short or not much shorter now. An alert whose
    filings no longer hold the item stays."""
    found = _ITEM_KEY.match(str(row["body"]))
    if str(row["kind"]) not in ITEM_KINDS or found is None:
        return False
    key = found.group()
    head, _, said = str(row["body"]).partition(_PRIOR_SAID)
    now, before = _cited_item(store, key, head, read), _cited_item(store, key, said, read)
    if left_empty(key, now, before):
        return True
    return before is not None and _CUT_SHORT in head and not cut_short(now, before)


def hygiene(store: KernelStore) -> int:
    """Close the open alerts, over every name, that no view needs: a cut kind, a row from before
    the ``[q:]`` rewrite, a ``stale_item``, one past ``EXPIRE_DAYS``, and one whose kind has an
    open alert on the same name for a later quarter. Nothing is deleted. ``definition_changed``
    is never closed here: it is the only record of the break, and a closed alert is not raised
    again. An ``ops:`` note only ages out: each stands for its own quarter's readout, and a
    saved readout closes it."""
    rows = store.alerts(limit=-1)  # SQLite reads a negative limit as none
    cutoff = (dt.datetime.now(dt.UTC).date() - dt.timedelta(days=EXPIRE_DAYS)).isoformat()
    read: dict[int, dict[str, Item]] = {}
    kept = {int(r["id"]) for r in shown(rows) if not stale_item(store, r, read)}
    newest: dict[tuple[int | None, str], str] = {}
    for row in rows:
        if int(row["id"]) in kept:
            slot = (row["issuer_id"], str(row["kind"]))
            newest[slot] = max(newest.get(slot, ""), bucket(period(row)))

    def done_with(row: sqlite3.Row) -> bool:
        if str(row["kind"]) == "disclosure:definition_changed":
            return False
        if str(row["created_at"])[:10] < cutoff:
            return True
        if int(row["id"]) not in kept:
            return not str(row["kind"]).startswith("ops:")
        return bucket(period(row)) < newest[(row["issuer_id"], str(row["kind"]))]

    ids = [int(r["id"]) for r in rows if done_with(r)]
    if not ids:
        return 0
    own = not store.in_transaction
    if own:
        store.begin()
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    closed = store.resolve_alerts_bulk(stamp, alert_ids=ids)
    if own:
        store.commit()
    return closed


# --- views: rank, quarter and the five-per-quarter fold -------------------------------------


def plain(body: str) -> str:
    """An alert body without its ``[q:]`` quarter mark."""
    return _MARK.sub("", body)


def period(row: sqlite3.Row) -> str:
    """The quarter end an alert belongs to: its ``[q:]`` mark, else (rows stored before the
    mark) the last calendar quarter end before it was found."""
    found = _MARK.search(str(row["body"]))
    if found:
        return found.group(1)
    day = dt.date.fromisoformat(str(row["created_at"])[:10]) - dt.timedelta(days=1)
    return _quarter_end(_quarter(day.isoformat()) - 1)


def rank(row: sqlite3.Row) -> int:
    """Materiality, 1 first: owner KPI > guidance withdrawn > tone or non-answers > risk
    factors or MD&A rewritten with quotes > executive change > topic gone > other."""
    kind, body = str(row["kind"]), str(row["body"])
    if "an owner KPI" in body or "thesis rule" in body:
        return 1
    if kind == "disclosure:section_similarity_shift" and '"' in body:
        return 4
    return _RANK.get(kind, 7)


def shown(rows: Iterable[sqlite3.Row]) -> list[sqlite3.Row]:
    """Disclosure changes a view shows: not a cut kind, not a row the rewritten detectors
    replace, and not a note on the loop itself (``ops:``), which is no evidence on a company."""
    return [
        r
        for r in rows
        if str(r["kind"]) not in HIDDEN
        and not str(r["kind"]).startswith("ops:")
        and not (str(r["kind"]) in REWRITTEN and not _MARK.search(str(r["body"])))
    ]


def grouped(
    rows: Iterable[sqlite3.Row],
) -> list[tuple[str, str, list[sqlite3.Row]]]:
    """(ticker, quarter end, alerts ranked) by name, newest quarter first."""
    groups: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in shown(rows):
        groups[(str(row["ticker"] or ""), period(row))].append(row)
    ordered = sorted(groups, key=lambda k: (k[0], -dt.date.fromisoformat(k[1]).toordinal()))
    return [
        (ticker, end, sorted(groups[(ticker, end)], key=lambda r: (rank(r), -int(r["id"]))))
        for ticker, end in ordered
    ]


def for_period(store: KernelStore, issuer_id: int, period_end: str) -> list[dict[str, Any]]:
    """One name's open alerts for the quarter ending within 45 days of ``period_end``, ranked:
    readout evidence the writer may cite."""
    day = dt.date.fromisoformat(period_end[:10])
    out: list[dict[str, Any]] = []
    for _, end, rows in grouped(store.alerts(issuer_id=issuer_id, limit=10_000)):
        if abs((dt.date.fromisoformat(end) - day).days) <= 45:
            out += [
                {
                    "rank": rank(r),
                    "kind": label(str(r["kind"])),
                    "said": plain(str(r["body"])),
                }
                for r in rows
            ]
    return out


def label(kind: str) -> str:
    return kind.split(":", 1)[-1].replace("_", " ")


def definition(kind: str) -> str:
    return DEFINITIONS.get(kind.split(":", 1)[-1], "")
