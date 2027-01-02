"""The code-written drivers table: cited cells, ``n/a`` for a missing quarter, a threshold only
for a rule the body cites, no row the gate would refuse, and its place in the saved body and
the reader page. Synthetic issuer; no network, no LLM."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, calc, commitments, dcf, drivers, loop, reader, thesis
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

ENDS = ["2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
_QUARTER = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}
REVENUE = dict(zip(["2025-06-30", *ENDS], [40e6, 42e6, 44e6, 46e6, 48e6, 50.4e6], strict=True))
GROWTH = {"2025-12-31": 11.0, "2026-03-31": 12.5, "2026-06-30": 13.0, "2026-09-30": 14.2}


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME"}])
    kernel.insert_rows(
        "documents",
        [{"id": 1, "issuer_id": 1, "kind": "sec_earnings_filing", "source": "sec_edgar"}],
    )
    kernel.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "kpi:g", "issuer_id": 1, "family": "kpi", "label": "growth"},
        ]
    )
    base: dict[str, Any] = {"issuer_id": 1, "dims_json": "{}", "kind": "reported"}
    base |= {"document_id": 1, "extractor": "kernel.extract.release_table", "status": "admitted"}
    rows = [
        base
        | {"metric_key": "fin:revenue", "period_end": end, "period_type": _QUARTER[end[5:]]}
        | {"value": value, "unit": "USD", "currency": "USD"}
        for end, value in REVENUE.items()
    ] + [
        base
        | {"metric_key": "kpi:g", "period_end": end, "period_type": _QUARTER[end[5:]]}
        | {"value": value, "unit": "percent", "currency": None}
        for end, value in GROWTH.items()
    ]
    kernel.insert_rows("facts", rows)
    kernel.commit()
    ids = {
        str(r["period_end"]): int(r["id"])
        for r in kernel.conn.execute("SELECT id, period_end FROM facts WHERE metric_key = 'kpi:g'")
    }
    rules = {
        "r": thesis.Rule("r", "Net retention", "lt", 10.0, "percent", 1, ""),
        "s": thesis.Rule("s", "Rule of 40 score", "lt", 30.0, "percent", 1, ""),
    }
    owner = thesis.Thesis("ACME", "sha", {}, rules)

    def check(_store: object, _ticker: str, end: str, *_: object, **__: object) -> list[Any]:
        held = ((end, _QUARTER[end[5:]], GROWTH[end], ids[end]),) if end in GROWTH else ()
        return [
            thesis.Verdict(rule, "met", "holds", end, "Q", None, "percent", "fact", quarters=held)
            for rule in rules
        ]

    def get(*_: object) -> thesis.Thesis:
        return owner

    monkeypatch.setattr(thesis, "get", get)
    monkeypatch.setattr(thesis, "check", check)
    yield kernel
    kernel.close()


def test_table_cites_every_cell_and_never_shows_a_missing_quarter_as_zero(
    store: KernelStore,
) -> None:
    table = drivers.section(store, "ACME", ENDS)
    lines = table.splitlines()
    assert lines[0] == drivers.HEADING
    assert lines[3] == "| Driver | " + " | ".join(ENDS) + " | Thesis line |"
    revenue = next(line for line in lines if line.startswith("| Revenue |"))
    assert revenue.count("[f:") == 5 and "$42.0mn" in revenue and "$50.4mn" in revenue
    growth = next(line for line in lines if line.startswith("| Revenue growth"))
    # 48 against 40 and 50.4 against 42 a year earlier; the first three quarters hold no base
    assert growth.count("20.0% [f:") == 2 and growth.split(" | ")[1:4] == ["n/a"] * 3
    retention = next(line for line in lines if line.startswith("| Net retention |"))
    assert retention.split(" | ")[1] == "n/a" and "14.2% [f:" in retention  # no first quarter
    assert "[t:" not in table  # the body cites no rule, so no threshold is shown
    # "Rule of 40 score": bare non-financial "40" passes the inverted gate so the row stays in!
    assert "Rule of 40" in table
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []


def test_threshold_shows_only_for_a_rule_the_body_cites(store: KernelStore) -> None:
    body = "Net retention held above the line, so the rule is met [t:r]."
    table = drivers.section(store, "ACME", ENDS, body)
    assert "| below 10.0% [t:r] |" in table
    whole = drivers.with_table(body, table)
    assert (
        artifacts.check(store, whole, thesis.get("ACME"), {"r": "met"}, require_case=False)[0] == []
    )


def test_no_table_without_two_quarters_and_the_section_is_replaced_in_place(
    store: KernelStore,
) -> None:
    assert drivers.section(store, "ACME", ["2024-03-31", "2024-06-30"]) == ""
    assert drivers.with_table("Body.", "") == "Body.\n"
    first = drivers.with_table("Body.", drivers.HEADING + "\n| a |")
    again = drivers.with_table(first + "\n## Valuation\nPriced.", drivers.HEADING + "\n| b |")
    assert "| a |" not in again and again.index("| b |") < again.index("## Valuation")
    prose_heading = "## Drivers of churn\nEnterprise churn fell."
    kept = drivers.with_table(prose_heading, drivers.HEADING + "\n| a |")
    assert "## Drivers of churn\nEnterprise churn fell." in kept and "| a |" in kept
    built = loop.assembled(store, "ACME", "2026-09-30", "Body.", "## Valuation\nNot priced.")
    assert built.index("Body.") < built.index(drivers.HEADING) < built.index("## Valuation")


def test_reader_shows_the_table_as_a_table(store: KernelStore) -> None:
    html = reader.markdown("- a point\n" + drivers.section(store, "ACME", ENDS) + "\n\nAfter.")
    assert html.count("<table") == 1 and "<th>Driver</th>" in html and "</ul><h3>" in html
    assert "<td class='num'>$50.4mn <a class='k-fn'" in html and "| Revenue" not in html
    assert "---" not in html and html.endswith("<p>After.</p>")


def test_guided_column_shows_forward_management_claims_and_passes_gate(
    store: KernelStore,
) -> None:
    store.begin()
    store.insert_rows(
        "passages",
        [
            {
                "id": 10,
                "document_id": 1,
                "kind": "turn",
                "locator_json": "{}",
                "speaker": "CFO",
                "text": "For Q4 we expect revenue of $52.0 million to $54.0 million.",
            }
        ],
    )
    store.ensure_metrics(
        [
            {"key": "claim:fin:revenue", "family": "kpi", "label": "guidance: fin:revenue"},
            {
                "key": "claim:calc:revenue_yoy",
                "family": "kpi",
                "label": "guidance: calc:revenue_yoy",
            },
            {"key": "claim:kpi:g", "family": "kpi", "label": "guidance: kpi:g"},
        ]
    )
    store.insert_rows(
        "facts",
        [
            {
                "issuer_id": 1,
                "metric_key": "claim:fin:revenue",
                "period_end": "2026-12-31",
                "dims_json": '{"made": "2026-09-30", "span": "quarter"}',
                "value": 52.0e6,
                "text_value": '{"comparator": "range", "high": 54000000.0, "low": 52000000.0, "span": "quarter"}',
                "unit": "USD",
                "kind": "management_claim",
                "document_id": 1,
                "passage_id": 10,
                "extractor": "kernel.commitments",
                "captured_at": "2026-11-01T00:00:00+00:00",
                "status": "admitted",
            },
            {
                # Farther forward target from the same call: nearest target (2026-12-31) must win.
                "issuer_id": 1,
                "metric_key": "claim:fin:revenue",
                "period_end": "2027-03-31",
                "dims_json": '{"made": "2026-09-30", "span": "quarter"}',
                "value": 60.0e6,
                "text_value": '{"comparator": "range", "high": 62000000.0, "low": 60000000.0, "span": "quarter"}',
                "unit": "USD",
                "kind": "management_claim",
                "document_id": 1,
                "passage_id": 10,
                "extractor": "kernel.commitments",
                "captured_at": "2026-11-01T00:00:00+00:00",
                "status": "admitted",
            },
            {
                "issuer_id": 1,
                "metric_key": "claim:calc:revenue_yoy",
                "period_end": "2026-12-31",
                "dims_json": '{"made": "2026-09-30", "span": "quarter"}',
                "value": 21.0,
                "text_value": '{"comparator": "eq", "high": null, "low": 21.0, "span": "quarter"}',
                "unit": "percent",
                "kind": "management_claim",
                "document_id": 1,
                "passage_id": 10,
                "extractor": "kernel.commitments",
                "captured_at": "2026-11-01T00:00:00+00:00",
                "status": "admitted",
            },
            {
                # A range claim lacking passage_id must never fall back to rendering low as a point.
                "issuer_id": 1,
                "metric_key": "claim:kpi:g",
                "period_end": "2026-12-31",
                "dims_json": '{"made": "2026-09-30", "span": "quarter"}',
                "value": 15.0,
                "text_value": '{"comparator": "range", "high": 17.0, "low": 15.0, "span": "quarter"}',
                "unit": "percent",
                "kind": "management_claim",
                "document_id": 1,
                "passage_id": None,
                "extractor": "kernel.commitments",
                "captured_at": "2026-11-01T00:00:00+00:00",
                "status": "admitted",
            },
        ],
    )
    store.commit()
    table = drivers.section(store, "ACME", ENDS)
    assert "| Driver | " + " | ".join(ENDS) + " | Company Guidance | Thesis line |" in table
    assert "2026-12-31: $52.0mn-$54.0mn [p:10]" in table
    assert "2027-03-31" not in table
    assert "2026-12-31: 21.0% [f:" in table
    assert "15.0%" not in table
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []
    # A past quarter's table shows nothing a later call said.
    past = drivers.section(store, "ACME", ENDS[:-1])
    assert past and drivers.GUIDANCE not in past


def test_a_52_week_quarter_excludes_guidance_targeting_its_own_calendar_end(
    store: KernelStore,
) -> None:
    store.begin()
    store.ensure_metrics([{"key": "claim:calc:revenue_yoy", "family": "kpi", "label": "g"}])
    store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": "fin:revenue",
            "period_end": "2026-06-27",
            "period_type": "Q2",
            "dims_json": "{}",
            "value": 48e6,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "document_id": 1,
            "extractor": "kernel.extract.release_table",
            "status": "admitted",
        },
    )
    store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": "claim:calc:revenue_yoy",
            "period_end": "2026-06-30",
            "dims_json": '{"made": "2026-03-31", "span": "quarter"}',
            "value": 12.0,
            "text_value": '{"comparator": "eq", "high": null, "low": 12.0, "span": "quarter"}',
            "unit": "percent",
            "kind": "management_claim",
            "document_id": 1,
            "extractor": "kernel.commitments",
            "captured_at": "2026-05-01T00:00:00+00:00",
            "status": "admitted",
        },
    )
    store.commit()
    table = drivers.section(store, "ACME", [*ENDS[:-2], "2026-06-27"])
    assert table and drivers.GUIDANCE not in table and "2026-06-30:" not in table


def test_the_owner_model_follows_the_table_and_is_replaced_with_it(store: KernelStore) -> None:
    assert drivers.MODEL_HEADING not in drivers.section(store, "ACME", ENDS)  # no DCF stored
    dcf.save(store, "ACME", "fcff", synthetic.FCFF, on="2026-11-20", source={"kind": "test"})
    table = drivers.section(store, "ACME", ENDS)
    assert table.index("| Driver |") < table.index(drivers.MODEL_HEADING)
    built = drivers.with_table(f"Body.\n\n{table}\n\n## Valuation\nPriced.", table)
    assert built.count(drivers.MODEL_HEADING) == built.count(drivers.HEADING + "\n") == 1
    assert built.index(drivers.MODEL_HEADING) < built.index("## Valuation")
    # An issuer with no quarters on file still shows what the owner's model assumes.
    alone = drivers.section(store, "ACME", ["2024-03-31", "2024-06-30"])
    assert alone.startswith(f"{drivers.HEADING}\n{drivers.MODEL_HEADING}\n")
    # A model set after the day the text is priced is not shown.
    early = dt.date(2026, 11, 19)
    assert drivers.MODEL_HEADING not in drivers.section(store, "ACME", ENDS, as_of=early)


def test_a_past_quarters_table_never_shows_a_later_model(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", synthetic.FCFF, on="2026-11-20", source={"kind": "test"})
    store.begin()
    call: dict[str, Any] = {"issuer_id": 1, "kind": "ir_transcript"}
    store.insert_one("documents", call | {"id": 2, "period_end": ENDS[-1]})
    release: dict[str, Any] = {"issuer_id": 1, "kind": "sec_earnings_filing"}
    store.insert_one(
        "documents", release | {"id": 3, "period_end": ENDS[-2], "filed_at": "2026-07-30"}
    )
    store.commit()
    assert drivers.MODEL_HEADING in drivers.section(store, "ACME", ENDS)
    assert drivers.MODEL_HEADING not in drivers.section(store, "ACME", ENDS[:-1])


@pytest.mark.parametrize("name", ["readout", "prebrief", "research"])
def test_each_writer_prompt_carries_the_owner_bar(name: str) -> None:
    text = loop.skill(name)
    assert "Include:" not in text and "# The owner's research bar" in text
    assert "Operations before ratios" in text and "Do not write a table" in text
    assert "do not repeat its figures" not in text


def test_core_financial_rows_appear_once_and_carry_forward_guidance(store: KernelStore) -> None:
    store.begin()
    store.ensure_metrics(
        [
            {"key": "fin:gross_profit", "family": "financial", "label": "gross_profit"},
            {"key": "fin:operating_income", "family": "financial", "label": "operating_income"},
            {"key": "fin:eps_diluted", "family": "financial", "label": "eps_diluted"},
            {"key": "claim:fin:operating_income", "family": "kpi", "label": "guidance: opinc"},
        ]
    )
    base: dict[str, Any] = {
        "issuer_id": 1,
        "dims_json": "{}",
        "kind": "reported",
        "document_id": 1,
        "extractor": "kernel.extract.release_table",
        "status": "admitted",
    }
    for end, gp, op, eps in (
        ("2026-06-30", 30e6, 10e6, 1.10),
        ("2026-09-30", 32e6, 12e6, 1.25),
    ):
        kind = _QUARTER[end[5:]]
        store.insert_one(
            "facts",
            base
            | {"metric_key": "fin:gross_profit", "period_end": end, "period_type": kind}
            | {"value": gp, "unit": "USD", "currency": "USD"},
        )
        store.insert_one(
            "facts",
            base
            | {"metric_key": "fin:operating_income", "period_end": end, "period_type": kind}
            | {"value": op, "unit": "USD", "currency": "USD"},
        )
        store.insert_one(
            "facts",
            base
            | {"metric_key": "fin:eps_diluted", "period_end": end, "period_type": kind}
            | {"value": eps, "unit": "per_share", "currency": "USD"},
        )
    store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": "claim:fin:operating_income",
            "period_end": "2026-12-31",
            "dims_json": '{"made": "2026-09-30", "span": "quarter"}',
            "value": 14e6,
            "text_value": '{"comparator": "ge", "high": null, "low": 14000000.0, "span": "quarter"}',
            "unit": "USD",
            "kind": "management_claim",
            "document_id": 1,
            "extractor": "kernel.commitments",
            "captured_at": "2026-11-01T00:00:00+00:00",
            "status": "admitted",
        },
    )
    store.commit()
    table = drivers.section(store, "ACME", ENDS)
    assert table.count("| Gross margin |") == 1
    assert table.count("| Operating income |") == 1
    assert table.count("| Operating margin |") == 1
    assert table.count("| Diluted EPS |") == 1
    assert "2026-12-31: at least $14.0mn [f:" in table
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []


def test_constant_currency_growth_guidance_carries_cc_tag_and_passes_gate(
    store: KernelStore,
) -> None:
    store.begin()
    store.ensure_metrics([{"key": "claim:calc:revenue_yoy", "family": "kpi", "label": "g"}])
    store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": "claim:calc:revenue_yoy",
            "period_end": "2026-12-31",
            "dims_json": '{"made": "2026-09-30", "span": "year"}',
            "value": 23.0,
            "text_value": '{"comparator": "ge", "high": null, "low": 23.0, "span": "year"}',
            "excerpt": "Expected to grow at least 23% year-over-year on a constant currency basis.",
            "unit": "percent",
            "kind": "management_claim",
            "document_id": 1,
            "extractor": "kernel.commitments",
            "captured_at": "2026-11-01T00:00:00+00:00",
            "status": "admitted",
        },
    )
    store.commit()
    table = drivers.section(store, "ACME", ENDS)
    assert "FY 2026-12-31: at least 23.0% (CC) [f:" in table
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []


def _soft(name: str, kpi: str, operation: str) -> thesis.Rule:
    expression = {"operation": operation}
    return thesis.Rule(name, kpi, "gt", 5.0, "percent", 1, "", expression=expression, soft=True)


def test_a_rule_on_a_core_rows_facts_joins_it_and_stored_names_never_show(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ends = ENDS[-2:]
    growth = [calc.derive(store, "ACME", "revenue_yoy@1", e, _QUARTER[e[5:]]) for e in ends]
    core = {e: got[0] for e, got in zip(ends, growth, strict=True) if isinstance(got, tuple)}
    kpi = {f.period_end: f.fact_id for f in calc.series(store, "ACME", "kpi:g").values()}
    rules = {
        "total": thesis.Rule("total", "Total Revenue YoY Growth", "lt", 5.0, "percent", 2, ""),
        "soft_growth": _soft("soft_growth", "revenue", "yoy_growth"),
        "soft_level": _soft("soft_level", "revenue", "yoy_decel_bps"),
        "share": _soft("share", "marketing_expense, gross_bookings", "ttm_ratio"),
        "gap": _soft("gap", "marketing_expense, gross_bookings", "difference"),
        "spend": _soft("spend", "marketing_expense", "level"),
        "arr": _soft("arr", "subscription_arr", "delta"),
        "prose": thesis.Rule("prose", "", "", 0.0, "", 1, "", soft=True),
    }
    owner = thesis.Thesis("ACME", "sha", {}, rules)

    def check(_store: object, _ticker: str, end: str, *_: object, **__: object) -> list[Any]:
        ids = {"total": core, "soft_growth": core, "prose": {}}
        return [
            thesis.Verdict(
                name, "met", "holds", end, "Q", None, "percent", "fact",
                quarters=((end, _QUARTER[end[5:]], GROWTH[end], held[end]),) if end in held else (),
            )
            for name in rules
            for held in (ids.get(name, kpi),)
        ]  # fmt: skip

    def get(*_: object) -> thesis.Thesis:
        return owner

    monkeypatch.setattr(thesis, "get", get)
    monkeypatch.setattr(thesis, "check", check)
    body = "Growth held, so the line is met [t:total]. The second signal is quiet [t:soft_growth]."
    table = drivers.section(store, "ACME", ENDS, body)
    labels = [line.split(" | ")[0].strip("| ") for line in table.splitlines()[5:]]
    assert labels == [
        "Revenue",
        "Revenue growth, year over year",
        "Marketing expense as a share of gross bookings, last four quarters",
        "Marketing expense",
        "Change in subscription ARR from the quarter before",
    ]
    growth_row = table.splitlines()[6]
    assert growth_row.endswith("| below 5.0% [t:total]; above 5.0% [t:soft_growth] |")
    assert "marketing_expense" not in table and "gross_bookings" not in table
    assert artifacts.check(store, table, owner, require_case=False)[0] == []


def test_a_cited_line_keeps_its_bar_when_its_rows_name_is_taken(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bar goes on the row of that name when the figures are the same. Other figures get a
    row of their own, and an uncited line with a core row's name still gets none."""
    ends = ENDS[-2:]
    same = {ends[0]: 20.0, ends[1]: 20.0}  # the core row's growth, in facts of the KPI's own
    held: dict[str, tuple[dict[str, float], str]] = {
        "same": (same, "percent"),
        "other": ({ends[0]: 17.5, ends[1]: 18.5}, "percent"),
        "cash_growth": ({ends[0]: 3.0, ends[1]: 4.0}, "percent"),
        "cash_yoy": ({ends[0]: 3.0, ends[1]: 4.0}, "percent"),
        "slower": ({ends[0]: 120.0, ends[1]: -90.0}, "bps"),
        "quiet": ({ends[0]: 71.0, ends[1]: 72.0}, "percent"),
    }
    store.begin()
    ids: dict[str, dict[str, int]] = {}
    for name, (values, unit) in held.items():
        key = f"kpi:ACME:{name}"
        store.ensure_metrics([{"key": key, "issuer_id": 1, "family": "kpi", "label": name}])
        ids[name] = {
            end: store.insert_one(
                "facts",
                {"issuer_id": 1, "metric_key": key, "period_end": end, "value": value,
                 "period_type": _QUARTER[end[5:]], "dims_json": "{}", "unit": unit,
                 "currency": "TWD" if name.startswith("cash") else None,
                 "kind": "reported", "document_id": 1, "status": "admitted"},
            )
            for end, value in values.items()
        }  # fmt: skip
    store.commit()
    rules = {
        "same": _soft("same", "revenue", "yoy_growth"),
        "other": _soft("other", "gross_margin", "level"),
        "quiet": _soft("quiet", "operating_margin", "level"),
        "cash_growth": thesis.Rule(
            "cash_growth", "Cash YoY Growth (USD)", "lt", 5.0, "percent", 1, ""
        ),
        "cash_yoy": thesis.Rule("cash_yoy", "Cash YoY Growth (TWD)", "lt", 2.0, "percent", 1, ""),
        "slower": thesis.Rule(
            "slower", "marketing_expense, gross_bookings", "gt", 50.0, "bps", 1, "",
            expression={"operation": "difference"}, soft=True,
        ),
    }  # fmt: skip
    # A second reading of gross margin beside the core row, which is on file too.
    margin = {"metric_key": "fin:gross_profit", "unit": "USD", "currency": "USD"}
    store.begin()
    store.ensure_metrics([{"key": "fin:gross_profit", "family": "financial", "label": "gp"}])
    for end in ends:
        store.insert_one(
            "facts",
            margin | {"issuer_id": 1, "period_end": end, "period_type": _QUARTER[end[5:]],
                      "value": REVENUE[end] * 0.6, "dims_json": "{}", "kind": "reported",
                      "document_id": 1, "status": "admitted"},
        )  # fmt: skip
    store.commit()
    owner = thesis.Thesis("ACME", "sha", {}, rules)

    def check(_store: object, _ticker: str, end: str, *_: object, **__: object) -> list[Any]:
        return [
            thesis.Verdict(
                name, "met", "holds", end, "Q", None, unit, "fact",
                quarters=((end, _QUARTER[end[5:]], values[end], ids[name][end]),)
                if end in values else (),
            )
            for name, (values, unit) in held.items()
        ]  # fmt: skip

    def get(*_: object) -> thesis.Thesis:
        return owner

    monkeypatch.setattr(thesis, "get", get)
    monkeypatch.setattr(thesis, "check", check)
    body = " ".join(f"This line is met [t:{name}]." for name in rules if name != "quiet")
    table = drivers.section(store, "ACME", ENDS, body)
    bars = {
        cells[0].strip("| "): cells[-1].strip("| ")
        for line in table.splitlines()
        if line.startswith("| ") and (cells := line.strip().removesuffix("|").split(" | "))
    }
    assert bars["Revenue growth, year over year"] == "above 5.0% [t:same]"
    assert bars["Gross margin"] == ""
    assert bars[f"Gross margin, {drivers.AS_READ}"] == "above 5.0% [t:other]"
    # Two rules whose corrected names are one: one row with both lines.
    both = "below 5.0% [t:cash_growth]; below 2.0% [t:cash_yoy]"
    assert bars["Cash YoY Growth (TWD)"] == both
    # A calculation with no words of its own is still named, and basis points say so.
    slower = f"Marketing expense and gross bookings, {drivers.AS_READ}"
    assert bars[slower] == "above 50 bps [t:slower]" and "| -90 bps [f:" in table
    assert "72.0%" not in table and table.count("| Gross margin") == 2
    assert artifacts.check(store, table, owner, require_case=False)[0] == []


