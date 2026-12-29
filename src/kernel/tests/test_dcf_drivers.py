"""Driver DCF engines: the spec loader, the terminal policy and the ``acv`` archetype
(``test_dcf_archetypes`` has the others).

``by_definition`` values a case again from the definitions alone, with no code of the engine.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
from collections.abc import Iterator, Mapping
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import pytest

from kernel import dcf, dcf_archetypes, dcf_drivers, dcf_terminal, reader, valuation
from kernel.dcf_drivers import CASES, SpecError, load_spec, parse_spec
from kernel.store import KernelStore
from kernel.tests import dcf_synthetic as synthetic

KERNEL = Path(dcf.__file__).parent
SPECS = sorted((KERNEL / "dcf_specs").glob("*.json"))
FIXTURES = sorted((KERNEL / "evals" / "golden" / "dcf").glob("*.json"))
GOLDEN: dict[str, dict[str, Any]] = {p.stem: json.loads(p.read_text("utf-8")) for p in FIXTURES}
SETS: dict[str, dict[str, Any]] = {
    **{name: synthetic.driver_inputs(body) for name, body in GOLDEN.items()},
    "synthetic": synthetic.ACV,
    "synthetic core": synthetic.ACV_CORE,
}
ENGINE = "driver:acv"
ACV = [n for n in SETS if n not in GOLDEN or GOLDEN[n]["engine"] == ENGINE]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    tickers = ("ACME", "NOW", "VEEV")
    kernel.insert_rows(
        "issuers",
        [{"id": n, "ticker": t, "list_type": "portfolio"} for n, t in enumerate(tickers, 1)],
    )
    kernel.commit()
    yield kernel
    kernel.close()


# --- specs -----------------------------------------------------------------------------------


def _spec() -> dict[str, Any]:
    return json.loads((KERNEL / "dcf_specs" / "NOW.json").read_text("utf-8"))


@pytest.mark.parametrize("path", SPECS, ids=lambda p: p.stem)
def test_each_spec_loads_and_its_fixture_runs_on_its_engine(path: Path) -> None:
    spec = load_spec(path.stem.lower())
    assert spec is not None and spec.ticker == path.stem
    engine = GOLDEN[path.stem]["engine"]
    assert engine == f"driver:{spec.archetype}"
    dcf_drivers.spec_check(spec, engine, SETS[path.stem])
    want = GOLDEN[path.stem]["expected"]
    got = dcf.run(engine, SETS[path.stem])
    assert {c: got["scenarios"][c]["value_per_share"] for c in CASES} == pytest.approx(
        want["value_per_share"], abs=1e-6
    )
    assert got["outputs"]["implied_g"] == pytest.approx(want["implied_g"], abs=1e-9)


def test_a_company_without_a_spec_has_none() -> None:
    assert load_spec("ZZZZ") is None


def _edit(path: str, value: Any) -> dict[str, Any]:
    body: Any = _spec()
    at, keys = body, [int(k) if k.isdigit() else k for k in path.split(".")]
    for key in keys[:-1]:
        at = at[key]
    if value is KeyError:
        del at[keys[-1]]
    else:
        at[keys[-1]] = value
    return body


@pytest.mark.parametrize(
    ("path", "value", "says"),
    [
        ("archetype", "wafers", "unknown archetype"),
        ("schema", 2, "unknown schema"),
        ("ticker", "now corp", "not a symbol"),
        ("margin_basis", "ex_sbc", "must be gaap"),
        ("reason", "a view", "unknown key 'reason'"),
        ("overlay", KeyError, "missing overlay"),
        ("overlay.label", None, "text is needed"),
        ("overlay.enabled", False, "without an enabled overlay"),
        ("levers.0.key", "churned_seats", "no such lever"),
        ("levers.0.key", "expansion", "is 'up'"),
        ("levers.0.unit", KeyError, "missing unit"),
        ("levers.0.better", KeyError, "missing better"),
        ("levers.0.unit", "turns", "unit is 'pct'"),
        ("levers.0.better", "up", "better is 'down'"),
        ("levers.0.disclosed", "yes", "true or false"),
        ("levers.0.value", 0.02, "unknown key|is a figure"),
        ("levers.0.bounds", [0.0, 0.05], "is a figure"),
        ("levers.0.debate", "a private argument", "unknown key 'debate'"),
        ("levers.0.label", "Lost customers, 2% a year", "holds a figure"),
        ("levers.0.label", "a long argument " * 9, "stays in the run"),
        ("levers.14", KeyError, "see exit_multiple"),
        ("cross_checks.0.feeds_value", True, "feeds_value must be false"),
        ("cross_checks.0.feeds_value", KeyError, "missing feeds_value"),
        ("cross_checks.0.metric", "cRPO growth", "not a stored metric key"),
        ("cross_checks.0.metric", "kpi:ACME:crpo_growth_cc", "not a stored metric key"),
        ("cross_checks.0.value", 0.2, "is a figure"),
        ("guidance_tests.0.line", "billings", "no line 'billings'"),
        ("guidance_tests.0.low", 100, "is a figure"),
        ("not_modeled.0", "Deals above $500M", "holds a figure"),
    ],
)
def test_the_loader_refuses(path: str, value: Any, says: str) -> None:
    with pytest.raises(SpecError, match=says):
        parse_spec(_edit(path, value))


def test_an_overlay_lever_needs_an_overlay_and_no_lever_comes_twice() -> None:
    body = _edit("overlay", {"enabled": False, "label": None})
    with pytest.raises(SpecError, match="overlay_penetration: the archetype has no such lever"):
        parse_spec(body)
    body["levers"] = [v for v in body["levers"] if not v["key"].startswith("overlay_")]
    assert parse_spec(body).overlay is None
    body["levers"].append(copy.deepcopy(body["levers"][0]))
    with pytest.raises(SpecError, match="see lost_customers"):
        parse_spec(body)


def test_a_run_must_fit_the_spec_of_its_company(store: KernelStore) -> None:
    with pytest.raises(dcf.DcfError, match="overlay switch differs"):
        dcf.save(store, "NOW", ENGINE, synthetic.ACV_CORE, on="2026-11-20", source={})
    with pytest.raises(dcf.DcfError, match="unknown company_class"):
        odd = {**synthetic.FCFF, "company_class": "exciting"}
        dcf.save(store, "ACME", "fcff", odd, on="2026-11-20", source={})
    row = dcf.save(store, "NOW", ENGINE, SETS["NOW"], on="2026-11-20", source={})
    want = GOLDEN["NOW"]["expected"]["value_per_share"]["base"]
    assert row["value"] == pytest.approx(want, abs=1e-6)


def test_one_archetype_serves_companies_with_and_without_an_overlay(store: KernelStore) -> None:
    """The switch is an input any company can set: no code changes between the two."""
    plain = SETS["VEEV"]
    assert not any("overlay_" in key for key in plain) and "cost_of_debt" not in plain
    row = dcf.save(store, "VEEV", ENGINE, plain, on="2026-03-20", source={})
    want = GOLDEN["VEEV"]["expected"]["value_per_share"]["base"]
    assert row["value"] == pytest.approx(want, abs=1e-6)
    terms = {"penetration": 0.2, "uplift": 0.1, "usage": 1.0, "gross_margin": 0.6}
    sold = {**plain, "overlay": 1} | {
        f"{case}:overlay_{key}:y{year}": value
        for case in CASES
        for key, value in terms.items()
        for year in dcf_archetypes.ANCHORS
    }
    with pytest.raises(dcf.DcfError, match="overlay switch differs"):
        dcf.save(store, "VEEV", ENGINE, sold, on="2026-03-20", source={})
    assert dcf_drivers.value(ENGINE, sold) > row["value"]
    unsold = {k: 0.0 if "overlay_penetration" in k else v for k, v in sold.items()}
    assert dcf_drivers.value(ENGINE, unsold) == pytest.approx(row["value"])


def test_a_driver_run_is_shown_and_edited_like_any_other(store: KernelStore) -> None:
    dcf.save(store, "ACME", ENGINE, synthetic.ACV, on="2026-11-20", source={})
    store.commit()
    shown = reader.dcf_panel(store, "ACME")
    assert ENGINE in shown and "Implied exit multiple" in shown
    done = dcf.edit(store, "ACME", {"base:exit_multiple": "13.0"}, on="2026-11-21")
    want = dcf_drivers.value(ENGINE, {**synthetic.ACV, "base:exit_multiple": 13.0})
    assert done["value"] == pytest.approx(want)


NEUTRAL = [
    *("dcf_archetypes.py", "dcf_drivers.py", "dcf_terminal.py", "dcf_tabs_driver.py"),
    *("dcf_workbook.py", "dcf_import.py", "dcf_check.py"),
]


def test_the_engine_names_no_company_and_public_files_hold_no_view() -> None:
    for name in NEUTRAL:
        code = (KERNEL / name).read_text("utf-8")
        for spec in SPECS:
            assert not re.search(rf"\b{spec.stem}\b", code), (name, spec.stem)
        assert not re.search(r"\bticker\s*(==|in)\s*[\"'(\[{]", code), name

    def keys(node: Any) -> Iterator[str]:
        if isinstance(node, dict):
            for key, inner in cast(dict[str, Any], node).items():
                yield str(key)
                yield from keys(inner)

    assert [p.stem for p in SPECS] == [p.stem for p in FIXTURES]
    for body in GOLDEN.values():
        assert "made up" in body["note"]
        assert not {"shares", "reason", "debate"} & set(keys(body))


# --- the terminal policy -----------------------------------------------------------------------


def _gordon(nopat: float, g: float, wacc: float, ronic: float, mid_year: bool) -> float:
    """Next year's profit less what growth reinvests, capitalised."""
    flow = nopat * (1 + g) * (1 - g / ronic)
    return flow / (wacc - g) * ((1 + wacc) ** 0.5 if mid_year else 1.0)


