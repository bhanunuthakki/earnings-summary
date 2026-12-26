"""``dcf_book``: a workbook laid out first and written once, with the figure of each formula.

A ``Book`` holds five tabs of planned rows. A cell is a typed value, a ``dcf_cells.X`` formula or a
function that gives one when another cell first reads it, so rows can be planned in reading order
and still refer to rows below. ``Layout`` is the tape an engine writes its labelled lines through:
each goes to the cell planned for its case and year. ``save`` paints the house style and puts each
formula's figure in the file, so a reader that does not recalculate still shows the numbers.
"""

from __future__ import annotations

import datetime as dt
import io
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast
from xml.etree import ElementTree

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from kernel.dcf_cells import FAULT, MISSING, Tape, X, figure, now
from kernel.safe_xml import fromstring

TABS = ("How to Use", "Color Code", "Model", "Valuation", "Historicals")
ROW_HEIGHT, FIRST_ROW, HEAD_ROW = 20.0, 5, 4
BLACK, BLUE, GREEN, GREY, WHITE = "000000", "0000FF", "008000", "7F7F7F", "FFFFFF"
HEADER, PARTIAL, SECTION, SUBSECTION = "305496", "BF8F00", "1F3864", "D9E1F2"
FORECAST, INPUT, COMPARISON = "FFF2CC", "FFFF00", "E2EFDA"
EPOCH = dt.date(1899, 12, 30).toordinal()  # day 0 of a sheet date

_NEGATIVE = "{0};\\({0}\\);\\-"
FORMATS = {
    **{k: _NEGATIVE.format(v) for k, v in (("n", "#,##0"), ("d1", "#,##0.0"), ("d2", "#,##0.00"))},
    **{k: _NEGATIVE.format(v) for k, v in (("p0", "0%"), ("p", "0.0%"), ("p2", "0.00%"))},
    "usd": _NEGATIVE.format("\\$#,##0.00"),
    "d3": "0.000",
    "d6": "0.000000",
    "x": '0.00"x"',
    "x1": '0.0"x"',
    "year": "0",
    "date": "yyyy-mm-dd",
    "text": "General",
}


class Formula(str):
    """The text of a formula cell. Any other text is words, also when it starts with ``=``."""

    __slots__ = ()


@dataclass(frozen=True)
class Look:
    """How a cell differs from its row: ``owner`` marks an input the owner may change."""

    fmt: str = "n"
    owner: bool = False
    fill: str | None = None
    align: str | None = None
    color: str | None = None


@dataclass
class Row:
    number: int
    kind: str  # section, sub, line, total or text
    label: str
    note: Any
    section: str
    heading: str


@dataclass
class Tab:
    """One sheet: its header row and the rows planned so far."""

    name: str
    title: str
    heads: tuple[str, ...]  # from column A to the notes column
    widths: tuple[float, ...]
    cream: range = range(0)  # the forecast columns
    partial: tuple[int, ...] = ()  # header columns of a part-reported year
    rows: list[Row] = field(default_factory=list[Row])

    def add(self, kind: str, label: str, note: Any = None) -> int:
        above = self.rows[-1] if self.rows else None
        section = label if kind == "section" else above.section if above else ""
        heading = "" if kind == "section" else above.heading if above else ""
        heading = label if kind == "sub" else heading
        number = FIRST_ROW + len(self.rows)
        self.rows.append(Row(number, kind, label, note, section, heading))
        return number


Key = tuple[str, int, int]