def _fiscal_years(store: KernelStore) -> None:
    """Four fiscal years: revenue up a quarter each year, an operating margin of 18% to 21%."""
    store.begin()
    keys = ("fin:operating_income", "fin:stock_based_compensation")
    store.ensure_metrics([{"key": k, "family": "financial", "label": k[4:]} for k in keys])
    base: dict[str, Any] = {"issuer_id": 1, "dims_json": "{}", "kind": "reported"}
    base |= {"document_id": 1, "status": "admitted", "period_type": "FY"}
    for n, end in enumerate(f"{year}-12-31" for year in range(2022, 2026)):
        revenue = 100e6 * 1.25**n
        for metric, share in (("revenue", 1.0), ("operating_income", 0.18 + n / 100)):
            store.insert_one(
                "facts",
                base
                | {"metric_key": f"fin:{metric}", "period_end": end, "value": revenue * share}
                | {"unit": "USD", "currency": "USD"},
            )
    store.commit()


def _model(store: KernelStore, ends: list[str] = ENDS) -> tuple[str, dict[str, list[str]]]:
    """The owner-model part of the section, and its rows by label."""
    table = drivers.section(store, "ACME", ends, as_of=dt.date(2026, 11, 20))
    model = table[table.index(drivers.MODEL_HEADING) :]
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []
    rows = [line.strip("| ").split(" | ") for line in model.splitlines() if line.startswith("| ")]
    return model, {row[0]: row[1:] for row in rows}