@pytest.mark.parametrize("mid_year", [True, False])
@pytest.mark.parametrize("g", [-0.05, 0.0, 0.02, 0.045, 0.08])
@pytest.mark.parametrize("ronic", [0.12, 0.30, 1.5])
def test_implied_growth_returns_the_growth_a_gordon_value_used(
    g: float, ronic: float, mid_year: bool
) -> None:
    tv = _gordon(700.0, g, 0.1, ronic, mid_year)
    assert dcf_terminal.gordon_value(700.0, g, 0.1, ronic, mid_year) == pytest.approx(tv)
    assert dcf.implied_growth(tv, 700.0, 0.1, ronic, mid_year) == pytest.approx(g, abs=1e-12)


@pytest.mark.parametrize(
    ("tv", "nopat", "wacc", "ronic"),
    [
        (10_000.0, 0.0, 0.10, 0.30),
        (10_000.0, -50.0, 0.10, 0.30),
        (0.0, 700.0, 0.10, 0.30),
        (10_000.0, 700.0, 0.10, 0.10),  # new capital only earns its cost
        (10_000.0, 700.0, 0.10, 0.08),
    ],
)
def test_implied_growth_is_absent_without_a_meaning(
    tv: float, nopat: float, wacc: float, ronic: float
) -> None:
    assert dcf.implied_growth(tv, nopat, wacc, ronic) is None
    assert dcf_terminal.growth_check(None, 0.04) == "UNAVAILABLE"


