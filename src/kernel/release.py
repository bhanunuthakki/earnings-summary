"""Reported facts from earnings-release tables and statements, at release time.

``extract.document`` calls ``facts_from_tables`` for an SEC earnings exhibit or an issuer
press release. ``release_lines.json`` names the rows: the ladder line items for every
issuer and the KPIs a thesis rule needs. Each fact keeps its table, row, column and
header, the raw label and the raw value text. The first matching cell per metric and
period is admitted; a later row in the same document with another value is kept as a
``candidate`` (``conflicting_row_in_document``), so nothing is merged silently. A figure that
cannot be a reported result (``implausible``, or a period that ends after the filing date) is
kept as a ``candidate`` with its reason, and does not take the place of a later row.

A quarter a release gives only as year-to-date (cash flows) is derived by
``derive_quarters``: 6M - Q1, 9M - 6M, FY - 9M, across releases (FY - 6M, the second half, for
a line stated only twice a year). A quarter the release
states is never replaced; a later 10-Q or 10-K XBRL fact competes with it in ``facts.get``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any, NamedTuple, cast

from kernel import issuers
from kernel.facts import (
    EX_ITEMS,
    Ends,
    canonical_end,
    effective_month_end,
    months_back,
    nearest_end,
    same_quarter,
)
from kernel.store import KernelStore
from kernel.tables import PER_SHARE, Cell, Table, normalize, printed_step

EXTRACTOR = "kernel.extract.release_table"
PROSE_EXTRACTOR = "kernel.extract.release_prose"
EXTRACTOR_VERSION = "1"
DERIVE_FORMULA = "quarter_from_ytd@1"  # also the extractor name of every row derived here
HALF_FORMULA = "half_from_ytd@1"
_QUARTER_BY_OFFSET = {3: "Q1", 6: "Q2", 9: "Q3", 0: "Q4"}
CURRENCIES = {
    "NT$": "TWD",
    "NTD": "TWD",
    "US$": "USD",
    "R$": "BRL",
    "DKK": "DKK",
    "EUR": "EUR",
    "€": "EUR",
    "CHF": "CHF",
    "GBP": "GBP",
    "£": "GBP",
    "CAD": "CAD",
    "C$": "CAD",
    "HK$": "HKD",
    "RMB": "CNY",
}
# A generic (all-issuer) line reads consolidated statement rows only.
_NOT_CONSOLIDATED = re.compile(
    r"(?i)segment|north america|international|\baws\b|google services|google cloud|other bets|"
    r"family of apps|reality labs|mobility|delivery|freight|brazil|mexico|argentina|"
    r"non-gaap|adjusted|excluding|constant currency|ttm|guidance|outlook"
)
# A segment's own table ("Space Segment Operating and Financial Data") repeats the labels of the
# income statement ("Income (loss) from operations") for that segment alone.
_SEGMENT_TABLE = re.compile(r"(?i)\bsegment operating (?:and financial )?data\b")
# A heading that mentions per-share amounts over rows that are money: "(In millions, except per
# share amounts)", "Shares used in computing net income per share", a net income to EPS bridge.
_MONEY_HEADING = re.compile(
    r"(?i)\bexcept\b|\bother than\b|\bshares\b|\breconcil|\b(?:thousand|million|billion)s?\b"
)
REVENUE, EQUITY = "fin:revenue", "fin:total_stockholders_equity"
_BALANCE = ("fin:total_equity", "fin:total_assets", "fin:total_liabilities")
_YEAR_FLOWS = (REVENUE, "fin:operating_income", "fin:net_income")
_NEVER_NEGATIVE = frozenset(
    {
        "fin:stock_based_compensation",
        "fin:weighted_avg_shares_diluted",
        "fin:total_assets",
        "fin:cash_and_equivalents",
        "fin:short_term_investments",
        "fin:cash_and_short_term_investments",
        "fin:marketable_securities_non_current",
        "fin:long_term_investments",
    }
)
_MONEY = frozenset({"currency", "per_share"})
CLAIM = "claim:"  # the metric a guidance claim is on follows
GUIDANCE = "management_claim"
OUTFLOWS = frozenset({"fin:capital_expenditure", "fin:common_stock_repurchased"})  # stored below 0
# A column that says it looks ahead, or dates its period's end. "FY2027 Third Quarter" does neither:
# it is a result whose period was read as the year.
_AHEAD = re.compile(
    r"(?i)\b(?:ending|range|guidance|outlook|targets?|forecast|expected|projected)\b"
    r"|\b(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)[a-z]*\.? \d{1,2}, 20\d\d"
)
_EARLIER = re.compile(r"(?i)\b(?:prior|previous|former)\b")  # guidance this table replaces
CHECK_METRICS = (*_YEAR_FLOWS, *_BALANCE)  # the figures ``implausible`` compares with


@dataclass(frozen=True)
class Line:
    metric: str
    unit: str
    label: re.Pattern[str] | None = None
    section: re.Pattern[str] | None = None
    header: re.Pattern[str] | None = None
    context: re.Pattern[str] | None = None
    pattern: re.Pattern[str] | None = None
    change: bool = False
    negate: bool = False
    basis: str | None = None
    name: str | None = None
    scale: float | None = None  # the row states its own unit ("ARPAC (in $)")
    instant: bool = False  # a balance-sheet row: the value at the quarter's end date
    # A stock stated in a trailing column ("Twelve Months Ended July 31": Subscription ARR):
    # the value at that column's end date, read as that quarter.
    at_end: bool = False
    # A table this line is never read from: by its title/section, section alone, or a header of the row.
    not_context: re.Pattern[str] | None = None
    not_section: re.Pattern[str] | None = None
    not_header: re.Pattern[str] | None = None
    # Preferred normalized row label when two definitions of one metric appear in the same release.
    prefer: re.Pattern[str] | None = None


class Figure(NamedTuple):
    """A figure ``implausible`` compares with: stored, or read from the same document."""

    metric: str
    end: str
    kind: str | None
    unit: str | None
    value: float
    computed: bool = False  # from two filed figures, so it carries the rounding of both


class _Reading(NamedTuple):
    line: Line
    table: Table
    passage_id: int
    cell: Cell
    end: str
    kind: str
    value: float
    scale: float
    currency: str


def _line(entry: dict[str, Any]) -> Line:
    def rx(key: str, *, full: bool = False) -> re.Pattern[str] | None:
        text = entry.get(key)
        if text is None:
            return None
        return re.compile(f"(?:{text})$" if full else str(text), re.IGNORECASE | re.DOTALL)

    return Line(
        metric=str(entry["metric"]),
        unit=str(entry["unit"]),
        label=rx("label", full=True),
        section=rx("section"),
        header=rx("header"),
        context=rx("context"),
        pattern=re.compile(str(entry["pattern"])) if entry.get("pattern") else None,
        change=bool(entry.get("change")),
        negate=bool(entry.get("negate")),
        basis=entry.get("basis"),
        name=entry.get("name"),
        scale=float(entry["scale"]) if "scale" in entry else None,
        instant=bool(entry.get("instant")),
        at_end=bool(entry.get("at_end")),
        not_context=rx("not_context"),
        not_section=rx("not_section"),
        not_header=rx("not_header"),
        prefer=rx("prefer"),
    )


@cache
def _lines() -> dict[str, list[Line]]:
    text = resources.files("kernel").joinpath("release_lines.json").read_text(encoding="utf-8")
    loaded = cast(dict[str, Any], json.loads(text))
    return {key: [_line(e) for e in value] for key, value in loaded.items() if key != "_doc"}


def lines_for(ticker: str) -> tuple[list[tuple[Line, bool]], list[Line]]:
    """(table lines with a generic flag, prose lines): the issuer's own lines first."""
    every = _lines()
    own = every.get(ticker.upper(), [])
    mine = {line.metric for line in own}
    table = [(line, False) for line in own]
    table += [(line, True) for line in every["*"] if line.metric not in mine]
    return table, every.get(f"{ticker.upper()}:prose", [])


