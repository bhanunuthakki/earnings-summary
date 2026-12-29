"""The currency a figure is in: resolved from the money behind it, stored on a derived growth rate,
named in the drivers table, written out with a fact token, and held against a currency written
straight against a figure. ACME reports in TWD and states its revenue in USD too, like a foreign
issuer with a US listing. Synthetic figures; no network, no LLM."""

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
        ("USD", f"We expect {SPREAD} in euros.", "(EUR guidance vs USD actuals)"),
        ("TWD", f"In US dollar terms, we expect {SPREAD}.", "(USD guidance vs TWD actuals)"),
        ("TWD", f"We expect {SPREAD} in NT dollars.", ""),
        # An effect on the figure, a market, two currencies or two rates give no one answer.
        ("USD", f"We expect {SPREAD}, including about two points of tailwind from the euro.", ""),
        ("USD", f"With the euro stronger, we expect {SPREAD}.", ""),
        ("USD", f"We expect {SPREAD} in euro markets.", ""),
        ("TWD", f"We expect {SPREAD} in US dollars or euros.", ""),
        ("USD", f"We expect {SPREAD}, or 4% in euros.", ""),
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


# --- fact tokens --------------------------------------------------------------------------------


def _fact(
    store: KernelStore, value: float | None, unit: str | None, currency: str | None = None,
    metric: str = "fin:sales", **more: Any,
) -> int:  # fmt: skip
    """One stored fact of the last quarter: its id."""
    family = "kpi" if metric.startswith("kpi:") else "financial"
    store.begin()
    store.ensure_metrics([{"key": metric, "family": family, "label": metric, "issuer_id": None}])
    row: dict[str, Any] = {"issuer_id": 1, "metric_key": metric, "dims_json": "{}", "value": value}
    row |= {"unit": unit, "currency": currency, "kind": "reported", "status": "admitted"}
    row |= {"period_end": ENDS[-1], "period_type": "Q3", "extractor": "test"}
    fact_id = store.insert_one("facts", row | more)
    store.commit()
    return fact_id


@pytest.mark.parametrize(
    ("value", "unit", "currency", "metric", "written"),
    [
        (1.25e12, "USD", "USD", "fin:assets", "$1.25 trillion"),
        (64_601e6, "USD", "USD", "fin:sales", "$64.6 billion"),
        (-1.254e9, "USD", "USD", "fin:sales", "-$1.25 billion"),
        (425.3e6, "USD", None, "fin:sales", "$425.3 million"),
        (999.96e6, "USD", "USD", "fin:sales", "$1.0 billion"),
        (45_200.0, "USD", "USD", "fin:sales", "$45,200"),
        (123.45, "USD", "USD", "fin:sales", "$123.45"),
        (0.0, "USD", "USD", "fin:sales", "$0.00"),
        (1_250.0, "usd_m", None, "kpi:sales", "$1.25 billion"),
        (989.9e9, "TWD", "TWD", "fin:sales", "TWD 989.9 billion"),
        (-50e6, "TWD", "TWD", "fin:sales", "-TWD 50.0 million"),
        (5.4e9, "EUR", "EUR", "fin:sales", "EUR 5.4 billion"),
        (2.1e9, "GBP", "GBP", "fin:sales", "GBP 2.1 billion"),
        (100e9, "JPY", "JPY", "fin:sales", "JPY 100.0 billion"),
        (50e9, "CNY", "CNY", "fin:sales", "CNY 50.0 billion"),
        (50e9, "RMB", "RMB", "fin:sales", "RMB 50.0 billion"),
        (12.3e9, "CHF", "CHF", "fin:sales", "CHF 12.3 billion"),
        (80.5e9, "DKK", "DKK", "fin:sales", "DKK 80.5 billion"),
        (4.2e9, "HKD", "HKD", "fin:sales", "HKD 4.2 billion"),
        (3.1e9, "BRL", "BRL", "fin:sales", "BRL 3.1 billion"),
        (1.8e9, "CAD", "CAD", "fin:sales", "CAD 1.8 billion"),
        (2.45, "USD/shares", "USD", "fin:eps_diluted", "$2.45"),
        (-0.42, "per_share", "USD", "fin:eps_basic", "-$0.42"),
        (12.35, "TWD", "TWD", "fin:eps_diluted", "TWD 12.35"),
        (0.005, "USD/shares", "USD", "fin:dividend", "$0.005"),
        (2.45, "per_share", None, "kpi:dividend", "2.45"),
        (45.24, "percent", None, "kpi:margin", "45.2%"),
        (45.24, "%", None, "kpi:margin", "45.2%"),
        (50.9, "percent", "TWD", "calc:revenue_yoy", "50.9%"),
        (0.04, "percent", None, "kpi:margin", "0.04%"),
        (-0.034, "ratio", None, "kpi:margin", "-3.4%"),
        (-1e-12, "percent", None, "kpi:margin", "0.0%"),
        (2.5, "pp", None, "kpi:margin", "2.5 pp"),
        (-1.2, "percentage_points", None, "kpi:margin", "-1.2 pp"),
        (-120.0, "bps", None, "kpi:margin", "-120 bps"),
        (2.4, "x", None, "kpi:cover", "2.4x"),
        (2.4, "multiple", None, "kpi:cover", "2.4x"),
        (1.52e9, "shares", None, "fin:shares", "1.52 billion"),
        (42.5e6, "count", None, "kpi:users", "42.5 million"),
        (1_250.0, "count", None, "kpi:users", "1,250"),
        (2_026.0, None, None, "kpi:users", "2,026"),
        (3.34, "actual", None, "kpi:users", "3.34"),
        (45.0, "days", None, "kpi:dso", "45 days"),
        (125.4, "millions", None, "kpi:users", "125 millions"),
    ],
)
def test_a_token_is_written_out_as_the_gate_reads_it(
    store: KernelStore, value: float, unit: str | None, currency: str | None, metric: str,
    written: str,
) -> None:  # fmt: skip
    fact_id = _fact(store, value, unit, currency, metric)
    body = f"It was {{f:{fact_id}}}.\n| Row | {{f:{fact_id}}} |"
    text, failures = artifacts.render_facts(store, body, issuer_id=1)
    shown = f"{written} [f:{fact_id}]"
    assert (text, failures) == (f"It was {shown}.\n| Row | {shown} |", [])
    assert _refused(store, text) == _refused(store, body) == []


