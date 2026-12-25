"""``dcf_import``: the owner's edits in a five-tab DCF workbook, as inputs of a run.

The workbook names the run it shows. Each input is found by its section, heading, label, case and
year, so an inserted row moves nothing, and compared with that run. Anything that would make a
guess necessary stops the import and names the cell: a label that is gone or is there twice, an
empty cell, words for a number, a formula without a figure, a number out of its range, a figure
typed over a result, and three values that are not what the kernel gives for the inputs read.
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from kernel import dcf, dcf_drivers, dcf_readiness, dcf_workbook
from kernel.dcf_book import HEAD_ROW, MISSING, a1
from kernel.dcf_reading import Line, Reading, day_number, is_formula, is_number, run_of, shown
from kernel.store import KernelStore

SAME = 1e-9  # of a figure: what a trip through another program can change
CLOSE = 1e-6  # of a value per share: the kernel's own and the Sheet's
_ROOM = {"p": (-1.0, 5.0), "p0": (-1.0, 5.0), "p2": (-1.0, 5.0)}  # of a percentage
_EDITED = ("Model", "Valuation")
_TESTED = 8  # the last section of Valuation that only the model's own formulas fill


@dataclass
class Edits:
    """What the owner changed in the workbook of ``run``: the new values, the inputs an earlier
    import of the same workbook set and this one gives back, and why."""

    run: sqlite3.Row
    digest: str
    values: dict[str, Any] = field(default_factory=dict[str, Any])
    back: dict[str, Any] = field(default_factory=dict[str, Any])  # None: the run stated none
    reasons: dict[str, str] = field(default_factory=dict[str, str])
    formulas: dict[str, str] = field(default_factory=dict[str, str])
    cells: dict[str, str] = field(default_factory=dict[str, str])


@dataclass
class _Sheet:
    ticker: str
    engine: str
    inputs: dict[str, Any]  # of the run the workbook shows
    read: Reading
    first: Reading  # the workbook as the kernel makes it from that run
    entries: list[dict[str, Any]]

    def stop(self, words: str) -> dcf.DcfError:
        return dcf.DcfError(f"{self.ticker}: {words}. Nothing was saved")


def edits(
    store: KernelStore,
    ticker: str,
    path: Path,
    *,
    reason: str | None = None,
    cell_map: Mapping[str, Any] | None = None,
    pushed: str | None = None,
) -> Edits:
    """Read a workbook. ``cell_map`` is the one stored at the push, else the workbook is built
    again from its run; ``pushed`` is the run the Sheet was last filled from."""
    body = path.read_bytes()
    read = Reading(body)
    run = run_of(store, ticker, read)
    detail = dcf.detail_of(run)
    engine = str(detail["engine"])
    if not dcf_workbook.has_model(engine):
        raise dcf.DcfError(f"{ticker}: run {run['id']} has no model to read a workbook into")
    built = dcf_workbook.build(run, store)
    known = cell_map or built.cell_map
    entries = cast(list[dict[str, Any]], known["entries"])
    sheet = _Sheet(ticker, engine, detail["inputs"], read, Reading(built.content), entries)
    if pushed is not None and pushed != f"[s:{run['id']}]":
        raise sheet.stop(f"the Sheet shows run {run['id']}, but the last push was run {pushed}")
    _layout(sheet, known)
    out = Edits(run, hashlib.sha256(body).hexdigest())
    rows = {n: _row(sheet, e) for n, e in enumerate(entries)}
    values = _values(sheet, rows, out)
    _weights(sheet, values)
    _results(sheet, entries)
    _headline(sheet, values, cast(dict[str, Any], known["results"]))
    _reasons(store, sheet, rows, cast(dict[str, str], known.get("notes") or {}), reason, out)
    return out


# --- the layout ------------------------------------------------------------------------------


def _layout(sheet: _Sheet, known: Mapping[str, Any]) -> None:
    found = sheet.read.find("How to Use", "", "", "Layout version")
    stated = sheet.read.figure(found[0], 2) if len(found) == 1 else None
    if stated != dcf_workbook.LAYOUT_VERSION or known["layout_version"] != stated:
        words = f"the workbook has layout {stated} and the kernel reads layout"
        raise sheet.stop(f"{words} {dcf_workbook.LAYOUT_VERSION}; push it again")
    for tab in _EDITED:
        if tab not in sheet.read.book.sheetnames:
            raise sheet.stop(f"the tab {tab} is missing")
        heads = [_heads(r, tab, HEAD_ROW) for r in (sheet.first, sheet.read)]
        if heads[0] != heads[1]:
            raise sheet.stop(f"the column headings of {tab} moved or changed (row {HEAD_ROW})")
    used = {_place(e)[:3] for e in sheet.entries}
    for x in sheet.first.lines:
        heads = _heads(sheet.first, x.tab, x.number)
        if x.kind != "sub" or not heads or (x.tab, x.section, x.heading) not in used:
            continue
        same = [
            y
            for y in sheet.read.lines
            if (y.tab, y.kind, y.section, y.heading) == (x.tab, "sub", x.section, x.heading)
        ]
        if len(same) != 1 or _heads(sheet.read, x.tab, same[0].number) != heads:
            raise sheet.stop(f"the headings beside {x.heading!r} on {x.tab} moved or changed")


def _heads(read: Reading, tab: str, row: int) -> dict[int, Any]:
    return {c: v for (t, r, c), v in read.figures.items() if (t, r) == (tab, row) and c > 1}


def _read_back(x: Line) -> bool:
    """Whether the row is in a part of the workbook that comes back."""
    number = re.match(r"(\d+)\.", x.section)
    return x.tab == "Model" or (
        x.tab == "Valuation" and number is not None and int(number[1]) <= _TESTED
    )


def _row(sheet: _Sheet, entry: Mapping[str, Any]) -> int:
    where = [str(entry[k]) for k in ("tab", "section", "heading", "label")]
    found = sheet.read.find(where[0], where[1], where[2], where[3])
    if len(found) == 1:
        return found[0].number
    place = f"{where[0]}, {where[2] or where[1]}"
    state = "missing" if not found else f"there {len(found)} times"
    raise sheet.stop(f"the row {where[3]!r} ({place}) is {state}; a label must stay as it is")


# --- the cells -------------------------------------------------------------------------------


def _values(sheet: _Sheet, rows: Mapping[int, int], out: Edits) -> dict[str, Any]:
    """Every input as the workbook has it now; ``out`` takes the ones that changed."""
    now: dict[str, Any] = dict(sheet.inputs)
    linked: list[tuple[int, dict[str, Any]]] = []
    for n, e in enumerate(sheet.entries):
        if e["linked"]:
            linked.append((n, e))
            continue
        got = _cell(sheet, e, rows[n])
        if got is None or _same(got, e["value"]):  # an unchanged default is not a statement
            continue
        _bounds(sheet, e, got, rows[n])
        now[str(e["key"])] = got
        _changed(sheet, out, e, got, rows[n])
    for n, e in linked:
        cell = (str(e["tab"]), rows[n], int(e["col"]))
        got, meant = _cell(sheet, e, rows[n]), _link(sheet, e, now)
        if meant is not None and _same(got, meant):
            continue
        if got is None:
            raise sheet.stop(f"{shown(cell)} ({_name(e)}) must be a number")
        _bounds(sheet, e, got, rows[n])
        now[str(e["key"])] = got
        _changed(sheet, out, e, got, rows[n])
    return now


def _changed(sheet: _Sheet, out: Edits, e: Mapping[str, Any], got: Any, row: int) -> None:
    key, cell = str(e["key"]), (str(e["tab"]), row, int(e["col"]))
    if key in dcf.STRUCTURAL:
        words = f"{shown(cell)} ({_name(e)}) sets the rows of the workbook"
        raise sheet.stop(f"{words}; change it with kernel dcf edit and export again")
    out.values[key], out.cells[key] = got, shown(cell)
    if is_formula(typed := sheet.read.typed.get(cell)):
        out.formulas[key] = str(typed)


def _name(e: Mapping[str, Any]) -> str:
    """An input cell in words: the label, or the lever it is under, with its case and year."""
    label, case, year = str(e["label"]), e["case"], e["year"]
    lever = f"{e['heading']}, {label}" if case and label.lower() == case else label
    lever = f"{lever}, {case}" if case and label.lower() != case else lever
    return f"{lever}, year {year}" if year else lever


def _cell(sheet: _Sheet, e: Mapping[str, Any], row: int) -> Any:
    """The figure of an input cell; None where the run and the cell both state none."""
    cell = (str(e["tab"]), row, int(e["col"]))
    where = f"{shown(cell)} ({_name(e)})"
    typed, got = sheet.read.typed.get(cell), sheet.read.figures.get(cell)
    if typed is None:
        raise sheet.stop(f"{where} is empty; an input needs a number")
    if is_formula(typed) and got is None:
        raise sheet.stop(f"{where} has a formula without a figure; type the number")
    if got == MISSING:
        if e["default"] and e["value"] is None:
            return None
        raise sheet.stop(f"{where} says {MISSING}; an input needs a number")
    if e["kind"] == "text":
        if not isinstance(got, str):
            raise sheet.stop(f"{where} is {got!r} and must be a word")
        return got.strip()
    if e["kind"] == "date":
        if (day := day_number(got)) is None:
            raise sheet.stop(f"{where} is {got!r} and must be a date")
        return day
    if not is_number(got) or not math.isfinite(got):
        raise sheet.stop(f"{where} is {got!r} and must be a number")
    return float(got)


def _same(a: Any, b: Any) -> bool:
    if is_number(a) and is_number(b):
        return abs(a - b) <= SAME * max(1.0, abs(a), abs(b))
    return a == b


def _link(sheet: _Sheet, e: Mapping[str, Any], now: Mapping[str, Any]) -> float | None:
    """What a cell shows as long as nobody types over it: the straight line between the anchor
    years, or the first of the years that share one value."""
    key = str(e["key"])
    if found := dcf_drivers.lever_year(sheet.engine, key):
        case, lever, year = found
        low = max(y for y in lever.anchors if y < year)
        high = min(y for y in lever.anchors if y > year)
        a, b = (float(now[f"{case}:{lever.key}:y{y}"]) for y in (low, high))
        return a + (b - a) * (year - low) / (high - low)
    whole = key.rpartition(":")[0]
    if (stated := now.get(whole)) is not None:
        return float(stated)
    default = next((x["value"] for x in sheet.entries if x["key"] == whole), None)
    return None if default is None else float(default)


def _bounds(sheet: _Sheet, e: Mapping[str, Any], got: Any, row: int) -> None:
    if e["kind"] != "number":
        return
    where = f"{shown((str(e['tab']), row, int(e['col'])))} ({_name(e)})"
    lever = dcf_drivers.lever_of(sheet.engine, str(e["key"]))
    low, high = (lever.low, lever.high) if lever else _ROOM.get(str(e["fmt"]), (-1e12, 1e12))
    if not low <= got <= high:
        raise sheet.stop(f"{where} is {got:g} and must be from {low:g} to {high:g}")


def _weights(sheet: _Sheet, values: Mapping[str, Any]) -> None:
    held = [float(values.get(f"weight:{c}", dcf.WEIGHTS[c])) for c in dcf_drivers.CASES]
    if min(held) < 0 or sum(held) <= 0:
        raise sheet.stop("the probability weights must not be negative and one must be above 0")


# --- the results -----------------------------------------------------------------------------


def _results(sheet: _Sheet, entries: list[dict[str, Any]]) -> None:
    """A number typed over a formula of the model is lost at the next push, so it stops here."""
    inputs = {tuple(str(e[k]) for k in ("tab", "section", "heading", "label")) for e in entries}
    held = {(*_place(e), int(e["col"])) for e in entries}
    for x in sheet.read.lines:
        if x.kind != "line" or not x.label or not _read_back(x):
            continue
        place = (x.tab, x.section, x.heading, x.label)
        was, now = sheet.first.find(*place), sheet.read.find(*place)
        if len(was) != len(now):
            if place in inputs or not was:
                continue
            raise sheet.stop(f"the row {x.label!r} of {x.tab} is there {len(now)} times")
        at = was[now.index(x)].number
        for col in range(2, 17):
            if (*place, col) in held or not is_formula(sheet.first.typed.get((x.tab, at, col))):
                continue
            typed = sheet.read.typed.get((x.tab, x.number, col))
            if not is_formula(typed) and typed != MISSING:
                cell = f"{x.tab}!{a1(x.number, col)}"
                raise sheet.stop(f"{cell} ({x.label}) is a result; change an input cell instead")


def _place(e: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return str(e["tab"]), str(e["section"]), str(e["heading"]), str(e["label"])


def _headline(sheet: _Sheet, values: Mapping[str, Any], known: Mapping[str, Any]) -> None:
    """The three values of the Sheet are the kernel's own for the inputs read, or a formula was
    changed or not worked out again."""
    where = (str(known["tab"]), str(known["section"]), str(known["heading"]), str(known["label"]))
    found = sheet.read.find(*where)
    if len(found) != 1:
        raise sheet.stop(f"the row {known['label']!r} of {known['tab']} is missing or there twice")
    try:
        want = dcf.case_values(sheet.engine, values)
    except ValueError as error:
        raise sheet.stop(str(error)) from error
    for case, cell in cast(dict[str, str], known["cells"]).items():
        col = ord(cell[0]) - ord("A") + 1
        got, mine = sheet.read.figures.get((where[0], found[0].number, col)), want[case]
        if mine is None:
            raise sheet.stop(f"the model gives no {case} value for these inputs")
        if not is_number(got) or abs(got - mine) > CLOSE * max(1.0, abs(got), abs(mine)):
            words = f"the {case} value of the Sheet is {got}, but the kernel gives {mine:.4f} for"
            raise sheet.stop(f"{words} its inputs, so a formula was changed or is out of date")


# --- the reasons -----------------------------------------------------------------------------


def _reasons(
    store: KernelStore,
    sheet: _Sheet,
    rows: Mapping[int, int],
    notes: Mapping[str, str],
    reason: str | None,
    out: Edits,
) -> None:
    """Why each number changed: the row's note where the owner changed it, else ``reason``, else
    the reason the owner gave for that input before. Without one the import stops."""
    latest = dcf.latest(store, sheet.ticker)
    source = cast(dict[str, Any], dcf.detail_of(latest).get("source") or {}) if latest else {}
    before = cast(list[dict[str, Any]], source.get("overrides") or [])
    said = {str(x["key"]): x.get("reason") for x in before}
    made = (dcf.SHEET_OWNER, f"[s:{out.run['id']}]")
    mine = {str(x["key"]): x["to"] for x in before if (x["actor"], x["from_run"]) == made}
    latest_inputs = cast(dict[str, Any], dcf.detail_of(latest)["inputs"]) if latest else {}
    for key, value in mine.items():  # an earlier import of this workbook set these
        if key not in out.values and _same(latest_inputs.get(key), value):
            out.back[key] = sheet.inputs.get(key)
        elif key in out.values and _same(out.values[key], value):  # known: a later edit stays
            del out.values[key]
    silent: list[str] = []
    for n, e in enumerate(sheet.entries):
        key = str(e["key"])
        if key not in out.values or key in out.reasons:
            continue
        was = _flat(notes.get(f"{e['tab']}!{e['row']}"))
        now = _flat(sheet.read.note(Line(str(e["tab"]), rows[n], "line", "", "", "")))
        told = now.removeprefix(was).strip(" .;:") if now != was else ""
        if words := told or _flat(reason) or _flat(said.get(key)):
            out.reasons[key] = words
        else:
            silent.append(out.cells[key])
    if silent:
        cells = ", ".join(silent[:4]) + (f" and {len(silent) - 4} more" if silent[4:] else "")
        raise sheet.stop(
            f"no reason for {cells}: write it in the notes cell of the row, or give --reason"
        )


def shows(path: Path, row: sqlite3.Row) -> bool:
    """Whether the three values of a workbook are those of ``row``."""
    read, held = Reading(path), dcf_readiness.cases(row)
    found = [x for x in read.lines if (x.tab, x.label) == ("Valuation", dcf_workbook.RESULT_LABEL)]
    got = [read.figure(found[0], c) for c in (2, 3, 4)] if found else []
    return bool(got) and all(
        is_number(a) and b is not None and abs(a - b) <= CLOSE * max(1.0, abs(b))
        for a, b in zip(got, (held[c] for c in dcf_drivers.CASES), strict=True)
    )


def _flat(text: Any) -> str:
    return " ".join(str(text or "").split())
