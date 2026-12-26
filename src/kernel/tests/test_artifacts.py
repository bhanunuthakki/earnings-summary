"""Who may admit a marked estimate: only a caller that keeps the citation list, where each one is
recorded. The other rules are in ``test_gate_v15``. Synthetic issuer; no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, dcf_assume, lenses
from kernel.store import KernelStore

END = "2026-09-30"
ESTIMATE = "Scenario: if NPL rose to 9.0% [e:scenario@FY2028] from 7.3% [f:1], losses would follow."


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.ensure_metrics([{"key": "kpi:ACME:npl", "family": "kpi", "label": "NPL ratio"}])
    npl: dict[str, Any] = {"id": 1, "issuer_id": 1, "metric_key": "kpi:ACME:npl", "value": 7.3}
    npl |= {"period_end": END, "period_type": "Q3", "unit": "percent", "dims_json": "{}"}
    kernel.insert_one("facts", npl | {"kind": "reported", "status": "admitted"})
    kernel.commit()
    yield kernel
    kernel.close()


def test_save_admits_an_estimate_and_keeps_it_on_record(store: KernelStore) -> None:
    result = artifacts.save(
        store, kind="research_memo", ticker="ACME", period_end=END, body_md=ESTIMATE,
        input_sha256="a",
    )  # fmt: skip
    assert result.saved and result.artifact_id is not None, result.failures
    row = store.artifact_by_id(result.artifact_id)
    assert row is not None and row["verification"] == artifacts.GATE_VERSION
    kept = [c for c in json.loads(row["citations_json"]) if c.get("lane") == "analyst_estimate"]
    assert [(c["figure"], c["cite"], c["sentence"]) for c in kept] == [("9.0%", "[f:1]", ESTIMATE)]
    assert [c["period"] for c in kept] == ["FY2028"]


def test_a_caller_that_keeps_no_citations_admits_no_estimate(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures, citations = artifacts.check(store, ESTIMATE, require_case=False)
    assert [(f.figure, f.reason) for f in failures] == [("9.0%", "estimate_not_recorded")]
    assert all("lane" not in c for c in citations)

    refused = dcf_assume._gate(store, ESTIMATE)  # pyright: ignore[reportPrivateUsage]
    assert [f["figure"] for f in refused] == ["9.0%"]

    def book(*_: object) -> tuple[dict[str, Any], dict[str, str], set[str]]:
        return {"as_of": END, "style_loadings": {}}, {}, set()

    def writer(prompt: str, ticker: str) -> str:
        return ESTIMATE

    monkeypatch.setattr(lenses, "book_evidence", book)
    done = lenses.write_book(store, writer, today=dt.date(2026, 11, 20), force=True)
    assert done.status == "refused" and [f["figure"] for f in done.failures] == ["9.0%"]
