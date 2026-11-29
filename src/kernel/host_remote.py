"""Read-only host payload. `kernel.host` sends this file to the canonical host over SSH.

It runs there under `python -I -`, so it uses the standard library only and imports
nothing from this repository. Every action reads; none writes. The local side appends
one `main(<request>)` call. The reply is one JSON line on stdout.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.request
from typing import Any

SECRET_NAMES = re.compile(
    r"(^|[\\/])(\.env[^\\/]*|credentials\.json|token\.json|[^\\/]*\.pem|id_[a-z0-9]+)$", re.I
)
MAX_TEXT_BYTES = 4_000_000
ABSOLUTE_PATH = re.compile(r'"?[A-Za-z]:\\[^" ]*\\([^\\" ]+)"?')  # keep the file name only


class HostError(Exception):
    """A direct message for the operator. No traceback is sent."""


def _powershell(script: str, timeout: int = 60) -> Any:
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode != 0:
        raise HostError(f"powershell failed: {done.stderr.strip()[:300]}")
    text = done.stdout.strip()
    return json.loads(text) if text else []


def _rows(value: Any) -> list[dict[str, Any]]:
    """PowerShell's ConvertTo-Json gives an object, not a list, for one item."""
    if isinstance(value, dict):
        return [value]
    return [row for row in value if isinstance(row, dict)]


