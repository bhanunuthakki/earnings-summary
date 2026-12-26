"""Synthetic input sets (no real issuer or owner assumptions) for DCF tests in CI."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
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


def driver_inputs(body: Mapping[str, Any]) -> dict[str, Any]:
    """The flat input set of a driver model written short: a lever is one row for each case with
    the values of its anchor years (the form of ``evals/golden/dcf``)."""
    dates = {k: dt.date.fromisoformat(v).toordinal() for k, v in body["dates"].items()}
    out: dict[str, Any] = {**dates, **body.get("reported", {}), **body["inputs"]}
    for n, (case, scalars) in enumerate(body["cases"].items()):
        for key, value in scalars.items():
            out[f"weight:{case}" if key == "weight" else f"{case}:{key}"] = value
        for lever, rows in body["levers"].items():
            years = zip((1, 2, 5, 10), rows[n], strict=True)
            out |= {f"{case}:{lever}:y{y}": value for y, value in years}
    return out


# Part of year 1 is reported and the share is a depositary receipt of a foreign-currency filer.
ACV: dict[str, Any] = driver_inputs(
    {
        "dates": {
            "valuation_date": "2026-11-20",
            "balance_date": "2026-09-30",
            "fiscal_year_end": "2026-12-31",
        },
        "inputs": {
            "price": 30.0,
            "company_class": "growth",
            "overlay": 1,
            "adr_ratio": 2.0,
            "fx_to_usd": 0.4,
            "diluted_shares_m": 105.0,
            "basic_shares_m": 100.0,
            "first_year_diluted_m": 106.0,
            "cash_m": 500.0,
            "strategic_investments_m": 50.0,
            "total_debt_m": 400.0,
            "open:core_acv_m": 1_000.0,
            "open:overlay_acv_m": 20.0,
            "open:revenue_m": 950.0,
            "open:deferred_revenue_m": 300.0,
            "open:receivables_m": 150.0,
            "open:ppe_m": 200.0,
            "open:floating_debt_m": 100.0,
            "ytd:quarters": 3,
            "ytd:operating_cash_flow_m": 260.0,
            "ytd:capex_m": 40.0,
            "ytd:sbc_m": 90.0,
            "ytd:interest_income_m": 12.0,
            "ytd:interest_expense_m": 15.0,
            "risk_free_rate": 0.04,
            "beta": 1.2,
            "equity_risk_premium": 0.05,
            "cost_of_debt": 0.05,
            "long_run_tax_rate": 0.22,
            "tax_rate": 0.24,
            "tax_rate:1": 0.30,
            "non_gaap_tax_rate": 0.20,
            "deferred_tax_share": 0.1,
            "acquired_acv_pct:1": 0.02,
            "acquired_deferred_revenue_m:1": 5.0,
            "acv_to_revenue": 0.98,
            "services_pct": 0.05,
            "services_gross_margin": 0.1,
            "depreciation_rate": 0.25,
            "depreciation_in_costs_pct": 0.04,
            "amortization_m:1": 20.0,
            "one_off_pct:1": 0.01,
            "receivables_pct": 0.16,
            "commission_pct": 0.05,
            "other_operating_pct": 0.01,
            "cash_yield": 0.03,
            "fixed_interest_m": 15.0,
            "floating_debt_rate": 0.05,
            "floating_debt_repaid_m:3": 100.0,
            "buyback_share": 0.5,
        },
        "cases": {
            "bear": {"weight": 0.3, "exit_multiple": 8.0, "exit_fcf_multiple": 12.0},
            "base": {"weight": 0.4, "exit_multiple": 12.0, "exit_fcf_multiple": 18.0},
            "bull": {"weight": 0.3, "exit_multiple": 15.0, "exit_fcf_multiple": 22.0},
        },
        "levers": {
            "lost_customers": [[0.04] * 4, [0.03, 0.03, 0.02, 0.02], [0.02] * 4],
            "contraction": [[0.03, 0.05, 0.05, 0.05], [0.02] * 4, [0.01] * 4],
            "expansion": [[0.18, 0.15, 0.12, 0.11], [0.2, 0.18, 0.14, 0.1], [0.2, 0.2, 0.16, 0.12]],
            "overlay_penetration": [
                [0.1, 0.1, 0.2, 0.3],
                [0.1, 0.2, 0.4, 0.5],
                [0.1, 0.3, 0.5, 0.7],
            ],
            "overlay_uplift": [[0.2, 0.2, 0.15, 0.1], [0.25] * 4, [0.3] * 4],
            "overlay_usage": [[1.0] * 4, [1.0, 1.1, 1.3, 1.5], [1.0, 1.2, 1.5, 2.0]],
            "core_gross_margin": [[0.8, 0.79, 0.77, 0.75], [0.8] * 4, [0.8, 0.81, 0.82, 0.83]],
            "overlay_gross_margin": [[0.5] * 4, [0.5, 0.55, 0.6, 0.65], [0.5, 0.6, 0.65, 0.7]],
            "deferred_revenue": [[0.29, 0.28, 0.27, 0.26], [0.3] * 4, [0.3, 0.3, 0.31, 0.32]],
            "sales_marketing": [
                [0.3, 0.3, 0.29, 0.28],
                [0.3, 0.29, 0.27, 0.25],
                [0.3, 0.28, 0.25, 0.22],
            ],
            "research_development": [
                [0.16] * 4,
                [0.16, 0.15, 0.14, 0.13],
                [0.16, 0.15, 0.13, 0.12],
            ],
            "general_admin": [[0.06] * 4, [0.06, 0.06, 0.05, 0.05], [0.06, 0.05, 0.05, 0.04]],
            "sbc": [[0.12, 0.11, 0.1, 0.1], [0.12, 0.11, 0.1, 0.08], [0.12, 0.1, 0.08, 0.07]],
            "capex": [[0.06] * 4, [0.05] * 4, [0.05, 0.05, 0.04, 0.04]],
        },
    }
)
# The same company at the start of a year with no overlay product, no debt and nothing else that is
# optional, now mature.
ACV_CORE: dict[str, Any] = {
    k: v
    for k, v in ACV.items()
    if ":overlay_" not in k
    and k.partition(":")[0] not in ("ytd", "floating_debt_repaid_m", "adr_ratio", "fx_to_usd")
    and k not in ("open:floating_debt_m", "fixed_interest_m", "cost_of_debt", "basic_shares_m")
} | {
    "overlay": 0,
    "company_class": "mature",
    "total_debt_m": 0.0,
    "balance_date": dt.date(2025, 12, 31).toordinal(),
    "valuation_date": dt.date(2026, 1, 30).toordinal(),
}
