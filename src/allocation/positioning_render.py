"""Markdown, dense dark-Work-OS HTML fragment, and standalone renderers for
:class:`allocation.positioning_report.PortfolioPositioningReport`.

Implements the 4-Act Investment Committee Memo + Visual Bars layout:
- Sticky Right IC Rail (Immediate PM Triage Queue with rule ? definition & Act links,
  IC Review Navigation, Data Completeness Receipts)
- Act I: Macro Fragility, Forward Hybrid Stress vs. Stabilizers (with STRUCTURAL /
  EMPIRICAL OLS definitions), Single-Chart Interactive Historical Crisis Reality Check
  (Book vs SPY + Crisis Drawdown Breakdown by Holding), and Regime Gatekeepers
- Act II: Capital Weight vs. Euler Risk Concentration, Style Factor Betas,
  Dual Active/ETF Geo, Observed Look-Through Overlap & Down-Day Correlation
- Act III: Unified All-Holdings Valuation, Multiples (P/E, PEG, EV/FCF, P/S),
  DCF/ERP & Thesis Triage Table + Equity Duration Strip
- Act IV: Graceful Normalized Tax Funding Summary Bar (per-holding table collapsed
  by default; never assumes $0 tax on missing basis) & Bench Competition

Uses canonical dark Work OS tokens (``ui.tokens``, ``ui.controls``, and
``ui.app_styles.positioning_report_css``). Never prints raw USD
account balances, NAV totals, or brokerage account names in the HTML UI.
"""

from __future__ import annotations

import itertools
import json
import math
from collections.abc import Sequence
from html import escape

from allocation.crisis_lab import (
    CrisisReplayResult,
    DownDayCorrelationRead,
    FailureClusterRow,
)
from allocation.index_valuation import HoldingMultipleRow
from allocation.positioning_report import (
    HoldingTriageRow,
    PortfolioPositioningReport,
    StressScenarioSummaryRow,
    TaxFrictionRow,
)
from ui.app_styles import positioning_report_css
from ui.controls import controls_css, prov_drawer
from ui.tokens import FAVICON_LINK, THEME_SYNC_SCRIPT, palette_css

__all__ = [
    "render_positioning_fragment_html",
    "render_positioning_markdown",
    "render_positioning_standalone_html",
]

_TAX_STATUS_DISPLAY: dict[str, tuple[str, str]] = {
    "tier0_cash": ("T0 Cash", "k-pill k-pill-ok"),
    "sheltered_only": ("T1 Sheltered", "k-pill k-pill-accent"),
    "tax_loss": ("T2 Loss", "k-pill k-pill-ok"),
    "exact_fifo": ("T3 Exact FIFO", "k-pill k-pill-warn"),
    "approx_basis_band": ("T4 Approx Band", "k-pill k-pill-warn"),
    "tax_unverified": ("TAX UNVERIFIED", "k-pill k-pill-bad"),
}

_TRIAGE_ACT_MAP: dict[str, tuple[str, str]] = {
    "Thesis Breach": ("#prp-act-3", "Act III"),
    "Macro Blind Spot": ("#prp-act-1", "Act I"),
    "Expectation / Thesis": ("#prp-act-3", "Act III"),
    "Concentration": ("#prp-act-2", "Act II"),
    "ETF Overlap": ("#prp-act-2", "Act II"),
    "Tax Verification": ("#prp-act-4", "Act IV"),
    "Posture": ("#prp-act-1", "Act I"),
}

_METRIC_DEFS: dict[str, tuple[str, str]] = {
    "active_risk_share": (
        "Active Risk Share",
        "Percentage of total portfolio variance (Ledoit-Wolf Euler risk contribution) coming from active stock picks vs. passive ETFs, compared against their capital weight. A ratio > 1.0x means active names punch above their capital weight in total book volatility.",
    ),
    "tail_macro_backdrop": (
        "Tail & Macro Backdrop",
        "1-year 5th-percentile portfolio return simulated under a fat-tailed Student-t (df=4) distribution (capturing crash clustering vs. a Normal bell curve), paired with the US 10Y Treasury yield discount-rate anchor.",
    ),
    "worst_stress_blind_spot": (
        "Worst Stress Blind Spot",
        "Largest forward stress drawdown where cash and positive-offsetting positions cushion less than 1.0% of NAV. Signals an unhedged structural vulnerability if that regime hits.",
    ),
    "zero_tax_dry_powder": (
        "$0-Tax Dry Powder",
        "Normalized percentage of the book immediately raisable at $0 estimated tax drag (cash + sheltered account slices + unrealized tax-loss lots). Positions missing cost basis/lots are quarantined as TAX UNVERIFIED and never counted here.",
    ),
    "triage_queue": (
        "Immediate PM Triage Queue",
        "Deterministic priority inbox synthesized from Acts I-IV in strict order: (1) Active Thesis BREACH, (2) Unhedged Stress Blind Spots (<= -8% hit, < 1% offset), (3) Thesis WARN or stretched valuation, (4) Look-through weight >= 12% cap, (5) Passive ETF overlap >= 15%, (6) Unverified tax cost basis.",
    ),
    "hybrid_stress": (
        "Forward Hybrid Stress vs. Stabilizers",
        "Unifies rule-based Structural shocks with statistical Empirical OLS macro shocks and compares book drawdown (red) against cash & positive-offset cushions (green). Flags a BLIND SPOT when drawdown <= -8% and offset < 1%.",
    ),
    "stress_structural": (
        "STRUCTURAL Shock",
        "Deterministic rule-based stress test built from balance-sheet, valuation, and duration mechanics (e.g., every active holding hitting its DCF Bear floor, >25x P/E names de-rating -5x, or the largest economic cluster dropping -30%) - does not rely on trailing return correlations.",
    ),
    "stress_empirical_ols": (
        "EMPIRICAL OLS Shock",
        "Statistical macro-beta scenario estimated by regressing each holding's trailing daily returns against US 10Y yields, HY credit spreads, and FX moves, then applying historical regime shock sizes (e.g., 2023 bear steepener, credit stress, surprise hike).",
    ),
    "crisis_replay": (
        "Historical Crisis Reality Check",
        "Cumulative return path of your CURRENT portfolio weights back-cast over 4 historical bear regimes (2022 Rate Bear, Q1 2020 COVID, Q4 2018 QT, Aug 2024 Carry Unwind). Reports exact covered weight and excludes tickers not yet listed.",
    ),
    "pain_waterfall": (
        "Crisis Drawdown Breakdown by Holding",
        "Shows how much of the selected historical bear-market drop came from each current holding (Current Weight x Holding Window Return = NAV Drag). Example: a 25% holding down -35% creates -8.8% portfolio NAV drag.",
    ),
    "macro_rates": (
        "10Y Treasury & 10Y TIPS Real Yield",
        "The discount-rate anchor for long-duration equities. Rising real TIPS yields directly compress multiples on your >25x P/E growth sleeve and raise the hurdle rate vs. risk-free T-bills.",
    ),
    "macro_credit": (
        "HY OAS & 2s10s Yield Curve",
        "High-Yield credit spread (HY OAS) measures corporate funding stress; 2s10s slope measures recession/policy inversion. Widening HY OAS typically precedes broad equity and EM/credit drawdowns.",
    ),
    "macro_vix_trend": (
        "VIX Term Structure & SPY vs. 200d",
        "Contango (VIX < VIX3M) signals calm near-term pricing; Inversion (VIX > VIX3M) signals acute crash hedging. SPY vs. 200-day moving average tracks broad market trend regime.",
    ),
    "macro_fat_tail": (
        "Fat-Tail 1Y Crash Risk (Student-t df=4)",
        "Monte Carlo 1-year 5th-percentile and 1st-percentile portfolio outcomes using a heavy-tailed Student-t (df=4) distribution instead of Gaussian returns, capturing real-world equity crash clustering.",
    ),
    "risk_concentration": (
        "Capital Weight vs. Euler Risk Share",
        "Every holding is mapped to one primary shared economic engine so weights reconcile to 100%, paired with Ledoit-Wolf Euler variance risk share (or Bear NAV impact fallback when covariance is unavailable).",
    ),
    "factors_geo": (
        "Style Betas, Dual Revenue Geo & Observed ETF Overlap",
        "Separates disclosed active company revenue geography (hatched unattributed slice preserved) from dated ETF basket country weights. ETF look-through overlap reports observed matched weight only and never rescales partial N-PORT snapshots.",
    ),
    "down_day_corr": (
        "Down-Day Correlation (Worst 10% SPY)",
        "Pairwise return correlation computed strictly across the worst 10% daily SPY sessions over the trailing 2-year aligned window.",
    ),
    "unified_holdings": (
        "All-Holdings Valuation, Multiples & Thesis Table",
        "Combines every portfolio holding (active equities, passive ETFs, and cash) in one exception-first table with Fwd P/E, PEG, EV/FCF, P/S, DCF upside / priced-in expectations (active) or dated EY & Real ERP (ETFs - never corporate DCF for ETFs), catalysts, and Brief/DCF links.",
    ),
    "equity_duration": (
        "Equity Duration Buckets",
        "Portfolio weight bucketed by Forward P/E tier (>25x high duration vs. <15x value vs. 0-duration cash) to show sensitivity to real-rate shocks.",
    ),
    "tax_readiness": (
        "Graceful Normalized Tax Funding Order",
        "Ranks capital-raising order in normalized % of book, $/1k raised, and breakeven hurdle bps. Missing cost basis or FIFO lots are quarantined as TAX UNVERIFIED and never defaulted to $0 tax.",
    ),
}

_TIP_SEQ = itertools.count(1)


def _fmt_pct(val: float | None, *, signed: bool = False, digits: int = 1) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:+.{digits}f}%" if signed else f"{val:.{digits}f}%"


def _fmt_num(val: float | None, *, signed: bool = False, digits: int = 2) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:+.{digits}f}" if signed else f"{val:.{digits}f}"


def _fmt_x(val: float | None, *, digits: int = 1) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:.{digits}f}x"


