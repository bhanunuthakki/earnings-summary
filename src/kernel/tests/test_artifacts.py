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
    # Financial figures (multiples, currency, percents) still require support; bare non-financial
    # counts/measurements ("30-day", "2 inches", "50 mm") are ignored by the inverted rule.
    assert [f.text for f in artifacts.figures("30-day NPL was 5x with 2 inches and 50 mm.")] == [
        "5x"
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

    # Financial figures ("$2 billion", "2%", "4x") still require support; bare counts are ignored.
    for unsupported, expected_fig in (
        (f"Arizona Fab 2 capex reached $2 billion [p:{pid}].", "$2 billion"),
        (f"Yield jumped Fab 2% on Gen 4x output [p:{pid}].", "2%"),
        (f"Valuation reached 4x sales [p:{pid}].", "4x"),
    ):
        fails, _ = artifacts.check(store, unsupported, require_case=False, issuer_id=1)
        assert any(
            f.reason == "figure_not_in_cited_source" and f.figure == expected_fig for f in fails
        ), (unsupported, fails)
    for bare_ok in (
        f"Management is building 2 fabs this year [p:{pid}].",
        f"Revenue spanned 3 tiers of pricing [p:{pid}].",
        f"The top 5 made the sale [p:{pid}].",
    ):
        assert artifacts.check(store, bare_ok, require_case=False, issuer_id=1)[0] == [], bare_ok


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


def test_token_bypass_skips_regex_and_blocks_warped_tokens(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two-string bypass: {f:1} renders to 7.3% [f:1] without invoking _fact_supports on its span,
    # while a typed figure in the same sentence is still verified against its citation.
    support_calls: list[str] = []
    real_supports = artifacts._fact_supports  # pyright: ignore[reportPrivateUsage]

    def spy(figure: Any, row: Any, *args: Any, **kwargs: Any) -> bool:
        support_calls.append(figure.text)
        return real_supports(figure, row, *args, **kwargs)

    monkeypatch.setattr(artifacts, "_fact_supports", spy)
    body, failures, _ = artifacts.settled(store, "NPL was {f:1}.", require_case=False, issuer_id=1)
    assert failures == [] and body == "NPL was 7.3% [f:1]."
    assert support_calls == []

    # Mixed sentences in either order: {f:1} skips regex matching, typed wrong figure still fails,
    # and GateFailure.sentence contains the real rendered text (never an internal placeholder).
    for mixed_body, bad_fig in (
        ("NPL was {f:1} versus 9.9% [f:1].", "9.9%"),
        ("12% versus {f:1}.", "12%"),
    ):
        _, mixed_fails, _ = artifacts.settled(store, mixed_body, require_case=False, issuer_id=1)
        assert any(
            f.reason == "figure_not_in_cited_source"
            and f.figure == bad_fig
            and "7.3% [f:1]" in f.sentence
            and "\x00" not in f.sentence
            for f in mixed_fails
        ), (mixed_body, mixed_fails)

    # Warped tokens with adjacent digit, sign, currency, scale, or unit fail with warped_fact_token.
    for bad in (
        "NPL was 1{f:1}.",
        "NPL was 1,{f:1}.",
        "NPL was ${f:1}.",
        "NPL was **$** {f:1}.",
        "NPL was +{f:1}.",
        "NPL was -{f:1}.",
        "NPL was \u2013{f:1}.",
        "NPL was \u2212{f:1}.",
        "NPL was \u2212 {f:1}.",
        "NPL was USD {f:1}.",
        "NPL was **USD** {f:1}.",
        "NPL was {f:1}%.",
        "NPL was {f:1} %.",
        "NPL was {f:1}€.",
        "NPL was {f:1} $.",
        "NPL was {f:1},000.",
        "NPL was {f:1}.5.",
        "NPL was {f:1} million.",
        "NPL was {f:1}-million.",
        "NPL was {f:1} **million**.",
        "NPL was {f:1} [f:1] million.",
        "NPL was **{f:1}** million.",
        "NPL was {f:1}M.",
        "NPL was {f:1}MM.",
        "NPL was {f:1}B.",
        "NPL was {f:1} USD.",
        "NPL was {f:1}x.",
        "NPL was {f:1} bp.",
        "NPL was {f:1} bps.",
    ):
        _, warped_fails, _ = artifacts.settled(store, bad, require_case=False, issuer_id=1)
        assert any(f.reason == "warped_fact_token" for f in warped_fails), bad

    # Normal prose after tokens (m/m, K-12, B-rated, B2B, M&A, USD-denominated, bullets) passes.
    assert not artifacts.token_warped("NPL was ", " K-12 lending.")
    for ok_prose in (
        "NPL was {f:1} m/m.",
        "NPL was {f:1} B-rated loans.",
        "NPL was {f:1} B2B exposure.",
        "NPL was {f:1} M&A book.",
        "NPL was {f:1} USD-denominated loans.",
        "- {f:1} reported NPL.",
    ):
        _, ok_fails, _ = artifacts.settled(store, ok_prose, require_case=False, issuer_id=1)
        assert ok_fails == [], (ok_prose, ok_fails)

    # Valid ranges (with or without explicit cite) do not trip warped_fact_token.
    metric_key = str(store.facts_by_id([1])[0]["metric_key"])
    store.begin()
    f2 = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": metric_key,
            "period_end": "2025-09-30",
            "period_type": "Q3",
            "value": 6.8,
            "unit": "percent",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    rendered_range, range_fails, _ = artifacts.settled(
        store, f"NPL ranged {{f:{f2}}}-{{f:1}}.", require_case=False, issuer_id=1
    )
    assert range_fails == []
    assert rendered_range == f"NPL ranged 6.8% [f:{f2}]-7.3% [f:1]."
    _, explicit_range_fails, _ = artifacts.settled(
        store, f"NPL ranged {{f:{f2}}} [f:{f2}]-{{f:1}}.", require_case=False, issuer_id=1
    )
    assert explicit_range_fails == []


def test_slot_state_and_supersession_gate_acceptance_matrix(store: KernelStore) -> None:
    from kernel import facts

    store.begin()
    store.ensure_metrics(
        [{"key": "fin:revenue", "family": "financial", "label": "Revenue", "issuer_id": None}]
    )
    doc_pr = store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "source": "sec_8k",
            "kind": "press_release",
            "period_end": END,
            "filed_at": "2026-01-20",
            "fetched_at": "2026-01-20T12:00:00Z",
            "sha256": "pr-doc-1",
        },
    )
    doc_10k_same = store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "source": "sec_edgar",
            "kind": "sec_10k",
            "period_end": END,
            "filed_at": "2026-02-15",
            "fetched_at": "2026-02-15T12:00:00Z",
            "sha256": "10k-doc-same",
        },
    )
    doc_10k_restate = store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "source": "sec_edgar",
            "kind": "sec_10k",
            "period_end": END,
            "filed_at": "2026-04-20",
            "fetched_at": "2026-04-20T12:00:00Z",
            "sha256": "10k-doc-restate",
        },
    )
    f_pr = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_pr,
            "metric_key": "fin:revenue",
            "period_end": END,
            "period_type": "Q4",
            "value": 100.0e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()

    # 1. Valid fact passes with no superseder.
    assert facts.slot_state(store, [f_pr])[f_pr] == facts.SlotState(f_pr, "valid", None)
    assert (
        artifacts.settled(store, f"Revenue was {{f:{f_pr}}}.", require_case=False, issuer_id=1)[1]
        == []
    )

    # 2. Same-value superseder (higher tier 10-K confirming PR) passes silently.
    store.begin()
    f_same = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_10k_same,
            "metric_key": "fin:revenue",
            "period_end": END,
            "period_type": "Q4",
            "value": 100.0e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    assert facts.slot_state(store, [f_pr])[f_pr] == facts.SlotState(
        f_pr, "same_value_superseded", f_same
    )
    assert (
        artifacts.settled(store, f"Revenue was {{f:{f_pr}}}.", require_case=False, issuer_id=1)[1]
        == []
    )

    # 3. Different-value superseder (restatement) blocks standalone cite and names replacement.
    store.begin()
    f_restate = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_10k_restate,
            "metric_key": "fin:revenue",
            "period_end": END,
            "period_type": "Q4",
            "value": 92.0e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    assert facts.slot_state(store, [f_pr])[f_pr] == facts.SlotState(f_pr, "superseded", f_restate)
    _, sup_fails, _ = artifacts.settled(
        store, f"Revenue was {{f:{f_pr}}}.", require_case=False, issuer_id=1
    )
    assert len(sup_fails) == 1
    assert sup_fails[0].reason == "superseded_fact"
    assert f"[f:{f_restate}]" in sup_fails[0].detail

    # 4. Co-citing old + replacement in EVERY sentence citing old passes (even after "vs.");
    #    one valid restatement sentence does NOT excuse a second standalone sentence.
    for cocite_body in (
        f"Revenue was restated from {{f:{f_pr}}} to {{f:{f_restate}}}.",
        f"Revenue was restated to {{f:{f_restate}}} vs. {{f:{f_pr}}}.",
    ):
        _, cocite_fails, _ = artifacts.settled(store, cocite_body, require_case=False, issuer_id=1)
        assert cocite_fails == [], (cocite_body, cocite_fails)
    _, leak_fails, _ = artifacts.settled(
        store,
        f"Revenue was restated from {{f:{f_pr}}} to {{f:{f_restate}}}. Revenue was {{f:{f_pr}}}.",
        require_case=False,
        issuer_id=1,
    )
    assert any(f.reason == "superseded_fact" and f.figure == f"[f:{f_pr}]" for f in leak_fails)

    # 5. Historical as_of before restatement publication date ignores post-as_of superseder
    #    AND blocks look-ahead citation of a fact filed after as_of (future_fact).
    assert facts.slot_state(store, [f_pr], as_of="2026-03-01")[f_pr] == facts.SlotState(
        f_pr, "same_value_superseded", f_same
    )
    assert (
        facts.slot_state(store, [f_restate], as_of="2026-03-01")[f_restate].status
        == "not_yet_published"
    )
    _, hist_fails, _ = artifacts.settled(
        store,
        f"Revenue was {{f:{f_pr}}}.",
        require_case=False,
        issuer_id=1,
        as_of="2026-03-01",
    )
    assert hist_fails == []
    _, future_fails, _ = artifacts.settled(
        store,
        f"Revenue was {{f:{f_restate}}}.",
        require_case=False,
        issuer_id=1,
        as_of="2026-03-01",
    )
    assert any(f.reason == "future_fact" and f.figure == f"[f:{f_restate}]" for f in future_fails)

    # 6. Owner-rejected fact blocks standalone, co-cited with the active winner, AND even when
    #    as_of predates the rejection (rejections fix bad parses and always apply).
    facts.override(store, f_restate, "reject", "bad parse")
    assert facts.slot_state(store, [f_restate], as_of="2026-05-01")[f_restate].status == "rejected"
    for rej_body, cutoff in (
        (f"Revenue was {{f:{f_restate}}}.", None),
        (f"Revenue moved from {{f:{f_restate}}} to {{f:{f_same}}}.", "2026-05-01"),
        (f"Revenue was {{f:{f_restate}}}.", "2026-04-25"),
    ):
        _, rej_fails, _ = artifacts.settled(
            store, rej_body, require_case=False, issuer_id=1, as_of=cutoff
        )
        assert any(
            f.reason == "superseded_fact"
            and f.figure == f"[f:{f_restate}]"
            and f.detail == f"owner rejected; use [f:{f_same}]"
            for f in rej_fails
        ), (rej_body, cutoff, rej_fails)

    # 6b. Owner pick recorded in next-day UTC still applies for local-day as_of.
    facts.override(store, f_pr, "pick", "prefer PR figure")
    store.begin()
    store.conn.execute(
        "UPDATE fact_decisions SET decided_at = '2026-12-02T01:30:00+00:00' "
        "WHERE action = 'pick' AND issuer_id = 1"
    )
    store.commit()
    assert facts.slot_state(store, [f_pr], as_of="2026-12-01")[f_pr] == facts.SlotState(
        f_pr, "valid", None
    )

    # 7. Unit normalization (7.3 percent == 0.073 ratio) and currency check (100 USD != 100 TWD).
    store.begin()
    store.ensure_metrics(
        [
            {"key": "kpi:gm", "family": "kpi", "label": "Gross Margin", "issuer_id": None},
            {"key": "fin:cash", "family": "financial", "label": "Cash", "issuer_id": None},
        ]
    )
    f_pct = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_pr,
            "metric_key": "kpi:gm",
            "period_end": END,
            "period_type": "Q4",
            "value": 7.3,
            "unit": "percent",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    f_ratio = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_10k_same,
            "metric_key": "kpi:gm",
            "period_end": END,
            "period_type": "Q4",
            "value": 0.073,
            "unit": "ratio",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    f_usd = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_pr,
            "metric_key": "fin:cash",
            "period_end": END,
            "period_type": "Q4",
            "value": 100.0,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    f_twd = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc_10k_same,
            "metric_key": "fin:cash",
            "period_end": END,
            "period_type": "Q4",
            "value": 100.0,
            "unit": "TWD",
            "currency": "TWD",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    store.commit()
    unit_states = facts.slot_state(store, [f_pct, f_usd])
    assert unit_states[f_pct] == facts.SlotState(f_pct, "same_value_superseded", f_ratio)
    assert unit_states[f_usd] == facts.SlotState(f_usd, "superseded", f_twd)