def period_type(months: int | None, end: str, fye_month: int) -> str | None:
    month = effective_month_end(end).month
    if months == 3:
        return _QUARTER_BY_OFFSET.get((month - fye_month) % 12)
    if months == 12:
        return "FY" if month == fye_month else None  # a trailing twelve months is not stored
    if months in {6, 9}:
        return f"{months}M"
    return None


def _week_end(end: str, dated: Sequence[str], ends: Ends = ()) -> str:
    """A quarter a release labels only ``Q3 26`` is placed at a month end; a 52/53-week filer's
    own dated column (``Fiscal Quarter Ended August 2, 2026``) in the same document names the
    true end, up to ten days away, and wins. Without one, the issuer's stored quarter ends
    (``ends``) name it."""
    day = dt.date.fromisoformat(end)
    if (day + dt.timedelta(days=1)).day != 1:
        return end  # not a month end: the release dated it
    own = next((d for d in dated if d != end and same_quarter(d, end)), None)
    return own or canonical_end(ends, end)


def _figure(known: Sequence[Figure], metric: str, end: str, unit: str | None) -> float | None:
    """The first known figure of ``metric`` for the quarter (or quarter end) at ``end``."""
    return next(
        (
            figure.value
            for figure in known
            if figure.metric == metric
            and figure.unit == unit
            and str(figure.kind).startswith("Q")
            and same_quarter(figure.end, end)
        ),
        None,
    )


