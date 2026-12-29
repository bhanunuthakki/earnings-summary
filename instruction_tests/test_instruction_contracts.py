"""Standalone structural checks for the project instructions.

These tests deliberately use only the standard library and repository text. They
must remain runnable without kernel test fixtures or opening the app DB.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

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


MODEL_POLICY = "directives/model_policy.md"
FORBIDDEN_HISTORY = (
    re.compile(r"\bPR\s*#?\d+\b", re.IGNORECASE),
    re.compile(r"#[0-9]{3,}"),
    re.compile(r"\b[A-Z]:\\"),
    re.compile(r"\$[\d.,]+\s*/\s*M(?:Tok|tokens?)", re.IGNORECASE),
)
DIRECTIVE_REFERENCE = re.compile(r"directives/[\w/-]+\.md")


@pytest.mark.parametrize("sample", ["PR 1234", "#1234", "C:\\", "$3.00/MTok"])
def test_every_history_pattern_can_fire(sample: str) -> None:
    assert any(pattern.search(sample) for pattern in FORBIDDEN_HISTORY)


def test_model_policy_references_only_directives_that_exist() -> None:
    references = DIRECTIVE_REFERENCE.findall(_read(MODEL_POLICY))
    assert [reference for reference in references if not (ROOT / reference).is_file()] == []


def test_model_policy_carries_no_change_history_or_price_snapshots() -> None:
    text = _read(MODEL_POLICY)
    assert [pattern.pattern for pattern in FORBIDDEN_HISTORY if pattern.search(text)] == []
    assert len(text.splitlines()) < 80, f"{MODEL_POLICY} must stay under 80 lines"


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
