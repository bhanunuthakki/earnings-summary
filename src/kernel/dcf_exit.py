"""``dcf_exit``: exact-date paid-out Exit IRR and exit multiples at Year 5 and Year 10.

Owner decision (Option B, ``paid_out``):
- Constant diluted share count (SBC is already expensed in ``owner_ufcf``).
- Post-balance-date unlevered FCF plus after-tax interest on opening cash and opening debt is
  distributed each year (no interest earned on distributed cash, no buyback-price dependence).
- Exit equity uses opening net cash (``cash_m + strategic_investments_m - total_debt_m``) plus
  ``exit_multiple * EBITDA`` at horizon ``N``.
- Year-5 and Year-10 exit multiples are LLM- or owner-picked inputs grounded in market comps,
  current multiples, and expected business prospects at each horizon.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from kernel.dcf_archetypes import DAYS, yearly
from kernel.dcf_terminal import RONIC, gordon_value, implied_growth

HORIZONS: tuple[tuple[int, str], ...] = ((5, "exit_multiple_y5"), (10, "exit_multiple"))

# Dense grid across [-0.99, 10.0] to isolate unique roots even when intermediate cash flows dip negative.
_XIRR_GRID: tuple[float, ...] = tuple(
    sorted(
        {
            *(-0.99 + 0.99 * i / 100 for i in range(100)),
            *(0.0 + 1.0 * i / 100 for i in range(100)),
            *(1.0 + 9.0 * i / 100 for i in range(101)),
        }
    )
)


def entry_purchase(f: Mapping[str, Any], share_key: str, *, traded: bool = True) -> float | None:
    """Initial cash outflow in reporting currency, from the run's quoted entry price."""
    price, shares = f.get("price"), f.get(share_key)
    if not isinstance(price, (int, float)) or isinstance(price, bool):
        return None
    if not isinstance(shares, (int, float)) or isinstance(shares, bool):
        return None
    raw_adr, raw_fx = f.get("adr_ratio"), f.get("fx_to_usd")
    adr = float(raw_adr) if traded and raw_adr is not None else 1.0
    fx = float(raw_fx) if traded and raw_fx is not None else 1.0
    price, shares = float(price), float(shares)
    if min(price, shares, adr, fx) <= 0.0:
        return None
    return -price / (adr * fx) * shares


def _revenue_growth(rows: Sequence[Mapping[str, Any]], horizon: int) -> float | None:
    prior, last = (r.get("revenue") for r in rows[horizon - 2 : horizon])
    if isinstance(prior, (int, float)) and prior > 0 and isinstance(last, (int, float)):
        return float(last) / prior - 1.0
    return None


def xirr(flows: Sequence[tuple[float, float]]) -> float | None:
    """Annualized rate of return for ``(years_from_valuation_date, amount)`` cash flows.

    Requires a negative initial outflow and a unique real root in ``[-0.99, 10.0]``.
    Handles heavy-investment growth streams (with temporary negative intermediate cash flows)
    when NPV crosses zero exactly once, while returning ``None`` when no root exists or
    multiple roots exist in the interval.
    """
    ordered = [(t, a) for t, a in sorted(flows, key=lambda item: item[0]) if a != 0.0]
    if not ordered or ordered[0][1] >= 0.0:
        return None
    scale = max(abs(a) for _, a in ordered)

    def npv(rate: float) -> float:
        return sum(a / (1.0 + rate) ** t for t, a in ordered)

    vals = [npv(r) for r in _XIRR_GRID]
    eps = 1e-12 * scale
    brackets: list[tuple[float, float]] = []
    for idx in range(len(_XIRR_GRID) - 1):
        r0, r1 = _XIRR_GRID[idx], _XIRR_GRID[idx + 1]
        v0, v1 = vals[idx], vals[idx + 1]
        if abs(v0) <= eps:
            if not brackets or brackets[-1][1] < r0:
                brackets.append((r0, r0))
            continue
        if (v0 > 0.0 and v1 < 0.0) or (v0 < 0.0 and v1 > 0.0):
            brackets.append((r0, r1))
    if abs(vals[-1]) <= eps and (not brackets or brackets[-1][1] < _XIRR_GRID[-1]):
        brackets.append((_XIRR_GRID[-1], _XIRR_GRID[-1]))
    if len(brackets) != 1:
        return None

    low, high = brackets[0]
    if low == high:
        return low
    v_low = npv(low)
    for _ in range(100):
        mid = (low + high) / 2.0
        v_mid = npv(mid)
        if abs(v_mid) <= eps:
            return mid
        if (v_low > 0.0 and v_mid > 0.0) or (v_low < 0.0 and v_mid < 0.0):
            low, v_low = mid, v_mid
        else:
            high = mid
    return (low + high) / 2.0


