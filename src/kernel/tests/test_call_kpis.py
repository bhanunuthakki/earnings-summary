"""Thesis figures read from source text: stored only when their words are in the cited passage."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import call_kpis, extract, facts, loop, passages, sweep, thesis, valuation
from kernel.store import KernelStore

NRR = "kpi:ACME:subscription_net_retention_rate"
SAID = "We continue to see a subscription net retention rate of over 121% this quarter."
ASKED = "What was the subscription net retention rate on large accounts, roughly 130%?"
RELEASE = (
    "Revenue for the third quarter of 2026 was $1,234.5 million, compared with $1,100.0 million "
    "in the third quarter of 2025. Gross profit for the third quarter was $800.0 million."
)
RULES = [
    {"rule_id": "acme_nrr", "kpi_name": "Subscription net retention rate", "comparator": "lt",
     "threshold": 110, "unit": "percent"},
    {"rule_id": "acme_gm", "kpi_name": "Gross Margin (GAAP)", "comparator": "lt",
     "threshold": 40, "unit": "percent"},
]  # fmt: skip
PROTECTED = loop.protected


def _never(now: dt.datetime) -> bool:
    return False


def _revenue(end: str, value: float, kind: str) -> dict[str, Any]:
    return {"issuer_id": 1, "metric_key": "fin:revenue", "period_end": end, "period_type": kind,
            "dims_json": "{}", "value": value, "unit": "USD", "currency": "USD",
            "raw_value_text": f"{value / 1e6:,.1f}", "kind": "reported", "document_id": 2,
            "extractor": "kernel.extract.release_table", "status": "admitted"}  # fmt: skip


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "holdings"
    folder.mkdir()
    (folder / "ACME.json").write_text(json.dumps({"break_rules": RULES}), encoding="utf-8")
    return folder


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KernelStore]:
    monkeypatch.setattr(loop, "protected", _never)  # any clock time
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.insert_rows(
        "metrics",
        [{"key": k, "family": "financial", "label": k[4:]} for k in ("fin:revenue", "fin:gross_profit")],
    )  # fmt: skip
    kernel.insert_rows(
        "documents",
        [
            {"id": 1, "issuer_id": 1, "kind": "earnings_call_transcript", "source": "issuer",
             "period_end": "2026-09-30"},
            {"id": 2, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar",
             "period_end": "2026-09-30"},
            {"id": 3, "issuer_id": 1, "kind": "legacy:llm_summary", "source": "legacy",
             "period_end": "2026-09-30"},
        ],
    )  # fmt: skip
    turns = [
        (1, 1, "Jane Roe", "management", SAID),
        (2, 1, "Al Analyst", "analyst", ASKED),
        (3, 2, None, None, RELEASE),
        (4, 3, None, None, "Backlog grew to $9 billion in the third quarter."),
    ]
    kernel.insert_rows(
        "passages",
        [
            {"id": pid, "document_id": doc, "kind": "transcript_turn", "speaker": who,
             "locator_json": json.dumps({"speaker_role": role}), "text": text}
            for pid, doc, who, role, text in turns
        ],
    )  # fmt: skip
    kernel.insert_rows(
        "facts",
        [_revenue("2026-09-30", 1234.5e6, "Q3"), _revenue("2025-09-30", 1100.0e6, "Q3")],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _owner(root: Path) -> thesis.Thesis:
    owner = thesis.get("ACME", root)
    assert owner is not None
    return owner


def test_the_asks_come_from_the_thesis_rules(store: KernelStore, root: Path) -> None:
    """A rule with no metric gets one named after it; a formula rule asks for its missing
    input in the issuer's reporting currency; a stored input is not asked."""
    want = call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))
    assert {s["metric"]: (s["label"], s["unit"], s["terms"]) for s in want} == {
        NRR: ("Subscription net retention rate", "percent", ["subscription net retention rate"]),
        "fin:gross_profit": ("gross profit", "USD", ["gross profit"]),
    }