def test_inverted_financial_gate_allowlist_and_prose_digit_exemption(store: KernelStore) -> None:
    """PR 3: only financial figures (currency, %, pp, bps, x, scale, range partner, [e:]) fail
    when uncited/wrong; non-financial prose digits pass cleanly with zero blocklist regexes."""
    # Non-financial prose digits pass without citations or blocklist whack-a-mole.
    prose_only = (
        "1. In 2026 (as of 2026-11-28 and December 28, 2026), under IAS 34, IFRS 15, ASC 606, "
        "and Topic 842 in the 10-K and 20-F, phase 3 trials and Year-10 / Year-11 cohorts across "
        "3M, 6M, 9M 2026, 12M, Q3-26, 3Q'26, FY'28, Sep-24, 7974.T, 2330.TW, 005930.KS, "
        "2-nanometer, 3 nm, 12-inch, 18-angstrom, Fab 2, Fab 18B, Gen 4, Tier 1, top-1 weight, "
        "K-12 lending, Rule of 40, over 90 days, 30-day windows, and 2 fabs all tracked."
    )
    assert artifacts.check(store, prose_only, require_case=False, issuer_id=1)[0] == []
    # Bare 4-digit year right before an ISO currency word is NOT a currency amount.
    assert (
        artifacts.check(
            store, "In 2026 USD revenue grew 7.3% [f:1].", require_case=False, issuer_id=1
        )[0]
        == []
    )

    # Every financial shape MUST still be flagged when uncited.
    for bad, expected in (
        ("Revenue was $64.6 billion.", "$64.6 billion"),
        ("Sales hit €12M.", "€12M"),
        ("Price was £450.", "£450"),
        ("Cash stood at USD 100.", "100"),
        ("Revenue was TWD 920 billion.", "920 billion"),
        ("Costs were 100 EUR.", "100"),
        ("Margin was 7.3%.", "7.3%"),
        ("Drag was (5.2)%.", "5.2"),
        ("Spread widened 1.7 percentage points.", "1.7 percentage points"),
        ("Margin fell 1.2 pp.", "1.2 pp"),
        ("Yield rose 45 bps.", "45 bps"),
        ("Stock trades at 14.0x.", "14.0x"),
        ("Users reached 500 million.", "500 million"),
        ("Shipments were 4,476 thousand.", "4,476 thousand"),
        ("Guide was 6-8%.", "6"),
        ("Capex ran $3-4.", "$3"),
    ):
        fails, _ = artifacts.check(store, bad, require_case=False, issuer_id=1)
        assert any(f.reason == "uncited_figure" and f.figure == expected for f in fails), (
            bad,
            fails,
        )
    # Range partner on the right of a bare currency range ($3-4) is also checked.
    range_fails, _ = artifacts.check(store, "Capex ran $3-4.", require_case=False, issuer_id=1)
    assert [(f.figure, f.reason) for f in range_fails] == [
        ("$3", "uncited_figure"),
        ("4", "uncited_figure"),
    ]

    # P0-1 regression: attached single-letter scale/multiple ranges & slashes are NOT dropped.
    assert [f.text for f in artifacts.figures("Guidance is $5B-$6B.")] == ["$5B", "$6B"]
    assert [f.text for f in artifacts.figures("Revenue was $50M-60M and $25M-$30M.")] == [
        "$50M",
        "60M",
        "$25M",
        "$30M",
    ]
    assert [f.text for f in artifacts.figures("ARR was $10M/year and capex $100K/day.")] == [
        "$10M",
        "$100K",
    ]
    assert [f.text for f in artifacts.figures("Stock trades at 12x/10x or 14x/share.")] == [
        "12x",
        "10x",
        "14x",
    ]
    assert [f.text for f in artifacts.figures("Guidance was USD 12M.")] == ["12M"]
    assert list(artifacts.figures("Item 1B, phase 2b, and fab 18b had no figures.")) == []

    # P0-2 regression: source dates/forms/standards/periods/tickers never wildcard-match stated_in.
    for prose_fig, source_text in (
        ("28%", "Filed on 2026-11-28."),
        ("$28 billion", "(In billions) Report dated December 28, 2026."),
        ("$31 million", "(In millions) Three Months Ended March 31, 2026."),
        ("$10 million", "(In millions) See Form 10-K."),
        ("$34 million", "(In millions) Under IAS 34."),
        ("34%", "Prepared under IAS 34."),
        ("10%", "See Form 10-K for details."),
        ("26%", "Results for Q3-26 were strong."),
        ("$2.00", "Arizona Fab 2 ramped 2-nanometer wafers."),
        ("$2,330", "TSMC (2330.TW) reported results."),
    ):
        assert artifacts.stated_in(next(artifacts.figures(prose_fig)), source_text) is None, (
            prose_fig,
            source_text,
        )

    # P0-3 regression: forward range-unit inheritance never hijacks period/ordinal digits.
    assert [
        f.text
        for f in artifacts.figures(
            "Pre-SBC operating margins expand from 29.0% in Year 1 to 37.0% by Year 5."
        )
    ] == ["29.0%", "37.0%"]
    assert [
        f.text for f in artifacts.figures("Revenue climbs from $10B in Q3-26 to $15B in Q4-26.")
    ] == ["$10B", "$15B"]
    assert [
        f.text for f in artifacts.figures("Margin rises from 48% in FY'26 to 52% in FY'27.")
    ] == ["48%", "52%"]
    assert [
        f.text for f in artifacts.figures("Capex shifted from Fab 2 to $5 billion in Fab 3.")
    ] == ["$5 billion"]
    assert [f.text for f in artifacts.figures("Pricing moved from Tier 1 to 20% discount.")] == [
        "20%"
    ]
    assert [f.text for f in artifacts.figures("Output shifted from phase 3 to 40% share.")] == [
        "40%"
    ]

    # P1-2 regression: prefixed dollar signs, negative/paren ISO amounts, trailing-ISO & negative
    # ranges, and bp/pct/cents units are all captured.
    for text, expected_texts in (
        ("HK$100, A$50, S$80, MX$20.", ["100", "50", "80", "20"]),
        (
            "Operating loss was USD -100, USD (100), TWD -12.35, (100) EUR.",
            ["100", "100", "12.35", "100"],
        ),
        ("Guidance is 135-145 USD and 135 to 145 EUR.", ["135", "145", "135", "145"]),
        ("Growth was -5.2 to -3.1% and -3.0--2.5%.", ["5.2", "3.1%", "3.0", "2.5%"]),
        (
            "Margin rose 45 bp, 1 basis point, 15 pct; EPS fell 15 cents and 50¢.",
            ["45 bp", "1 basis point", "15 pct", "15 cents", "50¢"],
        ),
        (
            "Revenue fell by 5-8%; margin rose by 100-150 bps; stock trades on 12-14x; capex came in 10-12%; costs rose by 100-120 EUR.",
            ["5", "8%", "100", "150 bps", "12", "14x", "10", "12%", "100", "120"],
        ),
    ):
        assert [f.text for f in artifacts.figures(text)] == expected_texts, text

    # P1-3 regression: range_partner does not fire across em-dashes, cites, or scaled amounts.
    for ok_after_dash in (
        "NPL was 7.3% [f:1] — 2 reasons explain the beat.",
        "Price was $120 [s:1] — 2 drivers matter most.",
        "Revenue hit $10 billion — 2 fabs are ramping.",
        "EPS was $5.00 — 3 quarters remain.",
    ):
        assert len(list(artifacts.figures(ok_after_dash))) == 1, ok_after_dash


