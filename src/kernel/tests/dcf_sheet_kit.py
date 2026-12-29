"""Helpers of the workbook tests: a stored run, invented evidence around it, and a recalculation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from kernel import dcf
from kernel.store import KernelStore

ON = "2026-11-20"
_YEARS = ("2023-12-31", "2024-12-31", "2025-12-31")
_QUARTERS = (
    ("2025-03-31", "Q1", 0.24),
    ("2025-06-30", "Q2", 0.25),
    ("2025-09-30", "Q3", 0.25),
    ("2026-03-31", "Q1", 0.27),
    ("2026-06-30", "Q2", 0.28),
    ("2026-09-30", "Q3", 0.29),
)
_FLOWS = {  # of the year 2025, in millions
    "revenue": 950.0,
    "gross_profit": 740.0,
    "operating_income": 90.0,
    "stock_based_compensation": 130.0,
    "amortization_of_intangible_assets": 20.0,
    "net_cash_from_operating": 300.0,
    "capital_expenditure": -50.0,
}
_BALANCES = {"cash_and_equivalents": 350.0, "short_term_investments": 150.0}
CONSENSUS = {"revenue": (1_050.0, 1_250.0, 1_450.0), "eps": (2.0, 2.4, 2.9)}  # 2026 to 2028


def year_to_date() -> dict[str, float]:
    """The inputs of a run for the reported part of 2026: the sums of the filed quarters."""
    part = sum(share for end, _, share in _QUARTERS if end.startswith("2026"))
    names = {
        "operating_cash_flow": "net_cash_from_operating",
        "capex": "capital_expenditure",
        "sbc": "stock_based_compensation",
    }
    return {f"ytd:{k}_m": round(abs(_FLOWS[name]) * part, 6) for k, name in names.items()}


def store_for(path: Path, *tickers: str) -> KernelStore:
    store = KernelStore.create(path / "k.db")
    rows = [
        {"id": n, "ticker": t, "list_type": "portfolio", "name": f"{t.title()} Example"}
        for n, t in enumerate(tickers, 1)
    ]
    store.insert_rows("issuers", rows)
    store.commit()
    return store


def saved(
    store: KernelStore,
    ticker: str,
    engine: str,
    inputs: dict[str, Any],
    *,
    on: str = ON,
    source: dict[str, Any] | None = None,
) -> sqlite3.Row:
    held = {"kind": "test", **(source or {})}
    row = dcf.save(store, ticker, engine, dict(inputs), on=on, source=held, price_cite=None)
    store.commit()
    return row


def evidence(
    store: KernelStore,
    ticker: str,
    on: str = ON,
    *,
    price: float = 30.0,
    treasury: float = 4.0,
    consensus: Mapping[str, Sequence[float]] = CONSENSUS,
) -> None:
    """Three reported years with their quarters, a consensus, peer multiples, a Treasury yield, a
    price and one full-year guide; every figure is invented."""
    issuer = store.issuer_id(ticker)
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 900, "issuer_id": issuer, "kind": "sec_annual_report", "source": "sec_edgar"}],
    )
    held: list[tuple[str, str, str, float]] = []
    for name, value in _FLOWS.items():
        held += [(name, end, "FY", value * 0.8 ** (2 - n)) for n, end in enumerate(_YEARS)]
        held += [(name, end, kind, value * part) for end, kind, part in _QUARTERS]
    for name, value in _BALANCES.items():
        held += [(name, _YEARS[-1], "FY", value), (name, "2026-09-30", "Q3", value)]
    store.ensure_metrics(
        [
            {"key": f"fin:{k}", "family": "financial", "label": k.replace("_", " ")}
            for k in (*_FLOWS, *_BALANCES)
        ]
        + [{"key": "claim:revenue", "family": "kpi", "label": "guidance"}]
    )
    shared = {"issuer_id": issuer, "document_id": 900, "status": "admitted"}
    bounds = {"comparator": "range", "low": 1.0e9, "high": 1.1e9, "formula": None, "span": "year"}
    store.insert_rows(
        "facts",
        [
            {
                **shared,
                "metric_key": f"fin:{name}",
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": value * 1e6,
                "unit": "USD",
                "raw_value_text": str(value),
                "kind": "reported",
                "extractor": "kernel.extract.test",
            }
            for name, end, kind, value in held
        ],
    )
    store.insert_rows(
        "facts",
        [
            {
                **shared,
                "metric_key": "claim:revenue",
                "period_end": "2026-12-31",
                "dims_json": json.dumps({"made": "2026-10-28", "span": "year"}),
                "value": 1.0e9,
                "text_value": json.dumps(bounds, sort_keys=True),
                "unit": "USD",
                "excerpt": "We expect revenue of $1.0 to $1.1 billion.",
                "speaker": "CFO",
                "kind": "management_claim",
            }
        ],
    )

    def dated(key: str, value: float, day: str, kind: str, unit: str, **more: Any) -> Any:
        return {
            "series_key": key,
            "ticker": key.split(":")[1],
            "kind": kind,
            "observed_on": day,
            "value": value,
            "unit": unit,
            "currency": "USD",
            "publisher": "test",
            "detail_json": json.dumps(more) if more else None,
            "captured_at": f"{day}T00:00:00+00:00",
            "supersedes_id": None,
        }

    rows = [
        dated("macro:us_10y", treasury, on, "price", "pct") | {"ticker": "MACRO"},
        dated(f"price:{ticker}", price, on, "price", "USD"),
        dated(f"valuation:{ticker}:peer_forward_pe_median", 24.0, on, "valuation", "x"),
    ]
    for n, (millions, eps) in enumerate(zip(consensus["revenue"], consensus["eps"], strict=True)):
        revenue = millions * 1e6
        trend = {"trend": {"90": revenue * 0.98}}
        end = f"{2026 + n}-12-31"
        rows.append(
            dated(f"consensus:{ticker}:revenue:{end}", revenue, on, "consensus", "USD", **trend)
        )
        rows.append(dated(f"consensus:{ticker}:eps:{end}", eps, on, "consensus", "per_share"))
    for n in range(9):
        day = f"2026-{n + 3:02d}-10"
        rows.append(dated(f"valuation:{ticker}:forward_pe", 20.0 + n, day, "valuation", "x"))
    for name, multiple in (("CRM", 18.0), ("SAP", 24.0), ("WDAY", 21.0), ("MNDY", 60.0)):
        rows.append(dated(f"valuation:{name}:forward_pe", multiple, on, "valuation", "x"))
    store.add_series(rows)
    store.commit()