def test_a_fade_range_holds_the_steady_multiple_and_widens_with_growth() -> None:
    steady = _gordon(700.0, 0.035, 0.1, 0.3, True) / 1_000.0
    at_rest = dcf.fade_range(700.0, 0.035, 0.035, 0.035, 10, 0.1, 0.3, 1_000.0)
    assert at_rest == pytest.approx((steady, steady))
    low, high = dcf.fade_range(700.0, 0.12, 0.08, 0.035, 10, 0.1, 0.3, 1_000.0)
    assert steady < low < high
    # each start of growth is worth half the fade years of its excess over the long-run rate
    extra = 700.0 * 10 / 2 * (0.08 - 0.035) * (1 - 0.1 / 0.3) / (0.1 - 0.035) * 1.1**0.5 / 1_000.0
    assert low == pytest.approx(steady + extra)
    longer = dcf.fade_range(700.0, 0.12, 0.08, 0.035, 15, 0.1, 0.3, 1_000.0)
    assert longer[1] > high
    assert dcf_terminal.fade_check(low, low, high) == "OK"
    assert dcf_terminal.fade_check(high + 0.1, low, high) == "REVIEW"
    assert dcf.fade_range(-1.0, 0.1, 0.1, 0.035, 10, 0.1, 0.3, 1_000.0) == (None, None)
    assert dcf.fade_range(700.0, 0.1, 0.1, 0.035, 10, 0.1, 0.3, 0.0) == (None, None)
    assert dcf.fade_range(700.0, 0.1, 0.1, 0.035, 10, 0.03, 0.3, 1_000.0) == (None, None)
    assert dcf_terminal.fade_check(12.0, None, None) == "UNAVAILABLE"


