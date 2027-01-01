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


def test_process_nodes_and_wafer_specs_are_not_figures() -> None:
    prose = (
        "Margins absorbed simultaneous 2-nanometer and 3-nanometer ramp dilution across "
        "12-inch-equivalent wafers, 8-inch fabs, 1.4 nm test runs, and 18-angstrom research."
    )
    assert list(artifacts.figures(prose)) == []
    # Financial/measurement figures beside similar words still require support.
    assert [f.text for f in artifacts.figures("30-day NPL was 5x with 2 inches and 50 mm.")] == [
        "30",
        "5x",
        "2",
        "50",
    ]


def test_facility_generation_and_tier_ordinals_are_not_figures(store: KernelStore) -> None:
    prose = (
        "Arizona Fab 2 and Japan Fab 2 ramped beside Fab 18B, Gen 4 packaging, Gen4 servers, "
        "and Tier 1, Tier 2, and Tier 3 customers."
    )
    assert list(artifacts.figures(prose)) == []

    # Paraphrasing "our second fab" as "Arizona Fab 2 and Japan Fab 2" passes the gate.
    store.begin()
    doc_id = store.insert_one(
        "documents",
        {"issuer_id": 1, "kind": "ir_transcript", "source": "ir", "period_end": END},
    )
    pid = store.insert_one(
        "passages",
        {
            "document_id": doc_id,
            "kind": "turn",
            "locator_json": "{}",
            "speaker": "CEO",
            "text": "Construction on our second fab in Arizona and our second fab in Japan is on track.",
        },
    )
    store.commit()
    ok_body = (
        f"Management confirmed Arizona Fab 2 and Japan Fab 2 remain on schedule for Gen 4 "
        f"Tier 1 demand [p:{pid}]."
    )
    assert artifacts.check(store, ok_body, require_case=False, issuer_id=1)[0] == []

    # Real counts and dollar figures ("2 fabs", "$2 billion", "3 tiers") still require support.
    for unsupported, expected_fig in (
        (f"Management is building 2 fabs this year [p:{pid}].", "2"),
        (f"Arizona Fab 2 capex reached $2 billion [p:{pid}].", "$2 billion"),
        (f"Revenue spanned 3 tiers of pricing [p:{pid}].", "3"),
        (f"Yield jumped Fab 2% on Gen 4x output [p:{pid}].", "2%"),
        (f"The top 5 made the sale [p:{pid}].", "5"),
    ):
        fails, _ = artifacts.check(store, unsupported, require_case=False, issuer_id=1)
        assert any(
            f.reason == "figure_not_in_cited_source" and f.figure == expected_fig for f in fails
        ), (unsupported, fails)


def test_currency_qualified_and_bare_scale_headings() -> None:
    cases = (
        ("Balance Sheets (In NT$ billions) Cash 2,751.06 Dividends (155.59)", "2,751.06 billion"),
        ("Balance Sheets (In NT$ billions) Cash 2,751.06 Dividends (155.59)", "155.59 billion"),
        ("3. Guarantees (in NT$ thousands) TSMC*** 330,050,571", "330,050,571 thousand"),
        ("Results (in $ millions) Revenue 58,443", "$58,443 million"),
        ("Results (in $ billions) Cash 12.4", "$12.4 billion"),
        ("Summary (DKK million) Sales 4,210", "4,210 million"),
        ("Summary (Unit:NT$ million) Assets 9,500", "9,500 million"),
        ("Summary (MILLIONS) Revenue 1,234", "1,234 million"),
        ("Summary (US$ millions, except per share amounts) Revenue 450 EPS 2.50", "$450 million"),
        ('Shipments (Kpcs, 12"-equiv. Wafer) 4,476 4,336', "4,476 thousand"),
    )
    for source, figure_text in cases:
        fig = next(artifacts.figures(figure_text))
        assert artifacts.stated_in(fig, source) is not None, (figure_text, source)

    # "except per share amounts" in branch 2 still excludes decimals.
    eps_fig = next(artifacts.figures("$2.50 million"))
    assert (
        artifacts.stated_in(
            eps_fig, "Summary (US$ millions, except per share amounts) Revenue 450 EPS 2.50"
        )
        is None
    )

    # Parenthetical figures and non-currency English words must NEVER act as scale headings.
    for false_heading in (
        "Acquisitions ($35.5 million) added 120 stores.",
        "Deal (C$66.0 million) closed with 45 units.",
        "Consideration (equivalent to $15.0 million at closing) included 80 items.",
        "Sold (the million) shares across 50 accounts.",
        "Rate (per thousand) reached 25.",
    ):
        for candidate in ("120 million", "45 million", "80 million", "50 million", "25 thousand"):
            assert artifacts.stated_in(next(artifacts.figures(candidate)), false_heading) is None


def test_split_chunk_carries_open_scale_heading_without_leaking_prior_numbers(
    store: KernelStore,
) -> None:
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 10, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar"}],
    )
    store.insert_rows(
        "passages",
        [
            {
                "id": 1231,
                "document_id": 10,
                "kind": "document_text",
                "locator_json": json.dumps({"page": 1, "part": 1}),
                "text": (
                    "(In NT$ billions unless otherwise noted) Net Income 763.06 "
                    'Shipment (Kpcs, 12"-equiv.'
                ),
            },
            {
                "id": 1232,
                "document_id": 10,
                "kind": "document_text",
                "locator_json": json.dumps({"page": 1, "part": 2}),
                "text": (
                    "Wafer) 4,476 4,336 4,085 +3.2% +9.6% "
                    "Balance Sheets (In NT$ billions) Cash 2,751.06"
                ),
            },
        ],
    )
    store.commit()
    ok = (
        "Wafer shipments rose to 4,476 thousand 12-inch-equivalent wafers [p:1232]. "
        "Cash was NT$2,751.06 billion [p:1232]."
    )
    assert artifacts.check(store, ok, require_case=False)[0] == []
    # A number from the earlier chunk does NOT leak into [p:1232].
    leaked, _ = artifacts.check(
        store, "Net income was NT$763.06 billion [p:1232].", require_case=False
    )
    assert [(f.figure, f.reason) for f in leaked] == [
        ("763.06 billion", "figure_not_in_cited_source")
    ]
    # A new heading inside [p:1232] overrides the carried Kpcs heading.
    wrong_scale, _ = artifacts.check(
        store, "Cash was NT$2,751.06 thousand [p:1232].", require_case=False
    )
    assert [(f.figure, f.reason) for f in wrong_scale] == [
        ("2,751.06 thousand", "figure_not_in_cited_source")
    ]


