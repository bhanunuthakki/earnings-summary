"""Standalone structural checks for the project instructions.

These tests deliberately use only the standard library and repository text. They
must remain runnable without kernel test fixtures or opening the app DB.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_instruction_tooling_fails_closed_without_a_project_python() -> None:
    assert "PY ?= python3" not in _read("Makefile")
    assert "command -v python3" not in _read(".githooks/pre-push")


def test_agent_stubs_point_to_agents_md() -> None:
    assert (ROOT / "AGENTS.md").read_text(encoding="utf-8").strip()
    assert "@./AGENTS.md" in _read("CLAUDE.md")
    assert "@./AGENTS.md" in _read("GEMINI.md")


DIRECTIVE_REFERENCE = re.compile(r"directives/[\w/-]+\.md")


def test_kernel_files_reference_only_directives_that_exist() -> None:
    dangling = {
        f"{path.relative_to(ROOT).as_posix()}: {reference}"
        for path in (ROOT / "src" / "kernel").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
        for reference in DIRECTIVE_REFERENCE.findall(
            path.read_text(encoding="utf-8", errors="ignore")
        )
        if not (ROOT / reference).is_file()
    }
    assert dangling == set(), (
        f"Point each reference at a file that exists in directives/: {sorted(dangling)}"
    )


def test_the_checkout_holds_no_database() -> None:
    assert not (ROOT / "data" / "portfolio.db").exists(), (
        "A checkout holds no database; pass an explicit --db (a scratch copy under .tmp/, or "
        "`kernel restore --db .tmp/<name>.db`)"
    )
