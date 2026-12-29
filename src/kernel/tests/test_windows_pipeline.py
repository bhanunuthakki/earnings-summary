"""Windows pipeline: scheduled-task XML, the `.bat` wrappers, the host payload and the reader.

The XML and line-ending checks run everywhere. The rest runs only on Windows, in temporary
folders with stubbed kernels; nothing touches a live database, task or service. Task
registration uses the throwaway `\\ci-test\\` folder and deletes what it creates.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from kernel import host, modeleval, safe_xml

KERNEL = Path(__file__).resolve().parents[1]
REPO = KERNEL.parents[1]
SCHEDULE = KERNEL / "schedule"
TASK_NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
TASKS = sorted(SCHEDULE.glob("*.task.xml"))
BATS = sorted(SCHEDULE.glob("*.bat"))
windows = pytest.mark.skipif(os.name != "nt", reason="Windows-only pipeline test")


# Everywhere.


def test_three_task_definitions_exist() -> None:
    assert [path.name for path in TASKS] == [
        "counterread_backup.task.xml",
        "counterread_eval.task.xml",
        "counterread_loop.task.xml",
    ]


@pytest.mark.parametrize("path", TASKS, ids=lambda path: path.name)
def test_task_xml_is_valid_and_ignores_overlapping_runs(path: Path) -> None:
    root = safe_xml.fromstring(path.read_bytes())
    assert root.tag == f"{TASK_NS}Task"
    policy = root.find(f"{TASK_NS}Settings/{TASK_NS}MultipleInstancesPolicy")
    assert policy is not None
    assert policy.text == "IgnoreNew"
    commands = [node.text or "" for node in root.iter(f"{TASK_NS}Command")]
    assert commands
    for command in commands:
        name = command.replace("/", "\\").rsplit("\\", 1)[-1]
        assert name.endswith(".bat"), command
        assert (SCHEDULE / name).is_file(), f"{path.name} runs missing {name}"


def test_backup_task_runs_at_0240() -> None:
    root = safe_xml.fromstring((SCHEDULE / "counterread_backup.task.xml").read_bytes())
    starts = [node.text or "" for node in root.iter(f"{TASK_NS}StartBoundary")]
    assert starts
    assert all(start.endswith("T02:40:00") for start in starts)


@pytest.mark.parametrize("path", BATS, ids=lambda path: path.name)
def test_gitattributes_checks_out_wrappers_with_crlf(path: Path) -> None:
    """cmd.exe misreads labels and `goto` in LF-only batch files."""
    relative = path.relative_to(REPO).as_posix()
    done = subprocess.run(
        ["git", "-C", str(REPO), "check-attr", "eol", "--", relative],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == f"{relative}: eol: crlf"


def test_the_monthly_eval_captures_enough_cases_for_a_verdict() -> None:
    """Under ``MIN_N`` judged cases every purpose ends as insufficient_data."""
    text = (SCHEDULE / "run_kernel_eval.bat").read_text(encoding="utf-8")
    (capture,) = [line for line in text.splitlines() if "kernel eval capture" in line]
    asked = capture.split("--per-purpose ", 1)[1].split()[0]
    assert int(asked) >= modeleval.MIN_N


# Windows: the wrappers, with a stub kernel that records how it was started.

STUB = """
import json, os, sys
verb = sys.argv[1] if len(sys.argv) > 1 else ""
with open(os.environ["STUB_OUT"], "a", encoding="utf-8") as out:
    out.write(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": {k: os.environ.get(k) for k in (
            "PYTHONPATH", "KERNEL_THESIS_ROOT", "EDGAR_USER_AGENT", "KHOME", "ROOT")},
        "keys": sorted(os.environ),
    }) + "\\n")
