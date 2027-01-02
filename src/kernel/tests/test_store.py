"""Store reads and writes: bulk alert dismissal, which dates are an issuer's quarters, schema v9 and
the reads it serves."""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from kernel import facts
from kernel import store as kernel_store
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


def test_begin_takes_the_write_lock_so_a_read_then_a_write_never_races(store: KernelStore) -> None:
    other = KernelStore.open(store.path)
    other.conn.execute("PRAGMA busy_timeout = 0")
    store.begin()
    assert len(_open(store)) == 5  # only a read so far, and no other writer can get between
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        other.begin()
    assert store.resolve_alerts_bulk(NOW, alert_ids=[1]) == 1
    store.commit()
    other.close()


# --- the issuer's quarters ------------------------------------------------------------------------


def _fact(store: KernelStore, end: str, metric: str = "fin:revenue") -> int:
    store.ensure_metrics([{"key": metric, "family": "financial", "label": metric}])
    row = {"issuer_id": 1, "metric_key": metric, "period_end": end, "period_type": "Q3"}
    fact_id = store.insert_one("facts", row | {"kind": "reported", "status": "admitted"})
    store.commit()
    return fact_id


def test_a_date_that_has_not_come_is_no_quarter_end(store: KernelStore) -> None:
    for end in ("2026-10-31", "2027-01-31"):  # a release table's rows: ``period_start`` is NULL
        _fact(store, end)
    assert store.quarter_ends(1, "2026-12-24") == [("2026-10-31", 1)]
    assert store.quarter_ends(1, "2027-01-31") == [("2027-01-31", 1), ("2026-10-31", 1)]
    today = dt.datetime.now(dt.UTC).date()
    _fact(store, (today + dt.timedelta(days=30)).isoformat())
    assert all(end <= today.isoformat() for end, _ in store.quarter_ends(1))
    assert store.fiscal_ends(1) == tuple(store.quarter_ends(1))


def test_a_rejected_fact_is_no_quarter_end_until_the_owner_clears_it(store: KernelStore) -> None:
    kept, wrong = _fact(store, "2026-06-30"), _fact(store, "2026-09-30")
    both = [("2026-09-30", 1), ("2026-06-30", 1)]
    # A carried record names no fact, and a pick is not a rejection.
    for payload in (None, "not json", "[]"):
        store.insert_one(
            "fact_decisions", {"issuer_id": 1, "action": "reject", "payload_json": payload}
        )
    store.commit()
    facts.override(store, kept, "pick", "the filing")
    assert store.quarter_ends(1) == both
    facts.override(store, wrong, "reject", "guidance, not a result")
    assert store.quarter_ends(1) == both[1:] and store.fiscal_ends(1) == (both[1],)
    facts.override(store, wrong, "clear", "it was right")
    assert store.quarter_ends(1) == both


def test_the_share_count_on_a_cover_is_no_quarter_end(store: KernelStore) -> None:
    shares = "fin:common_shares_outstanding"
    for end, metric in (
        ("2026-11-30", "fin:revenue"),
        ("2026-11-30", shares),
        ("2026-12-10", shares),
    ):
        _fact(store, end, metric)
    assert store.quarter_ends(1, "2026-12-24") == [("2026-11-30", 1)]


def test_two_judged_dates_of_one_quarter_are_listed_once(store: KernelStore) -> None:
    def judged(end: str, *lines: str, status: str = "met") -> None:
        for line in lines:
            store.put_thesis_check(
                {"issuer_id": 1, "period_end": end, "line_key": line, "status": status}
                | {"checked_at": NOW}
            )
        store.commit()

    judged("2026-09-27", "a", "b")
    judged("2026-09-30", "a")
    judged("2026-06-28", "a")
    judged("2026-06-30", "a", "b", status="cannot_judge")
    assert store.thesis_periods(1) == ["2026-09-27", "2026-06-28"]  # the most verdicts
    _fact(store, "2026-09-30")
    _fact(store, "2026-06-30")  # the facts' own date, but nothing was judged there
    assert store.thesis_periods(1) == ["2026-09-30", "2026-06-28"]


# --- schema v9/v10 and the reads they serve ------------------------------------------------------

V9 = {"documents_accession", "documents_url", "facts_document", "runs_job"}
V10 = {
    "guidance",
    "guidance_lookup",
    "guidance_made",
    "guidance_values_immutable",
    "guidance_never_deleted",
}


def _version_nine(path: Path) -> None:
    KernelStore.create(path).close()
    conn = sqlite3.connect(path)
    conn.executescript("DROP TABLE guidance; PRAGMA user_version = 9;")
    conn.close()


def _version_eight(path: Path) -> None:
    _version_nine(path)
    conn = sqlite3.connect(path)
    conn.executescript("".join(f"DROP INDEX {name};" for name in V9) + "PRAGMA user_version = 8;")
    conn.close()


