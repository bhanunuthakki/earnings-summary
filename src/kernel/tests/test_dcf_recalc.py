"""The exported DCF workbook recalculates, in a real spreadsheet engine, as the kernel values.

``formulas`` (a dev-only dependency) loads the workbook ``export_sheet`` writes and
recalculates every formula. Each live output must equal the kernel's to 1e-9, before and
after an input edit, and an edited workbook imported back must value as it recalculates.
The live Monte Carlo sheet is checked for its links and its shape, not its random draws.

The engine is handed a pruned copy: only the cells the checked sheet reads, transitively,
survive. A cell the engine would never reach cannot change a checked value, and a wrongly
pruned cell would show as a mismatch, so the pruning keeps the tests exact.

These tests take minutes, so the kernel run skips them unless ``-m recalc`` selects them
(CI does) or ``KERNEL_RECALC=1`` is set.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from kernel import dcf, dcf_montecarlo
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

formulas = pytest.importorskip("formulas")
pytestmark = pytest.mark.recalc

CASES: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    (
        "fcff",
        synthetic.FCFF,
        {"exit_multiple": 9.0, "seg:New:near": 0.4, "bull:growth_near": 0.05, "weight:bear": 0.4},
    ),
    (
        "fcff",
        {**synthetic.FCFF, "terminal_method": "Perpetuity"},
        {"terminal_method": "Exit multiple", "beta": 1.3},
    ),
    (
        "fcff",
        {**synthetic.FCFF, "terminal_basis": "EV/Sales", "wacc_override": 0.09},
        {"consensus_years": 1, "terminal_basis": "EV/FCF", "wacc_override": 0.1},
    ),
    (  # a US depositary share of a foreign reporter: ADR ratio and FX are live cells
        "fcff",
        {**synthetic.FCFF, "adr_ratio": 2.0, "fx_to_usd": 0.15, "price": 9.0},
        {"adr_ratio": 1.0, "fx_to_usd": 0.16, "price": 4.5, "exit_multiple": 10.0},
    ),
    (  # a margin already after stock compensation: the basis is a live cell
        "fcff",
        {**synthetic.FCFF, "margin_basis": "gaap"},
        {"margin_basis": "ex_sbc", "near_sbc_pct": 0.04},
    ),
    ("onon_economic_fcff", synthetic.ONON, {"wacc": 0.11, "base_growth_1": 0.2}),
    ("meli_sotp", synthetic.MELI, {"derive_capm": 1, "op_exit_ebitda_mult": 12.0}),
    ("platform_fcfe", synthetic.PLATFORM, {"derive_ke_capm": 1, "gpm_term": 0.55}),
    ("holdco_sotp", synthetic.HOLDCO, {"fre_mult": 20.0, "weight:bull": 0.5}),
    ("bank_excess_return", synthetic.BANK, {"nim_term": 0.08, "bear:margin_term": -0.03}),
    (
        "fintech_sotp",
        synthetic.FINTECH,
        {"derive_ke_capm": 1, "bear:fs_mult": 8.0, "corp_cost": 1_000.0},
    ),
    (  # a legacy rebuild carries a given rate and no CAPM inputs
        "fintech_sotp",
        {k: v for k, v in synthetic.FINTECH.items() if k not in ("risk_free_rate", "beta")},
        {"ke": 0.1},
    ),
    (  # a driver model: three parallel cases, a part-reported year, an overlay product and debt
        "driver:acv",
        synthetic.ACV,
        {"base:expansion:y5": 0.16, "bull:exit_multiple": 40.0, "beta": 1.0, "ytd:capex_m": 60.0},
    ),
    (  # the same archetype with no overlay and no debt, on Gordon growth, then on its multiple
        "driver:acv",
        synthetic.ACV_CORE,
        {"company_class": "growth", "base:lost_customers:y10": 0.03, "price": 35.0},
    ),
]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


_REF = re.compile(
    r"(?:(?:'(?P<quoted>[^']+)'|(?P<bare>[A-Za-z_][A-Za-z0-9_.]*))!)?"
    r"(?<![A-Za-z0-9_.$])\$?(?P<col>[A-Z]{1,3})\$?(?P<row>[0-9]+)"
    r"(?::\$?(?P<col2>[A-Z]{1,3})\$?(?P<row2>[0-9]+))?(?![A-Za-z0-9_(])"
)
_TEXT = re.compile(r'"[^"]*"')


def _cells(formula: str, sheet: str) -> Iterator[tuple[str, int, int]]:
    """Every (sheet, row, column) a formula reads; a range yields each of its cells."""
    from openpyxl.utils import column_index_from_string

    for m in _REF.finditer(_TEXT.sub('""', formula)):
        where = m["quoted"] or m["bare"] or sheet
        c1, r1 = column_index_from_string(m["col"]), int(m["row"])
        c2 = column_index_from_string(m["col2"]) if m["col2"] else c1
        r2 = int(m["row2"]) if m["row2"] else r1
        for r in range(min(r1, r2), max(r1, r2) + 1):
            for c in range(min(c1, c2), max(c1, c2) + 1):
                yield where, r, c


def _prune(path: Path, out: Path, root: str) -> Path:
    """Save to ``out`` the copy of ``path`` that keeps ``Inputs``, the ``root`` sheet, and
    every cell ``root`` reads, transitively; other cells and unreached sheets are dropped."""
    book = load_workbook(path)
    keep = {"Inputs", root}
    seen: set[tuple[str, int, int]] = set()
    todo = [
        (root, r, c)
        for r, row in enumerate(book[root].iter_rows(), 1)
        for c in range(1, len(row) + 1)
    ]
    while todo:
        key = todo.pop()
        if key in seen:
            continue
        seen.add(key)
        where, r, c = key
        value = book[where].cell(r, c).value if where in book.sheetnames else None
        if isinstance(value, str) and value.startswith("="):
            todo.extend(k for k in _cells(value, where) if k not in seen)
    for ws in list(book.worksheets):
        if ws.title in keep:
            continue
        if not any(where == ws.title for where, _, _ in seen):
            book.remove(ws)
            continue
        for row in ws.iter_rows():
            for cell in row:
                if (ws.title, cell.row, cell.column) not in seen:
                    cell.value = None
    book.save(out)
    return out


def _evaluable(path: Path) -> Path:
    """The pruned copy of an exported workbook that the Outputs sheet needs."""
    book = load_workbook(path)
    for ws in book.worksheets:
        if ws.title == "Monte Carlo":
            continue
        for row in ws.iter_rows():
            for cell in row:
                assert "'Monte Carlo'!" not in str(cell.value), (ws.title, cell.coordinate)
    return _prune(path, path.with_name("eval.xlsx"), "Outputs")


class Sheet:
    """One exported workbook loaded into the ``formulas`` engine."""

    def __init__(self, path: Path) -> None:
        self.name = path.name
        book = load_workbook(path)
        self.inputs = {str(r[0].value): n for n, r in enumerate(book["Inputs"].iter_rows(), 1)}
        rows = book["Outputs"].iter_rows() if "Outputs" in book.sheetnames else ()
        self.outputs = {str(r[0].value): n for n, r in enumerate(rows, 1) if n > 1}
        self.model = formulas.ExcelModel().loads(str(path)).finish()

    def _ref(self, sheet: str, cell: str) -> str:
        return f"'[{self.name}]{sheet}'!{cell}"

    def calculate(self, edits: dict[str, Any] | None = None, cells: Sequence[str] = ()) -> Any:
        """Recalculate the ``sheet!cell`` targets after optional Inputs edits; read them
        with ``cell``."""
        edits = {self._ref("INPUTS", f"B{self.inputs[k]}"): v for k, v in (edits or {}).items()}
        targets = [self._ref(*c.upper().split("!")) for c in cells]
        return self.model.calculate(inputs=edits, outputs=targets or None)

    def cell(self, solution: Any, sheet: str, address: str) -> Any:
        got = solution.get(self._ref(sheet.upper(), address))
        value = got.value[0, 0] if got is not None else None
        return None if re.match(r"^#", str(value)) else value

    def live(self, edits: dict[str, Any] | None = None) -> dict[str, Any]:
        """Every Outputs row's recalculated value, after optional Inputs edits."""
        solution = self.calculate(edits, [f"Outputs!B{r}" for r in self.outputs.values()])
        return {k: self.cell(solution, "Outputs", f"B{r}") for k, r in self.outputs.items()}