def test_one_call_per_quarter_admits_only_grounded_figures(
    store: KernelStore, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = tmp_path / "listed.json"  # the owner lists a bound as a claim for this metric
    listed.write_text(json.dumps({NRR: {"label": "Subscription net retention rate"}}), "utf-8")
    monkeypatch.setattr(call_kpis, "SPECS", listed)
    asked: list[str] = []
    gross = {"metric": "fin:gross_profit", "passage_id": 3, "value_text": "$800.0 million",
             "value": 800.0, "period_text": "third quarter", "unit": "amount",
             "scale": "millions", "currency": "USD", "kind": "reported",
             "quote": "Gross profit for the third quarter was $800.0 million"}  # fmt: skip
    nrr = {"metric": NRR, "passage_id": 1, "quote": "a subscription net retention rate of over 121%",
           "value_text": "over 121%", "value": 121, "period_text": "this quarter",
           "unit": "percent", "kind": "management_claim"}  # fmt: skip
    answer = [
        {**nrr, "passage_id": 2, "quote": "roughly 130%", "value_text": "roughly 130%", "value": 130},
        {**gross, "quote": "Gross profit was $900.0 million"},
        {**gross, "quote": "compared with $1,100.0 million in the third quarter of 2025",
         "value_text": "$1,100.0 million", "value": 1100.0, "period_text": "third quarter of 2025"},
        {**gross, "quote": "$1,100.0 million in the third quarter of 2025",
         "value_text": "$1,100.0 million", "value": 1100.0},  # the year-earlier figure
        {**gross, "currency": "EUR"},
        {**nrr, "value": 112},
        gross,
        nrr,
    ]  # fmt: skip

    def writer(prompt: str) -> str:
        asked.append(prompt)
        return json.dumps(answer)

    (done,) = call_kpis.run(store, "ACME", writer, model="test", root=root)
    assert len(asked) == 1 and done["status"] == "extracted" and done["admitted"] == 2
    assert done["rejected"] == {
        "analyst_words": 1,
        "quote_not_in_passage": 1,
        "comparison_figure": 2,
        "unit_disagrees": 1,
        "value_text_disagrees": 1,
    }
    assert "Backlog" not in asked[0]  # a model summary is never a source
    (profit,) = facts.get(store, "ACME", ["fin:gross_profit"]).facts
    assert (profit.value, profit.unit, profit.currency, profit.scale, profit.period_type) == (
        800e6, "USD", "USD", "1e+06", "Q3",
    )  # fmt: skip
    (rate,) = facts.get(store, "ACME", [NRR]).facts
    assert (rate.value, rate.kind, rate.speaker, rate.excerpt) == (
        121.0, "management_claim", "Jane Roe", nrr["quote"],
    )  # fmt: skip
    verdicts = {v.rule_id: v for v in thesis.check(store, "ACME", "2026-09-30", _owner(root))}
    assert (verdicts["acme_nrr"].status, verdicts["acme_gm"].status) == ("met", "met")
    again = call_kpis.run(store, "ACME", writer, model="test", root=root)
    assert [d["status"] for d in again] == ["nothing_unfilled"] and len(asked) == 1


def test_a_stored_value_is_not_asked_and_a_read_quarter_is_not_sent_again(
    store: KernelStore, root: Path
) -> None:
    store.begin()
    store.insert_rows(
        "facts", [{**_revenue("2026-09-30", 800e6, "Q3"), "metric_key": "fin:gross_profit"}]
    )
    store.commit()  # fmt: skip
    asked: list[str] = []

    def writer(prompt: str) -> str:
        asked.append(prompt)
        return "[]"

    (done,) = call_kpis.run(store, "ACME", writer, model="test", root=root)
    assert done["metrics"] == [NRR] and "fin:gross_profit" not in asked[0]
    assert [d["status"] for d in call_kpis.run(store, "ACME", writer, model=None, root=root)] == [
        "reused"
    ]
    assert len(asked) == 1


def test_a_quarter_with_no_candidate_passage_costs_no_call(store: KernelStore, root: Path) -> None:
    (root / "ACME.json").write_text(
        json.dumps({"break_rules": [{**RULES[0], "kpi_name": "Backlog"}]}), encoding="utf-8"
    )

    def writer(prompt: str) -> str:
        raise AssertionError("no call expected")

    (done,) = call_kpis.run(store, "ACME", writer, model=None, root=root)
    assert (done["status"], done["unasked"]) == ("no_passage", ["kpi:ACME:backlog"])


@pytest.mark.parametrize(
    ("words", "fye", "end", "named"),
    [
        ("third quarter", 12, "2026-09-30", True),
        ("Three Months Ended September 30, 2026", 12, "2026-09-30", True),
        ("this quarter", 12, "2026-09-30", True),
        ("3Q26", 12, "2026-09-30", True),
        ("third quarter of 2025", 12, "2026-09-30", False),  # a year-earlier figure
        ("Nine Months Ended September 30, 2026", 12, "2026-09-30", False),
        ("fourth quarter", 12, "2026-09-30", False),  # guidance or another quarter
        ("June 30, 2026", 12, "2026-09-30", False),
        ("2026", 12, "2026-09-30", False),  # no quarter named
        ("third quarter of fiscal 2027", 1, "2026-10-31", True),
        ("Q3 FY27", 1, "2026-10-31", True),
        ("Q3 FY26", 1, "2026-10-31", False),
    ],
)
def test_the_period_words_must_name_the_quarter(
    words: str, fye: int, end: str, named: bool
) -> None:
    quarter = call_kpis.Quarter.of(end, fye)
    assert quarter is not None and quarter.named_by(words) is named


def _only_acme(store: KernelStore, root: Path) -> list[str]:
    return ["ACME"]


def _nothing(*args: object, **kwargs: object) -> dict[str, Any]:
    return {}


def _none(*args: object, **kwargs: object) -> list[Any]:
    return []


def test_the_loop_reads_the_newest_quarter_once_outside_the_protected_windows(
    store: KernelStore, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop, "protected", PROTECTED)
    monkeypatch.setattr(loop, "covered", _only_acme)
    monkeypatch.setattr(loop, "acquire_issuer", _nothing)
    monkeypatch.setattr(valuation, "sync_market", _none)
    monkeypatch.setattr(sweep, "run", _nothing)
    calls: list[str] = []

    def writer(prompt: str, ticker: str) -> str:
        calls.append(ticker)
        return "[]"

    def run(at: dt.datetime) -> dict[str, Any]:
        return loop.run_once(
            store, tmp_path / "k.db", since="2026-06-30", writer=None, model=None,
            now=lambda: at, kpi_writer=writer, root=root,
        )  # fmt: skip

    early = run(dt.datetime(2026, 11, 30, 4, 30))  # the morning pipeline window
    assert early["call_kpis"]["ACME"][0]["status"] == "protected_window" and calls == []
    later = run(dt.datetime(2026, 11, 30, 9, 20))
    assert later["call_kpis"]["ACME"][0]["status"] == "extracted" and calls == ["ACME"]
    assert run(dt.datetime(2026, 11, 30, 13, 20))["call_kpis"]["ACME"] == []  # read already
    assert calls == ["ACME"]


# --- admit: one case per defect the review reproduced -----------------------------------------
Q3 = call_kpis.Quarter.of("2026-09-30", 12)
Q4 = call_kpis.Quarter.of("2026-12-31", 12)
MONEY = {"unit": "amount", "scale": "millions", "currency": "USD"}


def _admit(
    text: str,
    quote: str,
    said: str,
    value: float,
    when: str = "Third quarter",
    *,
    metric: str = "fin:revenue",
    unit: str = "USD",
    quarter: call_kpis.Quarter | None = Q3,
    raw: dict[str, Any] | None = None,
    calls: frozenset[int] = frozenset(),
    **spec: Any,
) -> str:
    """The refusal reason, or ``ok:<kind>:<value>``."""
    label = spec.pop("label", metric.split(":")[-1].replace("_", " "))
    full = {
        "metric": metric, "label": label, "unit": unit, "currency": "USD" if unit == "amount" else None,
        "terms": call_kpis.terms(label), "strict": [], "input": False, "listed": False,
    } | spec  # fmt: skip
    if unit.isupper():
        full["currency"] = unit
    answer = {
        "metric": metric, "passage_id": 1, "quote": quote, "value_text": said, "value": value,
        "period_text": when, "kind": "reported",
    } | (MONEY | {"currency": unit} if unit.isupper() else {}) | (raw or {})  # fmt: skip
    assert quarter is not None
    passage = passages.Passage(1, 1, "x", "s", "management", 0, True, text)
    found, why = call_kpis.admit(answer, {1: passage}, {metric: full}, quarter, calls)
    if found is None:
        return why or ""
    return f"ok:{found['kind']}:{found['value']:g}"


_TABLE = "Three Months Ended September 30 Nine Months Ended September 30\n2026 2025 2026 2025\n"
_ANNUAL = "For the year ended December 31, 2026, revenue was $5,000 million. Fourth quarter revenue was $1,400 million."
_REFUSED: list[tuple[str, str, str, str, float, str, dict[str, Any], str]] = [
    # R1: the period is tied to the figure
    ("table_row", _TABLE + "Revenue 1,494 1,203 4,100 3,300 (in millions)", "Revenue 1,494 1,203 4,100 3,300", "4,100", 4100, "September 30", {}, "ambiguous_column"),
    ("prior_column", "Three Months Ended September 30, 2026 and 2025 (in millions)\nRevenue 1,494 1,203", "Revenue 1,494 1,203", "1,203", 1203, "Three Months Ended September 30, 2026", {}, "ambiguous_column"),
    ("period_on_another_line", "Quarter ended September 30\nRevenue $1,203 million", "Revenue $1,203 million", "$1,203 million", 1203, "September 30", {}, "period_not_in_sentence"),
    ("up_from", "In the third quarter revenue was $1,494 million, up 24% year over year from $1,203 million.", "$1,203 million", "$1,203 million", 1203, "third quarter", {}, "comparison_figure"),
    ("versus_after", "Third quarter revenue of $1,494 million versus $1,203 million in the prior year period.", "$1,203 million in the prior year period", "$1,203 million", 1203, "Third quarter", {}, "comparison_figure"),
    ("sequential", "Third quarter revenue was $1,494 million, and second quarter revenue was $1,350 million.", "second quarter revenue was $1,350 million", "$1,350 million", 1350, "Third quarter", {}, "period_not_this_quarter"),
    ("year_to_date", "For the third quarter, revenue was $1,494 million; year-to-date revenue reached $4,100 million.", "revenue reached $4,100 million", "$4,100 million", 4100, "third quarter", {}, "period_not_in_sentence"),
    ("period_from_far_away", "Third quarter results. Revenue for the year was $9 million.", "Revenue for the year was $9 million", "$9 million", 9, "Third quarter", {}, "period_not_in_sentence"),
    ("annual_as_q4", _ANNUAL, "revenue was $5,000 million", "$5,000 million", 5000, "December 31, 2026", {"quarter": Q4}, "period_not_this_quarter"),
    ("twelve_months_as_q4", "Twelve months ended December 31, 2026: Revenue $5,000 million.", "Revenue $5,000 million", "$5,000 million", 5000, "December 31, 2026", {"quarter": Q4}, "period_not_this_quarter"),
    ("fiscal_year_as_q4", "Q4 2026 highlights. Fiscal 2026 revenue was $5,000 million.", "Fiscal 2026 revenue was $5,000 million", "$5,000 million", 5000, "Q4 2026", {"quarter": Q4}, "period_not_in_sentence"),
    # R2: the quote names the metric
    ("revenue_as_gross_profit", RELEASE, "Revenue for the third quarter of 2026 was $1,234.5 million", "$1,234.5 million", 1234.5, "third quarter of 2026", {"metric": "fin:gross_profit"}, "metric_not_named"),
    ("take_rate_for_gross_profit_over_tpv", "In the third quarter, take rate was 2.9% of TPV.", "take rate was 2.9%", "2.9%", 2.9, "third quarter", {"metric": "kpi:A:gpt", "unit": "percent", "label": "Gross profit over TPV (take rate)", "strict": ["gross", "profit", "tpv"]}, "metric_not_named"),
    # R3: basis qualifiers, in both directions
    ("adjusted_for_gaap", "Adjusted operating margin for the third quarter was 12.5%, and GAAP operating margin was 4.1%.", "Adjusted operating margin for the third quarter was 12.5%", "12.5%", 12.5, "third quarter", {"metric": "kpi:A:om", "unit": "percent", "label": "GAAP operating margin"}, "basis_mismatch"),
    ("constant_currency_for_reported", "Third quarter net sales increased 24.9% on a constant currency basis.", "Third quarter net sales increased 24.9%", "24.9%", 24.9, "Third quarter", {"metric": "kpi:A:ns", "unit": "percent", "label": "Net sales"}, "basis_mismatch"),
    ("label_adjusted_sentence_not", "Third quarter operating margin was 12.5%.", "Third quarter operating margin was 12.5%", "12.5%", 12.5, "Third quarter", {"metric": "kpi:A:om", "unit": "percent", "label": "Adjusted operating margin", "terms": ["operating margin"]}, "basis_mismatch"),
    # R5: scale, currency, unit
    ("units_when_table_in_thousands", "Consolidated statements (in thousands of New Taiwan dollars) Three months ended September 30, 2026: Net revenue 992,378,650", "Net revenue 992,378,650", "992,378,650", 992378650, "Three months ended September 30, 2026", {"unit": "TWD", "raw": {"scale": None, "currency": "TWD"}}, "scale_not_stated"),
    ("convenience_dollars_for_twd", "In the third quarter, diluted EPS was NT$17.44 (US$2.92 per ADR unit).", "diluted EPS was NT$17.44 (US$2.92 per ADR unit)", "US$2.92", 2.92, "third quarter", {"metric": "fin:diluted_eps", "unit": "TWD", "label": "diluted EPS", "raw": {"scale": None, "currency": "TWD"}}, "unit_disagrees"),
    ("scale_stated_elsewhere", "Third quarter: net income 4,321 (in thousands). Total customers reached 1.2 million.", "net income 4,321", "4,321", 4321, "Third quarter", {"metric": "fin:net_income", "raw": {"scale": "millions"}}, "scale_not_stated"),
    ("percentage_points_as_percent", "Third quarter gross margin rose 1.2 percentage points.", "gross margin rose 1.2 percentage points", "1.2 percentage points", 1.2, "Third quarter", {"metric": "kpi:A:gm", "unit": "percent", "label": "gross margin", "raw": {"unit": "percent"}}, "unit_not_stated"),
    ("points_after_percent", "Third quarter gross margin rose 120 basis points year over year.", "gross margin rose 120 basis points", "120 basis points", 120, "Third quarter", {"metric": "kpi:A:gm", "unit": "percent", "label": "gross margin", "raw": {"unit": "percent"}}, "unit_not_stated"),
    ("ratio_stated_as_percent", "Third quarter net charge-off ratio was 0.72%.", "net charge-off ratio was 0.72%", "0.72%", 0.72, "Third quarter", {"metric": "kpi:A:nco", "unit": "ratio", "label": "net charge-off ratio", "raw": {"unit": "ratio"}}, "unit_disagrees"),
    ("per_share_for_a_total", "Third quarter net income was $1.20 per share.", "net income was $1.20 per share", "$1.20", 1.2, "Third quarter", {"metric": "fin:net_income"}, "per_share_figure"),
    # R6: sign
    ("negative_without_sign", "Third quarter operating income was $12.3 million despite lower volumes.", "operating income was $12.3 million despite lower volumes", "$12.3 million", -12.3, "Third quarter", {"metric": "fin:operating_income"}, "sign_not_stated"),
    ("loss_read_as_income", "Third quarter net loss was $12.3 million.", "net loss was $12.3 million", "$12.3 million", 12.3, "Third quarter", {"metric": "fin:net_income", "terms": ["net loss"]}, "sign_disagrees"),
    # R7: approximation is a claim, never for a statement line, a calc input or an unlisted bound
    ("range", "In the third quarter, net revenue retention was 118% to 120%.", "net revenue retention was 118% to 120%", "118%", 118, "third quarter", {"metric": "kpi:A:nrr", "unit": "percent", "label": "net revenue retention", "raw": {"unit": "percent"}}, "range_figure"),
    ("about_for_a_statement_line", "In the third quarter, CapEx was approximately $443 million.", "CapEx was approximately $443 million", "$443 million", 443, "third quarter", {"metric": "fin:capex", "terms": ["capex"]}, "approximate_figure"),
    ("about_for_a_calc_input", "In the third quarter, retention was about 5%.", "retention was about 5%", "5%", 5, "third quarter", {"metric": "kpi:A:r", "unit": "percent", "label": "retention", "input": True, "raw": {"unit": "percent"}}, "approximate_figure"),
    ("unlisted_bound", "This quarter, our retention rate was over 119%.", "retention rate was over 119%", "over 119%", 119, "This quarter", {"metric": "kpi:A:r", "unit": "percent", "label": "retention rate", "raw": {"unit": "percent"}}, "approximate_figure"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "text", "quote", "said", "value", "when", "kw", "reason"),
    _REFUSED,
    ids=[c[0] for c in _REFUSED],
)
def test_admit_refuses_the_reviewed_failures(
    name: str,
    text: str,
    quote: str,
    said: str,
    value: float,
    when: str,
    kw: dict[str, Any],
    reason: str,
) -> None:
    assert _admit(text, quote, said, value, when, **kw) == reason


def test_a_fin_line_is_refused_from_a_call_transcript() -> None:
    text = "Third quarter revenue was $1,494 million."
    assert _admit(
        text, "revenue was $1,494 million", "$1,494 million", 1494, calls=frozenset({1})
    ) == ("call_figure_for_statement_line")


_ADMITTED: list[tuple[str, str, str, str, float, str, dict[str, Any], str]] = [
    ("release_lead_sentence", "TSMC reported revenue of NT$1,494.24 billion for the third quarter ended September 30, 2026, up 10% from the previous quarter.", "revenue of NT$1,494.24 billion for the third quarter ended September 30, 2026", "NT$1,494.24 billion", 1494.24, "third quarter ended September 30, 2026", {"unit": "TWD", "raw": {"scale": "billions", "currency": "TWD"}}, "ok:reported:1.49424e+12"),
    ("gross_profit_over_tpv", "In the third quarter, Gross profit over TPV was at 0.72%.", "Gross profit over TPV was at 0.72%", "0.72%", 0.72, "third quarter", {"metric": "kpi:A:gpt", "unit": "percent", "label": "Gross profit over TPV (take rate)", "strict": ["gross", "profit", "tpv"], "raw": {"unit": "percent"}}, "ok:reported:0.72"),
    ("contribution_margin", "In the third quarter, Subscription ARR contribution margin was 16.4%.", "Subscription ARR contribution margin was 16.4%", "16.4%", 16.4, "third quarter", {"metric": "kpi:A:cm", "unit": "percent", "label": "Subscription ARR contribution margin", "strict": ["subscription", "arr", "contribution", "margin"], "raw": {"unit": "percent"}}, "ok:reported:16.4"),
    ("listed_bound_is_a_claim", "Net retention rate was over 119% as of July 31, 2026.", "Net retention rate was over 119% as of July 31, 2026", "over 119%", 119, "July 31, 2026", {"quarter": call_kpis.Quarter.of("2026-07-31", 1), "metric": "kpi:A:nrr", "unit": "percent", "label": "Net retention rate", "listed": True, "raw": {"unit": "percent", "kind": "management_claim"}}, "ok:management_claim:119"),
    ("approximate_claim_for_a_kpi", "Third quarter growth was in the low-teens at 13%.", "growth was in the low-teens at 13%", "13%", 13, "Third quarter", {"metric": "kpi:A:g", "unit": "percent", "label": "growth", "terms": ["growth"], "raw": {"unit": "percent"}}, "ok:management_claim:13"),
    ("parenthesised_loss", "Third quarter operating income (loss) was $(12.3) million.", "operating income (loss) was $(12.3) million", "$(12.3) million", -12.3, "Third quarter", {"metric": "fin:operating_income"}, "ok:reported:-1.23e+07"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "text", "quote", "said", "value", "when", "kw", "result"),
    _ADMITTED,
    ids=[c[0] for c in _ADMITTED],
)
def test_admit_still_admits_stated_figures(
    name: str,
    text: str,
    quote: str,
    said: str,
    value: float,
    when: str,
    kw: dict[str, Any],
    result: str,
) -> None:
    assert _admit(text, quote, said, value, when, **kw) == result


_HEAD = "ACME third quarter 2026 highlights\n• Subscription ARR contribution margin was 16.4%\n• Revenue grew 40% to $5 million"
_CM: dict[str, Any] = {"metric": "kpi:ACME:cm", "unit": "percent", "label": "Subscription ARR contribution margin",
       "strict": ["subscription", "arr", "contribution", "margin"], "raw": {"unit": "percent"}}  # fmt: skip


def test_a_bulleted_list_under_a_heading_that_names_the_quarter_is_admitted() -> None:
    quote = "Subscription ARR contribution margin was 16.4%"
    assert _admit(_HEAD, quote, "16.4%", 16.4, "third quarter 2026", **_CM) == "ok:reported:16.4"
    other = _HEAD + "\n• Revenue for the second quarter of 2026 was $4 million"
    assert _admit(other, quote, "16.4%", 16.4, "third quarter 2026", **_CM) == (
        "period_not_in_sentence"
    )  # a second period anywhere in the passage: the heading no longer names this quarter alone
    versus = _HEAD.replace("was 16.4%", "was 16.4%, up from 10.3%")
    assert _admit(versus, "up from 10.3%", "10.3%", 10.3, "third quarter 2026", **_CM) == (
        "comparison_figure"
    )


def test_the_metric_words_may_follow_the_figure_in_its_sentence() -> None:
    text = "In the third quarter, 16.4% was the Subscription ARR contribution margin."
    assert _admit(text, "16.4% was the Subscription ARR contribution margin", "16.4%", 16.4, "third quarter", **_CM) == "ok:reported:16.4"  # fmt: skip
    text = "In the third quarter, take rate was 2.9% of TPV."
    gp: dict[str, Any] = {"metric": "kpi:ACME:gp", "unit": "percent", "label": "Gross profit over TPV (take rate)",
          "strict": ["gross", "profit", "tpv", "take", "rate"], "raw": {"unit": "percent"}}  # fmt: skip
    assert _admit(text, "take rate was 2.9%", "2.9%", 2.9, "third quarter", **gp) == "metric_not_named"  # fmt: skip


def test_a_growth_figure_names_its_year_over_year_metric_with_any_growth_word() -> None:
    kw: dict[str, Any] = {"metric": "kpi:ACME:tpv", "unit": "percent", "label": "TPV", "strict": ["tpv", "yoy", "growth"], "raw": {"unit": "percent"}}  # fmt: skip
    text = "In the third quarter, TPV reached $18 billion, up 77% year-over-year compared to $10 billion."
    assert _admit(text, "TPV reached $18 billion, up 77% year-over-year", "77%", 77, "third quarter", **kw) == "ok:reported:77"  # fmt: skip


def test_a_change_rule_does_not_name_a_level_metric() -> None:
    for unit in ("pp", "bps", "percent_decel"):
        assert call_kpis._unit(None, "kpi:A:x", unit, None) is None  # pyright: ignore[reportPrivateUsage]
    assert call_kpis._unit(None, "kpi:A:x", "percent", None) == "percent"  # pyright: ignore[reportPrivateUsage]


# --- wanted and run: the gates -------------------------------------------------------------


def test_a_statement_line_is_asked_only_of_an_issuer_without_quarterly_xbrl(
    store: KernelStore, root: Path
) -> None:
    asked = {s["metric"] for s in call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))}
    assert "fin:gross_profit" in asked  # no companyfacts: the release and filing are the source
    year_end = {**_revenue("2025-12-31", 1.0e6, "Q4"), "extractor": extract.COMPANYFACTS_EXTRACTOR}
    store.begin()
    store.insert_rows("facts", [year_end | {"metric_key": "fin:gross_profit"}])
    store.commit()  # a 20-F filer's companyfacts: a year-end instant labelled Q4
    asked = {s["metric"] for s in call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))}
    assert "fin:gross_profit" in asked
    store.begin()
    store.insert_rows("facts", [{**year_end, "period_end": "2026-06-30", "period_type": "Q2"}])
    store.commit()
    asked = {s["metric"] for s in call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))}
    assert asked == {NRR}  # XBRL quarters exist: statement lines come from XBRL, not text