def test_scale_heading_rejects_prose_parentheticals() -> None:
    for prose_source, hallucinated in (
        ("Platform scale (millions of users) added 120 partners.", "$120 million"),
        ("Enterprise reach (thousands of customers) covered 45 regions.", "$45 thousand"),
        ("Search volume (billions of queries) served 80 markets.", "$80 billion"),
        ("Revenue per share (millions of shares) was 12.", "$12 million"),
    ):
        fig = next(artifacts.figures(hallucinated))
        assert artifacts.stated_in(fig, prose_source) is None, (prose_source, hallucinated)

    # Financial currency-qualified "of" parentheticals, trailing ISO/symbol, and comma-less
    # "(Millions except ...)" all work as scale headings and override prior scale headings.
    fig_usd = next(artifacts.figures("$450 million"))
    for valid_heading in (
        "Income Statement (millions of U.S. dollars) Revenue 450",
        "Income Statement (in millions of US$) Revenue 450",
        "Income Statement (in millions of $) Revenue 450",
        "Income Statement (in millions of €) Revenue 450",
        "Income Statement (Millions of US$) Revenue 450",
        "Income Statement (Millions USD) Revenue 450",
        "Income Statement (in millions of Hong Kong dollars) Revenue 450",
        "Income Statement (in millions of Korean won) Revenue 450",
        "Income Statement (in millions of Mexican pesos) Revenue 450",
        "Income Statement (in millions of Swedish kronor) Revenue 450",
    ):
        assert artifacts.stated_in(fig_usd, valid_heading) is not None, valid_heading
    assert (
        artifacts.stated_in(
            next(artifacts.figures("450 thousand")), "Guarantees (in thousands of NT$) Total 450"
        )
        is not None
    )
    no_comma = "Income Statement (Millions except per share data) Revenue 450 EPS 2.50"
    assert artifacts.stated_in(fig_usd, no_comma) is not None
    assert artifacts.stated_in(next(artifacts.figures("$2.50 million")), no_comma) is None
    # Switching from "(in thousands)" to "(in millions of US$)" or "(Millions except ...)" overrides.
    for switched in (
        "Detail (in thousands) Items 900 Summary (Millions except per share data) Revenue 450",
        "Detail (in thousands) Items 900 Summary (in millions of US$) Revenue 450",
        "Detail (in thousands) Items 900 Summary (Millions USD) Revenue 450",
        "Detail (in thousands) Items 900 Summary (in millions of Swedish krona) Revenue 450",
    ):
        assert artifacts.stated_in(fig_usd, switched) is not None, switched
        assert artifacts.stated_in(next(artifacts.figures("$450 thousand")), switched) is None, (
            switched
        )


def test_check_and_save_block_c10_presentation_hygiene_leaks_and_allow_cctlds(
    store: KernelStore,
) -> None:
    dirty_cases = (
        "See passage {p:1} for context.",
        "Price {s:1} and rule {t:npl} leaked.",
        "NPL was 7.3% `[f:1]`.",
        r"NPL was 7.3% \[f:1\].",
        "## Headline [f:1]\nNPL was 7.3% [f:1].",
        "| Metric [f:1] |\n| --- |\n| 7.3% [f:1] |",
        "```text\nNPL 7.3% [f:1]\n```",
        "Fixed after PR #2004 in dcf_drivers.py.",
        "The model is currently not_cleared with a review_note.",
    )
    for body in dirty_cases:
        failures, _ = artifacts.check(store, body, require_case=False, issuer_id=1)
        assert any(f.reason == "presentation_hygiene" for f in failures), body
        res = artifacts.save(
            store, kind="readout", ticker="ACME", period_end=END, body_md=body, input_sha256=body
        )
        assert not res.saved, body

    # Paraguay (.py) / .sh URLs, JS framework names, and "#1 ..." prose must NOT false-positive.
    assert artifacts.hygiene_leaks("#1 in market share [f:1].") == []
    clean_url = (
        "Marketplace listings on https://www.mercadolibre.com.py/item and mercadolibre.com.py "
        "built on Node.js and Next.js saw NPL of 7.3% [f:1]."
    )
    assert artifacts.check(store, clean_url, require_case=False, issuer_id=1)[0] == []
    saved = artifacts.save(
        store,
        kind="readout",
        ticker="ACME",
        period_end=END,
        body_md=clean_url,
        input_sha256="clean-url",
    )
    assert saved.saved


def test_settled_runs_render_facts_once(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    real = artifacts.render_facts

    def counted(*args: Any, **kwargs: Any) -> tuple[str, list[artifacts.GateFailure]]:
        nonlocal calls
        calls += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(artifacts, "render_facts", counted)
    body, failures, _ = artifacts.settled(store, "NPL was {f:1}.", require_case=False, issuer_id=1)
    assert calls == 1
    assert failures == [] and "7.3% [f:1]" in body
