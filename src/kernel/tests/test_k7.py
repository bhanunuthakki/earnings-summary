"""K7: dated series and the [s:] gate, valuation sections, DCF parity, portfolio, research."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    acquire,
    artifacts,
    ask,
    dcf,
    extract,
    loop,
    market,
    modeleval,
    portfolio,
    reader,
    research,
    valuation,
)
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import FCFF


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def series_row(key: str, value: float | None, day: str, kind: str = "consensus") -> dict[str, Any]:
    return {
        "series_key": key,
        "ticker": "BOOK" if kind == "weight" else key.split(":")[1],
        "kind": kind,
        "observed_on": day,
        "value": value,
        "unit": "ratio" if kind == "weight" else "per_share",
        "currency": "USD",
        "publisher": "test",
        "detail_json": None,
        "captured_at": f"{day}T00:00:00+00:00",
        "supersedes_id": None,
    }


def test_series_are_append_only_and_cited_by_value(store: KernelStore) -> None:
    (sid,) = store.add_series([series_row("consensus:ACME:eps:2026-12-31", 5.25, "2026-11-20")])
    assert store.add_series([series_row("consensus:ACME:eps:2026-12-31", 5.25, "2026-11-20")]) == [
        sid
    ]
    with pytest.raises(Exception, match="append"):
        store.conn.execute("UPDATE series SET value = 1 WHERE id = ?", (sid,))
    ok, _ = artifacts.check(store, f"Consensus EPS for fiscal 2026 is $5.25 [s:{sid}].")
    assert ok == []
    bad, _ = artifacts.check(store, f"Consensus EPS for fiscal 2026 is $6.10 [s:{sid}].")
    assert [f.reason for f in bad] and bad[0].figure
    (vid,) = store.add_series([series_row("consensus:VEEV:eps_q:2026-10-31", 2.34, "2026-11-20")])
    dated, _ = artifacts.check(store, f"Consensus EPS is 31 [s:{vid}].")
    assert dated  # a date part of the series key is not the value


def test_with_line_replaces_only_the_valuation_section() -> None:
    body = "## Read\nText.\n\n## Valuation\nOld line.\n\n## Watch\nKeep me."
    out = valuation.with_line(body, "## Valuation\nNew line.")
    assert "Old line" not in out and "New line" in out and out.endswith("## Watch\nKeep me.")
    assert valuation.with_line("## Read\nText.", "## Valuation\nNew.").endswith(
        "## Valuation\nNew.\n"
    )


def test_fiscal_year_and_quarter_ends_from_yahoo_epochs() -> None:
    next_fye = dt.datetime(2026, 12, 31, tzinfo=dt.UTC).timestamp()
    last_q = dt.datetime(2026, 9, 30, tzinfo=dt.UTC).timestamp()
    ends = market.fiscal_year_ends(next_fye, last_q)
    assert ends["0y"] == "2026-12-31" and ends["+1y"] == "2027-12-31"
    assert ends["0q"] == "2026-12-31" and ends["+1q"] == "2027-03-31"


def test_dcf_synthetic_regression_and_reverse_lever_reproduces_the_price() -> None:
    base = 147.58246
    out = dcf.run("fcff", FCFF)
    values = {k: out["scenarios"][k]["value_per_share"] for k in ("base", "bull", "bear")}
    assert values == pytest.approx({"base": base, "bull": 198.43721, "bear": 108.26624})
    price = 0.9 * base
    priced = dcf.run("fcff", FCFF, price=price)
    solved = [lever for lever in priced["levers"] if lever["status"] == "solved"]
    assert solved
    lever = next(lv for lv in dcf.LEVER_SETS["fcff"] if lv.key == solved[0]["id"])
    assert priced["monte_carlo"] is not None
    # the solver's own value at the solved point is the price (the reported value may be a
    # derived CAGR, so re-solve through the lever to check the root)
    again = dcf.solve("fcff", dict(FCFF), lever, price)
    assert again["implied_value"] == pytest.approx(solved[0]["implied_value"])


def test_dcf_sheet_round_trip_and_edit(store: KernelStore, tmp_path: Path) -> None:
    case = {"inputs": FCFF}
    store.begin()
    saved = dcf.save(
        store, "ACME", "fcff", case["inputs"], on="2026-11-01", source={}, price_cite=None
    )
    store.commit()
    sheet = dcf.export_sheet(saved, tmp_path / "acme.xlsx")
    back = dcf.import_sheet(store, "ACME", sheet, on="2026-11-02")
    assert back["value"] == pytest.approx(saved["value"], rel=1e-12)  # Excel keeps 15 digits
    preview = dcf.edit(store, "ACME", {"exit_multiple": "20"}, on="2026-11-03", preview=True)
    assert isinstance(preview, dict) and preview["outputs"]["value_per_share"] != back["value"]


def test_portfolio_sync_zone_and_unavailable_posture(store: KernelStore) -> None:
    pages = {
        "/api/v1/portfolio/positions": {
            "snapshot_date": "2026-11-27",
            "positions": [
                {"ticker": "ACME", "percent_of_portfolio": 13.0},
                {"ticker": "ACME", "percent_of_portfolio": 1.0, "option_contract": "C"},
                {"ticker": "BETA", "percent_of_portfolio": 4.0},
            ],
        },
        # the tracker nests these under "positioning" and sends decimals as strings
        "/api/v1/analytics/positioning": {
            "positioning": {
                "concentration": {"top1_weight_pct": "13.0", "hhi": 857.8},
                "weighted_avg_correlation_spy": 0.56,
            }
        },
        "/api/v1/analytics/risk": {
            "drawdown": {"max_drawdown_pct": None, "calculation_reason_codes": ["coverage"]}
        },
    }
    done = portfolio.sync(store, today=dt.date(2026, 11, 29), get=lambda path: pages[path])
    assert done["status"] == "ok" and done["names"] == 2
    held = portfolio.book(store, "2026-11-29")
    assert float(held["weights"]["ACME"]["value"]) == pytest.approx(0.13)
    assert portfolio.zone(0.13)[0] == "concentrated" and portfolio.zone(0.05)[0] == "ordinary"
    assert float(held["posture"]["book:top1_weight"]["value"]) == pytest.approx(0.13)
    assert float(held["posture"]["book:hhi"]["value"]) == pytest.approx(857.8)
    assert float(held["posture"][portfolio.STOCK_CORR]["value"]) == pytest.approx(0.56)
    drawdown = held["posture"]["book:max_drawdown"]
    assert drawdown["value"] is None and "coverage" in drawdown["detail_json"]


def test_cash_need_band_from_wealthplan_events(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    plan = {"baseline": {"events": [{"type": "buy_house", "purchase_date": "2027-06-01"}]}}
    (tmp_path / "data" / "plan.local.json").write_text(json.dumps(plan))
    near = portfolio.cash_need(tmp_path, dt.date(2026, 11, 29))
    assert near["band"] == "elevated" and near["reasons"] == ["home purchase"]
    assert portfolio.cash_need(tmp_path, dt.date(2024, 1, 1))["band"] == "normal"
    assert portfolio.cash_need(tmp_path / "missing")["band"] is None


def test_book_cma_from_closes(store: KernelStore) -> None:
    rows: list[dict[str, Any]] = []
    for n in range(200):
        day = (dt.date(2026, 1, 1) + dt.timedelta(days=n)).isoformat()
        rows += [
            series_row("price:ACME", 100 * 1.001**n * (1.01 if n % 2 else 1.0), day, "price"),
            series_row("price:BETA", 50 * 0.999**n * (1.0 if n % 3 else 1.02), day, "price"),
        ]
    rows += [
        series_row("weight:ACME", 0.6, "2026-07-01", "weight"),
        series_row("weight:BETA", 0.4, "2026-07-01", "weight"),
    ]
    store.add_series(rows)
    out = portfolio.book_cma(store, on="2026-07-19", n_paths=2000)
    assert out is not None and out["tickers_modeled"] == ["ACME", "BETA"]
    assert out["wealthplan_cma_assumed_vol_pct"] == 16.0
    again = portfolio.book_cma(store, on="2026-07-19", n_paths=2000)
    assert again is not None and again["normal_tail"] == out["normal_tail"]  # seeded


def test_portfolio_ask_and_a_follow_up_turn(store: KernelStore) -> None:
    (sid,) = store.add_series([series_row("weight:ACME", 0.13, "2026-11-27", "weight")])
    seen: list[str] = []

    def writer(prompt: str) -> str:
        seen.append(prompt)
        return f"The evidence favours holding cash; ACME is 13% of the book [s:{sid}]."

    first = ask.ask(
        store, ask.PORTFOLIO, "Where does the next dollar go?", writer, today=dt.date(2026, 11, 29)
    )
    assert first.status == "answered" and first.conversation_id is not None
    again = ask.ask(
        store,
        "",
        "And why not ACME?",
        writer,
        conversation_id=first.conversation_id,
        today=dt.date(2026, 11, 29),
    )
    assert again.ticker == ask.PORTFOLIO and again.conversation_id == first.conversation_id
    assert "<conversation>" in seen[-1] and "next dollar" in seen[-1]


TOC_10K = """<html><body>
<p>Table of Contents</p><table><tr><td>Part I</td></tr><tr><td>Item 1.</td><td>Business</td></tr>
<tr><td>Item 1A.</td><td>Risk Factors</td></tr><tr><td>Part II</td></tr><tr><td>Item 7.</td></tr></table>
<p>Forward-looking statements: this report contains statements about the future.</p>
<p>PART I</p><p>Item 1. Business</p><p>{business}</p>
<p>Item 1A. Risk Factors</p><p>{risks}</p>
<p>PART II</p><p>Item 7. Management's Discussion and Analysis</p><p>{mdna}</p>
</body></html>"""


def test_filing_sections_follow_item_headings() -> None:
    html = TOC_10K.format(
        business="We make widgets for hospitals. " * 20,
        risks="Our largest customer may leave. " * 20,
        mdna="Revenue grew because widget volume rose. " * 20,
    )
    rows = extract.section_rows(html.encode(), document_id=7)
    labels = {
        (json.loads(r["locator_json"]).get("part"), json.loads(r["locator_json"])["item"])
        for r in rows
    }
    assert labels == {("I", "1"), ("I", "1A"), ("II", "7")}  # the contents table is dropped
    assert all(r["kind"] == "filing_section" for r in rows)


def test_sec_reports_keeps_the_annual_and_a_later_10q(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    recent = {
        "form": ["10-Q", "8-K", "10-K", "10-Q"],
        "accessionNumber": ["0001-26-3", "0001-26-2", "0001-26-1", "0001-25-9"],
        "primaryDocument": ["q3.htm", "", "k.htm", "q3old.htm"],
        "reportDate": ["2026-09-30", "", "2025-12-31", "2025-09-30"],
        "filingDate": ["2026-10-30", "2026-10-30", "2026-02-12", "2025-10-30"],
        "acceptanceDateTime": ["2026-10-30T12:00:00.000Z"] * 4,
    }
    fetched: list[str] = []

    def get(url: str) -> bytes:
        if "submissions" in url:
            return json.dumps({"fiscalYearEnd": "1231", "filings": {"recent": recent}}).encode()
        fetched.append(url.rsplit("/", 1)[1])
        return url.encode()

    monkeypatch.setattr(acquire, "_get", get)
    got = acquire.sec_reports(store, ticker="ACME", today=dt.date(2026, 11, 29), cik="1")
    assert [a.status for a in got] == ["acquired", "acquired"]
    assert sorted(fetched) == ["k.htm", "q3.htm"]


def test_a_book_answer_may_cite_each_name_case(store: KernelStore) -> None:
    verdicts = {"ACME.case": "intact"}
    body = "The ACME case verdict is intact [t:ACME.case]."
    assert artifacts.check(store, body, None, verdicts, require_case=False)[0] == []
    bad = artifacts.check(store, "The BETA case is intact [t:BETA.case].", None, verdicts)[0]
    assert [f.reason for f in bad] == ["unknown_citation"]


class _Quotes:
    def __init__(self) -> None:
        self.close = 100.0

    def quote(self, ticker: str) -> dict[str, Any]:
        return {"price": self.close, "currency": "USD"}

    def history(self, ticker: str, start: str) -> list[tuple[str, float]]:
        return [("2026-11-26", 99.0), ("2026-11-27", self.close)]

    def bars(self, ticker: str, start: str) -> list[market.Bar]:
        return [market.Bar(d, c) for d, c in self.history(ticker, start)]

    def estimates(self, ticker: str) -> dict[str, list[dict[str, Any]]]:
        return {}


def test_a_later_close_replaces_the_intraday_quote(store: KernelStore) -> None:
    source, day = _Quotes(), dt.date(2026, 11, 27)
    market.sync(store, "ACME", source, today=day)
    before = len(store.series("price:ACME"))
    market.sync(store, "ACME", source, today=day)  # unchanged: nothing new is stored
    assert (
        len(store.series_keys("ACME", "price")) >= 1 and len(store.series("price:ACME")) == before
    )
    source.close = 101.5  # the day closes higher than the quote seen at midday
    market.sync(store, "ACME", source, today=day)
    last = store.series("price:ACME", latest_only=True)[0]
    assert (last["observed_on"], last["value"]) == ("2026-11-27", 101.5)


def seedable(
    store: KernelStore, ticker: str, issuer_id: int, operating: float, unit: str = "USD"
) -> None:
    store.begin()
    if issuer_id != 1:
        store.insert_rows("issuers", [{"id": issuer_id, "ticker": ticker}])
    store.insert_rows(
        "documents",
        [
            {
                "id": issuer_id,
                "issuer_id": issuer_id,
                "kind": "sec_annual_report",
                "source": "sec_edgar",
            }
        ],
    )
    values = {
        "fin:revenue": (10_000e6, 12_000e6),
        "fin:operating_income": (None, operating),
        "fin:stock_based_compensation": (None, 600e6),
        "fin:depreciation_and_amortization": (None, 480e6),
        "fin:capital_expenditure": (None, -600e6),
        "fin:income_tax_expense": (None, 420e6),
        "fin:income_before_tax": (None, 2_100e6),
        "fin:weighted_avg_shares_diluted": (None, 500e6),
        "fin:cash_and_equivalents": (None, 2_000e6),
        "fin:long_term_debt": (None, 3_000e6),
    }
    store.insert_rows(
        "metrics", [{"key": k, "family": "financial", "label": k[4:]} for k in values]
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": issuer_id,
                "metric_key": key,
                "period_end": end,
                "period_type": "FY",
                "dims_json": "{}",
                "value": value,
                "unit": "shares" if "shares" in key else unit,
                "raw_value_text": str(value),
                "kind": "reported",
                "document_id": issuer_id,
                "extractor": "kernel.extract.test",
                "status": "admitted",
            }
            for key, pair in values.items()
            for end, value in zip(("2024-12-31", "2025-12-31"), pair, strict=True)
            if value is not None
        ],
    )
    store.add_series(
        [{**series_row(f"price:{ticker}", 60.0, "2026-11-19", "price"), "unit": "USD"}]
    )
    store.commit()


def test_a_new_dcf_is_seeded_from_reported_facts_and_labels_assumptions(
    store: KernelStore,
) -> None:
    with pytest.raises(dcf.DcfError, match="dcf new"):
        dcf.edit(store, "ACME", {}, on="2026-11-20")
    with pytest.raises(dcf.DcfError, match="stored price"):
        dcf.new(store, "ACME", on="2026-11-20")
    seedable(store, "ACME", 1, 2_400e6)
    seen = dcf.new(store, "ACME", on="2026-11-20", preview=True)
    assert isinstance(seen, dict)
    inputs, source = seen["inputs"], seen["source"]
    assert inputs["seg:Total company:base"] == pytest.approx(12_000)
    assert inputs["seg:Total company:near"] == pytest.approx(0.2)
    # the engine charges stock compensation itself, so the margin adds it back
    assert inputs["near_sbc_pct"] == pytest.approx(0.05)
    assert inputs["near_op_margin"] == pytest.approx(0.25)
    assert len(source["from_facts"]["near_op_margin"].split()) == 2
    assert inputs["tax_rate"] == pytest.approx(0.2)
    assert inputs["capex_y1_m"] == pytest.approx(600 * 1.2)
    assert (inputs["cash_m"], inputs["total_debt_m"], inputs["diluted_shares_m"]) == (
        2_000,
        3_000,
        500,
    )
    assert inputs["fx_to_usd"] == 1.0
    assert {"exit_multiple", "beta", "terminal_op_margin", "terminal_sbc_pct"} <= set(
        source["assumed"]
    )
    assert not {"near_op_margin", "price", "fx_to_usd"} & set(source["assumed"])
    assert seen["outputs"]["value_per_share"] > 0
    panel = reader.dcf_panel(store, "ACME")
    assert "Preview of a new FCFF run (not saved)" in panel and "name='in:exit_multiple'" in panel
    assert dcf.latest(store, "ACME") is None  # the GET preview writes nothing
    saved = dcf.new(store, "ACME", {"exit_multiple": "15"}, on="2026-11-20")
    assert not isinstance(saved, dict)
    detail = json.loads(saved["detail_json"])
    assert detail["inputs"]["exit_multiple"] == 15.0
    assert detail["source"]["kind"] == "seeded" and detail["source"]["edited"] == ["exit_multiple"]
    edited = dcf.edit(store, "ACME", {"beta": "1.2"}, on="2026-11-21")
    assert not isinstance(edited, dict) and int(edited["id"]) > int(saved["id"])


def test_an_operating_loss_seeds_a_negative_margin(store: KernelStore) -> None:
    seedable(store, "LOSS", 2, -1_800e6)
    seen = dcf.new(store, "LOSS", on="2026-11-20", preview=True)
    assert isinstance(seen, dict)
    assert seen["inputs"]["near_op_margin"] == pytest.approx(-0.1)  # -15% + 5% compensation


def test_research_memo_cites_valuation_and_dcf_upside_without_prose_arithmetic(
    store: KernelStore,
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    store.begin()
    store.conn.execute(
        "UPDATE documents SET period_end = ?, filed_at = ? WHERE id = 1",
        ("2025-12-31", "2026-02-12"),
    )
    store.insert_rows(
        "passages",
        [
            {
                "document_id": 1,
                "kind": "filing_section",
                "locator_json": json.dumps({"part": "I", "item": "1"}),
                "text": "ACME sells subscription software to hospitals.",
            }
        ],
    )
    store.commit()
    store.add_series(
        [
            {
                **series_row("consensus:ACME:eps:2027-12-31", 4.0, "2026-11-19", "consensus"),
                "period_end": "2027-12-31",
            }
        ]
    )
    dcf.new(store, "ACME", on="2026-11-20")
    day = dt.date(2026, 11, 20)
    bundle = research.evidence(store, "ACME", day)
    assert {"price", "eps", "forward_pe", "dcf", "dcf_upside"} <= set(bundle["valuation"])
    pe = bundle["valuation"]["forward_pe"]
    upside = bundle["valuation"]["dcf_upside"]
    upside_pct = abs(float(upside["value"])) * 100.0
    side = "above" if float(upside["value"]) >= 0 else "below"
    seen_prompts: list[str] = []

    def writer(asked: str, ticker: str) -> str:
        assert ticker == "ACME"
        seen_prompts.append(asked)
        return (
            "## The case in brief\n"
            "ACME sells hospital software [p:1]; inference: the key question is margin durability.\n\n"
            "## What is in the price\n"
            f"At {pe['value']:.1f}x forward earnings {pe['cite']}, the DCF value sits "
            f"{upside_pct:.1f}% {side} the share price {upside['cite']}. Inference: that price assumes "
            "hospital software demand holds without margin erosion; terminal-margin durability is "
            "the lowest-confidence assumption.\n"
        )

    memo = research.write(store, "ACME", writer, today=day, model="test-model")
    assert memo.status == "saved" and memo.artifact_id is not None
    assert "## What is in the price" in seen_prompts[0]
    saved = store.artifact_by_id(memo.artifact_id)
    assert saved is not None
    assert saved["prompt_version"] == research.PROMPT_VERSION == "kernel-research@6"
    assert "## Valuation" in str(saved["body_md"])

    # Prose-computed valuation spread (not a stored [s:] value) is refused by the gate.
    bad, _ = artifacts.check(store, f"The forward multiple is 7.5x above peers {pe['cite']}.")
    assert [f.reason for f in bad] == ["figure_not_in_cited_source"]

    # Readout evidence carries [s:] valuation rows for price-implied inference, while its
    # stable hash ignores valuation ticks so daily prices never trigger duplicate runs.
    readout_bundle = loop.evidence(store, "ACME", "2025-12-31", as_of=day)
    assert {"price", "eps", "forward_pe", "dcf", "dcf_upside"} <= set(readout_bundle["valuation"])
    stable_before = {
        k: v for k, v in readout_bundle.items() if k not in {"valuation", "valuation_gaps"}
    }
    store.add_series([series_row("price:ACME", 130.0, "2026-11-21", "price")])
    later = loop.evidence(store, "ACME", "2025-12-31", as_of=dt.date(2026, 11, 21))
    assert later["valuation"]["price"]["value"] == 130.0
    stable_after = {k: v for k, v in later.items() if k not in {"valuation", "valuation_gaps"}}
    assert stable_after == stable_before

    # research.evidence widens to 5Y/8Q and includes newest 2 calls' Q&A turns in id order.
    assert (research.YEARS, research.QUARTERS) == (5, 8)
    store.insert_rows(
        "documents",
        [
            {"id": 97, "issuer_id": 1, "kind": "ir_transcript", "period_end": "2025-06-30"},
            {"id": 99, "issuer_id": 1, "kind": "ir_transcript", "period_end": "2025-12-31"},
            {"id": 98, "issuer_id": 1, "kind": "ir_transcript", "period_end": "2025-09-30"},
        ],
    )
    store.insert_rows(
        "passages",
        [
            {
                "id": 970,
                "document_id": 97,
                "kind": "turn",
                "locator_json": "{}",
                "speaker": "CEO",
                "text": "Older call that should be excluded.",
            },
            {
                "id": 992,
                "document_id": 99,
                "kind": "turn",
                "locator_json": "{}",
                "speaker": "CFO",
                "text": "Margins expanded on mix.",
            },
            {
                "id": 990,
                "document_id": 99,
                "kind": "turn",
                "locator_json": "{}",
                "speaker": "CFO",
                "text": "Retention held above target across hospital cohorts.",
            },
            {
                "id": 980,
                "document_id": 98,
                "kind": "turn",
                "locator_json": "{}",
                "speaker": "CEO",
                "text": "Pipeline conversion stayed steady.",
            },
        ],
    )
    store.commit()
    with_qa = research.evidence(store, "ACME", day)
    assert [row["cite"] for row in with_qa["call_qa"]] == ["[p:990]", "[p:992]", "[p:980]"]
    assert [row["period_end"] for row in with_qa["call_qa"]] == [
        "2025-12-31",
        "2025-12-31",
        "2025-09-30",
    ]


def _past_quarter(store: KernelStore, filed_at: str | None) -> None:
    """ACME's June quarter with its release, a later September call, and prices and consensus
    of both times."""
    store.begin()
    store.insert_rows(
        "documents",
        [
            {"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar",
             "period_end": "2026-06-30", "filed_at": filed_at},
            {"id": 2, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar",
             "period_end": "2026-06-30", "filed_at": filed_at and "2026-08-14T20:05:00+00:00"},
            {"id": 3, "issuer_id": 1, "kind": "ir_transcript", "source": "ir_doc",
             "period_end": "2026-09-30", "filed_at": None},
        ],
    )  # fmt: skip
    store.insert_rows(
        "passages",
        [
            {"id": i, "document_id": i, "kind": "release_page", "locator_json": "{}",
             "text": "ACME had a good quarter."}
            for i in (1, 3)
        ],
    )  # fmt: skip
    store.commit()
    for day, price, eps in (("2026-07-31", 100.0, 5.0), ("2026-11-20", 180.0, 6.0)):
        estimate = series_row("consensus:ACME:eps:2027-12-31", eps, day)
        store.add_series(
            [series_row("price:ACME", price, day, "price"), estimate | {"period_end": "2027-12-31"}]
        )


def _written(store: KernelStore, period_end: str) -> tuple[dict[str, Any], str, str]:
    """The evidence the writer got, the saved body and the saved input hash."""
    asked: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        asked.append(prompt)
        return "## Quarter in one line\nThe company calls the quarter good [p:1]."

    done = loop.write_readout(store, "ACME", period_end, writer, model="fake")
    assert done.status == "saved" and done.artifact_id is not None, done.failures
    row = store.artifact_by_id(done.artifact_id)
    assert row is not None
    evidence = asked[0].split("<evidence>\n")[1].split("\n</evidence>")[0]
    return json.loads(evidence), str(row["body_md"]), str(row["input_sha256"])


def test_a_past_quarters_readout_is_priced_the_day_after_its_print(store: KernelStore) -> None:
    _past_quarter(store, "2026-07-30T20:05:00+00:00")
    bundle, body, key = _written(store, "2026-06-30")
    assert bundle["valuation"]["price"]["value"] == 100.0
    assert bundle["valuation"]["eps"]["value"] == 5.0
    assert "Valuation as of 2026-07-31" in body and "trades at 100.00" in body
    assert "180.00" not in body
    # Valuation stays out of the input hash: the same evidence priced today has the same key.
    today = loop.evidence(store, "ACME", "2026-06-30")
    assert today["valuation"]["price"]["value"] == 180.0
    assert key == loop.readout_key(today)

    issuer_id = store.issuer_id("ACME")
    assert issuer_id is not None
    latest = loop.priced_on(store, issuer_id, "2026-09-30", dt.date(2026, 12, 14))
    assert latest == dt.date(2026, 12, 14)  # the latest quarter keeps today's price


def test_a_past_quarter_with_no_print_date_is_not_priced(store: KernelStore) -> None:
    _past_quarter(store, None)
    bundle, body, _ = _written(store, "2026-06-30")
    assert "valuation" not in bundle and "print date" in bundle["valuation_gaps"][0]
    section = body.split(valuation.HEADING)[1]
    assert "print date of this past quarter is not on file" in section
    assert "100.00" not in body and "180.00" not in body


def test_preliminary_results_are_not_the_print(store: KernelStore) -> None:
    """A company files preliminary results on July 30 and the full release on August 14. The
    kernel reads figures only from the full release, so the readout is priced on August 15."""
    _past_quarter(store, "2026-07-30T20:05:00+00:00")
    day = dt.date(2026, 12, 14)
    assert loop.priced_on(store, 1, "2026-06-30", day) == dt.date(2026, 7, 31)  # no figures yet
    store.begin()
    store.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    store.insert_rows(
        "facts",
        [
            {"issuer_id": 1, "metric_key": "fin:revenue", "period_end": "2026-06-30",
             "period_type": "Q2", "value": 50e6, "unit": "USD", "kind": "reported",
             "document_id": 2, "status": "admitted"}
        ],
    )  # fmt: skip
    store.commit()
    assert loop.priced_on(store, 1, "2026-06-30", day) == dt.date(2026, 8, 15)


def test_an_eval_replay_prices_a_readout_as_its_writer_did(store: KernelStore) -> None:
    _past_quarter(store, "2026-07-30T20:05:00+00:00")
    store.conn.execute("UPDATE documents SET fetched_at = '2026-10-30T00:00:00+00:00' WHERE id = 3")
    store.commit()

    def price(made: dt.date) -> float:
        task = modeleval.case_prompt(store, "readout", "ACME", "2026-06-30", made)
        assert task is not None
        bundle = json.loads(task[0].split("<evidence>\n")[1].split("\n</evidence>")[0])
        return float(bundle["valuation"]["price"]["value"])

    assert price(dt.date(2026, 12, 14)) == 100.0  # a past quarter when it was written
    store.add_series([series_row("price:ACME", 120.0, "2026-09-10", "price")])
    assert price(dt.date(2026, 9, 11)) == 120.0  # still the latest quarter when it was written


def test_negative_fcf_yield_keeps_minus_sign_and_passes_gate(store: KernelStore) -> None:
    store.begin()
    store.insert_rows("documents", [{"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing"}])
    store.ensure_metrics(
        [
            {"key": "fin:net_cash_from_operating", "family": "financial", "label": "ocf"},
            {"key": "fin:capital_expenditure", "family": "financial", "label": "capex"},
        ]
    )
    for end, kind in (
        ("2025-12-31", "Q4"),
        ("2026-03-31", "Q1"),
        ("2026-06-30", "Q2"),
        ("2026-09-30", "Q3"),
    ):
        for metric, val in (
            ("fin:net_cash_from_operating", -50e6),
            ("fin:capital_expenditure", -15e6),
        ):
            store.insert_one(
                "facts",
                {
                    "issuer_id": 1,
                    "metric_key": metric,
                    "period_end": end,
                    "period_type": kind,
                    "dims_json": "{}",
                    "value": val,
                    "unit": "USD",
                    "currency": "USD",
                    "kind": "reported",
                    "document_id": 1,
                    "status": "admitted",
                },
            )
    store.add_series(
        [
            {**series_row("price:ACME", 50.0, "2026-11-19", "price"), "unit": "USD"},
            {**series_row("market_cap:ACME", 5_000e6, "2026-11-19", "price"), "unit": "USD"},
        ]
    )
    store.commit()
    rendered = valuation.line(store, "ACME", dt.date(2026, 11, 20))
    assert "trailing four quarters is -5.2%" in rendered
    assert artifacts.check(store, rendered, require_case=False)[0] == []


def test_valuation_exposes_dcf_scenarios_reverse_levers_and_cited_metadata(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    seedable(store, "ACME", 1, 2_400e6)
    store.begin()
    for end, kind in (
        ("2025-12-31", "Q4"),
        ("2026-03-31", "Q1"),
        ("2026-06-30", "Q2"),
        ("2026-09-30", "Q3"),
    ):
        store.insert_one(
            "facts",
            {
                "issuer_id": 1,
                "metric_key": "fin:revenue",
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": 3_000e6,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "document_id": 1,
                "status": "admitted",
            },
        )
    store.add_series(
        [
            {**series_row("market_cap:ACME", 30_000e6, "2026-11-19", "price"), "unit": "USD"},
            {
                **series_row("consensus:ACME:eps:2027-12-31", 4.0, "2026-11-19", "consensus"),
                "period_end": "2027-12-31",
            },
        ]
    )
    store.commit()
    dcf.new(store, "ACME", on="2026-11-20")

    def _no_heavy(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("valuation.compute must not run grid or monte_carlo")

    monkeypatch.setattr(dcf, "grid", _no_heavy)
    monkeypatch.setattr(dcf, "monte_carlo", _no_heavy)
    v = valuation.compute(store, "ACME", dt.date(2026, 11, 20))
    assert {"price_to_sales", "dcf_bull", "dcf_bear"} <= set(v.rows)
    assert "dcf_base_revenue_cagr_5y" in v.rows and "dcf_implied_revenue_cagr_5y" in v.rows
    eps_cited = valuation.cited(v.rows["eps"])
    assert eps_cited["period_end"] == "2027-12-31" and eps_cited["currency"] == "USD"
    imp_cited = valuation.cited(v.rows["dcf_implied_revenue_cagr_5y"])
    assert imp_cited["label"] == "Implied 5-year revenue CAGR"
    bull_val = float(v.rows["dcf_bull"]["value"])
    imp_pct = float(v.rows["dcf_implied_revenue_cagr_5y"]["value"]) * 100.0
    prose = (
        f"The bull case values the share at ${bull_val:.2f} {v.cite('dcf_bull')}, "
        f"while the share price implies {imp_pct:.1f}% five-year revenue growth "
        f"{v.cite('dcf_implied_revenue_cagr_5y')} and {float(v.rows['price_to_sales']['value']):.1f}x "
        f"trailing sales {v.cite('price_to_sales')}."
    )
    assert artifacts.check(store, prose, require_case=False)[0] == []


def test_adr_trailing_pe_uses_adr_ratio_fx_and_fy_diluted_shares(store: KernelStore) -> None:
    store.begin()
    store.insert_rows(
        "issuers",
        [
            {"id": 2, "ticker": "TSM", "list_type": "portfolio"},
            {"id": 3, "ticker": "NTDOY", "list_type": "portfolio"},
        ],
    )
    store.insert_rows(
        "documents",
        [
            {"id": 2, "issuer_id": 2, "kind": "sec_earnings_filing", "source": "sec_edgar"},
            {"id": 3, "issuer_id": 3, "kind": "ir_press_release", "source": "ir_doc"},
        ],
    )
    store.ensure_metrics(
        [
            {"key": "fin:net_income", "family": "financial", "label": "net income"},
            {
                "key": "fin:weighted_avg_shares_diluted",
                "family": "financial",
                "label": "diluted shares",
            },
        ]
    )
    quarters = (
        ("2025-09-30", "Q3"),
        ("2025-12-31", "Q4"),
        ("2026-03-31", "Q1"),
        ("2026-06-30", "Q2"),
    )
    for issuer_id, doc_id, ccy, q_income, fy_shares in (
        (2, 2, "TWD", 500_000e6, 25_000e6),  # TTM = 2T TWD, 80 TWD/ord, 400 TWD/ADS * 0.03 = $12
        (3, 3, "JPY", 100_000e6, 1_160e6),
    ):
        for end, kind in quarters:
            store.insert_one(
                "facts",
                {
                    "issuer_id": issuer_id,
                    "metric_key": "fin:net_income",
                    "period_end": end,
                    "period_type": kind,
                    "dims_json": "{}",
                    "value": q_income,
                    "unit": ccy,
                    "currency": ccy,
                    "kind": "reported",
                    "document_id": doc_id,
                    "status": "admitted",
                },
            )
        store.insert_one(
            "facts",
            {
                "issuer_id": issuer_id,
                "metric_key": "fin:weighted_avg_shares_diluted",
                "period_end": "2025-12-31",
                "period_type": "FY",
                "dims_json": "{}",
                "value": fy_shares,
                "unit": "shares",
                "currency": None,
                "kind": "reported",
                "document_id": doc_id,
                "status": "admitted",
            },
        )
    (fx_twd,) = store.add_series(
        [
            {
                "series_key": "fx:TWDUSD",
                "ticker": "FX",
                "kind": "fx",
                "observed_on": "2026-11-19",
                "value": 0.03,
                "unit": "USD per unit",
                "currency": "TWD",
                "publisher": "test",
                "detail_json": None,
                "captured_at": "2026-11-19T00:00:00+00:00",
                "supersedes_id": None,
            }
        ]
    )
    store.add_series(
        [
            {**series_row("price:TSM", 240.0, "2026-11-19", "price"), "unit": "USD"},
            {**series_row("price:NTDOY", 15.0, "2026-11-19", "price"), "unit": "USD"},
        ]
    )
    store.commit()

    rows, gap = valuation.trailing_pe(store, "TSM", dt.date(2026, 11, 20))
    assert "trailing_pe" in rows and gap == "short_multiple_history"
    assert float(rows["trailing_pe"]["value"]) == pytest.approx(20.0)
    detail = json.loads(rows["trailing_pe"]["detail_json"])
    assert f"[s:{fx_twd}]" in detail["inputs"]
    assert detail["reporting_currency"] == "TWD" and detail["adr_ratio"] == 5.0
    rendered = valuation.line(store, "TSM", dt.date(2026, 11, 20))
    assert "trailing P/E is 20.0x" in rendered
    assert artifacts.check(store, rendered, require_case=False)[0] == []

    # NTDOY has verified adr_ratio=0.25 in issuers.json, so without JPYUSD FX it hits no_fx_for_earnings.
    ntdoy_rows, ntdoy_gap = valuation.trailing_pe(store, "NTDOY", dt.date(2026, 11, 20))
    assert ntdoy_rows == {} and ntdoy_gap == "no_fx_for_earnings"

    # An unlisted foreign issuer with no adr_ratio or ordinary listing must refuse to guess.
    store.begin()
    unk = store.ensure_issuer("UNKN")
    for end, kind in quarters:
        store.insert_one(
            "facts",
            {
                "issuer_id": unk,
                "metric_key": "fin:net_income",
                "period_end": end,
                "period_type": kind,
                "dims_json": "{}",
                "value": 100_000e6,
                "unit": "JPY",
                "currency": "JPY",
                "kind": "reported",
                "status": "admitted",
            },
        )
    store.insert_one(
        "facts",
        {
            "issuer_id": unk,
            "metric_key": "fin:weighted_avg_shares_diluted",
            "period_end": "2025-12-31",
            "period_type": "FY",
            "dims_json": "{}",
            "value": 1_000e6,
            "unit": "shares",
            "currency": None,
            "kind": "reported",
            "status": "admitted",
        },
    )
    store.add_series([{**series_row("price:UNKN", 15.0, "2026-11-19", "price"), "unit": "USD"}])
    store.commit()
    unk_rows, unk_gap = valuation.trailing_pe(store, "UNKN", dt.date(2026, 11, 20))
    assert unk_rows == {} and unk_gap == "reported_currency_differs_from_quote"
