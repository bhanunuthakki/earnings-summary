"""The debt a DCF starts from: commercial paper, the tags that already hold it, the current part
of long-term debt, and operating leases counted once. Synthetic data."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import dcf, extract, reader
from kernel.store import KernelStore
from kernel.tests.dcf_synthetic import ONON, driver_inputs
from kernel.tests.test_k7 import seedable, series_row

LONG, SHORT = "fin:long_term_debt", "fin:short_term_debt"
CURRENT_LONG = "fin:long_term_debt_current_excluding_leases"
PAPER, TOTAL = "fin:commercial_paper", "fin:total_debt"
LEASES, OPERATING = "fin:finance_lease_liability", "fin:operating_lease_liability"
CASH = "fin:cash_and_equivalents"
GOLDEN = Path(dcf.__file__).parent / "evals" / "golden" / "dcf"
Q3, ON = "2026-09-30", "2026-11-20"
ALL_IN, NONCURRENT = "us-gaap:LongTermDebt", "us-gaap:LongTermDebtNoncurrent"
ALONE = "us-gaap:ShortTermBorrowings"
IFRS_TOTAL = "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"
IFRS_CURRENT_PART = "ifrs-full:CurrentPortionOfLongtermBorrowings"

Figures = dict[str, tuple[float, str | None]]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    seedable(kernel, "ACME", 1, 2_400e6)
    yield kernel
    kernel.close()


def _sheet(store: KernelStore, figures: Figures, document: int = 1) -> None:
    """Balance-sheet facts at ``Q3``: millions and the filing's tag."""
    store.begin()
    store.ensure_metrics([{"key": k, "family": "financial", "label": k[4:]} for k in figures])
    rows: list[dict[str, Any]] = [
        {
            "issuer_id": 1,
            "metric_key": key,
            "period_end": Q3,
            "period_type": "Q3",
            "dims_json": "{}",
            "value": value * 1e6,
            "unit": "USD",
            "raw_label": tag,
            "kind": "reported",
            "document_id": document,
            "status": "admitted",
        }
        for key, (value, tag) in figures.items()
    ]
    store.insert_rows("facts", rows)
    store.commit()


def _note(store: KernelStore, text: str) -> int:
    store.begin()
    document = store.insert_one(
        "documents",
        {"issuer_id": 1, "kind": "sec_quarterly_report", "source": "sec_edgar", "period_end": Q3},
    )
    row = {"document_id": document, "kind": "filing_section", "locator_json": "{}", "text": text}
    passage = int(store.insert_one("passages", row))
    store.index_passages(document)
    store.commit()
    return passage


def _debt(store: KernelStore) -> float:
    return float(dcf.seed(store, "ACME", on=ON)[0]["total_debt_m"])


def _source(done: dict[str, Any] | sqlite3.Row) -> dict[str, Any]:
    return done["source"] if isinstance(done, dict) else json.loads(done["detail_json"])["source"]


# --- the bridge ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "short",
    [
        # As filed: the short-term tag is the paper after its discount, the paper tag is its face.
        {SHORT: (2_086, ALONE), PAPER: (2_100, "us-gaap:CommercialPaper")},
        {PAPER: (2_086, "us-gaap:CommercialPaper")},
    ],
)
def test_senior_notes_and_commercial_paper_make_the_debt_without_operating_leases(
    store: KernelStore, short: Figures
) -> None:
    notes: Figures = {
        CASH: (4_000, None),
        LONG: (5_438, ALL_IN),
        OPERATING: (891, "us-gaap:OperatingLeaseLiability"),
    }
    _sheet(store, notes | short)
    assert _debt(store) == 7_524


@pytest.mark.parametrize(
    ("figures", "debt"),
    [
        # A short-term line that holds the paper: never added again.
        (
            {LONG: (3_000, NONCURRENT), SHORT: (700, "us-gaap:DebtCurrent"), PAPER: (400, None)},
            3_700,
        ),
        ({LONG: (3_000, NONCURRENT), SHORT: (700, ALONE), PAPER: (400, None)}, 3_700),
        ({LONG: (3_000, NONCURRENT), SHORT: (700, IFRS_TOTAL), PAPER: (400, None)}, 3_700),
        ({LONG: (3_000, None), SHORT: (700, None), PAPER: (400, None)}, 3_700),  # tag not known
        ({TOTAL: (3_500, None), LONG: (3_000, ALL_IN), PAPER: (400, None)}, 3_500),
        # Only the current part of long-term debt: the paper is extra.
        ({LONG: (3_000, NONCURRENT), SHORT: (700, IFRS_CURRENT_PART), PAPER: (400, None)}, 4_100),
        ({LONG: (3_000, NONCURRENT), CURRENT_LONG: (500, None), PAPER: (400, None)}, 3_900),
        ({LONG: (3_000, ALL_IN), CURRENT_LONG: (500, None), PAPER: (400, None)}, 3_400),
    ],
)
def test_commercial_paper_is_added_only_where_no_line_holds_it(
    store: KernelStore, figures: Figures, debt: float
) -> None:
    _sheet(store, figures)
    assert _debt(store) == debt


