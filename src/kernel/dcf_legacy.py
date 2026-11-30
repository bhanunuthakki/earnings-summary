"""``dcf_legacy``: the bridge that imports legacy DCF runs and workbooks into kernel runs.

Delete at K9 with the legacy system: it reads the legacy redesign workbook, NU's committed
inputs, MELI's seed constants (legacy FY2025 values) with the global CAPM, and BN's marks,
and compares a legacy ``dcf_runs`` value (via ``legacy.legacy_dcf_run``) with the
kernel's (``kernel dcf legacy``). ``import_all`` imports every latest legacy run once: the
engine run when it rebuilds the legacy value, bull and bear to 1e-9, else the stored values
carried over with the reason. An FCFF run whose workbook has moved since the run is rebuilt
from the run's own record: its owner-assumption file (matched by the sha256 the run kept),
then the growth-fade curvature and the four data-derived cash-flow inputs solved so the
model reproduces the run's recorded revenue and free-cash-flow paths and its value.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, cast

import numpy as np

from kernel import legacy
from kernel.dcf import (
    BEAR_SEED,
    BULL_SEED,
    ENGINES,
    FINTECH_CASES,
    FINTECH_SEGMENTS,
    LEVERS,
    MC_SD,
    YEARS,
    DcfError,
    Inputs,
    fcff,
    latest,
    save,
    shift,
)
from kernel.dcf import (
    run as value_run,
)
from kernel.store import KernelStore

LEGACY_ENGINE = {
    "redesign_fcff_v1": "fcff",
    "meli_platform_sotp_v1": "meli_sotp",
    "nu_platform_fcfe_v1": "platform_fcfe",
    "holdco_sotp_v1": "holdco_sotp",
    "bank_excess_return_v1": "bank_excess_return",
    "onon_economic_fcff_v1": "onon_economic_fcff",
    "fintech_sotp_v1": "fintech_sotp",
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
    """The engine and inputs of one legacy ``dcf_runs`` row (``legacy.legacy_dcf_run``),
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
    elif engine == "fintech_sotp":
        inputs = _fintech(snap)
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
    prior: Any = cast(dict[str, Any], snap.get("scenario_prior") or {}).get("weights")
    if isinstance(prior, dict):  # the owner's scenario weights
        weights = cast(dict[str, Any], prior)
        if {"bull", "base", "bear"} <= weights.keys():
            inputs |= {f"weight:{k}": float(weights[k]) for k in ("bull", "base", "bear")}
    return engine, inputs


_FINTECH_PARTS = {
    "lending": "lending_value_m",
    "fs": "financial_services_value_m",
    "tech": "technology_platform_value_m",
}


def _fintech(snap: Mapping[str, Any]) -> Inputs:
    """A legacy ``fintech_sotp`` run from its record: each segment's contribution profit is
    its recorded value over its multiple; net corporate debt and shares follow from the
    recorded equity and value per share. The corporate drag is recomputed, so a rebuild
    that matches the recorded value checks the overhead DCF. Legacy kept no price."""
    mults, corp = cast(dict[str, Any], snap["multiples"]), cast(dict[str, Any], snap["corp_dcf"])
    i: Inputs = {f"{s}_mult": float(mults[s]) for s in FINTECH_SEGMENTS}
    i |= {f"{s}_cp": float(snap[k]) / i[f"{s}_mult"] for s, k in _FINTECH_PARTS.items()}
    for case, seeds in FINTECH_CASES.items():
        i |= {f"{case}:{s}_mult": m for s, m in zip(FINTECH_SEGMENTS, seeds, strict=True)}
    i |= {
        "corp_cost": float(corp["y0"]),
        "corp_growth": float(corp["growth"]),
        "corp_years": int(corp["years"]),
        "corp_terminal_mult": float(corp["terminal_mult"]),
        "derive_ke_capm": 0,
        "ke": float(corp["ke"]),
    }
    equity, parts = (
        float(snap["sotp_equity_m"]),
        sum(float(snap[k]) for k in _FINTECH_PARTS.values()),
    )
    i["net_corp_debt"] = parts + float(snap["corporate_drag_m"]) - equity  # drag kept negative
    i["shares_m"] = equity / float(snap["value_per_share_usd"])
    return i


