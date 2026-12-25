"""``dcf_sheets``: push a kernel DCF workbook to Google Sheets and pull the owner's edits back.

The legacy round trip (``execution/dcf_sheets.py``) with the same credential files: env
``DCF_GSHEETS_CREDENTIALS`` / ``DCF_GSHEETS_TOKEN``, else ``gsheets_credentials.json`` /
``gsheets_token.json`` in the secrets directory. A service-account key or a saved OAuth token
works here; ``kernel dcf auth`` runs the first OAuth consent and saves the token (mode 0600).
Credentials are never printed, logged or stored elsewhere; errors name the file path only.

One Sheet per company: ``push`` creates the kernel's own Sheet on the first push (never the
legacy ``gsheet_id``, which holds the owner's legacy workbook) and later updates it in place.
Each push and pull is a ``runs`` row (job ``dcf_sheet:<T>``) with the Sheet id and Drive's
``modifiedTime``. A push refuses when the Sheet changed after the last push or pull (the owner
edited it), unless the caller says to overwrite; Google's version history keeps every state.
A push stores the workbook's cell map and layout version and sends no workbook that fails
``dcf_check``. ``pull`` exports that Sheet as xlsx and saves the owner's edits as a run.
"""

from __future__ import annotations

import datetime as dt
import json
import operator
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from kernel import dcf, dcf_check, dcf_import, dcf_workbook, gdrive, issuers
from kernel.store import KernelStore

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEET = "application/vnd.google-apps.spreadsheet"
send = operator.methodcaller("execute")  # a Drive request runs when executed


def secret(name: str, env: str) -> Path:
    """A credential file's path (the legacy resolution order); the file is never read here."""
    if os.environ.get(env, "").strip():
        return Path(os.environ[env].strip()).expanduser()
    root = os.environ.get("EARNINGS_SUMMARY_SECRETS_DIR", "").strip()
    appdata = os.environ.get("APPDATA", "").strip()
    base = (
        Path(root).expanduser()
        if root
        else (Path(appdata) / "earnings-summary" / "secrets")
        if appdata
        else Path.home() / ".config/earnings-summary/secrets"
    )
    return base / name


def drive() -> Any:
    """A Drive v3 client from the service-account key or the saved OAuth token."""
    path = secret("gsheets_credentials.json", "DCF_GSHEETS_CREDENTIALS")
    if not path.is_file():
        raise dcf.DcfError(f"no Google credentials at {path} (then run kernel dcf auth)")
    try:
        kind = json.loads(path.read_text("utf-8")).get("type")
    except (OSError, ValueError, AttributeError) as error:
        raise dcf.DcfError(f"unreadable credential file {path}") from error
    try:
        creds: gdrive.TokenSource
        if kind == "service_account":
            creds = gdrive.ServiceAccountCredentials.from_service_account_file(path, SCOPES)
        else:
            token = (
                path
                if kind == "authorized_user"
                else secret("gsheets_token.json", "DCF_GSHEETS_TOKEN")
            )
            if not token.is_file():
                raise dcf.DcfError(f"no OAuth token at {token}; run kernel dcf auth once")
            user_creds = gdrive.UserCredentials.from_authorized_user_file(token, SCOPES)
            if not user_creds.valid and user_creds.refresh_token:
                user_creds.refresh()
            creds = user_creds
    except dcf.DcfError:
        raise
    except Exception as error:  # a Google auth failure; its text never holds the secret
        raise dcf.DcfError(f"Google sign-in failed ({type(error).__name__})") from error
    return gdrive.Client(creds)


def _consent(client_secrets: Path) -> Any:
    return gdrive.consent_local_server(client_secrets, SCOPES)


def authorize(consent: Callable[[Path], Any] = _consent) -> Path:
    """The first OAuth consent: a browser sign-in with the OAuth client file, then the token
    is saved owner-only. Returns the token path; the token is never printed."""
    path = secret("gsheets_credentials.json", "DCF_GSHEETS_CREDENTIALS")
    if not path.is_file():
        raise dcf.DcfError(f"no Google OAuth client file at {path}")
    try:
        loaded: object = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        raise dcf.DcfError(f"unreadable credential file {path}") from error
    kind = cast(dict[str, Any], loaded).get("type") if isinstance(loaded, dict) else None
    if kind == "service_account":
        raise dcf.DcfError("the credential is a service account: no consent is needed")
    if kind == "authorized_user":
        raise dcf.DcfError(f"{path} already holds a saved token: no consent is needed")
    try:
        creds = consent(path)
    except Exception as error:  # a Google auth failure; its text never holds the secret
        raise dcf.DcfError(f"Google consent failed ({type(error).__name__})") from error
    token = secret("gsheets_token.json", "DCF_GSHEETS_TOKEN")
    token.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(str(creds.to_json()))
    token.chmod(0o600)
    return token


