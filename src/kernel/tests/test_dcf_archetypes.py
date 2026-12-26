"""The driver archetypes beside ``acv``: companies with segments on one capital base, marketplaces,
foundries and brands; and the workbook of every company that has a spec.

``by_definition`` values a case again from the definitions alone, with no code of the engine. The
tests that recalculate a workbook run with ``-m recalc`` (``test_dcf_recalc`` says how).
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from openpyxl.utils import get_column_letter

from kernel import dcf, dcf_check, dcf_drivers, dcf_tier, dcf_workbook, valuation
from kernel.dcf_archetypes import ARCHETYPES
from kernel.dcf_book import TABS
from kernel.dcf_draft import WEIGHTED
from kernel.dcf_drivers import CASES, load_spec
from kernel.dcf_reading import Reading
from kernel.store import KernelStore
from kernel.tests import dcf_sheet_kit as kit
from kernel.tests import dcf_synthetic as synthetic
from kernel.tests.test_dcf_drivers import GOLDEN, SETS

ANCHORS = (1, 2, 5, 10)
SLOTS = ("seg_a", "seg_b", "seg_c", "seg_d")
KIND = {name: body["engine"].removeprefix("driver:") for name, body in GOLDEN.items()}
COVERED = [name for name, kind in KIND.items() if kind != "acv"]  # the companies of this module
SPECCED = [name for name in GOLDEN if name not in ("NOW", "VEEV")]


def _engine(name: str) -> str:
    return str(GOLDEN[name.partition(" ")[0]]["engine"])


def _without(i: Mapping[str, Any], *words: str) -> dict[str, Any]:
    return {k: v for k, v in i.items() if not any(w in k for w in words)}


def _flat(lever: str, value: float) -> dict[str, float]:
    return {f"{case}:{lever}:y{a}": value for case in CASES for a in ANCHORS}


_SLEEVE = ("payment_", "credit_", "sleeve_", "overlay_revenue")
_CORE_ONLY = _without(SETS["MELI"], *_SLEEVE) | {"overlay": 0, "open:revenue_m": 16_000}
# Others fund less of the credit book each year, from 80% to 44%.
_RAMP = {f"credit_funded_share:{y}": round(0.84 - 0.04 * y, 2) for y in range(1, 11)}
_MID_YEAR: dict[str, Any] = SETS["MELI"] | {  # three quarters of year 1 are reported
    "valuation_date": SETS["MELI"]["fiscal_year_end"] - 40,
    "balance_date": SETS["MELI"]["fiscal_year_end"] - 92,
    "ytd:quarters": 3,
    "ytd:operating_cash_flow_m": 3_600.0,
    "ytd:capex_m": 1_300.0,
    "ytd:sbc_m": 270.0,
    "ytd:credit_cash_m": -810.0,
}
RUNS: dict[str, dict[str, Any]] = {name: SETS[name] for name in COVERED} | {
    "AMZN mature": SETS["AMZN"] | {"company_class": "mature", "ronic": 0.2, "long_run_g": 0.025},
    "GOOGL costs": SETS["GOOGL"]
    | {"one_off_pct:1": 0.02, "amortization_m": 900.0, "deferred_tax_share": 0.15},
    "META costs": SETS["META"] | {"depreciation_in_costs_pct": 0.04, "other_operating_pct": 0.01},
    "MELI core": _CORE_ONLY,
    "MELI ramp": SETS["MELI"] | _RAMP,
    "MELI mid-year": _MID_YEAR,
    "TSM year": SETS["TSM"] | {"base:capex:y4": 0.5, "depreciation_rate:3": 0.3},
}


# --- the engine --------------------------------------------------------------------------------


def _gordon(nopat: float, g: float, wacc: float, ronic: float) -> float:
    return nopat * (1 + g) * (1 - g / ronic) / (wacc - g) * (1 + wacc) ** 0.5


def by_definition(i: Mapping[str, Any], case: str, kind: str) -> dict[str, Any]:
    """A case from the definitions: segments, gross profit, GAAP profit, capital, owner cash."""

    def at(key: str, y: int, default: float = 0.0) -> float:
        return float(i.get(f"{key}:{y}", i.get(key, default)))

    def lever(key: str, y: int) -> float:
        stem = f"{case}:{key}:y"
        if f"{stem}1" not in i:
            return 0.0
        if f"{stem}{y}" in i:
            return float(i[f"{stem}{y}"])
        left, right = max(a for a in ANCHORS if a < y), min(a for a in ANCHORS if a > y)
        share = (y - left) / (right - left)
        return float(i[f"{stem}{left}"] * (1 - share) + i[f"{stem}{right}"] * share)

    slots = [s for s in SLOTS if f"{case}:{s}_volume:y1" in i]
    start = "volume" if kind == "take_rate" else "revenue"
    amount = {s: float(i[f"open:{s}_{start}_m"]) for s in slots}
    sleeve = kind == "take_rate" and bool(i["overlay"])
    paid, book = i.get("open:payment_volume_m", 0.0), i.get("open:credit_book_m", 0.0)
    own_book = book * (1 - at("credit_funded_share", 1))

    ppe, owed = i["open:ppe_m"], i["open:receivables_m"]
    stock, bills = i.get("open:inventory_m", 0.0), i.get("open:payables_m", 0.0)
    deferred = i.get("open:deferred_revenue_m", 0.0)
    capitals = [ppe + owed + stock - bills - deferred]
    flows: list[float] = []
    revenues: list[float] = []
    profits: list[float] = []
    ebitda = 0.0
    for y in range(1, 11):
        for s in slots:  # a priced segment grows by its units and by its price
            amount[s] *= (1 + lever(f"{s}_volume", y)) * (1 + lever(f"{s}_price", y))
        takes = {s: lever(f"{s}_take_rate", y) if kind == "take_rate" else 1.0 for s in slots}
        kept = {s: amount[s] * takes[s] for s in slots}
        revenue = sum(kept.values()) * (1 + at("other_revenue_pct", y))
        if kind == "units_dtc":
            gross = sum(kept[s] * lever(f"{s}_gross_margin", y) for s in slots)
        else:
            gross = revenue * lever("gross_margin", y)
        losses = lent = 0.0
        if sleeve:
            paid *= 1 + lever("payment_volume", y)
            new_book = book * (1 + lever("credit_book", y))
            mean, funded = (book + new_book) / 2, at("credit_funded_share", y)
            earned = paid * lever("payment_take_rate", y) + mean * lever("credit_yield", y)
            revenue += earned
            gross += earned * lever("sleeve_gross_margin", y)
            gross -= mean * funded * at("credit_funding_cost", y)
            losses = mean * lever("credit_losses", y)
            lent = new_book * (1 - funded) - own_book
            book, own_book = new_book, new_book * (1 - funded)
        ratios = sum(
            lever(key, y)
            for key in ("operations", "sales_marketing", "research_development", "general_admin")
        )
        depreciation = at("depreciation_rate", y) * ppe
        costs = (ratios + lever("sbc", y) + at("one_off_pct", y)) * revenue + losses
        in_ratios = at("depreciation_in_costs_pct", y) * revenue
        profit = gross - costs - (depreciation - in_ratios)  # GAAP but for amortization
        ebit = profit - at("amortization_m", y)
        tax = max(ebit, 0.0) * at("tax_rate", y) * (1 - at("deferred_tax_share", y))
        capex = lever("capex", y) * revenue
        new_owed, new_bills = at("receivables_pct", y) * revenue, at("payables_pct", y) * revenue
        new_deferred = at("deferred_revenue_pct", y) * revenue
        new_stock = at("inventory_pct", y) * revenue
        if kind == "units_dtc":
            new_stock = (revenue - gross) * lever("inventory_days", y) / 365
        cash = profit - tax + depreciation - capex - lent
        cash -= (new_owed - owed) + (new_stock - stock)
        cash += (new_bills - bills) + (new_deferred - deferred)
        cash += at("other_operating_pct", y) * revenue
        ppe += capex - depreciation
        owed, stock, bills, deferred = new_owed, new_stock, new_bills, new_deferred
        capitals.append(ppe + owed + stock - bills - deferred)
        flows.append(cash)
        revenues.append(revenue)
        profits.append(profit)
        ebitda = profit + depreciation

    local = i["price"] / i.get("adr_ratio", 1.0) / i.get("fx_to_usd", 1.0)
    cap, debt = local * i["diluted_shares_m"], i["total_debt_m"]
    equity_cost = i["risk_free_rate"] + i["beta"] * i["equity_risk_premium"]
    equity_cost += i.get("country_risk_premium", 0.0)
    debt_cost = i.get("cost_of_debt", 0.0) * (1 - i["long_run_tax_rate"])
    wacc = (cap * equity_cost + debt * debt_cost) / (cap + debt)

    reported = i.get("ytd:operating_cash_flow_m", 0.0) - i.get("ytd:capex_m", 0.0)
    reported += i.get("ytd:credit_cash_m", 0.0) - i.get("ytd:sbc_m", 0.0)
    interest = i.get("ytd:interest_income_m", 0.0) - i.get("ytd:interest_expense_m", 0.0)
    flows[0] -= reported - interest * (1 - at("tax_rate", 1))
    now, end = i["valuation_date"], i["fiscal_year_end"]
    times = [max(((i["balance_date"] + end) / 2 - now) / 365, 0.0)]
    times += [(end - now) / 365 + k - 0.5 for k in range(1, 10)]
    worth = sum(cash / (1 + wacc) ** t for cash, t in zip(flows, times, strict=True))

    after_tax = 1 - i["long_run_tax_rate"]
    nopat, ronic = profits[-1] * after_tax, i.get("ronic", 0.30)
    exit_value = ebitda * i[f"{case}:exit_multiple"]
    ended = exit_value
    if i.get("company_class") == "mature":
        ended = _gordon(nopat, i.get("long_run_g", 0.035), wacc, ronic)
    worth += ended / (1 + wacc) ** (times[-1] + 0.5)
    held = i["cash_m"] + i.get("strategic_investments_m", 0.0) - debt
    per_share = (worth + held) / i["diluted_shares_m"]

    low, high = -0.2, wacc - 1e-9  # Gordon rises with growth here: halve to the exit value
    for _ in range(200):
        mid = (low + high) / 2
        low, high = (mid, high) if _gordon(nopat, mid, wacc, ronic) < exit_value else (low, mid)
    more = capitals[9] - capitals[0]
    return {
        "value": per_share * i.get("adr_ratio", 1.0) * i.get("fx_to_usd", 1.0),
        "wacc": wacc,
        "implied_g": low,
        "revenue": revenues,
        "new_capital": (profits[-1] - profits[0]) * after_tax / more if more > 0 else None,
    }


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("name", RUNS)
def test_the_engine_values_a_case_as_its_definitions_do(name: str, case: str) -> None:
    engine, i = _engine(name), RUNS[name]
    got = dcf.run(engine, i, full=False)
    want = by_definition(i, case, engine.removeprefix("driver:"))
    assert got["scenarios"][case]["value_per_share"] == pytest.approx(want["value"], rel=1e-10)
    out = got["outputs"]
    assert out["wacc"] == pytest.approx(want["wacc"], rel=1e-12)
    assert out["implied_g"][case] == pytest.approx(want["implied_g"], abs=1e-9)
    if case == "base":
        assert [r["revenue"] for r in out["rows"]] == pytest.approx(want["revenue"], rel=1e-12)
    if ARCHETYPES[engine.removeprefix("driver:")].capital:
        assert out["new_capital_return"][case] == pytest.approx(want["new_capital"], rel=1e-10)
    else:
        assert "new_capital_return" not in out


@pytest.mark.parametrize("name", COVERED)
def test_each_lever_moves_value_the_way_it_says(name: str) -> None:
    engine = _engine(name)
    i: dict[str, Any] = {**SETS[name], "company_class": "growth"}  # valued by its exit
    start = dcf_drivers.value(engine, i)
    for v in dcf_drivers.levers_in_use(engine, i):
        step = 1.0 if v.unit == "turns" else 5.0 if v.unit == "days" else 0.005
        keys = [f"base:{v.key}:y{a}" for a in v.anchors] or [f"base:{v.key}"]
        more = dcf_drivers.value(engine, i | {k: i[k] + step for k in keys})
        assert (more > start) == (v.better == "up") and more != start, v.key


@pytest.mark.parametrize("name", COVERED)
def test_stock_compensation_is_charged_once(name: str) -> None:
    engine, i = _engine(name), SETS[name]
    row = dcf_drivers.ENGINES[engine](i)["rows"][4]
    costs = row["sbc"] + row["one_offs"] + row["amortization"]
    assert row["ebit"] + costs == pytest.approx(row["non_gaap_operating_income"])
    assert row["ebitda"] == pytest.approx(row["ebit"] + row["amortization"] + row["depreciation"])
    free = dcf_drivers.ENGINES[engine](i | _flat("sbc", 0.0))["rows"][4]
    gain = free["owner_ufcf"] - row["owner_ufcf"]
    assert gain == pytest.approx(row["sbc"] * (1 - row["cash_tax"] / row["ebit"]))


def test_heavier_investment_becomes_a_cost_of_later_years() -> None:
    """Capital expenditure lowers cash at once and profit as it is depreciated."""
    engine, i = _engine("ORCL"), SETS["ORCL"]
    more = i | {"base:capex:y1": i["base:capex:y1"] + 0.1}
    before, after = (dcf_drivers.ENGINES[engine](x)["rows"] for x in (i, more))
    assert (
        after[0]["ebit"] == before[0]["ebit"] and after[0]["owner_ufcf"] < before[0]["owner_ufcf"]
    )
    for a, b in zip(after[1:], before[1:], strict=True):
        assert a["depreciation"] > b["depreciation"]
        assert b["ebit"] - a["ebit"] == pytest.approx(a["depreciation"] - b["depreciation"])


def test_new_capital_that_earns_too_little_is_marked() -> None:
    engine, i = _engine("TSM"), SETS["TSM"]
    got = dcf_drivers.ENGINES[engine](i)
    earned = got["new_capital_return"]["base"]
    assert got["new_capital_check"]["base"] == ("OK" if earned >= 0.30 else "REVIEW")
    for bar, want in ((earned - 0.01, "OK"), (earned + 0.01, "REVIEW")):
        out = dcf_drivers.ENGINES[engine](i | {"ronic": bar})
        assert out["new_capital_check"]["base"] == want
        assert out["scenarios"] == pytest.approx(got["scenarios"])  # a test, never a value
    idle = dcf_drivers.ENGINES[engine](i | _flat("capex", 0.0))
    assert idle["new_capital_return"]["base"] is None
    assert idle["new_capital_check"]["base"] == "UNAVAILABLE"


def test_a_sleeve_with_nothing_in_it_is_no_sleeve() -> None:
    engine = _engine("MELI")
    empty = {"open:payment_volume_m": 0.0, "open:credit_book_m": 0.0, "open:overlay_revenue_m": 0.0}
    i = SETS["MELI"] | empty | {"open:revenue_m": 16_000}
    got, want = (dcf_drivers.ENGINES[engine](x)["scenarios"] for x in (i, _CORE_ONLY))
    assert got == pytest.approx(want)
    groups = {r["group"] for r in dcf_drivers.ranking(engine, _CORE_ONLY)}
    assert not {"sleeve", "credit_losses"} & groups and "take_rate" in groups


def test_a_credit_book_adds_value_only_when_it_earns_more_than_it_costs() -> None:
    engine, i = _engine("MELI"), SETS["MELI"]
    lossy = i | {k: v + 0.1 for k, v in i.items() if k.startswith("base:credit_losses")}
    for held, better in ((i, True), (lossy, False)):
        more = held | {
            f"base:credit_book:y{a}": i[f"base:credit_book:y{a}"] + 0.02 for a in ANCHORS
        }
        assert (dcf_drivers.value(engine, more) > dcf_drivers.value(engine, held)) is better


def test_less_outside_funding_takes_cash_for_the_whole_credit_book() -> None:
    """The owners' cash in the book is what others do not fund, so all the years' flows add up to
    the change in it, on whatever path the funded share moves."""
    engine, i = _engine("MELI"), SETS["MELI"] | _RAMP
    growth = [i[f"base:credit_book:y{a}"] for a in ANCHORS]
    first, second, fifth, tenth = growth
    third = [second + (fifth - second) * n / 3 for n in (1, 2)]
    sixth = [fifth + (tenth - fifth) * n / 5 for n in range(1, 5)]
    books = [i["open:credit_book_m"]]
    for g in (first, second, *third, fifth, *sixth, tenth):
        books.append(books[-1] * (1 + g))
    flows = [r["credit_cash"] for r in dcf_drivers.ENGINES[engine](i)["rows"]]
    assert sum(flows) == pytest.approx(books[0] * 0.20 - books[-1] * 0.56)
    assert flows[-1] == pytest.approx(books[-2] * 0.52 - books[-1] * 0.56)
    assert flows[-1] == pytest.approx(-7_946, abs=0.5)  # the growth of the book alone: -4,635
    assert dcf_drivers.value(engine, i) == pytest.approx(6_499.86, abs=0.005)


def test_a_mid_year_run_does_not_pay_for_the_same_loans_twice() -> None:
    engine = _engine("MELI")
    whole = dcf_drivers.ENGINES[engine](_MID_YEAR)["rows"][0]["credit_cash"]
    assert whole == pytest.approx(-1_080)  # 12,000m of loans grow by 45%, a fifth of it unfunded
    unpaid = dcf_drivers.value(engine, _MID_YEAR | {"ytd:credit_cash_m": 0.0})
    gain = dcf_drivers.value(engine, _MID_YEAR) - unpaid
    left = (_MID_YEAR["balance_date"] + _MID_YEAR["fiscal_year_end"]) / 2
    years = max((left - _MID_YEAR["valuation_date"]) / 365, 0.0)
    wacc = dcf_drivers.driver_wacc(_MID_YEAR)
    assert gain == pytest.approx(810 / (1 + wacc) ** years / _MID_YEAR["diluted_shares_m"])


def test_a_country_risk_premium_is_added_in_full_to_the_cost_of_equity() -> None:
    for name in ("MELI", "TSM"):
        engine, i = _engine(name), SETS[name]
        none = dcf_drivers.driver_wacc(i | {"country_risk_premium": 0.0})
        cap = i["price"] / i.get("adr_ratio", 1.0) / i.get("fx_to_usd", 1.0) * i["diluted_shares_m"]
        share = cap / (cap + i["total_debt_m"])
        assert dcf_drivers.driver_wacc(i) - none == pytest.approx(i["country_risk_premium"] * share)
        assert dcf_drivers.value(engine, i) < dcf_drivers.value(
            engine, i | {"country_risk_premium": 0.0}
        )


@pytest.mark.parametrize(
    ("name", "edit", "says"),
    [
        ("AMZN", {"open:seg_b_revenue_m": None}, "missing: open:seg_b_revenue_m"),
        ("AMZN", {"open:seg_a_revenue_m": 1.0}, "adds up to"),
        ("AMZN", {"open:ppe_m": None}, "missing: open:ppe_m"),
        ("AMZN", {"depreciation_rate": None}, "missing: depreciation_rate:1"),
        ("GOOGL", {"open:other_revenue_m": None}, "missing: open:other_revenue_m"),
        ("GOOGL", {"other_revenue_pct": None}, "missing: other_revenue_pct:1"),
        ("META", {"open:seg_a_units_m": None}, "missing: open:seg_a_units_m"),
        ("META", {"open:seg_a_units_m": 0.0}, "open:seg_a_units_m must be positive"),
        ("TSM", {"open:seg_b_units_m": None}, "missing: open:seg_b_units_m"),
        ("TSM", {"base:seg_b_price:y2": None}, "missing: base:seg_b_price:y2"),
        ("UBER", {"open:seg_c_volume_m": None}, "missing: open:seg_c_volume_m"),
        ("MELI", {"open:credit_book_m": None}, "missing: open:credit_book_m"),
        ("MELI", {"overlay": 0}, "count it in the core"),
        ("MELI", {"base:credit_losses:y1": 2.5}, "outside 0 to 2"),
        ("MELI", {"ytd:sbc_m": 270.0}, "missing: ytd:credit_cash_m"),
        ("UBER", {"ytd:credit_cash_m": -5.0}, "no credit book"),
        ("AMZN", {"ytd:credit_cash_m": -5.0}, "no credit book"),
        ("ONON", {"open:inventory_m": None}, "missing: open:inventory_m"),
        ("ONON", {"base:inventory_days:y1": -1.0}, "outside 0 to 2000"),
        ("ONON", {"company_class": "financial"}, "financial engine"),
    ],
)
def test_a_bad_input_set_is_refused(name: str, edit: dict[str, Any], says: str) -> None:
    body = {k: v for k, v in (SETS[name] | edit).items() if v is not None}
    with pytest.raises(dcf.DcfError, match=says):
        dcf.run(_engine(name), body)


def test_the_segments_come_in_order() -> None:
    moved = {k.replace("seg_b", "seg_c"): v for k, v in SETS["ONON"].items()}
    with pytest.raises(dcf.DcfError, match="in that order"):
        dcf.run(_engine("ONON"), moved)


# --- the workbook of each company --------------------------------------------------------------

EDITS: dict[str, dict[str, Any]] = {  # what an owner could type, by kind
    "acv": {"base:expansion:y5": 0.2, "bull:capex:y10": 0.02},
    "capacity_capex": {"base:seg_a_volume:y5": 0.145, "bear:capex:y2": 0.2, "beta": 1.4},
    "take_rate": {"base:seg_a_take_rate:y5": 0.28, "bear:capex:y2": 0.06},
    "wafer": {"base:seg_b_price:y5": 0.02, "bear:gross_margin:y10": 0.66, "adr_ratio": 4.0},
    "units_dtc": {"base:inventory_days:y5": 160.0, "bear:seg_b_gross_margin:y2": 0.7},
}
SHARED = {"base:exit_multiple": 12.5, "weight:bear": 0.4, "weight:bull": 0.2}
Made = tuple[KernelStore, sqlite3.Row, dcf_workbook.Built, Path, str]


@pytest.fixture(scope="module", params=SPECCED)
def ticker(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(scope="module")
def made(ticker: str, tmp_path_factory: pytest.TempPathFactory) -> Made:
    """A company's run with evidence around it, as its workbook."""
    path, on = tmp_path_factory.mktemp("archetype"), GOLDEN[ticker]["dates"]["valuation_date"]
    store = kit.store_for(path, ticker)
    kit.evidence(store, ticker, on=on, price=SETS[ticker]["price"])
    row = kit.saved(store, ticker, _engine(ticker), SETS[ticker], on=on)
    built = dcf_workbook.build(row, store, on)
    (file := path / "model.xlsx").write_bytes(built.content)
    return store, row, built, file, on