_OWNER = {  # owner-assumption file key -> FCFF input
    "near_term_op_margin": "near_op_margin",
    "terminal_op_margin": "terminal_op_margin",
    "tax_rate": "tax_rate",
    "terminal_capex_da": "terminal_capex_da",
    "exit_multiple": "exit_multiple",
    "terminal_growth_g": "terminal_growth_g",
    "beta": "beta",
    "cost_of_debt": "cost_of_debt",
    "sbc_pct_near": "near_sbc_pct",
    "sbc_pct_terminal": "terminal_sbc_pct",
    "growth_fade_curvature": "growth_fade_curvature",
    "country_risk_premium": "country_risk_premium",
}
FITTED = ("capex_y1_m", "near_sbc_pct", "terminal_sbc_pct", "da_ratio")
lstsq: Any = np.linalg.lstsq  # Any: the fit arrays come from untyped engine rows


def owner_assumptions(run: Mapping[str, Any], folders: Sequence[Path]) -> dict[str, Any]:
    """The run's owner-assumption block: ``<TICKER>.json`` from a folder whose bytes hash to
    the sha256 the run recorded (any other version of the file is not the run's)."""
    role: Any = cast(dict[str, Any], run["inputs"]).get("owner_assumptions")
    want = cast(dict[str, Any], role).get("sha256") if isinstance(role, dict) else None
    for folder in folders:
        path = folder / f"{run['ticker']}.json"
        if want and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == want:
            block = json.loads(path.read_text("utf-8")).get("redesign")
            return cast(dict[str, Any], block) if isinstance(block, dict) else {}
    return {}


def _overlay(i: Inputs, owner: Mapping[str, Any]) -> Inputs:
    out = dict(i)
    segs = cast(dict[str, dict[str, Any]], owner.get("segments") or {})
    for name, g in segs.items():
        if f"seg:{name}:base" in out:
            out[f"seg:{name}:near"] = float(g["near_term_growth"])
            out[f"seg:{name}:term"] = float(g["terminal_growth"])
    out |= {k: float(owner[o]) for o, k in _OWNER.items() if isinstance(owner.get(o), (int, float))}
    if owner.get("terminal_method"):
        out["terminal_method"] = str(owner["terminal_method"])
    if owner.get("exit_basis"):
        out["terminal_basis"] = str(owner["exit_basis"])
    return out


def _path(i: Inputs, key: str) -> Any:
    return np.array([float(r[key]) for r in fcff(i)["rows"]])