def upload_body(path: Path) -> Any:
    """The upload body from bytes in memory: an open file handle on Windows stopped the
    temporary folder's cleanup after the Sheet was made."""
    return gdrive.MemoryUpload(path.read_bytes(), mimetype=XLSX)


class SheetEditedError(dcf.DcfError):
    """The owner edited the Sheet after the last push or pull: pull first, or overwrite."""


def _last(store: KernelStore, ticker: str, op: str | None = None) -> dict[str, Any] | None:
    """The newest record of the Sheet, or of its pushes or pulls alone."""
    canon = issuers.kernel_ticker(ticker)
    all_runs = [
        run for alias in issuers.ticker_aliases(canon) for run in store.runs(f"dcf_sheet:{alias}")
    ]
    for run in sorted(
        all_runs, key=lambda r: (str(r["started_at"] or ""), int(r["id"])), reverse=True
    ):
        loaded: object = json.loads(run["detail_json"] or "{}")
        detail = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
        if op is None or detail.get("op") == op:
            return detail | {"at": str(run["started_at"] or "")}
    return None


def sheet_id(store: KernelStore, ticker: str) -> str | None:
    last = _last(store, ticker)
    return str(last["sheet_id"]) if last else None


def _run_id(cite: object) -> int | None:
    m = re.search(r"\[s:(\d+)\]", str(cite or ""))
    return int(m.group(1)) if m else None


def sheet_status(store: KernelStore, ticker: str) -> dict[str, Any]:
    """Compare the latest local DCF run against the last Sheet push/pull (manual push only):
    returns ``synced``, ``behind``, ``pending_push``, or ``unlinked``."""
    canon = issuers.kernel_ticker(ticker)
    latest_dcf = dcf.latest(store, canon)
    last = _last(store, canon)
    if last is None:
        return {
            "status": "pending_push" if latest_dcf is not None else "unlinked",
            "sheet_id": None,
            "latest_run": int(latest_dcf["id"]) if latest_dcf is not None else None,
        }
    synced_id = _run_id(last.get("from_run")) or _run_id(last.get("to_run"))
    latest_id = int(latest_dcf["id"]) if latest_dcf is not None else None
    behind = latest_id is not None and (synced_id is None or latest_id > synced_id)
    behind = behind or bool(last.get("shows_older_run"))
    return {
        "status": "behind" if behind else "synced",
        "sheet_id": str(last["sheet_id"]),
        "synced_run": synced_id,
        "latest_run": latest_id,
    }


