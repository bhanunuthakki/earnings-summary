"""``calc.valuation``: dated multiples, then the latest DCF, as cited ``series`` rows.

Owner order (2026-11-05): forward P/E on aligned fiscal years, the 90-day EPS revision and
multiple change, FCF yield, peer forward multiples and the name's own trailing-multiple
percentile lead; a DCF follows with its date and whether it predates the latest print.

Each figure is a ``valuation`` row whose ``detail_json`` names its inputs (series rows and
facts), so ``[s:<id>]`` cites trace to a price, a consensus estimate or a reported fact. A
consensus estimate is converted to the quote currency before any multiple; a trailing GAAP
multiple converts foreign-currency earnings to a USD quote only when ``issuers.json`` records
the depositary share ratio or ordinary USD listing (otherwise stated, not guessed). ``line``
writes the gated valuation paragraph every readout and pre-earnings brief carries.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources
from statistics import median
from typing import Any, cast

from kernel import artifacts, calc, dcf, issuers, market, thesis
from kernel.store import KernelStore

PUBLISHER = "kernel.valuation"
HEADING = "## Valuation"
PUBLISHERS = {"yahoo_finance": "Yahoo Finance", "kernel.dcf": "kernel DCF"}
LAG_DAYS = 45  # a quarter's figures count from 45 days after it ends
PERCENTILE_YEARS = 5


@dataclass
class Valuation:
    ticker: str
    as_of: str
    rows: dict[str, sqlite3.Row] = field(default_factory=dict[str, sqlite3.Row])
    peers: list[sqlite3.Row] = field(default_factory=list[sqlite3.Row])
    gaps: list[str] = field(default_factory=list[str])

    def cite(self, name: str) -> str:
        return f"[s:{self.rows[name]['id']}]"


def cited(row: Any) -> dict[str, Any]:
    """One series row as writer evidence: its cite, value and publisher (reasons when null)."""
    out: dict[str, Any] = {
        "cite": f"[s:{row['id']}]",
        "value": row["value"],
        "unit": row["unit"],
        "observed_on": row["observed_on"],
        "publisher": row["publisher"],
    }
    if row["period_end"]:
        out["period_end"] = row["period_end"]
    if row["currency"]:
        out["currency"] = row["currency"]
    if row["value"] is None:
        out["unavailable"] = json.loads(row["detail_json"] or "{}")
    elif row["detail_json"]:
        try:
            detail: object = json.loads(row["detail_json"])
        except ValueError:
            detail = None
        if isinstance(detail, dict):
            d = cast(dict[str, Any], detail)
            if isinstance(d.get("label"), str) and d["label"]:
                out["label"] = d["label"]
            if isinstance(d.get("formula"), str) and d["formula"]:
                out["formula"] = d["formula"]
    return out


def sync_market(
    store: KernelStore, names: Sequence[str], today: dt.date, *, with_peers: bool = True
) -> list[market.Synced]:
    """Quotes, consensus and closes for ``names`` and (recent closes only) their peers."""
    others = sorted({p for t in names for p in peers(t)} - set(names)) if with_peers else []
    source = market.Yahoo()
    done = [market.sync(store, t, source, today=today) for t in names]
    return done + [market.sync(store, t, source, today=today, peer=True) for t in others]


@functools.cache  # a packaged file: read once per process
def _peer_file() -> dict[str, object]:
    return cast(
        dict[str, object],
        json.loads(resources.files("kernel").joinpath("peers.json").read_text("utf-8")),
    )


def peers(ticker: str) -> list[str]:
    found = _peer_file().get(ticker.upper())
    return [str(p) for p in cast(list[object], found)] if isinstance(found, list) else []


def _latest(store: KernelStore, key: str, day: str) -> sqlite3.Row | None:
    found = store.series(key, end=day, latest_only=True)
    return found[0] if found and found[0]["value"] is not None else None


def _save(
    store: KernelStore,
    ticker: str,
    name: str,
    day: str,
    value: float,
    unit: str,
    inputs: Sequence[str],
    formula: str,
    period_end: str | None = None,
    **detail: Any,
) -> sqlite3.Row:
    """Store one valuation figure; an identical figure for the same day is reused."""
    key = f"valuation:{ticker}:{name}"
    body = json.dumps({"formula": formula, "inputs": list(inputs), **detail}, sort_keys=True)
    for row in reversed(store.series(key, start=day, end=day)):
        if row["value"] == value and row["detail_json"] == body:
            return row
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="microseconds")
    row_id = store.add_series(
        [
            {
                "series_key": key,
                "ticker": ticker,
                "kind": "valuation",
                "observed_on": day,
                "period_end": period_end,
                "value": value,
                "unit": unit,
                "currency": None,
                "publisher": PUBLISHER,
                "detail_json": body,
                "captured_at": stamp,
                "supersedes_id": None,
            }
        ]
    )[0]
    return store.series_by_id([row_id])[0]


def _cite(row: sqlite3.Row) -> str:
    return f"[s:{row['id']}]"


def aligned_end(ends: Sequence[str], as_of: dt.date) -> str | None:
    """The fiscal year ending nearest 31 December of next year (VEEV's January year
    lines up with META's December year), within six months."""
    target = dt.date(as_of.year + 1, 12, 31)
    scored = sorted(ends, key=lambda end: abs((dt.date.fromisoformat(end) - target).days))
    return (
        scored[0]
        if scored and abs((dt.date.fromisoformat(scored[0]) - target).days) <= 183
        else None
    )


def forward(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[dict[str, sqlite3.Row], str | None]:
    """Forward P/E on the aligned year, its 90-day change and the EPS revision."""
    day = as_of.isoformat()
    price = _latest(store, f"price:{ticker}", day)
    if price is None:
        return {}, "no_price"
    estimates = {
        str(row["period_end"]): row
        for key in store.series_keys(ticker, "consensus")
        if ":eps:" in key and (row := _latest(store, key, day)) is not None
    }
    end = aligned_end(list(estimates), as_of)
    if end is None:
        return {"price": price}, "no_aligned_consensus"
    eps = estimates[end]
    quote_ccy = str(price["currency"] or "USD")
    converted = market.to_currency(
        store, float(eps["value"]), str(eps["currency"] or quote_ccy), quote_ccy, day
    )
    if converted is None:
        return {"price": price, "eps": eps}, "no_fx_for_consensus"
    eps_value, fx_id = converted
    if eps_value <= 0:
        return {"price": price, "eps": eps}, "nonpositive_consensus_eps"
    inputs = [_cite(price), _cite(eps)] + ([f"[s:{fx_id}]"] if fx_id else [])
    out = {"price": price, "eps": eps}
    out["forward_pe"] = _save(
        store,
        ticker,
        "forward_pe",
        day,
        float(price["value"]) / eps_value,
        "x",
        inputs,
        "price / consensus EPS for the aligned fiscal year, in the quote currency",
        end,
        fiscal_year_end=end,
        consensus_currency=eps["currency"],
    )
    trend = cast(dict[str, object], json.loads(eps["detail_json"] or "{}").get("trend") or {})
    then = trend.get("90")
    old_price = _latest(store, f"price:{ticker}", (as_of - dt.timedelta(days=90)).isoformat())
    if isinstance(then, (int, float)) and then > 0:
        out["eps_revision_90d"] = _save(
            store,
            ticker,
            "eps_revision_90d",
            day,
            float(eps["value"]) / float(then) - 1,
            "ratio",
            [_cite(eps)],
            "consensus EPS now / 90 days ago - 1 (publisher's trend)",
            end,
        )
        if old_price is not None:
            old_pe = float(old_price["value"]) / (eps_value * float(then) / float(eps["value"]))
            out["forward_pe_90d_change"] = _save(
                store,
                ticker,
                "forward_pe_90d_change",
                day,
                float(out["forward_pe"]["value"]) - old_pe,
                "x",
                [_cite(price), _cite(old_price), _cite(eps)],
                "forward P/E now - (price 90 days ago / consensus EPS 90 days ago)",
                end,
            )
    return out, None


def fcf_yield(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[sqlite3.Row | None, int | None, str | None]:
    """Trailing four-quarter free cash flow (a reported-fact calculation) / market cap."""
    day = as_of.isoformat()
    cap = _latest(store, f"market_cap:{ticker}", day)
    if cap is None:
        return None, None, "no_market_cap"
    quarters = sorted(
        {
            f.period_end
            for f in calc.series(store, ticker, "fin:net_cash_from_operating").values()
            if (f.period_type or "").startswith("Q") and f.period_end <= day
        },
        reverse=True,
    )
    for period in quarters[:2]:
        derived = calc.derive(store, ticker, "ttm_free_cash_flow@1", period, None)
        if isinstance(derived, calc.Failure):
            continue
        fact_id, outcome = derived
        quote_ccy = str(cap["currency"] or "USD")
        converted = market.to_currency(store, outcome.value, outcome.unit, quote_ccy, day)
        if converted is None:
            return None, fact_id, "no_fx_for_fcf"
        inputs = [f"[f:{fact_id}]", _cite(cap)] + ([f"[s:{converted[1]}]"] if converted[1] else [])
        row = _save(
            store,
            ticker,
            "fcf_yield",
            day,
            converted[0] / float(cap["value"]),
            "ratio",
            inputs,
            "trailing four-quarter free cash flow / market capitalization",
            period,
        )
        return row, fact_id, None
    return None, None, "no_ttm_free_cash_flow"


def price_to_sales(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[sqlite3.Row | None, str | None]:
    """Market capitalization / trailing four-quarter revenue (a reported-fact calculation)."""
    day = as_of.isoformat()
    cap = _latest(store, f"market_cap:{ticker}", day)
    if cap is None:
        return None, "no_market_cap"
    quarters = sorted(
        {
            f.period_end
            for f in calc.series(store, ticker, "fin:revenue").values()
            if (f.period_type or "").startswith("Q") and f.period_end <= day
        },
        reverse=True,
    )
    for period in quarters[:2]:
        derived = calc.derive(store, ticker, "ttm_revenue@1", period, None)
        if isinstance(derived, calc.Failure) or derived[1].value <= 0:
            continue
        fact_id, outcome = derived
        converted = market.to_currency(
            store, outcome.value, outcome.unit, str(cap["currency"] or "USD"), day
        )
        if converted is None:
            return None, "no_fx_for_revenue"
        inputs = [_cite(cap), f"[f:{fact_id}]"] + ([f"[s:{converted[1]}]"] if converted[1] else [])
        row = _save(
            store,
            ticker,
            "price_to_sales",
            day,
            float(cap["value"]) / converted[0],
            "x",
            inputs,
            "market capitalization / trailing four-quarter revenue",
            period,
        )
        return row, None
    return None, "no_ttm_revenue"


save = _save  # kernel.chain stores its group figures the same way


def _month_ends(prices: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    by_month: dict[str, sqlite3.Row] = {}
    for row in prices:
        by_month[str(row["observed_on"])[:7]] = row
    return [by_month[m] for m in sorted(by_month)]


def trailing_pe(
    store: KernelStore, ticker: str, as_of: dt.date
) -> tuple[dict[str, sqlite3.Row], str | None]:
    """GAAP trailing P/E (four quarters of net income / latest diluted shares) and where
    today sits among the month-ends of the last five years."""
    day = as_of.isoformat()
    income = calc.series(store, ticker, "fin:net_income")
    shares = sorted(
        (
            f
            for f in calc.series(store, ticker, "fin:weighted_avg_shares_diluted").values()
            if ((f.period_type or "").startswith("Q") or f.period_type == "FY") and f.value
        ),
        key=lambda f: (f.period_end, (f.period_type or "").startswith("Q")),
    )
    price = _latest(store, f"price:{ticker}", day)
    if price is None or not shares:
        return {}, "no_price" if price is None else "no_diluted_shares"
    quote_ccy = str(price["currency"] or "USD")
    quarterly_income = {k: f for k, f in income.items() if (k[1] or "").startswith("Q")}
    if not quarterly_income:
        return {}, "no_positive_ttm_earnings"
    reporting = {
        str(f.currency or f.unit) for f in quarterly_income.values() if (f.currency or f.unit)
    }
    if len(reporting) != 1:
        return {}, "reported_currency_differs_from_quote"
    rep_ccy = next(iter(reporting))
    ratio = 1.0
    if rep_ccy != quote_ccy:
        adr = issuers.adr_ratio(ticker) if quote_ccy == "USD" else None
        if adr is None:
            return {}, "reported_currency_differs_from_quote"
        if market.to_currency(store, 1.0, rep_ccy, quote_ccy, day) is None:
            return {}, "no_fx_for_earnings"
        ratio = adr

    def eps_at(moment: str) -> tuple[float, list[str]] | None:
        visible = [
            p
            for (p, kind) in income
            if (kind or "").startswith("Q")
            and (dt.date.fromisoformat(p) + dt.timedelta(days=LAG_DAYS)).isoformat() <= moment
        ]
        if not visible:
            return None
        window = calc.ttm_window(income, max(visible))
        held = [s for s in shares if s.period_end <= max(visible)]
        if window is None or not held:
            return None
        total = sum(float(f.value or 0.0) for f in window)
        per_traded_rep = (total / float(held[-1].value or 1.0)) * ratio
        converted = market.to_currency(store, per_traded_rep, rep_ccy, quote_ccy, moment)
        if converted is None:
            return None
        cites = [f.cite for f in (*window, held[-1])] + (
            [f"[s:{converted[1]}]"] if converted[1] is not None else []
        )
        return converted[0], cites

    start = dt.date(as_of.year - PERCENTILE_YEARS, as_of.month, 1).isoformat()
    history: list[float] = []
    for row in _month_ends(store.series(f"price:{ticker}", start=start, end=day)):
        eps = eps_at(str(row["observed_on"]))
        if eps and eps[0] > 0:
            history.append(float(row["value"]) / eps[0])
    now = eps_at(day)
    if now is None or now[0] <= 0:
        return {}, "no_positive_ttm_earnings"
    pe = float(price["value"]) / now[0]
    formula = (
        "price / (four quarters of GAAP net income / latest diluted shares)"
        if rep_ccy == quote_ccy
        else "price / (four quarters of GAAP net income per traded share, converted to the quote currency)"
    )
    extra: dict[str, Any] = (
        {} if rep_ccy == quote_ccy else {"reporting_currency": rep_ccy, "adr_ratio": ratio}
    )
    out = {
        "trailing_pe": _save(
            store,
            ticker,
            "trailing_pe",
            day,
            pe,
            "x",
            [_cite(price), *now[1]],
            formula,
            **extra,
        ),
    }
    if len(history) >= 24:
        share = sum(1 for h in history if h <= pe) / len(history)
        out["trailing_pe_percentile"] = _save(
            store,
            ticker,
            "trailing_pe_percentile",
            day,
            share,
            "ratio",
            [_cite(out["trailing_pe"])],
            f"share of {len(history)} month-ends since {start[:4]} with a trailing P/E at or below today's",
            months=len(history),
            low=min(history),
            high=max(history),
        )
    return out, None if len(history) >= 24 else "short_multiple_history"


def compute(store: KernelStore, ticker: str, as_of: dt.date) -> Valuation:
    ticker = ticker.upper()
    result = Valuation(ticker, as_of.isoformat())
    rows, gap = forward(store, ticker, as_of)
    result.rows.update(rows)
    if gap:
        result.gaps.append(f"forward P/E: {gap}")
    fcf, _, gap = fcf_yield(store, ticker, as_of)
    if fcf is not None:
        result.rows["fcf_yield"] = fcf
    if gap:
        result.gaps.append(f"FCF yield: {gap}")
    ps, _ = price_to_sales(store, ticker, as_of)
    if ps is not None:
        result.rows["price_to_sales"] = ps
    rows, gap = trailing_pe(store, ticker, as_of)
    result.rows.update(rows)
    if gap:
        result.gaps.append(f"trailing P/E percentile: {gap}")
    for peer in peers(ticker):
        found, _ = forward(store, peer, as_of)
        if "forward_pe" in found:
            result.peers.append(found["forward_pe"])
    if result.peers:
        result.rows["peer_median"] = _save(
            store,
            ticker,
            "peer_forward_pe_median",
            result.as_of,
            median(float(p["value"]) for p in result.peers),
            "x",
            [_cite(p) for p in result.peers],
            "median forward P/E of the peers on their aligned years",
        )
    else:
        result.gaps.append("peer forward P/E: no peer consensus stored")
    run = dcf.latest(store, ticker, result.as_of)
    price = result.rows.get("price")
    if run is not None and price is not None and float(run["value"]) > 0:
        result.rows["dcf"] = run
        result.rows["dcf_gap"] = _save(
            store,
            ticker,
            "dcf_gap",
            result.as_of,
            float(price["value"]) / float(run["value"]) - 1,
            "ratio",
            [_cite(price), _cite(run)],
            "price / DCF value per share - 1",
        )
        _add_dcf_details(store, ticker, result, run, price)
    elif run is None:
        result.gaps.append("DCF: none stored")
    else:
        result.gaps.append(f"DCF gap: {'no price' if price is None else 'DCF value not positive'}")
    return result


def _add_dcf_details(
    store: KernelStore,
    ticker: str,
    result: Valuation,
    run: sqlite3.Row,
    price: sqlite3.Row,
) -> None:
    """Expose stored DCF bull/bear values and price-implied reverse-DCF levers as cited rows."""
    try:
        loaded: object = json.loads(run["detail_json"] or "{}")
    except ValueError:
        return
    if not isinstance(loaded, dict):
        return
    detail = cast(dict[str, Any], loaded)
    scenarios = detail.get("scenarios")
    if isinstance(scenarios, dict):
        sc = cast(dict[str, Any], scenarios)
        for which in ("bull", "bear"):
            entry = sc.get(which)
            val = (
                cast(dict[str, Any], entry).get("value_per_share")
                if isinstance(entry, dict)
                else None
            )
            if not isinstance(val, bool) and isinstance(val, (int, float)) and float(val) > 0:
                result.rows[f"dcf_{which}"] = _save(
                    store,
                    ticker,
                    f"dcf_{which}",
                    result.as_of,
                    float(val),
                    "per_share",
                    [_cite(run)],
                    f"DCF {which} scenario value per share",
                )
    levers: object = detail.get("levers")
    engine, inputs = detail.get("engine"), detail.get("inputs")
    if isinstance(engine, str) and isinstance(inputs, dict):
        try:
            solved = dcf.run(engine, cast(dict[str, Any], inputs), price=float(price["value"]))
            levers = solved.get("levers")
        except Exception:
            pass
    if not isinstance(levers, list):
        return
    for item in cast(list[object], levers):
        if not isinstance(item, dict):
            continue
        lv = cast(dict[str, Any], item)
        lid = lv.get("id")
        base_val, imp_val = lv.get("base_value"), lv.get("implied_value")
        if (
            lv.get("status") != "solved"
            or not isinstance(lid, str)
            or not lid
            or isinstance(base_val, bool)
            or isinstance(imp_val, bool)
            or not isinstance(base_val, (int, float))
            or not isinstance(imp_val, (int, float))
        ):
            continue
        raw_unit = str(lv.get("unit") or "")
        unit = "ratio" if raw_unit == "pct" else ("x" if raw_unit == "turns" else raw_unit)
        label = str(lv.get("label") or lid)
        result.rows[f"dcf_base_{lid}"] = _save(
            store,
            ticker,
            f"dcf_base_{lid}",
            result.as_of,
            float(base_val),
            unit,
            [_cite(run)],
            f"DCF base {label}",
            label=label,
        )
        result.rows[f"dcf_implied_{lid}"] = _save(
            store,
            ticker,
            f"dcf_implied_{lid}",
            result.as_of,
            float(imp_val),
            unit,
            [_cite(price), _cite(run)],
            f"Price-implied {label} in reverse DCF",
            label=label,
        )


def _pct(value: float) -> str:
    return f"{abs(value) * 100:.1f}%"


def line(store: KernelStore, ticker: str, as_of: dt.date, latest_filed: str | None = None) -> str:
    """The dated valuation section. Every figure cites the row it states."""
    v = compute(store, ticker, as_of)
    r = v.rows
    published = sorted({str(r[k]["publisher"]) for k in ("price", "eps") if k in r})
    names = ", ".join(PUBLISHERS.get(p, p) for p in published) or "none stored"
    out = [
        HEADING,
        f"Valuation as of {v.as_of}: prices and consensus are third-party ({names}); "
        "the multiples are kernel calculations, and consensus EPS is as published, usually "
        "adjusted rather than GAAP.",
    ]
    if "forward_pe" in r:
        eps, end, price = r["eps"], str(r["forward_pe"]["period_end"]), r["price"]
        out.append(
            f"{ticker} trades at {price['value']:.2f} {price['currency'] or ''} "
            f"(price of {price['observed_on']}) {v.cite('price')}, "
            f"{r['forward_pe']['value']:.1f}x consensus EPS of {eps['value']:.2f} "
            f"{eps['currency'] or ''} for the fiscal year ending {end} (estimate of "
            f"{eps['observed_on']}) {v.cite('eps')} {v.cite('forward_pe')}."
        )
    if "eps_revision_90d" in r:
        moved = r["eps_revision_90d"]["value"]
        text = (
            f"Over 90 days that estimate {'rose' if moved >= 0 else 'fell'} "
            f"{_pct(moved)} {v.cite('eps_revision_90d')}"
        )
        if "forward_pe_90d_change" in r:
            change = r["forward_pe_90d_change"]["value"]
            text += (
                f" and the multiple {'expanded' if change >= 0 else 'contracted'} by "
                f"{abs(change):.1f}x {v.cite('forward_pe_90d_change')}"
            )
        out.append(text + ".")
    if v.peers:
        listed = ", ".join(f"{p['ticker']} {p['value']:.1f}x {_cite(p)}" for p in v.peers)
        out.append(
            f"Peers on their aligned years: median {r['peer_median']['value']:.1f}x "
            f"{v.cite('peer_median')} ({listed})."
        )
    if "fcf_yield" in r:
        out.append(
            f"The free-cash-flow yield on trailing four quarters is "
            f"{float(r['fcf_yield']['value']) * 100:.1f}% {v.cite('fcf_yield')}."
        )
    if "trailing_pe" in r:
        text = f"On GAAP earnings the trailing P/E is {r['trailing_pe']['value']:.1f}x {v.cite('trailing_pe')}"
        if "trailing_pe_percentile" in r:
            text += (
                f", at or above {_pct(r['trailing_pe_percentile']['value'])} of month-ends "
                f"over the last five years {v.cite('trailing_pe_percentile')}"
            )
        out.append(text + ".")
    if "dcf" in r:
        run, gap = r["dcf"], r["dcf_gap"]["value"]
        set_on = dcf.inputs_as_of(run)
        stale = latest_filed is not None and set_on < latest_filed[:10]
        engine = json.loads(run["detail_json"] or "{}").get("engine", "dcf")
        priced = f", repriced {run['observed_on']}" if str(run["observed_on"]) != set_on else ""
        out.append(
            f"The latest DCF ({engine}, assumptions set {set_on}{priced}"
            f"{', before the latest print, so stale' if stale else ''}) values the share at "
            f"{run['value']:.2f} {v.cite('dcf')}; the price is {_pct(gap)} "
            f"{'above' if gap >= 0 else 'below'} it {v.cite('dcf_gap')}."
        )
    if v.gaps:
        out.append("Not calculated: " + "; ".join(g.replace("_", " ") for g in v.gaps) + ".")
    return "\n".join(out[:1]) + "\n" + " ".join(out[1:])


def with_line(body: str, section: str) -> str:
    """``body`` with its valuation section replaced by ``section`` (appended when absent)."""
    head, found, rest = body.partition(HEADING)
    tail = rest[rest.find("\n## ") :] if found and "\n## " in rest else ""
    return head.rstrip() + "\n\n" + section.strip() + "\n" + tail


def section(store: KernelStore, ticker: str, period_end: str, as_of: dt.date) -> str:
    """The valuation section for an artifact about ``period_end``: a DCF dated before that
    quarter's latest filing is flagged stale."""
    issuer_id = store.issuer_id(ticker)
    docs = store.period_documents(issuer_id, period_end) if issuer_id is not None else []
    filed = max((str(d["filed_at"] or "") for d in docs), default="") or None
    return line(store, ticker, as_of, filed)


def stamp(
    store: KernelStore,
    kind: str,
    ticker: str,
    period_end: str,
    as_of: dt.date,
    verdict_period: str | None = None,
) -> artifacts.SaveResult:
    """Re-issue the latest ``kind`` artifact with today's valuation section, through the gate.
    The new row supersedes the old one; an unchanged body is reused."""
    issuer_id = store.issuer_id(ticker)
    rows = (
        [r for r in store.artifacts_for(issuer_id, kind) if str(r["period_end"])[:10] == period_end]
        if issuer_id
        else []
    )
    if not rows:
        return artifacts.SaveResult(
            False, failures=[artifacts.GateFailure(ticker, "", f"no {kind} for {period_end}")]
        )
    last = store.artifact_by_id(max(int(r["id"]) for r in rows))
    assert last is not None
    body = with_line(str(last["body_md"]), section(store, ticker, period_end, as_of))
    return artifacts.save(
        store,
        kind=kind,
        ticker=ticker,
        period_end=period_end,
        body_md=body,
        input_sha256=artifacts.input_hash([str(last["input_sha256"]), body]),
        model=last["model"],
        prompt_version=last["prompt_version"],
        thesis=thesis.get(ticker),
        verdict_period=verdict_period,
    )
