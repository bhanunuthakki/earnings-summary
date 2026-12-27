"""The currency a figure is in: resolved from the money behind it, stored on a derived growth rate,
named in the drivers table, held against the words of a text, and corrected without losing the
text. ACME reports in TWD and states its revenue in USD too, like a foreign issuer with a US
listing. Synthetic figures; no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    artifacts,
    ask,
    calc,
    drivers,
    facts,
    lenses,
    loop,
    reader,
    research,
    thesis,
    valuation,
)
from kernel.store import KernelStore

ENDS = ["2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
YEAR_AGO = ["2024-09-30", "2024-12-31", "2025-03-31", "2025-06-30"]
_QUARTER = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}
DAY = dt.date(2026, 11, 20)
GROWTH, MISMATCH = "revenue_yoy@1", artifacts.CURRENCY_MISMATCH
RULES = [
    {"rule_id": "revenue_down", "kpi_name": "Revenue YoY Growth (USD)", "comparator": "lt",
     "threshold": 0, "unit": "percent", "consecutive_periods": 2},
    {"rule_id": "cash_down", "kpi_name": "Operating Cash Flow YoY Growth (USD)",
     "comparator": "lt", "threshold": -10, "unit": "percent", "consecutive_periods": 2},
]  # fmt: skip


def _facts(
    store: KernelStore, metric: str, values: dict[str, float], unit: str, **more: Any
) -> None:
    """Reported quarters of one metric; ``more`` overrides any column."""
    store.begin()
    kpi = metric.startswith("kpi:")
    store.ensure_metrics(
        [{"key": metric, "family": "kpi" if kpi else "financial", "issuer_id": 1 if kpi else None,
          "label": more.pop("label", metric.rpartition(":")[2])}]
    )  # fmt: skip
    base: dict[str, Any] = {"issuer_id": 1, "metric_key": metric, "dims_json": "{}"}
    base |= {"unit": unit, "currency": unit if len(unit) == 3 else None, "kind": "reported"}
    base |= {"document_id": 1, "status": "admitted", "extractor": "test"}
    store.insert_rows(
        "facts",
        [
            base | {"period_end": end, "period_type": _QUARTER[end[5:]], "value": value} | more
            for end, value in values.items()
        ],
    )
    store.commit()


def _compounding(first: float, yearly: float) -> dict[str, float]:
    """Nine quarters, each ``yearly`` times the same quarter a year earlier."""
    out = {end: first + n * 1e9 for n, end in enumerate(YEAR_AGO)}
    for n, end in enumerate(ENDS):
        out[end] = out[[*YEAR_AGO, *ENDS][n]] * yearly
    return out


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KernelStore]:
    """Revenue grows 50.9% in TWD and 41.2% in USD every quarter; operating cash flow is in TWD
    alone. The owner's two rules both say USD."""
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.insert_rows(
        "documents",
        [{"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar",
          "period_end": ENDS[-1]}],
    )  # fmt: skip
    kernel.insert_rows(
        "passages",
        [{"id": 1, "document_id": 1, "kind": "turn", "locator_json": "{}", "speaker": "CFO",
          "text": "Third quarter revenue rose 41.2% in US dollars. We expect fourth quarter "
          "revenue of US$52.3 billion to US$54.3 billion."},
         {"id": 2, "document_id": 1, "kind": "turn", "locator_json": "{}", "speaker": "CFO",
          "text": "Operating cash flow rose 21.5% on the same basis."}],
    )  # fmt: skip
    kernel.commit()
    _facts(kernel, "fin:revenue", _compounding(12e9, 1.412), "USD")
    _facts(kernel, "fin:revenue", _compounding(400e9, 1.509), "TWD")
    _facts(kernel, "fin:net_cash_from_operating", _compounding(200e9, 1.3), "TWD")
    (tmp_path / "ACME.json").write_text(json.dumps({"ticker": "ACME", "break_rules": RULES}))
    read = thesis.get

    def get(ticker: str, *_: object) -> thesis.Thesis | None:
        return read(ticker, tmp_path)

    monkeypatch.setattr(thesis, "get", get)
    yield kernel
    kernel.close()


def _derived(store: KernelStore, currency: str | None = None, end: str = ENDS[-1]) -> int:
    got = calc.derive(store, "ACME", GROWTH, end, _QUARTER[end[5:]], currency=currency)
    assert not isinstance(got, calc.Failure), got
    return got[0]


def _row(store: KernelStore, fact_id: int) -> Any:
    return store.facts_by_id([fact_id])[0]


def _refused(store: KernelStore, body: str) -> list[tuple[str, str]]:
    failures, _ = artifacts.check(store, body, thesis.get("ACME"), require_case=False)
    return [(f.reason, f.detail) for f in failures]


# --- the basis of a figure ----------------------------------------------------------------------


def test_a_derived_growth_rate_keeps_the_currency_of_its_money(store: KernelStore) -> None:
    fact_id = _derived(store)
    row = _row(store, fact_id)
    assert (row["unit"], row["currency"]) == ("percent", "TWD")
    assert drivers.shown(row["value"], row["unit"]) == "50.9%"  # a percentage, not an amount
    assert calc.basis_currency(store, fact_id) == "TWD"
    level = calc.series(store, "ACME", "fin:revenue")[(ENDS[-1], "Q3")]
    assert calc.basis_currency(store, level.fact_id) == "TWD"
    page = reader.source(store, f"f{fact_id}")
    assert "percent (TWD basis)" in page and "50.90% TWD" not in page


def test_the_basis_of_a_row_stored_without_a_currency(store: KernelStore) -> None:
    """A row from before the currency was stored: from its inputs, two derivations deep, then
    from the issuer's revenue. A stated percentage has none to give."""
    current = _derived(store)
    named = json.dumps({"inputs": [{"fact_id": current}]})
    legacy: dict[str, Any] = {"unit": "percent", "kind": "derived", "document_id": None}
    old = {ENDS[-1]: 50.9}
    _facts(store, "calc:revenue_yoy", old, extractor="legacy", **legacy)
    _facts(store, "calc:decel:calc:revenue_yoy", old, inputs_json=named, **legacy)
    _facts(store, "calc:yoy:kpi:ACME:wafers", old, **legacy)
    _facts(store, "kpi:ACME:share", old, "percent")
    ids = {
        str(r["metric_key"]): int(r["id"])
        for r in store.conn.execute("SELECT id, metric_key FROM facts WHERE currency IS NULL")
    }
    found = calc.basis_currencies(store, list(ids.values()))
    assert {key: found.get(i) for key, i in ids.items()} == {
        "calc:revenue_yoy": "TWD",
        "calc:decel:calc:revenue_yoy": "TWD",
        "calc:yoy:kpi:ACME:wafers": None,  # a count's growth is in no currency
        "kpi:ACME:share": None,
    }


def test_inputs_in_two_currencies_give_no_basis(store: KernelStore) -> None:
    pair = [_derived(store), _derived(store, "USD")]
    mixed = json.dumps({"inputs": [{"fact_id": i} for i in pair]})
    _facts(store, "calc:gap", {ENDS[-1]: 9.7}, "pp", kind="derived", inputs_json=mixed)
    (row,) = store.admitted_facts(1, ["calc:gap"])
    assert calc.basis_currency(store, int(row["id"])) is None