def implausible(
    metric: str,
    value: float,
    end: str,
    kind: str | None,
    unit: str | None,
    known: Sequence[Figure] = (),
) -> str | None:
    """Why a figure cannot be the reported result it claims to be, or None. The caller keeps a
    figure that fails as a ``candidate`` with this reason. A check whose other figures are not
    ``known`` does not fail."""
    if metric == REVENUE and value <= 0:
        return "revenue_not_positive"
    if metric in _NEVER_NEGATIVE and value < 0:
        return "never_negative"
    if metric == EQUITY:
        total, assets, owed = (_figure(known, key, end, unit) for key in _BALANCE)
        if total is not None and 0 < 1.2 * total < value:
            return "equity_above_total_equity"
        # Equity is near total assets only for an issuer that owes almost nothing.
        if (
            assets is not None
            and owed is not None
            and owed > 0.05 * assets > 0
            and abs(value - assets) <= 0.02 * assets
        ):
            return "equity_equals_total_assets"
    if metric in _YEAR_FLOWS and kind == "FY" and value > 0:
        held = [_figure(known, metric, months_back(end, back), unit) for back in (0, 3, 6, 9)]
        quarters = [quarter for quarter in held if quarter is not None]
        if metric != REVENUE and any(quarter <= 0 for quarter in quarters):
            return None  # a loss can bring a year's income down to one quarter's figure
        material = sum(quarter >= 0.1 * value for quarter in quarters)
        if material >= 3 and any(abs(quarter - value) <= 0.01 * value for quarter in quarters):
            return "year_equals_one_quarter"
        # Revenue is never negative, so three of its quarters are already a floor for the year.
        if len(quarters) >= (3 if metric == REVENUE else 4) and value < 0.5 * sum(quarters):
            return "year_below_its_quarters"
    return None


def implausible_quarter(
    metric: str,
    value: float,
    spans: tuple[float, float],
    end: str,
    kind: str | None,
    unit: str | None,
    *,
    magnitude: bool = False,
) -> str | None:
    """``implausible`` for a quarter derived from two year-to-date ``spans`` (as filed). Spans
    of opposite sign give no quarter of a line that is never negative (``magnitude``)."""
    if (magnitude or metric == REVENUE) and spans[0] * spans[1] < 0:
        return "opposite_sign_spans"
    if magnitude and value < 0:
        return "negative_quarter_from_ytd"
    return implausible(metric, value, end, kind, unit)


def span(kind: str | None) -> str:
    """Q1 to Q4 are one span: a later fiscal year end only renames the quarter."""
    return "Q" if kind in {"Q1", "Q2", "Q3", "Q4"} else str(kind or "")


def _filed_step(value: float) -> float:
    """The unit a filed figure was rounded to, as its zeros show it."""
    return next((unit for unit in (1e6, 1e3) if value % unit == 0), 0.0)


def _off_filing(reading: _Reading, filed: Sequence[Figure]) -> bool | None:
    """Whether the figure differs from every one the issuer filed with the SEC for its period, by
    more than 0.5% and its rounding. None when none is filed."""
    line, _, _, cell, end, kind, value, scale, currency = reading
    unit = currency if line.unit in _MONEY else line.unit
    held = [
        f
        for f in filed
        if (f.metric, f.unit, span(f.kind)) == (line.metric, unit, span(kind))
        and same_quarter(f.end, end)
    ]
    step = scale * printed_step(cell.raw)
    off = (
        abs(value - f.value)
        > max(0.005 * abs(f.value), 0.51 * step + (_filed_step(f.value) if f.computed else 0))
        for f in held
    )
    return all(off) if held else None


