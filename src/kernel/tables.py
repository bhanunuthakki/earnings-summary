"""HTML tables in an earnings release, as cells with row label, column header and period.

A release table puts ``$``, the digits and ``)`` in separate cells and states the period
across two header rows ("Three Months Ended September 30," over "2026"). This module
expands column spans so each number lines up with its header, joins the pieces of one
number, and reads the period and scale. It does not decide what a row means; that is the
caller's mapping (``release_lines.json``).
"""

from __future__ import annotations

import calendar
import datetime as dt
import html
import io
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from itertools import pairwise
from typing import Protocol

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_SPAN = {
    **{"quarter": 3, "three": 3, "six": 6, "nine": 9, "twelve": 12, "year": 12},
    **{"3": 3, "6": 6, "9": 9, "12": 12},
}
_SPAN_WORDS = re.compile(r"(?i)\b(three|six|nine|twelve|3|6|9|12)[- ]months?\b")
# legacy src/table_extractors/period_axis.py: week spans (52/53-week filers) and the
# numeric header dates it parses (%m/%d/%Y, %Y-%m-%d).
_SPAN_WEEKS = re.compile(
    r"(?i)\b(1[234]|26|39|5[23]|thirteen|twenty[- ]six|thirty[- ]nine|fifty[- ]two|"
    r"fifty[- ]three)[- ]?weeks?\b"
)
_WEEK_MONTHS = {
    **{"12": 3, "13": 3, "14": 3, "26": 6, "39": 9, "52": 12, "53": 12, "thirteen": 3},
    **{"twentysix": 6, "thirtynine": 9, "fiftytwo": 12, "fiftythree": 12},
}
_NUMERIC_DATE = re.compile(r"\b(?:(\d{1,2})/(\d{1,2})/(\d{4})|(\d{4})-(\d{2})-(\d{2}))\b")
_QUARTER_ENDED = re.compile(r"(?i)\b(quarter|three months) ended\b")
_QUARTER_WORDS = re.compile(
    r"(?i)\b(first|second|third|fourth) quarter (?:of )?(?:fiscal )?(\d{4})\b"
)
_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_CHANGE_HEADER = re.compile(r"(?i)growth|% ?change|\by/y\b|year/year|\byoy\b|\bqoq\b|% (?:inc|dec)")
_COL_CHANGE = re.compile(r"(?i)\b(?:change|variance)\b")
_FORECAST = re.compile(r"(?i)guidance|outlook|forecast|expected")
_HEADER_SCALE = re.compile(
    r"(?i)\((?:in )?(?:(?:[a-z]{3}|[a-z]{0,3}\$|[€£]) ?)?(thousand|million|billion)s?\)"
)
_YEAR_ENDED = re.compile(r"(?i)\b(year|twelve months|fiscal year) ended\b")
_MONTH_PATTERN = "|".join(sorted(_MONTHS, key=len, reverse=True))
_MONTH_DAY = re.compile(rf"(?i)\b({_MONTH_PATTERN})\.?\s+(\d{{1,2}})\b")
# "June 30", "June 30th" or a bare "June"; the day never takes "20" out of "June 2026"
_MONTH_OPT_DAY = rf"({_MONTH_PATTERN})\b\.?(?:\s+(\d{{1,2}})(?:st|nd|rd|th)?(?!\w))?"
_ENDED_MONTH_DAY = re.compile(
    rf"(?i)\b(?:ended|ending)\s+(?:on\s+)?{_MONTH_OPT_DAY}(?:,?\s*((?:19|20)\d{{2}}))?\b"
)
_AS_AT_MONTH_DAY = re.compile(
    rf"(?i)\bas\s+(?:at|of)\s+{_MONTH_OPT_DAY}(?:,?\s*((?:19|20)\d{{2}}))?\b"
)
# "28 September 2025" states its day first; read without it, the date moves to the month end
_DATED_MONTH_DAY = re.compile(
    rf"(?i)\b(?:(\d{{1,2}})(?:st|nd|rd|th|\.)?\s+)?{_MONTH_OPT_DAY},?\s+((?:19|20)\d{{2}})\b"
)
_MONTH_NAME = re.compile(rf"(?i)\b({_MONTH_PATTERN})\b")
_MULTI_SPAN = re.compile(
    r"(?i)\b(three|six|nine|twelve|3|6|9|12)\s+and\s+(three|six|nine|twelve|3|6|9|12)[- ]months?\b"
)
_INSTANT_HINT = re.compile(r"(?i)\b(?:as\s+(?:at|of)|balance\s+sheets?)\b")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_YEAR_CELL = re.compile(r"^(?:19|20)\d{2}(?:\s*(?:\([a-z0-9]+\)|[*†‡]))?$")
# 3Q26, 3Q 2026, Q3 2026, Q3'26, Q3 26, Q3 FY26; 9M 2026, 9M26, H1 2026
_QUARTER_LABEL = re.compile(
    r"(?i)(?<![\w])(?:([1-4])Q|Q([1-4]))\s*(?:FY)?\s*'?\s*(\d{4}|\d{2})(?![\w])"
)
_YTD_LABEL = re.compile(r"(?i)(?<![\w])(?:(6|9|12)M|H([12]))\s*'?\s*(\d{4}|\d{2})(?![\w])")
_FIRST_MONTHS = re.compile(
    r"(?i)\bfirst\s+(three|six|nine|twelve|3|6|9|12)[- ]months?\s+(?:of\s+)?(?:fy\s*)?(\d{4})\b"
)
_HALF_LABEL = re.compile(r"(?i)\b(first|1st|second|2nd)[-\s]+half\s+(?:of\s+)?(?:fy\s*)?(\d{4})\b")
_DUAL_REPORTED_ORGANIC = re.compile(r"(?i)^(?:(.*?)\s+)?(Reported)\s+(Organic\*?)$")
_YEAR_PAIR_CHANGE = re.compile(r"(?i)\bchange[:\s]+((?:19|20)\d{2})\s*/\s*((?:19|20)\d{2})\b")
_FULL_YEAR = re.compile(r"(?i)\bfull[- ]year\s+(?:of\s+)?(?:fy\s*)?(\d{4})\b")
_FY_LABEL = re.compile(r"(?i)(?<![\w])FY\s*'?(\d{4}|\d{2})(?![\w])")
_CCY_CODES = "CHF|DKK|EUR|GBP|CAD|AUD|SEK|NOK|KRW|SGD|INR|BRL|MXN|NTD|TWD|USD|JPY|HKD|CNY|RMB"
_CCY_TOKEN = rf"\b(?:NT\$|R\$|US\$|C\$|HK\$|(?:{_CCY_CODES})\b)"
_SCALE = re.compile(
    rf"(?i)(?:\b(?:in|amounts in|expressed in)\s+(?:[A-Z]{{3}}\s|[A-Z]{{0,3}}\$\s?|U\.S\.\s)?|{_CCY_TOKEN}\s?)"
    r"(thousand|million|billion)s?\b"
)
_PAREN_SCALE = re.compile(
    rf"(?i)\(\s*(?:(?:[A-Z]{{0,3}}\$|[€£]|{_CCY_TOKEN})\s*)?(thousand|million|billion)s?(?=\s*(?:[,;)]|of\b))"
)
_YEN_SCALE = re.compile(r"(?i)\b(thousand|million|billion)s?\s+yen\b")
_THOUSANDS_APOS = re.compile(rf"(?i)(?:({_CCY_TOKEN})\s*['\u2019]000\b|[$€£]\s*['\u2019]000\b)")
_SCALES = {"thousand": 1e3, "million": 1e6, "billion": 1e9}
_SCALE_WORD = r"(?:\b(?:thousand|million|billion)s?\b|['\u2019]000\b)"
# "(in millions) Revenue": the table's scale runs into the label of its first row
_LEADING_SCALE = re.compile(rf"(?i)^\([^()]*{_SCALE_WORD}[^()]*\)")
# "(in thousands)", "in US$ millions", "(millions, except ...)", but not "Gain on sale (millions)"
_TABLE_SCALE = re.compile(rf"(?i)\bexcept\b|\bin\b[^()]*{_SCALE_WORD}")
_CURRENCY = re.compile(rf"(?i)(?:{_CCY_TOKEN}|[€£])")
_CURRENCY_NORM = {
    "US$": "USD",
    "USD": "USD",
    "HK$": "HKD",
    "HKD": "HKD",
    "RMB": "CNY",
    "CNY": "CNY",
    "JPY": "JPY",
    "C$": "CAD",
    "CAD": "CAD",
    "CHF": "CHF",
    "GBP": "GBP",
    "€": "EUR",
    "£": "GBP",
    "NTD": "NT$",
}
_NUMBER = re.compile(
    r"^\(?\s*[+-]?\s*[$€£]?\s*\(?\s*(?:\d{1,3}(?: \d{3})+|\d[\d,]*)(?:\.\d+)?\s*\)?\s*%?\s*\)?$"
)
_DIGITS = re.compile(r"(?:\d{1,3}(?: \d{3})+|\d[\d,]*)(?:\.\d+)?")
_DASH = {"-", "\u2014", "\u2013", "\u2012", "\u2212"}
_INVISIBLE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_HIDDEN = re.compile(r"(?i)\bdisplay\s*:\s*none\b")
_SUP_FOOTNOTE = re.compile(r"^(?:\(?\d+(?:\s*,\s*\d+)*\)?|\([a-z]\)|[*†‡§]+)$")
# tags that end a line of the text between tables
_LINE_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

