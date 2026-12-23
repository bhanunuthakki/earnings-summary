"""Reported facts from earnings-release tables and statements, at release time.

``extract.document`` calls ``facts_from_tables`` for an SEC earnings exhibit or an issuer
press release. ``release_lines.json`` names the rows: the ladder line items for every
issuer and the KPIs a thesis rule needs. Each fact keeps its table, row, column and
header, the raw label and the raw value text. The first matching cell per metric and
period is admitted; a later row in the same document with another value is kept as a
``candidate`` (``conflicting_row_in_document``), so nothing is merged silently.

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
from typing import Any, cast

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
from kernel.tables import PER_SHARE, Cell, Table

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
_FOOTNOTE = re.compile(r"\s*\((?:\d{1,2}|[a-z])\)|\*+")
# A generic (all-issuer) line reads consolidated statement rows only.
_NOT_CONSOLIDATED = re.compile(
    r"(?i)segment|north america|international|\baws\b|google services|google cloud|other bets|"
    r"family of apps|reality labs|mobility|delivery|freight|brazil|mexico|argentina|"
    r"non-gaap|adjusted|excluding|constant currency|ttm|guidance|outlook"
)
_SUPERSCRIPT = re.compile(r"(?<=[a-z)])\d(?:,\d)*$")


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


def normalize(label: str) -> str:
    text = _FOOTNOTE.sub("", label.replace("\u2019", "'")).strip().rstrip(":")
    return " ".join(_SUPERSCRIPT.sub("", text.lower()).split())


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


def _matches(line: Line, table: Table, cell: Cell, *, generic: bool) -> bool:
    if cell.forecast or (cell.change and not line.change):
        return False
    if cell.instant != line.instant and not line.at_end:
        return False
    if cell.percent != (line.unit == "percent"):
        return False
    if generic and (
        _NOT_CONSOLIDATED.search(cell.section) or _NOT_CONSOLIDATED.search(cell.header)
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
    unit = currency if line.unit == "currency" else line.unit
    return {
        "issuer_id": issuer_id,
        "metric_key": line.metric,
        "period_start": None,
        "dims_json": "{}",
        "unit": unit,
        "currency": currency if line.unit == "currency" else None,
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


def _key(cell: Cell) -> tuple[str, str | None, int | None, float]:
    return (normalize(cell.label), cell.period_end, cell.months, round(cell.value, 4))


def table_scales(tables: Sequence[Table]) -> list[float | None]:
    """Each table's money scale. A table that states none takes the scale of a stated table
    in the same release that holds the same row and figure ("Total revenues 8,893"), unless
    another shared row differs ("Total revenues 6.8" in billions against 6,798 in millions).
    Otherwise its money cells are not read, since "8.9" may be billions."""
    stated: dict[tuple[str, str | None, int | None, float], float] = {}
    shown: dict[tuple[str, str | None, int | None], set[float]] = {}
    for table in tables:
        for cell in table.cells:
            if cell.scale != 1.0 and not cell.percent:
                stated[_key(cell)] = cell.scale
                shown.setdefault(_key(cell)[:3], set()).add(_key(cell)[3])
    out: list[float | None] = []
    for table in tables:
        if table.scale != 1.0:
            out.append(table.scale)
            continue
        money = [c for c in table.cells if not c.percent]
        found = [stated[_key(c)] for c in money if _key(c) in stated]
        clash = any(_key(c)[:3] in shown and _key(c) not in stated for c in money)
        out.append(found[0] if found and not clash else None)
    return _drop_thousandfold(tables, out)


def _drop_thousandfold(tables: Sequence[Table], scales: list[float | None]) -> list[float | None]:
    """Two tables that show one row a thousandfold apart disagree on scale ("6.8" billions
    read as millions against "6,798" millions); the one showing the smaller figure is not read."""
    seen: dict[tuple[str, str | None, int | None], tuple[int, float, float]] = {}
    out = list(scales)
    for index, (table, scale) in enumerate(zip(tables, scales, strict=True)):
        if scale is None:
            continue
        for cell in table.cells:
            if cell.percent or not cell.value or (cell.scale == 1.0 and scale == 1.0):
                continue
            key = _key(cell)[:3]
            other = seen.get(key)
            if other is None:
                seen[key] = (index, cell.value, cell.value * scale)
                continue
            ratio = abs(cell.value * scale / other[2]) if other[2] else 0.0
            if 900 <= ratio <= 1100 or (ratio and 900 <= 1 / ratio <= 1100):
                out[index if abs(cell.value) < abs(other[1]) else other[0]] = None
    return out


def _money_scale(cell: Cell, table_scale: float | None) -> float | None:
    if cell.percent or PER_SHARE.search(cell.label):
        return cell.scale
    if table_scale is None:
        return None  # the table's scale is unknown or contradicted: read no money from it
    return cell.scale if cell.scale != 1.0 else table_scale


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
) -> list[dict[str, Any]]:
    """Fact rows for every mapped cell (pure). ``passage_ids[i]`` holds ``tables[i]``; ``ends``
    are the issuer's stored quarter ends (``_week_end``)."""
    table_lines, _ = lines_for(ticker)
    rows: list[dict[str, Any]] = []
    first: dict[tuple[str, str, str], tuple[float, str]] = {}
    dated = _dated_ends(tables)
    for table, passage_id, table_scale in zip(
        tables, passage_ids, table_scales(tables), strict=True
    ):
        stated = table.currency or ""
        currency = CURRENCIES.get(stated, stated) or issuers.currency(ticker)
        for _, _, row in table.rows:
            for cell in row:
                line = next(
                    (
                        ln
                        for ln, generic in table_lines
                        if _matches(ln, table, cell, generic=generic)
                    ),
                    None,
                )
                if line is None:
                    continue
                at_end = line.instant or (line.at_end and not cell.change)
                months, end = (3, cell.period_end) if at_end else _cell_period(cell, row)
                end = _week_end(end, dated, ends) if end else None
                kind = period_type(months, end, fye_month) if end else None
                if kind is None or end is None:
                    continue
                scale = (
                    line.scale
                    if line.scale is not None
                    else 1.0
                    if line.unit != "currency"
                    else _money_scale(cell, table_scale)
                )
                if scale is None:
                    continue  # a money figure whose scale the release does not state
                value = cell.value * scale
                if line.negate:
                    value = -abs(value)
                key = (line.metric, end, kind)
                section = normalize(cell.section)
                held = first.get(key)
                if held is not None and (
                    abs(held[0] - value) <= 1e-9 * max(1.0, abs(value)) or held[1] != section
                ):
                    continue  # the same figure again, or another section's row
                status = "admitted" if held is None else "candidate"
                first.setdefault(key, (value, section))
                rows.append(
                    {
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
                        "raw_label": f"{cell.section} > {cell.label}"
                        if cell.section
                        else cell.label,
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
                        "status": status,
                        "reason_code": None if held is None else "conflicting_row_in_document",
                    }
                )
    return rows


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
) -> list[dict[str, Any]]:
    """A release sentence that states this quarter's KPI (``"...an increase of 3% ..."``)."""
    _, prose_lines = lines_for(ticker)
    period_end = _week_end(period_end, _dated_ends(tables), ends)
    kind = period_type(3, period_end, fye_month)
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
                    "status": "admitted",
                    "reason_code": None,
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
        if key.startswith("fin:"):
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