def test_the_owner_model_starts_from_fiscal_years_and_says_what_its_multiple_needs(
    store: KernelStore,
) -> None:
    whole = {k.replace("Core", "Total company"): v for k, v in synthetic.FCFF.items()}
    inputs = {k: v for k, v in whole.items() if ":New:" not in k}
    run = dcf.save(store, "ACME", "fcff", inputs, on="2026-11-19", source={"kind": "test"})
    _, rows = _model(store)
    assert len(rows["Assumption"]) == 4  # no fiscal year on file, no column for one
    _fiscal_years(store)
    model, rows = _model(store)
    assert rows["Assumption"][:4] == [
        "FY2023 actual", "FY2024 actual", "FY2025 actual", drivers.ACTUALS,
    ]  # fmt: skip
    growth, margin = (
        rows["Revenue growth"],
        rows["Operating margin (the model's is before stock compensation)"],
    )
    assert [cell.split(" [f:")[0] for cell in growth[:3]] == ["25.0%"] * 3
    assert [cell.split(" [f:")[0] for cell in margin[:3]] == ["19.0%", "20.0%", "21.0%"]
    cite, detail = f"[s:{run['id']}]", json.loads(run["detail_json"])
    assert growth[-2:] == [f"12.0% {cite}", f"4.0% {cite}"]
    needs = (dcf.terminal_checks(detail) or {})["implied_g"]
    assert rows["Implied perpetual growth (what the multiple needs)"][-1] == f"{needs:.1%} {cite}"
    assert rows["Multiple at the end of the forecast (EV/EBITDA)"][-1] == f"14.0x {cite}"
    assert rows["Discount rate (WACC)"][-1] == f"{detail['outputs']['wacc']:.1%} {cite}"
    assert "last updated" not in model  # set after the quarter ended
    # A perpetuity needs no such test: its growth is the assumption itself.
    ended = inputs | {"terminal_method": "Perpetuity"}
    dcf.save(store, "ACME", "fcff", ended, on="2026-11-20", source={"kind": "test"})
    assert not any(label.startswith("Implied") for label in _model(store)[1])