def _expected(engine: str, inputs: dict[str, Any]) -> dict[str, Any]:
    flat = dcf.flatten(dcf.run(engine, inputs))
    return {k: v for k, v in flat.items() if not k.startswith("monte_carlo:")}


def _assert_same(live: dict[str, Any], want: dict[str, Any]) -> None:
    assert want.keys() <= live.keys()
    for key, value in want.items():
        got = live[key]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            assert got is not None, key
            assert float(got) == pytest.approx(value, rel=1e-9, abs=1e-9), key
        else:
            assert got == value, key


def _export(store: KernelStore, engine: str, inputs: dict[str, Any], path: Path) -> Path:
    row = dcf.save(store, "ACME", engine, inputs, on="2026-11-01", source={})
    store.commit()
    return dcf.export_sheet(row, path)


@pytest.mark.parametrize(("engine", "inputs", "edits"), CASES)
def test_the_workbook_recalculates_as_the_kernel_values(
    store: KernelStore,
    tmp_path: Path,
    engine: str,
    inputs: dict[str, Any],
    edits: dict[str, Any],
) -> None:
    path = _export(store, engine, inputs, tmp_path / "acme.xlsx")
    sheet = Sheet(_evaluable(path))
    _assert_same(sheet.live(), _expected(engine, inputs))
    moved = sheet.live(edits)
    _assert_same(moved, _expected(engine, {**inputs, **edits}))
    book = load_workbook(path)
    for key, value in edits.items():
        book["Inputs"].cell(sheet.inputs[key], 2).value = value
    book.save(path)
    back = dcf.import_sheet(store, "ACME", path, on="2026-11-02")
    assert float(back["value"]) == pytest.approx(moved["value_per_share"], rel=1e-9)