def test_growth_in_a_second_currency_is_a_fact_of_its_own(store: KernelStore) -> None:
    own = _derived(store)
    got = calc.derive_in_currency(store, "ACME", GROWTH, ENDS[-1], "Q3", "USD")
    assert not isinstance(got, calc.Failure)
    second, outcome = got
    assert second != own and outcome.value == pytest.approx(41.2)
    row = _row(store, second)
    assert (row["currency"], row["unit"], row["dims_json"]) == (
        "USD", "percent", '{"currency": "USD"}',
    )  # fmt: skip
    assert row["supersedes_id"] is None
    # Each call returns its own fact, and a plain reader sees the reporting currency only.
    assert calc.derive_in_currency(store, "ACME", GROWTH, ENDS[-1], "Q3", "USD") == got
    assert _derived(store) == own
    assert calc.series(store, "ACME", "calc:revenue_yoy")[(ENDS[-1], "Q3")].fact_id == own
    # The reporting currency by name is the plain fact; one with no figures is a failure.
    assert _derived(store, "TWD") == own
    absent = calc.derive_in_currency(store, "ACME", GROWTH, ENDS[-1], "Q3", "EUR")
    assert isinstance(absent, calc.Failure) and absent.reason == "no_current_value"


def test_a_growth_rate_is_still_no_money(store: KernelStore) -> None:
    """The basis currency on a percentage must not make it an amount for another formula."""
    for end in ENDS:
        _derived(store, end=end)
    got = calc.derive(store, "ACME", "ttm_ratio@1:calc:revenue_yoy/fin:revenue", ENDS[-1], "Q3")
    assert isinstance(got, calc.Failure) and got.reason == "ttm_ratio_requires_monetary_inputs"


# --- the drivers table --------------------------------------------------------------------------


def _line(table: str, label: str) -> str:
    (line,) = [row for row in table.splitlines() if row.startswith(f"| {label} |")]
    return line


def test_the_table_names_the_true_currency_and_adds_the_one_the_rule_asks_for(
    store: KernelStore,
) -> None:
    table = drivers.section(
        store, "ACME", ENDS, "Revenue still grows, so it is met [t:revenue_down]."
    )
    own = _line(table, "Revenue growth, year over year (TWD)")
    second = _line(table, "Revenue growth, year over year (USD)")
    assert own.count("50.9% [f:") == 5 and second.count("41.2% [f:") == 5
    assert table.index(second) == table.index(own) + len(own) + 1  # side by side
    # The rule's row cites the core row's facts, so the bar moves there and the row goes.
    assert "Revenue YoY Growth" not in table and "[t:revenue_down] |" in own
    assert "TWD" in _line(table, "Revenue (TWD)")
    # No USD cash flow is on file: the label is corrected and nothing is invented.
    assert _line(table, "Operating Cash Flow YoY Growth (TWD)").count("30.0% [f:") == 5
    assert "Operating Cash Flow YoY Growth (USD)" not in table
    assert _refused(store, table) == []
    assert drivers.section(store, "ACME", ENDS) == drivers.section(store, "ACME", ENDS)


def test_a_row_whose_quarters_change_currency_names_each_one(store: KernelStore) -> None:
    """No third quarter is on file in TWD: its growth is in USD, the other quarters' in TWD."""
    store.begin()
    store.conn.execute(
        "UPDATE facts SET status = 'rejected' WHERE metric_key = 'fin:revenue' "
        "AND currency = 'TWD' AND period_end IN (?, ?)",
        (ENDS[0], ENDS[-1]),
    )
    store.commit()
    table = drivers.section(store, "ACME", ENDS)
    line = _line(table, "Revenue growth, year over year")
    assert line.count("50.9% (TWD) [f:") == 3 and line.count("41.2% (USD) [f:") == 1
    assert "(TWD)" not in _line(table, "Revenue")  # an amount shows its own currency
    assert _refused(store, table) == []


def test_a_kpi_stated_in_the_other_currency_fills_its_row(store: KernelStore) -> None:
    key = "kpi:ACME:operating_cash_flow_growth_usd"
    label = "Operating cash flow growth, USD"
    _facts(store, key, dict.fromkeys(ENDS[-2:], 21.5), "percent", label=label)
    _facts(store, "kpi:ACME:capex_growth_usd", dict.fromkeys(ENDS, 99.5), "percent")
    table = drivers.section(store, "ACME", ENDS)
    assert _line(table, "Operating Cash Flow YoY Growth (USD)").count("21.5% [f:") == 2
    assert "99.5%" not in table and _refused(store, table) == []


def test_a_label_is_reconciled_only_when_it_names_one_other_currency() -> None:
    fix = drivers.reconcile_currency_label
    assert fix("Revenue YoY Growth (USD)", "TWD") == ("Revenue YoY Growth (TWD)", "USD")
    for kept, currency in (
        ("Revenue YoY Growth (USD)", "USD"),
        ("Revenue YoY Growth (USD)", None),
        ("USD against TWD growth", "TWD"),
        ("Net retention", "TWD"),
    ):
        assert fix(kept, currency) == (kept, None)


def test_guidance_in_another_currency_says_so(store: KernelStore) -> None:
    claim: dict[str, Any] = {"kind": "management_claim", "passage_id": 1, "period_type": None}
    claim |= {"extractor": "kernel.commitments", "captured_at": "2026-11-01T00:00:00+00:00"}
    claim |= {"dims_json": '{"made": "2026-09-30", "span": "quarter"}'}
    spread = '{"comparator": "range", "low": 52.3e9, "high": 54.3e9, "span": "quarter"}'
    ahead = {"2026-12-31": 52.3e9}
    _facts(store, "claim:fin:revenue", ahead, "USD", text_value=spread, **claim)
    said = {"excerpt": "growth of 31% in US dollar terms"}
    point = '{"comparator": "eq", "low": 31.0, "high": null, "span": "quarter"}'
    growth = {"2026-12-31": 31.0}
    _facts(store, "claim:calc:revenue_yoy", growth, "percent", text_value=point, **claim, **said)
    table = drivers.section(store, "ACME", ENDS)
    tag = "(USD guidance vs TWD actuals)"
    assert f"$52.30bn-$54.30bn [p:1] {tag}" in _line(table, "Revenue (TWD)")
    assert tag in _line(table, "Revenue growth, year over year (TWD)")
    assert _refused(store, table) == []


SPREAD = "revenue growth of 6% to 8%"


