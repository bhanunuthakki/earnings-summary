"""The DCF review latch: a value far from the price waits for the owner's sign-off, every reader
states or leaves out one that has none, and the overnight rebuild holds a value that a new rule
or a large change in the inputs moves. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import __main__ as cli
from kernel import artifacts, dcf, guards, loop, portfolio, reader, risk, valuation
from kernel.store import KernelStore
from kernel.tests.test_dcf_edges import (
    CASH,
    DEBT,
    REVENUE,
    _add,  # pyright: ignore[reportPrivateUsage]
    _reported,  # pyright: ignore[reportPrivateUsage]
)
from kernel.tests.test_k7 import seedable, series_row

ON = "2026-11-28"
TODAY = dt.date(2026, 11, 28)
SAID = "DCF not reviewed"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.insert_rows("issuers", [{"id": 1, "ticker": "ACME", "list_type": "portfolio"}])
    kernel.commit()
    yield kernel
    kernel.close()


def _price(
    store: KernelStore, value: float, day: str = ON, ticker: str = "ACME", money: str = "USD"
) -> None:
    row = series_row(f"price:{ticker}", value, day, "price")
    store.add_series([row | {"unit": money, "currency": money}])
    store.commit()


def _run(
    store: KernelStore, value: float, ticker: str = "ACME", bear: float = 50.0, day: str = ON
) -> sqlite3.Row:
    carried = {"value_per_share": value, "bear": bear, "bull": value * 1.2, "price": 100.0}
    row = dcf.save(store, ticker, "legacy_value", carried, on=day, source={})
    store.commit()
    return row


def _book(store: KernelStore, **weights: float) -> dict[str, dict[str, Any]]:
    for ticker in weights:
        store.ensure_issuer(ticker, list_type="portfolio")
    store.add_series([series_row(f"weight:{t}", w, ON, "weight") for t, w in weights.items()])
    store.commit()
    return portfolio.book(store, ON)["weights"]


# --- the state -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "state"),
    [(100.0, "ok"), (160.0, "ok"), (40.0, "ok"), (160.1, "unreviewed"), (39.9, "unreviewed")],
)
def test_a_value_over_60_percent_from_the_price_needs_a_sign_off(
    store: KernelStore, value: float, state: str
) -> None:
    row = _run(store, value)
    assert dcf.review_state(store, row, ON).state == "cannot_judge"  # no price is stored
    _price(store, 100.0)
    got = dcf.review_state(store, row, ON)
    assert got.state == state and got.gap == pytest.approx(value / 100 - 1)
    assert (got.note is None) == (state == "ok")


def test_a_sign_off_holds_for_its_run_until_the_gap_widens(store: KernelStore) -> None:
    row = _run(store, 200.0)
    _price(store, 100.0)
    seen = dcf.signoff(store, "acme", " long  runway ", on=ON)
    assert seen["status"] == "preview" and seen["state"] == "unreviewed"
    assert store.runs("dcf_signoff:ACME") == []  # a preview stores nothing
    signed = dcf.signoff(store, "ACME", "long  runway", on=ON, save_run=True)
    assert signed["state"] == "reviewed" and signed["reason"] == "long runway"
    assert signed["run"] == row["id"] and signed["gap"] == pytest.approx(1.0)
    assert dcf.review_state(store, row, ON).note is None
    # 200 / 95.3 is 109.9% above: within 10 points of the 100% signed. 200 / 95 is 110.5%.
    _price(store, 95.3, "2026-11-29")
    assert dcf.review_state(store, row, "2026-11-29").state == "reviewed"
    _price(store, 95.0, "2026-11-30")
    ended = dcf.review_state(store, row, "2026-11-30")
    assert ended.state == "unreviewed" and "ended when the gap widened" in ended.why
    _price(store, 700.0, "2026-12-01")  # now 71% below: narrower, but the other side of the price
    assert dcf.review_state(store, row, "2026-12-01").state == "unreviewed"
    _price(store, 100.0, "2026-12-02")
    assert dcf.review_state(store, row, "2026-12-02").state == "reviewed"
    other = _run(store, 200.5, day="2026-12-02")  # a new run needs its own sign-off
    assert dcf.review_state(store, other, "2026-12-02").state == "unreviewed"
    assert dcf.review_state(store, row, "2026-11-27").state == "cannot_judge"  # nor a later one


def test_a_sign_off_needs_a_run_a_reason_and_a_price(store: KernelStore) -> None:
    with pytest.raises(dcf.DcfError, match="no DCF stored"):
        dcf.signoff(store, "ACME", "why", on=ON, save_run=True)
    _run(store, 200.0)
    with pytest.raises(dcf.DcfError, match="no current price is stored"):
        dcf.signoff(store, "ACME", "why", on=ON, save_run=True)
    _price(store, 100.0)
    with pytest.raises(dcf.DcfError, match="needs a reason"):
        dcf.signoff(store, "ACME", "  ", on=ON, save_run=True)
    assert store.runs("dcf_signoff:ACME") == []


def test_the_signoff_verb_previews_until_save(
    tmp_path: Path, store: KernelStore, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(store, 200.0)
    _price(store, 100.0)
    args = ["dcf", "signoff", "--db", str(tmp_path / "k.db"), "--ticker", "ACME", "--as-of", ON,
            "--reason", "long runway"]  # fmt: skip
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "preview"
    assert store.runs("dcf_signoff:ACME") == []
    assert cli.main([*args, "--save"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "reviewed"
    assert len(store.runs("dcf_signoff:ACME")) == 1


@pytest.mark.parametrize(
    ("day", "money", "state", "words"),
    [
        ("2026-11-14", "USD", "ok", "above the price"),  # 14 days old: the last day it serves
        (
            "2026-11-13",
            "USD",
            "cannot_judge",
            "is of 2026-11-13, 15 days old; the limit is 14 days",
        ),
        (ON, "BRL", "cannot_judge", "the value is in USD and the latest price"),
        (ON, "BRL", "cannot_judge", "is in BRL, so the two cannot be compared"),
    ],
)
def test_an_old_price_or_one_in_another_currency_gives_a_reason_and_no_gap(
    store: KernelStore, tmp_path: Path, day: str, money: str, state: str, words: str
) -> None:
    row = _run(store, 120.0)
    _price(store, 100.0, day, money=money)
    got = dcf.review_state(store, row, ON)
    assert got.state == state and words in got.why
    assert (got.gap is None) == (got.price is None) == (state == "cannot_judge")
    v = valuation.compute(store, "ACME", TODAY)
    assert ("dcf_upside" in v.rows) == (state == "ok") and v.rows["dcf"]["id"] == row["id"]
    assert any(words in gap for gap in v.gaps) == (state == "cannot_judge")
    # Risk then compares with the price the run was made with, and names the run.
    flags = {"unreviewed": [], "cannot_judge": [] if state == "ok" else ["ACME"]}
    assert risk.dcf_flags(store, ["ACME"], ON) == flags
    up = risk.upside(store, "ACME", ON)
    assert up is not None and up["base_pct"] == pytest.approx(20.0)


@pytest.mark.parametrize("value", [63.90, 11.90])
def test_time_alone_never_releases_an_unreviewed_value(
    store: KernelStore, tmp_path: Path, value: float
) -> None:
    """Saved at 30.00 with a value 113% above it (or 60.3% below), and only the date moves."""
    carried = {"value_per_share": value, "bear": 25.0, "bull": 80.0, "price": 30.0}
    row = dcf.save(store, "ACME", "legacy_value", carried, on=ON, source={})
    _price(store, 30.0)
    for days in (0, dcf.PRICE_DAYS, dcf.PRICE_DAYS + 1, 200):
        day = TODAY + dt.timedelta(days=days)
        on = day.isoformat()
        got = dcf.review_state(store, row, on)
        assert got.state == "unreviewed", days
        assert (got.price is None) == (got.gap is None) == (days > dcf.PRICE_DAYS)
        assert risk.upside(store, "ACME", on) is None
        assert risk.dcf_flags(store, ["ACME"], on)["unreviewed"] == ["ACME"]
        found = guards.audit_all(store, ["ACME"], tmp_path)
        why = guards.naked(store, ["ACME"], tmp_path, found, today=day)["ACME"]
        assert f"the DCF is not reviewed [s:{row['id']}]" in why
    assert "200 days old; the limit is 14 days" in got.why and "it was made with" not in got.why


def test_the_last_price_and_the_run_s_own_each_hold_a_value_back(store: KernelStore) -> None:
    late = "2026-12-20"
    row = _run(store, 170.0)  # made at 100.00: 70% above
    _price(store, 130.0)  # 31% above the close, which was enough while that close was new
    assert dcf.review_state(store, row, ON).state == "ok"
    got = dcf.review_state(store, row, late)
    assert got.state == "unreviewed" and "70.0% above the price 100.00 it was made with" in got.why
    near = _run(store, 120.0, "BETA")  # 20% above its own price, 140% above the last close
    _price(store, 50.0, ticker="BETA")
    assert dcf.review_state(store, near, late).state == "unreviewed"
    calm = _run(store, 120.0, "GAMA")
    _price(store, 100.0, ticker="GAMA")
    assert dcf.review_state(store, calm, late).state == "cannot_judge"


def test_a_sign_off_outlives_the_price_it_was_made_at(store: KernelStore) -> None:
    late, row = "2026-12-20", _run(store, 200.0)
    _price(store, 100.0)
    dcf.signoff(store, "ACME", "long runway", on=ON, save_run=True)
    assert dcf.review_state(store, row, late).state == "cannot_judge"
    assert risk.upside(store, "ACME", late) is not None
    _price(store, 90.0, "2026-12-01")  # 122% above: the sign-off ended here, and stays ended
    assert dcf.review_state(store, row, late).state == "unreviewed"


def test_a_price_in_another_currency_releases_no_unreviewed_value(store: KernelStore) -> None:
    row = _run(store, 250.0, "MELI", bear=90.0)
    _price(store, 540.0, ticker="MELI", money="BRL")
    got = dcf.review_state(store, row, ON)
    assert got.state == "unreviewed" and "is in BRL" in got.why and got.gap is None
    assert risk.upside(store, "MELI", ON) is None
    stress = portfolio.latam_stress(store, {"MELI": 0.5, "SGOV": 0.5}, ON)
    assert stress is not None and "the DCF is not reviewed" in json.dumps(stress)


def test_a_price_in_another_currency_reaches_no_reader(store: KernelStore, tmp_path: Path) -> None:
    """540 reais is about 100 dollars: as dollars it would hide a DCF at 81% below the price."""
    _run(store, 100.0, "MELI", bear=90.0)
    _price(store, 540.0, ticker="MELI", money="BRL")
    stress = portfolio.latam_stress(store, {"MELI": 0.5, "SGOV": 0.5}, ON)
    assert stress is not None and "is in BRL" in json.dumps(stress)
    assert stress["book_return_pct"] == pytest.approx(0.5 * portfolio.LATAM["MELI"])
    up = risk.upside(store, "MELI", ON)
    assert (
        up is not None
        and up["base_pct"] == pytest.approx(0.0)
        and up["bear_pct"] == pytest.approx(-10)
    )
    with pytest.raises(dcf.DcfError, match="is in BRL"):
        dcf.signoff(store, "MELI", "why", on=ON, save_run=True)


# --- the readers -----------------------------------------------------------------------------


def test_the_section_and_the_evidence_state_the_review(store: KernelStore) -> None:
    _run(store, 250.0)
    bare = valuation.compute(store, "ACME", TODAY)  # no price: a warning, and the value stays
    assert bare.evidence()["dcf"]["review"].startswith("DCF not judged")
    section = valuation.line(store, "ACME", TODAY)
    assert "DCF not judged" in section and "250.00" in section
    assert artifacts.check(store, section, require_case=False)[0] == []
    _price(store, 100.0)
    v = valuation.compute(store, "ACME", TODAY)
    assert v.review is not None and v.review.startswith(SAID)
    noted = {name for name, row in v.evidence().items() if "review" in row}
    assert noted == {"dcf", "dcf_bear", "dcf_bull", "dcf_upside"}
    assert SAID in valuation.line(store, "ACME", TODAY)
    dcf.signoff(store, "ACME", "long runway", on=ON, save_run=True)
    v = valuation.compute(store, "ACME", TODAY)
    assert v.review is None and not any("review" in row for row in v.evidence().values())
    assert SAID not in valuation.line(store, "ACME", TODAY)


def test_the_dcf_panel_opens_with_the_state(store: KernelStore) -> None:
    _run(store, 250.0)
    assert "Review state: cannot judge" in reader.dcf_panel(store, "ACME")
    _price(store, 100.0, dt.date.today().isoformat())
    page = reader.dcf_panel(store, "ACME")
    assert "Review state: unreviewed" in page and "kernel dcf signoff" in page
    assert page.index("Review state") < page.index("legacy_value run")
    dcf.signoff(store, "ACME", "long runway", on=dt.date.today().isoformat(), save_run=True)
    page = reader.dcf_panel(store, "ACME")
    assert "Review state: reviewed" in page and "long runway" in page


def test_risk_totals_leave_out_an_unreviewed_dcf_and_name_it(
    store: KernelStore, tmp_path: Path
) -> None:
    rows = _book(store, ACME=0.3, BETA=0.3, GAMA=0.2, SGOV=0.2)
    for ticker, value in (("ACME", 250.0), ("BETA", 120.0), ("GAMA", 250.0)):
        _run(store, value, ticker)
    _price(store, 100.0)
    _price(store, 100.0, ticker="BETA")  # GAMA has no stored price: a warning only
    flags = {"unreviewed": ["ACME"], "cannot_judge": ["GAMA"]}
    assert risk.dcf_flags(store, rows, ON) == flags
    assert risk.upside(store, "ACME", ON) is None and risk.upside(store, "GAMA", ON) is not None
    active = risk.margin_of_safety(store, rows, ON)["active"]
    assert set(active["names"]) == {"BETA", "GAMA"} and active["dcf_flags"] == flags
    assert risk.rotation(store, rows, ON, tmp_path)["dcf_flags"] == flags
    dur = risk.duration(store, rows, ON)
    by = {r["ticker"]: r for r in dur["rows"]}
    assert by["ACME"]["dcf_unreviewed"] and by["ACME"]["bear_pct"] is None
    assert by["GAMA"]["bear_pct"] == pytest.approx(-50.0) and not by["GAMA"]["dcf_unreviewed"]
    groups = risk.clusters(store, rows, ON, tmp_path)
    assert [t for g in groups for t in g["unreviewed"]] == ["ACME"]
    told = {f["id"]: f for f in risk.stresses(rows, {"cash": 20.0}, dur, groups, [], {"scenarios": []})["forward"]}  # fmt: skip
    assert "proxy for ACME (DCF not reviewed)" in told["all_bear_floor"]["basis"]
    assert "ACME left out (DCF not reviewed)" in told["top3_active_bear"]["basis"]
    assert told["top3_active_bear"]["nav_pct"] == pytest.approx(-25.0)  # BETA and GAMA only
    held = {h["ticker"]: h for h in risk.triage(store, rows, ON, root=None, share={}, dur=dur)}
    assert SAID in held["ACME"]["reasons"] and held["ACME"]["priced_in"] is None
    assert SAID not in held["GAMA"]["reasons"]
    for ticker in ("ACME", "BETA"):  # the page reads today's clock
        _price(store, 100.0, dt.date.today().isoformat(), ticker)
    page = reader.risk_page(store, tmp_path, {})
    assert "Left out, DCF not reviewed: ACME." in page
    assert "Warning, no current price to judge the DCF" in page and "GAMA." in page
    dcf.signoff(store, "ACME", "long runway", on=ON, save_run=True)
    assert risk.upside(store, "ACME", ON) is not None
    assert risk.dcf_flags(store, rows, ON)["unreviewed"] == []


def test_the_latam_stress_falls_back_for_an_unreviewed_dcf(store: KernelStore) -> None:
    _run(store, 250.0, "MELI", bear=40.0)
    _price(store, 100.0, ticker="MELI")
    got = portfolio.latam_stress(store, {"MELI": 0.5, "SGOV": 0.5}, ON)
    assert got is not None and "the DCF is not reviewed" in json.dumps(got)
    assert got["book_return_pct"] == pytest.approx(0.5 * portfolio.LATAM["MELI"])
    dcf.signoff(store, "MELI", "long runway", on=ON, save_run=True)
    got = portfolio.latam_stress(store, {"MELI": 0.5, "SGOV": 0.5}, ON)
    assert got is not None and got["book_return_pct"] == pytest.approx(-30.0)


def test_an_unreviewed_dcf_gives_no_realistic_bear(store: KernelStore, tmp_path: Path) -> None:
    row = _run(store, 250.0)

    def why() -> str:
        found = guards.audit_all(store, ["ACME"], tmp_path)
        return guards.naked(store, ["ACME"], tmp_path, found, today=TODAY)["ACME"]

    assert "DCF" not in why()  # no price to judge by: the run's own price still serves
    _price(store, 100.0)
    assert f"the DCF is not reviewed [s:{row['id']}]" in why()
    dcf.signoff(store, "ACME", "long runway", on=ON, save_run=True)
    assert "DCF" not in why()


# --- the overnight hold ----------------------------------------------------------------------


def _printed(store: KernelStore, debt: float, **save: Any) -> sqlite3.Row:
    """A seeded run of 2026-11-20 with debt of 3bn, then a quarter with ``debt`` filed later."""
    seedable(store, "ACME", 1, 2_400e6)
    _price(store, 60.0, "2026-11-19")
    first = dcf.new(store, "ACME", on="2026-11-20")
    assert not isinstance(first, dict)
    if save:
        detail = json.loads(first["detail_json"])
        first = dcf.save(store, "ACME", "fcff", detail["inputs"], on="2026-11-21",
                         source=detail["source"], **save)  # fmt: skip
    store.insert_rows(
        "documents",
        [{"id": 9, "issuer_id": 1, "kind": "sec_quarterly_report", "source": "sec_edgar",
          "period_end": END, "filed_at": "2026-11-25T21:00:00+00:00"}],
    )  # fmt: skip
    store.commit()
    quarter = [_reported(k, "Q3", END, v) for k, v in ((REVENUE, 3e9), (CASH, 2e9), (DEBT, debt))]
    _add(store, *(r | {"document_id": 9} for r in quarter))
    return first


END = "2026-09-30"


def test_the_loop_holds_a_rebuild_that_moves_the_value_over_10_percent(store: KernelStore) -> None:
    first = _printed(store, 18e9)
    got = loop.dcf_after_print(store, ["ACME"], TODAY)
    held = got["needs_review"]["ACME"]
    new = dcf.rebuild(store, "ACME", on=TODAY.isoformat(), preview=True)
    assert isinstance(new, dict)
    assert got["rebuilt"] == {} and held.startswith("held, not saved: old value ")
    assert f"{first['value']:,.2f} [s:{first['id']}]" in held
    assert f"new value {new['scenarios']['base']['value_per_share']:,.2f}" in held
    assert "cause: total_debt_m 3,000 to 18,000 (" in held
    latest = dcf.latest(store, "ACME")
    assert latest is not None and latest["id"] == first["id"] and not store.in_transaction


def test_the_loop_saves_a_small_change_and_ignores_a_price_move(store: KernelStore) -> None:
    first = _printed(store, 3.1e9)
    _price(store, 5.0)  # the price input alone moves the value over 10%
    new = dcf.rebuild(store, "ACME", on=ON, preview=True)
    assert isinstance(new, dict)
    assert new["scenarios"]["base"]["value_per_share"] > 1.1 * first["value"]
    got = loop.dcf_after_print(store, ["ACME"], TODAY)
    assert got["needs_review"] == {} and list(got["rebuilt"]) == ["ACME"]
    latest = dcf.latest(store, "ACME")
    assert latest is not None and latest["id"] != first["id"]


def test_the_loop_holds_any_rebuild_under_a_new_rule(
    store: KernelStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dcf, "RULES", {1: "the first rules", 2: "debt counts bills"})
    first = _printed(store, 3.1e9, rules=1)
    held = loop.dcf_after_print(store, ["ACME"], TODAY)["needs_review"]["ACME"]
    assert "cause: new calculation rule (debt counts bills)" in held
    changed = dcf.edit(store, "ACME", {"tax_rate": "0.22"}, on="2026-11-22")
    assert not isinstance(changed, dict)
    assert json.loads(changed["detail_json"])["rules"] == 1  # an edit reads no fact again
    new = dcf.rebuild(store, "ACME", on=TODAY.isoformat())  # the owner's own rebuild accepts it
    assert not isinstance(new, dict)
    assert json.loads(new["detail_json"])["rules"] == 2 and new["id"] != first["id"]
    assert dcf.hold(new, new) is None


def test_a_hold_names_the_command_that_accepts_it(
    store: KernelStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A value outside half to twice the old one is refused by a plain rebuild, so the hold must
    name the flag; a smaller move needs none."""
    _printed(store, 45e9)
    held = loop.dcf_after_print(store, ["ACME"], TODAY)["needs_review"]["ACME"]
    verb = ["dcf", "rebuild", "--db", str(tmp_path / "k.db"), "--ticker", "ACME", "--as-of", ON]
    told = held.partition("To accept it, run kernel ")[2]
    assert told.startswith("dcf rebuild --allow-jump (")
    before = dcf.latest(store, "ACME")
    assert cli.main(verb) != 0
    assert "rebuild with --allow-jump" in capsys.readouterr().err
    assert dcf.latest(store, "ACME") == before
    assert cli.main([*verb, "--allow-jump"]) == 0
    after = dcf.latest(store, "ACME")
    assert before is not None and after is not None and after["id"] != before["id"]
    capsys.readouterr()
    assert cli.main([*verb[:1], "refresh", *verb[2:], "--allow-jump"]) == 2
    assert "is for dcf rebuild only" in capsys.readouterr().err


def test_a_hold_of_a_smaller_move_names_the_plain_command(store: KernelStore) -> None:
    _printed(store, 18e9)
    held = loop.dcf_after_print(store, ["ACME"], TODAY)["needs_review"]["ACME"]
    assert held.endswith("To accept it, run kernel dcf rebuild")
    assert not isinstance(dcf.rebuild(store, "ACME", on=TODAY.isoformat()), dict)