def _future(end: str, filed_at: str | None) -> str | None:
    """A period that had not ended when the document was filed is guidance, not a result."""
    filed = str(filed_at or dt.date.today())[:10]
    return "period_after_filing_date" if end > filed else None


def _excluded(line: Line, table: Table, cell: Cell, row: Sequence[Cell]) -> bool:
    named = line.not_context
    if named and any(named.search(t) for t in (table.context, cell.section, cell.header)):
        return True
    if line.not_section and line.not_section.search(normalize(cell.section)):
        return True
    columns = line.not_header
    return columns is not None and any(columns.search(c.header) for c in row)


def _per_share(cell: Cell, row: Sequence[Cell]) -> bool:
    """A per-share amount by its own label or by the heading above it ("Net loss per share").
    The heading can outlast its rows, so a ``row`` that shows a "1,512" below it is money."""
    return bool(PER_SHARE.search(cell.label)) or bool(
        PER_SHARE.search(cell.section)
        and not _MONEY_HEADING.search(cell.section)
        and not any("," in c.raw for c in row if not c.percent)
    )


def _matches(line: Line, table: Table, cell: Cell, row: Sequence[Cell], *, generic: bool) -> bool:
    if cell.forecast or (cell.change and not line.change):
        return False
    if cell.instant != line.instant and not line.at_end:
        return False
    if cell.percent != (line.unit == "percent"):
        return False
    if line.unit == "currency" and line.scale is None and _per_share(cell, row):
        return False  # "Net income (2.89)" below "Net loss per share" is no money total
    if line.unit == "per_share" and not _per_share(cell, row):
        return False
    if generic and (
        _NOT_CONSOLIDATED.search(cell.section)
        or _NOT_CONSOLIDATED.search(cell.header)
        or _SEGMENT_TABLE.search(table.context)
    ):
        return False
    if line.label is None or not line.label.match(normalize(cell.label)):
        return False
    if line.section is not None and not line.section.search(normalize(cell.section)):
        return False
    if line.header is not None and not line.header.search(cell.header):
        return False
    return line.context is None or bool(line.context.search(table.context))


def _cell_period(cell: Cell, row: Sequence[Cell]) -> tuple[int | None, str | None]:
    if cell.period_end is not None and (cell.months is not None or cell.change):
        return (cell.months or 3), cell.period_end
    if cell.change:  # "% change" column: the row's sole span, else its latest quarter
        spans = {c.months for c in row if c.months and c.period_end and not c.change}
        span = next(iter(spans)) if len(spans) == 1 else 3
        ends = [c.period_end for c in row if c.months == span and c.period_end and not c.change]
        return (span, max(ends)) if ends else (None, None)
    return None, None


def _base(
    line: Line, *, issuer_id: int, document_id: int, captured_at: str, currency: str
) -> dict[str, Any]:
    if line.unit == "currency":
        unit, ccy = currency, currency
    elif line.unit == "per_share":
        unit, ccy = f"{currency}/shares", currency
    else:
        unit, ccy = line.unit, None
    return {
        "issuer_id": issuer_id,
        "metric_key": line.metric,
        "period_start": None,
        "dims_json": "{}",
        "unit": unit,
        "currency": ccy,
        "basis": line.basis,
        "scope": "consolidated"
        if line.metric.removeprefix(EX_ITEMS).startswith("fin:")
        else "segment_or_kpi",
        "kind": "reported",
        "excerpt": None,
        "document_id": document_id,
        "extractor_version": EXTRACTOR_VERSION,
        "captured_at": captured_at,
    }


def _dated_ends(tables: Sequence[Table]) -> list[str]:
    return sorted(
        {
            cell.period_end
            for table in tables
            for _, _, row in table.rows
            for cell in row
            if cell.period_end
            and (dt.date.fromisoformat(cell.period_end) + dt.timedelta(1)).day > 1
        }
    )