@pytest.mark.parametrize(
    ("reports_in", "quote", "tag"),
    [
        # A currency that is only an effect on the figure is not the figure's own.
        ("USD", f"We expect {SPREAD}, including about two points of tailwind from the euro.", ""),
        ("USD", f"We expect {SPREAD} on a euro tailwind.", ""),
        ("USD", f"We expect {SPREAD} in euro markets.", ""),
        ("USD", f"With the euro stronger, we expect {SPREAD}.", ""),
        ("USD", f"We expect {SPREAD}. The euro adds two points.", ""),
        ("USD", f"In euro markets, we expect {SPREAD}.", ""),
        ("USD", f"Assuming a stable euro: {SPREAD}.", ""),
        ("USD", "We expect a lift from a stronger euro of 6% to 8%.", ""),
        ("USD", f"We expect {SPREAD} in Japanese yen weakness.", ""),
        ("USD", "We expect revenue growth of 6% to 8%, or 4% to 6% in euros.", ""),
        ("TWD", f"We expect {SPREAD}, despite a weaker US dollar.", ""),
        ("TWD", f"We expect {SPREAD} as the US dollar weakens.", ""),
        ("TWD", f"We expect {SPREAD} in NT dollars.", ""),
        # Words attached to it are.
        ("USD", f"We expect {SPREAD} in euros.", "(EUR guidance vs USD actuals)"),
        ("TWD", f"We expect {SPREAD} in US dollar terms.", "(USD guidance vs TWD actuals)"),
        ("TWD", f"We expect {SPREAD} on a US dollar basis.", "(USD guidance vs TWD actuals)"),
        ("TWD", f"We expect US dollar {SPREAD}.", ""),  # not attached to the figure
        (
            "TWD",
            f"In US dollar terms, we expect fourth quarter {SPREAD}, despite a weaker euro.",
            "(USD guidance vs TWD actuals)",
        ),
    ],
)
def test_growth_guidance_takes_only_the_currency_its_figure_is_in(
    store: KernelStore, reports_in: str, quote: str, tag: str
) -> None:
    if reports_in == "USD":
        store.begin()
        store.conn.execute("UPDATE facts SET status = 'rejected' WHERE currency = 'TWD'")
        store.commit()
    bounds = '{"comparator": "range", "low": 6.0, "high": 8.0, "span": "quarter"}'
    _facts(
        store, "claim:calc:revenue_yoy", {"2026-12-31": 6.0}, "percent", text_value=bounds,
        kind="management_claim", passage_id=1, period_type=None, extractor="kernel.commitments",
        dims_json='{"made": "2026-09-30", "span": "quarter"}', excerpt=quote,
        captured_at="2026-11-01T00:00:00+00:00",
    )  # fmt: skip
    # The gate reads the figures from the cited passage, so it states them.
    store.begin()
    store.conn.execute("UPDATE passages SET text = ? WHERE id = 1", (quote,))
    store.commit()
    label = "Revenue growth, year over year" + (" (TWD)" if reports_in == "TWD" else "")
    line = _line(drivers.section(store, "ACME", ENDS), label)
    assert "6.0%-8.0% [p:1]" in line
    assert ("guidance vs" in line, tag in line) == (bool(tag), True)


@pytest.mark.parametrize(
    ("text", "currency"),
    [
        ("In US dollars, revenue grew 6% to 8%.", "USD"),
        ("In US dollars, we expect revenue to grow 6% to 8%.", "USD"),
        ("In US dollars, revenue from the top 10 customers grew 6% to 8%.", None),
        ("In US dollars, we expect less than the revenue growth of 6% to 8%.", None),
        ("In US dollars, revenue of $52.3 billion, up 6% to 8%.", None),
        ("In US dollars, ACME bills customers whose spend grew 6% to 8%.", None),
        ("Growth of 6% to 8% measured in euros.", "EUR"),
        ("Growth of 6% to 8% in the quarter, measured in euros.", None),
        ("Growth of 6% to 8% in the quarter, or 4% in euros.", None),
    ],
)
def test_a_label_opens_the_clause_of_its_figure_or_follows_it(
    text: str, currency: str | None
) -> None:
    """Opening words count only for the first figure of their own clause."""
    assert artifacts.rate_currency(text, 6.0, 8.0) == currency


# --- the gate -----------------------------------------------------------------------------------


@pytest.fixture
def cites(store: KernelStore) -> Callable[[str], str]:
    """Fills {own} (TWD growth), {usd} (USD growth) and {level} (TWD revenue) into a sentence."""
    level = calc.series(store, "ACME", "fin:revenue")[(ENDS[-1], "Q3")]
    found = {"own": f"[f:{_derived(store)}]", "usd": f"[f:{_derived(store, 'USD')}]"}
    found |= {"level": level.cite, "amount": f"{(level.value or 0.0) / 1e9:.1f}"}
    for name, formula in (
        ("cash", "operating_cash_flow_yoy@1"),
        ("margin", "ratio@1:fin:net_cash_from_operating/fin:revenue"),
    ):
        got = calc.derive(store, "ACME", formula, ENDS[-1], "Q3")
        assert not isinstance(got, calc.Failure), got
        found[name] = f"[f:{got[0]}]" if name == "cash" else f"{got[1].value:.1f}% [f:{got[0]}]"
    price = {"series_key": "price:ACME", "ticker": "ACME", "kind": "price", "value": 290.5}
    price |= {"observed_on": "2026-11-19", "unit": "USD", "currency": "USD", "publisher": "test"}
    (sid,) = store.add_series([price | {"captured_at": "2026-11-19T00:00:00+00:00"}])
    return lambda text: text.format(price=f"[s:{sid}]", **found)


@pytest.mark.parametrize(
    "text",
    [
        "Revenue grew 50.9% in US dollars {own}.",
        "Revenue grew 50.9% (USD) {own}.",
        "Revenue grew 50.9% year over year in USD {own}.",
        "Revenue grew 50.9% {own} in US dollars.",
        "Revenue grew 50.9% (in US dollars {own}).",
        "Revenue grew 50.9% (in US dollars) {own}.",
        "Revenue grew **50.9%** (USD) {own}.",
        "Revenue grew 50.9% USD terms {own}.",
        "Revenue grew 50.9% on a USD basis {own}.",
        "Revenue grew 50.9% measured in USD {own}.",
        "Revenue grew 50.9% expressed in US dollars {own}.",
        "Revenue grew 50.9% {own} in US dollar terms, and demand was strong.",
        "Revenue grew 50.9% {own} in euro and beat the guide.",
        "In US dollar terms, ACME's revenue rose 50.9% {own}.",
        "Revenue grew 50.9% in euros {own}.",
        "Revenue was ${amount} billion {level}.",
        "Revenue was US${amount} billion {level}.",
        "Revenue was {amount} billion USD {level}.",
        "| Revenue YoY Growth (USD) | n/a | 50.9% {own} |",
        # Labelled twice: every label is corrected, not only the first.
        "Revenue was ${amount} billion (USD) {level}.",
        "Revenue was ${amount} billion {level} (USD).",
        "Revenue was ${amount} billion (USD) {level} in US dollars.",
        "Revenue was USD ${amount} billion {level}.",
        "In US dollars, revenue was ${amount} billion {level}.",
        "In US dollars, revenue was US${amount} billion {level}.",
        "In US dollars, revenue was **${amount} billion** (USD) {level}.",
        "| Revenue (USD) | ${amount} billion {level} |",
        "| Revenue (US$ billion) | {amount} billion {level} |",
        "| Revenue (USD) | ${amount} billion (USD) {level} |",
        "| Revenue in US dollars (USD) | ${amount} billion {level} | n/a |",
        "On a US dollar basis, revenue was ${amount} billion USD {level}.",
        "Revenue grew 50.9% (USD) {own} in US dollars.",
        # The labels disagree: the right one does not excuse the wrong one.
        "Revenue was TWD{amount} billion (USD) {level}.",
        "Revenue was ${amount} billion (TWD) {level}.",
        "In US dollars, revenue was TWD{amount} billion {level}.",
        "Revenue was TWD{amount} billion in US dollars {level}.",
        "Revenue was {amount} billion NT dollars {level} (USD).",
        "In US dollars, revenue grew 50.9% (TWD) {own}.",
        "| Revenue (USD) | TWD{amount} billion {level} |",
        # The words open the clause, and a metric and its verb lead to the figure.
        "In US dollars, third quarter revenue was ${amount} billion {level}.",
        "In US dollars, third quarter revenue was TWD{amount} billion {level}.",
        "In US dollars, third quarter revenue grew 50.9% {own}.",
        "On a US dollar basis, the company's third quarter revenue grew 50.9% {own}.",
        "In US dollars, Q3 2026 revenue was up about 50.9% {own}.",
        "- **In USD**, reported revenue growth in the third quarter was 50.9% {own}.",
        "When measured in US dollars, third quarter revenue grew 50.9% {own}.",
        "Demand held; in US dollars, third quarter revenue grew 50.9% {own}.",
        # Whatever the metric and the verb are called, up to ten words.
        "In US dollars, net interest income was ${amount} billion {level}.",
        "In US dollars, wafer revenue totaled ${amount} billion {level}.",
        "In US dollars, wafer revenue totaled TWD{amount} billion {level}.",
        "In US dollars, revenue jumped 50.9% {own}.",
        "In US dollars, wafer revenue at the foundry grew 50.9% {own}.",
        "In US dollars, revenue, net of returns, came in at ${amount} billion {level}.",
        "In US dollars, U.S. revenue (net of returns) climbed 50.9% {own}.",
        "In US dollars, revenue in euro markets grew 50.9% {own}.",
        "In US dollars, one two three four five six seven eight nine ten 50.9% {own}.",
        "In US dollars, the reported 50.9% {own} was lower.",
        "In US dollars, reported growth of 50.9% {own} was lower.",
        "In US dollar terms, the weaker currency trimmed revenue growth of 50.9% {own}.",
        # A row label's brackets may hold more than the currency.
        "| Revenue (USD, bn) | ${amount} billion {level} |",
        "| Revenue (USD, bn) | TWD{amount} billion {level} |",
        "| Revenue growth (YoY, USD) | 50.9% {own} |",
        "| Revenue (in billions of USD) | ${amount} billion {level} |",
        "| Revenue (in billions of US dollars) | {amount} billion {level} |",
        # The year stands before a bracket as it does before "in USD".
        "Revenue grew 50.9% year over year (USD) {own}.",
        "Revenue grew 50.9% year-over-year (USD) {own}.",
        "Revenue grew 50.9% YoY (USD) {own}.",
        "Revenue grew 50.9% {own} YoY (in US dollars).",
        "Revenue grew **50.9%** YoY (USD) {own}.",
    ],
)
def test_a_figure_in_a_currency_its_fact_is_not_in_is_refused(
    store: KernelStore, cites: Callable[[str], str], text: str
) -> None:
    body = cites(text)
    ((reason, detail),) = _refused(store, body)
    assert reason == MISMATCH and re.fullmatch(r"\[f:\d+\] is TWD, not (USD|EUR)", detail)
    # The label is all that is wrong: corrected, the same sentence passes.
    fixed, _ = _healed(store, body)
    assert "TWD" in fixed and "USD" not in fixed and "$" not in fixed