def test_each_class_has_its_primary_method() -> None:
    primary = {c: dcf.terminal_policy(c).primary for c in dcf_terminal.CLASSES}
    assert primary == {
        "growth": "exit_multiple",
        "mature": "gordon",
        "financial": "engine",
        "unclassified": "stored",
    }
    assert dcf.terminal_policy(None) == dcf.terminal_policy("unclassified")
    with pytest.raises(ValueError, match="unknown company_class"):
        dcf.terminal_policy("exciting")


def test_the_class_chooses_the_method_and_the_other_checks_it() -> None:
    growth = dcf.run(ENGINE, {**synthetic.ACV_CORE, "company_class": "growth"})["outputs"]
    mature = dcf.run(ENGINE, synthetic.ACV_CORE)["outputs"]
    unstated = {k: v for k, v in synthetic.ACV_CORE.items() if k != "company_class"}
    none = dcf.run(ENGINE, unstated)["outputs"]
    assert mature["value_per_share"] != pytest.approx(growth["value_per_share"])
    assert mature["cross_check_value"]["base"] == pytest.approx(growth["value_per_share"])
    assert growth["cross_check_value"]["base"] == pytest.approx(mature["value_per_share"])
    assert none["value_per_share"] == growth["value_per_share"]
    assert (none["class_check"], growth["class_check"]) == ("UNCLASSIFIED", "OK")
    assert mature["class_check"] == "REVIEW"  # it still grows faster than the economy can
    with pytest.raises(dcf.DcfError, match="financial engine"):
        dcf.run(ENGINE, {**synthetic.ACV_CORE, "company_class": "financial"})


def test_a_stored_exit_multiple_is_checked_and_its_run_keeps_its_value(store: KernelStore) -> None:
    before = dcf.fcff(synthetic.FCFF)["value_per_share"]
    stated = {**synthetic.FCFF, "company_class": "unclassified"}
    assert dcf.fcff(stated)["value_per_share"] == before
    store.add_series(
        [
            {
                "series_key": "price:ACME", "ticker": "ACME", "kind": "price",
                "observed_on": "2026-11-19", "value": 60.0, "unit": "USD", "currency": "USD",
                "publisher": "test", "detail_json": None, "captured_at": "2026-11-19T00:00:00Z",
                "supersedes_id": None,
            }
        ]
    )  # fmt: skip
    row = dcf.save(store, "ACME", "fcff", synthetic.FCFF, on="2026-11-19", source={})
    store.commit()
    detail = json.loads(row["detail_json"])
    kept = copy.deepcopy(detail)
    checks = dcf.terminal_checks(detail)
    assert detail == kept and checks is not None
    assert checks["assumed"] == {"ronic": 0.30, "long_run_g": 0.035, "fade_years": 10}

    # the implied growth, put back into Gordon at the end of the year, is the run's exit value
    (_, last), f = detail["outputs"]["rows"][-2:], synthetic.FCFF
    ebit = last["ebit"] - f["terminal_sbc_pct"] * last["revenue"]
    nopat, wacc = ebit * (1 - f["tax_rate"]), detail["outputs"]["wacc"]
    exit_value = f["exit_multiple"] * (ebit + last["da"])
    assert _gordon(nopat, checks["implied_g"], wacc, 0.30, False) == pytest.approx(exit_value)

    said = valuation.line(store, "ACME", dt.date(2026, 11, 20))
    assert f"growth for ever of {checks['implied_g'] * 100:.1f}% [s:" in said
    assert f"supports {checks['fade_low']:.1f}x [s:" in said
    rows = valuation.compute(store, "ACME", dt.date(2026, 11, 20)).rows
    assert rows["dcf_implied_g"]["value"] == pytest.approx(checks["implied_g"])
    assert rows["dcf"]["value"] == before
    after = dcf.latest(store, "ACME")
    assert after is not None and (after["id"], after["value"]) == (row["id"], before)


