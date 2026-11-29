"""Read-only skill reference checks, isolated from application state and providers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_investing_skill as checker
from scripts.check_investing_skill import SKILL, main


@pytest.fixture(autouse=True)
def _no_skill_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """These fixtures hold one bare skill. tests/test_skill_map.py covers the graph."""
    monkeypatch.setattr(checker, "SKILLS_DIR", "no-skills-dir")


def _fixture(root: Path) -> Path:
    source = root / "src/route.py"
    source.parent.mkdir(parents=True)
    source.write_text("ROUTE = 'portfolio'\n", encoding="utf-8")
    skill = root / SKILL
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_text("Read [routes](references/routes.md).\n", encoding="utf-8")
    routes = skill / "references/routes.md"
    routes.write_text("Use `src/route.py`.\n", encoding="utf-8")
    return routes


def test_clean_check_does_not_depend_on_source_content(tmp_path: Path) -> None:
    _fixture(tmp_path)
    args = ["--repo-root", str(tmp_path)]
    assert main(args) == 0
    (tmp_path / "src/route.py").write_text("ROUTE = 'all_accounts'\n", encoding="utf-8")
    assert main(args) == 0


def test_removed_source_is_invalid(tmp_path: Path) -> None:
    _fixture(tmp_path)
    (tmp_path / "src/route.py").unlink()
    assert main(["--repo-root", str(tmp_path)]) == 2


def test_path_escape_is_invalid(tmp_path: Path) -> None:
    routes = _fixture(tmp_path)
    routes.write_text("Use `src/../../outside.py`.\n", encoding="utf-8")
    assert main(["--repo-root", str(tmp_path)]) == 2


@pytest.mark.parametrize(
    "opening,closing", [("```mermaid", "```"), ("````text", "`````"), ("~~~text", "~~~~")]
)
def test_source_reference_after_fenced_block_is_checked(
    tmp_path: Path, opening: str, closing: str
) -> None:
    routes = _fixture(tmp_path)
    routes.write_text(
        f"{opening}\nExample\n{closing}\nUse `src/missing.py --db explicit`.\n", encoding="utf-8"
    )
    assert main(["--repo-root", str(tmp_path)]) == 2


def test_fenced_examples_do_not_create_source_or_link_references(tmp_path: Path) -> None:
    routes = _fixture(tmp_path)
    routes.write_text(
        "```text\n`src/example.py`\n[Example](missing.md)\n```\nUse `src/route.py`.\n",
        encoding="utf-8",
    )
    assert main(["--repo-root", str(tmp_path)]) == 0


@pytest.mark.parametrize("exists", [True, False])
def test_reference_after_multi_backtick_code_is_checked(tmp_path: Path, exists: bool) -> None:
    routes = _fixture(tmp_path)
    if exists:
        (tmp_path / "src/extra.py").write_text("new_source = True\n")
    routes.write_text("A ``literal ` example`` then `src/extra.py --db explicit`.\n")
    assert main(["--repo-root", str(tmp_path)]) == (0 if exists else 2)


def test_whitespace_code_span_does_not_crash(tmp_path: Path) -> None:
    routes = _fixture(tmp_path)
    routes.write_text("Whitespace ` ` then `src/route.py`.\n")
    assert main(["--repo-root", str(tmp_path)]) == 0


def test_broken_and_escaping_skill_links_are_invalid(tmp_path: Path) -> None:
    _fixture(tmp_path)
    skill = tmp_path / SKILL / "SKILL.md"
    skill.write_text("Read [missing](references/missing.md).\n", encoding="utf-8")
    assert main(["--repo-root", str(tmp_path)]) == 2
    skill.write_text("Read [outside](../../../../../../outside.md).\n", encoding="utf-8")
    assert main(["--repo-root", str(tmp_path)]) == 2


def test_json_report_has_status_and_no_source_contents(tmp_path: Path) -> None:
    # Subprocess output proves the public CLI contract without loading app fixtures.
    _fixture(tmp_path)
    script = Path(__file__).resolve().parents[1] / "scripts/check_investing_skill.py"
    result = subprocess.run(
        [sys.executable, str(script), "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(result.stdout)
    assert payload["operation"] == "check"
    assert not [error for error in payload["errors"] if "reference" in error or "link" in error]
    assert "ROUTE" not in result.stdout