def _healed(store: KernelStore, body: str) -> tuple[str, list[dict[str, object]]]:
    """The text as a writer's last attempt saves it, and the record of what was corrected."""
    fixed, failures, citations = artifacts.settled(store, body, require_case=False, relabel=True)
    assert failures == [] and _refused(store, fixed) == [], fixed
    return fixed, artifacts.corrections(citations)


@pytest.mark.parametrize(
    ("text", "saved"),
    [
        (  # the passage's figure keeps the label it stands under
            "In US dollars, revenue grew 50.9% {own} and operating cash flow 21.5% [p:2].",
            "In US dollars, revenue grew 50.9% (TWD, not USD) {own} and operating cash flow 21.5% [p:2].",
        ),
        (
            "Operating cash flow grew 21.5% [p:2] and revenue 50.9% {own} in US dollars.",
            "Operating cash flow grew 21.5% [p:2] and revenue 50.9% (TWD, not USD) {own} "
            "in US dollars.",
        ),
        (
            "Revenue grew 50.9% {own} in US dollars and operating cash flow 21.5% [p:2].",
            "Revenue grew 50.9% (TWD, not USD) {own} in US dollars and operating cash flow "
            "21.5% [p:2].",
        ),
        (
            "| Revenue growth (USD) | 50.9% {own} | 41.2% [p:1] |",
            "| Revenue growth (USD) | 50.9% (TWD, not USD) {own} | 41.2% [p:1] |",
        ),
        (
            "| Revenue growth (USD) | 41.2% {usd} | 50.9% {own} |",
            "| Revenue growth (USD) | 41.2% {usd} | 50.9% (TWD, not USD) {own} |",
        ),
        (  # every figure under the label is in TWD, or a margin: one label for all
            "| Growth (USD) | 50.9% {own} | 30.0% {cash} | {margin} |",
            "| Growth (TWD) | 50.9% {own} | 30.0% {cash} | {margin} |",
        ),
        (
            "In US dollars, revenue grew 50.9% {own} and operating cash flow 30.0% {cash}.",
            "In TWD, revenue grew 50.9% {own} and operating cash flow 30.0% {cash}.",
        ),
        (  # the other figure has its own label, or stands outside this one
            "Revenue grew 50.9% (USD) {own}, or 41.2% in US dollars [p:1].",
            "Revenue grew 50.9% (TWD) {own}, or 41.2% in US dollars [p:1].",
        ),
        (
            "Revenue grew 50.9% in US dollars {own}, against operating cash flow of 21.5% [p:2].",
            "Revenue grew 50.9% in TWD {own}, against operating cash flow of 21.5% [p:2].",
        ),
        (
            "| Revenue growth | 50.9% (USD) {own} | 41.2% (USD) {usd} |",
            "| Revenue growth | 50.9% (TWD) {own} | 41.2% (USD) {usd} |",
        ),
        (  # labelled twice, and one of the labels may be the other figure's too
            "In US dollars, revenue was ${amount} billion {level} and cash flow grew 21.5% [p:2].",
            "In US dollars, revenue was TWD{amount} billion (TWD, not USD) {level} and cash flow "
            "grew 21.5% [p:2].",
        ),
        (
            "In US dollars, revenue was ${amount} billion {level} against $52.3 billion [p:1].",
            "In US dollars, revenue was TWD{amount} billion (TWD, not USD) {level} against "
            "$52.3 billion [p:1].",
        ),
        (
            "| Revenue (USD) | ${amount} billion (USD) {level} | $52.3 billion [p:1] |",
            "| Revenue (USD) | TWD{amount} billion (TWD, not USD) {level} | $52.3 billion [p:1] |",
        ),
        (
            "| Revenue (USD) | ${amount} billion {level} | $52.3 billion [p:1] |",
            "| Revenue (USD) | TWD{amount} billion (TWD, not USD) {level} | $52.3 billion [p:1] |",
        ),
        (
            "In US dollars, revenue grew 50.9% (USD) {own} and operating cash flow 21.5% [p:2].",
            "In US dollars, revenue grew 50.9% (TWD, not USD) {own} and operating cash flow "
            "21.5% [p:2].",
        ),
        (
            "Revenue was TWD{amount} billion (USD) {level} and cash flow grew 21.5% [p:2].",
            "Revenue was TWD{amount} billion (TWD) {level} and cash flow grew 21.5% [p:2].",
        ),
        (  # billed in one currency, reported in another; two wrong currencies on one figure
            "US dollar-denominated sales were ${amount} billion {level}.",
            "US dollar-denominated sales were TWD{amount} billion {level}.",
        ),
        (
            "In euros, revenue was ${amount} billion {level} and cash flow grew 21.5% [p:2].",
            "In euros, revenue was TWD{amount} billion (TWD, not EUR) {level} and cash flow grew "
            "21.5% [p:2].",
        ),
        (
            "Revenue was USD ${amount} billion {level}, against $52.3 billion [p:1].",
            "Revenue was TWD {amount} billion {level}, against $52.3 billion [p:1].",
        ),
        (  # the label opens the clause
            "In US dollars, third quarter revenue was ${amount} billion {level}.",
            "In TWD, third quarter revenue was TWD{amount} billion {level}.",
        ),
        (
            "In US dollars, third quarter revenue grew 50.9% {own} and cash flow 21.5% [p:2].",
            "In US dollars, third quarter revenue grew 50.9% (TWD, not USD) {own} and cash flow "
            "21.5% [p:2].",
        ),
        (  # only the attached label is corrected: the other words are of another thing
            "Revenue was ${amount} billion {level} with most sales in US dollars.",
            "Revenue was TWD{amount} billion {level} with most sales in US dollars.",
        ),
        (
            "Revenue grew 50.9% (USD) {own} with debt in US dollars.",
            "Revenue grew 50.9% (TWD) {own} with debt in US dollars.",
        ),
        (
            "In US dollars, net interest income was ${amount} billion {level}.",
            "In TWD, net interest income was TWD{amount} billion {level}.",
        ),
        (
            "| Revenue growth (YoY, USD) | 50.9% {own} |",
            "| Revenue growth (YoY, TWD) | 50.9% {own} |",
        ),
        (
            "Revenue grew 50.9% year over year (USD) {own}, or 41.2% in US dollars [p:1].",
            "Revenue grew 50.9% year over year (TWD) {own}, or 41.2% in US dollars [p:1].",
        ),
        # A label that stays over a corrected figure never contradicts it: the row's other figure
        # needs it,
        (
            "| Revenue (USD, bn) | ${amount} billion {level} | $52.3 billion [p:1] |",
            "| Revenue (USD, bn) | TWD{amount} billion (TWD, not USD) {level} | $52.3 billion [p:1] |",
        ),
        (
            "| Revenue (in billions of USD) | ${amount} billion (TWD) {level} | $52.3 billion [p:1] |",
            "| Revenue (in billions of USD) | TWD{amount} billion (TWD, not USD) {level} "
            "| $52.3 billion [p:1] |",
        ),
        (
            "| Revenue (USD) | \N{EURO SIGN}{amount} billion {level} | $52.3 billion [p:1] |",
            "| Revenue (USD) | TWD{amount} billion (TWD, not USD) {level} | $52.3 billion [p:1] |",
        ),
        (  # or its words open the clause too far from the figure to be read as its own.
            "In US dollars, revenue was below ${amount} billion {level}.",
            "In US dollars, revenue was below TWD{amount} billion (TWD, not USD) {level}.",
        ),
        (
            "In US dollars, growth was 41.2% {usd} and revenue ${amount} billion {level}.",
            "In US dollars, growth was 41.2% {usd} and revenue TWD{amount} billion "
            "(TWD, not USD) {level}.",
        ),
        (
            "In US dollars revenue was ${amount} billion {level}.",
            "In US dollars revenue was TWD{amount} billion (TWD, not USD) {level}.",
        ),
        (  # Opening words corrected for one figure are right for the next.
            "In US dollars, revenue was ${amount} billion {level}, up 50.9% (USD) {own}.",
            "In TWD, revenue was TWD{amount} billion {level}, up 50.9% (TWD) {own}.",
        ),
    ],
)
def test_a_correction_never_changes_the_currency_of_another_figure(
    store: KernelStore, cites: Callable[[str], str], text: str, saved: str
) -> None:
    body = cites(text)
    assert [reason for reason, _ in _refused(store, body)][:1] == [MISMATCH]
    fixed, record = _healed(store, body)
    assert fixed == cites(saved)
    assert [(r["before"], r["after"]) for r in record] == [(body, fixed)]


