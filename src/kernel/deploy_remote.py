"""Release payload. `kernel.deploy` sends this file to the canonical host over SSH.

It runs there under `python -I -`, so it uses the standard library only and imports
nothing from this repository. The local side appends one `main(<request>)` call; the
reply is one JSON line on stdout. One action is one SSH round trip:

- `plan` reads only. With `fetch` it first runs `git fetch --no-tags origin <sha>`, which
  adds objects to `.git` and leaves the working tree and HEAD alone.
- `apply` re-runs every guard, fetches, fast-forwards (`git merge --ff-only`), migrates when
  asked, restarts the service and polls health. A failure before any migration restores the
  previous commit (`git reset --keep`); after a migration it reports restore steps instead.
- `rollback` re-runs the guards and moves the checkout back with `git reset --keep`.

It never runs `git clean` or `git reset --hard`. Service, process, task, health and kernel
calls go through `Hooks`, which tests replace with Python functions. A request can never
name a command.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

SHA = re.compile(r"^[0-9a-f]{7,64}$")
SERVICE_NAME = re.compile(r"^[A-Za-z0-9_.\- ]{1,80}$")
STORE_PATH = "src/kernel/store.py"
GUARD_TASKS = ("counterread_backup", "counterread_loop")
OVERRIDES = {"window": {"task_running", "task_window"}, "active_job": {"active_job"}}
KERNEL_JOB = re.compile(r"(?:^|\s)-m\s+kernel\s+(\S+)")
ABSOLUTE_PATH = re.compile(r'"?[A-Za-z]:\\[^" ]*\\([^\\" ]+)"?')  # keep the file name only
URL_CREDENTIAL = re.compile(r"://[^/\s@]+@")


class HostError(Exception):
    """A direct message for the operator. No traceback is sent."""


def redact(text: str, limit: int = 400) -> str:
    """Drop credentials embedded in URLs (`https://token@host`) and trim."""
    return URL_CREDENTIAL.sub("://***@", text)[:limit]


def schema_version(source: str) -> int | None:
    """`SCHEMA_VERSION` of a `store.py` source: a literal, or `max(MIGRATIONS)` keys."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    literal: int | None = None
    migrations: list[int] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names, value = [node.target.id], node.value
        else:
            continue
        if (
            "SCHEMA_VERSION" in names
            and isinstance(value, ast.Constant)
            and isinstance(value.value, int)
        ):
            literal = value.value
        if "MIGRATIONS" in names and isinstance(value, ast.Dict):
            migrations = [
                key.value
                for key in value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, int)
            ]
    if literal is not None:
        return literal
    return max(migrations) if migrations else None


# Real host probes (Windows). Tests pass their own `Hooks`.


def _powershell(script: str, timeout: int = 60) -> Any:
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        stdin=subprocess.DEVNULL,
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


def _service_name(name: str) -> str:
    if not SERVICE_NAME.match(name):
        raise HostError(f"refused service name {name!r}")
    return name


def _service_info(name: str) -> dict[str, Any]:
    name = _service_name(name)
    rows = _rows(
        _powershell(
            f"$s = Get-CimInstance Win32_Service -Filter \"Name='{name}'\"; if ($s) {{ "
            "$p = $null; if ($s.ProcessId) { $p = Get-Process -Id $s.ProcessId "
            "-ErrorAction SilentlyContinue }; [pscustomobject]@{status=$s.State; "
            "pid=$s.ProcessId; started=$(if($p){$p.StartTime.ToString('s')}else{''})} "
            "| ConvertTo-Json -Compress }"
        )
    )
    if not rows:
        return {"status": "not found", "pid": None, "started": None}
    row = rows[0]
    return {"status": row.get("status"), "pid": row.get("pid"), "started": row.get("started")}


def _service_control(name: str, verb: str) -> None:
    command = {"stop": "Stop-Service", "start": "Start-Service", "restart": "Restart-Service"}
    force = "" if verb == "start" else " -Force"
    _powershell(
        f"{command[verb]} -Name '{_service_name(name)}'{force} -ErrorAction Stop", timeout=180
    )


def _processes() -> list[dict[str, Any]]:
    return _rows(
        _powershell(
            "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
            "Select-Object @{n='pid';e={$_.ProcessId}},@{n='command';e={$_.CommandLine}} "
            "| ConvertTo-Json -Compress"
        )
    )


