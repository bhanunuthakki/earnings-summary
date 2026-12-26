"""Standalone structural checks for the project instruction authority graph.

These tests deliberately use only the standard library and repository text. They
must remain runnable without kernel test fixtures or opening the app DB.
"""

from __future__ import annotations

import copy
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


FORBIDDEN_HISTORY = (
    re.compile(r"\bPR\s*#?\d+\b", re.IGNORECASE),
    re.compile(r"#[0-9]{3,}"),
    re.compile(r"[A-Z]:\\\\"),
    re.compile(r"\$\d+(?:\.\d+)?\s*/\s*M(?:Tok|tokens?)", re.IGNORECASE),
)


@pytest.mark.parametrize("relative", ["directives/llm_calls.md", "directives/model_eval_loop.md"])
def test_llm_owners_carry_no_change_history_or_price_snapshots(relative: str) -> None:
    path = ROOT / relative
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    assert not [pattern.pattern for pattern in FORBIDDEN_HISTORY if pattern.search(text)]


def test_model_qualification_owner_is_brand_independent() -> None:
    path = ROOT / "directives" / "model_eval_loop.md"
    if not path.exists():
        return
    assert not re.search(
        r"\b(?:Claude|Gemini|OpenRouter|Codex|Luna|Terra|Sol|Fable)\b",
        path.read_text(encoding="utf-8"),
    )
