"""A synthetic FCFF input set (no real issuer or owner assumptions) for DCF tests in CI.

Legacy parity runs on real runs from a private fixture outside the tree
(``$KERNEL_DCF_PARITY``, default ``.tmp/kernel-k7/dcf_parity.json``); the public tree never
holds the owner's model inputs.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

FCFF: dict[str, Any] = {
    "seg:Core:base": 10_000.0,
    "seg:Core:near": 0.12,
    "seg:Core:term": 0.04,
    "seg:New:base": 2_000.0,
    "seg:New:near": 0.30,
    "seg:New:term": 0.06,
    "near_op_margin": 0.20,
    "terminal_op_margin": 0.28,
    "tax_rate": 0.21,
    "da_ratio": 0.04,
    "capex_y1_m": 500.0,
    "terminal_capex_da": 1.0,
    "near_sbc_pct": 0.02,
    "terminal_sbc_pct": 0.01,
    "growth_fade_curvature": 2.0,
    "consensus_years": 3,
    "risk_free_rate": 0.04,
    "equity_risk_premium": 0.05,
    "beta": 1.1,
    "country_risk_premium": 0.0,
    "cost_of_debt": 0.05,
    "total_debt_m": 3_000.0,
    "cash_m": 2_000.0,
    "diluted_shares_m": 500.0,
    "price": 60.0,
    "fx_to_usd": 1.0,
    "terminal_method": "Exit multiple",
    "terminal_basis": "EV/EBITDA",
    "exit_multiple": 14.0,
    "terminal_growth_g": 0.03,
}


def _onon() -> dict[str, Any]:
    """A synthetic ``onon_economic_fcff`` input set (made-up numbers, no real issuer)."""
    out: dict[str, Any] = {
        "shares": 300.0,
        "cash": 1_000.0,
        "financial_debt": 100.0,
        "lease_liabilities": 500.0,
        "price": 40.0,
        "chf_per_usd": 0.9,
        "revenue_anchor_chf_m": 3_000.0,
        "wacc": 0.10,
        "valuation_date_ordinal": float(dt.date(2026, 6, 30).toordinal()),
        "forecast_start_year": 2027.0,
        "guidance_revenue_low_chf_m": 2_900.0,
        "guidance_revenue_high_chf_m": 3_100.0,
        "guidance_ebitda_margin_low": 0.18,
        "guidance_ebitda_margin_high": 0.20,
    }
    cases = {
        "bear": (0.08, 0.17, (0.02, 0.03, 0.02, 0.03, 0.05, 0.22, 12.0, 0.02)),
        "base": (0.14, 0.20, (0.02, 0.03, 0.02, 0.03, 0.05, 0.21, 18.0, 0.03)),
        "bull": (0.20, 0.23, (0.02, 0.03, 0.02, 0.03, 0.05, 0.20, 22.0, 0.035)),
    }
    keys = ("sbc", "rent", "nonlease_da", "capex", "incremental_nwc", "tax")
    keys += ("terminal_fcf_multiple", "terminal_g")
    for name, (growth, margin, scalars) in cases.items():
        for year in range(1, 6):
            out[f"{name}_growth_{year}"] = growth - 0.01 * (year - 1)
            out[f"{name}_ebitda_margin_{year}"] = margin + 0.005 * (year - 1)
        out |= {f"{name}_{k}": v for k, v in zip(keys, scalars, strict=True)}
    return out


ONON: dict[str, Any] = _onon()

# Made-up input sets for the other engines (shapes only; no real issuer).
MELI: dict[str, Any] = {
    "years": 10,
    "tax": 0.25,
    "derive_capm": 0,
    "wacc": 0.11,
    "credit_ke": 0.15,
    "risk_free_rate": 0.04,
    "equity_risk_premium": 0.06,
    "beta_op": 1.2,
    "beta_credit": 1.6,
    "comm_rev0": 15_000.0,
    "fpay_rev0": 8_000.0,
    "cb0": 6_000.0,
    "cap_ratio": 0.15,
    "comm_g_near": 0.25,
    "comm_g_term": 0.05,
    "fpay_g_near": 0.30,
    "fpay_g_term": 0.06,
    "comm_margin_near": 0.08,
    "comm_margin_term": 0.15,
    "fpay_margin_near": 0.10,
    "fpay_margin_term": 0.18,
    "capex_pct_near": 0.05,
    "capex_pct_term": 0.03,
    "da_pct": 0.03,
    "nwc_pct": 0.02,
    "cbg_near": 0.30,
    "cbg_term": 0.06,
    "nimal_near": 0.25,
    "nimal_term": 0.18,
    "credit_opex_ratio": 0.05,
    "op_exit_ebitda_mult": 15.0,
    "credit_g_term": 0.04,
    "credit_terminal_roe": 0.25,
    "g_term": 0.04,
    "net_cash": 2_000.0,
    "shares": 50.0,
    "price": 1_500.0,
}

PLATFORM: dict[str, Any] = {
    "years": 10,
    "derive_ke_capm": 0,
    "ke": 0.14,
    "risk_free_rate": 0.04,
    "beta": 1.5,
    "equity_risk_premium": 0.06,
    "cust0": 100.0,
    "custg_near": 0.20,
    "custg_term": 0.05,
    "arpac0": 10.0,
    "arpacg_near": 0.10,
    "arpacg_term": 0.03,
    "activity": 0.8,
    "gpm_near": 0.45,
    "gpm_term": 0.50,
    "opex_near": 0.25,
    "opex_term": 0.20,
    "tax": 0.30,
    "cb0": 20_000.0,
    "cbg_near": 0.25,
    "cbg_term": 0.06,
    "cap_ratio": 0.12,
    "eq0": 8_000.0,
    "g_term": 0.04,
    "terminal_roe": 0.25,
    "exit_pe": 15.0,
    "shares": 4_800.0,
    "price": 15.0,
}

HOLDCO: dict[str, Any] = {
    "carry_accrued_gross": 10.0,
    "carry_legacy_margin": 0.7,
    "carry_haircut": 0.2,
    "carry_future_net_annual": 1.0,
    "carry_future_mult": 8.0,
    "carry_tax": 0.2,
    "bam_fre": 2.5,
    "fre_mult": 25.0,
    "bn_own": 0.73,
    "bws_de": 1.5,
    "bws_mult": 10.0,
    "ic_listed": 20.0,
    "ic_private": 30.0,
    "ic_re_haircut": 0.3,
    "corp_recourse_debt": 15.0,
    "corp_preferred": 4.0,
    "corp_overhead_pv": 3.0,
    "shares_m": 1_600.0,
    "price": 50.0,
}

BANK: dict[str, Any] = {
    "years": 10,
    "risk_free_rate": 0.045,
    "beta": 1.0,
    "equity_risk_premium": 0.06,
    "country_risk_premium": 0.02,
    "book": 50_000.0,
    "earning_assets": 80_000.0,
    "equity": 12_000.0,
    "ea_mult": 1.6,
    "g_near": 0.25,
    "g_term": 0.07,
    "nim_near": 0.12,
    "nim_term": 0.09,
    "fee_near": 0.03,
    "fee_term": 0.03,
    "cor_near": 0.05,
    "cor_term": 0.04,
    "eff_near": 0.35,
    "eff_term": 0.30,
    "pay_near": 0.0,
    "pay_term": 0.3,
    "tax": 0.30,
    "g_terminal": 0.05,
    "exit_pe": 10.0,
    "shares": 4_800.0,
    "adr_ratio": 1.0,
    "fx_to_usd": 1.0,
    "price": 15.0,
}

FINTECH: dict[str, Any] = {
    "lending_cp": 1_500.0,
    "fs_cp": 600.0,
    "tech_cp": 300.0,
    "lending_mult": 7.0,
    "fs_mult": 14.0,
    "tech_mult": 14.0,
    "bear:lending_mult": 5.0,
    "bear:fs_mult": 9.0,
    "bear:tech_mult": 10.0,
    "bull:lending_mult": 9.0,
    "bull:fs_mult": 18.0,
    "bull:tech_mult": 18.0,
    "corp_cost": 900.0,
    "corp_growth": 0.03,
    "corp_years": 5,
    "corp_terminal_mult": 8.0,
    "derive_ke_capm": 0,
    "ke": 0.12,
    "risk_free_rate": 0.04,
    "beta": 1.8,
    "equity_risk_premium": 0.05,
    "net_corp_debt": 1_000.0,
    "shares_m": 1_100.0,
    "price": 10.0,
}
