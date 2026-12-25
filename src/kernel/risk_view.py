"""The ``/risk`` page (Option B v4): sections under a section bar, ratios only."""

from __future__ import annotations

import datetime as dt
import os
import re
from collections.abc import Callable, Mapping, Sequence
from html import escape
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from kernel import risk
from kernel.reader_style import drawer, pinned_drawer
from kernel.reader_v4 import column, grid, side_panel, tile
from kernel.store import KernelStore

_SEVERITY = {"bad": "bad", "warn": "warn", "ok": "ok", "BREACH": "bad", "WARN": "warn", "OK": "ok"}
_REGIME_TONE = {
    "defensive": "warn",
    "risk_on": "ok",
    "inverted": "bad",
    "contango": "ok",
    "funding_stress": "bad",
    "widening": "warn",
    "calm": "ok",
}
_TIPS: dict[str, tuple[str, str]] = {
    "active_risk": (
        "Active risk share",
        "Euler share of total book volatility driven by active single-name positions under a Ledoit-Wolf shrunk 1-year covariance matrix, compared against active portfolio weight.",
    ),
    "fat_tail": (
        "1-yr 5th percentile fat tail",
        "Simulated 1-year 5th percentile return under a fat-tailed Student-t (df=4) distribution vs. a normal baseline, highlighting crash-tail risk.",
    ),
    "worst_stress": (
        "Worst stress and blind spots",
        "Largest modeled NAV drawdown across structural and empirical stresses. A blind spot is an 8%+ NAV hit with less than +1% stabilizer cushion.",
    ),
    "dry_powder": (
        "$0-tax dry powder",
        "Normalized weight available at $0 estimated tax (cash, sheltered sleeves, and verified tax-loss lots). Quarantined unverified-basis holdings are excluded and never treated as $0 tax.",
    ),
    "triage_queue": (
        "PM triage queue",
        "Prioritized action list surfacing thesis breaches, unhedged stress blind spots, valuation/expectation watches, look-through caps, ETF overlap, and unverified tax basis.",
    ),
    "structural_badge": (
        "Structural shock",
        "Deterministic shock derived from holdings, DCF bear floors, valuation tiers (>25x P/E), or economic failure clusters rather than trailing return regressions.",
    ),
    "empirical_badge": (
        "Empirical OLS shock",
        "Scenario estimated from 1-year weekly OLS betas on macro series (qualified at r² ≥ 0.05 and ≥ 30 weeks). Unmodeled names are disclosed.",
    ),
    "crisis_replay": (
        "Historical crisis reality check",
        "Replays today's normalized weights through eight past market regimes against SPY and QQQ. Unpriced cash stays flat; names lacking start closes are disclosed and renormalized.",
    ),
    "macro_tile": (
        "Tactical macro series",
        "Latest macro benchmark level with 1-week, 1-month, and 3-month shifts (bps for yields/spreads, % for prices/VIX) anchoring rate and credit regime context.",
    ),
    "equity_duration": (
        "Equity duration mix",
        "Portfolio weight bucketed by forward P/E tier (>25x high duration, 15-25x core, <15x value, and 0-duration cash) to show sensitivity to real-rate shocks.",
    ),
    "risk_share": (
        "Euler risk share",
        "Percentage of total portfolio volatility attributable to each holding, accounting for both weight and correlation with the rest of the book.",
    ),
    "priced_in": (
        "Priced-in lever",
        "Market-implied DCF assumption compared against your own model input to show what expectations the current price already discounts.",
    ),
    "thesis_col": (
        "Code thesis verdict",
        "Deterministic rule status from the issuer's thesis file (OK, WARN, or BREACH) alongside broken/watch rule counts.",
    ),
    "zone_col": (
        "Sizing zone and intent",
        "Position sizing band relative to concentration caps, plus gap in percentage points against your open target-weight sizing intent.",
    ),
    "tax_order": (
        "Normalized tax funding order",
        "Capital-raising order in % of book, tax per $1,000 raised, and breakeven hurdle bps. Missing cost basis or FIFO lots are quarantined as TAX UNVERIFIED and never assumed $0.",
    ),
}

TAX_OFFLINE = "Live tracker only — reconnect Portfolio Tracker for lot tax"
_JUMPS = {  # where each part of the page is: the section bar's names
    "regimes": "Regimes & Shocks",
    "clusters": "Clusters & Exposure",
    "whatif": "What-If",
    "funding": "Funding & Rotations",
    "holdings": "Holdings",
}
_WHY = {  # a triage category: the section that shows it, and how the finding comes about
    "Thesis breach": (
        "holdings",
        "A rule you wrote has broken on reported figures. The size of the position does not change "
        "that: exit, or underwrite the case again.",
    ),
    "Macro blind spot": (
        "regimes",
        "A modeled shock costs the book 8% or more, and cash and the holdings that gain in it give "
        "back less than 1%.",
    ),
    "Expectation / thesis": (
        "holdings",
        "A thesis rule is on watch, or the multiple is high against its own history while the model "
        "is below the price.",
    ),
    "Concentration": (
        "clusters",
        "Your direct weight and what your funds hold of the same name add up past 12%, the line "
        "where a hold-or-trim check is due.",
    ),
    "ETF overlap": (
        "clusters",
        "The fund holds names you also own directly, so one bet is held twice.",
    ),
    "Tax verification": (
        "funding",
        "The tracker cannot verify the lots of these holdings. Their tax is unknown, which is not "
        "the same as zero.",
    ),
}