# --- table scope: words any issuer uses, never the name of a segment, product or place
_BREAKDOWN = r"\bby (?:[\w&/-]+ ){0,3}(?:segments?|geograph\w*|regions?|countr(?:y|ies)|business)\b"
_SEGMENT_TITLE = re.compile(
    rf"(?i){_BREAKDOWN}|\bgeographic(?:al)?\b|\bdisaggregat"
    r"|\b(?:reportable|operating|business) segments?\b|\bsegments?\W*$"
    r"|\bsegments? (?:information|data|disclosures?|reporting|results?|performance|summary|"
    r"highlights|financial|operating|adjusted|revenues?|sales|income|profit|loss|ebitda)\b"
    r"|\b(?:revenues?|sales) by (?!(?:fiscal |calendar )?(?:quarter|month|year|period)s?\b)"
)
_STATEMENT_TITLE = re.compile(
    r"(?i)\bstatements? of (?:(?!segment)[\w'\u2019() -]){0,40}?"
    r"(?:operations|income|earnings|loss|cash flows?|position|condition|equity)\b"
    r"|\b(?:income|cash flows?) statements?\b|\bbalance sheets?\b"
)
# what makes a statement title one segment's or a breakdown: "... by segment", "... - X Segment"
_STATEMENT_PART = re.compile(rf"(?i){_BREAKDOWN}|[-\u2013\u2014:(].*\bsegments?\W*$")
_UNIT_NOTE = re.compile(rf"(?i)\s*\([^()]*(?:{_SCALE_WORD}|\bexcept\b|audited\b)[^()]*\)")
# a row or column that adds segments up to the company, found only beside segments
_ROLLUP = re.compile(
    r"(?i)total (?:(?:reportable|operating|business) )?segments?\b.*"
    r"|(?:(?:inter-?segment|inter-?company|adjustments and) )?eliminations?"
    r"|corporate (?:and|&) (?:unallocated\b.*|other|eliminations)|unallocated corporate\b.*"
    r"|(?:total )?reconciling items\b.*"
)
_TOTAL_COLUMN = re.compile(r"(?i)(?:company |group )?total(?: company| group)?|consolidated")
_COMPANY_ROW = re.compile(r"(?i)\bnet cash\b.*\bactivities\b")
_OPERATING_LABEL = re.compile(
    r"(?i)(?:segment )?operating \(?(?:income|profit|loss)\b|\(?(?:income|profit|loss)\b.* from operations"
)
# headings that show the same company again: another period or another basis
_SAME_COMPANY = re.compile(
    r"(?i)gaap|ifrs|adjust|report|restat|constant|currency|organic|pro forma|margin|growth|"
    r"quarter|months?\b|weeks?\b|year|\d{4}"
)


def _clean(text: str) -> str:
    return " ".join(_INVISIBLE.sub("", text).split())


@dataclass
class Cell:
    row: int
    col: int
    label: str
    section: str
    header: str
    raw: str
    value: float
    percent: bool
    scale: float  # multiply ``value`` by this; 1 for percents and per-share rows
    months: int | None
    period_end: str | None
    instant: bool
    change: bool = False  # a growth or change column, not a level
    forecast: bool = False  # guidance or outlook: never a reported fact


@dataclass
class Table:
    index: int
    source: str  # html | text
    scale: float
    currency: str | None
    context: str
    rows: list[tuple[str, str, list[Cell]]] = field(
        default_factory=list[tuple[str, str, list[Cell]]]
    )
    scope: str = "consolidated"  # consolidated | segment: parts of the company, not its totals

    @property
    def cells(self) -> list[Cell]:
        return [cell for _, _, cells in self.rows for cell in cells]

    def text(self) -> str:
        """One line per row: ``label | header: raw; header: raw``."""
        lines: list[str] = []
        for label, section, cells in self.rows:
            name = f"{section} > {label}" if section else label
            lines.append(f"{name} | " + "; ".join(f"{c.header}: {c.raw}" for c in cells))
        return "\n".join(lines)

    def cells_json(self) -> list[dict[str, object]]:
        return [asdict(cell) for cell in self.cells]