def test_halfway_billion_rounding_ulp_and_near_twin(store: KernelStore) -> None:
    """gate-v24: exact half-way billion rounding (8,545M -> 8.54B) passes via scale-relative
    IEEE-754 epsilon on both [f:] and inline [p:] text, while a near-twin outside half-ULP
    (8,546M -> 8.54B) is still rejected."""
    assert artifacts.GATE_VERSION == "gate-v24"
    store.begin()
    store.ensure_metrics(
        [
            {
                "key": "fin:depreciation_and_amortization",
                "family": "financial",
                "label": "D&A",
                "issuer_id": None,
            }
        ]
    )
    doc = store.insert_one(
        "documents",
        {
            "issuer_id": 1,
            "source": "sec_20f",
            "kind": "sec_20f",
            "period_end": END,
            "filed_at": "2026-02-05",
            "fetched_at": "2026-02-05T00:00:00Z",
            "sha256": "ulp-20f",
        },
    )
    f_exact = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc,
            "metric_key": "fin:depreciation_and_amortization",
            "period_end": END,
            "period_type": "FY",
            "value": 8_545_000_000.0,
            "unit": "DKK",
            "currency": "DKK",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    f_near_twin = store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "document_id": doc,
            "metric_key": "fin:depreciation_and_amortization",
            "period_end": "2024-12-31",
            "period_type": "FY",
            "value": 8_546_000_000.0,
            "unit": "DKK",
            "currency": "DKK",
            "kind": "reported",
            "status": "admitted",
            "extractor": "test",
        },
    )
    p_exact = store.insert_one(
        "passages",
        {
            "document_id": doc,
            "kind": "document_text",
            "locator_json": '{"part": 1}',
            "text": "Depreciation and amortization was DKK 8,545 million in 2025.",
        },
    )
    p_near_twin = store.insert_one(
        "passages",
        {
            "document_id": doc,
            "kind": "document_text",
            "locator_json": '{"part": 2}',
            "text": "Depreciation and amortization was DKK 8,546 million in 2024.",
        },
    )
    store.commit()
    assert artifacts.check(store, f"D&A was DKK 8.54 billion [f:{f_exact}].", issuer_id=1)[0] == []
    assert artifacts.check(store, f"D&A was DKK 8.54 billion [p:{p_exact}].", issuer_id=1)[0] == []
    bad_f = artifacts.check(store, f"D&A was DKK 8.54 billion [f:{f_near_twin}].", issuer_id=1)[0]
    assert [f.reason for f in bad_f] == ["figure_not_in_cited_source"]
    bad_p = artifacts.check(store, f"D&A was DKK 8.54 billion [p:{p_near_twin}].", issuer_id=1)[0]
    assert [f.reason for f in bad_p] == ["figure_not_in_cited_source"]