_RISK_CSS = """
.rk-chips { display: flex; flex-wrap: wrap; gap: var(--sp-2); margin: 0 0 var(--sp-3); align-items: center; }
.rk-h { margin: var(--sp-4) 0 var(--sp-2); font-size: var(--fs-body); font-weight: 650; color: var(--fg); }
.pad > .rk-h:first-child { margin-top: 0; }
.pad .tbl td:first-child { min-width: 104px; }
.rk-wi { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2); }
.rk-wi input { width: 110px; }
.rk-wi select, .rk-wi .k-select-shell { width: auto; min-width: 90px; }
.rk-result { margin-top: var(--sp-3); }
.rk-result .strip { margin-bottom: var(--sp-3); }
.rk-bars { display: grid; gap: var(--sp-2); }
.rk-bar-row { display: grid; grid-template-columns: minmax(170px, 1.35fr) minmax(140px, 1.4fr) auto; gap: var(--sp-2) var(--sp-3); align-items: center; padding: var(--sp-2) 0; border-bottom: 1px solid var(--hairline); }
.rk-bar-row:last-child { border-bottom: 0; }
.rk-bar-meta { min-width: 0; display: grid; gap: 3px; }
.rk-bar-name { font-weight: 600; color: var(--fg); font-size: var(--fs-body); display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.rk-bar-sub { font-size: var(--fs-caption); color: var(--muted); overflow-wrap: anywhere; }
.rk-tracks { display: grid; gap: 4px; }
.rk-track { height: 8px; background: var(--paper); border-radius: var(--radius-sm); overflow: hidden; border: 1px solid var(--hairline); }
.rk-fill-bad { height: 100%; background: var(--bad); }
.rk-fill-ok { height: 100%; background: var(--ok); }
.rk-fill-acc { height: 100%; background: var(--accent); }
.rk-fill-mut { height: 100%; background: var(--muted); }
.rk-bar-nums { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: var(--fs-caption); text-align: right; white-space: nowrap; display: grid; gap: 2px; }
.rk-neg { color: var(--bad); font-weight: 600; }
.rk-pos { color: var(--ok); font-weight: 600; }
.rk-tabs { display: flex; flex-wrap: wrap; gap: var(--sp-1); margin-bottom: var(--sp-3); }
.rk-crisis-grid { display: grid; gap: var(--sp-3); }
.rk-crisis-meta { display: flex; flex-wrap: wrap; gap: var(--sp-2); font-size: var(--fs-caption); color: var(--fg-soft); margin-bottom: var(--sp-2); font-family: var(--mono); font-variant-numeric: tabular-nums; }
.rk-svg { width: 100%; height: auto; display: block; background: var(--paper); border: 1px solid var(--hairline); border-radius: var(--radius-sm); }
.rk-wf { display: grid; gap: 6px; }
.rk-wf-row { display: grid; grid-template-columns: 52px minmax(0, 1fr) 96px; gap: var(--sp-2); align-items: center; font-size: var(--fs-caption); }
.rk-wf-t { font-family: var(--mono); font-weight: 600; color: var(--fg); }
.rk-wf-n { font-family: var(--mono); font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
.rk-macro-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: var(--sp-2); margin-bottom: var(--sp-3); }
.rk-macro-tile { background: var(--paper); border: 1px solid var(--hairline); border-radius: var(--radius-sm); padding: var(--sp-2); display: grid; gap: 3px; }
.rk-macro-lbl { font-size: var(--fs-caption); color: var(--muted); display: flex; align-items: center; justify-content: space-between; gap: 4px; }
.rk-macro-val { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: var(--fs-body); font-weight: 700; color: var(--fg); }
.rk-macro-mv { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 11px; color: var(--fg-soft); }
.rk-dur-wrap { margin-bottom: var(--sp-3); display: grid; gap: 6px; }
.rk-stack { display: flex; height: 14px; border-radius: var(--radius-sm); overflow: hidden; border: 1px solid var(--border); background: var(--paper); }
.rk-dur-leg { display: flex; flex-wrap: wrap; gap: var(--sp-3); font-size: var(--fs-caption); color: var(--fg-soft); font-family: var(--mono); font-variant-numeric: tabular-nums; }
.rk-dot-i { display: inline-block; width: 8px; height: 8px; border-radius: var(--radius-full); margin-right: 4px; vertical-align: baseline; }
.rk-scroll { overflow: auto; max-inline-size: 100%; max-block-size: min(560px, 75vh); }
.rk-scroll .tbl { border-collapse: separate; border-spacing: 0; }
.rk-scroll thead th { position: sticky; top: 0; z-index: 2; }
.rk-scroll tbody th { position: sticky; left: 0; z-index: 1; background: var(--surface); font-weight: 600; border-right: 1px solid var(--hairline); }
.rk-scroll thead th:first-child { left: 0; z-index: 3; }
.rk-tiers { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: var(--sp-2); margin-bottom: var(--sp-3); }
.rk-tier { background: var(--paper); border: 1px solid var(--hairline); border-radius: var(--radius-sm); padding: var(--sp-2) var(--sp-3); display: grid; gap: 2px; }
.rk-tier-v { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: var(--fs-title); font-weight: 700; }
.rk-tier-s { font-size: var(--fs-caption); color: var(--muted); }
.rk-tip-btn { display: inline-flex; align-items: center; justify-content: center; width: 16px; height: 16px; padding: 0; margin-left: 3px; border: 1px solid var(--border-2); border-radius: var(--radius-full); background: var(--surface); color: var(--muted); font-family: var(--mono); font-size: 10px; font-weight: 700; line-height: 1; cursor: pointer; vertical-align: middle; }
.rk-tip-btn:hover, .rk-tip-btn:focus-visible { color: var(--accent); border-color: var(--accent); outline: none; }
.rk-tip-pop[popover] { max-width: min(300px, 88vw); padding: var(--sp-2) var(--sp-3); border: 1px solid var(--border-2); border-radius: var(--radius); background: var(--surface); color: var(--fg); font-family: var(--sans); font-size: var(--fs-caption); font-weight: 400; line-height: 1.45; text-align: left; white-space: normal; }
@supports (position-area: block-end) {
  .rk-tip-pop[popover] { inset: auto; margin: 4px 0 0; position-area: block-end span-inline-end; position-try-fallbacks: flip-block, flip-inline, flip-block flip-inline; }
}
@media (max-width: 640px) {
  .rk-bar-row { grid-template-columns: 1fr; gap: 4px; }
  .rk-bar-nums { text-align: left; grid-auto-flow: column; justify-content: start; gap: var(--sp-3); }
}
"""

_RISK_JS = """
<script>
(() => {
  const probe = document.createElement('div');
  try { probe.popover = 'hint'; } catch {}
  if (probe.popover !== 'hint') {
    document.addEventListener('beforetoggle', (e) => {
      const t = e.target;
      if (e.newState === 'open' && t && t.getAttribute('popover') === 'hint'
          && document.querySelector(`[popovertarget="${CSS.escape(t.id)}"]`)) {
        t.setAttribute('popover', 'auto');
      }
    }, true);
  }
  const tips = [...document.querySelectorAll('[interestfor]')];
  const sync = (pop) => {
    if (!pop || !pop.id) return;
    const open = pop.matches(':popover-open');
    document.querySelectorAll(`[interestfor="${CSS.escape(pop.id)}"]`)
      .forEach((btn) => btn.setAttribute('aria-expanded', open ? 'true' : 'false'));
  };
  tips.forEach((btn) => {
    const pop = document.getElementById(btn.getAttribute('interestfor'));
    if (pop) btn.setAttribute('aria-expanded', pop.matches(':popover-open') ? 'true' : 'false');
  });
  document.addEventListener('toggle', (e) => sync(e.target), true);
  if (!('interestForElement' in HTMLButtonElement.prototype)) {
    let activePop = null, timer = null;
    const hide = (p) => { try { if (p && p.matches(':popover-open')) p.hidePopover(); } catch {} };
    tips.forEach((btn) => {
      const pop = document.getElementById(btn.getAttribute('interestfor'));
      if (!pop || !pop.showPopover) return;
      const open = () => {
        clearTimeout(timer);
        if (activePop && activePop !== pop) hide(activePop);
        activePop = pop;
        try { if (!pop.matches(':popover-open')) pop.showPopover({ source: btn }); }
        catch { try { if (!pop.matches(':popover-open')) pop.showPopover(); } catch {} }
      };
      const schedClose = () => { timer = setTimeout(() => { hide(pop); if (activePop === pop) activePop = null; }, 160); };
      btn.addEventListener('pointerenter', open);
      btn.addEventListener('focus', open);
      btn.addEventListener('pointerleave', schedClose);
      btn.addEventListener('blur', schedClose);
      pop.addEventListener('pointerenter', () => clearTimeout(timer));
      pop.addEventListener('pointerleave', schedClose);
    });
  }
  document.querySelectorAll('[data-crisis-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.crisisTab;
      document.querySelectorAll('[data-crisis-tab]').forEach((b) => {
        const on = b.dataset.crisisTab === id;
        b.classList.toggle('is-on', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      document.querySelectorAll('[data-crisis-panel]').forEach((p) => {
        p.hidden = p.dataset.crisisPanel !== id;
      });
    });
  });
  document.querySelectorAll('[data-hold-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const f = btn.dataset.holdFilter;
      document.querySelectorAll('[data-hold-filter]').forEach((b) => {
        const on = b.dataset.holdFilter === f;
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      document.querySelectorAll('[data-hold-row]').forEach((tr) => {
        const sl = tr.dataset.sleeve, fl = tr.dataset.flagged === '1';
        tr.hidden = !(f === 'all' || (f === 'flagged' ? fl : sl === f));
      });
    });
  });
})();
</script>
"""