@pytest.mark.parametrize(("engine", "inputs"), [case[:2] for case in CASES])
def test_every_label_has_one_row_on_its_sheet(
    store: KernelStore, tmp_path: Path, engine: str, inputs: dict[str, Any]
) -> None:
    """A model line keeps all its years on one row, the first line of a new sheet included."""
    book = load_workbook(_export(store, engine, inputs, tmp_path / "acme.xlsx"))
    labelled = [ws for ws in book.worksheets if ws["A1"].value in ("key", "output", "line")]
    assert {"Inputs", "Outputs", "Model"} <= {ws.title for ws in labelled}
    for ws in labelled:
        labels = [str(ws.cell(r, 1).value) for r in range(2, ws.max_row + 1)]
        repeated = {label for label in labels if labels.count(label) > 1}
        assert not repeated, (ws.title, repeated)


@pytest.mark.parametrize(
    ("engine", "values"),
    [
        ("meli_sotp", synthetic.MELI),
        ("fcff", synthetic.FCFF),
        ("onon_economic_fcff", synthetic.ONON),
    ],
)
def test_every_formula_reads_only_cells_the_workbook_has(
    store: KernelStore, tmp_path: Path, engine: str, values: dict[str, Any]
) -> None:
    """No broken reference, Sensitivity and Monte Carlo included; a structural input is
    grey, a live one yellow."""
    path = _export(store, engine, values, tmp_path / "acme.xlsx")
    book = load_workbook(path)
    if engine != "meli_sotp":
        assert "Sensitivity" in book.sheetnames
    filled = {
        ws.title: {(c.row, c.column) for row in ws.iter_rows() for c in row if c.value is not None}
        for ws in book.worksheets
    }
    for ws in book.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                value = str(cell.value)
                assert "#REF" not in value, (ws.title, cell.coordinate)
                if value.startswith("="):
                    for where, r, c in _cells(value, ws.title):
                        assert (r, c) in filled.get(where, ()), (ws.title, cell.coordinate, where)
    if engine != "meli_sotp":
        return
    inputs = {str(r[0].value): r[1] for r in book["Inputs"].iter_rows(min_row=2)}
    assert inputs["years"].fill.fgColor.rgb.endswith("E7E6E6")  # structural: grey
    assert inputs["tax"].fill.fgColor.rgb.endswith("FFF2CC")  # live input: yellow