def _edits(ticker: str) -> dict[str, Any]:
    more = {"country_risk_premium": 0.03} if "country_risk_premium" in SETS[ticker] else {}
    more |= {"base:credit_losses:y5": 0.22} if SETS[ticker]["overlay"] else {}
    return EDITS[KIND[ticker]] | SHARED | more


def test_the_file_has_the_house_form_and_no_block(ticker: str, made: Made) -> None:
    store, row, built, file, on = made
    read, report = Reading(built.content), dcf_check.check(store, row, file, on=on)
    assert not report.blocks, report.blocks
    assert not [f.words for f in report.findings if f.id == "S8"]  # no text is cut off
    lends = "credit_funded_share" in SETS[ticker]
    assert lends is any(f.id == "A10" and "twice" in f.words for f in report.flags)
    assert tuple(read.book.sheetnames) == TABS
    for ws in read.book.worksheets:
        assert ws.freeze_panes is None and not ws.merged_cells.ranges
        assert not len(ws.conditional_formatting)
        assert {d.height for d in ws.row_dimensions.values()} == {20.0}
        for cells in ws.iter_rows():
            for c in cells:
                assert not c.alignment.wrap_text
    spec, shown = load_spec(ticker), {str(v) for v in read.figures.values()}
    assert spec is not None
    for name in (*(s.label for s in spec.segments), *spec.not_modeled):
        assert any(name in words for words in shown), name