def test_a_run_with_no_exit_multiple_has_no_check() -> None:
    perpetual = dcf.run("fcff", {**synthetic.FCFF, "terminal_method": "Perpetuity"})
    assert dcf.terminal_checks(perpetual) is None
    assert dcf.terminal_checks(dcf.run("bank_excess_return", synthetic.BANK)) is None
    driver = dcf.terminal_checks(dcf.run(ENGINE, synthetic.ACV))
    assert driver is not None and driver["policy"] == "exit_multiple" and not driver["assumed"]


# --- the engine --------------------------------------------------------------------------------


def by_definition(i: Mapping[str, Any], case: str) -> dict[str, float]:
    """A case from the definitions: contracts, revenue, GAAP profit, owner cash, present value."""

    def at(key: str, year: int, default: float = 0.0) -> float:
        return float(i.get(f"{key}:{year}", i.get(key, default)))

    def lever(key: str, year: int) -> float:
        marks = [(y, float(i[f"{case}:{key}:y{y}"])) for y in (1, 2, 5, 10)]
        left = max(m for m in marks if m[0] <= year)
        right = min(m for m in marks if m[0] >= year)
        share = 0.0 if left == right else (year - left[0]) / (right[0] - left[0])
        return left[1] * (1 - share) + right[1] * share

    local = i["price"] / i.get("adr_ratio", 1.0) / i.get("fx_to_usd", 1.0)
    cap, debt = local * i["diluted_shares_m"], i["total_debt_m"]
    equity_cost = i["risk_free_rate"] + i["beta"] * i["equity_risk_premium"]
    debt_cost = i.get("cost_of_debt", 0.0) * (1 - i["long_run_tax_rate"])
    wacc = (cap * equity_cost + debt * debt_cost) / (cap + debt)

    core, extra = i["open:core_acv_m"], i.get("open:overlay_acv_m", 0.0)
    ppe, owed = i.get("open:ppe_m", 0.0), i.get("open:receivables_m", 0.0)
    deferred = i["open:deferred_revenue_m"]
    flows: list[float] = []
    revenues: list[float] = []
    profits: list[float] = []
    ebitda = 0.0
    for y in range(1, 11):
        opening = core + extra
        gone = core * (lever("lost_customers", y) + lever("contraction", y))
        core = core - gone + core * lever("expansion", y) + at("acquired_acv_pct", y) * opening
        new_extra = 0.0
        if i["overlay"]:
            new_extra = core * lever("overlay_penetration", y)
            new_extra *= lever("overlay_uplift", y) * lever("overlay_usage", y)
        extra_revenue = at("acv_to_revenue", y, 1.0) * (extra + new_extra) / 2
        extra = new_extra
        subscription = at("acv_to_revenue", y, 1.0) * (opening + core + extra) / 2
        services = subscription * at("services_pct", y)
        revenue = subscription + services
        gross = (subscription - extra_revenue) * lever("core_gross_margin", y)
        if i["overlay"]:
            gross += extra_revenue * lever("overlay_gross_margin", y)
        gross += services * at("services_gross_margin", y)
        costs = lever("sales_marketing", y) + lever("research_development", y)
        costs += lever("general_admin", y) + lever("sbc", y) + at("one_off_pct", y)
        depreciation = at("depreciation_rate", y) * ppe
        in_costs = at("depreciation_in_costs_pct", y, depreciation / revenue) * revenue
        profit = gross - costs * revenue - (depreciation - in_costs)  # GAAP but amortization
        ebit = profit - at("amortization_m", y)
        tax = max(ebit, 0.0) * at("tax_rate", y) * (1 - at("deferred_tax_share", y))
        capex = lever("capex", y) * revenue
        next_deferred = lever("deferred_revenue", y) * (core + extra)
        next_owed = at("receivables_pct", y) * revenue
        cash = profit - tax + depreciation - capex
        cash += next_deferred - deferred - at("acquired_deferred_revenue_m", y)
        cash -= next_owed - owed
        cash -= at("commission_pct", y) * (core + extra - opening)
        cash += at("other_operating_pct", y) * revenue
        ppe, deferred, owed = ppe + capex - depreciation, next_deferred, next_owed
        flows.append(cash)
        revenues.append(revenue)
        profits.append(profit)
        ebitda = profit + depreciation

    reported = sum(
        sign * i.get(f"ytd:{k}_m", 0.0)
        for k, sign in (("operating_cash_flow", 1), ("capex", -1), ("sbc", -1))
    )
    interest = i.get("ytd:interest_income_m", 0.0) - i.get("ytd:interest_expense_m", 0.0)
    flows[0] -= reported - interest * (1 - at("tax_rate", 1))
    now, end = i["valuation_date"], i["fiscal_year_end"]
    first = max(((i["balance_date"] + end) / 2 - now) / 365, 0.0)
    times = [first, *((end - now) / 365 + k - 0.5 for k in range(1, 10))]
    worth = sum(cash / (1 + wacc) ** t for cash, t in zip(flows, times, strict=True))

    nopat = profits[-1] * (1 - i["long_run_tax_rate"])
    ronic, long_run = i.get("ronic", 0.30), i.get("long_run_g", 0.035)
    exit_value = ebitda * i[f"{case}:exit_multiple"]
    if i.get("company_class") == "mature":
        worth += _gordon(nopat, long_run, wacc, ronic, True) / (1 + wacc) ** (times[-1] + 0.5)
    else:
        worth += exit_value / (1 + wacc) ** (times[-1] + 0.5)
    held = i["cash_m"] + i.get("strategic_investments_m", 0.0) - debt
    per_share = (worth + held) / i["diluted_shares_m"]

    low, high = -0.05, wacc - 1e-9  # Gordon rises with growth here: halve to the exit value
    for _ in range(200):
        mid = (low + high) / 2
        if _gordon(nopat, mid, wacc, ronic, True) < exit_value:
            low = mid
        else:
            high = mid
    return {
        "value": per_share * i.get("adr_ratio", 1.0) * i.get("fx_to_usd", 1.0),
        "wacc": wacc,
        "implied_g": low,
        "terminal_growth": revenues[-1] / revenues[-2] - 1,
    }


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("name", ACV)
def test_the_engine_values_a_case_as_its_definitions_do(name: str, case: str) -> None:
    got, want = dcf.run(ENGINE, SETS[name], full=False), by_definition(SETS[name], case)
    value = got["scenarios"][case]["value_per_share"]
    assert value == pytest.approx(want["value"], rel=1e-10)
    assert got["outputs"]["wacc"] == pytest.approx(want["wacc"], rel=1e-12)
    assert got["outputs"]["implied_g"][case] == pytest.approx(want["implied_g"], abs=1e-9)
    if case == "base":
        assert dcf_drivers.value(ENGINE, SETS[name]) == got["outputs"]["value_per_share"]
        growth = got["outputs"]["terminal_growth"]
        assert growth == pytest.approx(want["terminal_growth"], rel=1e-10)


