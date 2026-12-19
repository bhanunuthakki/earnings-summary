"""Cross-platform local quality gate for Mac, Linux and Windows checkouts.

Subcommands:
  fast      format, lint, public tree, directives, folder contract, instruction tests
  pre-push  directives, folder contract, outgoing public history, and Ruff, Pyright
            and pytest on the changed Python files (FULL_PUSH=1 runs the full suite)
  full      fast, then strict Pyright and the full kernel test suite

Every tool runs under the interpreter that runs this script. The command runner and
the Git reader are injectable, so the tests drive every branch without real tools.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

Runner = Callable[[Sequence[str]], int]
GitReader = Callable[[Sequence[str]], str | None]

ROOT = Path(__file__).resolve().parents[1]
ZERO_OID = "0" * 40
TEST_FILE_PATTERNS = ("src/kernel/tests/test_*.py", "instruction_tests/test_*.py")
PARALLEL_TEST_FILE_THRESHOLD = 3
LEAK_SCAN_CACHE = ".tmp/leak-scan-cache.json"


class GateError(Exception):
    """A gate step failed; ``code`` is the exit status to return."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _default_runner(root: Path) -> Runner:
    def run(command: Sequence[str]) -> int:
        return subprocess.run(list(command), cwd=root, check=False).returncode

    return run


def _default_git(root: Path) -> GitReader:
    def git(args: Sequence[str]) -> str | None:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=False
        )
        return result.stdout if result.returncode == 0 else None

    return git


@dataclass
class Gate:
    python: str
    run: Runner
    git: GitReader
    is_windows: bool = False
    env: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())
    label: str = "GATE"

    def step(self, *command: str) -> None:
        print(f">> {' '.join(command)}", file=sys.stderr, flush=True)
        code = self.run(command)
        if code != 0:
            raise GateError(f"{self.label} FAILED at: {' '.join(command)}", code)

    def tool(self, *args: str) -> None:
        self.step(self.python, *args)


def pytest_worker_args(workers: str | None, *, is_windows: bool) -> list[str]:
    """xdist arguments: ``auto`` on POSIX, serial on Windows, explicit ``workers`` wins."""
    chosen = workers if workers is not None else ("0" if is_windows else "auto")
    if chosen == "0":
        return []
    return ["-n", chosen, "--dist=loadfile"]


def validate_layout(gate: Gate) -> None:
    gate.tool("execution/validate_directive_manifest.py")
    gate.tool("execution/validate_folder_contract.py")


def run_fast(gate: Gate) -> None:
    gate.tool("-m", "ruff", "format", "--check", ".")
    gate.tool("-m", "ruff", "check", ".")
    gate.tool("execution/verify_public_tree.py")
    validate_layout(gate)
    gate.tool("-m", "pytest", "-q", "instruction_tests")


def run_full(gate: Gate, workers: str | None) -> None:
    run_fast(gate)
    gate.tool("-m", "pyright", "--pythonpath", gate.python)
    # instruction_tests already ran in fast; the kernel suite completes the coverage.
    worker_args = pytest_worker_args(workers, is_windows=gate.is_windows)
    gate.tool("-m", "pytest", "-q", *worker_args, "src/kernel/tests")


def check_pushed_refs(lines: Iterable[str], head: str) -> None:
    """Fail unless every non-deleted outgoing ref is the checked-out commit."""
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or parts[1] == ZERO_OID:
            continue
        if parts[1] != head:
            raise GateError(
                "PRE-PUSH FAILED: checkout the commit being pushed so it can be checked."
            )


def comparison_base(gate: Gate) -> str:
    for args in (["merge-base", "HEAD", "origin/main"], ["rev-parse", "HEAD~1"]):
        output = gate.git(args)
        if output and output.strip():
            return output.strip()
    raise GateError("PRE-PUSH FAILED: no comparison revision.")