def _instant(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _modified(client: Any, file_id: str) -> str | None:
    found: object = send(client.files().get(fileId=file_id, fields="modifiedTime"))
    stamp = cast(dict[str, Any], found).get("modifiedTime") if isinstance(found, dict) else None
    return str(stamp) if stamp else None


def edited_since(store: KernelStore, ticker: str, client: Any) -> str | None:
    """Drive's ``modifiedTime`` when the Sheet changed after the last push or pull, else None.
    A record without Drive's time (an earlier push) compares with its own clock, 60 s grace."""
    last = _last(store, ticker)
    if last is None:
        return None
    now = _modified(client, str(last["sheet_id"]))
    if now is None:
        return None
    seen = last.get("modified_time")
    if seen:
        return now if _instant(now) > _instant(str(seen)) else None
    grace = _instant(last["at"]) + dt.timedelta(seconds=60) if last["at"] else None
    return now if grace is None or _instant(now) > grace else None


def _record(store: KernelStore, ticker: str, detail: dict[str, Any]) -> None:
    canon = issuers.kernel_ticker(ticker)
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    own = not store.in_transaction
    if own:
        store.begin()
    store.insert_one(
        "runs",
        {
            "job": f"dcf_sheet:{canon}",
            "started_at": stamp,
            "ended_at": stamp,
            "status": "ok",
            "reason_code": None,
            "detail_json": json.dumps(detail),
        },
    )
    if own:
        store.commit()


def _workbook(store: KernelStore, row: sqlite3.Row, path: Path) -> dict[str, Any]:
    """Write the workbook of a run and what the record keeps of it. A workbook with a blocking
    finding is not sent."""
    engine = str(dcf.detail_of(row)["engine"])
    if not dcf_workbook.layout_supported(engine):
        dcf.export_sheet(row, path, store)
        return {}
    cell_map = dcf_workbook.write(row, path, store)
    if blocks := dcf_check.check(store, row, path).blocks:
        more = f" (and {len(blocks) - 1} more)" if blocks[1:] else ""
        raise dcf.DcfError(f"{row['ticker']}: nothing was pushed; {blocks[0]}{more}")
    return {"layout_version": cell_map["layout_version"], "cell_map": cell_map}


def push(
    store: KernelStore,
    ticker: str,
    client: Any,
    *,
    share_with: str | None = None,
    overwrite: bool = False,
    media: Any = upload_body,
) -> dict[str, Any]:
    """Export the latest run (live formulas) and upload it; the first push creates the Sheet.
    Refuses when the owner edited the Sheet since the last push or pull, unless ``overwrite``."""
    ticker = issuers.kernel_ticker(ticker)
    row = dcf.latest(store, ticker)
    if row is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    known = sheet_id(store, ticker)
    edited = edited_since(store, ticker, client) if known and not overwrite else None
    if edited:
        raise SheetEditedError(
            f"{ticker}: the Sheet was edited at {edited}, after the last push or pull; "
            "pull first, or push with overwrite to replace those edits"
        )
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / f"{ticker}.xlsx"
        kept = _workbook(store, row, path)
        body = media(path)
        files = client.files()
        if known:
            sent = send(files.update(fileId=known, media_body=body, fields="id,modifiedTime"))
            new_id = known
        else:
            meta = {"name": f"{ticker} DCF (Counterread)", "mimeType": SHEET}
            sent = send(files.create(body=meta, media_body=body, fields="id,modifiedTime"))
            new_id = str(sent["id"])
            if share_with:
                grant = {"type": "user", "role": "writer", "emailAddress": share_with}
                send(
                    client.permissions().create(
                        fileId=new_id, body=grant, sendNotificationEmail=False, fields="id"
                    )
                )
    given: object = sent
    modified = cast(dict[str, Any], given).get("modifiedTime") if isinstance(given, dict) else None
    _record(
        store,
        ticker,
        {
            "sheet_id": new_id,
            "op": "push",
            "from_run": f"[s:{row['id']}]",
            "modified_time": modified or _modified(client, new_id),
            "overwrote": bool(overwrite and known),
            **kept,
        },
    )
    url = f"https://docs.google.com/spreadsheets/d/{new_id}/edit"
    return {"sheet_id": new_id, "url": url, "created": not known, "run": f"[s:{row['id']}]"}


def pull(
    store: KernelStore, ticker: str, client: Any, *, on: str, reason: str | None = None
) -> Any:
    """Download the Sheet as xlsx and save the owner's edits as a new run
    (``dcf.import_sheet``); without edits the latest run is the answer. The pull is recorded with
    the Sheet's ``modifiedTime``, so the next push sees it."""
    ticker = issuers.kernel_ticker(ticker)
    known = sheet_id(store, ticker)
    if known is None:
        raise dcf.DcfError(f"{ticker}: no kernel Sheet yet; push one first")
    modified = _modified(client, known)
    data = send(client.files().export(fileId=known, mimeType=XLSX))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / f"{ticker}.xlsx"
        path.write_bytes(data)
        sent = _last(store, ticker, "push") or {}
        row = dcf.import_sheet(
            store,
            ticker,
            path,
            on=on,
            reason=reason,
            cell_map=cast("dict[str, Any] | None", sent.get("cell_map")),
            pushed=sent.get("from_run"),
        )
        # The Sheet can still show an older run than the one its edits were added to.
        old = "cell_map" in sent and not dcf_import.shows(path, row)
    detail = {"sheet_id": known, "op": "pull", "to_run": f"[s:{row['id']}]"}
    _record(store, ticker, detail | {"modified_time": modified, "shows_older_run": old})
    return row