def test_the_weighted_value_uses_the_weights_of_the_run() -> None:
    got = dcf.run(ENGINE, synthetic.ACV)
    cases = {c: got["scenarios"][c]["value_per_share"] for c in CASES}
    want = 0.3 * cases["bear"] + 0.4 * cases["base"] + 0.3 * cases["bull"]
    assert got["scenarios"]["expected"] == pytest.approx(want)
    assert cases["bear"] < cases["base"] < cases["bull"]


@pytest.mark.parametrize(
    "lever",
    [v for v in dcf_drivers.ARCHETYPES["acv"].levers if v.part != dcf_drivers.EXIT_Y5],
    ids=lambda v: v.key,
)
def test_each_lever_moves_value_the_way_it_says(lever: dcf_drivers.DriverLever) -> None:
    start = dcf_drivers.value(ENGINE, synthetic.ACV)
    step = 1.0 if lever.unit == "turns" else 0.01
    keys = [f"base:{lever.key}:y{a}" for a in lever.anchors] or [f"base:{lever.key}"]
    more = dcf_drivers.value(
        ENGINE, {**synthetic.ACV, **{k: synthetic.ACV[k] + step for k in keys}}
    )
    assert (more > start) == (lever.better == "up")


def test_only_the_case_that_is_edited_moves() -> None:
    moved = {**synthetic.ACV, "bear:expansion:y5": 0.2, "bear:exit_multiple": 9.0}
    before, after = (dcf_drivers.acv(i)["scenarios"] for i in (synthetic.ACV, moved))
    assert after["bear"] != before["bear"]
    assert (after["base"], after["bull"]) == (before["base"], before["bull"])