def _schema(path: Path) -> set[tuple[str, str]]:
    conn = sqlite3.connect(path)
    try:
        return set(conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    finally:
        conn.close()


def test_v9_adds_the_look_up_indexes_to_a_v8_file_once(tmp_path: Path) -> None:
    fresh, old = tmp_path / "fresh.db", tmp_path / "old.db"
    KernelStore.create(fresh).close()
    _version_eight(old)
    assert {name for name, _ in _schema(fresh) - _schema(old)} == V9 | V10
    conn = sqlite3.connect(old)
    conn.execute("INSERT INTO issuers (ticker) VALUES ('ACME')")
    conn.execute("INSERT INTO documents (issuer_id, accession, url) VALUES (1, '0-1', 'u')")
    conn.commit()
    conn.close()
    with pytest.raises(kernel_store.SchemaVersionError, match="kernel migrate"):
        KernelStore.open(old)
    assert kernel_store.migrate(old) == [9, 10] and kernel_store.migrate(old) == []
    for _ in range(2):  # a file opened again is as it was
        kernel = KernelStore.open(old)
        assert kernel.version == kernel_store.SCHEMA_VERSION == 10
        assert kernel.document_by_accession("0-1") is not None and kernel.check() == []
        kernel.close()
        assert _schema(old) == _schema(fresh)


def test_v10_adds_guidance_table_and_backfills_admitted_claims(tmp_path: Path) -> None:
    fresh, old = tmp_path / "fresh10.db", tmp_path / "old9.db"
    KernelStore.create(fresh).close()
    _version_nine(old)
    assert {name for name, _ in _schema(fresh) - _schema(old)} == V10
    conn = sqlite3.connect(old)
    conn.execute("INSERT INTO issuers (id, ticker) VALUES (1, 'ACME')")
    conn.execute(
        "INSERT INTO metrics (key, family, label) VALUES ('claim:fin:revenue', 'kpi', 'g')"
    )
    conn.execute(
        "INSERT INTO facts (id, issuer_id, metric_key, period_end, dims_json, value, text_value, "
        "unit, basis, raw_value_text, excerpt, speaker, kind, captured_at, status) VALUES ("
        "10, 1, 'claim:fin:revenue', '2026-12-31', "
        '\'{"made":"2026-09-30","span":"quarter","segment":"Cloud"}\', '
        '12000000000, \'{"comparator":"range","low":12000000000,"high":12500000000,"span":"quarter"}\', '
        "'USD', 'non_gaap', 'Cloud revenue $12.0B to $12.5B in constant currency', "
        "'Cloud revenue $12.0B to $12.5B in constant currency', 'CFO', 'management_claim', "
        "'2026-10-25T12:00:00Z', 'admitted')"
    )
    conn.commit()
    conn.close()
    assert kernel_store.migrate(old) == [10] and kernel_store.migrate(old) == []
    assert _schema(old) == _schema(fresh)
    kernel = KernelStore.open(old)
    try:
        rows = kernel.guidance_rows(1, status="active")
        assert len(rows) == 1
        row = rows[0]
        assert row["metric_key"] == "fin:revenue"
        assert row["segment_dim"] == "Cloud"
        assert row["made_period_end"] == "2026-09-30"
        assert row["target_period_end"] == "2026-12-31"
        assert row["accounting_basis"] == "non_gaap"
        assert row["fx_basis"] == "constant_currency"
        assert row["fact_id"] == 10
        assert row["low"] == 12000000000.0 and row["high"] == 12500000000.0
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            kernel.conn.execute("UPDATE guidance SET low = 1.0 WHERE id = ?", (row["id"],))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            kernel.conn.execute("DELETE FROM guidance WHERE id = ?", (row["id"],))
    finally:
        kernel.close()


def _plans(store: KernelStore, read: Callable[[], object]) -> list[str]:
    """The query plan of each statement ``read`` runs."""
    ran: list[str] = []
    store.conn.set_trace_callback(ran.append)
    read()
    store.conn.set_trace_callback(None)
    assert ran
    return [
        " | ".join(str(row["detail"]) for row in store.conn.execute(f"EXPLAIN QUERY PLAN {sql}"))
        for sql in ran
    ]


def test_look_ups_by_document_accession_url_and_job_use_their_index(store: KernelStore) -> None:
    reads: tuple[tuple[str, Callable[[], object]], ...] = (
        ("facts_document (document_id=?)", lambda: store.fact_count(1, "xbrl")),
        ("facts_document (document_id=?)", lambda: store.document_metric_keys(1)),
        ("facts_document (document_id=?)", lambda: store.has_reported_facts(1)),
        ("facts_document (document_id=?)", lambda: store.document_lines(1)),
        ("documents_accession (accession=?)", lambda: store.document_by_accession("0-1")),
        ("documents_url (url=?)", lambda: store.document_by_url("https://x.example/a")),
        ("runs_job (job=?)", lambda: store.last_run("roster")),
        ("runs_job (job=?)", lambda: store.last_detail("roster")),
        ("runs_job (job=?)", lambda: store.runs("roster")),
    )
    for index, read in reads:
        for plan in _plans(store, read):
            assert index in plan and "facts_status" not in plan, plan
            assert "SCAN facts" not in plan and "SCAN runs" not in plan, plan
