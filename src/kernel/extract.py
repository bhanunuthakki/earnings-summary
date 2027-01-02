"""``extract.document``: turn one acquired document into facts or passages.

Two extractors, chosen by document kind:

- ``sec_companyfacts_snapshot``: SEC XBRL companyfacts JSON to reported financial facts.
  A line item takes the first tag in its ladder (``xbrl_ladders.json``) that has data for a
  period. The value from the latest filing is admitted. An older filing's different value
  is kept as ``superseded`` (reason ``restated_in_later_filing``), so a restatement never
  erases the first report.
- Transcripts (PDF or text): speaker turns, split into passages of about 1,500
  characters at sentence ends.
- Any other issuer PDF or HTML (press release, shareholder letter, slides): page text in
  the same passage size, located by page.
- An earnings release (SEC 8-K/6-K exhibit or issuer press release) also gets one ``table``
  passage per table, with ``cells_json``, and reported facts for the rows that
  ``release_lines.json`` maps (``kernel.release``) and the segment tables ``issuers.json``
  names (``kernel.segments``). Its page text leaves those tables out. A release that gives
  text and no fact is ``extracted`` with the reason ``text_only``: it is prose, or its tables
  were not understood. ``retry_text_only`` reads it again, once per version of the readers.
- ``sec_xbrl_instance`` (a periodic report's XBRL instance): segment, product and area
  facts, the quarters they imply and any change of members (``kernel.segments``), and the
  annual revenue-by-geography facts (``kernel.geography``). Each extractor runs once per
  instance, whichever tool kept the document first.

Coverage records acquisition and extraction as separate statuses.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import io
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from importlib import resources
from typing import Any, NamedTuple, cast

from kernel import acquire, calc, facts, geography, issuers, release, roster, segments, tables
from kernel.store import KernelStore

COMPANYFACTS_EXTRACTOR = "kernel.extract.companyfacts"
TRANSCRIPT_EXTRACTOR = "kernel.extract.transcript"
TEXT_EXTRACTOR = "kernel.extract.page_text"
SECTION_EXTRACTOR = "kernel.extract.filing_section"
# 3: "I tem" drop-cap headings, page-header "Part" lines skipped; 2: a short body item is kept
SECTION_VERSION = "3"
EXTRACTOR_VERSION = "1"
FILING_FORMS = {"10-Q", "10-K", "10-Q/A", "10-K/A", "20-F", "20-F/A", "40-F", "6-K", "6-K/A"}
TRANSCRIPT_KINDS = {"ir_transcript", "earnings_call_transcript"}
RELEASE_KINDS = {"sec_earnings_filing", "ir_press_release"}
TEXT_ONLY = "text_only"  # the reason of a release with passages and no fact
TEXT_ONLY_JOB = "release_text_only"  # one run per read of a text-only release
_RELEASE_READERS = (
    "extract.py",
    "facts.py",
    "issuers.json",
    "issuers.py",
    "release.py",
    "release_lines.json",
    "segments.py",
    "tables.py",
)
REPORT_KINDS = {"sec_annual_report", "sec_quarterly_report"}
FORM4_KIND = "sec_insider_filing"  # SEC Form 4 or 5 ownership XML
FORM4_EXTRACTOR = "kernel.extract.form4"
_HEADING = re.compile(
    r"(?i)^(?:p\s?art\s+(?P<part>iv|i{1,3})\b.{0,80}|i\s?tem\s+(?P<item>\d{1,2}[a-d]?)\b\s*[.:\u2014-]?\s*(?P<title>.{0,180}))$"
)
_BLOCK_END = re.compile(r"(?i)<(?:br|/p|/div|/tr|/h\d|/li|/table)\b[^>]*>")
MIN_SECTION = 300  # characters; a table-of-contents entry is shorter
_TABLE_BLOCK = re.compile(r"(?is)<table\b.*?</table>")
_UNITS = {"monetary": None, "per_share": "/shares", "shares": "shares"}
_QUARTER_BY_OFFSET = {3: "Q1", 6: "Q2", 9: "Q3", 0: "Q4"}


@dataclass(frozen=True)
class Extracted:
    document_id: int
    status: str  # extracted | reused | failed | unsupported
    facts: int = 0
    passages: int = 0
    reason: str | None = None


def ladders() -> list[dict[str, Any]]:
    text = resources.files("kernel").joinpath("xbrl_ladders.json").read_text(encoding="utf-8")
    return cast(list[dict[str, Any]], json.loads(text))


def _ladder_value(ladder: dict[str, Any], entry: dict[str, Any]) -> float:
    """The filed value in the line's sign. A ``magnitude`` line is never negative: an issuer
    can file its stock pay as a deduction in one form and as an add-back in the next."""
    value = float(entry["val"]) * int(ladder["sign"])
    return abs(value) if ladder.get("magnitude") else value


def _date(text: str) -> dt.date:
    return dt.date.fromisoformat(text[:10])


def _month(end: dt.date) -> int:
    # 52/53-week years end a few days either side of a month end.
    return (end - dt.timedelta(days=10)).month


def _fye_schedule(
    entries: list[dict[str, Any]], stated_fye_month: int | None = None
) -> list[tuple[str, int]]:
    """Chronological ``(cutoff_end_inclusive, fye_month)`` regimes from annual 10-K/20-F/40-F
    spans. An issuer that switches fiscal year-end keeps its earlier calendar through the last
    annual report on that calendar and uses the newer month (preferring ``stated_fye_month`` for
    the current regime) thereafter."""
    annual: dict[str, int] = {}
    for entry in entries:
        if (
            entry.get("form") in {"10-K", "20-F", "40-F"}
            and entry.get("fp") == "FY"
            and "start" in entry
            and (_date(entry["end"]) - _date(entry["start"])).days >= 350
        ):
            end = str(entry["end"])[:10]
            annual[end] = _month(_date(end))
    regimes: list[tuple[str, int]] = []
    for end, month in sorted(annual.items()):
        if regimes and regimes[-1][1] == month:
            regimes[-1] = (end, month)
        else:
            regimes.append((end, month))
    if not regimes:
        return [("9999-12-31", stated_fye_month)] if stated_fye_month is not None else []
    if stated_fye_month is not None and regimes[-1][1] != stated_fye_month:
        regimes.append(("9999-12-31", stated_fye_month))
    else:
        regimes[-1] = ("9999-12-31", regimes[-1][1])
    return regimes


def _fye_for(end: str, schedule: Sequence[tuple[str, int]]) -> int:
    for cutoff, month in schedule:
        if end <= cutoff:
            return month
    return schedule[-1][1]


def _period_type(entry: dict[str, Any], fye_month: int | Sequence[tuple[str, int]]) -> str | None:
    end = _date(entry["end"])
    month = fye_month if isinstance(fye_month, int) else _fye_for(end.isoformat(), fye_month)
    if "start" in entry:
        days = (end - _date(entry["start"])).days
        if 350 <= days <= 380:
            return "FY"
        if not 80 <= days <= 100:
            return None  # year-to-date and other spans are not stored
    return _QUARTER_BY_OFFSET.get((_month(end) - month) % 12)


_Entry = tuple[str, dict[str, Any]]


def _is_primary(unit: str, primary: str | None) -> bool:
    return primary in (None, unit.split("/")[0]) or unit == "shares"


def _entry_rank(item: _Entry, primary: str | None) -> tuple[bool, str, str]:
    return (_is_primary(item[0], primary), str(item[1].get("filed")), str(item[1]["accn"]))


def companyfacts_rows(
    payload: dict[str, Any],
    *,
    issuer_id: int,
    document_id: int,
    captured_at: str,
    stated_fye_month: int | None = None,
) -> list[dict[str, Any]]:
    """Reported fact rows from one companyfacts payload (pure). A filer with no annual report
    yet (a new registrant's first 10-Qs) gets its fiscal year end from ``stated_fye_month``
    (SEC's submissions index); with neither, nothing is placed in a quarter."""
    tagged = cast(dict[str, dict[str, Any]], payload.get("facts") or {})
    all_units = [
        (raw_unit, entry)
        for taxonomy in tagged.values()
        for concept in taxonomy.values()
        for raw_unit, entries in cast(
            dict[str, list[dict[str, Any]]], concept.get("units", {})
        ).items()
        for entry in entries
    ]
    schedule = _fye_schedule([entry for _, entry in all_units], stated_fye_month)
    if not schedule:
        return []
    ccy_counts = Counter(
        base
        for raw_unit, entry in all_units
        if entry.get("form") in FILING_FORMS
        and (base := raw_unit.split("/")[0]) != "USN"
        and re.fullmatch(r"[A-Z]{3}", base)
    )
    primary = max(ccy_counts, key=lambda u: (ccy_counts[u], u != "USD"), default=None)

    rows: list[dict[str, Any]] = []
    for ladder in ladders():
        claimed: set[tuple[str, str]] = set()
        for taxonomy, tag in ladder["rungs"]:
            concept = tagged.get(taxonomy, {}).get(tag)
            if not concept:
                continue
            found: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
            usable: list[tuple[str, dict[str, Any]]] = []
            for unit, entries in cast(dict[str, list[dict[str, Any]]], concept["units"]).items():
                if unit.split("/")[0] == "USN":
                    continue
                suffix = _UNITS[ladder["kind"]]
                if suffix == "shares" and unit != "shares":
                    continue
                if suffix == "/shares" and not unit.endswith("/shares"):
                    continue
                if suffix is None and (unit == "shares" or "/" in unit):
                    continue
                usable.extend((unit, e) for e in entries if e.get("form") in FILING_FORMS)
            for unit, entry in usable:
                period_type = _period_type(entry, schedule)
                if period_type is None:
                    continue
                key = (str(entry["end"])[:10], period_type)
                if key not in claimed:
                    found.setdefault(key, []).append((unit, entry))
            for key, candidates in found.items():
                claimed.add(key)
                has_primary = any(_is_primary(u, primary) for u, _ in candidates)
                candidates.sort(key=lambda item: _entry_rank(item, primary))
                seen: set[tuple[str, float]] = set()
                for index, (unit, entry) in enumerate(reversed(candidates)):
                    value = _ladder_value(ladder, entry)
                    if index and (unit, value) in seen:
                        continue  # the same value repeated in a later comparative column
                    seen.add((unit, value))
                    secondary = has_primary and not _is_primary(unit, primary)
                    row = _fact_row(
                        ladder["line_item"],
                        taxonomy,
                        tag,
                        unit,
                        entry,
                        key,
                        value,
                        issuer_id=issuer_id,
                        document_id=document_id,
                        captured_at=captured_at,
                        latest=index == 0 and not secondary,
                    )
                    if secondary:
                        row["reason_code"] = "non_reporting_currency"
                    rows.append(row)
            # Only flows add up over time; per-share and share counts never do.
            ytd = (
                _quarters_from_ytd(usable, schedule, primary_currency=primary)
                if ladder["kind"] == "monetary"
                else {}
            )
            for key, derived in ytd.items():
                if key not in claimed:
                    row = _derived_row(
                        ladder,
                        taxonomy,
                        tag,
                        key,
                        derived,
                        issuer_id=issuer_id,
                        document_id=document_id,
                        captured_at=captured_at,
                    )
                    rows.append(row)
                    if row["status"] == "admitted":  # else a later rung can still give it
                        claimed.add(key)
    return rows


def _quarters_from_ytd(
    usable: list[_Entry],
    fye_month: int | Sequence[tuple[str, int]],
    *,
    primary_currency: str | None = None,
) -> dict[tuple[str, str], tuple[_Entry, _Entry]]:
    """Quarters a filing gives only as year-to-date: this span minus the span 3 months shorter.

    10-Qs report cash flows as 6- and 9-month totals, and a 10-K reports no Q4.
    """
    latest: dict[tuple[str, str], _Entry] = {}
    for item in usable:
        if "start" not in item[1]:
            continue
        span = (str(item[1]["start"])[:10], str(item[1]["end"])[:10])
        if span not in latest or _entry_rank(item, primary_currency) > _entry_rank(
            latest[span], primary_currency
        ):
            latest[span] = item
    quarters: dict[tuple[str, str], tuple[_Entry, _Entry]] = {}
    for (start, end), later in latest.items():
        days = (_date(end) - _date(start)).days
        if not (170 <= days <= 200 or 260 <= days <= 290 or 350 <= days <= 380):
            continue
        for (other_start, other_end), earlier in latest.items():
            if other_start == start and 80 <= (_date(end) - _date(other_end)).days <= 100:
                if earlier[0] != later[0]:
                    continue
                month = fye_month if isinstance(fye_month, int) else _fye_for(end, fye_month)
                period_type = _QUARTER_BY_OFFSET.get((_month(_date(end)) - month) % 12)
                if period_type is not None:
                    quarters[(end, period_type)] = (earlier, later)
            elif (
                170 <= days <= 200
                and other_end == end
                and 80 <= (_date(other_end) - _date(other_start)).days <= 100
                and earlier[0] == later[0]
            ):
                # M-54: same-end 6M - Q2 -> Q1 stamped at Q2.start - 1 day.
                q1_end = (_date(other_start) - dt.timedelta(days=1)).isoformat()
                month = fye_month if isinstance(fye_month, int) else _fye_for(q1_end, fye_month)
                period_type = _QUARTER_BY_OFFSET.get((_month(_date(q1_end)) - month) % 12)
                if period_type is not None and (q1_end, period_type) not in quarters:
                    quarters[(q1_end, period_type)] = (earlier, later)
    return quarters


def _derived_row(
    ladder: dict[str, Any],
    taxonomy: str,
    tag: str,
    key: tuple[str, str],
    pair: tuple[_Entry, _Entry],
    *,
    issuer_id: int,
    document_id: int,
    captured_at: str,
) -> dict[str, Any]:
    (unit, earlier), (_, later) = pair
    value = _ladder_value(ladder, later) - _ladder_value(ladder, earlier)
    row = _fact_row(
        ladder["line_item"],
        taxonomy,
        tag,
        unit,
        later,
        key,
        value,
        issuer_id=issuer_id,
        document_id=document_id,
        captured_at=captured_at,
        latest=True,
    )
    same_end = str(earlier.get("end") or "")[:10] == str(later.get("end") or "")[:10]
    row["period_start"] = (
        str(later.get("start") or "")[:10]
        if same_end
        else (_date(str(earlier["end"])) + dt.timedelta(days=1)).isoformat()
    )
    row["kind"] = "derived"
    row["formula_id"] = "quarter_from_ytd@1"
    row["inputs_json"] = json.dumps(
        [
            {k: e.get(k) for k in ("start", "end", "val", "accn", "form", "filed")}
            for e in (later, earlier)
        ],
        sort_keys=True,
    )
    row["raw_value_text"] = f"{later['val']} - {earlier['val']}"
    reason = release.implausible_quarter(
        row["metric_key"],
        value,
        (float(later["val"]), float(earlier["val"])),
        *key,
        unit,
        magnitude=bool(ladder.get("magnitude")),
    )
    if reason is not None:
        row["status"], row["reason_code"] = "candidate", reason
    return row


def _fact_row(
    line_item: str,
    taxonomy: str,
    tag: str,
    unit: str,
    entry: dict[str, Any],
    key: tuple[str, str],
    value: float,
    *,
    issuer_id: int,
    document_id: int,
    captured_at: str,
    latest: bool,
) -> dict[str, Any]:
    currency = unit.split("/")[0] if unit != "shares" else None
    return {
        "issuer_id": issuer_id,
        "metric_key": f"fin:{line_item}",
        "period_start": entry.get("start"),
        "period_end": key[0],
        "period_type": key[1],
        "dims_json": "{}",
        "value": value,
        "unit": unit,
        "currency": currency,
        "basis": {"us-gaap": "GAAP", "ifrs-full": "IFRS"}.get(taxonomy),
        "scope": "consolidated",  # companyfacts carries entity-level values only
        "raw_label": f"{taxonomy}:{tag}",
        "raw_value_text": str(entry["val"]),
        "kind": "reported",
        "formula_id": None,
        "inputs_json": None,
        "document_id": document_id,
        "locator_json": json.dumps(
            {
                k: entry.get(k)
                for k in ("accn", "form", "filed", "fy", "fp", "frame")
                if entry.get(k) is not None
            },
            sort_keys=True,
        ),
        "extractor": COMPANYFACTS_EXTRACTOR,
        "extractor_version": EXTRACTOR_VERSION,
        "captured_at": captured_at,
        "status": "admitted" if latest else "superseded",
        "reason_code": None if latest else "restated_in_later_filing",
    }


def _unheld(
    store: KernelStore, issuer_id: int, rows: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The snapshot rows that say something new. SEC serves the whole history again for one
    changed figure, so a row an earlier snapshot gave is not stored again under a new id. A
    current figure is compared only with the newest stored one of its period: when SEC goes
    back to an earlier value, that value is stored again and wins."""

    def slot(row: Any) -> tuple[object, ...]:
        return row["metric_key"], row["period_end"], row["period_type"]

    def said(row: Any) -> tuple[object, ...]:
        return row["raw_label"], row["value"], row["unit"], row["locator_json"], row["kind"]

    seen: set[tuple[object, ...]] = set()
    newest: dict[tuple[object, ...], tuple[object, ...]] = {}
    for old in store.release_facts(issuer_id, (COMPANYFACTS_EXTRACTOR,)):  # oldest first
        seen.add(slot(old) + said(old))
        if old["status"] == "admitted":
            newest[slot(old)] = said(old)
    return [
        row
        for row in rows
        if (
            newest.get(slot(row)) != said(row)
            if row["status"] == "admitted"
            else slot(row) + said(row) not in seen
        )
    ]


# ------------------------------------------------------------------ transcripts

_DOTS = re.compile(r"^\s*\.{20,}\s*$")
_NAME = r"[A-Z\u00c0-\u00dd][\w\u00c0-\u00ff.'\u2019-]*"
_INLINE = re.compile(rf"^\s*({_NAME}(?:\s+{_NAME}){{0,4}}):\s+(.*)$")
_CAPS_INLINE = re.compile(
    r"(?<=[.?!\"\u201d])\s+(?=(?:[A-Z\u00c0-\u00dd][A-Z\u00c0-\u00dd.'-]+\s){0,4}"
    r"[A-Z\u00c0-\u00dd][A-Z\u00c0-\u00dd.'-]+:\s)"
)
_HEADER = re.compile(rf"^\s*({_NAME}(?:\s+{_NAME}){{1,4}}),\s+(.{{2,90}}?)\s*$")
_NAME_LINE = re.compile(rf"^\s*{_NAME}(?:\s+{_NAME}){{1,5}}\s*$")
# "Name - Firm - Title" on its own line (wire-service transcripts an issuer reposts).
_DASHED = re.compile(rf"^\s*({_NAME}(?:\s+{_NAME}){{1,4}}) - (.{{2,80}}?) - (.{{2,80}}?)\s*$")
_ROLE = re.compile(
    r"\b(CEO|CFO|COO|CTO|Officer|President|Director|Relations|Chairman|Founder|Head|"
    r"VP|Vice|Treasurer|Analyst|Partner|Managing)\b"
)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@dataclass
class _Turn:
    speaker: str | None
    title: str | None
    lines: list[str]


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader

    return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages)


def _normalize(text: str) -> list[str]:
    lines = [line.rstrip() for line in text.splitlines()]
    filled = [line for line in lines if line.strip()]
    if filled and sum(len(line.split()) == 1 for line in filled) / len(filled) > 0.6:
        # One word per line (some PDF exports): rejoin, then break before CAPS labels.
        joined = " ".join(line.strip() for line in filled)
        return _CAPS_INLINE.sub("\n", joined).split("\n")
    return [line for line in lines if not line.strip().isdigit()]


def _role(speaker: str | None, title: str | None) -> str | None:
    if speaker and speaker.lower() == "operator":
        return "operator"
    if title and "analyst" in title.lower():
        return "analyst"
    return "management" if title and _ROLE.search(title) else None


def turns(text: str) -> list[_Turn]:
    lines = _normalize(text)
    found: list[_Turn] = [_Turn(None, None, [])]
    index = 0
    while index < len(lines):
        line = lines[index]
        previous_blank = index == 0 or not lines[index - 1].strip()
        if _DOTS.match(line):
            following = [
                i for i in range(index + 1, min(index + 4, len(lines))) if lines[i].strip()
            ]
            # A turn after a rule is "Name" then "Title, Firm"; cover-page rules are not.
            if (
                len(following) > 1
                and _NAME_LINE.match(lines[following[0]])
                and "," in lines[following[1]]
            ):
                found.append(_Turn(lines[following[0]].strip(), lines[following[1]].strip(), []))
                index = following[1] + 1
                continue
            index += 1
            continue
        dashed = _DASHED.match(line)
        if dashed and _ROLE.search(dashed.group(3)):
            found.append(_Turn(dashed.group(1), f"{dashed.group(3)}, {dashed.group(2)}", []))
            index += 1
            continue
        if line.strip() == "Operator":
            found.append(_Turn("Operator", None, []))
            index += 1
            continue
        header = _HEADER.match(line)
        if header and previous_blank and _ROLE.search(header.group(2)):
            found.append(_Turn(header.group(1), header.group(2), []))
            index += 1
            continue
        inline = _INLINE.match(line)
        if inline and len(inline.group(1)) <= 40:
            found.append(_Turn(inline.group(1).strip(), None, [inline.group(2)]))
            index += 1
            continue
        found[-1].lines.append(line)
        index += 1
    titles = {turn.speaker.lower(): turn.title for turn in found if turn.speaker and turn.title}
    for turn in found:
        if turn.speaker and turn.title is None:
            turn.title = titles.get(turn.speaker.lower())
    return [turn for turn in found if " ".join(turn.lines).strip()]


ROIC_TURN = b'data-cy="transcripts_call_message"'


class _TurnParser(HTMLParser):
    """(speaker, words) per turn block of an aggregator page: the block is a ``div`` with
    ``data-cy="transcripts_call_message"``, the name a ``p`` marked speaker-name, and the
    avatar initial (a ``div`` marked avatar) is dropped."""

    def __init__(self) -> None:
        super().__init__()
        self.turns: list[tuple[str, str]] = []
        self._depth = 0  # div depth inside a turn block; 0 outside
        self._skip = 0  # div depth inside the avatar
        self._in_name = False
        self._name: list[str] = []
        self._words: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        marks = dict(attrs)
        if self._depth == 0:
            if tag == "div" and marks.get("data-cy") == "transcripts_call_message":
                self._depth, self._name, self._words = 1, [], []
            return
        if tag == "div":
            self._depth += 1
            if self._skip or marks.get("data-transcript-avatar") == "true":
                self._skip += 1
        elif tag == "p" and marks.get("data-transcript-speaker-name") == "true":
            self._in_name = True

    def handle_endtag(self, tag: str) -> None:
        if self._depth == 0:
            return
        if tag == "p":
            self._in_name = False
        elif tag == "div":
            self._skip = max(0, self._skip - 1)
            self._depth -= 1
            if self._depth == 0:
                name, words = (
                    " ".join("".join(self._name).split()),
                    " ".join("".join(self._words).split()),
                )
                if name and words:
                    self.turns.append((name, words))

    def handle_data(self, data: str) -> None:
        if self._depth and not self._skip:
            (self._name if self._in_name else self._words).append(data)


def html_turns(content: bytes) -> list[tuple[str, str]]:
    parser = _TurnParser()
    parser.feed(content.decode("utf-8", "replace"))
    return parser.turns


def _chunks(text: str, limit: int = 1500) -> Iterator[str]:
    piece = ""
    for sentence in _SENTENCE_END.split(text):
        unclosed = piece.count("(") > piece.count(")") and len(piece) < limit * 2
        if piece and not unclosed and len(piece) + len(sentence) + 1 > limit:
            yield piece
            piece = sentence
        else:
            piece = f"{piece} {sentence}".strip()
    if piece:
        yield piece


def transcript_rows(
    text: str, *, document_id: int, found: list[_Turn] | None = None
) -> list[dict[str, Any]]:
    """Passages of a transcript's turns: split from ``text``, or the turns ``found``."""
    rows: list[dict[str, Any]] = []
    for number, turn in enumerate(turns(text) if found is None else found):
        body = re.sub(r"\s+", " ", " ".join(turn.lines)).strip()
        for part, chunk in enumerate(_chunks(body)):
            rows.append(
                {
                    "document_id": document_id,
                    "kind": "transcript_turn",
                    "locator_json": json.dumps(
                        {
                            "turn": number,
                            "part": part,
                            "speaker_title": turn.title,
                            "speaker_role": _role(turn.speaker, turn.title),
                            "current": True,
                            "extractor": f"{TRANSCRIPT_EXTRACTOR}@{EXTRACTOR_VERSION}",
                        },
                        sort_keys=True,
                    ),
                    "speaker": turn.speaker,
                    "text": chunk,
                }
            )
    return rows


def _pages(content: bytes, *, drop_tables: bool = False) -> list[str]:
    if content[:5] == b"%PDF-":
        return tables.pdf_pages(content)
    html = content.decode("utf-8", "replace")
    html = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    if drop_tables:  # a figure table becomes its own passage; layout tables stay as text
        html = _TABLE_BLOCK.sub(lambda m: " " if tables.parse(m.group(0)) else m.group(0), html)
    return [unescape(re.sub(r"<[^>]+>", " ", html))]


def page_rows(
    content: bytes, *, document_id: int, drop_tables: bool = False
) -> list[dict[str, Any]]:
    """Any other issuer PDF or HTML (press release, letter, slides): text by page."""
    pages = _pages(content, drop_tables=drop_tables)
    rows: list[dict[str, Any]] = []
    for number, text in enumerate(pages, start=1):
        body = re.sub(r"\s+", " ", text).strip()
        for part, chunk in enumerate(_chunks(body)):
            rows.append(
                {
                    "document_id": document_id,
                    "kind": "document_text",
                    "locator_json": json.dumps(
                        {
                            "page": number,
                            "part": part,
                            "current": True,
                            "extractor": f"{TEXT_EXTRACTOR}@{EXTRACTOR_VERSION}",
                        },
                        sort_keys=True,
                    ),
                    "speaker": None,
                    "text": chunk,
                }
            )
    return rows


def section_rows(content: bytes, *, document_id: int) -> list[dict[str, Any]]:
    """A 10-K/10-Q/20-F primary document, chunked under its part and item headings (Item 1
    Business, 1A Risk Factors, 7 MD&A ...). Table-of-contents entries (too short) are dropped;
    text before the first heading is the ``cover`` section."""
    html = re.sub(
        r"(?is)<(script|style|ix:header)\b.*?</\1>", " ", content.decode("utf-8", "replace")
    )
    text = unescape(re.sub(r"<[^>]+>", " ", _BLOCK_END.sub("\n", html))).replace("\xa0", " ")
    sections: list[tuple[dict[str, str], list[str]]] = [({"item": "cover", "title": ""}, [])]
    part = ""
    for line in (re.sub(r"\s+", " ", raw).strip() for raw in text.splitlines()):
        heading = _HEADING.match(line) if line and len(line) < 200 else None
        if heading and heading["part"] and heading["part"].upper() == part:
            continue  # a running page header ("Part II") inside the part, not a new section
        if heading and heading["part"]:
            part = heading["part"].upper()
            sections.append(({"part": part, "item": "", "title": ""}, []))
        elif heading:
            sections.append(
                ({"part": part, "item": heading["item"].upper(), "title": heading["title"]}, [])
            )
        elif line:
            sections[-1][1].append(line)
    starts = [
        i
        for i, (label, _) in enumerate(sections)
        if label == {"part": "I", "item": "", "title": ""}
    ]
    if starts:  # text before the body's own "Part I" (the contents table, forward-looking notes)
        cover = [line for _, lines in sections[: starts[-1]] for line in lines]
        sections = [({"item": "cover", "title": ""}, cover), *sections[starts[-1] :]]
    rows: list[dict[str, Any]] = []
    for label, lines in sections:
        body = " ".join(lines)
        # Past the body's own Part I a short item is the filer's statement ("None.", one
        # Rule 10b5-1 line), not a contents entry: kept, so the item is not read as removed.
        body_item = bool(starts) and label.get("item") not in ("", "cover")
        if not body or (len(body) < MIN_SECTION and not body_item):
            continue
        for number, chunk in enumerate(_chunks(body)):
            locator = {**label, "part_no": number, "current": True}
            locator["extractor"] = f"{SECTION_EXTRACTOR}@{SECTION_VERSION}"
            rows.append(
                {
                    "document_id": document_id,
                    "kind": "filing_section",
                    "locator_json": json.dumps(locator, sort_keys=True),
                    "speaker": None,
                    "text": chunk,
                }
            )
    return rows


def resection(store: KernelStore, document_id: int) -> int:
    """Split a kept report again when an older section parser split it. The new passages are
    added only when the part/item labels differ, so an unchanged split adds no text. The old
    passages stay (readouts cite them by id); ``store.passages`` reads the newest split.
    Returns how many passages were added."""
    doc = next(iter(store.documents_by_id([document_id])), None)
    if doc is None or doc["kind"] not in REPORT_KINDS or not doc["sha256"]:
        return 0
    held = store.passages(document_id=document_id)
    kept = [r for r in held if r["kind"] == "filing_section"]
    found = [json.loads(r["locator_json"]) for r in kept]
    made = str(found[-1].get("extractor") or "@0").rpartition("@")[2] if found else SECTION_VERSION
    blob = store.blob(str(doc["sha256"]))
    if not (made.isdigit() and int(made) < int(SECTION_VERSION)) or not blob.is_file():
        return 0
    fresh = section_rows(blob.read_bytes(), document_id=document_id)

    def labels(locators: list[dict[str, Any]]) -> set[tuple[str, str]]:
        return {(str(x.get("part") or ""), str(x.get("item") or "")) for x in locators}

    if not fresh or labels(found) == labels([json.loads(r["locator_json"]) for r in fresh]):
        return 0
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_rows("passages", fresh)
    store.index_passages(document_id, after=max(int(r["id"]) for r in held))
    if own:
        store.commit()
    return len(fresh)


def resection_issuer(store: KernelStore, issuer_id: int, *, since: str) -> int:
    """``resection`` for each kept annual and quarterly report ending on or after ``since``."""
    return sum(
        resection(store, int(doc["id"]))
        for doc in store.documents(issuer_id=issuer_id, kinds=sorted(REPORT_KINDS))
        if str(doc["period_end"] or "")[:10] >= since
    )


# ------------------------------------------------------------------ releases


def _insert_table_passage(
    store: KernelStore, document_id: int, table: tables.Table, replaces: Sequence[int] = ()
) -> int:
    return store.insert_one(
        "passages",
        {
            "document_id": document_id,
            "kind": "table",
            "locator_json": json.dumps(
                {
                    "table": table.index,
                    "source": table.source,
                    "current": True,
                    "extractor": f"{release.EXTRACTOR}@{release.EXTRACTOR_VERSION}",
                    **({"replaces": list(replaces)} if replaces else {}),
                },
                sort_keys=True,
            ),
            "speaker": None,
            "text": table.text(),
            "cells_json": json.dumps(table.cells_json(), sort_keys=True),
        },
    )


class _Stored(NamedTuple):
    """What a release is read beside: quarter ends, the figures that resolve, the SEC's own."""

    ends: facts.Ends
    known: Sequence[release.Figure]
    filed: Sequence[release.Figure]


def _release_facts(
    found: Sequence[tables.Table],
    table_ids: Sequence[int],
    prose: Sequence[tuple[int, str]],
    doc: Any,
    ticker: str,
    issuer_id: int,
    fye_month: int,
    stored: _Stored,
) -> list[dict[str, Any]]:
    document_id, captured_at = int(doc["id"]), str(doc["fetched_at"])
    filed_at = doc["filed_at"] or doc["fetched_at"]
    rows = release.facts_from_tables(
        found, table_ids, ticker=ticker, issuer_id=issuer_id,
        document_id=document_id, captured_at=captured_at, fye_month=fye_month, ends=stored.ends,
        filed_at=filed_at, known=stored.known, filed=stored.filed,
    )  # fmt: skip
    if doc["period_end"]:
        rows = release.with_guidance(rows, made=str(doc["period_end"])[:10])
        rows += release.facts_from_prose(
            prose, ticker=ticker, issuer_id=issuer_id, document_id=document_id,
            captured_at=captured_at, period_end=str(doc["period_end"])[:10], fye_month=fye_month,
            tables=found, ends=stored.ends, filed_at=filed_at,
        )  # fmt: skip
    return rows


def _stored_figures(store: KernelStore, ticker: str, issuer_id: int) -> _Stored:
    ends = store.fiscal_ends(issuer_id)
    known = [  # a derived Q4 comes from a stored year, so it is no check on a year
        release.Figure(fact.metric_key, fact.period_end, fact.period_type, fact.unit, fact.value)
        for fact in facts.get(store, ticker, release.CHECK_METRICS).facts
        if fact.value is not None
        and fact.dims == "{}"
        and not (fact.formula_id and fact.period_type == "Q4")
    ]
    filed = [
        release.Figure(
            row["metric_key"], row["period_end"], row["period_type"],
            row["currency"] or row["unit"], row["value"], row["kind"] != "reported",
        )
        for row in {  # a filed figure before a computed one, then the later snapshot's
            _repair_slot({**row, "period_end": facts.canonical_end(ends, row["period_end"][:10])}): row
            for row in sorted(
                store.release_facts(issuer_id, (COMPANYFACTS_EXTRACTOR,)),
                key=lambda row: (row["kind"] == "reported", int(row["id"])),
            )
            if row["status"] == "admitted"
            and row["value"] is not None
            # a computed nil is one year-to-date figure filed twice as often as a quiet quarter
            and (row["value"] or row["kind"] == "reported")
            and (row["dims_json"] or "{}") == "{}"
        }.values()
    ]  # fmt: skip
    return _Stored(ends, known, filed)


def _release(store: KernelStore, doc: Any, content: bytes) -> Extracted:
    """Page text, one passage per table, and the mapped reported facts."""
    document_id, issuer_id = int(doc["id"]), int(doc["issuer_id"])
    fye_month = store.fiscal_year_end_month(issuer_id)
    if content[:5] == b"%PDF-":
        found = tables.text_tables(" ".join(" ".join(_pages(content)).split()), fye_month=fye_month)
        pages = page_rows(content, document_id=document_id)
    else:
        found = tables.parse(content.decode("utf-8", "replace"), fye_month=fye_month)
        pages = page_rows(content, document_id=document_id, drop_tables=True)
    page_ids = [store.insert_one("passages", row) for row in pages]
    table_ids = [_insert_table_passage(store, document_id, table) for table in found]
    ticker, captured_at = store.ticker(issuer_id), str(doc["fetched_at"])
    prose = [(pid, str(row["text"])) for pid, row in zip(page_ids, pages, strict=True)]
    rows = _release_facts(
        found, table_ids, prose, doc, ticker, issuer_id, fye_month,
        _stored_figures(store, ticker, issuer_id),
    )  # fmt: skip
    store.ensure_metrics(release.metric_rows(ticker, issuer_id, {r["metric_key"] for r in rows}))
    for ahead in (False, True):  # a claim has columns a result has not
        store.insert_rows("facts", [r for r in rows if (r["kind"] == release.GUIDANCE) == ahead])
    derived = release.derive_quarters(store, issuer_id, fye_month)
    split = segments.table_rows(
        found, table_ids, ticker=ticker, issuer_id=issuer_id, document_id=document_id,
        captured_at=captured_at, fye_month=fye_month,
    )  # fmt: skip
    if split:
        store.ensure_metrics(segments.METRIC_ROWS)
        store.insert_rows("facts", split)
        derived += len(split) + segments.derive(store, issuer_id)
        segments.record_breaks(store, issuer_id)
    passages = len(page_ids) + len(table_ids)
    if passages and not rows and not split:
        _note_text_only(store, document_id, TEXT_ONLY)
        return Extracted(document_id, "extracted", passages=passages, reason=TEXT_ONLY)
    return Extracted(
        document_id,
        "extracted" if passages else "failed",
        facts=len(rows) + derived,
        passages=passages,
        reason=None if passages else "no_text",
    )


@functools.cache
def reader_version() -> str:
    """A hash of the code and data that read a release: kept releases are read again when
    it changes. The issuer's stored year end, quarter ends and figures also bear on a read but
    are not in the hash, so a release read before they were stored waits for the next version."""
    root = resources.files("kernel")
    parts = b"".join(root.joinpath(name).read_bytes() for name in _RELEASE_READERS)
    return hashlib.sha256(parts).hexdigest()[:16]


def _note_text_only(store: KernelStore, document_id: int, status: str) -> None:
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    detail = {"document_id": document_id, "reader": reader_version()}
    store.insert_one(
        "runs",
        {
            "job": TEXT_ONLY_JOB,
            "started_at": stamp,
            "ended_at": stamp,
            "status": status,
            "detail_json": json.dumps(detail, sort_keys=True),
        },
    )


def text_only_due(store: KernelStore, issuer_id: int, *, since: str) -> list[sqlite3.Row]:
    """The issuer's kept releases with text and no fact that this version of the readers has
    not read yet. A release that is only prose is therefore read once per version."""
    noted = [json.loads(row["detail_json"] or "{}") for row in store.runs(TEXT_ONLY_JOB)]
    read = {n.get("document_id") for n in noted if n.get("reader") == reader_version()}
    return [
        doc
        for doc in store.documents(issuer_id=issuer_id, kinds=sorted(RELEASE_KINDS))
        if str(doc["period_end"] or "")[:10] >= since
        and doc["bytes_status"] == "copied"
        and int(doc["id"]) not in read
        and store.document_has_content(int(doc["id"]))
        and not store.document_metric_keys(int(doc["id"]))
    ]


def retry_text_only(store: KernelStore, document_id: int) -> str:
    """Read a text-only release again: ``extracted``, ``text_only`` or ``failed: ...``. Every
    read is noted, a failed one too, so the same version does not try it again. It needs no
    open transaction."""
    store.begin()
    added = 0
    try:
        added = reread_release(store, document_id)
        said = "extracted" if added else TEXT_ONLY
    except Exception as error:
        said = f"failed: {type(error).__name__}: {str(error)[:200]}"
        store.rollback()
        store.begin()
    _note_text_only(store, document_id, said.partition(":")[0])
    (doc,) = store.documents_by_id([document_id])
    for row in store.coverage(int(doc["issuer_id"])):
        if row["document_id"] == document_id:
            store.set_coverage({**dict(row), "reason_code": None if added else TEXT_ONLY})
    store.commit()
    return said


def replaced_tables(store: KernelStore, document_id: int) -> set[int]:
    """The table passages a later read of the release parsed differently (``reread_release``).
    They stay, as a readout may cite them by id, but they are no evidence for a new one."""
    return {
        passage_id
        for row in store.passages(document_id=document_id)
        if row["kind"] == "table"
        for passage_id in json.loads(row["locator_json"] or "{}").get("replaces", ())
    }


def reread_release(
    store: KernelStore, document_id: int, *, metrics: Collection[str] | None = None
) -> int:
    """Read a kept release again for lines ``release_lines.json`` or ``tables.parse`` gained
    after it was extracted. Only metrics the document has no fact for are added (and when
    ``metrics`` is given, only those metric keys), cited to kept passages or newly recognized
    table passages; nothing kept changes. A read that finds no such fact adds no passage either,
    so it moves no readout. When the document already has facts, stability is enforced per table:
    facts are emitted only from tables that matched their kept passage at the same index or from
    brand-new tables (never from a kept table whose text shifted), leaving unrelated matched
    tables usable. When the document has no fact yet, fresh tables replace the old empty-fact
    parse (``replaced_tables``). Returns how many facts were added."""
    wanted = set(metrics) if metrics is not None else None
    if wanted is not None and not wanted:
        return 0
    rows = store.documents_by_id([document_id])
    if not rows or rows[0]["kind"] not in RELEASE_KINDS or not rows[0]["sha256"]:
        return 0
    doc = rows[0]
    blob = store.blob(str(doc["sha256"]))
    if not blob.is_file():
        return 0
    have = store.document_metric_keys(document_id)
    if wanted is not None and not (wanted - have):
        return 0
    content = blob.read_bytes()
    issuer_id = int(doc["issuer_id"])
    fye_month = store.fiscal_year_end_month(issuer_id)
    if content[:5] == b"%PDF-":
        found = tables.text_tables(" ".join(" ".join(_pages(content)).split()), fye_month=fye_month)
    else:
        found = tables.parse(content.decode("utf-8", "replace"), fye_month=fye_month)
    replaced = replaced_tables(store, document_id)
    kept = [r for r in store.passages(document_id=document_id) if int(r["id"]) not in replaced]
    kept_tables = {
        idx: (int(row["id"]), str(row["text"]))
        for row in kept
        if row["kind"] == "table"
        and isinstance(idx := json.loads(row["locator_json"] or "{}").get("table"), int)
    }
    found_by_idx = {table.index: table for table in found}
    by_table = {
        idx: pid
        for idx, (pid, text) in kept_tables.items()
        if idx in found_by_idx and found_by_idx[idx].text() == text
    }
    kept_texts = {text for _, text in kept_tables.values()}
    usable = (
        [
            table
            for table in found
            if table.index in by_table
            or (table.index not in kept_tables and table.text() not in kept_texts)
        ]
        if have
        else found
    )
    fresh = [table for table in usable if table.index not in by_table]
    # A fresh table has no passage until a fact is found: its rows carry a stand-in id.
    table_ids = [by_table.get(table.index, -1 - table.index) for table in usable]
    ticker, captured_at = store.ticker(issuer_id), str(doc["fetched_at"])
    prose = [(int(row["id"]), str(row["text"])) for row in kept if row["kind"] != "table"]
    read = _release_facts(
        usable, table_ids, prose, doc, ticker, issuer_id, fye_month,
        _stored_figures(store, ticker, issuer_id),
    )  # fmt: skip
    added = [
        row
        for row in read
        if row["metric_key"] not in have and (wanted is None or row["metric_key"] in wanted)
    ]
    want_segments = wanted is None or bool(wanted & set(segments.METRICS))
    split: list[dict[str, Any]] = []
    if want_segments and (fresh or not have or wanted is not None):
        split = [
            row
            for row in segments.table_rows(
                usable, table_ids, ticker=ticker, issuer_id=issuer_id,
                document_id=document_id, captured_at=captured_at, fye_month=fye_month,
            )
            if row["metric_key"] not in have and (wanted is None or row["metric_key"] in wanted)
        ]  # fmt: skip
    if not added and not split:
        return 0
    if fresh:  # when replacing an empty-fact read, the first fresh table names every replaced table
        cited = {
            int(row["passage_id"]) for row in (*added, *split) if row.get("passage_id") is not None
        }
        to_insert = fresh if not have else [table for table in fresh if (-1 - table.index) in cited]
        stale = (
            [] if have else [pid for idx, (pid, _) in kept_tables.items() if idx not in by_table]
        )
        if to_insert:
            ids = {
                -1 - table.index: _insert_table_passage(
                    store, document_id, table, () if n else stale
                )
                for n, table in enumerate(to_insert)
            }
            store.index_passages(
                document_id, after=max((int(row["id"]) for row in kept), default=0)
            )
            for row in (*added, *split):
                row["passage_id"] = ids.get(row["passage_id"], row["passage_id"])
    if added:
        store.ensure_metrics(
            release.metric_rows(ticker, issuer_id, {r["metric_key"] for r in added})
        )
        by_cols: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for row in added:
            by_cols[tuple(row)].append(row)
        for group in by_cols.values():
            store.insert_rows("facts", group)
        release.derive_quarters(store, issuer_id, fye_month)
    if split:
        store.ensure_metrics(segments.METRIC_ROWS)
        store.insert_rows("facts", split)
        segments.derive(store, issuer_id)
        segments.record_breaks(store, issuer_id)
    return len(added) + len(split)


_Unkept = dict[int, tuple[tables.Table, list[int]]]


def _fresh_release_rows(
    store: KernelStore, doc: sqlite3.Row, ticker: str, issuer_id: int, fye_month: int,
    beside: _Stored,
) -> tuple[list[dict[str, Any]], dict[int, str], _Unkept] | None:  # fmt: skip
    """The facts a kept release gives now, the cells of each kept table whose text is the same
    but whose cells are read differently, such as one whose scale was not seen before, and the
    tables with no kept passage, by the stand-in id (below 0) their facts carry, each with the
    earlier parse it takes the place of."""
    blob = store.blob(str(doc["sha256"])) if doc["sha256"] else None
    if blob is None or not blob.is_file():
        return None
    content = blob.read_bytes()
    if content[:5] == b"%PDF-":
        found = tables.text_tables(" ".join(" ".join(_pages(content)).split()), fye_month=fye_month)
    else:
        found = tables.parse(content.decode("utf-8", "replace"), fye_month=fye_month)
    kept = store.passages(document_id=int(doc["id"]))
    replaced = replaced_tables(store, int(doc["id"]))
    by_idx = {
        idx: int(row["id"])
        for row in kept
        if row["kind"] == "table"
        and int(row["id"]) not in replaced
        and isinstance(idx := json.loads(row["locator_json"] or "{}").get("table"), int)
    }
    stored = {int(row["id"]): row for row in kept}
    by_text = {str(stored[pid]["text"]): pid for pid in by_idx.values()}
    table_ids = [
        pid
        if (pid := by_idx.get(table.index)) and stored[pid]["text"] == table.text()
        else by_text.get(table.text(), -1 - table.index)
        for table in found
    ]
    recut = {
        pid: cells
        for pid, table in zip(table_ids, found, strict=True)
        if pid > 0
        and (cells := json.dumps(table.cells_json(), sort_keys=True)) != stored[pid]["cells_json"]
    }
    prose = [(int(row["id"]), str(row["text"])) for row in kept if row["kind"] != "table"]
    rows = _release_facts(found, table_ids, prose, doc, ticker, issuer_id, fye_month, beside)
    rows += segments.table_rows(
        found, table_ids, ticker=ticker, issuer_id=issuer_id, document_id=int(doc["id"]),
        captured_at=str(doc["fetched_at"]), fye_month=fye_month,
    )  # fmt: skip
    unkept = {
        pid: (table, [old] if (old := by_idx.get(table.index)) and old not in table_ids else [])
        for pid, table in zip(table_ids, found, strict=True)
        if pid < 0
    }
    return rows, recut, unkept


_REPAIR_RELEASES = (release.EXTRACTOR, release.PROSE_EXTRACTOR, segments.TABLE_EXTRACTOR)
_NEVER_A_RESULT = frozenset({"period_after_filing_date", "never_negative"})
_RepairRow = Mapping[str, Any] | sqlite3.Row
_RepairSlot = tuple[str, str, str, str, str]


def _repair_slot(row: _RepairRow) -> _RepairSlot:
    kind = str(row["period_type"] or "")
    return (
        str(row["metric_key"]),
        str(row["period_end"] or "")[:10],
        str(row["dims_json"] or "{}"),
        "Q" if kind in {"Q1", "Q2", "Q3", "Q4"} else kind,
        str(row["currency"] or row["unit"] or ""),
    )


def _same_repair_value(old: Any, new: Any) -> bool:
    return old == new or (
        old is not None and new is not None and math.isclose(old, new, rel_tol=1e-9)
    )


def _agree(one: Any, other: Any) -> bool:
    """Whether two prints of a figure differ by no more than rounding."""
    return one is not None and other is not None and abs(one - other) <= 0.01 * abs(one)


def _repair_hold(
    action: str,
    old: Any,
    new: Any,
    sec: Sequence[float],
    survives: bool,
    reason_code: object,
) -> str | None:
    """Why a stored release figure is not to be set aside. ``sec`` holds the SEC's figures for
    its slot."""

    def agrees(value: Any, reference: float) -> bool:
        return value is not None and abs(value - reference) <= 0.005 * abs(reference)

    if action in {"relabel", "guidance"} or reason_code in _NEVER_A_RESULT:
        return None
    if action in {"withdraw", "demote"}:
        if survives:
            return None
        if not sec:
            return "no admitted figure preserves the value and no structured figure contradicts it"
        return (
            "structured figure supports the old value"
            if any(agrees(old, value) for value in sec)
            else None
        )
    if any(agrees(old, value) and not agrees(new, value) for value in sec):
        return "structured figure supports only the old value"
    if any(agrees(new, value) for value in sec):
        return None
    if old is not None and new is not None:
        scale = False
        if old and new and (old > 0) == (new > 0):
            step = math.log(abs(new), 1000) - math.log(abs(old), 1000)
            scale = round(step) != 0 and math.isclose(step, round(step), abs_tol=1e-9)
        if (scale or _same_repair_value(old, -new)) and not any(
            agrees(old, value) for value in sec
        ):
            return None
    return "replacement differs by more than 1% without structured support"


def _refresh_repair_derivations(
    store: KernelStore, issuer_id: int, fye_month: int,
    retired: set[int], replacements: Sequence[dict[str, Any]], *, split: bool,
) -> None:  # fmt: skip
    """Keep the old rows citable, but do not resolve a computation on retired inputs."""
    added: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    for row in replacements:
        if row["status"] == "admitted":
            metric, end, dims, span, currency = _repair_slot(row)
            added[metric, dims, span, currency].append(end)

    def overlaps(row: _RepairRow) -> bool:
        metric, end, dims, span, currency = _repair_slot(row)
        return any(
            facts.same_quarter(end, e) for e in added.get((metric, dims, span, currency), ())
        )

    stale: list[sqlite3.Row] = []
    # An added figure can displace another document's input without superseding it.
    changed = retired | {
        int(row["id"])
        for row in store.admitted_facts(issuer_id, sorted({metric for metric, *_ in added}))
        if overlaps(row)
    }
    for row in store.release_facts(
        issuer_id, (release.DERIVE_FORMULA, segments.DERIVE_FORMULA, calc.EXTRACTOR)
    ):
        if row["status"] != "admitted":
            continue
        spec = json.loads(row["inputs_json"] or "[]")
        if isinstance(spec, dict):
            spec = cast(dict[str, Any], spec).get("inputs", [])
        inputs = cast(list[object], spec) if isinstance(spec, list) else []
        if overlaps(row) or any(
            cast(dict[str, Any], item).get("fact_id") in changed
            for item in inputs
            if isinstance(item, dict)
        ):
            fact_id = int(row["id"])
            store.supersede_fact(fact_id, "reextracted_input")
            changed.add(fact_id)
            if row["extractor"] == calc.EXTRACTOR:
                stale.append(row)
    release.derive_quarters(store, issuer_id, fye_month)
    if split:
        segments.derive(store, issuer_id)
        segments.record_breaks(store, issuer_id)
    for row in stale:  # worked out again from the corrected figures, where they still allow it
        calc.derive(
            store, store.ticker(issuer_id), str(row["metric_def_version"]),
            str(row["period_end"])[:10], row["period_type"],
            currency=json.loads(row["dims_json"] or "{}").get("currency"),
        )  # fmt: skip


def _keep_tables(
    store: KernelStore,
    rows: Sequence[dict[str, Any]],
    unkept: Mapping[int, _Unkept],
) -> None:
    """Give each fact read from a table with no kept passage its source: the table is kept now,
    in place of the earlier parse of it."""
    for document_id in {
        int(row["document_id"]) for row in rows if (row.get("passage_id") or 0) < 0
    }:
        kept = store.passages(document_id=document_id)
        mine = [row for row in rows if row["document_id"] == document_id]
        ids: dict[int, int] = {}
        for stand_in in sorted(
            {row["passage_id"] for row in mine if (row.get("passage_id") or 0) < 0}
        ):
            ids[stand_in] = _insert_table_passage(
                store, document_id, *unkept[document_id][stand_in]
            )
        store.index_passages(document_id, after=max((int(row["id"]) for row in kept), default=0))
        for row in mine:
            if row.get("passage_id") in ids:
                row["passage_id"] = ids[row["passage_id"]]


def repair_facts(
    store: KernelStore, ticker: str, *, apply: bool = False, releases_only: bool = False
) -> dict[str, Any]:
    """Preview or apply safe changes to kept release facts and, by hand, companyfacts."""
    issuer_id = store.issuer_id(ticker)
    if issuer_id is None:
        raise ValueError(f"unknown ticker: {ticker}")
    canonical = store.ticker(issuer_id)
    roster.require(store, canonical, roster.FIGURES)
    fye_month = store.fiscal_year_end_month(issuer_id)
    fresh: dict[tuple[str, int | None], list[dict[str, Any]]] = {}
    if not releases_only:
        for doc in store.documents(issuer_id=issuer_id, kinds=["sec_companyfacts_snapshot"]):
            if doc["bytes_status"] == "copied" and doc["sha256"]:
                blob = store.blob(str(doc["sha256"]))
                if blob.is_file():
                    payload = cast(dict[str, Any], json.loads(blob.read_bytes()))
                    rows = companyfacts_rows(
                        payload, issuer_id=issuer_id, document_id=int(doc["id"]),
                        captured_at=str(doc["fetched_at"]), stated_fye_month=fye_month,
                    )  # fmt: skip
                    if rows:
                        fresh[COMPANYFACTS_EXTRACTOR, None] = rows
                    break

    recut: dict[int, str] = {}
    unkept: dict[int, _Unkept] = {}
    unread: list[int] = []
    beside = _stored_figures(store, canonical, issuer_id)
    for doc in store.documents(issuer_id=issuer_id, kinds=sorted(RELEASE_KINDS)):
        if doc["bytes_status"] != "copied":
            continue
        if releases_only and not store.document_has_content(int(doc["id"])):
            continue  # leave the first extraction, including passages, to ``document``
        read = _fresh_release_rows(store, doc, canonical, issuer_id, fye_month, beside)
        if read is None:
            unread.append(int(doc["id"]))
        else:
            rows, cells, unkept[int(doc["id"])] = read
            recut |= cells
            for ext in _REPAIR_RELEASES:
                fresh[ext, int(doc["id"])] = [row for row in rows if row["extractor"] == ext]

    admitted: dict[tuple[str, int | None], list[sqlite3.Row]] = defaultdict(list)
    structured: dict[tuple[str, str, str], list[tuple[str, float]]] = defaultdict(list)
    for filed in beside.filed:
        structured[filed.metric, release.span(filed.kind), str(filed.unit)].append(
            (filed.end, filed.value)
        )
    # each release's figure for a slot as it reads now: (quarter end, value, document)
    proposed: dict[tuple[str, ...], list[tuple[str, float, int]]] = defaultdict(list)
    for (ext, _), rows in fresh.items():
        for row in rows:
            if ext != COMPANYFACTS_EXTRACTOR and row["status"] == "admitted":
                metric, end, *rest = _repair_slot(row)
                proposed[metric, *rest].append((end, float(row["value"]), int(row["document_id"])))
    picked, rejected = facts.owner_decisions(store, issuer_id)
    refused = {(_repair_slot(row), row["value"]) for row in store.facts_by_id(sorted(rejected))}
    home = issuers.currency(canonical)
    for row in store.release_facts(issuer_id, (*_REPAIR_RELEASES, COMPANYFACTS_EXTRACTOR)):
        if row["status"] != "admitted":
            continue
        ext = str(row["extractor"])
        doc_id = row["document_id"] if ext != COMPANYFACTS_EXTRACTOR else None
        admitted[ext, doc_id].append(row)

    changes: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    to_apply: list[tuple[int | None, dict[str, Any] | None]] = []
    removals: list[tuple[sqlite3.Row, dict[str, Any] | None]] = []
    additions: list[dict[str, Any]] = []

    def plan(
        action: str, old: sqlite3.Row | None, new: dict[str, Any] | None, *,
        insert: bool = True, survives: bool = False, why: str | None = None,
    ) -> bool:  # fmt: skip
        row = old if old is not None else new
        assert row is not None
        metric, end, dims, span, currency = _repair_slot(row)
        old_id = int(old["id"]) if old is not None else None
        before, after = old["value"] if old is not None else None, new["value"] if new else None
        change = {
            "action": action,
            "document_id": row["document_id"],
            "old_fact_id": old_id,
            "metric_key": metric,
            "period_end": end,
            "dims_json": dims,
            "currency": currency,
            "old_period_type": old["period_type"] if old is not None else None,
            "new_period_type": new["period_type"] if new else None,
            "old_value": before,
            "new_value": after,
            "extractor": row["extractor"],
            **({"reason_code": new.get("reason_code")} if action == "demote" and new else {}),
        }

        # The snapshot is the structured source, not a second opinion on its own reread.
        reason = why if old is None or row["extractor"] == COMPANYFACTS_EXTRACTOR else _repair_hold(
            action, before, after,
            [
                v for e, v in structured[metric, span, currency]
                if dims == "{}" and facts.same_quarter(end, e)
            ],
            survives, new.get("reason_code") if new else None,
        )  # fmt: skip
        if reason:
            held.append({**change, "reason": reason})
            for source in (old, new):
                if source is not None:
                    recut.pop(source["passage_id"] or 0, None)
            return False
        changes.append(change)
        replacement = {**new, "supersedes_id": old_id} if new and insert else None
        to_apply.append((old_id, replacement))
        return True

    for ext, doc_id in dict.fromkeys((*fresh, *admitted)):
        reads = fresh.get((ext, doc_id))
        found: dict[_RepairSlot, dict[str, Any]] = {}
        candidates: dict[_RepairSlot, dict[str, Any]] = {}
        guidance: dict[_RepairSlot, dict[str, Any]] = {}  # by the slot of the result it is not
        for row in reads or []:
            if row["kind"] == release.GUIDANCE:
                kind = "FY" if json.loads(row["text_value"])["span"] == "year" else "Q1"
                guidance[_repair_slot({
                    **row, "metric_key": row["metric_key"].removeprefix(release.CLAIM),
                    "dims_json": "{}", "period_type": kind,
                })] = row  # fmt: skip
            if row["status"] == "admitted" and (_repair_slot(row), row["value"]) not in refused:
                found.setdefault(_repair_slot(row), row)
            elif row["status"] == "candidate":
                candidates.setdefault(_repair_slot(row), row)

        old_rows = admitted[ext, doc_id]
        stored: set[_RepairSlot] = set()
        for old in old_rows:
            slot = _repair_slot(old)
            new = found.get(slot)
            if (
                new
                and old["period_type"] == new["period_type"]
                and _same_repair_value(old["value"], new["value"])
            ):
                stored.add(slot)
        for old in sorted(old_rows, key=lambda row: int(row["id"]) not in picked):
            slot = _repair_slot(old)
            if int(old["id"]) in rejected:
                stored.add(slot)  # the owner's decision stands on this row
                continue
            if new := found.get(slot):
                same = _same_repair_value(old["value"], new["value"])
                near = ext != COMPANYFACTS_EXTRACTOR and _agree(old["value"], new["value"])
                if (same or near) and old["period_type"] == new["period_type"]:
                    stored.add(slot)  # a figure on file stands; another rounding adds nothing
                    continue
                if plan("relabel" if same else "replace", old, new, insert=slot not in stored):
                    stored.add(slot)
            elif claim := guidance.get(slot):
                aim = _repair_slot(claim)
                if plan("guidance", old, claim, insert=aim not in stored):
                    stored.add(aim)
            elif candidate := candidates.get(slot):
                if ext == COMPANYFACTS_EXTRACTOR:
                    plan("demote", old, candidate)
                else:
                    removals.append((old, candidate))
            elif ext != COMPANYFACTS_EXTRACTOR and reads is not None:
                removals.append((old, None))

        if ext != COMPANYFACTS_EXTRACTOR:
            here = {_repair_slot(row) for row in old_rows}
            additions += [new for slot, new in found.items() if slot not in here | stored]

    if removals:
        retiring = {int(old["id"]) for old, _ in removals} | {old_id for old_id, _ in to_apply}
        survivors: dict[tuple[str, str, str], list[tuple[str, Any, str]]] = defaultdict(list)
        for row in [
            *(r for r in store.admitted_facts(issuer_id, sorted({str(o["metric_key"]) for o, _ in removals}))
              if int(r["id"]) not in retiring and r["kind"] != "derived"),
            *(r for _, r in to_apply if r and r["status"] == "admitted"),
            *additions,
        ]:  # fmt: skip
            metric, end, dims, span, currency = _repair_slot(row)
            survivors[metric, dims, span].append((end, row["value"], currency))
        for old, candidate in removals:
            metric, end, dims, span, currency = _repair_slot(old)
            filed = structured.get((metric, span, currency), ())
            survives = any(
                _same_repair_value(old["value"], value)
                and facts.same_quarter(end, at)
                and (
                    kept == currency
                    or (
                        kept == home  # a figure once misread in another currency
                        and not any(_same_repair_value(old["value"], v) for _, v in filed)
                    )
                )
                for at, value, kept in survivors[metric, dims, span]
            )
            plan("demote" if candidate else "withdraw", old, candidate, survives=survives)

    # Only what is missing is added: a slot any source already fills keeps its figure.
    gone = {old_id for old_id, _ in to_apply}
    on_file: dict[tuple[str, ...], list[tuple[str, float]]] = defaultdict(list)
    for row in [
        *(r for r in store.admitted_facts(issuer_id, sorted({str(a["metric_key"]) for a in additions}))
          if int(r["id"]) not in gone
          and (r["kind"] != "derived" or r["extractor"] == COMPANYFACTS_EXTRACTOR)),
        *(r for _, r in to_apply if r and r["status"] == "admitted"),
    ]:  # fmt: skip
        if row["value"] is not None:
            metric, end, *rest = _repair_slot(row)
            on_file[metric, *rest].append((end, float(row["value"])))
    for new in additions:
        metric, end, *rest = _repair_slot(new)
        key, value = (metric, *rest), float(new["value"])
        held_now = [v for e, v in on_file[key] if facts.same_quarter(end, e)]
        if any(_agree(v, value) for v in held_now) or (
            held_now and new["kind"] == release.GUIDANCE
        ):
            continue  # of one quarter's guidance, what is on file stands
        rivals = [
            v for e, v, source in proposed[key]
            if source != new["document_id"] and facts.same_quarter(end, e)
        ]  # fmt: skip
        clash = held_now or [v for v in rivals if not _agree(v, value)]
        if plan(
            "add", None, new, why="another source states a different figure" if clash else None
        ):
            on_file[key].append((end, value))

    if apply and (to_apply or recut):
        own = not store.in_transaction
        if own:
            store.begin()
        try:
            retired = {old for old, _ in to_apply if old is not None}
            for old_id in retired:
                store.supersede_fact(old_id, "reextracted_repair")
            replacements = [new for _, new in to_apply if new is not None]
            _keep_tables(store, replacements, unkept)
            if replacements:
                store.ensure_metrics(
                    release.metric_rows(canonical, issuer_id, {
                        r["metric_key"] for r in replacements if r["extractor"] != segments.TABLE_EXTRACTOR
                    })
                )  # fmt: skip
                if any(row["extractor"] == segments.TABLE_EXTRACTOR for row in replacements):
                    store.ensure_metrics(segments.METRIC_ROWS)
                batches: dict[tuple[str, ...], list[dict[str, Any]]] = {}
                for row in replacements:
                    keys = tuple(sorted(row))
                    batches.setdefault(keys, []).append({k: row[k] for k in keys})
                for batch in batches.values():
                    store.insert_rows("facts", batch)
            if to_apply:
                _refresh_repair_derivations(
                    store, issuer_id, fye_month, retired, replacements,
                    split=any(c["extractor"] == segments.TABLE_EXTRACTOR for c in changes),
                )  # fmt: skip
            for passage_id, cells in recut.items():
                store.set_cells(passage_id, cells)
            if own:
                store.commit()
        except Exception:
            if own:
                store.rollback()
            raise
    return {
        "ticker": canonical,
        "applied": apply,
        "counts": dict(Counter(c["action"] for c in changes)),
        "tables": len(recut),
        "changes": changes,
        "held": held,
        "unread": unread,
    }


# ------------------------------------------------------------------ insider filings

_CODES = {
    "P": "bought",
    "S": "sold",
    "M": "exercised",
    "X": "exercised",
    "A": "was granted",
    "F": "had withheld for tax",
    "G": "gave",
    "C": "converted",
}


def _xml_text(node: Any, path: str) -> str | None:
    found = node.find(path)
    text = (found.text or "").strip() if found is not None else ""
    return text or None


def form4_issuer(content: bytes) -> str | None:
    """The issuer CIK a Form 4 or 5 reports on, without leading zeros (None if unreadable)."""
    from kernel import safe_xml

    try:
        found = _xml_text(safe_xml.fromstring(content), "issuer/issuerCik")
    except safe_xml.ParseError:
        return None
    return found.lstrip("0") if found else None


def form4_rows(content: bytes, *, document_id: int) -> list[dict[str, Any]]:
    """One passage per transaction line of a Form 4 or 5, its fields in ``cells_json``."""
    from kernel import safe_xml

    try:
        root = safe_xml.fromstring(content)
    except safe_xml.ParseError:
        return []
    owner = _xml_text(root, "reportingOwner/reportingOwnerId/rptOwnerName")
    title = _xml_text(root, "reportingOwner/reportingOwnerRelationship/officerTitle")
    if title is None:  # no officer title: the relationship flags (legacy order)
        roles = (("Officer", "isOfficer"), ("Director", "isDirector"))
        roles += (("10% owner", "isTenPercentOwner"),)
        flags = [
            label
            for label, tag in roles
            if _xml_text(root, f"reportingOwner/reportingOwnerRelationship/{tag}") in {"1", "true"}
        ]
        title = ", ".join(flags) or None
    plan = _xml_text(root, "aff10b5One") in {"1", "true"}
    rows: list[dict[str, Any]] = []
    for table in (
        "nonDerivativeTable/nonDerivativeTransaction",
        "derivativeTable/derivativeTransaction",
    ):
        for index, line in enumerate(root.findall(table)):
            cells: dict[str, Any] = {
                "owner": owner,
                "title": title,
                "security": _xml_text(line, "securityTitle/value"),
                "date": _xml_text(line, "transactionDate/value"),
                "code": _xml_text(line, "transactionCoding/transactionCode"),
                "shares": _xml_text(line, "transactionAmounts/transactionShares/value"),
                "price": _xml_text(line, "transactionAmounts/transactionPricePerShare/value"),
                "acquired_disposed": _xml_text(
                    line, "transactionAmounts/transactionAcquiredDisposedCode/value"
                ),
                "held_after": _xml_text(
                    line, "postTransactionAmounts/sharesOwnedFollowingTransaction/value"
                ),
                "direct": _xml_text(line, "ownershipNature/directOrIndirectOwnership/value"),
                "plan_10b5_1": plan,
                "derivative": table.startswith("derivative"),
            }
            verb = _CODES.get(str(cells["code"]), f"reported code {cells['code']} for")
            price = f" at {cells['price']}" if cells["price"] else ""
            text = (
                f"{owner} ({title or 'insider'}) {verb} {cells['shares']} {cells['security'] or 'shares'}"
                f"{price} on {cells['date']}; {cells['held_after']} held after"
                f"{' (10b5-1 plan)' if plan else ''}."
            )
            rows.append(
                {
                    "document_id": document_id,
                    "kind": "insider_transaction",
                    "locator_json": json.dumps(
                        {
                            "table": table.split("/")[0],
                            "line": index,
                            "extractor": f"{FORM4_EXTRACTOR}@{EXTRACTOR_VERSION}",
                        },
                        sort_keys=True,
                    ),
                    "speaker": owner,
                    "text": text,
                    "cells_json": json.dumps(cells, sort_keys=True),
                }
            )
    return rows


# ------------------------------------------------------------------ the tool


INSTANCE_EXTRACTORS = (segments.EXTRACTOR, geography.EXTRACTOR)


def _instance(store: KernelStore, doc: sqlite3.Row, content: bytes) -> Extracted:
    """Segment and geography facts of one XBRL instance; an extractor whose facts the
    document already has is skipped, so a re-run fills only the missing side."""
    issuer_id, document_id = int(doc["issuer_id"]), int(doc["id"])
    store.ensure_metrics([*segments.METRIC_ROWS, geography.METRIC_ROW])
    added = 0
    if not store.document_has_content(document_id, segments.EXTRACTOR):
        added += store.insert_rows("facts", segments.instance_rows(
            content, issuer_id=issuer_id, document_id=document_id,
            fye_month=store.fiscal_year_end_month(issuer_id),
            captured_at=str(doc["fetched_at"]), accession=doc["accession"],
        ))  # fmt: skip
    if not store.document_has_content(document_id, geography.EXTRACTOR):
        areas = geography.rows(
            geography.parse(content), issuer_id=issuer_id, document_id=document_id
        )
        added += store.insert_rows("facts", areas)
    if not store.document_has_content(document_id, segments.TOTALS_EXTRACTOR):
        # M-59: fill undimensioned company totals only when missing from SEC companyfacts.
        totals = segments.company_total_rows(
            content,
            issuer_id=issuer_id,
            document_id=document_id,
            fye_month=store.fiscal_year_end_month(issuer_id),
            captured_at=str(doc["fetched_at"]),
            accession=doc["accession"],
        )
        if totals:
            metric_keys = sorted({str(r["metric_key"]) for r in totals})
            present = {
                (str(r["metric_key"]), str(r["period_end"])[:10], str(r["period_type"] or ""))
                for r in store.admitted_facts(issuer_id, metric_keys)
                if str(r["dims_json"] or "{}") == "{}"
            }
            missing = [
                r
                for r in totals
                if (str(r["metric_key"]), str(r["period_end"])[:10], str(r["period_type"] or ""))
                not in present
            ]
            if missing:
                store.ensure_metrics(
                    [
                        {
                            "key": key,
                            "family": "financial",
                            "label": key[4:],
                            "origin": "xbrl_ladder",
                        }
                        for key in sorted({str(r["metric_key"]) for r in missing})
                    ]
                )
                added += store.insert_rows("facts", missing)
    derived = segments.derive(store, issuer_id)
    segments.record_breaks(store, issuer_id)
    kept = store.document_has_content(document_id, segments.EXTRACTOR)
    return Extracted(
        document_id,
        "extracted",
        facts=added + derived,
        reason=None if kept else "no_segment_figures",
    )


def document(store: KernelStore, document_id: int) -> Extracted:
    """``extract.document``: idempotent; a document with content is not re-extracted. A
    companyfacts snapshot gains only the lines of a ladder rung added since (new rows, never
    a changed one), and stores only what earlier snapshots did not say (``_unheld``)."""
    rows = store.documents_by_id([document_id])
    if not rows:
        return Extracted(document_id, "failed", reason="unknown_document")
    doc = rows[0]
    held = store.document_lines(document_id)
    if (
        all(store.document_has_content(document_id, x) for x in INSTANCE_EXTRACTORS)
        if doc["kind"] == acquire.INSTANCE_KIND
        else store.document_has_content(document_id)
        and (doc["kind"] != "sec_companyfacts_snapshot" or not held)
    ):
        return Extracted(document_id, "reused")
    blob = store.blob(str(doc["sha256"]))
    if not doc["sha256"] or not blob.is_file():
        return Extracted(document_id, "failed", reason="no_source_bytes")
    content = blob.read_bytes()
    own = not store.in_transaction
    if own:
        store.begin()
    if doc["kind"] == "sec_companyfacts_snapshot":
        loaded: object = json.loads(content)
        if not isinstance(loaded, dict):
            result = Extracted(document_id, "failed", reason="companyfacts_not_object")
        else:
            payload = cast(dict[str, Any], loaded)
            taxonomies = cast(dict[str, Any], payload.get("facts") or {})
            standard = (
                "US-GAAP"
                if taxonomies.get("us-gaap")
                else "IFRS"
                if taxonomies.get("ifrs-full")
                else None
            )
            if standard is not None:
                store.set_issuer_accounting(int(doc["issuer_id"]), accounting_standard=standard)
            stated = companyfacts_rows(
                payload,
                issuer_id=int(doc["issuer_id"]),
                document_id=document_id,
                captured_at=str(doc["fetched_at"]),
                stated_fye_month=store.stated_fiscal_year_end_month(int(doc["issuer_id"])),
            )
            unheld = _unheld(
                store,
                int(doc["issuer_id"]),
                [row for row in stated if (row["metric_key"], row["raw_label"]) not in held],
            )
            if held and not unheld:
                if own:
                    store.rollback()
                return Extracted(document_id, "reused")
            store.ensure_metrics(
                [
                    {"key": key, "family": "financial", "label": key[4:], "origin": "xbrl_ladder"}
                    for key in sorted({row["metric_key"] for row in unheld})
                ]
            )
            store.insert_rows("facts", unheld)
            derived_q = release.derive_quarters(
                store,
                int(doc["issuer_id"]),
                store.fiscal_year_end_month(int(doc["issuer_id"])),
            )
            result = Extracted(
                document_id,
                "extracted" if stated else "failed",
                facts=len(unheld) + derived_q,
                reason=None
                if (unheld or derived_q)
                else "no_new_facts"
                if stated
                else "no_ladder_facts",
            )
    elif doc["kind"] == acquire.INSTANCE_KIND:
        result = _instance(store, doc, content)
    elif doc["kind"] in TRANSCRIPT_KINDS:
        if ROIC_TURN in content:  # an aggregator page: its turns are marked in the HTML
            marked = [_Turn(who, None, [said]) for who, said in html_turns(content)]
            passages = transcript_rows("", document_id=document_id, found=marked)
        else:
            text = (
                _pdf_text(content)
                if content[:5] == b"%PDF-"
                else content.decode("utf-8", "replace")
            )
            passages = transcript_rows(text, document_id=document_id)
        store.insert_rows("passages", passages)
        result = Extracted(
            document_id,
            "extracted" if passages else "failed",
            passages=len(passages),
            reason=None if passages else "no_text",
        )
    elif doc["kind"] == FORM4_KIND:
        passages = form4_rows(content, document_id=document_id)
        store.insert_rows("passages", passages)
        result = Extracted(
            document_id,
            "extracted" if passages else "failed",
            passages=len(passages),
            reason=None if passages else "no_transactions",
        )
    elif doc["kind"] in REPORT_KINDS:
        passages = section_rows(content, document_id=document_id)
        store.insert_rows("passages", passages)
        result = Extracted(
            document_id,
            "extracted" if passages else "failed",
            passages=len(passages),
            reason=None if passages else "no_text",
        )
    elif doc["kind"] in RELEASE_KINDS and (
        content[:5] == b"%PDF-" or b"<html" in content[:2000].lower()
    ):
        result = _release(store, doc, content)
    elif (
        doc["kind"] == acquire.ANNUAL_EXHIBIT_KIND
        or content[:5] == b"%PDF-"
        or b"<html" in content[:2000].lower()
    ):
        passages = page_rows(content, document_id=document_id)
        store.insert_rows("passages", passages)
        result = Extracted(
            document_id,
            "extracted" if passages else "failed",
            passages=len(passages),
            reason=None if passages else "no_text",
        )
    else:
        result = Extracted(document_id, "unsupported", reason=f"no_extractor:{doc['kind']}")
    store.set_coverage(
        {
            "issuer_id": int(doc["issuer_id"]),
            "period_end": str(doc["period_end"]),
            "document_kind": str(doc["kind"]),
            "acquisition_status": "acquired",
            "extraction_status": result.status,
            "document_id": document_id,
            "reason_code": result.reason,
            "checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
    )
    if result.passages:
        store.index_passages(document_id)
    if own:
        store.commit()
    return result