def test_a_model_set_before_the_latest_quarter_says_so(store: KernelStore) -> None:
    dcf.save(store, "ACME", "fcff", synthetic.FCFF, on="2026-08-15", source={"kind": "test"})
    note = "Note: the owner's DCF was last updated on 2026-08-15, before the 2026-09-30 quarter."
    assert note in _model(store)[0]
    assert note not in _model(store, ENDS[:-1])[0]  # the June quarter had ended by then


@pytest.mark.parametrize(
    ("engine", "inputs", "kpis"),
    [
        (
            "platform_fcfe",
            synthetic.PLATFORM,
            {
                "Monthly revenue per active customer, starting level": ("arpac", 13.4, "USD"),
                "Return on equity after the forecast": ("roe", 31.0, "percent"),
            },
        ),
        (
            "meli_sotp",
            synthetic.MELI,
            {"Credit margin after losses": ("nimal", 21.4, "percent")},
        ),
        (  # the second name each figure is stored under, when the first is not on file
            "platform_fcfe",
            synthetic.PLATFORM,
            {
                "Monthly revenue per active customer, starting level": (
                    "monthly_arpac_usd",
                    13.4,
                    "USD",
                ),
                "Return on equity after the forecast": (
                    "roe_annualized_consolidated",
                    31.0,
                    "percent",
                ),
            },
        ),
        (
            "meli_sotp",
            synthetic.MELI,
            {
                "Credit margin after losses": (
                    "nimal_net_interest_margin_after_losses",
                    21.4,
                    "percent",
                )
            },
        ),
        (
            "bank_excess_return",
            synthetic.BANK,
            {
                "Net interest margin": ("net_interest_margin", 6.1, "percent"),
                "Credit losses, share of loans": ("cost_of_risk", 3.9, "percent"),
            },
        ),
        (
            "onon_economic_fcff",
            synthetic.ONON,
            {"EBITDA margin": ("adjusted_ebitda_margin", 18.5, "percent")},
        ),
    ],
)
def test_each_engine_reads_the_operating_kpis_it_assumes(
    store: KernelStore, engine: str, inputs: dict[str, Any], kpis: dict[str, tuple[str, float, str]]
) -> None:
    dcf.save(store, "ACME", engine, inputs, on="2026-11-19", source={"kind": "test"})
    for label in kpis:
        assert _model(store)[1][label][0] == "n/a"
    store.begin()
    for name, value, unit in kpis.values():
        store.ensure_metrics(
            [{"key": f"kpi:ACME:{name}", "issuer_id": 1, "family": "kpi", "label": name}]
        )
        store.insert_one(
            "facts",
            {"issuer_id": 1, "metric_key": f"kpi:ACME:{name}", "period_end": ENDS[-1],
             "period_type": "Q3", "dims_json": "{}", "value": value, "unit": unit,
             "currency": "USD" if unit == "USD" else None, "kind": "reported", "document_id": 1,
             "status": "admitted"},
        )  # fmt: skip
    store.commit()
    rows = _model(store)[1]
    for label, (_, value, unit) in kpis.items():
        shown = f"{drivers.shown(value, unit)} [f:"
        assert rows[label][0].startswith(shown) and rows[label][0].endswith(f"({ENDS[-1]})")
    if engine == "meli_sotp":  # it has no total of its own; the company's actuals still show
        assert rows["Revenue growth, total company"][0].startswith("20.0% [f:")