def test_a_correction_stays_in_its_own_sentence(
    store: KernelStore, cites: Callable[[str], str]
) -> None:
    """A line whose words open a longer sentence: each is corrected as its own figures allow."""
    short = cites("Revenue grew 50.9% {own} in US dollars")
    longer = f"{short} and operating cash flow 21.5% [p:2]."
    fixed, record = _healed(store, f"  {short}\n- Demand held.  {longer}")
    kept = longer.replace("50.9%", "50.9% (TWD, not USD)")
    assert fixed == f"  {short.replace('US dollars', 'TWD')}\n- Demand held.  {kept}"
    assert len(record) == 2


def test_a_restamp_corrects_an_older_text_and_records_it(
    store: KernelStore, cites: Callable[[str], str]
) -> None:
    """No writer is asked: a right sentence stays as it is, a wrong label is corrected without
    touching the passage's figure, and the result and the new row say what changed."""
    right = cites("Revenue grew 50.9% {own} (in US dollars, 41.2% [p:1]).")
    wrong = cites("In US dollars, revenue grew 50.9% {own} and operating cash flow 21.5% [p:2].")
    store.begin()
    store.insert_rows(
        "artifacts",
        [{"id": 1, "issuer_id": 1, "kind": loop.KIND, "period_end": ENDS[-1],
          "body_md": f"## Read\n{right}\n{wrong}", "citations_json": "[]", "input_sha256": "old",
          "policy_version": "v", "verification": "gate-v15", "created_at": "2026-11-01"}],
    )  # fmt: skip
    store.commit()
    got = valuation.stamp(store, loop.KIND, "ACME", ENDS[-1], DAY)
    assert got.saved and got.artifact_id != 1, got.failures
    corrected = wrong.replace("50.9%", "50.9% (TWD, not USD)")
    ((before, after),) = [(r["before"], r["after"]) for r in got.relabelled]
    assert (before, after) == (wrong, corrected)
    row = store.artifact_by_id(got.artifact_id or 0)
    assert row is not None and f"{right}\n{corrected}\n" in row["body_md"]
    assert got.relabelled[0] in json.loads(row["citations_json"])
    # Stamped again, the corrected text has nothing left to correct.
    again = valuation.stamp(store, loop.KIND, "ACME", ENDS[-1], DAY)
    assert again.saved and again.relabelled in ([], got.relabelled)


