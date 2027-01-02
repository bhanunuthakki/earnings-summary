"""Host tool: synthetic fixtures only. The payload runs in a local Python, never over SSH."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kernel import host, host_remote, loop, prebrief, reader_v4
from kernel.store import KernelStore


def _local(_config: dict[str, Any], script: str) -> str:
    """Stand-in for SSH: run the payload exactly as the host would, under `python -I -`."""
    done = subprocess.run(
        [sys.executable, "-I", "-"], input=script.encode(), capture_output=True, check=True
    )
    return done.stdout.decode()


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    db = tmp_path / "fixture.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE fact (ticker TEXT, value REAL, raw BLOB)")
    conn.executemany(
        "INSERT INTO fact VALUES (?, ?, ?)",
        [("NU", 1.5, b"ab"), ("MELI", None, None), ("WIX", 3.0, None)],
    )
    conn.commit()
    conn.close()
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "run.log").write_text("start\nStage 1 ok\nTraceback: boom\nexit 1\n", encoding="utf-8")
    (logs / ".env").write_text("KEY=synthetic\n", encoding="utf-8")
    values = {
        "ssh_config": "unused",
        "ssh_alias": "unused",
        "python": "python",
        "db_path": str(db),
        "checkouts": {"runtime": str(tmp_path)},
        "log_dir": str(logs),
        "task_path": "\\fixture\\",
        "services": ["svc-a", "svc-b"],
        "health": {},
        "ports": [7421],
    }
    path = tmp_path / "host.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    monkeypatch.setenv("EARNINGS_SUMMARY_HOST_CONFIG", str(path))
    return values


def _run(
    argv: list[str], capsys: pytest.CaptureFixture[str], transport: host.Transport = _local
) -> tuple[int, str, str]:
    code = host.main(argv, transport)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_sql_prints_a_compact_table_and_marks_truncation(
    config: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        ["sql", "SELECT ticker, value, raw FROM fact ORDER BY ticker", "--limit", "2"], capsys
    )
    assert code == 0
    assert out.splitlines()[:3] == ["ticker  value  raw", "MELI", "NU      1.5    <2 bytes>"]
    assert "first 2 shown" in out


def test_sql_refuses_writes_before_and_on_the_host(
    config: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(["sql", "DELETE FROM fact"], capsys)
    assert code == 1 and "only SELECT" in err
    # The payload itself is read-only even if the local check is bypassed.
    reply = host_remote.sql({"db_path": config["db_path"], "query": "SELECT 1", "limit": 1})
    assert reply["rows"] == [[1]]
    with pytest.raises(host_remote.HostError, match=r"readonly|read-only|query_only"):
        host_remote.sql({"db_path": config["db_path"], "query": "DELETE FROM fact", "limit": 1})
    assert sqlite3.connect(config["db_path"]).execute("SELECT count(*) FROM fact").fetchone() == (
        3,
    )


def test_sql_error_and_missing_database_are_direct(
    config: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(["sql", "SELECT nope FROM fact"], capsys)
    assert code == 1 and err.strip() == "host: sql error: no such column: nope"
    Path(config["db_path"]).unlink()
    code, _, err = _run(["sql", "SELECT 1"], capsys)
    assert code == 1 and "database not found" in err
    assert not Path(config["db_path"]).exists()  # a read never creates the database


def test_read_tails_greps_and_refuses_credential_files(
    config: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(["read", "logs:run.log", "--grep", "traceback|exit"], capsys)
    assert code == 0 and out.splitlines()[1:] == ["3: Traceback: boom", "4: exit 1"]
    code, out, _ = _run(["read", "logs:run.log", "--tail", "1"], capsys)
    assert out.splitlines()[1:] == ["4: exit 1"]
    code, out, err = _run(["read", "logs:.env"], capsys)
    assert code == 1 and "credential file" in err and "synthetic" not in out + err


def test_ls_resolves_configured_roots(
    config: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(["ls", "runtime:logs", "--match", "run"], capsys)
    assert code == 0 and out.splitlines()[-1].endswith("run.log")
    code, _, err = _run(["ls", "elsewhere:x"], capsys)
    assert code == 1 and "unknown root `elsewhere:`" in err


def test_status_tasks_and_procs_format_host_replies(
    config: dict[str, Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    replies: dict[str, Any] = {
        "Get-Service": {"Name": "svc-a", "Status": "Running"},  # one item: an object, not a list
        "Get-ScheduledTask": [
            {
                "name": "b_job",
                "state": "Ready",
                "last": "2026-11-29 06:30",
                "result": 0,
                "next": "2026-11-30 06:30",
            },
            {"name": "a_job", "state": "Disabled", "last": "", "result": 267011, "next": ""},
            {
                "name": "c_job",
                "state": "Ready",
                "last": "2026-11-29 07:00",
                "result": 1,
                "next": "",
            },
        ],
        "Get-NetTCPConnection": [],
        "Get-CimInstance": {
            "pid": 42,
            "parent": 7,
            "started": "11-29 06:30",
            "command": "python.exe -m kernel loop",
        },
    }

    def fake_powershell(script: str, timeout: int = 60) -> Any:
        return next(value for key, value in replies.items() if script.startswith(key))

    monkeypatch.setattr(host_remote, "_powershell", fake_powershell)

    def in_process(_config: dict[str, Any], script: str) -> str:
        request = json.loads(json.loads(script.rsplit("main(json.loads(", 1)[1].rsplit("))", 1)[0]))
        host_remote.main(request)
        return capsys.readouterr().out

    code, out, _ = _run(["status"], capsys, in_process)
    assert code == 0
    assert "service svc-a: Running" in out and "service svc-b: not found" in out
    assert "revision runtime:" in out and out.rstrip().endswith("maintenance latch: clear")

    code, out, _ = _run(["tasks", "--problems"], capsys, in_process)
    assert [line.split()[0] for line in out.splitlines()] == ["task", "a_job", "c_job"]

    code, out, _ = _run(["procs"], capsys, in_process)
    assert out.splitlines() == [
        "listener 7421: none",
        "python pid 42 parent 7 since 11-29 06:30: python.exe -m kernel loop",
    ]


def test_missing_configuration_and_ssh_failure_are_direct(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EARNINGS_SUMMARY_HOST_CONFIG", str(tmp_path / "absent.json"))
    code, _, err = _run(["status"], capsys)
    assert code == 1 and "host configuration not found" in err and "do not guess" in err

    def no_reply(_config: dict[str, Any], _script: str) -> str:
        return "banner only\n"

    (tmp_path / "absent.json").write_text(
        '{"ssh_config": "x", "ssh_alias": "y", "python": "python"}'
    )
    code, _, err = _run(["status"], capsys, no_reply)
    assert code == 1 and err.strip() == "host: host sent no JSON reply"


# --- check -----------------------------------------------------------------------------------

EVAL_CRON = "CRON_TZ=America/Los_Angeles 0 20 1 * *"
SIDECAR = "counterread-monthly-eval"


class Machine:
    """A synthetic Windows host in a good state. A test changes one part, then asks."""

    def __init__(self, tmp: Path, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        self.home, self.now, self.db = tmp / "home", dt.datetime.now(), tmp / "kernel.db"
        self.latch = tmp / "latch"
        KernelStore.create(self.db).close()
        config |= {
            "db_path": str(self.db),
            "services": ["es-dashboard", "portfolio_tracker_api"],
            "health": {
                "reader": "http://127.0.0.1:7421/healthz",
                "tracker": "http://127.0.0.1:8000/health",
            },
            "latch_path": str(self.latch),
        }
        (tmp / "host.json").write_text(json.dumps(config), encoding="utf-8")
        self.services = {"es-dashboard": "Running", "portfolio_tracker_api": "Running"}
        self.http = {"7421": "200", "8000": "200"}
        self.login: object = {"loggedIn": True, "email": "private@example.com"}
        self.tasks: dict[str, dict[str, Any]] = {
            f"counterread_{name}": {
                "name": f"counterread_{name}",
                "state": "Ready",
                "result": 0,
                "missed": 0,
                "last": self.ago(hours=1),
                "next": self.ago(hours=-3),
            }
            for name in ("loop", "backup", "eval")
        }
        self.tasks["counterread_eval"]["state"] = "Disabled"
        self.sidecar(SIDECAR, EVAL_CRON, ran=True)

        def powershell(script: str, timeout: int = 60) -> Any:
            if script.startswith("Get-Service"):
                return [{"Name": k, "Status": v} for k, v in self.services.items()]
            return list(self.tasks.values())

        def http(url: str) -> str:
            return next(state for port, state in self.http.items() if port in url)

        def which(name: str, path: str | None = None) -> str:
            return f"/bin/{name}"

        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert argv == ["/bin/claude", "auth", "status", "--json"]  # and never a model call
            assert "ANTHROPIC_API_KEY" not in kwargs["env"]
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.login), "")

        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("USERPROFILE", str(self.home))
        monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient")
        monkeypatch.setattr(host_remote, "_powershell", powershell)
        monkeypatch.setattr(host_remote, "_http_status", http)
        monkeypatch.setattr(host_remote.shutil, "which", which)
        monkeypatch.setattr(host_remote.subprocess, "run", run)

    def ago(self, **span: float) -> str:
        return (self.now - dt.timedelta(**span)).strftime("%Y-%m-%d %H:%M")

    def sidecar(self, ident: str, cron: str, *, ran: bool) -> None:
        folder = self.home / ".gemini" / "config" / "sidecars" / ident
        folder.mkdir(parents=True, exist_ok=True)
        spec = {"display_name": f"Name of {ident}", "args": [cron, "agentapi", "SECRET PROMPT"]}
        (folder / "sidecar.json").write_text(json.dumps(spec), encoding="utf-8")
        if ran:
            events = self.home / ".gemini" / "antigravity" / "sidecar_data" / ident / "events"
            events.mkdir(parents=True, exist_ok=True)
            (events / "1.json").write_text("{}", encoding="utf-8")

    def ran(self, job: str, status: str, reason: str | None = None, **detail: Any) -> None:
        kernel = KernelStore.open(self.db)
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        kernel.insert_one(
            "runs",
            {
                "job": job,
                "started_at": stamp,
                "status": status,
                "reason_code": reason,
                "detail_json": json.dumps(detail),
            },
        )
        kernel.commit()
        kernel.close()

    def saved(self, ticker: str, kind: str, period_end: str, *, hours: int) -> None:
        """A saved report. It writes no run, as the loop and the prebrief do not."""
        kernel = KernelStore.open(self.db)
        at = dt.datetime.now(dt.UTC) + dt.timedelta(hours=hours)
        kernel.insert_one(
            "artifacts",
            {
                "issuer_id": kernel.ensure_issuer(ticker),
                "kind": kind,
                "period_end": period_end,
                "body_md": "BODY",
                "citations_json": "[]",
                "input_sha256": f"input {hours}",
                "verification": "g",
                "created_at": at.isoformat(timespec="seconds"),
            },
        )
        kernel.commit()
        kernel.close()

    def check(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, str]]:
        """The exit code, and the text under each of the three headings."""

        def in_process(_config: dict[str, Any], script: str) -> str:
            asked = script.rsplit("main(json.loads(", 1)[1].rsplit("))", 1)[0]
            host_remote.main(json.loads(json.loads(asked)))
            reply = capsys.readouterr().out
            assert "SECRET PROMPT" not in reply and "private@example.com" not in reply
            return reply

        code, out, err = _run(["check"], capsys, in_process)
        assert not err
        _, action, quiet, fine = re.split(r"\n\n(?=Action|Quiet|OK)", out)
        return code, {"action": action, "quiet": quiet, "ok": fine}


@pytest.fixture
def machine(tmp_path: Path, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Machine:
    return Machine(tmp_path, config, monkeypatch)


def test_check_exits_0_when_healthy_or_only_paused(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    code, said = machine.check(capsys)
    assert code == 0 and said["action"] == "Action needed (0)"
    for line in (
        "es-dashboard is running",
        "Claude is signed in",
        "latch is clear",
        "Task counterread_loop ran",
        "counterread_eval ran in Antigravity",
    ):
        assert line in said["ok"]
    assert "sign-in cannot be checked from here" in said["quiet"]
    machine.ran("llm_call", "failed", "quota", ticker="NU", transport="subscription_cli")
    machine.ran("owner_bar_grade", "queued", "quota", ticker="NU")
    machine.ran("earnings_loop", "partial", readouts=[{"reason": "LLMError: quota"}])
    machine.tasks["counterread_loop"]["result"] = 1  # what a paused pass exits with
    code, said = machine.check(capsys)
    assert code == 0 and said["action"] == "Action needed (0)"
    assert "Queued (quota): llm call x1" in said["quiet"]
    assert "Task counterread_loop: Queued (quota)" in said["quiet"]


def test_check_gives_each_problem_one_fix(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.services["es-dashboard"] = "Stopped"
    machine.http["8000"] = "down (URLError)"
    machine.latch.write_text("release 12", encoding="utf-8")
    machine.login = {"loggedIn": False}
    machine.tasks["counterread_loop"]["result"] = 1
    machine.tasks["counterread_backup"]["last"] = machine.ago(days=3)
    call = {"ticker": "NU", "purpose": "readout"}
    machine.ran("llm_call", "failed", "auth", transport="antigravity_cli", **call)
    machine.ran("llm_call", "failed", "timeout", transport="subscription_cli", **call)
    machine.ran("readout", "refused", "gate_refused", ticker="MELI")
    code, said = machine.check(capsys)
    lines = said["action"].splitlines()
    assert code == 1 and lines[0] == "Action needed (9)"
    fixes = dict(zip(lines[1::2], lines[2::2], strict=True))
    assert all(p.startswith("- ") and f.startswith("  Fix: ") for p, f in fixes.items())
    for problem, fix in (
        ("es-dashboard is not running (Stopped)", "Restart es-dashboard"),
        ("tracker does not answer", "Restart portfolio_tracker_api"),
        ("latch is set: release 12", "last release"),
        ("Claude is signed out", "Run claude login in Windows PowerShell"),
        ("counterread_loop ended with code 1", "logs:loop.log"),
        ("counterread_backup is overdue", "Task Scheduler"),
        ("Antigravity refused the sign-in", "Open Antigravity on the Windows desktop and sign in"),
        ("llm call failed for NU (timeout)", "kernel.host sql"),
        ("fact check refused readout for MELI", "Trust page"),
    ):
        assert [f for p, f in fixes.items() if problem in p and fix in f], problem


def test_a_missing_cli_has_a_concrete_fix(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    for transport in ("subscription_cli", "antigravity_cli"):
        machine.ran("llm_call", "failed", "no_cli", ticker="NU", transport=transport)
    machine.ran("owner_bar_grade", "queued", "no_cli", ticker="NU")
    code, said = machine.check(capsys)
    assert code == 1 and "Action needed (2)" in said["action"]
    assert "Fix: In Windows PowerShell, run: irm https://claude.ai/install.ps1" in said["action"]
    assert "Fix: Install Antigravity with its agy command on Windows" in said["action"]
    assert "Queued (Antigravity unavailable): owner bar grade x1" in said["quiet"]


def test_a_failure_followed_by_a_good_run_needs_no_action(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    call = {"purpose": "readout", "transport": "subscription_cli"}
    for ticker, reason in (("NU", "auth"), ("NU", "timeout"), ("MELI", "timeout")):
        machine.ran("llm_call", "failed", reason, ticker=ticker, **call)
    machine.ran("llm_call", "ok", ticker="NU", **call)
    code, said = machine.check(capsys)
    assert code == 1 and "Action needed (1)" in said["action"]  # NU's good run is not MELI's
    assert "llm call failed for MELI" in said["action"]
    assert "2 earlier failures were followed by a good run" in said["quiet"]


def test_a_good_job_run_clears_earlier_llm_call_failure_for_that_job_and_ticker(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.ran(
        "llm_call",
        "failed",
        "exit_1",
        ticker="NU",
        purpose="owner_bar_grade",
        transport="antigravity_cli",
    )
    machine.ran(
        "llm_call",
        "failed",
        "exit_1",
        ticker="NU",
        purpose="decision_clarity",
        transport="subscription_cli",
    )
    machine.ran(
        "llm_call",
        "failed",
        "exit_1",
        ticker="MELI",
        purpose="owner_bar_grade",
        transport="antigravity_cli",
    )
    machine.ran("owner_bar_grade", "graded", ticker="NU", purpose="research")
    code, said = machine.check(capsys)
    assert code == 1 and "Action needed (2)" in said["action"]
    # NU's owner_bar_grade llm_call failure was cleared, while NU (decision_clarity,
    # subscription_cli) and MELI (owner_bar_grade, antigravity_cli) remain open.
    assert "1 earlier failures were followed by a good run" in said["quiet"]
    assert "llm call failed for NU (exit_1) 1 time" in said["action"]
    assert "llm call failed for MELI (exit_1) 1 time" in said["action"]


@pytest.mark.parametrize("job", list(host.REPORTS))
def test_a_refused_report_is_over_when_a_newer_one_is_saved(
    machine: Machine, capsys: pytest.CaptureFixture[str], job: str
) -> None:
    def still_open() -> bool:
        """What the check says, which must be what the Trust page's rule says."""
        code, said = machine.check(capsys)
        found = f"The fact check refused {job.replace('_', ' ')} for NU" in said["action"]
        kernel = KernelStore.open(machine.db)
        assert found is bool(kernel.refusals(job, host.REPORTS[job]))
        kernel.close()
        assert code == int(found)
        return found

    kernel = KernelStore.open(machine.db)
    kernel.ensure_issuer("NU")
    kernel.commit()
    kernel.close()
    machine.ran(job, "refused", "gate_refused", ticker="NU", period_end="2026-09-30")
    assert still_open()
    kind = host.REPORTS[job]
    machine.saved("NU", kind, "2026-09-30", hours=-1)  # the version before the refused draft
    machine.saved("NU", kind, "2026-06-30", hours=1)  # another quarter
    machine.saved("NU", "research_memo", "2026-09-30", hours=1)  # another report
    machine.saved("MELI", kind, "2026-09-30", hours=1)  # another company
    assert still_open()
    machine.saved("NU", kind, "2026-09-30", hours=1)
    assert not still_open()


