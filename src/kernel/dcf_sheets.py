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

``link`` makes a Sheet that already exists the company's Sheet, ``index`` lists every followed
company with its tier, run, Sheet, review and grade, and ``push_all`` brings the Sheets up to
date. A Sheet in the trash or gone from Drive is ``trashed``: nothing is sent to it.
"""

from __future__ import annotations

import datetime as dt
import json
import operator
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast

from kernel import (
    dcf,
    dcf_check,
    dcf_import,
    dcf_judge,
    dcf_tier,
    dcf_workbook,
    gdrive,
    issuers,
    roster,
)
from kernel.store import KernelStore

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEET = "application/vnd.google-apps.spreadsheet"
FOLDER = "application/vnd.google-apps.folder"
FOLDER_ENV = "DCF_GSHEETS_FOLDER"  # the Drive folder of new Sheets, by name or ID
FOLDER_FILE = "dcf_sheets.json"  # beside the database, for a service that has no owner's env
# Drive can stamp a new Sheet a moment after it answers the upload; an owner takes longer.
SETTLES = dt.timedelta(seconds=10)
_ID = re.compile(r"[A-Za-z0-9_-]{25,}")  # what a Drive ID looks like, and no folder name does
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


class SheetGoneError(dcf.DcfError):
    """The Sheet is in the trash or gone from Drive: restore it, or overwrite to make a new one."""


class WorkbookBlockedError(dcf.DcfError):
    """``dcf_check`` has a blocking finding, so the workbook is not sent."""


def _last(
    store: KernelStore, ticker: str, op: str | None = None, sheet: str | None = None
) -> dict[str, Any] | None:
    """The newest record of the company's Sheet; of one kind (``op``) or one Sheet alone."""
    canon = issuers.kernel_ticker(ticker)
    all_runs = [
        run for alias in issuers.ticker_aliases(canon) for run in store.runs(f"dcf_sheet:{alias}")
    ]
    for run in sorted(
        all_runs, key=lambda r: (str(r["started_at"] or ""), int(r["id"])), reverse=True
    ):
        loaded: object = json.loads(run["detail_json"] or "{}")
        detail = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
        if op in (None, detail.get("op")) and sheet in (None, detail.get("sheet_id")):
            return detail | {"at": str(run["started_at"] or "")}
    return None


