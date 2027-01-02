"""``dcf_workspace``: lean personal-scale browser DCF workspace rendered by ``reader``.

Delivers the four high-value pieces directly in Counterread without Excel or Google Sheets:
1. Historical columns (5 FYs + LTM + implied Q4) beside the 10-year forecast (compact default).
2. Top KPI strip with Base/Bear/Bull/Expected fair values, WACC, and Year-5 / Year-10 paid-out Exit IRR.
3. Inline editable yellow anchor inputs calculated strictly in Python with a stale-tab 409 save guard.
4. Clickable row side-panel popout with model rationale and verbatim speaker-labeled P/C call quotes.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html import escape
from typing import Any, cast
from urllib.parse import quote

from kernel import dcf_check, dcf_drivers, dcf_exit, dcf_history, dcf_judge
from kernel.reader_v4 import column
from kernel.reader_v4 import grid as table
from kernel.store import KernelStore


@dataclass(frozen=True)
class _RowSpec:
    rkey: str
    label: str
    fmt: str
    hkey: str | None
    f_fn: Callable[[dict[str, Any]], Any]
    topic: str
    lever: str | None
    bold: bool
    sub: bool
    defn: str


_CITE_STRIP = re.compile(r"\s*\[[fpsqt]:[A-Za-z0-9_.\-@]+\]")
_HIST_COLS: tuple[str, ...] = ("fy_4", "fy_3", "fy_2", "fy_1", "fy_0", "ltm", "implied_q4")
_COMPACT_HIST = frozenset({"fy_1", "fy_0", "ltm", "implied_q4"})
_COMPACT_FC = frozenset({1, 2, 5, 10})

_TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "revenue": ("revenue", "growth", "demand", "volume"),
    "commerce": ("gmv", "marketplace", "commerce", "take rate", "items"),
    "payments": ("tpv", "payment", "fintech", "acquiring", "take rate"),
    "customers": ("customers", "active", "arpac", "engagement", "cohort", "retention"),
    "gross_profit": ("gross margin", "gross profit", "shipping", "fulfillment", "cost of"),
    "sales_marketing": ("marketing", "sales", "customer acquisition", "incentive"),
    "research_development": ("product development", "research", "r&d", "engineering", "ai"),
    "credit": ("credit", "provision", "nimal", "npl", "delinquency", "portfolio", "deposits"),
    "ebit": ("operating income", "operating margin", "ebit", "leverage", "profitability"),
    "net_income": ("net income", "roe", "return on equity", "earnings", "tax"),
    "capex": ("capex", "capital expenditure", "fulfillment center", "capacity", "infrastructure"),
    "exit": ("long-term", "scale", "cash flow", "margin", "returns", "capital"),
}


def _clean_text(text: str) -> str:
    return _CITE_STRIP.sub("", text).strip()


def _fmt_money(val: Any, sym: str = "$") -> str:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return "—"
    num = float(val)
    sign = "-" if num < 0 else ""
    return f"{sign}{sym}{abs(num):,.2f}"


def _fmt_pct(val: Any) -> str:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return "—"
    return f"{float(val) * 100:.1f}%"


def _fmt_cell(val: Any, fmt: str, sym: str = "$") -> str:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return "<span class='dcf-na'>—</span>"
    num = float(val)
    if fmt == "pct":
        return f"{num * 100:.1f}%"
    if fmt == "count_m":
        return f"{num:,.1f}M"
    if fmt == "per_unit":
        sign = "-" if num < 0 else ""
        return f"{sign}{sym}{abs(num):,.2f}"
    sign = "-" if num < 0 else ""
    return f"{sign}{sym}{abs(num):,.0f}"


def _currency_symbol(currency: str) -> str:
    return {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CHF": "CHF ", "TWD": "NT$"}.get(
        currency.upper(), f"{currency.upper()} " if currency else "$"
    )


def _speaker_quotes(store: KernelStore, ticker: str) -> dict[str, list[dict[str, str]]]:
    """Verbatim speaker-labeled quotes (P = prepared remarks, C = Q&A) from recent call transcripts."""
    iid = store.issuer_id(ticker)
    if iid is None:
        return {}
    calls = sorted(
        store.documents(issuer_id=iid, kinds=["ir_transcript", "earnings_call_transcript"]),
        key=lambda d: (str(d["period_end"] or ""), int(d["id"])),
        reverse=True,
    )
    turns: list[dict[str, str]] = []
    for doc in calls[:2]:
        period = str(doc["period_end"] or "")[:10]
        for row in store.passages(document_id=int(doc["id"])):
            speaker = str(row["speaker"] or "").strip()
            text = " ".join(str(row["text"] or "").split())
            if (
                not speaker
                or len(text) < 70
                or speaker.lower() in ("operator", "conference operator")
            ):
                continue
            tag = "C" if "q&a" in str(row["kind"] or "").lower() else "P"
            turns.append({"tag": tag, "speaker": speaker, "period": period, "text": text})
    if not turns:
        return {}
    out: dict[str, list[dict[str, str]]] = {}
    for topic, keywords in _TOPIC_KEYWORDS.items():
        pats = [re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE) for kw in keywords]
        scored = [
            (sum(1 for pat in pats if pat.search(t["text"])), t)
            for t in turns
            if any(pat.search(t["text"]) for pat in pats)
        ]
        scored.sort(key=lambda pair: (-pair[0], -len(pair[1]["text"])))
        picked: list[dict[str, str]] = []
        seen: set[str] = set()
        for _, item in scored:
            if len(picked) >= 2:
                break
            key = f"{item['speaker']}:{item['period']}"
            if key in seen and len(scored) > 2:
                continue
            seen.add(key)
            sents = re.split(r"(?<=[.!?])\s+", item["text"])
            hit = next((i for i, s in enumerate(sents) if any(pat.search(s) for pat in pats)), 0)
            excerpt = " ".join(sents[hit : hit + 2])
            if len(excerpt) > 360:
                excerpt = excerpt[:357].rsplit(" ", 1)[0] + "..."
            picked.append(
                {
                    "tag": item["tag"],
                    "speaker": item["speaker"],
                    "period": item["period"],
                    "quote": excerpt,
                }
            )
        out[topic] = picked
    return out


def _ensure_history(
    store: KernelStore, ticker: str, row: sqlite3.Row, detail: Mapping[str, Any]
) -> dict[str, Any]:
    raw = detail.get("history")
    if isinstance(raw, dict):
        return cast(dict[str, Any], raw)
    engine = str(detail.get("engine") or "")
    inputs = cast(dict[str, Any], detail.get("inputs") or {})
    spec = dcf_drivers.load_spec(ticker) if engine in dcf_drivers.ENGINES else None
    return cast(
        dict[str, Any],
        dcf_history.model_history(
            store,
            ticker,
            engine,
            inputs,
            on=str(row["observed_on"])[:10],
            spec=spec,
            outputs=cast(dict[str, Any], detail.get("outputs") or {}),
        ),
    )


def _hist_labels(inputs: Mapping[str, Any], hist: Mapping[str, Any], *, on: str) -> dict[str, str]:
    base_fy = dcf_history.first_forecast_end(inputs, on).year
    last_fy = base_fy - 1
    out = {
        "fy_4": f"FY{str(last_fy - 4)[-2:]}A",
        "fy_3": f"FY{str(last_fy - 3)[-2:]}A",
        "fy_2": f"FY{str(last_fy - 2)[-2:]}A",
        "fy_1": f"FY{str(last_fy - 1)[-2:]}A",
        "fy_0": f"FY{str(last_fy)[-2:]}A",
        "ltm": "LTM",
        "implied_q4": f"Imp. Q4'{str(base_fy)[-2:]}",
    }
    cols = cast(list[str], hist.get("columns") or [])
    return {c: out.get(c, c) for c in _HIST_COLS if c in cols}


def _first_forecast_year(inputs: Mapping[str, Any], on: str) -> int:
    if isinstance(inputs.get("fiscal_year_end"), (int, float)):
        return dt.date.fromordinal(int(inputs["fiscal_year_end"])).year
    raw_start = inputs.get("forecast_start_year")
    if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool):
        return int(raw_start)
    return dt.date.fromisoformat(on[:10]).year


def _ensure_exit_base(
    engine: str, inputs: Mapping[str, Any], outputs: Mapping[str, Any]
) -> dict[Any, Any]:
    existing = cast(
        dict[Any, Any], cast(dict[str, Any], outputs.get("exit") or {}).get("base") or {}
    )
    if existing:
        return existing
    rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    if not rows:
        return {}
    if engine == "platform_fcfe":
        return cast(dict[Any, Any], dcf_exit.paid_out_fcfe(inputs, rows))
    if engine == "fcff":
        wacc = outputs.get("wacc")
        if isinstance(wacc, (int, float)) and not isinstance(wacc, bool):
            return cast(dict[Any, Any], dcf_exit.paid_out_fcff(inputs, rows, float(wacc)))
    return {}


def _exit_sub(entry: Mapping[str, Any], *, default: str) -> str:
    basis = str(entry.get("basis_label") or "EBITDA")
    mult = entry.get("exit_multiple")
    moic = entry.get("moic")
    parts = ["Paid-out"]
    if isinstance(mult, (int, float)) and not isinstance(mult, bool):
        parts.append(f"{float(mult):.1f}x {basis}")
    elif basis == "Perpetuity":
        parts.append("Perpetuity")
    else:
        return default
    if isinstance(moic, (int, float)) and not isinstance(moic, bool):
        parts.append(f"{float(moic):.2f}x MOIC")
    return " · ".join(parts)


def _grade_badge(store: KernelStore, ticker: str) -> str:
    held = dcf_judge.standing(store, ticker)
    if held is None or not held.valid:
        return "Ungraded"
    if held.result == "cleared":
        return "Cleared"
    if held.result == "hold":
        return "On hold"
    opened = dcf_judge.open_findings(held.detail)
    p0 = sum(1 for _, f in opened if f.get("severity") == "P0")
    p1 = sum(1 for _, f in opened if f.get("severity") == "P1")
    if p0 and p1:
        return f"Not cleared ({p0} P0 · {p1} P1)"
    if p0:
        return f"Not cleared ({p0} P0)"
    if p1:
        return f"Not cleared ({p1} P1)"
    return "Not cleared"


def _key_editable_inputs(engine: str, inputs: Mapping[str, Any]) -> list[tuple[str, str, Any]]:
    """Curated high-leverage yellow inputs shown inline above the full drawer."""
    wanted: list[tuple[str, str]] = [
        ("base:exit_multiple_y5", "Base Y5 Exit Multiple (x)"),
        ("base:exit_multiple", "Base Y10 Exit Multiple (x)"),
        ("bear:exit_multiple", "Bear Y10 Exit Multiple (x)"),
        ("bull:exit_multiple", "Bull Y10 Exit Multiple (x)"),
        ("base:gross_margin:y1", "Base Gross Margin Y1"),
        ("base:gross_margin:y10", "Base Gross Margin Y10"),
        ("base:sales_marketing:y10", "Base S&M % Y10"),
        ("base:capex:y10", "Base CapEx % Y10"),
        ("base:sbc:y10", "Base SBC % Y10"),
        # platform_fcfe bank/fintech levers
        ("custg_near", "Customer Growth (Near)"),
        ("arpacg_near", "ARPAC Growth (Near)"),
        ("cbg_near", "Credit Book Growth (Near)"),
        ("gpm_near", "Gross Margin (Near)"),
        ("gpm_term", "Gross Margin (Terminal)"),
        ("opex_near", "OpEx % (Near)"),
        ("exit_pe", "Exit P/E Multiple (x)"),
        ("terminal_roe", "Terminal ROE"),
        ("g_term", "Terminal Growth g"),
        # fcff & shared CAPM levers
        ("exit_multiple_y5", "Y5 Exit Multiple (x)"),
        ("exit_multiple", "Y10 Exit Multiple (x)"),
        ("near_op_margin", "Near Operating Margin"),
        ("terminal_op_margin", "Terminal Operating Margin"),
        ("terminal_growth_g", "Terminal Growth g"),
        ("beta", "CAPM Beta"),
        ("country_risk_premium", "Country Risk Premium"),
        ("risk_free_rate", "Risk-Free Rate"),
    ]
    if engine == "fcff" and inputs.get("terminal_method") != "Perpetuity":
        inputs = {"exit_multiple_y5": "", **inputs}  # blank until set: Year 5 then uses Year 10's
    return [
        (key, label, inputs[key])
        for key, label in wanted
        if key in inputs
        and (isinstance(inputs[key], (int, float)) or inputs[key] == "")
        and not isinstance(inputs[key], bool)
    ][:10]


def _signed_pct(val: Any) -> str:
    return f"{val:+.1%}" if isinstance(val, (int, float)) else "—"


def facts_summary_html(summary: Mapping[str, Any], quote_sym: str, sym: str) -> str:
    """What the code computed for a proposal or the run it became, beside the writer's text:
    the values, the other terminal method, the lowest cash by case, the largest judgments and
    the change from the prior run. ``sym`` is the reporting currency, which the cash is in."""
    if not summary:
        return ""
    head = cast(dict[str, Any], summary.get("headline") or {})
    checks = cast(dict[str, Any], summary.get("cross_check") or {})
    floors = cast(dict[str, Any], summary.get("cash_floors") or {})
    rows: list[str] = []
    for case in ("bear", "base", "bull", "expected"):
        check = cast(dict[str, Any], checks.get(case) or {})
        floor = cast(dict[str, Any], floors.get(case) or {})
        method = str(check.get("method") or "").replace("_", " ")
        cells = (
            _fmt_money(head.get(case), quote_sym),
            f"{_fmt_money(check['value_per_share'], quote_sym)} ({method})" if check else "—",
            _signed_pct(check.get("gap_pct")),
            f"{_fmt_cell(floor['cash_m'], 'currency', sym)}m in {floor['year']} ({floor['basis']})"
            if floor
            else "—",
        )
        rows.append(
            f"<tr><td>{case.capitalize()}</td>"
            + "".join(f"<td class='num'>{escape(c)}</td>" for c in cells)
            + "</tr>"
        )
    heads = ("Fair value", "Cross-check", "Gap to fair value", "Lowest year-end cash")
    price = head.get("price")
    lines = [
        f"Live price {_fmt_money(price, quote_sym)}: base {_signed_pct(head.get('base_upside_pct'))}"
        f", expected {_signed_pct(head.get('expected_upside_pct'))}."
        if price is not None
        else "No live price in the model's currency, so no upside is shown."
    ]
    if bridge := cast(dict[str, Any], summary.get("prior_bridge") or {}):
        lines.append(
            f"Prior run {bridge['run_id']}: base {_fmt_money(bridge['base_value'], quote_sym)}, "
            f"changed by {_fmt_money(bridge['delta_per_share'], quote_sym)} "
            f"({_signed_pct(bridge['delta_pct'])})."
        )
    ranked = [
        f"<tr><td class='num'>{rank}</td><td>{escape(str(label))}</td>"
        f"<td class='num'>{escape(_fmt_money(effect, quote_sym))}</td></tr>"
        for rank, label, effect in summary.get("ranked_sensitivities") or ()
    ]
    return (
        "<section class='dcf-facts'><h2 class='k-section-title'>Computed by the model</h2>"
        + table([column("Case"), *(column(h, num=True) for h in heads)], rows, cls="text")
        + "".join(f"<p class='k-label'>{escape(line)}</p>" for line in lines)
        + (
            table(
                [column("Rank", num=True), column("Judgment"), column("Per share", num=True)],
                ranked,
                cls="text slim",
            )
            if ranked
            else ""
        )
        + "</section>"
    )


def proposal_facts_html(
    store: KernelStore,
    ticker: str,
    row: sqlite3.Row,
    detail: Mapping[str, Any],
    summary: Mapping[str, Any],
) -> str:
    """The computed facts of a proposal made from the run ``row``."""
    quoted = str(row["currency"] or "USD")
    reported = str(_ensure_history(store, ticker, row, detail).get("currency") or quoted)
    return facts_summary_html(summary, _currency_symbol(quoted), _currency_symbol(reported))


def workspace_html(
    store: KernelStore,
    ticker: str,
    row: sqlite3.Row,
    detail: Mapping[str, Any],
    preview: Mapping[str, Any] | None = None,
) -> str:
    """Render the lean browser DCF workspace (KPI strip + historical/forecast grid + inline
    yellow inputs with 409 stale-tab guard + clickable row side-panel popout)."""
    active = preview if preview is not None else detail
    inputs = cast(dict[str, Any], active.get("inputs") or {})
    outputs = cast(dict[str, Any], active.get("outputs") or {})
    scenarios = cast(dict[str, Any], active.get("scenarios") or {})
    engine = str(active.get("engine") or detail.get("engine") or "")
    hist = _ensure_history(store, ticker, row, active if preview is not None else detail)
    currency = str(hist.get("currency") or row["currency"] or "USD")
    sym = _currency_symbol(currency)
    quote_currency = str(row["currency"] or hist.get("currency") or "USD")
    quote_sym = _currency_symbol(quote_currency)
    run_id = int(row["id"])

    # --- 1. Top KPI strip ---
    base_val = cast(dict[str, Any], scenarios.get("base") or {}).get("value_per_share")
    bear_val = cast(dict[str, Any], scenarios.get("bear") or {}).get("value_per_share")
    bull_val = cast(dict[str, Any], scenarios.get("bull") or {}).get("value_per_share")
    exp_val = scenarios.get("expected")
    price = inputs.get("price")
    upside = (
        (float(base_val) / float(price) - 1.0)
        if isinstance(base_val, (int, float))
        and isinstance(price, (int, float))
        and float(price) > 0
        else None
    )
    exit_base = _ensure_exit_base(engine, inputs, outputs)
    y5 = cast(dict[str, Any], exit_base.get("5") or exit_base.get(5) or {})
    y10 = cast(dict[str, Any], exit_base.get("10") or exit_base.get(10) or {})
    if preview is not None:
        grade_lbl = "Preview (unsaved)"
        checks_sub = "Not checked or graded until saved"
    else:
        report = dcf_check.check_run(store, row)
        grade_lbl = _grade_badge(store, ticker)
        checks_sub = (
            f"{len(report.blocks)} blocks · {len(report.escalations)} escalations · "
            f"{len(report.flags)} flags"
        )

    wacc_val = outputs.get("wacc")
    ke_val = outputs.get("cost_of_equity")
    if ke_val is None:
        ke_val = outputs.get("ke")
    if ke_val is None:
        ke_val = outputs.get("credit_ke")
    if wacc_val is None and ke_val is not None:
        rate_lbl, rate_val = "Cost of equity", _fmt_pct(ke_val)
    elif ke_val is None and wacc_val is not None:
        rate_lbl, rate_val = "WACC", _fmt_pct(wacc_val)
    elif wacc_val is not None and ke_val is not None:
        rate_lbl = "WACC / Cost of equity"
        rate_val = f"{_fmt_pct(wacc_val)} / {_fmt_pct(ke_val)}"
    else:
        rate_lbl, rate_val = "Discount rate", "—"

    kpis = [
        (
            "Base fair value" + (" (preview)" if preview is not None else ""),
            _fmt_money(base_val, quote_sym),
            f"Price {_fmt_money(price, quote_sym)}"
            + (f" ({upside:+.1%})" if upside is not None else ""),
        ),
        (
            "Bear / Bull",
            f"{_fmt_money(bear_val, quote_sym)} / {_fmt_money(bull_val, quote_sym)}",
            f"Expected {_fmt_money(exp_val, quote_sym)}",
        ),
        (
            rate_lbl,
            rate_val,
            engine,
        ),
        (
            "Year-5 Exit IRR",
            _fmt_pct(y5.get("irr")),
            _exit_sub(y5, default="Not configured"),
        ),
        (
            "Year-10 Exit IRR",
            _fmt_pct(y10.get("irr")),
            _exit_sub(y10, default="Paid-out basis"),
        ),
        (
            "Grade & checks",
            grade_lbl,
            checks_sub,
        ),
    ]
    kpi_strip = (
        "<div class='dcf-kpi-strip'>"
        + "".join(
            f"<div class='dcf-kpi'><span class='k-label'>{escape(lbl)}</span>"
            f"<strong class='dcf-kpi-val'>{escape(val)}</strong>"
            f"<span class='dcf-kpi-sub'>{escape(note)}</span></div>"
            for lbl, val, note in kpis
        )
        + "</div>"
    )

    # --- 2. Historical + Forecast Model Grid + Side-Panel Templates ---
    f_rows = cast(list[dict[str, Any]], outputs.get("rows") or [])
    hist_rows = {str(r["key"]): r for r in cast(list[dict[str, Any]], hist.get("rows") or [])}
    observed_on = str(row["observed_on"])[:10]
    h_labels = _hist_labels(inputs, hist, on=observed_on)
    h_cols = list(h_labels)
    fc_years = list(range(1, len(f_rows) + 1))
    first_fy = _first_forecast_year(inputs, observed_on)
    # Show the two most recent populated FYs plus LTM/Implied Q4 in compact mode
    populated_fys = [
        c
        for c in ("fy_4", "fy_3", "fy_2", "fy_1", "fy_0")
        if c in h_cols
        and any(
            (r.get("cells") or {}).get(c, {}).get("value") is not None for r in hist_rows.values()
        )
    ]
    compact_hist = set(populated_fys[-2:]) | (
        {"ltm", "implied_q4"}
        & {
            c
            for c in h_cols
            if any(
                (r.get("cells") or {}).get(c, {}).get("value") is not None
                for r in hist_rows.values()
            )
        }
    )
    if not compact_hist:
        compact_hist = set(_COMPACT_HIST)
    ap = cast(
        dict[str, Any],
        cast(dict[str, Any], detail.get("source") or {}).get("assumption_pass") or {},
    )
    ap_why = cast(dict[str, Any], ap.get("why") or {})
    quotes_by_topic = _speaker_quotes(store, ticker)

    def hval(hkey: str | None, col: str) -> tuple[Any, str]:
        if not hkey or hkey not in hist_rows:
            return None, "missing"
        cell = cast(dict[str, Any], (hist_rows[hkey].get("cells") or {}).get(col) or {})
        return cell.get("value"), str(cell.get("tier") or "missing")

    fy0_rev = hval("revenue", "fy_0")[0]

    def _rev_growth(r: dict[str, Any]) -> Any:
        y = int(r.get("year") or 0)
        rev = r.get("revenue")
        if not isinstance(rev, (int, float)):
            return None
        prev = f_rows[y - 2].get("revenue") if y > 1 else fy0_rev
        return (
            (float(rev) / float(prev) - 1.0)
            if isinstance(prev, (int, float)) and float(prev) > 0
            else None
        )

    def _ebit(r: dict[str, Any]) -> Any:
        return r.get("ebit")

    has_fc_ebit = any(r.get("ebit") is not None for r in f_rows)
    has_fc_ni = any(r.get("net_income") is not None for r in f_rows)
    has_fc_fcf = any(r.get("owner_ufcf") is not None or r.get("fcf") is not None for r in f_rows)
    specs: list[_RowSpec] = [
        _RowSpec(
            "customers_m",
            "Customers (M)",
            "count_m",
            None,
            lambda r: r.get("customers_m"),
            "customers",
            "custg_near",
            False,
            True,
            "Total platform customers in millions (platform FCFE driver).",
        ),
        _RowSpec(
            "arpac",
            "Monthly ARPAC",
            "per_unit",
            None,
            lambda r: r.get("arpac"),
            "customers",
            "arpacg_near",
            False,
            True,
            "Monthly average revenue per active customer.",
        ),
        _RowSpec(
            "credit_book",
            "Credit portfolio",
            "m",
            "credit_book",
            lambda r: r.get("credit_book"),
            "credit",
            "cbg_near",
            False,
            True,
            "Gross lending / credit portfolio balance.",
        ),
        _RowSpec(
            "revenue",
            "Net revenue",
            "m",
            "revenue",
            lambda r: r.get("revenue"),
            "revenue",
            None,
            True,
            False,
            "Consolidated net revenue.",
        ),
        _RowSpec(
            "revenue_growth",
            "Revenue growth YoY",
            "pct",
            "revenue_growth",
            _rev_growth,
            "revenue",
            None,
            False,
            True,
            "Year-over-year net revenue growth.",
        ),
        _RowSpec(
            "seg_a",
            "Primary segment revenue",
            "m",
            "seg_a_revenue",
            lambda r: r.get("seg_a"),
            "commerce",
            "seg_a_take_rate",
            False,
            True,
            "Primary operating segment revenue.",
        ),
        _RowSpec(
            "gross_profit",
            "Gross profit",
            "m",
            "gross_profit",
            lambda r: r.get("gross_profit"),
            "gross_profit",
            "gross_margin",
            True,
            False,
            "Historicals: GAAP incl. D&A. Forecast: ex-D&A and ex-SBC where modeled.",
        ),
        _RowSpec(
            "gross_margin",
            "Gross margin %",
            "pct",
            "gross_margin",
            lambda r: (
                float(r["gross_profit"]) / float(r["revenue"])
                if r.get("gross_profit") is not None and r.get("revenue")
                else None
            ),
            "gross_profit",
            "gross_margin",
            False,
            True,
            "Gross profit divided by net revenue. Basis break at forecast start: historicals are GAAP incl. D&A/SBC; forecasts are ex-D&A/SBC where modeled.",
        ),
        _RowSpec(
            "sales_marketing",
            "Sales & marketing",
            "m",
            "sales_and_marketing",
            lambda r: r.get("sales_marketing"),
            "sales_marketing",
            "sales_marketing",
            False,
            True,
            "Sales and marketing expense (historicals: GAAP; driver forecasts: ex-SBC/D&A where modeled).",
        ),
        _RowSpec(
            "research_dev",
            "Research & development",
            "m",
            "research_and_development",
            lambda r: r.get("research_development"),
            "research_development",
            "research_development",
            False,
            True,
            "Product and technology development expense (historicals: GAAP; driver forecasts: ex-SBC/D&A where modeled).",
        ),
        _RowSpec(
            "general_admin",
            "General & administrative",
            "m",
            "general_and_administrative",
            lambda r: r.get("general_admin"),
            "ebit",
            "general_admin",
            False,
            True,
            "General and administrative expense (historicals: GAAP; driver forecasts: ex-SBC/D&A where modeled).",
        ),
        _RowSpec(
            "credit_losses",
            "Credit loss provisions",
            "m",
            "opex_provision",
            lambda r: r.get("credit_losses"),
            "credit",
            "credit_loss_rate",
            False,
            True,
            "Provision for credit losses on lending portfolio.",
        ),
        _RowSpec(
            "ebit",
            "Operating income (EBIT)",
            "m",
            "ebit",
            _ebit,
            "ebit",
            None,
            True,
            False,
            "GAAP operating income after D&A and SBC.",
        ),
        _RowSpec(
            "ebit_margin",
            "Operating margin %",
            "pct",
            "ebit_margin",
            lambda r: (
                float(_ebit(r)) / float(r["revenue"])
                if _ebit(r) is not None and r.get("revenue")
                else None
            ),
            "ebit",
            None,
            False,
            True,
            "Operating income divided by net revenue.",
        ),
        _RowSpec(
            "da",
            "Depreciation & amortization",
            "m",
            None,
            lambda r: r.get("da"),
            "capex",
            "da_ratio",
            False,
            True,
            "Depreciation and amortization added back in unlevered cash flow.",
        ),
        _RowSpec(
            "capex",
            "Capital expenditure",
            "m",
            "capex",
            lambda r: r.get("capex"),
            "capex",
            "capex",
            False,
            True,
            "Capital expenditures.",
        ),
        _RowSpec(
            "sbc",
            "Stock-based compensation",
            "m",
            "sbc",
            lambda r: r.get("sbc"),
            "ebit",
            "sbc",
            False,
            True,
            "Stock-based compensation expensed in owner cash flow.",
        ),
        _RowSpec(
            "net_income",
            "Net income",
            "m",
            "net_income",
            lambda r: r.get("net_income"),
            "net_income",
            None,
            True,
            False,
            "Net income attributable to equity holders.",
        ),
        _RowSpec(
            "net_margin",
            "Net margin %",
            "pct",
            "net_margin",
            lambda r: (
                float(r["net_income"]) / float(r["revenue"])
                if r.get("net_income") is not None and r.get("revenue")
                else None
            ),
            "net_income",
            None,
            False,
            True,
            "Net income divided by net revenue.",
        ),
        _RowSpec(
            "fcfe",
            "Free cash flow to equity (FCFE)",
            "m",
            None,
            lambda r: r.get("fcfe"),
            "exit",
            None,
            True,
            False,
            "Net income less incremental capital retained to fund credit portfolio growth.",
        ),
        _RowSpec(
            "owner_fcf",
            "Owner free cash flow",
            "m",
            "owner_fcf",
            lambda r: r.get("owner_ufcf") if r.get("owner_ufcf") is not None else r.get("fcf"),
            "exit",
            None,
            True,
            False,
            "Historicals: CFO minus CapEx minus SBC. Forecast: unlevered owner FCF.",
        ),
    ]

    grid_html = ""
    templates: list[str] = []
    if f_rows or h_cols:
        head_cells = ["<th>Line item</th>"]
        for c in h_cols:
            extra = "" if c in compact_hist else " data-dcf-extra hidden"
            head_cells.append(f"<th class='num'{extra}>{escape(h_labels[c])}</th>")
        for idx, y in enumerate(fc_years):
            extra = "" if y in _COMPACT_FC else " data-dcf-extra hidden"
            div = " dcf-divider" if idx == 0 else ""
            fy_lbl = f"FY{str(first_fy + y - 1)[-2:]}E"
            head_cells.append(f"<th class='num{div}'{extra}>{escape(fy_lbl)}</th>")

        body_rows: list[str] = []
        for sp in specs:
            rkey, label, fmt, hkey, f_fn, topic, lever, bold, sub, defn = (
                sp.rkey,
                sp.label,
                sp.fmt,
                sp.hkey,
                sp.f_fn,
                sp.topic,
                sp.lever,
                sp.bold,
                sp.sub,
                sp.defn,
            )
            h_cells_data = [hval(hkey, c) for c in h_cols]
            f_cells_data = [f_fn(f_rows[y - 1]) for y in fc_years]
            if rkey in ("ebit", "ebit_margin") and f_rows and not has_fc_ebit:
                continue
            if rkey in ("net_income", "net_margin") and f_rows and not has_fc_ni:
                continue
            if rkey == "owner_fcf" and f_rows and not has_fc_fcf:
                continue
            if all(v is None for v, _ in h_cells_data) and all(v is None for v in f_cells_data):
                continue
            row_cls = " ".join(
                p for p in ("dcf-row", "dcf-bold" if bold else "", "dcf-sub" if sub else "") if p
            )
            tds = [f"<td title='{escape(label)}'>{escape(label)}</td>"]
            for c, (val, tier) in zip(h_cols, h_cells_data, strict=True):
                extra = "" if c in compact_hist else " data-dcf-extra hidden"
                dot = (
                    f"<span class='dcf-dot dcf-t-{escape(tier)}' title='{escape(tier)}'></span>"
                    if val is not None
                    else ""
                )
                tds.append(f"<td class='num'{extra}>{dot}{_fmt_cell(val, fmt, sym)}</td>")
            for idx, (y, val) in enumerate(zip(fc_years, f_cells_data, strict=True)):
                extra = "" if y in _COMPACT_FC else " data-dcf-extra hidden"
                div = " dcf-divider" if idx == 0 else ""
                tds.append(f"<td class='num{div}'{extra}>{_fmt_cell(val, fmt, sym)}</td>")
            body_rows.append(
                f"<tr class='{row_cls}' data-dcf-row='{escape(rkey)}'>{''.join(tds)}</tr>"
            )

            # Build clickable side-panel <template> for this row
            sp_parts: list[str] = []
            rec = ap_why.get(lever) if lever else None
            if isinstance(rec, dict):
                rec_d = cast(dict[str, Any], rec)
                rationale_items = [
                    (title, _clean_text(str(rec_d[k])))
                    for title, k in (
                        ("Anchor", "anchor"),
                        ("Counter-argument", "counter_argument"),
                        ("Observable", "observable"),
                    )
                    if rec_d.get(k)
                ]
                if rationale_items:
                    body = "".join(
                        f"<p><strong>{escape(title)}:</strong> {escape(text)}</p>"
                        for title, text in rationale_items
                    )
                    sp_parts.append(
                        "<div class='dcf-sp-sec'><span class='k-label'>Model rationale</span>"
                        f"{body}</div>"
                    )
            quotes = quotes_by_topic.get(topic) or []
            if quotes:
                cards = "".join(
                    f"<div class='dcf-quote dcf-q-{escape(q['tag'])}'>"
                    f"<div class='dcf-q-meta'><span class='dcf-q-badge'>{escape(q['tag'])}</span>"
                    f"<span>{escape(q['speaker'])} · {escape(q['period'])}</span></div>"
                    f"<p>“{escape(q['quote'])}”</p></div>"
                    for q in quotes
                )
                sp_parts.append(
                    "<div class='dcf-sp-sec'><span class='k-label'>Verbatim call quotes (P = prepared, C = Q&amp;A)</span>"
                    f"{cards}</div>"
                )
            else:
                sp_parts.append(
                    "<p class='sub'>No direct earnings call quotes matched for this line.</p>"
                )
            sp_parts.append(
                f"<details class='dcf-def'><summary class='sub'>Definition &amp; accounting basis</summary>"
                f"<p class='sub'>{escape(defn)}</p></details>"
            )
            templates.append(
                f"<template id='dcf-tpl-{escape(rkey)}' data-title='{escape(label)}'>{''.join(sp_parts)}</template>"
            )

        grid_html = (
            "<div class='dcf-ws' data-dcf-ws>"
            "<div class='dcf-ws-bar'>"
            "<span class='sub'>Click any row for context &amp; verbatim call quotes · "
            "<span class='dcf-dot dcf-t-reported'></span>Reported "
            "<span class='dcf-dot dcf-t-derived'></span>Derived "
            "<span class='dcf-dot dcf-t-inferred'></span>Inferred</span>"
            "<div class='dcf-ws-btns'>"
            "<button type='button' class='k-btn k-btn-quiet k-btn-sm' data-dcf-toggle-cols>Show all 5Y hist + 10Y forecast</button>"
            "</div></div>"
            "<div class='dcf-ws-split' data-dcf-split>"
            "<div class='dcf-grid-scroll'>"
            f"<table class='dcf-grid'><thead><tr>{''.join(head_cells)}</tr></thead>"
            f"<tbody>{''.join(body_rows)}</tbody></table></div>"
            "<aside class='dcf-side' data-dcf-side hidden>"
            "<div class='dcf-side-head'><h3 data-dcf-side-title>Line context</h3>"
            "<div class='dcf-ws-btns'>"
            "<button type='button' class='k-btn k-btn-quiet k-btn-sm' data-dcf-expand>Split 50/50</button>"
            "<button type='button' class='k-btn k-btn-quiet k-btn-sm' data-dcf-close>Close</button>"
            "</div></div><div data-dcf-side-body></div></aside>"
            "</div>"
            f"{''.join(templates)}</div>"
        )

    # --- 3. Inline editable yellow anchor inputs (Python recalc + 409 stale-tab guard) ---
    quick = _key_editable_inputs(engine, inputs)
    quick_html = ""
    if quick:
        cells = "".join(
            f"<label class='dcf-yellow-item'><span class='k-label'>{escape(lbl)}</span>"
            f"<input class='dcf-yellow-input' name='in:{escape(key)}' value='{escape(str(val))}' aria-label='{escape(key)}'></label>"
            for key, lbl, val in quick
        )
        quick_html = (
            f"<form class='dcf-quick-form' method='post' action='/dcf/{quote(ticker)}'>"
            f"<input type='hidden' name='expected_run_id' value='{run_id}'>"
            f"<div class='dcf-yellow-grid'>{cells}</div>"
            "<div class='dcf-tools'>"
            "<input name='reason' placeholder='Why the inputs changed (optional)' aria-label='Reason'>"
            "<button class='k-btn k-btn-quiet k-btn-sm' name='action' value='preview'>Recalculate in Python</button>"
            "<button class='k-btn k-btn-primary k-btn-sm' name='action' value='save'>Save as new run</button>"
            "</div></form>"
        )

    source = cast(dict[str, Any], detail.get("source") or {})
    pass_note = cast(dict[str, Any], source.get("assumption_pass") or {})
    summary = cast(dict[str, Any], pass_note.get("facts_summary") or {})
    facts_html = facts_summary_html(summary, quote_sym, sym) if preview is None else ""
    return kpi_strip + grid_html + facts_html + quick_html