def test_figures_beside_the_value_do_not_leak_into_it() -> None:
    """Checks, buybacks, returns and guidance read the forecast; the value never reads them."""
    beside = {
        "ronic": 0.5, "long_run_g": 0.02, "fade_years": 20.0, "buyback_share": 0.9,
        "cash_yield": 0.08, "fixed_interest_m": 90.0, "floating_debt_rate": 0.2,
        "non_gaap_tax_rate": 0.4, "basic_shares_m": 90.0, "first_year_diluted_m": 120.0,
        "base:exit_fcf_multiple": 40.0, "base:buyback_price_growth": 0.5, "weight:bear": 0.9,
    }  # fmt: skip
    start = dcf_drivers.acv(synthetic.ACV)["scenarios"]
    for key, value in beside.items():
        assert dcf_drivers.acv({**synthetic.ACV, key: value})["scenarios"] == start, key


@pytest.mark.parametrize("share", [0.5, 1.0, 3.0])
def test_buybacks_stop_at_half_of_the_shares_and_keep_the_cash(share: float) -> None:
    """The bull case of these inputs once bought back more shares than exist (-5.2 million)."""
    held = {k: v for k, v in synthetic.ACV.items() if k not in ("adr_ratio", "fx_to_usd")}
    bull = {f"base:{k[5:]}": v for k, v in held.items() if k.startswith("bull:")}
    i = {**held, **bull, "buyback_share": share}
    out = dcf_drivers.acv(i)
    rows, half = out["rows"], i["basic_shares_m"] * dcf_drivers.SHARE_FLOOR
    assert min(r["shares"] for r in rows) == pytest.approx(half)
    rise, capped = 1 + i.get("base:buyback_price_growth", 0.0), 0
    for before, r in pairwise(rows):
        spent = (before["shares"] - r["shares"]) * i["price"] * rise ** (r["year"] - 1.5)
        repaid = i.get(f"floating_debt_repaid_m:{r['year']}", i.get("floating_debt_repaid_m", 0.0))
        assert r["cash"] == pytest.approx(before["cash"] + r["owner_fcf"] - spent - repaid)
        assert spent <= share * r["owner_fcf"] + 1e-6 and r["owner_fcf_per_share"] > 0
        capped += spent < share * r["owner_fcf"] - 1e-6
    assert capped  # the cap was at work
    assert out["scenarios"] == dcf_drivers.acv({**i, "buyback_share": 0.0})["scenarios"]