def sheet_url(file_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{file_id}/edit"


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


class _File(NamedTuple):
    """A Drive file as it is now."""

    modified: str | None
    gone: str = ""  # why nothing can be read from it or sent to it
    mime: str = ""
    name: str = ""


def _look(client: Any, file_id: str) -> _File:
    """A file in the trash still answers and takes an update, so a push there would be lost."""
    fields = "name,mimeType,modifiedTime,trashed"
    try:
        found = cast(dict[str, Any], send(client.files().get(fileId=file_id, fields=fields)))
    except gdrive.DriveError as error:
        if error.status != 404:
            raise
        return _File(None, "is not in Drive, or this app cannot see it")
    stamp, gone = found.get("modifiedTime"), "is in the Drive trash" if found.get("trashed") else ""
    mime, name = str(found.get("mimeType") or ""), str(found.get("name") or "")
    return _File(str(stamp) if stamp else None, gone, mime, name)


def _present(client: Any, ticker: str, file_id: str, way_out: str) -> _File:
    file = _look(client, file_id)
    if file.gone:
        raise SheetGoneError(f"{ticker}: the Sheet {file.gone}; {way_out}")
    return file


def _edited(last: dict[str, Any], now: str | None) -> str | None:
    if now is None:
        return None
    seen = last.get("modified_time")
    if seen:
        return now if _instant(now) > _instant(str(seen)) + SETTLES else None
    if last.get("op") == "link":  # a Sheet the kernel never read: all of it can be the owner's
        return now
    grace = _instant(last["at"]) + dt.timedelta(seconds=60) if last["at"] else None
    return now if grace is None or _instant(now) > grace else None


def edited_since(store: KernelStore, ticker: str, client: Any) -> str | None:
    """Drive's ``modifiedTime`` when the Sheet changed after the last push or pull, else None. A
    change within ``SETTLES`` of it is Drive's own. A record without Drive's time (an earlier push)
    compares with its own clock, 60 s grace."""
    last = _last(store, ticker)
    if last is None:
        return None
    canon = issuers.kernel_ticker(ticker)
    return _edited(last, _present(client, canon, str(last["sheet_id"]), "restore it").modified)


def sheet_health(store: KernelStore, ticker: str, client: Any = None) -> dict[str, Any]:
    """The state of a company's Sheet, and why: ``in_sync``, ``sheet_behind``, ``owner_edited``,
    ``unlinked`` (a model and no Sheet), ``trashed`` or ``no_model``. Only a look in Drive
    (``client``) finds an edit or a missing Sheet; ``drive_checked`` says if there was one."""
    canon = issuers.kernel_ticker(ticker)
    local, last = sheet_status(store, canon), _last(store, canon)

    def said(state: str, why: str) -> dict[str, Any]:
        known = str(last["sheet_id"]) if last else None
        return {
            "state": state,
            "why": why,
            "sheet_id": known,
            "url": sheet_url(known) if known else None,
            "drive_checked": bool(last and client is not None),
        }

    if last is None:
        if local["latest_run"] is None:
            return said("no_model", "no DCF is stored")
        return said("unlinked", "the model has no Sheet yet")
    known = str(last["sheet_id"])
    file = _look(client, known) if client is not None else None
    if file and file.gone:
        return said("trashed", f"the Sheet {file.gone}")
    if local["latest_run"] is None:
        return said("no_model", "a Sheet is linked and no DCF is stored")
    if edited := _edited(last, file.modified) if file else None:
        return said("owner_edited", f"the Sheet changed at {edited}, after the last push or pull")
    if last.get("op") == "link" and not last.get("modified_time"):
        return said("owner_edited", "the linked Sheet holds contents the kernel never read")
    if local["status"] == "behind":
        return said("sheet_behind", f"the Sheet does not show run {local['latest_run']}")
    sent = _last(store, canon, "push", known)
    if sent and sent.get("layout_version") != dcf_workbook.LAYOUT_VERSION:
        return said("sheet_behind", "the Sheet has an older workbook layout")
    return said("in_sync", f"the Sheet shows run {local['latest_run']}")


def _record(store: KernelStore, ticker: str, detail: dict[str, Any]) -> None:
    stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    store.log_run(f"dcf_sheet:{issuers.kernel_ticker(ticker)}", detail, at=stamp)


def _settled(client: Any, file_id: str, sent: object) -> str | None:
    """Drive's own time of a Sheet just sent. The answer to the upload can hold an earlier one, and
    stands in when the look fails: the Sheet is there and must be recorded."""
    answered = cast(dict[str, Any], sent).get("modifiedTime") if isinstance(sent, dict) else None
    try:
        return _look(client, file_id).modified or answered
    except gdrive.DriveError:
        return answered


def wanted_folder(store: KernelStore, folder: str | None = None) -> str | None:
    """The Drive folder of new Sheets: the one asked for, ``DCF_GSHEETS_FOLDER``, or the ``folder``
    of ``dcf_sheets.json`` beside the database, which each account that runs the kernel reads."""
    if found := (folder or "").strip() or os.environ.get(FOLDER_ENV, "").strip():
        return found
    path = store.path.with_name(FOLDER_FILE)
    if not path.is_file():
        return None
    try:
        held: object = json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError) as error:
        raise dcf.DcfError(f"unreadable Sheets settings {path}") from error
    named = cast(dict[str, Any], held).get("folder") if isinstance(held, dict) else None
    if not isinstance(named, str) or not named.strip():
        raise dcf.DcfError(f'{path} names no Drive folder; it holds {{"folder": "<name or ID>"}}')
    return named.strip()