def _readings(
    tables: Sequence[Table],
    passage_ids: Sequence[int],
    lines: Sequence[tuple[Line, bool]],
    *,
    ticker: str,
    fye_month: int,
    ends: Ends,
) -> list[_Reading]:
    """Every cell that one of ``lines`` maps, with its period, value and scale."""
    out: list[_Reading] = []
    dated = _dated_ends(tables)
    for table, passage_id in zip(tables, passage_ids, strict=True):
        stated = table.currency or ""
        currency = CURRENCIES.get(stated, stated) or issuers.currency(ticker)
        for _, _, row in table.rows:
            for cell in row:
                line = next(
                    (
                        ln
                        for ln, generic in lines
                        if _matches(ln, table, cell, row, generic=generic)
                    ),
                    None,
                )
                if line is None or _excluded(line, table, cell, row):
                    continue
                at_end = line.instant or (line.at_end and not cell.change)
                months, end = (3, cell.period_end) if at_end else _cell_period(cell, row)
                end = _week_end(end, dated, ends) if end else None
                kind = period_type(months, end, fye_month) if end else None
                if kind is None or end is None:
                    continue
                scale = line.scale
                if scale is None and line.unit in {"currency", "shares"}:
                    if table.scale is None or (line.unit == "shares" and table.standing):
                        continue  # a figure whose scale the release does not state
                    scale = cell.scale
                elif scale is None:
                    scale = 1.0
                value = cell.value * scale
                if line.negate:
                    value = -abs(value)
                out.append(
                    _Reading(line, table, passage_id, cell, end, kind, value, scale, currency)
                )
    return out


def facts_from_tables(
    tables: Sequence[Table],
    passage_ids: Sequence[int],
    *,
    ticker: str,
    issuer_id: int,
    document_id: int,
    captured_at: str,
    fye_month: int,
    ends: Ends = (),
    filed_at: str | None = None,
    known: Sequence[Figure] = (),
    filed: Sequence[Figure] = (),
) -> list[dict[str, Any]]:
    """Fact rows for every mapped cell (pure). ``passage_ids[i]`` holds ``tables[i]``; ``ends``
    are the issuer's stored quarter ends (``_week_end``). A period that ends after ``filed_at``
    (today when absent), and a figure that is ``implausible`` beside the stored figures
    ``known`` and the document's own, stay candidates. So does one that differs from the figure
    ``filed`` with the SEC for its period, and a row with only such figures (a department's stock
    pay, a year to date under a quarter's label) gives its place to another."""
    checks = [(line, True) for line in _lines().get("*:check", [])]
    readings, totals = (
        _readings(tables, passage_ids, lines, ticker=ticker, fye_month=fye_month, ends=ends)
        for lines in (lines_for(ticker)[0], checks)
    )
    off = {id(r.cell): _off_filing(r, filed) for r in readings}
    home = issuers.currency(ticker)
    at_home = {
        (r.line.metric, r.end, r.kind, r.value)
        for r in readings
        if r.line.unit in _MONEY and r.currency == home
    }
    compared: dict[tuple[int, int, str], set[bool]] = {}
    for r in readings:
        if (differs := off[id(r.cell)]) is not None:
            compared.setdefault((r.table.index, r.cell.row, r.line.metric), set()).add(differs)
    readings.sort(
        key=lambda r: (
            compared.get((r.table.index, r.cell.row, r.line.metric)) == {True},
            not (r.line.prefer is not None and bool(r.line.prefer.search(normalize(r.cell.label)))),
        )
    )
    read_here = (
        Figure(r.line.metric, r.end, r.kind, r.currency, r.value)
        for r in (*readings, *totals)
        if r.line.metric in CHECK_METRICS
    )
    figures = [  # a stored figure is found before the document's; an impossible one never is
        f for f in (*known, *read_here) if not implausible(f.metric, f.value, f.end, f.kind, f.unit)
    ]
    rows: list[dict[str, Any]] = []
    first: dict[tuple[str, str, str, str | None], tuple[float, str, float, int]] = {}
    for line, table, passage_id, cell, end, kind, value, scale, currency in readings:
        reason = (
            _future(end, filed_at)
            or implausible(line.metric, value, end, kind, currency, figures)
            or ("differs_from_filing" if off[id(cell)] else None)
            # the same number in the issuer's own currency: this table's currency is misread
            or (
                "currency_misread"
                if line.unit in _MONEY
                and currency != home
                and (line.metric, end, kind, value) in at_home
                else None
            )
        )
        key = (line.metric, end, kind, reason)  # a refused row never holds the metric's place
        section = normalize(cell.section)
        step = scale * printed_step(cell.raw)
        held = first.get(key)
        finer = held is not None and step < held[2] and abs(held[0] - value) <= held[2] / 2
        if held is not None and not finer:
            if abs(held[0] - value) <= max(step / 2, 1e-9 * abs(value)) or held[1] != section:
                continue  # the same figure again, perhaps rounded, or another section's row
            reason = reason or "conflicting_row_in_document"
        if held is None or finer:  # "$895 million" gives its place to "894,957" thousand
            first[key] = (value, section, step, held[3] if held else len(rows))
        row = {
            **_base(
                line,
                issuer_id=issuer_id,
                document_id=document_id,
                captured_at=captured_at,
                currency=currency,
            ),
            "period_end": end,
            "period_type": kind,
            "value": value,
            "scale": None if line.unit == "percent" else f"{scale:g}",
            "raw_label": f"{cell.section} > {cell.label}" if cell.section else cell.label,
            "raw_value_text": cell.raw,
            "passage_id": passage_id,
            "locator_json": json.dumps(
                {
                    "table": table.index,
                    "source": table.source,
                    "row": cell.row,
                    "col": cell.col,
                    "header": cell.header,
                },
                sort_keys=True,
            ),
            "extractor": EXTRACTOR,
            "status": "candidate" if reason else "admitted",
            "reason_code": reason,
        }
        if held is not None and finer:
            rows[held[3]] = row
        else:
            rows.append(row)
    return rows