def test_each_stated_input_has_one_cell(ticker: str, made: Made) -> None:
    _, row, built, _, _ = made
    entries = [e["key"] for e in built.cell_map["entries"]]
    assert len(entries) == len(set(entries))
    unseen = json.loads(row["detail_json"])["inputs"].keys() - set(entries)
    assert unseen == ({"overlay"} if not SETS[ticker]["overlay"] else set())


def test_an_edit_in_the_file_comes_back_as_a_run(ticker: str, made: Made) -> None:
    store, row, built, file, on = made
    edits = _edits(ticker)
    content = kit.edited(row, store, built.content, edits, day=on)
    file.with_name("edited.xlsx").write_bytes(content)
    store.begin()
    try:
        back = dcf.import_sheet(
            store, ticker, file.with_name("edited.xlsx"), on=on, reason="A test of the edit"
        )
        detail = json.loads(back["detail_json"])
    finally:
        store.rollback()
    want = dcf.case_values(_engine(ticker), SETS[ticker] | edits)
    assert float(back["value"]) == pytest.approx(want["base"], rel=1e-9)
    assert want["base"] != pytest.approx(float(row["value"]))
    assert detail["source"]["edited"] == sorted(edits)
    assert {k: detail["inputs"][k] for k in edits} == edits


@pytest.mark.recalc
def test_the_workbook_recalculates_as_the_kernel_values(ticker: str, made: Made) -> None:
    _, _, built, file, _ = made
    assert not kit.differences(file)
    sheet, cells = kit.Recalculated(file), dict(built.cell_map["results"]["cells"])
    cells["expected"] = f"{get_column_letter(WEIGHTED)}{cells['base'].lstrip('ABCDEF')}"
    engine, i, edits = _engine(ticker), SETS[ticker], _edits(ticker)
    typed = {kit.cells_of(built, k): v for k, v in edits.items()}
    for changes, inputs in ((None, i), (typed, i | edits)):
        solution, want = sheet.solve(changes), dcf.run(engine, inputs)["scenarios"]
        for case, cell in cells.items():
            value = want[case] if case == "expected" else want[case]["value_per_share"]
            got = float(sheet.cell(solution, "Valuation", cell))
            assert got == pytest.approx(value, rel=1e-9), case


