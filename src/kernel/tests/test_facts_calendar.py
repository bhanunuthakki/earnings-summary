"""The 52/53-week calendar: 2026-10-31 and 2026-11-01 name one fiscal quarter end."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import (
    acquire,
    artifacts,
    ask,
    calc,
    call_kpis,
    commitments,
    extract,
    facts,
    guards,
    loop,
    release,
    tables,
    thesis,
)
from kernel.store import KernelStore

# SEC's own quarter ends and the calendar month ends the issuer's tables are filed under.
SEC = {"Q3": "2026-11-01", "Q2": "2026-08-02", "Q1": "2026-05-03", "Q4": "2026-02-01"}
LAST_YEAR = "2025-11-02"
KPI = "kpi:ACME:bookings"


def _fact(metric: str, end: str, quarter: str | None, value: float, **more: Any) -> dict[str, Any]:
    return {
        "issuer_id": 1,
        "metric_key": metric,
        "period_end": end,
        "period_type": quarter,
        "dims_json": "{}",
        "value": value,
        "text_value": None,
        "unit": "USD",
        "currency": "USD",
        "raw_value_text": f"{value:g}",
        "kind": "reported",
        "document_id": 1,
        "extractor": "test",
        "captured_at": "2026-12-01T00:00:00+00:00",
        "status": "admitted",
    } | more


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    """SEC facts at the 52/53-week ends; an issuer KPI at the calendar ends. The fiscal year
    ends on the Sunday nearest January 31."""
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    kernel.insert_one("issuers", {"ticker": "ACME", "fiscal_year_end": "0201"})
    kernel.insert_rows(
        "documents",
        [
            {"kind": "sec_companyfacts_snapshot", "source": "sec_xbrl", "period_end": "2026-07-01",
             "issuer_id": 1, "filed_at": None},
            {"kind": "sec_earnings_filing", "source": "sec_edgar", "period_end": "2026-10-31",
             "issuer_id": 1, "filed_at": "2026-12-01T21:00:00+00:00"},
        ],
    )  # fmt: skip
    kernel.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "fin:operating_income", "family": "financial", "label": "operating income"},
            {"key": "fin:total_stockholders_equity", "family": "financial", "label": "equity"},
            {"key": KPI, "issuer_id": 1, "family": "kpi", "label": "Bookings"},
        ]
    )
    rows = [
        _fact(metric, end, kind, value)
        for kind, end in [*SEC.items(), ("Q3", LAST_YEAR)]
        for metric, value in (("fin:revenue", 100.0), ("fin:operating_income", 20.0))
    ]
    rows += [
        _fact(KPI, "2026-10-31", "Q3", 150.0, document_id=2),
        _fact(KPI, "2026-07-31", "Q2", 120.0, document_id=2),
        _fact(KPI, "2025-10-31", "Q3", 100.0, document_id=2),
    ]
    kernel.insert_rows("facts", rows)
    kernel.commit()
    yield kernel
    kernel.close()


# --- month arithmetic ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("end", "months", "expected"),
    [
        ("2026-11-01", 3, "2026-07-31"),  # two days from the filer's 2026-08-02
        ("2026-11-01", 12, "2025-10-31"),
        ("2026-11-01", -3, "2027-01-31"),
        ("2026-10-31", 3, "2026-07-31"),
        ("2026-09-27", 3, "2026-06-30"),
        ("2027-01-02", 3, "2026-09-30"),  # the year turns with the month
        ("2026-02-01", 9, "2025-04-30"),
        ("2026-03-31", 3, "2025-12-31"),
        ("2026-09-10", 3, "2026-06-30"),
    ],
)
def test_months_back_starts_from_the_month_the_quarter_closes(
    end: str, months: int, expected: str
) -> None:
    assert loop.quarter_before(end, months) == release.months_back(end, months) == expected


def test_effective_month_end_and_sibling_dates() -> None:
    assert facts.effective_month_end("2026-11-01") == dt.date(2026, 10, 31)
    assert facts.effective_month_end("2026-09-27") == dt.date(2026, 9, 30)
    assert facts.same_quarter("2026-10-31", "2026-11-10")
    assert not facts.same_quarter("2026-10-31", "2026-11-11")
    assert not facts.same_quarter("", "2026-10-31")
    assert facts.quarters(["2026-11-01", "2026-08-02", "2026-10-31"]) == [
        ["2026-08-02"],
        ["2026-10-31", "2026-11-01"],
    ]


# --- tables and releases ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("term", "months"),
    [
        ("Fiscal Quarter Ended", 3),
        ("Third Fiscal Quarter Ended", 3),
        ("Quarter Ended", 3),
        ("13 Weeks Ended", 3),
        ("Thirteen Weeks Ended", 3),
        ("26 Weeks Ended", 6),
        ("Thirty-nine Weeks Ended", 9),
        ("52 Weeks Ended", 12),
        ("53 Weeks Ended", 12),
        ("Three Months Ended", 3),
        ("Fiscal Year Ended", 12),
    ],
)
def test_pdf_text_reads_the_spans_html_headers_do(term: str, months: int) -> None:
    dated = f"{term} November 1, 2026 {term} November 2, 2025 Net revenue 1,200 1,000"
    (table,) = tables.text_tables(f"(in millions) {dated}")
    assert [(c.months, c.period_end, c.value) for c in table.cells] == [
        (months, "2026-11-01", 1200.0),
        (months, "2025-11-02", 1000.0),
    ]
    html = tables.period(f"{term} November 1, 2026", 1)
    assert (html.months, html.end) == (months, "2026-11-01")
    (years,) = tables.text_tables(f"(in millions) {term} November 1, 2026 2025 Net revenue 1 2")
    assert [(c.months, c.period_end) for c in years.cells] == [
        (months, "2026-11-01"),
        (months, "2025-11-01"),
    ]


def test_a_span_the_parser_cannot_read_is_not_read_as_a_quarter() -> None:
    text = (
        "Fiscal Quarter Ended November 1, Three Fiscal Quarters Ended November 1, "
        "2026 2025 2026 2025 Net revenue 1 2 3 4"
    )
    assert not any(c.months == 3 for t in tables.text_tables(text) for c in t.cells)


def test_a_labelled_quarter_takes_the_stored_end_when_the_release_dates_none() -> None:
    html = (
        "<html><body><p>(in millions)</p><table><tr><td></td><td>Q3 27</td><td>Q3 26</td></tr>"
        "<tr><td>Net revenue</td><td>1,200</td><td>1,000</td></tr></table></body></html>"
    )

    def ends(stored: tuple[tuple[str, int], ...]) -> list[str]:
        rows = release.facts_from_tables(
            tables.parse(html, fye_month=1), [1], ticker="ZZZ", issuer_id=1, document_id=1,
            captured_at="2026-12-01T00:00:00+00:00", fye_month=1, ends=stored,
        )  # fmt: skip
        return [r["period_end"] for r in rows if r["metric_key"] == "fin:revenue"]

    assert ends(()) == ["2026-10-31", "2025-10-31"]
    assert ends((("2026-11-01", 9), ("2025-11-02", 9))) == ["2026-11-01", "2025-11-02"]
    assert ends((("2026-10-31", 40), ("2026-11-01", 1))) == ["2026-10-31", "2025-10-31"]


def test_year_to_date_spans_pair_within_the_fiscal_week(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "ytd.db")
    store.begin()
    store.ensure_issuer("ACME")
    ocf = "fin:net_cash_from_operating"
    store.ensure_metrics([{"key": ocf, "family": "financial", "label": "ocf"}])
    spans = [("2026-08-02", "6M", 50.0), ("2026-11-01", "9M", 80.0), ("2027-01-31", "FY", 120.0)]
    store.insert_rows(
        "facts",
        [
            _fact(ocf, end, kind, value, extractor=release.EXTRACTOR, document_id=None)
            for end, kind, value in spans
        ],
    )
    assert release.derive_quarters(store, 1, 1) == 2
    assert release.derive_quarters(store, 1, 1) == 0
    store.commit()
    found = {(f.period_end, f.period_type): f.value for f in facts.get(store, "ACME", [ocf]).facts}
    assert found[("2026-11-01", "Q3")] == 30.0 and found[("2027-01-31", "Q4")] == 40.0
    store.close()


def test_a_quarter_the_release_states_is_not_derived_at_a_sibling_date(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "stated.db")
    store.begin()
    store.ensure_issuer("ACME")
    ocf = "fin:net_cash_from_operating"
    store.ensure_metrics([{"key": ocf, "family": "financial", "label": "ocf"}])
    store.insert_rows(
        "facts",
        [
            _fact(ocf, end, kind, value, extractor=release.EXTRACTOR, document_id=None)
            for end, kind, value in (
                ("2026-08-02", "6M", 50.0),
                ("2026-11-01", "9M", 80.0),
                ("2026-10-31", "Q3", 31.0),
            )
        ],
    )
    assert release.derive_quarters(store, 1, 1) == 0
    store.commit()
    store.close()


# --- reading: the KPI at 10-31 and SEC's facts at 11-01 --------------------------------------


@pytest.mark.parametrize("asked", ["2026-10-31", "2026-11-01"])
def test_facts_resolve_at_the_issuers_own_quarter_end(store: KernelStore, asked: str) -> None:
    found = facts.get(store, "ACME", ["fin:revenue", KPI], periods=[asked])
    assert {f.metric_key: (f.period_end, f.value) for f in found.facts} == {
        "fin:revenue": ("2026-11-01", 100.0),
        KPI: ("2026-11-01", 150.0),
    }
    assert found.missing == []
    gap = facts.get(store, "ACME", [KPI], periods=["2026-04-30"]).missing
    assert [(m.period_end, m.reason) for m in gap] == [("2026-04-30", "no_admitted_fact")]
    assert store.release_facts(1, ["test"])[-3]["period_end"] == "2026-10-31"  # the row is as filed


def test_two_sources_of_one_quarter_compete_and_an_owner_pick_covers_both(
    store: KernelStore,
) -> None:
    store.begin()
    late = store.insert_one("facts", _fact("fin:revenue", "2026-10-31", "Q3", 103.0, document_id=2))
    store.commit()
    (fact,) = facts.get(store, "ACME", ["fin:revenue"], periods=["2026-11-01"]).facts
    assert (fact.fact_id, fact.period_end, fact.agreement) == (late, "2026-11-01", "conflict")
    other = fact.alternates[0].fact_id
    facts.override(store, late, "pick", "the release")
    done = facts.override(store, other, "pick", "SEC's own")
    assert len(done["retired"]) == 1  # one pick per quarter, whichever date it carries
    (fact,) = facts.get(store, "ACME", ["fin:revenue"], periods=["2026-10-31"]).facts
    assert fact.fact_id == other


def test_two_dates_in_one_document_stay_two_periods(store: KernelStore) -> None:
    """An accounting change restates equity on the day after year end: not the year-end figure."""
    equity = "fin:total_stockholders_equity"
    store.begin()
    store.insert_rows(
        "facts",
        [
            _fact(equity, "2026-11-01", "Q3", 500.0),
            _fact(equity, "2026-11-02", "Q3", 450.0),
            _fact(equity, "2026-08-02", "Q2", 480.0),
            _fact(equity, "2026-08-03", "Q2", 480.0),  # the same figure: nothing to keep apart
        ],
    )
    store.commit()
    found = facts.get(store, "ACME", [equity]).facts
    assert [(f.period_end, f.value, f.agreement) for f in found] == [
        ("2026-08-02", 480.0, "agree"),
        ("2026-11-01", 500.0, "single"),
        ("2026-11-02", 450.0, "single"),
    ]
    (own,) = facts.get(store, "ACME", [equity], periods=["2026-10-31"]).facts
    assert own.value == 500.0


def test_quarters_more_than_a_fiscal_week_apart_never_merge(store: KernelStore) -> None:
    store.begin()
    store.insert_one("facts", _fact(KPI, "2026-11-12", "Q3", 1.0, document_id=2))
    store.commit()
    ends = [f.period_end for f in facts.get(store, "ACME", [KPI]).facts]
    assert ends == ["2025-11-02", "2026-08-02", "2026-11-01", "2026-11-12"]


def test_the_quarter_ends_follow_every_write_and_a_rollback(
    store: KernelStore, tmp_path: Path
) -> None:
    assert facts.fact_end(store, 1, "2026-10-31") == "2026-11-01"
    rows = [_fact("fin:revenue", "2026-10-31", "Q3", 100.0) for _ in range(5)]
    store.begin()
    store.insert_rows("facts", rows)
    assert facts.fact_end(store, 1, "2026-11-01") == "2026-10-31"
    store.rollback()
    assert facts.fact_end(store, 1, "2026-10-31") == "2026-11-01"
    other = KernelStore.open(tmp_path / "k.db")
    other.begin()
    other.insert_rows("facts", rows)
    other.commit()
    other.close()
    assert facts.fact_end(store, 1, "2026-11-01") == "2026-10-31"  # another connection's write


@pytest.mark.parametrize("asked", ["2026-10-31", "2026-11-01"])
def test_calc_joins_the_kpi_and_sec_facts(store: KernelStore, asked: str) -> None:
    got = calc.derive(store, "ACME", f"ratio@1:{KPI}/fin:revenue", asked, "Q3")
    assert not isinstance(got, calc.Failure)
    fact_id, derived = got
    assert (derived.value, derived.period_end) == (150.0, "2026-11-01")
    again = calc.derive(store, "ACME", f"ratio@1:{KPI}/fin:revenue", "2026-11-01", "Q3")
    assert not isinstance(again, calc.Failure) and again[0] == fact_id
    growth = calc.derive(store, "ACME", f"yoy@1:{KPI}", asked, "Q3")
    assert not isinstance(growth, calc.Failure) and growth[1].value == pytest.approx(50.0)


def _rule(rule_id: str = "r", threshold: float = 130.0, periods: int = 1) -> thesis.Rule:
    return thesis.Rule(rule_id, "Bookings", "lt", threshold, "actual", periods, "")


@pytest.mark.parametrize("asked", ["2026-10-31", "2026-11-01"])
def test_a_rule_is_judged_and_its_verdict_found_by_either_date(
    store: KernelStore, asked: str
) -> None:
    verdict = thesis.judge(store, "ACME", _rule(periods=2), asked, {"fact": KPI})
    assert (verdict.status, verdict.period_end) == ("watch", "2026-11-01")
    assert [q[0] for q in verdict.quarters] == ["2026-11-01", "2026-08-02"]
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule(periods=2)})
    checked = thesis.check(store, "ACME", asked, owner)
    assert {v.period_end for v in checked} == {"2026-11-01"}
    for end in ("2026-10-31", "2026-11-01"):
        verdicts, _ = artifacts.stored_verdicts(store, 1, end, owner)
        assert verdicts == {"r": "watch", thesis.CASE: "pressured"}
    assert artifacts.stored_verdicts(store, 1, "2026-08-02", owner)[0] == {}
    assert guards.quarter_ends(store, "ACME", 1) == ["2026-11-01"]


def test_a_verdict_stored_at_a_sibling_date_is_still_found(store: KernelStore) -> None:
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule()})
    held = thesis.Verdict("r", "met", "holds", "2026-10-31", "Q3", 150.0, "actual", KPI)
    thesis.record(store, 1, [held], "sha")
    for end in ("2026-10-31", "2026-11-01"):
        assert artifacts.stored_verdicts(store, 1, end, owner)[0] == {"r": "met"}


def test_ask_reads_the_verdicts_of_a_calendar_dated_readout(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = thesis.Thesis("ACME", "sha", {}, {"r": _rule(threshold=200.0)})

    def get(ticker: str) -> thesis.Thesis:
        return owner

    monkeypatch.setattr(thesis, "get", get)
    answer = ask.ask(
        store, "ACME", "Is the bookings rule broken?",
        lambda _: "The bookings rule [t:r] is broken.", period_end="2026-10-31",
    )  # fmt: skip
    assert answer.status == "answered", answer.failures


@pytest.mark.parametrize("target", ["2026-10-31", "2026-11-01"])
@pytest.mark.parametrize("metric", ["fin:revenue", KPI, "calc:operating_margin"])
def test_a_claim_is_judged_on_either_date(store: KernelStore, target: str, metric: str) -> None:
    low = {"fin:revenue": 90.0, KPI: 140.0, "calc:operating_margin": 19.0}[metric]
    unit = "percent" if metric.startswith("calc:") else "USD"
    store.begin()
    store.ensure_metrics([{"key": f"claim:{metric}", "family": "kpi", "label": "guidance"}])
    bounds = json.dumps({"comparator": "ge", "low": low, "high": None, "span": "quarter"})
    store.insert_one(
        "facts",
        _fact(
            f"claim:{metric}", target, None, low, kind="management_claim", text_value=bounds,
            unit=unit, currency=None, dims_json=json.dumps({"made": "2026-07-31"}),
        ),
    )  # fmt: skip
    store.commit()
    for period_end in ("2026-10-31", "2026-11-01"):
        (outcome,) = commitments.judge(store, "ACME", period_end)
        assert outcome.status in {"met", "beat"}, outcome.reason
        assert outcome.reported == {"fin:revenue": 100.0, KPI: 150.0}.get(metric, 20.0)


# --- documents and due quarters --------------------------------------------------------------


def _document(store: KernelStore, kind: str, end: str) -> int:
    store.begin()
    document_id = store.insert_one("documents", {"issuer_id": 1, "kind": kind, "period_end": end})
    store.commit()
    return document_id


def test_one_fiscal_quarter_is_due_once_with_all_its_documents(store: KernelStore) -> None:
    call = _document(store, "earnings_call_transcript", "2026-11-01")
    report = _document(store, "sec_quarterly_report", "2026-11-01")
    trade = _document(store, "sec_insider_filing", "2026-11-03")  # dated by its event
    _document(store, "ir_press_release", "2026-07-31")
    assert loop.due_periods(store, "ACME", "2026-07-01") == ["2026-07-31", "2026-11-01"]
    for end in ("2026-10-31", "2026-11-01"):
        assert [d["id"] for d in store.period_documents(1, end)] == [2, call, report]
    assert [d["id"] for d in store.period_documents(1, "2026-11-03")] == [2, call, report, trade]


def test_a_written_quarter_keeps_the_date_of_its_readout(store: KernelStore) -> None:
    _document(store, "earnings_call_transcript", "2026-11-01")
    store.begin()
    store.insert_one(
        "artifacts",
        {"issuer_id": 1, "kind": loop.KIND, "period_end": "2026-10-31", "body_md": "x",
         "citations_json": "[]", "input_sha256": "x", "verification": "x", "created_at": "2026-12-02"},
    )  # fmt: skip
    store.commit()
    assert loop.due_periods(store, "ACME", "2026-07-01") == ["2026-10-31"]
    (row,) = [r for r in _coverage(store) if r["period_end"]]
    assert row["status"] == "readout"
    assert row["sources"] == ["earnings_call_transcript", "sec_earnings_filing"]


def _coverage(store: KernelStore) -> list[dict[str, Any]]:
    store.begin()
    store.set_portfolio(["ACME"])
    store.commit()
    return loop.coverage(store, since="2026-07-01")


def test_a_past_quarter_is_priced_from_its_calendar_dated_filing(store: KernelStore) -> None:
    store.begin()
    store.insert_one(
        "documents",
        {"issuer_id": 1, "kind": "sec_earnings_filing", "period_end": "2027-01-31",
         "fetched_at": "2027-03-01"},
    )  # fmt: skip
    store.commit()
    day = loop.priced_on(store, 1, "2026-11-01", dt.date(2027, 3, 10))
    assert day == dt.date(2026, 12, 2)  # the day after the release filed under 10-31


def test_a_call_kpi_is_stored_at_the_issuers_quarter_end(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = {"metric": "kpi:ACME:nrr", "label": "NRR", "unit": "percent", "terms": ["retention"],
            "ask": "NRR"}  # fmt: skip
    path = tmp_path / "call_kpis.json"
    path.write_text(json.dumps({"ACME": [spec]}))
    monkeypatch.setattr(call_kpis, "SPECS", path)
    call = _document(store, "ir_transcript", "2026-10-31")
    said = "Net retention was 121% this quarter."
    store.begin()
    passage = store.insert_one(
        "passages",
        {"document_id": call, "kind": "transcript_turn", "speaker": "CFO", "locator_json": "{}",
         "text": said},
    )  # fmt: skip
    store.commit()
    answer = [{"metric": spec["metric"], "passage_id": passage, "quote": said,
               "value_text": "121%", "value": 121, "kind": "reported"}]  # fmt: skip
    (document,) = store.documents_by_id([call])
    done = call_kpis.extract(store, "ACME", document, lambda _: json.dumps(answer), model=None)
    assert done["admitted"] == 1
    (row,) = store.release_facts(1, [call_kpis.EXTRACTOR])
    assert (row["period_end"], row["period_type"]) == ("2026-11-01", "Q3")


def test_fye_switch_keeps_old_quarters_and_relabels_new_ones_without_duplicates(
    tmp_path: Path,
) -> None:
    """VFC: switched from December to March FYE; pre-switch keeps Dec Q labels, post-switch uses Mar."""
    payload = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2016-01-01",
                                "end": "2016-12-31",
                                "val": 11e9,
                                "form": "10-K",
                                "fp": "FY",
                                "filed": "2017-02-28",
                                "accn": "0001-17-000001",
                            },
                            {
                                "start": "2017-01-01",
                                "end": "2017-12-30",
                                "val": 12e9,
                                "form": "10-K",
                                "fp": "FY",
                                "filed": "2018-02-28",
                                "accn": "0001-18-000001",
                            },
                            {
                                "start": "2017-04-02",
                                "end": "2017-07-01",
                                "val": 2.5e9,
                                "form": "10-Q",
                                "fp": "Q2",
                                "filed": "2017-08-01",
                                "accn": "0001-17-000002",
                            },
                            {
                                "start": "2018-04-01",
                                "end": "2019-03-30",
                                "val": 13e9,
                                "form": "10-K",
                                "fp": "FY",
                                "filed": "2019-05-20",
                                "accn": "0001-19-000001",
                            },
                            {
                                "start": "2026-03-29",
                                "end": "2026-06-27",
                                "val": 1.8e9,
                                "form": "10-Q",
                                "fp": "Q1",
                                "filed": "2026-08-01",
                                "accn": "0001-26-000002",
                            },
                        ]
                    }
                }
            }
        }
    }
    rows = extract.companyfacts_rows(
        payload,
        issuer_id=1,
        document_id=10,
        captured_at="2026-08-02T00:00:00Z",
        stated_fye_month=3,
    )
    by_end = {r["period_end"]: r["period_type"] for r in rows if r["status"] == "admitted"}
    assert by_end["2017-07-01"] == "Q2"  # old December calendar preserved
    assert by_end["2026-06-27"] == "Q1"  # new March calendar (was mislabelled Q2)

    # Preview-first repair supersedes an older mislabelled Q2 row with Q1 and leaves no duplicates.
    db = KernelStore.create(tmp_path / "repair.db")
    db.begin()
    iid = db.ensure_issuer("VFC")
    db.set_fiscal_year_end(iid, "0331")
    raw = json.dumps(payload).encode()
    sha = hashlib.sha256(raw).hexdigest()
    blob_path = db.blob(sha)
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(raw)
    doc_id = db.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "sec_companyfacts_snapshot",
            "period_end": "2026-06-27",
            "fetched_at": "2026-08-02T00:00:00Z",
            "sha256": sha,
            "bytes_status": "copied",
        },
    )
    db.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    bad_id = db.insert_one(
        "facts",
        {
            "issuer_id": iid,
            "metric_key": "fin:revenue",
            "period_end": "2026-06-27",
            "period_type": "Q2",  # stale mislabelled row
            "dims_json": "{}",
            "value": 1.8e9,
            "unit": "USD",
            "currency": "USD",
            "kind": "reported",
            "document_id": doc_id,
            "extractor": extract.COMPANYFACTS_EXTRACTOR,
            "status": "admitted",
            "captured_at": "2026-08-02T00:00:00Z",
        },
    )
    db.commit()

    preview = extract.repair_facts(db, "VFC", apply=False)
    assert preview["applied"] is False
    assert preview["counts"] == {"relabel": 1}
    assert preview["changes"][0]["old_fact_id"] == bad_id
    assert preview["changes"][0]["new_period_type"] == "Q1"
    # Preview writes nothing.
    still = db.conn.execute(
        "SELECT status, period_type FROM facts WHERE id = ?", (bad_id,)
    ).fetchone()
    assert (still["status"], still["period_type"]) == ("admitted", "Q2")

    applied = extract.repair_facts(db, "VFC", apply=True)
    assert applied["applied"] is True and applied["counts"] == {"relabel": 1}
    old_row = db.conn.execute(
        "SELECT status, reason_code FROM facts WHERE id = ?", (bad_id,)
    ).fetchone()
    assert (old_row["status"], old_row["reason_code"]) == ("superseded", "reextracted_repair")
    active = db.conn.execute(
        "SELECT period_type, supersedes_id FROM facts WHERE issuer_id = ? AND period_end = '2026-06-27' AND status = 'admitted'",
        (iid,),
    ).fetchall()
    assert [(r["period_type"], r["supersedes_id"]) for r in active] == [("Q1", bad_id)]
    db.close()


def test_repair_facts_does_not_collide_across_span_or_currency(tmp_path: Path) -> None:
    """Q2 vs 6M YTD and USD vs TWD rows on the same period_end never collide in repair_facts."""
    db = KernelStore.create(tmp_path / "repair_slots.db")
    db.begin()
    iid = db.ensure_issuer("TSM")
    db.set_fiscal_year_end(iid, "1231")
    payload = {
        "facts": {
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "TWD": [
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 2_894_307_700_000,
                                "form": "20-F",
                                "fy": 2024,
                                "fp": "FY",
                                "filed": "2025-04-17",
                                "accn": "0001-25-000001",
                            }
                        ],
                        "USD": [
                            {
                                "start": "2025-01-01",
                                "end": "2025-06-30",
                                "val": 30_000_000_000,
                                "form": "6-K",
                                "fy": 2025,
                                "fp": "Q2",
                                "filed": "2025-07-17",
                                "accn": "0001-25-000002",
                            },
                            {
                                "start": "2025-04-01",
                                "end": "2025-06-30",
                                "val": 16_000_000_000,
                                "form": "6-K",
                                "fy": 2025,
                                "fp": "Q2",
                                "filed": "2025-07-17",
                                "accn": "0001-25-000002",
                            },
                        ],
                    }
                }
            }
        }
    }
    raw = json.dumps(payload).encode()
    sha = hashlib.sha256(raw).hexdigest()
    blob_path = db.blob(sha)
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    blob_path.write_bytes(raw)
    doc_id = db.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "sec_companyfacts_snapshot",
            "period_end": "2025-06-30",
            "fetched_at": "2025-08-01T00:00:00Z",
            "sha256": sha,
            "bytes_status": "copied",
        },
    )
    db.ensure_metrics([{"key": "fin:revenue", "family": "financial", "label": "revenue"}])
    db.insert_rows(
        "facts",
        [
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": "2024-12-31",
                "period_type": "FY",
                "dims_json": "{}",
                "value": 88_268_000_000.0,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "document_id": doc_id,
                "extractor": extract.COMPANYFACTS_EXTRACTOR,
                "status": "admitted",
                "captured_at": "2025-08-01T00:00:00Z",
            },
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": "2025-06-30",
                "period_type": "6M",
                "dims_json": "{}",
                "value": 30_000_000_000.0,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "document_id": doc_id,
                "extractor": extract.COMPANYFACTS_EXTRACTOR,
                "status": "admitted",
                "captured_at": "2025-08-01T00:00:00Z",
            },
        ],
    )
    db.commit()
    preview = extract.repair_facts(db, "TSM", apply=False)
    assert preview["counts"] == {}
    assert preview["changes"] == []
    db.close()


def test_repair_facts_applies_mixed_extractor_replacements_atomically(tmp_path: Path) -> None:
    """Mixed companyfacts and release_table replacements with different dict keys apply cleanly."""
    db = KernelStore.create(tmp_path / "repair_mixed.db")
    db.begin()
    iid = db.ensure_issuer("ACME")
    db.set_fiscal_year_end(iid, "1231")

    # 1. Companyfacts snapshot (replaces stale FY revenue)
    cf_payload = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 2_600_000_000,
                                "form": "10-K",
                                "fy": 2024,
                                "fp": "FY",
                                "filed": "2025-02-20",
                                "accn": "0001-25-000010",
                            }
                        ]
                    }
                }
            }
        }
    }
    cf_bytes = json.dumps(cf_payload).encode()
    cf_sha = hashlib.sha256(cf_bytes).hexdigest()
    db.blob(cf_sha).parent.mkdir(parents=True, exist_ok=True)
    db.blob(cf_sha).write_bytes(cf_bytes)
    cf_doc = db.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "sec_companyfacts_snapshot",
            "period_end": "2024-12-31",
            "fetched_at": "2025-03-01T00:00:00Z",
            "sha256": cf_sha,
            "bytes_status": "copied",
        },
    )

    # 2. Release HTML table (replaces stale Q1 2025 net income; emits different row dict keys)
    rel_html = (
        b"<html><body><h3>Consolidated Statements of Operations</h3><p>(in millions)</p><table>"
        b"<tr><th></th><th colspan='2'>Three Months Ended March 31,</th></tr>"
        b"<tr><th></th><th>2025</th><th>2024</th></tr>"
        b"<tr><td>Net income</td><td>$ 71</td><td>$ 50</td></tr>"
        b"</table></body></html>"
    )
    rel_sha = hashlib.sha256(rel_html).hexdigest()
    db.blob(rel_sha).write_bytes(rel_html)
    rel_doc = db.insert_one(
        "documents",
        {
            "issuer_id": iid,
            "kind": "ir_press_release",
            "period_end": "2025-03-31",
            "filed_at": "2025-04-29T12:00:00Z",
            "fetched_at": "2025-04-29T12:00:00Z",
            "sha256": rel_sha,
            "bytes_status": "copied",
        },
    )
    db.ensure_metrics(
        [
            {"key": "fin:revenue", "family": "financial", "label": "revenue"},
            {"key": "fin:net_income", "family": "financial", "label": "net income"},
        ]
    )
    db.insert_rows(
        "facts",
        [
            {
                "issuer_id": iid,
                "metric_key": "fin:revenue",
                "period_end": "2024-12-31",
                "period_type": "FY",
                "dims_json": "{}",
                "value": 100_000_000.0,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "document_id": cf_doc,
                "extractor": extract.COMPANYFACTS_EXTRACTOR,
                "status": "admitted",
                "captured_at": "2025-03-01T00:00:00Z",
            },
            {
                "issuer_id": iid,
                "metric_key": "fin:net_income",
                "period_end": "2025-03-31",
                "period_type": "Q1",
                "dims_json": "{}",
                "value": 71_000.0,
                "unit": "USD",
                "currency": "USD",
                "kind": "reported",
                "document_id": rel_doc,
                "extractor": "kernel.extract.release_table",
                "status": "admitted",
                "captured_at": "2025-04-29T12:00:00Z",
            },
        ],
    )
    db.commit()

    applied = extract.repair_facts(db, "ACME", apply=True)
    assert applied["applied"] is True
    assert applied["counts"] == {"replace": 2, "add": 1}  # the release also shows a year earlier
    # Idempotent after apply
    assert extract.repair_facts(db, "ACME", apply=False)["counts"] == {}
    db.close()


def test_repair_holds_unsupported_withdrawals_from_a_segment_table(tmp_path: Path) -> None:
    """A segment's own table repeats "Income (loss) from operations" for that segment alone."""
    header = (
        "<tr><td></td><td>Three Months Ended September 30, 2026</td>"
        "<td>Three Months Ended September 30, 2025</td></tr>"
    )
    page = (
        "<html><body><p>Space Segment Operating and Financial Data</p><p>$, in millions</p>"
        f"<table>{header}<tr><td>Income (loss) from operations</td><td>$(7)</td><td>$259</td></tr>"
        "</table><p>Consolidated Statements of Operations</p><p>(in millions)</p>"
        f"<table>{header}<tr><td>Net income (loss)</td><td>$4,404</td><td>$(1,054)</td></tr>"
        "</table></body></html>"
    )
    db = KernelStore.create(tmp_path / "segment.db")
    iid = db.ensure_issuer("ACME")
    db.set_fiscal_year_end(iid, "1231")
    held = acquire.store_bytes(
        db,
        ticker="ACME",
        source="sec_edgar",
        kind="sec_earnings_filing",
        url="https://example.com/x.htm",
        content=page.encode(),
        period_end="2026-09-30",
        filed_at="2026-10-20T20:00:00+00:00",
        accession="0001-26-1",
    )
    assert held.document_id is not None
    extract.document(db, held.document_id)

    def current() -> set[tuple[str, float]]:
        rows = db.release_facts(iid, (release.EXTRACTOR,))
        return {(r["metric_key"], r["value"]) for r in rows if r["status"] == "admitted"}

    net = {("fin:net_income", 4.404e9), ("fin:net_income", -1.054e9)}
    wrong = {("fin:operating_income", -7e6), ("fin:operating_income", 2.59e8)}
    assert current() == net
    db.ensure_metrics([{"key": "fin:operating_income", "family": "financial", "label": "income"}])
    db.insert_rows("facts", [
        {
            "issuer_id": iid, "document_id": held.document_id, "metric_key": "fin:operating_income",
            "period_end": end, "period_type": "Q3", "value": value, "unit": "USD",
            "currency": "USD", "kind": "reported", "status": "admitted", "extractor": release.EXTRACTOR,
        }
        for end, value in (("2026-09-30", -7e6), ("2025-09-30", 2.59e8))
    ])  # fmt: skip
    db.commit()
    assert current() == net | wrong
    preview = extract.repair_facts(db, "ACME")
    assert preview["counts"] == {}
    assert [row["action"] for row in preview["held"]] == ["withdraw", "withdraw"]
    assert current() == net | wrong  # a preview writes nothing
    assert extract.repair_facts(db, "ACME", apply=True)["held"] == preview["held"]
    assert current() == net | wrong


