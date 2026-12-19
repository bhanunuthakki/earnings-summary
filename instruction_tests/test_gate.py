"""execution/gate.py runs the right steps per subcommand, and the public-ref audit
fails fast instead of lazily fetching blobs in a partial clone."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

import execution.verify_public_tree as public_guard
from execution import gate

PY = "py"
HEAD = "h" * 40
BASE = "b" * 40


class FakeRunner:
    def __init__(self, fail_on: str | None = None, code: int = 1) -> None:
        self.commands: list[list[str]] = []
        self.fail_on = fail_on
        self.code = code

    def __call__(self, command: Sequence[str]) -> int:
        self.commands.append(list(command))
        joined = " ".join(command)
        return self.code if self.fail_on is not None and self.fail_on in joined else 0


def fake_git(
    changed: Sequence[str] = (), *, merge_base: str | None = BASE, diff_ok: bool = True
) -> gate.GitReader:
    def git(args: Sequence[str]) -> str | None:
        if list(args) == ["rev-parse", "HEAD"]:
            return HEAD + "\n"
        if args[0] == "merge-base":
            return None if merge_base is None else merge_base + "\n"
        if list(args) == ["rev-parse", "HEAD~1"]:
            return "p" * 40 + "\n"
        if args[0] == "diff":
            return "".join(f"{path}\n" for path in changed) if diff_ok else None
        raise AssertionError(f"unexpected git call {args}")

    return git


def run_main(
    argv: list[str],
    runner: FakeRunner,
    *,
    changed: Sequence[str] = (),
    is_windows: bool = False,
    env: dict[str, str] | None = None,
    stdin: list[str] | None = None,
    merge_base: str | None = BASE,
    diff_ok: bool = True,
) -> int:
    return gate.main(
        argv,
        runner=runner,
        git=fake_git(changed, merge_base=merge_base, diff_ok=diff_ok),
        stdin=stdin,
        is_windows=is_windows,
        env=env or {},
        python=PY,
    )


FAST_STEPS = [
    [PY, "-m", "ruff", "format", "--check", "."],
    [PY, "-m", "ruff", "check", "."],
    [PY, "execution/verify_public_tree.py"],
    [PY, "execution/validate_directive_manifest.py"],
    [PY, "execution/validate_folder_contract.py"],
    [PY, "-m", "pytest", "-q", "instruction_tests"],
]


def test_fast_runs_the_inner_loop_checks_in_order() -> None:
    runner = FakeRunner()
    assert run_main(["fast"], runner) == 0
    assert runner.commands == FAST_STEPS


@pytest.mark.parametrize(
    ("is_windows", "workers", "expected"),
    [
        (False, None, ["-n", "auto", "--dist=loadfile"]),
        (True, None, []),
        (True, "4", ["-n", "4", "--dist=loadfile"]),
        (False, "0", []),
    ],
)
def test_full_adds_pyright_and_kernel_suite_with_platform_workers(
    is_windows: bool, workers: str | None, expected: list[str]
) -> None:
    runner = FakeRunner()
    argv = ["full"] + (["--workers", workers] if workers else [])
    assert run_main(argv, runner, is_windows=is_windows) == 0
    assert runner.commands == [
        *FAST_STEPS,
        [PY, "-m", "pyright", "--pythonpath", PY],
        [PY, "-m", "pytest", "-q", *expected, "src/kernel/tests"],
    ]


def test_failure_stops_the_gate_and_propagates_the_exit_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = FakeRunner(fail_on="ruff check", code=7)
    assert run_main(["fast"], runner) == 7
    assert runner.commands == FAST_STEPS[:2]
    assert "GATE FAILED at: py -m ruff check ." in capsys.readouterr().err


def test_pre_push_checks_changed_python_and_tests() -> None:
    runner = FakeRunner()
    changed = ["src/kernel/store.py", "src/kernel/tests/test_k7.py", "execution/gate.py"]
    assert run_main(["pre-push"], runner, changed=changed) == 0
    assert runner.commands == [
        [PY, "execution/validate_directive_manifest.py"],
        [PY, "execution/validate_folder_contract.py"],
        [PY, "execution/verify_public_tree.py", "--pre-push", BASE],
        [PY, "-m", "ruff", "format", "--check", *changed],
        [PY, "-m", "ruff", "check", *changed],
        [PY, "-m", "pyright", "--pythonpath", PY, *changed],
        [PY, "-m", "pytest", "-q", "src/kernel/tests/test_k7.py"],
    ]


def test_pre_push_without_python_changes_runs_only_layout_and_history() -> None:
    runner = FakeRunner()
    assert run_main(["pre-push"], runner, changed=[]) == 0
    assert [command[1] for command in runner.commands] == [
        "execution/validate_directive_manifest.py",
        "execution/validate_folder_contract.py",
        "execution/verify_public_tree.py",
    ]


TESTS = [f"instruction_tests/test_{name}.py" for name in "abcd"]


@pytest.mark.parametrize(
    ("tests", "is_windows", "expected"),
    [
        (TESTS[:3], False, []),
        (TESTS, False, ["-n", "auto", "--dist=loadfile"]),
        (TESTS, True, []),
    ],
)
def test_pre_push_parallelises_many_changed_tests_on_posix_only(
    tests: list[str], is_windows: bool, expected: list[str]
) -> None:
    runner = FakeRunner()
    assert run_main(["pre-push"], runner, changed=tests, is_windows=is_windows) == 0
    assert runner.commands[-1] == [PY, "-m", "pytest", "-q", *expected, *tests]


def test_pre_push_full_push_runs_the_whole_suite() -> None:
    runner = FakeRunner()
    env = {"FULL_PUSH": "1"}
    assert run_main(["pre-push"], runner, changed=["src/kernel/x.py"], env=env) == 0
    assert runner.commands[-1] == [PY, "-m", "pytest", "-q", "-n", "auto", "--dist=loadfile"]
    runner = FakeRunner()
    assert run_main(["pre-push"], runner, env=env, is_windows=True) == 0
    assert runner.commands[-1] == [PY, "-m", "pytest", "-q"]


def test_pre_push_explicit_workers_override_defaults() -> None:
    runner = FakeRunner()
    tests = TESTS[:1]
    assert run_main(["pre-push", "--workers", "2"], runner, changed=tests) == 0
    assert runner.commands[-1] == [PY, "-m", "pytest", "-q", "-n", "2", "--dist=loadfile", *tests]


def test_pre_push_leak_scan_uses_the_local_cache() -> None:
    runner = FakeRunner()
    assert run_main(["pre-push", "--leak-scan"], runner) == 0
    assert runner.commands[-1] == [
        PY,
        ".github/scripts/leak_scan.py",
        "--cache",
        ".tmp/leak-scan-cache.json",
        "--jobs",
        "4",
        "--write-cache",
    ]


def test_pre_push_falls_back_to_parent_commit_without_origin_main() -> None:
    runner = FakeRunner()
    assert run_main(["pre-push"], runner, merge_base=None) == 0
    assert runner.commands[2] == [PY, "execution/verify_public_tree.py", "--pre-push", "p" * 40]


def test_pre_push_fails_closed_when_the_diff_cannot_be_read() -> None:
    runner = FakeRunner()
    assert run_main(["pre-push"], runner, diff_ok=False) == 1
    assert runner.commands[-1][1] == "execution/verify_public_tree.py"


def test_pre_push_requires_the_checked_out_commit_for_stdin_refs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = FakeRunner()
    refs = [f"refs/heads/x {'c' * 40} refs/heads/x {'0' * 40}\n"]
    assert run_main(["pre-push", "--stdin-refs"], runner, stdin=refs) == 1
    assert runner.commands == []
    assert "checkout the commit being pushed" in capsys.readouterr().err


def test_pre_push_accepts_head_and_deleted_refs_from_stdin() -> None:
    runner = FakeRunner()
    refs = [
        f"refs/heads/main {HEAD} refs/heads/main {'0' * 40}\n",
        f"(delete) {'0' * 40} refs/heads/gone {'d' * 40}\n",
        "\n",
    ]
    assert run_main(["pre-push", "--stdin-refs"], runner, stdin=refs) == 0
    assert runner.commands[0] == [PY, "execution/validate_directive_manifest.py"]


def test_pre_push_failure_is_labelled_for_the_hook(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeRunner(fail_on="pyright")
    assert run_main(["pre-push"], runner, changed=["a.py"]) == 1
    assert "PRE-PUSH FAILED at: py -m pyright" in capsys.readouterr().err


def test_changed_test_files_keeps_only_test_modules() -> None:
    assert gate.changed_test_files(
        [
            "src/kernel/tests/test_a.py",
            "src/kernel/tests/conftest.py",
            "src/kernel/store.py",
            "instruction_tests/test_gate.py",
            "scripts/test_x.py",
        ]
    ) == ["src/kernel/tests/test_a.py", "instruction_tests/test_gate.py"]


# --- Partial-clone guard in execution/verify_public_tree.py ---


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_git_env()
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--quiet", "--initial-branch=main", str(root)], check=True, env=_git_env()
    )
    (root / "a.txt").write_text("public text\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=T", "commit", "-qm", "a")
    return root


def _make_partial(repo: Path, tmp_path: Path) -> None:
    _git(repo, "remote", "add", "origin", str(tmp_path / "no-such-remote"))
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "remote.origin.partialclonefilter", "blob:none")


def test_full_clone_is_not_partial(repo: Path) -> None:
    assert not public_guard._is_partial_clone(repo)  # pyright: ignore[reportPrivateUsage]


def test_partial_clone_reads_local_blobs(repo: Path, tmp_path: Path) -> None:
    _make_partial(repo, tmp_path)
    assert public_guard._is_partial_clone(repo)  # pyright: ignore[reportPrivateUsage]
    oid = _git(repo, "rev-parse", "HEAD:a.txt")
    blobs = public_guard._read_blobs(repo, {oid})  # pyright: ignore[reportPrivateUsage]
    assert blobs == {oid: b"public text\n"}


def test_partial_clone_missing_blob_fails_fast(repo: Path, tmp_path: Path) -> None:
    _make_partial(repo, tmp_path)
    present = _git(repo, "rev-parse", "HEAD:a.txt")
    missing = "1" * 40
    with pytest.raises(RuntimeError, match="partial clone detected"):
        public_guard._read_blobs(repo, {present, missing})  # pyright: ignore[reportPrivateUsage]
