"""The off-host copy: legacy envelope, Drive layout, blob dedupe, retention and the doctor."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kernel import acquire, offsite, protect
from kernel.store import KernelStore

SECRET = bytes(range(32))


class _Request:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result

    def execute(self) -> dict[str, Any]:
        return self.result

    def next_chunk(self, num_retries: int = 0) -> tuple[None, dict[str, Any]]:
        return None, self.result


class FakeDrive:
    """The few Drive v3 calls ``offsite.upload`` makes, over an in-memory file list."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.data: dict[str, bytes] = {}

    def files(self) -> FakeDrive:
        return self

    def list(self, *, q: str, **_: Any) -> _Request:
        parent = q.split("'")[1]
        rows = [f for f in self.items.values() if parent in f["parents"] and not f.get("trashed")]
        return _Request({"files": rows})

    def create(self, *, body: dict[str, Any], fields: str, media_body: Any = None) -> _Request:
        ident = f"id{len(self.items)}"
        item = {"id": ident, "parents": body["parents"], **body}
        if media_body is not None:
            raw = Path(media_body).read_bytes()
            self.data[ident] = raw
            item |= {"size": str(len(raw)), "md5Checksum": hashlib.md5(raw).hexdigest()}
        self.items[ident] = item
        return _Request(item)

    def update(self, *, fileId: str, body: dict[str, Any]) -> _Request:  # noqa: N803 (Drive)
        self.items[fileId] |= body
        return _Request(self.items[fileId])

    def live(self, suffix: str) -> list[str]:
        return sorted(
            f["name"]
            for f in self.items.values()
            if f["name"].endswith(suffix) and not f.get("trashed")
        )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[KernelStore]:
    kernel = KernelStore.create(tmp_path / "live" / "counterread.db")
    kernel.begin()
    acquire.store_bytes(
        kernel,
        ticker="ACME",
        source="ir_doc",
        kind="ir_press_release",
        url="https://ir.acme/q3.html",
        content=b"<html><p>Revenue grew 22% to $120.</p></html>",
        period_end="2026-09-30",
        filed_at="2026-10-29T20:05:00+00:00",
    )
    kernel.commit()
    yield kernel
    kernel.close()


def test_the_envelope_round_trips_and_refuses_another_key(tmp_path: Path) -> None:
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"kernel bytes " * 50_000)
    sealed = offsite.encrypt(plain, tmp_path / "plain.bin.gz.enc", SECRET)
    assert sealed.read_bytes()[:5] == offsite.MAGIC and b"kernel bytes" not in sealed.read_bytes()
    assert sealed.stat().st_size < plain.stat().st_size  # gzip inside
    back = offsite.decrypt(sealed, tmp_path / "back.bin", SECRET)
    assert back.read_bytes() == plain.read_bytes()
    with pytest.raises(offsite.OffsiteError, match="another key"):
        offsite.decrypt(sealed, tmp_path / "other.bin", bytes(32))
    broken = bytearray(sealed.read_bytes())
    broken[-1] ^= 1  # a damaged tag: nothing is written
    (tmp_path / "broken.enc").write_bytes(bytes(broken))
    with pytest.raises(offsite.OffsiteError, match="damaged"):
        offsite.decrypt(tmp_path / "broken.enc", tmp_path / "never.bin", SECRET)
    assert not (tmp_path / "never.bin").exists()


def test_the_key_is_read_from_the_legacy_key_file_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ES_DB_BACKUP_KEY_FILE", str(tmp_path / "missing.key"))
    with pytest.raises(offsite.OffsiteError, match="missing"):
        offsite.key()
    assert not (tmp_path / "missing.key").exists()  # never created here
    (tmp_path / "k.key").write_text(base64.urlsafe_b64encode(SECRET).decode() + "\n")
    monkeypatch.setenv("ES_DB_BACKUP_KEY_FILE", str(tmp_path / "k.key"))
    assert offsite.key() == SECRET