def with_guidance(rows: Sequence[dict[str, Any]], *, made: str) -> list[dict[str, Any]]:
    """``rows`` with each row of a table that looks ahead as one guidance claim, made in the
    quarter that ended on ``made``: a low and a high column are a range, a single one is a target.
    A row with more columns, or for another span, stays as it was read: no result, and no claim."""
    ahead: dict[tuple[object, ...], list[dict[str, Any]]] = {}
    for row in rows:
        if row["reason_code"] == "period_after_filing_date" and row["value"] is not None:
            at = json.loads(row["locator_json"])
            if _AHEAD.search(at["header"]) and not _EARLIER.search(at["header"]):
                key = (row["metric_key"], row["period_end"], row["period_type"], row["currency"])
                ahead.setdefault((*key, at["table"], at["row"]), []).append(row)
    claims: dict[tuple[object, ...], dict[str, Any]] = {}
    told: set[int] = set()
    for (*key, _, _), cells in sorted(ahead.items(), key=lambda item: -len(item[1])):
        over = {"Q": "quarter", "FY": "year"}.get(span(str(cells[0]["period_type"])) or "")
        if over is None or len(cells) > 2:
            continue
        told |= {id(cell) for cell in cells}
        low, *high = sorted(cells, key=lambda cell: abs(cell["value"]))
        bounds = {
            "comparator": "range" if high else "eq", "low": abs(low["value"]),
            "high": abs(high[0]["value"]) if high else None, "span": over, "formula": None,
            "measure": low["raw_label"],
        }  # fmt: skip
        if min(c["value"] for c in cells) < 0 and low["metric_key"] not in OUTFLOWS:
            bounds |= {"low": min(c["value"] for c in cells)}
            bounds |= {"high": max(c["value"] for c in cells)} if high else {}
        printed = " to ".join(cell["raw_value_text"] for cell in (low, *high))
        header = json.loads(low["locator_json"])["header"]
        claims.setdefault(tuple(key), {
            **low, "period_type": None,
            "metric_key": CLAIM + low["metric_key"], "dims_json": json.dumps({"made": made, "span": over}),
            "value": bounds["low"], "text_value": json.dumps(bounds, sort_keys=True),
            "unit": low["currency"] or low["unit"], "currency": None, "kind": GUIDANCE,
            "raw_value_text": printed, "excerpt": f"{low['raw_label']} ({header}): {printed}",
            "status": "admitted", "reason_code": None,
        })  # fmt: skip
    return [row for row in rows if id(row) not in told] + list(claims.values())


