"""The exported DCF workbook recalculates, in a real spreadsheet engine, as the kernel values.

``formulas`` (a dev-only dependency) loads the workbook ``export_sheet`` writes and
recalculates every formula. Each live output must equal the kernel's to 1e-9, before and
after an input edit, and an edited workbook imported back must value as it recalculates.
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

    def live(self, edits: dict[str, Any] | None = None) -> dict[str, Any]:
        """Every Outputs row's recalculated value, after optional Inputs edits."""
        edits = {self._ref("INPUTS", f"B{self.inputs[k]}"): v for k, v in (edits or {}).items()}
        solution = self.model.calculate(inputs=edits)
        out: dict[str, Any] = {}
        for key, row in self.outputs.items():
            got = solution.get(self._ref("OUTPUTS", f"B{row}"))
            value = got.value[0, 0] if got is not None else None
            out[key] = None if re.match(r"^#", str(value)) else value
        return out


def _expected(engine: str, inputs: dict[str, Any]) -> dict[str, Any]:
    flat = dcf._flat(dcf.run(engine, inputs))  # pyright: ignore[reportPrivateUsage]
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