def changed_python_files(gate: Gate, base: str) -> list[str]:
    output = gate.git(["diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD", "--", "*.py"])
    if output is None:
        raise GateError(f"PRE-PUSH FAILED: cannot diff {base}...HEAD.")
    return [line for line in output.splitlines() if line.strip()]


def changed_test_files(paths: Iterable[str]) -> list[str]:
    return [
        path
        for path in paths
        if any(fnmatch.fnmatchcase(path, pattern) for pattern in TEST_FILE_PATTERNS)
    ]


def run_pre_push(
    gate: Gate,
    *,
    stdin_refs: Iterable[str] | None,
    leak_scan: bool,
    workers: str | None,
) -> None:
    if stdin_refs is not None:
        head = gate.git(["rev-parse", "HEAD"])
        if not head:
            raise GateError("PRE-PUSH FAILED: cannot resolve HEAD.")
        check_pushed_refs(stdin_refs, head.strip())
    validate_layout(gate)
    base = comparison_base(gate)
    gate.tool("execution/verify_public_tree.py", "--pre-push", base)

    changed = changed_python_files(gate, base)
    if changed:
        gate.tool("-m", "ruff", "format", "--check", *changed)
        gate.tool("-m", "ruff", "check", *changed)
        gate.tool("-m", "pyright", "--pythonpath", gate.python, *changed)

    if gate.env.get("FULL_PUSH", "0") == "1":
        worker_args = pytest_worker_args(workers, is_windows=gate.is_windows)
        gate.tool("-m", "pytest", "-q", *worker_args)
    else:
        tests = changed_test_files(changed)
        if tests:
            if workers is not None:
                worker_args = pytest_worker_args(workers, is_windows=gate.is_windows)
            elif len(tests) > PARALLEL_TEST_FILE_THRESHOLD and not gate.is_windows:
                worker_args = pytest_worker_args("auto", is_windows=False)
            else:
                worker_args = []
            gate.tool("-m", "pytest", "-q", *worker_args, *tests)

    if leak_scan:
        (ROOT / LEAK_SCAN_CACHE).parent.mkdir(parents=True, exist_ok=True)
        gate.tool(
            ".github/scripts/leak_scan.py",
            "--cache",
            LEAK_SCAN_CACHE,
            "--jobs",
            "4",
            "--write-cache",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fast", help="format, lint, public tree and instruction checks")
    pre_push = sub.add_parser("pre-push", help="checks for the commits being pushed")
    pre_push.add_argument(
        "--stdin-refs",
        action="store_true",
        help="read git pre-push ref lines from stdin and require HEAD to be pushed",
    )
    pre_push.add_argument(
        "--leak-scan", action="store_true", help=f"also run the leak scan ({LEAK_SCAN_CACHE})"
    )
    pre_push.add_argument("--workers", help="pytest-xdist workers (0 = serial)")
    full = sub.add_parser("full", help="fast, strict Pyright and the full test suite")
    full.add_argument("--workers", help="pytest-xdist workers (0 = serial)")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    git: GitReader | None = None,
    stdin: Iterable[str] | None = None,
    is_windows: bool | None = None,
    env: Mapping[str, str] | None = None,
    python: str | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    gate = Gate(
        python=python or sys.executable,
        run=runner or _default_runner(ROOT),
        git=git or _default_git(ROOT),
        is_windows=os.name == "nt" if is_windows is None else is_windows,
        env=os.environ if env is None else env,
        label="PRE-PUSH" if args.command == "pre-push" else "GATE",
    )
    try:
        if args.command == "fast":
            run_fast(gate)
        elif args.command == "full":
            run_full(gate, args.workers)
        else:
            refs = (stdin if stdin is not None else sys.stdin) if args.stdin_refs else None
            run_pre_push(gate, stdin_refs=refs, leak_scan=args.leak_scan, workers=args.workers)
    except GateError as error:
        print(error, file=sys.stderr)
        return error.code
    print(f"{args.command} gate passed.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    raise SystemExit(main())
