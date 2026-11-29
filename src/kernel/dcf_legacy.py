"""``dcf_legacy``: the bridge that imports legacy DCF runs and workbooks into kernel runs.

Delete at K9 with the legacy system: it reads the legacy redesign workbook, NU's committed
inputs, MELI's seed constants (legacy FY2025 values) with the global CAPM, and BN's marks,
and compares a legacy ``dcf_runs`` value (via ``legacy_sync.legacy_dcf_run``) with the
kernel's (``kernel dcf legacy``). ``import_all`` imports every latest legacy run once: the
engine run when it rebuilds the legacy value to 1e-9, else the stored values carried over.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from kernel import legacy_sync
from kernel.dcf import (
    BEAR_SEED,
    BULL_SEED,
    ENGINES,
    LEVERS,
    MC_SD,
    YEARS,
    DcfError,
    Inputs,
    latest,
    save,
)
from kernel.store import KernelStore

LEGACY_ENGINE = {
    "redesign_fcff_v1": "fcff",
    "meli_platform_sotp_v1": "meli_sotp",
    "nu_platform_fcfe_v1": "platform_fcfe",
    "holdco_sotp_v1": "holdco_sotp",
    "bank_excess_return_v1": "bank_excess_return",
    "onon_economic_fcff_v1": "onon_economic_fcff",
}
_SNAPSHOT_FCFF = {  # the run's own bridge, which the workbook may have moved since
    "cash_m": "cash_M",
    "total_debt_m": "total_debt_M",
    "diluted_shares_m": "diluted_shares_M",
    "fx_to_usd": "fx_to_usd",
}


def legacy_workbook_inputs(path: Path) -> Inputs:
    """The inputs of a legacy redesigned workbook (Dashboard yellow cells plus the last full
    fiscal year on Financials), as ``dcf.redesign.read_inputs`` read them."""
    from openpyxl import load_workbook

    book = load_workbook(path, data_only=False)
    dash, fin, val = book["Dashboard"], book["Financials"], book["Valuation"]

    def num(sheet: Any, r: int, c: int = 2) -> float | None:
        v = sheet.cell(r, c).value
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def find(label: str) -> int | None:
        return next(
            (
                r
                for r in range(1, fin.max_row + 1)
                if str(fin.cell(r, 1).value or "").strip() == label
            ),
            None,
        )

    quarters: dict[int, tuple[int, int]] = {}
    for col in range(2, fin.max_column + 1):
        label = str(fin.cell(1, col).value or "").strip()
        if len(label) >= 7 and label[0] == "Q" and label[1] in "1234" and label[-4:].isdigit():
            quarters[col] = (int(label[-4:]), int(label[1]))
    years: dict[int, set[int]] = {}
    for year, q in quarters.values():
        years.setdefault(year, set()).add(q)
    sets = [frozenset(q) for q in years.values()]
    recurring = [s for s in set(sets) if sets.count(s) >= 2]
    cadence = set(max(recurring, key=len)) if recurring else {1, 2, 3, 4}
    last_year = max(y for y, q in years.items() if cadence <= q)
    fy_cols = [c for c, (y, _) in quarters.items() if y == last_year]

    def fy(label: str) -> float:
        r = find(label)
        return sum(num(fin, r, c) or 0.0 for c in fy_cols) if r else 0.0

    def latest_quarter(*labels: str) -> float:
        r = next((x for x in map(find, labels) if x), None)
        if r is None:
            raise DcfError(f"Financials lacks {labels[0]}")
        return next(
            (v for c in range(max(quarters), 1, -1) if (v := num(fin, r, c)) is not None), 0.0
        )

    revenue = fy("Revenue")
    i: Inputs = {}
    for r in range(20, 28):
        name, near = dash.cell(r, 1).value, num(dash, r)
        if isinstance(name, str) and name.strip() and near is not None:
            n = name.strip()
            term = num(dash, r, 3)
            i |= {
                f"seg:{n}:base": fy(n) if find(n) else revenue,
                f"seg:{n}:near": near,
                f"seg:{n}:term": term if term is not None else near,
            }
    cells = {
        "near_op_margin": 29,
        "terminal_op_margin": 30,
        "tax_rate": 31,
        "capex_y1_m": 34,
        "terminal_capex_da": 35,
        "risk_free_rate": 38,
        "equity_risk_premium": 39,
        "beta": 40,
        "cost_of_debt": 41,
        "exit_multiple": 45,
        "terminal_growth_g": 46,
        "price": 48,
    }
    for key, r in cells.items():
        value = num(dash, r)
        if value is None:
            raise DcfError(f"Dashboard lacks {key}")
        i[key] = value
    i |= {
        "country_risk_premium": num(dash, 47) or 0.0,
        "growth_fade_curvature": num(dash, 49) or 2.0,
        "near_sbc_pct": num(dash, 65) or 0.0,
        "terminal_sbc_pct": num(dash, 66) or 0.0,
        "terminal_method": str(dash.cell(43, 2).value or "Exit multiple").strip(),
        "terminal_basis": str(dash.cell(44, 2).value or "EV/EBITDA").strip(),
        "da_ratio": fy("D&A") / revenue,
        "cash_m": latest_quarter("Cash & ST Investments", "Cash & Equivalents"),
        "total_debt_m": latest_quarter("Total Debt", "Long-term Debt"),
        "diluted_shares_m": latest_quarter("Diluted Shares (M)"),
    }
    cons = book["Consensus"]
    count = sum(1 for c in range(2, YEARS + 2) if num(cons, 2, c) is not None)
    i["consensus_years"] = max(2, min(YEARS, count))
    i["fx_to_usd"] = 1.0
    for r in range(1, val.max_row + 1):
        if str(val.cell(r, 1).value or "").strip() == "VALUE / SHARE":
            formula = str(val.cell(r, 2).value or "")
            if "*" in formula:
                tail = formula.rsplit("*", 1)[1].strip()
                i["fx_to_usd"] = float(tail) if tail.replace(".", "", 1).isdigit() else 1.0
    for which, col, seed in (("bull", 3, BULL_SEED), ("bear", 4, BEAR_SEED)):
        for offset, lever in enumerate(LEVERS):
            got = num(dash, 52 + offset, col)
            i[f"{which}:{lever}"] = got if got is not None else seed[lever]
    if "Monte Carlo" in book.sheetnames:
        sims = book["Monte Carlo"]
        for r, key in zip(range(6, 10), MC_SD, strict=True):
            if (got := num(sims, r, 4)) is not None:
                i[f"mc_sd:{key}"] = got
    weights = [num(dash, 62, c) for c in (3, 2, 4)]
    if all(w is not None for w in weights):
        i |= dict(zip(("weight:bull", "weight:base", "weight:bear"), weights, strict=True))
    return i


MELI_SEEDS: Inputs = {
    "comm_rev0": 16294.0,
    "comm_g_near": 0.22,
    "comm_g_term": 0.05,
    "comm_margin_near": 0.12,
    "comm_margin_term": 0.20,
    "fpay_rev0": 6741.0,
    "fpay_g_near": 0.26,
    "fpay_g_term": 0.06,
    "fpay_margin_near": 0.16,
    "fpay_margin_term": 0.26,
    "da_pct": 0.04,
    "capex_pct_near": 0.055,
    "capex_pct_term": 0.035,
    "nwc_pct": 0.02,
    "tax": 0.28,
    "op_exit_ebitda_mult": 12.0,
    "wacc": 0.135,
    "cb0": 13000.0,
    "cbg_near": 0.34,
    "cbg_term": 0.08,
    "nimal_near": 0.178,
    "nimal_term": 0.150,
    "credit_opex_ratio": 0.05,
    "cap_ratio": 0.15,
    "credit_ke": 0.16,
    "credit_g_term": 0.08,
    "credit_terminal_roe": 0.25,
    "net_cash": 0.0,
    "g_term": 0.045,
    "years": 10,
    "shares": 50.697,
    "beta_op": 1.30,
    "beta_credit": 1.55,
    "derive_capm": 1,
}


def legacy_inputs(
    run: Mapping[str, Any], workbook: Path | None = None, *, bridge: bool = False
) -> tuple[str, Inputs]:
    """The engine and inputs of one legacy ``dcf_runs`` row (``legacy_sync.legacy_dcf_run``),
    from what that run recorded. With ``bridge`` an FCFF run takes the price, cash, debt,
    shares and FX its snapshot recorded over the workbook's current cells."""
    if run["engine_version"] not in LEGACY_ENGINE:
        raise DcfError(f"legacy run {run['id']} has no portable engine")
    engine, snap = LEGACY_ENGINE[run["engine_version"]], cast(dict[str, Any], run["snapshot"])
    roles = cast(dict[str, dict[str, Any]], run["inputs"])
    price = roles.get("market_price", {}).get("price")
    fields = cast(list[dict[str, Any]], roles.get("global_dcf_assumptions", {}).get("fields") or [])
    globals_ = {str(f["field"]): float(f["value"]) for f in fields if f.get("value") is not None}
    if engine == "platform_fcfe":
        inputs: Inputs = dict(snap["committed_inputs"]["inputs"])
        inputs |= {
            "risk_free_rate": globals_.get("risk_free_rate", 0.043),
            "equity_risk_premium": globals_.get("equity_risk_premium", 0.045),
        }
    elif engine == "holdco_sotp":
        inputs = dict(snap["marks"])
    elif engine == "meli_sotp":
        inputs = MELI_SEEDS | {
            "tax": globals_["tax_rate"],
            "risk_free_rate": globals_["risk_free_rate"],
            "equity_risk_premium": globals_["equity_risk_premium"],
            "country_risk_premium": float(snap["country_risk_premium"]),
            "price": float(price) if price else None,
        }
    elif engine == "onon_economic_fcff":
        model = cast(dict[str, float], snap["effective_model_inputs"])
        inputs = {("price" if k == "price_usd" else k): v for k, v in model.items()}
    elif engine == "fcff":
        if workbook is None:
            raise DcfError("a legacy FCFF run is imported from its workbook (--workbook)")
        inputs = legacy_workbook_inputs(workbook)
        if bridge:
            recorded = {k: snap.get(v) for k, v in _SNAPSHOT_FCFF.items()}
            inputs |= {k: float(v) for k, v in recorded.items() if v is not None}
            inputs |= {"price": float(price)} if price else {}
    else:
        raise DcfError(f"legacy {engine} runs are imported from their actuals file")
    scenarios = cast(dict[str, dict[str, Any]], snap.get("scenarios") or {})
    for which in ("bull", "bear"):  # the run's own scenario deltas (a thesis-set bear, say)
        deltas = cast(dict[str, float], scenarios.get(which, {}).get("deltas") or {})
        for lever, delta in deltas.items():
            inputs[f"{which}:{lever}"] = float(delta)
    return engine, inputs


