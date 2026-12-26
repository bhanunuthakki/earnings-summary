"""Helpers of the workbook tests: a stored run, invented evidence around it, and a recalculation."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from kernel import dcf, dcf_workbook, gdrive
from kernel.dcf_book import a1, with_figures
from kernel.dcf_reading import Reading, is_formula
from kernel.store import KernelStore

ON = "2026-11-20"
_YEARS = ("2023-12-31", "2024-12-31", "2025-12-31")
_QUARTERS = (
    ("2025-03-31", "Q1", 0.24),
    ("2025-06-30", "Q2", 0.25),
    ("2025-09-30", "Q3", 0.25),
    ("2026-03-31", "Q1", 0.27),
    ("2026-06-30", "Q2", 0.28),
    ("2026-09-30", "Q3", 0.29),
)
_FLOWS = {  # of the year 2025, in millions
    "revenue": 950.0,
    "gross_profit": 740.0,
    "operating_income": 90.0,
    "stock_based_compensation": 130.0,
    "amortization_of_intangible_assets": 20.0,
    "net_cash_from_operating": 300.0,
    "capital_expenditure": -50.0,
}
_BALANCES = {"cash_and_equivalents": 350.0, "short_term_investments": 150.0}
CONSENSUS = {"revenue": (1_050.0, 1_250.0, 1_450.0), "eps": (2.0, 2.4, 2.9)}  # 2026 to 2028


def year_to_date() -> dict[str, float]:
    """The inputs of a run for the reported part of 2026: the sums of the filed quarters."""
    part = sum(share for end, _, share in _QUARTERS if end.startswith("2026"))
    names = {
        "operating_cash_flow": "net_cash_from_operating",
        "capex": "capital_expenditure",
        "sbc": "stock_based_compensation",
    }
    return {f"ytd:{k}_m": round(abs(_FLOWS[name]) * part, 6) for k, name in names.items()}


def store_for(path: Path, *tickers: str) -> KernelStore:
    store = KernelStore.create(path / "k.db")
    rows = [
        {"id": n, "ticker": t, "list_type": "portfolio", "name": f"{t.title()} Example"}
        for n, t in enumerate(tickers, 1)
    ]
    store.insert_rows("issuers", rows)
    store.commit()
    return store


def saved(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: dict[str, Any],
    *,
    on: str = ON,
    source: dict[str, Any] | None = None,
) -> sqlite3.Row:
    held = {"kind": "test", **(source or {})}
    row = dcf.save(store, ticker, engine, dict(inputs), on=on, source=held, price_cite=None)
    store.commit()
    return row


def evidence(
    store: KernelStore,
    ticker: str,
    on: str = ON,
    *,
    price: float = 30.0,
    treasury: float = 4.0,
    consensus: Mapping[str, Sequence[float]] = CONSENSUS,
) -> None:
    """Three reported years with their quarters, a consensus, peer multiples, a Treasury yield, a
    price and one full-year guide; every figure is invented."""
    issuer = store.issuer_id(ticker)
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 900, "issuer_id": issuer, "kind": "sec_annual_report", "source": "sec_edgar"}],
    )
    held: list[tuple[str, str, str, float]] = []
    for name, value in _FLOWS.items():
        held += [(name, end, "FY", value * 0.8 ** (2 - n)) for n, end in enumerate(_YEARS)]
        held += [(name, end, kind, value * part) for end, kind, part in _QUARTERS]
    for name, value in _BALANCES.items():
        held += [(name, _YEARS[-1], "FY", value), (name, "2026-09-30", "Q3", value)]
    store.ensure_metrics(
        [
            {"key": f"fin:{k}", "family": "financial", "label": k.replace("_", " ")}
            for k in (*_FLOWS, *_BALANCES)
        ]
        + [{"key": "claim:revenue", "family": "kpi", "label": "guidance"}]
    )
    shared = {"issuer_id": issuer, "document_id": 900, "status": "admitted"}
    bounds = {"comparator": "range", "low": 1.0e9, "high": 1.1e9, "formula": None, "span": "year"}
    store.insert_rows(
        "facts",
        [
            {
                **shared,
                "metric_key": f"fin:{name}",
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": value * 1e6,
                "unit": "USD",
                "raw_value_text": str(value),
                "kind": "reported",
                "extractor": "kernel.extract.test",
            }
            for name, end, kind, value in held
        ],
    )
    store.insert_rows(
        "facts",
        [
            {
                **shared,
                "metric_key": "claim:revenue",
                "period_end": "2026-12-31",
                "dims_json": json.dumps({"made": "2026-10-28", "span": "year"}),
                "value": 1.0e9,
                "text_value": json.dumps(bounds, sort_keys=True),
                "unit": "USD",
                "excerpt": "We expect revenue of $1.0 to $1.1 billion.",
                "speaker": "CFO",
                "kind": "management_claim",
            }
        ],
    )

    def dated(key: str, value: float, day: str, kind: str, unit: str, **more: Any) -> Any:
        return {
            "series_key": key,
            "ticker": key.split(":")[1],
            "kind": kind,
            "observed_on": day,
            "value": value,
            "unit": unit,
            "currency": "USD",
            "publisher": "test",
            "detail_json": json.dumps(more) if more else None,
            "captured_at": f"{day}T00:00:00+00:00",
            "supersedes_id": None,
        }

    rows = [
        dated("macro:us_10y", treasury, on, "price", "pct") | {"ticker": "MACRO"},
        dated(f"price:{ticker}", price, on, "price", "USD"),
        dated(f"valuation:{ticker}:peer_forward_pe_median", 24.0, on, "valuation", "x"),
    ]
    for n, (millions, eps) in enumerate(zip(consensus["revenue"], consensus["eps"], strict=True)):
        revenue = millions * 1e6
        trend = {"trend": {"90": revenue * 0.98}}
        end = f"{2026 + n}-12-31"
        rows.append(
            dated(f"consensus:{ticker}:revenue:{end}", revenue, on, "consensus", "USD", **trend)
        )
        rows.append(dated(f"consensus:{ticker}:eps:{end}", eps, on, "consensus", "per_share"))
    for n in range(9):
        day = f"2026-{n + 3:02d}-10"
        rows.append(dated(f"valuation:{ticker}:forward_pe", 20.0 + n, day, "valuation", "x"))
    for name, multiple in (("CRM", 18.0), ("SAP", 24.0), ("WDAY", 21.0), ("MNDY", 60.0)):
        rows.append(dated(f"valuation:{name}:forward_pe", multiple, on, "valuation", "x"))
    store.add_series(rows)
    store.commit()


class Recalculated:
    """A workbook in the ``formulas`` engine (a development-only package)."""

    def __init__(self, path: Path) -> None:
        import formulas

        self.name = path.name
        self.model: Any = formulas.ExcelModel().loads(str(path)).finish()

    def _ref(self, tab: str, cell: str) -> str:
        return f"'[{self.name}]{tab.upper()}'!{cell}"

    def solve(self, edits: dict[tuple[str, str], Any] | None = None) -> Any:
        """The values of every cell after typing ``edits``."""
        inputs = {self._ref(*k): v for k, v in (edits or {}).items()}
        return self.model.calculate(inputs=inputs)

    def cell(self, solution: Any, tab: str, cell: str) -> Any:
        got = solution.get(self._ref(tab, cell))
        return None if got is None else got.value[0, 0]


Place = tuple[str, str]  # tab and cell


def changed(
    content: bytes,
    typed: Mapping[Place, Any] | None = None,
    *,
    figures: Mapping[Place, Any] | None = None,
    work: Callable[[Any], None] | None = None,
) -> bytes:
    """The workbook after someone types ``typed`` (and does ``work``) to it. Each formula keeps the
    figure it had, unless ``figures`` gives another; None leaves a formula without one."""
    read = Reading(content)
    held = {(t, a1(r, c)): v for (t, r, c), v in read.figures.items()}
    for (tab, cell), value in (typed or {}).items():
        read.book[tab][cell] = value
        if read.book[tab][cell].data_type == "f":
            held[tab, cell] = 0.0
    held |= dict(figures or {})
    if work is not None:
        work(read.book)
    by_tab: dict[str, dict[str, Any]] = {}
    for (tab, cell), value in held.items():
        by_tab.setdefault(tab, {})[cell] = value
    return with_figures(read.book, by_tab)


def cells_of(built: dcf_workbook.Built, key: str) -> tuple[str, str]:
    """The tab and cell of an input of the run."""
    (found,) = [e for e in built.cell_map["entries"] if e["key"] == key]
    return found["tab"], found["cell"]


def differences(path: Path) -> list[str]:
    """Each formula whose saved figure is not what the engine works out."""
    typed, held = load_workbook(path), load_workbook(path, data_only=True)
    sheet = Recalculated(path)
    solution = sheet.solve()
    out: list[str] = []
    for ws in typed.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if c.data_type != "f":
                    continue
                want: Any = held[ws.title][c.coordinate].value
                got = sheet.cell(solution, ws.title, c.coordinate)
                if hasattr(want, "year"):
                    continue
                number = isinstance(want, (int, float)) and not isinstance(got, str)
                close = number and abs(float(got) - want) <= 1e-9 * max(1.0, abs(want))
                if not close and str(got) != str(want):
                    out.append(f"{ws.title}!{c.coordinate} {want!r} {got!r} {c.value}")
    return out


def edited(
    row: sqlite3.Row,
    store: KernelStore,
    content: bytes,
    values: Mapping[str, Any],
    notes: Mapping[str, str] | None = None,
    *,
    day: str,
) -> bytes:
    """The workbook of ``row`` after the owner types ``values`` (by input) and ``notes`` beside
    them, with every formula worked out again: the figures are those of the same workbook built
    for the new inputs, whose rows are in the same places."""
    built = dcf_workbook.build(row, store, day)
    detail = json.loads(row["detail_json"])
    inputs = {**detail["inputs"], **values}
    detail |= {"inputs": inputs, **dcf.run(detail["engine"], inputs)}
    after: Any = {**dict(row), "detail_json": json.dumps(detail, default=float)}
    figures = Reading(dcf_workbook.build(after, store, day).content).figures
    first = Reading(content)
    cells = {e["key"]: e for e in built.cell_map["entries"]}
    typed: dict[Place, Any] = {(cells[k]["tab"], cells[k]["cell"]): v for k, v in values.items()}
    for key, words in (notes or {}).items():
        tab, number = cells[key]["tab"], cells[key]["row"]
        typed[tab, a1(number, max(c for t, r, c in first.typed if (t, r) == (tab, 4)))] = words
    held = {
        (t, a1(r, c)): figures.get((t, r, c))
        for (t, r, c), v in first.typed.items()
        if is_formula(v)
    }
    return changed(content, typed, figures={k: v for k, v in held.items() if k not in typed})


def edited_file(
    row: sqlite3.Row, store: KernelStore, path: Path, values: Mapping[str, Any], *, day: str = ON
) -> Path:
    """Export ``row`` to ``path``, as the kernel does, and type ``values`` with a reason beside
    each."""
    dcf.export_sheet(row, path, store)
    notes = dict.fromkeys(values, "Typed by the owner")
    path.write_bytes(edited(row, store, path.read_bytes(), values, notes, day=day))
    return path


def with_a_row(content: bytes, tab: str, at: int) -> bytes:
    """The workbook after the owner inserts a blank row before row ``at``."""
    read = Reading(content)
    read.book[tab].insert_rows(at)
    by_tab: dict[str, dict[str, Any]] = {}
    for (t, r, c), v in read.figures.items():
        by_tab.setdefault(t, {})[a1(r + (t == tab and r >= at), c)] = v
    return with_figures(read.book, by_tab)


class _Request:
    def __init__(self, result: object) -> None:
        self.result = result

    def execute(self) -> object:
        return self.result


class Drive:
    """A fake Drive v3 client: one stored file; ``export`` returns its bytes."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.data = b""
        self.minute = 0  # Drive's modifiedTime, in minutes after 2026-11-01

    def stamp(self) -> str:
        return f"2026-11-01T{self.minute // 60:02d}:{self.minute % 60:02d}:00.000Z"

    def owner_edits(self) -> None:
        self.minute += 5

    def get(self, **kw: Any) -> _Request:
        return _Request({"modifiedTime": self.stamp()})

    def files(self) -> Drive:
        return self

    def permissions(self) -> Drive:
        return self

    def create(self, **kw: Any) -> _Request:
        self.calls.append("create" if "media_body" in kw else "share")
        if "media_body" in kw:
            self.data = Path(kw["media_body"]).read_bytes()
            self.minute += 1
        return _Request({"id": "sheet-1", "modifiedTime": self.stamp()})

    def update(self, **kw: Any) -> _Request:
        self.calls.append(f"update:{kw['fileId']}")
        self.data = Path(kw["media_body"]).read_bytes()
        self.minute += 1
        return _Request({"id": kw["fileId"], "modifiedTime": self.stamp()})

    def export(self, **kw: Any) -> _Request:
        return _Request(self.data)