def test_every_size_a_token_can_have_passes_the_gate(store: KernelStore) -> None:
    """The text is rounded, never past the precision it shows."""
    sizes = [d * 10.0**e for e in range(-4, 14) for d in (1.0, 1.0049, 2.345, 9.9949, 9.996)]
    kinds = [("USD", "USD"), ("TWD", "TWD"), ("percent", None), ("ratio", None), ("bps", None)]
    kinds += [("count", None), ("x", None), ("USD/shares", "USD"), ("days", None)]
    for unit, currency in kinds:
        ids = [_fact(store, sign * size, unit, currency) for size in sizes for sign in (1, -1)]
        assert _refused(store, "\n".join(f"It was {{f:{i}}}." for i in ids)) == []


def test_each_token_of_a_range_keeps_its_own_scale(store: KernelStore) -> None:
    low, high = _fact(store, 900.0, "USD", "USD"), _fact(store, 1.2e6, "USD", "USD")
    body = f"Sales rose from {{f:{low}}} to {{f:{high}}}."
    text, _ = artifacts.render_facts(store, body)
    assert text == f"Sales rose from $900.00 [f:{low}] to $1.2 million [f:{high}]."
    assert _refused(store, text) == []


def test_a_token_that_cannot_be_written_out_is_refused_as_it_stands(store: KernelStore) -> None:
    store.begin()
    store.insert_rows("issuers", [{"id": 2, "ticker": "BETA"}])
    store.commit()
    empty = _fact(store, None, "USD", "USD")
    held = _fact(store, 9e9, "USD", "USD", status="candidate")
    peer = _fact(store, 9e9, "USD", "USD", issuer_id=2)
    good = _fact(store, 9e9, "USD", "USD")
    foreign = (
        f"{artifacts.ISSUER_MISMATCH}: [f:{peer}] is a fact of BETA (issuer 2), not of the "
        "text's issuer (1)"
    )
    for token, reason, detail in (
        ("999999", "unknown_fact", ""),
        ("revenue", "unknown_fact", ""),
        (str(empty), "unknown_fact", ""),
        (str(held), "unadmitted_fact", "status=candidate"),
        (str(peer), foreign, ""),
    ):
        sentence = f"Sales were {{f:{token}}}."
        wanted = [artifacts.GateFailure(f"{{f:{token}}}", sentence, reason, detail)]
        body = f"Sales were {{f:{good}}}. {sentence}"
        half = f"Sales were $9.0 billion [f:{good}]. {sentence}"
        assert artifacts.render_facts(store, body, issuer_id=1) == (half, wanted)
        assert artifacts.check(store, body, require_case=False, issuer_id=1)[0] == wanted
        text, failures, _ = artifacts.settled(store, body, require_case=False, issuer_id=1)
        assert (text, failures) == (half, wanted)
    # A text about several issuers may write out each one's facts.
    assert artifacts.check(store, f"BETA sold {{f:{peer}}}.", require_case=False)[0] == []