class _Grid(HTMLParser):
    """Rows of (colspan, text) per table, and the document text before each table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[tuple[str, list[list[tuple[int, str]]]]] = []
        self.captions: list[str] = []
        self.headings: list[list[str]] = []  # the lines of text before each table
        self._depth = 0
        self._rows: list[list[tuple[int, str]]] = []
        self._cell: list[str] | None = None
        self._sup: list[str] | None = None
        self._caption: list[str] | None = None
        self._table_captions: list[str] = []
        self._span = 1
        self._rspan = 1
        self._col = 0
        self._row_index = -1
        self._carry: dict[int, tuple[int, str]] = {}
        self._text: list[str] = []
        self._lines: list[list[str]] = [[]]
        self._skip = 0

    def _flush_carry(self) -> None:
        while self._col in self._carry:
            until, text = self._carry[self._col]
            if until < self._row_index:
                del self._carry[self._col]
                continue
            if self._rows:
                self._rows[-1].append((1, text))
            if until == self._row_index:
                del self._carry[self._col]
            self._col += 1

    def _close_sup(self) -> None:
        if self._sup is None:
            return
        sup = _clean("".join(self._sup))
        if sup and not _SUP_FOOTNOTE.fullmatch(sup) and self._cell is not None:
            self._cell.append(sup)
        self._sup = None

    def _close_cell(self) -> None:
        if self._cell is None:
            return
        self._close_sup()
        text = _clean("".join(self._cell))
        if self._rows:
            self._rows[-1].append((self._span, text))
        if self._rspan > 1:
            until = self._row_index + self._rspan - 1
            for c in range(self._col, self._col + self._span):
                self._carry[c] = (until, text)
        self._col += self._span
        self._cell = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth == 0 and tag in _LINE_TAGS:
            self._lines.append([])
        if tag in {"script", "style"}:
            self._skip += 1
        elif tag == "table":
            self._depth += 1
            if self._depth == 1:
                self._rows = []
                self._carry = {}
                self._row_index = -1
                self._table_captions = []
        elif self._depth == 1 and tag == "caption":
            self._caption = []
        elif self._depth == 1 and tag == "tr":
            self._row_index += 1
            self._rows.append([])
            self._col = 0
        elif self._depth == 1 and tag in {"td", "th"}:
            self._close_cell()
            attr_map = dict(attrs)
            if _HIDDEN.search(attr_map.get("style") or ""):
                return  # takes no column; QCOM hides more cells in one header row than the next
            self._flush_carry()
            span = attr_map.get("colspan") or "1"
            rspan = attr_map.get("rowspan") or "1"
            self._span = min(int(span), 50) if span.isdigit() and int(span) > 0 else 1
            self._rspan = min(int(rspan), 50) if rspan.isdigit() and int(rspan) > 0 else 1
            self._cell = []
            self._sup = None
        elif tag == "sup" and self._cell is not None:
            self._sup = []
        elif tag in {"br", "p", "div"} and self._cell is not None:
            self._cell.append(" ")
        elif tag in {"br", "p", "div"} and self._caption is not None:
            self._caption.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._depth == 0 and tag in _LINE_TAGS:
            self._lines.append([])
        if tag in {"script", "style"}:
            self._skip = max(0, self._skip - 1)
        elif tag == "sup" and self._sup is not None:
            self._close_sup()
        elif self._depth == 1 and tag == "caption" and self._caption is not None:
            cap = _clean("".join(self._caption))
            if cap:
                self._table_captions.append(cap)
            self._caption = None
        elif self._depth == 1 and tag in {"td", "th"} and self._cell is not None:
            self._close_cell()
        elif self._depth == 1 and tag == "tr":
            self._close_cell()
            self._flush_carry()
            for c in [k for k, (until, _) in self._carry.items() if until <= self._row_index]:
                del self._carry[c]
        elif tag == "table" and self._depth:
            self._depth -= 1
            if self._depth == 0:
                caption = " ".join(self._table_captions)
                context = _clean(" ".join(["".join(self._text), caption]))[-1500:]
                self.tables.append((context, self._rows))
                self.captions.append(caption)
                lines = (_clean("".join(line)) for line in self._lines)
                self.headings.append([line for line in lines if line])
                self._text = []
                self._lines = [[]]

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._sup is not None:
            self._sup.append(data)
        elif self._cell is not None:
            self._cell.append(data)
        elif self._caption is not None:
            self._caption.append(data)
        elif self._depth == 0:
            self._text.append(data)
            self._lines[-1].append(data)


def _value(raw: str) -> tuple[float, bool] | None:
    text = raw.replace("\u2212", "-").replace("\xa0", " ").strip()
    if not _NUMBER.match(text):
        return None
    digits = _DIGITS.search(text)
    if digits is None:
        return None
    number = float(digits.group(0).replace(",", "").replace(" ", ""))
    negative = "(" in text or text.lstrip("$€£ ").startswith("-")
    return (-number if negative else number), text.endswith("%") or text.endswith("%)")


def _header_columns(row: list[tuple[int, str]]) -> list[str]:
    out: list[str] = []
    for span, text in row:
        if span == 2:
            dual = _DUAL_REPORTED_ORGANIC.match(text)
            if dual:
                prefix = dual.group(1) or ""
                out.append(f"{prefix} {dual.group(2)}".strip())
                out.append(f"{prefix} {dual.group(3)}".strip())
                continue
        out += [text] * span
    return out


def _numbers(row: list[tuple[int, str]]) -> list[tuple[int, str, float, bool]]:
    """(column, raw text, value, percent) for each number, pieces joined."""
    found: list[tuple[int, str, float, bool]] = []
    col = 0
    cells: list[tuple[int, int, str]] = []
    for span, text in row:
        cells.append((col, span, text))
        col += span
    for index, (start, _span, text) in enumerate(cells):
        if index == 0 or _YEAR_CELL.fullmatch(text.strip()):
            continue  # the label column; a year is a header, not a figure
        raw = text
        before = cells[index - 1][2] if index > 1 else ""
        after = cells[index + 1][2] if index + 1 < len(cells) else ""
        if before.strip() in {"(", "$(", "$ ("}:
            raw = "(" + raw
        if after.strip() in {")", ")%", "%", "%)"}:
            raw = raw + after.strip()
        got = _value(raw)
        if got is None:
            continue
        found.append((start, raw, got[0], got[1]))
    return found


def _is_header(row: list[tuple[int, str]], fye_month: int) -> bool:
    """No figures except years, and at least one cell that names a period or a year."""
    texts = [text for _, text in row[1:] if text]
    if any(_value(t) is not None and not _YEAR_CELL.fullmatch(t.strip()) for t in texts):
        return False
    return any(
        _YEAR_CELL.fullmatch(t.strip())
        or period(t, fye_month).end
        or _SPAN_WORDS.search(t)
        or _SPAN_WEEKS.search(t)
        or _QUARTER_ENDED.search(t)
        or _YEAR_ENDED.search(t)
        or _MONTH_DAY.search(t)
        for t in texts
    )


@dataclass(frozen=True)
class Period:
    months: int | None
    end: str | None
    instant: bool


def _quarter_end(quarter: int, year: int, fye_month: int) -> dt.date:
    """Fiscal quarter ``quarter`` of the fiscal year that ends in ``year``."""
    month = (fye_month - 3 * (4 - quarter) - 1) % 12 + 1
    end_year = year if month <= fye_month else year - 1
    following = dt.date(end_year + (month == 12), month % 12 + 1, 1)
    return following - dt.timedelta(days=1)


def _year(text: str) -> int:
    return int(text) if len(text) == 4 else 2000 + int(text)


def _header_months(header: str) -> int | None:
    span = _SPAN_WORDS.search(header)
    if span:
        return _SPAN[span.group(1).lower()]
    weeks = _SPAN_WEEKS.search(header)
    if weeks:
        return _WEEK_MONTHS[re.sub(r"[- ]", "", weeks.group(1).lower())]
    if _QUARTER_ENDED.search(header):
        return 3
    if _YEAR_ENDED.search(header):
        return 12
    return None


def _safe_date(year: int, month: int, day: int) -> dt.date | None:
    if not 1 <= month <= 12 or day < 1:
        return None
    last = calendar.monthrange(year, month)[1]
    if day > last:
        if month == 2 and day == 29:
            day = last
        else:
            return None
    return dt.date(year, month, day)


def _month_day(month: str, day: str | None) -> tuple[int, int]:
    """(month, day) for ``_safe_date``; a month stated with no day means its last day."""
    number = _MONTHS[month.lower()]
    return number, int(day) if day else calendar.monthrange(2024, number)[1]


def period(header: str, fye_month: int) -> Period:
    """The span and end date a column header states, or ``Period(None, None, False)``."""
    words = _QUARTER_WORDS.search(header)
    if words:
        end = _quarter_end(_ORDINAL[words.group(1).lower()], int(words.group(2)), fye_month)
        return Period(3, end.isoformat(), False)
    label = _QUARTER_LABEL.search(header)
    if label:
        quarter = int(label.group(1) or label.group(2))
        end = _quarter_end(quarter, _year(label.group(3)), fye_month)
        return Period(3, end.isoformat(), False)
    ytd = _YTD_LABEL.search(header)
    if ytd:
        months = int(ytd.group(1)) if ytd.group(1) else 6 * int(ytd.group(2))
        end = _quarter_end(months // 3, _year(ytd.group(3)), fye_month)
        return Period(months, end.isoformat(), False)
    first_m = _FIRST_MONTHS.search(header)
    if first_m:
        months = _SPAN[first_m.group(1).lower()]
        end = _quarter_end(months // 3, int(first_m.group(2)), fye_month)
        return Period(months, end.isoformat(), False)
    half = _HALF_LABEL.search(header)
    if half:
        quarter = 2 if half.group(1).lower() in {"first", "1st"} else 4
        end = _quarter_end(quarter, int(half.group(2)), fye_month)
        return Period(6, end.isoformat(), False)
    full_y = _FULL_YEAR.search(header)
    if full_y:
        end = _quarter_end(4, int(full_y.group(1)), fye_month)
        return Period(12, end.isoformat(), False)
    fy = _FY_LABEL.search(header)
    years = _YEAR.findall(header)
    day = _MONTH_DAY.search(header)
    months = _header_months(header)
    numeric = _NUMERIC_DATE.search(header)
    if numeric and not day:
        us_month, us_day, us_year, iso_year, iso_month, iso_day = numeric.groups()
        try:
            end = (
                dt.date(int(us_year), int(us_month), int(us_day))
                if us_year
                else dt.date(int(iso_year), int(iso_month), int(iso_day))
            )
        except ValueError:
            return Period(None, None, False)
        return Period(months, end.isoformat(), months is None)
    if day and years:
        month = _MONTHS[day.group(1).lower()]
        try:
            end = dt.date(int(years[-1]), month, int(day.group(2)))
        except ValueError:
            return Period(None, None, False)
        return Period(months, end.isoformat(), months is None)
    if fy and not day:
        end = _quarter_end(4, _year(fy.group(1)), fye_month)
        return Period(12, end.isoformat(), False)
    dates = set(_DATED_MONTH_DAY.findall(header))
    if len(dates) == 1 and len({m.lower() for m in _MONTH_NAME.findall(header)}) == 1:
        # "June 2026" is its month end; "April to June 2026" is a span this does not read
        first_day, name, last_day, year = dates.pop()
        date = _safe_date(int(year), *_month_day(name, last_day or first_day))
        if date is not None:
            return Period(months, date.isoformat(), months is None)
    return Period(None, None, False)


@dataclass(frozen=True)
class _PeriodHint:
    ended_md: tuple[int, int] | None
    ended_year: int | None
    dated_by_year: dict[int, tuple[int, int]]
    sole_md: tuple[int, int] | None
    spans: tuple[int, ...]
    is_instant: bool


def _extract_hint(text: str, fye_month: int, *, strict: bool) -> _PeriodHint:
    """Period hints from a header label column, table banner, caption, or preceding context.

    With ``strict=True`` (prose context before a table), bare month-days without ``ended`` /
    ``as at`` / quarter phrasing are ignored so unrelated footnote dates never leak into headers.
    """
    ended_matches = list(_ENDED_MONTH_DAY.finditer(text))
    ended_md: tuple[int, int] | None = None
    ended_year: int | None = None
    if ended_matches:
        last = ended_matches[-1]
        ended_md = _month_day(last.group(1), last.group(2))
        ended_year = int(last.group(3)) if last.group(3) else None

    dated_sets: dict[int, set[tuple[int, int]]] = {}
    if not strict:
        for match in _DATED_MONTH_DAY.finditer(text):
            md = _month_day(match.group(2), match.group(3) or match.group(1))
            dated_sets.setdefault(int(match.group(4)), set()).add(md)
    else:
        for pattern in (_ENDED_MONTH_DAY, _AS_AT_MONTH_DAY):
            for match in pattern.finditer(text):
                if match.group(3):
                    md = _month_day(match.group(1), match.group(2))
                    dated_sets.setdefault(int(match.group(3)), set()).add(md)
    dated_by_year = {year: next(iter(mds)) for year, mds in dated_sets.items() if len(mds) == 1}

    sole_md: tuple[int, int] | None = None
    if not strict:
        all_mds = {
            (_MONTHS[m.group(1).lower()], int(m.group(2))) for m in _MONTH_DAY.finditer(text)
        }
        if len(all_mds) == 1:
            sole_md = next(iter(all_mds))
    else:
        as_at = {_month_day(m.group(1), m.group(2)) for m in _AS_AT_MONTH_DAY.finditer(text)}
        if len(as_at) == 1:
            sole_md = next(iter(as_at))

    if sole_md is None and ended_md is None:
        q_ends: set[tuple[int, int]] = set()
        for match in _QUARTER_LABEL.finditer(text):
            q = int(match.group(1) or match.group(2))
            q_end = _quarter_end(q, _year(match.group(3)), fye_month)
            q_ends.add((q_end.month, q_end.day))
        for match in _QUARTER_WORDS.finditer(text):
            q = _ORDINAL[match.group(1).lower()]
            q_end = _quarter_end(q, int(match.group(2)), fye_month)
            q_ends.add((q_end.month, q_end.day))
        if len(q_ends) == 1:
            sole_md = next(iter(q_ends))

    spans: list[int] = []
    multi = _MULTI_SPAN.search(text)
    if multi:
        spans = [_SPAN[multi.group(1).lower()], _SPAN[multi.group(2).lower()]]
    else:
        for match in _SPAN_WORDS.finditer(text):
            months = _SPAN[match.group(1).lower()]
            if months not in spans:
                spans.append(months)
        if not spans:
            inferred = _header_months(text)
            if inferred is not None:
                spans = [inferred]

    return _PeriodHint(
        ended_md=ended_md,
        ended_year=ended_year,
        dated_by_year=dated_by_year,
        sole_md=sole_md,
        spans=tuple(spans),
        is_instant=bool(_INSTANT_HINT.search(text)) and not spans,
    )


def _resolve_inherited_periods(
    cols: list[int],
    col_headers: dict[int, str],
    col_periods: dict[int, Period],
    col_flags: dict[int, tuple[bool, bool]],
    hints: list[_PeriodHint],
    fye_month: int,
) -> None:
    """Fill partial or bare-year column periods from table-level hints in place."""
    if hints:
        # 1. Duration + year without month/day ("Three Months Ended 2026")
        for col in cols:
            if col_periods[col].end is not None or any(col_flags[col]):
                continue
            header = col_headers[col]
            months = _header_months(header)
            years = _YEAR.findall(header)
            if months is None or not years:
                continue
            year = int(years[-1])
            for hint in hints:
                md = hint.ended_md or hint.dated_by_year.get(year) or hint.sole_md
                if md is not None:
                    end = _safe_date(year, md[0], md[1])
                    if end is not None:
                        col_periods[col] = Period(months, end.isoformat(), False)
                        break

        # 2. Bare-year columns ("2026", "2025")
        bare_cols = [
            (col, int(_YEAR.findall(col_headers[col])[-1]))
            for col in cols
            if col_periods[col].end is None
            and not any(col_flags[col])
            and _YEAR_CELL.fullmatch(col_headers[col].strip())
        ]
        if bare_cols:
            years_only = [year for _, year in bare_cols]
            distinct_years = len(set(years_only)) == len(years_only)
            for hint in hints:
                # Explicit dated balance-sheet / instant columns (e.g. Sep 30, 2026 and Dec 31, 2025)
                if (
                    not hint.spans
                    and distinct_years
                    and hint.dated_by_year
                    and all(year in hint.dated_by_year for year in years_only)
                ):
                    for col, year in bare_cols:
                        md = hint.dated_by_year[year]
                        end = _safe_date(year, md[0], md[1])
                        if end is not None:
                            col_periods[col] = Period(None, end.isoformat(), True)
                    break
                md = hint.ended_md or hint.sole_md
                if md is None or not hint.spans:
                    continue
                if len(hint.spans) == 1 and distinct_years:
                    for col, year in bare_cols:
                        end = _safe_date(year, md[0], md[1])
                        if end is not None:
                            col_periods[col] = Period(hint.spans[0], end.isoformat(), False)
                    break
                if len(hint.spans) >= 2 and len(bare_cols) % len(hint.spans) == 0:
                    per = len(bare_cols) // len(hint.spans)
                    groups = [bare_cols[i * per : (i + 1) * per] for i in range(len(hint.spans))]
                    if all(len({y for _, y in g}) == per for g in groups):
                        for months, group in zip(hint.spans, groups, strict=True):
                            for col, year in group:
                                end = _safe_date(year, md[0], md[1])
                                if end is not None:
                                    col_periods[col] = Period(months, end.isoformat(), False)
                        break

        # 3. Unique yearless duration column ("Three Months Ended") when title states one full date
        yearless: list[tuple[int, int]] = []
        for col in cols:
            if col_periods[col].end is not None or any(col_flags[col]):
                continue
            header = col_headers[col]
            months = _header_months(header)
            if months is not None and not _YEAR.findall(header):
                yearless.append((col, months))
        if yearless:
            counts: dict[int, int] = {}
            for _, months in yearless:
                counts[months] = counts.get(months, 0) + 1
            for col, months in yearless:
                if counts[months] != 1:
                    continue  # never assign one date to multiple ambiguous columns
                for hint in hints:
                    if hint.ended_md is not None and hint.ended_year is not None:
                        end = _safe_date(hint.ended_year, hint.ended_md[0], hint.ended_md[1])
                        if end is not None:
                            col_periods[col] = Period(months, end.isoformat(), False)
                            break
                    if len(hint.dated_by_year) == 1:
                        year, md = next(iter(hint.dated_by_year.items()))
                        end = _safe_date(year, md[0], md[1])
                        if end is not None:
                            col_periods[col] = Period(months, end.isoformat(), False)
                            break

    # 4. Bare-year FY columns paired with an unresolved "Change YYYY/YYYY" column
    unresolved_bare = [
        (col, int(_YEAR.findall(col_headers[col])[-1]))
        for col in cols
        if col_periods[col].end is None
        and not any(col_flags[col])
        and _YEAR_CELL.fullmatch(col_headers[col].strip())
    ]
    bare_years = {year for _, year in unresolved_bare}
    if (
        len(bare_years) >= 2
        and len(bare_years) == len(unresolved_bare)
        and not any(col_periods[c].months in {3, 6, 9} for c in cols)
    ):
        change_matches: list[tuple[int, int]] = []
        for col in cols:
            change, forecast = col_flags[col]
            if not change or forecast or col_periods[col].end is not None:
                continue
            matched = _YEAR_PAIR_CHANGE.search(col_headers[col])
            if matched:
                y1, y2 = int(matched.group(1)), int(matched.group(2))
                if y1 in bare_years and y2 in bare_years and y1 != y2:
                    change_matches.append((col, max(y1, y2)))
        if change_matches:
            for col, year in unresolved_bare:
                end = _quarter_end(4, year, fye_month)
                col_periods[col] = Period(12, end.isoformat(), False)
            for col, year in change_matches:
                end = _quarter_end(4, year, fye_month)
                col_periods[col] = Period(12, end.isoformat(), False)


def _is_header_token(text: str, fye_month: int) -> bool:
    return bool(
        _YEAR_CELL.fullmatch(text.strip())
        or period(text, fye_month).end
        or _header_months(text) is not None
        or _MONTH_DAY.search(text)
        or _CHANGE_HEADER.search(text)
        or _COL_CHANGE.search(text)
    )


def _emit_block(
    table: Table,
    headers: list[list[str]],
    banners: list[str],
    caption: str,
    block_rows: list[tuple[int, str, str, list[tuple[int, str, float, bool]]]],
    fye_month: int,
) -> None:
    if not block_rows:
        return
    value_cols = sorted({col for _, _, _, vals in block_rows for col, _, _, _ in vals})
    value_col_set = set(value_cols)
    col_headers: dict[int, str] = {}
    col_periods: dict[int, Period] = {}
    col_flags: dict[int, tuple[bool, bool]] = {}
    for col in value_cols:
        pieces: list[str] = []
        for h in headers:
            if col < len(h) and h[col]:
                pieces.append(h[col])
            elif (
                col - 1 > 0
                and (col - 1) not in value_col_set
                and col - 1 < len(h)
                and h[col - 1]
                and _is_header_token(h[col - 1], fye_month)
            ):
                pieces.append(h[col - 1])
        header = " ".join(dict.fromkeys(pieces))
        col_headers[col] = header
        col_periods[col] = period(header, fye_month)
        col_flags[col] = (
            bool(_CHANGE_HEADER.search(header) or _COL_CHANGE.search(header)),
            bool(_FORECAST.search(header)),
        )

    if any(col_periods[c].end is None and not any(col_flags[c]) for c in value_cols):
        hints: list[_PeriodHint] = []
        col0 = " ".join(dict.fromkeys(h[0] for h in headers if h and h[0]))
        if col0:
            hints.append(_extract_hint(col0, fye_month, strict=False))
        banner_text = " ".join(dict.fromkeys(banners))
        if banner_text:
            hints.append(_extract_hint(banner_text, fye_month, strict=False))
        if caption:
            hints.append(_extract_hint(caption, fye_month, strict=False))
        if table.context:
            hints.append(_extract_hint(table.context[-400:], fye_month, strict=True))
        _resolve_inherited_periods(
            value_cols, col_headers, col_periods, col_flags, hints, fye_month
        )

    for number, label, section, values in block_rows:
        # "Diversified revenue (millions)" beside a row of ounces states a scale for itself alone
        row_scale = _find_scale(label) if table.scale == 1.0 else None
        # what a scale excepts ("except per share data") is not this row, as in ``text_tables``
        scaled_by = _LEADING_SCALE.sub("", _ROW_SCALE.sub("", label))
        per_share = _per_share_row(section, label, [raw for _, raw, _, pct in values if not pct])
        cells: list[Cell] = []
        for col, raw, value, percent in values:
            header = col_headers[col]
            found = col_periods[col]
            change, forecast = col_flags[col]
            base = _scale_of(header, table.scale)
            if row_scale and base == 1.0 and "%" not in header:
                base = row_scale
            scale = _cell_scale(base, scaled_by, percent)
            cells.append(
                Cell(
                    row=number,
                    col=col,
                    label=_per_share_label(section, label) if per_share else label,
                    section=section,
                    header=header,
                    raw=raw,
                    value=value,
                    percent=percent,
                    scale=1.0 if per_share else scale,
                    months=found.months,
                    period_end=found.end,
                    instant=found.instant,
                    change=change,
                    forecast=forecast,
                )
            )
        table.rows.append((label, section, cells))


def _find_scale(text: str) -> float | None:
    for pattern in (_SCALE, _PAREN_SCALE, _YEN_SCALE):
        found = pattern.search(text)
        if found:
            return _SCALES[found.group(1).lower()]
    if _THOUSANDS_APOS.search(text):
        return 1e3
    return None


def _find_currency(text: str) -> str | None:
    apos = _THOUSANDS_APOS.search(text)
    if apos and apos.group(1):
        code = apos.group(1).upper()
        return _CURRENCY_NORM.get(code, code)
    if _YEN_SCALE.search(text):
        return "JPY"
    found = _CURRENCY.search(text)
    if found:
        code = found.group(0).upper()
        return _CURRENCY_NORM.get(code, code)
    return None


def _has_figures(row: list[tuple[int, str]], fye_month: int) -> bool:
    """A row of data: a number other than a footnote mark ``(1)``, the day of a date split over
    cells (``Sept | 30, | 2026``) or the column numbers ``1 | 2``."""
    if _is_header(row, fye_month):
        return False
    days = {day for _, day in _MONTH_DAY.findall(" ".join(text for _, text in row[1:]))}
    raws = [
        raw
        for _, raw, _, _ in _numbers(row)
        if not _FOOTNOTE.match(raw) and raw.rstrip(",") not in days
    ]
    return raws != [str(n) for n in range(1, len(raws) + 1)]


def _unlabelled(rows: list[list[tuple[int, str]]], fye_month: int) -> str:
    """The table's text with the labels that state a scale for their own row alone, such as
    "Diversified revenue (millions)", blanked at their length (``_emit_block`` reads those). A
    label that opens with the scale, or says "in millions" or "except", speaks for the table."""
    texts: list[str] = []
    for row in rows:
        label = row[0][1]
        shared = _LEADING_SCALE.match(label) or _TABLE_SCALE.search(label)
        own = not shared and _has_figures(row, fye_month)
        texts += ["#" * len(label) if own else label, *(text for _, text in row[1:])]
    return " ".join(texts)


def _title_scope(line: str) -> str | None:
    """The scope a title states. The last statement it names is the table's own."""
    line = _UNIT_NOTE.sub("", line)
    named = list(_STATEMENT_TITLE.finditer(line))
    if named:
        return "segment" if _STATEMENT_PART.search(line, named[-1].end()) else "consolidated"
    return "segment" if _SEGMENT_TITLE.search(line) else None