def _tasks(task_path: str, names: list[str]) -> list[dict[str, Any]]:
    path = task_path.replace("'", "")
    rows = _rows(
        _powershell(
            f"Get-ScheduledTask -TaskPath '{path}*' | ForEach-Object {{ "
            "$i = $_ | Get-ScheduledTaskInfo; [pscustomobject]@{"
            "name=$_.TaskName; state=$_.State.ToString(); "
            "next=$(if($i.NextRunTime){$i.NextRunTime.ToString('s')}else{''}) } } "
            "| ConvertTo-Json -Compress",
            timeout=120,
        )
    )
    return [
        {"name": row["name"], "state": row.get("state"), "next": row.get("next") or None}
        for row in rows
        if row.get("name") in names
    ]


def _http_status(url: str) -> str:
    try:
        with urllib.request.urlopen(url, timeout=5) as reply:
            return str(reply.status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except OSError as exc:
        return f"down ({exc.__class__.__name__})"


def _run_kernel(python: str, args: list[str], checkout: str) -> tuple[int, str]:
    env = {**os.environ, "PYTHONPATH": os.path.join(checkout, "src")}
    done = subprocess.run(
        [python, "-m", "kernel", *args],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return done.returncode, done.stdout + done.stderr


def _local_now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


@dataclass
class Hooks:
    """Every effect outside git and SQLite. Production uses the defaults."""

    service_info: Callable[[str], dict[str, Any]] = _service_info
    service_control: Callable[[str, str], None] = _service_control
    processes: Callable[[], list[dict[str, Any]]] = _processes
    tasks: Callable[[str, list[str]], list[dict[str, Any]]] = _tasks
    http_status: Callable[[str], str] = _http_status
    run_kernel: Callable[[str, list[str], str], tuple[int, str]] = _run_kernel
    now: Callable[[], dt.datetime] = _local_now
    sleep: Callable[[float], None] = time.sleep


# Git and database reads.


def _git(checkout: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", checkout, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def _git_out(checkout: str, *args: str) -> str:
    done = _git(checkout, *args)
    if done.returncode != 0:
        raise HostError(f"git {args[0]} failed: {redact(done.stderr.strip(), 300)}")
    return done.stdout.strip()


def _has_commit(checkout: str, sha: str) -> bool:
    return _git(checkout, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _is_ancestor(checkout: str, older: str, newer: str) -> bool:
    return _git(checkout, "merge-base", "--is-ancestor", older, newer).returncode == 0


def _schema_at(checkout: str, sha: str) -> int | None:
    done = _git(checkout, "show", f"{sha}:{STORE_PATH}")
    return schema_version(done.stdout) if done.returncode == 0 else None


def _dirty(checkout: str) -> list[str]:
    done = _git(checkout, "status", "--porcelain", "--untracked-files=normal")
    if done.returncode != 0:
        raise HostError(f"git status failed: {redact(done.stderr.strip(), 300)}")
    return [line for line in done.stdout.replace("\r", "").split("\n") if line.strip()]


def _db_version(path: str) -> int | None:
    if not path or not os.path.isfile(path):
        return None
    uri = "file:" + path.replace("\\", "/").replace("?", "%3f").replace("#", "%23") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        conn.execute("PRAGMA query_only = ON")
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _read_small(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read(300).strip() or "(present, empty)"


def _sha(value: Any, what: str) -> str:
    text = str(value or "").strip().lower()
    if not SHA.match(text):
        raise HostError(f"{what} must be a hexadecimal commit id, not {value!r}")
    return text


def inspect(req: dict[str, Any], hooks: Hooks) -> dict[str, Any]:
    """The preflight state. Reads only (`fetch` adds git objects, nothing else)."""
    checkout = str(req["checkout"])
    if not os.path.isdir(checkout):
        raise HostError(f"checkout not found: {checkout}")
    sha = _sha(req["sha"], "sha") if req.get("sha") else ""
    if sha and req.get("fetch"):
        _fetch(checkout, sha)
    latch = str(req.get("latch_path") or "")
    state: dict[str, Any] = {
        "host": os.environ.get("COMPUTERNAME", ""),
        "time_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "local_time": hooks.now().isoformat(timespec="seconds"),
        "head": _git_out(checkout, "rev-parse", "HEAD"),
        "dirty": _dirty(checkout),
        "db_schema_version": _db_version(str(req.get("db_path") or "")),
        "maintenance_latch": _read_small(latch) if latch and os.path.exists(latch) else None,
    }
    if sha:
        present = _has_commit(checkout, sha)
        state["commit_present"] = present
        state["needs_fetch"] = not present
        state["is_fast_forward"] = _is_ancestor(checkout, "HEAD", sha) if present else None
        state["is_ancestor_of_head"] = _is_ancestor(checkout, sha, "HEAD") if present else None
        state["target_schema"] = _schema_at(checkout, sha) if present else None
    try:
        state["active_kernel_jobs"] = active_jobs(hooks.processes())
    except (HostError, OSError, subprocess.SubprocessError, ValueError) as exc:
        state["active_kernel_jobs"] = None
        state["processes_error"] = redact(str(exc), 200)
    service = str(req.get("service") or "")
    info: dict[str, Any] = {"status": None, "pid": None, "started": None}
    if service:
        try:
            info = hooks.service_info(service)
        except (HostError, OSError, subprocess.SubprocessError, ValueError) as exc:
            info = {"status": f"unknown ({redact(str(exc), 120)})", "pid": None, "started": None}
    state["service_status"] = info.get("status")
    state["service_pid"] = info.get("pid")
    state["service_start_time"] = info.get("started")
    state["health"] = {name: hooks.http_status(url) for name, url in _health(req).items()}
    names = [str(name) for name in req.get("guard_tasks") or GUARD_TASKS]
    try:
        found = {row["name"]: row for row in hooks.tasks(str(req.get("task_path") or "\\"), names)}
        state["tasks"] = {
            name: {
                "state": found.get(name, {}).get("state", "not found"),
                "next": found.get(name, {}).get("next"),
                "running": found.get(name, {}).get("state") == "Running",
            }
            for name in names
        }
    except (HostError, OSError, subprocess.SubprocessError, ValueError) as exc:
        state["tasks"] = None
        state["tasks_error"] = redact(str(exc), 200)
    return state


def active_jobs(processes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Python processes running `-m kernel <verb>` other than `serve` and this payload."""
    me = os.getpid()
    jobs: list[dict[str, Any]] = []
    for row in processes:
        command = str(row.get("command") or "")
        found = KERNEL_JOB.search(command)
        if not found or found.group(1) == "serve" or row.get("pid") == me:
            continue
        jobs.append({"pid": row.get("pid"), "command": ABSOLUTE_PATH.sub(r"\1", command)[:220]})
    return jobs


def _health(req: dict[str, Any]) -> dict[str, str]:
    return {str(name): str(url) for name, url in dict(req.get("health") or {}).items()}


def _parse_local(value: Any) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(value)).replace(tzinfo=None) if value else None
    except ValueError:
        return None


def blockers(
    state: dict[str, Any],
    *,
    sha: str = "",
    expect_head: str = "",
    target_schema: int | None = None,
    migrate: bool = False,
    window_minutes: int = 10,
    overrides: list[str] | tuple[str, ...] = (),
    rollback: bool = False,
) -> list[dict[str, str]]:
    """Every runbook guard that stops a release. Shared by the host and the local plan."""
    found: list[dict[str, str]] = []

    def block(code: str, detail: str) -> None:
        found.append({"code": code, "detail": detail})

    head = str(state.get("head") or "")
    if expect_head and not head.startswith(expect_head.lower()):
        block("head_mismatch", f"host HEAD is {head[:12]}, expected {expect_head[:12]}")
    if state.get("dirty"):
        lines = list(state["dirty"])
        block("dirty", f"{len(lines)} changed or untracked paths: {'; '.join(lines[:5])}")
    if sha and not head.startswith(sha.lower()):
        if rollback and state.get("is_ancestor_of_head") is False:
            block("not_ancestor", f"{sha[:12]} is not an earlier commit of host HEAD")
        if not rollback and state.get("is_fast_forward") is False:
            block("not_fast_forward", f"{sha[:12]} does not descend from host HEAD {head[:12]}")
    if state.get("maintenance_latch"):
        block("latch", f"maintenance latch set: {state['maintenance_latch']}")
    jobs: list[dict[str, Any]] | None = state.get("active_kernel_jobs")
    if jobs is None:
        block("jobs_unknown", f"process list unavailable: {state.get('processes_error')}")
    for job in jobs or []:
        block("active_job", f"kernel job running: pid {job.get('pid')} {job.get('command')}")
    tasks = state.get("tasks")
    now = _parse_local(state.get("local_time"))
    if tasks is None:
        block("tasks_unknown", f"scheduled tasks unavailable: {state.get('tasks_error')}")
    for name, task in dict(tasks or {}).items():
        if task.get("running"):
            block("task_running", f"{name} is running")
        upcoming = _parse_local(task.get("next"))
        if (
            now
            and upcoming
            and dt.timedelta(0) <= upcoming - now <= dt.timedelta(minutes=window_minutes)
        ):
            block("task_window", f"{name} starts {task['next']} (within {window_minutes} min)")
    current = state.get("db_schema_version")
    if isinstance(current, int) and isinstance(target_schema, int):
        if target_schema < current:
            block("schema_newer", f"database is at v{current}; {sha[:12]} runs v{target_schema}")
        elif target_schema > current and (rollback or not migrate):
            block("schema_change", f"database v{current} -> v{target_schema} needs --migrate")
    waived: set[str] = set()
    for name in overrides:
        waived |= OVERRIDES.get(name, set())
    return [item for item in found if item["code"] not in waived]


# Write actions.


def _fetch(checkout: str, sha: str) -> None:
    done = _git(checkout, "fetch", "--no-tags", "origin", sha, timeout=300)
    if done.returncode != 0:
        raise HostError(f"git fetch failed: {redact(done.stderr.strip(), 300)}")


class _Run:
    """The record of one write action."""

    def __init__(self, req: dict[str, Any], hooks: Hooks) -> None:
        self.req = req
        self.hooks = hooks
        self.checkout = str(req["checkout"])
        self.service = str(req.get("service") or "")
        self.started = time.monotonic()
        self.result: dict[str, Any] = {
            "action": req["action"],
            "started_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "migrated": False,
            "rolled_back": False,
            "steps": [],
            "blockers": [],
            "restore_instructions": [],
        }

    def step(self, name: str, ok: bool, detail: str = "", since: float | None = None) -> bool:
        seconds = round(time.monotonic() - (since or time.monotonic()), 2)
        self.result["steps"].append(
            {"step": name, "ok": ok, "seconds": seconds, "detail": redact(detail)}
        )
        return ok

    def git(self, name: str, *args: str) -> bool:
        began = time.monotonic()
        done = _git(self.checkout, *args, timeout=300)
        return self.step(name, done.returncode == 0, done.stderr.strip(), began)

    def restart(self, verb: str = "restart") -> bool:
        if not self.service:
            return self.step(f"service {verb}", True, "no service configured")
        began = time.monotonic()
        try:
            self.hooks.service_control(self.service, verb)
        except (HostError, OSError, subprocess.SubprocessError, ValueError) as exc:
            return self.step(f"service {verb}", False, str(exc), began)
        return self.step(f"service {verb}", True, "", began)

    def poll_health(self) -> bool:
        began = time.monotonic()
        urls = _health(self.req)
        timeout = float(self.req.get("health_timeout", 60))
        interval = float(self.req.get("health_interval", 1.0))
        attempts = max(1, int(timeout / interval) if interval > 0 else 1)
        statuses: dict[str, str] = {}
        for attempt in range(attempts):
            statuses = {name: self.hooks.http_status(url) for name, url in urls.items()}
            if all(value == "200" for value in statuses.values()):
                break
            if attempt + 1 < attempts:
                self.hooks.sleep(interval)
        self.result["health"] = statuses
        healthy = all(value == "200" for value in statuses.values())
        return self.step("health", healthy, json.dumps(statuses), began)

    def verify(self, sha: str) -> bool:
        head = _git_out(self.checkout, "rev-parse", "HEAD")
        self.result["head_after"] = head
        ok = self.step("head", head.startswith(sha), head)
        if self.service:
            try:
                info = self.hooks.service_info(self.service)
            except (HostError, OSError, subprocess.SubprocessError, ValueError) as exc:
                info = {"status": f"unknown ({redact(str(exc), 120)})", "pid": None}
            self.result["service"] = info
            running = str(info.get("status")) == "Running" and bool(info.get("pid"))
            ok = self.step("service running", running, json.dumps(info)) and ok
        return ok

    def doctor(self) -> None:
        settings = dict(self.req.get("doctor") or {})
        if not settings.get("since"):
            return
        args = ["doctor", "--db", str(self.req["db_path"]), "--since", str(settings["since"])]
        if settings.get("backups"):
            args += ["--backups", str(settings["backups"])]
        if settings.get("root"):
            args += ["--root", str(settings["root"])]
        code, output = self.hooks.run_kernel(self._python(), args, self.checkout)
        # A stale backup is not a release fault: the doctor verdict is reported, not acted on.
        self.result["doctor"] = {"exit": code, "tail": redact(output.strip()[-300:])}
        self.step("kernel doctor", code == 0, f"exit {code}")

    def _python(self) -> str:
        chosen = str(self.req.get("kernel_python") or "")
        if chosen:
            return chosen
        venv = os.path.join(self.checkout, ".venv", "Scripts", "python.exe")
        return venv if os.path.isfile(venv) else sys.executable

    def migrate(self) -> bool:
        backup_to = str(self.req.get("backup_dir") or "")
        args = ["migrate", "--db", str(self.req["db_path"]), "--backup-to", backup_to]
        began = time.monotonic()
        self.result["migrated"] = True  # from here a partial migration is possible
        code, output = self.hooks.run_kernel(self._python(), args, self.checkout)
        backup = _migrate_backup(output)
        self.result["migration_backup"] = backup
        return self.step("kernel migrate", code == 0, output.strip()[-300:], began)

    def finish(self, verdict: str) -> dict[str, Any]:
        self.result["verdict"] = verdict
        self.result["seconds"] = round(time.monotonic() - self.started, 2)
        self.result["finished_utc"] = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.result


def _migrate_backup(output: str) -> str | None:
    start = output.find("{")
    if start < 0:
        return None
    try:
        loaded: Any = json.loads(output[start : output.rfind("}") + 1])
    except ValueError:
        return None
    if not isinstance(loaded, dict) or "backup" not in loaded:
        return None
    return str(cast(dict[str, Any], loaded)["backup"])


def _overrides(req: dict[str, Any]) -> list[str]:
    chosen = [str(name) for name in cast(list[Any], req.get("overrides") or [])]
    unknown = [name for name in chosen if name not in OVERRIDES]
    if unknown:
        raise HostError(f"unknown override {', '.join(unknown)}; known: {', '.join(OVERRIDES)}")
    return chosen


def plan(req: dict[str, Any], hooks: Hooks | None = None) -> dict[str, Any]:
    return {"state": inspect(req, hooks or Hooks())}


def apply(req: dict[str, Any], hooks: Hooks | None = None) -> dict[str, Any]:
    hooks = hooks or Hooks()
    sha = _sha(req["sha"], "sha")
    expect = _sha(req["expect_head"], "expect_head")
    migrate = bool(req.get("migrate"))
    run = _Run(req, hooks)
    run.result.update(sha=sha, expect_head=expect)
    state = inspect({**req, "fetch": False}, hooks)
    run.result.update(
        host=state["host"], head_before=state["head"], db_schema_before=state["db_schema_version"]
    )
    window = int(req.get("window_minutes", 10))
    overrides = _overrides(req)
    found = blockers(
        state, expect_head=expect, migrate=migrate, window_minutes=window, overrides=overrides
    )
    if found:
        run.result["blockers"] = found
        return run.finish("blocked")
    began = time.monotonic()
    try:
        _fetch(run.checkout, sha)
    except HostError as exc:
        run.step("git fetch", False, str(exc), began)
        return run.finish("blocked")
    run.step("git fetch", True, "", began)
    if not _is_ancestor(run.checkout, "HEAD", sha):
        run.result["blockers"] = [
            {"code": "not_fast_forward", "detail": f"{sha[:12]} does not descend from HEAD"}
        ]
        return run.finish("blocked")
    target = _schema_at(run.checkout, sha)
    run.result["target_schema"] = target
    found = blockers(
        state,
        sha=sha,
        target_schema=target,
        migrate=migrate,
        window_minutes=window,
        overrides=overrides,
    )
    if found:
        run.result["blockers"] = found
        return run.finish("blocked")
    current = state["db_schema_version"]
    needs_migration = isinstance(current, int) and isinstance(target, int) and target > current
    if needs_migration and not req.get("backup_dir"):
        run.result["blockers"] = [
            {"code": "no_backup_dir", "detail": "a migration needs `backup_dir` in the request"}
        ]
        return run.finish("blocked")
    if not run.git("git merge --ff-only", "merge", "--ff-only", sha):
        return run.finish("blocked")  # a refused fast-forward leaves the checkout unchanged
    ok = True
    if needs_migration:
        ok = run.restart("stop") and run.migrate()
        ok = run.restart("start") and ok
    else:
        ok = run.restart()
    ok = ok and run.poll_health()
    ok = ok and run.verify(sha)
    if ok:
        run.doctor()
        run.result["db_schema_after"] = _db_version(str(req.get("db_path") or ""))
        return run.finish("applied")
    if run.result["migrated"]:
        run.result["restore_instructions"] = _restore_steps(req, run.result, expect)
        return run.finish("failed")
    run.result["rolled_back"] = run.git("git reset --keep", "reset", "--keep", expect)
    if not run.result["rolled_back"]:
        return run.finish("failed")
    recovered = run.restart() and run.poll_health()
    run.result["rollback_healthy"] = recovered and run.verify(expect)
    return run.finish("rolled_back")


def _restore_steps(req: dict[str, Any], result: dict[str, Any], prior: str) -> list[str]:
    backup = result.get("migration_backup") or "<the newest backup in backup_dir>"
    db = str(req.get("db_path") or "<db_path>")
    return [
        "The migration ran; the code was not rolled back automatically.",
        f"Restore the pre-migration copy to a new path: python -m kernel restore "
        f'--from "{backup}" --db "<new path>"',
        f"Check the restored copy, then point the service at it or replace {db} with "
        f"the owner's approval; only then run `git reset --keep {prior}` and restart.",
    ]


def rollback(req: dict[str, Any], hooks: Hooks | None = None) -> dict[str, Any]:
    hooks = hooks or Hooks()
    to = _sha(req["to_sha"], "to_sha")
    expect = _sha(req["expect_head"], "expect_head")
    run = _Run(req, hooks)
    run.result.update(sha=to, expect_head=expect)
    state = inspect({**req, "sha": to, "fetch": False}, hooks)
    run.result.update(
        host=state["host"],
        head_before=state["head"],
        db_schema_before=state["db_schema_version"],
        target_schema=state.get("target_schema"),
    )
    found = blockers(
        state,
        sha=to,
        expect_head=expect,
        target_schema=state.get("target_schema"),
        window_minutes=int(req.get("window_minutes", 10)),
        overrides=_overrides(req),
        rollback=True,
    )
    if not state.get("commit_present"):
        found.append({"code": "unknown_commit", "detail": f"{to[:12]} is not on the host"})
    if found:
        run.result["blockers"] = found
        return run.finish("blocked")
    if not run.git("git reset --keep", "reset", "--keep", to):
        return run.finish("blocked")
    ok = run.restart() and run.poll_health()
    ok = ok and run.verify(to)
    return run.finish("applied" if ok else "failed")


ACTIONS: dict[str, Callable[[dict[str, Any], Hooks | None], dict[str, Any]]] = {
    "plan": plan,
    "apply": apply,
    "rollback": rollback,
}


def handle(req: dict[str, Any], hooks: Hooks | None = None) -> dict[str, Any]:
    try:
        return {"ok": True, **ACTIONS[req["action"]](req, hooks)}
    except HostError as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        return {"ok": False, "error": redact(f"{exc.__class__.__name__}: {exc}")}


def main(req: dict[str, Any]) -> None:
    reply = handle(req)
    sys.stdout.buffer.write(json.dumps(reply, default=str).encode("utf-8") + b"\n")
    sys.stdout.flush()