def fit_fcff(run: Mapping[str, Any], i: Inputs) -> Inputs:
    """The FCFF inputs that reproduce what the run recorded: the growth-fade curvature from
    its revenue path, then capex, SBC and D&A (the cash flows are linear in them) from its
    ten cash flows, its value and its bull and bear values. Thirteen equations, four
    unknowns: an exact fit is evidence these were the run's inputs, not a curve fit."""
    snap = cast(dict[str, Any], run["snapshot"])
    revenue = np.array(snap.get("forecast_revenue_M") or [], dtype=float)
    cash = np.array(snap.get("valuation_fcf_M") or [], dtype=float)
    if len(revenue) != YEARS or len(cash) != YEARS:
        raise DcfError("the run recorded no full revenue and cash-flow paths")

    def off(j: Inputs) -> float:
        return float(np.max(np.abs(_path(j, "revenue") - revenue)) / np.max(np.abs(revenue)))

    if off(i) > 1e-12:
        best = min(range(100, 8001), key=lambda c: off({**i, "growth_fade_curvature": c / 1000}))
        i = {**i, "growth_fade_curvature": best / 1000}
        if off(i) > 1e-12:
            raise DcfError(f"no growth fade reproduces the recorded revenue (off {off(i):.2e})")
    scenarios = cast(dict[str, dict[str, Any]], snap.get("scenarios") or {})
    cases = {
        k: float(v)
        for k in ("bull", "bear")
        if isinstance(v := scenarios.get(k, {}).get("fair_value_per_share_usd"), (int, float))
    }
    target = np.array([*cash, float(run["npv_per_share"]), *cases.values()])

    def vec(j: Inputs) -> Any:
        seeds = {"bull": BULL_SEED, "bear": BEAR_SEED}
        moved = [
            fcff(shift("fcff", j, k, {x: j.get(f"{k}:{x}", seeds[k][x]) for x in LEVERS}))
            for k in cases
        ]
        values = [float(fcff(j)["value_per_share"]), *(float(m["value_per_share"]) for m in moved)]
        return np.append(_path(j, "fcf"), values)

    recorded = int(i["consensus_years"])
    for years in [recorded, *(n for n in range(2, YEARS + 1) if n != recorded)]:
        j = {**i, "consensus_years": years}
        for _ in range(3):  # linear in these inputs: one step lands, two confirm
            base = vec(j)
            cols = [vec({**j, k: float(j[k]) + 1.0}) - base for k in FITTED]
            solved = lstsq(np.array(cols).T, target - base, rcond=None)
            step = [float(d) for d in solved[0]]
            j |= {k: float(j[k]) + d for k, d in zip(FITTED, step, strict=True)}
        if float(np.max(np.abs(vec(j) - target) / np.maximum(np.abs(target), 1.0))) <= 1e-10:
            return j
    raise DcfError("no capex, SBC and D&A reproduce the recorded cash flows")


def _fitted(run: Mapping[str, Any], book: Path, owner: Mapping[str, Any]) -> tuple[str, Inputs]:
    engine, got = legacy_inputs(run, book, bridge=True)
    if engine != "fcff":
        raise DcfError("only an FCFF run is fitted")
    return engine, fit_fcff(run, _overlay(got, owner))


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


def _attempts(
    run: Mapping[str, Any], books: list[Path], owner: Mapping[str, Any]
) -> list[tuple[Path | None, str, Callable[[], tuple[str, Inputs]]]]:
    """Ways to rebuild a run, in order. A non-FCFF run rebuilds from its record alone. An
    FCFF run tries each workbook as it stands, with the run's own bridge, then fitted to the
    run's recorded paths."""
    out: list[tuple[Path | None, str, Callable[[], tuple[str, Inputs]]]] = []
    if LEGACY_ENGINE.get(str(run["engine_version"])) != "fcff":
        return [(None, "recorded", partial(legacy_inputs, run, None))]
    for book in books or [None]:
        out += [
            (book, "workbook", partial(legacy_inputs, run, book, bridge=False)),
            (book, "bridged", partial(legacy_inputs, run, book, bridge=True)),
        ]
        if book is not None:
            out.append((book, "fitted", partial(_fitted, run, book, owner)))
    return out


def _gaps(run: Mapping[str, Any], engine: str, inputs: Inputs) -> dict[str, float]:
    """Kernel minus legacy per share: the value, and bull and bear where legacy kept them."""
    out = ENGINES[engine](inputs)
    gaps = {"value": float(out["value_per_share"]) - float(run["npv_per_share"])}
    recorded = cast(dict[str, dict[str, Any]], run["snapshot"].get("scenarios") or {})
    wanted = {k: recorded.get(k, {}).get("fair_value_per_share_usd") for k in ("bull", "bear")}
    if any(isinstance(v, (int, float)) for v in wanted.values()):
        scen = cast(dict[str, dict[str, Any]], value_run(engine, inputs)["scenarios"])
        for k, v in wanted.items():
            if isinstance(v, (int, float)) and scen.get(k, {}).get("value_per_share") is not None:
                gaps[k] = float(scen[k]["value_per_share"]) - float(v)
    return gaps


def _engine(row: Any) -> str:
    return str(json.loads(row["detail_json"])["engine"])