@pytest.mark.parametrize(
    ("engine", "inputs", "label", "name", "unit", "values", "shown"),
    [
        ("meli_sotp", synthetic.MELI, "Credit book growth",
         "total_credit_portfolio", "actual", (11.0e9, 17.9e9), "62.7%"),
        ("platform_fcfe", synthetic.PLATFORM, "Customer growth",
         "total_customers_millions", "millions", (127.0, 142.6), "12.3%"),
        ("platform_fcfe", synthetic.PLATFORM, "Growth in revenue per active customer",
         "arpac", "USD", (13.8, 17.7), "28.3%"),
        ("platform_fcfe", synthetic.PLATFORM, "Growth in revenue per active customer",
         "monthly_arpac_usd", "actual", (13.8, 17.7), "28.3%"),
    ],
)  # fmt: skip
def test_growth_the_model_assumes_is_read_from_the_level_on_file(
    store: KernelStore, engine: str, inputs: dict[str, Any], label: str, name: str, unit: str,
    values: tuple[float, float], shown: str,
) -> None:  # fmt: skip
    """The names and units are those of the live database (read 2026-12-26)."""
    dcf.save(store, "ACME", engine, inputs, on="2026-11-19", source={"kind": "test"})
    key = f"kpi:ACME:{name}"
    store.begin()
    store.ensure_metrics([{"key": key, "issuer_id": 1, "family": "kpi", "label": name}])
    base: dict[str, Any] = {"issuer_id": 1, "metric_key": key, "period_type": "Q3", "unit": unit}
    base |= {"dims_json": "{}", "kind": "reported", "document_id": 1, "status": "admitted"}
    base |= {"currency": None if unit == "millions" else "USD"}
    store.insert_rows(
        "facts",
        [
            base | {"period_end": end, "value": value}
            for end, value in zip((ENDS[0], ENDS[-1]), values, strict=True)
        ],
    )
    store.commit()
    assert _model(store)[1][label][0].startswith(f"{shown} [f:")


@pytest.mark.parametrize(
    ("label", "first", "second", "unit"),
    [
        ("Monthly revenue per active customer, starting level", "arpac", "monthly_arpac_usd",
         "USD"),
        ("Return on equity after the forecast", "roe", "roe_annualized_consolidated", "percent"),
    ],
)  # fmt: skip
def test_a_name_no_longer_reported_never_hides_the_newer_one(
    store: KernelStore, label: str, first: str, second: str, unit: str
) -> None:
    """Of two names for one measure the one with the latest quarter shows; list order breaks a
    tie."""
    dcf.save(
        store, "ACME", "platform_fcfe", synthetic.PLATFORM, on="2026-11-19", source={"kind": "test"}
    )

    def report(name: str, end: str, period: str, value: float) -> None:
        key = f"kpi:ACME:{name}"
        store.begin()
        store.ensure_metrics([{"key": key, "issuer_id": 1, "family": "kpi", "label": name}])
        store.insert_one(
            "facts",
            {"issuer_id": 1, "metric_key": key, "period_end": end, "period_type": period,
             "dims_json": "{}", "value": value, "unit": unit,
             "currency": "USD" if unit == "USD" else None, "kind": "reported", "document_id": 1,
             "status": "admitted"},
        )  # fmt: skip
        store.commit()

    def latest() -> str:
        return _model(store)[1][label][0]

    report(first, ENDS[-2], "Q2", 11.5)
    assert latest().startswith(f"{drivers.shown(11.5, unit)} [f:")
    report(second, ENDS[-1], "Q3", 13.4)
    assert latest().startswith(f"{drivers.shown(13.4, unit)} [f:")
    assert latest().endswith(f"({ENDS[-1]})")
    report(first, ENDS[-1], "Q3", 12.6)
    assert latest().startswith(f"{drivers.shown(12.6, unit)} [f:")