def test_the_live_monte_carlo_is_linked_and_well_formed(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy's in-sheet simulation: RAND() draws around means that follow the model and
    inputs, sds from the mc_sd inputs, and a live calibration to the full model's value.

    The production 1,000-trial sheet is checked for its shape; the engine recalculates a
    40-trial export of the same sheet, so every trial row is still read."""
    path = _export(store, "fcff", synthetic.FCFF, tmp_path / "acme.xlsx")
    book = load_workbook(path)
    mc, row = book["Monte Carlo"], dcf.latest(store, "ACME")
    assert row is not None
    inputs = {str(r[0].value): r[0].row for r in book["Inputs"].iter_rows(min_row=2)}
    for n, key in enumerate(("mc_sd:cagr", "mc_sd:margin", "mc_sd:wacc", "mc_sd:exit"), 5):
        assert mc.cell(n, 4).value == f"=Inputs!$B${inputs[key]}"
    assert mc["C6"].value == f"=Inputs!$B${inputs['terminal_op_margin']}"
    assert mc["C8"].value == f"=Inputs!$B${inputs['exit_multiple']}"
    for r in (2, 501, 1001):
        draws = [str(mc.cell(r, c).value) for c in range(11, 15)]
        assert all("NORMINV(RAND()" in d for d in draws)
        assert str(mc.cell(r, 15).value).startswith("=$I$16*") and f"K{r}" in str(
            mc.cell(r, 15).value
        )
    assert all(mc.cell(1002, c).value is None for c in range(11, 16))
    for r in (12, 13, 14, 15, 16, 21, 27):
        assert "($O$2:$O$1001" in str(mc.cell(r, 2).value), r
    assert str(mc["B19"].value).endswith("/1000") and str(mc["B20"].value).endswith("/1000")
    assert "$O$2:$O$1001" in str(mc["B33"].value) and "$O$2:$O$1001" in str(mc["B47"].value)
    seeded = json.loads(row["detail_json"])["monte_carlo"]
    assert mc["C12"].value == pytest.approx(seeded["mean"], rel=1e-12)  # the seeded record
    assert mc["C19"].value == pytest.approx(seeded["p_undervalued"])

    trials = 40
    monkeypatch.setattr(dcf_montecarlo, "TRIALS", trials)
    small = dcf.export_sheet(row, tmp_path / "small.xlsx")
    assert load_workbook(small)["Monte Carlo"]["B12"].value == f"=AVERAGE($O$2:$O${trials + 1})"
    sheet = Sheet(_prune(small, tmp_path / "eval.xlsx", "Monte Carlo"))
    stat_cells = [f"Monte Carlo!B{r}" for r in (*range(12, 29), *range(33, 48))]
    trial_cells = [f"Monte Carlo!O{r}" for r in range(2, trials + 2)]
    solution = sheet.calculate(cells=stat_cells + trial_cells)
    base = sheet.cell(solution, "Monte Carlo", "B18")
    assert base == pytest.approx(float(row["value"]), rel=1e-12)
    values = [sheet.cell(solution, "Monte Carlo", f"O{r}") for r in range(2, trials + 2)]
    assert all(isinstance(v, float) and math.isfinite(v) for v in values)  # no #NUM!
    stats = [sheet.cell(solution, "Monte Carlo", f"B{r}") for r in range(12, 29)]
    low, high = stats[3], stats[4]
    assert low == min(values) and high == max(values)
    percentiles = stats[9:16]
    assert low <= percentiles[0] and percentiles == sorted(percentiles) and percentiles[-1] <= high
    assert 0.0 <= stats[7] <= 1.0 and 0.0 <= stats[8] <= 1.0
    assert sum(sheet.cell(solution, "Monte Carlo", f"B{r}") for r in range(33, 48)) == trials
    moved = sheet.calculate(
        {"exit_multiple": 9.0, "mc_sd:exit": 3.0},
        ["Monte Carlo!C8", "Monte Carlo!D8", "Monte Carlo!B18"],
    )
    assert sheet.cell(moved, "Monte Carlo", "C8") == 9.0
    assert sheet.cell(moved, "Monte Carlo", "D8") == 3.0
    want = dcf.fcff({**synthetic.FCFF, "exit_multiple": 9.0})["value_per_share"]
    assert sheet.cell(moved, "Monte Carlo", "B18") == pytest.approx(want, rel=1e-9)