@pytest.mark.parametrize(
    ("long", "short", "debt"),
    [
        (ALL_IN, "us-gaap:DebtCurrent", 3_200),  # both hold the current part: 500 comes out once
        (ALL_IN, ALONE, 3_700),  # only the long-term tag holds it
        (NONCURRENT, "us-gaap:DebtCurrent", 3_700),  # only the short-term tag holds it
        (NONCURRENT, ALONE, 4_200),  # neither holds it
    ],
)
def test_the_current_part_of_long_term_debt_counts_once(
    store: KernelStore, long: str, short: str, debt: float
) -> None:
    _sheet(store, {LONG: (3_000, long), SHORT: (700, short), CURRENT_LONG: (500, None)})
    assert _debt(store) == debt


def test_the_ladder_reads_commercial_paper_on_its_own_line() -> None:
    names = [str(line["line_item"]) for line in extract.ladders()]
    assert len(names) == len(set(names))
    entry = {"end": Q3, "form": "10-Q", "filed": "2026-10-30", "accn": "0001-26-000003"}
    payload = {
        "facts": {
            "us-gaap": {
                "CommercialPaper": {"units": {"USD": [entry | {"val": 2_100e6}]}},
                "ShortTermBorrowings": {"units": {"USD": [entry | {"val": 2_086e6}]}},
            }
        }
    }
    rows = extract.companyfacts_rows(
        payload, issuer_id=1, document_id=1, captured_at="2026-11-01", stated_fye_month=12
    )
    got = {r["metric_key"]: r["value"] for r in rows}
    assert (got[PAPER], got[SHORT]) == (2_100e6, 2_086e6)


# --- debt_check ------------------------------------------------------------------------------

OWED = "Short-Term Debt Commercial paper $ 2,100 $ — Unamortized debt discount ( 14 ) — Total"


def test_a_debt_note_with_commercial_paper_the_facts_lack_is_named(store: KernelStore) -> None:
    _sheet(store, {CASH: (4_000, None), LONG: (5_438, ALL_IN)})
    passage = _note(store, OWED)
    seen = _source(dcf.new(store, "ACME", on=ON, preview=True))
    assert f"[p:{passage}]" in seen["debt_check"]  # a flag: the run is still made
    assert "Check: the 2026-09-30 notes show commercial paper" in reader._source_lines(  # pyright: ignore[reportPrivateUsage]
        seen
    )
    saved = dcf.new(store, "ACME", {"total_debt_m": "7524"}, on=ON)
    assert "debt_check" not in _source(saved)  # the owner's debt can hold it
    assert "debt_check" in _source(dcf.rebuild(store, "ACME", on=ON, preview=True))
    _sheet(store, {SHORT: (2_086, ALONE)})
    assert "debt_check" not in _source(dcf.rebuild(store, "ACME", on=ON, preview=True))


@pytest.mark.parametrize(
    "text",
    [
        "Available-for-sale debt securities: Commercial paper $ 39 $ — $ — $ 39",
        "Marketable securities: Commercial paper — 14 Total $ 536 outstanding",
        "We may issue short-term commercial paper up to a total of $ 3.0 billion outstanding",
        "net proceeds from commercial paper of $4,529 million and other borrowings",
        "Short-term debt: Commercial paper $ — $ 2,100",
        "We had no borrowings outstanding under the commercial paper program and $5 billion of notes",
    ],
)
def test_other_mentions_of_commercial_paper_are_not_debt(store: KernelStore, text: str) -> None:
    _sheet(store, {CASH: (4_000, None), LONG: (5_438, ALL_IN)})
    _note(store, text)
    assert "debt_check" not in _source(dcf.new(store, "ACME", on=ON, preview=True))


# --- lease_basis -----------------------------------------------------------------------------


def test_operating_leases_in_both_cost_and_debt_are_refused(store: KernelStore) -> None:
    _sheet(store, {CASH: (4_000, None), LONG: (5_438, ALL_IN), OPERATING: (891, None)})
    run = dcf.new(store, "ACME", on=ON)
    assert _source(run)["lease_basis"] == "in_opex" and "lease_check" not in _source(run)
    both = {"total_debt_m": "6329"}  # the notes and the operating leases
    for call in (dcf.edit, dcf.rebuild):
        with pytest.raises(dcf.DcfError, match=r"operating leases of 891m .*count twice"):
            call(store, "ACME", both, on=ON, preview=True)
    held = dcf.edit(store, "ACME", {"beta": "1.2"}, on="2026-11-21")
    assert _source(held)["lease_basis"] == "in_opex"  # carried by a later run
    priced = dcf.refresh(store, "ACME", on="2026-11-22")
    assert _source(priced)["lease_basis"] == "in_opex"


