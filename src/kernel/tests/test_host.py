"""Host tool: synthetic fixtures only. The payload runs in a local Python, never over SSH."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kernel import host, host_remote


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