def facts_from_prose(
    passages: Sequence[tuple[int, str]],
    *,
    ticker: str,
    issuer_id: int,
    document_id: int,
    captured_at: str,
    period_end: str,
    fye_month: int,
    tables: Sequence[Table] = (),
    ends: Ends = (),
    filed_at: str | None = None,
) -> list[dict[str, Any]]:
    """A release sentence that states this quarter's KPI (``"...an increase of 3% ..."``)."""
    _, prose_lines = lines_for(ticker)
    period_end = _week_end(period_end, _dated_ends(tables), ends)
    kind = period_type(3, period_end, fye_month)
    reason = _future(period_end, filed_at)
    rows: list[dict[str, Any]] = []
    for line in prose_lines:
        assert line.pattern is not None
        for passage_id, text in passages:
            found = line.pattern.search(text)
            if found is None:
                continue
            raw = found.group("value")
            scale = line.scale if line.scale is not None else 1.0
            rows.append(
                {
                    **_base(
                        line,
                        issuer_id=issuer_id,
                        document_id=document_id,
                        captured_at=captured_at,
                        currency=issuers.currency(ticker),
                    ),
                    "period_end": period_end,
                    "period_type": kind,
                    "value": float(raw.replace(",", "")) * scale,
                    "scale": None if line.unit == "percent" else f"{scale:g}",
                    "raw_label": line.name,
                    "raw_value_text": raw,
                    "excerpt": found.group(0)[:500],
                    "passage_id": passage_id,
                    "locator_json": json.dumps(
                        {"passage": passage_id, "start": found.start("value")}, sort_keys=True
                    ),
                    "extractor": PROSE_EXTRACTOR,
                    "status": "candidate" if reason else "admitted",
                    "reason_code": reason,
                }
            )
            break
    return rows


def metric_rows(ticker: str, issuer_id: int, keys: set[str]) -> list[dict[str, Any]]:
    table_lines, prose_lines = lines_for(ticker)
    names = {line.metric: line for line, _ in table_lines}
    names.update({line.metric: line for line in prose_lines})
    out: list[dict[str, Any]] = []
    for key in sorted(keys):
        line = names.get(key)
        if key.startswith(CLAIM):
            out.append(
                {
                    "key": key,
                    "family": "kpi",
                    "label": f"guidance: {key.removeprefix(CLAIM)}",
                    "origin": EXTRACTOR,
                }
            )
        elif key.startswith("fin:"):
            out.append(
                {"key": key, "family": "financial", "label": key[4:], "origin": "xbrl_ladder"}
            )
        else:
            out.append(
                {
                    "key": key,
                    "issuer_id": issuer_id,
                    "family": "kpi",
                    "label": (line.name if line and line.name else key.split(":")[-1]),
                    "unit": line.unit if line else None,
                    "origin": "release_lines",
                }
            )
    return out


_SPAN = {"6M": 6, "9M": 9, "FY": 12}
_NON_FLOW_METRICS = frozenset(
    {
        "fin:cash_and_equivalents",
        "fin:short_term_investments",
        "fin:cash_and_short_term_investments",
        "fin:marketable_securities_non_current",
        "fin:long_term_investments",
        "fin:total_assets",
        "fin:total_liabilities",
        "fin:total_stockholders_equity",
        "fin:total_equity",
        "fin:short_term_debt",
        "fin:commercial_paper",
        "fin:long_term_debt",
        "fin:finance_lease_liability",
        "fin:eps_basic",
        "fin:eps_diluted",
        "fin:weighted_avg_shares_basic",
        "fin:weighted_avg_shares_diluted",
        "fin:shares_outstanding",
    }
)
_NON_FLOW_UNITS = frozenset({"percent", "per_share", "shares", "count"})


def _flow_compatible(a: Any, b: Any) -> bool:
    """Whether two flow rows agree on unit/currency and do not conflict on accounting basis."""
    if a["unit"] != b["unit"]:
        return False
    if (a["currency"] or a["unit"]) != (b["currency"] or b["unit"]):
        return False
    ba = str(a["basis"] or "").strip().lower()
    bb = str(b["basis"] or "").strip().lower()
    return not (ba and bb and ba != bb)


def _is_flow(row: Any) -> bool:
    metric = str(row["metric_key"])
    unit = str(row["unit"] or "")
    if metric in _NON_FLOW_METRICS or unit in _NON_FLOW_UNITS or unit.endswith("/shares"):
        return False
    return str(row["dims_json"] or "{}") == "{}"