def _heading_scope(lines: Sequence[str]) -> str | None:
    """The scope the heading right above a table states. Units, dates and one other line, such as
    the company's name, can stand between; prose ends the search, so a segment it mentions says
    nothing about the table."""
    others = 0
    for line in reversed(lines):
        words = len(line.split())
        if words > 16 or (words > 4 and line.endswith(".")) or re.search(r"\d%|[$€£]\d", line):
            return None
        stated = _title_scope(line)
        if stated:
            return stated
        if _find_scale(line) or _YEAR.search(line) or re.search(r"(?i)\b(?:un)?audited\b", line):
            continue
        others += 1
        if others == 2:
            return None
    return None


def _plain(label: str) -> str:
    return re.sub(r"\s*(?:\((?:\d{1,2}|[a-z])\)|[*†‡:])+$", "", label).strip()


def _of_the_company(table: Table) -> bool:
    """A per-share amount or a cash flow total, which no segment has."""
    names = [name for label, section, _ in table.rows for name in (label, section)]
    return any(
        _COMPANY_ROW.search(name) or (PER_SHARE.search(name) and not _NOT_PER_SHARE.search(name))
        for name in names
    )


def _rows_scope(table: Table) -> str:
    """The scope the rows themselves show, for a table no title settles: ``segment`` for a row
    that adds segments up, or two headings that each hold their own revenue and operating
    income."""
    if _of_the_company(table):
        return "consolidated"
    if any(_ROLLUP.fullmatch(_plain(n)) for label, name, _ in table.rows for n in (label, name)):
        return "segment"
    revenue: set[str] = set()
    operating: set[str] = set()
    for label, section, _ in table.rows:
        if not section or _SAME_COMPANY.search(section):
            continue
        if _REVENUE_LABEL.fullmatch(_plain(label)):
            revenue.add(section)
        elif _OPERATING_LABEL.match(label):
            operating.add(section)
    return "segment" if len(revenue & operating) >= 2 else "consolidated"


