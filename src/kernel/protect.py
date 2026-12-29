"""``kernel backup``, ``kernel restore`` and ``kernel doctor``: keep the kernel database safe.

A backup is siblings in one folder: ``<name>.db`` (SQLite backup API, consistent while the
loop reads), ``<name>.db.blobs/`` (the source bytes, by sha256), ``<name>.owner.tar`` (the
owner's files the database does not hold: every file under the thesis root as ``thesis/...``,
and ``data/tax_profile.json`` and ``data/failure_clusters.json`` when they exist) and
``<name>.json`` (row counts and hashes, one per owner file). A restore writes a new database
only and checks it and the owner files against that manifest; it writes the owner files to a
new folder only when asked (``owner_to``). The doctor reports integrity, blob hashes, the CLI sign-in and overdue readouts,
and, given the backup folder, a stale backup or restore drill.

Schedule (``schedule/run_kernel_backup.bat``, daily 02:40; legacy ``backup_db`` 02:45 and
``restore_drill`` monthly): ``backup --keep`` keeps the newest backups, ``offsite`` seals the
newest one and uploads it to Drive (``offsite.py``), ``drill`` restores it to a scratch path
when the last drill is a month old, checks it and deletes the copy, and ``doctor --backups``
fails when any of the three is overdue or failed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import tarfile
from pathlib import Path
from typing import Any, cast

from kernel import ir_docs, llm, loop, offsite, risk, thesis
from kernel import store as kernel_store
from kernel.store import KernelStore

OVERDUE_HOURS = 6.0
BACKUP_STALE_HOURS = 36.0  # one missed daily run is a problem
DRILL_DAYS = 30  # a drill runs when the last one is this old
DRILL_STALE_DAYS = 40
DRILL_RECORD = "drill-latest.json"
SERIES_STALE_DAYS = 5  # daily closes, macro series and book measures, across a long weekend
DUTIES_STALE_HOURS = 36.0
AGY_RUN_LOOKBACK_DAYS = 7
FRESH = {"closes": "price:", "macro": "macro:", "book": "book:"}
OWNER_SUFFIX = ".owner.tar"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _copy_blobs(store: KernelStore, target: Path) -> list[str]:
    """Copy every blob a document names; return the hashes that could not be found."""
    target.mkdir(parents=True, exist_ok=True)
    missing: list[str] = []
    for sha in store.blob_hashes():
        source = store.blob(sha)
        if not source.is_file():
            missing.append(sha)
        elif not (target / sha).exists():
            shutil.copy2(source, target / sha)
    return missing


def owner_files(root: Path) -> dict[str, Path]:
    """The owner's files a backup keeps, by archive name: every file under the thesis root
    (``thesis/<relative path>``, hidden files left out) and the files ``risk`` reads from the
    checkout's ``data/`` (``data/<name>``), when they exist."""
    found = {
        f"thesis/{path.relative_to(root).as_posix()}": path
        for path in (sorted(root.rglob("*")) if root.is_dir() else [])
        if path.is_file() and not any(part.startswith(".") for part in path.relative_to(root).parts)
    }
    tax = risk.tax_path(root)
    for path in (tax, tax.with_name("failure_clusters.json")) if tax else ():
        if path.is_file():
            found[f"data/{path.name}"] = path
    return found


def _owner_hashes(archive: Path) -> dict[str, str]:
    with tarfile.open(archive) as tar:
        return {
            m.name: hashlib.sha256(handle.read()).hexdigest()
            for m in tar.getmembers()
            if m.isfile() and (handle := tar.extractfile(m)) is not None
        }


def blob_problems(store: KernelStore) -> dict[str, list[str]]:
    """Blobs that are missing or whose bytes no longer hash to their name."""
    missing: list[str] = []
    mismatch: list[str] = []
    for sha in store.blob_hashes():
        path = store.blob(sha)
        if not path.is_file():
            missing.append(sha)
        elif _sha256(path) != sha:
            mismatch.append(sha)
    return {"missing": missing, "hash_mismatch": mismatch}


