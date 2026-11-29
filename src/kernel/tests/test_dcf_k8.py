"""K8 DCF remainder: the ONON engine, carried-over legacy runs, the one-time import, live
sheet formulas, the Google Sheets round trip, the full refresh and the assumption pass.
Synthetic inputs only; the legacy parity values were computed from legacy ``onon_model``."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from kernel import dcf, dcf_assume, dcf_legacy, dcf_sheets, legacy_sync, llm
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF, ONON
from kernel.tests.test_k7 import seedable, series_row


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def test_onon_matches_legacy_replay() -> None:
    out = dcf.run("onon_economic_fcff", ONON)
    got: dict[str, Any] = {
        k: v["value_per_share"] for k, v in out["scenarios"].items() if isinstance(v, dict)
    }
    legacy = {"base": 27.005111054101636, "bear": 16.110465196327432, "bull": 42.95604250950022}
    assert got == pytest.approx(legacy, abs=1e-9)
    assert out["outputs"]["exit_multiple_value_per_share"] == pytest.approx(30.43525641496483)
    assert out["grid"]["values"][2][2] == pytest.approx(22.95273962091124, abs=1e-9)
    stresses = out["outputs"]["stresses"]
    assert stresses["cash_haircut_chf_500m"] == pytest.approx(25.15325920224978, abs=1e-9)
    levers = {lv["id"]: lv for lv in out["levers"]}
    assert levers["constant_growth_5y"]["implied_value"] == pytest.approx(0.234443, abs=1e-5)
    assert levers["ebitda_margin_shift"]["status"] == "unreachable"  # legacy: no solution
    with pytest.raises(dcf.DcfError, match="terminal"):
        dcf.run("onon_economic_fcff", {**ONON, "base_terminal_g": 0.2})


def test_onon_and_carried_runs_round_trip_through_the_sheet(
    store: KernelStore, tmp_path: Path
) -> None:
    for ticker, engine, inputs in (
        ("ONX", "onon_economic_fcff", ONON),
        ("OLDV", "legacy_value", {"value_per_share": 5.0, "bull": None, "bear": 4.0}),
    ):
        row = dcf.save(store, ticker, engine, inputs, on="2026-11-01", source={})
        store.commit()
        path = dcf.export_sheet(row, tmp_path / f"{ticker}.xlsx")
        back = dcf.import_sheet(store, ticker, path, on="2026-11-02")
        assert back["value"] == pytest.approx(row["value"], rel=1e-12)


def test_a_carried_legacy_value_has_no_model(store: KernelStore) -> None:
    inputs = {"value_per_share": 50.0, "bull": 70.0, "bear": None, "price": 40.0}
    out = dcf.run("legacy_value", inputs)
    assert out["scenarios"]["bull"]["value_per_share"] == 70.0 and out["levers"] == []
    assert "expected" not in out["scenarios"]  # bear unknown: no weighted value
    dcf.save(store, "ACME", "legacy_value", inputs, on="2026-11-29", source={})
    store.commit()
    with pytest.raises(dcf.DcfError, match="dcf new"):
        dcf.edit(store, "ACME", {"value_per_share": "60"}, on="2026-11-29")


def _legacy_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE dcf_runs (id INTEGER PRIMARY KEY, ticker TEXT, engine_version TEXT,"
        " npv_per_share REAL, valuation_date TEXT, assumption_snapshot_json TEXT, is_latest INT);"
        "CREATE TABLE dcf_run_inputs (dcf_run_id INT, role TEXT, detail_json TEXT);"
    )
    onon = {("price_usd" if k == "price" else k): v for k, v in ONON.items()}
    scenarios = {"bull": {"fair_value_per_share_usd": 70.0}}
    rows: list[tuple[int, str, str, float, dict[str, Any]]] = [
        (1, "ONX", "onon_economic_fcff_v1", 27.005111054101636, {"effective_model_inputs": onon}),
        (2, "NOWB", "redesign_fcff_v1", 50.0, {"cash_M": 1.0, "scenarios": scenarios}),
        (3, "OLD", "legacy_pre_0211", 10.0, {}),
        (4, "ACME", "redesign_fcff_v1", 20.0, {}),
    ]
    conn.executemany(
        "INSERT INTO dcf_runs VALUES (?, ?, ?, ?, '2026-11-01', ?, 1)",
        [(i, t, v, n, json.dumps(s)) for i, t, v, n, s in rows],
    )
    conn.execute("INSERT INTO dcf_run_inputs VALUES (2, 'market_price', '{\"price\": 45.0}')")
    conn.commit()
    conn.close()
    return legacy_sync.open_legacy_read_only(path)


def test_import_all_rebuilds_or_carries_each_latest_run(store: KernelStore, tmp_path: Path) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    report = dcf_legacy.import_all(store, _legacy_db(tmp_path / "l.db"), None, on="2026-11-29")
    status = {line["ticker"]: line["status"] for line in report}
    assert status == {
        "ACME": "skipped",  # a kernel run exists
        "NOWB": "legacy_value",  # no workbook to rebuild from
        "OLD": "skipped",
        "ONX": "onon_economic_fcff",
    }
    carried = dcf.latest(store, "NOWB")
    assert carried is not None and carried["value"] == 50.0
    detail = json.loads(carried["detail_json"])
    assert detail["source"]["kind"] == "legacy_value_carried" and detail["inputs"]["price"] == 45.0
    again = dcf_legacy.import_all(store, _legacy_db(tmp_path / "m.db"), None, on="2026-11-30")
    assert {line["status"] for line in again} == {"skipped"}  # once only


def evaluate(path: Path, overrides: dict[str, Any] | None = None) -> float:
    """A small evaluator for the formulas ``export_sheet`` writes (refs, + - * / ^, SUM,
    MIN, IF, = and <>), so CI checks the live sheet without a spreadsheet program."""
    book = load_workbook(path)
    inputs = {str(r[0].value): r[1] for r in book["Inputs"].iter_rows(min_row=2)}
    for key, value in (overrides or {}).items():
        inputs[key].value = value
    memo: dict[tuple[str, str], Any] = {}

    def cell(sheet: str, address: str) -> Any:
        if (sheet, address) not in memo:
            raw = book[sheet][address].value
            memo[sheet, address] = (
                eval(
                    _python(raw[1:], sheet),
                    {"c": cell, "SUM": _sum(cell), "MIN": min, "MAX": max, "IF": _if},
                )
                if isinstance(raw, str) and raw.startswith("=")
                else raw
            )
        return memo[sheet, address]

    out = book["Outputs"]["B1"].value
    assert isinstance(out, str) and out.startswith("=")
    return float(cell("Outputs", "B1"))


def _if(test: object, yes: object, no: object) -> object:
    return yes if test else no


def _sum(cell: Callable[[str, str], Any]) -> Callable[[str, str, str], float]:
    def total(sheet: str, start: str, end: str) -> float:  # one-letter columns
        cols = range(ord(start[0]), ord(end[0]) + 1)
        rows = range(int(start[1:]), int(end[1:]) + 1)
        return sum(cell(sheet, f"{chr(c)}{r}") for c in cols for r in rows)

    return total


def _python(formula: str, sheet: str) -> str:
    ref = r"(?:(\w+)!)?\$?([A-Z]+)\$?(\d+)"
    text = re.sub(
        rf"SUM\({ref}:{ref}\)",
        lambda m: f'SUM("{m[1] or sheet}", "{m[2]}{m[3]}", "{m[5]}{m[6]}")',
        formula,
    )
    text = text.replace("^", "**").replace("<>", "!=")
    text = re.sub(r"(?<![!<>=])=(?!=)", "==", text)
    return re.sub(
        rf'(?<!["\w]){ref}(?![\w"(])', lambda m: f'c("{m[1] or sheet}", "{m[2]}{m[3]}")', text
    )


@pytest.mark.parametrize(
    "case",
    [
        {},
        {"terminal_method": "Perpetuity"},
        {"terminal_basis": "EV/Sales", "wacc_override": 0.09, "consensus_years": 1},
    ],
)
def test_the_exported_sheet_recomputes_like_the_engine(
    store: KernelStore, tmp_path: Path, case: dict[str, Any]
) -> None:
    inputs = {**FCFF, **case}
    row = dcf.save(store, "ACME", "fcff", inputs, on="2026-11-01", source={})
    store.commit()
    path = dcf.export_sheet(row, tmp_path / "acme.xlsx")
    assert evaluate(path) == pytest.approx(float(row["value"]), abs=1e-9)
    moved = {"exit_multiple": 9.0, "seg:New:near": 0.4, "tax_rate": 0.25}
    want = dcf.fcff({**inputs, **moved})["value_per_share"]
    assert evaluate(path, moved) == pytest.approx(want, abs=1e-9)


class _Request:
    def __init__(self, result: object) -> None:
        self.result = result

    def execute(self) -> object:
        return self.result


class _Drive:
    """A fake Drive v3 client: one stored file; ``export`` returns its bytes."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.data = b""

    def files(self) -> _Drive:
        return self

    def permissions(self) -> _Drive:
        return self

    def create(self, **kw: Any) -> _Request:
        self.calls.append("create" if "media_body" in kw else "share")
        if "media_body" in kw:
            self.data = Path(kw["media_body"]).read_bytes()
        return _Request({"id": "sheet-1"})

    def update(self, **kw: Any) -> _Request:
        self.calls.append(f"update:{kw['fileId']}")
        self.data = Path(kw["media_body"]).read_bytes()
        return _Request({})

    def export(self, **kw: Any) -> _Request:
        return _Request(self.data)