def test_stock_compensation_is_charged_once_and_guidance_bridges_to_gaap() -> None:
    out = dcf_drivers.acv(synthetic.ACV)
    for row in out["rows"]:
        bridge = row["ebit"] + row["sbc"] + row["one_offs"] + row["amortization"]
        assert bridge == pytest.approx(row["non_gaap_operating_income"])
        assert row["ebitda"] == pytest.approx(
            row["ebit"] + row["amortization"] + row["depreciation"]
        )
    first, said = out["rows"][0], out["guidance"]
    assert said["non_gaap_operating_margin"] - said["gaap_operating_margin"] == pytest.approx(
        (first["sbc"] + first["one_offs"] + first["amortization"]) / first["revenue"]
    )
    free = {**synthetic.ACV, **{f"base:sbc:y{y}": 0.0 for y in (1, 2, 5, 10)}}
    freed = dcf_drivers.acv(free)["rows"][4]
    tax = 1 - 0.24 * 0.9  # the stock cost comes back once, after tax
    gain = freed["owner_ufcf"] - out["rows"][4]["owner_ufcf"]
    assert gain == pytest.approx(out["rows"][4]["sbc"] * tax)


def test_an_overlay_that_nobody_buys_is_no_overlay() -> None:
    empty = {
        **synthetic.ACV,
        "open:overlay_acv_m": 0.0,
        **{f"{c}:overlay_penetration:y{y}": 0.0 for c in CASES for y in (1, 2, 5, 10)},
    }
    off = {k: v for k, v in empty.items() if "overlay_" not in k} | {"overlay": 0}
    assert dcf_drivers.acv(off)["scenarios"] == pytest.approx(dcf_drivers.acv(empty)["scenarios"])
    groups = {r["group"] for r in dcf_drivers.ranking(ENGINE, off)}
    assert "overlay" not in groups and "core_growth" in groups


def test_the_ranking_is_the_base_case_with_one_group_moved() -> None:
    i, ranked = synthetic.ACV, dcf.run(ENGINE, synthetic.ACV)["sensitivity"]
    assert [r["swing"] for r in ranked] == sorted((r["swing"] for r in ranked), reverse=True)
    exits = next(r for r in ranked if r["group"] == "exit_multiple")
    moved = dcf_drivers.value(ENGINE, {**i, "base:exit_multiple": i["bear:exit_multiple"]})
    assert exits["bear"] == pytest.approx(moved - dcf_drivers.value(ENGINE, i))
    assert all(r["bear"] <= 0 <= r["bull"] for r in ranked)


def test_the_reverse_dcf_prices_the_share() -> None:
    i = synthetic.ACV_CORE | {"company_class": "growth"}
    levers = {v["id"]: v for v in dcf.run(ENGINE, i)["levers"]}
    assert {v["status"] for v in levers.values()} == {"solved"}
    turns = levers["exit_multiple"]["implied_value"]
    assert dcf_drivers.value(ENGINE, {**i, "base:exit_multiple": turns}) == pytest.approx(
        i["price"], abs=0.01
    )
    shift = levers["core_expansion_shift"]["implied_value"]
    assert dcf_drivers.value(ENGINE, dcf_drivers.growth_lever(i, shift)) == pytest.approx(
        i["price"], abs=0.01
    )


@pytest.mark.parametrize(
    ("edit", "says"),
    [
        ({"open:core_acv_m": None}, "missing: open:core_acv_m"),
        ({"bull:sbc:y5": None}, "missing: bull:sbc:y5"),
        ({"cost_of_debt": None}, "missing: cost_of_debt"),
        ({"base:lost_customers:y1": 1.5}, "outside 0 to 1"),
        ({"diluted_shares_m": 0.0}, "diluted_shares_m must be positive"),
        ({"cash_m": -1.0}, "cash_m cannot be negative"),
        ({"overlay": 2}, "switch"),
        ({"overlay": 0}, "count it in the core"),
        ({"valuation_date": 700_000}, "must be in order"),
        ({"balance_date": 700_000}, "more than a year"),
        ({"company_class": "exciting"}, "unknown company_class"),
    ],
)
def test_a_bad_input_set_is_refused(edit: dict[str, Any], says: str) -> None:
    body = {k: v for k, v in {**synthetic.ACV, **edit}.items() if v is not None}
    with pytest.raises(dcf.DcfError, match=says):
        dcf.run(ENGINE, body)