def test_check_follows_the_registry_when_a_task_moves_to_antigravity(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    task = machine.tasks["counterread_eval"]
    task["state"] = "Ready"
    code, said = machine.check(capsys)
    assert code == 1 and "counterread_eval runs twice" in said["action"]
    events = machine.home / ".gemini" / "antigravity" / "sidecar_data" / SIDECAR / "events"
    (events / "1.json").unlink()  # installed and not switched on: Windows still has it
    code, said = machine.check(capsys)
    assert code == 0 and "Windows still runs it" in said["quiet"]
    task["state"] = "Disabled"
    code, said = machine.check(capsys)
    assert code == 0 and "Check that it is enabled in Antigravity" in said["quiet"]
    machine.sidecar(SIDECAR, "CRON_TZ=America/Los_Angeles 0 9 * * *", ran=True)
    code, said = machine.check(capsys)
    assert code == 1 and f"set the automation's schedule to {EVAL_CRON}" in said["action"]
    (machine.home / ".gemini" / "config" / "sidecars" / SIDECAR / "sidecar.json").unlink()
    code, said = machine.check(capsys)
    assert code == 1 and "so nothing runs it" in said["action"]


def test_a_part_that_cannot_be_read_is_not_called_healthy(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    machine.db.unlink()

    def broken(script: str, timeout: int = 60) -> Any:
        raise host_remote.HostError("powershell failed: denied")

    monkeypatch.setattr(host_remote, "_powershell", broken)
    code, said = machine.check(capsys)
    assert code == 1
    for part in ("The services", "The Windows tasks", "The database's runs"):
        assert f"{part} could not be read" in said["action"]
    assert "No failure" not in said["ok"] and "is not registered" not in said["action"]


def test_check_reads_run_statuses_as_the_trust_page_does() -> None:
    words = reader_v4._STATUSES  # pyright: ignore[reportPrivateUsage]
    assert set(host.FINE) == {status for status, said in words.items() if said == "Completed"}
    assert set(host.NEUTRAL) <= set(words)
    assert host.REPORTS == {"readout": loop.KIND, prebrief.KIND: prebrief.KIND}