def test_upload_sends_each_blob_once_keeps_the_newest_and_records_the_verdict(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, drive = tmp_path / "backups", FakeDrive()
    monkeypatch.setattr(offsite, "key", lambda: SECRET)
    day = dt.datetime(2026, 12, 1, 10, 40, tzinfo=dt.UTC)
    foreign = drive.create(
        body={"name": "counterread-db-backups", "mimeType": offsite.FOLDER_MIME, "parents": []},
        fields="id",
    )
    del drive.items[foreign.result["id"]]  # start empty
    got: dict[str, Any] = {}
    for n in range(3):
        protect.backup(store, folder, now=day + dt.timedelta(days=n))
        got = offsite.run(folder, keep=2, client=drive, media=lambda p: p)
        assert got["ok"], got
    assert got["uploaded"] == ["counterread-20261203T104000Z.db.gz.enc",
                               "counterread-20261203T104000Z.json.gz.enc"]  # fmt: skip
    assert got["blobs_uploaded"] == 0  # the one blob went up with the first backup
    assert drive.live(".db.gz.enc") == [
        "counterread-20261202T104000Z.db.gz.enc",
        "counterread-20261203T104000Z.db.gz.enc",
    ]
    assert len(drive.live(".gz.enc")) == 5  # two databases, two manifests, one blob
    # a file the kernel did not name or tag is never trashed
    root = next(f for f in drive.items.values() if f["name"] == offsite.FOLDERS[1])
    drive.create(body={"name": "counterread-20200101T000000Z.db.gz.enc", "parents": [root["id"]]},
                 fields="id", media_body=folder / "counterread-20261203T104000Z.json")  # fmt: skip
    protect.backup(store, folder, now=day + dt.timedelta(days=3))
    assert offsite.run(folder, keep=2, client=drive, media=lambda p: p)["ok"]
    assert "counterread-20200101T000000Z.db.gz.enc" in drive.live(".db.gz.enc")
    newest = next(
        i for i, f in drive.items.items() if f["name"] == "counterread-20261204T104000Z.db.gz.enc"
    )
    (tmp_path / "down.enc").write_bytes(drive.data[newest])
    restored = offsite.decrypt(tmp_path / "down.enc", tmp_path / "down.db", SECRET)
    assert restored.read_bytes() == (folder / "counterread-20261204T104000Z.db").read_bytes()
    record = json.loads((folder / offsite.RECORD).read_text())
    assert record["ok"] and record["backup"] == "counterread-20261204T104000Z.db"


def test_the_owner_files_go_off_host_with_their_backup(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kernel.tests.test_protect import owner_checkout

    folder, drive = tmp_path / "backups", FakeDrive()
    monkeypatch.setattr(offsite, "key", lambda: SECRET)
    day = dt.datetime(2026, 12, 1, 10, 40, tzinfo=dt.UTC)
    holdings = owner_checkout(tmp_path)
    for n in range(2):
        protect.backup(store, folder, now=day + dt.timedelta(days=n), owner_root=holdings)
        got = offsite.run(folder, keep=1, client=drive, media=lambda p: p)
        assert got["ok"], got
    assert drive.live(".owner.tar.gz.enc") == ["counterread-20261202T104000Z.owner.tar.gz.enc"]
    sent = next(i for i, f in drive.items.items() if f["name"].endswith(".owner.tar.gz.enc"))
    (tmp_path / "owner.enc").write_bytes(drive.data[sent])
    opened = offsite.decrypt(tmp_path / "owner.enc", tmp_path / "owner.tar", SECRET)
    assert opened.read_bytes() == (folder / "counterread-20261202T104000Z.owner.tar").read_bytes()


def test_a_failed_upload_is_recorded_and_the_doctor_reports_it(
    store: KernelStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "backups"
    protect.backup(store, folder)
    monkeypatch.delenv("DCF_GSHEETS_CREDENTIALS", raising=False)
    monkeypatch.setenv("EARNINGS_SUMMARY_SECRETS_DIR", str(tmp_path / "no-secrets"))
    got = offsite.run(folder, keep=30)
    assert not got["ok"] and got["problem"].startswith("DriveError: no Google credentials")
    protect.drill(folder, tmp_path / "scratch")
    problems = protect.backup_problems(folder, dt.datetime.now(dt.UTC))
    assert problems == [f"off-host backup failed: {got['problem']}"]
    assert offsite.run(tmp_path / "none", keep=30)["ok"] is False


def test_a_failed_upload_still_releases_the_sealed_file(tmp_path: Path) -> None:
    """On Windows an open upload handle blocks deleting the sealed copy; it is closed even
    when the upload fails, so the real upload error is what surfaces."""
    from kernel import offsite

    closed: list[bool] = []

    class Stream:
        def close(self) -> None:
            closed.append(True)

    class Body:
        def stream(self) -> Stream:
            return Stream()

    class Request:
        def next_chunk(self, num_retries: int) -> tuple[None, None]:
            raise offsite.OffsiteError("network down")

    class Files:
        def create(self, **_: object) -> Request:
            return Request()

    class Client:
        def files(self) -> Files:
            return Files()

    path = tmp_path / "x.gz.enc"
    path.write_bytes(b"sealed")
    with pytest.raises(offsite.OffsiteError, match="network down"):
        offsite.put(Client(), "root", path, lambda _p: Body())
    assert closed == [True]