def test_a_saved_text_holds_the_figures_and_cites_not_the_tokens(store: KernelStore) -> None:
    growth, level = _derived(store), calc.series(store, "ACME", "fin:revenue")[(ENDS[-1], "Q3")]
    body = f"Revenue grew {{f:{growth}}} [f:{growth}] to {{f:{level.fact_id}}}, not 50.9% [f:{growth}]."
    got = artifacts.save(
        store, kind="readout", ticker="ACME", period_end=ENDS[-1], body_md=body, input_sha256="k"
    )
    assert got.saved and got.relabelled == [], got.failures
    row = store.artifact_by_id(got.artifact_id or 0)
    amount = f"TWD {(level.value or 0.0) / 1e9:.1f} billion"
    assert row is not None and row["body_md"] == (  # a cite the writer added is not doubled
        f"Revenue grew 50.9% [f:{growth}] to {amount} {level.cite}, not 50.9% [f:{growth}]."
    )
    assert {c["cite"] for c in got.citations} == {f"[f:{growth}]", level.cite}


def test_writers_are_told_of_the_token() -> None:
    for name in ("research", "readout", "prebrief", "ask"):
        assert "Revenue reached {f:12}" in loop.skill(name)


# --- a currency written against a figure --------------------------------------------------------


@pytest.fixture
def cites(store: KernelStore) -> Callable[[str], str]:
    """Fills {own} (TWD growth), {usd} (USD growth) and {level} (TWD revenue) into a sentence."""
    level = calc.series(store, "ACME", "fin:revenue")[(ENDS[-1], "Q3")]
    found = {"own": f"[f:{_derived(store)}]", "usd": f"[f:{_derived(store, 'USD')}]"}
    found |= {"level": level.cite, "amount": f"{(level.value or 0.0) / 1e9:.1f}"}
    return lambda text: text.format(**found)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("Revenue was ${amount} billion {level}.", "USD"),
        ("Revenue was \N{EURO SIGN}{amount} billion {level}.", "EUR"),
        ("Revenue was \N{POUND SIGN}{amount} billion {level}.", "GBP"),
        ("Revenue was \N{YEN SIGN}{amount} billion {level}.", "JPY"),
        ("Revenue was CN\N{YEN SIGN}{amount} billion {level}.", "CNY"),
        ("Revenue was US${amount} billion {level}.", "USD"),
        ("Revenue was R${amount} billion {level}.", "BRL"),
        ("Revenue was USD{amount} billion {level}.", "USD"),
        ("Revenue was HKD {amount} billion {level}.", "HKD"),
        ("Revenue was {amount} billion USD {level}.", "USD"),
        ("Revenue was {amount} billion (USD) {level}.", "USD"),
        ("Revenue was TWD {amount} billion (USD) {level}.", "USD"),
        ("Revenue grew 50.9% (USD) {own}.", "USD"),
        ("| Revenue | ${amount} billion {level} |", "USD"),
    ],
)
def test_a_figure_written_against_another_currency_is_refused(
    store: KernelStore, cites: Callable[[str], str], text: str, said: str
) -> None:
    body = cites(text)
    ((reason, detail),) = _refused(store, body)
    assert reason == MISMATCH and re.fullmatch(rf"\[f:\d+\] is TWD, not {said}", detail)
    # Nothing rewrites the text, also when a caller still asks for it.
    fixed, failures, citations = artifacts.settled(store, body, require_case=False, relabel=True)
    assert fixed == body and [f.reason for f in failures] == [MISMATCH]
    assert artifacts.corrections(citations) == []


