"""Release tool: fake transports and temporary git repositories only, never the live host.

The host payload runs in this process with fake `Hooks` (services, processes, tasks,
health, `kernel migrate`) against a real bare origin, a real host checkout and a real
SQLite file, so fetch, `merge --ff-only`, `reset --keep` and `PRAGMA user_version` are
exercised on every operating system.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from kernel import deploy, deploy_remote

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
NOW = dt.datetime(2026, 12, 19, 12, 0, 0)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        [*GIT, "-C", str(cwd), *args], capture_output=True, text=True, check=True, timeout=60
    )
    return done.stdout.strip()


def _store(version: int) -> str:
    body = ",\n".join(f'    {n}: "CREATE TABLE t{n} (x)"' for n in range(1, version + 1))
    return f"MIGRATIONS: dict[int, str] = {{\n{body},\n}}\nSCHEMA_VERSION = max(MIGRATIONS)\n"


def _commit(repo: Path, name: str, text: str, message: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class Repos:
    dev: Path
    host: Path
    db: Path
    c1: str  # host HEAD, schema 2
    c2: str  # fast-forward, schema 2
    c3: str  # fast-forward, schema 3
    side: str  # diverges from c1


@pytest.fixture(scope="module")
def _repos_template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Repos]:
    root = tmp_path_factory.mktemp("deploy-repos")
    origin, dev, host = root / "origin.git", root / "dev", root / "host checkout"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(dev)], check=True)
    _git(dev, "remote", "add", "origin", str(origin))
    c1 = _commit(dev, deploy_remote.STORE_PATH, _store(2), "c1")
    _git(dev, "push", "-q", "origin", "main")
    _git(root, "clone", "-q", "-b", "main", str(origin), str(host))
    c2 = _commit(dev, "README.md", "two\n", "c2")
    c3 = _commit(dev, deploy_remote.STORE_PATH, _store(3), "c3")
    _git(dev, "checkout", "-q", "-b", "side", c1)
    side = _commit(dev, "README.md", "side\n", "side")
    _git(dev, "checkout", "-q", "main")
    _git(dev, "push", "-q", "origin", "main", "side")
    _git(dev, "update-ref", "refs/remotes/origin/main", c2)  # origin/main as of the review
    db = root / "home dir" / "counterread.db"
    db.parent.mkdir()
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    return root, Repos(dev, host, db, c1, c2, c3, side)


@pytest.fixture
def repos(tmp_path: Path, _repos_template: tuple[Path, Repos]) -> Repos:
    src_root, template = _repos_template
    dst_root = tmp_path / "r"
    shutil.copytree(src_root, dst_root)
    old_origin = str(src_root / "origin.git")
    new_origin = str(dst_root / "origin.git")
    for clone in ("dev", "host checkout"):
        cfg = dst_root / clone / ".git" / "config"
        text = cfg.read_text(encoding="utf-8")
        cfg.write_text(
            text.replace(old_origin, new_origin).replace(
                old_origin.replace("\\", "/"), new_origin.replace("\\", "/")
            ),
            encoding="utf-8",
        )
    return Repos(
        dst_root / "dev",
        dst_root / "host checkout",
        dst_root / "home dir" / "counterread.db",
        template.c1,
        template.c2,
        template.c3,
        template.side,
    )


@dataclass
class FakeHost:
    """Stand-ins for the Windows service, process list, scheduler and health routes."""

    health: list[str] = field(default_factory=lambda: ["200"])
    calls: list[str] = field(default_factory=list[str])
    processes: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    tasks: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    migrate: Callable[[list[str]], tuple[int, str]] | None = None
    now: dt.datetime = NOW

    def hooks(self) -> deploy_remote.Hooks:
        def http(_url: str) -> str:
            return self.health.pop(0) if len(self.health) > 1 else self.health[0]

        def control(name: str, verb: str) -> None:
            self.calls.append(f"{verb} {name}")

        def run_kernel(_python: str, args: list[str], _checkout: str) -> tuple[int, str]:
            self.calls.append(f"kernel {args[0]}")
            if args[0] == "migrate" and self.migrate:
                return self.migrate(args)
            return 0, "{}"

        return deploy_remote.Hooks(
            service_info=lambda _name: {"status": "Running", "pid": 4242, "started": "t"},
            service_control=control,
            processes=lambda: self.processes,
            tasks=lambda _path, _names: self.tasks,
            http_status=http,
            run_kernel=run_kernel,
            now=lambda: self.now,
            sleep=lambda _seconds: None,
        )


def _req(repos: Repos, action: str, **extra: Any) -> dict[str, Any]:
    return {
        "action": action,
        "checkout": str(repos.host),
        "service": "es-dashboard",
        "db_path": str(repos.db),
        "latch_path": str(repos.db.parent / "maintenance.latch"),
        "health": {"reader": "http://127.0.0.1:1/healthz"},
        "task_path": "\\earnings-summary\\",
        "health_timeout": 3,
        "backup_dir": str(repos.db.parent / "backups"),
        **extra,
    }


def _head(repos: Repos) -> str:
    return _git(repos.host, "rev-parse", "HEAD")


def _codes(items: list[dict[str, str]]) -> set[str]:
    return {item["code"] for item in items}


# Host payload against real git.


def test_schema_version_reads_literal_or_migration_keys() -> None:
    assert deploy_remote.schema_version(_store(6)) == 6
    assert deploy_remote.schema_version("SCHEMA_VERSION = 9\nMIGRATIONS = {1: ''}\n") == 9
    assert deploy_remote.schema_version("x = (") is None
    assert deploy_remote.schema_version("y = 1\n") is None


def test_plan_reads_state_and_fetches_only_objects_on_request(repos: Repos) -> None:
    fake = FakeHost()
    state = deploy_remote.plan(_req(repos, "plan", sha=repos.c2), fake.hooks())["state"]
    assert state["head"] == repos.c1
    assert state["dirty"] == []
    assert state["db_schema_version"] == 2
    assert state["needs_fetch"] is True
    assert state["is_fast_forward"] is None
    fetched = deploy_remote.plan(_req(repos, "plan", sha=repos.c3, fetch=True), fake.hooks())
    assert fetched["state"]["is_fast_forward"] is True
    assert fetched["state"]["target_schema"] == 3
    assert _head(repos) == repos.c1  # objects only: HEAD and the tree did not move
    assert fake.calls == []


def test_apply_fast_forwards_restarts_and_verifies(repos: Repos) -> None:
    fake = FakeHost()
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c1), fake.hooks()
    )
    assert result["verdict"] == "applied", result
    assert _head(repos) == repos.c2
    assert result["head_after"] == repos.c2
    assert fake.calls == ["restart es-dashboard"]
    assert result["health"] == {"reader": "200"}
    assert [step["step"] for step in result["steps"]][:2] == ["git fetch", "git merge --ff-only"]


def test_apply_refuses_a_dirty_checkout_and_keeps_untracked_files(repos: Repos) -> None:
    (repos.host / "local note.txt").write_text("owner edit\n", encoding="utf-8")
    fake = FakeHost()
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c1), fake.hooks()
    )
    assert result["verdict"] == "blocked"
    assert _codes(result["blockers"]) == {"dirty"}
    assert (repos.host / "local note.txt").exists()
    assert _head(repos) == repos.c1
    assert fake.calls == []


def test_apply_refuses_an_unexpected_head(repos: Repos) -> None:
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c2), FakeHost().hooks()
    )
    assert _codes(result["blockers"]) == {"head_mismatch"}
    assert _head(repos) == repos.c1


def test_apply_refuses_a_commit_that_is_not_a_fast_forward(repos: Repos) -> None:
    _git(repos.host, "fetch", "-q", "origin", "main")
    _git(repos.host, "merge", "-q", "--ff-only", repos.c2)
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.side, expect_head=repos.c2), FakeHost().hooks()
    )
    assert result["verdict"] == "blocked"
    assert _codes(result["blockers"]) == {"not_fast_forward"}
    assert _head(repos) == repos.c2


def test_apply_refuses_a_schema_change_without_migrate_before_any_restart(repos: Repos) -> None:
    fake = FakeHost()
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c3, expect_head=repos.c1), fake.hooks()
    )
    assert result["verdict"] == "blocked"
    assert _codes(result["blockers"]) == {"schema_change"}
    assert _head(repos) == repos.c1
    assert fake.calls == []


def _migrated(db: Path, version: int) -> Callable[[list[str]], tuple[int, str]]:
    def run(_args: list[str]) -> tuple[int, str]:
        conn = sqlite3.connect(db)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.close()
        return 0, json.dumps({"backup": str(db.parent / "backups" / "pre.db"), "applied": [3]})

    return run


def test_apply_with_migrate_stops_migrates_and_starts(repos: Repos) -> None:
    fake = FakeHost(migrate=_migrated(repos.db, 3))
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c3, expect_head=repos.c1, migrate=True), fake.hooks()
    )
    assert result["verdict"] == "applied", result
    assert fake.calls == ["stop es-dashboard", "kernel migrate", "start es-dashboard"]
    assert result["migrated"] is True
    assert result["db_schema_after"] == 3
    assert _head(repos) == repos.c3


def test_failed_health_without_migration_restores_the_previous_commit(repos: Repos) -> None:
    fake = FakeHost(health=["200", "503", "503", "503", "200"])  # preflight, 3 polls, recovery
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c1), fake.hooks()
    )
    assert result["verdict"] == "rolled_back"
    assert result["rolled_back"] is True
    assert result["rollback_healthy"] is True
    assert _head(repos) == repos.c1
    assert fake.calls == ["restart es-dashboard", "restart es-dashboard"]


def test_failed_health_after_migration_keeps_code_and_gives_restore_steps(repos: Repos) -> None:
    fake = FakeHost(health=["503"], migrate=_migrated(repos.db, 3))
    result = deploy_remote.apply(
        _req(repos, "apply", sha=repos.c3, expect_head=repos.c1, migrate=True), fake.hooks()
    )
    assert result["verdict"] == "failed"
    assert result["rolled_back"] is False
    assert _head(repos) == repos.c3
    assert any("kernel restore" in line for line in result["restore_instructions"])
    assert any("pre.db" in line for line in result["restore_instructions"])


def test_rollback_resets_keep_and_verifies(repos: Repos) -> None:
    deploy_remote.apply(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c1), FakeHost().hooks()
    )
    fake = FakeHost()
    result = deploy_remote.rollback(
        _req(repos, "rollback", to_sha=repos.c1, expect_head=repos.c2), fake.hooks()
    )
    assert result["verdict"] == "applied", result
    assert _head(repos) == repos.c1
    assert fake.calls == ["restart es-dashboard"]


def test_rollback_refuses_a_dirty_checkout(repos: Repos) -> None:
    deploy_remote.apply(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c1), FakeHost().hooks()
    )
    (repos.host / "README.md").write_text("edited on the host\n", encoding="utf-8")
    result = deploy_remote.rollback(
        _req(repos, "rollback", to_sha=repos.c1, expect_head=repos.c2), FakeHost().hooks()
    )
    assert _codes(result["blockers"]) == {"dirty"}
    assert _head(repos) == repos.c2
    assert (repos.host / "README.md").read_text(encoding="utf-8") == "edited on the host\n"


def test_rollback_refuses_code_older_than_the_database(repos: Repos) -> None:
    fake = FakeHost(migrate=_migrated(repos.db, 3))
    deploy_remote.apply(
        _req(repos, "apply", sha=repos.c3, expect_head=repos.c1, migrate=True), fake.hooks()
    )
    result = deploy_remote.rollback(
        _req(repos, "rollback", to_sha=repos.c2, expect_head=repos.c3), FakeHost().hooks()
    )
    assert _codes(result["blockers"]) == {"schema_newer"}
    assert _head(repos) == repos.c3


def test_requests_cannot_inject_options_or_commands(repos: Repos) -> None:
    reply = deploy_remote.handle(
        _req(repos, "apply", sha="--upload-pack=evil", expect_head=repos.c1), FakeHost().hooks()
    )
    assert reply["ok"] is False
    assert "hexadecimal" in reply["error"]
    reply = deploy_remote.handle(
        _req(repos, "apply", sha=repos.c2, expect_head=repos.c1, overrides=["dirty"]),
        FakeHost().hooks(),
    )
    assert reply["ok"] is False
    assert _head(repos) == repos.c1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"maintenance_latch": "owner restore"}, "latch"),
        ({"active_kernel_jobs": [{"pid": 7, "command": "python -m kernel loop"}]}, "active_job"),
        ({"active_kernel_jobs": None}, "jobs_unknown"),
        ({"tasks": None}, "tasks_unknown"),
        ({"tasks": {"counterread_loop": {"running": True}}}, "task_running"),
        ({"tasks": {"counterread_backup": {"next": "2026-12-19T02:40:00"}}}, "task_window"),
    ],
)
def test_guard_blockers(change: dict[str, Any], code: str) -> None:
    state: dict[str, Any] = {
        "head": "a" * 40,
        "dirty": [],
        "local_time": "2026-12-19T02:35:00",
        "active_kernel_jobs": [],
        "tasks": {},
        **change,
    }
    assert _codes(deploy_remote.blockers(state)) == {code}


def test_overrides_waive_only_window_and_job_guards() -> None:
    state: dict[str, Any] = {
        "head": "a" * 40,
        "dirty": [" M x.py"],
        "local_time": "2026-12-19T02:35:00",
        "active_kernel_jobs": [{"pid": 1, "command": "python -m kernel loop"}],
        "tasks": {"counterread_backup": {"next": "2026-12-19T02:40:00", "running": True}},
    }
    found = deploy_remote.blockers(state, overrides=["window", "active_job"])
    assert _codes(found) == {"dirty"}


def test_active_jobs_skip_the_reader_and_other_modules() -> None:
    rows = [
        {"pid": 1, "command": r"C:\venv\python.exe -m kernel serve --db x"},
        {"pid": 2, "command": r"C:\venv\python.exe -m kernel loop --db C:\home\counterread.db"},
        {"pid": 3, "command": "python -m pytest"},
        {"pid": 4, "command": "python -m kernel.host status"},
    ]
    jobs = deploy_remote.active_jobs(rows)
    assert [job["pid"] for job in jobs] == [2]
    assert "C:\\home" not in jobs[0]["command"]


def test_payload_runs_under_isolated_python(repos: Repos) -> None:
    """The exact script `kernel.deploy` sends, run as the host runs it (`python -I -`)."""
    request: dict[str, Any] = {**_req(repos, "plan", sha=repos.c2), "health": {}}
    script = (
        deploy.PAYLOAD.read_text(encoding="utf-8")
        + f"\nmain(json.loads({json.dumps(json.dumps(request))}))\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-"], input=script.encode(), capture_output=True, check=True
    )
    reply = json.loads(done.stdout.decode().splitlines()[-1])
    assert reply["ok"] is True, reply
    assert reply["state"]["head"] == repos.c1
    assert reply["state"]["db_schema_version"] == 2


# Local command line against a fake transport.


def _config(repos: Repos) -> dict[str, Any]:
    return {
        "ssh_config": "/private/ssh-config-secret",
        "ssh_alias": "secret-alias",
        "python": "python",
        "db_path": str(repos.db),
        "checkouts": {"kernel": str(repos.host)},
        "health": {"reader": "http://127.0.0.1:1/healthz"},
        "task_path": "\\earnings-summary\\",
        "deploy": {"checkout": "kernel", "service": "es-dashboard", "backup_dir": "D:\\b"},
    }


def _request_of(script: str) -> dict[str, Any]:
    line = script.strip().splitlines()[-1]
    assert line.startswith("main(json.loads(") and line.endswith("))")
    return json.loads(json.loads(line[len("main(json.loads(") : -2]))


@dataclass
class FakeTransport:
    reply: dict[str, Any]
    requests: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])

    def __call__(self, _config: dict[str, Any], script: str) -> str:
        self.requests.append(_request_of(script))
        return "banner noise\n" + json.dumps({"ok": True, **self.reply}) + "\n"


def _state(repos: Repos, **change: Any) -> dict[str, Any]:
    return {
        "host": "HOST",
        "time_utc": "2026-12-19T20:00:00Z",
        "local_time": "2026-12-19T12:00:00",
        "head": repos.c1,
        "dirty": [],
        "commit_present": True,
        "is_fast_forward": True,
        "db_schema_version": 2,
        "maintenance_latch": None,
        "active_kernel_jobs": [],
        "service_status": "Running",
        "service_pid": 4242,
        "service_start_time": "2026-12-19T01:00:00",
        "health": {"reader": "200"},
        "tasks": {
            "counterread_backup": {"state": "Ready", "next": "2026-12-20T02:40:00"},
            "counterread_loop": {"state": "Ready", "next": "2026-12-19T13:20:00"},
        },
        **change,
    }


def _plan(
    repos: Repos, capsys: pytest.CaptureFixture[str], sha: str, *extra: str, **change: Any
) -> tuple[int, str, FakeTransport]:
    transport = FakeTransport({"state": _state(repos, **change)})
    argv = ["plan", sha, "--repo", str(repos.dev), "--skip-ci-check", *extra]
    code = deploy.main(argv, transport, config=_config(repos))
    return code, capsys.readouterr().out, transport


def test_plan_go(repos: Repos, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, transport = _plan(repos, capsys, repos.c2[:9])
    assert code == deploy.GO, out
    assert out.startswith(f"GO: release {repos.c2[:12]} to HOST")
    assert transport.requests == [
        {
            "action": "plan",
            "checkout": str(repos.host),
            "service": "es-dashboard",
            "db_path": str(repos.db),
            "latch_path": "",
            "health": {"reader": "http://127.0.0.1:1/healthz"},
            "task_path": "\\earnings-summary\\",
            "guard_tasks": ["counterread_backup", "counterread_loop"],
            "window_minutes": 10,
            "health_timeout": 60,
            "backup_dir": "D:\\b",
            "sha": repos.c2,
            "fetch": False,
        }
    ]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"dirty": ["?? stray.py"]}, "dirty"),
        ({"is_fast_forward": False}, "not_fast_forward"),
        ({"maintenance_latch": "restore in progress"}, "latch"),
        ({"active_kernel_jobs": [{"pid": 9, "command": "python -m kernel loop"}]}, "active_job"),
        (
            {
                "local_time": "2026-12-19T02:35:00",
                "tasks": {"counterread_backup": {"state": "Ready", "next": "2026-12-19T02:40:00"}},
            },
            "task_window",
        ),
        (
            {"tasks": {"counterread_backup": {"state": "Running", "running": True, "next": None}}},
            "task_running",
        ),
        (
            {"tasks": {"counterread_loop": {"state": "Ready", "next": "2026-12-19T12:08:00"}}},
            "task_window",
        ),
        ({"tasks": {"counterread_loop": {"state": "Running", "running": True}}}, "task_running"),
    ],
)
def test_plan_blocked(
    repos: Repos, capsys: pytest.CaptureFixture[str], change: dict[str, Any], code: str
) -> None:
    exit_code, out, _ = _plan(repos, capsys, repos.c2, **change)
    assert exit_code == deploy.BLOCKED
    assert out.startswith("BLOCKED")
    assert f"  - {code}: " in out
    assert out.count("  - ") == 1


def test_plan_blocks_a_schema_bump_without_migrate(
    repos: Repos, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _plan(repos, capsys, repos.c3, "--skip-main-check")
    assert code == deploy.BLOCKED
    assert "schema_change: database v2 -> v3 needs --migrate" in out


def test_plan_allows_a_schema_bump_with_migrate(
    repos: Repos, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _plan(repos, capsys, repos.c3, "--skip-main-check", "--migrate")
    assert code == deploy.GO, out
    assert "migration v2 -> v3" in out


def test_plan_blocks_a_commit_not_on_main(repos: Repos, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _plan(repos, capsys, repos.side, is_fast_forward=False)
    assert code == deploy.BLOCKED
    assert "not_on_main" in out


def test_plan_decides_fast_forward_locally_when_the_host_lacks_the_commit(
    repos: Repos, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _plan(repos, capsys, repos.c2, is_fast_forward=None, commit_present=False)
    assert code == deploy.GO, out
    assert "fast-forward True" in out


def test_ci_blockers() -> None:
    assert deploy.ci_blockers({"check_runs": []})[0]["code"] == "ci_missing"
    runs = [
        {"name": "lint", "status": "completed", "conclusion": "success"},
        {"name": "skip", "status": "completed", "conclusion": "skipped"},
    ]
    assert deploy.ci_blockers({"check_runs": runs}) == []
    runs += [
        {"name": "tests", "status": "in_progress", "conclusion": None},
        {"name": "win", "status": "completed", "conclusion": "failure"},
    ]
    assert _codes(deploy.ci_blockers({"check_runs": runs})) == {"ci_pending", "ci_failed"}


def _apply_result(repos: Repos, verdict: str, **extra: Any) -> dict[str, Any]:
    return {
        "action": "apply",
        "verdict": verdict,
        "sha": repos.c2,
        "expect_head": repos.c1,
        "host": "HOST",
        "head_before": repos.c1,
        "head_after": repos.c2 if verdict == "applied" else repos.c1,
        "migrated": False,
        "rolled_back": verdict == "rolled_back",
        "health": {"reader": "200"},
        "blockers": [],
        "steps": [{"step": "git fetch", "ok": True, "seconds": 0.5, "detail": ""}],
        "restore_instructions": [],
        "started_utc": "2026-12-19T20:00:00Z",
        "finished_utc": "2026-12-19T20:00:09Z",
        "seconds": 9.0,
        **extra,
    }


def _apply(
    repos: Repos, tmp_path: Path, transport: FakeTransport, *extra: str, ask: deploy.Ask = input
) -> int:
    argv = [
        "apply",
        repos.c2,
        "--expect-head",
        repos.c1[:8],
        "--repo",
        str(repos.dev),
        "--skip-ci-check",
        "--receipts",
        str(tmp_path / "receipts"),
        *extra,
    ]
    return deploy.main(argv, transport, ask=ask, config=_config(repos))


def test_apply_refuses_without_the_apply_flag(
    repos: Repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = FakeTransport({})
    assert _apply(repos, tmp_path, transport, "--yes") == deploy.BLOCKED
    assert "add --apply" in capsys.readouterr().out
    assert transport.requests == []


def test_apply_requires_the_typed_short_commit(repos: Repos, tmp_path: Path) -> None:
    transport = FakeTransport(_apply_result(repos, "applied"))
    assert _apply(repos, tmp_path, transport, "--apply", ask=lambda _p: "nope") == deploy.BLOCKED
    assert transport.requests == []
    assert _apply(repos, tmp_path, transport, "--apply", ask=lambda _p: repos.c2[:7]) == 0
    assert len(transport.requests) == 1


def test_apply_sends_the_exact_payload_and_writes_a_clean_receipt(
    repos: Repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    leaked = (
        "fatal: https://user:dummy-credential@github.com/o/r denied"  # pragma: allowlist secret
    )
    result = _apply_result(
        repos,
        "applied",
        steps=[{"step": "git fetch", "ok": True, "seconds": 1.0, "detail": leaked}],
        env={"EXTRA_ENV": "unallowed-field-value"},
    )
    transport = FakeTransport(result)
    assert _apply(repos, tmp_path, transport, "--apply", "--yes", "--migrate") == 0
    (request,) = transport.requests
    assert request == {
        **deploy.base_request(_config(repos), "apply"),
        "sha": repos.c2,
        "expect_head": repos.c1,
        "migrate": True,
        "overrides": [],
    }
    (receipt,) = (tmp_path / "receipts").iterdir()
    assert receipt.name.endswith(f"-{repos.c2[:7]}.json")
    text = receipt.read_text(encoding="utf-8")
    for omitted in (
        "dummy-credential",
        "unallowed-field-value",
        "secret-alias",
        "ssh-config-secret",
    ):
        assert omitted not in text
    assert "://***@github.com/o/r" in text
    saved = json.loads(text)
    assert saved["verdict"] == "applied"
    assert saved["sha"] == repos.c2
    assert saved["health"] == {"reader": "200"}
    assert "APPLIED" in capsys.readouterr().out


def test_apply_reports_a_rollback_after_failed_health(
    repos: Repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = FakeTransport(_apply_result(repos, "rolled_back", rollback_healthy=True))
    assert _apply(repos, tmp_path, transport, "--apply", "--yes") == 1
    assert "ROLLED_BACK" in capsys.readouterr().out
    (receipt,) = (tmp_path / "receipts").iterdir()
    assert json.loads(receipt.read_text(encoding="utf-8"))["rolled_back"] is True


def test_apply_reports_restore_steps_after_a_migration(
    repos: Repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    steps = ["The migration ran.", 'python -m kernel restore --from "b.db" --db "<new path>"']
    result = _apply_result(repos, "failed", migrated=True, restore_instructions=steps)
    transport = FakeTransport(result)
    assert _apply(repos, tmp_path, transport, "--apply", "--yes", "--migrate") == 1
    out = capsys.readouterr().out
    assert "FAILED" in out
    assert "kernel restore" in out


def _rollback(repos: Repos, tmp_path: Path, transport: FakeTransport, *extra: str) -> int:
    argv = ["rollback", "--to", repos.c1, "--expect-head", repos.c2, "--repo", str(repos.dev)]
    argv += ["--receipts", str(tmp_path / "receipts"), *extra]
    return deploy.main(argv, transport, ask=lambda _p: "", config=_config(repos))


def test_rollback_refuses_without_the_apply_flag(repos: Repos, tmp_path: Path) -> None:
    transport = FakeTransport({})
    assert _rollback(repos, tmp_path, transport, "--yes") == deploy.BLOCKED
    assert transport.requests == []


def test_rollback_blocked_when_the_host_is_dirty(
    repos: Repos, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = [{"code": "dirty", "detail": "1 changed or untracked paths:  M README.md"}]
    result = {**_apply_result(repos, "blocked", blockers=blocked), "action": "rollback"}
    transport = FakeTransport(result)
    assert _rollback(repos, tmp_path, transport, "--apply", "--yes") == deploy.BLOCKED
    assert "dirty" in capsys.readouterr().out


def test_rollback_sends_reset_keep_request(repos: Repos, tmp_path: Path) -> None:
    result = {**_apply_result(repos, "applied"), "action": "rollback", "sha": repos.c1}
    transport = FakeTransport(result)
    assert _rollback(repos, tmp_path, transport, "--apply", "--yes") == 0
    (request,) = transport.requests
    assert request["action"] == "rollback"
    assert request["to_sha"] == repos.c1
    assert request["expect_head"] == repos.c2
    assert len(list((tmp_path / "receipts").iterdir())) == 1


def test_end_to_end_plan_through_a_local_python_transport(
    repos: Repos, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command line, the payload and a local `python -I -` standing in for SSH."""

    def local(_config: dict[str, Any], script: str) -> str:
        done = subprocess.run(
            [sys.executable, "-I", "-"], input=script.encode(), capture_output=True, check=True
        )
        return done.stdout.decode()

    config: dict[str, Any] = {**_config(repos), "health": {}}
    code = deploy.main(
        ["plan", repos.c2, "--repo", str(repos.dev), "--skip-ci-check"], local, config=config
    )
    out = capsys.readouterr().out
    assert code in (deploy.GO, deploy.BLOCKED)
    assert f"host HEAD {repos.c1[:12]}" in out
    assert "schema db v2  target v2" in out