@pytest.mark.parametrize("other_name", [False, True])
def test_guidance_shows_beside_the_model_without_an_actual(
    store: KernelStore, other_name: bool
) -> None:
    """A company with no gross profit on file has guided its margin: the model's row says so, also
    when the figures come from a KPI of another name."""
    dcf.save(
        store, "ACME", "platform_fcfe", synthetic.PLATFORM, on="2026-11-19", source={"kind": "test"}
    )
    store.begin()
    claim, stated = "claim:calc:gross_margin", "kpi:ACME:gross_margin"
    store.ensure_metrics(
        [
            {"key": claim, "family": "kpi", "label": "guidance: gross margin"},
            {"key": stated, "issuer_id": 1, "family": "kpi", "label": "gross_margin"},
        ]
    )
    base: dict[str, Any] = {"issuer_id": 1, "unit": "percent", "document_id": 1}
    base |= {"status": "admitted"}
    store.insert_one(
        "facts",
        base
        | {"metric_key": claim, "period_end": "2026-12-31", "value": 44.0}
        | {"dims_json": '{"made": "2026-09-30", "span": "quarter"}', "kind": "management_claim"}
        | {"text_value": '{"comparator": "eq", "high": null, "low": 44.0, "span": "quarter"}'}
        | {"extractor": "kernel.commitments", "captured_at": "2026-11-01T00:00:00+00:00"},
    )
    if other_name:
        store.insert_one(
            "facts",
            base
            | {"metric_key": stated, "period_end": ENDS[-1], "period_type": "Q3", "value": 43.0}
            | {"dims_json": "{}", "kind": "reported"},
        )
    store.commit()
    actual, guided = _model(store)[1]["Gross margin"][:2]
    assert guided.startswith("2026-12-31: 44.0% [f:")
    assert actual.startswith("43.0% [f:") if other_name else actual == "n/a"


def _clear_driver(store: KernelStore, run: sqlite3.Row) -> None:
    """Record a cleared run-native grade for ``run`` so ``owner_model`` admits it."""
    from kernel import dcf_judge

    ticker = str(run["ticker"])
    _, dims = dcf_judge.rubric()
    has_hist = isinstance(json.loads(run["detail_json"] or "{}").get("history"), dict)
    reply = json.dumps(
        {
            "scores": {d: 4.5 for d in dims if d != "historicals" or has_hist},
            "questions": {k: "checked" for k in dcf_judge.QUESTIONS},
            "findings": [],
        }
    )
    dcf_judge.grade_run(
        store, ticker, "gemini-4-neon-high", lambda _p: reply, on="2026-11-19", gate=False
    )


def test_ungraded_driver_dcf_is_withheld_from_owner_model_but_renders_working_paths(
    store: KernelStore,
) -> None:
    run = dcf.save(
        store, "ACME", "driver:acv", synthetic.ACV, on="2026-11-19", source={"kind": "test"}
    )
    assert drivers.owner_model(store, "ACME") is None
    working = drivers.owner_model(store, "ACME", include_working=True)
    assert working is not None and working.working is True and working.values == {}
    table = drivers.section(store, "ACME", ENDS, as_of=dt.date(2026, 11, 19))
    assert drivers.WORKING_MODEL_HEADING in table
    assert "Fair value per share" not in table
    assert f"[s:{run['id']}]" in table
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []


def test_a_driver_model_shows_its_rate_multiple_and_implied_growth(store: KernelStore) -> None:
    run = dcf.save(
        store, "ACME", "driver:acv", synthetic.ACV, on="2026-11-19", source={"kind": "test"}
    )
    _clear_driver(store, run)
    table, rows = _model(store)
    out, cite = json.loads(run["detail_json"])["outputs"], f"[s:{run['id']}]"
    assert rows["Assumption"][-1] == f"{drivers.OWNER}: Year-10"
    assert rows["Discount rate (WACC)"][-1] == f"{out['wacc']:.1%} {cite}"
    label = "Multiple at the end of the forecast (EBITDA after stock compensation)"
    assert rows[label][-1] == f"12.0x {cite}"
    needs = rows["Implied perpetual growth (what the multiple needs)"][-1]
    assert needs == f"{out['implied_g']['base']:.1%} {cite}"
    assert rows["Revenue growth"][0].startswith("20.0% [f:")
    # Near-term and Year-10 forecast rows populate for driver:* engines and pass the save gate.
    assert rows["Revenue growth"][-2].endswith(cite)
    assert rows["Gross margin"][-2].endswith(cite) and rows["Gross margin"][-1].endswith(cite)
    assert rows["Operating margin (GAAP)"][-2].endswith(cite)
    assert rows["Capital spending, share of revenue"][-2].endswith(cite)
    assert rows["Free cash flow margin"][-2].endswith(cite)
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []


def test_qoq_delta_thesis_rule_is_labelled_as_qoq_change(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thesis rule whose stored facts are calc:delta:* / :delta@1: never shows as a raw level."""
    metric = "calc:trend_low:4:2:delta@1:kpi:ACME:total_customers_millions"
    store.begin()
    store.ensure_metrics(
        [
            {
                "key": metric,
                "issuer_id": 1,
                "family": "kpi",
                "label": "Total customers (millions)",
            }
        ]
    )
    fids: dict[str, int] = {}
    for end, val in zip(ENDS[1:], (4.0, 4.07, 3.62, 3.34), strict=True):
        fids[end] = store.insert_one(
            "facts",
            {
                "issuer_id": 1,
                "metric_key": metric,
                "period_end": end,
                "period_type": "Q3",
                "dims_json": "{}",
                "value": val,
                "unit": "millions",
                "kind": "derived",
                "status": "admitted",
                "captured_at": "t",
            },
        )
    store.commit()
    rule = thesis.Rule("cust_adds_low", "Total customers (millions)", "lt", 1.0, "millions", 2, "")
    owner = thesis.Thesis("ACME", "sha", {}, {rule.rule_id: rule})

    def get(*_: object) -> thesis.Thesis:
        return owner

    def check(_store: object, _ticker: str, end: str, *_: object, **__: object) -> list[Any]:
        if end not in fids:
            return []
        val = {ENDS[1]: 4.0, ENDS[2]: 4.07, ENDS[3]: 3.62, ENDS[4]: 3.34}[end]
        held = ((end, _QUARTER[end[5:]], val, fids[end]),)
        return [
            thesis.Verdict(
                rule.rule_id, "met", "holds", end, "Q", None, "millions", "fact", quarters=held
            )
        ]

    monkeypatch.setattr(thesis, "get", get)
    monkeypatch.setattr(thesis, "check", check)
    table = drivers.section(store, "ACME", ENDS)
    assert "| Total customers (millions), QoQ change |" in table
    assert "| Total customers (millions) |" not in table


def test_drivers_section_surfaces_active_basis_break_and_passes_gate(store: KernelStore) -> None:
    from kernel import segments

    store.begin()
    store.ensure_metrics(segments.METRIC_ROWS)
    store.insert_one(
        "facts",
        {
            "issuer_id": 1,
            "metric_key": segments.BASIS_BREAK,
            "period_end": "2026-09-30",
            "period_type": None,
            "dims_json": '{"first_period": "2026-09-30", "kind": "accounting_basis", "metric": "fin:revenue"}',
            "value": None,
            "text_value": "UK business model change",
            "kind": "reported",
            "status": "admitted",
            "captured_at": "t",
        },
    )
    store.commit()
    table = drivers.section(store, "ACME", ENDS)
    assert (
        "Active breaks in window (do not smooth across boundary): basis break (2026-09-30" in table
    )
    assert artifacts.check(store, table, thesis.get("ACME"), require_case=False)[0] == []


NON_GAAP_CALL = (
    "Unless otherwise noted, all financial measures and related growth rates we discuss today are "
    "non-GAAP, except for revenues, remaining performance obligations, or RPO, current RPO, and "
    "cash and investments."
)
MARGIN_AND_SHARES = (
    "We expect operating margin of 31.5% and free cash flow margin of 35%, and GAAP diluted "
    "weighted average outstanding shares of 1.04 billion."
)


def _guide(
    store: KernelStore, metric: str, low: float, quote: str, *, opening: str = "Welcome.",
    unit: str = "percent", high: float | None = None, basis: str | None = None,
) -> tuple[str, dict[str, list[str]]]:  # fmt: skip
    """The section once a call that starts with ``opening`` guides ``metric`` and revenue, and the
    owner-model rows."""
    run = dcf.save(
        store, "ACME", "driver:acv", synthetic.ACV, on="2026-11-19", source={"kind": "test"}
    )
    _clear_driver(store, run)
    actuals = {"fin:gross_profit": 30e6, "fin:operating_income": 6e6, "fin:eps_diluted": 0.8}
    store.begin()
    store.ensure_metrics([{"key": k, "family": "financial", "label": k[4:]} for k in actuals])
    store.ensure_metrics(
        [{"key": f"claim:{k}", "family": "kpi", "label": k} for k in (metric, "fin:revenue")]
    )
    base: dict[str, Any] = {"issuer_id": 1, "document_id": 1, "status": "admitted"}
    store.insert_rows(
        "facts",
        [
            base
            | {"metric_key": key, "period_end": end, "period_type": _QUARTER[end[5:]]}
            | {"value": value, "unit": "per_share" if key == "fin:eps_diluted" else "USD"}
            | {"currency": "USD", "dims_json": "{}", "kind": "reported"}
            for end in ENDS[-2:]
            for key, value in actuals.items()
        ],
    )
    sales = "We expect revenue of $52 million."
    call: dict[str, Any] = {"document_id": 1, "kind": "transcript_turn", "locator_json": "{}"}
    store.insert_rows(
        "passages",
        [call | {"id": 20, "text": opening}, call | {"id": 21, "text": f"{sales} {quote}"}],
    )
    for key, value, top, words, held, stated in (
        (metric, low, high, quote, unit, basis),
        ("fin:revenue", 52e6, None, sales, "USD", None),
    ):
        bounds = {"comparator": "range" if top else "eq", "low": value, "high": top, "span": "year"}
        store.insert_one(
            "facts",
            base
            | {"metric_key": f"claim:{key}", "period_end": "2026-12-31", "value": value}
            | {"dims_json": '{"made": "2026-09-30", "span": "year"}', "kind": "management_claim"}
            | {"text_value": json.dumps(bounds), "excerpt": words, "unit": held, "basis": stated}
            | {"passage_id": 21, "extractor": "kernel.commitments"}
            | {"captured_at": "2026-11-01T00:00:00+00:00"},
        )
    store.commit()
    table = drivers.section(store, "ACME", ENDS, as_of=dt.date(2026, 11, 20))
    return table, _model(store)[1]  # which also passes the whole section through the save gate


@pytest.mark.parametrize(
    ("metric", "low", "high", "unit", "quote", "shown"),
    [
        ("fin:eps_diluted", 0.95, 0.99, "USD", "We expect Q4 Non-GAAP EPS of $0.95-0.99.",
         "$0.95-$0.99 (non-GAAP) [p:21]"),
        ("calc:operating_margin", 25.0, None, "percent",
         "We expect adjusted operating margin of 25%.", "25.0% (non-GAAP) [f:"),
        ("calc:operating_margin", 14.0, None, "percent",
         "We expect GAAP operating margin of 14%.", "14.0% [f:"),
        ("calc:operating_margin", 14.0, None, "percent", "We expect operating margin of 14%.",
         "14.0% [f:"),
    ],
)  # fmt: skip
def test_guidance_whose_own_words_are_non_gaap_says_so(
    store: KernelStore, metric: str, low: float, high: float | None, unit: str, quote: str,
    shown: str,
) -> None:  # fmt: skip
    table, _ = _guide(store, metric, low, quote, unit=unit, high=high)
    assert f"FY 2026-12-31: {shown}" in table


@pytest.mark.parametrize("opening", ["Welcome.", NON_GAAP_CALL], ids=["plain", "disclaimer"])
@pytest.mark.parametrize(
    ("metric", "low", "basis"),
    [
        ("calc:operating_margin", 14.0, "gaap"),
        ("calc:operating_margin", 31.0, "non_gaap"),
        ("fin:eps_diluted", -0.5, "gaap"),
        ("fin:eps_diluted", -0.1, "non_gaap"),
    ],
)
def test_a_quote_with_both_bases_tags_only_its_non_gaap_figure(
    store: KernelStore, metric: str, low: float, basis: str, opening: str
) -> None:
    """The basis stored with each claim says which figure is which."""
    quote, unit = (
        ("We expect GAAP operating margin of 14% and non-GAAP of 31%.", "percent")
        if metric == "calc:operating_margin"
        else ("We expect GAAP and non-GAAP net loss per share of $0.50 and $0.10.", "USD")
    )
    table, _ = _guide(store, metric, low, quote, opening=opening, unit=unit, basis=basis)
    said = drivers.shown(low, unit) + (" (non-GAAP)" if basis == "non_gaap" else "")
    assert f"FY 2026-12-31: {said} [f:" in table


@pytest.mark.parametrize(
    ("quote", "low", "alone", "in_call"),
    [
        ("We expect operating margin of 31% (non-GAAP).", 31.0, True, True),
        ("We expect operating margin of 14% (GAAP).", 14.0, False, False),
        # No basis of its own: only the call's opening statement gives it one.
        ("We expect operating margin of 18% as our core business grows.", 18.0, False, True),
        (MARGIN_AND_SHARES, 31.5, False, True),
        # With no stored basis, the only one the quote names is taken as its one figure's.
        ("We expect to be GAAP profitable with operating margin of 31%.", 31.0, False, False),
    ],
)
@pytest.mark.parametrize("opening", ["Welcome.", NON_GAAP_CALL], ids=["plain", "disclaimer"])
def test_a_calls_opening_statement_decides_only_a_figure_without_a_basis(
    store: KernelStore, quote: str, low: float, alone: bool, in_call: bool, opening: str
) -> None:
    table, _ = _guide(store, "calc:operating_margin", low, quote, opening=opening)
    tagged = in_call if opening == NON_GAAP_CALL else alone
    assert f"FY 2026-12-31: {low:.1f}%{' (non-GAAP)' if tagged else ''} [f:" in table


@pytest.mark.parametrize(
    ("opening", "tagged"),
    [
        ("Other than revenue, all gross margins, operating margins and expenses are non-GAAP.",
         True),
        ("Unless otherwise noted, all measures other than revenue are non-GAAP, including "
         "operating margin.", True),
        ("Other than revenue and operating margin, all measures are non-GAAP.", False),
    ],
)  # fmt: skip
def test_an_exception_named_first_leaves_out_only_what_it_names(
    store: KernelStore, opening: str, tagged: bool
) -> None:
    quote = "We expect operating margin of 18%."
    table, _ = _guide(store, "calc:operating_margin", 18.0, quote, opening=opening)
    assert ("FY 2026-12-31: 18.0% (non-GAAP) [f:" in table) is tagged
    assert "FY 2026-12-31: 18.0%" in table


def test_a_calls_opening_statement_tags_a_margin_in_both_tables_but_not_revenue(
    store: KernelStore,
) -> None:
    table, model = _guide(
        store, "calc:operating_margin", 31.5, MARGIN_AND_SHARES, opening=NON_GAAP_CALL
    )
    tagged = "FY 2026-12-31: 31.5% (non-GAAP) [f:"
    margin = next(line for line in table.splitlines() if line.startswith("| Operating margin |"))
    assert tagged in margin
    assert any(cell.startswith(tagged) for cell in model["Operating margin (GAAP)"])
    revenue = next(line for line in table.splitlines() if line.startswith("| Revenue |"))
    assert "FY 2026-12-31: $52.0mn [f:" in revenue


@pytest.mark.parametrize(
    ("quote", "opening"),
    [
        ("We expect GAAP operating margin of 18%.", NON_GAAP_CALL),
        ("We expect operating margin of 18% on a GAAP basis.", NON_GAAP_CALL),
        # The statement leaves this measure out, or is about GAAP or a few measures only.
        ("We expect operating margin of 18%.",
         NON_GAAP_CALL.replace("revenues,", "revenues, operating margin,")),
        ("We expect operating margin of 18%.",
         "Unless otherwise noted, all measures are GAAP, except adjusted EBITDA, which is "
         "non-GAAP."),
        ("We expect operating margin of 18%.",
         "All figures are GAAP unless we say they are non-GAAP."),
        ("We expect operating margin of 18%.",
         "We show EBITDA and free cash flow. All of these measures are non-GAAP."),
    ],
)  # fmt: skip
def test_gaap_guidance_is_never_tagged_non_gaap(
    store: KernelStore, quote: str, opening: str
) -> None:
    table, _ = _guide(store, "calc:operating_margin", 18.0, quote, opening=opening)
    assert "FY 2026-12-31: 18.0% [f:" in table and "(non-GAAP)" not in table


@pytest.mark.parametrize(("before", "tagged"), [(7, True), (8, False)])
def test_a_calls_opening_is_its_first_eight_passages_read_once(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch, before: int, tagged: bool
) -> None:
    read: list[int] = []

    def passages(self: KernelStore, *, document_id: int) -> list[dict[str, str]]:
        read.append(document_id)
        return [*({"text": "Welcome."} for _ in range(before)), {"text": NON_GAAP_CALL}]

    monkeypatch.setattr(KernelStore, "passages", passages)
    claim = commitments.Claim(
        1, "calc:operating_margin", "2026-09-30", "2026-12-31", "eq", 18.0, None, "percent",
        "We expect operating margin of 18%.", None, document_id=7,
    )  # fmt: skip
    seen: dict[int, tuple[bool, str]] = {}
    said = [drivers._is_non_gaap_claim(store, claim, seen) for _ in range(2)]  # pyright: ignore[reportPrivateUsage]
    assert said == [tagged, tagged] and read == [7]


@pytest.mark.parametrize("opening", ["Welcome.", NON_GAAP_CALL], ids=["plain", "disclaimer"])
@pytest.mark.parametrize(("basis", "tag"), [("gaap", ""), ("non_gaap", " (non-GAAP)")])
def test_a_claims_stored_basis_stands_over_the_calls_opening(
    store: KernelStore, basis: str, tag: str, opening: str
) -> None:
    quote = "We expect operating margin of 18%."
    table, _ = _guide(store, "calc:operating_margin", 18.0, quote, opening=opening, basis=basis)
    assert f"FY 2026-12-31: 18.0%{tag} [f:" in table


def test_an_extracted_basis_reaches_the_drivers_table(store: KernelStore) -> None:
    """The passage gives the basis outside the quote, so only the stored one can say it."""
    text = "On a non-GAAP basis, we expect operating margin of 31%."
    store.begin()
    store.ensure_metrics(
        [{"key": "fin:operating_income", "family": "financial", "label": "income"}]
    )
    row: dict[str, Any] = {"issuer_id": 1, "metric_key": "fin:operating_income", "dims_json": "{}"}
    row |= {"unit": "USD", "currency": "USD", "kind": "reported", "status": "admitted"}
    store.insert_rows(
        "facts",
        [
            row | {"period_end": end, "period_type": _QUARTER[end[5:]], "value": 6e6}
            for end in ENDS[-2:]
        ],
    )
    call: dict[str, Any] = {"issuer_id": 1, "kind": "ir_transcript", "period_end": ENDS[-1]}
    store.insert_one("documents", call | {"id": 9})
    said: dict[str, Any] = {"document_id": 9, "kind": "transcript_turn", "locator_json": "{}"}
    store.insert_one("passages", said | {"id": 90, "speaker": "CFO", "text": text})
    store.commit()
    claim = {"passage_id": 90, "quote": "we expect operating margin of 31%",
             "measure": "operating margin", "low": 31.0, "high": None,
             "metric": "calc:operating_margin", "comparator": "eq", "unit": "percent",
             "basis": "non_gaap", "target_period_end": "2026-12-31"}  # fmt: skip

    def writer(_: str) -> str:
        return json.dumps([claim])

    assert commitments.extract(store, "ACME", ENDS[-1], writer, model="fake")["admitted"] == 1
    table = drivers.section(store, "ACME", ENDS)
    assert "2026-12-31: 31.0% (non-GAAP) [f:" in table
    assert (
        artifacts.check(store, table, thesis.get("ACME"), require_case=False, issuer_id=1)[0] == []
    )