def test_a_statement_line_is_not_read_from_a_call(store: KernelStore, root: Path) -> None:
    store.begin()
    store.insert_rows(
        "passages",
        [{"id": 9, "document_id": 1, "kind": "transcript_turn", "speaker": "Jane Roe",
          "locator_json": json.dumps({"speaker_role": "management"}),
          "text": "Gross profit for the third quarter was about $800 million."}],
    )  # fmt: skip
    store.commit()
    want = call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))
    shown, asked = call_kpis.candidates(store, call_kpis.documents(store, 1, "2026-09-30"), want)
    assert 9 not in {p.passage_id for p in shown} and 3 in {p.passage_id for p in shown}
    assert "fin:gross_profit" in {s["metric"] for s in asked}


def _gross(quote: str = "Gross profit for the third quarter was $800.0 million") -> dict[str, Any]:
    return {"metric": "fin:gross_profit", "passage_id": 3, "value_text": "$800.0 million",
            "value": 800.0, "period_text": "third quarter", "unit": "amount", "scale": "millions",
            "currency": "USD", "kind": "reported", "quote": quote}  # fmt: skip


def test_an_owner_reject_stands_against_a_later_document(store: KernelStore, root: Path) -> None:
    def writer(prompt: str) -> str:
        return json.dumps([_gross()])

    (done,) = call_kpis.run(store, "ACME", writer, model="t", root=root)
    assert done["admitted"] == 1
    (profit,) = facts.get(store, "ACME", ["fin:gross_profit"]).facts
    facts.override(store, profit.fact_id, "reject", "wrong line")
    asked = {s["metric"] for s in call_kpis.wanted(store, "ACME", 1, "2026-09-30", _owner(root))}
    assert "fin:gross_profit" not in asked