def _fmt_usd(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"${val:,.0f}"


def _status_tone(status: str) -> str:
    return {
        "ok": "ok",
        "calm": "ok",
        "uptrend": "ok",
        "benefits": "ok",
        "resilient": "ok",
        "risk_on": "ok",
        "contango": "ok",
        "full": "ok",
        "OK": "ok",
        "partial": "warn",
        "widening": "warn",
        "mixed": "warn",
        "pullback_in_uptrend": "warn",
        "uptrend_at_risk": "warn",
        "defensive": "warn",
        "stale": "warn",
        "WARN": "warn",
        "vulnerable": "bad",
        "highly_vulnerable": "bad",
        "funding_stress": "bad",
        "inverted": "bad",
        "downtrend": "bad",
        "BREACH": "bad",
        "unavailable": "warn",
    }.get(status, "")


def _pill_class(status: str) -> str:
    tone = _status_tone(status)
    return f"k-pill k-pill-{tone}" if tone else "k-pill"


def _num_tone(val: float | None) -> str:
    if val is None or not math.isfinite(val) or val == 0.0:
        return ""
    return " k-num-pos" if val > 0.0 else " k-num-neg"


def _tip(key: str, *, label: str | None = None) -> str:
    """Emit an accessible hover+click '?' toggletip button + hint popover pair."""
    default_title, desc = _METRIC_DEFS[key]
    title = label or default_title
    dom_id = f"prp-tip-{escape(key)}-{next(_TIP_SEQ)}"
    return (
        f'<button type="button" class="prp-tip-btn" data-prp-tip-for="{dom_id}" '
        f'interestfor="{dom_id}" popovertarget="{dom_id}" popovertargetaction="toggle" '
        f'title="{escape(title)}: {escape(desc)}" '
        f'aria-label="Definition: {escape(title)}" aria-expanded="false">?</button>'
        f'<div id="{dom_id}" class="prp-tip-pop" popover="hint" role="tooltip">'
        f"<strong>{escape(title)}:</strong> {escape(desc)}</div>"
    )


# ---------------------------------------------------------------------------
# SVG & Visual Bar Builders
# ---------------------------------------------------------------------------


def _svg_crisis_curve(crisis: CrisisReplayResult) -> str:
    w, h = 680, 236
    pl, pr, pt, pb = 46, 16, 20, 26
    if not crisis.available or len(crisis.dates) < 2:
        return (
            f'<svg class="prp-svg" data-prp-crisis-svg viewBox="0 0 {w} {h}" role="img" '
            'aria-label="Crisis replay unavailable">'
            f'<text x="{w / 2:.0f}" y="{h / 2:.0f}" text-anchor="middle" font-size="11" '
            f'fill="var(--muted)">{escape(crisis.reason or "10y ETF/stock history required — run fetch_factor_proxies.py --period 10y")}</text>'
            "</svg>"
        )

    all_vals = [*crisis.book_path, *crisis.spy_path, 0.0]
    y_min = math.floor(min(all_vals) / 5.0) * 5.0 - 3.0
    y_max = max(3.0, math.ceil(max(all_vals) / 5.0) * 5.0)
    span_y = max(5.0, y_max - y_min)
    n = max(2, len(crisis.dates))

    def sx(i: int) -> float:
        return pl + (i / (n - 1)) * (w - pl - pr)

    def sy(v: float) -> float:
        return pt + (1.0 - (v - y_min) / span_y) * (h - pt - pb)

    elems: list[str] = []
    step = 10 if span_y <= 60.0 else 15
    y_tick = int(math.floor(y_min / step) * step)
    while y_tick <= int(y_max):
        if y_tick >= y_min:
            yy = sy(float(y_tick))
            elems.append(
                f'<line x1="{pl}" y1="{yy:.1f}" x2="{w - pr}" y2="{yy:.1f}" '
                'stroke="var(--hairline)" stroke-dasharray="2 3" />'
                f'<text x="{pl - 6}" y="{yy + 3.5:.1f}" text-anchor="end" font-size="10" '
                f'fill="var(--muted)" font-family="var(--mono)">{y_tick}%</text>'
            )
        y_tick += step

    y0 = sy(0.0)
    elems.append(
        f'<line x1="{pl}" y1="{y0:.1f}" x2="{w - pr}" y2="{y0:.1f}" stroke="var(--border-2)" />'
    )
    spy_d = " ".join(
        f"{'M' if i == 0 else 'L'}{sx(i):.1f},{sy(v):.1f}" for i, v in enumerate(crisis.spy_path)
    )
    book_d = " ".join(
        f"{'M' if i == 0 else 'L'}{sx(i):.1f},{sy(v):.1f}" for i, v in enumerate(crisis.book_path)
    )
    elems.append(
        f'<path d="{spy_d}" fill="none" stroke="var(--warn)" stroke-width="1.6" stroke-dasharray="4 3" opacity="0.9" />'
    )
    elems.append(f'<path d="{book_d}" fill="none" stroke="var(--accent)" stroke-width="2.2" />')
    elems.append(
        f'<text x="{pl + 6}" y="{pt + 11}" fill="var(--accent)" font-size="10.5" font-weight="600">'
        f"Current Book ({_fmt_pct(crisis.book_dd_pct)})</text>"
        f'<text x="{pl + 178}" y="{pt + 11}" fill="var(--warn)" font-size="10.5">'
        f"SPY Dashed ({_fmt_pct(crisis.spy_dd_pct)})</text>"
        f'<text x="{pl}" y="{h - 6}" fill="var(--muted)" font-size="10" font-family="var(--mono)">{escape(crisis.dates[0])}</text>'
        f'<text x="{w - pr}" y="{h - 6}" text-anchor="end" fill="var(--muted)" font-size="10" font-family="var(--mono)">{escape(crisis.dates[-1])}</text>'
    )
    return (
        f'<svg class="prp-svg" data-prp-crisis-svg viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="{escape(crisis.label)} cumulative drawdown replay">'
        + "".join(elems)
        + "</svg>"
    )


def _render_waterfall_rows(crisis: CrisisReplayResult) -> str:
    covered = [c for c in crisis.contributors if c.covered and c.nav_contrib_pct is not None][:9]
    if not covered:
        return f'<p class="prp-note">{escape(crisis.reason or "Drawdown breakdown unavailable for this regime.")}</p>'
    max_abs = max([abs(c.nav_contrib_pct or 0.0) for c in covered] + [1.0])
    rows: list[str] = []
    for c in covered:
        val = c.nav_contrib_pct or 0.0
        pct_w = min(100.0, (abs(val) / max_abs) * 100.0)
        bar_cls = "prp-wf-bar prp-wf-bar-pos" if val >= 0.0 else "prp-wf-bar"
        val_cls = "k-num-pos" if val >= 0.0 else "k-num-neg"
        rows.append(
            '<div class="prp-wf-row">'
            f'<strong class="mono">{escape(c.ticker)}</strong>'
            f'<span class="muted">{c.weight_pct:.1f}%</span>'
            f'<div class="prp-wf-bar-wrap"><div class="{bar_cls}" style="width:{pct_w:.1f}%"></div></div>'
            f'<span class="{val_cls} mono" style="text-align:right;font-weight:600">{_fmt_pct(val, signed=True, digits=2)}</span>'
            f'<span class="muted mono" style="text-align:right">({_fmt_pct(c.window_return_pct, signed=True)})</span>'
            "</div>"
        )
    return "".join(rows)


def _render_hybrid_stress_rows(stresses: Sequence[StressScenarioSummaryRow]) -> str:
    if not stresses:
        return '<p class="prp-note">Forward stress scenarios unavailable (load weights, DCFs, or macro betas).</p>'
    max_neg = max([abs(min(0.0, s.book_impact_pct)) for s in stresses] + [15.0])
    max_pos = max([max(0.0, s.stabilizer_offset_pct) for s in stresses] + [5.0])
    struct_tip = _METRIC_DEFS["stress_structural"][1]
    ols_tip = _METRIC_DEFS["stress_empirical_ols"][1]
    out: list[str] = []
    for s in stresses:
        neg_w = min(100.0, (abs(min(0.0, s.book_impact_pct)) / max_neg) * 100.0)
        pos_w = min(100.0, (max(0.0, s.stabilizer_offset_pct) / max_pos) * 100.0)
        is_struct = s.provenance_kind == "structural_assumption"
        prov_cls = "prp-prov-tag prp-prov-struct" if is_struct else "prp-prov-tag prp-prov-ols"
        prov_lbl = "STRUCTURAL" if is_struct else "EMPIRICAL OLS"
        prov_title = struct_tip if is_struct else ols_tip
        if s.is_blind_spot:
            status_pill = '<span class="k-pill k-pill-bad">BLIND SPOT</span>'
        elif s.book_impact_pct >= 0.0 or s.stabilizer_offset_pct >= 1.5:
            status_pill = '<span class="k-pill k-pill-ok">CUSHIONED</span>'
        else:
            status_pill = '<span class="k-pill k-pill-warn">MODERATE</span>'
        hit_cls = "k-num-pos" if s.book_impact_pct > 0.0 else "k-num-neg"
        sub_parts: list[str] = []
        if s.dominant_hit:
            sub_parts.append(s.dominant_hit)
        if s.historical_analog:
            sub_parts.append(f"Analog: {s.historical_analog}")
        sub_html = (
            f'<div class="prp-note">{escape(" · ".join(sub_parts))}</div>' if sub_parts else ""
        )
        out.append(
            '<div class="prp-stress-bar-row">'
            f"<div><strong>{escape(s.name)}</strong>{sub_html}</div>"
            f'<span class="{prov_cls}" title="{escape(prov_title)}">{prov_lbl}</span>'
            '<div class="prp-div-bars">'
            f'<span class="prp-div-val {hit_cls}">{s.book_impact_pct:+.1f}%</span>'
            f'<div class="prp-div-neg-track" title="Book drawdown"><div class="prp-div-neg-fill" style="width:{neg_w:.1f}%"></div></div>'
            f'<div class="prp-div-pos-track" title="Stabilizer offset"><div class="prp-div-pos-fill" style="width:{pos_w:.1f}%"></div></div>'
            f'<span class="prp-div-val k-num-pos">+{s.stabilizer_offset_pct:.1f}%</span>'
            "</div>"
            f"<div>{status_pill}</div>"
            "</div>"
        )
    return "".join(out)


def _render_dual_risk_bars(
    report: PortfolioPositioningReport,
    clusters: Sequence[FailureClusterRow],
) -> str:
    if not clusters:
        return '<p class="prp-note">No portfolio weights available for risk-concentration clustering.</p>'
    risk_by_ticker = {
        rc.ticker.upper(): rc.risk_share_pct for rc in report.drawdown_risk.risk_contributions
    }
    has_euler = bool(risk_by_ticker)
    max_pct = max(
        [c.weight_pct for c in clusters]
        + [sum(risk_by_ticker.get(t.upper(), 0.0) for t, _ in c.members) for c in clusters]
        + [25.0]
    )
    legend = (
        '<div class="prp-legend" style="margin-bottom:var(--sp-1)">'
        '<span><i class="prp-dot" style="background:var(--accent);opacity:0.45"></i>Capital Wt %</span>'
        + (
            '<span><i class="prp-dot" style="background:var(--accent)"></i>Euler Risk Share % (red &gt;1.25x wt, green &lt;0.75x)</span>'
            if has_euler
            else '<span><i class="prp-dot" style="background:var(--bad)"></i>Bear NAV Impact % (Euler cov unavailable)</span>'
        )
        + "</div>"
    )
    rows: list[str] = []
    for c in clusters:
        wt = c.weight_pct
        wt_w = min(100.0, (wt / max_pct) * 100.0)
        chips = "".join(
            f'<span class="k-chip mono">{escape(t)} {w:.1f}%</span>' for t, w in c.members[:6]
        )
        if has_euler:
            rk = sum(risk_by_ticker.get(t.upper(), 0.0) for t, _ in c.members)
            rk_w = min(100.0, (max(0.0, rk) / max_pct) * 100.0)
            ratio = (rk / wt) if wt > 0.5 else 0.0
            rk_cls = (
                "prp-dual-rk prp-dual-rk-hi"
                if ratio >= 1.25
                else ("prp-dual-rk prp-dual-rk-lo" if ratio <= 0.75 else "prp-dual-rk")
            )
            rk_label = f"{rk:.1f}%"
            right_metric = f'<span class="mono {"k-num-neg" if ratio >= 1.25 else ("k-num-pos" if ratio <= 0.75 else "muted")}">{ratio:.2f}x</span>'
        else:
            rk_w = min(100.0, (abs(c.bear_nav_hit_pct) / max(10.0, max_pct * 0.4)) * 100.0)
            rk_cls = "prp-dual-rk prp-dual-rk-hi" if c.bear_nav_hit_pct <= -4.0 else "prp-dual-rk"
            rk_label = f"{c.bear_nav_hit_pct:+.1f}%"
            right_metric = f'<span class="mono k-num-neg">{c.bear_nav_hit_pct:+.1f}%</span>'

        rows.append(
            '<div class="prp-dual-row">'
            f'<div title="{escape(c.driver)}"><strong>{escape(c.cluster)}</strong>'
            f'<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:4px">{chips}</div></div>'
            '<div class="prp-dual-bars">'
            f'<div class="prp-dual-line"><div class="prp-dual-track"><div class="prp-dual-wt" style="width:{wt_w:.1f}%"></div></div>'
            f'<span class="prp-dual-num muted">{wt:.1f}%</span></div>'
            f'<div class="prp-dual-line"><div class="prp-dual-track"><div class="{rk_cls}" style="width:{rk_w:.1f}%"></div></div>'
            f'<span class="prp-dual-num">{rk_label}</span></div>'
            "</div>"
            f'<div style="text-align:right">{right_metric}</div>'
            "</div>"
        )
    return legend + "".join(rows)


def _render_factors_geo_overlap(report: PortfolioPositioningReport) -> str:
    d = report.drawdown_risk
    factor_items: list[tuple[str, float, str]] = []
    if d.tracker_spy_beta is not None:
        factor_items.append(("SPY Market β", d.tracker_spy_beta, "beta"))
    for sl in d.style_loadings:
        if sl.book_beta is not None:
            factor_items.append((sl.label, sl.book_beta, "style"))
    if d.tracker_rate_beta_10y is not None:
        factor_items.append(("10Y Rate β", d.tracker_rate_beta_10y, "rate"))

    if factor_items:
        f_rows: list[str] = []
        for lbl, val, kind in factor_items[:6]:
            scale = 1.6 if kind == "beta" else 1.0
            bar_w = min(100.0, (abs(val) / scale) * 100.0)
            fill_cls = "prp-factor-fill"
            if kind == "beta" and val >= 1.15:
                fill_cls += " prp-factor-fill-warn"
            elif val < -0.15:
                fill_cls += " prp-factor-fill-bad"
            elif kind != "beta" and val > 0.25:
                fill_cls += " prp-factor-fill-ok"
            f_rows.append(
                '<div class="prp-factor-row">'
                f"<span>{escape(lbl)}</span>"
                f'<div class="prp-factor-track"><div class="{fill_cls}" style="width:{bar_w:.1f}%"></div></div>'
                f'<span class="mono" style="text-align:right">{val:+.2f}</span>'
                "</div>"
            )
        factors_html = (
            '<div><div class="k-label" style="margin-bottom:var(--sp-1)">Style &amp; Market Factor Loadings</div>'
            + "".join(f_rows)
            + "</div>"
        )
    else:
        factors_html = (
            '<div><div class="k-label">Style &amp; Market Factor Loadings</div>'
            '<p class="prp-note" style="margin-top:var(--sp-1)">Factor loadings unavailable (run <code>fetch_factor_proxies.py</code>).</p></div>'
        )

    rg = report.revenue_geography
    geo_parts: list[str] = []
    if rg.active_revenue_shares_pct or rg.active_unattributed_weight_pct > 0.0:
        segs: list[str] = []
        leg: list[str] = []
        top_geo = list(rg.active_revenue_shares_pct.items())[:5]
        other_pct = sum(v for _, v in list(rg.active_revenue_shares_pct.items())[5:])
        denom = max(
            1.0,
            sum(v for _, v in top_geo) + other_pct + rg.active_unattributed_weight_pct,
        )
        for i, (region, pct) in enumerate(top_geo):
            w_pct = (pct / denom) * 100.0
            segs.append(
                f'<div class="prp-stack-seg-{i % 5}" style="width:{w_pct:.1f}%" title="{escape(region)} {pct:.1f}%"></div>'
            )
            leg.append(
                f'<span><i class="prp-dot prp-stack-seg-{i % 5}"></i>{escape(region)} {pct:.1f}%</span>'
            )
        if other_pct > 0.2:
            w_pct = (other_pct / denom) * 100.0
            segs.append(f'<div class="prp-stack-seg-4" style="width:{w_pct:.1f}%"></div>')
            leg.append(f"<span>Other {other_pct:.1f}%</span>")
        if rg.active_unattributed_weight_pct > 0.0:
            w_pct = (rg.active_unattributed_weight_pct / denom) * 100.0
            segs.append(
                f'<div class="prp-stack-seg-unattr" style="width:{w_pct:.1f}%" title="Unattributed {rg.active_unattributed_weight_pct:.1f}%"></div>'
            )
            leg.append(f"<span>Unattributed {rg.active_unattributed_weight_pct:.1f}%</span>")
        geo_parts.append(
            '<div><div class="k-label" style="margin-bottom:var(--sp-1)">Active Disclosed Revenue Geo (% of Book)</div>'
            f'<div class="prp-stack-bar">{"".join(segs)}</div>'
            f'<div class="prp-legend" style="margin-top:var(--sp-1)">{"".join(leg)}</div></div>'
        )
    else:
        geo_parts.append(
            '<div><div class="k-label">Active Disclosed Revenue Geo</div>'
            '<p class="prp-note" style="margin-top:var(--sp-1)">No disclosed active revenue geography yet.</p></div>'
        )

    if rg.etf_country_baskets:
        etf_lines = "".join(
            '<div class="prp-bench-row">'
            f'<span class="mono"><strong>{escape(e.ticker)}</strong> <span class="muted">({e.held_weight_pct:.1f}% held · {e.covered_basket_pct:.0f}% cov)</span></span>'
            f'<span class="prp-note">{escape(", ".join(f"{c} {p:.0f}%" for c, p in e.top_countries[:4]) or "unavailable")}</span>'
            "</div>"
            for e in rg.etf_country_baskets[:4]
        )
        geo_parts.append(
            '<div><div class="k-label" style="margin-bottom:var(--sp-1)">ETF Basket Country Mix (Separate from Revenue Geo)</div>'
            f"{etf_lines}</div>"
        )

    if report.lookthrough_overlaps or report.effective_exposures:
        ov_lines: list[str] = []
        for ov in report.lookthrough_overlaps[:4]:
            shared_txt = ", ".join(f"{t} +{w:.1f}%" for t, w, _ in ov.top_shared[:3])
            ov_lines.append(
                '<div class="prp-bench-row">'
                f'<span class="mono"><strong>{escape(ov.etf_ticker)}</strong> · {ov.observed_overlap_pct:.1f}% observed overlap</span>'
                f'<span class="prp-note">{escape(shared_txt or f"{ov.holdings_count} snapshot rows")}</span>'
                "</div>"
            )
        if report.effective_exposures:
            eff_chips = "".join(
                f'<span class="k-chip mono">{escape(e.ticker)} {e.direct_weight_pct:.1f}% + {e.indirect_etf_pct:.1f}% ETF = {e.total_lookthrough_pct:.1f}%</span>'
                for e in report.effective_exposures[:5]
            )
            ov_lines.append(
                f'<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:var(--sp-1)">{eff_chips}</div>'
            )
        overlap_html = (
            '<div><div style="display:flex;align-items:center;justify-content:space-between;gap:var(--sp-2);margin-bottom:var(--sp-1)">'
            '<span class="k-label">ETF Look-Through Overlap</span>'
            '<span class="prp-prov-tag prp-prov-partial" title="Observed matched weight from SEC N-PORT/cache only; partial ETF holdings snapshots are never rescaled to 100%.">OBSERVED · PARTIAL</span></div>'
            + "".join(ov_lines)
            + '<p class="prp-note" style="margin-top:var(--sp-1)">Observed matched N-PORT/cache weight only; partial ETF snapshots are never rescaled.</p></div>'
        )
    else:
        overlap_html = (
            '<div><div class="k-label">ETF Look-Through Overlap</div>'
            '<p class="prp-note" style="margin-top:var(--sp-1)">No overlapping ETF constituents cached for held active names.</p></div>'
        )

    return factors_html + "".join(geo_parts) + overlap_html


def _render_down_corr_pane(dc: DownDayCorrelationRead) -> str:
    if not dc.available or not dc.tickers:
        return (
            f'<p class="prp-note">Down-day correlation unavailable ({escape(dc.reason or "need >=15 stress sessions")}). '
            "Run <code>execution/fetch_factor_proxies.py</code> to refresh proxy price series.</p>"
        )

    def cell_cls(val: float | None, is_diag: bool) -> str:
        if is_diag:
            return "prp-corr-self"
        if val is None:
            return "prp-corr-lo"
        if val >= 0.65:
            return "prp-corr-hi"
        if val >= 0.45:
            return "prp-corr-mid"
        if val >= 0.25:
            return "prp-corr-lo"
        return "prp-corr-neg"

    th = "".join(f"<th>{escape(t)}</th>" for t in dc.tickers)
    trs: list[str] = []
    for i, t in enumerate(dc.tickers):
        row = dc.matrix[i] if i < len(dc.matrix) else ()
        tds: list[str] = []
        for j in range(len(dc.tickers)):
            v = row[j] if j < len(row) else None
            txt = "1.0" if i == j else (f"{v:.2f}" if v is not None else "—")
            tds.append(f'<td class="{cell_cls(v, i == j)}">{txt}</td>')
        trs.append(f'<tr><th class="row-h">{escape(t)}</th>{"".join(tds)}</tr>')
    cutoff = _fmt_pct(dc.spy_cutoff_pct, signed=True, digits=2)
    return (
        f'<p class="prp-note" style="margin-bottom:var(--sp-2)">Worst 10% SPY daily sessions ({dc.n_stress_days}d ≤ {cutoff}). '
        "Red ≥0.65 crowds together in selloffs; green ≤0.25 diversifies.</p>"
        '<div tabindex="0" role="region" aria-label="Down-day correlation matrix" class="prp-tbl-wrap">'
        f'<table class="prp-corr-tbl"><thead><tr><th></th>{th}</tr></thead>'
        f"<tbody>{''.join(trs)}</tbody></table></div>"
    )


def _format_primary_multiple(row: HoldingMultipleRow) -> str:
    if row.primary_value is None:
        return "—"
    if row.primary_metric == "Yield":
        return f"{row.primary_value:.2f}%"
    if row.primary_metric in ("Fwd P/E", "Trl P/E", "EV/FCF", "P/S"):
        digits = 2 if row.primary_metric == "P/S" else 1
        return f"{row.primary_value:.{digits}f}x"
    return f"{row.primary_value:.2f}"


def _render_pctl_bar(pctl: float | None) -> str:
    if pctl is None or not math.isfinite(pctl):
        return ""
    clamped = max(0.0, min(100.0, pctl))
    cls = (
        "prp-pctl-fill prp-pctl-hi"
        if clamped >= 80.0
        else ("prp-pctl-fill prp-pctl-lo" if clamped <= 30.0 else "prp-pctl-fill")
    )
    return (
        '<div class="prp-pctl-wrap" style="margin-top:2px">'
        f'<span class="prp-pctl-track"><span class="{cls}" style="width:{clamped:.0f}%"></span></span>'
        f'<span class="mono muted">{clamped:.0f}%</span>'
        "</div>"
    )


def _render_duration_strip(report: PortfolioPositioningReport) -> str:
    bm = report.valuation_mos.book_multiples
    segs_spec = (
        (">25x High Dur", bm.duration_gt_25x_pct, "var(--bad)"),
        ("15-25x Core Growth", bm.duration_15_25x_pct, "var(--warn)"),
        ("<15x Value", bm.duration_lt_15x_pct, "var(--ok)"),
        ("Cash / T-Bills (0 Dur)", bm.cash_zero_dur_pct, "var(--muted)"),
    )
    total = max(1.0, sum(wt for _, wt, _ in segs_spec))
    segs = "".join(
        f'<div style="width:{(wt / total) * 100.0:.1f}%;background:{col}" title="{escape(lbl)} {wt:.1f}%"></div>'
        for lbl, wt, col in segs_spec
        if wt > 0.0
    )
    legend = "".join(
        f'<span><i class="prp-dot" style="background:{col}"></i>{escape(lbl)} <strong class="mono">{wt:.1f}%</strong></span>'
        for lbl, wt, col in segs_spec
        if wt > 0.0
    )
    return (
        '<div class="prp-dur-strip">'
        f'<div style="display:flex;align-items:center;justify-content:space-between;gap:var(--sp-2);flex-wrap:wrap">'
        f'<span class="k-label">Equity Duration Mix{_tip("equity_duration")}</span>'
        f'<span class="prp-note">Book Fwd P/E <strong>{_fmt_x(bm.book_harmonic_pe)}</strong> · '
        f"Active P/E <strong>{_fmt_x(bm.active_harmonic_pe)}</strong> · "
        f"Active Med PEG <strong>{_fmt_num(bm.active_median_peg, digits=2)}</strong> · "
        f"Cash Real Yield <strong>{_fmt_pct(report.valuation_mos.cash_real_yield_pct, signed=True, digits=2)}</strong></span>"
        "</div>"
        f'<div class="prp-stack-bar" role="img" aria-label="Equity duration buckets">{segs}</div>'
        f'<div class="prp-legend">{legend}</div>'
        "</div>"
    )


def _render_unified_holdings_card(report: PortfolioPositioningReport) -> str:
    """Render ONE unified table of ALL portfolio holdings (active + ETFs + cash)
    with multiples (P/E, PEG, EV/FCF, P/S), DCF/ERP, thesis, and catalyst columns."""
    triage_by_t: dict[str, HoldingTriageRow] = {h.ticker.upper(): h for h in report.holding_triage}
    mult_by_t: dict[str, HoldingMultipleRow] = {
        m.ticker.upper(): m for m in report.valuation_mos.holding_multiples
    }
    passive_by_t = {p.ticker.upper(): p for p in report.valuation_mos.passive_sleeves}
    active_set = {t.upper() for t in report.sleeves.active_tickers}
    passive_set = {t.upper() for t in report.sleeves.passive_tickers}
    cash_set = {t.upper() for t in report.sleeves.cash_tickers}

    # Build ordered master ticker list: active (already exception-sorted) -> passive ETFs -> cash
    ordered_tickers: list[str] = []
    seen: set[str] = set()
    for h in report.holding_triage:
        tk = h.ticker.upper()
        if tk not in seen:
            ordered_tickers.append(tk)
            seen.add(tk)
    for m in report.valuation_mos.holding_multiples:
        tk = m.ticker.upper()
        if tk not in seen and tk in active_set:
            ordered_tickers.append(tk)
            seen.add(tk)
    passive_held = sorted(
        [tk for tk in passive_set if tk not in seen],
        key=lambda tk: (
            -(
                mult_by_t[tk].weight_pct
                if tk in mult_by_t
                else (passive_by_t[tk].held_weight_pct if tk in passive_by_t else 0.0)
            )
        ),
    )
    for tk in passive_held:
        ordered_tickers.append(tk)
        seen.add(tk)
    for tk in sorted(t for t in cash_set if t not in seen):
        ordered_tickers.append(tk)
        seen.add(tk)

    flagged_count = sum(1 for h in report.holding_triage if h.attention_reasons)
    trs: list[str] = []
    for tk in ordered_tickers:
        h = triage_by_t.get(tk)
        m = mult_by_t.get(tk)
        p = passive_by_t.get(tk)
        sleeve = "cash" if tk in cash_set else ("passive" if tk in passive_set else "active")
        wt_pct = (
            h.weight_pct
            if h is not None
            else (m.weight_pct if m is not None else (p.held_weight_pct if p is not None else 0.0))
        )
        is_flagged = bool(h is not None and h.attention_reasons)
        is_non_pe = bool(m is not None and m.primary_metric in ("EV/FCF", "P/S", "PEG"))

        # Col 1: Ticker · Wt (+ Look-thru if ETF adds overlap)
        lt_sub = (
            f'<div class="prp-note">Look-thru {h.lookthrough_weight_pct:.1f}%</div>'
            if h is not None and h.lookthrough_weight_pct > h.weight_pct + 0.05
            else ""
        )
        wt_cell = f'<strong>{escape(tk)}</strong> <span class="muted">{wt_pct:.1f}%</span>{lt_sub}'

        # Col 2: Thesis / Sleeve
        if sleeve == "active":
            verdict = h.thesis_verdict if h is not None else "UNSCORED"
            bits: list[str] = []
            if h is not None and h.sizing_gap_pp is not None and abs(h.sizing_gap_pp) >= 0.5:
                bits.append(f"{h.sizing_gap_pp:+.1f}pp vs tgt")
            if h is not None and h.concentration_zone != "ordinary":
                bits.append(h.concentration_zone.replace("_", " "))
            thesis_cell = f'<span class="{_pill_class(verdict)}">{escape(verdict)}</span>' + (
                f'<div class="prp-note">{escape(" · ".join(bits))}</div>' if bits else ""
            )
        elif sleeve == "passive":
            thesis_cell = '<span class="k-pill k-pill-accent">ETF Basket</span>'
        else:
            thesis_cell = '<span class="k-pill k-pill-ok">Cash / T-Bill</span>'

        # Col 3: Fwd P/E (+ historical percentile bar when available)
        pe_val = (
            (m.forward_pe or m.trailing_pe)
            if m is not None
            else (p.pe_ratio if p is not None else (h.current_multiple if h is not None else None))
        )
        pe_txt = _fmt_x(pe_val, digits=1)
        if m is not None and m.forward_pe is None and m.trailing_pe is not None:
            pe_txt += '<span class="muted"> t</span>'
        pctl_html = _render_pctl_bar(h.hist_percentile_pct if h is not None else None)
        pe_cell = f"<div>{pe_txt}</div>{pctl_html}"

        # Col 4-6: PEG, EV/FCF, P/S
        peg_txt = _fmt_num(m.peg_ratio, digits=2) if m is not None else "—"
        if m is not None and m.peg_ratio is not None and m.peg_basis == "trailing_peg":
            peg_txt += '<span class="muted"> t</span>'
        evfcf_txt = _fmt_x(m.ev_to_fcf, digits=1) if m is not None else "—"
        ps_txt = _fmt_x(m.price_to_sales, digits=2) if m is not None else "—"

        # Col 7: DCF / Real ERP (Active -> DCF + Priced-In; Passive/Cash -> EY & Real ERP, NEVER ETF DCF)
        if sleeve == "active":
            if h is not None and h.dcf_sanity_flagged:
                val_cell = '<span class="k-pill k-pill-warn">DCF WITHHELD</span>'
            elif h is not None and h.dcf_base_upside_pct is not None:
                val_cell = f'<strong class="mono{_num_tone(h.dcf_base_upside_pct)}">{h.dcf_base_upside_pct:+.1f}%</strong>'
            elif m is not None and m.dcf_base_upside_pct is not None:
                val_cell = f'<strong class="mono{_num_tone(m.dcf_base_upside_pct)}">{m.dcf_base_upside_pct:+.1f}%</strong>'
            else:
                val_cell = '<span class="muted">—</span>'
            if h is not None and h.priced_in_summary:
                val_cell += f'<div class="prp-note">{escape(h.priced_in_summary)}</div>'
        elif p is not None:
            ey_str = _fmt_pct(p.earnings_yield_pct)
            erp_str = _fmt_pct(p.real_erp_vs_tips10y_pct, signed=True)
            val_cell = (
                f'<span class="mono{_num_tone(p.real_erp_vs_tips10y_pct)}">{erp_str} ERP</span>'
                f'<div class="prp-note">EY/Yld {ey_str}</div>'
            )
        else:
            val_cell = '<span class="muted">Basket / Cash</span>'

        # Col 8: Catalyst, Flags & Links
        notes_bits: list[str] = []
        if h is not None and h.catalyst_label:
            cat_cls = (
                "k-pill k-pill-warn"
                if h.catalyst_days_away is not None and h.catalyst_days_away <= 21
                else "k-pill"
            )
            notes_bits.append(f'<span class="{cat_cls}">{escape(h.catalyst_label)}</span>')
        if h is not None and h.attention_reasons:
            notes_bits.append(
                f'<span class="prp-note">{escape(" · ".join(h.attention_reasons[:2]))}</span>'
            )
        links: list[str] = []
        if h is not None and h.brief_url:
            links.append(f'<a href="{escape(h.brief_url)}" class="k-chip">Brief</a>')
        if h is not None and h.dcf_url:
            links.append(f'<a href="{escape(h.dcf_url)}" class="k-chip">DCF</a>')
        action_cell = (
            (
                f'<div style="display:flex;flex-wrap:wrap;gap:4px;align-items:center">{"".join(notes_bits)}</div>'
                if notes_bits
                else ""
            )
            + (
                f'<div style="display:flex;gap:4px;margin-top:4px">{"".join(links)}</div>'
                if links
                else ""
            )
        ) or '<span class="muted">—</span>'

        trs.append(
            f'<tr data-mult-sleeve="{sleeve}" data-flagged="{"1" if is_flagged else "0"}" data-non-pe="{"1" if is_non_pe else "0"}">'
            f'<td class="mono">{wt_cell}</td>'
            f"<td>{thesis_cell}</td>"
            f'<td class="num">{pe_cell}</td>'
            f'<td class="num">{peg_txt}</td>'
            f'<td class="num">{evfcf_txt}</td>'
            f'<td class="num">{ps_txt}</td>'
            f"<td>{val_cell}</td>"
            f"<td>{action_cell}</td>"
            "</tr>"
        )

    filters = (
        '<div class="prp-filter-bar">'
        f'<span class="prp-note">Sorted exception-first across all <strong>{len(ordered_tickers)}</strong> holdings '
        f"({flagged_count} flagged · {len(report.sleeves.active_tickers)} active · "
        f"{len(report.sleeves.passive_tickers)} ETF · {len(report.sleeves.cash_tickers)} cash)</span>"
        '<div class="prp-tablist" role="group" aria-label="Filter portfolio holdings">'
        '<button type="button" class="k-chip k-chip-btn prp-tab" data-prp-mult-filter="all" aria-pressed="true">All</button>'
        f'<button type="button" class="k-chip k-chip-btn prp-tab" data-prp-mult-filter="flagged" aria-pressed="false">Flagged ({flagged_count})</button>'
        '<button type="button" class="k-chip k-chip-btn prp-tab" data-prp-mult-filter="active" aria-pressed="false">Active Only</button>'
        '<button type="button" class="k-chip k-chip-btn prp-tab" data-prp-mult-filter="passive" aria-pressed="false">ETFs &amp; Cash</button>'
        '<button type="button" class="k-chip k-chip-btn prp-tab" data-prp-mult-filter="nonpe" aria-pressed="false">Non-P/E Primary</button>'
        "</div></div>"
    )
    body_rows = "".join(trs) or '<tr><td colspan="8" class="muted">No holdings loaded.</td></tr>'
    table = (
        '<div tabindex="0" role="region" aria-label="Unified portfolio holdings valuation, multiples, and thesis table" class="prp-tbl-wrap">'
        '<table class="prp-tbl" data-prp-mult-tbl><thead><tr>'
        '<th>Ticker · Wt</th><th>Thesis / Sleeve</th><th class="num">P/E</th>'
        '<th class="num">PEG</th><th class="num">EV/FCF</th><th class="num">P/S</th>'
        "<th>DCF / Real ERP</th><th>Catalyst, Flags &amp; Links</th>"
        f"</tr></thead><tbody>{body_rows}</tbody></table></div>"
    )
    return (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head">'
        f'<h4 class="prp-card-title">All Portfolio Holdings — Multiples, Valuation &amp; Thesis{_tip("unified_holdings")}</h4>'
        f'<span class="k-pill {"k-pill-warn" if flagged_count else "k-pill-ok"}">{flagged_count} Flagged · {len(ordered_tickers)} Total</span>'
        "</div>"
        '<div class="prp-pane-inner">'
        f"{_render_duration_strip(report)}"
        f"{filters}{table}"
        "</div></section>"
    )


def _format_tax_per_1k(row: TaxFrictionRow) -> str:
    if row.tax_status == "tax_unverified" or row.tax_per_1k_low is None:
        return '<span class="k-pill k-pill-bad">UNVERIFIED</span>'
    if row.tax_per_1k_high is not None and abs(row.tax_per_1k_high - row.tax_per_1k_low) >= 1.0:
        return f'<span class="mono">${row.tax_per_1k_low:,.0f}-${row.tax_per_1k_high:,.0f}</span>'
    return f'<span class="mono">${row.tax_per_1k_low:,.0f}</span>'


def _format_hurdle_bps(row: TaxFrictionRow) -> str:
    if row.tax_status == "tax_unverified" or row.hurdle_bps_low is None:
        return '<span class="muted">—</span>'
    if row.hurdle_bps_high is not None and abs(row.hurdle_bps_high - row.hurdle_bps_low) >= 10.0:
        return f"{row.hurdle_bps_low:,.0f}-{row.hurdle_bps_high:,.0f}bp"
    return f"{row.hurdle_bps_low:,.0f}bp"


def _render_tax_readiness_card(report: PortfolioPositioningReport) -> str:
    tr = report.tax_readiness
    if not tr.available or not tr.rows:
        return (
            '<section class="k-card prp-card">'
            f'<div class="prp-card-head"><h4 class="prp-card-title">Normalized Tax Funding Order (% of Book){_tip("tax_readiness")}</h4></div>'
            '<div class="prp-pane-inner"><p class="prp-note">No positions loaded for tax-readiness grading.</p></div></section>'
        )

    total_pct = max(
        1.0,
        tr.cash_pct
        + tr.sheltered_pct
        + tr.tax_loss_pct
        + tr.exact_fifo_pct
        + tr.approx_band_pct
        + tr.unverified_pct,
    )
    bar_specs = (
        ("T0 Cash", tr.cash_pct, "prp-stack-seg-2"),
        ("T1 Sheltered", tr.sheltered_pct, "prp-stack-seg-0"),
        ("T2 Tax-Loss", tr.tax_loss_pct, "prp-stack-seg-3"),
        ("Verified / Band", tr.exact_fifo_pct + tr.approx_band_pct, "prp-stack-seg-4"),
        ("Tax Unverified", tr.unverified_pct, "prp-stack-seg-unattr"),
    )
    segs = "".join(
        f'<div class="{cls}" style="width:{(pct / total_pct) * 100.0:.1f}%" title="{escape(lbl)} {pct:.1f}%"></div>'
        for lbl, pct, cls in bar_specs
        if pct > 0.0
    )
    legend = "".join(
        f'<span><i class="prp-dot {cls}"></i>{escape(lbl)} {pct:.1f}%</span>'
        for lbl, pct, cls in bar_specs
        if pct > 0.0
    )

    trs: list[str] = []
    for row in tr.rows:
        pill_lbl, pill_cls = _TAX_STATUS_DISPLAY.get(row.tax_status, (row.tax_status, "k-pill"))
        trs.append(
            "<tr>"
            f'<td><span class="{pill_cls}">{escape(pill_lbl)}</span></td>'
            f'<td class="mono"><strong>{escape(row.ticker)}</strong> <span class="muted">{row.weight_pct:.1f}%</span></td>'
            f'<td class="num">{_format_tax_per_1k(row)}</td>'
            f'<td class="num">{_format_hurdle_bps(row)}</td>'
            f'<td class="muted">{escape(row.note)}</td>'
            "</tr>"
        )

    unv_badge = (
        f'<span class="k-pill k-pill-warn">{tr.unverified_pct:.1f}% Basis Unverified</span>'
        if tr.unverified_pct > 0.0
        else '<span class="k-pill k-pill-ok">All Tax Lots Verified</span>'
    )
    summary_lbl = (
        f"Show per-holding tax friction &amp; hurdle table ({len(tr.rows)} positions · "
        f"{tr.zero_tax_dry_powder_pct:.1f}% at $0 tax"
        + (f" · {tr.unverified_pct:.1f}% unverified" if tr.unverified_pct > 0.0 else "")
        + ")"
    )
    collapsed_tbl = (
        '<details class="prp-fold" data-prp-tax-details>'
        f"<summary>{summary_lbl}</summary>"
        '<div style="margin-top:var(--sp-2)">'
        '<div tabindex="0" role="region" aria-label="Normalized tax-ordered funding ladder" class="prp-tbl-wrap">'
        '<table class="prp-tbl"><thead><tr>'
        '<th>Tier / Status</th><th>Ticker · Wt</th><th class="num">Tax / $1k</th>'
        '<th class="num">Hurdle</th><th>Guardrails &amp; Notes</th>'
        f"</tr></thead><tbody>{''.join(trs)}</tbody></table></div>"
        + (
            f'<p class="prp-note" style="margin-top:var(--sp-2)">{escape(tr.profile_footnote)}</p>'
            if tr.profile_footnote
            else ""
        )
        + "</div></details>"
    )
    return (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head">'
        f'<h4 class="prp-card-title">Normalized Tax Funding Order (% of Book · $/1k Raised){_tip("tax_readiness")}</h4>'
        f"{unv_badge}"
        "</div>"
        '<div class="prp-pane-inner">'
        f'<div class="prp-stack-bar" role="img" aria-label="Normalized book funding tiers">{segs}</div>'
        f'<div class="prp-legend">{legend}</div>'
        f"{collapsed_tbl}"
        "</div></section>"
    )


def _render_bench_competition_card(report: PortfolioPositioningReport) -> str:
    held_weak = sorted(
        [
            h
            for h in report.holding_triage
            if h.dcf_base_upside_pct is not None or h.thesis_verdict in ("BREACH", "WARN")
        ],
        key=lambda h: (
            0 if h.thesis_verdict == "BREACH" else 1,
            h.dcf_base_upside_pct if h.dcf_base_upside_pct is not None else 999.0,
        ),
    )[:4]
    weak_html = (
        "".join(
            '<div class="prp-bench-row">'
            f'<span class="mono"><strong>{escape(h.ticker)}</strong> <span class="muted">{h.weight_pct:.1f}%</span> '
            f'<span class="{_pill_class(h.thesis_verdict)}">{escape(h.thesis_verdict)}</span></span>'
            f'<span class="mono{_num_tone(h.dcf_base_upside_pct)}">{_fmt_pct(h.dcf_base_upside_pct, signed=True)} DCF</span>'
            "</div>"
            for h in held_weak
        )
        or '<p class="prp-note">No held active positions with scored DCF or thesis flags.</p>'
    )
    bench_html = (
        "".join(
            '<div class="prp-bench-row">'
            f'<span class="mono"><strong>{escape(b.ticker)}</strong> <span class="k-pill">{escape(b.list_type)}</span></span>'
            f'<span class="mono k-num-pos">{b.dcf_expected_upside_pct:+.1f}% exp'
            + (
                f' <span class="muted">(bear {b.dcf_bear_pct:+.0f}%)</span>'
                if b.dcf_bear_pct is not None
                else ""
            )
            + "</span></div>"
            for b in report.bench_candidates
        )
        or '<p class="prp-note">No unheld evaluation DCFs available in tracked companies.</p>'
    )
    return (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head">'
        '<h4 class="prp-card-title">Bench Competition &amp; Rotation Queue</h4>'
        '<span class="prp-prov-tag" title="Full marginal risk, tax, and return what-if rotation engine runs headless on demand.">HEADLESS WHAT-IF NEXT</span>'
        "</div>"
        '<div class="prp-pane-inner">'
        '<div class="prp-grid-2">'
        f'<div><div class="k-label" style="margin-bottom:var(--sp-1)">Weakest Held Active (Source Candidates)</div>{weak_html}</div>'
        f'<div><div class="k-label" style="margin-bottom:var(--sp-1)">Top Unheld Evaluation Bench</div>{bench_html}</div>'
        "</div>"
        '<p class="prp-note">Full marginal risk/tax/return what-if rotation simulation runs headless on demand; ex-post attribution stays off this page.</p>'
        "</div></section>"
    )


# ---------------------------------------------------------------------------
# Idempotent Client Script (Crisis Toggles, Holdings Filter, Hover Tooltips)
# ---------------------------------------------------------------------------

_WORKBENCH_JS = """
<script>
(function () {
  function esc(s) {
    return String(s === null || s === undefined ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function fmtPct(v, d) {
    if (v === null || v === undefined || !isFinite(v)) return '—';
    return (v > 0 ? '+' : '') + v.toFixed(d === undefined ? 1 : d) + '%';
  }
  function renderCrisisSvg(svg, c) {
    var W = 680, H = 236, pl = 46, pr = 16, pt = 20, pb = 26;
    if (!c.available || !c.dates || c.dates.length < 2) {
      svg.innerHTML = '<text x="340" y="118" text-anchor="middle" font-size="11" fill="var(--muted)">' +
        esc(c.reason || '10y ETF/stock history required') + '</text>';
      return;
    }
    var allVals = c.book_path.concat(c.spy_path, [0]);
    var ymin = Math.floor(Math.min.apply(null, allVals) / 5) * 5 - 3;
    var ymax = Math.max(3, Math.ceil(Math.max.apply(null, allVals) / 5) * 5);
    var spanY = Math.max(5, ymax - ymin);
    var n = Math.max(2, c.dates.length);
    var sx = function (i) { return pl + (i / (n - 1)) * (W - pl - pr); };
    var sy = function (v) { return pt + (1 - (v - ymin) / spanY) * (H - pt - pb); };
    var step = spanY <= 60 ? 10 : 15;
    var out = '';
    for (var y = Math.floor(ymin / step) * step; y <= ymax; y += step) {
      if (y < ymin) continue;
      var yy = sy(y);
      out += '<line x1="' + pl + '" y1="' + yy.toFixed(1) + '" x2="' + (W - pr) + '" y2="' + yy.toFixed(1) + '" stroke="var(--hairline)" stroke-dasharray="2 3"/>';
      out += '<text x="' + (pl - 6) + '" y="' + (yy + 3.5).toFixed(1) + '" text-anchor="end" font-size="10" fill="var(--muted)" font-family="var(--mono)">' + y + '%</text>';
    }
    var y0 = sy(0);
    out += '<line x1="' + pl + '" y1="' + y0.toFixed(1) + '" x2="' + (W - pr) + '" y2="' + y0.toFixed(1) + '" stroke="var(--border-2)"/>';
    var spyD = c.spy_path.map(function (v, i) { return (i === 0 ? 'M' : 'L') + sx(i).toFixed(1) + ',' + sy(v).toFixed(1); }).join(' ');
    var bkD = c.book_path.map(function (v, i) { return (i === 0 ? 'M' : 'L') + sx(i).toFixed(1) + ',' + sy(v).toFixed(1); }).join(' ');
    out += '<path d="' + spyD + '" fill="none" stroke="var(--warn)" stroke-width="1.6" stroke-dasharray="4 3" opacity="0.9"/>';
    out += '<path d="' + bkD + '" fill="none" stroke="var(--accent)" stroke-width="2.2"/>';
    out += '<text x="' + (pl + 6) + '" y="' + (pt + 11) + '" fill="var(--accent)" font-size="10.5" font-weight="600">Current Book (' + fmtPct(c.book_dd_pct) + ')</text>';
    out += '<text x="' + (pl + 178) + '" y="' + (pt + 11) + '" fill="var(--warn)" font-size="10.5">SPY Dashed (' + fmtPct(c.spy_dd_pct) + ')</text>';
    out += '<text x="' + pl + '" y="' + (H - 6) + '" fill="var(--muted)" font-size="10" font-family="var(--mono)">' + esc(c.dates[0]) + '</text>';
    out += '<text x="' + (W - pr) + '" y="' + (H - 6) + '" text-anchor="end" fill="var(--muted)" font-size="10" font-family="var(--mono)">' + esc(c.dates[c.dates.length - 1]) + '</text>';
    svg.innerHTML = out;
  }
  function renderWaterfall(el, c) {
    var cov = (c.contributors || []).filter(function (x) { return x.covered && x.nav_contrib_pct !== null; }).slice(0, 9);
    if (!cov.length) {
      el.innerHTML = '<p class="prp-note">' + esc(c.reason || 'Drawdown breakdown unavailable.') + '</p>';
      return;
    }
    var maxAbs = Math.max.apply(null, [1].concat(cov.map(function (x) { return Math.abs(x.nav_contrib_pct); })));
    el.innerHTML = cov.map(function (x) {
      var w = Math.min(100, (Math.abs(x.nav_contrib_pct) / maxAbs) * 100);
      var barCls = x.nav_contrib_pct >= 0 ? 'prp-wf-bar prp-wf-bar-pos' : 'prp-wf-bar';
      var valCls = x.nav_contrib_pct >= 0 ? 'k-num-pos' : 'k-num-neg';
      return '<div class="prp-wf-row">' +
        '<strong class="mono">' + esc(x.ticker) + '</strong>' +
        '<span class="muted">' + x.weight_pct.toFixed(1) + '%</span>' +
        '<div class="prp-wf-bar-wrap"><div class="' + barCls + '" style="width:' + w.toFixed(1) + '%"></div></div>' +
        '<span class="' + valCls + ' mono" style="text-align:right;font-weight:600">' + fmtPct(x.nav_contrib_pct, 2) + '</span>' +
        '<span class="muted mono" style="text-align:right">(' + fmtPct(x.window_return_pct, 1) + ')</span></div>';
    }).join('');
  }
  function showTip(btn) {
    var id = btn.getAttribute('data-prp-tip-for');
    if (!id) return;
    var pop = document.getElementById(id);
    if (!pop || !pop.showPopover) return;
    try {
      var rect = btn.getBoundingClientRect();
      pop.style.position = 'fixed';
      pop.style.margin = '0';
      pop.style.top = Math.min(window.innerHeight - 140, rect.bottom + 6) + 'px';
      pop.style.left = Math.max(12, Math.min(window.innerWidth - 340, rect.left - 12)) + 'px';
      pop.showPopover();
      btn.setAttribute('aria-expanded', 'true');
    } catch (_) {}
  }
  function hideTip(btn) {
    var id = btn.getAttribute('data-prp-tip-for');
    if (!id) return;
    var pop = document.getElementById(id);
    if (!pop || !pop.hidePopover) return;
    try { pop.hidePopover(); btn.setAttribute('aria-expanded', 'false'); } catch (_) {}
  }
  var roots = document.querySelectorAll('.prp-wrap[data-prp-root]');
  for (var r = 0; r < roots.length; r++) {
    (function (root) {
      if (root.dataset.prpWired === '1') return;
      root.dataset.prpWired = '1';
      var dataEl = root.querySelector('script[data-prp-crises]');
      var crises = [];
      try { crises = dataEl ? JSON.parse(dataEl.textContent) : []; } catch (_) {}
      root.querySelectorAll('[data-prp-tip-for]').forEach(function (btn) {
        btn.addEventListener('mouseenter', function () { showTip(btn); });
        btn.addEventListener('mouseleave', function () { hideTip(btn); });
        btn.addEventListener('focus', function () { showTip(btn); });
        btn.addEventListener('blur', function () { hideTip(btn); });
      });
      root.addEventListener('click', function (ev) {
        var crBtn = ev.target && ev.target.closest ? ev.target.closest('[data-prp-crisis-idx]') : null;
        if (crBtn) {
          var idx = parseInt(crBtn.getAttribute('data-prp-crisis-idx'), 10);
          var c = crises[idx];
          if (!c) return;
          root.querySelectorAll('[data-prp-crisis-idx]').forEach(function (b) {
            b.setAttribute('aria-pressed', b === crBtn ? 'true' : 'false');
          });
          var titleEl = root.querySelector('[data-prp-crisis-title]');
          var covEl = root.querySelector('[data-prp-crisis-cov]');
          var descEl = root.querySelector('[data-prp-crisis-desc]');
          var svgEl = root.querySelector('[data-prp-crisis-svg]');
          var wfEl = root.querySelector('[data-prp-waterfall]');
          if (titleEl) titleEl.textContent = c.label + ' (' + c.start_date + ' → ' + c.end_date + ') · Book ' + fmtPct(c.book_dd_pct) + ' vs SPY ' + fmtPct(c.spy_dd_pct);
          if (covEl) {
            var miss = (c.missing_tickers && c.missing_tickers.length) ? ' · Excl: ' + c.missing_tickers.join(', ') : ' · Full Book';
            covEl.textContent = c.coverage_pct.toFixed(1) + '% Wt Covered' + miss;
          }
          if (descEl) {
            var sp = c.spread_vs_spy_bps !== null ? ' · Spread vs SPY: ' + (c.spread_vs_spy_bps > 0 ? '+' : '') + c.spread_vs_spy_bps + ' bps' : '';
            descEl.textContent = c.description + sp;
          }
          if (svgEl) renderCrisisSvg(svgEl, c);
          if (wfEl) renderWaterfall(wfEl, c);
          return;
        }
        var mBtn = ev.target && ev.target.closest ? ev.target.closest('[data-prp-mult-filter]') : null;
        if (mBtn) {
          var mode = mBtn.getAttribute('data-prp-mult-filter');
          root.querySelectorAll('[data-prp-mult-filter]').forEach(function (b) {
            b.setAttribute('aria-pressed', b === mBtn ? 'true' : 'false');
          });
          root.querySelectorAll('[data-prp-mult-tbl] tbody tr').forEach(function (tr) {
            var sl = tr.getAttribute('data-mult-sleeve');
            var fl = tr.getAttribute('data-flagged');
            var np = tr.getAttribute('data-non-pe');
            if (mode === 'all') tr.hidden = false;
            else if (mode === 'flagged') tr.hidden = (fl !== '1');
            else if (mode === 'active') tr.hidden = (sl !== 'active');
            else if (mode === 'passive') tr.hidden = (sl === 'active');
            else if (mode === 'nonpe') tr.hidden = (np !== '1');
          });
        }
      });
    })(roots[r]);
  }
})();
</script>
""".strip()


# ---------------------------------------------------------------------------
# 4-Act IC Memo + Visual Bars HTML Fragment & Standalone Shell
# ---------------------------------------------------------------------------


def render_positioning_fragment_html(report: PortfolioPositioningReport) -> str:
    """Render the 4-Act IC Memo + Visual Bars dark Work OS Positioning & Risk page."""
    d = report.drawdown_risk
    t = report.tactical_regime
    mb = t.macro_backdrop
    strip_map = {p.series_id: p.latest_value for p in mb.strip}
    spy_read = next((r for r in t.technical_reads if r.ticker == "SPY"), None)
    crises = report.crisis_replays
    default_crisis = next((c for c in crises if c.available), crises[0] if crises else None)

    # Top Masthead 4-Metric Band (each KPI carries a hover+click '?' definition)
    active_set = {tk.upper() for tk in report.sleeves.active_tickers}
    active_risk_share = (
        sum(rc.risk_share_pct for rc in d.risk_contributions if rc.ticker.upper() in active_set)
        if d.risk_contributions
        else None
    )
    if active_risk_share is not None and report.sleeves.active_equity_pct > 0.0:
        risk_ratio = active_risk_share / report.sleeves.active_equity_pct
        m1_val = f"{active_risk_share:.0f}%"
        m1_sub = f"on {report.sleeves.active_equity_pct:.0f}% active wt ({risk_ratio:.2f}x risk/wt)"
    else:
        m1_val = f"{report.sleeves.active_equity_pct:.0f}%"
        m1_sub = "Active capital share (Euler cov unavailable)"

    if d.mc_student_t_5th_pct is not None:
        m2_val = _fmt_pct(d.mc_student_t_5th_pct, signed=True)
        norm_cmp = (
            f" vs {_fmt_pct(d.mc_normal_5th_pct, signed=True)} norm"
            if d.mc_normal_5th_pct is not None
            else ""
        )
        m2_sub = f"t-DF4 5th%{norm_cmp} · 10Y {_fmt_pct(strip_map.get('us_10y'), digits=2)}"
    else:
        m2_val = _fmt_pct(d.realized_max_dd_pct, signed=True)
        m2_sub = f"10Y {_fmt_pct(strip_map.get('us_10y'), digits=2)} · HY OAS {_fmt_pct(mb.hy_oas_pct, digits=2)}"

    blind_spots = [s for s in report.hybrid_stresses if s.is_blind_spot]
    worst_stress = (
        blind_spots[0]
        if blind_spots
        else (report.hybrid_stresses[0] if report.hybrid_stresses else None)
    )
    if worst_stress is not None:
        m3_val = f"{worst_stress.book_impact_pct:+.1f}%"
        m3_sub = f"{worst_stress.name} · +{worst_stress.stabilizer_offset_pct:.1f}% offset · {len(blind_spots)} blind spot(s)"
    else:
        m3_val = "—"
        m3_sub = "No forward stress scenarios computed"

    tr = report.tax_readiness
    if tr.available:
        m4_val = f"{tr.zero_tax_dry_powder_pct:.1f}%"
        unv_part = (
            f" · {tr.unverified_pct:.1f}% unverified"
            if tr.unverified_pct > 0.0
            else " · basis verified"
        )
        m4_sub = f"Cash {tr.cash_pct:.0f}% + Sheltered {tr.sheltered_pct:.0f}% + Loss {tr.tax_loss_pct:.0f}%{unv_part}"
    else:
        m4_val = f"{report.sleeves.cash_pct:.1f}%"
        m4_sub = "Cash only (tracker tax lots offline)"

    masthead = (
        '<header class="prp-mast">'
        '<div class="prp-head">'
        '<div><span class="k-label">INVESTMENT COMMITTEE · POSITIONING &amp; RISK</span>'
        '<h2 class="prp-title">Portfolio Positioning &amp; Risk</h2></div>'
        f'<p class="prp-meta">As of {escape(report.as_of)} · {escape(report.coverage.weights_source)} '
        f"({report.coverage.holdings_count} pos · Active {report.sleeves.active_equity_pct:.0f}% / "
        f"ETF {report.sleeves.passive_etf_pct:.0f}% / Cash {report.sleeves.cash_pct:.0f}%)</p>"
        "</div>"
        '<div class="prp-band">'
        f'<div class="prp-band-cell"><span class="prp-band-label"><span class="k-label">Active Risk Share</span>{_tip("active_risk_share")}</span><span class="prp-band-val">{escape(m1_val)}</span><span class="prp-band-sub">{escape(m1_sub)}</span></div>'
        f'<div class="prp-band-cell"><span class="prp-band-label"><span class="k-label">Tail &amp; Macro Backdrop</span>{_tip("tail_macro_backdrop")}</span><span class="prp-band-val k-num-neg">{escape(m2_val)}</span><span class="prp-band-sub">{escape(m2_sub)}</span></div>'
        f'<div class="prp-band-cell"><span class="prp-band-label"><span class="k-label">Worst Stress Blind Spot</span>{_tip("worst_stress_blind_spot")}</span><span class="prp-band-val k-num-neg">{escape(m3_val)}</span><span class="prp-band-sub">{escape(m3_sub)}</span></div>'
        f'<div class="prp-band-cell"><span class="prp-band-label"><span class="k-label">$0-Tax Dry Powder</span>{_tip("zero_tax_dry_powder")}</span><span class="prp-band-val k-num-pos">{escape(m4_val)}</span><span class="prp-band-sub">{escape(m4_sub)}</span></div>'
        "</div></header>"
    )

    # -----------------------------------------------------------------------
    # ACT I: Macro Fragility, Forward Stress & Single-Chart Historical Crisis
    # -----------------------------------------------------------------------
    act1_prose = (
        f"Worst modeled drawdown is <strong>{escape(worst_stress.name)} ({worst_stress.book_impact_pct:+.1f}% NAV)</strong> "
        f"with only <strong>+{worst_stress.stabilizer_offset_pct:.1f}%</strong> stabilizer cushion"
        if worst_stress is not None
        else "Forward stress and historical bear-market reality checks benchmark where this exact book breaks"
    )
    if default_crisis is not None and default_crisis.available:
        sp_txt = (
            f" ({default_crisis.spread_vs_spy_bps:+d} bps vs SPY)"
            if default_crisis.spread_vs_spy_bps is not None
            else ""
        )
        act1_prose += (
            f"; in the <strong>{escape(default_crisis.label)}</strong> replay, current weights fell "
            f"<strong>{_fmt_pct(default_crisis.book_dd_pct)}</strong> vs SPY {_fmt_pct(default_crisis.spy_dd_pct)}{escape(sp_txt)}."
        )
    else:
        act1_prose += "."

    regime_pills = (
        '<div style="display:flex;flex-wrap:wrap;gap:6px;justify-content:flex-end">'
        f'<span class="{_pill_class(mb.credit_regime)}">Credit: {escape(mb.credit_regime)}</span>'
        f'<span class="{_pill_class(t.factor_regime)}">Regime: {escape(t.factor_regime)}</span>'
        f'<span class="{_pill_class(mb.vix_curve_state)}">VIX: {escape(mb.vix_curve_state)}</span>'
        "</div>"
    )

    stress_legend = (
        '<div style="display:flex;align-items:center;gap:var(--sp-2);flex-wrap:wrap;font-size:var(--fs-caption);color:var(--muted)">'
        f'<span class="prp-prov-tag prp-prov-struct" title="{escape(_METRIC_DEFS["stress_structural"][1])}">STRUCTURAL</span>{_tip("stress_structural")}'
        f'<span class="prp-prov-tag prp-prov-ols" title="{escape(_METRIC_DEFS["stress_empirical_ols"][1])}">EMPIRICAL OLS</span>{_tip("stress_empirical_ols")}'
        "<span>· Red = drawdown · Green = cushion</span>"
        "</div>"
    )
    stress_card = (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head">'
        f'<h4 class="prp-card-title">Forward Hybrid Stress vs. Stabilizer Cushion{_tip("hybrid_stress")}</h4>'
        f"{stress_legend}"
        "</div>"
        f'<div class="prp-pane-inner">{_render_hybrid_stress_rows(report.hybrid_stresses)}</div>'
        "</section>"
    )

    if default_crisis is not None:
        toggles = "".join(
            f'<button type="button" class="prp-cr-toggle" data-prp-crisis-idx="{i}" '
            f'aria-pressed="{"true" if c.crisis_id == default_crisis.crisis_id else "false"}">'
            f"<span>{escape(c.label)}</span>"
            f'<span class="prp-cr-dd {"k-num-neg" if c.available else "muted"}">'
            f"{_fmt_pct(c.book_dd_pct) if c.available else 'N/A'}</span></button>"
            for i, c in enumerate(crises)
        )
        miss_txt = (
            f" · Excl: {', '.join(default_crisis.missing_tickers)}"
            if default_crisis.missing_tickers
            else " · Full Book"
        )
        spread_txt = (
            f" · Spread vs SPY: {default_crisis.spread_vs_spy_bps:+d} bps"
            if default_crisis.spread_vs_spy_bps is not None
            else ""
        )
        crisis_chart_card = (
            '<section class="k-card prp-card">'
            '<div class="prp-card-head">'
            f'<h4 class="prp-card-title">Historical Crisis Reality Check (Book vs SPY){_tip("crisis_replay")}</h4>'
            f'<span class="k-pill" data-prp-crisis-cov>{default_crisis.coverage_pct:.1f}% Wt Covered{escape(miss_txt)}</span>'
            "</div>"
            '<div class="prp-pane-inner">'
            f'<div class="prp-crisis-toggles" role="group" aria-label="Historical crisis scenarios">{toggles}</div>'
            f'<div class="mono" style="font-size:var(--fs-caption);color:var(--fg)" data-prp-crisis-title>'
            f"{escape(default_crisis.label)} ({escape(default_crisis.start_date)} → {escape(default_crisis.end_date)}) · "
            f"Book {_fmt_pct(default_crisis.book_dd_pct)} vs SPY {_fmt_pct(default_crisis.spy_dd_pct)}</div>"
            f"{_svg_crisis_curve(default_crisis)}"
            f'<p class="prp-note" data-prp-crisis-desc>{escape(default_crisis.description)}{escape(spread_txt)}</p>'
            "</div></section>"
        )
        waterfall_card = (
            '<section class="k-card prp-card">'
            '<div class="prp-card-head">'
            f'<h4 class="prp-card-title">Crisis Drawdown Breakdown by Holding{_tip("pain_waterfall")}</h4>'
            '<span class="prp-note">Current Wt &times; Crisis Ret = NAV Drag</span>'
            "</div>"
            f'<div class="prp-pane-inner" data-prp-waterfall>{_render_waterfall_rows(default_crisis)}</div>'
            "</section>"
        )
    else:
        crisis_chart_card = (
            '<section class="k-card prp-card">'
            f'<div class="prp-card-head"><h4 class="prp-card-title">Historical Crisis Reality Check{_tip("crisis_replay")}</h4></div>'
            '<div class="prp-pane-inner"><p class="prp-note">No historical crisis replays available (no weights loaded).</p></div></section>'
        )
        waterfall_card = (
            '<section class="k-card prp-card">'
            f'<div class="prp-card-head"><h4 class="prp-card-title">Crisis Drawdown Breakdown by Holding{_tip("pain_waterfall")}</h4></div>'
            '<div class="prp-pane-inner"><p class="prp-note">Unavailable.</p></div></section>'
        )

    macro_strip = (
        '<div class="prp-mini-grid">'
        '<div class="prp-mini-cell">'
        f'<div class="prp-mini-head"><span class="k-label">10Y / TIPS Real</span>{_tip("macro_rates")}</div>'
        f'<div class="prp-mini-val">{_fmt_pct(strip_map.get("us_10y"), digits=2)} · {_fmt_pct(strip_map.get("tips_10y"), digits=2)}</div>'
        '<div class="prp-mini-why">Discount rate on &gt;25x growth</div></div>'
        '<div class="prp-mini-cell">'
        f'<div class="prp-mini-head"><span class="k-label">HY OAS · 2s10s</span>{_tip("macro_credit")}</div>'
        f'<div class="prp-mini-val">{_fmt_pct(mb.hy_oas_pct, digits=2)} · {_fmt_num(mb.slope_2s10s_bps, digits=0, signed=True)}bp</div>'
        '<div class="prp-mini-why">Credit &amp; recession warning</div></div>'
        '<div class="prp-mini-cell">'
        f'<div class="prp-mini-head"><span class="k-label">VIX Curve · SPY 200d</span>{_tip("macro_vix_trend")}</div>'
        f'<div class="prp-mini-val">{escape(mb.vix_curve_state)} · {_fmt_pct(spy_read.pct_vs_200d if spy_read else None, signed=True)}</div>'
        '<div class="prp-mini-why">Crash pricing &amp; trend filter</div></div>'
        '<div class="prp-mini-cell">'
        f'<div class="prp-mini-head"><span class="k-label">Fat-Tail 1Y (t-df=4)</span>{_tip("macro_fat_tail")}</div>'
        f'<div class="prp-mini-val k-num-neg">{_fmt_pct(d.mc_student_t_5th_pct, signed=True)} / {_fmt_pct(d.mc_student_t_1st_pct, signed=True)}</div>'
        '<div class="prp-mini-why">5th / 1st pct crash tail</div></div>'
        "</div>"
    )

    act1 = (
        '<section id="prp-act-1" class="prp-act">'
        '<div class="prp-act-top">'
        '<div><span class="k-label">ACT I · MACRO FRAGILITY &amp; STRESS</span>'
        '<h3 class="prp-act-title">Macro Stress Blind Spots &amp; Historical Bear Reality Check</h3>'
        f'<p class="prp-prose">{act1_prose}</p></div>'
        f"<div>{regime_pills}</div>"
        "</div>"
        f"{stress_card}"
        f'<div class="prp-grid-top">{crisis_chart_card}{waterfall_card}</div>'
        f"{macro_strip}"
        "</section>"
    )

    # -----------------------------------------------------------------------
    # ACT II: True Ownership, Risk Concentration & Factor Illusion
    # -----------------------------------------------------------------------
    top_cluster = report.failure_clusters[0] if report.failure_clusters else None
    act2_prose = (
        f"Largest shared economic engine is <strong>{escape(top_cluster.cluster)} ({top_cluster.weight_pct:.1f}% of book)</strong>"
        if top_cluster is not None
        else "Compares capital weights against true Euler variance contribution, factor tilts, and observed ETF overlap"
    )
    if report.lookthrough_overlaps:
        ov0 = report.lookthrough_overlaps[0]
        act2_prose += (
            f"; passive <strong>{escape(ov0.etf_ticker)}</strong> carries <strong>{ov0.observed_overlap_pct:.1f}%</strong> "
            "observed overlap with active names."
        )
    else:
        act2_prose += "."

    risk_card = (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head">'
        f'<h4 class="prp-card-title">Capital Weight vs. Euler Risk Concentration{_tip("risk_concentration")}</h4>'
        '<span class="prp-note">100% Book Reconciled</span>'
        "</div>"
        f'<div class="prp-pane-inner">{_render_dual_risk_bars(report, report.failure_clusters)}</div>'
        "</section>"
    )

    factors_card = (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head">'
        f'<h4 class="prp-card-title">Factor Betas, Dual Geo &amp; ETF Overlap{_tip("factors_geo")}</h4>'
        "</div>"
        f'<div class="prp-pane-inner">{_render_factors_geo_overlap(report)}</div>'
        "</section>"
    )

    bf_rows = "".join(
        f'<tr><td><strong>{escape(bf.factor)}</strong></td><td class="num">{bf.book_weight_pct:.1f}%</td>'
        f'<td class="muted">{escape(", ".join(f"{tk} {w:.1f}%" for tk, w in bf.top_contributors[:4]) or "—")}</td></tr>'
        for bf in report.economic_engines.business_factors[:10]
    )
    bf_tbl = (
        '<div tabindex="0" role="region" aria-label="Business factor taxonomy" class="prp-tbl-wrap" style="margin-top:var(--sp-2)">'
        '<table class="prp-tbl"><thead><tr><th>Business Factor</th><th class="num">Book %</th><th>Top Contributors</th></tr></thead>'
        f"<tbody>{bf_rows}</tbody></table></div>"
        if bf_rows
        else ""
    )

    act2_fold = (
        '<details class="prp-fold">'
        f"<summary>Down-Day Correlation Matrix (Worst 10% SPY) &amp; Business-Factor Taxonomy ({report.down_day_corr.n_stress_days} stress sessions)</summary>"
        f'<div style="margin-top:var(--sp-2)">{_render_down_corr_pane(report.down_day_corr)}{bf_tbl}</div>'
        "</details>"
    )

    act2 = (
        '<section id="prp-act-2" class="prp-act">'
        '<div class="prp-act-top">'
        '<div><span class="k-label">ACT II · TRUE OWNERSHIP &amp; FACTOR ILLUSION</span>'
        '<h3 class="prp-act-title">Capital Weight vs. Real Risk Share &amp; Hidden Overlap</h3>'
        f'<p class="prp-prose">{act2_prose}</p></div>'
        f'<div style="text-align:right"><span class="k-pill">Avg Pairwise Corr: {_fmt_num(report.economic_engines.avg_pairwise_corr, digits=2)}</span></div>'
        "</div>"
        f'<div class="prp-grid-spatial">{risk_card}{factors_card}</div>'
        f"{act2_fold}"
        "</section>"
    )

    # -----------------------------------------------------------------------
    # ACT III: Unified All-Holdings Valuation, Multiples & Thesis Triage
    # -----------------------------------------------------------------------
    flagged_holdings = [h for h in report.holding_triage if h.attention_reasons]
    ab = report.valuation_mos.active_book
    act3_prose = (
        f"<strong>{len(flagged_holdings)}</strong> of {len(report.holding_triage)} active positions triggered valuation, "
        "concentration, catalyst, or thesis attention flags. "
        f"Modeled active book carries <strong>{_fmt_pct(ab.weighted_dcf_expected_upside_pct, signed=True)}</strong> "
        f"weighted DCF upside vs <strong>{_fmt_pct(ab.all_bears_drawdown_pct, signed=True)}</strong> all-bears floor."
    )

    act3 = (
        '<section id="prp-act-3" class="prp-act">'
        '<div class="prp-act-top">'
        '<div><span class="k-label">ACT III · VALUATION &amp; THESIS TRIAGE</span>'
        '<h3 class="prp-act-title">Expectation Risk, Equity Duration &amp; Catalyst Queue</h3>'
        f'<p class="prp-prose">{act3_prose}</p></div>'
        f'<div style="text-align:right"><span class="k-pill">Book Fwd P/E: {_fmt_x(report.valuation_mos.book_multiples.book_harmonic_pe)}</span></div>'
        "</div>"
        f"{_render_unified_holdings_card(report)}"
        "</section>"
    )

    # -----------------------------------------------------------------------
    # ACT IV: Graceful Tax Funding Ladder (Collapsed Table) & Bench Competition
    # -----------------------------------------------------------------------
    act4_prose = (
        f"<strong>{tr.zero_tax_dry_powder_pct:.1f}%</strong> of the book is immediately fundable at <strong>$0 tax drag</strong> "
        "(cash, sheltered slices, or tax-loss lots)"
        if tr.available
        else "Live tracker positions and FIFO lots are offline; funding tiers degrade safely to basis quarantine"
    )
    if tr.unverified_pct > 0.0:
        act4_prose += (
            f"; <strong>{tr.unverified_pct:.1f}%</strong> lacks verified cost basis/lots and is quarantined as "
            "<strong>TAX UNVERIFIED</strong> (never assumed $0)."
        )
    else:
        act4_prose += "."

    act4 = (
        '<section id="prp-act-4" class="prp-act">'
        '<div class="prp-act-top">'
        '<div><span class="k-label">ACT IV · ROTATION READINESS &amp; TAX FRICTION</span>'
        '<h3 class="prp-act-title">Graceful Tax Funding Order &amp; Bench Competition</h3>'
        f'<p class="prp-prose">{act4_prose}</p></div>'
        f'<div style="text-align:right"><span class="k-pill k-pill-accent">{len(report.bench_candidates)} Bench Idea(s)</span></div>'
        "</div>"
        f"{_render_tax_readiness_card(report)}"
        f"{_render_bench_competition_card(report)}"
        "</section>"
    )

    # -----------------------------------------------------------------------
    # Sticky Right IC Rail (Immediate PM Triage Queue, Act Nav, Data Receipts)
    # -----------------------------------------------------------------------
    triage_items_html = (
        "".join(
            '<li class="prp-triage-item">'
            '<div class="prp-triage-head">'
            '<span class="prp-triage-title">'
            f'<span class="k-dot k-dot-{escape(item.severity)}"></span>'
            f"<span>{escape(item.headline)}</span></span>"
            f'<a class="prp-triage-act" href="{_TRIAGE_ACT_MAP.get(item.category, ("#prp-act-1", "Act I"))[0]}">'
            f"{_TRIAGE_ACT_MAP.get(item.category, ('#prp-act-1', 'Act I'))[1]} →</a>"
            "</div>"
            f'<div class="prp-note" style="margin-top:2px">{escape(item.detail)}</div>'
            "</li>"
            for item in report.triage_queue
        )
        or '<li class="prp-triage-item"><span class="muted">No triage items computed.</span></li>'
    )

    rail_triage = (
        '<section class="k-card prp-card">'
        f'<div class="prp-card-head"><h4 class="prp-card-title">Immediate PM Triage Queue{_tip("triage_queue")}</h4></div>'
        f'<div class="prp-pane-inner"><ul class="prp-triage-list">{triage_items_html}</ul></div>'
        "</section>"
    )

    rail_nav = (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head"><h4 class="prp-card-title">IC Review Navigation</h4></div>'
        '<div class="prp-pane-inner"><nav class="prp-act-nav" aria-label="Positioning report acts">'
        f'<a class="prp-act-link" href="#prp-act-1"><span>I. Macro &amp; Crises</span><span class="mono k-num-neg">{escape(m3_val)}</span></a>'
        f'<a class="prp-act-link" href="#prp-act-2"><span>II. Risk &amp; Overlap</span><span class="mono">{f"{top_cluster.weight_pct:.0f}%" if top_cluster else "—"}</span></a>'
        f'<a class="prp-act-link" href="#prp-act-3"><span>III. Valuation &amp; Thesis</span><span class="mono">{len(flagged_holdings)} flagged</span></a>'
        f'<a class="prp-act-link" href="#prp-act-4"><span>IV. Tax &amp; Bench</span><span class="mono k-num-pos">{escape(m4_val)}</span></a>'
        "</nav></div></section>"
    )

    receipt_compact = "".join(
        '<div class="prp-receipt-item">'
        f"<span>{escape(r.section)}</span>"
        f'<span class="{_pill_class(r.status)}">{escape(r.status)}</span>'
        "</div>"
        for r in report.data_receipts
    )
    rail_receipts = (
        '<section class="k-card prp-card">'
        '<div class="prp-card-head"><h4 class="prp-card-title">Data Completeness Receipts</h4></div>'
        f'<div class="prp-pane-inner"><div class="prp-receipt-list">{receipt_compact}</div></div>'
        "</section>"
    )

    ic_rail = f'<aside class="prp-ic-rail" aria-label="PM triage and navigation">{rail_triage}{rail_nav}{rail_receipts}</aside>'

    # Footer Provenance Drawers
    defs_rows = "".join(
        f"<tr><td><strong>{escape(term)}</strong></td><td>{escape(defn)}</td></tr>"
        for term, defn in _METRIC_DEFS.values()
    )
    defs_drawer = prov_drawer(
        "Metric definitions & methodology",
        '<div class="prp-tbl-wrap"><table class="prp-tbl"><thead><tr><th>Metric</th><th>Definition</th></tr></thead>'
        f"<tbody>{defs_rows}</tbody></table></div>",
    )

    receipt_rows = "".join(
        f'<tr><td>{escape(r.section)}</td><td><span class="{_pill_class(r.status)}">{escape(r.status)}</span></td>'
        f"<td>{escape(r.detail)}</td></tr>"
        for r in report.data_receipts
    )
    receipts_drawer = prov_drawer(
        "Data receipts & reconciliation",
        '<div class="prp-tbl-wrap"><table class="prp-tbl"><thead><tr><th>Section</th><th>Status</th><th>Detail</th></tr></thead>'
        f"<tbody>{receipt_rows}</tbody></table></div>"
        + (
            '<p class="prp-note" style="margin-top:var(--sp-2)">Reconciliation: '
            + escape("; ".join(report.reconciliation.notes or ("ok",)))
            + "</p>"
        ),
    )

    crises_payload = json.dumps([c.model_dump() for c in crises]).replace("</", "<\\/")

    return (
        positioning_report_css()
        + '<div class="prp-wrap" data-prp-root>'
        + masthead
        + f'<div class="prp-ic-shell"><div class="prp-ic-main">{act1}{act2}{act3}{act4}</div>{ic_rail}</div>'
        + f'<div class="prp-foot-drawers">{defs_drawer}{receipts_drawer}</div>'
        + f'<script type="application/json" data-prp-crises>{crises_payload}</script>'
        + "</div>"
        + _WORKBENCH_JS
    )


def render_positioning_standalone_html(report: PortfolioPositioningReport) -> str:
    """Wrap the 4-Act IC Memo fragment in a standalone Paper/Ink document."""
    title = f"Portfolio Positioning & Risk — {report.as_of}"
    body = render_positioning_fragment_html(report)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title>{FAVICON_LINK}{THEME_SYNC_SCRIPT}"
        f"<style>{palette_css('paper')}\n{controls_css('paper')}</style>"
        f"</head><body>{body}</body></html>"
    )


