"""The code-written drivers table: cited cells, ``n/a`` for a missing quarter, a threshold only
for a rule the body cites, no row the gate would refuse, and its place in the saved body and
the reader page. Synthetic issuer; no network, no LLM."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import artifacts, dcf, drivers, loop, reader, thesis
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
    # "Rule of 40 score": its 40 is in no cited fact, so the gate would refuse the row
    assert "Rule of 40" not in table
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
