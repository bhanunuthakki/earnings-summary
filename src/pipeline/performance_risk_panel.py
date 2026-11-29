"""Read-only composition for the unified Performance & Risk destination.

The page owns destination composition only.  Performance, posture, allocation,
and risk calculations remain in their established modules so their provenance
and degradation behavior cannot drift between surfaces.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from decimal import Decimal
from html import escape
from pathlib import Path
from urllib.parse import urlencode

from integrations.portfolio_allocation import (
    PortfolioAllocationBucket,
    PortfolioAllocationBuckets,
    PortfolioAllocationProjection,
    fetch_portfolio_allocation,
)
from integrations.portfolio_tracker_client import (
    LivePortfolio,
    LiveTransaction,
    PolicyMix,
    PortfolioAnalytics,
    fetch_live_portfolio,
    fetch_transaction_history,
)
from pipeline.console_scaffold import render_console
from pipeline.portfolio_decision_support import render_portfolio_posture_section
from pipeline.portfolio_panel import render_portfolio_panel, render_weekly_portfolio_values
from ui.app_styles import portfolio_css
from ui.panel import panel_empty, panel_section

_LOG = logging.getLogger(__name__)
_POLICY_TICKERS: tuple[str, ...] = ("QQQ", "SGOV", "VTI", "VWO")

_TABS: tuple[tuple[str, str, str], ...] = (
    ("thesis", "Theses", "thesis"),
    ("collisions", "Collisions", "collisions"),
    ("bets", "Bets", "bets"),
    ("exposure", "Exposure", "exposure"),
    ("drawdown", "Drawdown", "drawdown"),
    ("correlation", "Correlation", "correlation"),
    ("tail", "Tail", "tail"),
)

_TABS_JS = """
<script>
(function () {
  var reads = new WeakMap();
  function load(panel) {
    if (!panel || panel.dataset.loaded === '1') return;
    panel.dataset.loaded = '1';
    var controller = new AbortController();
    reads.set(panel, controller);
    var timer = window.setTimeout(function () { controller.abort(); }, 45000);
    panel.setAttribute('aria-busy', 'true');
    (window.uiFetch || fetch)(panel.dataset.src, {signal: controller.signal, timeoutMs: 45000}).then(function (response) {
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return response.text();
    }).then(function (html) {
      if (!panel.isConnected || reads.get(panel) !== controller || panel.hidden) return;
      panel.innerHTML = html;
      var scripts = panel.querySelectorAll('script');
      for (var i = 0; i < scripts.length; i++) {
        var old = scripts[i]; var script = document.createElement('script');
        if (old.src) script.src = old.src; else script.textContent = old.textContent;
        old.parentNode.replaceChild(script, old);
      }
    }).catch(function () {
      if (reads.get(panel) !== controller || !panel.isConnected) return;
      panel.dataset.loaded = '';
      panel.innerHTML = '<p class="muted" role="status">Risk view unavailable — select the tab to retry.</p>';
    }).finally(function () {
      window.clearTimeout(timer);
      if (reads.get(panel) === controller) {
        reads.delete(panel);
        panel.removeAttribute('aria-busy');
      }
    });
  }
  function activate(root, key, focus) {
    var tabs = root.querySelectorAll('[data-pr-tab]');
    var panels = root.querySelectorAll('[data-pr-panel]');
    for (var i = 0; i < tabs.length; i++) {
      var active = tabs[i].dataset.prTab === key;
      tabs[i].setAttribute('aria-selected', active ? 'true' : 'false');
      tabs[i].tabIndex = active ? 0 : -1;
      if (active && focus) tabs[i].focus();
    }
    for (var j = 0; j < panels.length; j++) {
      var shown = panels[j].dataset.prPanel === key;
      panels[j].hidden = !shown;
      if (!shown && reads.has(panels[j])) {
        reads.get(panels[j]).abort(); reads.delete(panels[j]);
        panels[j].dataset.loaded = ''; panels[j].removeAttribute('aria-busy');
      }
      if (shown) load(panels[j]);
    }
  }
  var roots = document.querySelectorAll('[data-performance-risk-tabs]');
  for (var r = 0; r < roots.length; r++) {
    (function (root) {
      root.addEventListener('click', function (event) {
        var tab = event.target.closest('[data-pr-tab]');
        if (tab) activate(root, tab.dataset.prTab, false);
      });
      root.addEventListener('keydown', function (event) {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        var tabs = Array.prototype.slice.call(root.querySelectorAll('[data-pr-tab]'));
        var index = tabs.indexOf(document.activeElement);
        if (index < 0) return;
        event.preventDefault();
        if (event.key === 'Home') index = 0;
        else if (event.key === 'End') index = tabs.length - 1;
        else index = (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
        activate(root, tabs[index].dataset.prTab, true);
      });
      activate(root, 'correlation', false);
    })(roots[r]);
  }
})();
</script>
""".strip()

_POLICY_EDITOR_JS = """
<script>
(function () {
  function wire(root) {
    if (!root || root.dataset.wired === '1') return;
    root.dataset.wired = '1';
    var form = root.querySelector('[data-policy-form]');
    var status = root.querySelector('[data-policy-status]');
    if (!form || !status) return;
    function say(message, tone) {
      status.textContent = message;
      status.dataset.tone = tone || 'neutral';
    }
    var refreshController = null;
    var refreshVersion = 0;
    var receiptTimer = null;
    function visible() {
      return root.isConnected && !document.hidden && !root.closest('[hidden], [aria-hidden="true"]');
    }
    var wasHidden = !visible();
    function stopHiddenRead() {
      var hidden = !visible();
      var resumed = wasHidden && !hidden;
      wasHidden = hidden;
      if (hidden && receiptTimer) {
        window.clearTimeout(receiptTimer); receiptTimer = null;
      }
      if (hidden && refreshController) {
        refreshVersion += 1;
        refreshController.abort(); refreshController = null;
      }
      if (!root.isConnected) {
        if (receiptTimer) window.clearTimeout(receiptTimer);
        lifecycle.disconnect(); document.removeEventListener('visibilitychange', stopHiddenRead);
      }
      if (resumed) checkReceipt();
    }
    var lifecycle = new MutationObserver(stopHiddenRead);
    lifecycle.observe(document.body, {childList: true, subtree: true, attributes: true, attributeFilter: ['hidden', 'aria-hidden']});
    document.addEventListener('visibilitychange', stopHiddenRead);
    function refreshPanel() {
      if (!visible()) return;
      var section = root.closest('[data-console-endpoint]');
      var target = section || root.closest('#workOsPerformanceMount') || root.parentElement;
      if (!target) { say('Fresh policy read is ready; refresh this panel to display it.', 'error'); return; }
      var endpoint = section ? section.dataset.consoleEndpoint : '/api/panel/performance_risk';
      var version = ++refreshVersion;
      if (refreshController) refreshController.abort();
      var controller = new AbortController(); refreshController = controller;
      var timer = window.setTimeout(function () { controller.abort(); }, 45000);
      (window.uiFetch || fetch)(endpoint, {signal: controller.signal, timeoutMs: 45000}).then(function (response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.text();
      }).then(function (html) {
        if (version !== refreshVersion || !visible()) return;
        target.innerHTML = html;
      var scripts = target.querySelectorAll('script');
      for (var i = 0; i < scripts.length; i++) {
        var old = scripts[i]; var script = document.createElement('script');
        if (old.src) script.src = old.src; else script.textContent = old.textContent;
        old.parentNode.replaceChild(script, old);
      }
      }).catch(function () {
        if (version !== refreshVersion || !visible()) return;
        say('Could not complete the fresh policy read. The confirmed chart and mix are unchanged.', 'error');
      }).finally(function () {
        window.clearTimeout(timer);
        if (refreshController === controller) refreshController = null;
      });
    }
    function checkReceipt() {
      var raw = window.sessionStorage.getItem('bha79-policy-receipt');
      if (!raw) return;
      var receipt;
      try { receipt = JSON.parse(raw); } catch (_) { window.sessionStorage.removeItem('bha79-policy-receipt'); return; }
      var revision = Number(root.dataset.policyRevision);
      if (root.dataset.recomputationStatus === 'current' && Number.isFinite(revision) && revision >= receipt.revision) {
        window.sessionStorage.removeItem('bha79-policy-receipt');
        say('Policy mix is current at revision ' + revision + '.', 'success');
        return;
      }
      if (receipt.attempts >= 8) {
        say('Receipt accepted; benchmark recomputation is still pending. Refresh the panel to check again.', 'pending');
        return;
      }
      receipt.attempts += 1;
      window.sessionStorage.setItem('bha79-policy-receipt', JSON.stringify(receipt));
      say('Receipt accepted; benchmark recomputation pending. Checking the fresh panel…', 'pending');
      receiptTimer = window.setTimeout(function () { receiptTimer = null; refreshPanel(); }, 1250);
    }
    checkReceipt();
    if (form.dataset.writeReady !== 'true') return;
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var inputs = form.querySelectorAll('input[data-policy-ticker]');
      var weights = []; var total = 0; var firstInvalid = null;
      for (var i = 0; i < inputs.length; i++) {
        var input = inputs[i]; var value = Number(input.value);
        input.removeAttribute('aria-invalid');
        if (!Number.isFinite(value) || value < 0 || value > 100) {
          input.setAttribute('aria-invalid', 'true'); if (!firstInvalid) firstInvalid = input; continue;
        }
        weights.push({ticker: input.dataset.policyTicker, weight_pct: value, notes: null}); total += value;
      }
      if (firstInvalid) { say('Enter a finite weight from 0 to 100 for each fund.', 'error'); firstInvalid.focus(); return; }
      if (Math.abs(total - 100) > 0.01) {
        say('Policy weights must total 100.00%.', 'error'); inputs[0].focus(); return;
      }
      var apply = form.querySelector('button[type=submit]');
      apply.disabled = true; say('Applying policy mix…', 'pending');
      var key = 'policy:' + Date.now() + ':' + Math.random().toString(36).slice(2);
      fetch('/api/portfolio/policy', {
        method: 'PUT', headers: {'Content-Type': 'application/json', 'X-Portfolio-Write-Intent': 'replace-policy'},
        body: JSON.stringify({weights: weights, expected_revision: Number(form.dataset.revision), idempotency_key: key, source: 'earnings_summary', as_of: new Date().toISOString()})
      }).then(function (response) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          if (response.status === 200 || response.status === 202) {
            var confirmedRevision = Number(body && body.policy && body.policy.revision);
            if (!Number.isInteger(confirmedRevision) || confirmedRevision <= Number(form.dataset.revision)) {
              say('Tracker returned no newer confirmed revision. The displayed mix is unchanged.', 'error');
              apply.disabled = false; return;
            }
            window.sessionStorage.setItem('bha79-policy-receipt', JSON.stringify({revision: confirmedRevision, attempts: 0}));
            refreshPanel(); return;
          }
          if (response.status === 409) say('Policy revision changed elsewhere. Refresh the panel before applying again.', 'error');
          else if (response.status === 403) say('Policy write is unauthorized. The confirmed mix is unchanged.', 'error');
          else if (response.status === 503) say(body.error === 'recomputation_failure' ? 'Policy recomputation failed. The confirmed mix is unchanged.' : 'Tracker is offline. The confirmed mix is unchanged.', 'error');
          else if (response.status === 422 || response.status === 400) say('Tracker rejected this mix. Check the values and try again.', 'error');
          else say('Policy update failed. The confirmed mix is unchanged.', 'error');
          apply.disabled = false;
        });
      }).catch(function () { say('Tracker is offline. The confirmed mix is unchanged.', 'error'); apply.disabled = false; });
    });
  }
  var editors = document.querySelectorAll('[data-policy-editor]');
  for (var i = 0; i < editors.length; i++) wire(editors[i]);
})();
</script>
""".strip()


def _percent(bucket: PortfolioAllocationBucket) -> str:
    if bucket.weight_pct is None:
        return "—"
    return f"{bucket.weight_pct:.1f}%"


def _units(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _row(label: str, bucket: PortfolioAllocationBucket) -> str:
    width = max(Decimal(0), min(Decimal(100), bucket.weight_pct or Decimal(0)))
    return (
        '<div class="pr-allocation-row">'
        f'<span>{escape(label)}</span><span class="pr-allocation-track" aria-hidden="true">'
        f'<span style="width:{width}%"></span></span>'
        f"<strong>{_percent(bucket)}</strong></div>"
    )


def render_allocation_card(allocation: PortfolioAllocationProjection) -> str:
    """Render typed allocation truth without silently filling unavailable data."""
    if allocation.state == "unavailable":
        reasons = ", ".join(allocation.reason_codes) or "allocation source unavailable"
        return panel_empty(
            f"Allocation unavailable — {escape(reasons)}.",
            title="Portfolio Allocation",
            cls="pr-allocation",
        )
    b: PortfolioAllocationBuckets = allocation.buckets
    optional_rows = tuple(
        _row(label, bucket)
        for label, bucket in (
            ("US Mutual Fund", b.us_mutual_fund),
            ("Intl Mutual Fund", b.international_mutual_fund),
            ("Global Mutual Fund", b.global_mutual_fund),
            ("Non-Equity Fund", b.non_equity_fund),
        )
        if bucket.value is not None and bucket.value != Decimal(0)
    )
    rows = "".join(
        (
            _row("US ETF", b.us_etf),
            _row("Intl ETF", b.international_etf),
            _row("Global ETF", b.global_etf),
            *optional_rows,
            _row("US Equity", b.us_equity),
            _row("Intl Equity", b.international_equity),
            _row("Cash", b.cash),
            _row("Unclassified", b.unclassified),
        )
    )
    status = "Incomplete evidence" if allocation.state == "incomplete" else "Current"
    as_of = allocation.as_of.isoformat() if allocation.as_of else "observation date unavailable"
    reconciliation = "reconciled" if allocation.reconciliation.is_reconciled else "not reconciled"
    option_details = ""
    if allocation.covered_calls:
        groups: list[str] = []
        for exposure in allocation.covered_calls:
            leg_rows: list[str] = []
            for leg in exposure.legs:
                source = {
                    "plaid.option_contract": "Plaid",
                    "snaptrade.option_symbol": "SnapTrade",
                    "occ_symbol": "Option symbol",
                }.get(leg.metadata_source, "Provider metadata")
                contracts = (
                    f"{_units(leg.contracts)} calls"
                    if leg.contracts is not None
                    else "Contract count unavailable"
                )
                leg_rows.append(
                    f"<li>{escape(leg.account_name)} · {contracts} · "
                    f"strike {leg.strike_price:,.2f} · expiry {leg.expiration_date.isoformat()} · "
                    f"{_units(leg.covered_shares)}/{_units(leg.represented_shares)} shares covered in this account"
                    f" · {_units(leg.uncovered_shares)} uncovered · {source}</li>"
                )
            legs = "".join(leg_rows)
            groups.append(
                f"<p><strong>{escape(exposure.underlying_ticker)}</strong> · "
                f"Unified position weight {exposure.net_weight_pct:.2f}% · "
                f"Net market value {exposure.net_market_value:,.2f}</p>"
                f"<ul><li>Long stock · {exposure.stock_weight_pct:.2f}% · "
                f"Gross stock capital {exposure.gross_stock_capital:,.2f} {escape(allocation.currency or '')}</li>"
                f"<li>Written calls · {exposure.option_weight_pct:.2f}% · "
                f"Signed option value {exposure.option_market_value:,.2f}<ul>{legs}</ul></li></ul>"
            )
        option_details = (
            '<details class="pf-alpha-details"><summary>Covered calls and stock capital</summary>'
            '<p class="sub">Allocation uses net market value. Gross stock capital remains invested in the shares. '
            "A written call limits gains above its strike before expiry. It does not remove stock downside.</p>"
            + "".join(groups)
            + '<p class="sub">Delta sensitivity unavailable: no sourced option delta.</p></details>'
        )
    explanations = {
        "option_metadata_incomplete": "Option contract metadata is missing or disagrees between sources.",
        "option_quantity_or_metadata_unproven": "Option quantity units are unknown. Share coverage cannot be verified.",
        "option_underlying_unmapped": "An option cannot be matched to one held underlying security.",
        "option_strategy_unsupported": "This option strategy is not supported in covered-call reporting.",
        "option_call_not_fully_covered": "Some written-call shares are not covered in the same account.",
        "option_value_sign_incoherent": "A written-call value does not have the required liability sign.",
        "option_contract_quantity_incoherent": "The supplied contract count does not match its sourced quantity units.",
        "portfolio_allocation_incomplete": "Some holdings cannot be classified.",
    }
    reasons = (
        '<p class="muted" role="status">'
        + escape(" ".join(explanations.get(code, code) for code in allocation.reason_codes))
        + "</p>"
        if allocation.state == "incomplete"
        else ""
    )
    unclassified_details = ""
    if allocation.unclassified_positions:
        unclassified_items = "".join(
            f"<li>{escape(pos.ticker or pos.name or str(pos.security_id))} · "
            f"{pos.weight_pct:.1f}% ({pos.market_value:,.2f}) · "
            f"{escape(pos.asset_type)} · {escape(pos.reason_code)}</li>"
            for pos in allocation.unclassified_positions
        )
        unclassified_details = (
            '<details class="pf-alpha-details"><summary>Unclassified positions</summary>'
            f"<ul>{unclassified_items}</ul></details>"
        )
    return panel_section(
        f'<p class="sub">{escape(status)} · {escape(allocation.source_identity)} · '
        f"{escape(as_of)} · {escape(reconciliation)}.</p>",
        f'<div class="pr-allocation-rows">{rows}</div>',
        reasons,
        '<p class="sub">Long options are included in Unclassified at market value.</p>'
        if allocation.long_options_unclassified
        else "",
        unclassified_details,
        option_details,
        title="Portfolio Allocation",
        cls="pr-allocation",
    )


def _policy_editor(policy: PolicyMix | None) -> str:
    """Render only provider-confirmed policy weights; never invent a mix."""
    if policy is None:
        return panel_empty(
            "Policy mix unavailable from the tracker.",
            title="Policy mix",
            cls="pr-policy-editor",
            attrs=" data-policy-editor",
        )
    confirmed = {weight.ticker.upper(): weight for weight in policy.weights}
    supported = all(
        ticker in confirmed and confirmed[ticker].weight_pct is not None
        for ticker in _POLICY_TICKERS
    ) and set(confirmed) == set(_POLICY_TICKERS)
    ready = policy.write_ready and policy.is_balanced and supported
    reason = (
        "Policy metadata is not current; Apply mix stays disabled."
        if not policy.write_ready
        else "This tracker policy cannot be safely edited from the approved four-fund mix."
        if not supported
        else "Policy weights are not balanced; Apply mix stays disabled."
        if not policy.is_balanced
        else ""
    )
    rows = "".join(
        '<label class="pr-policy-row"><span>{ticker}</span>'
        '<input type="number" inputmode="decimal" min="0" max="100" step="0.01" '
        'data-policy-ticker="{ticker}" aria-label="{ticker} target weight" value="{weight}"></label>'.format(
            ticker=ticker,
            weight=escape(f"{confirmed[ticker].weight_pct:.2f}")
            if ticker in confirmed and confirmed[ticker].weight_pct is not None
            else "",
        )
        for ticker in _POLICY_TICKERS
    )
    revision = "" if policy.revision is None else str(policy.revision)
    recomputation = policy.recomputation_status or "unavailable"
    disabled = "" if ready else " disabled"
    status = "Policy mix is current." if ready else reason
    return panel_section(
        '<p class="sub">Provider-confirmed targets only · revision '
        f"{escape(revision or 'unavailable')} · recomputation {escape(recomputation)}.</p>",
        f'<form data-policy-form data-write-ready="{str(ready).lower()}" data-revision="{escape(revision, quote=True)}">'
        f'<div class="pr-policy-grid">{rows}</div>'
        f'<div class="pr-policy-actions"><button type="submit" class="k-btn k-btn-primary"{disabled}>Apply mix</button>'
        f'<p class="pr-policy-status" data-policy-status role="status">{escape(status)}</p></div></form>',
        title="Policy mix",
        cls="pr-policy-editor",
        attrs=" data-policy-editor "
        f'data-policy-revision="{escape(revision, quote=True)}" '
        f'data-recomputation-status="{escape(recomputation, quote=True)}"',
        tail=_POLICY_EDITOR_JS,
    )


def _risk_explorer() -> str:
    tabs = "".join(
        f'<button type="button" class="k-chip k-chip-btn k-chip-tab" role="tab" '
        f'id="pr-tab-{key}" aria-controls="pr-panel-{key}" data-pr-tab="{key}" '
        f'aria-selected="{str(key == "correlation").lower()}" tabindex="{0 if key == "correlation" else -1}">{label}</button>'
        for key, label, _fragment in _TABS
    )
    panels = "".join(
        f'<div id="pr-panel-{key}" role="tabpanel" aria-labelledby="pr-tab-{key}" '
        f'data-pr-panel="{key}" data-src="/api/panel/performance_risk?fragment={fragment}"'
        f'{"" if key == "correlation" else " hidden"}><p class="muted" role="status">Loading…</p></div>'
        for key, _label, fragment in _TABS
    )
    return panel_section(
        '<div class="k-chip-tabs" role="tablist" aria-label="Risk Explorer views">',
        f"{tabs}</div>{panels}",
        title="Risk Explorer",
        cls="pr-risk",
        attrs=" data-performance-risk-tabs",
        tail=_TABS_JS,
    )


def _render_positioning_section(
    db_path: Path,
    repo_root: Path,
    *,
    analytics: PortfolioAnalytics | None = None,
    allocation: PortfolioAllocationProjection | None = None,
    live_portfolio: LivePortfolio | None = None,
    transactions: list[LiveTransaction] | None = None,
) -> str:
    """Render the 4-Act Portfolio Positioning & Risk terminal below benchmarking."""
    from allocation.positioning_render import render_positioning_fragment_html
    from allocation.positioning_report import build_portfolio_positioning_report

    try:
        resolved_live = (
            live_portfolio
            if live_portfolio is not None
            else fetch_live_portfolio(transactions_limit=500)
        )
        resolved_txns = transactions
        if resolved_txns is None and resolved_live.available:
            resolved_txns = fetch_transaction_history(limit=500)
        report = build_portfolio_positioning_report(
            repo_root=repo_root,
            db_path=db_path if db_path.is_file() else None,
            live_portfolio=resolved_live if resolved_live.available else None,
            transactions=resolved_txns,
            analytics=analytics,
            allocation=allocation,
        )
        return render_positioning_fragment_html(report)
    except Exception:
        _LOG.exception("Portfolio positioning report failed")
        return panel_empty(
            "Portfolio positioning report unavailable.",
            title="Portfolio Positioning &amp; Risk",
        )


def render_performance_risk_panel(
    db_path: Path,
    repo_root: Path,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_backfill: bool = False,
    allocation: PortfolioAllocationProjection | None = None,
    performance_renderer: Callable[[], str] | None = None,
    policy: PolicyMix | None = None,
    lazy: bool = False,
) -> str:
    """Compose Performance & Risk with one shared tracker policy read."""
    if lazy:
        window = {
            key: value
            for key, value in {
                "start_date": start_date,
                "end_date": end_date,
                "include_backfill": "1" if include_backfill else None,
            }.items()
            if value is not None
        }
        anchors = (
            ("performance", "Index Benchmarking"),
            ("weekly-values", "Portfolio Value History"),
            ("positioning", "Portfolio Positioning & Risk"),
            ("allocation", "Accounting Allocation & Covered Calls"),
        )
        return portfolio_css() + render_console(
            "Performance & Risk",
            [(key, label, lambda: "") for key, label in anchors],
            wrap_class="performance-risk-panel",
            nav_exclude=tuple(key for key, _label in anchors),
            heading_exclude=("performance", "weekly-values", "positioning", "allocation"),
            collapsed=("allocation",),
            deferred={
                key: "/api/panel/performance_risk?" + urlencode({"fragment": key, **window})
                for key, _label in anchors
            },
        )
    captured: dict[str, PolicyMix | None] = {"policy": None}
    captured_analytics: dict[str, PortfolioAnalytics | None] = {"analytics": None}
    if performance_renderer is not None:
        performance = performance_renderer()
    else:

        def capture(analytics: PortfolioAnalytics) -> None:
            captured["policy"] = analytics.policy
            captured_analytics["analytics"] = analytics

        performance = render_portfolio_panel(
            start_date=start_date,
            end_date=end_date,
            include_backfill=include_backfill,
            db_path=db_path,
            performance_title="Index Benchmarking",
            include_position_drivers=False,
            refresh_endpoint="/api/panel/performance_risk",
            refresh_target_selector="#workOsPerformanceMount",
            analytics_observer=capture,
        )
    resolved_alloc = allocation if allocation is not None else fetch_portfolio_allocation()
    allocation_card = render_allocation_card(resolved_alloc)
    positioning_html = _render_positioning_section(
        db_path,
        repo_root,
        analytics=captured_analytics["analytics"],
        allocation=resolved_alloc,
    )
    policy_editor = _policy_editor(policy if policy is not None else captured["policy"])
    return (
        portfolio_css()
        + '<div class="performance-risk-panel">'
        + performance
        + render_weekly_portfolio_values()
        + policy_editor
        + positioning_html
        + '<details class="pf-quiet-details"><summary>Accounting allocation &amp; covered calls</summary>'
        + allocation_card
        + "</details>"
        + "</div>"
    )


def _targets(db_path: Path, repo_root: Path) -> str:
    from pipeline.portfolio_decision_support import render_risk_budget_section
    from pipeline.positioning_panel import render_positioning_panel

    return render_risk_budget_section(db_path, repo_root) + render_positioning_panel(
        db_path, repo_root
    )


def render_performance_risk_fragment(
    db_path: Path,
    repo_root: Path,
    fragment: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_backfill: bool = False,
) -> str:
    """Render independent performance sections through their existing owners."""
    if fragment == "positioning":
        return portfolio_css() + _render_positioning_section(db_path, repo_root)
    if fragment == "targets":
        from pipeline.positioning_panel import render_positioning_panel

        return portfolio_css() + render_positioning_panel(db_path, repo_root)
    if fragment == "risk-budget":
        from pipeline.portfolio_decision_support import render_risk_budget_section

        return portfolio_css() + render_risk_budget_section(db_path, repo_root)
    if fragment == "weekly-values":
        return portfolio_css() + render_weekly_portfolio_values()
    if fragment == "allocation":
        return portfolio_css() + render_allocation_card(fetch_portfolio_allocation())
    if fragment == "posture":
        return portfolio_css() + render_portfolio_posture_section(
            db_path, repo_root, include_actions=False
        )
    if fragment != "performance":
        raise ValueError("Unknown performance fragment")
    captured: dict[str, PolicyMix | None] = {"policy": None}

    def capture(analytics: PortfolioAnalytics) -> None:
        captured["policy"] = analytics.policy

    performance = render_portfolio_panel(
        start_date=start_date,
        end_date=end_date,
        include_backfill=include_backfill,
        db_path=db_path,
        performance_title="Index Benchmarking",
        include_position_drivers=False,
        refresh_endpoint="/api/panel/performance_risk?fragment=performance",
        refresh_target_selector='[data-console-endpoint*="fragment=performance"]',
        analytics_observer=capture,
    )
    return (
        portfolio_css()
        + performance
        + '<details class="pf-quiet-details"><summary>Edit benchmark mix</summary>'
        + _policy_editor(captured["policy"])
        + "</details>"
    )


__all__ = ["render_allocation_card", "render_performance_risk_panel"]