def folder_id(client: Any, folder: str) -> str:
    """The Drive folder of new Sheets, from its ID, its address or its name. A name with no folder
    yet makes one; only a folder this app made can be found."""
    folder = folder.strip()
    given = re.search(r"/folders/([A-Za-z0-9_-]+)", folder)
    if given or _ID.fullmatch(folder):
        known = given[1] if given else folder
        found = _look(client, known)
        if found.gone or found.mime != FOLDER:
            why = found.gone or "is a file and not a folder"
            raise dcf.DcfError(f"the Drive folder {known} {why}; give a folder name to make one")
        return known
    if not folder:
        raise dcf.DcfError("the Drive folder has no name")
    name = folder.replace("\\", "\\\\").replace("'", "\\'")
    listed = client.files().list(
        q=f"mimeType = '{FOLDER}' and name = '{name}' and trashed = false",
        fields="files(id)",
    )
    same = cast(list[dict[str, Any]], send(listed).get("files") or [])
    if len(same) > 1:
        raise dcf.DcfError(f"more than one Drive folder is named {folder!r}; give its ID")
    if same:
        return str(same[0]["id"])
    body = {"name": folder, "mimeType": FOLDER}
    return str(send(client.files().create(body=body, fields="id"))["id"])


def _workbook(store: KernelStore, row: sqlite3.Row, path: Path) -> dict[str, Any]:
    """Write the workbook of a run and what the record keeps of it. A workbook with a blocking
    finding is not sent."""
    cell_map = dcf_workbook.write(row, path, store)
    if blocks := dcf_check.check(store, row, path).blocks:
        more = f" (and {len(blocks) - 1} more)" if blocks[1:] else ""
        raise WorkbookBlockedError(f"{row['ticker']}: nothing was pushed; {blocks[0]}{more}")
    return {"layout_version": cell_map["layout_version"], "cell_map": cell_map}


def push(
    store: KernelStore,
    ticker: str,
    client: Any,
    *,
    share_with: str | None = None,
    overwrite: bool = False,
    folder: str | None = None,
    parent: str | None = None,
    media: Any = upload_body,
) -> dict[str, Any]:
    """Export the latest run (live formulas) and upload it; the first push creates the Sheet, in
    ``wanted_folder`` when there is one; ``parent`` is the ID of a folder already looked up. The Sheet is recorded before it is shared with ``share_with``, so a failed
    share leaves no Sheet the kernel does not know, and the next push can share it. Refuses when
    the owner edited the Sheet since the last push or pull, or when it is gone, unless
    ``overwrite``: that replaces the edits, or makes a new Sheet."""
    ticker = issuers.kernel_ticker(ticker)
    row = dcf.latest(store, ticker)
    if row is None:
        raise dcf.DcfError(f"no DCF stored for {ticker}; start one with kernel dcf new")
    last = _last(store, ticker)
    known = replaced = str(last["sheet_id"]) if last else None
    if last and known:
        file = _look(client, known)
        if file.gone and not overwrite:
            raise SheetGoneError(
                f"{ticker}: the Sheet {file.gone}; restore it or link another one, or push with "
                "overwrite to make a new Sheet"
            )
        if file.gone:
            known = None
        elif not overwrite and (edited := _edited(last, file.modified)):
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
            meta: dict[str, Any] = {"name": f"{ticker} DCF (Counterread)", "mimeType": SHEET}
            if parent is None and (place := wanted_folder(store, folder)):
                parent = folder_id(client, place)
            if parent:
                meta["parents"] = [parent]
            sent = send(files.create(body=meta, media_body=body, fields="id,modifiedTime"))
            new_id = str(sent["id"])
    _record(
        store,
        ticker,
        {
            "sheet_id": new_id,
            "op": "push",
            "from_run": f"[s:{row['id']}]",
            "modified_time": _settled(client, new_id, sent),
            "overwrote": bool(overwrite and known),
            **({"replaced": replaced} if replaced not in (None, new_id) else {}),
            **kept,
        },
    )
    if share_with:
        grant = {"type": "user", "role": "writer", "emailAddress": share_with}
        ask = client.permissions().create(
            fileId=new_id, body=grant, sendNotificationEmail=False, fields="id"
        )
        try:
            send(ask)
        except gdrive.DriveError as error:
            raise dcf.DcfError(
                f"{ticker}: the Sheet {sheet_url(new_id)} is saved and recorded but not shared "
                f"({error}); push {ticker} again with the account to share it"
            ) from error
    return {
        "sheet_id": new_id,
        "url": sheet_url(new_id),
        "created": not known,
        "run": f"[s:{row['id']}]",
    }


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
    modified = _present(client, ticker, known, "restore it, or link another one").modified
    data = send(client.files().export(fileId=known, mimeType=XLSX))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / f"{ticker}.xlsx"
        path.write_bytes(data)
        sent = _last(store, ticker, "push", known) or {}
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