def _git_head(root: str) -> str:
    if not root or not os.path.isdir(root):
        return "missing"
    done = subprocess.run(
        ["git", "-C", root, "log", "-1", "--format=%h %cI %s"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done.stdout.strip()[:100] if done.returncode == 0 else "not a git checkout"


def _http_status(url: str) -> str:
    try:
        with urllib.request.urlopen(url, timeout=5) as reply:
            return str(reply.status)
    except OSError as exc:
        return f"down ({exc.__class__.__name__})"


def status(req: dict[str, Any]) -> dict[str, Any]:
    latch = req.get("latch_path") or ""
    names = ",".join("'" + name.replace("'", "") + "'" for name in req.get("services", []))
    services = (
        _rows(
            _powershell(
                f"Get-Service -Name {names} -ErrorAction SilentlyContinue | "
                "Select-Object Name,@{n='Status';e={$_.Status.ToString()}} | ConvertTo-Json -Compress"
            )
        )
        if names
        else []
    )
    return {
        "host": os.environ.get("COMPUTERNAME", ""),
        "time_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "revisions": {name: _git_head(root) for name, root in req.get("checkouts", {}).items()},
        "services": {row["Name"]: row["Status"] for row in services},
        "health": {name: _http_status(url) for name, url in req.get("health", {}).items()},
        "maintenance_latch": _read_small(latch) if latch and os.path.exists(latch) else None,
    }


def _read_small(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read(300).strip() or "(present, empty)"


def tasks(req: dict[str, Any]) -> dict[str, Any]:
    task_path = str(req["task_path"]).replace("'", "")
    script = (
        f"Get-ScheduledTask -TaskPath '{task_path}*' | ForEach-Object {{ "
        "$i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{"
        "name=$_.TaskName; state=$_.State.ToString(); "
        "last=$(if($i.LastRunTime){$i.LastRunTime.ToString('yyyy-MM-dd HH:mm')}else{''}); "
        "result=$i.LastTaskResult; "
        "next=$(if($i.NextRunTime){$i.NextRunTime.ToString('yyyy-MM-dd HH:mm')}else{''}) } } "
        "| ConvertTo-Json -Compress"
    )
    return {
        "tasks": sorted(_rows(_powershell(script, timeout=120)), key=lambda row: str(row["name"]))
    }


def sql(req: dict[str, Any]) -> dict[str, Any]:
    path = req["db_path"]
    if not os.path.isfile(path):
        raise HostError(f"database not found: {path}")
    uri = "file:" + path.replace("\\", "/").replace("?", "%3f").replace("#", "%23") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        conn.execute("PRAGMA query_only = ON")
        try:
            cursor = conn.execute(req["query"])
        except sqlite3.Error as exc:
            raise HostError(f"sql error: {exc}") from exc
        limit = int(req["limit"])
        rows = cursor.fetchmany(limit + 1)
        columns = [item[0] for item in cursor.description or []]
    finally:
        conn.close()
    return {
        "columns": columns,
        "rows": [[_cell(value) for value in row] for row in rows[:limit]],
        "truncated": len(rows) > limit,
    }


def _cell(value: Any) -> Any:
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + "…"
    return value


def ls(req: dict[str, Any]) -> dict[str, Any]:
    path = req["path"]
    if not os.path.isdir(path):
        raise HostError(f"not a directory: {path}")
    entries: list[dict[str, Any]] = []
    with os.scandir(path) as scan:
        for entry in scan:
            if req.get("match") and req["match"].lower() not in entry.name.lower():
                continue
            info = entry.stat(follow_symlinks=False)
            entries.append(
                {
                    "name": entry.name + ("/" if entry.is_dir(follow_symlinks=False) else ""),
                    "size": info.st_size,
                    "modified": dt.datetime.fromtimestamp(info.st_mtime, dt.UTC).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                }
            )
    entries.sort(key=lambda row: str(row["modified"]), reverse=True)
    limit = int(req["limit"])
    return {"path": path, "entries": entries[:limit], "total": len(entries)}


def read(req: dict[str, Any]) -> dict[str, Any]:
    path = req["path"]
    if SECRET_NAMES.search(path):
        raise HostError(f"refused: {os.path.basename(path)} is a credential file")
    if not os.path.isfile(path):
        raise HostError(f"not a file: {path}")
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        if size > MAX_TEXT_BYTES:
            handle.seek(size - MAX_TEXT_BYTES)
        text = handle.read().decode("utf-8", errors="replace")
    numbered = list(enumerate(text.splitlines(), start=1))
    if req.get("grep"):
        try:
            pattern = re.compile(req["grep"], re.I)
        except re.error as exc:
            raise HostError(f"bad --grep pattern: {exc}") from exc
        numbered = [item for item in numbered if pattern.search(item[1])]
    tail = int(req["tail"])
    return {
        "path": path,
        "size": size,
        "matched": len(numbered),
        "window_only": size > MAX_TEXT_BYTES,
        "lines": [[number, line[:400]] for number, line in numbered[-tail:]],
    }


def procs(req: dict[str, Any]) -> dict[str, Any]:
    ports = ",".join(str(int(port)) for port in req.get("ports", []))
    listeners = (
        _rows(
            _powershell(
                f"Get-NetTCPConnection -State Listen -LocalPort {ports} -ErrorAction SilentlyContinue | "
                "Select-Object @{n='address';e={$_.LocalAddress}},@{n='port';e={$_.LocalPort}},"
                "@{n='pid';e={$_.OwningProcess}} | ConvertTo-Json -Compress"
            )
        )
        if ports
        else []
    )
    processes = _rows(
        _powershell(
            "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
            "Select-Object @{n='pid';e={$_.ProcessId}},@{n='parent';e={$_.ParentProcessId}},"
            "@{n='started';e={$_.CreationDate.ToString('MM-dd HH:mm')}},"
            "@{n='command';e={$_.CommandLine}} | ConvertTo-Json -Compress"
        )
    )
    me = os.getpid()
    for row in processes:
        row["command"] = ABSOLUTE_PATH.sub(r"\1", str(row.get("command") or ""))[:220]
    return {"listeners": listeners, "python": [row for row in processes if row["pid"] != me]}


ACTIONS = {"status": status, "tasks": tasks, "sql": sql, "ls": ls, "read": read, "procs": procs}


def main(req: dict[str, Any]) -> None:
    try:
        reply = {"ok": True, **ACTIONS[req["action"]](req)}
    except HostError as exc:
        reply = {"ok": False, "error": str(exc)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        reply = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    sys.stdout.buffer.write(json.dumps(reply, default=str).encode("utf-8") + b"\n")