def parity(
    store: KernelStore, run: Mapping[str, Any], workbook: Path | None, *, on: str
) -> dict[str, Any]:
    """Import one legacy run and compare its stored value and scenarios with the kernel's."""
    ticker, legacy_value, run_id = run["ticker"], run["npv_per_share"], run["id"]
    engine, inputs = legacy_inputs(run, workbook)
    row = save(
        store,
        str(ticker),
        engine,
        inputs,
        on=on,
        source={
            "kind": "legacy_dcf_run",
            "legacy_run_id": run_id,
            "inputs_as_of": run.get("valuation_date") or on,
        },
    )
    detail = json.loads(row["detail_json"])
    legacy_scen = cast(dict[str, dict[str, Any]], run["snapshot"].get("scenarios") or {})
    return {
        "ticker": ticker,
        "engine": engine,
        "legacy_run_id": run_id,
        "kernel": f"[s:{row['id']}]",
        "legacy_value": float(legacy_value),
        "kernel_value": float(row["value"]),
        "difference": float(row["value"]) - float(legacy_value),
        "scenarios": {
            k: {
                "legacy": legacy_scen.get(k, {}).get("fair_value_per_share_usd"),
                "kernel": detail["scenarios"][k]["value_per_share"],
            }
            for k in ("bull", "bear")
        },
    }


