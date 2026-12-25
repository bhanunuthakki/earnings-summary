"""``scale.scan`` marks scale errors suspect; ``risk.save_fits`` stores the evaluation fit.
Synthetic data only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from kernel import facts, reader, risk, scale
from kernel.store import KernelStore

ENDS = ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30", "2026-12-31"]


def _facts(metric: str, values: list[float], first_id: int) -> list[dict[str, Any]]:
    return [
        {
            "id": first_id + i,
            "issuer_id": 1,
            "metric_key": metric,
            "period_end": end,
            "period_type": "Q",
            "dims_json": "[]",
            "value": value,
            "unit": "count",
            "currency": None,
            "kind": "reported",
            "document_id": 1,
            "extractor": "synthetic",
            "captured_at": "2026-11-01T00:00:00",
            "status": "admitted",
        }
        for i, (end, value) in enumerate(zip(ENDS, values, strict=False))
    ]


def _store(tmp_path: Path) -> KernelStore:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    store.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    store.insert_rows(
        "documents",
        [{"id": 1, "issuer_id": 1, "kind": "sec_10q", "source": "sec", "filed_at": "2026-11-01"}],
    )
    keys = ["kpi:net_adds", "kpi:net_income", "kpi:short"]
    store.insert_rows(
        "metrics", [{"key": k, "issuer_id": None, "family": "kpi", "label": k} for k in keys]
    )
    store.insert_rows(
        "facts",
        _facts("kpi:net_adds", [5.0e6, 5.2e6, 3.1e-6, 5.5e6, 5.8e6], 1)  # a units slip
        + _facts("kpi:net_income", [-4.0e6, 2.0e6, 3.0e9, 1.0e6], 10)  # crosses zero: skipped
        + _facts("kpi:short", [1.0, 2.0, 9.0e6], 20),  # three points: too short to judge
    )
    store.commit()
    return store


def test_a_scale_slip_is_marked_suspect_without_touching_the_fact(tmp_path: Path) -> None:
    store = _store(tmp_path)
    got = scale.scan(store, ["ACME", "NONE"])
    assert [(m["ticker"], m["fact_id"], m["period_end"]) for m in got["marked"]] == [
        ("ACME", 3, "2026-06-30")
    ]
    assert got["marked"][0]["ratio"] < 1e-12 and got["already_decided"] == 0
    assert store.conn.execute("SELECT value FROM facts WHERE id = 3").fetchone()[0] == 3.1e-6
    decision = store.fact_decisions(1)[-1]
    assert (decision["action"], decision["decided_by"]) == ("reject", "kernel.scale")
    assert str(decision["rationale"]).startswith("suspect scale: 3.1e-06 is")
    # the resolver leaves it out, so readouts and guards never judge on it
    resolved = facts.get(store, "ACME", ["kpi:net_adds"])
    assert resolved.one("kpi:net_adds", "2026-06-30") is None
    assert resolved.one("kpi:net_adds", "2026-09-30") is not None
    page = reader.company(store, "ACME", tmp_path)
    assert "reject <small class='k-label'>kernel.scale</small>" in page
    assert "suspect scale" in page
    # a later pass does not mark it twice, nor again once the owner cleared it
    assert scale.scan(store, ["ACME"]) == {"marked": [], "already_decided": 1}
    facts.override(store, 3, "clear", "checked: the filing says 3.1 million")
    assert scale.scan(store, ["ACME"])["marked"] == []
    assert facts.get(store, "ACME", ["kpi:net_adds"]).one("kpi:net_adds", "2026-06-30")
    store.close()


def test_an_evaluation_fit_is_stored_daily_and_shown_on_the_list(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    for ticker in ("ACME", "SPY"):
        store.add_to_list("evaluation", ticker, added_at="2026-11-01")
    store.commit()
    assert risk.save_fits(store, ["acme", "SPY"], "2026-11-30") == {"stored": ["ACME"]}
    row = store.series(f"{risk.FIT}ACME", latest_only=True)[-1]
    detail = json.loads(row["detail_json"])
    assert (row["value"], row["kind"], detail["tone"], detail["partial"]) == (
        1.0,
        "weight",
        "neutral",
        True,
    )
    page = reader.today(store, "2026-06-30", tmp_path)
    assert "aria-sort='descending'><button type='button' class='th'>Fit</button></th>" in page
    assert "1.00 <small class='k-label'>neutral partial</small>" in page
    assert "<td class='num'>—</td>" in page  # the fund has no fit, as in legacy
    store.close()