@pytest.mark.parametrize(
    "text",
    [
        "Revenue rose 50.9% in NT dollars {own} and 41.2% in US dollars [p:1].",
        "Revenue rose 41.2% in US dollars and 50.9% in NT dollars [p:1] {own}.",
        "Revenue rose 50.9% {own}, or 41.2% in US dollars {usd}.",
        "Revenue rose 50.9% {own}; in US dollars growth was 41.2% [p:1].",
        "Revenue rose 50.9% (USD 41.2%) {own} {usd}.",
        "Revenue grew 50.9% {own} (in US dollars, 41.2% [p:1]).",
        "Revenue grew 50.9% {own} (in US dollar terms, 41.2% [p:1]).",
        "Revenue grew 50.9% {own} (in US dollars, management reported 41.2% [p:1]).",
        "Revenue grew 50.9% {own}, in US dollars, 41.2% [p:1].",
        "Revenue grew 50.9% {own}, in US dollars about 41.2% [p:1].",
        "Revenue grew 50.9% {own}, in US dollars, growth was 41.2% [p:1].",
        "Revenue grew 50.9% year over year (on a US dollar basis, up 41.2% [p:1]) {own}.",
        "Revenue growth in NT dollars and US dollars was 50.9% {own} and 41.2% [p:1].",
        "Revenue grew 41.2% [p:1] and 50.9% {own} in US dollars and NT dollars.",
        "Revenue grew 41.2% in USD - 50.9% as reported {own} [p:1].",
        "| Revenue growth | 50.9% {own} (in US dollars, 41.2% [p:1]) |",
        "Revenue rose 50.9% {own}, USD strength aside.",
        "Revenue rose 50.9% {own} on a US dollar tailwind.",
        "Revenue rose 50.9% {own} on a USD tailwind.",
        "Revenue rose 50.9% in euro markets {own}.",
        "Revenue rose 50.9% {own} in US dollar-denominated contracts.",
        "| Revenue growth (USD) | 50.9% (TWD, not USD) {own} | 41.2% [p:1] |",
        "A weaker US dollar did not stop revenue, which rose 50.9% {own}.",
        "ACME bills in US dollars, and its revenue grew 50.9% {own}.",
        "USD growth trailed the reported 50.9% {own}.",
        "Revenue grew 50.9% {own} while the shares trade at $290.50 {price}.",
        "At US$290.50 {price}, the price assumes growth near 50.9% {own}.",
        "Revenue was NT${amount} billion {level}, against guidance of US$52.3 billion [p:1].",
        "Revenue was TWD{amount} billion {level}.",
        "Revenue was TWD{amount} billion (TWD) {level}.",
        "Revenue was TWD{amount} billion {level}, in US dollars US$52.3 billion [p:1].",
        "Revenue was TWD{amount} billion {level} (US$52.3 billion [p:1]).",
        "Revenue grew 41.2% in US dollars to TWD{amount} billion {usd} {level}.",
        "Growth went from 41.2% (USD) {usd} to 50.9% (TWD) {own}.",
        "Growth went from 41.2% (USD) to 50.9% (TWD) {usd} {own}.",
        "US dollar-denominated sales were TWD{amount} billion {level}.",
        "One unit of USD rose to TWD{amount} billion {level}.",
        "Measured as USD against TWD, revenue was TWD{amount} billion {level}.",
        "Revenue was TWD{amount} billion {level}, TWD vs USD aside.",
        "Revenue was TWD{amount} billion {level} (TWD vs USD).",
        "Revenue was TWD{amount} billion (about $52.3 billion) {level} [p:1].",
        "In US dollars, revenue was TWD{amount} billion (TWD, not USD) {level}.",
        "| Revenue (USD) | TWD{amount} billion (TWD, not USD) {level} |",
        "| Revenue growth (TWD) | 50.9% {own} (in US dollars, 41.2% {usd}) |",
        "| Revenue growth (TWD) | 50.9% {own} | 41.2% (USD) {usd} |",
        "| Revenue growth | 50.9% (TWD) {own} | 41.2% (USD) {usd} |",
        "| Growth, USD against TWD | 41.2% {usd} | 50.9% {own} |",
        "| Revenue growth (USD) | 41.2% {usd} | 41.2% [p:1] |",
        "| Price (USD) | $290.50 {price} |",
        # Words that speak in USD, but in another clause, of another figure or of what is billed.
        "ACME bills in US dollars and its revenue grew 50.9% {own}.",
        "Contracts are priced in US dollars, so third quarter revenue rose 50.9% {own}.",
        "Third quarter revenue rose 50.9% {own} as ACME bills most customers in US dollars.",
        "ACME, whose shares trade in US dollars, grew revenue 50.9% {own}.",
        "In US dollars, ACME bills most customers, but revenue grew 50.9% {own}.",
        "In US dollars growth was lower; third quarter revenue rose 50.9% {own}.",
        "Revenue rose 50.9% {own}, helped by growth in USD contracts.",
        "Revenue rose 50.9% {own}, helped by growth in US dollar denominated contracts.",
        "Despite weakness in yen, third quarter revenue rose 50.9% {own}.",
        "In euro markets, third quarter revenue grew 50.9% {own}.",
        "Revenue rose 50.9% in NT dollars, not in US dollars {own}.",
        "Revenue grew faster in NT dollars than in US dollars, up 50.9% {own}.",
        "Revenue was TWD{amount} billion {level} and growth in US dollars was strong.",
        "Revenue rose 50.9% {own} in the quarter (in US dollars, management reported 41.2% [p:1]).",
        "Revenue rose 50.9% {own} in the quarter; in US dollars, growth was 41.2% [p:1].",
        "Revenue rose 50.9% in the quarter {own}, while in US dollars it rose 41.2% [p:1].",
        "In US dollars, third quarter revenue grew 41.2% [p:1] and in NT dollars 50.9% {own}.",
        "In US dollars, third quarter revenue grew 41.2% {usd}, against 50.9% as reported {own}.",
    ],
)
def test_a_contrast_or_a_price_beside_foreign_growth_passes(
    store: KernelStore, cites: Callable[[str], str], text: str
) -> None:
    assert _refused(store, cites(text)) == []


@pytest.mark.parametrize(
    ("metric", "value", "unit", "currency", "text", "kept"),
    [
        ("calc:revenue_yoy", 50.9, "percent", "TWD",
         "Revenue grew 50.9% {f} with most sales in US dollars.", "in US dollars"),
        ("calc:revenue_yoy", 50.9, "percent", "TWD",
         "Revenue grew 50.9% in TWD {f} with most sales in US dollars.", "in US dollars"),
        ("fin:net_income", 783e6, "USD", "USD",
         "Net income was $783 million {f} on a loan book mostly in Brazilian reais.",
         "in Brazilian reais"),
        ("calc:operating_margin", 42.1, "percent", "USD",
         "Operating margin was 42.1% {f} with most costs in euros.", "in euros"),
        ("fin:free_cash_flow", 476.6e9, "TWD", "TWD",
         "Free cash flow was TWD476.6 billion {f} with debt in US dollars.", "in US dollars"),
    ],
)  # fmt: skip
def test_a_currency_that_describes_another_thing_survives(
    store: KernelStore, metric: str, value: float, unit: str, currency: str, text: str, kept: str
) -> None:
    """Words after a noun of their own are the writer's: never refused, never rewritten."""
    _facts(store, metric, {ENDS[-1]: value}, unit, currency=currency, extractor="survival")
    (fact_id,) = [
        int(row["id"])
        for row in store.conn.execute("SELECT id FROM facts WHERE extractor = 'survival'")
    ]
    body = text.format(f=f"[f:{fact_id}]")
    assert _refused(store, body) == []
    assert _healed(store, body) == (body, []) and kept in body