class Book:
    """The planned cells of all tabs. ``ref`` gives a cell as an expression with its figure."""

    def __init__(self, tabs: Sequence[Tab]) -> None:
        self.tabs = {t.name: t for t in tabs}
        self.cells: dict[Key, Any] = {}
        self.looks: dict[Key, Look] = {}
        self.options: dict[Key, Sequence[str]] = {}  # the choices a cell offers
        self._open: list[Key] = []

    def set(self, tab: str, row: int, col: int, value: Any, look: Look | None = None) -> None:
        key = (tab, row, col)
        if key in self.cells and self.cells[key] is not None:
            raise ValueError(f"{address(*key)} is planned twice")
        self.cells[key] = value
        if look is not None:
            self.looks[key] = look

    def value(self, key: Key) -> Any:
        """What a planned cell holds, worked out the first time it is asked for."""
        if key not in self.cells:
            raise ValueError(f"{address(*key)} is empty")
        got = self.cells[key]
        if callable(got):
            if key in self._open:
                raise ValueError(f"{address(*key)} refers to itself")
            self._open.append(key)
            got = self.cells[key] = got()
            self._open.pop()
        return got

    def ref(self, tab: str, row: int, col: int, *, fixed: bool | str = False) -> X:
        """``fixed`` pins the row and column, or only the one it names."""
        held = now(self.value((tab, row, col)))
        if isinstance(held, dt.date):
            held = held.toordinal() - EPOCH
        return X(address(tab, row, col, fixed=fixed), v=held)

    def save(self) -> bytes:
        for key in list(self.cells):
            if isinstance(got := self.value(key), X) and got.v is FAULT:
                raise ValueError(f"{address(*key)} has no figure: ={got.f}")
        figures: dict[str, dict[str, Any]] = {}
        for tab, row, col in self.cells:
            if isinstance(got := self.value((tab, row, col)), X):
                figures.setdefault(tab, {})[a1(row, col)] = shown(got.v)
        return with_figures(_painted(self), figures)


def address(tab: str, row: int, col: int, *, fixed: bool | str = False) -> str:
    name = f"'{tab}'" if " " in tab else tab
    left, right = ("$" if fixed is True or fixed == side else "" for side in ("col", "row"))
    return f"{name}!{left}{get_column_letter(col)}{right}{row}"


def a1(row: int, col: int) -> str:
    return f"{get_column_letter(col)}{row}"


def local(formula: str, tab: str) -> str:
    """A formula as ``tab`` writes it: a link to its own cells needs no sheet name."""
    return formula.replace(f"{tab}!", "")


def shown(value: Any) -> Any:
    """What a cell shows for a figure: a missing one is ``n/a``, never a zero."""
    return MISSING if value is None else value


def formula(text: str, fn: Callable[..., Any], *args: Any) -> X:
    """A formula the operators cannot write (``{0}`` is the first argument), with its figure."""
    return X(text.format(*(a.f if isinstance(a, X) else a for a in args)), v=figure(fn, *args))


def span(first: X, last: X, values: Sequence[Any]) -> X:
    """A range of one row on one sheet as an argument for ``formula``."""
    return X(f"{first.f}:{last.f.rpartition('!')[2]}", v=[now(v) for v in values])


class Layout(Tape):
    """The tape of a planned workbook: a labelled line goes to its slot, a long expression stays
    in the formula that needs it, and a line planned without a case is written once."""

    def __init__(
        self,
        book: Book,
        slots: Mapping[tuple[str, str, int | None], Key],
        cases: Mapping[str, str],
    ) -> None:
        self.book, self.slots, self.cases, self.filled = book, slots, cases, set[Key]()

    def line(self, label: str, col: int | None, v: Any) -> Any:
        if self.sheet is None:
            return v
        case = self.cases.get(self.sheet, self.sheet)
        at = self.slots.get((case, label, col)) or self.slots.get(("", label, col))
        if at is None:
            raise RuntimeError(f"no cell is planned for {label} {col or ''} of {self.sheet}")
        if not isinstance(v, X):  # an input the run does not have: a constant, not a forecast
            return v
        fixed = col is None
        if v.f.replace("$", "") != address(*at):
            if at in self.filled:
                if cast(X, self.book.cells[at]).f != v.f:
                    raise RuntimeError(f"{label} is written twice on {self.sheet}")
            else:
                self.book.set(*at, v)
                self.filled.add(at)
        return self.book.ref(*at, fixed=fixed)


# --- the house style -------------------------------------------------------------------------

_TOP = Border(top=Side(style="thin", color=BLACK))