def _html_scope(
    table: Table, headings: Sequence[str], rows: list[list[tuple[int, str]]], fye_month: int
) -> str:
    """``segment`` for a table of segments or places, by its title, its headings or its rows."""
    top: list[list[tuple[int, str]]] = []  # the rows above the first figure
    for row in rows:
        if not _is_header(row, fye_month) and _numbers(row):
            break
        top.append(row)
    columns = {_plain(text) for row in top for _, text in row[1:] if text}
    if any(_ROLLUP.fullmatch(name) for name in columns):
        return "segment"  # its first column is one segment, whatever the title says
    head = next((n for n, row in enumerate(top) if _is_header(row, fye_month)), 0)
    titles = [" ".join(dict.fromkeys(text for _, text in row if text)) for row in top[:head]]
    stated = _heading_scope([*headings, *titles])
    if stated or _of_the_company(table):
        return stated or "consolidated"
    if any(len(text.split()) <= 16 and _title_scope(_plain(text)) == "segment"
           for row in top[head:] for _, text in row):  # fmt: skip
        return "segment"
    parts = [
        name
        for name in columns
        if not (_TOTAL_COLUMN.fullmatch(name) or _SAME_COMPANY.search(name))
        and not _is_header_token(name, fye_month)
        and any(c.isalpha() for c in name)
        and _find_scale(name) is None
    ]
    if len(parts) >= 2 and any(_TOTAL_COLUMN.fullmatch(name) for name in columns):
        return "segment"  # one column for each part, and one for the company
    return _rows_scope(table)