@pytest.mark.recalc
@pytest.mark.parametrize("name", ["MELI ramp", "MELI mid-year"])
def test_a_credit_book_recalculates_as_the_kernel_values(tmp_path: Path, name: str) -> None:
    """The same with a funded share that moves, and with a part of the year reported."""
    engine, i = _engine(name), RUNS[name]
    on = dt.date.fromordinal(i["valuation_date"]).isoformat()
    store = kit.store_for(tmp_path, "MELI")
    kit.evidence(store, "MELI", on=on, price=i["price"])
    row = kit.saved(store, "MELI", engine, i, on=on)
    built = dcf_workbook.build(row, store, on)
    store.close()
    (file := tmp_path / "model.xlsx").write_bytes(built.content)
    assert not kit.differences(file)
    sheet = kit.Recalculated(file)
    share = {"credit_funded_share:4": 0.5} if name == "MELI ramp" else {"ytd:credit_cash_m": -400.0}
    for changes, inputs in ((None, i), (share, i | share)):
        typed = {kit.cells_of(built, k): v for k, v in changes.items()} if changes else None
        solution, want = sheet.solve(typed), dcf.run(engine, inputs)["scenarios"]
        for case, cell in built.cell_map["results"]["cells"].items():
            got = float(sheet.cell(solution, "Valuation", cell))
            assert got == pytest.approx(want[case]["value_per_share"], rel=1e-9), case