def _paint(cell: Any, color: str, fill: str | None, **style: Any) -> None:
    cell.font = Font(
        name="Arial",
        size=style.get("size", 10),
        color=color,
        bold=style.get("bold", False),
        italic=style.get("italic", False),
    )
    cell.alignment = Alignment(
        horizontal=style.get("align", "left"),
        vertical="center",
        wrap_text=False,
        indent=style.get("indent", 0),
    )
    if fill:
        cell.fill = PatternFill("solid", fgColor=fill)
    if style.get("top"):
        cell.border = _TOP
    if fmt := style.get("fmt"):
        cell.number_format = FORMATS[fmt]


def color_of(text: Any) -> str:
    """The font colour a cell's content calls for."""
    if text is None or text == MISSING:
        return GREY
    if isinstance(text, Formula):
        return GREEN if "!" in text else BLACK
    return BLACK if isinstance(text, str) else BLUE


def _painted(book: Book) -> Any:
    out = Workbook()
    out.remove(cast(Any, out.active))
    base = Font(name="Arial", size=10, color=BLACK)
    fonts = cast(Any, out)._fonts
    fonts.clear()
    fonts.add(base)
    cast(Any, out)._named_styles["Normal"].font = base
    for tab in book.tabs.values():
        ws = out.create_sheet(tab.name)
        _frame(ws, book, tab)
        for row in tab.rows:
            _row(ws, book, tab, row)
    for (name, row, col), offered in book.options.items():
        choices(out[name], a1(row, col), offered)
    calc: Any = out.calculation
    calc.fullCalcOnLoad, calc.iterate = True, False
    out.properties.title = out.properties.creator = "Equity research"
    out.active = 0
    return out


def _frame(ws: Any, book: Book, tab: Tab) -> None:
    last = len(tab.heads)
    for col, width in enumerate(tab.widths, 1):
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = None
    ws.sheet_view.showGridLines, ws.sheet_view.zoomScale = False, 90
    ws.sheet_format.defaultRowHeight, ws.sheet_format.customHeight = ROW_HEIGHT, True
    ws.page_setup.orientation, ws.page_setup.fitToHeight = "landscape", 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    for number in range(1, FIRST_ROW + len(tab.rows)):
        ws.row_dimensions[number].height = ROW_HEIGHT
    for tab_name, row, col in [k for k in book.cells if k[1] < HEAD_ROW]:
        if tab_name == tab.name:  # the subtitle and the scenario in use
            text, _ = _write(ws, book, (tab_name, row, col))
            style = {"italic": True, "size": 9} if row == 2 else {"bold": True}
            _paint(ws.cell(row, col), GREY if row == 2 else color_of(text), None, **style)
    _enter(ws.cell(1, 1), tab.title)
    _paint(ws.cell(1, 1), BLACK, None, size=14, bold=True)
    for col, head in enumerate(tab.heads, 1):
        cell = ws.cell(HEAD_ROW, col, head or None)
        ends = col in (1, last)
        _paint(
            cell,
            WHITE,
            PARTIAL if col in tab.partial else HEADER,
            bold=True,
            align="left" if ends else "center",
            indent=1 if col == last and last > 2 else 0,
        )


def _enter(cell: Any, content: Any) -> None:
    """Give a cell its content. openpyxl takes all text that starts with ``=`` for a formula."""
    cell.value = content
    if isinstance(content, str):
        cell.data_type = "f" if isinstance(content, Formula) else "s"


def _write(ws: Any, book: Book, key: Key) -> tuple[Any, Look]:
    """Put a planned cell in the sheet; the content as typed and its look."""
    tab, row, col = key
    got = book.value(key)
    text = Formula(f"={local(got.f, tab)}") if isinstance(got, X) else shown(got)
    _enter(ws.cell(row, col), text)
    return text, book.looks.get(key, Look())