def parse(content: str, *, fye_month: int = 12) -> list[Table]:
    """Tables with at least one number, in document order."""
    grid = _Grid()
    grid.feed(html.unescape(content) if "&lt;table" in content[:5000] else content)
    tables: list[Table] = []
    for index, ((context, rows), caption, lines) in enumerate(
        zip(grid.tables, grid.captions, grid.headings, strict=True)
    ):
        rows = [row for row in rows if any(text for _, text in row)]
        body_text = " ".join(text for row in rows for _, text in row)
        scale = (
            _find_scale(_unlabelled(rows, fye_month)[:600]) or _find_scale(context[-600:]) or 1.0
        )
        currency = _find_currency(body_text[:600]) or _find_currency(context[-600:])
        table = Table(
            index,
            "html",
            scale,
            currency,
            context,
        )
        headers: list[list[str]] = []
        banners: list[str] = []
        block_rows: list[tuple[int, str, str, list[tuple[int, str, float, bool]]]] = []
        fresh = True
        section = ""
        for number, row in enumerate(rows):
            if _is_header(row, fye_month):
                if not fresh:
                    _emit_block(table, headers, banners, caption, block_rows, fye_month)
                    headers = []
                    banners = []
                    block_rows = []
                headers.append(_header_columns(row))
                fresh = True
                continue
            label = row[0][1] if row[0][1] else ""
            values = _numbers(row)
            if not values:
                if fresh:
                    row_text = " ".join(text for _, text in row if text)
                    if row_text:
                        banners.append(row_text)
                if label:
                    section = label.rstrip(":")
                continue
            fresh = False
            block_rows.append((number, label, section, values))
        _emit_block(table, headers, banners, caption, block_rows, fye_month)
        if table.rows:
            table.scope = _html_scope(
                table, [*lines, caption] if caption else lines, rows, fye_month
            )
            tables.append(table)
    if not tables:
        text = html.unescape(re.sub(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>", " ", content))
        tables = text_tables(" ".join(text.split()), fye_month=fye_month)
    return tables


# ------------------------------------------------------- PDF visual-row text extraction


class _PdfPage(Protocol):
    def extract_text(
        self,
        *,
        visitor_text: Callable[[str, Sequence[float], Sequence[float], object, float], None]
        | None = None,
    ) -> str: ...


_PdfRow = tuple[float, list[tuple[float, float, str]]]  # y, then (x, font size, text)
_FIGURES = re.compile(r"[\d\s.,()$€£%+\-\u2012-\u2014\u2212]+")


def _is_figures(text: str) -> bool:
    """Only figures or dashes: not a row of header years, and not a lone note reference."""
    tokens = text.split()
    return (
        bool(tokens and _FIGURES.fullmatch(text))
        and not any(_YEAR.fullmatch(token) for token in tokens)
        and not _NOTE_REF.fullmatch(text.strip())
    )


def _join_offset_figures(rows: list[_PdfRow]) -> list[_PdfRow]:
    """Join figures to a label on their left drawn up to 0.6 of the font size off their line.

    Left apart, figures drawn above their labels read "282,483 Revenues (179,294) Cost of
    services", so every label takes the next row's figures.
    """
    texts = [" ".join(text for _, _, text in items) for _, items in rows]
    joined: dict[int, int] = {}
    for index, (y, items) in enumerate(rows):
        if not _is_figures(texts[index]):
            continue
        left = min(x for x, _, _ in items)
        near = sorted(
            (abs(rows[at][0] - y), at)
            for at in (index - 1, index + 1)
            if 0 <= at < len(rows)
            and at not in joined.values()
            and any(c.isalpha() for c in texts[at])
            and all(x < left for x, _, _ in rows[at][1])
        )
        if not near or near[0][0] > 0.6 * max(size for _, size, _ in items):
            continue
        if len(near) == 1 or near[0][0] < near[1][0]:  # midway between two labels is neither's
            joined[index] = near[0][1]
    for index, at in joined.items():
        rows[at][1].extend(rows[index][1])
    return [row for index, row in enumerate(rows) if index not in joined]


def _pdf_page_visual(page: _PdfPage, *, y_tol: float = 3.0) -> str:
    """Reconstruct visual reading lines on one pypdf page by grouping text on ``y`` (±3pt)."""
    frags: list[tuple[float, float, float, str]] = []

    def _visitor(
        text: str,
        cm: Sequence[float],
        tm: Sequence[float],
        _font_dict: object,
        font_size: float,
    ) -> None:
        if not text:
            return
        cleaned = text.replace("\r", "").replace("\n", "")
        if not cleaned or len(cm) < 6 or len(tm) < 6:
            return
        x = float(cm[0]) * float(tm[4]) + float(cm[2]) * float(tm[5]) + float(cm[4])
        y = float(cm[1]) * float(tm[4]) + float(cm[3]) * float(tm[5]) + float(cm[5])
        sx = abs(float(cm[0]) * float(tm[0]) + float(cm[2]) * float(tm[1])) or 1.0
        eff_size = float(font_size or 10.0) * sx
        if eff_size <= 0 or eff_size > 100:
            eff_size = 10.0
        frags.append((y, x, eff_size, cleaned))

    fallback = page.extract_text(visitor_text=_visitor) or ""
    if not frags:
        return fallback

    frags.sort(key=lambda item: (-item[0], item[1]))
    rows: list[_PdfRow] = []
    for y, x, sz, txt in frags:
        if rows and abs(rows[-1][0] - y) <= y_tol:
            rows[-1][1].append((x, sz, txt))
        else:
            rows.append((y, [(x, sz, txt)]))

    lines: list[str] = []
    for _y, items in _join_offset_figures(rows):
        items.sort(key=lambda item: item[0])
        parts: list[str] = []
        prev_end: float | None = None
        for x, sz, txt in items:
            if parts and prev_end is not None:
                prev_txt = parts[-1]
                if not prev_txt[-1].isspace() and not txt[0].isspace() and x - prev_end > sz * 0.30:
                    parts.append(" ")
            parts.append(txt)
            width = (
                sum(
                    0.25
                    if c in ".,;:!|ilfrtj'\u2019`()[] "
                    else (
                        0.38
                        if c == "I"
                        else (0.70 if c.isupper() else (0.50 if c.isdigit() else 0.44))
                    )
                    for c in txt
                )
                * sz
            )
            prev_end = x + width
        line = " ".join("".join(parts).split())
        if line:
            lines.append(line)
    return "\n".join(lines) if lines else fallback


def pdf_pages(content: bytes) -> list[str]:
    """Text per PDF page, reconstructing visual rows so detached table labels snap to values."""
    from pypdf import PdfReader

    return [_pdf_page_visual(page) for page in PdfReader(io.BytesIO(content)).pages]


# ------------------------------------------------------- tables in flattened text
# Image-page releases (one picture per page) carry the page text as one hidden string.
# A table there is a header of period columns, then rows of a label and one value per column.

# "Three Months", "Fiscal Quarter", "Third Quarter", "13 Weeks" or "Year" before "Ended"
_SPAN_TERM = (
    r"(?:(?:fiscal|first|second|third|fourth)\s+){0,2}"
    r"\b((?:1[234]|26|39|5[23]|thirteen|twenty[- ]six|thirty[- ]nine|fifty[- ]two|fifty[- ]three)"
    r"[- ]?weeks?|(?:three|six|nine|twelve|year|3|6|9|12)(?:[- ]months?)?|quarter)"
)
_FULL_DATED_SPAN = re.compile(
    rf"(?i)(?:for\s+the\s+)?{_SPAN_TERM}\s+ended,?\s+"
    rf"(?:{_MONTH_OPT_DAY},?\s+((?:19|20)\d{{2}})"
    rf"|(\d{{1,2}})\s+({_MONTH_PATTERN})\.?,?\s+((?:19|20)\d{{2}}))\b"
    rf"(?:\s*\((?:un)?audited\))?"
)
_SPAN_PHRASE = re.compile(
    rf"(?i)(?:for\s+the\s+)?{_SPAN_TERM}\s+ended,?\s+"
    rf"(?:{_MONTH_OPT_DAY}|(\d{{1,2}})\s+({_MONTH_PATTERN})\.?),?"
)
_INSTANT_FULL_DATE = re.compile(
    rf"(?i)(?:as\s+(?:of|at)\s+)?"
    rf"(?:{_MONTH_OPT_DAY},?\s+((?:19|20)\d{{2}})"
    rf"|(\d{{1,2}})\s+({_MONTH_PATTERN})\.?,?\s+((?:19|20)\d{{2}}))\b"
    rf"(?:\s*\((?:un)?audited\))?"
)
_INSTANT_MD = re.compile(
    rf"(?i)(?:(as\s+(?:of|at)\s+))?"
    rf"(?:{_MONTH_OPT_DAY}|(\d{{1,2}})\s+({_MONTH_PATTERN})\.?),?"
)
# the 2 of "26 weeks to 2" and the 28 of "September 28," are days, not figures
_HEADER_DAY = re.compile(rf"(?i)(?:to|ended|ending|{_MONTH_PATTERN})\.? \d{{1,2}},?")
_YEAR_WITH_PUNCT = re.compile(r"^(?:19|20)\d{2}[^\d\s]+$")
_QUARTER_TOKEN = re.compile(r"(?i)^(?:([1-4])Q|Q([1-4]))['\u2019]?(\d{2}|\d{4})$")
_CHANGE = re.compile(r"(?i)^(?:yoy|qoq|y/y|q/q|year/year)$")
_TEXT_VALUE = re.compile(r"^\(?[-+]?[$€£]?\(?\d[\d,]*(?:\.\d+)?\)?%?\)?$")
_UNIT_TOKEN = {"%", "p.p", "p.p.", "pp", "bps", "x", "%)"}
_FOOTNOTE = re.compile(r"^\(\d\)$|^\([a-z]\)$")
_NOTE_REF = re.compile(r"^[1-9]\d?$")
_PAGE_NUM = re.compile(r"^[1-9]\d{0,2}$")
_SUBHEADER_META = re.compile(r"(?i)^\(?(?:(?:un)?audited|restated)\)?$|^notes?$")
_SECTION_PREFIX = re.compile(r"(?i)^(continuing operations|discontinued operations?)\s+(.+)$")
_REVENUE_LABEL = re.compile(r"(?i)(?:(?:total|net) )*(?:revenues?|sales)")
_COST_LABEL = re.compile(r"(?i)(?:total )?costs? of\b")
# "(in millions)" or "(In millions, except percentages)" that runs into a row's label
_ROW_SCALE = re.compile(
    r"(?i)\(in (?:[a-z]{0,3}\$ ?)?(thousand|million|billion)s?(?:,? except [^()]+)?\)"
)


PER_SHARE = re.compile(r"(?i)per (?:common |ordinary |diluted |basic )?(?:share|ads)|\beps\b")
# headings that name per-share amounts over rows that are not: "(In millions, except per share
# amounts)", "Shares used in computing net income per share", a net income and EPS reconciliation
_NOT_PER_SHARE = re.compile(r"(?i)\bexcept\b|\bshares\b|\breconcil")
_BASIC_DILUTED = re.compile(r"(?i)\W*(?:basic|diluted)(?: and diluted)?(?: \([a-z0-9]\))?\W*")
_NET_INCOME = re.compile(r"(?i)net \(?(?:income|loss|earnings)\b")
# "Continuing operations", "(Loss) income from discontinued operations, net of tax"
_PER_SHARE_PART = re.compile(
    rf"{_NET_INCOME.pattern}|(?:\(?(?:income|loss|earnings)\b.* from )?"
    r"(?:continuing|discontinued) operations(?:, net of .+)?$"
)


def _scale_of(header: str, scale: float) -> float:
    found = _HEADER_SCALE.search(header)
    return _SCALES[found.group(1).lower()] if found else scale


def _cell_scale(scale: float, label: str, percent: bool) -> float:
    return 1.0 if percent or PER_SHARE.search(label) or "%" in label else scale


def _per_share_row(heading: str, label: str, raws: list[str]) -> bool:
    """A "Basic" or "Diluted" row under "Earnings per share", or a "Net income" or "Continuing
    operations" row there that shows "5.01" and no "1,234.5". The heading can outlast its rows, so
    any other row below it is still money. ``raws`` is the whole row, so its cells share a unit."""
    if not PER_SHARE.search(heading) or _NOT_PER_SHARE.search(f"{heading} {label}"):
        return False
    if _BASIC_DILUTED.fullmatch(label):
        return True
    figures = " ".join(raws)
    return bool(_PER_SHARE_PART.match(label)) and "." in figures and "," not in figures


def _per_share_label(heading: str, label: str) -> str:
    """Callers map the label alone, so a per-share "Net income" takes its heading. Other rows
    keep the label as printed: ``artifacts`` looks for it in the sentence that cites the row."""
    if _NET_INCOME.match(label) and not PER_SHARE.search(label):
        return f"{heading}: {label}"
    return label


def _token_value(token: str) -> tuple[float, bool] | None:
    if token in _DASH:
        return None
    if not _TEXT_VALUE.match(token) or _YEAR.fullmatch(token):
        return None
    return _value(token.replace("$", ""))


def _term_months(term: str) -> int:
    """The months a ``_SPAN_TERM`` spans."""
    weeks = _SPAN_WEEKS.match(term)
    if weeks:
        return _WEEK_MONTHS[re.sub(r"[- ]", "", weeks.group(1).lower())]
    return _SPAN[re.split(r"[- ]", term.lower())[0]]


def _under_span(tokens: list[str], start: int) -> bool:
    """Whether a span stands before ``start`` in its header run. The run begins after the last
    figure, so every column in it gets the same answer."""
    for at in range(start - 1, -1, -1):
        if _header_months(" ".join(tokens[at : min(at + 3, start)])) is not None:
            return True
        day = _HEADER_DAY.fullmatch(" ".join(tokens[max(0, at - 1) : at + 1]))
        if _token_value(tokens[at]) is not None and not day:
            return False
    return False


def _header_at(
    tokens: list[str], start: int, fye_month: int
) -> tuple[int, list[tuple[str, Period]]] | None:
    """Columns of a header that starts at ``tokens[start]``, and the index after it."""
    text = " ".join(tokens[start : start + 50])

    # 1. Repeated full-dated duration columns on one line (Month DD, YYYY or DD Month YYYY)
    dated_cols: list[tuple[str, Period]] = []
    position = 0
    while True:
        found = _FULL_DATED_SPAN.match(text, position)
        if not found:
            break
        months = _term_months(found.group(1))
        month, day = _month_day(found.group(2) or found.group(6), found.group(3) or found.group(5))
        date = _safe_date(int(found.group(4) or found.group(7)), month, day)
        if date is None:
            break
        end = date.isoformat()
        dated_cols.append((f"{months} months ended {end}", Period(months, end, False)))
        position = found.end()
        while position < len(text) and text[position] == " ":
            position += 1
    if len(dated_cols) >= 2:
        return start + len(text[:position].split()), dated_cols

    # 2. Duration phrase(s) without year followed by a bare-year row
    spans: list[tuple[int, int, int]] = []
    position = 0
    while True:
        found = _SPAN_PHRASE.match(text, position)
        if not found:
            break
        months = _term_months(found.group(1))
        month, day = _month_day(found.group(2) or found.group(5), found.group(3) or found.group(4))
        spans.append((months, month, day))
        position = found.end()
        while position < len(text) and text[position] == " ":
            position += 1
    if spans:
        index = start + len(text[:position].split())
        if index < len(tokens) and _YEAR_WITH_PUNCT.match(tokens[index]):
            return None
        while index < len(tokens) and not _YEAR.fullmatch(tokens[index]) and index - start < 30:
            tok = tokens[index]
            if tok.lower().rstrip(",") == "ended":
                return None  # a span this parser cannot read ("Two Fiscal Quarters Ended")
            if tok[-1:] in {".", ":", ";"} or _SPAN_PHRASE.match(
                " ".join(tokens[index : index + 8])
            ):
                break
            index += 1  # "(IN MILLIONS, except %) (1)" between the spans and the years
        years: list[int] = []
        while index < len(tokens) and _YEAR.fullmatch(tokens[index]):
            years.append(int(tokens[index]))
            index += 1
        if len(years) < 2 or len(years) % len(spans):
            return None
        per = len(years) // len(spans)
        columns: list[tuple[str, Period]] = []
        for number, year in enumerate(years):
            months, month, day = spans[number // per]
            date = _safe_date(year, month, day)
            if date is None:
                return None
            end = date.isoformat()
            columns.append((f"{months} months ended {end}", Period(months, end, False)))
        return index, columns

    # 3a. Repeated full-dated instant balance-sheet headers (As of/As at or bare dates)
    instant_cols: list[tuple[str, Period]] = []
    # "26 weeks to 1 / 26 weeks to 2" wrapped over "August 2026 August 2025" is no instant, and
    # the 5 of "5 June 2026 March 2026" is a page number
    needs_day = bool(_INSTANT_FULL_DATE.match(text)) and _under_span(tokens, start)
    position = 0
    while True:
        found = _INSTANT_FULL_DATE.match(text, position)
        stated_day = found and (found.group(2) or found.group(4))
        if not found or (needs_day and not stated_day):
            break
        needs_day = bool(stated_day)
        month, day = _month_day(found.group(1) or found.group(5), stated_day)
        date = _safe_date(int(found.group(3) or found.group(6)), month, day)
        if date is None:
            break
        end = date.isoformat()
        instant_cols.append((f"As of {end}", Period(None, end, True)))
        position = found.end()
        while position < len(text) and text[position] == " ":
            position += 1
    if len(instant_cols) >= 2:
        return start + len(text[:position].split()), instant_cols

    # 3b. Instant month-day(s) followed by a bare-year row ("31 December 31 December 2025 2024")
    mds: list[tuple[bool, int, int]] = []
    position = 0
    while True:
        found = _INSTANT_MD.match(text, position)
        if not found:
            break
        has_as_of = bool(found.group(1))
        if not (has_as_of or found.group(3) or found.group(4)):
            break
        month, day = _month_day(found.group(2) or found.group(5), found.group(3) or found.group(4))
        mds.append((has_as_of, month, day))
        position = found.end()
        while position < len(text) and text[position] == " ":
            position += 1
    if mds and (len(mds) >= 2 or any(has_as_of for has_as_of, _, _ in mds)):
        index = start + len(text[:position].split())
        if index < len(tokens) and _YEAR_WITH_PUNCT.match(tokens[index]):
            return None
        while index < len(tokens) and not _YEAR.fullmatch(tokens[index]) and index - start < 20:
            if tokens[index][-1:] in {".", ":", ";"}:
                break
            index += 1
        years = []
        while index < len(tokens) and _YEAR.fullmatch(tokens[index]):
            years.append(int(tokens[index]))
            index += 1
        if len(years) >= 2 and len(years) % len(mds) == 0:
            per = len(years) // len(mds)
            columns = []
            for number, year in enumerate(years):
                _, month, day = mds[number // per]
                date = _safe_date(year, month, day)
                if date is None:
                    return None
                end = date.isoformat()
                columns.append((f"As of {end}", Period(None, end, True)))
            return index, columns

    # 4. Quarter tokens (Q3'26 Q2'26 % FXN QoQ Q3'25 % FXN YoY)
    columns = []
    index = start
    current: Period | None = None
    while index < len(tokens):
        token = tokens[index]
        quarter = _QUARTER_TOKEN.match(token)
        if quarter:
            number = int(quarter.group(1) or quarter.group(2))
            end = _quarter_end(number, _year(quarter.group(3)), fye_month).isoformat()
            columns.append((token, Period(3, end, False)))
            current = current or Period(3, end, False)
            index += 1
            continue
        if _CHANGE.match(token) and columns:
            columns.append(
                (f"{token} change", Period(None, current.end if current else None, False))
            )
            index += 1
            continue
        if token in {"%", "FXN", "Amount", "a", "Inc.", "(Dec.)"} and columns:
            index += 1
            continue
        break
    if sum(1 for _, p in columns if p.months) < 2:
        return None
    return index, columns


def _consume_subheader(tokens: list[str], index: int) -> tuple[int, str, bool]:
    """Consume column sub-header metadata (Unaudited/Notes/US$'000/million yen) before data rows."""
    seen: list[str] = []
    has_notes = False
    while index < len(tokens):
        token = tokens[index]
        if _SUBHEADER_META.fullmatch(token):
            if token.lower() in {"note", "notes"}:
                has_notes = True
            seen.append(token)
            index += 1
            continue
        if _THOUSANDS_APOS.fullmatch(token):
            seen.append(token)
            index += 1
            continue
        if index + 1 < len(tokens):
            joined = f"{token}{tokens[index + 1]}"
            if _THOUSANDS_APOS.fullmatch(joined):
                seen.append(joined)
                index += 2
                continue
            pair = f"{token} {tokens[index + 1]}"
            if _YEN_SCALE.fullmatch(pair):
                seen.append(pair)
                index += 2
                continue
        if token.lower() == "yen":
            seen.append(token)
            index += 1
            continue
        break
    return index, " ".join(seen), has_notes


def _probe_values(
    tokens: list[str], start: int, count: int, *, has_label: bool
) -> tuple[int, list[tuple[str, float, bool]]]:
    values: list[tuple[str, float, bool]] = []
    probe = start
    while probe < len(tokens) and len(values) < count:
        token = tokens[probe]
        if token in {"$", "US$", "R$"}:
            probe += 1
            continue
        if token in _DASH:
            values.append((token, float("nan"), False))
            probe += 1
            continue
        raw = token
        advance = 1
        if token == "(" and probe + 1 < len(tokens):
            raw = "(" + tokens[probe + 1]
            advance = 2
        if raw.startswith("(") and not raw.endswith(")") and probe + advance < len(tokens):
            nxt = tokens[probe + advance]
            if nxt in {")", ")%"}:
                raw = raw + nxt
                advance += 1
        got = _token_value(raw)
        if got is None or (not values and has_label and _FOOTNOTE.match(raw)):
            break
        if probe + advance < len(tokens) and tokens[probe + advance] in _UNIT_TOKEN:
            raw = f"{raw}{tokens[probe + advance]}"
            advance += 1
        values.append((raw, got[0], got[1] or raw.endswith("%") or "p" in raw[-3:]))
        probe += advance
    return probe, values


def _labels_shifted(table: Table) -> bool:
    """Negative revenue over a positive cost of revenue: each label holds the next row's
    figures, so no pairing in the table is right. A percent change can have either sign."""
    amounts = [(label, [c.value for c in cells if not c.percent]) for label, _, cells in table.rows]
    for (label, sales), (below, costs) in pairwise(amounts):
        if _REVENUE_LABEL.fullmatch(label) and _COST_LABEL.match(below) and sales and costs:
            return max(sales) < 0 < min(costs)
    return False


def section_of(name: str) -> str:
    return name.rpartition(": ")[0]


def _title_before(tokens: list[str], start: int) -> str:
    """The words right before a header, back to the last figure or sentence end: the title of a
    table in flattened text, if it has one."""
    at = start
    while at and start - at < 15 and _token_value(tokens[at - 1]) is None:
        at -= 1
    return re.split(r"(?<=[a-z)][.!?]) ", " ".join(tokens[at:start]))[-1]


def text_tables(text: str, *, fye_month: int = 12) -> list[Table]:
    tokens = text.split()
    tables: list[Table] = []
    index = 0
    while index < len(tokens):
        header = _header_at(tokens, index, fye_month)
        if header is None:
            index += 1
            continue
        title = _title_before(tokens, index)
        index, columns = header
        before = " ".join(tokens[max(0, index - 250) : index])
        index, subheader, has_notes = _consume_subheader(tokens, index)
        scale = _find_scale(subheader) or _find_scale(before[-160:]) or 1.0
        currency = _find_currency(subheader) or _find_currency(before[-160:])
        table = Table(
            len(tables),
            "text",
            scale,
            currency,
            before[-1500:],
        )
        label: list[str] = []
        heading = ""  # the last row name that is not a bare part of the per-share rows above it
        idle = 0
        while index < len(tokens) and idle < 25:
            if _header_at(tokens, index, fye_month) is not None:
                break
            probe, values = _probe_values(tokens, index, len(columns), has_label=bool(label))
            following = tokens[probe] if probe < len(tokens) else ""
            if (
                len(values) == len(columns)
                and _token_value(following) is not None
                and has_notes
                and label
                and _NOTE_REF.fullmatch(tokens[index])
                and index + 1 < len(tokens)
            ):
                alt_probe, alt_values = _probe_values(
                    tokens, index + 1, len(columns), has_label=True
                )
                alt_following = tokens[alt_probe] if alt_probe < len(tokens) else ""
                if len(alt_values) == len(columns) and _token_value(alt_following) is None:
                    probe, values, following = alt_probe, alt_values, alt_following
            last_row = False
            if len(values) == len(columns) and _token_value(following) is not None:
                # More numbers than columns: a different table starts here. A final row
                # followed by a bare page number is still this table's last row.
                after_page = tokens[probe + 1] if probe + 1 < len(tokens) else ""
                is_page_tail = bool(
                    label
                    and (
                        (all(p for *_, p in values) and "%" not in following)
                        or (
                            _PAGE_NUM.fullmatch(following)
                            and _token_value(after_page) is None
                            and any("," in r or "." in r or "(" in r for r, _, _ in values)
                        )
                    )
                )
                if not is_page_tail:
                    break
                last_row = True
            if len(values) == len(columns) and label:
                name = " ".join(label)
                if _CHANGE_HEADER.search(name) and table.rows and not section_of(name):
                    name = f"{table.rows[-1][0]}: {name}"  # "Year/Year Growth" of the row above
                # "Diluted EPS 2.59" is a row, not a heading: "Net income 512.3" below it is money
                part = PER_SHARE.search(section_of(heading)) and _PER_SHARE_PART.match(name)
                if section_of(name) or not (part or _BASIC_DILUTED.fullmatch(name)):
                    heading = name
                row_scale = _ROW_SCALE.search(name)
                base = _SCALES[row_scale.group(1).lower()] if row_scale else table.scale
                section, _, leaf = name.rpartition(": ")
                if not section:
                    pref = _SECTION_PREFIX.match(leaf)
                    if pref:
                        section, leaf = pref.group(1), pref.group(2)
                raws = [raw for raw, _, percent in values if not percent]
                per_share = _per_share_row(section or heading, leaf, raws)
                eps_label = _per_share_label(section or section_of(heading), leaf)
                # "Earnings per share: Net income 1,234.5" is money, whatever its heading says
                money = _PER_SHARE_PART.match(leaf) and "," in " ".join(raws)
                # what the heading excepts ("except %", "except per share data") is not this row
                scaled_by = _ROW_SCALE.sub("", leaf if money else name)
                cells = [
                    Cell(
                        row=len(table.rows),
                        col=col,
                        label=eps_label if per_share else leaf,
                        section=section,
                        header=columns[col][0],
                        raw=raw,
                        value=value,
                        percent=percent,
                        scale=1.0 if per_share else _cell_scale(base, scaled_by, percent),
                        months=columns[col][1].months,
                        period_end=columns[col][1].end,
                        instant=columns[col][1].instant,
                        change=(
                            (columns[col][1].months is None and not columns[col][1].instant)
                            or bool(_CHANGE_HEADER.search(leaf))
                        ),
                    )
                    for col, (raw, value, percent) in enumerate(values)
                    if value == value  # a dash is no value
                ]
                table.rows.append((leaf, section, cells))
                label = []
                idle = 0
                index = probe
                if last_row:
                    break
                continue
            if values:  # a short row: its numbers belong to no column
                label = []
                heading = ""
                index = probe
                idle += 1
                continue
            label.append(tokens[index])
            if len(label) > 12:
                label = label[-12:]
            idle += 1
            index += 1
        if table.rows and not _labels_shifted(table):
            table.scope = _title_scope(title) or _rows_scope(table)
            tables.append(table)
    return tables
