"""``valuation.aligned_end``: a forward fiscal year on every day, with no New Year cliff."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from kernel import market, valuation
from kernel.store import KernelStore

NEW_YEAR = dt.date(2027, 1, 1)
DAY = dt.timedelta(days=1)


def _month_end(year: int, month: int) -> dt.date:
    return dt.date(year + month // 12, month % 12 + 1, 1) - DAY


def _published(first: dt.date) -> list[str]:
    """The two fiscal-year ends the kernel stores when Yahoo's ``0y`` ends on ``first``."""
    midnight = dt.datetime.combine(first, dt.time(), dt.UTC)
    ends = market.fiscal_year_ends(midnight.timestamp())
    return [ends["0y"], ends["+1y"]]


@pytest.mark.parametrize(
    ("ends", "aligned"),
    [
        pytest.param(["2026-12-31", "2027-12-31"], "2027-12-31", id="december"),
        pytest.param(["2027-01-31", "2028-01-31"], "2028-01-31", id="january"),
        pytest.param(["2027-03-31", "2028-03-31"], "2028-03-31", id="march"),
        pytest.param(["2027-05-31", "2028-05-31"], "2028-05-31", id="may"),
        pytest.param(["2027-06-30", "2028-06-30"], "2028-06-30", id="june-MSFT"),
        pytest.param(["2027-09-30", "2028-09-30"], "2027-09-30", id="september-QCOM"),
        pytest.param(["2026-11-01", "2027-11-01"], "2027-11-01", id="november-AVGO"),
    ],
)
def test_new_year_does_not_drop_or_move_the_aligned_year(ends: list[str], aligned: str) -> None:
    assert valuation.aligned_end(ends, NEW_YEAR - DAY) == aligned
    assert valuation.aligned_end(ends, NEW_YEAR) == aligned


@pytest.mark.parametrize("shift", [-6, -3, 0, 1, 3])
@pytest.mark.parametrize("month", range(1, 13))
def test_every_day_has_a_forward_year_when_two_are_published(month: int, shift: int) -> None:
    """Month-end years, and 52/53-week years that end a few days either side of it."""
    closes = [_month_end(year, month) + shift * DAY for year in range(2024, 2031)]
    day = dt.date(2026, 1, 1)
    while day <= dt.date(2028, 12, 31):
        upcoming = next(i for i, close in enumerate(closes) if close >= day)
        published = [_published(closes[upcoming])]
        # The closed year can stay ``0y`` until its results print, up to 90 days later.
        if (day - closes[upcoming - 1]).days <= 90:
            published.append(_published(closes[upcoming - 1]))
        for ends in published:
            end = valuation.aligned_end(ends, day)
            assert end is not None, (day, ends)
            assert 167 <= (dt.date.fromisoformat(end) - day).days <= 563, (day, ends)
        day += DAY


def test_mixed_year_ends_align_around_the_same_date() -> None:
    peers = {
        "META": ["2026-12-31", "2027-12-31"],
        "VEEV": ["2027-01-31", "2028-01-31"],
        "MSFT": ["2027-06-30", "2028-06-30"],
        "AVGO": ["2026-11-01", "2027-11-30"],
    }
    assert {t: valuation.aligned_end(ends, NEW_YEAR) for t, ends in peers.items()} == {
        "META": "2027-12-31",
        "VEEV": "2028-01-31",
        "MSFT": "2028-06-30",
        "AVGO": "2027-11-30",
    }


@pytest.mark.parametrize("lone", ["2026-12-31", "2027-03-31", "2028-12-31"])
def test_a_lone_elapsed_near_or_distant_year_is_not_aligned(lone: str) -> None:
    assert valuation.aligned_end([lone], NEW_YEAR) is None


def test_forward_pe_survives_new_year(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    base = {
        "ticker": "ACME",
        "observed_on": "2026-12-31",
        "unit": "per_share",
        "currency": "USD",
        "publisher": "yahoo_finance",
        "detail_json": None,
        "captured_at": "2026-12-31T00:00:00+00:00",
        "supersedes_id": None,
    }
    rows = [
        base | {"series_key": "price:ACME", "kind": "price", "period_end": None, "value": 100.0}
    ]
    for end, eps in (("2026-12-31", 4.0), ("2027-12-31", 5.0)):
        key = f"consensus:ACME:eps:{end}"
        rows.append(
            base | {"series_key": key, "kind": "consensus", "period_end": end, "value": eps}
        )
    store.add_series(rows)
    for day in (NEW_YEAR - DAY, NEW_YEAR):
        found, gap = valuation.forward(store, "ACME", day)
        assert gap is None
        assert found["forward_pe"]["value"] == 20.0
        assert found["forward_pe"]["period_end"] == "2027-12-31"
    store.close()