def derive_quarters(store: KernelStore, issuer_id: int, fye_month: int) -> int:
    """Quarters the releases give only as year-to-date. The earlier span ends within a few days
    of the month end three months back (52/53-week years). A line stated only as an interim and a
    year (no nine months and no quarter in the second half) gives the half ``H2``: FY - 6M.
    Returns the number of rows written."""
    rows = store.release_facts(issuer_id, (EXTRACTOR, DERIVE_FORMULA))
    reported: dict[tuple[str, str], list[str]] = {}  # (metric, period type) -> ends on file
    for r in rows:
        if r["status"] == "admitted":
            held = reported.setdefault((str(r["metric_key"]), str(r["period_type"])), [])
            held.append(str(r["period_end"]))
    spans: dict[tuple[str, str, int], Any] = {}
    for row in rows:
        if row["status"] != "admitted" or row["kind"] != "reported" or row["unit"] == "percent":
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
        if (
            back is None
            and months == 12
            and not any(
                nearest_end(ends.get((metric, 3), []), quarter)
                for quarter in (end, months_back(end, 3))
            )
        ):
            step, formula, kind = 6, HALF_FORMULA, "H2"
            back = nearest_end(ends.get((metric, 6), []), months_back(end, step))
        if back is None or kind is None:
            continue
        held = reported.setdefault((metric, kind), [])
        if nearest_end(held, end) is not None:
            continue
        earlier = spans[(metric, back, months - step)]
        value = float(later["value"]) - float(earlier["value"])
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
                "raw_value_text": f"{later['raw_value_text']} - {earlier['raw_value_text']}",
                "kind": "derived",
                "formula_id": formula,
                "inputs_json": json.dumps(
                    [{"fact_id": int(later["id"])}, {"fact_id": int(earlier["id"])}], sort_keys=True
                ),
                "document_id": later["document_id"],
                "passage_id": later["passage_id"],
                "locator_json": later["locator_json"],
                "extractor": DERIVE_FORMULA,
                "extractor_version": EXTRACTOR_VERSION,
                "captured_at": max(str(later["captured_at"]), str(earlier["captured_at"])),
                "status": "admitted",
                "reason_code": None,
            }
        )
        held.append(end)
    if out:
        store.insert_rows("facts", out)
    return len(out)