def _row(ws: Any, book: Book, tab: Tab, row: Row) -> None:
    last, number = len(tab.heads), row.number
    label = ws.cell(number, 1)
    _enter(label, row.label or None)
    if row.kind in ("section", "sub"):
        fill, color = (SECTION, WHITE) if row.kind == "section" else (SUBSECTION, BLACK)
        for col in range(1, last + 1):
            _paint(ws.cell(number, col), color, fill, bold=True, size=11 if color == WHITE else 10)
    else:
        look = book.looks.get((tab.name, number, 1), Look())
        total = row.kind == "total"
        _paint(label, look.color or BLACK, look.fill, bold=total, top=total)
    held = {c for (t, r, c) in book.cells if t == tab.name and r == number}
    end = max(held, default=1)
    noted = last > 2  # a tab of two columns has no notes: its second one is content
    for col in range(2, last if noted else last + 1):
        cell, total = ws.cell(number, col), row.kind == "total" and col <= end
        cream = FORECAST if col in tab.cream else None
        if col not in held:
            if row.kind not in ("section", "sub"):
                _paint(cell, BLACK, cream, top=total)
            continue
        text, look = _write(ws, book, (tab.name, number, col))
        if row.kind in ("section", "sub"):  # a column heading
            color = GREEN if color_of(text) == GREEN else BLACK
            _paint(cell, color, SUBSECTION, bold=True, align="center")
            continue
        words = isinstance(text, str) and not isinstance(text, Formula) and text != MISSING
        color = look.color or (BLUE if look.owner else color_of(text))
        _paint(
            cell,
            color,
            INPUT if look.owner else look.fill or cream,
            bold=row.kind == "total",
            align=look.align or ("left" if words and not noted else "right"),
            top=total,
            fmt=look.fmt,
        )
    note = ws.cell(number, last)
    if row.kind not in ("section", "sub") and noted:
        if row.note is not None:
            book.cells.setdefault((tab.name, number, last), row.note)
            text, _ = _write(ws, book, (tab.name, number, last))
            _paint(
                note,
                color_of(text) if isinstance(text, Formula) else GREY,
                None,
                italic=True,
                size=9,
                indent=1,
            )
        else:
            _paint(note, GREY, None, italic=True, size=9, indent=1)


def choices(ws: Any, cell: str, options: Iterable[str]) -> None:
    rule = DataValidation(type="list", formula1=f'"{",".join(options)}"', allow_blank=False)
    rule.add(cell)
    ws.add_data_validation(rule)


# --- the figures of the formulas -------------------------------------------------------------

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_CELL = re.compile(r"([A-Z]+)(\d+)")


def with_figures(out: Any, figures: Mapping[str, Mapping[str, Any]]) -> bytes:
    """The saved file with each formula's figure beside it (openpyxl writes one or the other)."""
    raw, done = io.BytesIO(), io.BytesIO()
    out.save(raw)
    files = {f"xl/worksheets/sheet{n}.xml": t for n, t in enumerate(out.sheetnames, 1)}
    ElementTree.register_namespace("", _MAIN)
    with zipfile.ZipFile(raw) as old, zipfile.ZipFile(done, "w", zipfile.ZIP_DEFLATED) as new:
        for item in old.infolist():
            body = old.read(item)
            if item.filename in files:
                body = _filled(body, figures.get(files[item.filename], {}))
            new.writestr(item, body)
    return done.getvalue()


def _filled(body: bytes, figures: Mapping[str, Any]) -> bytes:
    root = fromstring(body)
    for cell in root.iter(f"{{{_MAIN}}}c"):
        if cell.find(f"{{{_MAIN}}}f") is None:
            continue
        if (value := figures.get(cell.attrib["r"])) is None:  # a formula without a figure
            continue
        held = cell.find(f"{{{_MAIN}}}v")
        if held is None:
            held = ElementTree.SubElement(cell, f"{{{_MAIN}}}v")
        if isinstance(value, bool):
            cell.set("t", "b")
            held.text = str(int(value))
        elif isinstance(value, str):
            cell.set("t", "str")
            held.text = value
        else:
            cell.attrib.pop("t", None)
            held.text = repr(float(value))
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