# ---------------------------------------------------------------------------
# Markdown renderer
# ---------------------------------------------------------------------------


def render_positioning_markdown(report: PortfolioPositioningReport) -> str:
    """Render a concise, decision-facing Markdown report."""
    lines: list[str] = [
        f"# Portfolio Positioning & Risk — {report.as_of}",
        "",
        f"- **Generated:** {report.generated_at} · **Weights source:** `{report.coverage.weights_source}` ({report.coverage.holdings_count} positions, as-of `{report.coverage.weights_as_of or 'n/a'}`)",
        f"- **Sleeves:** Active Equity `{report.sleeves.active_equity_pct:.1f}%` · Passive ETF `{report.sleeves.passive_etf_pct:.1f}%` · Cash `{report.sleeves.cash_pct:.1f}%` · Unclassified `{report.sleeves.unclassified_pct:.1f}%`",
        "",
    ]

    if report.triage_queue:
        lines.append("## Immediate PM Triage Queue")
        for item in report.triage_queue:
            lines.append(f"- **[{item.severity.upper()}] {item.headline}** — {item.detail}")
        lines.append("")

    lines.extend(
        [
            "## 1. Valuation & Margin of Safety (Passive vs Active vs Cash)",
            f"- **Rates / Cash Anchor:** US 10Y `{_fmt_pct(report.valuation_mos.us_10y_pct, digits=2)}` · 10Y TIPS Real `{_fmt_pct(report.valuation_mos.tips_10y_pct, digits=2)}` · Cash Nominal `{_fmt_pct(report.valuation_mos.cash_nominal_yield_pct, digits=2)}` · Cash Real `{_fmt_pct(report.valuation_mos.cash_real_yield_pct, signed=True, digits=2)}`",
            f"- **Active Book ({report.valuation_mos.active_book.names_modeled}/{report.valuation_mos.active_book.names_total} names, {report.valuation_mos.active_book.modeled_weight_pct:.1f}% book):** Weighted DCF expected upside `{_fmt_pct(report.valuation_mos.active_book.weighted_dcf_expected_upside_pct, signed=True)}` · All-bears floor `{_fmt_pct(report.valuation_mos.active_book.all_bears_drawdown_pct, signed=True)}`",
        ]
    )

    bm = report.valuation_mos.book_multiples
    if bm.book_harmonic_pe is not None or bm.active_harmonic_pe is not None:
        lines.append(
            f"- **Book Multiples:** Harmonic Fwd P/E `{_fmt_x(bm.book_harmonic_pe)}` · Active P/E `{_fmt_x(bm.active_harmonic_pe)}` · Active Median PEG `{_fmt_num(bm.active_median_peg, digits=2)}` · `>25x` Duration Wt `{bm.duration_gt_25x_pct:.1f}%`"
        )

    if report.holding_triage:
        lines.extend(
            [
                "",
                "### Active Holding Triage (Valuation, Expectations & Thesis)",
                "| Ticker | Wt % | Look-Thru % | Thesis | Multiple (Pctl) | DCF Base | Catalyst | Flags |",
                "| --- | ---: | ---: | --- | --- | ---: | --- | --- |",
            ]
        )
        for h in report.holding_triage:
            m_str = (
                f"{h.multiple_name} {h.current_multiple:.1f}x ({h.hist_percentile_pct:.0f}%)"
                if h.multiple_name
                and h.current_multiple is not None
                and h.hist_percentile_pct is not None
                else (
                    f"{h.multiple_name} {h.current_multiple:.1f}x"
                    if h.multiple_name and h.current_multiple is not None
                    else "—"
                )
            )
            dcf_str = (
                "WITHHELD" if h.dcf_sanity_flagged else _fmt_pct(h.dcf_base_upside_pct, signed=True)
            )
            lines.append(
                f"| {h.ticker} | {h.weight_pct:.1f}% | {h.lookthrough_weight_pct:.1f}% | {h.thesis_verdict} | "
                f"{m_str} | {dcf_str} | {h.catalyst_label or '—'} | {', '.join(h.attention_reasons) or 'Calm'} |"
            )

    if report.valuation_mos.holding_multiples:
        lines.extend(
            [
                "",
                "### Holding Valuation Multiples (P/E, PEG, EV/FCF, P/S)",
                "| Ticker | Wt % | Primary Lens | Fwd P/E | PEG | EV/FCF | P/S | Rev Gr | DCF Base | Reason |",
                "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for hm in report.valuation_mos.holding_multiples:
            lines.append(
                f"| {hm.ticker} | {hm.weight_pct:.1f}% | {hm.primary_metric} ({_format_primary_multiple(hm)}) | "
                f"{_fmt_x(hm.forward_pe or hm.trailing_pe)} | {_fmt_num(hm.peg_ratio, digits=2)} | "
                f"{_fmt_x(hm.ev_to_fcf)} | {_fmt_x(hm.price_to_sales, digits=2)} | "
                f"{_fmt_pct(hm.revenue_growth_pct, signed=True)} | {_fmt_pct(hm.dcf_base_upside_pct, signed=True)} | {hm.primary_reason} |"
            )

    lines.extend(
        [
            "",
            "| Ticker | Sleeve | Held % | P/E | Basis | EY / Yield | ERP vs 10Y | Real ERP | As-of |",
            "| --- | --- | ---: | ---: | --- | ---: | ---: | ---: | --- |",
        ]
    )
    for r in report.valuation_mos.passive_sleeves:
        lines.append(
            f"| {r.ticker} | {r.label} | {r.held_weight_pct:.1f}% | {_fmt_num(r.pe_ratio, digits=1)} | {r.pe_basis or '—'} | {_fmt_pct(r.earnings_yield_pct)} | {_fmt_pct(r.erp_vs_10y_pct, signed=True)} | {_fmt_pct(r.real_erp_vs_tips10y_pct, signed=True)} | {r.as_of or '—'} |"
        )

    lines.extend(["", "## 2. Historical Crisis Replays & Failure-Mode Clusters"])
    if report.hybrid_stresses:
        lines.extend(
            [
                "### Forward Hybrid Stress vs. Stabilizers",
                "| Scenario | Provenance | Book Hit | Stabilizer Offset | Blind Spot | Dominant Hit |",
                "| --- | --- | ---: | ---: | --- | --- |",
            ]
        )
        for hs in report.hybrid_stresses:
            lines.append(
                f"| {hs.name} | {hs.provenance_kind} | {hs.book_impact_pct:+.1f}% | +{hs.stabilizer_offset_pct:.1f}% | "
                f"{'YES' if hs.is_blind_spot else 'no'} | {hs.dominant_hit or '—'} |"
            )
        lines.append("")

    if report.crisis_replays:
        lines.extend(
            [
                "| Regime | Window | Cov % | Book DD | SPY DD | Spread vs SPY |",
                "| --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for cr in report.crisis_replays:
            lines.append(
                f"| {cr.label} | {cr.start_date} -> {cr.end_date} | {cr.coverage_pct:.1f}% | "
                f"{_fmt_pct(cr.book_dd_pct) if cr.available else 'N/A'} | {_fmt_pct(cr.spy_dd_pct)} | "
                f"{f'{cr.spread_vs_spy_bps:+d} bps' if cr.spread_vs_spy_bps is not None else '—'} |"
            )

    if report.failure_clusters:
        lines.extend(
            [
                "",
                "| Failure-Mode Cluster | Wt % | Bear NAV Hit | Members | Driver |",
                "| --- | ---: | ---: | --- | --- |",
            ]
        )
        for cl in report.failure_clusters:
            mem = ", ".join(f"{t} {w:.1f}%" for t, w in cl.members)
            lines.append(
                f"| {cl.cluster} | {cl.weight_pct:.1f}% | {cl.bear_nav_hit_pct:+.1f}% | {mem} | {cl.driver} |"
            )

    lines.extend(
        [
            "",
            "## 3. Monetary, Fiscal & Credit Shock Positioning",
            "| Scenario | Book Impact | Modeled % | Top Detractors | Top Offsets |",
            "| --- | ---: | ---: | --- | --- |",
        ]
    )
    for s in report.macro_shocks.scenarios:
        det = (
            ", ".join(f"{x.ticker} ({x.book_contribution_pct:+.1f}%)" for x in s.top_detractors)
            or "—"
        )
        off = (
            ", ".join(f"{x.ticker} ({x.book_contribution_pct:+.1f}%)" for x in s.top_offsets) or "—"
        )
        lines.append(
            f"| {s.title} | {_fmt_pct(s.book_impact_pct, signed=True)} | {s.modeled_weight_pct:.1f}% | {det} | {off} |"
        )

    lines.extend(
        [
            "",
            "## 4. Shared Economic Engines, ETF Overlap & Disclosed Revenue Geography",
            f"- **Business-factor coverage:** `{report.economic_engines.factor_availability}` ({report.economic_engines.factor_coverage_pct:.1f}%) · **Avg pairwise corr:** `{_fmt_num(report.economic_engines.avg_pairwise_corr, digits=2)}`",
        ]
    )
    if report.lookthrough_overlaps:
        lines.append("- **Observed ETF Look-Through Overlaps (partial snapshots never rescaled):**")
        for ov in report.lookthrough_overlaps:
            lines.append(
                f"  - `{ov.etf_ticker}` ({ov.held_weight_pct:.1f}% held): `{ov.observed_overlap_pct:.1f}%` observed overlap ({ov.holdings_count} rows, as-of `{ov.as_of or 'n/a'}`)"
            )
    if report.economic_engines.business_factors:
        lines.append("")
        lines.append("| Economic Engine | Book Exposure % | Top Contributors |")
        lines.append("| --- | ---: | --- |")
        for bf in report.economic_engines.business_factors[:10]:
            contribs = ", ".join(f"{t} ({w:.1f}%)" for t, w in bf.top_contributors) or "—"
            lines.append(f"| {bf.factor} | {bf.book_weight_pct:.1f}% | {contribs} |")

    if report.revenue_geography.active_revenue_shares_pct:
        lines.append("")
        lines.append(
            "**Disclosed Active Revenue Geography (% of Book):** "
            + ", ".join(
                f"{k}: {v:.1f}%"
                for k, v in list(report.revenue_geography.active_revenue_shares_pct.items())[:8]
            )
        )
    if report.revenue_geography.etf_country_baskets:
        lines.append("**ETF Basket Country Breakdown (separate from revenue geo):**")
        for etf in report.revenue_geography.etf_country_baskets:
            top_c = ", ".join(f"{c} {pct:.0f}%" for c, pct in etf.top_countries) or "unavailable"
            lines.append(
                f"- `{etf.ticker}` ({etf.held_weight_pct:.1f}% held, {etf.covered_basket_pct:.0f}% basket cov): {top_c}"
            )

    d = report.drawdown_risk
    lines.extend(
        [
            "",
            "## 5. Drawdown, Down-Day Correlation & Fat-Tail Risk",
            f"- **Shrunk Book Vol:** `{_fmt_pct(d.shrunk_book_vol_pct)}` (`{d.cov_obs or '—'}` obs) · **Down-Day Corr:** `{report.down_day_corr.n_stress_days}` stress days (SPY ≤ `{_fmt_pct(report.down_day_corr.spy_cutoff_pct, signed=True, digits=2)}`)",
            f"- **Fat-Tail Student-t (df=4):** 5th pct `{_fmt_pct(d.mc_student_t_5th_pct, signed=True)}` · 1st pct `{_fmt_pct(d.mc_student_t_1st_pct, signed=True)}` · P(<-20%) `{_fmt_pct(d.mc_student_t_prob_below.get('-20%'))}` · P(<-30%) `{_fmt_pct(d.mc_student_t_prob_below.get('-30%'))}`",
            "",
            "| Ticker | Weight % | Risk Share % | Marginal Vol % | Corr to Book |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for rc in d.risk_contributions[:10]:
        lines.append(
            f"| {rc.ticker} | {rc.weight_pct:.1f}% | {rc.risk_share_pct:.1f}% | {rc.marginal_vol_pct:.1f}% | {rc.corr_to_book:+.2f} |"
        )

    lines.extend(["", "## 6. Tax-Smart Funding & Rotation Ladder"])
    tr = report.tax_readiness
    if not tr.available:
        lines.append(f"- Unavailable: {report.tax_ladder.reason or 'no positions loaded'}")
    else:
        lines.append(
            f"- **$0-Tax Dry Powder:** `{tr.zero_tax_dry_powder_pct:.1f}%` (Cash `{tr.cash_pct:.1f}%` · Sheltered `{tr.sheltered_pct:.1f}%` · Loss `{tr.tax_loss_pct:.1f}%`) · **Tax Unverified:** `{tr.unverified_pct:.1f}%`"
        )
        lines.append("| Status | Ticker | Wt % | Tax / $1k | Hurdle bps | Notes |")
        lines.append("| --- | --- | ---: | ---: | ---: | --- |")
        for row in tr.rows:
            t_str = (
                "UNVERIFIED"
                if row.tax_status == "tax_unverified" or row.tax_per_1k_low is None
                else (
                    f"${row.tax_per_1k_low:,.0f}-${row.tax_per_1k_high:,.0f}"
                    if row.tax_per_1k_high is not None
                    and abs(row.tax_per_1k_high - row.tax_per_1k_low) >= 1.0
                    else _fmt_usd(row.tax_per_1k_low)
                )
            )
            h_str = "—" if row.hurdle_bps_low is None else f"{row.hurdle_bps_low:,.0f}bp"
            lines.append(
                f"| {row.tax_status} | {row.ticker} | {row.weight_pct:.1f}% | {t_str} | {h_str} | {row.note} |"
            )

    if report.bench_candidates:
        lines.extend(
            [
                "",
                "### Top Unheld Evaluation Bench",
                "| Ticker | List | Expected Upside | Bear | Bull |",
                "| --- | --- | ---: | ---: | ---: |",
            ]
        )
        for b in report.bench_candidates:
            lines.append(
                f"| {b.ticker} | {b.list_type} | {b.dcf_expected_upside_pct:+.1f}% | {_fmt_pct(b.dcf_bear_pct, signed=True)} | {_fmt_pct(b.dcf_bull_pct, signed=True)} |"
            )

    lines.extend(["", "## Data Receipts"])
    for rec in report.data_receipts:
        lines.append(f"- **{rec.section}** (`{rec.status}`): {rec.detail}")

    return "\n".join(lines) + "\n"
