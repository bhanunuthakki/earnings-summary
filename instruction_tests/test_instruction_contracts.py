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


AGENT_SKILLS_DIR = ROOT / ".agents" / "skills"
AGENT_SKILL_MAX_BYTES = 6_000
REPO_PATH_REF = re.compile(r"`((?:src|directives|execution|instruction_tests)/[A-Za-z0-9_./-]+)`")


def test_agent_skills_are_bounded_disjoint_and_live() -> None:
    skill_dirs = sorted(p for p in AGENT_SKILLS_DIR.iterdir() if p.is_dir())
    assert skill_dirs, "Expected repo-development skills under .agents/skills/"
    runtime_names = {p.name for p in (ROOT / "src" / "kernel" / "skills").iterdir() if p.is_dir()}
    overlap = {p.name for p in skill_dirs} & runtime_names
    assert overlap == set(), f"Repo skills must not collide with src/kernel/skills/: {overlap}"

    missing_refs: list[str] = []
    for skill_dir in skill_dirs:
        skill_file = skill_dir / "SKILL.md"
        assert skill_file.is_file(), f"Missing {skill_file.relative_to(ROOT)}"
        size = skill_file.stat().st_size
        assert size <= AGENT_SKILL_MAX_BYTES, (
            f"{skill_file.relative_to(ROOT)} is {size} B (cap {AGENT_SKILL_MAX_BYTES} B)"
        )
        text = skill_file.read_text(encoding="utf-8")
        assert text.startswith("---\n") and "\nname: " in text and "\ndescription: " in text, (
            f"{skill_file.relative_to(ROOT)} must include YAML frontmatter with name and description"
        )
        for ref in REPO_PATH_REF.findall(text):
            if not (ROOT / ref).exists():
                missing_refs.append(f"{skill_file.relative_to(ROOT)} -> {ref}")
    assert missing_refs == [], f"Stale repo paths in .agents/skills/: {missing_refs}"