def link(
    store: KernelStore, ticker: str, sheet_id: str, *, save: bool = False, client: Any = None
) -> dict[str, Any]:
    """Make an existing Sheet (its ID or address) the company's Sheet. ``save`` looks in Drive
    first and records it; without it nothing is recorded, and Drive is read only with ``client``.
    A Sheet the kernel never pushed counts as edited, so a push does not replace it unasked."""
    ticker = issuers.kernel_ticker(ticker)
    if store.issuer_id(ticker) is None:
        raise dcf.DcfError(f"{ticker} is not a company in this database")
    given = re.search(r"/d/([A-Za-z0-9_-]+)", sheet_id)
    wanted = given[1] if given else sheet_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", wanted):
        raise dcf.DcfError(f"{ticker}: {wanted!r} is not a Sheet ID or address")
    # Every company with a Sheet on record, also one that left the lists or has no model.
    linked = {issuers.kernel_ticker(job.partition(":")[2]) for job in store.jobs("dcf_sheet:")}
    for other in sorted(linked - {ticker}):
        if (_last(store, other) or {}).get("sheet_id") == wanted:
            raise dcf.DcfError(f"{ticker}: that Sheet is the Sheet of {other}")
    client = drive() if save and client is None else client
    file = None
    if client is not None:
        file = _present(client, ticker, wanted, "this app sees only the Sheets it made")
        if file.mime != SHEET:
            raise dcf.DcfError(f"{ticker}: {wanted} is not a Google Sheet")
    held, before = _last(store, ticker) or {}, _last(store, ticker, sheet=wanted) or {}
    detail: dict[str, Any] = {
        "sheet_id": wanted,
        "op": "link",
        "from_run": before.get("from_run") or before.get("to_run"),
        "modified_time": before.get("modified_time"),
        "shows_older_run": bool(before.get("shows_older_run")),
        "replaced": held.get("sheet_id") if held.get("sheet_id") != wanted else None,
    }
    if save:
        _record(store, ticker, detail)
    return {
        "ticker": ticker,
        "status": "saved" if save else "preview",
        "url": sheet_url(wanted),
        "name": file.name if file else None,
        "drive_checked": file is not None,
        **detail,
    }


def index(
    store: KernelStore,
    *,
    include_watchlist: bool = False,
    check_drive: bool = False,
    client: Any = None,
) -> list[dict[str, Any]]:
    """One row for each Portfolio and Evaluation company: its tier, latest run, Sheet, review and
    grade. A Watchlist name has a row when the owner gave it a tier, or with
    ``include_watchlist``. ``check_drive`` reads each Sheet in Drive; a Sheet that cannot be read
    is ``unknown``, never in sync."""
    client = (client or drive()) if check_drive else None
    today = dt.date.today().isoformat()
    order = [*dcf_tier.OF_LIST]
    found = sorted(roster.groups(store).items(), key=lambda x: (order.index(x[1]), x[0]))
    rows: list[dict[str, Any]] = []
    for ticker, group in found:
        tier = dcf_tier.of(store, ticker, group)
        if group == "Watchlist" and tier.tier == "none" and not include_watchlist:
            continue
        try:
            sheet = sheet_health(store, ticker, client)
        except gdrive.DriveError as error:
            sheet = sheet_health(store, ticker)
            sheet |= {"state": "unknown", "why": f"Drive could not be read ({error})"}
        run, grade = dcf.latest(store, ticker), dcf_judge.standing(store, ticker)
        earlier = grade.earlier if grade else None
        detail = dcf.detail_of(run) if run is not None else {}
        rows.append(
            {
                "ticker": ticker,
                "list": group,
                "tier": tier.state,
                "override": tier.override,
                "run": int(run["id"]) if run is not None else None,
                "run_date": str(run["observed_on"]) if run is not None else None,
                "engine": detail.get("engine"),
                "class": (detail.get("inputs") or {}).get("company_class"),
                "sheet_id": sheet["sheet_id"],
                "url": sheet["url"],
                "sync": sheet["state"],
                "sync_why": sheet["why"],
                "drive_checked": sheet["drive_checked"],
                "review": dcf.review_state(store, run, today).state if run is not None else None,
                "grade": str(grade.detail["result"]) if grade and grade.valid else "ungraded",
                "grade_why": grade.words if grade else "never graded",
                "earlier_grade": earlier.result if earlier else None,
                "earlier_grade_why": earlier.words if earlier else None,
            }
        )
    return rows


