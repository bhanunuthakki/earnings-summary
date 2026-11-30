"""The exported DCF workbook recalculates, in a real spreadsheet engine, as the kernel values.

``formulas`` (a dev-only dependency) loads the workbook ``export_sheet`` writes and
recalculates every formula. Each live output must equal the kernel's to 1e-9, before and
after an input edit, and an edited workbook imported back must value as it recalculates.
The live Monte Carlo sheet is checked for its links and its shape, not its random draws.

These tests take minutes, so the kernel run skips them unless ``-m recalc`` selects them
(CI does) or ``KERNEL_RECALC=1`` is set.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from kernel import dcf
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic
from kernel.tests.test_k7 import PARITY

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
]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


class Sheet:
    """One exported workbook loaded into the ``formulas`` engine."""

    def __init__(self, path: Path) -> None:
        self.name = path.name
        book = load_workbook(path)
        self.inputs = {str(r[0].value): n for n, r in enumerate(book["Inputs"].iter_rows(), 1)}
        self.outputs = {
            str(r[0].value): n for n, r in enumerate(book["Outputs"].iter_rows(), 1) if n > 1
        }
        self.model = formulas.ExcelModel().loads(str(path)).finish()

    def _ref(self, sheet: str, cell: str) -> str:
        return f"'[{self.name}]{sheet}'!{cell}"

    def calculate(self, edits: dict[str, Any] | None = None) -> Any:
        """Recalculate after optional Inputs edits; read cells with ``cell``."""
        edits = {self._ref("INPUTS", f"B{self.inputs[k]}"): v for k, v in (edits or {}).items()}
        return self.model.calculate(inputs=edits)

    def cell(self, solution: Any, sheet: str, address: str) -> Any:
        got = solution.get(self._ref(sheet.upper(), address))
        value = got.value[0, 0] if got is not None else None
        return None if re.match(r"^#", str(value)) else value

    def live(self, edits: dict[str, Any] | None = None) -> dict[str, Any]:
        """Every Outputs row's recalculated value, after optional Inputs edits."""
        solution = self.calculate(edits)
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
    sheet = Sheet(path)
    _assert_same(sheet.live(), _expected(engine, inputs))
    moved = sheet.live(edits)
    _assert_same(moved, _expected(engine, {**inputs, **edits}))
    book = load_workbook(path)
    for key, value in edits.items():
        book["Inputs"].cell(sheet.inputs[key], 2).value = value
    book.save(path)
    back = dcf.import_sheet(store, "ACME", path, on="2026-11-02")
    assert float(back["value"]) == pytest.approx(moved["value_per_share"], rel=1e-9)


def test_every_formula_reads_only_cells_the_workbook_has(
    store: KernelStore, tmp_path: Path
) -> None:
    """No broken reference; a structural input is grey, a live one yellow."""
    path = _export(store, "meli_sotp", synthetic.MELI, tmp_path / "acme.xlsx")
    book = load_workbook(path)
    for ws in book.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                assert "#REF" not in str(cell.value)
    inputs = {str(r[0].value): r[1] for r in book["Inputs"].iter_rows(min_row=2)}
    assert inputs["years"].fill.fgColor.rgb.endswith("E7E6E6")  # structural: grey
    assert inputs["tax"].fill.fgColor.rgb.endswith("FFF2CC")  # live input: yellow


def test_the_live_monte_carlo_is_linked_and_well_formed(store: KernelStore, tmp_path: Path) -> None:
    """Legacy's in-sheet simulation: RAND() draws around means that follow the model and
    inputs, sds from the mc_sd inputs, and a live calibration to the full model's value."""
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
    sheet = Sheet(path)
    solution = sheet.calculate()
    base = sheet.cell(solution, "Monte Carlo", "B18")
    assert base == pytest.approx(float(row["value"]), rel=1e-12)
    trials = [sheet.cell(solution, "Monte Carlo", f"O{r}") for r in range(2, 1002)]
    assert all(isinstance(v, float) and v == v for v in trials)  # finite, no #NUM!
    stats = [sheet.cell(solution, "Monte Carlo", f"B{r}") for r in range(12, 29)]
    low, high = stats[3], stats[4]
    percentiles = stats[9:16]
    assert low <= percentiles[0] and percentiles == sorted(percentiles) and percentiles[-1] <= high
    assert 0.0 <= stats[7] <= 1.0 and 0.0 <= stats[8] <= 1.0
    assert sum(sheet.cell(solution, "Monte Carlo", f"B{r}") for r in range(33, 48)) == 1000
    seeded = json.loads(row["detail_json"])["monte_carlo"]
    assert mc["C12"].value == pytest.approx(seeded["mean"], rel=1e-12)  # the seeded record
    assert mc["C19"].value == pytest.approx(seeded["p_undervalued"])
    moved = sheet.calculate({"exit_multiple": 9.0, "mc_sd:exit": 3.0})
    assert sheet.cell(moved, "Monte Carlo", "C8") == 9.0
    assert sheet.cell(moved, "Monte Carlo", "D8") == 3.0
    want = dcf.fcff({**synthetic.FCFF, "exit_multiple": 9.0})["value_per_share"]
    assert sheet.cell(moved, "Monte Carlo", "B18") == pytest.approx(want, rel=1e-9)


@pytest.mark.skipif(not PARITY, reason="private legacy parity fixture not present")
@pytest.mark.parametrize("ticker", sorted(PARITY) or ["none"])
def test_legacy_parity_runs_recalculate_in_their_workbook(
    store: KernelStore, tmp_path: Path, ticker: str
) -> None:
    case = PARITY[ticker]
    path = _export(store, case["engine"], case["inputs"], tmp_path / f"{ticker}.xlsx")
    live = Sheet(path).live()
    _assert_same(live, _expected(case["engine"], case["inputs"]))
    for which, value in case["expect"].items():
        assert live[f"scenario:{which}"] == pytest.approx(value, rel=1e-9), which
    assert json.loads(json.dumps(live, default=float))  # every live value is plain data
