"""Read-only host payload. `kernel.host` sends this file to the canonical host over SSH.

It runs there under `python -I -`, so it uses the standard library only and imports
nothing from this repository. Every action reads; none writes. The local side appends
one `main(<request>)` call. The reply is one JSON line on stdout.
"""

from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from typing import Any, cast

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
        "result=$i.LastTaskResult; missed=$i.NumberOfMissedRuns; "
        "next=$(if($i.NextRunTime){$i.NextRunTime.ToString('yyyy-MM-dd HH:mm')}else{''}) } } "
        "| ConvertTo-Json -Compress"
    )
    return {
        "tasks": sorted(_rows(_powershell(script, timeout=120)), key=lambda row: str(row["name"]))
    }


def _connect(path: str) -> sqlite3.Connection:
    """The database, opened so that no statement can write to it."""
    if not os.path.isfile(path):
        raise HostError(f"database not found: {path}")
    uri = "file:" + path.replace("\\", "/").replace("?", "%3f").replace("#", "%23") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.execute("PRAGMA query_only = ON")
    return conn


def sql(req: dict[str, Any]) -> dict[str, Any]:
    conn = _connect(req["db_path"])
    try:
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


def _newest(folder: str) -> str | None:
    """When a file directly in ``folder`` last changed, in host time."""
    times = [os.path.getmtime(p) for p in glob.glob(os.path.join(glob.escape(folder), "*"))]
    return _local_minute(max(times)) if times else None


def _local_minute(stamp: float) -> str:
    return dt.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")


def _sidecars() -> list[dict[str, Any]]:
    """The installed Antigravity automations. The prompt each one holds is not sent. The first
    argument of a scheduled one is its cron line; Antigravity keeps events and logs by its id."""
    home = os.path.join(os.path.expanduser("~"), ".gemini")
    out: list[dict[str, Any]] = []
    for path in sorted(
        glob.glob(os.path.join(glob.escape(home), "config/sidecars/*/sidecar.json"))
    ):
        ident = os.path.basename(os.path.dirname(path))
        try:
            with open(path, encoding="utf-8-sig") as handle:
                loaded = json.load(handle)
        except (OSError, ValueError):
            loaded = None
        spec = cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else {}
        held = spec.get("args")
        args = cast("list[Any]", held) if isinstance(held, list) else []
        data = glob.glob(os.path.join(glob.escape(home), "*/sidecar_data", glob.escape(ident)))
        events = [t for d in data if (t := _newest(os.path.join(d, "events")))]
        logs = [t for d in data if (t := _newest(os.path.join(d, "logs")))]
        out.append(
            {
                "id": ident,
                "valid": bool(spec),
                "name": str(spec.get("display_name") or ident)[:80],
                "cron": str(args[0])[:80] if args else "",
                "installed": _local_minute(os.path.getmtime(path)),
                "last_event": max(events, default=None),
                "last_log": max(logs, default=None),
            }
        )
    return out


def _cli(name: str) -> str | None:
    """The CLI's path. An SSH session can have a shorter PATH than the desktop."""
    folder = os.path.join(os.path.expanduser("~"), ".local", "bin")
    return shutil.which(name) or shutil.which(name, path=folder)