def test_two_grounded_answers_that_disagree_admit_neither(store: KernelStore, root: Path) -> None:
    other = {**_gross(), "value_text": "$1,234.5 million", "value": 1234.5,
             "quote": "Revenue for the third quarter of 2026 was $1,234.5 million"}  # fmt: skip
    # the same passage states a second Gross profit figure
    store.begin()
    store.insert_rows(
        "passages",
        [{"id": 8, "document_id": 2, "kind": "text", "locator_json": "{}",
          "text": "Gross profit for the third quarter was $790.0 million."}],
    )  # fmt: skip
    store.commit()
    again = {**_gross("Gross profit for the third quarter was $790.0 million"), "passage_id": 8,
             "value_text": "$790.0 million", "value": 790.0}  # fmt: skip
    (done,) = call_kpis.run(
        store, "ACME", lambda _: json.dumps([_gross(), again, other]), model="t", root=root
    )
    assert done["rejected"].get("conflicting_answers") == 2 and done["admitted"] == 0


def test_unreadable_output_is_not_a_completed_read(store: KernelStore, root: Path) -> None:
    (done,) = call_kpis.run(
        store, "ACME", lambda _: "I found nothing useful.", model="t", root=root
    )
    assert (done["status"], done["reason"]) == ("failed", "unparsed")
    (done,) = call_kpis.run(store, "ACME", lambda _: "[]", model="t", root=root)
    assert done["status"] == "extracted"  # asked again, then read
    (done,) = call_kpis.run(store, "ACME", lambda _: "[]", model="t", root=root)
    assert done["status"] == "reused"


def test_a_malformed_thesis_file_fails_one_issuer_not_the_pass(
    store: KernelStore, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "ACME.json").write_text("{", encoding="utf-8")
    (done,) = call_kpis.run(store, "ACME", lambda _: "[]", model="t", root=root)
    assert (done["status"], done["reason"]) == ("failed", "JSONDecodeError")

    def broken(*args: object, **kwargs: object) -> list[dict[str, Any]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(loop, "covered", _only_acme)
    monkeypatch.setattr(loop, "acquire_issuer", _nothing)
    monkeypatch.setattr(valuation, "sync_market", _none)
    monkeypatch.setattr(sweep, "run", _nothing)
    monkeypatch.setattr(call_kpis, "run", broken)
    detail = loop.run_once(
        store, tmp_path / "k.db", since="2026-06-30", writer=None, model=None,
        now=lambda: dt.datetime(2026, 11, 30, 9, 20), kpi_writer=lambda p, t: "[]", root=root,
    )  # fmt: skip
    assert detail["call_kpis"]["ACME"][0]["status"].startswith("failed: RuntimeError")