def derive_quarters(store: KernelStore, issuer_id: int, fye_month: int) -> int:
    """Quarters given only as year-to-date across admitted release and SEC XBRL flow facts:
    6M - Q1, 9M - 6M, FY - 9M, cross-source FY - (Q1+Q2+Q3), or FY - 6M (``H2``) for
    semiannual lines. Instant and per-share lines are never summed or subtracted.
    A quarter ``implausible_quarter`` refuses is kept, once, as a candidate.
    Returns the number of rows written."""
    rows = store.release_facts(
        issuer_id, (EXTRACTOR, DERIVE_FORMULA, "kernel.extract.companyfacts")
    )
    refused = {row["inputs_json"] for row in rows if row["status"] == "candidate"}
    reported: dict[tuple[str, str], list[str]] = {}  # (metric, period type) -> ends on file
    for r in rows:
        if r["status"] == "admitted" and str(r["dims_json"] or "{}") == "{}":
            held = reported.setdefault((str(r["metric_key"]), str(r["period_type"])), [])
            held.append(str(r["period_end"]))
    spans: dict[tuple[str, str, int], Any] = {}
    for row in rows:
        if row["status"] != "admitted" or row["kind"] != "reported" or not _is_flow(row):
            continue
        kind = str(row["period_type"])
        months = _SPAN.get(kind, 3 if kind.startswith("Q") else 0)
        if months:
            spans[(str(row["metric_key"]), str(row["period_end"]), months)] = row
    ends: dict[tuple[str, int], list[str]] = {}
    for metric, end, months in spans:
        ends.setdefault((metric, months), []).append(end)
    out: list[dict[str, Any]] = []
    for (metric, end, months), later in sorted(spans.items()):
        if months == 3:
            continue
        step, formula = 3, DERIVE_FORMULA
        back = nearest_end(ends.get((metric, months - step), []), months_back(end, step))
        kind = period_type(3, end, fye_month)
        three_quarters: list[Any] | None = None
        if back is None and months == 12 and kind is not None:
            # M-54: cross-source Q4 = FY - (Q1 + Q2 + Q3) when FY and all 3 quarters exist.
            q_ends = [
                nearest_end(ends.get((metric, 3), []), months_back(end, offset))
                for offset in (9, 6, 3)
            ]
            if all(q is not None for q in q_ends):
                q_rows = [spans[(metric, str(q), 3)] for q in q_ends]
                if all(_flow_compatible(later, qr) for qr in q_rows):
                    three_quarters = q_rows
        if (
            back is None
            and three_quarters is None
            and months == 12
            and not any(
                nearest_end(ends.get((metric, 3), []), quarter)
                for quarter in (end, months_back(end, 3))
            )
        ):
            step, formula, kind = 6, HALF_FORMULA, "H2"
            back = nearest_end(ends.get((metric, 6), []), months_back(end, step))
        if (back is None and three_quarters is None) or kind is None:
            continue
        held = reported.setdefault((metric, kind), [])
        if nearest_end(held, end) is not None:
            continue
        if three_quarters is not None:
            sum_q = sum(float(r["value"]) for r in three_quarters)
            pair = (float(later["value"]), sum_q)
            value = pair[0] - pair[1]
            inputs = json.dumps(
                [{"fact_id": int(later["id"])}]
                + [{"fact_id": int(r["id"])} for r in three_quarters],
                sort_keys=True,
            )
            raw_text = (
                f"{later['raw_value_text']} - ("
                + " + ".join(str(r["raw_value_text"]) for r in three_quarters)
                + ")"
            )
            captured = max(
                str(later["captured_at"]), *(str(r["captured_at"]) for r in three_quarters)
            )
        else:
            assert back is not None
            earlier = spans[(metric, back, months - step)]
            if not _flow_compatible(later, earlier):
                continue
            pair = float(later["value"]), float(earlier["value"])
            value = pair[0] - pair[1]
            inputs = json.dumps(
                [{"fact_id": int(later["id"])}, {"fact_id": int(earlier["id"])}], sort_keys=True
            )
            raw_text = f"{later['raw_value_text']} - {earlier['raw_value_text']}"
            captured = max(str(later["captured_at"]), str(earlier["captured_at"]))
        reason = implausible_quarter(metric, value, pair, end, kind, later["unit"])
        if reason and inputs in refused:
            continue
        out.append(
            {
                "issuer_id": issuer_id,
                "metric_key": metric,
                "period_start": None,
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": value,
                "unit": later["unit"],
                "currency": later["currency"],
                "scale": later["scale"],
                "basis": later["basis"],
                "scope": later["scope"],
                "raw_label": later["raw_label"],
                "raw_value_text": raw_text,
                "kind": "derived",
                "formula_id": formula,
                "inputs_json": inputs,
                "document_id": later["document_id"],
                "passage_id": later["passage_id"],
                "locator_json": later["locator_json"],
                "extractor": DERIVE_FORMULA,
                "extractor_version": EXTRACTOR_VERSION,
                "captured_at": captured,
                "status": "candidate" if reason else "admitted",
                "reason_code": reason,
            }
        )
        held.append(end)
    if out:
        store.insert_rows("facts", out)
    return len(out)