def test_a_release_outranks_a_call_transcribed_later(tmp_path: Path) -> None:
    """The same figure from both: the written one is used and the call's stays as an alternate."""
    store = KernelStore.create(tmp_path / "k.db")
    store.begin()
    issuer_id = store.ensure_issuer("ACME")
    store.ensure_metrics(
        [{"key": "kpi:ACME:users", "family": "kpi", "label": "users", "origin": "t"}]
    )
    for n, (kind, filed, value) in enumerate(
        [("ir_press_release", "2026-11-01", 21.0), ("earnings_call_transcript", "2026-11-09", 20.0)]
    ):
        document_id = store.insert_one("documents", {
            "issuer_id": issuer_id, "kind": kind, "source": "ir_doc", "sha256": str(n) * 64,
            "period_end": "2026-09-30", "filed_at": filed,
        })  # fmt: skip
        store.insert_rows("facts", [{
            "issuer_id": issuer_id, "metric_key": "kpi:ACME:users", "period_end": "2026-09-30",
            "period_type": "Q3", "value": value, "kind": "reported", "status": "admitted",
            "document_id": document_id,
        }])  # fmt: skip
    store.commit()
    (found,) = facts.get(store, "ACME", ["kpi:ACME:users"]).facts
    assert (found.value, found.agreement) == (21.0, "conflict")
    assert [a.value for a in found.alternates] == [20.0]