def test_sheets_push_creates_once_and_pull_imports_edits(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    fake = _Drive()
    first = dcf_sheets.push(store, "ACME", fake, share_with="owner@example.com", media=str)
    assert first["created"] and first["sheet_id"] == "sheet-1"
    second = dcf_sheets.push(store, "ACME", fake, media=str)
    assert not second["created"] and fake.calls == ["create", "share", "update:sheet-1"]
    with pytest.raises(dcf.DcfError, match="push one first"):
        dcf_sheets.pull(store, "OTHER", fake, on="2026-11-02")
    back = dcf_sheets.pull(store, "ACME", fake, on="2026-11-02")
    assert json.loads(back["detail_json"])["source"]["kind"] == "sheet_import"


def test_credential_path_follows_the_legacy_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DCF_GSHEETS_CREDENTIALS", raising=False)
    monkeypatch.setenv("EARNINGS_SUMMARY_SECRETS_DIR", str(tmp_path))
    assert dcf_sheets.secret("gsheets_credentials.json", "DCF_GSHEETS_CREDENTIALS") == (
        tmp_path / "gsheets_credentials.json"
    )
    with pytest.raises(dcf.DcfError, match="no Google credentials"):
        dcf_sheets.drive()


def test_rebuild_takes_new_data_and_keeps_owner_assumptions(store: KernelStore) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    saved = dcf.new(store, "ACME", {"exit_multiple": "15", "beta": "1.3"}, on="2026-11-20")
    assert not isinstance(saved, dict)
    store.begin()
    store.add_series([{**series_row("price:ACME", 80.0, "2026-11-28", "price"), "unit": "USD"}])
    store.add_series(
        [
            {
                **series_row("consensus:ACME:revenue:2026-12-31", 14_400e6, "2026-11-28"),
                "unit": "amount",
            }
        ]
    )
    store.commit()
    got = dcf.rebuild(store, "ACME", {"risk_free_rate": "0.05"}, on="2026-11-29")
    assert not isinstance(got, dict)
    detail = json.loads(got["detail_json"])
    inputs, source = detail["inputs"], detail["source"]
    assert (inputs["price"], inputs["exit_multiple"], inputs["beta"]) == (80.0, 15.0, 1.3)
    assert inputs["risk_free_rate"] == 0.05 and source["kind"] == "full_refresh"
    assert "price" in source["refreshed"] and "exit_multiple" in source["kept"]
    assert source["consensus_check"][0]["model_over_consensus"] == pytest.approx(0.0)
    assert detail["outputs"]["wacc"] != json.loads(saved["detail_json"])["outputs"]["wacc"]


def test_assumption_pass_previews_in_range_edits_only(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    answer = {
        "segments": {"Core": {"near_term_growth": 0.10, "terminal_growth": 0.03},
                     "New": {"near_term_growth": 3.0, "terminal_growth": 0.05}},
        "near_term_op_margin": 0.22, "terminal_op_margin": 0.28, "tax_rate": 0.21,
        "capex_pct_revenue": 0.05, "terminal_capex_da": 1.0, "terminal_method": "Exit multiple",
        "exit_basis": "EV/EBIT", "exit_multiple": 16.0, "terminal_growth_g": 0.03,
        "anchors": {"near_term_op_margin": "reported_fact"},
    }  # fmt: skip
    seen: list[str] = []

    def fake(prompt: str) -> llm.Completion:
        seen.append(prompt)
        return llm.Completion(text=f"```json\n{json.dumps(answer)}\n```", model="test")

    got = dcf_assume.propose(store, "ACME", on="2026-11-29", complete=fake)
    assert (
        got["changes"]["seg:Core:near"] == "0.1" and got["changes"]["terminal_basis"] == "EV/EBIT"
    )
    assert got["refused"] == {"seg:New:near": 3.0}  # out of range: refused, never clipped
    assert "tax_rate" not in got["changes"]  # unchanged
    assert got["preview"]["base"] > 0 and "Current model inputs" in seen[0]
    assert len(store.series("dcf:ACME:fcff")) == 1  # nothing saved
    assert [r["status"] for r in store.runs("llm_call")] == ["ok"]