def _claude_auth() -> str:
    """``signed_in``, ``signed_out``, ``no_cli`` or ``unknown``. No model call; the account's
    details stay on the host. A provider key is dropped, for it would answer for the sign-in."""
    binary = _cli("claude")
    if binary is None:
        return "no_cli"
    drop = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"}
    done = subprocess.run(
        [binary, "auth", "status", "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        env={k: v for k, v in os.environ.items() if k.upper() not in drop},
        check=False,
    )
    try:
        held = json.loads(done.stdout)
    except ValueError:
        return "unknown"
    state = cast("dict[str, Any]", held).get("loggedIn") if isinstance(held, dict) else None
    return "signed_in" if state is True else "signed_out" if state is False else "unknown"


RUNS = """
SELECT job, status, started_at, COALESCE(reason_code, json_extract(d, '$.reason'), '') AS reason,
  json_extract(d, '$.ticker') AS ticker, json_extract(d, '$.purpose') AS purpose,
  COALESCE(json_extract(d, '$.transport'), '') AS transport,
  detail_json LIKE '%LLMError: quota%' AS paused,
  status = 'refused' AND EXISTS (
    SELECT 1 FROM artifacts a JOIN issuers i ON i.id = a.issuer_id
    JOIN json_each(?) report ON report.key = job AND report.value = a.kind
    WHERE i.ticker = json_extract(d, '$.ticker') AND a.created_at > started_at
    AND substr(a.period_end, 1, 10) = substr(json_extract(d, '$.period_end'), 1, 10)
  ) AS replaced
FROM (SELECT *, CASE WHEN json_valid(detail_json) THEN detail_json ELSE '{}' END AS d FROM runs)
WHERE started_at >= ? ORDER BY id
"""


def _recent_runs(req: dict[str, Any]) -> dict[str, Any]:
    """The failures since ``req['days']`` days ago, in groups. A failure followed by a good run
    of the same work is only counted, and a sign-in failure is over at the next good call on that
    transport. A saved report writes no run, so a refused one is over when a newer version of the
    same quarter is on file, as ``KernelStore.refusals`` has it; ``req['reports']`` maps such a job
    to its artifact kind. A run that met the subscription limit, or an eval that waits, is
    ``queued``."""
    since = dt.datetime.now(dt.UTC) - dt.timedelta(days=int(req["days"]))
    fine, neutral = set(req["fine"]), set(req["neutral"])
    conn = _connect(req["db_path"])
    try:
        given = (json.dumps(req["reports"]), since.isoformat(timespec="seconds"))
        rows = conn.execute(RUNS, given).fetchall()
    finally:
        conn.close()
    failing: dict[Any, list[dict[str, Any]]] = {}
    queued: dict[tuple[str, str], list[Any]] = {}
    newest: dict[str, str] = {}
    recovered = 0
    for job, status_, started, reason, ticker, purpose, transport, paused, replaced in rows:
        reason = str(reason)[:80]
        waits = status_ == "queued" or status_ == "quota" or reason.startswith("quota") or paused
        work = (job, ticker, purpose)
        newest[job] = "fine" if status_ in fine else "queued" if waits else str(status_)
        if status_ in fine:
            recovered += len(failing.pop(work, []))
            recovered += len(failing.pop(("sign-in", transport), [])) if transport else 0
            if job != "llm_call" and ticker:
                recovered += len(failing.pop(("llm_call", ticker, job), []))
        elif waits:
            why = "quota" if paused or reason.startswith("quota") or not reason else reason
            held = queued.setdefault((job, why), [0, ""])
            held[0], held[1] = held[0] + 1, started
        elif replaced:
            recovered += 1
        elif status_ not in neutral:
            signed_out = reason in {"auth", "no_cli"} and transport
            row = {"job": job, "status": status_, "reason": reason, "transport": transport}
            row |= {"ticker": ticker, "started_at": started}
            failing.setdefault(("sign-in", transport) if signed_out else work, []).append(row)
    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in (row for found in failing.values() for row in found):
        keys = tuple(str(row[k]) for k in ("job", "status", "reason", "transport"))
        group = groups.setdefault(keys, {**row, "count": 0, "tickers": []})
        group["count"] += 1
        group["started_at"] = max(group["started_at"], row["started_at"])
        if row["ticker"] and row["ticker"] not in group["tickers"]:
            group["tickers"].append(row["ticker"])
    return {
        "failing": sorted(groups.values(), key=lambda g: str(g["job"])),
        "queued": [
            {"job": job, "reason": why, "count": n, "last": last}
            for (job, why), (n, last) in sorted(queued.items())
        ],
        "recovered": recovered,
        "newest": newest,
    }


def check(req: dict[str, Any]) -> dict[str, Any]:
    """Everything ``kernel.host check`` judges. A part that cannot be read says so, and the
    others are still sent."""

    def part(read_it: Callable[[], Any]) -> dict[str, Any]:
        try:
            return {"value": read_it()}
        except HostError as exc:
            return {"error": str(exc)}
        except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, KeyError) as exc:
            return {"error": f"{exc.__class__.__name__}: {exc}"[:300]}

    return {
        "time_local": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "status": part(lambda: status(req)),
        "tasks": part(lambda: tasks(req)["tasks"]),
        "sidecars": part(_sidecars),
        "claude": part(_claude_auth),
        "agy": part(lambda: _cli("agy") is not None),
        "runs": part(lambda: _recent_runs(req)),
    }


ACTIONS = {
    "status": status,
    "tasks": tasks,
    "sql": sql,
    "ls": ls,
    "read": read,
    "procs": procs,
    "check": check,
}


def main(req: dict[str, Any]) -> None:
    try:
        reply = {"ok": True, **ACTIONS[req["action"]](req)}
    except HostError as exc:
        reply = {"ok": False, "error": str(exc)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        reply = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    sys.stdout.buffer.write(json.dumps(reply, default=str).encode("utf-8") + b"\n")
