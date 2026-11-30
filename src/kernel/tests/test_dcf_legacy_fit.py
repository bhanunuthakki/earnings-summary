"""Carried legacy runs rebuild from their own record: the FCFF fit and the fintech SOTP."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, dcf_legacy, legacy
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF, FINTECH


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


TRUTH = {
    **FCFF,
    "growth_fade_curvature": 1.4,
    "near_sbc_pct": 0.05,
    "terminal_sbc_pct": 0.03,
    "capex_y1_m": 650.0,
    "da_ratio": 0.05,
}


def _record(inputs: dict[str, Any]) -> dict[str, Any]:
    out = dcf.fcff(inputs)
    scenarios = dcf.run("fcff", inputs)["scenarios"]
    return {
        "ticker": "ACME",
        "npv_per_share": out["value_per_share"],
        "snapshot": {
            "forecast_revenue_M": [r["revenue"] for r in out["rows"]],
            "valuation_fcf_M": [r["fcf"] for r in out["rows"]],
            "scenarios": {
                k: {"fair_value_per_share_usd": scenarios[k]["value_per_share"]}
                for k in ("bull", "bear")
            },
        },
        "inputs": {},
    }


def test_the_fit_recovers_the_inputs_a_run_recorded() -> None:
    got = dcf_legacy.fit_fcff(_record(TRUTH), dict(FCFF))  # the workbook moved since
    for key in (*dcf_legacy.FITTED, "growth_fade_curvature", "consensus_years"):
        assert got[key] == pytest.approx(TRUTH[key], rel=1e-9, abs=1e-12), key
    assert dcf.fcff(got)["value_per_share"] == pytest.approx(
        dcf.fcff(TRUTH)["value_per_share"], rel=1e-12
    )


def test_the_fit_refuses_a_record_the_model_cannot_reproduce() -> None:
    run = _record(TRUTH)
    run["snapshot"]["valuation_fcf_M"][6] += 50.0  # not a path this model draws
    with pytest.raises(dcf.DcfError, match="cash flows"):
        dcf_legacy.fit_fcff(run, dict(FCFF))
    run = _record({**TRUTH, "seg:Core:base": 11_000.0})  # a different base, not a fade
    with pytest.raises(dcf.DcfError, match="revenue"):
        dcf_legacy.fit_fcff(run, dict(FCFF))


def test_owner_assumptions_load_only_the_version_the_run_hashed(tmp_path: Path) -> None:
    body = json.dumps({"redesign": {"tax_rate": 0.19}}).encode()
    (tmp_path / "ACME.json").write_bytes(body)

    def run(sha: str) -> dict[str, Any]:
        return {"ticker": "ACME", "inputs": {"owner_assumptions": {"sha256": sha}}}

    assert dcf_legacy.owner_assumptions(run("0" * 64), [tmp_path]) == {}
    good = run(hashlib.sha256(body).hexdigest())
    assert dcf_legacy.owner_assumptions(good, [tmp_path]) == {"tax_rate": 0.19}


def _fintech_db(path: Path) -> sqlite3.Connection:
    out = dcf.fintech_sotp(FINTECH)
    snap = {
        "model": "fintech_sotp",
        "value_per_share_usd": out["value_per_share"],
        "sotp_equity_m": out["sotp_equity_m"],
        "lending_value_m": out["lending_value_m"],
        "financial_services_value_m": out["fs_value_m"],
        "technology_platform_value_m": out["tech_value_m"],
        "corporate_drag_m": -out["corporate_drag_m"],
        "multiples": {s: FINTECH[f"{s}_mult"] for s in dcf.FINTECH_SEGMENTS},
        "corp_dcf": {
            "y0": FINTECH["corp_cost"],
            "growth": FINTECH["corp_growth"],
            "years": FINTECH["corp_years"],
            "terminal_mult": FINTECH["corp_terminal_mult"],
            "ke": FINTECH["ke"],
        },
    }
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE dcf_runs (id INTEGER PRIMARY KEY, ticker TEXT, engine_version TEXT,"
        " npv_per_share REAL, valuation_date TEXT, assumption_snapshot_json TEXT, is_latest INT);"
        "CREATE TABLE dcf_run_inputs (dcf_run_id INT, role TEXT, detail_json TEXT);"
    )
    conn.execute(
        "INSERT INTO dcf_runs VALUES (1, 'FINX', NULL, ?, '2026-08-25', ?, 1)",
        (out["value_per_share"], json.dumps(snap)),
    )
    conn.commit()
    conn.close()
    return legacy.open_legacy_read_only(path)


def test_a_fintech_run_rebuilds_from_its_record(store: KernelStore, tmp_path: Path) -> None:
    carried = {"value_per_share": 5.0, "bull": None, "bear": None}  # an earlier carry-over
    dcf.save(store, "FINX", "legacy_value", carried, on="2026-11-01", source={})
    store.commit()
    report = dcf_legacy.import_all(store, _fintech_db(tmp_path / "l.db"), None, on="2026-11-29")
    assert [(line["ticker"], line["status"]) for line in report] == [("FINX", "fintech_sotp")]
    row = dcf.latest(store, "FINX")
    assert row is not None
    inputs = json.loads(row["detail_json"])["inputs"]
    for key in ("lending_cp", "fs_cp", "tech_cp", "net_corp_debt", "shares_m"):
        assert inputs[key] == pytest.approx(FINTECH[key], rel=1e-9), key
