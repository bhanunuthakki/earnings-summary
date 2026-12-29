"""Standalone structural checks for the project instruction authority graph.

These tests deliberately use only the standard library and repository text. They
must remain runnable without kernel test fixtures or opening the app DB.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from execution import validate_directive_manifest

ROOT = Path(__file__).resolve().parents[1]

Entries = dict[str, dict[str, object]]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _synthetic_manifest() -> dict[str, object]:
    return {
        "schema_version": 2,
        "directives": {
            "README.md": {
                "class": "canonical",
                "summary": "Manifest index.",
                "authority_domains": ["directive_authority"],
            },
            "owner.md": {
                "class": "canonical",
                "summary": "Canonical owner.",
                "authority_domains": ["sample_domain"],
            },
            "procedure.md": {
                "class": "runbook",
                "summary": "Procedure governed by owner.",
                "governed_by": ["owner.md"],
            },
        },
    }


def _duplicate_canonical_owner(entries: Entries) -> None:
    entries["owner.md"]["authority_domains"] = ["directive_authority"]


def _runbook_governed_by_draft(entries: Entries) -> None:
    entries["synthetic_draft.md"] = {"class": "draft", "summary": "Non-canonical test fixture."}
    entries["procedure.md"]["governed_by"] = ["synthetic_draft.md"]


@pytest.mark.parametrize(
    ("mutate", "expected_error"),
    [
        (_duplicate_canonical_owner, "multiple canonical owners"),
        (_runbook_governed_by_draft, "governed_by target must be a canonical directive"),
    ],
    ids=["duplicate-canonical-owner", "runbook-governed-by-draft"],
)
def test_manifest_validator_rejects_invalid_authority_graphs(
    mutate: Callable[[Entries], None], expected_error: str, tmp_path: Path
) -> None:
    directives = tmp_path / "directives"
    directives.mkdir()
    for name in ("README.md", "owner.md", "procedure.md", "synthetic_draft.md"):
        (directives / name).write_text("directive_manifest.json\n", encoding="utf-8")
    manifest_file = directives / "directive_manifest.json"
    payload = copy.deepcopy(_synthetic_manifest())
    mutate(cast(Entries, payload["directives"]))

    with (
        patch.object(validate_directive_manifest, "DIRECTIVES", directives),
        patch.object(validate_directive_manifest, "MANIFEST", manifest_file),
        patch.object(validate_directive_manifest, "_load_manifest", return_value=payload),
    ):
        manifest_file.write_text("{}\n", encoding="utf-8")
        errors = validate_directive_manifest.validate()

    assert any(expected_error in error for error in errors), errors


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


def test_model_policy_is_registered_and_references_only_directives_that_exist() -> None:
    manifest = json.loads(_read("directives/directive_manifest.json"))
    assert Path(MODEL_POLICY).name in manifest["directives"]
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
        "Point each reference at a directive that exists (see directives/directive_manifest.json): "
        f"{sorted(dangling)}"
    )