@pytest.mark.parametrize(
    "text",
    [
        "Revenue grew 50.9% {own} as ACME invoices its largest customers in US dollars.",
        "Revenue grew 50.9% {own}, and it holds most of its cash in US dollars.",
        "Revenue grew 50.9% {own} despite costs in euros and debt in US dollars.",
        "Revenue grew 50.9% {own} in USD contracts.",
        "Revenue grew 50.9% {own} on a stronger US dollar.",
        "In US dollars, ACME bills customers whose spend grew 50.9% {own}.",
        # A currency in a list that a noun ends describes the noun.
        "Revenue rose 50.9% {own} in euro, yen and sterling markets.",
        "Revenue rose 50.9% {own} in US dollar and other markets.",
        "Revenue rose 50.9% {own} in USD, EUR or GBP contracts.",
        "Revenue rose 50.9% {own} in euro, yen, sterling and other markets.",
        "Revenue rose 50.9% {own} in euro and emerging markets.",
        "Revenue rose 50.9% in US dollar and other markets {own}.",
        "In euro, yen and sterling markets, revenue rose 50.9% {own}.",
        "In US dollar and other markets, revenue rose 50.9% {own}.",
        "| Revenue growth (ex-USD) | 50.9% {own} |",
        "| Revenue growth (USD contracts) | 50.9% {own} |",
        # Opening words do not reach past a comparison, a negation, a new clause or ten words.
        "In US dollars, growth was slower than the 50.9% reported {own}.",
        "In US dollars, growth was slower than the 50.9% in NT dollars {own}.",
        "In US dollars, growth was below the 50.9% reported {own}.",
        "In US dollars, growth lagged the reported 50.9% {own}.",
        "In US dollars, revenue growth trailed the 50.9% {own} in NT dollars.",
        "In US dollars, growth was not 50.9% {own}.",
        "In US dollars, growth was lower, as revenue grew 50.9% {own}.",
        "In US dollars, growth was lower, and in NT dollars it was 50.9% {own}.",
        "In US dollars, growth was lower (50.9% in NT dollars {own}).",
        "In US dollars, one two three four five six seven eight nine ten eleven 50.9% {own}.",
        "Demand held; in US dollars, growth fell short of the 50.9% reported {own}.",
        "Revenue was TWD{amount} billion {level} on contracts priced in US dollars.",
        "| Sales to US dollar customers | 50.9% {own} |",
        "| Revenue growth | 50.9% {own} with most sales in US dollars |",
        # The price of that: a label with other words between it and the figure is not read.
        "USD revenue rose 50.9% {own}.",
        "Revenue growth (USD) was 50.9% {own}.",
        "Revenue grew 50.9% in the quarter (USD) {own}.",
        "Revenue grew 50.9% {own} on strong demand, measured in US dollars.",
    ],
)
def test_a_currency_not_attached_to_the_figure_is_left_alone(
    store: KernelStore, cites: Callable[[str], str], text: str
) -> None:
    body = cites(text)
    assert _refused(store, body) == []
    assert _healed(store, body) == (body, [])


@pytest.mark.parametrize(
    ("currency", "text", "saved"),
    [
        ("USD", "Sales were ¥989.9 billion {f}.", "Sales were USD989.9 billion {f}."),
        ("TWD", "Sales were ¥989.9 billion (JPY) {f}.", "Sales were TWD989.9 billion (TWD) {f}."),
        ("TWD", "Sales were CN¥989.9 billion {f}.", "Sales were TWD989.9 billion {f}."),
        ("JPY", "Sales were ¥989.9 billion {f}.", None),
        ("CNY", "Sales were ¥989.9 billion {f}.", None),  # the yuan has the same sign
        ("CNY", "Sales were ¥989.9 billion (RMB) {f}.", None),
        ("CNY", "Sales were CN¥989.9 billion {f}.", None),
        ("CNY", "Sales were ¥989.9 billion (JPY) {f}.", "Sales were CNY989.9 billion (CNY) {f}."),
        ("JPY", "Sales were ¥989.9 billion (RMB) {f}.", "Sales were ¥989.9 billion (JPY) {f}."),
    ],
)
def test_the_yen_sign_is_read_as_yen_or_yuan(
    store: KernelStore, currency: str, text: str, saved: str | None
) -> None:
    _facts(store, "fin:sales", {ENDS[-1]: 989.9e9}, currency)
    (row,) = store.admitted_facts(1, ["fin:sales"])
    body = text.format(f=f"[f:{row['id']}]")
    assert [reason for reason, _ in _refused(store, body)] == ([MISMATCH] if saved else [])
    assert _healed(store, body)[0] == (saved or text).format(f=f"[f:{row['id']}]")


def test_a_margin_is_the_same_in_every_currency(store: KernelStore) -> None:
    got = calc.derive(
        store, "ACME", "ratio@1:fin:net_cash_from_operating/fin:revenue", ENDS[-1], "Q3"
    )
    assert not isinstance(got, calc.Failure)
    assert calc.basis_currency(store, got[0]) == "TWD"
    said = f"Cash flow was {got[1].value:.1f}% of revenue in US dollars [f:{got[0]}]."
    assert _refused(store, said) == []


# --- a text corrects itself ---------------------------------------------------------------------


def test_the_revision_gives_the_currency_and_the_figures_on_file(store: KernelStore) -> None:
    body = f"Revenue grew 50.9% in US dollars [f:{_derived(store)}]."
    failures, _ = artifacts.check(store, body, require_case=False)
    asked = loop.revision(body, failures, "ORIGINAL", store=store)
    assert "Currency basis corrections & appended data" in asked
    assert "is measured in TWD, not USD" in asked
    assert f"The same measure in USD: 41.2% [f:{_derived(store, 'USD')}]" in asked
    assert '"Third quarter revenue rose 41.2% in US dollars." [p:1]' in asked
    # Without a store it still names the currency; with nothing on file it says so.
    assert "is measured in TWD" in loop.revision(body, failures, "ORIGINAL")
    euros = body.replace("US dollars", "euros")
    failures, _ = artifacts.check(store, euros, require_case=False)
    assert "No EUR figure for it is on file" in loop.revision(euros, failures, "O", store=store)
    assert "Currency basis" not in loop.revision(body, failures[:0], "ORIGINAL", store=store)


def _annual_report(store: KernelStore) -> None:
    store.begin()
    store.insert_rows(
        "documents",
        [{"id": 2, "issuer_id": 1, "kind": "sec_annual_report", "source": "sec_edgar",
          "period_end": "2025-12-31", "filed_at": "2026-02-12"}],
    )  # fmt: skip
    store.insert_rows(
        "passages",
        [{"id": 3, "document_id": 2, "kind": "filing_section",
          "locator_json": json.dumps({"part": "I", "item": "1"}), "text": "ACME makes wafers."}],
    )  # fmt: skip
    store.commit()


def _memo(store: KernelStore, writer: Callable[[str], str]) -> tuple[research.Memo, str, int]:
    """A memo by ``writer``: the result, the saved body and how often the writer was asked."""
    asked: list[str] = []

    def write(prompt: str, _: str) -> str:
        asked.append(prompt)
        return writer(prompt)

    memo = research.write(store, "ACME", write, today=DAY, model="test")
    row = store.artifact_by_id(memo.artifact_id) if memo.artifact_id else None
    return memo, str(row["body_md"]) if row is not None else "", len(asked)


def test_a_memo_takes_the_appended_figure_and_is_saved(store: KernelStore) -> None:
    _annual_report(store)
    own = f"[f:{_derived(store)}]"

    def writer(prompt: str) -> str:
        appended = re.search(r"The same measure in USD: (41\.2% \[f:\d+\])", prompt)
        if appended is None:
            return f"## The case in brief\nRevenue grew 50.9% in US dollars {own}."
        return f"## The case in brief\nRevenue grew 50.9% in TWD {own}, or {appended[1]} in US dollars."

    memo, body, calls = _memo(store, writer)
    assert (memo.status, calls) == ("saved", 2)
    assert f"50.9% in TWD {own}, or 41.2% [f:" in body