def push_all(
    store: KernelStore,
    *,
    folder: str | None = None,
    include_evaluation: bool = True,
    dry_run: bool = True,
    overwrite: bool = False,
    client: Any = None,
    share_with: str | None = None,
    media: Any = upload_body,
) -> list[dict[str, Any]]:
    """Bring the Sheet of each company with a tier up to date; one line for each, with what was
    done and why. It skips a company with no model, a Sheet that is current, edited by the owner
    or gone (``overwrite`` replaces the last two), and a workbook that ``dcf_check`` blocks. One
    failure does not stop the others. ``dry_run`` sends and records nothing; it sees the owner's
    edits only when a ``client`` is given."""
    if not dry_run and client is None:
        client = drive()
    folder = wanted_folder(store, folder)
    place: str | None = None  # looked up once: a new folder is not at once in Drive's list
    lines: list[dict[str, Any]] = []
    for row in index(store, check_drive=client is not None, client=client):
        ticker, sync = str(row["ticker"]), str(row["sync"])
        if row["list"] == "Evaluation" and not include_evaluation:
            continue
        line = {"ticker": ticker, "list": row["list"], "tier": row["tier"], "url": row["url"]}
        lines.append(line)
        why = str(row["sync_why"])
        if row["tier"] == "none":
            line |= {"action": "skipped", "reason": "no_tier", "why": "this name needs no DCF"}
            continue
        stops = ("no_model", "in_sync", *(() if overwrite else ("owner_edited", "trashed")))
        if sync in stops or row["run"] is None:
            line |= {"action": "skipped", "reason": sync, "why": why}
            continue
        if sync == "unknown":
            line |= {"action": "failed", "reason": "drive_error", "why": why}
            continue
        new = sync in {"unlinked", "trashed"}
        try:
            if dry_run:
                run = dcf.latest(store, ticker)
                assert run is not None
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                    _workbook(store, run, Path(tmp) / f"{ticker}.xlsx")
                line |= {"action": "would_create" if new else "would_update"}
            else:
                if new and folder and place is None:
                    place = folder_id(client, folder)
                sent = push(
                    store,
                    ticker,
                    client,
                    share_with=share_with,
                    overwrite=overwrite,
                    parent=place,
                    media=media,
                )
                line |= {"action": "created" if sent["created"] else "updated", "url": sent["url"]}
            line |= {"reason": sync, "why": why}
        except WorkbookBlockedError as error:
            line |= {"action": "skipped", "reason": "blocked", "why": str(error)}
        except SheetEditedError as error:  # edited after the look above
            line |= {"action": "skipped", "reason": "owner_edited", "why": str(error)}
        except (dcf.DcfError, gdrive.DriveError) as error:
            line |= {"action": "failed", "reason": type(error).__name__, "why": str(error)}
    return lines


def table(rows: Sequence[Mapping[str, Any]], columns: Sequence[str]) -> str:
    """Rows as aligned text; an absent value is a dash."""
    cells = [
        [*columns],
        *([str(r.get(c) if r.get(c) is not None else "-") for c in columns] for r in rows),
    ]
    wide = [max(len(line[n]) for line in cells) for n in range(len(columns))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(line, wide, strict=True)).rstrip() for line in cells
    )