sys.exit(int(os.environ.get("STUB_EXIT_" + verb, "0")))
"""
SECRET_KEYS = ("OPENAI_API_KEY", "GEMINI_API_KEY", "CLAUDE_API_KEY")


def _clone(tmp_path: Path) -> Path:
    """A fake checkout whose path holds a space and parentheses."""
    clone = tmp_path / "dir (1)"
    schedule = clone / "src" / "kernel" / "schedule"
    schedule.mkdir(parents=True)
    for bat in BATS:
        shutil.copyfile(bat, schedule / bat.name)
    (clone / "src" / "kernel" / "__init__.py").write_text("", encoding="utf-8")
    (clone / "src" / "kernel" / "__main__.py").write_text(STUB, encoding="utf-8")
    (clone / "micro_thesis" / "holdings").mkdir(parents=True)
    return clone


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    drop = {"COUNTERREAD_HOME", "COUNTERREAD_PYTHON", "PYTHONPATH", "KERNEL_THESIS_ROOT"}
    drop |= {"EDGAR_USER_AGENT", *SECRET_KEYS}
    env = {key: value for key, value in os.environ.items() if key.upper() not in drop}
    appdata = tmp_path / "app data"
    appdata.mkdir(exist_ok=True)
    env.update(
        COUNTERREAD_PYTHON=sys.executable,
        STUB_OUT=str(tmp_path / "stub.jsonl"),
        APPDATA=str(appdata),
    )
    env.update(extra)
    return env


def _wrapper(
    clone: Path, name: str, args: list[str], env: dict[str, str]
) -> tuple[int, list[dict[str, Any]]]:
    bat = clone / "src" / "kernel" / "schedule" / name
    line = " ".join(f'"{part}"' for part in [str(bat), *args])
    done = subprocess.run(
        line, shell=True, env=env, cwd=clone.parent, capture_output=True, text=True, timeout=180
    )
    out = Path(env["STUB_OUT"])
    records = (
        [json.loads(row) for row in out.read_text(encoding="utf-8").splitlines() if row]
        if out.exists()
        else []
    )
    out.unlink(missing_ok=True)
    return done.returncode, records


def _same(left: str | None, right: Path) -> bool:
    return left is not None and os.path.normcase(os.path.normpath(left)) == os.path.normcase(
        os.path.normpath(str(right))
    )


@windows
def test_loop_wrapper_uses_an_explicit_home_and_the_clone(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "home (x) dir"
    home.mkdir()
    code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", str(home)], _env(tmp_path))
    assert code == 0
    (record,) = records
    argv = record["argv"]
    assert argv[0] == "loop"
    assert _same(argv[argv.index("--db") + 1], home / "counterread.db")
    assert _same(argv[argv.index("--root") + 1], clone / "micro_thesis" / "holdings")
    assert _same(record["env"]["KERNEL_THESIS_ROOT"], clone / "micro_thesis" / "holdings")
    assert _same(record["env"]["PYTHONPATH"], clone / "src")
    assert _same(record["cwd"], clone)
    assert (home / "loop.log").exists()


@windows
def test_home_holdings_win_over_the_clone_holdings(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "home"
    (home / "holdings").mkdir(parents=True)
    code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", str(home)], _env(tmp_path))
    assert code == 0
    argv = records[0]["argv"]
    assert _same(argv[argv.index("--root") + 1], home / "holdings")
    assert _same(records[0]["env"]["KERNEL_THESIS_ROOT"], home / "holdings")


@windows
def test_empty_home_argument_uses_counterread_home(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "from env"
    home.mkdir()
    env = _env(tmp_path, COUNTERREAD_HOME=str(home))
    code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", ""], env)
    assert code == 0
    argv = records[0]["argv"]
    assert _same(argv[argv.index("--db") + 1], home / "counterread.db")


@windows
def test_an_existing_file_as_home_falls_back_to_the_clone_data_folder(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    legacy_db = tmp_path / "legacy.db"
    legacy_db.write_bytes(b"")
    code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", str(legacy_db)], _env(tmp_path))
    assert code == 0
    argv = records[0]["argv"]
    assert _same(argv[argv.index("--db") + 1], clone / "data" / "counterread.db")
    assert (clone / "data").is_dir()


@windows
@pytest.mark.parametrize("where", ["argument", "environment"])
def test_a_home_that_is_not_a_folder_exits_2(tmp_path: Path, where: str) -> None:
    clone = _clone(tmp_path)
    missing = str(tmp_path / "no such home")
    if where == "argument":
        code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", missing], _env(tmp_path))
    else:
        env = _env(tmp_path, COUNTERREAD_HOME=missing)
        code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", ""], env)
    assert code == 2
    assert records == []
    assert not (clone / "data").exists()


@windows
def test_a_missing_python_exits_2(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = _env(tmp_path, COUNTERREAD_PYTHON=str(tmp_path / "no python" / "python.exe"))
    code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", str(home)], env)
    assert code == 2
    assert records == []


@windows
def test_loop_wrapper_loads_only_the_sec_contact_from_secrets(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = _env(tmp_path)
    secrets = Path(env["APPDATA"]) / "earnings-summary" / "secrets"
    secrets.mkdir(parents=True)
    (secrets / ".env").write_text(
        "# synthetic secrets\n"
        "OPENAI_API_KEY=sk-synthetic\n"
        "EDGAR_USER_AGENT=CI Test ci@example.com\n"
        "GEMINI_API_KEY=g-synthetic\n"
        "CLAUDE_API_KEY=c-synthetic\n",
        encoding="utf-8",
    )
    code, records = _wrapper(clone, "run_kernel_loop.bat", ["-", str(home)], env)
    assert code == 0
    (record,) = records
    assert record["env"]["EDGAR_USER_AGENT"] == "CI Test ci@example.com"
    assert not {key.upper() for key in record["keys"]} & set(SECRET_KEYS)


@windows
@pytest.mark.parametrize(
    ("exits", "expected"),
    [
        ({}, 0),
        ({"doctor": "5"}, 5),
        ({"drill": "4", "doctor": "5"}, 4),
        ({"offsite": "3", "drill": "4", "doctor": "5"}, 3),
        ({"backup": "1", "offsite": "3", "doctor": "5"}, 1),
    ],
)
def test_backup_wrapper_runs_every_step_and_returns_the_first_failure(
    tmp_path: Path, exits: dict[str, str], expected: int
) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    env = _env(tmp_path, **{f"STUB_EXIT_{verb}": code for verb, code in exits.items()})
    code, records = _wrapper(clone, "run_kernel_backup.bat", ["-", str(home)], env)
    assert code == expected
    assert [record["argv"][0] for record in records] == ["backup", "offsite", "drill", "doctor"]
    backup = records[0]["argv"]
    assert _same(backup[backup.index("--db") + 1], home / "counterread.db")
    assert _same(backup[backup.index("--to") + 1], home / "backups" / "daily")


@windows
def test_eval_wrapper_defaults_cases_and_candidate(tmp_path: Path) -> None:
    clone = _clone(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    code, records = _wrapper(clone, "run_kernel_eval.bat", ["-", "", "", str(home)], _env(tmp_path))
    assert code == 0
    assert [record["argv"][:2] for record in records] == [
        ["eval", "capture"],
        ["eval", "run"],
        ["eval", "status"],
        ["eval", "style"],
    ]
    capture = records[0]["argv"]
    assert capture[capture.index("--per-purpose") + 1] == "4"
    run = records[1]["argv"]
    assert run[run.index("--candidate") + 1] == "claude-opus-5-6"
    assert "--spend-cap" not in run
    cases = Path(run[run.index("--cases") + 1])
    assert _same(str(cases.parent), home / "eval_cases")


# Windows: Task Scheduler registration in a throwaway folder.


def _elevated() -> bool:
    return subprocess.run(["net", "session"], capture_output=True, check=False).returncode == 0


@windows
@pytest.mark.parametrize("path", TASKS, ids=lambda path: path.name)
def test_task_xml_registers_with_task_scheduler(path: Path) -> None:
    if not _elevated():
        pytest.skip("task registration needs an elevated session")
    name = "\\ci-test\\" + path.name.removesuffix(".task.xml")
    try:
        done = subprocess.run(
            ["schtasks", "/Create", "/XML", str(path), "/TN", name, "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        if "access is denied" in (done.stdout + done.stderr).lower():
            pytest.skip("task registration denied in this session")
        assert done.returncode == 0, done.stdout + done.stderr
        query = subprocess.run(
            ["schtasks", "/Query", "/TN", name], capture_output=True, check=False
        )
        assert query.returncode == 0
    finally:
        subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True, check=False)


# Windows: the read-only host payload through a local `python -I -`.


def _local(_config: dict[str, Any], script: str) -> str:
    done = subprocess.run(
        [sys.executable, "-I", "-"], input=script.encode(), capture_output=True, check=True
    )
    return done.stdout.decode()


@windows
def test_host_payload_on_windows_paths_with_spaces_and_hash(tmp_path: Path) -> None:
    folder = tmp_path / "a b#c (1)"
    folder.mkdir()
    db = folder / "kernel #1.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE fact (ticker TEXT)")
    conn.execute("INSERT INTO fact VALUES ('NU')")
    conn.commit()
    conn.close()
    (folder / "run.log").write_text("start\nTraceback: boom\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    config: dict[str, Any] = {}

    status = host.call(
        config,
        {
            "action": "status",
            "checkouts": {"fixture": str(folder)},
            "health": {},
            "services": [],
            "latch_path": "",
        },
        _local,
    )
    assert status["revisions"] == {"fixture": "not a git checkout"}  # no commit yet
    assert status["maintenance_latch"] is None
    procs = host.call(config, {"action": "procs", "ports": []}, _local)
    assert isinstance(procs["python"], list)
    listing = host.call(config, {"action": "ls", "path": str(folder), "limit": 10}, _local)
    assert {row["name"] for row in listing["entries"]} >= {"kernel #1.db", "run.log", ".git/"}
    read = host.call(
        config,
        {"action": "read", "path": str(folder / "run.log"), "grep": "trace", "tail": 5},
        _local,
    )
    assert read["lines"] == [[2, "Traceback: boom"]]
    rows = host.call(
        config,
        {"action": "sql", "db_path": str(db), "query": "SELECT * FROM fact", "limit": 5},
        _local,
    )
    assert rows["rows"] == [["NU"]]
    with pytest.raises(host.HostToolError, match=r"readonly|read-only|attempt to write"):
        host.call(
            config,
            {"action": "sql", "db_path": str(db), "query": "DELETE FROM fact", "limit": 5},
            _local,
        )


# Windows: the reader starts, answers /healthz and stops.


def _free_port() -> int:
    """`kernel serve` prints its configured port, so choose a free one rather than 0."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@windows
def test_kernel_serve_answers_healthz_and_stops(tmp_path: Path) -> None:
    from kernel.store import KernelStore

    db = tmp_path / "serve dir" / "counterread.db"
    db.parent.mkdir()
    KernelStore.create(db).close()
    root = tmp_path / "holdings"
    root.mkdir()
    port = _free_port()
    env = {**os.environ, "PYTHONPATH": str(KERNEL.parent)}
    command = [sys.executable, "-m", "kernel", "serve", "--db", str(db), "--since", "2026-09-30"]
    command += ["--root", str(root), "--port", str(port)]
    proc = subprocess.Popen(
        command, env=env, cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    status = None
    body: dict[str, Any] = {}
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                    status = r.status
                    body = json.loads(r.read())
                break
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        died = proc.poll() is not None and proc.stderr is not None
        assert status == 200, proc.stderr.read().decode() if died and proc.stderr else ""
        assert body["db"] == "ok"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=20)
        if proc.stderr:
            proc.stderr.close()
    assert proc.poll() is not None