def test_a_memo_that_keeps_the_wrong_label_is_corrected_not_refused(store: KernelStore) -> None:
    _annual_report(store)
    wrong = f"## The case in brief\nRevenue grew 50.9% in US dollars [f:{_derived(store)}]."
    memo, body, calls = _memo(store, lambda _: wrong)
    assert (memo.status, calls) == ("saved", 3)  # the draft and two revisions
    assert "Revenue grew 50.9% in TWD [f:" in body and "50.9% in US dollars" not in body
    row = store.artifact_by_id(memo.artifact_id or 0)
    assert row is not None
    (record,) = artifacts.corrections(json.loads(row["citations_json"]))
    assert "in US dollars" in str(record["before"]) and "in TWD" in str(record["after"])


def test_another_fault_still_gets_one_revision_and_a_refusal(store: KernelStore) -> None:
    _annual_report(store)
    memo, _, calls = _memo(store, lambda _: "## The case in brief\nRevenue grew 12%.")
    assert (memo.status, calls) == ("refused", 2)
    # A wrong label never carries an unsupported figure through with it.
    both = f"Revenue grew 50.9% in US dollars [f:{_derived(store)}]. Margins rose 12%."
    memo, _, calls = _memo(store, lambda _: f"## The case in brief\n{both}")
    assert (memo.status, calls) == ("refused", 3)
    assert [f["reason"] for f in memo.failures] == ["uncited_figure"]


def test_the_revision_gives_a_stated_growth_rate_as_a_percentage(store: KernelStore) -> None:
    """A KPI stored as a percentage with its currency is a rate in that currency, not money."""
    key, end = "kpi:ACME:cloud_growth", ENDS[-1:]
    _facts(store, key, dict.fromkeys(end, 41.2), "percent", currency="USD")
    _facts(store, key, dict.fromkeys(end, 50.9), "percent", currency="TWD")
    own, usd = (
        calc.series(store, "ACME", key, currency)[(end[0], "Q3")].cite
        for currency in ("TWD", "USD")
    )
    body = f"Cloud growth was 50.9% in US dollars {own}."
    failures, _ = artifacts.check(store, body, require_case=False)
    asked = loop.revision(body, failures, "ORIGINAL", store=store)
    assert f"The same measure in USD: 41.2% {usd}" in asked and "$41" not in asked


@pytest.fixture
def on_the_book(store: KernelStore) -> None:
    """ACME as the whole book, for the writers that read the portfolio."""
    row = {"series_key": "weight:ACME", "ticker": "BOOK", "kind": "weight", "value": 1.0}
    row |= {"observed_on": "2026-11-19", "unit": "ratio", "publisher": "test"}
    store.add_series([row | {"captured_at": "2026-11-19T00:00:00+00:00"}])


@pytest.mark.parametrize("scope", ["ACME", ask.PORTFOLIO])
def test_an_answer_heals_a_currency_label(
    store: KernelStore, on_the_book: None, scope: str
) -> None:
    wrong = f"Revenue grew 50.9% in US dollars [f:{_derived(store)}]."
    prompts: list[str] = []

    def stubborn(prompt: str) -> str:
        prompts.append(prompt)
        return wrong

    def asked(question: str, writer: Callable[[str], str]) -> ask.Answer:
        return ask.ask(store, scope, question, writer, period_end=ENDS[-1], today=DAY)

    kept = asked("How fast is it growing?", stubborn)
    assert (kept.status, kept.revisions, len(prompts)) == ("answered", 1, 2)
    assert "Revenue grew 50.9% in TWD [f:" in kept.body and kept.citations
    assert "The same measure in USD: 41.2% [f:" in prompts[1]
    assert kept.conversation_id is not None
    assert store.messages(kept.conversation_id)[-1]["body"] == kept.body
    # The label is all that is forgiven.
    refused = asked("And its margin?", lambda _: f"{wrong} Margins rose 12%.")
    assert refused.status == "refused"
    assert [f["reason"] for f in refused.failures] == ["uncited_figure"]


@pytest.mark.parametrize("book", [True, False])
def test_a_red_team_attack_is_filed_with_its_label_corrected(
    store: KernelStore, on_the_book: None, monkeypatch: pytest.MonkeyPatch, book: bool
) -> None:
    attack = (
        "## missed upside: Growth is underrated\nSeverity: high\n"
        f"Attack: Revenue grew 50.9% in US dollars [f:{_derived(store)}].\n"
        "Question: What would make you add?\nProposed change: Encode an add rung."
    )
    prompts: list[str] = []

    def writer(prompt: str, _: str) -> str:
        prompts.append(prompt)
        return attack

    if book:
        got = lenses.write_book(store, writer, today=DAY)
    else:

        def evidence(*_: object) -> dict[str, Any]:
            return {"lens": "missed_upside", "quarter": {"period_end": ENDS[-1]}}

        monkeypatch.setattr(lenses, "evidence", evidence)
        got = lenses.write(store, "red_team", "ACME", writer, today=DAY, model="test")
    assert (got.status, len(prompts)) == ("saved", 2), got.failures
    assert "The same measure in USD: 41.2% [f:" in prompts[1]
    filed = " ".join(str(dict(row)) for row in store.journal(ids=got.items))
    assert "50.9% in TWD" in filed and "US dollars" not in filed
    ((before, after),) = [(str(r["before"]), str(r["after"])) for r in got.relabelled]
    assert "in US dollars" in before and "in TWD" in after


# --- the research evidence ----------------------------------------------------------------------


def test_the_research_evidence_states_each_figures_currency(store: KernelStore) -> None:
    _annual_report(store)
    _derived(store)
    _facts(store, "kpi:ACME:wafers", {ENDS[-1]: 4_000.0}, "count")
    bundle = research.evidence(store, "ACME", DAY)
    held = {f["metric"]: f["currency"] for f in bundle["financials"]}
    assert held["revenue_yoy"] == held["revenue"] == "TWD" and held["wafers"] is None
    periods = bundle["margin_bridge"]["latest_quarter"]["periods"]
    assert [p["currency"] for p in periods] == ["TWD", "TWD"]


def test_the_peer_median_names_its_peers_to_the_writer(store: KernelStore) -> None:
    def row(key: str, ticker: str, value: float) -> Any:
        base = {"series_key": key, "ticker": ticker, "kind": "valuation", "unit": "x"}
        base |= {"observed_on": "2026-11-19", "publisher": "test", "detail_json": "{}"}
        stamp = {"value": value, "captured_at": "2026-11-19T00:00:00+00:00"}
        return store.series_by_id(store.add_series([base | stamp]))[0]

    priced = valuation.Valuation("ACME", "2026-11-19")
    priced.rows["peer_median"] = row("valuation:ACME:peer_forward_pe_median", "ACME", 21.0)
    assert "peers" not in priced.evidence()["peer_median"]
    priced.peers = [row("valuation:PEER:forward_pe", "PEER", 21.0)]
    (peer,) = priced.evidence()["peer_median"]["peers"]
    assert (peer["ticker"], peer["forward_pe"]) == ("PEER", 21.0)
    assert _refused(store, f"PEER trades at 21.0x {peer['cite']}.") == []


def test_facts_can_be_read_in_one_currency(store: KernelStore) -> None:
    both = [
        facts.get(store, "ACME", ["fin:revenue"], periods=ENDS[-1:], currency=currency).facts
        for currency in (None, "USD", "TWD", "EUR")
    ]
    assert [[f.currency for f in found] for found in both] == [["TWD"], ["USD"], ["TWD"], []]