def _pct(value: float | None, signed: bool = True, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:+.{digits}f}%" if signed else f"{value:.{digits}f}%"


def _x(value: object) -> str:
    return f"{value:.1f}x" if isinstance(value, (int, float)) else "—"


def _move(value: object, unit: str) -> str:
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value:+.0f}bp" if unit == "bps" else f"{value:+.1f}%"


def _tone(label: str, tone: str) -> str:
    """A badge for an exception; a normal reading is plain text."""
    kind = _SEVERITY.get(tone, "")
    if kind not in {"warn", "bad"}:
        return f"<span class='k-state'>{escape(label)}</span>"
    return f"<span class='k-pill k-pill-{kind}'>{escape(label)}</span>"


def _empty(line: str) -> str:
    return f"<p class='k-empty'>{escape(line)}</p>"


def _grid(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """A plain table inside a box or a drawer. A cell that starts with '#' is a figure, and its
    header takes the same side."""
    if not rows:
        return _empty("None.")
    head = "".join(
        column(h, num=any(len(r) > i and r[i].startswith("#") for r in rows))
        for i, h in enumerate(headers)
    )
    body = "".join(
        "<tr>"
        + "".join(
            f"<td class='num'>{c[1:]}</td>" if c.startswith("#") else f"<td>{c}</td>" for c in r
        )
        + "</tr>"
        for r in rows
    )
    slim = " slim" if len(headers) < 4 else ""
    return (
        f"<div class='scroll'><table class='tbl dense{slim}'><thead><tr>{head}</tr></thead>"
        f"<tbody>{body}</tbody></table></div>"
    )


def _part(title: str, inner: str, *, ident: str = "", note: str = "", tip: str = "") -> str:
    """One titled section. ``note`` and ``tip`` are HTML."""
    where = f" id='{ident}'" if ident else ""
    return (
        f"<section{where}><div class='sec-head'><h2>{escape(title)}{tip}</h2>"
        f"<span class='sub'>{note}</span></div>{inner}</section>"
    )


def _h(title: str, tip: str = "") -> str:
    return f"<h3 class='rk-h'>{escape(title)}{tip}</h3>"


_ORDER = {"BREACH": 0, "WARN": 1, "OK": 2}


class _TipSeq:
    def __init__(self) -> None:
        self._n = 0

    def __call__(self, key: str, text: str | None = None) -> str:
        self._n += 1
        title, body = _TIPS.get(key, (key, text or ""))
        if text:
            body = text
        dom_id = f"rk-tip-{key}-{self._n}"
        return (
            f"<button type='button' class='rk-tip-btn' interestfor='{dom_id}' "
            f"popovertarget='{dom_id}' popovertargetaction='show' "
            f"aria-label='Explain {escape(title)}'>?</button>"
            f"<div id='{dom_id}' class='rk-tip-pop' popover='hint' role='tooltip'>"
            f"<strong>{escape(title)}</strong><br>{escape(body)}</div>"
        )


def _band(band: Mapping[str, Any], tip: _TipSeq) -> str:
    worst, powder = band["worst"], band["dry_powder_pct"]
    cells = (
        (
            "Active risk share",
            "active_risk",
            _pct(band["active_risk_pct"], False),
            f"vs {_pct(band['active_weight_pct'], False)} of weight",
        ),
        (
            "1-yr 5th pct (fat tail)",
            "fat_tail",
            _pct(band["tail_5th_pct"]),
            f"1st {_pct(band['tail_1st_pct'])}; normal 5th {_pct(band['normal_5th_pct'])}",
        ),
        (
            "Worst stress",
            "worst_stress",
            _pct(worst["book_pct"]) if worst else "—",
            f"{worst['name']}; {band['blind_spots']} blind spot(s)" if worst else "none modeled",
        ),
        (
            "$0-tax dry powder",
            "dry_powder",
            _pct(powder, False),
            "cash, sheltered & verified tax-loss" if powder is not None else "Live tracker only",
        ),
    )
    return (
        "<dl class='strip' aria-label='Risk summary'>"
        + "".join(
            tile(k, escape(v), escape(x)).replace("</dt>", f"{tip(tk)}</dt>", 1)
            for k, tk, v, x in cells
        )
        + "</dl>"
    )


_LEVEL = {"bad": "High", "warn": "Medium"}


def _queue(
    items: Sequence[Mapping[str, Any]],
    catalysts: Sequence[Mapping[str, Any]],
    held: Sequence[str],
    tip: _TipSeq,
) -> str:
    """What to look at first, one line each; a row opens how the finding comes about."""
    rows: list[str] = []
    panels: list[str] = []
    for n, item in enumerate(items):
        ident, category = f"panel-risk-{n}", str(item["category"])
        head, detail = str(item["headline"]), str(item["detail"])
        level = _LEVEL.get(str(item["severity"]))
        mark = (
            _tone(level, str(item["severity"])) if level else "<span class='k-state'>Clear</span>"
        )
        rows.append(
            f"<tr data-panel='{ident}'><td>{mark}</td>"
            f"<td><button type='button' class='row say'>{escape(head)}</button></td>"
            f"<td class='nw'>{escape(category)}</td><td>{escape(detail)}</td></tr>"
        )
        where, why = _WHY.get(category, ("", ""))
        named = next((t for t in held if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", head)), "")
        links = (
            f"<a class='k-btn k-btn-quiet k-btn-sm' href='#{where}'>Go to {escape(_JUMPS[where])}</a> "
            if where
            else ""
        ) + (
            f"<a class='k-btn k-btn-quiet k-btn-sm' href='/c/{quote(named)}'>Open {escape(named)}</a>"
            if named
            else ""
        )
        panels.append(
            side_panel(
                ident,
                f"Risk triage · {category}",
                head,
                f"<p>{mark}</p><h3>Finding</h3><p>{escape(detail)}</p>"
                + (f"<h3>How it comes about</h3><p>{escape(why)}</p>" if why else "")
                + (f"<p>{links}</p>" if links else ""),
            )
        )
    heads = [column(h) for h in ("Severity", "Finding", "Category", "Detail")]
    table = grid(heads, rows, cls="text") + "".join(panels)
    if catalysts:
        table += _h("Catalysts (90d)") + (
            "<div class='box'>"
            + _grid(
                ["Name", "Weight", "Thesis", "Catalyst"],
                [
                    [
                        escape(str(r["ticker"])),
                        "#" + _pct(r["weight_pct"], False),
                        _tone(str(r["verdict"]), str(r["verdict"])),
                        escape(str(r["catalyst"])),
                    ]
                    for r in catalysts[:5]
                ],
            )
            + "</div>"
        )
    return _part("PM Triage Queue", table, ident="triage", tip=tip("triage_queue"))


def _stress_bars(hybrid: Sequence[Mapping[str, Any]], tip: _TipSeq) -> str:
    if not hybrid:
        return _empty("No structural or macro stress scenarios available.")
    scale = max(20.0, *(max(abs(float(r["book_pct"])), float(r["offset_pct"])) for r in hybrid))
    rows: list[str] = []
    for r in hybrid:
        hit = float(r["book_pct"])
        off = float(r["offset_pct"])
        kind = str(r["kind"])
        badge = (
            f"<span class='k-chip'>STRUCTURAL{tip('structural_badge')}</span>"
            if kind == "structural"
            else f"<span class='k-chip k-chip-accent'>EMPIRICAL OLS{tip('empirical_badge')}</span>"
        )
        blind = _tone("BLIND SPOT", "bad") if r["blind_spot"] else ""
        hit_w = min(100.0, abs(min(0.0, hit)) / scale * 100)
        off_w = min(100.0, max(0.0, off) / scale * 100)
        rows.append(
            "<div class='rk-bar-row'>"
            f"<div class='rk-bar-meta'><div class='rk-bar-name'>{escape(str(r['name']))} {badge} {blind}</div>"
            f"<div class='rk-bar-sub'>{escape(str(r['hit']))} · {escape(str(r['analog']))}</div></div>"
            "<div class='rk-tracks' aria-label='Drawdown versus stabilizer cushion'>"
            f"<div class='rk-track' title='Drawdown {_pct(hit)}'><div class='rk-fill-bad' style='width:{hit_w:.1f}%'></div></div>"
            f"<div class='rk-track' title='Stabilizer cushion +{off:.1f}%'><div class='rk-fill-ok' style='width:{off_w:.1f}%'></div></div>"
            "</div>"
            f"<div class='rk-bar-nums'><span class='{'rk-neg' if hit < 0 else 'rk-pos'}'>{_pct(hit)}</span>"
            f"<span class='rk-pos'>+{off:.1f}% off</span></div></div>"
        )
    return (
        "<div class='rk-bars'>"
        + "".join(rows)
        + "</div>"
        + _empty(
            "Red bar = modeled NAV hit; green bar = cash + empirical offset cushion. Blind spot ≥ 8% hit with < 1% cushion."
        )
    )


def _crisis_svg(c: Mapping[str, Any]) -> str:
    w, h, pl, pr, pt, pb = 540, 210, 44, 14, 24, 24
    path = cast(list[tuple[str, float, float]], c.get("path") or [])
    if not c.get("available") or len(path) < 2:
        msg = escape(str(c.get("reason") or "Crisis history unavailable"))
        return (
            f"<svg class='rk-svg' viewBox='0 0 {w} {h}' role='img' aria-label='Unavailable crisis replay'>"
            f"<text x='{w // 2}' y='{h // 2}' text-anchor='middle' fill='var(--muted)' font-size='12'>{msg}</text></svg>"
        )
    vals = [0.0, *(b for _, b, _ in path), *(s for _, _, s in path)]
    lo, hi = min(vals), max(vals)
    span = max(hi - lo, 1.0)
    n = len(path) - 1

    def sx(i: int) -> float:
        return pl + (i / n) * (w - pl - pr)

    def sy(v: float) -> float:
        return pt + (hi - v) / span * (h - pt - pb)

    y0 = sy(0.0)
    book_d = " ".join(
        f"{'M' if i == 0 else 'L'}{sx(i):.1f},{sy(b):.1f}" for i, (_, b, _) in enumerate(path)
    )
    spy_d = " ".join(
        f"{'M' if i == 0 else 'L'}{sx(i):.1f},{sy(s):.1f}" for i, (_, _, s) in enumerate(path)
    )
    return (
        f"<svg class='rk-svg' viewBox='0 0 {w} {h}' role='img' aria-label='{escape(str(c['label']))} drawdown curve'>"
        f"<line x1='{pl}' y1='{y0:.1f}' x2='{w - pr}' y2='{y0:.1f}' stroke='var(--border-2)' stroke-dasharray='3 3'/>"
        f"<path d='{spy_d}' fill='none' stroke='var(--muted)' stroke-width='1.6' stroke-dasharray='5 3'/>"
        f"<path d='{book_d}' fill='none' stroke='var(--accent)' stroke-width='2.2'/>"
        f"<text x='{pl - 4}' y='{y0 + 3:.1f}' text-anchor='end' fill='var(--muted)' font-size='10' font-family='var(--mono)'>0%</text>"
        f"<text x='{pl - 4}' y='{h - pb}' text-anchor='end' fill='var(--muted)' font-size='10' font-family='var(--mono)'>{lo:.0f}%</text>"
        f"<text x='{pl}' y='14' fill='var(--accent)' font-size='10' font-family='var(--mono)'>Book {_pct(c.get('book_pct'))}</text>"
        f"<text x='{pl + 115}' y='14' fill='var(--muted)' font-size='10' font-family='var(--mono)'>SPY {_pct(c.get('spy_pct'))} (dashed)</text>"
        f"<text x='{pl}' y='{h - 6}' fill='var(--muted)' font-size='10' font-family='var(--mono)'>{escape(path[0][0])}</text>"
        f"<text x='{w - pr}' y='{h - 6}' text-anchor='end' fill='var(--muted)' font-size='10' font-family='var(--mono)'>{escape(path[-1][0])}</text>"
        "</svg>"
    )


def _crisis_lab(crises: Sequence[Mapping[str, Any]]) -> str:
    if not crises:
        return _empty("No crisis windows configured.")
    default_id = next((str(c["id"]) for c in crises if c.get("available")), str(crises[0]["id"]))
    tabs = "".join(
        f"<button type='button' class='k-chip k-chip-btn k-chip-tab{' is-on' if c['id'] == default_id else ''}' "
        f"data-crisis-tab='{escape(str(c['id']))}' aria-pressed='{'true' if c['id'] == default_id else 'false'}'>"
        f"{escape(str(c['label']))}</button>"
        for c in crises
    )
    panels: list[str] = []
    for c in crises:
        cid = str(c["id"])
        legs = cast(list[dict[str, Any]], c.get("legs") or c.get("worst") or [])[:9]
        max_hit = max(1.0, *(abs(float(lg["nav_pct"])) for lg in legs)) if legs else 1.0
        wf = (
            "<div class='rk-wf'>"
            + "".join(
                f"<div class='rk-wf-row'><span class='rk-wf-t'>{escape(str(lg['ticker']))}</span>"
                f"<div class='rk-track'><div class='{'rk-fill-ok' if lg['nav_pct'] >= 0 else 'rk-fill-bad'}' "
                f"style='width:{min(100.0, abs(float(lg['nav_pct'])) / max_hit * 100):.1f}%'></div></div>"
                f"<span class='rk-wf-n {'rk-pos' if lg['nav_pct'] >= 0 else 'rk-neg'}'>"
                f"{lg['nav_pct']:+.2f}% ({lg['return_pct']:+.0f}%)</span></div>"
                for lg in legs
            )
            + "</div>"
            if c.get("available") and legs
            else _empty(str(c.get("reason") or "Holding breakdown unavailable."))
        )
        meta = (
            f"<span>{escape(str(c['start']))} → {escape(str(c['end']))}</span>"
            f"<span>Book {_pct(c.get('book_pct'))}</span>"
            + (
                f"<span>Trough {_pct(c.get('trough_pct'))}</span>"
                if c.get("trough_pct") is not None
                else ""
            )
            + f"<span>SPY {_pct(c.get('spy_pct'))}</span>"
            f"<span>QQQ {_pct(c.get('qqq_pct'))}</span>"
            + (f"<span>Spread {c['spread_bps']:+d}bp</span>" if c.get("available") else "")
            + f"<span>Cov {_pct(c.get('coverage_pct'), False)}"
            + (
                f" (direct {_pct(c.get('direct_weight_pct'), False)}, proxy {_pct(c.get('proxy_weight_pct'), False)})"
                if c.get("proxy_weight_pct")
                else ""
            )
            + "</span>"
        )
        panels.append(
            f"<div data-crisis-panel='{escape(cid)}'{' hidden' if cid != default_id else ''}>"
            f"<div class='rk-crisis-meta'>{meta}</div>"
            f"<div class='rk-crisis-grid'><div>{_crisis_svg(c)}</div>"
            f"<div><span class='k-label'>Crisis drawdown breakdown by holding</span>{wf}</div>"
            "</div></div>"
        )
    return (
        f"<div class='rk-tabs' role='group' aria-label='Crisis windows'>{tabs}</div>"
        f"{''.join(panels)}"
    )


def _macro_regime(reg: Mapping[str, Any], macro: Mapping[str, Any], tip: _TipSeq) -> str:
    pills = " · ".join(
        _tone(f"{lbl}: {str(val).replace('_', ' ')}", _REGIME_TONE.get(str(val), ""))
        for lbl, val in (
            ("Factor", reg["factor_regime"]),
            ("VIX curve", reg["vix_curve"]),
            ("Credit", reg["credit"]),
        )
    )
    tiles = "".join(
        "<div class='rk-macro-tile'>"
        f"<div class='rk-macro-lbl'><span>{escape(str(r['label']))}</span>{tip('macro_tile')}</div>"
        f"<div class='rk-macro-val'>{format(r['value'], '.2f') if r['value'] is not None else '—'}</div>"
        f"<div class='rk-macro-mv'>1W {_move(r.get('1w'), r['unit'])} · 1M {_move(r.get('1m'), r['unit'])} · 3M {_move(r.get('3m'), r['unit'])}</div>"
        "</div>"
        for r in reg["strip"]
    )
    shocks = _grid(
        ["Scenario", "Book", "Modeled", "Detractors", "Offsets"],
        [
            [
                escape(str(m["title"])),
                "#" + _pct(m["book_pct"], True, 2),
                "#" + _pct(m["modeled_weight_pct"], False),
                escape(", ".join(f"{i['ticker']} {i['book_pct']:+.2f}%" for i in m["detractors"])),
                escape(", ".join(f"{i['ticker']} {i['book_pct']:+.2f}%" for i in m["offsets"])),
            ]
            for m in macro["scenarios"]
        ],
    )
    tech = _grid(
        ["Index / fund", "Held", "Trend", "vs 50d", "vs 200d", "52w DD", "RSI 14"],
        [
            [
                escape(
                    str(
                        r["ticker"]
                        if r["label"] == r["ticker"]
                        else f"{r['ticker']} · {r['label']}"
                    )
                ),
                "#" + (_pct(r["held_pct"], False) if r.get("held_pct") else "—"),
                escape(str(r.get("trend") or "—").replace("_", " ")),
                "#" + _pct(r.get("vs_50d_pct")),
                "#" + _pct(r.get("vs_200d_pct")),
                "#" + _pct(r.get("drawdown_52w_pct")),
                "#" + (f"{r['rsi_14']:.0f}" if r.get("rsi_14") is not None else "—"),
            ]
            for r in reg.get("technical", [])
        ],
    )
    return f"<p class='note'>{pills}</p>" + drawer(
        "Diagnostics",
        "Macro regime, OLS scenarios &amp; index technicals",
        f"<div class='rk-macro-grid'>{tiles}</div>{_empty(str(reg['summary']))}{shocks}{tech}",
    )


def _dcf_flags(flags: Mapping[str, Sequence[str]]) -> str:
    """The names a DCF reading leaves out, and those it counts with a warning."""
    said: list[str] = []
    if out := flags["unreviewed"]:
        said.append(f"Left out, DCF not reviewed: {', '.join(out)}.")
    if warned := flags["cannot_judge"]:
        said.append(
            f"Warning, no current price to judge the DCF (counted at the run's own price): "
            f"{', '.join(warned)}."
        )
    return _empty(" ".join(said)) if said else ""


def _clusters(got: Mapping[str, Any], cites: Callable[[str], str], tip: _TipSeq) -> str:
    share, groups = got["risk_share"], got["clusters"]
    look, geo, dd, mos = (
        got["look_through"],
        got["geography"],
        got["down_days"],
        got["margin_of_safety"],
    )
    if share["available"]:
        top_rs = share["rows"][:10]
        mx = max(10.0, *(max(float(r["weight_pct"]), float(r["risk_share_pct"])) for r in top_rs))
        rs_bars = (
            "<div class='rk-bars'>"
            + "".join(
                "<div class='rk-bar-row'>"
                f"<div class='rk-bar-meta'><div class='rk-bar-name mono'>{escape(str(r['ticker']))}</div>"
                f"<div class='rk-bar-sub'>Corr {r['corr_to_book']:.2f} · Marg vol {_pct(r['marginal_vol_pct'], False)}</div></div>"
                "<div class='rk-tracks'>"
                f"<div class='rk-track' title='Risk share {_pct(r['risk_share_pct'], False)}'><div class='rk-fill-acc' style='width:{min(100.0, float(r['risk_share_pct']) / mx * 100):.1f}%'></div></div>"
                f"<div class='rk-track' title='Weight {_pct(r['weight_pct'], False)}'><div class='rk-fill-mut' style='width:{min(100.0, float(r['weight_pct']) / mx * 100):.1f}%'></div></div>"
                "</div>"
                f"<div class='rk-bar-nums'><span>{_pct(r['risk_share_pct'], False)} risk</span>"
                f"<span class='rk-bar-sub'>{_pct(r['weight_pct'], False)} wt</span></div></div>"
                for r in top_rs
            )
            + "</div>"
            + _empty(
                f"Book vol {_pct(share['book_vol_pct'], False)}, Ledoit-Wolf shrinkage {share['shrinkage']:.2f} ({share['observations']}d to {share['prices_through']})."
            )
        )
    else:
        rs_bars = _empty(str(share["reason"]))

    cl_tbl = _grid(
        ["Cluster", "Wt", "Bear NAV", "Members"],
        [
            [
                escape(str(g["cluster"])),
                "#" + _pct(g["weight_pct"], False),
                "#" + _pct(g["bear_nav_pct"]),
                escape(
                    ", ".join(
                        f"{t} (DCF not reviewed)" if t in g["unreviewed"] else t
                        for t, _ in g["members"]
                    )
                ),
            ]
            for g in groups
        ],
    )
    active = mos["active"]
    passive_rows = [
        [
            f"{escape(str(r['label']))} {cites(str(r['cite'] or ''))}",
            "#" + _pct(r["held_pct"], False),
            "#"
            + (
                f"{r['pe']:.1f} {'fwd' if r['basis'] == 'forward_pe' else 'ttm'}"
                if r["pe"]
                else "—"
            ),
            "#" + _pct(r["ey_pct"], False, 2),
            "#" + _pct(r["erp_pct"], True, 2),
            "#" + _pct(r["real_erp_pct"], True, 2),
        ]
        for r in mos["passive"]
    ]
    passive_rows.append(
        [
            "Active book: weighted DCF expected upside "
            + cites(" ".join(u["cite"] for u in active["names"].values())),
            "#" + _pct(active["weight_pct"], False),
            f"modeled {_pct(active['modeled_pct'], False)}",
            "#" + _pct(active["expected_upside_pct"]),
            f"#vs SPY EY {_pct(active['spread_vs_spy_ey_pp'], True, 2)}",
            f"#bear {_pct(active['bear_pct'])}",
        ]
    )
    rates = (
        f"10-year {_pct(mos['us_10y_pct'], False, 2)}, TIPS {_pct(mos['tips_10y_pct'], False, 2)}, "
        f"cash real yield {_pct(mos['cash_real_yield_pct'], True, 2)}."
    )
    through = _grid(
        ["Name", "Direct", "Via ETFs"],
        [
            [
                escape(str(r["ticker"])),
                "#" + _pct(r["direct_pct"], False, 2),
                "#" + _pct(r["via_etf_pct"], False, 2),
            ]
            for r in look["overlap"]
        ],
    )
    geo_line = (
        "Revenue area: "
        + (", ".join(f"{k} {v:.1f}%" for k, v in geo["shares_pct"].items()) or "none")
        + " · Currency: "
        + (", ".join(f"{k} {v:.1f}%" for k, v in geo["currencies_pct"].items()) or "none")
    )
    down = (
        _grid(
            ["", *dd["tickers"]],
            [
                [escape(str(t)), *(f"#{v:.2f}" for v in row)]
                for t, row in zip(dd["tickers"], dd["matrix"], strict=True)
            ],
        )
        if dd["available"]
        else _empty(str(dd["reason"]))
    )
    left = f"<div class='box pad'>{rs_bars}{_h('Failure-Mode Clusters')}{cl_tbl}</div>"
    right = (
        f"<div class='box pad'>{_h('Geography and currency')}{_empty(geo_line)}"
        f"{_h('ETF look-through')}{through}{_h('Margin of safety')}{_empty(rates)}"
        f"{_grid(['Sleeve', 'Held', 'P/E', 'EY', 'ERP vs 10y', 'Real ERP'], passive_rows)}{_dcf_flags(active['dcf_flags'])}</div>"
        f"{drawer('Diagnostics', 'Down-day correlation matrix (worst 10% SPY days)', down)}"
    )
    return (
        "<section class='two' id='clusters'>"
        + _part("Risk Share vs Weight", left, tip=tip("risk_share"))
        + _part("Exposure & Margin of Safety", right)
        + "</section>"
    )


def _holdings(
    got: Mapping[str, Any],
    holding_link: Callable[[str], str],
    cites: Callable[[str], str],
    tip: _TipSeq,
) -> str:
    dur = got["duration"]
    t = dur["tiers_pct"]
    segs = (
        (">25x High Dur", float(t["gt_25x"]), "var(--bad)"),
        ("15-25x Core", float(t["15_25x"]), "var(--warn)"),
        ("<15x Value", float(t["lt_15x"]), "var(--ok)"),
        ("Cash 0-dur", float(t["cash"]), "var(--muted)"),
    )
    total = max(1.0, sum(v for _, v, _ in segs))
    bar = "".join(
        f"<div style='width:{v / total * 100:.1f}%;background:{col}' title='{escape(lbl)}: {v:.1f}%'></div>"
        for lbl, v, col in segs
        if v > 0
    )
    leg = "".join(
        f"<span><i class='rk-dot-i' style='background:{col}'></i>{escape(lbl)} {v:.1f}%</span>"
        for lbl, v, col in segs
    )
    dur_strip = (
        "<div class='rk-dur-wrap'>"
        f"<span class='k-label'>Equity Duration Mix{tip('equity_duration')}</span>"
        f"<div class='rk-stack' role='img' aria-label='Equity duration buckets'>{bar}</div>"
        f"<div class='rk-dur-leg'>{leg}</div>"
        + _empty(
            f"Book harmonic P/E {_x(dur['book_pe'])}, active {_x(dur['active_pe'])}, median PEG {_x(dur['median_peg'])}; "
            f"-5x P/E shock on >25x tier: {_pct(dur['pe_compression_pct'])} NAV."
        )
        + "</div>"
    )
    tri_map = {str(h["ticker"]): h for h in got["triage"]}
    rs_map = {
        str(r["ticker"]): float(r["risk_share_pct"]) for r in got["risk_share"].get("rows", [])
    }
    counts = {"all": 0, "active": 0, "passive": 0, "cash": 0, "flagged": 0}
    tr_html: list[str] = []
    for row in dur["rows"]:
        tk, sl = str(row["ticker"]), str(row["sleeve"])
        h = tri_map.get(tk)
        flagged = bool(h and (h["reasons"] or h["verdict"] in ("BREACH", "WARN")))
        counts["all"] += 1
        if sl in counts:
            counts[sl] += 1
        if flagged:
            counts["flagged"] += 1
        rs = rs_map.get(tk)
        pctl = f" ({h['percentile']:.0f}th)" if h and h.get("percentile") is not None else ""
        prim = (
            f"{row['metric']} {_x(row['value'])}{pctl}"
            if row["value"] is not None
            else str(row["metric"])
        )
        thesis_cell = (
            _tone(str(h["verdict"]), str(h["verdict"]))
            + (
                f" <span class='rk-bar-sub'>{h['broken']}B/{h['watch']}W</span>"
                if h["broken"] or h["watch"]
                else ""
            )
            if h
            else "—"
        )
        zone_cell = (
            escape(str(h["zone"]).replace("_", " "))
            + (
                f" <span class='mono'>({h['gap_pp']:+.1f}pp)</span>"
                if h["gap_pp"] is not None
                else ""
            )
            if h
            else "—"
        )
        name_cell = holding_link(tk) if sl == "active" else escape(tk)
        opens = f" data-href='/c/{quote(tk)}'" if "href=" in name_cell else ""
        figures = "".join(
            f"<td class='num' data-v='{'' if value is None else value}'>{shown}</td>"
            for value, shown in (
                (row["weight_pct"], _pct(row["weight_pct"], False)),
                (rs, _pct(rs, False)),
                (row["value"], escape(prim)),
                (row["forward_pe"], _x(row["forward_pe"])),
                (row["peg"], _x(row["peg"])),
                (row["ev_to_fcf"], _x(row["ev_to_fcf"])),
                (
                    row["base_pct"],
                    "not reviewed" if row["dcf_unreviewed"] else _pct(row["base_pct"], True, 0),
                ),
            )
        )
        rank = _ORDER.get(str(h["verdict"]), 3) if h else ""
        days = h["catalyst_days"] if h and h["catalyst_days"] is not None else ""
        gap = h["gap_pp"] if h and h["gap_pp"] is not None else ""
        why = escape("; ".join(h["reasons"])) if h else ""
        tr_html.append(
            f"<tr data-hold-row data-sleeve='{escape(sl)}' data-flagged='{'1' if flagged else '0'}'{opens}>"
            f"<th scope='row' data-v='{escape(tk)}'>{name_cell}</th>"
            f"<td>{escape(sl)}</td>{figures}"
            f"<td>{escape(str(h['priced_in'] or '—')) if h else '—'}</td>"
            f"<td class='nw' data-v='{rank}'>{thesis_cell}</td>"
            f"<td class='nw' data-v='{gap}'>{zone_cell}</td>"
            f"<td class='nw' data-v='{days}'>{escape(str(h['catalyst'] or '—')) if h else '—'}</td>"
            f"<td data-v='{why}'>{why or '—'} {cites(str(row['cite'] or ''))}</td>"
            "</tr>"
        )
    pills = "".join(
        "<button type='button' class='k-btn k-btn-quiet k-btn-sm' "
        f"data-hold-filter='{k}' aria-pressed='{'true' if k == 'all' else 'false'}'>"
        f"{lbl} ({counts[k]})</button>"
        for k, lbl in (
            ("all", "All"),
            ("active", "Active"),
            ("passive", "ETFs"),
            ("cash", "Cash"),
            ("flagged", "Flagged"),
        )
    )
    heads = "".join(
        column(name, num=num, sort=True, first="descending" if name == "Weight" else "").replace(
            "</button>", f"</button>{tip(key) if key else ''}", 1
        )
        for name, num, key in (
            ("Name", False, ""),
            ("Sleeve", False, ""),
            ("Weight", True, ""),
            ("Risk share", True, "risk_share"),
            ("Primary", True, ""),
            ("Fwd P/E", True, ""),
            ("PEG", True, ""),
            ("EV/FCF", True, ""),
            ("DCF base", True, ""),
            ("Priced in", False, "priced_in"),
            ("Thesis", False, "thesis_col"),
            ("Zone / intent", False, "zone_col"),
            ("Catalyst", False, ""),
            ("Flags", False, ""),
        )
    )
    table = (
        "<div tabindex='0' role='region' aria-label='All portfolio holdings' class='box rk-scroll'>"
        f"<table class='tbl dense' data-sort><thead><tr>{heads}</tr></thead>"
        f"<tbody>{''.join(tr_html)}</tbody></table></div>"
        if tr_html
        else _empty("No holdings stored.")
    )
    return _part(
        "All Portfolio Holdings",
        f"<div class='box pad rk-dur'>{dur_strip}</div>"
        f"<div class='filter-bar'><div data-hold-filters role='group' aria-label='Filter holdings'>{pills}</div></div>"
        f"{table}",
        ident="holdings",
    )


def _tax(tax: Mapping[str, Any]) -> str:
    if not tax.get("available"):
        reason = str(tax.get("reason") or "no reason given")
        offline = reason.startswith("tracker unreachable")
        # Lot data stays in the tracker: an unread tracker says nothing about cost basis.
        why = TAX_OFFLINE if offline else reason
        return f"<div class='box pad'>{_empty(f'Tax funding ladder unavailable. {why}.')}</div>" + (
            drawer("Technical details", "Why it was not read", f"<p>{escape(reason)}</p>")
            if offline
            else ""
        )
    tiers = cast(dict[str, list[dict[str, Any]]], tax.get("tiers") or {})

    def wt(key: str) -> float:
        return sum(float(i["weight_pct"]) for i in tiers.get(key, []))

    sh_wt = sum(
        float(i["weight_pct"]) * float(i.get("sheltered_share") or 0.0)
        for i in tiers.get("sheltered", [])
    )
    summary = (
        ("1 · Cash", f"{wt('cash'):.1f}%", "$0 / $1k raised"),
        ("2 · Sheltered", f"{sh_wt:.1f}%", "$0 / $1k (IRA/Roth)"),
        ("3 · Tax-loss", f"{wt('tax_loss'):.1f}%", "$0 / $1k verified"),
        (
            "4 · Taxable gain",
            f"{wt('low_friction'):.1f}%",
            f"{len(tiers.get('low_friction', []))} holding(s)",
        ),
        ("Quarantined", f"{wt('unverified'):.1f}%", "TAX UNVERIFIED (never $0)"),
    )
    cards = "".join(
        f"<div class='rk-tier'><span class='k-label'>{escape(k)}</span>"
        f"<span class='rk-tier-v'>{escape(v)}</span><span class='rk-tier-s'>{escape(s)}</span></div>"
        for k, v, s in summary
    )
    unv_alert = (
        "<div class='k-well k-well-bad' style='margin-bottom:var(--sp-2)'>"
        f"<strong>Quarantined unverified tax basis ({wt('unverified'):.1f}% of book):</strong> "
        f"{escape(', '.join(i['ticker'] for i in tiers['unverified']))}. "
        "Missing cost basis or FIFO lots — never assume $0 tax before trimming.</div>"
        if tiers.get("unverified")
        else ""
    )
    rows: list[list[str]] = []
    for tier_key in ("cash", "sheltered", "tax_loss", "low_friction", "wait_for_lt", "unverified"):
        for i in tiers.get(tier_key, []):
            p1k = i.get("per_1k")
            if i.get("unverified") or p1k is None:
                cost_cell = _tone("TAX UNVERIFIED", "bad")
                hurdle_cell = "—"
            else:
                lo, hi = float(p1k[0]), float(p1k[1])
                cost_cell = f"#${lo:.0f}" if abs(hi - lo) < 1.0 else f"#${lo:.0f}-${hi:.0f}"
                hurdle_cell = (
                    f"#{lo * 10:.0f}bp" if abs(hi - lo) < 1.0 else f"#{lo * 10:.0f}-{hi * 10:.0f}bp"
                )
            notes = "; ".join(
                [*i.get("reasons", []), *(["wash-sale risk"] if i.get("wash_sale_risk") else [])]
            )
            rows.append(
                [
                    escape(str(i["ticker"])),
                    escape(tier_key.replace("_", " ")),
                    "#" + _pct(i["weight_pct"], False),
                    "#"
                    + (_pct(i["trim_fraction"] * 100, False, 0) if "trim_fraction" in i else "—"),
                    cost_cell,
                    hurdle_cell,
                    "#" + (str(i["days_until_lt"]) if i.get("days_until_lt") is not None else "—"),
                    escape(notes or "—"),
                ]
            )
    detail_tbl = _grid(
        ["Name", "Tier", "Weight", "Trim", "Tax / $1k", "Hurdle", "Days LT", "Notes"], rows
    )
    fold = (
        "<details class='rk-details'><summary>Per-holding tax friction details "
        f"({len(rows)} row(s))</summary>{detail_tbl}</details>"
    )
    warn = _tone("default tax rates", "warn") if tax.get("profile_default") else ""
    return (
        f"<div class='box pad'>{warn}<div class='rk-tiers'>{cards}</div>{unv_alert}"
        f"{_empty(str(tax['profile']) + ' ' + ' '.join(tax.get('notes', [])))}</div>"
        f"{pinned_drawer('Supporting data', fold)}"
    )


def render(
    store: KernelStore,
    root: Path,
    query: dict[str, str],
    *,
    page: Callable[..., str],
    mast: Callable[[str, str], str],
    holding_link: Callable[[str], str],
    cites: Callable[[str], str],
    what_if_block: Callable[[KernelStore, str, str, str, str], str],
) -> str:
    """The ``/risk`` page. ``page`` takes the title and the body, ``fluid`` and ``secbar``."""
    day = dt.date.today().isoformat()
    got = risk.report(store, day, root, tracker=os.environ.get("PORTFOLIO_TRACKER_URL"))
    tip = _TipSeq()
    chips = "".join(
        f"<span class='k-chip'>{escape(k)} {_pct(v, False)}</span>"
        for k, v in got["sleeves"].items()
    )
    nav = got["weight_basis"]["gross_long_nav_pct"]
    if abs(nav - 100.0) >= 0.05:
        chips += f"<span class='k-chip'>weights are shares of gross longs, {nav:.1f}% of NAV</span>"
    rot = got["rotation"]
    weak = _grid(
        ["Weakest held", "Weight", "Case", "DCF base"],
        [
            [
                escape(str(r["ticker"])),
                "#" + _pct(r["weight_pct"], False),
                escape(str(r["case"] or "no verdict")),
                "#"
                + (
                    _pct(r["upside"]["base_pct"])
                    if r["upside"]
                    else "not reviewed"
                    if r["ticker"] in rot["dcf_flags"]["unreviewed"]
                    else "no DCF"
                ),
            ]
            for r in rot["weakest"]
        ],
    )
    best = _grid(
        ["Best unheld", "List", "Expected", "Bear", "Bull", ""],
        [
            [
                escape(str(r["ticker"])),
                escape(str(r["list"])),
                "#" + _pct(r["upside"]["expected_pct"]),
                "#" + _pct(r["upside"]["bear_pct"]),
                "#" + _pct(r["upside"]["bull_pct"]),
                cites(str(r["upside"]["cite"])),
            ]
            for r in rot["best_unheld"]
        ],
    )
    ticker, raw_weight = query.get("t", "").strip().upper(), query.get("w", "5")
    funding = query.get("f", "new_cash") if query.get("f") in risk.FUNDING else "new_cash"
    funds = "".join(
        f"<option value='{k}'{' selected' if k == funding else ''}>{k.replace('_', ' ')}</option>"
        for k in risk.FUNDING
    )
    options = "".join(
        f"<option value='{w}'{' selected' if str(w) == raw_weight else ''}>{w}%</option>"
        for w in risk.WHAT_IF_PRESETS
    )
    what_if = _part(
        "Quick What-If",
        "<div class='box pad'><form class='rk-wi' method='get' action='/risk#whatif'>"
        f"<input name='t' placeholder='Ticker' aria-label='Ticker' value='{escape(ticker)}' required>"
        f"<select name='w' aria-label='Weight'>{options}</select>"
        f"<select name='f' aria-label='Funding'>{funds}</select>"
        "<button class='k-btn k-btn-primary k-btn-sm'>What if</button></form>"
        + (
            f"<div class='rk-result'>{what_if_block(store, ticker, raw_weight, day, funding)}</div>"
            if ticker
            else ""
        )
        + "</div>",
        ident="whatif",
    )
    regimes = (
        "<section class='two' id='regimes'>"
        + _part(
            "Historical Crisis Reality Check (Book vs SPY)",
            f"<div class='box pad'>{_crisis_lab(got['crises'])}</div>",
            tip=tip("crisis_replay"),
        )
        + _part(
            "Forward Structural & Empirical Shocks",
            f"<div class='box pad'>{_stress_bars(got['stresses']['hybrid'], tip)}</div>"
            f"{_macro_regime(got['regime'], got['macro'], tip)}",
        )
        + "</section>"
    )
    tabs = "".join(
        f"<button type='button' role='tab' id='tab-{key}' data-tab='{key}' aria-controls='{key}' "
        f"aria-selected='{'true' if key == 'rot-held' else 'false'}'>{label}</button>"
        for key, label in (("rot-held", "Weakest Held"), ("rot-unheld", "Best Unheld"))
    )
    rotations = (
        "<section><div class='sec-head'><h2>Rotation candidates</h2>"
        f"<div class='tabs end' role='tablist' aria-label='Rotation candidates'>{tabs}</div></div>"
        "<div class='box'><div id='rot-held' role='tabpanel' data-tab-panel='rot-held' "
        f"aria-labelledby='tab-rot-held'>{weak}</div><div id='rot-unheld' role='tabpanel' "
        f"data-tab-panel='rot-unheld' aria-labelledby='tab-rot-unheld' hidden>{best}{_dcf_flags(rot['dcf_flags'])}</div></div></section>"
    )
    funding_part = (
        "<section class='two' id='funding'>"
        + _part("Normalized Tax Funding Order", _tax(got["tax"]), tip=tip("tax_order"))
        + rotations
        + "</section>"
    )
    held = [str(h["ticker"]) for h in got["triage"]]
    body = (
        f"<style>{_RISK_CSS}</style><section id='summary'>"
        + mast("Positioning & risk", f"Weights as of {got['as_of'] or 'none'}")
        + _band(got["band"], tip)
        + f"<div class='rk-chips'>{chips}</div></section>"
        + _queue(got["queue"], got["catalysts"], held, tip)
        + regimes
        + _clusters(got, cites, tip)
        + what_if
        + funding_part
        + _holdings(got, holding_link, cites, tip)
        + _RISK_JS
    )
    bar = (
        ("#summary", "Summary"),
        ("#triage", f"Triage ({len(got['queue'])})"),
        *((f"#{ident}", label) for ident, label in _JUMPS.items()),
    )
    return page("Risk", body, fluid=True, secbar=bar)