def backup(
    store: KernelStore,
    folder: Path,
    *,
    now: dt.datetime | None = None,
    owner_root: Path | None = None,
) -> dict[str, Any]:
    """Back up the database and its blobs, and with ``owner_root`` (the thesis root) the
    owner's files (``owner_files``)."""
    clock = now or dt.datetime.now(dt.UTC)
    stamp = clock.strftime("%Y%m%dT%H%M%SZ")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{store.path.stem}-{stamp}.db"
    if target.exists():
        raise FileExistsError(f"backup already exists: {target}")
    store.backup_to(target)
    copy = KernelStore.open(target, any_version=True)
    try:
        problems = copy.check()
        counts = copy.counts()
        missing = _copy_blobs(store, copy.blobs)
        blobs = len(store.blob_hashes())
    finally:
        copy.close()
    kept = owner_files(owner_root) if owner_root is not None else {}
    if kept:
        with tarfile.open(target.with_suffix(OWNER_SUFFIX), "w") as tar:
            for name, path in kept.items():
                tar.add(path, arcname=name, recursive=False)
    manifest = {
        "created_at": clock.isoformat(timespec="seconds"),
        "source": str(store.path),
        "database": target.name,
        "schema_version": store.version,
        "db_sha256": _sha256(target),
        "counts": counts,
        "blobs": blobs,
        "blobs_missing_at_source": missing,
        "integrity": problems,
        "owner_root": str(owner_root) if owner_root is not None else None,
        "owner_files": _owner_hashes(target.with_suffix(OWNER_SUFFIX)) if kept else {},
    }
    target.with_suffix(".json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"backup": str(target), **manifest}


def backups(folder: Path) -> list[Path]:
    """The backups in ``folder`` (a ``.db`` with its manifest), oldest first."""
    found = [p for p in folder.glob("*-*T*Z.db") if p.with_suffix(".json").is_file()]
    return sorted(found, key=lambda p: p.stem.rsplit("-", 1)[1])


def prune(folder: Path, keep: int) -> list[str]:
    """Delete all but the newest ``keep`` backups (database, manifest and blob copy)."""
    if keep < 1:
        raise ValueError("keep at least one backup")
    removed: list[str] = []
    for old in backups(folder)[:-keep]:
        blobs = old.with_name(old.name + ".blobs")
        if blobs.is_dir():
            shutil.rmtree(blobs)
        old.with_suffix(".json").unlink()
        old.with_suffix(OWNER_SUFFIX).unlink(missing_ok=True)
        old.unlink()
        removed.append(old.name)
    return removed


def _created(manifest: Path) -> dt.datetime:
    return loop.when(str(json.loads(manifest.read_text(encoding="utf-8"))["created_at"]))


def drill(
    folder: Path, scratch: Path, *, now: dt.datetime | None = None, force: bool = False
) -> dict[str, Any]:
    """Restore the newest backup to a scratch path, check it, delete the copy and record the
    verdict in ``folder/drill-latest.json``. Skipped while the last drill is under a month
    old, unless ``force``. Never touches the live database."""
    clock = now or dt.datetime.now(dt.UTC)
    record = folder / DRILL_RECORD
    if record.is_file() and not force:
        last = _created(record)
        if (clock - last).days < DRILL_DAYS:
            return {"status": "not_due", "last_drill": last.isoformat(), "ok": True}
    found = backups(folder) if folder.is_dir() else []
    if not found:
        return {"status": "no_backup", "folder": str(folder), "ok": False}
    target = scratch / f"drill-{clock.strftime('%Y%m%dT%H%M%SZ')}.db"
    done: dict[str, Any]
    try:
        done = restore(found[-1], target)
    except Exception as error:  # a drill that cannot restore is a failed drill, recorded
        done = {"ok": False, "counts": {}, "problems": [f"{type(error).__name__}: {error}"]}
    finally:  # the copy is scratch: remove it, its blobs and any journal files
        shutil.rmtree(target.with_name(target.name + ".blobs"), ignore_errors=True)
        for suffix in ("", "-wal", "-shm"):
            target.with_name(target.name + suffix).unlink(missing_ok=True)
    verdict: dict[str, Any] = {
        "status": "passed" if done["ok"] else "failed",
        "created_at": clock.isoformat(timespec="seconds"),
        "backup": found[-1].name,
        "counts": done["counts"],
        "problems": done["problems"],
        "ok": done["ok"],
    }
    record.write_text(json.dumps(verdict, indent=2), encoding="utf-8")
    return verdict


def backup_problems(folder: Path, clock: dt.datetime) -> list[str]:
    """A missing or stale backup, and a missing, failed or stale restore drill."""
    found = backups(folder) if folder.is_dir() else []
    problems: list[str] = []
    if not found:
        problems.append(f"no backup in {folder}")
    elif (age := (clock - _created(found[-1].with_suffix(".json")))) > dt.timedelta(
        hours=BACKUP_STALE_HOURS
    ):
        problems.append(f"backup stale: newest is {age.total_seconds() / 3600:.0f} hours old")
    record = folder / DRILL_RECORD
    if not record.is_file():
        problems.append("no restore drill recorded")
    else:
        verdict = json.loads(record.read_text(encoding="utf-8"))
        if not verdict.get("ok"):
            problems.append(f"restore drill failed: {verdict.get('problems')}")
        if (clock - _created(record)).days > DRILL_STALE_DAYS:
            problems.append(f"restore drill stale: last {verdict.get('created_at')}")
    sent = folder / offsite.RECORD
    if not sent.is_file():
        problems.append("no off-host backup recorded")
    else:
        verdict = json.loads(sent.read_text(encoding="utf-8"))
        if not verdict.get("ok"):
            problems.append(f"off-host backup failed: {verdict.get('problem')}")
        elif (clock - _created(sent)) > dt.timedelta(hours=BACKUP_STALE_HOURS):
            problems.append(f"off-host backup stale: last {verdict.get('created_at')}")
    return problems


def restore(source: Path, target: Path, *, owner_to: Path | None = None) -> dict[str, Any]:
    """Restore a backup to a new path and check it, and the owner files, against the backup's
    manifest. With ``owner_to`` (a new folder) the owner files are written there too."""
    if target.exists():
        raise FileExistsError(f"refusing to overwrite {target}; restore to a new path")
    if owner_to is not None and owner_to.exists():
        raise FileExistsError(f"refusing to overwrite {owner_to}; restore to a new folder")
    manifest_path = source.with_suffix(".json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if _sha256(source) != manifest["db_sha256"]:
        raise ValueError(f"{source} does not match its manifest hash")
    backup_store = KernelStore.open(source, any_version=True)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        backup_store.backup_to(target)
        restored = KernelStore.open(target, any_version=True)
        try:
            missing = _copy_blobs(backup_store, restored.blobs)
            counts = restored.counts()
            problems = restored.check() + [
                f"{kind}: {sha}"
                for kind, hashes in blob_problems(restored).items()
                for sha in hashes
            ]
        finally:
            restored.close()
    finally:
        backup_store.close()
    recorded = manifest["counts"]  # a backup made before every table was counted has fewer
    if {table: counts.get(table) for table in recorded} != recorded:
        problems.append(f"counts differ: restored {counts}, backup {recorded}")
    expected_missing = set(manifest.get("blobs_missing_at_source", []))
    problems += [f"blob not in backup: {sha}" for sha in missing if sha not in expected_missing]
    archive = source.with_suffix(OWNER_SUFFIX)
    wanted = cast(dict[str, str], manifest.get("owner_files") or {})
    held = _owner_hashes(archive) if archive.is_file() else {}
    problems += [
        f"owner file differs or is missing: {n}" for n, h in wanted.items() if held.get(n) != h
    ]
    done: dict[str, Any] = {"restored": str(target), "counts": counts}
    if owner_to is not None and wanted and not problems:
        with tarfile.open(archive) as tar:
            tar.extractall(owner_to, members=[tar.getmember(n) for n in wanted], filter="data")
        done["owner_files"] = sorted(str(owner_to / n) for n in wanted)
    return done | {"ok": not problems, "problems": problems}


def deck_problems(store: KernelStore, since: str, clock: dt.datetime) -> list[str]:
    """Names that reported over three days ago and whose deck still waits for a look in the
    owner's browser (``kernel feeds deck-links``)."""
    late = (clock - dt.timedelta(days=3)).date().isoformat()
    looks = ir_docs.missing(store, loop.covered(store), since=since)
    waiting = [str(look["ticker"]) for look in looks if look["reported"] < late]
    return [f"slide decks to look up in Chrome: {', '.join(waiting)}"] if waiting else []


def freshness(store: KernelStore, clock: dt.datetime) -> tuple[dict[str, Any], list[str]]:
    """The newest close, macro and book observation and the last daily-duty pass. Missing
    data is a problem only once the loop has run, so a new database is not failed."""
    newest = {name: store.newest_observed(prefix) for name, prefix in FRESH.items()}
    duties = store.last_run(loop.DAILY)
    ran = store.last_run("earnings_loop") is not None
    problems: list[str] = []
    for name, day in newest.items():
        if day is None:
            if ran:
                problems.append(f"no {name} series stored")
        elif (clock.date() - dt.date.fromisoformat(day[:10])).days > SERIES_STALE_DAYS:
            problems.append(f"{name} series stale: newest {day[:10]}")
    if duties is None:
        if ran:
            problems.append("no daily-duty pass recorded")
    else:
        age = (clock - loop.when(str(duties["started_at"]))).total_seconds() / 3600
        if age > DUTIES_STALE_HOURS:
            problems.append(f"daily duties stale: last {duties['started_at']}")
    shown = {"newest": newest, "daily_duties": duties}
    return shown, problems


def doctor(
    store: KernelStore,
    *,
    since: str,
    now: dt.datetime | None = None,
    cli: bool = True,
    backup_folder: Path | None = None,
    root: Path = thesis.DEFAULT_ROOT,
) -> dict[str, Any]:
    """Every check the owner needs before trusting the kernel; ``ok`` is false on any problem."""
    clock = now or dt.datetime.now(dt.UTC)
    integrity = store.check()
    blobs = blob_problems(store)
    covered = loop.coverage(store, since=since, root=root)
    overdue = [
        row
        for row in covered
        if row.get("status") == "due"
        and row.get("arrived_at")
        and (clock - loop.when(str(row["arrived_at"]))).total_seconds() / 3600 > OVERDUE_HOURS
    ]
    signed_in = llm.signed_in() if cli else None
    problems = integrity + [f"{kind}: {sha}" for kind, hashes in blobs.items() for sha in hashes]
    problems += [f"readout overdue: {row['ticker']} {row['period_end']}" for row in overdue]
    problems += [
        f"readout refused: {row['ticker']} {row['period_end']} "
        f"({len(row['refused']['failures'])} gate failures)"
        for row in covered
        if "refused" in row
    ]
    if cli and not signed_in:
        problems.append("claude CLI is not signed in")
    agy = shutil.which("agy") is not None if cli else None
    agy_signed_in: bool | None = llm.agy_signed_in() if agy else (False if agy is False else None)
    warnings: list[str] = []
    if agy is False:  # it writes when the pin is a Gemini model; else it only judges
        gemini = llm.is_gemini(llm.MODEL)
        use = f"{llm.MODEL} cannot run" if gemini else "cross-family judging waits"
        (problems if gemini else warnings).append(f"agy CLI was not found: {use}")
    elif agy is True and not agy_signed_in:
        gemini = llm.is_gemini(llm.MODEL)
        use = (
            f"{llm.MODEL} will fall back to {llm.FALLBACK_MODEL}"
            if gemini
            else "cross-family judging waits"
        )
        since_runs = (clock - dt.timedelta(days=AGY_RUN_LOOKBACK_DAYS)).isoformat(
            timespec="seconds"
        )
        run_state = llm.agy_recent_status(store, since=since_runs)
        win_ssh = llm.windows_ssh_session()
        if run_state == "auth_failed":
            (problems if gemini else warnings).append(
                f"agy CLI is not signed in (unrecovered {llm.AGY_TRANSPORT} auth failure): {use}"
            )
        elif win_ssh:
            agy_signed_in = None
            note = (
                f"recent {llm.AGY_TRANSPORT} runs succeeded"
                if run_state == "ok"
                else f"no recent {llm.AGY_TRANSPORT} runs recorded"
            )
            warnings.append(
                f"agy CLI sign-in cannot be checked over Windows SSH (DPAPI unavailable); {note}"
            )
        elif run_state == "ok":
            warnings.append(
                f"agy models check failed, but recent {llm.AGY_TRANSPORT} runs succeeded; "
                "verify agy sign-in"
            )
        else:
            (problems if gemini else warnings).append(f"agy CLI is not signed in: {use}")
    fresh, stale = freshness(store, clock)
    problems += stale + deck_problems(store, since, clock)
    if backup_folder is not None:
        problems += backup_problems(backup_folder, clock)
    return {
        "ok": not problems,
        "schema_version": kernel_store.SCHEMA_VERSION,
        "counts": store.counts(),
        "blobs_checked": len(store.blob_hashes()),
        "cli_signed_in": signed_in,
        "agy_installed": agy,
        "agy_signed_in": agy_signed_in,
        "overdue": overdue,
        "last_loop": store.last_run("earnings_loop"),
        "freshness": fresh,
        "problems": problems,
        "warnings": warnings,
    }
