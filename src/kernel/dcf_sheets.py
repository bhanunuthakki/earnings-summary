"""``dcf_sheets``: push a kernel DCF workbook to Google Sheets and pull the owner's edits back.

The legacy round trip (``execution/dcf_sheets.py``) with the same credential files: env
``DCF_GSHEETS_CREDENTIALS`` / ``DCF_GSHEETS_TOKEN``, else ``gsheets_credentials.json`` /
``gsheets_token.json`` in the secrets directory. A service-account key or a saved OAuth token
works here; a first OAuth consent still runs ``python execution/dcf_sheets.py auth`` until K9.
Credentials are never printed, logged or stored; errors name the file path only.

``push`` creates the kernel's own Sheet once (never the legacy ``gsheet_id``, which holds the
owner's legacy workbook) and later replaces its contents; the Sheet id is a ``runs`` row
(job ``dcf_sheet:<T>``). ``pull`` exports that Sheet as xlsx and imports its Inputs as a run.
"""

from __future__ import annotations

import datetime as dt
import importlib
import json
import operator
import os
import tempfile
from pathlib import Path
from typing import Any

from kernel import dcf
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
        raise dcf.DcfError(f"no Google credentials at {path} (see execution/dcf_sheets.py auth)")
    try:
        kind = json.loads(path.read_text("utf-8")).get("type")
    except (OSError, ValueError, AttributeError) as error:
        raise dcf.DcfError(f"unreadable credential file {path}") from error
    try:
        if kind == "service_account":
            module = importlib.import_module("google.oauth2.service_account")
            creds = module.Credentials.from_service_account_file(str(path), scopes=SCOPES)
        else:
            token = (
                path
                if kind == "authorized_user"
                else secret("gsheets_token.json", "DCF_GSHEETS_TOKEN")
            )
            module = importlib.import_module("google.oauth2.credentials")
            creds = module.Credentials.from_authorized_user_file(str(token), SCOPES)
            if not creds.valid and creds.refresh_token:
                creds.refresh(importlib.import_module("google.auth.transport.requests").Request())
        build = importlib.import_module("googleapiclient.discovery").build
    except ImportError as error:
        raise dcf.DcfError(
            "Google client libraries are not installed (google-api-python-client)"
        ) from error
    except Exception as error:  # a Google auth failure; its text never holds the secret
        raise dcf.DcfError(f"Google sign-in failed ({type(error).__name__})") from error
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _media(path: Path) -> Any:
    http = importlib.import_module("googleapiclient.http")
    return http.MediaFileUpload(str(path), mimetype=XLSX, resumable=False)


def sheet_id(store: KernelStore, ticker: str) -> str | None:
    runs = store.runs(f"dcf_sheet:{ticker}")
    return str(json.loads(runs[-1]["detail_json"])["sheet_id"]) if runs else None


def push(
    store: KernelStore,
    ticker: str,
    client: Any,
    *,
    share_with: str | None = None,
    media: Any = _media,
) -> dict[str, Any]:
    """Export the latest run (live formulas) and upload it; the first push creates the Sheet."""
    row = dcf.latest(store, ticker)
    if row is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    known = sheet_id(store, ticker)
    with tempfile.TemporaryDirectory() as tmp:
        path = dcf.export_sheet(row, Path(tmp) / f"{ticker}.xlsx")
        body = media(path)
        files = client.files()
        if known:
            send(files.update(fileId=known, media_body=body))
            new_id = known
        else:
            meta = {"name": f"{ticker} DCF (Counterread)", "mimeType": SHEET}
            new_id = str(send(files.create(body=meta, media_body=body, fields="id"))["id"])
            if share_with:
                grant = {"type": "user", "role": "writer", "emailAddress": share_with}
                send(
                    client.permissions().create(
                        fileId=new_id, body=grant, sendNotificationEmail=False, fields="id"
                    )
                )
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    store.begin()
    store.insert_one(
        "runs",
        {
            "job": f"dcf_sheet:{ticker}",
            "started_at": stamp,
            "ended_at": stamp,
            "status": "ok",
            "reason_code": None,
            "detail_json": json.dumps({"sheet_id": new_id, "from_run": f"[s:{row['id']}]"}),
        },
    )
    store.commit()
    url = f"https://docs.google.com/spreadsheets/d/{new_id}/edit"
    return {"sheet_id": new_id, "url": url, "created": not known, "run": f"[s:{row['id']}]"}


def pull(store: KernelStore, ticker: str, client: Any, *, on: str) -> Any:
    """Download the Sheet as xlsx and save its Inputs as a new run (``dcf.import_sheet``)."""
    known = sheet_id(store, ticker)
    if known is None:
        raise dcf.DcfError(f"{ticker}: no kernel Sheet yet; push one first")
    data = send(client.files().export(fileId=known, mimeType=XLSX))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{ticker}.xlsx"
        path.write_bytes(data)
        return dcf.import_sheet(store, ticker, path, on=on)