@pytest.mark.parametrize(
    "text",
    [
        "Revenue was TWD{amount} billion {level}.",
        "Revenue was NT${amount} billion (TWD) {level}.",
        "Revenue was NTD {amount} billion {level}.",
        "Revenue was {amount} billion {level}.",
        # A currency that is not written against the figure is the writer's own affair.
        "Revenue grew 50.9% {own} with most sales in US dollars.",
        "Revenue grew 50.9% with most sales in US dollars {own}.",
        "In US dollars, ACME bills most customers, but revenue grew 50.9% {own}.",
        "Revenue rose 50.9% {own} in euro, yen and sterling markets.",
        "| Revenue growth (USD) | 50.9% {own} |",
        # The currency is that of the next figure.
        "Revenue rose 50.9% (USD 41.2%) {own} {usd}.",
        "Revenue grew 50.9% {own}, or 41.2% (USD) {usd}.",
        "Revenue was TWD{amount} billion (US$52.3 billion) {level} [p:1].",
        # Another cite of the sentence states the figure, and may state it in that currency.
        "Revenue grew 41.2% (USD) {usd} [p:1].",
    ],
)
def test_any_other_mention_of_a_currency_passes(
    store: KernelStore, cites: Callable[[str], str], text: str
) -> None:
    assert _refused(store, cites(text)) == []


def test_a_figure_another_cite_states_may_be_in_its_currency(store: KernelStore) -> None:
    """The passage states 41.2% too, perhaps in US dollars. A second label ends the doubt."""
    fact_id = _fact(store, 41.2, "percent", "TWD", "calc:order_growth")
    assert _refused(store, f"Growth was 41.2% (USD) [f:{fact_id}] [p:1].") == []
    assert _refused(store, f"Growth was 41.2% (USD) [f:{fact_id}].") == [
        (MISMATCH, f"[f:{fact_id}] is TWD, not USD")
    ]
    assert _refused(store, f"Growth was TWD 41.2% (USD) [f:{fact_id}] [p:1].") == [
        (MISMATCH, f"[f:{fact_id}] is TWD, not USD")
    ]


@pytest.mark.parametrize(
    ("currency", "text", "said"),
    [
        ("JPY", "\N{YEN SIGN}989.9 billion", None),
        ("CNY", "\N{YEN SIGN}989.9 billion", None),  # the yuan has the same sign
        ("CNY", "\N{YEN SIGN}989.9 billion (RMB)", None),
        ("CNY", "CN\N{YEN SIGN}989.9 billion", None),
        ("USD", "\N{YEN SIGN}989.9 billion", "JPY"),
        ("JPY", "CN\N{YEN SIGN}989.9 billion", "CNY"),
        ("CNY", "\N{YEN SIGN}989.9 billion (JPY)", "JPY"),
    ],
)
def test_the_yen_sign_is_read_as_yen_or_yuan(
    store: KernelStore, currency: str, text: str, said: str | None
) -> None:
    fact_id = _fact(store, 989.9e9, currency, currency)
    told = [(MISMATCH, f"[f:{fact_id}] is {currency}, not {said}")] if said else []
    assert _refused(store, f"Sales were {text} [f:{fact_id}].") == told


def test_a_margin_is_the_same_in_every_currency(store: KernelStore) -> None:
    got = calc.derive(
        store, "ACME", "ratio@1:fin:net_cash_from_operating/fin:revenue", ENDS[-1], "Q3"
    )
    assert not isinstance(got, calc.Failure)
    assert calc.basis_currency(store, got[0]) == "TWD"
    assert _refused(store, f"Cash flow was {got[1].value:.1f}% (USD) [f:{got[0]}].") == []


def test_a_restamp_keeps_the_text_and_refuses_a_wrong_label(store: KernelStore) -> None:
    growth = _derived(store)
    for n, (label, saved) in enumerate((("TWD", True), ("USD", False)), start=1):
        store.begin()
        store.insert_rows(
            "artifacts",
            [{"id": n * 10, "issuer_id": 1, "kind": loop.KIND, "period_end": ENDS[-1],
              "body_md": f"## Read\nRevenue grew 50.9% ({label}) [f:{growth}].",
              "citations_json": "[]", "input_sha256": label, "policy_version": "v",
              "verification": "gate-v15", "created_at": "2026-11-01"}],
        )  # fmt: skip
        store.commit()
        got = valuation.stamp(store, loop.KIND, "ACME", ENDS[-1], DAY)
        assert (got.saved, got.relabelled) == (saved, [])
        assert [f.reason for f in got.failures] == ([] if saved else [MISMATCH])


# --- a refused text gets what it needs ----------------------------------------------------------


