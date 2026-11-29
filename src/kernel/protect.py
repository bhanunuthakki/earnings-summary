"""``kernel backup``, ``kernel restore`` and ``kernel doctor``: keep the kernel database safe.

A backup is three siblings in one folder: ``<name>.db`` (SQLite backup API, consistent while
the loop reads), ``<name>.db.blobs/`` (the source bytes, by sha256) and ``<name>.json`` (row
counts and hashes). A restore writes a new database only, then checks it against that
manifest. The doctor reports integrity, blob hashes, the CLI sign-in and overdue readouts.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from kernel import llm, loop
from kernel import store as kernel_store
from kernel.store import KernelStore

OVERDUE_HOURS = 6.0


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


def backup(store: KernelStore, folder: Path, *, now: dt.datetime | None = None) -> dict[str, Any]:
    stamp = (now or dt.datetime.now(dt.UTC)).strftime("%Y%m%dT%H%M%SZ")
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
    manifest = {
        "created_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "source": str(store.path),
        "database": target.name,
        "schema_version": store.version,
        "db_sha256": _sha256(target),
        "counts": counts,
        "blobs": blobs,
        "blobs_missing_at_source": missing,
        "integrity": problems,
    }
    target.with_suffix(".json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {"backup": str(target), **manifest}


def restore(source: Path, target: Path) -> dict[str, Any]:
    """Restore a backup to a new path and check it equals the backup's manifest."""
    if target.exists():
        raise FileExistsError(f"refusing to overwrite {target}; restore to a new path")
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
    if counts != manifest["counts"]:
        problems.append(f"counts differ: restored {counts}, backup {manifest['counts']}")
    expected_missing = set(manifest.get("blobs_missing_at_source", []))
    problems += [f"blob not in backup: {sha}" for sha in missing if sha not in expected_missing]
    return {"restored": str(target), "counts": counts, "ok": not problems, "problems": problems}


def doctor(
    store: KernelStore, *, since: str, now: dt.datetime | None = None, cli: bool = True
) -> dict[str, Any]:
    """Every check the owner needs before trusting the kernel; ``ok`` is false on any problem."""
    clock = now or dt.datetime.now(dt.UTC)
    integrity = store.check()
    blobs = blob_problems(store)
    overdue = [
        row
        for row in loop.coverage(store, since=since)
        if row.get("status") == "due"
        and row.get("arrived_at")
        and (clock - loop.when(str(row["arrived_at"]))).total_seconds() / 3600 > OVERDUE_HOURS
    ]
    signed_in = llm.signed_in() if cli else None
    problems = integrity + [f"{kind}: {sha}" for kind, hashes in blobs.items() for sha in hashes]
    problems += [f"readout overdue: {row['ticker']} {row['period_end']}" for row in overdue]
    if cli and not signed_in:
        problems.append("claude CLI is not signed in")
    return {
        "ok": not problems,
        "schema_version": kernel_store.SCHEMA_VERSION,
        "counts": store.counts(),
        "blobs_checked": len(store.blob_hashes()),
        "cli_signed_in": signed_in,
        "overdue": overdue,
        "last_loop": store.last_run("earnings_loop"),
        "problems": problems,
    }
