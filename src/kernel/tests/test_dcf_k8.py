"""K8 DCF remainder: the ONON engine, carried-over legacy runs, the one-time import, live
sheet formulas, the Google Sheets round trip, the full refresh and the assumption pass.
Synthetic inputs only; the legacy parity values were computed from legacy ``onon_model``."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_assume, dcf_legacy, dcf_sheets, legacy, llm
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
    return legacy.open_legacy_read_only(path)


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
        self.minute = 0  # Drive's modifiedTime, in minutes after 2026-11-01

    def stamp(self) -> str:
        return f"2026-11-01T{self.minute // 60:02d}:{self.minute % 60:02d}:00.000Z"

    def owner_edits(self) -> None:
        self.minute += 5

    def get(self, **kw: Any) -> _Request:
        return _Request({"modifiedTime": self.stamp()})

    def files(self) -> _Drive:
        return self

    def permissions(self) -> _Drive:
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


def test_push_refuses_over_owner_edits_until_pulled_or_overwritten(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    fake = _Drive()
    dcf_sheets.push(store, "ACME", fake, media=str)
    dcf_sheets.push(store, "ACME", fake, media=str)  # nobody edited: it updates in place
    fake.owner_edits()
    with pytest.raises(dcf_sheets.SheetEditedError, match="pull first"):
        dcf_sheets.push(store, "ACME", fake, media=str)
    assert fake.calls == ["create", "update:sheet-1"]  # the refused push sent nothing
    dcf_sheets.pull(store, "ACME", fake, on="2026-11-02")
    dcf_sheets.push(store, "ACME", fake, media=str)  # the pull recorded Drive's time
    fake.owner_edits()
    dcf_sheets.push(store, "ACME", fake, media=str, overwrite=True)
    records = [json.loads(r["detail_json"]) for r in store.runs("dcf_sheet:ACME")]
    assert [r["op"] for r in records] == ["push", "push", "pull", "push", "push"]
    assert {r["sheet_id"] for r in records} == {"sheet-1"}  # one Sheet per company
    assert records[-1]["overwrote"] and records[-1]["modified_time"] == fake.stamp()


def test_auth_saves_the_token_owner_only_and_never_returns_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DCF_GSHEETS_CREDENTIALS", raising=False)
    monkeypatch.delenv("DCF_GSHEETS_TOKEN", raising=False)
    monkeypatch.setenv("EARNINGS_SUMMARY_SECRETS_DIR", str(tmp_path))
    with pytest.raises(dcf.DcfError, match="no Google OAuth client"):
        dcf_sheets.authorize()
    client = tmp_path / "gsheets_credentials.json"
    client.write_text(json.dumps({"installed": {"client_id": "synthetic"}}))

    class _Creds:
        def to_json(self) -> str:
            return '{"token": "synthetic-token"}'

    seen: list[Path] = []
    path = dcf_sheets.authorize(lambda secrets: seen.append(secrets) or _Creds())
    assert seen == [client] and path == tmp_path / "gsheets_token.json"
    assert path.read_text() == '{"token": "synthetic-token"}'
    assert path.stat().st_mode & 0o777 == 0o600
    client.write_text(json.dumps({"type": "service_account"}))
    with pytest.raises(dcf.DcfError, match="service account"):
        dcf_sheets.authorize(lambda secrets: _Creds())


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


def _two(ticker: str) -> float:
    return 2.0


def _no_ratio(ticker: str) -> float | None:
    return None


def test_an_adr_is_valued_per_depositary_share_in_the_listing_currency() -> None:
    """Value per ADR = value per ordinary share (reporting currency) x ADR ratio x FX, and the
    WACC weights put the USD quote back in the reporting currency first."""
    adr = {**FCFF, "adr_ratio": 2.0, "fx_to_usd": 0.15, "price": 9.0}
    local = {**FCFF, "fx_to_usd": 0.15, "price": 9.0 / (2.0 * 0.15)}  # same cap, local quote
    got, same_cap = dcf.fcff(adr), dcf.fcff(local)
    assert got["wacc"] == pytest.approx(same_cap["wacc"], rel=1e-12)
    assert got["value_per_share_reporting"] == pytest.approx(
        same_cap["value_per_share_reporting"], rel=1e-12
    )
    assert got["value_per_share"] == pytest.approx(got["value_per_share_reporting"] * 0.3)
    before = dcf.fcff(FCFF)  # a run without the ratio is unchanged
    assert before["value_per_share"] == pytest.approx(before["value_per_share_reporting"])
    priced = dcf.run("fcff", adr)
    assert priced["outputs"]["value_per_share"] == pytest.approx(got["value_per_share"])
    assert "solved" in {lever["status"] for lever in priced["levers"]}  # to the USD ADR price


def test_dcf_new_seeds_an_adr_from_local_currency_facts(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seedable(store, "NVO", 2, 2_400e6, unit="DKK")  # a DKK reporter quoted as a USD ADR
    with pytest.raises(dcf.DcfError, match="DKKUSD"):
        dcf.new(store, "NVO", on="2026-11-20")
    store.begin()
    store.add_series([{**series_row("fx:DKKUSD", 0.15, "2026-11-19", "fx"), "unit": "rate"}])
    store.commit()
    seen = dcf.new(store, "NVO", on="2026-11-20", preview=True)
    assert isinstance(seen, dict)
    inputs, source = seen["inputs"], seen["source"]
    assert (inputs["adr_ratio"], inputs["fx_to_usd"], inputs["price"]) == (1.0, 0.15, 60.0)
    assert inputs["seg:Total company:base"] == pytest.approx(12_000)  # DKK millions
    assert source["listing"] == {"adr_ratio": 1.0, "from": "issuers.json"}
    assert "adr_ratio" not in source["assumed"] and source["from_facts"]["fx_to_usd"]
    outputs = seen["outputs"]
    assert outputs["value_per_share"] == pytest.approx(outputs["value_per_share_reporting"] * 0.15)
    monkeypatch.setattr(dcf.issuers, "adr_ratio", _two)
    two = dcf.new(store, "NVO", on="2026-11-20")
    assert not isinstance(two, dict)
    detail = json.loads(two["detail_json"])
    assert detail["inputs"]["adr_ratio"] == 2.0
    assert detail["outputs"]["value_per_share"] == pytest.approx(
        detail["outputs"]["value_per_share_reporting"] * 0.3
    )
    path = dcf.export_sheet(two, tmp_path / "nvo.xlsx")
    from openpyxl import load_workbook

    rows = {r[0].value: r[1] for r in load_workbook(path)["Inputs"].iter_rows(min_row=2)}
    assert rows["adr_ratio"].value == 2.0 and rows["adr_ratio"].fill.fgColor.rgb.endswith("FFF2CC")
    rebuilt = dcf.rebuild(store, "NVO", on="2026-11-21", preview=True)
    assert isinstance(rebuilt, dict) and rebuilt["inputs"]["adr_ratio"] == 2.0  # owner's ratio kept
    monkeypatch.setattr(dcf.issuers, "adr_ratio", _no_ratio)
    with pytest.raises(dcf.DcfError, match="quoted in USD: set the ADR ratio"):
        dcf.new(store, "NVO", on="2026-11-20")


def _ordinary(ticker: str) -> dict[str, str]:
    return {"currency": "EUR", "listing": "ordinary"} if ticker == "ORDN" else {}


def test_ordinary_shares_quoted_in_usd_seed_one_to_one_and_others_must_set_a_ratio(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-USD reporter whose ordinary shares trade in USD needs no ADR ratio when its
    listing is marked ordinary; with neither, the seed says to set the ratio."""
    seedable(store, "ORDN", 2, 2_400e6, unit="EUR")
    store.begin()
    store.add_series([{**series_row("fx:EURUSD", 1.1, "2026-11-19", "fx"), "unit": "rate"}])
    store.commit()
    with pytest.raises(dcf.DcfError, match="set the ADR ratio"):
        dcf.new(store, "ORDN", on="2026-11-20", preview=True)
    monkeypatch.setattr(dcf.issuers, "profile", _ordinary)
    seen = dcf.new(store, "ORDN", on="2026-11-20", preview=True)
    assert isinstance(seen, dict)
    assert (seen["inputs"]["adr_ratio"], seen["inputs"]["fx_to_usd"]) == (1.0, 1.1)
    assert seen["source"]["listing"] == {"adr_ratio": 1.0, "from": "issuers.json",
                                         "shares": "ordinary"}  # fmt: skip
    outputs = seen["outputs"]
    assert outputs["value_per_share"] == pytest.approx(outputs["value_per_share_reporting"] * 1.1)


def test_assumption_pass_previews_in_range_edits_only(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", FCFF, on="2026-11-01", source={})
    store.commit()
    answer = {
        "segments": {"Core": {"near_term_growth": 0.10, "terminal_growth": 0.03},
                     "New": {"near_term_growth": 3.0, "terminal_growth": 0.05}},
        "near_term_op_margin": 0.22, "terminal_op_margin": 0.28, "tax_rate": 0.21,
        "capex_pct_revenue": 0.05, "terminal_capex_da": 1.0, "terminal_method": "Exit multiple",
        "exit_basis": "EV/EBIT", "exit_multiple": 16.0, "terminal_growth_g": 0.03,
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


def test_the_upload_body_does_not_hold_the_workbook_open(tmp_path: Path) -> None:
    """On Windows an open handle stopped the temporary folder's cleanup after the Sheet was
    created, so the Sheet id was never recorded. The body is read into memory instead."""
    pytest.importorskip("googleapiclient.http")
    path = tmp_path / "ACME.xlsx"
    path.write_bytes(b"PK workbook bytes")
    body = dcf_sheets.upload_body(path)
    path.unlink()
    assert body.getbytes(0, 17) == b"PK workbook bytes"
