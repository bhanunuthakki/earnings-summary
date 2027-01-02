"""Schema migrations, backup and restore, and the doctor (no network, no model call)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from kernel import __main__ as cli
from kernel import acquire, ir_docs, llm, offsite, protect
from kernel import store as kernel_store
from kernel.store import KernelStore


def _columns(path: Path) -> dict[str, list[tuple[str, str]]]:
    conn = sqlite3.connect(path)
    tables = [
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
    ]
    out = {
        t: [(str(r[1]), str(r[2])) for r in conn.execute(f'PRAGMA table_info("{t}")')]
        for t in tables
    }
    conn.close()
    return out


def _indexes(path: Path) -> dict[str, tuple[str, int, list[str]]]:
    """Every named index: its table, whether it is unique, and its columns."""
    conn = sqlite3.connect(path)
    out: dict[str, tuple[str, int, list[str]]] = {}
    for table in _columns(path):
        for row in conn.execute(f'PRAGMA index_list("{table}")').fetchall():
            columns = [str(c[2]) for c in conn.execute(f'PRAGMA index_info("{row[1]}")')]
            out[str(row[1])] = (table, int(row[2]), columns)
    conn.close()
    return out


def _version_one(path: Path) -> None:
    """Turn a new file back into schema version 1, as the host database was."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, called_at TEXT NOT NULL);"
        "DROP INDEX artifacts_unique_input;"
        "DROP INDEX thesis_checks_unique_slot;"
        "ALTER TABLE thesis_checks DROP COLUMN period_end;"
        "ALTER TABLE thesis_checks DROP COLUMN period_type;"
        "ALTER TABLE thesis_checks DROP COLUMN value;"
        "ALTER TABLE thesis_checks DROP COLUMN thesis_sha256;"
        "ALTER TABLE thesis_checks DROP COLUMN unit;"
        "ALTER TABLE thesis_checks DROP COLUMN threshold;"
        "ALTER TABLE thesis_checks DROP COLUMN comparator;"
        "ALTER TABLE thesis_checks DROP COLUMN soft;"
        "DROP TABLE owner_lists;"
        "DROP TABLE decisions;"
        "ALTER TABLE journal DROP COLUMN status;"
        "ALTER TABLE journal DROP COLUMN updated_at;"
        "ALTER TABLE journal DROP COLUMN ref_id;"
        "ALTER TABLE journal DROP COLUMN detail_json;"
        "ALTER TABLE journal DROP COLUMN author;"
        "PRAGMA user_version = 1;"
    )
    conn.close()