@pytest.mark.parametrize(
    ("name", "engine", "inputs", "edit"),
    [
        ("ONON", "onon_economic_fcff", synthetic.ONON, {"wacc": "0.12"}),
        ("MELI", "meli_sotp", synthetic.MELI, {"op_exit_ebitda_mult": "12"}),
        ("TSM", "fcff", synthetic.FCFF, {"exit_multiple": "9"}),
    ],
)
def test_an_older_run_of_a_company_with_a_spec_still_works(
    tmp_path: Path, name: str, engine: str, inputs: dict[str, Any], edit: dict[str, str]
) -> None:
    """A spec does not change a stored run; the first driver run then stands beside it."""
    store = kit.store_for(tmp_path, name)
    kit.evidence(store, name, price=inputs["price"])
    row = kit.saved(store, name, engine, inputs)
    (file := tmp_path / "old.xlsx").write_bytes(dcf_workbook.build(row, store, kit.ON).content)
    assert not dcf_check.check(store, row, file, on=kit.ON).blocks
    done = dcf.edit(store, name, edit, on=kit.ON)
    want = dcf.value_of(engine, inputs | {k: float(v) for k, v in edit.items()})
    assert done["value"] == pytest.approx(want)
    new = kit.saved(store, name, _engine(name), SETS[name], on="2026-11-22")
    latest = dcf.latest(store, name)
    assert latest is not None and latest["id"] == new["id"]
    store.close()


# --- what each company is measured against -------------------------------------------------------


def test_each_company_has_peers_of_its_own_kind() -> None:
    for name in SPECCED:
        peers = valuation.peer_set(name)
        assert len(peers["median"]) >= 3 and peers["basis"], name
        beside = {p["ticker"] for p in peers["shown"]}
        assert not set(peers["median"]) & (beside | {name}), name
    software = {"NOW", "VEEV", "CRM", "WDAY"}
    assert not software & set(valuation.peer_set("RBRK")["median"])


def test_a_portfolio_company_with_a_spec_is_tier_a(tmp_path: Path) -> None:
    folder = Path(dcf_drivers.__file__).with_name("dcf_specs")
    built, waiting = sorted(p.stem for p in folder.glob("*.json")), ["ACME", "BETA"]
    assert built and not set(built) & set(waiting)
    store = kit.store_for(tmp_path, *built, *waiting)
    states = {t: dcf_tier.of(store, t).state for t in (*built, *waiting)}
    store.close()
    assert states == dict.fromkeys(built, "tier_a") | dict.fromkeys(waiting, "tier_a_pending")
