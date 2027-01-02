"""``dcf.*``: dated DCF and reverse DCF runs, with the editor and sheet export/import.

Owner decision (2026-11-29): full parity with the legacy DCF (``src/dcf``, ``dcf_runs``), the
editor, sheet import and export, and the MELI workbook. This module ports the function, not
the structure: five engines over one flat input set, each run stored as a ``dcf`` series row
(value per share in USD, ``detail_json`` holding the engine, every input, the outputs, the
bull/base/bear scenarios with weights, the market-implied levers and a sensitivity grid). An
edit or a refresh is a new row; nothing is updated in place. Legacy runs were imported once
at the K8 cutover.

Engines (legacy name):
- ``fcff`` (``redesign_fcff_v1``): segment revenue with a convex growth fade, margin ramp over
  the consensus window, D&A and capex ratios, 0.5% working capital, after-tax SBC, an exit
  multiple or perpetuity terminal, CAPM WACC with market-value weights, FX to USD. Margins
  exclude SBC: the engine subtracts it from each year's FCF and from the terminal EBITDA and
  EBIT that an exit multiple applies to. A US depositary share (NVO) adds ``adr_ratio``: value
  per ADR = value per ordinary share in the reporting currency x ADR ratio x FX, as legacy's
  bank model did (legacy FCFF had none).
- ``meli_sotp`` (``meli_platform_sotp_v1``): Commerce + Fintech-payments FCFF plus the credit
  book's FCFE with a Gordon terminal.
- ``platform_fcfe`` (``nu_platform_fcfe_v1``): customers x ARPAC, credit-book capital, FCFE.
- ``holdco_sotp`` (``holdco_sotp_v1``): BN's five-part net asset value.
- ``bank_excess_return`` (``bank_excess_return_v1``): residual income on book equity.
- ``onon_economic_fcff`` (``onon_economic_fcff_v1``): ON's five-year economic FCFF
  (``dcf_onon``), with its own bear/base/bull cases, Gordon grid and stresses.
- ``driver:<archetype>`` (``dcf_drivers``): a forecast from business drivers with its own
  bear/base/bull cases, the terminal policy of the company's class and its checks
  (``dcf_terminal``). ``dcf_archetypes`` holds one for each kind of company: yearly contracts
  (``acv``), segments on one capital base (``capacity_capex``), marketplaces (``take_rate``),
  foundries (``wafer``) and brands that sell through channels (``units_dtc``).
- ``legacy_value``: a legacy run's stored values carried over when its inputs cannot be
  rebuilt to the cent (the K8 import recorded why); edits start a new FCFF run.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import math
import random
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from kernel import dcf_drivers, dcf_exit, dcf_onon, issuers, market
from kernel.dcf_terminal import (
    FADE_YEARS,
    LONG_RUN_G,
    RONIC,
    fade_check,
    fade_range,
    gordon_value,
    growth_check,
    implied_growth,
    terminal_policy,
)
from kernel.store import KernelStore

if TYPE_CHECKING:
    from kernel.facts import ResolvedFact

PUBLISHER = "kernel.dcf"
YEARS = 10
NWC_PCT = 0.005  # of added revenue, where a run states no ``nwc_pct``
M_PER_B = 1000.0
LEVERS = ("growth_near", "growth_term", "margin_near", "margin_term", "exit_multiple", "terminal_g")
BULL_SEED: dict[str, float] = dict(zip(LEVERS, (0.03, 0.01, 0.01, 0.02, 2.0, 0.005), strict=True))
BEAR_SEED = {k: -v for k, v in BULL_SEED.items()}
WEIGHTS = {"bull": 0.25, "base": 0.5, "bear": 0.25}
# The calculation rules a run was made under, kept on it as ``rules`` (none stored: 1). Add an
# entry when a change here would move a rebuilt value, so ``hold`` can name it.
RULES = {
    1: "the rules before they were numbered",
    2: "debt counts commercial paper, and the current part of long-term debt beside a short-term "
    "tag that leaves it out",
    3: "FCFF Perpetuity honors optional KVD ronic, and driver models support per-case ronic "
    "with Bear auto-capped at WACC when Bear incremental ROIC sits below WACC",
    4: "FCFF scenarios damp Year-1 growth/margin shocks to the remaining un-reported stub "
    "quarters when ytd:quarters is 1-3, preserving base value and full Y2-Y10 spread",
}
Inputs = dict[str, Any]


class DcfError(ValueError):
    """An input set the engine cannot value (stated, never repaired)."""


def _fade(near: float, term: float, t: int, n: int, curvature: float = 2.0) -> float:
    """Convex growth fade: year 1 = near, year n = term, front-loaded deceleration."""
    return near if n <= 1 else term + (near - term) * ((n - t) / (n - 1)) ** curvature


def _ramp(near: float, term: float, t: int, n: int) -> float:
    return near if n <= 1 else near + (term - near) * (t - 1) / (n - 1)


def capm(i: Mapping[str, Any], beta_key: str = "beta") -> float:
    f = _nums(i)
    return (
        f["risk_free_rate"]
        + f[beta_key] * f["equity_risk_premium"]
        + f.get("country_risk_premium", 0.0)
    )


def _switched(
    f: Mapping[str, Any],
    switch: str,
    derive: Callable[[], float],
    given: Callable[[], float],
) -> float:
    """``derive`` (CAPM) when the 0/1 ``switch`` input is on, else ``given``."""
    return derive() if f.get(switch) else given()


# --- engines ---------------------------------------------------------------------------------


def _nums(i: Mapping[str, Any]) -> dict[str, float]:
    return {k: float(v) for k, v in i.items() if isinstance(v, (int, float))}


def segments(i: Mapping[str, Any]) -> list[str]:
    return [k.split(":")[1] for k in i if k.startswith("seg:") and k.endswith(":base")]


def fcff_wacc(i: Mapping[str, Any]) -> float:
    """CAPM WACC with market-value weights. Market cap is translated into the reporting currency
    via ``price / (adr_ratio * fx_to_usd)`` so USD quotes always match local-currency debt even
    when ``adr_ratio`` is omitted."""
    f = _nums(i)
    cap = f["price"] * f["diluted_shares_m"]
    traded = f.get("adr_ratio", 1.0) * f.get("fx_to_usd", 1.0)
    if traded > 0:
        cap = cap / traded
    weight = cap / (cap + f["total_debt_m"]) if cap + f["total_debt_m"] > 0 else 1.0
    owners = capm(f)
    return weight * owners + (1 - weight) * f["cost_of_debt"] * (1 - f["tax_rate"])


BASES = ("EV/EBITDA", "EV/Sales", "EV/EBIT", "EV/FCF")
MARGIN_BASES = ("gaap", "ex_sbc")  # after or before stock compensation


def _sbc_rates(i: Mapping[str, Any]) -> tuple[float, float]:
    """The near and terminal stock compensation the model subtracts from the margin: none from a
    ``gaap`` margin, which is already after it. A run that states no basis is read as
    ``ex_sbc``, as it was before the input existed."""
    f, basis = _nums(i), i.get("margin_basis")
    if basis is not None and basis not in MARGIN_BASES:
        raise DcfError(f"unknown margin_basis {basis!r}; one of {', '.join(MARGIN_BASES)}")
    if basis == "gaap":
        return 0.0, 0.0
    return f.get("near_sbc_pct", 0.0), f.get("terminal_sbc_pct", 0.0)


def fcff(i: Mapping[str, Any], *, include_exit: bool = True) -> dict[str, Any]:
    f, names, n = _nums(i), segments(i), YEARS
    tax, curve, steps = f["tax_rate"], f.get("growth_fade_curvature", 2.0), f["consensus_years"] - 1
    seg = {s: f[f"seg:{s}:base"] for s in names}
    near_sbc, term_sbc = _sbc_rates(i)
    nwc = f.get("nwc_pct", NWC_PCT)
    rows: list[dict[str, Any]] = []
    y1_gn_damp = f.get("_y1_gn_damp", 0.0)
    y1_mn_damp = f.get("_y1_mn_damp", 0.0)
    for j in range(n):
        for s in names:
            near, term = f[f"seg:{s}:near"], f[f"seg:{s}:term"]
            g_j = (
                (near - y1_gn_damp)
                if j == 0
                else term + (near - term) * ((n - 1 - j) / (n - 1)) ** curve
            )
            seg[s] = seg[s] * (1 + g_j)
        rev = sum(seg.values())
        ramp = min(1.0, j / steps) if steps > 0 else 1.0
        margin = f["near_op_margin"] + (f["terminal_op_margin"] - f["near_op_margin"]) * ramp
        if j == 0:
            margin -= y1_mn_damp
        ebit, da = rev * margin, rev * f["da_ratio"]
        rows.append({"year": j + 1, "revenue": rev, "ebit": ebit, "da": da})
    d0 = rows[0]["da"]
    capex_da0 = f["capex_y1_m"] / (1.0 if d0 == 0 else d0)
    previous = sum(f[f"seg:{s}:base"] for s in names)
    first_sbc = 0.0
    for j, r in enumerate(rows):
        tcd = f["terminal_capex_da"]
        r["capex"] = r["da"] * (capex_da0 + (tcd - capex_da0) * j / (n - 1))
        sbc = (near_sbc + (term_sbc - near_sbc) * j / (n - 1)) * r["revenue"] * (1 - tax)
        if j == 0:
            first_sbc = sbc
        r["fcf"] = (
            r["ebit"] * (1 - tax) + r["da"] - r["capex"] - (r["revenue"] - previous) * nwc - sbc
        )
        previous = r["revenue"]
    override = f.get("wacc_override")
    wacc = override if override else fcff_wacc(i)
    ke = capm(f)
    last, method, g = rows[-1], i["terminal_method"], f.get("terminal_growth_g", 0.0)

    kvd_perpetuity = False

    def perpetuity() -> tuple[float, float]:
        nonlocal kvd_perpetuity
        if wacc <= g:
            raise DcfError(f"perpetuity needs WACC {wacc:.4f} above terminal growth {g:.4f}")
        raw_ronic = f.get("ronic")
        if raw_ronic is not None and raw_ronic > 0:
            if raw_ronic <= g:
                raise DcfError(
                    f"perpetuity needs RONIC {raw_ronic:.4f} above terminal growth {g:.4f}"
                )
            nopat_post_sbc = (last["ebit"] - term_sbc * last["revenue"]) * (1 - tax)
            tv = gordon_value(nopat_post_sbc, g, wacc, raw_ronic, mid_year=False)
            if tv is None or (nopat_post_sbc > 0 and tv <= 0):
                raise DcfError(
                    f"perpetuity terminal value must be positive for positive NOPAT (WACC {wacc:.4f}, g {g:.4f}, RONIC {raw_ronic:.4f})"
                )
            kvd_perpetuity = True
            return tv, 1.0
        return last["fcf"], (1 + g) / (wacc - g)

    def exit_multiple() -> tuple[float, float]:
        ebit = last["ebit"] - term_sbc * last["revenue"]  # after stock compensation
        metrics: dict[str, float] = dict(
            zip(BASES, (ebit + last["da"], last["revenue"], ebit, last["fcf"]), strict=True)
        )
        return metrics[str(i["terminal_basis"])], f["exit_multiple"]

    metric, multiple = perpetuity() if method == "Perpetuity" else exit_multiple()
    if multiple <= 0:
        raise DcfError("terminal multiple must be positive")
    dated = "valuation_date" in f and "fiscal_year_end" in f
    if dated:
        left = max((f["fiscal_year_end"] - f["valuation_date"]) / dcf_drivers.DAYS, 0.0)
        times: list[float] = [left + k for k in range(n)]
        t_tv: float = left + (n - 1)
    else:
        times = [float(k + 1) for k in range(n)]
        t_tv = float(n)
    if "ytd:fcf_m" in f:
        to_come = [rows[0]["fcf"] - f["ytd:fcf_m"], *(r["fcf"] for r in rows[1:])]
    else:
        to_come = [r["fcf"] for r in rows]
    pv = sum(v / (1 + wacc) ** t for v, t in zip(to_come, times, strict=True))
    pv_tv = metric * multiple / (1 + wacc) ** t_tv
    equity = pv + pv_tv + f["cash_m"] - f["total_debt_m"]
    per_share = equity / f["diluted_shares_m"]
    operating = pv + pv_tv
    share = 0.0 if operating == 0 else pv_tv / operating
    first = rows[0]
    first_rev = first["revenue"]
    guidance_out: dict[str, Any] = {
        "revenue": first_rev,
        "gaap_operating_margin": (first["ebit"] - near_sbc * first_rev) / first_rev,
        "capital_expenditure": first["capex"],
        "free_cash_flow_margin": (first["fcf"] + first_sbc) / first_rev,
    }
    if i.get("margin_basis") != "gaap":
        guidance_out["non_gaap_operating_margin"] = first["ebit"] / first_rev
        guidance_out["adjusted_ebitda_margin"] = (first["ebit"] + first["da"]) / first_rev
    out: dict[str, Any] = {
        # per traded share: ADR ratio x FX (as bank_excess_return)
        "value_per_share": per_share * f.get("adr_ratio", 1.0) * f.get("fx_to_usd", 1.0),
        "value_per_share_reporting": per_share,
        "wacc": wacc,
        "cost_of_equity": ke,
        "growth_fade_curvature": curve,
        "pv_flows_m": pv,
        "pv_terminal_m": pv_tv,
        "operating_value_m": operating,
        "equity_value_m": equity,
        "terminal_share": share,
        "guidance": guidance_out,
        "rows": rows,
        **({"terminal_tv_basis": "kvd_gordon"} if kvd_perpetuity else {}),
    }
    if include_exit and (exit_out := dcf_exit.paid_out_fcff(i, rows, wacc, cost_of_equity=ke)):
        out["exit"] = {"base": exit_out}
    return out


SBC_MATERIAL = 0.01  # of revenue
SBC_ROOM = 0.015  # a margin before stock compensation sits further than this above GAAP


def charges_sbc_twice(margin: float, gaap_margin: float, sbc_pct: float) -> bool:
    """Whether an input margin is at, near or below the GAAP operating margin, which is already
    after stock compensation, although the engine subtracts a material ``sbc_pct``. The room is
    smaller for a small rate, so GAAP plus a 1.2% rate is not itself taken for GAAP."""
    return sbc_pct > SBC_MATERIAL and margin <= gaap_margin + min(SBC_ROOM, 0.75 * sbc_pct)


def charges_no_sbc(margin: float, gaap_margin: float, sbc_pct: float) -> bool:
    """The reverse, for a margin stated as ``gaap``: it is at, near or above the GAAP margin plus
    a material reported ``sbc_pct``, so stock compensation may not be charged at all."""
    room = min(SBC_ROOM, 0.25 * sbc_pct)
    return sbc_pct > SBC_MATERIAL and margin >= gaap_margin + sbc_pct - room


def meli_sotp(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    n, tax = int(f["years"]), f["tax"]
    wacc = _switched(f, "derive_capm", lambda: capm(f, "beta_op"), lambda: f["wacc"])
    ke = _switched(f, "derive_capm", lambda: capm(f, "beta_credit"), lambda: f["credit_ke"])
    comm, fpay, book = f["comm_rev0"], f["fpay_rev0"], f["cb0"]
    op_prev, cap_prev = comm + fpay, f["cap_ratio"] * book
    rows: list[dict[str, Any]] = []
    pv_op = pv_cr = 0.0
    for t in range(1, n + 1):

        def growth(name: str, t: int = t) -> float:
            return _fade(f[f"{name}_g_near"], f[f"{name}_g_term"], t, n)

        def margin(name: str, t: int = t) -> float:
            return _ramp(f[f"{name}_margin_near"], f[f"{name}_margin_term"], t, n)

        comm = comm * (1 + growth("comm"))
        fpay = fpay * (1 + growth("fpay"))
        op_rev = comm + fpay
        ebit = comm * margin("comm") + fpay * margin("fpay")
        capex = op_rev * _ramp(f["capex_pct_near"], f["capex_pct_term"], t, n)
        fcf = ebit * (1 - tax) + op_rev * f["da_pct"] - capex - (op_rev - op_prev) * f["nwc_pct"]
        cbg = _fade(f["cbg_near"], f["cbg_term"], t, n)
        new_book = book * (1 + cbg)
        nimal = _ramp(f["nimal_near"], f["nimal_term"], t, n)
        spread = nimal - f["credit_opex_ratio"]
        credit_ni = (new_book + book) / 2 * spread * (1 - tax)
        capital = f["cap_ratio"] * new_book
        fcfe = credit_ni - (capital - cap_prev)
        pv_op += fcf / (1 + wacc) ** t
        pv_cr += fcfe / (1 + ke) ** t
        rows.append(
            {
                "year": t,
                "commerce_revenue": comm,
                "fintech_revenue": fpay,
                "operating_revenue": op_rev,
                "operating_ebit": ebit,
                "operating_fcff": fcf,
                "credit_book": new_book,
                "credit_net_income": credit_ni,
                "credit_fcfe": fcfe,
            }
        )
        op_prev, book, cap_prev = op_rev, new_book, capital
    last = rows[-1]
    ebitda = last["operating_ebit"] + last["operating_revenue"] * f["da_pct"]
    exit_pv = ebitda * f["op_exit_ebitda_mult"] / (1 + wacc) ** n
    operating = pv_op + exit_pv
    g, roe = f["credit_g_term"], f["credit_terminal_roe"]
    steady = last["credit_net_income"] * (1 + g) * (1 - g / roe) / (ke - g) / (1 + ke) ** n
    credit = pv_cr + steady
    equity = operating + f["net_cash"] + credit
    return {
        "value_per_share": equity / f["shares"],
        "wacc": wacc,
        "credit_ke": ke,
        "operating_ev_m": operating,
        "credit_equity_value_m": credit,
        "equity_value_m": equity,
        "rows": rows,
    }


def platform_fcfe(i: Mapping[str, Any], *, include_exit: bool = True) -> dict[str, Any]:
    f = _nums(i)
    n = int(f["years"])
    ke = _switched(f, "derive_ke_capm", lambda: capm(f), lambda: f["ke"])
    cust, arpac, book, equity = f["cust0"], f["arpac0"], f["cb0"], f["eq0"]
    cap_prev = f["cap_ratio"] * book
    rows: list[dict[str, Any]] = []
    pv = pv_ri = 0.0
    for t in range(1, n + 1):

        def at(name: str, t: int = t) -> float:
            return _ramp(f[f"{name}_near"], f[f"{name}_term"], t, n)

        cust = cust * (1 + at("custg"))
        arpac = arpac * (1 + at("arpacg"))
        rev = cust * f["activity"] * arpac * 12.0
        gp = rev * at("gpm")
        ni = (gp - rev * at("opex")) * (1 - f["tax"])
        book = book * (1 + at("cbg"))
        capital = f["cap_ratio"] * book
        fcfe = ni - (capital - cap_prev)
        pv += fcfe / (1 + ke) ** t
        pv_ri += (ni - ke * equity) / (1 + ke) ** t
        equity = equity + ni
        rows.append(
            {
                "year": t,
                "customers_m": cust,
                "arpac": arpac,
                "revenue": rev,
                "gross_profit": gp,
                "net_income": ni,
                "credit_book": book,
                "fcfe": fcfe,
            }
        )
        cap_prev = capital
    last, df, g = rows[-1], 1 / (1 + ke) ** n, f["g_term"]
    steady = last["net_income"] * (1 + g) * (1 - g / f["terminal_roe"]) / (ke - g) * df
    value = pv + steady
    steady_excess = (last["net_income"] / equity - ke) * equity / (ke - g) * df
    residual = f["eq0"] + pv_ri + steady_excess
    by_pe = (last["net_income"] * f["exit_pe"] * df + pv) / f["shares"]
    out: dict[str, Any] = {
        "value_per_share": value / f["shares"],
        "ke": ke,
        "equity_value_m": value,
        "value_per_share_residual_income": residual / f["shares"],
        "value_per_share_exit_pe": by_pe,
        "rows": rows,
    }
    if include_exit and (exit_out := dcf_exit.paid_out_fcfe(i, rows, cost_of_equity=ke)):
        out["exit"] = {"base": exit_out}
    return out


def holdco_sotp(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    millions = f.get("m_per_b", M_PER_B)
    carry = f["carry_accrued_gross"] * f["carry_legacy_margin"] * (1 - f["carry_haircut"])
    parts = {
        "asset_management_b": f["bam_fre"] * f["fre_mult"] * f["bn_own"],
        "carry_b": (carry + f["carry_future_net_annual"] * f["carry_future_mult"])
        * (1 - f["carry_tax"]),
        "insurance_b": f["bws_de"] * f["bws_mult"],
        "invested_capital_b": f["ic_listed"] + f["ic_private"] * (1 - f["ic_re_haircut"]),
        "corporate_b": -(f["corp_recourse_debt"] + f["corp_preferred"] + f["corp_overhead_pv"]),
    }
    equity = sum(parts.values())
    return {
        "value_per_share": equity * millions / f["shares_m"],
        "sotp_equity_b": equity,
        **parts,
        "rows": [{"part": k, "value_b": v} for k, v in parts.items()],
    }


def bank_excess_return(i: Mapping[str, Any]) -> dict[str, Any]:
    f = _nums(i)
    n, ke = int(f["years"]), capm(f)
    book, ea, equity = f["book"], f["earning_assets"], f["equity"]
    rows: list[dict[str, Any]] = []
    pv = 0.0
    for t in range(1, n + 1):

        def at(name: str, t: int = t) -> float:
            return _ramp(f[f"{name}_near"], f[f"{name}_term"], t, n)

        new_book = book * (1 + at("g"))
        avg_book, new_ea = (new_book + book) / 2, new_book * f["ea_mult"]
        nii = at("nim") * (new_ea + ea) / 2
        fees = at("fee") * avg_book
        ni = (nii - at("cor") * avg_book + fees - at("eff") * (nii + fees)) * (1 - f["tax"])
        new_equity = equity + ni * (1 - at("pay"))
        roe = ni / ((new_equity + equity) / 2)
        pv += (roe - ke) * equity / (1 + ke) ** t
        rows.append(
            {
                "year": t,
                "book": new_book,
                "net_interest_income": nii,
                "net_income": ni,
                "equity": new_equity,
                "roe": roe,
            }
        )
        book, ea, equity = new_book, new_ea, new_equity
    terminal = (rows[-1]["roe"] - ke) * equity / (ke - f["g_terminal"]) / (1 + ke) ** n
    total = f["equity"] + pv + terminal
    per_share = total / f["shares"]
    return {
        "value_per_share": per_share * f["adr_ratio"] * f["fx_to_usd"],
        "value_per_share_reporting": per_share,
        "ke": ke,
        "rows": rows,
    }


FINTECH_SEGMENTS = ("lending", "fs", "tech")
FINTECH_CASES = {"bear": (5.0, 9.0, 10.0), "bull": (9.0, 18.0, 18.0)}  # legacy scenario multiples


def fintech_sotp(i: Mapping[str, Any]) -> dict[str, Any]:
    """SoFi-style hybrid sum of the parts (legacy ``fintech_sotp_v1``): each segment's
    contribution profit times its multiple, less a tapering DCF of corporate overhead and
    net corporate debt. Bear and bull change the three multiples (legacy's own cases)."""
    f = _nums(i)
    ke = _switched(
        f,
        "derive_ke_capm",
        lambda: f["risk_free_rate"] + f["beta"] * f["equity_risk_premium"],
        lambda: f["ke"],
    )
    n, g = int(f["corp_years"]), f["corp_growth"]
    pv = sum(f["corp_cost"] * (1 + g) ** t / (1 + ke) ** t for t in range(1, n + 1))
    corp_n = f["corp_cost"] * (1 + g) ** n
    tail = corp_n * f["corp_terminal_mult"] / (1 + ke) ** n
    drag = pv + tail

    def value(mults: list[float]) -> tuple[float, list[float]]:
        parts = [f[f"{s}_cp"] * m for s, m in zip(FINTECH_SEGMENTS, mults, strict=True)]
        return (parts[0] + parts[1] + parts[2] - drag - f["net_corp_debt"]), parts

    equity, parts = value([f[f"{s}_mult"] for s in FINTECH_SEGMENTS])
    own: dict[str, float] = {}
    for case, seeds in FINTECH_CASES.items():
        mults = [f.get(f"{case}:{s}_mult", m) for s, m in zip(FINTECH_SEGMENTS, seeds, strict=True)]
        own[case] = value(mults)[0] / f["shares_m"]
    return {
        "value_per_share": equity / f["shares_m"],
        "sotp_equity_m": equity,
        **{f"{s}_value_m": p for s, p in zip(FINTECH_SEGMENTS, parts, strict=True)},
        "corporate_drag_m": drag,
        "scenarios": own,
        "rows": [{"part": s, "value_m": p} for s, p in zip(FINTECH_SEGMENTS, parts, strict=True)],
    }


# --- scenarios, levers, sensitivity ----------------------------------------------------------


def _add(i: Inputs, keys: tuple[str, ...], delta: float) -> None:
    for key in keys:
        i[key] = float(i[key]) + delta


def shift(engine: str, base: Mapping[str, Any], which: str, d: Mapping[str, Any]) -> Inputs:
    """Base inputs moved by one scenario under the legacy lever mapping for its engine."""
    i: Inputs = dict(base)
    if engine == "holdco_sotp":  # legacy: bull drops the haircuts, bear credits no carry or RE
        if which == "bull":
            i |= {"carry_haircut": 0.0, "ic_re_haircut": 0.0}
        else:
            i |= {"carry_accrued_gross": 0.0, "carry_future_net_annual": 0.0, "ic_private": 0.0}
        return i
    gn, gt, mn, mt, em, tg = (float(d.get(k, 0.0)) for k in LEVERS)
    room = i.get("rate_room", 0.01)  # how far the growth stays under the rate and the return
    if engine == "fcff":
        names = segments(i)
        _add(i, tuple(f"seg:{s}:near" for s in names), gn)
        _add(i, tuple(f"seg:{s}:term" for s in names), gt)
        _add(i, ("near_op_margin",), mn)
        _add(i, ("terminal_op_margin",), mt)
        # YTD stub actualization: when 1-3 quarters are already reported, damp ONLY the Year-1
        # scenario shock to the un-reported stub fraction while preserving full Y2-Y10 spread.
        raw_q = i.get("ytd:quarters")
        q = (
            round(float(raw_q))
            if isinstance(raw_q, (int, float)) and not isinstance(raw_q, bool)
            else 0
        )
        if q in (1, 2, 3):
            stub = (4 - q) / 4.0
            i["_y1_gn_damp"] = gn * (1.0 - stub)
            raw_cy = i.get("consensus_years")
            steps_y = (
                int(raw_cy) - 1
                if isinstance(raw_cy, (int, float)) and not isinstance(raw_cy, bool)
                else 1
            )
            active_m_delta = mn if steps_y > 0 else mt
            i["_y1_mn_damp"] = active_m_delta * (1.0 - stub)
        else:
            i.pop("_y1_gn_damp", None)
            i.pop("_y1_mn_damp", None)
        if i.get("exit_multiple") is not None:
            _add(i, ("exit_multiple",), em)
        if i.get("exit_multiple_y5") is not None:
            _add(i, ("exit_multiple_y5",), em)
        _add(i, ("terminal_growth_g",), tg)
    elif engine == "meli_sotp":
        _add(i, ("comm_g_near", "fpay_g_near", "cbg_near"), gn)
        _add(i, ("comm_g_term", "fpay_g_term", "cbg_term"), gt)
        _add(i, ("comm_margin_near", "fpay_margin_near", "nimal_near"), mn)
        _add(i, ("comm_margin_term", "fpay_margin_term", "nimal_term"), mt)
        i["op_exit_ebitda_mult"] = max(1.0, float(i["op_exit_ebitda_mult"]) + em)
        _add(i, ("credit_g_term", "g_term"), tg)
    elif engine == "platform_fcfe":
        _add(i, ("custg_near", "arpacg_near"), gn)
        _add(i, ("custg_term", "arpacg_term"), gt)
        _add(i, ("gpm_near",), mn)
        _add(i, ("gpm_term",), mt)
        # The scenario multiple lever moves terminal ROE; the exit P/E cross-check stays fixed.
        i["terminal_roe"] = float(i["terminal_roe"]) + em / i.get("points", 100.0)
        ke = _switched(i, "derive_ke_capm", lambda: capm(i), lambda: float(i["ke"]))
        i["g_term"] = min(float(i["g_term"]) + tg, ke - room)
        i["terminal_roe"] = max(float(i["terminal_roe"]), float(i["g_term"]) + room)
    elif engine == "bank_excess_return":
        _add(i, ("g_near",), gn)
        _add(i, ("g_term",), gt)
        _add(i, ("nim_near",), mn)
        _add(i, ("nim_term",), mt)
        _add(i, ("exit_pe",), em)
        _add(i, ("g_terminal",), tg)
    return i


@dataclass(frozen=True)
class Lever:
    """A market-implied input: solve ``x`` so the model value equals the price."""

    key: str
    label: str
    unit: str
    base: Callable[[Inputs], Any]
    apply: Callable[[Inputs, Any], Inputs]
    bounds: tuple[Any, Any]
    report: Callable[[Inputs, Any], Any] | None = None


def _set(key: str) -> Callable[[Inputs, Any], Inputs]:
    return lambda i, x: {**i, key: x}


def _cagr5(i: Inputs, x: Any) -> Any:
    shifted = shift("fcff", i, "lever", {"growth_near": x})
    base = sum(float(i[f"seg:{s}:base"]) for s in segments(i))
    year5 = fcff(shifted)["rows"][4]["revenue"]
    return (year5 / base) ** 0.2 - 1 if base > 0 and year5 > 0 else None


def _cagr5_base(i: Inputs) -> Any:
    got = _cagr5(i, 0.0)
    return 0.0 if got is None else got


def _onon_growth_base(i: Inputs) -> float:
    total = 1.0
    for y in range(1, 6):
        total = total * (1 + float(i[f"base_growth_{y}"]))
    return total**0.2 - 1


def _driver_levers(engine: str) -> tuple[Lever, ...]:
    contracts = engine == "driver:acv"
    return (
        Lever(
            "core_expansion_shift" if contracts else "growth_shift",
            f"Implied shift in the base {'core expansion path' if contracts else 'growth paths'}",
            "pct",
            lambda i: 0.0,
            dcf_drivers.growth_lever,
            (-0.10, 0.10),
        ),
        Lever(
            "exit_multiple",
            "Implied exit multiple",
            "turns",
            lambda i: float(i["base:exit_multiple"]),
            _set("base:exit_multiple"),
            (0.5, 75.0),
        ),
    )


LEVER_SETS: dict[str, tuple[Lever, ...]] = {
    "fcff": (
        Lever(
            "revenue_cagr_5y",
            "Implied 5-year revenue CAGR",
            "pct",
            _cagr5_base,
            lambda i, x: shift("fcff", i, "lever", {"growth_near": x}),
            (-0.60, 1.00),
            _cagr5,
        ),
        Lever(
            "exit_multiple",
            "Implied exit multiple",
            "turns",
            lambda i: float(i["exit_multiple"]),
            _set("exit_multiple"),
            (0.5, 75.0),
        ),
    ),
    "meli_sotp": (
        Lever(
            "op_exit_ebitda_mult",
            "Implied operating exit EBITDA multiple",
            "turns",
            lambda i: float(i["op_exit_ebitda_mult"]),
            _set("op_exit_ebitda_mult"),
            (1.0, 75.0),
        ),
    ),
    "platform_fcfe": (
        Lever(
            "joint_growth_shift",
            "Implied joint customer / ARPAC near-growth shift",
            "pct",
            lambda i: 0.0,
            lambda i, x: {
                **i,
                "custg_near": float(i["custg_near"]) + x,
                "arpacg_near": float(i["arpacg_near"]) + x,
            },
            (-0.5, 0.5),
        ),
        Lever(
            "terminal_roe",
            "Implied terminal ROE",
            "pct",
            lambda i: float(i["terminal_roe"]),
            _set("terminal_roe"),
            (0.0, 1.0),
        ),
    ),
    "holdco_sotp": (),
    "bank_excess_return": (),  # legacy drew no reverse for the bank lens
    "fintech_sotp": (),  # legacy's reverse is the closed-form segment residual
    "onon_economic_fcff": (
        Lever(
            "constant_growth_5y",
            "Implied constant 5-year revenue growth",
            "pct",
            _onon_growth_base,
            dcf_onon.growth_lever,
            (0.0, 0.30),
        ),
        Lever(
            "ebitda_margin_shift",
            "Implied shift in the five base EBITDA margins",
            "pct",
            lambda i: 0.0,
            dcf_onon.margin_lever,
            (-0.10, 0.05),
        ),
    ),
    **{name: _driver_levers(name) for name in dcf_drivers.ENGINES},
}
TERMINAL_G = Lever(
    "terminal_growth_g",
    "Implied terminal growth (g)",
    "pct",
    lambda i: float(i["terminal_growth_g"]),
    _set("terminal_growth_g"),
    (-0.05, 0.10),
)


def onon(i: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return dcf_onon.onon(i)
    except ValueError as error:
        raise DcfError(str(error)) from error


def driver(engine: str) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    def valued(i: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return dcf_drivers.ENGINES[engine](i)
        except ValueError as error:
            raise DcfError(str(error)) from error

    return valued


def legacy_value(i: Mapping[str, Any]) -> dict[str, Any]:
    """A carried-over legacy run: its stored base, bull and bear values, no model."""
    if not isinstance(i.get("value_per_share"), (int, float)):
        raise DcfError("a carried-over legacy run needs its value_per_share")
    cases = {k: i.get(k) for k in ("bear", "bull")}
    own = {k: float(v) if isinstance(v, (int, float)) else None for k, v in cases.items()}
    return {"value_per_share": float(i["value_per_share"]), "scenarios": own}


ENGINES: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    "fcff": fcff,
    "meli_sotp": meli_sotp,
    "platform_fcfe": platform_fcfe,
    "holdco_sotp": holdco_sotp,
    "bank_excess_return": bank_excess_return,
    "fintech_sotp": fintech_sotp,
    "onon_economic_fcff": onon,
    "legacy_value": legacy_value,
    **{name: driver(name) for name in dcf_drivers.ENGINES},
}


def value_of(engine: str, i: Mapping[str, Any]) -> float | None:
    """The value per share of a run's inputs, or None where the model cannot give one."""
    try:
        if engine in dcf_drivers.ENGINES:
            got = dcf_drivers.value(engine, i)
        elif engine == "fcff":
            got = fcff(i, include_exit=False)["value_per_share"]
        elif engine == "platform_fcfe":
            got = platform_fcfe(i, include_exit=False)["value_per_share"]
        else:
            got = ENGINES[engine](i)["value_per_share"]
        got = float(got)
    except (DcfError, KeyError, ZeroDivisionError, OverflowError, ValueError):
        return None
    return got if math.isfinite(got) else None


STEPS = 16  # Illinois steps: a linear lever lands in one, a curved one in a few


def solve(engine: str, i: Inputs, lever: Lever, price: float) -> dict[str, Any]:
    """Illinois regula falsi on a bracketed, monotone lever, stopped once the value is within
    1e-6 of the price; an unbracketed price is ``unreachable``."""
    a, b = (float(x) for x in lever.bounds)
    if lever.key == "terminal_roe":
        a = max(float(i["g_term"]) + 0.01, 0.01)
    out: dict[str, Any] = {
        "id": lever.key,
        "label": lever.label,
        "unit": lever.unit,
        "base_value": lever.base(i),
        "implied_value": None,
    }
    low, high = value_of(engine, lever.apply(i, a)), value_of(engine, lever.apply(i, b))
    if low is None or high is None:
        return out | {"status": "unavailable"}
    if not min(low, high) <= price <= max(low, high):
        return out | {"status": "unreachable"}
    fa, fb, side, x, status = low - price, high - price, 0, a, "unconverged"
    for _ in range(STEPS):
        x = (a + b) / 2 if fb == fa else (a * fb - b * fa) / (fb - fa)
        got = value_of(engine, lever.apply(i, x))
        if got is None:
            return out | {"status": "unavailable"}
        fx = got - price
        if abs(fx) <= 1e-6 * max(abs(price), 1.0):
            status = "solved"
            break
        if fx * fb > 0:  # x replaces b
            b, fb, fa, side = x, fx, fa / 2 if side == -1 else fa, -1
        else:
            a, fa, fb, side = x, fx, fb / 2 if side == 1 else fb, 1
    return out | {"implied_value": lever.report(i, x) if lever.report else x, "status": status}


def residuals(
    engine: str, i: Mapping[str, Any], out: Mapping[str, Any], price: Any
) -> list[dict[str, Any]]:
    """Legacy bridge residuals: what the market pays for the contested part."""

    def item(key: str, label: str, unit: str, base: Any, implied: Any) -> dict[str, Any]:
        return {"id": key, "label": label, "unit": unit, "base_value": base} | {
            "implied_value": implied,
            "status": "solved",
        }

    if engine == "meli_sotp":
        implied = price * float(i["shares"]) - out["operating_ev_m"] - float(i["net_cash"])
        return [
            item(
                "implied_credit_equity_value",
                "Market-implied credit equity value",
                "usd_m",
                out["credit_equity_value_m"],
                implied,
            )
        ]
    if engine == "holdco_sotp":
        floor = out["asset_management_b"] + out["insurance_b"] + out["corporate_b"]
        implied = price * float(i["shares_m"]) / 1000.0 - floor - float(i["ic_listed"])
        modeled = out["carry_b"] + float(i["ic_private"]) * (1 - float(i["ic_re_haircut"]))
        return [
            item(
                "implied_carry_private_re_value",
                "Market-implied carry + private / real-estate value",
                "usd_b",
                modeled,
                implied,
            )
        ]
    if engine == "fintech_sotp":
        parts = [out[f"{s}_value_m"] for s in FINTECH_SEGMENTS]
        subtotal = parts[0] + parts[1] + parts[2]
        cp = float(i["lending_cp"]) + float(i["fs_cp"]) + float(i["tech_cp"])
        implied = price * float(i["shares_m"]) + out["corporate_drag_m"] + float(i["net_corp_debt"])
        return [
            item(
                "implied_segment_value",
                "Market-implied segment value",
                "usd_m",
                subtotal,
                implied,
            ),
            item(
                "implied_blended_ev_cp",
                "Market-implied blended EV / contribution profit",
                "turns",
                subtotal / cp,
                implied / cp,
            ),
        ]
    return []


def grid(engine: str, i: Inputs) -> dict[str, Any] | None:
    """Value per share over discount rate +/-1.5% and terminal multiple +/-3 (FCFF only,
    as legacy drew it; a driver model has its own, other engines show their scenario range)."""
    if engine in dcf_drivers.ENGINES:
        return dcf_drivers.grid(engine, i)
    if engine != "fcff":
        return None
    if i.get("exit_multiple") is None:
        return None
    wacc = fcff_wacc(i)
    steps = (-0.015, -0.01, -0.005, 0.0, 0.005, 0.01, 0.015)
    mults = [float(i["exit_multiple"]) + d for d in (-3, -2, -1, 0, 1, 2, 3)]
    rows = []
    for m in mults:
        row = []
        for d in steps:
            moved = {
                **i,
                "terminal_method": "Exit multiple",
                "exit_multiple": m,
                "wacc_override": wacc + d,
            }
            row.append(value_of(engine, moved))
        rows.append(row)
    return {"wacc_axis": [wacc + d for d in steps], "multiple_axis": mults, "values": rows}


MC_SD = {"cagr": 0.012, "margin": 0.015, "wacc": 0.005, "exit": 1.5}  # legacy floors


def monte_carlo(
    i: Inputs, price: float | None, trials: int = 1000, seed: int = 7
) -> dict[str, Any] | None:
    """The legacy workbook's live simulation, run on the full FCFF engine: normal draws on
    revenue growth (a parallel near/terminal shift), terminal margin, WACC and the exit
    multiple, clipped as the sheet clipped them. Seeded, so a stored run reproduces."""
    if i.get("terminal_method") == "Perpetuity" or i.get("exit_multiple") is None:
        return None
    rng, sd = random.Random(seed), {k: float(i.get(f"mc_sd:{k}", v)) for k, v in MC_SD.items()}
    names, wacc = segments(i), fcff_wacc(i)
    values: list[float] = []
    for _ in range(trials):
        g = max(-0.05, rng.gauss(0.0, sd["cagr"]))
        moved: Inputs = {
            **i,
            "wacc_override": min(0.16, max(0.05, rng.gauss(wacc, sd["wacc"]))),
            "terminal_op_margin": max(
                0.02, rng.gauss(float(i["terminal_op_margin"]), sd["margin"])
            ),
            "exit_multiple": min(24.0, max(5.0, rng.gauss(float(i["exit_multiple"]), sd["exit"]))),
        }
        for s in names:
            moved[f"seg:{s}:near"] = float(i[f"seg:{s}:near"]) + g
            moved[f"seg:{s}:term"] = float(i[f"seg:{s}:term"]) + g
        if (v := value_of("fcff", moved)) is not None:
            values.append(v)
    if not values:
        return None
    values.sort()

    def pct(p: float) -> float:
        return values[min(len(values) - 1, int(p * len(values)))]

    mean = sum(values) / len(values)
    out: dict[str, Any] = {
        "trials": len(values),
        "seed": seed,
        "sd": sd,
        "mean": mean,
        "median": pct(0.5),
        "sd_value": (sum((v - mean) ** 2 for v in values) / max(1, len(values) - 1)) ** 0.5,
        "percentiles": {str(p): pct(p / 100) for p in (5, 10, 25, 50, 75, 90, 95)},
    }
    if price:
        out |= {
            "p_undervalued": sum(v > price for v in values) / len(values),
            "p_upside_20": sum(v > price * 1.2 for v in values) / len(values),
        }
    return out


def run(
    engine: str, inputs: Mapping[str, Any], price: float | None = None, *, full: bool = True
) -> dict[str, Any]:
    """Value, scenarios, levers and grid for one input set (pure). ``price`` is the market
    price the levers solve to; the inputs' own ``price`` (FCFF WACC weights) is kept. With ``full=False``, skips bull/bear shifts, sensitivity grid and Monte Carlo."""
    if engine not in ENGINES:
        raise DcfError(f"unknown engine {engine!r}")
    i: Inputs = dict(inputs)
    out = ENGINES[engine](i)
    raw = {k: float(i.get(f"weight:{k}", v)) for k, v in WEIGHTS.items()}
    total = sum(raw.values())
    valid = total > 0 and min(raw.values()) >= 0
    weights = {k: raw[k] / total for k in WEIGHTS} if valid else dict(WEIGHTS)
    scenarios: dict[str, Any] = {"base": {"value_per_share": out["value_per_share"]}}
    own = cast(dict[str, Any], out.pop("scenarios", {}))  # an engine's own cases
    scenarios |= {k: {"value_per_share": v} for k, v in own.items() if k != "base"}
    for which, seed in () if own or not full else (("bull", BULL_SEED), ("bear", BEAR_SEED)):
        deltas = {k: float(i.get(f"{which}:{k}", seed[k])) for k in LEVERS}
        shifted = shift(engine, i, which, deltas)
        if engine in ("fcff", "platform_fcfe") and "exit" in out:
            try:
                case_out = ENGINES[engine](shifted)
            except (ValueError, ZeroDivisionError, OverflowError):
                moved = None
            else:
                moved = float(case_out["value_per_share"])
                if not math.isfinite(moved):
                    moved = None
                exits = case_out.get("exit")
                if exits:
                    out["exit"][which] = exits["base"]
        else:
            moved = value_of(engine, shifted)
        scenarios[which] = {"value_per_share": moved, "deltas": deltas}
    if full and all(s["value_per_share"] is not None for s in scenarios.values()):
        scenarios["expected"] = sum(weights[k] * scenarios[k]["value_per_share"] for k in WEIGHTS)
    quoted = i.get("price")
    market = price if price is not None else (float(quoted) if quoted else None)
    chosen = LEVER_SETS.get(engine, ())
    if engine == "fcff" and i["terminal_method"] == "Perpetuity":
        g_hi = min(0.10, float(out["wacc"]) - 0.0025)
        chosen = (chosen[0], dataclasses.replace(TERMINAL_G, bounds=(-0.05, g_hi)))
    levers: list[dict[str, Any]] = []
    if market:
        levers = [solve(engine, i, lever, market) for lever in chosen]
        levers += residuals(engine, i, out, market)
    sensitivity = out.pop("grid", None)
    if sensitivity is None and full:
        sensitivity = grid(engine, i)
    ranked: dict[str, Any] = {}
    if engine in dcf_drivers.ENGINES and full:
        ranked["sensitivity"] = dcf_drivers.ranking(engine, i)
    return {
        "engine": engine,
        "inputs": i,
        "outputs": out,
        "scenarios": scenarios,
        "weights": weights,
        "levers": levers,
        "grid": sensitivity,
        "monte_carlo": monte_carlo(i, market) if engine == "fcff" and full else None,
        **ranked,
    }


def case_values(engine: str, i: Mapping[str, Any]) -> dict[str, float | None]:
    """The bear, base and bull value per share alone, without the solves and grids of ``run``."""
    held = cast(dict[str, Any], run(engine, i, full=False)["scenarios"])
    out = {k: v["value_per_share"] for k, v in held.items() if k in WEIGHTS}
    for case, seed in (("bull", BULL_SEED), ("bear", BEAR_SEED)):
        if case not in out:
            deltas = {k: i.get(f"{case}:{k}", seed[k]) for k in LEVERS}
            out[case] = value_of(engine, shift(engine, i, case, deltas))
    return out


DRIFT_ROOM = 1e-6  # of a value: more than the noise of the arithmetic


def engine_drift(row: sqlite3.Row) -> dict[str, Any] | None:
    """Where today's engine gives another value than a stored run holds, for the run's own
    inputs: both values of each case, with the change in the base case. None when it gives the
    run back. An engine fix never moves a stored run, so the reader must hear of it."""
    detail = json.loads(row["detail_json"])
    held = cast(dict[str, Any], detail.get("scenarios") or {})
    cases = {c: cast(dict[str, Any], held.get(c) or {}).get("value_per_share") for c in WEIGHTS}
    stored = {k: float(v) for k, v in (cases | {"base": row["value"]}).items() if v is not None}
    today: dict[str, float | None] = dict.fromkeys(stored)
    with contextlib.suppress(KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        got = case_values(str(detail["engine"]), cast(Inputs, detail["inputs"]))
        today = {k: got[k] for k in stored}
    moved = {
        k: [v, today[k]]
        for k, v in stored.items()
        if (x := today[k]) is None or abs(x - v) > DRIFT_ROOM * max(1.0, abs(v))
    }
    if not moved:
        return None
    base, now = stored.get("base"), today.get("base")
    why = "an earlier version of the engine made this run; kernel dcf refresh values it again"
    if None in today.values():
        why = "today's engine cannot value the inputs of this run"
    change = now / base - 1 if base and now is not None else None
    return {"moved": moved, "change": change, "why": why}


# --- storage ---------------------------------------------------------------------------------


def terminal_checks(detail: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a stored run's exit multiple assumes, from its own figures: nothing is revalued and
    the run is not changed. A driver run holds its checks. An FCFF run states no return on new
    capital, long-run growth or fade, so the ``dcf_terminal`` defaults stand in and are named in
    ``assumed``. None for a run without an exit value (a perpetuity, another engine)."""
    engine, i = str(detail.get("engine")), cast(Inputs, detail.get("inputs") or {})
    out = cast(dict[str, Any], detail.get("outputs") or {})
    policy = terminal_policy(i.get("company_class"))
    keys = ("implied_g", "fade_low", "fade_high", "implied_g_check", "fade_check")
    if engine in dcf_drivers.ENGINES:
        held = {k: cast(dict[str, Any], out.get(k) or {}).get("base") for k in keys}
        multiple = i.get("base:exit_multiple")
        return held | {"exit_multiple": multiple, "policy": policy.primary, "assumed": {}}
    rows = cast(list[dict[str, Any]], out.get("rows") or [])
    exit_run = i.get("terminal_method") != "Perpetuity" and i.get("terminal_basis") == BASES[0]
    if engine != "fcff" or not exit_run or len(rows) < 2:
        return None
    f, wacc = _nums(i), float(out["wacc"])
    sbc = _sbc_rates(i)

    def profit(row: Mapping[str, Any], year: int) -> float:
        rate = sbc[0] + (sbc[1] - sbc[0]) * (year - 1) / (YEARS - 1)
        return float(row["ebit"]) - rate * float(row["revenue"])  # after stock compensation

    (prior, last), n = rows[-2:], len(rows)
    ebit, before = profit(last, n), profit(prior, n - 1)
    metric, nopat = ebit + float(last["da"]), ebit * (1 - f["tax_rate"])
    given = {"ronic": RONIC, "long_run_g": LONG_RUN_G, "fade_years": FADE_YEARS}
    assumed = {k: v for k, v in given.items() if k not in f}
    ronic, long_run_g, years = (f.get(k, v) for k, v in given.items())
    implied = implied_growth(metric * f["exit_multiple"], nopat, wacc, ronic, mid_year=False)
    growth = float(last["revenue"]) / float(prior["revenue"]) - 1
    profit_growth = ebit / before - 1 if before > 0 else growth
    low, high = fade_range(
        nopat, growth, profit_growth, long_run_g, years, wacc, ronic, metric, mid_year=False
    )
    return {
        "implied_g": implied,
        "fade_low": low,
        "fade_high": high,
        "implied_g_check": growth_check(implied, f["risk_free_rate"]),
        "fade_check": fade_check(f["exit_multiple"], low, high),
        "exit_multiple": f["exit_multiple"],
        "policy": policy.primary,
        "assumed": assumed,
    }


def save(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: Mapping[str, Any],
    *,
    on: str,
    source: Mapping[str, Any],
    price_cite: str | None = None,
    rules: int | None = None,
    enforce_gate: bool = True,
) -> sqlite3.Row:
    """Store one dated run. ``source`` says where the inputs came from (an owner edit, a sheet,
    a legacy run); identical inputs on the same date return the stored run. ``rules`` names the
    ``RULES`` its reported facts were read under; an edit or a reprice keeps those of its base.
    When ``enforce_gate`` is True (default), the insert is wrapped in a savepoint and rolled back
    if ``dcf_check.check_run`` reports any blocking defect."""
    ticker = issuers.kernel_ticker(ticker)
    if rules is None:
        base = latest(store, ticker)
        rules = max(RULES) if base is None else _rules(json.loads(base["detail_json"] or "{}"))
    try:
        terminal_policy(inputs.get("company_class"))
        spec = dcf_drivers.load_spec(ticker) if engine in dcf_drivers.ENGINES else None
        if spec is not None:
            dcf_drivers.spec_check(spec, engine, inputs)
    except ValueError as error:
        raise DcfError(str(error)) from error
    result, source = run(engine, inputs), dict(source)
    if (currency := _quote_currency(store, source, price_cite)) != "USD":
        source["quote_currency"] = currency
    whole = {**result, "source": source, "price_cite": price_cite, "rules": rules}
    if engine in dcf_drivers.ENGINES:
        from kernel import dcf_history

        whole["history"] = dcf_history.model_history(
            store,
            ticker,
            engine,
            inputs,
            on=on,
            spec=spec,
            outputs=result["outputs"],
        )
    fresh = json.loads(json.dumps(whole, default=float))
    key = f"dcf:{ticker}:{engine}"
    for row in store.series(key, start=on, end=on):
        stored = json.loads(row["detail_json"] or "{}")
        same = (stored.get("inputs"), stored.get("source")) == (fresh["inputs"], fresh["source"])
        if same and _rules(stored) == rules:
            return row
    value = result["outputs"]["value_per_share"]
    if (steps := _changes(store, ticker, fresh, value, on)) is not None:
        fresh["changes"] = steps
    own = not store.in_transaction
    if own:
        store.begin()
    sp = "dcf_save_gate"
    store.savepoint(sp)
    try:
        row_id = store.add_series(
            [
                {
                    "series_key": key,
                    "ticker": ticker,
                    "kind": "dcf",
                    "observed_on": on,
                    "period_end": None,
                    "value": value,
                    "unit": "per_share",
                    "currency": currency,
                    "publisher": PUBLISHER,
                    "detail_json": json.dumps(fresh, sort_keys=True),
                    "captured_at": dt.datetime.now(dt.UTC).isoformat(timespec="microseconds"),
                    "supersedes_id": None,
                }
            ]
        )[0]
        row = store.series_by_id([row_id])[0]
        if enforce_gate:
            from kernel import dcf_check

            report = dcf_check.check_run(store, row, on=on)
            save_blocks = [b for b in report.blocks if b.id in dcf_check.SAVE_GATE_IDS]
            if save_blocks:
                raise DcfError(
                    f"{ticker}: blocked by DCF gate: {'; '.join(str(b) for b in save_blocks)}"
                )
    except Exception:
        store.rollback_to(sp)
        if own and store.in_transaction:
            store.rollback()
        raise
    store.release_savepoint(sp)
    if own and store.in_transaction:
        store.commit()
    return row


def _made_from(store: KernelStore, source: Mapping[str, Any]) -> sqlite3.Row | None:
    """The run a source says it was made from."""
    named = re.search(r"\[s:(\d+)\]", str(source.get("from_run")))
    found = store.series_by_id([int(named[1])]) if named else []
    return found[0] if found else None


def _quote_currency(store: KernelStore, source: Mapping[str, Any], price_cite: str | None) -> str:
    """The currency of a run's value: the one its source states, else that of the run it was
    made from. Where that says USD, the stored price it cites decides, so a run that lost its
    currency gets it back."""
    if stated := source.get("quote_currency"):
        return str(stated)
    old = _made_from(store, source)
    if old is not None and (old["currency"] or "USD") != "USD":
        return str(old["currency"])
    cited = re.fullmatch(r"\[s:(\d+)\]", price_cite or "")
    price = store.series_by_id([int(cited[1])]) if cited else []
    return str((price[0]["currency"] if price else None) or "USD")


def _changes(
    store: KernelStore, ticker: str, fresh: Mapping[str, Any], value: Any, on: str
) -> dict[str, Any] | None:
    """The steps from the run a new one was made from (``from_run``, else the latest) to it."""
    from kernel import dcf_changes  # it values each step through this module

    base = _made_from(store, fresh["source"]) or latest(store, ticker, on)
    if base is None or base["value"] is None or value is None:
        return None
    return dcf_changes.bridge(base, {"value": value, "detail_json": json.dumps(fresh)})


def detail_of(row: sqlite3.Row) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(row["detail_json"] or "{}"))


def _rules(detail: Mapping[str, Any]) -> int:
    return int(detail.get("rules") or 1)


def latest(store: KernelStore, ticker: str, end: str | None = None) -> sqlite3.Row | None:
    """The newest DCF run of any engine on or before ``end``, a run carried under the issuer's
    other share class (``dcf:GOOG:...``) included."""
    keys = store.series_keys(ticker, "dcf")
    rows = [
        r
        for k in keys
        for r in store.series(k, end=end, latest_only=True)
        if r["value"] is not None
    ]
    return max(rows, key=lambda r: (str(r["observed_on"]), int(r["id"]))) if rows else None


def inputs_as_of(row: sqlite3.Row) -> str:
    """The date the run's assumptions were set (a reprice keeps its source's date)."""
    source = cast(dict[str, Any], json.loads(row["detail_json"] or "{}").get("source") or {})
    return str(source.get("inputs_as_of") or row["observed_on"])[:10]


# --- owner review ----------------------------------------------------------------------------

REVIEW_GAP = 0.60  # a value further than this from the price needs the owner's sign-off
SIGNOFF_ROOM = 0.10  # a sign-off ends when that distance grows by more than this
PRICE_DAYS = 14  # a price older than this many days cannot test a value
REVIEW_NOTES = {  # no figures: the artifact gate would ask for their cites
    "unreviewed": "DCF not reviewed: the value is far from the price and has no valid owner sign-off",
    "cannot_judge": "DCF not judged: no current price in its currency is stored to test the value",
}


@dataclass(frozen=True)
class Review:
    """Whether a run may be used: ``ok``, ``unreviewed``, ``reviewed`` or ``cannot_judge``,
    with why, and the run's value / price - 1 where a usable price is stored. ``price`` is None
    where none is, so a reader compares the value with no price of its own."""

    state: str
    why: str
    gap: float | None = None
    price: float | None = None
    price_cite: str | None = None

    @property
    def note(self) -> str | None:
        """What a reader states beside the value, or None when it may stand alone."""
        return REVIEW_NOTES.get(self.state)


def _signoff(store: KernelStore, row: sqlite3.Row, on: str) -> dict[str, Any] | None:
    """The owner's newest sign-off of exactly this run on or before ``on``."""
    for past in reversed(store.runs(f"dcf_signoff:{issuers.kernel_ticker(str(row['ticker']))}")):
        detail = cast(dict[str, Any], json.loads(past["detail_json"] or "{}"))
        if detail.get("run") == row["id"] and str(detail.get("on")) <= on:
            return detail
    return None


def _needs_review(gap: float, signed: Mapping[str, Any] | None) -> bool:
    """Whether a value this far from a price is over the limit with no sign-off that still holds."""
    if round(abs(gap), 9) <= REVIEW_GAP:
        return False
    if signed is None or gap * signed["gap"] < 0:
        return True
    return round(abs(gap) - abs(signed["gap"]), 9) > SIGNOFF_ROOM


def _unpriced(store: KernelStore, row: sqlite3.Row, on: str, currency: str, why: str) -> Review:
    """The review of a run whose latest price cannot judge it. An old price cannot clear a value,
    but it can hold one back, so that time alone never releases a value nobody reviewed: the run
    stays ``unreviewed`` when the last price in its currency, or its own price where it has no
    sign-off, calls for a review."""
    signed, ticker = _signoff(store, row, on), str(row["ticker"])
    tests: list[tuple[float, str]] = []
    for name in dict.fromkeys((issuers.kernel_ticker(ticker), ticker)):
        for quote in reversed(store.series(f"price:{name}", end=on)):
            if quote["value"] and str(quote["currency"] or currency) == currency:
                words = f"the price {float(quote['value']):,.2f} [s:{quote['id']}]"
                tests.append((float(quote["value"]), words))
                break
    own = cast(dict[str, Any], detail_of(row).get("inputs") or {}).get("price")
    if signed is None and isinstance(own, int | float) and own > 0:
        tests.append((float(own), f"the price {own:,.2f} it was made with"))
    for price, words in tests:
        gap = float(row["value"]) / price - 1
        if _needs_review(gap, signed):
            side = f"{abs(gap):.1%} {'above' if gap >= 0 else 'below'} {words}"
            why = f"{why}, and the value is {side}, over {REVIEW_GAP:.0%}, with no valid sign-off"
            return Review("unreviewed", why)
    return Review("cannot_judge", why)


def review_state(store: KernelStore, row: sqlite3.Row, on: str) -> Review:
    """The run against the latest stored price, so a price move alone can set or end a flag.
    A sign-off holds for its run only, and until the gap widens by over ``SIGNOFF_ROOM``. A price
    in another currency, or over ``PRICE_DAYS`` old, gives no gap: the run is ``cannot_judge``,
    unless a price it had calls for a review (``_unpriced``)."""
    ticker = str(row["ticker"])
    for name in dict.fromkeys((issuers.kernel_ticker(ticker), ticker)):
        quote = store.series(f"price:{name}", end=on, latest_only=True)
        if quote and quote[0]["value"]:
            break
    else:
        return Review("cannot_judge", "no current price is stored")
    price, cite = float(quote[0]["value"]), f"[s:{quote[0]['id']}]"
    mine = str(row["currency"] or "USD")
    if mine == "USD":  # an old run can have lost the currency of the price it was made with
        detail = detail_of(row)
        mine = _quote_currency(store, detail.get("source") or {}, detail.get("price_cite"))
    if (theirs := str(quote[0]["currency"] or mine)) != mine:
        why = f"the value is in {mine} and the latest price {cite} is in {theirs}"
        return _unpriced(store, row, on, mine, f"{why}, so the two cannot be compared")
    day = str(quote[0]["observed_on"])[:10]
    age = (dt.date.fromisoformat(on[:10]) - dt.date.fromisoformat(day)).days
    if age > PRICE_DAYS:
        why = f"the latest price {cite} is of {day}, {age} days old"
        return _unpriced(store, row, on, mine, f"{why}; the limit is {PRICE_DAYS} days")
    gap = float(row["value"]) / price - 1
    side = f"{abs(gap):.1%} {'above' if gap >= 0 else 'below'} the price {price:,.2f} {cite}"
    signed = _signoff(store, row, on)
    if round(abs(gap), 9) <= REVIEW_GAP:
        state, why = "ok", f"the value is {side}"
    elif signed is None:
        state, why = "unreviewed", f"the value is {side}, over {REVIEW_GAP:.0%}, with no sign-off"
    elif _needs_review(gap, signed):
        state = "unreviewed"
        why = (
            f"the value is {side}; the sign-off of {signed['on']} was at {signed['gap']:+.1%} "
            "and ended when the gap widened"
        )
    else:
        state, why = (
            "reviewed",
            f"the value is {side}; signed off {signed['on']}: {signed['reason']}",
        )
    return Review(state, why, gap, price, cite)


def signoff(
    store: KernelStore, ticker: str, reason: str, *, on: str, save_run: bool = False
) -> dict[str, Any]:
    """The owner's sign-off of the latest run at today's price, as a ``dcf_signoff:<T>`` row in
    ``runs``. Without ``save_run`` it only shows what it would sign."""
    ticker, reason = issuers.kernel_ticker(ticker), " ".join(reason.split())
    row = latest(store, ticker, on)
    if row is None:
        raise DcfError(f"no DCF stored for {ticker}")
    if not reason:
        raise DcfError(f"{ticker}: a sign-off needs a reason")
    review = review_state(store, row, on)
    if review.gap is None:
        raise DcfError(f"{ticker}: {review.why}, so there is nothing to sign off against")
    detail: dict[str, Any] = {
        "run": int(row["id"]),
        "value": float(row["value"]),
        "price": review.price,
        "price_cite": review.price_cite,
        "gap": review.gap,
        "reason": reason,
        "on": on,
    }
    if save_run:
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        own = not store.in_transaction
        if own:
            store.begin()
        store.insert_one(
            "runs",
            {
                "job": f"dcf_signoff:{ticker}",
                "started_at": stamp,
                "ended_at": stamp,
                "status": "ok",
                "reason_code": None,
                "detail_json": json.dumps(detail),
            },
        )
        if own:
            store.commit()
        review = review_state(store, row, on)
    return {"ticker": ticker, "status": "saved" if save_run else "preview", **detail,
            "state": review.state, "why": review.why}  # fmt: skip


def _apply(engine: str, inputs: Inputs, changes: Mapping[str, str]) -> Inputs:
    """The inputs with the owner's text values. A driver run also takes a lever's year between
    its anchors, and any run an optional lever of its engine such as ``exit_multiple_y5``; each
    is dropped again when empty."""
    out: Inputs = dict(inputs)
    for key, text in changes.items():
        optional = dcf_drivers.between_anchors(engine, key) or dcf_drivers.optional_lever(
            engine, key
        )
        if optional and not text.strip():
            out.pop(key, None)
        elif key in out or optional:
            out[key] = text if isinstance(out.get(key), str) else float(text)
        else:
            raise DcfError(f"unknown input {key!r}")
    return out


# --- the owner's own numbers (``source.overrides``) -------------------------------------------


def owned(source: Mapping[str, Any]) -> dict[str, Any]:
    """The inputs the owner set, at the last value they gave: no refresh or rebuild moves them."""
    held = cast(list[dict[str, Any]], source.get("overrides") or [])
    return {str(x["key"]): x["to"] for x in held}


SHEET_OWNER = "owner (Sheet)"  # who typed a number in the workbook, against the editor


def _overrides(
    base: sqlite3.Row,
    inputs: Mapping[str, Any],
    changed: Iterable[str] = (),
    *,
    on: str,
    actor: str = "owner (editor)",
    reasons: Mapping[str, str | None] | None = None,
    released: Iterable[str] = (),
    undone: Iterable[str] = (),
    seen: str | None = None,
    formulas: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The owner's numbers of ``base``, carried to a run made from it, and one entry for each
    input in ``changed`` that moved. ``seen`` is the run the owner looked at, where that is not
    the base. An input given back to the evidence (``released``) or left out has none, and one
    the owner took back in the workbook of ``seen`` (``undone``) loses what that workbook set."""
    detail = json.loads(base["detail_json"])
    old, given, typed = detail["inputs"], reasons or {}, formulas or {}
    gone = {*released, *(k for k in changed if k not in inputs)}
    source = cast(dict[str, Any], detail.get("source") or {})
    held = [x for x in source.get("overrides") or () if x["key"] not in gone]
    held = [x for x in held if x["key"] not in {*undone} or x["from_run"] != seen]
    said = {x["key"]: x.get("reason") for x in held}
    for key in sorted(set(changed) - gone):
        if inputs[key] != old.get(key):
            entry = {
                "key": key,
                "from": old.get(key),
                "to": inputs[key],
                "actor": actor,
                "at": on,
                "reason": given.get(key) or said.get(key),
                "from_run": seen or f"[s:{base['id']}]",
            }
            held.append(entry | ({"formula": typed[key]} if key in typed else {}))
    return {"overrides": held} if held else {}


def _keep_owned(
    source: Mapping[str, Any], fresh: Mapping[str, tuple[Any, str]]
) -> tuple[dict[str, tuple[Any, str]], list[str]]:
    """Fresh evidence (value and cite) without the inputs the owner set, and a sentence for
    each one that disagrees with them."""
    held = {k: v for k, v in owned(source).items() if k != "price"}
    notes = [
        f"{key} kept at the owner's {_shown(held[key])}; the evidence gives {_shown(value)} {cite}"
        for key, (value, cite) in fresh.items()
        if key in held and held[key] != value
    ]
    return {k: v for k, v in fresh.items() if k not in held}, notes


def _priced(kept: Mapping[str, Any], price: Any, cite: str, on: str, run: str) -> dict[str, Any]:
    """Carried overrides after a new stored price: a price the owner typed gives way to it, and
    the record says so. The price is market data, not a view."""
    held = cast(list[dict[str, Any]], kept.get("overrides") or [])
    if (typed := owned(kept).get("price", price)) == price:
        return dict(kept)
    entry = {"key": "price", "from": typed, "to": price, "actor": "market data", "at": on}
    entry |= {"reason": f"The stored price {cite} replaces a typed price", "from_run": run}
    return {"overrides": [*held, entry]}


# Engine defaults for a new FCFF run. Each is an assumption the owner edits, never a fact.
SEED_ASSUMED: Inputs = {
    "seg:Total company:term": 0.03,
    "terminal_capex_da": 1.05,
    "growth_fade_curvature": 2.0,
    "consensus_years": 3,
    "risk_free_rate": 0.045,
    "equity_risk_premium": 0.05,
    "beta": 1.0,
    "country_risk_premium": 0.0,
    "cost_of_debt": 0.06,
    "terminal_method": "Exit multiple",
    "terminal_basis": "EV/EBITDA",
    "exit_multiple": 12.0,
    "terminal_growth_g": 0.025,
}
_SEED_FACTS = {
    "revenue": "fin:revenue",
    "operating_income": "fin:operating_income",
    "da": "fin:depreciation_and_amortization",
    "capex": "fin:capital_expenditure",
    "tax": "fin:income_tax_expense",
    "pretax": "fin:income_before_tax",
    "sbc": "fin:stock_based_compensation",
    "amortization": "fin:amortization_of_intangible_assets",
    "shares": "fin:weighted_avg_shares_diluted",
}
_CASH, _SHORT_INVESTMENTS = "fin:cash_and_equivalents", "fin:short_term_investments"
_CASH_TOTAL = "fin:cash_and_short_term_investments"
_MARKETABLE_NC = "fin:marketable_securities_non_current"
_DEBT_TOTAL, _LONG_DEBT = "fin:total_debt", "fin:long_term_debt"
_SHORT_DEBT = "fin:short_term_debt"  # with the current part of long-term debt, by its tag
_CURRENT_LONG_DEBT = "fin:long_term_debt_current_excluding_leases"
_COMMERCIAL_PAPER = "fin:commercial_paper"  # at face value; a short-term debt tag has it net
_SHORT_ALONE = "us-gaap:ShortTermBorrowings"  # initial terms under a year: no long-term part
_NO_PAPER = "ifrs-full:CurrentPortionOfLongtermBorrowings"  # the short-term tag without paper
_FIN_LEASE = "fin:finance_lease_liability"
_FIN_LEASE_CUR = "fin:finance_lease_liability_current"
_FIN_LEASE_NC = "fin:finance_lease_liability_non_current"
_LEASE_BUNDLED_TAGS = frozenset(
    {
        "us-gaap:LongTermDebtAndCapitalLeaseObligations",
        "us-gaap:DebtAndCapitalLeaseObligations",
    }
)
_OPERATING_LEASE = "fin:operating_lease_liability"
_OPERATING_LEASE_PARTS = (f"{_OPERATING_LEASE}_current", f"{_OPERATING_LEASE}_non_current")
_BALANCE = (
    *(_CASH, _SHORT_INVESTMENTS, _CASH_TOTAL),
    *(_DEBT_TOTAL, _LONG_DEBT, _SHORT_DEBT, _CURRENT_LONG_DEBT, _COMMERCIAL_PAPER),
    *(_FIN_LEASE, _FIN_LEASE_CUR, _FIN_LEASE_NC),
)
_MAIN_DEBT = (_DEBT_TOTAL, _LONG_DEBT)
_SIDES = {"cash_m": f"{_CASH} or {_CASH_TOTAL}", "total_debt_m": " or ".join(_MAIN_DEBT)}
STALE_DAYS = 460  # about 15 months: a fiscal year and the time to file the next one
REVENUE_GAP = 0.03  # between a year's revenue and the sum of its quarters
SPLIT_RATIO, UNIT_RATIO = 1.7, 100.0  # a share count change: a split; no split, a wrong unit


# --- shared assumptions (legacy global_dcf_assumptions) ----------------------------------
# One owner-set risk-free rate, equity risk premium and tax rate that every model starts from.
# Each change is a new ``settings`` row ``dcf:shared:<version>``; no version is overwritten.
SHARED_PREFIX = "dcf:shared:"
SHARED_KEYS = ("risk_free_rate", "equity_risk_premium", "tax_rate")
US_10Y = "macro:us_10y"  # stored in percent
RATE_DRIFT_BPS = 25
# Structural 10Y sovereign nominal risk-free midpoints by reporting currency, used when a
# currency-matched ``macro:10y_<ccy>`` series row is not stored (never copy US 10Y onto CHF/DKK/TWD).
CURRENCY_RF_DEFAULTS: dict[str, float] = {
    "USD": 0.043,
    "EUR": 0.026,
    "CHF": 0.008,
    "JPY": 0.012,
    "DKK": 0.026,
    "GBP": 0.044,
    "TWD": 0.016,
    "CNY": 0.022,
    "HKD": 0.038,
    "CAD": 0.035,
    "AUD": 0.043,
    "INR": 0.069,
    "BRL": 0.125,
    "MXN": 0.098,
    "KRW": 0.032,
    "SEK": 0.025,
    "NOK": 0.038,
}


def risk_free_rate_for(
    store: KernelStore | None,
    ticker: str,
    reporting_currency: str | None = None,
    *,
    on: str | None = None,
) -> tuple[float, str | None]:
    """Base 10-year risk-free rate (decimal) and optional ``[s:id]`` series cite.

    Owner convention: DCFs use the US 10-year Treasury yield (``macro:us_10y``) plus
    ``country_risk_premium`` across issuers. Checks an explicit ``macro:10y_<ccy>`` row first if
    one is stored, otherwise resolves ``macro:us_10y`` (normalizing percent-stored yields such as
    ``4.84 -> 0.0484``), then ``dcf:shared`` ``risk_free_rate``, then ``CURRENCY_RF_DEFAULTS["USD"]``.
    """
    ccy = (reporting_currency or issuers.currency(ticker) or "USD").upper()
    if store is not None:
        keys = (f"macro:10y_{ccy.lower()}", US_10Y) if ccy != "USD" else ("macro:10y_usd", US_10Y)
        for key in keys:
            quote = store.series(key, end=on, latest_only=True)
            if quote and quote[0]["value"] is not None:
                raw = float(quote[0]["value"])
                is_pct = str(quote[0]["unit"] or "").lower() in ("percent", "%", "pct")
                return (raw / 100.0 if (is_pct or raw > 1.0) else raw), f"[s:{quote[0]['id']}]"
        common = shared(store, on)
        if common is not None and "risk_free_rate" in common.get("values", {}):
            return float(common["values"]["risk_free_rate"]), None
    return CURRENCY_RF_DEFAULTS["USD"], None


# The input that carries the shared tax rate, per engine that reads the set (legacy builders):
# holdco_sotp recorded the set without using it; ON's model and carried values have none.
SHARED_TAX = {
    "fcff": "tax_rate",
    "bank_excess_return": "tax",
    "platform_fcfe": "tax",
    "meli_sotp": "tax",
    "fintech_sotp": None,
    # the tax path is the company's; only the two CAPM rates are shared
    **dict.fromkeys(dcf_drivers.ENGINES),
}


def _rate_drift(store: KernelStore, held: Mapping[str, Any], on: str | None) -> str | None:
    """How far the owner's risk-free rate is from the stored US 10-year yield, once over
    ``RATE_DRIFT_BPS``. The rate is the owner's: it is named here and never moved."""
    quote = store.series(US_10Y, end=on, latest_only=True)
    if not quote or quote[0]["value"] is None:
        return None
    rate, treasury = float(held["values"]["risk_free_rate"]), float(quote[0]["value"]) / 100
    bps = round((rate - treasury) * 1e4, 2)
    if abs(bps) <= RATE_DRIFT_BPS:
        return None
    return (
        f"shared risk_free_rate {rate:.2%} (set {held['set_on']}) is {abs(bps):.0f} bps "
        f"{'above' if bps > 0 else 'below'} the US 10-year yield {treasury:.2%} "
        f"({quote[0]['observed_on']}) [s:{quote[0]['id']}]: it stays as the owner set it; change "
        "it with kernel dcf shared --set risk_free_rate=<decimal>"
    )


def shared_history(store: KernelStore, on: str | None = None) -> list[dict[str, Any]]:
    """Every version of the shared set, oldest first. The current one carries ``rate_check``
    when its risk-free rate has drifted from the US 10-year yield (the latest up to ``on``)."""
    history: list[dict[str, Any]] = [
        {"version": int(str(row["key"])[len(SHARED_PREFIX) :]), **json.loads(row["value_json"])}
        for row in store.settings(SHARED_PREFIX)
    ]
    if history and (drift := _rate_drift(store, history[-1], on)):
        history[-1]["rate_check"] = drift
    return history


def shared(store: KernelStore, on: str | None = None) -> dict[str, Any] | None:
    """The current shared set (``version``, ``values``, ``set_on``, ``note``, and a drifted
    rate's ``rate_check``), or None."""
    history = shared_history(store, on)
    return history[-1] if history else None


def set_shared(
    store: KernelStore,
    changes: Mapping[str, float],
    *,
    on: str,
    note: str | None = None,
    source: str = "owner",
) -> dict[str, Any]:
    """Write a new version of the shared set: ``changes`` over the current values. A change
    that moves nothing writes nothing. Rates are decimals (0.043 is 4.3%)."""
    unknown = sorted(set(changes) - set(SHARED_KEYS))
    if unknown:
        raise DcfError(f"unknown shared assumption {unknown[0]!r}; one of {', '.join(SHARED_KEYS)}")
    for key, value in changes.items():
        if not 0.0 <= float(value) < 1.0:
            raise DcfError(f"{key} must be a decimal rate from 0 to 1 (0.043 is 4.3%)")
    current = shared(store)
    held = cast(dict[str, float], current["values"]) if current else {}
    values: dict[str, float] = {**held, **{k: float(v) for k, v in changes.items()}}
    missing = [k for k in SHARED_KEYS if k not in values]
    if missing:
        raise DcfError(f"the first shared set needs every value; missing {', '.join(missing)}")
    if current is not None and values == current["values"]:
        return current
    version = (current["version"] if current else 0) + 1
    body = {"values": values, "set_on": on, "note": note, "source": source}
    store.put_setting(f"{SHARED_PREFIX}{version:04d}", json.dumps(body), replace=False)
    return {"version": version, **body}


def shared_inputs(engine: str, inputs: Mapping[str, Any], values: Mapping[str, float]) -> Inputs:
    """The shared values this engine's run reads: CAPM rates it holds, and its tax input."""
    if engine not in SHARED_TAX:
        return {}
    names = {"risk_free_rate": "risk_free_rate", "equity_risk_premium": "equity_risk_premium"}
    if SHARED_TAX[engine]:
        names["tax_rate"] = str(SHARED_TAX[engine])
    return {names[k]: values[k] for k in names if names[k] in inputs}


def _shared_from(detail: Mapping[str, Any], changed: Iterable[str] = ()) -> dict[str, Any]:
    """The base run's shared-set version, carried to a run made from it; an edit of a shared
    input is named as the owner's override of that version."""
    held = cast(dict[str, Any], detail.get("source") or {}).get("shared")
    if not held:
        return {}
    every: dict[str, float] = dict.fromkeys(SHARED_KEYS, 0.0)
    names = set(shared_inputs(str(detail.get("engine")), detail.get("inputs") or {}, every))
    over = sorted(names & set(changed))
    return {"shared": {**held, "overridden": over} if over else held}


def _missing_facts(source: Mapping[str, Any], changed: Iterable[str] = ()) -> dict[str, Any]:
    """The ``missing_facts`` of a run's source, carried to a run made from it until a value is
    set for the input."""
    gaps = cast(dict[str, str], source.get("missing_facts") or {})
    left = {k: why for k, why in gaps.items() if k not in set(changed)}
    return {"missing_facts": left} if left else {}


def reprice_all(store: KernelStore, *, on: str, save_runs: bool = False) -> list[dict[str, Any]]:
    """Every name's latest run with the current shared set: one line each with the value per
    share before and after and the inputs that moved. ``engine_drift`` marks a run whose value
    today's engine no longer gives, also where no input moves. ``save_runs`` stores each moved
    run as a new run that records the shared-set version; without it nothing is written."""
    current = shared(store)
    if current is None:
        raise DcfError("no shared assumptions set: kernel dcf shared --set KEY=VALUE")
    out: list[dict[str, Any]] = []
    for ticker in store.series_tickers("dcf"):
        base = latest(store, ticker)
        if base is None:
            continue
        detail = json.loads(base["detail_json"])
        engine, inputs = str(detail["engine"]), cast(Inputs, dict(detail["inputs"]))
        line: dict[str, Any] = {"ticker": ticker, "engine": engine, "from_run": f"[s:{base['id']}]"}
        line |= {"engine_drift": drift} if (drift := engine_drift(base)) else {}
        source = cast(dict[str, Any], detail.get("source") or {})
        cite = f"(shared set {current['version']})"
        common = shared_inputs(engine, inputs, current["values"])
        free, conflicts = _keep_owned(source, {k: (v, cite) for k, v in common.items()})
        wanted: Inputs = {k: v for k, (v, _) in free.items()}
        line |= {"kept": conflicts} if conflicts else {}
        moved = {k: [inputs[k], v] for k, v in wanted.items() if float(inputs[k]) != v}
        if engine not in SHARED_TAX:
            out.append(line | {"status": "not_shared", "why": "this model reads no shared input"})
            continue
        if not moved:
            out.append(line | {"status": "current"})
            continue
        new_inputs = {**inputs, **wanted}
        try:
            result = run(engine, new_inputs)
        except DcfError as error:
            out.append(line | {"status": "failed", "why": str(error), "moved": moved})
            continue
        line |= {
            "moved": moved,
            "before": base["value"],
            "after": result["outputs"]["value_per_share"],
        }
        if save_runs:
            made = {
                "kind": "shared_reprice",
                "from_run": line["from_run"],
                "shared": {"version": current["version"]},
                "edited": sorted(moved),
                "inputs_as_of": inputs_as_of(base),
                **({"not_refreshed": conflicts} if conflicts else {}),
                **_kept_basis(source),
                **_checks(store, ticker, engine, new_inputs, on),
                **_missing_facts(source),
                **_overrides(base, new_inputs, on=on),
            }
            row = save(
                store, ticker, engine, new_inputs, on=on, source=made,
                price_cite=detail.get("price_cite"),
            )  # fmt: skip
            line["run"] = f"[s:{row['id']}]"
        out.append(line | {"status": "saved" if save_runs else "preview"})
    return out


# --- margin basis (an owner-reviewed migration: a run is never moved on its own) --------------


def audit(store: KernelStore, *, on: str) -> list[dict[str, Any]]:
    """Every name's latest run and the basis its margin looks to be on, against the reported
    figures; writes nothing. ``basis`` is ``gaap`` or ``ex_sbc``; ``looks_double`` when the
    model subtracts stock compensation from a margin already after it, with the value the same
    inputs give on the ``gaap`` basis; or ``cannot_judge``, never a clean pass, when a reported
    figure is missing. ``engine_drift`` is on a line whose stored value today's engine no longer
    gives. The names to look at first come first."""
    out: list[tuple[int, dict[str, Any]]] = []
    for ticker in store.series_tickers("dcf"):
        row = latest(store, ticker, on)
        if row is None:
            continue
        detail = json.loads(row["detail_json"])
        engine, inputs = str(detail["engine"]), cast(Inputs, detail["inputs"])
        line: dict[str, Any] = {"ticker": ticker, "engine": engine, "run": f"[s:{row['id']}]"}
        drift = engine_drift(row)
        line |= {"engine_drift": drift} if drift else {}
        if engine != "fcff":
            why = ["this model has no operating margin with a stock compensation rate"]
            out.append((1 if drift else 5, line | {"basis": "not_applicable", "why": why}))
            continue
        f, stated = _nums(inputs), cast(str | None, inputs.get("margin_basis"))
        margin, rate = float(f["near_op_margin"]), float(f.get("near_sbc_pct", 0.0))
        gaap, sbc = sbc_basis(store, ticker, on)
        reported = None if sbc is None else min(1.0, abs(sbc.value))
        charged = 0.0 if stated == "gaap" else rate
        why, first = sbc_check(store, ticker, inputs, on=on), 4
        if amortized := amortization_check(store, ticker, inputs, on=on):
            why.append(amortized)
        corrected: float | None = None
        if gaap is None:
            basis, first = "cannot_judge", 3
            why.insert(0, "no reported operating income is on file: load it first")
        elif charges_sbc_twice(margin, gaap.value, charged):
            basis, first = "looks_double", 0
            corrected = value_of("fcff", {**inputs, "margin_basis": "gaap"})
        elif stated is not None:
            basis = stated
        elif rate <= SBC_MATERIAL and reported is None:
            basis = "cannot_judge"  # the stored rate can mean none or missing
        elif rate <= SBC_MATERIAL and charges_sbc_twice(margin, gaap.value, reported or 0.0):
            basis = "gaap"  # after stock compensation, and next to none is subtracted again
        else:
            basis = "ex_sbc"
        if first == 4 and not rate:
            first = 2
        elif first == 4 and reported is not None and abs(rate - reported) > SBC_MATERIAL:
            first = 1
        first = min(first, 1) if drift else first
        value = float(row["value"])
        line |= {
            "basis": basis,
            "stated": stated,
            "input_margin": margin,
            "reported_gaap_margin": None if gaap is None else gaap.value,
            "margin_cite": None if gaap is None else gaap.cite,
            "input_sbc_pct": rate,
            "reported_sbc_pct": reported,
            "sbc_cite": None if sbc is None else sbc.cite,
            "value": value,
            "corrected_value": corrected,
            "change": corrected / value - 1 if corrected is not None and value > 0 else None,
            "why": why,
        }
        out.append((first, line))
    return [line for _, line in sorted(out, key=lambda x: (x[0], str(x[1]["ticker"])))]


def set_basis(
    store: KernelStore, ticker: str, basis: str, reason: str, *, on: str, save_run: bool = False
) -> dict[str, Any]:
    """State the basis of the latest FCFF run's margin (``MARGIN_BASES``), every other input kept:
    the value per share before and after. ``save_run`` stores it as a new ``basis_correction``
    run that names the old one, which stays; without it nothing is written."""
    ticker, reason = issuers.kernel_ticker(ticker), " ".join(reason.split())
    base = latest(store, ticker, on)
    if base is None:
        raise DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    engine, old = str(detail["engine"]), cast(Inputs, detail["inputs"])
    if engine != "fcff":
        raise DcfError(f"{ticker}: only an fcff run has a margin basis; this one is {engine}")
    if basis not in MARGIN_BASES:
        raise DcfError(f"unknown margin basis {basis!r}; one of {', '.join(MARGIN_BASES)}")
    if not reason:
        raise DcfError(f"{ticker}: a basis correction needs a reason")
    if old.get("margin_basis") == basis:
        raise DcfError(f"{ticker}: the margin is already stated as {basis}")
    inputs = {**old, "margin_basis": basis}
    after = float(run(engine, inputs, full=False)["outputs"]["value_per_share"])
    before, held = float(base["value"]), cast(dict[str, Any], detail.get("source") or {})
    checks = _checks(store, ticker, engine, inputs, on)
    line: dict[str, Any] = {
        "ticker": ticker,
        "from_run": f"[s:{base['id']}]",
        "margin_basis": [old.get("margin_basis"), basis],
        "reason": reason,
        "before": before,
        "after": after,
        "change": after / before - 1 if before > 0 else None,
        **checks,
    }
    if not save_run:
        return line | {"status": "preview"}
    source = {
        "kind": "basis_correction",
        "from_run": line["from_run"],
        "reason": reason,
        "edited": ["margin_basis"],
        "inputs_as_of": inputs_as_of(base),
        **_kept_basis(held),
        **checks,
        **_missing_facts(held),
        **_shared_from(detail),
        **_overrides(base, inputs, ["margin_basis"], on=on, reasons={"margin_basis": reason}),
    }
    row = save(
        store, ticker, engine, inputs, on=on, source=source, price_cite=detail.get("price_cite")
    )
    return line | {"status": "saved", "run": f"[s:{row['id']}]"}


def _listing(ticker: str, adr: float) -> dict[str, Any]:
    shares = issuers.profile(ticker).get("listing")
    return {"adr_ratio": adr, "from": "issuers.json"} | ({"shares": shares} if shares else {})


def _tags(store: KernelStore, held: Iterable[ResolvedFact]) -> dict[str, str]:
    """The filing tag behind each fact, by metric key."""
    rows = store.resolution_rows([f.fact_id for f in held])
    return {str(r["metric_key"]): str(r["raw_label"] or "") for r in rows}


def _bridge(
    store: KernelStore, sheet: Mapping[str, ResolvedFact]
) -> dict[str, list[tuple[int, ResolvedFact]]]:
    """The signed facts of one balance-sheet date that add up to each bridge input, no amount
    counted twice. Cash: cash plus short-term investments, or the reported combined line when
    one of them is missing. Debt: the reported total, else long-term plus current debt, plus
    commercial paper when no short-term line that includes it is there."""

    def held(key: str, sign: int = 1) -> list[tuple[int, ResolvedFact]]:
        return [(sign, sheet[key])] if key in sheet else []

    cash = held(_CASH) and held(_CASH) + held(_SHORT_INVESTMENTS)  # investments alone: no cash
    if len(cash) < 2:
        cash = held(_CASH_TOTAL) or cash
    long, short, current = held(_LONG_DEBT), held(_SHORT_DEBT), held(_CURRENT_LONG_DEBT)
    tags = _tags(store, [f for _, f in long + short])
    if tags.get(_SHORT_DEBT) == _SHORT_ALONE:  # it does not hold the current part
        overlap, apart = [], current
    else:
        overlap, apart = held(_CURRENT_LONG_DEBT, -1), []
    if tags.get(_LONG_DEBT) == "us-gaap:LongTermDebt":  # this one holds the current part
        debt = long + (short and short + overlap)
    else:
        debt = long + (short + apart if short else current)
    if not short or tags[_SHORT_DEBT] == _NO_PAPER:
        debt = debt + held(_COMMERCIAL_PAPER)
    total_debt = held(_DEBT_TOTAL) or debt
    # M-58: include finance-lease liabilities when the selected debt tag does not already bundle them.
    leases = held(_FIN_LEASE) or (held(_FIN_LEASE_CUR) + held(_FIN_LEASE_NC))
    if leases and total_debt:
        labels = _tags(store, [f for _, f in total_debt]).values()
        if _LEASE_BUNDLED_TAGS.isdisjoint(labels):
            total_debt = total_debt + leases
    elif leases and not total_debt:
        total_debt = leases
    return {"cash_m": cash, "total_debt_m": total_debt}


def _at(sheet: Iterable[ResolvedFact], end: str) -> dict[str, ResolvedFact]:
    """The balance sheet of one date. A year end can be on file as Q4 and as FY: the quarter's
    row is kept."""
    rows = sorted(
        (f for f in sheet if f.period_end == end),
        key=lambda f: (f.period_type or "").startswith("Q"),
    )
    return {f.metric_key: f for f in rows}


def _millions(used: Iterable[tuple[int, ResolvedFact]]) -> float:
    return sum(sign * float(f.value or 0) for sign, f in used) / 1e6


def _lease_basis(
    store: KernelStore, debt: Iterable[tuple[int, ResolvedFact]], revenue: ResolvedFact
) -> dict[str, str]:
    """``lease_basis``: where a run on the reported margin and ``debt`` counts operating leases.
    US GAAP keeps their cost in operating income (``in_opex``); IFRS 16 moves it to depreciation
    and interest, so the liability is debt (``in_debt``). Not stated for an IFRS filer with no
    lease liability on file."""
    used = {f.metric_key: f for _, f in debt}
    tags = _tags(store, [*used.values(), revenue])
    if not any(t.startswith("ifrs-full:") for t in tags.values()):
        return {"lease_basis": "in_opex"}
    held = not {_FIN_LEASE, _FIN_LEASE_CUR, _FIN_LEASE_NC}.isdisjoint(used)
    return {"lease_basis": "in_debt"} if held else {}


def _fact_ccy(fact: ResolvedFact | None, fallback: str) -> str:
    if fact is None:
        return fallback.upper()
    if fact.currency:
        return fact.currency.upper()
    raw_unit = str(fact.unit or "").upper()
    for suffix in ("_M", "_K", "_B", "_MN", "_BN"):
        if raw_unit.endswith(suffix):
            raw_unit = raw_unit[: -len(suffix)]
            break
    return raw_unit if len(raw_unit) == 3 and raw_unit.isalpha() else fallback.upper()


def scale_shares_millions(val: float, unit: str | None) -> float:
    """Convert a share-count value into millions of shares consistently across engines and gates."""
    u = str(unit or "").lower().strip()
    if u in {"shares_b", "billions", "billion", "b", "bn"} or "billion" in u:
        return val * 1_000.0
    if u in {"shares_m", "millions", "million", "m", "mn"} or "million" in u or u.endswith("_m"):
        return val
    if u in {"shares_k", "thousands", "thousand", "k"} or "thousand" in u or u.endswith("_k"):
        return val / 1_000.0
    return val / 1e6


def liquid_cash_ceiling(
    sheet: Mapping[str, ResolvedFact],
) -> tuple[float | None, tuple[ResolvedFact, ...], float, tuple[ResolvedFact, ...]]:
    """Total liquid cash ceiling (in millions) on one balance-sheet date:
    ``max(cash_and_short_term_investments, cash_and_equivalents + short_term_investments)``
    (never counting ``short_term_investments`` alone or ``marketable_securities_non_current``
    alone without cash) plus positive admitted ``fin:marketable_securities_non_current``
    returned separately so callers can avoid double-counting a security already cited to
    ``strategic_investments_m``."""
    from kernel import dcf_history

    c_eq = sheet.get(_CASH)
    st_inv = sheet.get(_SHORT_INVESTMENTS)
    c_tot = sheet.get(_CASH_TOTAL)
    mkt_nc = sheet.get(_MARKETABLE_NC)

    pair_val: float | None = None
    pair_facts: tuple[ResolvedFact, ...] = ()
    if c_eq is not None and c_eq.value is not None:
        eq_m = dcf_history.scale_millions(c_eq)
        if eq_m >= 0:
            st_m = (
                dcf_history.scale_millions(st_inv)
                if st_inv is not None and st_inv.value is not None
                else 0.0
            )
            if st_inv is not None and st_m > 0:
                pair_val = eq_m + st_m
                pair_facts = (c_eq, st_inv)
            else:
                pair_val = eq_m
                pair_facts = (c_eq,)

    tot_m = (
        dcf_history.scale_millions(c_tot) if c_tot is not None and c_tot.value is not None else None
    )
    tot_val = tot_m if (tot_m is not None and tot_m >= 0) else None
    tot_facts: tuple[ResolvedFact, ...] = (
        (c_tot,) if tot_val is not None and c_tot is not None else ()
    )

    if pair_val is not None and (tot_val is None or pair_val >= tot_val):
        cur_val: float | None = pair_val
        cur_facts: tuple[ResolvedFact, ...] = pair_facts
    elif tot_val is not None:
        cur_val = tot_val
        cur_facts = tot_facts
    else:
        cur_val = None
        cur_facts = ()

    mkt_val = 0.0
    mkt_facts: tuple[ResolvedFact, ...] = ()
    if mkt_nc is not None and mkt_nc.value is not None:
        nc_m = dcf_history.scale_millions(mkt_nc)
        if nc_m > 0:
            mkt_val = nc_m
            mkt_facts = (mkt_nc,)

    if cur_val is None:
        return None, (), mkt_val, mkt_facts
    return cur_val + mkt_val, cur_facts + mkt_facts, mkt_val, mkt_facts


def run_balance_date(
    inputs: Mapping[str, Any],
    source: Mapping[str, Any] | None,
    fallback: str | None = None,
) -> dt.date | None:
    """Resolve a run's balance-sheet date from ``inputs["balance_date"]`` (ordinal/ISO),
    ``source["balance_as_of"]``, or an optional ISO ``fallback``."""
    raw_bal = inputs.get("balance_date")
    if isinstance(raw_bal, (int, float)) and not isinstance(raw_bal, bool):
        with contextlib.suppress(ValueError, OverflowError):
            return dt.date.fromordinal(int(raw_bal))
    elif isinstance(raw_bal, str) and raw_bal:
        with contextlib.suppress(ValueError):
            return dt.date.fromisoformat(raw_bal[:10])
    src = source or {}
    if isinstance(src.get("balance_as_of"), str) and src["balance_as_of"]:
        with contextlib.suppress(ValueError):
            return dt.date.fromisoformat(str(src["balance_as_of"])[:10])
    if fallback:
        with contextlib.suppress(ValueError):
            return dt.date.fromisoformat(fallback[:10])
    return None


def effective_liquid_cash(
    bridge: Mapping[str, Any],
    inputs: Mapping[str, Any],
    source: Mapping[str, Any] | None,
    *,
    extra_strat_refs: str = "",
) -> tuple[float | None, tuple[str, ...]]:
    """Canonical liquid-cash ceiling from ``balance_sheet_bridge()``, deducting non-current
    marketable securities whenever ``strategic_investments_m`` already cites that same ``[f:id]``
    so liquid cash and strategic stakes are never double-counted."""
    src = source or {}
    ap = cast(Mapping[str, Any], src.get("assumption_pass") or {})
    cites_map = cast(Mapping[str, tuple[str, ...]], bridge.get("cites") or {})

    def _finite_float(v: object) -> float | None:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            fv = float(v)
            return fv if math.isfinite(fv) else None
        return None

    filed_cash = _finite_float(bridge.get("cash_m"))
    liq_cash = _finite_float(bridge.get("liquid_cash_m"))
    mkt_nc = _finite_float(bridge.get("marketable_securities_nc_m")) or 0.0
    strategic = _finite_float(inputs.get("strategic_investments_m")) or 0.0

    target_cash: float | None = liq_cash if liq_cash is not None else filed_cash
    target_cites: tuple[str, ...] = (
        cites_map.get("liquid_cash_m") or cites_map.get("cash_m") or ()
        if liq_cash is not None
        else cites_map.get("cash_m") or ()
    )
    if strategic > 0 and mkt_nc > 0 and target_cash is not None:
        mkt_cites = cites_map.get("marketable_securities_nc_m") or ()
        strat_parts: list[str] = [
            *(
                str(cast(Mapping[str, Any], src.get(b) or {}).get("strategic_investments_m") or "")
                for b in ("from_facts", "refreshed", "reasons")
            ),
            *(
                str(entry.get("reason") or "")
                for entry in cast(list[dict[str, Any]], src.get("overrides") or [])
                if str(entry.get("key") or "") == "strategic_investments_m"
            ),
        ]
        for why_holder in (src.get("why"), ap.get("why")):
            why_strat = cast(Mapping[str, Any], why_holder or {}).get("strategic_investments_m")
            if isinstance(why_strat, str):
                strat_parts.append(why_strat)
            elif isinstance(why_strat, Mapping):
                strat_parts.extend(
                    str(v)
                    for v in cast(Mapping[str, Any], why_strat).values()
                    if isinstance(v, str)
                )
        if extra_strat_refs:
            strat_parts.append(extra_strat_refs)
        strat_refs = " ".join(strat_parts)
        if any(str(c) in strat_refs for c in mkt_cites):
            mkt_set = set(mkt_cites)
            if filed_cash is not None and filed_cash >= target_cash - mkt_nc - 1e-6:
                target_cash = filed_cash
                target_cites = cites_map.get("cash_m") or tuple(
                    c for c in target_cites if c not in mkt_set
                )
            else:
                target_cash = max(0.0, target_cash - mkt_nc)
                target_cites = tuple(c for c in target_cites if c not in mkt_set)
    return target_cash, target_cites


def balance_sheet_bridge(store: KernelStore, ticker: str, as_of: str) -> dict[str, Any]:
    """Canonical cash, total debt, net debt, diluted shares, dilution tranches, lease basis and cites as of ``as_of``."""
    from kernel import facts

    keys = (
        *_BALANCE,
        _MARKETABLE_NC,
        _SEED_FACTS["revenue"],
        _SEED_FACTS["shares"],
        "fin:common_shares_outstanding",
        "fin:antidilutive_excluded_shares",
        "fin:convertible_debt",
    )
    plain = [
        f
        for f in facts.get(store, ticker, list(keys), as_of=as_of).facts
        if f.dims == "{}" and f.value is not None and f.period_end <= as_of
    ]
    bal_facts = [f for f in plain if f.metric_key in _BALANCE]
    bal_ends = sorted({f.period_end for f in bal_facts})
    period_end = bal_ends[-1] if bal_ends else None

    cash_m: float | None = None
    liquid_cash_m: float | None = None
    marketable_nc_m = 0.0
    total_debt_m: float | None = None
    net_debt_m: float | None = None
    lease_basis: str | None = None
    currency: str | None = None
    cites: dict[str, tuple[str, ...]] = {}

    if period_end is not None:
        sheet = _at(bal_facts, period_end)
        bridge = _bridge(store, sheet)
        if bridge["cash_m"]:
            cash_m = round(_millions(bridge["cash_m"]), 3)
            cites["cash_m"] = tuple(f.cite for _, f in bridge["cash_m"])
            currency = currency or _fact_ccy(bridge["cash_m"][0][1], issuers.currency(ticker))
        cash_ccy = (currency or issuers.currency(ticker)).upper()
        liq_sheet = _at(
            [
                f
                for f in plain
                if f.metric_key in (_CASH, _SHORT_INVESTMENTS, _CASH_TOTAL, _MARKETABLE_NC)
                and _fact_ccy(f, cash_ccy) == cash_ccy
            ],
            period_end,
        )
        liq_val, liq_facts, mkt_val, mkt_facts = liquid_cash_ceiling(liq_sheet)
        if liq_val is not None:
            liquid_cash_m = round(liq_val, 3)
            cites["liquid_cash_m"] = tuple(f.cite for f in liq_facts)
        if mkt_val > 0:
            marketable_nc_m = round(mkt_val, 3)
            cites["marketable_securities_nc_m"] = tuple(f.cite for f in mkt_facts)
        if bridge["total_debt_m"]:
            total_debt_m = round(_millions(bridge["total_debt_m"]), 3)
            cites["total_debt_m"] = tuple(f.cite for _, f in bridge["total_debt_m"])
            currency = (
                currency
                or bridge["total_debt_m"][0][1].currency
                or bridge["total_debt_m"][0][1].unit
            )
        if cash_m is not None and total_debt_m is not None:
            net_debt_m = round(total_debt_m - cash_m, 3)
        rev_rows = sorted(
            (f for f in plain if f.metric_key == _SEED_FACTS["revenue"]),
            key=lambda f: f.period_end,
        )
        if rev_rows:
            lease_basis = _lease_basis(store, bridge["total_debt_m"], rev_rows[-1]).get(
                "lease_basis"
            )

    from kernel import dcf_history, facts

    def _shares_m(f: ResolvedFact) -> float:
        return scale_shares_millions(float(f.value or 0.0), f.unit)

    dil_rows = sorted(
        (f for f in plain if f.metric_key == _SEED_FACTS["shares"] and (f.value or 0) > 0),
        key=lambda f: f.period_end,
    )
    com_rows = sorted(
        (
            f
            for f in plain
            if f.metric_key == "fin:common_shares_outstanding" and (f.value or 0) > 0
        ),
        key=lambda f: f.period_end,
    )
    sh: ResolvedFact | None = None
    if dil_rows and com_rows:
        d_latest, c_latest = dil_rows[-1], com_rows[-1]
        # Prefer diluted shares unless cover-page common shares are materially newer (> 60 days),
        # preventing a post-quarter-end cover-page date from masking current diluted shares.
        use_dil = True
        with contextlib.suppress(ValueError):
            if (
                dt.date.fromisoformat(c_latest.period_end[:10])
                - dt.date.fromisoformat(d_latest.period_end[:10])
            ).days > 60:
                use_dil = False
        sh = d_latest if use_dil else c_latest
    elif dil_rows:
        sh = dil_rows[-1]
    elif com_rows:
        sh = com_rows[-1]

    diluted_shares_m: float | None = None
    shares_metric: str | None = None
    if sh is not None:
        diluted_shares_m = round(_shares_m(sh), 4)
        shares_metric = sh.metric_key
        cites["diluted_shares_m"] = (sh.cite,)

    # Align anti-dilutive excluded shares to the latest reporting period (do not filter zeros
    # before taking latest, and require recency within 95 days of the latest share/balance date).
    ref_end = (sh.period_end if sh is not None else period_end) or ""
    antidil_all = sorted(
        (f for f in plain if f.metric_key == "fin:antidilutive_excluded_shares"),
        key=lambda f: f.period_end,
    )
    antidil_m: float | None = None
    if antidil_all:
        ad = antidil_all[-1]
        recent_ad = True
        if ref_end:
            with contextlib.suppress(ValueError):
                recent_ad = (
                    dt.date.fromisoformat(ref_end[:10]) - dt.date.fromisoformat(ad.period_end[:10])
                ).days <= 95
        if recent_ad and float(ad.value or 0.0) > 0:
            antidil_m = round(_shares_m(ad), 4)
            cites["antidilutive_excluded_shares_m"] = (ad.cite,)

    # Align convertible_debt to latest balance-sheet period (do not filter zeros before latest,
    # so retired convertible debt returns None instead of persisting forever).
    bal_ccy = (currency or issuers.currency(ticker)).upper()
    conv_all = sorted(
        (
            f
            for f in plain
            if f.metric_key == "fin:convertible_debt" and _fact_ccy(f, bal_ccy) == bal_ccy
        ),
        key=lambda f: f.period_end,
    )
    conv_m: float | None = None
    if conv_all:
        cv = conv_all[-1]
        recent_cv = True
        if period_end:
            with contextlib.suppress(ValueError):
                recent_cv = (
                    dt.date.fromisoformat(period_end[:10])
                    - dt.date.fromisoformat(cv.period_end[:10])
                ).days <= 95
        if recent_cv and float(cv.value or 0.0) > 0:
            conv_m = round(dcf_history.scale_millions(cv), 3)
            cites["convertible_debt_m"] = (cv.cite,)

    return {
        "period_end": period_end,
        "currency": currency or issuers.currency(ticker),
        "cash_m": cash_m,
        "liquid_cash_m": liquid_cash_m,
        "marketable_securities_nc_m": marketable_nc_m,
        "total_debt_m": total_debt_m,
        "net_debt_m": net_debt_m,
        "diluted_shares_m": diluted_shares_m,
        "shares_metric": shares_metric,
        "antidilutive_excluded_shares_m": antidil_m,
        "convertible_debt_m": conv_m,
        "lease_basis": lease_basis,
        "cites": cites,
    }


def _kept_basis(source: Mapping[str, Any]) -> dict[str, str]:
    """The ``lease_basis`` of a run's source, carried to a run made from it."""
    return {"lease_basis": source["lease_basis"]} if source.get("lease_basis") else {}


def _check_age(ticker: str, what: str, end: str, on: str) -> None:
    """Refuse a base year that is out of date."""
    if (age := (dt.date.fromisoformat(on) - dt.date.fromisoformat(end)).days) > STALE_DAYS:
        raise DcfError(
            f"{ticker}: the latest annual {what} on file is for {end}, {age} days before {on}: "
            f"stale (over {STALE_DAYS} days). Load the newer annual report first"
        )


def _check_revenue(ticker: str, revenue: ResolvedFact, plain: list[ResolvedFact]) -> None:
    """Refuse a base year that its own quarters contradict. A negative derived quarter (year
    less nine months) is a sign of a wrong year, not a quarter."""
    end, year = dt.date.fromisoformat(revenue.period_end), float(revenue.value or 0)
    quarters = {
        f.period_type: float(f.value or 0)
        for f in plain
        if f.metric_key == revenue.metric_key
        and (f.period_type or "").startswith("Q")
        and f.unit == revenue.unit
        and 0 <= (end - dt.date.fromisoformat(f.period_end)).days < 320
        and not (f.kind == "derived" and float(f.value or 0) <= 0)
    }
    total = sum(quarters.values())
    if len(quarters) == 4:
        wrong = abs(year - total) > REVENUE_GAP * total
    else:  # part of a year cannot exceed it
        wrong = total > (1 + REVENUE_GAP) * year
    if quarters and min(quarters.values()) > 0 and wrong:
        raise DcfError(
            f"{ticker}: annual revenue for {end} is {year / 1e6:,.0f}m {revenue.cite} but its "
            f"{len(quarters)} quarters on file add up to {total / 1e6:,.0f}m: correct the wrong "
            "fact first"
        )


def _current_shares(
    ticker: str, annual: ResolvedFact, plain: list[ResolvedFact]
) -> tuple[ResolvedFact, str | None]:
    """The year's diluted share count, or the newest later quarter's (and a note) when a stock
    split came between them: the price is quoted on the new count."""
    newer = [
        f
        for f in plain
        if f.metric_key == annual.metric_key
        and (f.period_type or "").startswith("Q")
        and f.kind != "derived"  # an average count does not subtract
        and f.period_end > annual.period_end
        and (f.value or 0) > 0
    ]
    if not newer:
        return annual, None
    latest = max(newer, key=lambda f: f.period_end)
    before, after = float(annual.value or 0), float(latest.value or 0)
    ratio = max(before, after) / min(before, after)
    if ratio <= SPLIT_RATIO:
        return annual, None
    moved = (
        f"diluted shares moved from {before / 1e6:,.1f}m for {annual.period_end} {annual.cite} to "
        f"{after / 1e6:,.1f}m for {latest.period_end} {latest.cite}"
    )
    if ratio > UNIT_RATIO:
        raise DcfError(f"{ticker}: {moved}: too large for a stock split, check the units")
    return latest, f"{moved} (a stock split or a like change): the newer count is used"


def _totals(store: KernelStore, ticker: str, keys: Iterable[str], on: str) -> list[ResolvedFact]:
    """The issuer's undivided figures for ``keys``, for periods that ended by ``on``."""
    from kernel import facts  # facts does not import dcf; kept local, as in _bank_facts

    found = facts.get(store, ticker, list(keys)).facts
    return [f for f in found if f.dims == "{}" and f.value is not None and f.period_end <= on]


@dataclass(frozen=True)
class Share:
    """A reported flow over the revenue of the same span, with the cites behind it."""

    value: float
    cite: str
    span: str = "the year"


def _four_quarters(
    plain: list[ResolvedFact], key: str, end: str, unit: str | None
) -> list[ResolvedFact]:
    """The four quarters of ``key`` that finish on ``end``, or nothing when one is missing."""
    last = dt.date.fromisoformat(end)
    got = {
        f.period_type: f
        for f in plain
        if f.metric_key == key
        and f.period_type in {"Q1", "Q2", "Q3", "Q4"}
        and f.unit == unit
        and 0 <= (last - dt.date.fromisoformat(f.period_end)).days < 320
    }
    found = list(got.values())
    return found if len(found) == 4 and any(f.period_end == end for f in found) else []


def _over_revenue(plain: list[ResolvedFact], name: str) -> Share | None:
    """A ``_SEED_FACTS`` flow over revenue: the latest fiscal year's figure, else the sum of that
    year's four quarters, else the newest four quarters on file over their own revenue."""
    key, sales = _SEED_FACTS[name], _SEED_FACTS["revenue"]
    years = sorted(
        (f for f in plain if f.metric_key == sales and f.period_type == "FY"),
        key=lambda f: f.period_end,
    )
    if not years or not years[-1].value:
        return None
    revenue, end = years[-1], years[-1].period_end
    rows = [f for f in plain if f.metric_key == key and f.period_end >= end]
    if annual := [f for f in rows if f.period_type == "FY" and f.period_end == end]:
        return Share(float(annual[-1].value or 0) / float(revenue.value or 0), annual[-1].cite)
    for last in (end, *sorted({f.period_end for f in rows} - {end}, reverse=True)):
        parts = _four_quarters(plain, key, last, revenue.unit)
        over = [revenue] if last == end else _four_quarters(plain, sales, last, revenue.unit)
        total = sum(float(f.value or 0) for f in over)
        if parts and total > 0:
            return Share(
                sum(float(f.value or 0) for f in parts) / total,
                " ".join(f.cite for f in (*parts, *over)),
                f"the year to {last} (four quarters)",
            )
    return None


def _recent_over_revenue(plain: list[ResolvedFact], *names: str) -> dict[str, Share]:
    """``_SEED_FACTS`` flows over revenue for the newest four quarters after the latest fiscal
    year that have every one of ``names``; empty when none do."""
    sales = [f for f in plain if f.metric_key == _SEED_FACTS["revenue"]]
    year = max(
        (f for f in sales if f.period_type == "FY"), key=lambda f: f.period_end, default=None
    )
    if year is None:
        return {}
    ends = {f.period_end for f in sales if f.period_end > year.period_end}
    for last in sorted(ends, reverse=True):
        over = _four_quarters(plain, _SEED_FACTS["revenue"], last, year.unit)
        total = sum(float(f.value or 0) for f in over)
        parts = {n: _four_quarters(plain, _SEED_FACTS[n], last, year.unit) for n in names}
        if total > 0 and all(parts.values()):
            span = f"the year to {last} (four quarters)"
            return {
                n: Share(
                    sum(float(f.value or 0) for f in used) / total,
                    " ".join(f.cite for f in used),
                    span,
                )
                for n, used in parts.items()
            }
    return {}


def sbc_basis(store: KernelStore, ticker: str, on: str) -> tuple[Share | None, Share | None]:
    """The reported GAAP operating margin and stock compensation rate an input set is held to."""
    keys = [_SEED_FACTS[k] for k in ("revenue", "operating_income", "sbc")]
    plain = _totals(store, issuers.kernel_ticker(ticker), keys, on)
    return _over_revenue(plain, "operating_income"), _over_revenue(plain, "sbc")


def _gaap_margin_check(margin: Any, gaap: Share | None, sbc: Share | None) -> list[str]:
    if margin is None:
        return []
    if gaap is None or sbc is None:
        lacks = "operating margin" if gaap is None else "stock compensation"
        return [
            f"near_op_margin {margin:.1%} is not checked as a gaap margin: no reported {lacks} is "
            "on file"
        ]
    reported = min(1.0, abs(sbc.value))
    if not charges_no_sbc(margin, gaap.value, reported):
        return []
    return [
        f"near_op_margin {margin:.1%} is stated as gaap but is at or above the reported margin "
        f"before stock compensation {gaap.value + reported:.1%} {gaap.cite} {sbc.cite}, so stock "
        "compensation may not be charged at all: check the margin or its basis"
    ]


def sbc_check(store: KernelStore, ticker: str, inputs: Mapping[str, Any], *, on: str) -> list[str]:
    """Where an FCFF run's stock compensation rate and margin do not fit the reported ones.
    They move together (the margin excludes the rate), so this names them and changes neither.
    A ``gaap`` margin has no rate taken from it: only the margin is held to the reported one."""
    f = _nums(inputs)
    rate, margin = float(f.get("near_sbc_pct", 0.0)), f.get("near_op_margin")
    gaap, sbc = sbc_basis(store, ticker, on)
    if inputs.get("margin_basis") == "gaap":
        return _gaap_margin_check(margin, gaap, sbc)
    out: list[str] = []
    reported = 0.0 if sbc is None else min(1.0, abs(sbc.value))  # as the seed caps it
    if sbc is None:
        out.append(
            f"near_sbc_pct {rate:.1%} is not checked: no reported stock compensation is on file"
        )
    elif abs(rate - reported) > SBC_MATERIAL:
        out.append(
            f"near_sbc_pct is kept at {rate:.1%} but {sbc.span} reports {reported:.1%} "
            f"{sbc.cite}: set it together with near_op_margin, which excludes it"
        )
    if margin is None or rate <= SBC_MATERIAL:
        return out
    if gaap is None:
        out.append(
            f"near_op_margin {margin:.1%} is not checked for stock compensation charged twice: no "
            "reported operating margin is on file"
        )
    elif charges_sbc_twice(margin, gaap.value, rate):
        before = "" if sbc is None else f" (reported: {gaap.value + reported:.1%})"
        out.append(
            f"near_op_margin {margin:.1%} is not clear of the GAAP operating margin "
            f"{gaap.value:.1%} {gaap.cite} and the model subtracts near_sbc_pct {rate:.1%} again, "
            "so stock compensation looks charged twice: set the margin before stock "
            f"compensation{before}"
        )
    return out


def amortization_check(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], *, on: str
) -> str | None:
    """A margin that also leaves out the amortization of acquired intangibles (a company's
    non-GAAP margin does) while ``da_ratio`` adds all of D&A back, so that cost counts twice. The
    margin is held to the latest fiscal year and to the newest four quarters, because one
    acquisition moves the cost at once. A flag: a forecast margin can be higher on purpose."""
    names = ("operating_income", "sbc", "da", "amortization")
    keys = [_SEED_FACTS[n] for n in ("revenue", *names)]
    plain = _totals(store, issuers.kernel_ticker(ticker), keys, on)
    f, after = _nums(inputs), inputs.get("margin_basis") == "gaap"
    if not {"near_op_margin", "da_ratio"} <= f.keys():
        return None
    margin, added = float(f["near_op_margin"]), float(f["da_ratio"])
    year = {n: got for n in names if (got := _over_revenue(plain, n)) is not None}
    needs = ("operating_income", "da") if after else ("operating_income", "sbc", "da")
    held = [y for y in (_recent_over_revenue(plain, *needs, "amortization"), year) if y]
    unread: Share | None = None
    for got in held:
        if not set(needs) <= got.keys() or abs(got["da"].value) <= SBC_MATERIAL:
            continue  # sbc_check names a missing margin; a small D&A hides no material part
        basis = got["operating_income"].value + (0.0 if after else abs(got["sbc"].value))
        above = margin - basis
        if "amortization" not in got:
            unread = got["operating_income"] if above > SBC_ROOM else None
            continue
        part = abs(got["amortization"].value)
        full = added > min(abs(y["da"].value) for y in held if "da" in y) - part / 2
        if part > SBC_MATERIAL and full and part / 2 <= above <= 2 * part:
            return (
                f"near_op_margin {margin:.1%} is {above:.1%} of revenue above the reported margin "
                f"on its basis for {got['amortization'].span}, and amortization of intangibles was "
                f"{part:.1%} {got['amortization'].cite}: the margin looks to leave that cost out "
                f"while da_ratio {added:.1%} adds it back, so it counts twice"
            )
    if unread is None:
        return None
    return (
        f"near_op_margin {margin:.1%} is well above the reported margin on its basis {unread.cite} "
        "and is not checked for amortization of acquired intangibles added back twice: no reported "
        "amortization of intangibles is on file"
    )


def _shared_drift(
    store: KernelStore, engine: str, inputs: Mapping[str, Any], on: str
) -> str | None:
    """The shared set's ``rate_check``, for a run on its risk-free rate, not on its own."""
    current = shared(store, on)
    if current is None or engine not in SHARED_TAX or "risk_free_rate" not in inputs:
        return None
    same = float(inputs["risk_free_rate"]) == current["values"]["risk_free_rate"]
    return current.get("rate_check") if same else None


_PAPER = re.compile(r"commercial paper", re.I)
_PAPER_AMOUNT = re.compile(r"[^.;$]{0,80}\$\s*(\d[\d,]*(?:\.\d+)?)")
_OWED = re.compile(r"short-term debt|borrowings|notes payable|outstanding|debt discount", re.I)
# An investment in commercial paper, a cash-flow line, a program's size, or none outstanding.
_NOT_OWED = re.compile(
    r"available-for-sale|marketable|cash equivalents|investments?\b|debt securities|proceeds|"
    r"repayments?|maturities of|exclud|up to|program\b|authori[sz]ed|maximum|\bno\b",
    re.I,
)


def debt_check(store: KernelStore, ticker: str, inputs: Mapping[str, Any], on: str) -> str | None:
    """A debt note of the newest balance sheet that shows commercial paper owed, when that sheet's
    facts have none and the run's debt is no more than they add up to. A flag: the text match can
    be wrong, so it changes nothing."""
    ticker = issuers.kernel_ticker(ticker)
    sheet = _totals(store, ticker, _BALANCE, on)
    issuer, end = store.issuer_id(ticker), max((f.period_end for f in sheet), default=None)
    if issuer is None or end is None:
        return None
    debt = _bridge(store, _at(sheet, end))["total_debt_m"]
    tags = _tags(store, [f for _, f in debt])
    if {_DEBT_TOTAL, _COMMERCIAL_PAPER} & set(tags) or tags.get(
        _SHORT_DEBT, _NO_PAPER
    ) != _NO_PAPER:
        return None
    if float(inputs["total_debt_m"]) > _millions(debt) * 1.005:
        return None  # the owner's own debt is higher: it can hold the paper
    for row in store.search_issuer_passages('"commercial paper"', issuer, end, end, limit=50):
        text = str(row["text"])
        for hit in _PAPER.finditer(text):
            amount = _PAPER_AMOUNT.match(text, hit.end())
            if amount is None or not float(amount[1].replace(",", "")):
                continue
            near = text[max(0, hit.start() - 120) : amount.end() + 60]
            if _OWED.search(near) and not _NOT_OWED.search(near):
                return (
                    f"the {end} notes show commercial paper owed [p:{row['id']}] and no reported "
                    "debt line on file includes it, so total_debt_m can be too low: check the note "
                    "and set total_debt_m"
                )
    return None


def lease_check(
    store: KernelStore, ticker: str, engine: str, inputs: Mapping[str, Any], on: str
) -> str | None:
    """A run that counts operating leases twice: their cost is in operating cost (US GAAP, or a
    model that charges rent) and its debt is the reported debt plus the lease liability."""
    ticker = issuers.kernel_ticker(ticker)
    lease_keys = (_OPERATING_LEASE, *_OPERATING_LEASE_PARTS)
    plain = _totals(store, ticker, (*_BALANCE, *lease_keys), on)
    end = max((f.period_end for f in plain if f.metric_key in _BALANCE), default=None)
    sheet = {} if end is None else _at(plain, end)
    debt = _bridge(store, sheet)["total_debt_m"]
    if engine == "onon_economic_fcff":
        f = _nums(inputs)
        if not any(f.get(f"{s}_rent") for s in ("bear", "base", "bull")):
            return None
        leases, cite, held = float(f["lease_liabilities"]), "", float(f["financial_debt"])
        finance = {_FIN_LEASE, _FIN_LEASE_CUR, _FIN_LEASE_NC}  # IFRS: every lease
        debt = [d for d in debt if d[1].metric_key not in finance]
    else:
        rows = [sheet[k] for k in lease_keys[:1] if k in sheet] or [
            sheet[k] for k in lease_keys[1:] if k in sheet
        ]
        leases, held = _millions((1, f) for f in rows), float(inputs["total_debt_m"])
        cite = "".join(f" {f.cite}" for f in rows)
    if leases <= 0 or abs(held - _millions(debt) - leases) > 0.01 * leases:
        return None
    return (
        f"debt of {held:,.0f}m is the reported debt plus operating leases of {leases:,.0f}m{cite}, "
        "and the model already charges their cost, so the leases count twice: leave them out of "
        "the debt"
    )


def funding_check(
    store: KernelStore, ticker: str, inputs: Mapping[str, Any], on: str
) -> str | None:
    """The debt of a run whose credit book is funded by others, unless that debt is the reported
    debt with all of the funding taken out. A flag: the reported lines do not say what funds the
    book, and the model already charges interest on that funding."""
    f = _nums(inputs)
    share = f.get("credit_funded_share:1", f.get("credit_funded_share", 0.0))
    funding = f.get("open:credit_book_m", 0.0) * share if f.get("overlay") else 0.0
    held = f.get("total_debt_m", 0.0)
    if funding <= 0 or held <= 0:
        return None
    ticker = issuers.kernel_ticker(ticker)
    sheet = _totals(store, ticker, _BALANCE, on)
    end = max((x.period_end for x in sheet), default=None)
    debt = [] if end is None else _bridge(store, _at(sheet, end))["total_debt_m"]
    reported = _millions(debt)
    if debt and held + funding <= reported * 1.005:
        return None
    cites = "".join(f" {x.cite}" for _, x in debt)
    beside = (
        f"the reported debt is {reported:,.0f}m{cites}" if debt else "no reported debt is on file"
    )
    return (
        f"others fund about {funding:,.0f}m of the credit book, the run's debt is {held:,.0f}m and "
        f"{beside}: the model already charges interest on that funding, so total_debt_m must hold "
        "none of it, or it counts twice"
    )


def _refuse_leases(ticker: str, source: Mapping[str, Any], changed: Iterable[str]) -> None:
    if "lease_check" in source and not {"total_debt_m", "financial_debt"}.isdisjoint(changed):
        raise DcfError(f"{ticker}: {source['lease_check']}")


def _checks(
    store: KernelStore, ticker: str, engine: str, inputs: Mapping[str, Any], on: str
) -> dict[str, Any]:
    """The warnings a run's source keeps: its margin basis, stock compensation, amortization and
    debt (FCFF), its leases (a model that charges their cost), the funding of its credit book (a
    driver model) and a drifted shared risk-free rate."""
    drift = _shared_drift(store, engine, inputs, on)
    out: dict[str, Any] = {}
    if engine == "fcff":
        out["sbc_check"] = sbc_check(store, ticker, inputs, on=on)
        if inputs.get("margin_basis") is None:
            out["basis_check"] = (
                "margin basis not stated: near_op_margin is read as before stock compensation "
                "(ex_sbc); state it with kernel dcf set-basis"
            )
        if amortized := amortization_check(store, ticker, inputs, on=on):
            out["amortization_check"] = amortized
        if paper := debt_check(store, ticker, inputs, on):
            out["debt_check"] = paper
    if engine == "onon_economic_fcff" or engine in dcf_drivers.ENGINES:
        out["lease_basis"] = "in_opex"  # it charges rent, or GAAP lease cost in its cost ratios
    if engine in {"fcff", "onon_economic_fcff", *dcf_drivers.ENGINES} and (
        twice := lease_check(store, ticker, engine, inputs, on)
    ):
        out["lease_check"] = twice
    if engine in dcf_drivers.ENGINES and (funding := funding_check(store, ticker, inputs, on)):
        out["funding_check"] = funding
    return out | ({"rate_check": drift} if drift else {})


def seed(store: KernelStore, ticker: str, *, on: str) -> tuple[Inputs, dict[str, Any]]:
    """A starting FCFF input set: the latest fiscal year's reported facts and the stored price,
    with ``SEED_ASSUMED`` for the rest. The source names each input's cite or marks it assumed.
    Cash or debt with no row on the newest balance sheet is unavailable, never zero: it is named
    in ``balance_missing`` with no cite, and ``new`` and ``rebuild`` do not use its value. So is
    debt with only its short-term part there, when an earlier sheet of the year has the rest.
    A margin or cost rate with no annual figure is named in ``missing_facts``, with the quarters
    or the assumed value that stands in for it."""
    ticker = issuers.kernel_ticker(ticker)
    quote = store.series(f"price:{ticker}", end=on, latest_only=True)
    if not quote or quote[0]["value"] is None:
        raise DcfError(f"{ticker}: a new DCF needs a stored price (run kernel market first)")
    plain = _totals(store, ticker, [*_SEED_FACTS.values(), *_BALANCE], on)
    annual = sorted(
        {f.period_end for f in plain if f.period_type == "FY" and f.metric_key == "fin:revenue"}
    )
    if not annual:
        raise DcfError(f"{ticker}: no annual reported facts to seed a DCF")
    flows = [f for f in plain if f.period_type == "FY"]
    year = {f.metric_key: f for f in flows if f.period_end == annual[-1]}
    prior = {f.metric_key: f for f in flows if len(annual) > 1 and f.period_end == annual[-2]}
    revenue = year.get(_SEED_FACTS["revenue"])
    if revenue is None or not revenue.value:
        raise DcfError(f"{ticker}: no reported revenue for {annual[-1]}")
    _check_age(ticker, "revenue", annual[-1], on)
    _check_revenue(ticker, revenue, plain)
    reported = revenue.unit or "USD"
    adr = issuers.adr_ratio(ticker)
    quoted = str(quote[0]["currency"] or "USD")
    if reported != quoted:
        if quoted == "USD" and adr is None:
            raise DcfError(
                f"{ticker}: reports in {reported} but is quoted in USD: set the ADR ratio "
                '(issuers.json adr_ratio), or listing "ordinary" if its ordinary shares trade in USD'
            )
        if quoted != "USD" and adr is None:
            if "." in ticker or issuers.profile(ticker).get("listing") == "ordinary":
                adr = 1.0
            else:
                raise DcfError(
                    f"{ticker}: reported_currency_differs_from_quote; start it from a sheet"
                )
    rev = float(revenue.value)
    price_cite = f"[s:{quote[0]['id']}]"
    cites: dict[str, str] = {"seg:Total company:base": revenue.cite, "price": price_cite}
    fx = market.to_currency(store, 1.0, reported, quoted, on)
    if fx is None:
        raise DcfError(f"{ticker}: no stored {reported}{quoted} rate to seed fx_to_usd")
    cites["fx_to_usd"] = f"[s:{fx[1]}]" if fx[1] is not None else revenue.cite  # its unit

    gaps: dict[str, str] = {}

    def share(name: str, key: str, default: float) -> float:
        """A flow as a share of revenue; ``gaps`` names a default or quarters used instead."""
        got, wanted = _over_revenue(plain, name), f"{_SEED_FACTS[name]} for {annual[-1]}"
        if got is None:
            gaps[key] = f"assumed at {default:.1%} of revenue: missing fact {wanted}"
            return default
        if got.span != "the year":
            gaps[key] = f"taken from {got.span}: missing fact {wanted}"
        cites[key] = got.cite
        return got.value

    def outflow(name: str, key: str, default: float) -> float:
        """A cost as a share of revenue (capex is reported negative, so the size is used)."""
        return min(1.0, abs(share(name, key, default)))

    before = prior.get(_SEED_FACTS["revenue"])
    if before is not None and before.value:
        growth = min(0.5, max(-0.2, rev / float(before.value) - 1))
        cites["seg:Total company:near"] = f"{revenue.cite} {before.cite}"
    else:
        growth = 0.05
    # The engine subtracts stock compensation itself, so the margin excludes it (legacy
    # redesign contract): GAAP operating income plus stock compensation, signed.
    sbc = outflow("sbc", "near_sbc_pct", 0.0)
    margin = share("operating_income", "near_op_margin", 0.15)
    if "near_op_margin" in cites:
        margin = min(0.8, max(-0.5, margin + sbc))
        if sbc:
            cites["near_op_margin"] += f" {cites['near_sbc_pct']}"
    tax, pretax = year.get(_SEED_FACTS["tax"]), year.get(_SEED_FACTS["pretax"])
    if tax and pretax and tax.value is not None and pretax.value and float(pretax.value) > 0:
        tax_rate = min(0.35, max(0.0, float(tax.value) / float(pretax.value)))
        cites["tax_rate"] = f"{tax.cite} {pretax.cite}"
    else:
        tax_rate = 0.21
    shares = year.get(_SEED_FACTS["shares"])
    if shares is None or not shares.value:
        # M-60: fall back to latest quarterly / half-year diluted shares when FY shares are absent.
        q_shares = [
            f
            for f in plain
            if f.metric_key == _SEED_FACTS["shares"]
            and f.value
            and f.value > 0
            and ((f.period_type or "").startswith("Q") or f.period_type in {"6M", "H2"})
            and abs((dt.date.fromisoformat(f.period_end) - dt.date.fromisoformat(annual[-1])).days)
            <= STALE_DAYS
        ]
        if not q_shares:
            raise DcfError(f"{ticker}: no reported diluted shares for {annual[-1]}")
        shares = max(q_shares, key=lambda f: f.period_end)
        gaps["diluted_shares_m"] = (
            f"taken from {shares.period_type} {shares.period_end}: missing annual fact "
            f"{_SEED_FACTS['shares']} for {annual[-1]}"
        )
    shares, split = _current_shares(ticker, shares, plain)
    cites["diluted_shares_m"] = shares.cite
    sheet = [f for f in plain if f.metric_key in _BALANCE]
    latest_end = max([annual[-1], *(f.period_end for f in sheet)])  # one balance-sheet date
    bridge = _bridge(store, _at(sheet, latest_end))
    liq_extras = _totals(store, ticker, (_MARKETABLE_NC,), on)
    liq_sheet = _at(
        [
            f
            for f in (*sheet, *liq_extras)
            if f.metric_key in (_CASH, _SHORT_INVESTMENTS, _CASH_TOTAL, _MARKETABLE_NC)
            and _fact_ccy(f, reported) == reported.upper()
        ],
        latest_end,
    )
    liq_val, liq_facts, mkt_val, _ = liquid_cash_ceiling(liq_sheet)
    missing = {key for key, used in bridge.items() if not used}
    main = [f for f in sheet if f.metric_key in _MAIN_DEBT and f.period_end >= annual[-1]]
    last = max((f.period_end for f in main), default=latest_end)
    if last < latest_end and any(f.value for f in main if f.period_end == last):
        missing.add("total_debt_m")  # at most its short-term part is on the newest sheet
    balance: dict[str, float] = {}
    for key, used in bridge.items():
        if used:
            balance[key] = _millions(used)
        if key not in missing:
            cites[key] = " ".join(f.cite for _, f in used)
    capex = outflow("capex", "capex_y1_m", 0.04) * rev * (1 + growth) / 1e6
    rf_rate, rf_cite = risk_free_rate_for(store, ticker, reported, on=on)
    if rf_cite is not None:
        cites["risk_free_rate"] = rf_cite
    inputs: Inputs = {
        **SEED_ASSUMED,
        **({"risk_free_rate": rf_rate} if reported != "USD" or rf_cite is not None else {}),
        "seg:Total company:base": rev / 1e6,
        "seg:Total company:near": growth,
        "margin_basis": "ex_sbc",
        "near_op_margin": margin,
        "terminal_op_margin": margin,
        "tax_rate": tax_rate,
        "da_ratio": outflow("da", "da_ratio", 0.04),
        "capex_y1_m": capex,
        "near_sbc_pct": sbc,
        "terminal_sbc_pct": sbc,
        "diluted_shares_m": float(shares.value or 0) / 1e6,
        "price": float(quote[0]["value"]),
        "fx_to_usd": fx[0],
        **({} if adr is None else {"adr_ratio": adr}),
        **balance,
    }
    common = shared(store)
    held: dict[str, Any] = {"share_basis": split} if split else {}
    if liq_val is not None and (
        mkt_val > 0 or ("cash_m" in balance and liq_val > balance["cash_m"] + 1e-6)
    ):
        held["liquid_cash_ceiling"] = {
            "value_m": round(liq_val, 3),
            "cites": [f.cite for f in liq_facts],
        }
    if missing:
        held["balance_missing"] = sorted(missing)
    for near, term in (
        ("near_op_margin", "terminal_op_margin"),
        ("near_sbc_pct", "terminal_sbc_pct"),
    ):
        if near in gaps:
            gaps[term] = gaps[near]
    if gaps:
        held["missing_facts"] = gaps
    recent = [f for f in sheet if f.metric_key == _SHORT_INVESTMENTS and f.period_end >= annual[-1]]
    if recent and [f.metric_key for _, f in bridge["cash_m"]] == [_CASH]:
        held["balance_gap"] = (
            f"no short-term investments are on file for {latest_end}, so cash_m leaves them out "
            f"(last on file: {recent[-1].period_end} {recent[-1].cite})"
        )
    if common is not None:  # the shared set replaces the seed rates; the reported rate is kept
        if "tax_rate" in cites:
            held["reported_tax_rate"] = {"value": tax_rate, "cite": cites.pop("tax_rate")}
        shared_vals = shared_inputs("fcff", inputs, common["values"])
        if reported != "USD":
            shared_vals.pop("risk_free_rate", None)  # never overwrite non-USD r_f with US 10Y
        elif "risk_free_rate" in shared_vals:
            cites.pop("risk_free_rate", None)  # shared set overrides macro:us_10y cite
        inputs |= shared_vals
        held["shared"] = {"version": common["version"]}
    source = {
        "kind": "seeded",
        **({} if adr is None else {"listing": _listing(ticker, adr)}),
        **({"quote_currency": quoted} if quoted != "USD" else {}),
        "facts_period_end": annual[-1],
        "balance_as_of": latest_end,
        "from_facts": cites,
        **_lease_basis(store, bridge["total_debt_m"], revenue),
        "assumed": sorted(
            k
            for k in inputs
            if k not in {*cites, "adr_ratio", "margin_basis", *(SHARED_KEYS if common else ())}
        ),
        **held,
        "inputs_as_of": on,
    }
    return inputs, {"source": source, "price_cite": price_cite}


FINANCIAL_ENGINES = frozenset(
    {"bank_excess_return", "platform_fcfe", "meli_sotp", "fintech_sotp", "holdco_sotp"}
)
CREDIT_ISSUERS = frozenset({"JPM", "HDB", "NU", "SOFI", "BN", "MELI", "COIN"})


def _is_credit_issuer(store: KernelStore, ticker: str) -> bool:
    """Whether ``ticker`` is a bank, lender, or financial holding company where FCFF is inappropriate."""
    symbol = issuers.kernel_ticker(ticker)
    if symbol in CREDIT_ISSUERS:
        return True
    if any(k.rpartition(":")[2] in FINANCIAL_ENGINES for k in store.series_keys(symbol, "dcf")):
        return True
    quoted = store.series(f"multiples:{symbol}", latest_only=True)
    if quoted:
        sector = json.loads(quoted[0]["detail_json"] or "{}").get("sector")
        if sector == "Financial Services":
            return True
    return False


def new(
    store: KernelStore,
    ticker: str,
    changes: Mapping[str, str] | None = None,
    *,
    on: str,
    preview: bool = False,
    allow_fcff: bool = False,
) -> dict[str, Any] | sqlite3.Row:
    """Start an FCFF run for a name with none: seed it, apply owner edits, preview or save.
    Refused while cash or debt has no balance-sheet row and no owner value, and refused for
    credit/financial issuers unless ``allow_fcff=True``."""
    if not allow_fcff and _is_credit_issuer(store, ticker):
        raise DcfError(
            f"{issuers.kernel_ticker(ticker)}: credit/financial issuer — FCFF is not appropriate "
            "for banks or lenders; start an equity/financial engine (bank_excess_return, "
            "platform_fcfe, holdco_sotp, or fintech_sotp) or pass allow_fcff=True"
        )
    inputs, meta = seed(store, ticker, on=on)
    missing = cast(list[str], meta["source"].get("balance_missing", []))
    if refused := [key for key in missing if key not in (changes or {})]:
        rows = ", ".join(f"{key} ({_SIDES[key]})" for key in refused)
        sets = " ".join(f"--set {key}=<millions>" for key in refused)
        raise DcfError(
            f"{ticker}: no balance-sheet row at {meta['source']['balance_as_of']} for {rows}. A "
            f"missing row is not zero: load it, or give the value with kernel dcf new {sets}"
        )
    held = {**inputs, **dict.fromkeys(missing, 0.0)}  # each is in changes
    inputs = _apply("fcff", held, changes or {})
    base = {**meta["source"], **_checks(store, ticker, "fcff", inputs, on)}
    base.pop("missing_facts", None)
    base |= _missing_facts(meta["source"], changes or {})  # an owner value fills its gap
    _refuse_leases(ticker, base, changes or {})
    if preview:
        return {**run("fcff", inputs), "source": base}
    seeded = {"engine": "fcff", "inputs": inputs, "source": base}
    source = {
        **base,
        "edited": sorted(changes or {}),
        **_shared_from(seeded, changes or {}),
    }
    cite = meta["price_cite"]
    return save(
        store, ticker, "fcff", inputs, on=on, source=source, price_cite=cite, rules=max(RULES)
    )


def reasons_kept(
    source: Mapping[str, Any], changes: Iterable[str], *, fresh_pass: bool
) -> dict[str, Any]:
    """The input notes of a run's source that still hold once ``changes`` are made. A fresh
    assumption pass that moves a segment's growth also drops the notes on the path it replaced:
    that segment's other growth notes and the one on the shape of the fade, which quotes it."""
    changed = set(changes)
    edited = changed | {k.rsplit(":", 1)[0] for k in changed if ":" in k}
    edited |= {
        k.split(":", 1)[1].rsplit(":", 1)[0]
        for k in changed
        if k.startswith(("base:", "bear:", "bull:"))
    }
    stale_prefixes: tuple[str, ...] = ()
    if fresh_pass:
        stale_prefixes = ("consensus:", "base:", "bear:", "bull:")
        edited |= {"exit_multiple", "exit_multiple_y5", "exit_fcf_multiple", "company_class"}
        grown = {
            k.rsplit(":", 1)[0]
            for k in changed
            if k.startswith("seg:") and k.endswith((":near", ":term"))
        }
        edited |= {f"{seg}:{part}" for seg in grown for part in ("near", "term", "terminal")}
        edited |= {"growth_fade_curvature"} if grown else set()
    return {
        k: v
        for k, v in cast(dict[str, Any], source.get("reasons") or {}).items()
        if k not in edited and not k.startswith(stale_prefixes)
    }


def edit(
    store: KernelStore,
    ticker: str,
    changes: Mapping[str, str],
    *,
    on: str,
    preview: bool = False,
    note: Mapping[str, Any] | None = None,
    reason: str | None = None,
    release: Iterable[str] = (),
    price_cite: str | None = None,
    enforce_gate: bool = True,
) -> dict[str, Any] | sqlite3.Row:
    """The editor: apply owner field edits to the latest run and save (or only preview) it.
    Each edited input is kept in ``source.overrides`` with its ``reason``, and no refresh moves
    it until ``release`` gives it back to the evidence. ``note`` joins the run's source (the
    assumption pass keeps its prose and records there): those changes are not the owner's own."""
    ticker = issuers.kernel_ticker(ticker)
    base = latest(store, ticker)
    if base is None:
        raise DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    if detail["engine"] == "legacy_value":
        raise DcfError(
            f"{ticker}: a carried-over legacy value has no model; start one with kernel dcf new"
        )
    held, given = owned(detail.get("source") or {}), tuple(release)
    if unset := [k for k in given if k not in held]:
        raise DcfError(f"{ticker}: {unset[0]} is not a number the owner set")
    inputs = _apply(detail["engine"], dict(detail["inputs"]), changes)
    own = () if note else tuple(changes)
    told = {k: " ".join((reason or "").split()) or None for k in own}
    checks = {
        **_kept_basis(detail.get("source") or {}),
        **_checks(store, ticker, detail["engine"], inputs, on),
        **_missing_facts(detail.get("source") or {}, changes),
        **_overrides(base, inputs, own, on=on, reasons=told, released=given),
    }
    _refuse_leases(ticker, checks, changes)
    if preview:
        result = run(detail["engine"], inputs)
        out: dict[str, Any] = {**result, "source": checks}
        if detail["engine"] in dcf_drivers.ENGINES:
            from kernel import dcf_history

            spec = dcf_drivers.load_spec(ticker)
            out["history"] = dcf_history.model_history(
                store,
                ticker,
                detail["engine"],
                inputs,
                on=on,
                spec=spec,
                outputs=result["outputs"],
            )
        return out
    prev_source = cast(dict[str, Any], detail.get("source") or {})
    fresh_pass = bool(note and "assumption_pass" in note)
    kept_reasons = reasons_kept(prev_source, changes, fresh_pass=fresh_pass)
    if note and isinstance(note.get("reasons"), dict):
        kept_reasons |= cast(dict[str, Any], note["reasons"])
    kept_price_cite = (
        price_cite
        if price_cite is not None
        else (
            note.get("price_cite")
            if note and note.get("price_cite")
            else (None if "price" in changes else detail.get("price_cite"))
        )
    )
    merged_source: dict[str, Any] = {
        "kind": "owner_edit",
        "edited": sorted(changes),
        "from_run": f"[s:{base['id']}]",
        "inputs_as_of": on,
        **checks,
        **_shared_from(detail, changes),
        **({k: v for k, v in (note or {}).items() if k not in {"reasons", "price_cite"}}),
    }
    if kept_reasons:
        merged_source["reasons"] = kept_reasons
    # Preserve verified [f:id]/[p:id] provenance on unchanged carried balance keys across edits.
    from kernel import dcf_assume

    carried_keys = (
        "strategic_investments_m",
        "total_debt_m",
        "cash_m",
        "diluted_shares_m",
        "overlay_acv_m",
        "open:overlay_acv_m",
    )
    prev_inputs = cast(dict[str, Any], detail.get("inputs") or {})
    unchanged_balance = {
        k: inputs[k]
        for k in carried_keys
        if k in inputs
        and k not in changes
        and prev_inputs.get(k) == inputs.get(k)
        and k not in cast(dict[str, Any], merged_source.get("from_facts") or {})
    }
    if unchanged_balance:
        preserved = dcf_assume.resolve_carried_provenance(
            store, ticker, unchanged_balance, prev_source, on
        )
        if preserved:
            existing_ff = dict(cast(dict[str, str], merged_source.get("from_facts") or {}))
            merged_source["from_facts"] = preserved | existing_ff
    engine = str(detail["engine"])
    if engine == "fcff" or engine in dcf_drivers.ENGINES:
        from kernel import dcf_assume, dcf_diagnostics

        with contextlib.suppress(DcfError, KeyError, ValueError, TypeError):
            recomputed = run(engine, inputs)
            spec = dcf_drivers.load_spec(ticker) if engine in dcf_drivers.ENGINES else None
            preview_like: dict[str, Any] = {**recomputed, "source": merged_source}
            if engine in dcf_drivers.ENGINES:
                from kernel import dcf_history

                preview_like["history"] = dcf_history.model_history(
                    store,
                    ticker,
                    engine,
                    inputs,
                    on=on,
                    spec=spec,
                    outputs=recomputed["outputs"],
                )
            fresh_diag, _ = dcf_diagnostics.compute(
                store, ticker, engine, base, inputs, preview_like, spec, on
            )
            preview_like["diagnostics"] = fresh_diag
            quote, comparable = dcf_assume._live_quote(  # pyright: ignore[reportPrivateUsage]
                store, ticker, base, inputs, on
            )
            live = inputs.get("price") if quote is None else quote["value"]
            preview_like["live_price"] = live if comparable else None
            fresh_summary = dcf_assume.build_factual_summary(preview_like, prior_run=base)
            if isinstance(merged_source.get("assumption_pass"), dict):
                ap = dict(cast(dict[str, Any], merged_source["assumption_pass"]))
                ap["diagnostics"] = fresh_diag
                if "facts_summary" in ap or not fresh_pass:
                    ap["facts_summary"] = fresh_summary
                merged_source["assumption_pass"] = ap
            else:
                merged_source["diagnostics"] = fresh_diag
                merged_source["facts_summary"] = fresh_summary
    return save(
        store,
        ticker,
        detail["engine"],
        inputs,
        on=on,
        price_cite=str(kept_price_cite) if kept_price_cite else None,
        enforce_gate=enforce_gate,
        source=merged_source,
    )


def refresh(store: KernelStore, ticker: str, *, on: str) -> sqlite3.Row:
    """Reprice the latest run at the latest stored close. Balance-sheet inputs stay as the
    source run recorded them (the run's source says where they came from)."""
    ticker = issuers.kernel_ticker(ticker)
    base = latest(store, ticker)
    quote = store.series(f"price:{ticker}", end=on, latest_only=True)
    if base is None or not quote or quote[0]["value"] is None:
        raise DcfError(f"{ticker}: refresh needs a stored DCF and a stored price")
    detail = json.loads(base["detail_json"])
    price, cite, made_from = float(quote[0]["value"]), f"[s:{quote[0]['id']}]", f"[s:{base['id']}]"
    inputs = {**detail["inputs"], "price": price}
    prev_source = cast(dict[str, Any], detail.get("source") or {})
    from kernel import dcf_assume

    preserved_ff = dcf_assume.resolve_carried_provenance(store, ticker, inputs, prev_source, on)
    return save(
        store,
        ticker,
        detail["engine"],
        inputs,
        on=on,
        price_cite=cite,
        source={
            "kind": "price_refresh",
            "from_run": made_from,
            "inputs_from": detail.get("source"),
            **({"from_facts": preserved_ff} if preserved_ff else {}),
            "inputs_as_of": inputs_as_of(base),
            **_kept_basis(prev_source),
            **_checks(store, ticker, detail["engine"], inputs, on),
            **_missing_facts(prev_source),
            **_shared_from(detail),
            **_priced(_overrides(base, inputs, on=on), price, cite, on, made_from),
        },
    )


_DATA = ("price", "fx_to_usd", "cash_m", "total_debt_m", "diluted_shares_m", "da_ratio")
# Inputs a rebuild cannot take from reported facts, per engine, and why. Legacy's builders
# re-read only the price for the first five (their other inputs were owner files or an
# owner-reviewed period); the bank builder also re-read the credit book from FMP, which the
# kernel facts have no line for. The rebuild keeps them and says so.
NOT_REFRESHED = {
    "platform_fcfe": "book equity (eq0), diluted shares and price refresh from reported facts; "
    "customers, ARPAC, credit book and margins are owner-entered (legacy <T>_platform.json)",
    "holdco_sotp": "diluted shares (shares_m) and price refresh from reported facts; segment "
    "marks are owner-entered with notes (legacy sotp marks)",
    "fintech_sotp": "diluted shares (shares_m) and price refresh from reported facts; segment "
    "contribution profits, multiples and corporate costs are owner-entered (legacy <T>_sotp.json)",
    "meli_sotp": "diluted shares and price refresh from reported facts; segment revenue, credit "
    "book and net cash come from an owner-reviewed period (set them with kernel dcf edit)",
    "onon_economic_fcff": "the reported drivers and the CHF rate come from an owner-reviewed "
    "period (legacy input recipe); a new period needs a new review: set them with kernel dcf edit",
    **dict.fromkeys(
        dcf_drivers.ENGINES,
        "the opening figures of the business lines, balances and year-to-date figures come from a "
        "reviewed quarter; a new quarter needs a new review: set them with kernel dcf edit",
    ),
    "bank_excess_return": "the credit book and earning assets have no reported line in the "
    "kernel facts (legacy read them from FMP), so they are kept from the last run; set them by "
    "hand: kernel dcf edit --set book=<millions> --set earning_assets=<millions>",
}
_BANK = {"equity": "fin:total_stockholders_equity", "shares": "fin:weighted_avg_shares_diluted"}


def _bank_facts(
    store: KernelStore, ticker: str, old: Inputs, on: str
) -> tuple[dict[str, tuple[float, str]], list[str], str | None]:
    """Reported actuals for financial/lender engines: latest book equity (``equity`` or ``eq0``)
    and diluted shares (``shares`` or ``shares_m``, with quarterly fallback when annual is missing),
    plus ``fx_to_usd`` for non-USD reporters. Keeps all owner valuation assumptions untouched."""
    from kernel import facts  # facts does not import dcf; kept local, as in seed

    plain = [
        f
        for f in facts.get(store, ticker, list(_BANK.values())).facts
        if f.dims == "{}" and f.value is not None and f.period_end <= on
    ]
    found = [f for f in plain if f.period_type == "FY"]
    quarterly = [
        f for f in plain if (f.period_type or "").startswith("Q") or f.period_type in {"6M", "H2"}
    ]
    if not found and not quarterly:
        return {}, ["no reported equity or shares on file: both kept"], None
    end = max(f.period_end for f in (found or quarterly))
    _check_age(ticker, "equity or share count", end, on)
    year = {f.metric_key: f for f in found if f.period_end == end}
    got: dict[str, tuple[float, str]] = {}
    notes: list[str] = []
    share_key = next((k for k in ("shares", "shares_m", "diluted_shares_m") if k in old), "shares")
    shares = year.get(_BANK["shares"])
    if shares is None or not shares.value:
        q_sh = [f for f in quarterly if f.metric_key == _BANK["shares"] and f.value and f.value > 0]
        if q_sh:
            shares = max(q_sh, key=lambda f: f.period_end)
    if shares is not None and shares.value:
        shares, split = _current_shares(ticker, shares, plain)
        notes += [split] if split else []
        got[share_key] = (float(shares.value or 0) / 1e6, shares.cite)
    eq_key = next((k for k in ("equity", "eq0") if k in old), None)
    if eq_key is not None:
        equity = year.get(_BANK["equity"])
        if equity is None:
            q_eq = [f for f in quarterly if f.metric_key == _BANK["equity"] and f.value is not None]
            if q_eq:
                equity = max(q_eq, key=lambda f: f.period_end)
        if equity is not None:
            unit = equity.unit or "USD"
            if (unit == "USD") != (float(old.get("fx_to_usd", 1.0)) == 1.0):
                notes.append(f"equity is reported in {unit} and the run is not: equity kept")
            else:
                got[eq_key] = (float(equity.value or 0.0) / 1e6, equity.cite)
                fx = None if unit == "USD" else market.to_currency(store, 1.0, unit, "USD", on)
                if fx is not None:
                    got["fx_to_usd"] = (fx[0], f"[s:{fx[1]}]" if fx[1] is not None else equity.cite)
                elif unit != "USD":
                    notes.append(f"no stored {unit}USD rate: fx_to_usd kept")
    return got, notes, end


def _input_date(store: KernelStore, run: sqlite3.Row, key: str) -> str:
    """The date behind a run's input: the period end of its reported fact, looked up through the
    runs that kept it, else the date of the run that set it."""
    while True:
        source = cast(dict[str, Any], json.loads(run["detail_json"] or "{}").get("source") or {})
        cites = cast(dict[str, str], source.get("refreshed") or source.get("from_facts") or {})
        fact = parent = None
        if key not in (source.get("edited") or ()):
            fact = re.search(r"\[f:(\d+)\]", str(cites.get(key)))
            parent = re.search(r"\[s:(\d+)\]", str(source.get("from_run")))
        if fact and (rows := store.resolution_rows([int(fact[1])])):
            return str(rows[0]["period_end"])[:10]
        if not parent or not (older := store.series_by_id([int(parent[1])])):
            return f"{run['observed_on']} (the run that set it)"
        run = older[0]


def _jump(base: sqlite3.Row, result: Mapping[str, Any]) -> dict[str, str]:
    """``value_check``: a rebuilt value outside half to twice the run's, which is not saved
    unless the caller allows it."""
    old, new = float(base["value"]), float(result["outputs"]["value_per_share"])
    ratio = new / old if old else math.inf
    if 0.5 <= ratio <= 2.0:
        return {}
    return {
        "value_check": f"rebuilt value {new:,.2f} is {ratio:.2f}x the {old:,.2f} of run "
        f"[s:{base['id']}]"
    }


HOLD_MOVE = 0.10  # a rebuild that no one asked for may move the value this far, price aside


def _shown(value: Any) -> str:
    if not isinstance(value, int | float):
        return "unset" if value is None else str(value)
    return f"{value:,.0f}" if abs(value) >= 100 else f"{value:.4g}"


def hold(base: sqlite3.Row, new: sqlite3.Row) -> str | None:
    """Why the loop must not save ``new``, its rebuild of ``base``: it was made under another
    calculation rule, or its value moves by over ``HOLD_MOVE`` with the price input held at the
    old run's. Names the old value, the new value, the cause and the command that accepts it; None
    when it may be saved."""
    was, now = (cast(dict[str, Any], json.loads(r["detail_json"])) for r in (base, new))
    engine, before, after = str(was["engine"]), was["inputs"], now["inputs"]
    old, pinned = float(base["value"]), {"price": before["price"]} if before.get("price") else {}
    at_old_price = cast(float, value_of(engine, {**after, **pinned}))

    def move(value: float) -> float:
        return value / old - 1 if old > 0 else math.inf

    causes: list[str] = []
    rules = _rules(was), _rules(now)
    if rules[0] != rules[1]:
        said = "; ".join(RULES[n] for n in range(rules[0] + 1, rules[1] + 1))
        causes.append(f"new calculation rule ({said})")
    jumped = now["source"].get("value_check")
    if jumped or round(abs(move(at_old_price)), 9) > HOLD_MOVE:
        alone: list[tuple[float, str]] = []
        for key in sorted(k for k in after if k != "price" and after[k] != before.get(k)):
            step = f"{key} {_shown(before.get(key))} to {_shown(after[key])}"
            try:
                effect = move(cast(float, value_of(engine, {**before, key: after[key]})))
            except DcfError:
                alone.append((math.inf, step))
            else:
                alone.append((abs(effect), f"{step} ({effect:+.1%} alone)"))
        alone.sort(key=lambda a: -a[0])
        causes += [step for _, step in alone[:3]] or ["the price input"]
    if not causes:
        return None
    return (
        f"held, not saved: old value {old:,.2f} [s:{base['id']}], new value {new['value']:,.2f}, "
        f"{at_old_price:,.2f} at the old price input ({move(at_old_price):+.1%}); cause: "
        f"{'; '.join(causes)}. To accept it, run kernel dcf rebuild"
        + (" --allow-jump (the value is outside half to twice the old one)" if jumped else "")
    )


def _refuse_jump(ticker: str, source: Mapping[str, Any], allow_jump: bool) -> None:
    if "value_check" in source and not allow_jump:
        raise DcfError(
            f"{ticker}: {source['value_check']}: not saved. Check its inputs with --preview. If one "
            "is wrong, set it with kernel dcf edit, then rebuild; if they are right, rebuild with "
            "--allow-jump"
        )


def _rebuild_other(
    store: KernelStore,
    ticker: str,
    base: sqlite3.Row,
    changes: Mapping[str, str],
    *,
    on: str,
    preview: bool,
    allow_jump: bool,
) -> dict[str, Any] | sqlite3.Row:
    """A rebuild of a non-FCFF engine: what legacy re-read after a print (the price; a bank's
    equity and shares too), every other input kept and named in ``not_refreshed``."""
    detail = json.loads(base["detail_json"])
    engine, old = str(detail["engine"]), cast(Inputs, dict(detail["inputs"]))
    quote = store.series(f"price:{ticker}", end=on, latest_only=True)
    if not quote or quote[0]["value"] is None:
        raise DcfError(f"{ticker}: a rebuild needs a stored price (run kernel market first)")
    got: dict[str, tuple[float, str]] = {
        "price": (float(quote[0]["value"]), f"[s:{quote[0]['id']}]")
    }
    notes, end = [NOT_REFRESHED[engine]], None
    if engine in FINANCIAL_ENGINES:
        reported, more, end = _bank_facts(store, ticker, old, on)
        got, notes = got | reported, notes + more
    price, price_cite = got["price"]  # the cite is kept when the engine has no price input
    held = cast(dict[str, Any], detail.get("source") or {})
    got, kept = _keep_owned(held, {k: v for k, v in got.items() if k in old and k not in changes})
    notes += kept
    inputs = _apply(engine, {**old, **{k: v for k, (v, _) in got.items()}}, changes)
    if drift := _shared_drift(store, engine, inputs, on):
        notes.append(drift)
    result = run(engine, inputs)
    source = {
        "kind": "full_refresh",
        "from_run": f"[s:{base['id']}]",
        "refreshed": {k: cite for k, (_, cite) in got.items()},
        "kept": sorted(k for k in old if k not in got),
        "not_refreshed": notes,
        "facts_period_end": end,
        "edited": sorted(changes),
        "inputs_as_of": inputs_as_of(base),
        **_checks(store, ticker, engine, inputs, on),
        **_jump(base, result),
        **_shared_from(detail, changes),
        **_overrides(base, inputs, changes, on=on),
    }
    if "price" in got:
        source |= _priced(source, price, price_cite, on, f"[s:{base['id']}]")
    _refuse_leases(ticker, source, changes)
    if preview:
        return {**result, "source": source}
    _refuse_jump(ticker, source, allow_jump)
    return save(
        store, ticker, engine, inputs, on=on, source=source, price_cite=price_cite, rules=max(RULES)
    )


def _plain(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _segment_bases(
    store: KernelStore, ticker: str, old: Inputs, end: str, total: float, total_cite: str
) -> tuple[dict[str, tuple[float, str]], str | None]:
    """Each run segment's reported revenue (millions) for ``end``, with its cite, or nothing
    and why (matched by name or old base after a rename; one <=1% segment takes the rest)."""
    from kernel import facts  # facts does not import dcf; kept local, as in seed

    fy = [
        (m, f.period_end, float(f.value) / 1e6, f.cite)
        for f in facts.get(store, ticker, ["segment:revenue"]).facts
        if f.period_type == "FY"
        and f.value is not None
        and "geography" not in (dims := json.loads(f.dims))
        and (m := _plain(dims.get("product") or dims.get("segment") or ""))
    ]
    now = {m: (val, cite) for m, p, val, cite in fy if p == end}
    if not now:
        return {}, f"no segment revenue is on file for the year ended {end}"
    got: dict[str, tuple[float, str]] = {}
    used: set[str] = set()
    left: list[str] = []
    for s in segments(old):
        base = float(old[f"seg:{s}:base"])
        same = {m for m, _, val, _ in fy if m in now and abs(val - base) <= 0.5}
        m = _plain(s) if _plain(s) in now else (next(iter(same)) if len(same) == 1 else None)
        if m is None or m in used:
            left.append(s)
        else:
            used.add(m)
            got[s] = now[m]
    rest, small = total - sum(v for v, _ in got.values()), 0.01 * total
    if len(left) == 1 and abs(rest) <= small and abs(float(old[f"seg:{left[0]}:base"])) <= small:
        return got | {left[0]: (rest, " ".join([total_cite, *(c for _, c in got.values())]))}, None
    if left:
        return {}, f"no reported revenue for {', '.join(left)} in the year ended {end}"
    if abs(rest) > 0.005 * total:
        return {}, f"the reported segments add up to {total - rest:,.0f}m, not the total"
    return got, None


def _base_revenue(inputs: Mapping[str, Any]) -> float:
    return sum(float(inputs[f"seg:{s}:base"]) for s in segments(inputs))


def _capex_revenue(store: KernelStore, run: sqlite3.Row) -> float:
    """The base revenue the run's ``capex_y1_m`` was set against: that of the run that set or
    scaled it, looked up through the runs that kept it while their revenue moved."""
    while True:
        detail = json.loads(run["detail_json"] or "{}")
        source = cast(dict[str, Any], detail.get("source") or {})
        moved = {*(source.get("edited") or ()), *(source.get("refreshed") or ())}
        older = _made_from(store, source)
        if "capex_y1_m" in moved or older is None:
            return _base_revenue(detail["inputs"])
        run = older


def rebuild(
    store: KernelStore,
    ticker: str,
    changes: Mapping[str, str] | None = None,
    *,
    on: str,
    preview: bool = False,
    allow_jump: bool = False,
) -> dict[str, Any] | sqlite3.Row:
    """The full refresh after a print (legacy ``refresh_dcf``): the latest reported facts and
    price replace the run's data inputs, the WACC weights follow the new price, shares and
    debt, and the owner's assumptions stay (``sbc_check`` names a stock compensation rate or
    margin that no longer fits). First-year capex is in dollars, so it keeps its share of base
    revenue: it is scaled, with both figures in ``refreshed``, unless this call sets it.
    Consensus revenue is compared with the first two forecast years, never forced. A one-segment
    run also takes the new reported revenue, and a multi-segment run the reported revenue of each
    segment (``_segment_bases``); where those do not cover the run's segments it keeps its bases
    and says why. A rate with no annual figure is named with the run's value. A cash or debt side
    with no row on the newest balance sheet is kept, with its date. A value outside half to twice
    the run's is not saved without ``allow_jump``. Other engines: ``_rebuild_other``."""
    ticker = issuers.kernel_ticker(ticker)
    base = latest(store, ticker)
    if base is None:
        raise DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    detail = json.loads(base["detail_json"])
    if detail["engine"] == "legacy_value":
        raise DcfError(f"{ticker}: a carried-over legacy value has no model to rebuild")
    if detail["engine"] != "fcff":
        return _rebuild_other(
            store, ticker, base, changes or {}, on=on, preview=preview, allow_jump=allow_jump
        )
    fresh, meta = seed(store, ticker, on=on)
    cites = cast(dict[str, str], meta["source"]["from_facts"])
    old: Inputs = dict(detail["inputs"])
    held = {k for k in owned(detail.get("source") or {}) if k != "price"} - {*(changes or {})}
    keys = [k for k in _DATA if k in cites and k in old]
    notes = [str(meta["source"][k]) for k in ("balance_gap", "share_basis") if k in meta["source"]]
    notes += [
        f"kept {key} from {_input_date(store, base, key)}; no balance row at "
        f"{meta['source']['balance_as_of']} ({_SIDES[key]})"
        for key in meta["source"].get("balance_missing", ())
        if key not in (changes or {})
    ]
    if segments(old) == ["Total company"]:
        keys.append("seg:Total company:base")
    else:
        total, revenue_cite = (
            float(fresh["seg:Total company:base"]),
            cites["seg:Total company:base"],
        )
        bases, why = _segment_bases(
            store, ticker, old, str(meta["source"]["facts_period_end"]), total, revenue_cite
        )
        for s, (value, cite) in bases.items():
            fresh[f"seg:{s}:base"], cites[f"seg:{s}:base"] = value, cite
            keys.append(f"seg:{s}:base")
        if why:
            notes.append(
                f"segment revenue bases kept (sum {_base_revenue(old):,.0f}m; reported revenue "
                f"{total:,.0f}m {revenue_cite}): {why}; set each with --set "
                "seg:<name>:base=<millions>"
            )
    evidence = {k: (fresh[k], cites.get(k, "")) for k in keys if k not in (changes or {})}
    notes += _keep_owned(detail.get("source") or {}, evidence)[1]
    keys = [k for k in keys if k not in held]
    inputs = _apply("fcff", {**old, **{k: fresh[k] for k in keys}}, changes or {})
    refreshed = {k: cites.get(k, cites["seg:Total company:base"]) for k in keys}
    was, now = _capex_revenue(store, base), _base_revenue(inputs)
    moved = min(was, now) > 0 and not math.isclose(was, now, rel_tol=1e-6)
    if moved and "capex_y1_m" not in {*(changes or {}), *held}:
        inputs["capex_y1_m"] = float(old["capex_y1_m"]) * now / was
        refreshed["capex_y1_m"] = (
            f"scaled from {old['capex_y1_m']:,.0f}m to {inputs['capex_y1_m']:,.0f}m with base "
            f"revenue ({was:,.0f}m to {now:,.0f}m)"
        )
    fresh_gaps: dict[str, str] = _missing_facts(meta["source"], changes or {}).get(
        "missing_facts", {}
    )
    prior_gaps: dict[str, str] = _missing_facts(detail.get("source") or {}, changes or {}).get(
        "missing_facts", {}
    )
    gaps: dict[str, str] = {}
    for key, why in fresh_gaps.items():
        if key in keys:
            gaps[key] = why
        else:  # the run's own value, not the seed's
            held = float(inputs.get(key, 0.0))  # near_sbc_pct is optional: the engine reads 0
            value = f"{held:,.0f}m" if key == "capex_y1_m" else f"{held:.1%}"
            gaps[key] = f"{value} rests on no annual figure: {why.partition(': ')[2]}"
    cite_alias = {"terminal_op_margin": "near_op_margin", "terminal_sbc_pct": "near_sbc_pct"}
    for key in prior_gaps:
        if key in keys or key in gaps:
            continue
        held = float(inputs.get(key, 0.0))
        value = f"{held:,.0f}m" if key == "capex_y1_m" else f"{held:.1%}"
        cite = cites.get(key) or cites.get(cite_alias.get(key, ""))
        suffix = f" ({cite})" if cite else ""
        gaps[key] = (
            f"{value} is still the seed's assumed value; fact for "
            f"{meta['source']['facts_period_end']} is now on file{suffix}"
        )
    notes += [f"{key} {why}" for key, why in gaps.items()]
    if drift := _shared_drift(store, "fcff", inputs, on):
        notes.append(drift)
    held_basis = cast(
        dict[str, Any], meta["source"] if "total_debt_m" in keys else detail.get("source") or {}
    )
    result = run("fcff", inputs)
    year = int(str(meta["source"]["facts_period_end"])[:4])
    check = []
    consensus = market.current_consensus(store, ticker, "revenue", on)
    rep_ccy = issuers.currency(ticker)
    for j, row in enumerate(cast(list[dict[str, float]], result["outputs"]["rows"][:2])):
        for end, got in consensus.items():
            if end.startswith(str(year + j + 1)) and got["value"]:
                cons_ccy = str(got["currency"] or "USD")
                converted = market.to_currency(store, row["revenue"] * 1e6, rep_ccy, cons_ccy, on)
                if converted is not None:
                    check.append(
                        {
                            "year": j + 1,
                            "consensus": f"[s:{got['id']}]",
                            "currency": got["currency"],
                            "model_over_consensus": converted[0] / float(got["value"]) - 1,
                        }
                    )
    source = {
        "kind": "full_refresh",
        "from_run": f"[s:{base['id']}]",
        "refreshed": refreshed,
        "kept": sorted(k for k in old if k not in refreshed),
        "not_refreshed": notes,
        "consensus_check": check,
        **_kept_basis(held_basis),
        **_checks(store, ticker, "fcff", inputs, on),
        **({"missing_facts": gaps} if gaps else {}),
        "facts_period_end": meta["source"]["facts_period_end"],
        "edited": sorted(changes or {}),
        "inputs_as_of": inputs_as_of(base),
        **_jump(base, result),
        **_shared_from(detail, changes or {}),
        **_overrides(base, inputs, changes or {}, on=on),
    }
    cite = meta["price_cite"]
    if "price" in keys and "price" not in (changes or {}):
        source |= _priced(source, inputs["price"], cite, on, f"[s:{base['id']}]")
    _refuse_leases(ticker, source, changes or {})
    if preview:
        return {**result, "source": source}
    _refuse_jump(ticker, source, allow_jump)
    return save(
        store, ticker, "fcff", inputs, on=on, source=source, price_cite=cite, rules=max(RULES)
    )


# --- sheets ----------------------------------------------------------------------------------

SHIFTED = ("fcff", "meli_sotp", "platform_fcfe", "bank_excess_return")  # seeded bull and bear


def as_dict(row: sqlite3.Row) -> dict[str, Any]:
    """The run as it was saved, with that day's checks. ``shared`` has today's rate drift."""
    detail = json.loads(row["detail_json"])
    return {
        "cite": f"[s:{row['id']}]",
        "ticker": row["ticker"],
        "observed_on": row["observed_on"],
        "value_per_share": row["value"],
        **{k: detail[k] for k in ("engine", "scenarios", "weights", "levers", "source")},
    }