def test_migrations_bring_version_one_to_the_new_schema(tmp_path: Path) -> None:
    fresh, old = tmp_path / "fresh.db", tmp_path / "old.db"
    KernelStore.create(fresh).close()
    KernelStore.create(old).close()
    _version_one(old)
    with pytest.raises(kernel_store.SchemaVersionError, match="kernel migrate"):
        KernelStore.open(old)
    assert kernel_store.migrate(old) == [2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert _columns(old) == _columns(fresh)
    assert _indexes(old) == _indexes(fresh)
    KernelStore.open(old).close()
    assert kernel_store.migrate(old) == []


def test_v6_keeps_stored_closes_and_adds_dividend_columns(tmp_path: Path) -> None:
    """A version 5 file with closes moves to v6 through ``kernel migrate``: the closes stay,
    the new columns are empty until the next price sync backfills them."""
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    conn = sqlite3.connect(db)
    conn.executescript(
        "DROP TABLE decisions;\n" + kernel_store.MIGRATIONS[5] + ";\nPRAGMA user_version = 5;"
    )  # v5 series
    conn.execute(
        "INSERT INTO series (series_key, ticker, kind, observed_on, value, publisher, captured_at)"
        " VALUES ('price:AAA', 'AAA', 'price', '2026-11-27', 10.0, 'yahoo_finance', 't')"
    )
    conn.commit()
    conn.close()
    assert "dividend" not in dict(_columns(db)["series"])
    assert cli.main(["migrate", "--db", str(db), "--backup-to", str(tmp_path / "b")]) == 0
    store = KernelStore.open(db)
    row = store.series("price:AAA")[0]
    assert (row["value"], row["dividend"], row["adj_close"]) == (10.0, None, None)
    store.close()


def test_unknown_version_is_refused_and_the_loop_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "k.db"
    KernelStore.create(db).close()
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(kernel_store.SchemaVersionError, match="unknown to this code"):
        kernel_store.migrate(db)
    assert cli.main(["loop", "--db", str(db), "--since", "2026-06-30", "--no-llm", "--no-sec"]) == 3
    assert "schema version 99" in capsys.readouterr().err


def _filled(tmp_path: Path) -> KernelStore:
    store = KernelStore.create(tmp_path / "live" / "k.db")
    store.begin()
    acquire.store_bytes(
        store,
        ticker="ACME",
        source="ir_doc",
        kind="ir_press_release",
        url="https://ir.acme/q3.html",
        content=b"<html><p>Revenue grew 22% to $120.</p></html>",
        period_end="2026-09-30",
        filed_at="2026-10-29T20:05:00+00:00",
    )
    store.commit()
    return store


def test_backup_restores_with_equal_counts_and_blobs(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    made = protect.backup(store, tmp_path / "backups", now=dt.datetime(2026, 11, 29, tzinfo=dt.UTC))
    assert made["integrity"] == [] and made["blobs"] == 1
    target = tmp_path / "restored" / "k.db"
    done = protect.restore(Path(made["backup"]), target)
    assert done["ok"], done["problems"]
    assert done["counts"] == store.counts()
    with pytest.raises(FileExistsError):
        protect.restore(Path(made["backup"]), target)
    restored = KernelStore.open(target)
    blob = restored.blob(restored.blob_hashes()[0])
    blob.write_bytes(b"tampered")
    assert protect.blob_problems(restored)["hash_mismatch"] == [blob.name]
    restored.close()
    store.close()


def test_counts_cover_every_table_and_a_backup_is_one_file_of_a_wal_database(
    tmp_path: Path,
) -> None:
    store = _filled(tmp_path)
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert int(store.conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 30_000
    names = {
        str(r[0])
        for r in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%fts%'"
        )
    }
    assert set(store.counts()) == names and {"journal", "settings", "metrics"} <= names
    store.begin()
    store.insert_one("settings", {"key": "k", "value_json": "1"})
    store.commit()
    made = protect.backup(store, tmp_path / "backups")
    backup = Path(made["backup"])
    assert made["counts"]["settings"] == 1
    assert not backup.with_name(backup.name + "-wal").exists()
    conn = sqlite3.connect(backup)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    conn.execute("DELETE FROM settings")  # a restore that lost a small table fails
    conn.commit()
    conn.close()
    manifest = backup.with_suffix(".json")
    recorded = json.loads(manifest.read_text())
    recorded["db_sha256"] = hashlib.sha256(backup.read_bytes()).hexdigest()
    recorded["counts"]["settings"] = 1
    manifest.write_text(json.dumps(recorded))
    done = protect.restore(backup, tmp_path / "r.db")
    assert not done["ok"] and "counts differ" in done["problems"][0]
    store.close()


def test_the_doctor_reports_stale_series_and_daily_duties(tmp_path: Path) -> None:
    store = KernelStore.create(tmp_path / "k.db")
    clock = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.UTC)
    assert protect.freshness(store, clock)[1] == []  # a new database is not failed
    store.begin()
    store.insert_one("runs", {"job": "earnings_loop", "started_at": "2026-12-02T09:20:00+00:00",
                              "status": "ok"})  # fmt: skip
    store.commit()
    assert protect.freshness(store, clock)[1] == [
        "no closes series stored",
        "no macro series stored",
        "no book series stored",
        "no daily-duty pass recorded",
    ]
    rows = [
        {
            "series_key": key,
            "ticker": "X",
            "kind": "price",
            "observed_on": day,
            "value": 1.0,
            "publisher": "test",
            "captured_at": "2026-12-02T00:00:00+00:00",
        }
        for key, day in (
            ("price:SPY", "2026-12-01"),
            ("macro:dgs10", "2026-11-20"),
            ("book:hhi", "2026-12-02"),
        )
    ]
    store.add_series(rows)
    store.begin()
    store.insert_one("runs", {"job": "daily_duties", "started_at": "2026-11-30T09:20:00+00:00",
                              "status": "ok"})  # fmt: skip
    store.commit()
    shown, problems = protect.freshness(store, clock)
    assert shown["newest"] == {"closes": "2026-12-01", "macro": "2026-11-20", "book": "2026-12-02"}
    assert problems == [
        "macro series stale: newest 2026-11-20",
        "daily duties stale: last 2026-11-30T09:20:00+00:00",
    ]
    report = protect.doctor(store, since="2026-06-30", now=clock, cli=False)
    assert not report["ok"] and report["freshness"]["newest"]["book"] == "2026-12-02"
    store.close()


def test_doctor_reports_an_overdue_readout(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    store.begin()
    store.ensure_issuer("ACME", list_type="portfolio")
    store.commit()
    early = protect.doctor(
        store, since="2026-06-30", now=dt.datetime(2026, 10, 30, tzinfo=dt.UTC), cli=False
    )
    assert early["ok"] and early["overdue"] == []
    late = protect.doctor(
        store, since="2026-06-30", now=dt.datetime(2026, 10, 30, 3, tzinfo=dt.UTC), cli=False
    )
    assert not late["ok"] and late["problems"] == ["readout overdue: ACME 2026-09-30"]
    detail = {"ticker": "ACME", "period_end": "2026-09-30", "failures": [{"figure": "$7"}]}
    store.begin()
    store.insert_one("runs", {"job": "readout", "started_at": "2026-10-30T01:00:00+00:00",
                              "status": "refused", "detail_json": json.dumps(detail)})  # fmt: skip
    store.commit()
    stuck = protect.doctor(
        store, since="2026-06-30", now=dt.datetime(2026, 10, 30, tzinfo=dt.UTC), cli=False
    )
    assert stuck["problems"] == ["readout refused: ACME 2026-09-30 (1 gate failures)"]
    store.close()


def test_doctor_names_decks_that_wait_for_a_look_in_the_owners_browser(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    store.begin()
    acquire.store_bytes(store, ticker="ACME", source="sec_edgar", kind=acquire.EARNINGS_KIND,
                        url="https://www.sec.gov/r.htm", content=b"<p>Q3</p>",
                        period_end="2026-09-30", filed_at="2026-10-29T20:00:00+00:00")  # fmt: skip
    store.set_portfolio(["ACME"])
    store.commit()

    def slides(day: int) -> list[str]:
        clock = dt.datetime(2026, 11, day, tzinfo=dt.UTC)
        got = protect.doctor(store, since="2026-09-30", now=clock, cli=False)["problems"]
        return [p for p in got if "slide" in p]

    assert slides(1) == []  # decks are listed late: the first days are no problem
    assert slides(3) == ["slide decks to look up in Chrome: ACME"]
    ir_docs.add(store, [{"ticker": "ACME", "quarter": "Q3 2026", "url": None}], since="2026-09-30")
    assert slides(3) == []
    store.close()


def _sent(folder: Path, when: dt.datetime) -> None:
    verdict = {"ok": True, "created_at": when.isoformat(timespec="seconds")}
    (folder / offsite.RECORD).write_text(json.dumps(verdict), encoding="utf-8")


def test_daily_backups_are_pruned_drilled_monthly_and_checked_by_the_doctor(
    tmp_path: Path,
) -> None:
    """The 02:40 wrapper's local steps: back up and keep the newest N, a monthly restore
    drill into scratch that leaves nothing behind, and a doctor that fails when a backup,
    the off-host copy or the drill is overdue (legacy ``backup_db`` and ``restore_drill``)."""
    store = _filled(tmp_path)
    folder, scratch = tmp_path / "backups", tmp_path / "scratch"
    day = dt.datetime(2026, 12, 1, 10, 45, tzinfo=dt.UTC)
    assert protect.drill(folder, scratch, now=day)["status"] == "no_backup"
    assert protect.backup_problems(folder, day) == [
        f"no backup in {folder}",
        "no restore drill recorded",
        "no off-host backup recorded",
    ]
    for n in range(3):
        protect.backup(store, folder, now=day + dt.timedelta(days=n))
    assert protect.prune(folder, 2) == ["k-20261201T104500Z.db"]
    assert [p.name for p in protect.backups(folder)] == [
        "k-20261202T104500Z.db",
        "k-20261203T104500Z.db",
    ]
    assert not (folder / "k-20261201T104500Z.db.blobs").exists()
    assert not (folder / "k-20261201T104500Z.json").exists()
    with pytest.raises(ValueError):
        protect.prune(folder, 0)
    later = day + dt.timedelta(days=2, hours=1)
    drilled = protect.drill(folder, scratch, now=later)
    assert drilled["ok"] and drilled["backup"] == "k-20261203T104500Z.db"
    assert drilled["counts"] == store.counts()
    assert list(scratch.iterdir()) == []  # the throwaway copy is gone
    assert protect.drill(folder, scratch, now=later + dt.timedelta(days=29))["status"] == "not_due"
    _sent(folder, later)  # the off-host step's verdict (test_offsite covers the upload)
    assert protect.backup_problems(folder, later) == []
    report = protect.doctor(store, since="2026-12-01", now=later, cli=False, backup_folder=folder)
    assert report["ok"], report["problems"]
    stale = later + dt.timedelta(days=41)
    assert protect.backup_problems(folder, stale) == [
        "backup stale: newest is 985 hours old",
        f"restore drill stale: last {later.isoformat(timespec='seconds')}",
        f"off-host backup stale: last {later.isoformat(timespec='seconds')}",
    ]
    newest = protect.backups(folder)[-1]
    newest.write_bytes(newest.read_bytes() + b"x")  # a damaged backup fails the next drill
    failed = protect.drill(folder, scratch, now=stale, force=True)
    assert not failed["ok"] and "manifest hash" in failed["problems"][0]
    assert "restore drill failed" in protect.backup_problems(folder, stale)[1]
    store.close()


def owner_checkout(tmp_path: Path) -> Path:
    """A synthetic checkout: thesis files and the two owner files risk reads."""
    holdings = tmp_path / "repo" / "micro_thesis" / "holdings"
    (holdings / "notes").mkdir(parents=True)
    (holdings / "ZZTA.json").write_text('{"ticker": "ZZTA"}', encoding="utf-8")
    (holdings / "notes" / "ZZTA.md").write_text("why we own it", encoding="utf-8")
    (holdings / ".DS_Store").write_bytes(b"x")
    data = tmp_path / "repo" / "data"
    data.mkdir()
    (data / "tax_profile.json").write_text('{"federal": 0.2}', encoding="utf-8")
    (data / "failure_clusters.json").write_text('{"ZZTA": {"cluster": "rates"}}', "utf-8")
    return holdings


def test_backup_keeps_the_owner_files_and_restores_them_only_when_asked(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    holdings = owner_checkout(tmp_path)
    folder = tmp_path / "backups"
    made = protect.backup(store, folder, owner_root=holdings)
    store.close()
    names = {"thesis/ZZTA.json", "thesis/notes/ZZTA.md", "data/tax_profile.json",
             "data/failure_clusters.json"}  # fmt: skip
    assert set(made["owner_files"]) == names  # hidden files left out
    want = hashlib.sha256((holdings / "ZZTA.json").read_bytes()).hexdigest()
    assert made["owner_files"]["thesis/ZZTA.json"] == want
    backup = Path(made["backup"])
    assert json.loads(backup.with_suffix(".json").read_text())["owner_files"] == made["owner_files"]
    plain = protect.restore(backup, tmp_path / "r1.db")  # a drill: checked, nothing written
    assert plain["ok"] and "owner_files" not in plain
    out = tmp_path / "owner"
    done = protect.restore(backup, tmp_path / "r2.db", owner_to=out)
    assert done["ok"], done["problems"]
    assert (out / "thesis" / "notes" / "ZZTA.md").read_text() == "why we own it"
    assert (out / "data" / "tax_profile.json").read_text() == '{"federal": 0.2}'
    with pytest.raises(FileExistsError):
        protect.restore(backup, tmp_path / "r3.db", owner_to=out)
    backup.with_suffix(protect.OWNER_SUFFIX).unlink()  # a lost owner archive fails the check
    lost = protect.restore(backup, tmp_path / "r4.db", owner_to=tmp_path / "o2")
    assert (
        not lost["ok"]
        and "owner file differs or is missing: data/tax_profile.json" in lost["problems"]
    )
    assert not (tmp_path / "o2").exists()
    assert protect.prune(folder, 1) == []


def test_cli_backup_keep_and_drill(tmp_path: Path) -> None:
    store = _filled(tmp_path)
    store.close()
    db, folder = tmp_path / "live" / "k.db", tmp_path / "b"
    holdings = owner_checkout(tmp_path)
    argv = ["backup", "--db", str(db), "--to", str(folder), "--keep", "1", "--root", str(holdings)]
    assert cli.main(argv) == 0
    assert len(protect.backups(folder)) == 1
    restored = [
        "restore",
        "--from",
        str(protect.backups(folder)[0]),
        "--db",
        str(tmp_path / "r.db"),
    ]
    assert cli.main([*restored, "--owner-to", str(tmp_path / "o")]) == 0
    assert (tmp_path / "o" / "thesis" / "ZZTA.json").is_file()
    scratch = tmp_path / "s"
    assert cli.main(["drill", "--from", str(tmp_path / "none"), "--scratch", str(scratch)]) == 2
    assert cli.main(["drill", "--from", str(folder), "--scratch", str(scratch)]) == 0
    assert (folder / protect.DRILL_RECORD).is_file()
    _sent(folder, dt.datetime.now(dt.UTC))
    assert cli.main(["doctor", "--db", str(db), "--since", "2026-12-01", "--no-cli",
                     "--backups", str(folder)]) == 0  # fmt: skip


@pytest.mark.parametrize(
    ("model", "installed", "problems", "warnings"),
    [
        (llm.FALLBACK_MODEL, True, 0, 0),
        (llm.FALLBACK_MODEL, False, 0, 1),  # it only judges: no failure
        (llm.MODEL, False, 1, 0),  # it writes: nothing can run
        (llm.MODEL, True, 0, 0),
    ],
)
def test_the_doctor_fails_on_a_missing_agy_only_when_it_is_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, installed: bool, problems: int,
    warnings: int,
) -> None:  # fmt: skip
    def which(name: str) -> str | None:
        return f"/bin/{name}" if installed else None

    monkeypatch.setattr(protect.shutil, "which", which)
    monkeypatch.setattr(llm, "signed_in", lambda: True)
    monkeypatch.setattr(llm, "agy_signed_in", lambda: installed)
    monkeypatch.setattr(llm, "MODEL", model)
    store = KernelStore.create(tmp_path / "k.db")
    report = protect.doctor(store, since="2026-06-30")
    store.close()
    assert report["agy_installed"] is installed and report["agy_signed_in"] is installed
    assert report["ok"] is (problems == 0)
    said = [[line for line in report[key] if "agy" in line] for key in ("problems", "warnings")]
    assert [len(lines) for lines in said] == [problems, warnings]


@pytest.mark.parametrize(
    ("model", "signed_in", "problems", "warnings"),
    [
        (llm.MODEL, True, 0, 0),
        (llm.MODEL, False, 1, 0),  # Gemini primary writer: signed-out agy is a problem
        (llm.FALLBACK_MODEL, False, 0, 1),  # Claude primary: signed-out agy is a warning
    ],
)
def test_the_doctor_checks_agy_sign_in_when_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    signed_in: bool,
    problems: int,
    warnings: int,
) -> None:
    def which(name: str) -> str:
        return f"/bin/{name}"

    monkeypatch.setattr(protect.shutil, "which", which)
    monkeypatch.setattr(llm, "signed_in", lambda: True)
    monkeypatch.setattr(llm, "agy_signed_in", lambda: signed_in)
    monkeypatch.setattr(llm, "windows_ssh_session", lambda: False)
    monkeypatch.setattr(llm, "MODEL", model)
    store = KernelStore.create(tmp_path / "k.db")
    report = protect.doctor(store, since="2026-06-30")
    store.close()
    assert report["agy_installed"] is True and report["agy_signed_in"] is signed_in
    assert report["ok"] is (problems == 0)
    said = [[line for line in report[key] if "agy" in line] for key in ("problems", "warnings")]
    assert [len(lines) for lines in said] == [problems, warnings]
    if not signed_in:
        bucket = report["problems"] if problems else report["warnings"]
        assert any("not signed in" in line for line in bucket)


@pytest.mark.parametrize(
    (
        "win_ssh",
        "installed",
        "run_kind",
        "expected_ok",
        "expected_signed_in",
        "expected_problems",
        "expected_warnings",
    ),
    [
        # (1) Windows SSH + agy models False + recent ok antigravity_cli run -> ok, warning only
        (True, True, "ok", True, None, 0, 1),
        # Windows SSH + agy models False + no antigravity_cli runs yet -> ok, warning only
        (True, True, "none", True, None, 0, 1),
        # (2a) Windows SSH + agy models False + unrecovered non-SSH direct auth failure -> hard fail
        (True, True, "auth_direct", False, False, 1, 0),
        # (2b) Windows SSH + agy models False + unrecovered non-SSH fallback auth failure -> hard fail
        (True, True, "auth_fallback", False, False, 1, 0),
        # (2c) Windows SSH + agy models False + SSH-origin fallback auth after ok -> warning only
        (True, True, "auth_from_ssh", True, None, 0, 1),
        # (3) Non-SSH + agy models False + no recent ok run -> hard fail
        (False, True, "none", False, False, 1, 0),
        # Non-SSH + agy models False + recent ok run -> warning only
        (False, True, "ok", True, False, 0, 1),
        # (4) agy not installed -> hard fail even over Windows SSH
        (True, False, "ok", False, False, 1, 0),
    ],
)
def test_the_doctor_handles_agy_windows_ssh_and_run_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    win_ssh: bool,
    installed: bool,
    run_kind: str,
    expected_ok: bool,
    expected_signed_in: bool | None,
    expected_problems: int,
    expected_warnings: int,
) -> None:
    def which(name: str) -> str | None:
        return f"/bin/{name}" if (name != "agy" or installed) else None

    monkeypatch.setattr(protect.shutil, "which", which)
    monkeypatch.setattr(llm, "signed_in", lambda: True)
    monkeypatch.setattr(llm, "agy_signed_in", lambda: False)
    monkeypatch.setattr(llm, "MODEL", llm.MODEL)
    store = KernelStore.create(tmp_path / "k.db")
    try:
        # Prior scheduled-task runs are non-SSH; only auth_from_ssh appends an SSH-origin failure.
        monkeypatch.setattr(llm, "windows_ssh_session", lambda: False)
        if run_kind in {"ok", "auth_from_ssh"}:
            llm.record(
                store,
                llm.Completion("ok", llm.MODEL, transport=llm.AGY_TRANSPORT),
                ticker="TSM",
                purpose="post_earnings_readout",
                prompt="p",
            )
        if run_kind == "auth_from_ssh":
            monkeypatch.setattr(llm, "windows_ssh_session", lambda: True)
            llm.record(
                store,
                llm.Completion(
                    "ok",
                    llm.FACTORY_TRANSPORT,
                    transport=llm.FACTORY_TRANSPORT,
                    primary_error=f"{llm.AGY_TRANSPORT}:auth",
                ),
                ticker="TSM",
                purpose="commitments",
                prompt="p_ssh",
            )
        elif run_kind == "auth_direct":
            llm.record(
                store,
                llm.LLMError("auth", model=llm.MODEL, transport=llm.AGY_TRANSPORT),
                ticker="TSM",
                purpose="owner_bar_grade",
                prompt="p",
            )
        elif run_kind == "auth_fallback":
            llm.record(
                store,
                llm.Completion(
                    "ok",
                    llm.FALLBACK_MODEL,
                    transport=llm.TRANSPORT,
                    fallback_from=llm.MODEL,
                    primary_error=f"{llm.AGY_TRANSPORT}:auth",
                ),
                ticker="TSM",
                purpose="post_earnings_readout",
                prompt="p",
            )
        monkeypatch.setattr(llm, "windows_ssh_session", lambda: win_ssh)
        report = protect.doctor(store, since="2026-06-30")
    finally:
        store.close()
    assert report["agy_installed"] is installed
    assert report["agy_signed_in"] is expected_signed_in
    assert report["ok"] is expected_ok
    said = [[line for line in report[key] if "agy" in line] for key in ("problems", "warnings")]
    assert [len(lines) for lines in said] == [expected_problems, expected_warnings]