def test_a_stored_run_with_leases_twice_is_flagged_not_refused(store: KernelStore) -> None:
    _sheet(store, {CASH: (4_000, None), LONG: (5_438, ALL_IN), OPERATING: (891, None)})
    inputs, _ = dcf.seed(store, "ACME", on=ON)
    dcf.save(store, "ACME", "fcff", inputs | {"total_debt_m": 6_329.0}, on=ON, source={"kind": "x"})
    seen = _source(dcf.edit(store, "ACME", {"beta": "1.2"}, on=ON, preview=True))
    assert "count twice" in seen["lease_check"] and "lease_basis" not in seen  # it never said


# --- funding_check ---------------------------------------------------------------------------

LOANS = {"overlay": 1, "open:credit_book_m": 2_000.0, "credit_funded_share": 0.8}


def test_debt_that_can_hold_the_funding_of_a_credit_book_is_named(store: KernelStore) -> None:
    """The model charges interest on what others fund, 1,600m here, so the debt must not hold it."""

    def ask(**more: float) -> str | None:
        return dcf.funding_check(store, "ACME", LOANS | more, ON)

    said = dcf.funding_check(store, "ACME", LOANS | {"total_debt_m": 3_000.0}, "2016-01-01")
    assert said and "no reported debt is on file" in said
    _sheet(store, {CASH: (4_000, None), LONG: (5_438, ALL_IN)})
    said = ask(total_debt_m=5_438.0)
    assert said and "about 1,600m of the credit book" in said and "it counts twice" in said
    assert "the reported debt is 5,438m [f:" in said
    assert ask(total_debt_m=5_438.0 - 1_600.0) is None  # the funding is taken out
    assert ask(total_debt_m=5_438.0, credit_funded_share=0.0) is None
    assert ask(total_debt_m=5_438.0, overlay=0) is None and ask(total_debt_m=0.0) is None
    assert ask(total_debt_m=5_438.0 - 1_600.0, **{"credit_funded_share:1": 0.9})  # its own year's


@pytest.mark.parametrize(("name", "noted"), [("MELI", True), ("UBER", False)])
def test_a_driver_run_keeps_the_note_on_its_credit_funding(
    store: KernelStore, name: str, noted: bool
) -> None:
    body = json.loads((GOLDEN / f"{name}.json").read_text("utf-8"))
    dcf.save(store, "ACME", body["engine"], driver_inputs(body), on=ON, source={"kind": "x"})
    seen = _source(dcf.edit(store, "ACME", {"beta": "1.2"}, on=ON, preview=True))
    assert ("funding_check" in seen) is noted


@pytest.mark.parametrize(
    ("leases", "basis", "debt"),
    [((900, "ifrs-full:LeaseLiabilities"), "in_debt", 3_900), (None, None, 3_000)],
)
def test_an_ifrs_filer_holds_its_leases_in_debt(
    store: KernelStore, leases: tuple[float, str] | None, basis: str | None, debt: float
) -> None:
    figures: Figures = {CASH: (4_000, None), LONG: (3_000, "ifrs-full:LongtermBorrowings")}
    _sheet(store, figures | ({LEASES: leases} if leases else {}))
    seen = _source(dcf.new(store, "ACME", on=ON, preview=True))
    assert seen.get("lease_basis") == basis  # no lease on file: not stated, never guessed
    assert _debt(store) == debt


def test_a_model_that_charges_rent_keeps_leases_out_of_its_debt(store: KernelStore) -> None:
    day = dt.date.fromordinal(int(ONON["valuation_date_ordinal"])).isoformat()
    store.add_series([series_row("price:ONX", 40.0, day, "price")])
    store.commit()
    run = dcf.save(store, "ONX", "onon_economic_fcff", ONON, on=day, source={"kind": "x"})
    seen = _source(dcf.edit(store, "ONX", {"wacc": "0.11"}, on=day, preview=True))
    assert seen["lease_basis"] == "in_opex" and "lease_check" not in seen and run["value"]
    with pytest.raises(dcf.DcfError, match="count twice"):
        dcf.edit(store, "ONX", {"financial_debt": "500"}, on=day, preview=True)


def test_a_debt_rule_change_is_not_saved_overnight(store: KernelStore) -> None:
    """A run made before the debt rules were numbered waits for the owner's own rebuild."""
    _sheet(store, {CASH: (4_000, None), LONG: (3_000, ALL_IN)})
    inputs, _ = dcf.seed(store, "ACME", on=ON)
    old = dcf.save(store, "ACME", "fcff", inputs, on=ON, source={"kind": "x"}, rules=1)
    new = dcf.rebuild(store, "ACME", on="2026-11-21")
    assert not isinstance(new, dict)
    why = dcf.hold(old, new)
    assert why is not None and "debt counts commercial paper" in why