def import_all(
    store: KernelStore,
    conn: Any,
    workbooks: Path | Sequence[Path] | None,
    *,
    on: str,
    tolerance: float = 1e-9,
    assumptions: Sequence[Path] = (),
) -> list[dict[str, Any]]:
    """Import each latest legacy run once: the engine run when it rebuilds the legacy
    value, bull and bear per share within ``tolerance``, else a ``legacy_value`` carry-over
    that says why. A ticker with a kernel model run is left alone; one whose latest run is a
    carry-over is tried again, and a rebuild then supersedes it. ``workbooks`` are the
    folders searched for ``<TICKER>.xlsx`` (and ``redesign/<TICKER>.xlsx``), first match
    first; ``assumptions`` the folders holding the owner-assumption JSON files."""
    folders = [workbooks] if isinstance(workbooks, Path) else list(workbooks or [])
    report: list[dict[str, Any]] = []
    for run_id in legacy.legacy_dcf_latest(conn):
        run = cast(dict[str, Any], legacy.legacy_dcf_run(conn, run_id))
        ticker, version = str(run["ticker"]), run["engine_version"]
        line: dict[str, Any] = {"ticker": ticker, "legacy_run_id": run_id, "version": version}
        existing = latest(store, ticker)
        carried = existing is not None and _engine(existing) == "legacy_value"
        if version in SKIP or run["npv_per_share"] is None or (existing and not carried):
            why = SKIP.get(version) or ("no value" if run["npv_per_share"] is None else "")
            report.append(line | {"status": "skipped", "reason": why or "kernel run exists"})
            continue
        snap = cast(dict[str, Any], run["snapshot"])
        if version in (None, "None") and "cash_M" in snap:  # an unversioned redesign run
            run |= {"engine_version": "redesign_fcff_v1"}
        if version in (None, "None") and snap.get("model") == "fintech_sotp":
            run |= {"engine_version": "fintech_sotp_v1"}
        names = (f"{ticker}.xlsx", f"redesign/{ticker}.xlsx")
        found = [f / n for f in folders for n in names if (f / n).is_file()]
        owner = owner_assumptions(run, assumptions)
        engine, why, inputs, how = "legacy_value", "", _carried(run), ""
        for book, method, build in _attempts(run, found, owner):
            try:
                tried, got = build()
                gaps = _gaps(run, tried, got)
            except (DcfError, KeyError, ValueError, ZeroDivisionError, TypeError) as error:
                why = f"{type(error).__name__}: {error}"
                continue
            if all(
                abs(g) <= tolerance * max(1.0, abs(float(run["npv_per_share"])))
                for g in gaps.values()
            ):
                engine, inputs, why = tried, got, ""
                how = method + (f" from {book}" if book else "")
                break
            worst = max(gaps, key=lambda k: abs(gaps[k]))
            why = f"rebuilt {worst} differs by {gaps[worst]:+.3g} per share"
        if engine == "legacy_value" and not found and snap.get("cash_M") is not None:
            why = f"no {ticker}.xlsx workbook in the folders given"
        source = (
            {
                "kind": "legacy_dcf_run" if engine != "legacy_value" else "legacy_value_carried",
                "legacy_run_id": run_id,
                "legacy_engine": version,
                "inputs_as_of": run.get("valuation_date") or on,
            }
            | ({"why": why} if why else {})
            | ({"rebuilt": how} if how else {})
        )
        if how.startswith("fitted"):
            source["fitted"] = {
                k: inputs[k] for k in (*FITTED, "growth_fade_curvature", "consensus_years")
            }
            source["owner_assumptions_used"] = bool(owner)
        if carried and engine == "legacy_value":  # still no rebuild: keep the one carry-over
            report.append(line | {"status": "skipped", "reason": f"still carried: {why}"})
            continue
        row = save(store, ticker, engine, inputs, on=on, source=source)
        report.append(line | {"status": engine, "kernel": f"[s:{row['id']}]", "reason": why or how})
    store.commit()
    return report
