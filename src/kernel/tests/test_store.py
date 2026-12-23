"""Bulk alert dismissal in the store: every filter narrows, and no filter is refused."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from pathlib import Path

import pytest

from kernel.store import KernelStore

NOW = "2026-12-01T00:00:00+00:00"
TONE, ITEM = "disclosure:abnormal_tone_shift", "disclosure:item_removed"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    """ACME: 1 tone, 2 old item, 3 loop note. BETA: 4 tone, 5 old tone."""
    kernel = KernelStore.create(tmp_path / "k.db")
    kernel.begin()
    acme, beta = kernel.ensure_issuer("ACME"), kernel.ensure_issuer("BETA")
    today = dt.datetime.now(dt.UTC)
    kernel.insert_rows(
        "alerts",
        [
            {
                "id": ident,
                "issuer_id": issuer_id,
                "kind": kind,
                "body": f"Alert {ident}.",
                "created_at": (today - dt.timedelta(days=age)).isoformat(timespec="seconds"),
            }
            for ident, issuer_id, kind, age in (
                (1, acme, TONE, 1),
                (2, acme, ITEM, 100),
                (3, acme, "ops:readout_refused", 100),
                (4, beta, TONE, 1),
                (5, beta, TONE, 100),
            )
        ],
    )
    kernel.commit()
    yield kernel
    kernel.close()


def _open(store: KernelStore) -> set[int]:
    return {int(r["id"]) for r in store.alerts()}


def test_each_filter_and_their_combination_narrow_what_closes(store: KernelStore) -> None:
    assert store.resolve_alerts_bulk(NOW, ticker="BETA", kind=TONE, older_than_days=90) == 1
    assert _open(store) == {1, 2, 3, 4}
    assert store.resolve_alerts_bulk(NOW, older_than_days=90) == 1  # the loop's note stays open
    assert _open(store) == {1, 3, 4}
    assert store.resolve_alerts_bulk(NOW, issuer_id=store.issuer_id("ACME")) == 1
    assert _open(store) == {3, 4}
    assert store.resolve_alerts_bulk(NOW, kind=TONE) == 1
    assert store.resolve_alerts_bulk(NOW, alert_ids=[]) == 0
    assert store.resolve_alerts_bulk(NOW, alert_ids=[3, 5]) == 1  # 5 is closed already
    assert _open(store) == set()


def test_no_filter_an_unknown_name_and_a_bad_age_close_nothing(store: KernelStore) -> None:
    with pytest.raises(ValueError, match="name a ticker"):
        store.resolve_alerts_bulk(NOW)
    with pytest.raises(ValueError, match="unknown issuer"):
        store.resolve_alerts_bulk(NOW, ticker="ZZZZ")
    for age in (0, -1, 10**9):
        with pytest.raises(ValueError, match="alert age"):
            store.resolve_alerts_bulk(NOW, older_than_days=age)
    assert _open(store) == {1, 2, 3, 4, 5}
