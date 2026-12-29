"""What depends on who asks the gate: a marked estimate is admitted only for a caller that keeps the
citation list, where each one is recorded, and a text about one issuer cites no other issuer's facts.
The other rules are in ``test_gate_v15``. Synthetic issuers; no network, no LLM."""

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


@pytest.fixture
def rival(store: KernelStore) -> int:
    """BETA's revenue, equal to nothing of ACME's; ACME's NPL ratio stays ``[f:1]``."""
    store.begin()
    store.insert_rows("issuers", [{"id": 2, "ticker": "BETA"}])
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    revenue: dict[str, Any] = {"issuer_id": 2, "metric_key": "fin:revenue", "value": 64.6e9}
    revenue |= {"period_end": END, "period_type": "Q3", "unit": "USD", "currency": "USD"}
    fact_id = store.insert_one("facts", revenue | {"kind": "reported", "status": "admitted"})
    store.commit()
    return fact_id


def test_a_text_about_one_issuer_cites_no_fact_of_another(store: KernelStore, rival: int) -> None:
    body = f"NPL was 7.3% [f:1]. Revenue was $64.6 billion [f:{rival}]."
    told = (
        f"{artifacts.ISSUER_MISMATCH}: [f:{rival}] is a fact of BETA (issuer 2), "
        "not of the text's issuer (1)"
    )
    failures, _ = artifacts.check(store, body, require_case=False, issuer_id=1)
    assert [(f.figure, f.reason) for f in failures] == [(f"[f:{rival}]", told)]
    _, refused, _ = artifacts.settled(store, body, require_case=False, issuer_id=1)
    assert refused == failures

    def saved(ticker: str, text: str) -> artifacts.SaveResult:
        return artifacts.save(
            store, kind="readout", ticker=ticker, period_end=END, body_md=text, input_sha256=text
        )

    result = saved("ACME", body)
    assert not result.saved and result.failures == failures
    assert store.artifact(kind="readout", issuer_id=1, period_end=END) is None
    assert saved("ACME", "NPL was 7.3% [f:1].").saved
    assert saved("BETA", f"Revenue was $64.6 billion [f:{rival}].").saved
    # The dangling cite alone is refused too, with no figure beside it.
    assert [f.reason for f in saved("ACME", f"Revenue grew [f:{rival}].").failures] == [told]


def test_a_text_about_several_issuers_cites_each_of_them(store: KernelStore, rival: int) -> None:
    body = f"ACME's NPL ratio was 7.3% [f:1]; BETA's revenue was $64.6 billion [f:{rival}]."
    assert artifacts.check(store, body, require_case=False)[0] == []
    assert artifacts.check(store, body, require_case=False, issuer_id=None)[0] == []
    assert artifacts.settled(store, body, require_case=False)[1] == []


def test_multi_month_period_labels_and_ordered_list_markers_are_not_figures() -> None:
    assert (
        list(artifacts.figures("Revenue rose in 9M 2026 and 6M 2025, matching 3M and 12M.")) == []
    )
    assert [f.value for f in artifacts.figures("Revenue was $9M in 9M 2026.")] == [9_000_000.0]
    body = "1. First point without numbers.\n2. Second point with 2026 outlook."
    assert [f.text for s in artifacts.sentences(body) for f in artifacts.figures(s)] == []