def test_the_revision_gives_the_currency_and_the_figures_on_file(store: KernelStore) -> None:
    body = f"Revenue grew 50.9% (USD) [f:{_derived(store)}]."
    failures, _ = artifacts.check(store, body, require_case=False)
    asked = loop.revision(body, failures, "ORIGINAL", store=store)
    assert "Currency basis corrections & appended data" in asked
    assert "is measured in TWD, not USD" in asked
    assert f"The same measure in USD: 41.2% [f:{_derived(store, 'USD')}]" in asked
    assert '"Third quarter revenue rose 41.2% in US dollars." [p:1]' in asked
    # Without a store it still names the currency; with nothing on file it says so.
    assert "is measured in TWD" in loop.revision(body, failures, "ORIGINAL")
    euros = body.replace("USD", "EUR")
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
    own = _derived(store)

    def writer(prompt: str) -> str:
        appended = re.search(r"The same measure in USD: 41\.2% \[f:(\d+)\]", prompt)
        if appended is None:
            return f"## The case in brief\nRevenue grew 50.9% (USD) [f:{own}]."
        return f"## The case in brief\nIn TWD revenue grew {{f:{own}}}, or {{f:{appended[1]}}} in US dollars."

    memo, body, calls = _memo(store, writer)
    assert (memo.status, calls) == ("saved", 2)
    assert f"In TWD revenue grew 50.9% [f:{own}], or 41.2% [f:" in body


def test_a_memo_that_keeps_a_fault_gets_one_revision_and_a_refusal(store: KernelStore) -> None:
    _annual_report(store)
    wrong = f"Revenue grew 50.9% (USD) [f:{_derived(store)}]."
    for text, reason in ((wrong, MISMATCH), ("Revenue grew 12%.", "uncited_figure")):
        memo, _, calls = _memo(store, lambda _, text=text: f"## The case in brief\n{text}")
        assert (memo.status, calls) == ("refused", 2)
        assert [f["reason"] for f in memo.failures] == [reason]


def test_the_revision_gives_a_stated_growth_rate_as_a_percentage(store: KernelStore) -> None:
    """A KPI stored as a percentage with its currency is a rate in that currency, not money."""
    key, end = "kpi:ACME:cloud_growth", ENDS[-1:]
    _facts(store, key, dict.fromkeys(end, 41.2), "percent", currency="USD")
    _facts(store, key, dict.fromkeys(end, 50.9), "percent", currency="TWD")
    own, usd = (
        calc.series(store, "ACME", key, currency)[(end[0], "Q3")].cite
        for currency in ("TWD", "USD")
    )
    body = f"Cloud growth was 50.9% (USD) {own}."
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
def test_an_answer_is_stored_with_its_tokens_written_out(
    store: KernelStore, on_the_book: None, scope: str
) -> None:
    growth = _derived(store)
    drafts = iter((f"Revenue grew 50.9% (USD) [f:{growth}].", f"Revenue grew {{f:{growth}}}."))
    prompts: list[str] = []

    def writer(prompt: str) -> str:
        prompts.append(prompt)
        return next(drafts)

    got = ask.ask(store, scope, "How fast is it growing?", writer, period_end=ENDS[-1], today=DAY)
    assert (got.status, got.revisions, len(prompts)) == ("answered", 1, 2)
    assert "The same measure in USD: 41.2% [f:" in prompts[1]
    assert got.body == f"Revenue grew 50.9% [f:{growth}]." and got.citations
    assert store.messages(got.conversation_id or 0)[-1]["body"] == got.body


@pytest.mark.parametrize("book", [True, False])
def test_a_red_team_attack_is_filed_with_its_tokens_written_out(
    store: KernelStore, on_the_book: None, monkeypatch: pytest.MonkeyPatch, book: bool
) -> None:
    growth = _derived(store)
    attack = (
        "## missed upside: Growth is underrated\nSeverity: high\n"
        f"Attack: Revenue grew {{f:{growth}}}.\n"
        "Question: What would make you add?\nProposed change: Encode an add rung."
    )

    def writer(_: str, __: str) -> str:
        return attack

    if book:
        got = lenses.write_book(store, writer, today=DAY)
    else:

        def evidence(*_: object) -> dict[str, Any]:
            return {"lens": "missed_upside", "quarter": {"period_end": ENDS[-1]}}

        monkeypatch.setattr(lenses, "evidence", evidence)
        got = lenses.write(store, "red_team", "ACME", writer, today=DAY, model="test")
    assert (got.status, got.relabelled) == ("saved", []), got.failures
    filed = " ".join(str(dict(row)) for row in store.journal(ids=got.items))
    assert f"Revenue grew 50.9% [f:{growth}]" in filed and "{f:" not in filed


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