class DriveFiles:
    """A fake Drive with many files and folders: it can lose one, refuse, or put one in the trash."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []  # what changed something in Drive
        self.down: set[str] = set()  # files Drive answers with a server error
        self.minute = 0

    def files(self) -> DriveFiles:
        return self

    def permissions(self) -> DriveFiles:
        return self

    def add(self, file_id: str, mime: str, name: str = "", **more: Any) -> str:
        self.held[file_id] = {"id": file_id, "mimeType": mime, "name": name, "trashed": False}
        self.touch(file_id)
        self.held[file_id] |= more
        return file_id

    def touch(self, file_id: str) -> None:
        """A change of the file, by the kernel or by the owner."""
        self.minute += 1
        clock = f"{self.minute // 60:02d}:{self.minute % 60:02d}"
        self.held[file_id]["modifiedTime"] = f"2026-11-01T{clock}:00.000Z"

    def get(self, *, fileId: str, fields: str = "") -> _Request:  # noqa: N803
        if fileId in self.down:
            raise gdrive.DriveError("Drive GET HTTP 500", status=500)
        if fileId not in self.held:
            raise gdrive.DriveError("Drive GET HTTP 404", status=404)
        return _Request({k: self.held[fileId].get(k) for k in fields.split(",")})

    def list(self, *, q: str, fields: str) -> _Request:
        named = re.search(r"name = '((?:\\.|[^'\\])*)'", q)
        assert named and "trashed = false" in q
        name = re.sub(r"\\(.)", r"\1", named[1])
        kind = re.search(r"mimeType = '([^']+)'", q)
        assert kind
        return _Request(
            {
                "files": [
                    {"id": f["id"]}
                    for f in self.held.values()
                    if (f["name"], f["mimeType"], f["trashed"]) == (name, kind[1], False)
                ]
            }
        )

    def create(self, *, body: dict[str, Any], fields: str, media_body: Any = None) -> _Request:
        what = "file" if media_body is not None else "folder"
        file_id = f"{what}-{len(self.held) + 1}"
        self.calls.append(f"create {body['name']}")
        self.add(file_id, body["mimeType"], body["name"], parents=body.get("parents"))
        return _Request(self.held[file_id])

    def update(self, *, fileId: str, media_body: Any, fields: str) -> _Request:  # noqa: N803
        self.calls.append(f"update {self.held[fileId]['name']}")
        self.touch(fileId)
        return _Request(self.held[fileId])
