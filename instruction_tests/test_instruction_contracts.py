"""Standalone structural checks for the project instruction authority graph.

These tests deliberately use only the standard library and repository text. They
must remain runnable without kernel test fixtures or opening the app DB.

`execution/validate_directive_manifest.py` and `execution/validate_folder_contract.py`
run directly in CI and the Makefile; these tests only prove the manifest validator
rejects known-bad graphs and guard a few invariants no script checks.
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


def _manifest() -> dict[str, object]:
    payload: object = json.loads(_read("directives/directive_manifest.json"))
    assert isinstance(payload, dict)
    return cast(dict[str, object], payload)


def _duplicate_canonical_owner(entries: Entries) -> None:
    entries["etf_data.md"]["authority_domains"] = ["directive_authority"]


def _runbook_governed_by_draft(entries: Entries) -> None:
    entries["synthetic_draft.md"] = {"class": "draft", "summary": "Non-canonical test fixture."}
    entries["gemini_backend.md"]["governed_by"] = ["synthetic_draft.md"]


@pytest.mark.parametrize(
    ("mutate", "expected_error"),
    [
        (_duplicate_canonical_owner, "multiple canonical owners"),
        (_runbook_governed_by_draft, "governed_by target must be a canonical directive"),
    ],
    ids=["duplicate-canonical-owner", "runbook-governed-by-draft"],
)
def test_manifest_validator_rejects_invalid_authority_graphs(
    mutate: Callable[[Entries], None], expected_error: str
) -> None:
    payload = copy.deepcopy(_manifest())
    mutate(cast(Entries, payload["directives"]))

    with patch.object(validate_directive_manifest, "_load_manifest", return_value=payload):
        errors = validate_directive_manifest.validate()

    assert any(expected_error in error for error in errors), errors


def test_instruction_tooling_fails_closed_without_a_project_python() -> None:
    assert "PY ?= python3" not in _read("Makefile")
    assert "command -v python3" not in _read(".githooks/pre-push")


def test_project_rulebook_keeps_the_boundaries_no_check_can_enforce() -> None:
    agents = " ".join(_read("AGENTS.md").split())
    for sentence in (
        "Only `canonical` entries own active policy",
        "production database authority is configured outside this repository",
        "A checkout-local database is never a live, fallback, replica, or roster authority",
        "Missing evidence does not block work",
        "Never show absent evidence as zero or as a negative finding",
        "Explicit Judge selection and independence remain separate",
    ):
        assert sentence in agents, sentence


FORBIDDEN_HISTORY = (
    re.compile(r"\bPR\s*#?\d+\b", re.IGNORECASE),
    re.compile(r"#[0-9]{3,}"),
    re.compile(r"[A-Z]:\\\\"),
    re.compile(r"\$\d+(?:\.\d+)?\s*/\s*M(?:Tok|tokens?)", re.IGNORECASE),
)


@pytest.mark.parametrize("relative", ["directives/llm_calls.md", "directives/model_eval_loop.md"])
def test_llm_owners_carry_no_change_history_or_price_snapshots(relative: str) -> None:
    text = _read(relative)
    assert not [pattern.pattern for pattern in FORBIDDEN_HISTORY if pattern.search(text)]


def test_model_qualification_owner_is_brand_independent() -> None:
    # Provider/model brands are execution facts in the call contract, not a way
    # to qualify candidates in the qualification owner.
    assert not re.search(
        r"\b(?:Claude|Gemini|OpenRouter|Codex|Luna|Terra|Sol|Fable)\b",
        _read("directives/model_eval_loop.md"),
    )
