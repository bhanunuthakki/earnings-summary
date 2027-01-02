"""``dcf_summary``: deterministic Python-rendered summary of a stored DCF run.

Renders headline valuation (only when cleared by ``dcf_check.check_run``; explicitly withheld
when working), FY1 YTD-locked vs stub decomposition, operating forecast milestones (Y1, Y5, Y10),
and top lever sensitivities directly from stored run outputs — zero LLM arithmetic.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Mapping
from typing import Any, cast

from kernel import dcf, dcf_check, dcf_drivers
from kernel.store import KernelStore


def _fmt_num(val: Any, suffix: str = "") -> str:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return "n/a"
    return f"{float(val):,.1f}{suffix}"


def _fmt_pct(val: Any) -> str:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return "n/a"
    return f"{float(val):.1%}"


def render(store: KernelStore, row: sqlite3.Row, *, as_of: str | None = None) -> str:
    """Render one deterministic Markdown summary block for stored DCF ``row``."""
    day = (as_of or dt.datetime.now(dt.UTC).date().isoformat())[:10]
    ticker = str(row["ticker"])
    detail = dcf.detail_of(row)
    engine = str(detail.get("engine") or "unknown")
    outputs = cast(Mapping[str, Any], detail.get("outputs") or {})
    scenarios = cast(Mapping[str, Any], outputs.get("scenarios") or detail.get("scenarios") or {})
    report = dcf_check.check_run(store, row, on=day)
    review = dcf.review_state(store, row, day)
    currency = str(row["currency"] or "USD")
    observed = str(row["observed_on"])[:10]
    cleared = len(report.blocks) == 0

    lines: list[str] = [f"### DCF Summary — {ticker} ({engine}, {observed})"]
    if cleared:
        wacc = outputs.get("wacc")
        base_val = row["value"]
        bear_val = scenarios.get("bear")
        bull_val = scenarios.get("bull")
        price_str = (
            f" | Market {currency} {review.price:,.2f} ({review.gap:+.1%})"
            if review.price is not None and review.gap is not None
            else ""
        )
        lines.append(
            f"- **Status:** Cleared | **Fair value ({currency}):** "
            f"Bear {_fmt_num(bear_val)} / Base {_fmt_num(base_val)} / Bull {_fmt_num(bull_val)} | "
            f"WACC {_fmt_pct(wacc)}{price_str}"
        )
    else:
        lines.append(
            f"- **Status:** Working model — fair value withheld ({len(report.blocks)} blocker(s))"
        )
        for blk in report.blocks[:5]:
            lines.append(f"  - Blocker `{blk.id}`: {blk}")

    if report.flags:
        lines.append(f"- **Flags ({len(report.flags)}):** " + "; ".join(f.id for f in report.flags))

    fy1_stub = outputs.get("fy1_stub")
    if isinstance(fy1_stub, Mapping) and "base" in fy1_stub:
        base_stub = cast(Mapping[str, Any], fy1_stub["base"])
        yq = base_stub.get("ytd_quarters")
        sq = base_stub.get("stub_quarters")
        lines.append("")
        lines.append(f"**FY1 Stub Decomposition ({yq}Q YTD locked + {sq}Q remaining stub, Base):**")
        lines.append("| Line (m) | YTD Locked | Remaining Stub | FY1 Total |")
        lines.append("|---|---:|---:|---:|")
        if "ytd_revenue_m" in base_stub and "stub_revenue_m" in base_stub:
            ytd_r = float(base_stub["ytd_revenue_m"])
            stub_r = float(base_stub["stub_revenue_m"])
            lines.append(f"| Revenue | {ytd_r:,.1f} | {stub_r:,.1f} | {ytd_r + stub_r:,.1f} |")
        if "ytd_ebit_m" in base_stub and "stub_ebit_m" in base_stub:
            ytd_e = float(base_stub["ytd_ebit_m"])
            stub_e = float(base_stub["stub_ebit_m"])
            lines.append(f"| GAAP EBIT | {ytd_e:,.1f} | {stub_e:,.1f} | {ytd_e + stub_e:,.1f} |")
        if "ytd_ufcf_m" in base_stub and "stub_ufcf_m" in base_stub:
            ytd_u = float(base_stub["ytd_ufcf_m"])
            stub_u = float(base_stub["stub_ufcf_m"])
            lines.append(f"| Owner UFCF | {ytd_u:,.1f} | {stub_u:,.1f} | {ytd_u + stub_u:,.1f} |")

    raw_rows = outputs.get("rows")
    if isinstance(raw_rows, list) and raw_rows:
        typed_rows = [
            cast(dict[str, Any], r) for r in cast(list[object], raw_rows) if isinstance(r, dict)
        ]
        by_year: dict[int, dict[str, Any]] = {
            int(r["year"]): r for r in typed_rows if isinstance(r.get("year"), int)
        }
        milestones = [y for y in (1, 5, 10) if y in by_year]
        if milestones:
            lines.append("")
            lines.append("**Base Operating Path (GAAP):**")
            lines.append("| Year | Revenue (m) | GAAP EBIT (m) | GAAP Margin | Owner UFCF (m) |")
            lines.append("|---|---:|---:|---:|---:|")
            for y in milestones:
                r = by_year[y]
                rev = r.get("revenue")
                ebit = r.get("ebit")
                margin = (
                    float(ebit) / float(rev)
                    if isinstance(rev, (int, float))
                    and isinstance(ebit, (int, float))
                    and float(rev) != 0
                    else None
                )
                ufcf = r.get("owner_ufcf", r.get("ufcf"))
                lines.append(
                    f"| Y{y} | {_fmt_num(rev)} | {_fmt_num(ebit)} | {_fmt_pct(margin)} | "
                    f"{_fmt_num(ufcf)} |"
                )

    raw_ranking = detail.get("ranking")
    if isinstance(raw_ranking, list) and raw_ranking and engine.startswith(dcf_drivers.PREFIX):
        typed_ranking = [
            cast(dict[str, Any], r) for r in cast(list[object], raw_ranking) if isinstance(r, dict)
        ]
        top = [r for r in typed_ranking[:3] if "group" in r]
        if top:
            lines.append("")
            lines.append("**Top Sensitivities (swing per share):**")
            for item in top:
                lines.append(
                    f"- `{item['group']}`: swing {_fmt_num(item.get('swing'))} "
                    f"(bear {_fmt_num(item.get('bear'))} / bull {_fmt_num(item.get('bull'))})"
                )

    return "\n".join(lines)