def paid_out(
    f: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    case: str,
    wacc: float,
    *,
    ronic: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute Option B (``paid_out``) Exit IRR and exit multiples for each configured horizon."""
    from kernel import dcf_drivers  # local import: dcf_drivers imports dcf_exit at top level

    purchase = entry_purchase(f, "diluted_shares_m")
    if purchase is None:
        return {}
    cash = float(f["cash_m"])
    debt = float(f["total_debt_m"])
    cost_of_debt = float(f.get("cost_of_debt", 0.0))
    tax_keep = 1.0 - float(f["long_run_tax_rate"])
    ronic_val = (
        float(ronic)
        if ronic is not None
        else float(f.get(f"{case}:ronic", f.get("base:ronic", f.get("ronic", RONIC))))
    )
    ke = float(dcf_drivers.cost_of_equity(f))
    times = [float(t) for t in dcf_drivers._discount_years(f)]  # pyright: ignore[reportPrivateUsage]
    left_days = float(f["fiscal_year_end"]) - float(f["valuation_date"])
    first_share = (float(f["fiscal_year_end"]) - float(f["balance_date"])) / DAYS
    reported_ufcf = float(dcf_drivers._reported(f)[0])  # pyright: ignore[reportPrivateUsage]

    def net_interest(year: int) -> float:
        return cash * float(yearly(f, "cash_yield", year)) - debt * cost_of_debt

    payouts: list[float] = []
    for k, row in enumerate(rows):
        y = k + 1
        ufcf = float(row["owner_ufcf"]) - (reported_ufcf if y == 1 else 0.0)
        s = first_share if y == 1 else 1.0
        interest = s * net_interest(y) * tax_keep
        payouts.append(ufcf + interest)

    out: dict[str, dict[str, Any]] = {}
    for horizon, key in HORIZONS:
        raw_mult = f.get(f"{case}:{key}")
        if raw_mult is None or horizon > len(rows):
            continue
        multiple = float(raw_mult)
        row = rows[horizon - 1]
        ebitda = float(row["ebitda"])
        revenue = float(row["revenue"])
        ufcf_n = float(row["owner_ufcf"])
        nopat_n = float(row["profit"]) * tax_keep
        holding_years = left_days / DAYS + (horizon - 1)
        ev = multiple * ebitda
        exit_equity = float(dcf_drivers._equity(f, ev))  # pyright: ignore[reportPrivateUsage]
        earnings = (float(row.get("ebit", row["profit"])) + net_interest(horizon)) * (
            1.0 - float(row.get("tax_rate", f["long_run_tax_rate"]))
        )
        ev_sales = ev / revenue if revenue > 0.0 else None
        ev_ufcf = ev / ufcf_n if ufcf_n > 0.0 else None
        imp_g = implied_growth(ev, nopat_n, wacc, ronic_val)
        flows: list[tuple[float, float]] = [
            (0.0, purchase),
            *((times[k], payouts[k]) for k in range(horizon)),
            (holding_years, exit_equity),
        ]
        irr: float | None
        reason: str | None
        if ebitda <= 0.0:
            irr, reason = None, "non_positive_ebitda"
        elif exit_equity <= 0.0:
            irr, reason = None, "non_positive_exit_equity"
        else:
            irr = xirr(flows)
            reason = None if irr is not None else "non_unique_or_unbounded_irr"
        moic = (
            (sum(payouts[:horizon]) + exit_equity) / abs(purchase)
            if ebitda > 0.0 and exit_equity > 0.0 and purchase < 0.0
            else None
        )
        out[str(horizon)] = {
            "horizon": horizon,
            "holding_years": holding_years,
            "cash_basis": "paid_out",
            "shares_basis": "constant",
            "basis_label": "EBITDA",
            "exit_multiple": multiple,
            "exit_ev_m": ev,
            "exit_equity_m": exit_equity,
            "exit_ev_sales": ev_sales,
            "exit_ev_ufcf": ev_ufcf,
            "implied_g": imp_g,
            "revenue_growth": _revenue_growth(rows, horizon),
            "implied_exit_pe": exit_equity / earnings if earnings > 0 and exit_equity > 0 else None,
            "implied_exit_pe_basis": "paid_out_gaap_post_sbc",
            "irr": irr,
            "irr_reason": reason,
            "hurdle_basis": "cost_of_equity",
            "hurdle_rate": ke,
            "moic": moic,
            "flows": [[round(t, 6), round(a, 6)] for t, a in flows],
        }
    return out


def paid_out_fcfe(
    f: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    cost_of_equity: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute Option B (``paid_out``) Year-5 and Year-10 Exit IRR for ``platform_fcfe``.

    Uses integer-year payout timing (``1..n``), matching ``dcf.platform_fcfe``'s discounting."""
    purchase = entry_purchase(f, "shares", traded=False)
    if purchase is None:
        return {}
    if cost_of_equity is not None:
        ke: float | None = float(cost_of_equity)
    elif f.get("derive_ke_capm") and all(
        isinstance(f.get(k), (int, float)) and not isinstance(f.get(k), bool)
        for k in ("risk_free_rate", "beta", "equity_risk_premium")
    ):
        ke = (
            float(f["risk_free_rate"])
            + float(f["beta"]) * float(f["equity_risk_premium"])
            + float(f.get("country_risk_premium") or 0.0)
        )
    elif isinstance(f.get("ke"), (int, float)) and not isinstance(f.get("ke"), bool):
        ke = float(f["ke"])
    else:
        ke = None
    payouts = [float(r.get("fcfe") or 0.0) for r in rows]
    raw_base_pe = f.get("exit_pe")
    base_pe = (
        float(raw_base_pe)
        if isinstance(raw_base_pe, (int, float))
        and not isinstance(raw_base_pe, bool)
        and float(raw_base_pe) > 0.0
        else None
    )

    out: dict[str, dict[str, Any]] = {}
    for horizon, key in ((5, "exit_pe_y5"), (10, "exit_pe")):
        if horizon > len(rows):
            continue
        raw_mult = f.get(key)
        if (
            isinstance(raw_mult, (int, float))
            and not isinstance(raw_mult, bool)
            and float(raw_mult) > 0.0
        ):
            multiple = float(raw_mult)
        elif base_pe is not None:
            multiple = base_pe
        else:
            continue
        row = rows[horizon - 1]
        ni = float(row.get("net_income") or 0.0)
        exit_equity = multiple * ni
        holding_years = float(horizon)
        flows: list[tuple[float, float]] = [
            (0.0, purchase),
            *((float(k + 1), payouts[k]) for k in range(horizon)),
            (holding_years, exit_equity),
        ]
        irr: float | None
        reason: str | None
        if ni <= 0.0:
            irr, reason = None, "non_positive_net_income"
        elif exit_equity <= 0.0:
            irr, reason = None, "non_positive_exit_equity"
        else:
            irr = xirr(flows)
            reason = None if irr is not None else "non_unique_or_unbounded_irr"
        moic = (
            (sum(payouts[:horizon]) + exit_equity) / abs(purchase)
            if ni > 0.0 and exit_equity > 0.0
            else None
        )
        out[str(horizon)] = {
            "horizon": horizon,
            "holding_years": holding_years,
            "cash_basis": "paid_out",
            "shares_basis": "constant",
            "basis_label": "P/E",
            "exit_multiple": multiple,
            "exit_equity_m": exit_equity,
            "implied_exit_pe": multiple if ni > 0 else None,
            "irr": irr,
            "irr_reason": reason,
            "hurdle_basis": "cost_of_equity",
            "hurdle_rate": ke,
            "moic": moic,
            "flows": [[round(t, 6), round(a, 6)] for t, a in flows],
        }
    return out


def paid_out_fcff(
    f: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    wacc: float,
    *,
    cost_of_equity: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute Option B (``paid_out``) Year-5 and Year-10 Exit IRR for ``fcff``."""
    purchase = entry_purchase(f, "diluted_shares_m")
    if purchase is None or not rows:
        return {}
    if cost_of_equity is not None:
        ke: float | None = float(cost_of_equity)
    elif all(
        isinstance(f.get(k), (int, float)) and not isinstance(f.get(k), bool)
        for k in ("risk_free_rate", "beta", "equity_risk_premium")
    ):
        ke = (
            float(f["risk_free_rate"])
            + float(f["beta"]) * float(f["equity_risk_premium"])
            + float(f.get("country_risk_premium") or 0.0)
        )
    else:
        ke = None
    cash = float(f.get("cash_m") or 0.0)
    debt = float(f.get("total_debt_m") or 0.0)
    tax = float(f.get("tax_rate") or 0.0)
    tax_keep = 1.0 - tax
    cash_yield = float(f.get("cash_yield") or 0.0)
    cost_of_debt = float(f.get("cost_of_debt") or 0.0)
    interest = (cash * cash_yield - debt * cost_of_debt) * tax_keep
    dated = isinstance(f.get("valuation_date"), (int, float)) and isinstance(
        f.get("fiscal_year_end"), (int, float)
    )
    n = len(rows)
    if dated:
        left = max((float(f["fiscal_year_end"]) - float(f["valuation_date"])) / DAYS, 0.0)
        times = [left + k for k in range(n)]
        first_share = min(1.0, left)
    else:
        times = [float(k + 1) for k in range(n)]
        first_share = 1.0
    ytd_fcf = float(f.get("ytd:fcf_m") or 0.0) if dated else 0.0
    payouts: list[float] = []
    for k, row in enumerate(rows):
        fcf_k = float(row.get("fcf") or 0.0) - (ytd_fcf if k == 0 else 0.0)
        s = first_share if k == 0 else 1.0
        payouts.append(fcf_k + s * interest)

    method = str(f.get("terminal_method") or "Exit Multiple")
    basis = str(f.get("terminal_basis") or "EBITDA").removeprefix("EV/")
    if basis == "Sales":
        basis = "Revenue"
    g = float(f.get("terminal_growth_g") or 0.0)
    is_gaap = f.get("margin_basis") == "gaap"
    near_sbc = 0.0 if is_gaap else float(f.get("near_sbc_pct") or 0.0)
    term_sbc = 0.0 if is_gaap else float(f.get("terminal_sbc_pct") or 0.0)

    out: dict[str, dict[str, Any]] = {}
    for horizon, key in HORIZONS:
        if horizon > n:
            continue
        row = rows[horizon - 1]
        holding_years = times[horizon - 1]
        if holding_years <= 0.0:
            continue
        sbc_rate = near_sbc + (term_sbc - near_sbc) * (horizon - 1) / (n - 1)
        rev = float(row.get("revenue") or 0.0)
        ebit_post = float(row.get("ebit") or 0.0) - sbc_rate * rev
        nopat = ebit_post * tax_keep
        earnings = nopat + interest
        fcf = float(row.get("fcf") or 0.0)
        multiple: float | None = None
        if method == "Perpetuity":
            if wacc <= g:
                continue
            raw_ronic = f.get("ronic")
            if (
                isinstance(raw_ronic, (int, float))
                and not isinstance(raw_ronic, bool)
                and float(raw_ronic) > 0.0
            ):
                kvd_ev = gordon_value(nopat, g, wacc, float(raw_ronic), mid_year=False)
                if kvd_ev is None:
                    continue
                ev = kvd_ev
            else:
                ev = fcf * (1.0 + g) / (wacc - g)
            basis_label = "Perpetuity"
        else:
            raw_mult = f.get(key)
            if not isinstance(raw_mult, (int, float)) or isinstance(raw_mult, bool):
                raw_mult = f.get("exit_multiple")
            if not isinstance(raw_mult, (int, float)) or isinstance(raw_mult, bool):
                continue
            multiple = float(raw_mult)
            if multiple <= 0.0:
                continue
            da = float(row.get("da") or 0.0)
            metrics = {
                "EBITDA": ebit_post + da,
                "Revenue": rev,
                "EBIT": ebit_post,
                "FCF": fcf,
            }
            ev = multiple * metrics.get(basis, ebit_post + da)
            basis_label = basis
        exit_equity = ev + cash - debt
        flows: list[tuple[float, float]] = [
            (0.0, purchase),
            *((times[k], payouts[k]) for k in range(horizon)),
            (holding_years, exit_equity),
        ]
        irr: float | None
        reason: str | None
        if ev <= 0.0:
            irr, reason = None, "non_positive_exit_ev"
        elif exit_equity <= 0.0:
            irr, reason = None, "non_positive_exit_equity"
        else:
            irr = xirr(flows)
            reason = None if irr is not None else "non_unique_or_unbounded_irr"
        moic = (
            (sum(payouts[:horizon]) + exit_equity) / abs(purchase)
            if ev > 0.0 and exit_equity > 0.0
            else None
        )
        out[str(horizon)] = {
            "horizon": horizon,
            "holding_years": holding_years,
            "cash_basis": "paid_out",
            "shares_basis": "constant",
            "basis_label": basis_label,
            "exit_multiple": multiple,
            "exit_ev_m": ev,
            "exit_equity_m": exit_equity,
            "implied_g": g
            if method == "Perpetuity"
            else implied_growth(ev, nopat, wacc, float(f.get("ronic", RONIC)), mid_year=False),
            "revenue_growth": _revenue_growth(rows, horizon),
            "implied_exit_pe": exit_equity / earnings if earnings > 0 and exit_equity > 0 else None,
            "implied_exit_pe_basis": "paid_out_gaap_post_sbc",
            "irr": irr,
            "irr_reason": reason,
            "hurdle_basis": "cost_of_equity",
            "hurdle_rate": ke,
            "moic": moic,
            "flows": [[round(t, 6), round(a, 6)] for t, a in flows],
        }
    return out
