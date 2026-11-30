"""``kernel offsite`` and ``kernel decrypt``: an encrypted copy of the newest backup off the host.

Legacy ``backup_db`` uploaded an AES-256-GCM-encrypted gzip of the legacy database to an
app-owned Google Drive folder every day (``cron/backup_db.py``,
``execution/upload_drive_backups.py``). This does the same for the kernel with the same parts,
so one key and one sign-in serve both until K9:

- key: the legacy backup key file (env ``ES_DB_BACKUP_KEY_FILE``, else
  ``backup_encryption.key`` in the secrets directory). It is read, never created, printed or
  logged; a missing key fails the upload.
- envelope: the legacy format (``ESDB\\0``, a JSON header with the key id, a 12-byte nonce, the
  ciphertext of a gzip stream, the 16-byte tag), so legacy ``decrypt_file`` reads it too.
- sign-in: ``dcf_sheets.drive()`` (scope ``drive.file``: the app sees only its own files).
- layout: ``Windows headless backups/counterread-db-backups/`` holds ``<backup>.db.gz.enc``,
  ``<backup>.json.gz.enc`` and ``<backup>.owner.tar.gz.enc`` (the thesis and owner files); its ``blobs/`` holds ``<sha256>.gz.enc``, each uploaded once (a
  blob never changes). The newest ``keep`` databases stay (owner: 30 daily); older ones go to
  the Drive trash, and only files with the kernel backup's own name and owner tag are touched.
  Every upload is checked against the size and MD5 that Drive reports.

The verdict is ``offsite-latest.json`` in the local backup folder; the doctor reads it.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import importlib
import json
import os
import re
import struct
import tempfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from kernel import dcf, dcf_sheets

MAGIC = b"ESDB\x00"
VERSION = 1
NONCE, TAG, CHUNK = 12, 16, 1 << 20
FOLDERS = ("Windows headless backups", "counterread-db-backups")
FOLDER_MIME = "application/vnd.google-apps.folder"
OWNER = "counterread-backup"
RECORD = "offsite-latest.json"
Media = Callable[[Path], Any]


class OffsiteError(RuntimeError):
    """A missing key, a bad envelope or a Drive check that failed (no secret in the text)."""


def key() -> bytes:
    path = dcf_sheets.secret("backup_encryption.key", "ES_DB_BACKUP_KEY_FILE")
    if not path.is_file():
        raise OffsiteError(f"backup encryption key is missing at {path}")
    try:
        raw = base64.b64decode(path.read_text("ascii").strip(), altchars=b"-_", validate=True)
    except (OSError, ValueError, binascii.Error) as error:
        raise OffsiteError(f"cannot read the backup encryption key at {path}") from error
    if len(raw) != 32:
        raise OffsiteError(f"the backup encryption key at {path} is not 256-bit")
    return raw


def _key_id(secret: bytes) -> str:
    return hashlib.sha256(secret).hexdigest()[:16]


def encrypt(source: Path, target: Path, secret: bytes) -> Path:
    """Gzip ``source`` and seal it in the legacy envelope at ``target``."""
    header = json.dumps(
        {
            "created_at": dt.datetime.now(dt.UTC).isoformat(),
            "key_id": _key_id(secret),
            "source_name": target.name.removesuffix(".enc"),
            "version": VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    prefix = MAGIC + struct.pack(">I", len(header)) + header
    nonce = os.urandom(NONCE)
    sealer = Cipher(algorithms.AES(secret), modes.GCM(nonce)).encryptor()
    sealer.authenticate_additional_data(prefix)
    packer = zlib.compressobj(6, zlib.DEFLATED, 31)  # 31: a gzip stream
    with source.open("rb") as src, target.open("wb") as out:
        out.write(prefix + nonce)
        while chunk := src.read(CHUNK):
            out.write(sealer.update(packer.compress(chunk)))
        out.write(sealer.update(packer.flush()) + sealer.finalize() + sealer.tag)
    return target


def decrypt(source: Path, target: Path, secret: bytes) -> Path:
    """Open one envelope: authenticate it, then write the plain bytes to ``target``."""
    total = source.stat().st_size
    with source.open("rb") as src:
        if src.read(len(MAGIC)) != MAGIC:
            raise OffsiteError(f"{source.name} is not a backup envelope")
        (length,) = struct.unpack(">I", src.read(4))
        header_bytes = src.read(length)
        header = json.loads(header_bytes)
        if header.get("key_id") != _key_id(secret):
            raise OffsiteError(f"{source.name} was sealed with another key")
        prefix = MAGIC + struct.pack(">I", length) + header_bytes
        nonce = src.read(NONCE)
        src.seek(total - TAG)
        tag = src.read(TAG)
        src.seek(len(prefix) + NONCE)
        opener = Cipher(algorithms.AES(secret), modes.GCM(nonce, tag)).decryptor()
        opener.authenticate_additional_data(prefix)
        unpacker = zlib.decompressobj(31)
        partial = target.with_name(f".{target.name}.partial")
        remaining = total - len(prefix) - NONCE - TAG
        try:
            with partial.open("wb") as out:
                while remaining > 0:
                    chunk = src.read(min(CHUNK, remaining))
                    remaining -= len(chunk)
                    out.write(unpacker.decompress(opener.update(chunk)))
                out.write(unpacker.decompress(opener.finalize()) + unpacker.flush())
            partial.replace(target)  # only after the tag checked
        except (InvalidTag, zlib.error):
            raise OffsiteError(f"{source.name} is damaged: its tag does not check") from None
        finally:
            partial.unlink(missing_ok=True)
    return target


def decrypt_all(source: Path, target: Path, secret: bytes) -> list[str]:
    """Open one envelope, or every ``*.gz.enc`` in a folder (downloaded blobs) into ``target``."""
    if source.is_file():
        return [decrypt(source, target, secret).name]
    target.mkdir(parents=True, exist_ok=True)
    return [
        decrypt(p, target / p.name.removesuffix(".gz.enc"), secret).name
        for p in sorted(source.glob("*.gz.enc"))
    ]


# --- Drive -----------------------------------------------------------------------------------


def _children(client: Any, parent: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        listed = client.files().list(
            q=f"'{parent}' in parents and trashed = false",
            spaces="drive",
            fields="nextPageToken,files(id,name,mimeType,size,md5Checksum,appProperties)",
            pageSize=1000,
            pageToken=token,
        )
        page = cast(dict[str, Any], dcf_sheets.send(listed))
        found += cast(list[dict[str, Any]], page.get("files", []))
        token = page.get("nextPageToken")
        if not token:
            return found


def _folder(client: Any, parent: str, name: str) -> str:
    same = [
        f for f in _children(client, parent) if f["name"] == name and f["mimeType"] == FOLDER_MIME
    ]
    if len(same) > 1:
        raise OffsiteError(f"more than one Drive folder named {name!r}")
    if same:
        return str(same[0]["id"])
    body = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]}
    return str(dcf_sheets.send(client.files().create(body=body, fields="id"))["id"])


def _md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _media(path: Path) -> Any:
    http = importlib.import_module("googleapiclient.http")
    return http.MediaFileUpload(str(path), mimetype="application/octet-stream", resumable=True)


def put(client: Any, parent: str, path: Path, media: Media) -> None:
    body = {"name": path.name, "parents": [parent], "appProperties": {"backup_owner": OWNER}}
    upload = media(path)
    request = client.files().create(body=body, media_body=upload, fields="id,size,md5Checksum")
    done = None
    try:
        while done is None:
            _, done = request.next_chunk(num_retries=5)
    finally:  # release the file on Windows, so the sealed copy can be deleted
        handle: Any = upload.stream() if hasattr(upload, "stream") else None
        if handle is not None:
            handle.close()
    if int(done.get("size", -1)) != path.stat().st_size or done.get("md5Checksum") != _md5(path):
        raise OffsiteError(f"Drive did not store {path.name} intact")


def _stamp(name: str) -> str:
    return name.split(".", 1)[0].rsplit("-", 1)[-1]


def upload(
    client: Any, backup: Path, secret: bytes, *, keep: int, media: Media = _media
) -> dict[str, Any]:
    """Seal and upload one local backup (database, manifest, new blobs); trash old databases."""
    if keep < 1:
        raise ValueError("keep at least one off-host backup")
    parent = "root"
    for name in FOLDERS:
        parent = _folder(client, parent, name)
    blobs = _folder(client, parent, "blobs")
    held = {f["name"] for f in _children(client, parent)}
    held_blobs = {f["name"] for f in _children(client, blobs)}
    sent: list[str] = []
    new_blobs = 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for source in (backup, backup.with_suffix(".json"), backup.with_suffix(".owner.tar")):
            if not source.is_file():  # a backup made without the owner files
                continue
            sealed = Path(tmp) / f"{source.name}.gz.enc"
            if sealed.name not in held:
                put(client, parent, encrypt(source, sealed, secret), media)
                sent.append(sealed.name)
            sealed.unlink(missing_ok=True)
        folder = backup.with_name(backup.name + ".blobs")
        for blob in sorted(folder.iterdir()) if folder.is_dir() else []:
            sealed = Path(tmp) / f"{blob.name}.gz.enc"
            if sealed.name not in held_blobs:
                put(client, blobs, encrypt(blob, sealed, secret), media)
                sealed.unlink()
                new_blobs += 1
    named = re.compile(rf"^{re.escape(backup.stem.rsplit('-', 1)[0])}-\d{{8}}T\d{{6}}Z\.")
    files = {  # only the kernel's own named backups are ever trashed
        f["name"]: f
        for f in _children(client, parent)
        if named.match(f["name"]) and (f.get("appProperties") or {}).get("backup_owner") == OWNER
    }
    databases = sorted((n for n in files if n.endswith(".db.gz.enc")), key=_stamp)
    trashed: list[str] = []
    for name in databases[:-keep]:
        for old in (name, *(name.replace(".db.", f".{x}.") for x in ("json", "owner.tar"))):
            if old in files:
                gone = client.files().update(fileId=files[old]["id"], body={"trashed": True})
                dcf_sheets.send(gone)
                trashed.append(old)
    return {
        "backup": backup.name,
        "uploaded": sent,
        "blobs_uploaded": new_blobs,
        "kept": len(databases[-keep:]),
        "trashed": trashed,
    }


def run(folder: Path, *, keep: int, client: Any = None, media: Media = _media) -> dict[str, Any]:
    """Upload the newest backup in ``folder`` and record the verdict there."""
    from kernel import protect  # protect reads this module's record

    found = protect.backups(folder) if folder.is_dir() else []
    verdict: dict[str, Any] = {"created_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    if not found:
        verdict |= {"ok": False, "problem": f"no backup in {folder}"}
    else:
        try:
            done = upload(client or dcf_sheets.drive(), found[-1], key(), keep=keep, media=media)
            verdict |= {"ok": True, **done}
        except Exception as error:  # the type and our own text only: never a provider payload
            text = str(error) if isinstance(error, (OffsiteError, dcf.DcfError)) else ""
            verdict |= {"ok": False, "problem": f"{type(error).__name__}: {text}".rstrip(": ")}
    if folder.is_dir():
        (folder / RECORD).write_text(json.dumps(verdict, indent=2), encoding="utf-8")
    return verdict