SKIP = {"legacy_pre_0211": "pre-redesign engine, superseded in legacy"}


def _carried(run: Mapping[str, Any]) -> Inputs:
    snap, roles = cast(dict[str, Any], run["snapshot"]), cast(dict[str, Any], run["inputs"])
    scenarios = cast(dict[str, dict[str, Any]], snap.get("scenarios") or {})
    price = cast(dict[str, Any], roles.get("market_price") or {}).get("price")
    return {
        "value_per_share": float(run["npv_per_share"]),
        "price": float(price) if price else None,
        **{k: scenarios.get(k, {}).get("fair_value_per_share_usd") for k in ("bull", "bear")},
    }


def import_all(
    store: KernelStore, conn: Any, workbooks: Path | None, *, on: str, tolerance: float = 1e-9
) -> list[dict[str, Any]]:
    """Import each latest legacy run once (a ticker with a kernel DCF is left alone): the
    engine run when it rebuilds the legacy value per share within ``tolerance``, else a
    ``legacy_value`` carry-over that says why. Returns one line per legacy run."""
    report: list[dict[str, Any]] = []
    for run_id in legacy_sync.legacy_dcf_latest(conn):
        run = cast(dict[str, Any], legacy_sync.legacy_dcf_run(conn, run_id))
        ticker, version = str(run["ticker"]), run["engine_version"]
        line: dict[str, Any] = {"ticker": ticker, "legacy_run_id": run_id, "version": version}
        if version in SKIP or run["npv_per_share"] is None or latest(store, ticker):
            why = SKIP.get(version) or ("no value" if run["npv_per_share"] is None else "")
            report.append(line | {"status": "skipped", "reason": why or "kernel run exists"})
            continue
        if version in (None, "None") and "cash_M" in run["snapshot"]:  # an unversioned redesign run
            run |= {"engine_version": "redesign_fcff_v1"}
        books = (
            [workbooks / f"{ticker}.xlsx", workbooks / "redesign" / f"{ticker}.xlsx"]
            if workbooks
            else []
        )
        found: list[Path | None] = [b for b in books if b.is_file()]
        engine, why, inputs = "legacy_value", "", _carried(run)
        for book, bridge in [(b, x) for b in found or [None] for x in (False, True)]:
            try:
                tried, got = legacy_inputs(run, book, bridge=bridge)
                gap = float(ENGINES[tried](got)["value_per_share"]) - float(run["npv_per_share"])
            except (DcfError, KeyError, ValueError, ZeroDivisionError) as error:
                why = f"{type(error).__name__}: {error}"
                continue
            if abs(gap) <= tolerance:
                engine, inputs, why = tried, got, ""
                break
            why = f"rebuilt value differs by {gap:+.6f} per share"
        source = {
            "kind": "legacy_dcf_run" if engine != "legacy_value" else "legacy_value_carried",
            "legacy_run_id": run_id,
            "legacy_engine": version,
            "inputs_as_of": run.get("valuation_date") or on,
        } | ({"why": why} if why else {})
        row = save(store, ticker, engine, inputs, on=on, source=source)
        report.append(line | {"status": engine, "kernel": f"[s:{row['id']}]", "reason": why})
    store.commit()
    return report
