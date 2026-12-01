"""Standalone semantic checks for the project instruction authority graph.

These tests deliberately use only the standard library and repository text. They
must remain runnable without kernel test fixtures or opening the app DB.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import cast
from unittest.mock import patch

from execution import validate_directive_manifest

ROOT = Path(__file__).resolve().parents[1]
DIRECTIVES = ROOT / "directives"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _manifest() -> dict[str, object]:
    payload: object = json.loads(_read("directives/directive_manifest.json"))
    assert isinstance(payload, dict)
    payload_dict = cast(dict[object, object], payload)
    assert all(isinstance(key, str) for key in payload_dict)
    return cast(dict[str, object], payload_dict)


def _entries() -> dict[str, dict[str, object]]:
    entries_value = _manifest()["directives"]
    assert isinstance(entries_value, dict)
    entries_dict = cast(dict[object, object], entries_value)
    assert all(isinstance(path, str) for path in entries_dict)
    entries = cast(dict[str, object], entries_dict)
    typed: dict[str, dict[str, object]] = {}
    for path, entry_value in entries.items():
        assert isinstance(entry_value, dict)
        entry_dict = cast(dict[object, object], entry_value)
        assert all(isinstance(key, str) for key in entry_dict)
        typed[path] = cast(dict[str, object], entry_dict)
    return typed


def test_directive_manifest_is_complete_and_uses_the_closed_class_vocabulary() -> None:
    entries = _entries()

    tracked = {path.relative_to(DIRECTIVES).as_posix() for path in DIRECTIVES.rglob("*.md")}
    assert set(entries) == tracked
    assert {entry["class"] for entry in entries.values() if isinstance(entry, dict)} <= {
        "canonical",
        "runbook",
        "draft",
        "history",
    }
    assert all(
        isinstance(entry, dict)
        and entry.get("class") in {"canonical", "runbook", "draft", "history"}
        for entry in entries.values()
    )


def test_manifest_is_the_complete_non_overlapping_authority_graph() -> None:
    manifest = _manifest()
    entries = _entries()

    assert manifest["schema_version"] == 2
    owners_by_domain: dict[str, str] = {}
    for path, entry in entries.items():
        classification = entry["class"]
        if classification == "canonical":
            domains_raw = entry.get("authority_domains")
            assert isinstance(domains_raw, list) and domains_raw, path
            domains = cast(list[object], domains_raw)
            assert "governed_by" not in entry, path
            for domain in domains:
                assert isinstance(domain, str) and re.fullmatch(
                    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", domain
                ), (path, domain)
                assert domain not in owners_by_domain, (
                    domain,
                    owners_by_domain.get(domain),
                    path,
                )
                owners_by_domain[domain] = path
        elif classification == "runbook":
            governed_by_raw = entry.get("governed_by")
            assert isinstance(governed_by_raw, list) and governed_by_raw, path
            governed_by = cast(list[object], governed_by_raw)
            assert "authority_domains" not in entry, path
            for owner in governed_by:
                assert isinstance(owner, str), (path, owner)
                assert entries[owner]["class"] == "canonical", (path, owner)
        else:
            assert set(entry) == {"class", "summary"}, path


def test_readme_routes_through_manifest_instead_of_a_partial_authority_table() -> None:
    readme = _read("directives/README.md")

    assert "authority_domains" in readme
    assert "governed_by" in readme
    assert "## Current authority map" not in readme


def test_manifest_validator_rejects_duplicate_canonical_ownership() -> None:
    payload = copy.deepcopy(_manifest())
    entries = cast(dict[str, dict[str, object]], payload["directives"])
    entries["etf_data.md"]["authority_domains"] = ["directive_authority"]

    with patch.object(validate_directive_manifest, "_load_manifest", return_value=payload):
        errors = validate_directive_manifest.validate()

    assert any("multiple canonical owners" in error for error in errors)


def test_manifest_validator_rejects_runbook_links_to_noncanonical_files() -> None:
    payload = copy.deepcopy(_manifest())
    entries = cast(dict[str, dict[str, object]], payload["directives"])
    entries["synthetic_draft.md"] = {"class": "draft", "summary": "Non-canonical test fixture."}
    entries["gemini_backend.md"]["governed_by"] = ["synthetic_draft.md"]

    with patch.object(validate_directive_manifest, "_load_manifest", return_value=payload):
        errors = validate_directive_manifest.validate()

    assert any("governed_by target must be a canonical directive" in error for error in errors)


def test_semantic_manifest_edges_match_current_directive_status_and_state_owner() -> None:
    entries = _entries()

    assert entries["dcf_gsheets_setup.md"]["governed_by"] == ["holdings_json_schema.md"]
    assert entries["agent_host_operations.md"]["governed_by"] == ["folder_structure.md"]
    assert entries["llm_quota_scheduling.md"]["governed_by"] == ["llm_calls.md"]


def test_manifest_validator_accepts_the_checked_in_authority_graph() -> None:
    result = subprocess.run(
        [sys.executable, "execution/validate_directive_manifest.py"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_folder_contract_validator_accepts_the_actual_repository_topology() -> None:
    result = subprocess.run(
        [sys.executable, "execution/validate_folder_contract.py"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    contract = _read("directives/folder_structure.md")
    validator = _read("execution/validate_folder_contract.py")
    assert '"tooling_directories"' in contract
    assert "tooling_directories" in validator
    assert "TOOLING_ROOTS" not in validator


def test_instruction_tooling_resolves_only_an_explicit_or_project_python() -> None:
    makefile = _read("Makefile")
    hook = _read(".githooks/pre-push")

    assert "PY ?= python3" not in makefile
    assert "No project Python found; set PYTHON_BIN or create .venv" in makefile
    assert "command -v python3" not in hook
    assert "no project Python interpreter; set PYTHON_BIN or create .venv" in hook


def test_frontend_continuity_has_one_project_owner_and_browser_proof() -> None:
    agents = _read("AGENTS.md")
    design = _read("directives/design_language.md")
    skill = _read("src/kernel/skills/counterread-design/SKILL.md")

    assert "src/kernel/skills/counterread-design/SKILL.md" in agents
    assert "src/kernel/reader_style.py" in agents
    assert "browser" in agents.lower()
    assert "src/kernel/skills/counterread-design/SKILL.md" in design
    assert "src/kernel/reader_style.py" in skill
    assert "browser" in skill.lower()


def test_draft_and_history_are_non_governing_but_lineage_is_retained() -> None:
    entries = _entries()
    readme = _read("directives/README.md")
    current_comments = _read("directives/report_comments_and_chat.md")
    assert "src/kernel/reader.py" in current_comments

    assert entries["report_comments_and_chat.md"]["class"] == "canonical"
    assert "non-governing until explicitly promoted" in readme
    assert "cannot override current authority" in readme
    assert current_comments.strip()


def test_project_rulebook_uses_manifest_classes_as_the_directive_authority() -> None:
    agents = _read("AGENTS.md")
    assert "Only `canonical` entries own active policy" in agents
    assert "a `runbook` supplies task mechanics within its named owners" in agents
    assert "`draft` and `history` entries do not govern current behavior" in agents
    assert "Each directive must specify" not in agents
    assert "[[root:Delegation & Subagent Calibration]]" not in agents
    assert "[[root:Evidence governance]]" not in agents
    assert "This file adds earnings-summary facts and constraints to the global contract." in agents
    assert "Session delegation and review follow the global contract." in agents
    assert (
        "The global fleet policy and usage index own ordinary membership-provider order" in agents
    )
    assert "Explicit Judge selection and independence remain separate" in agents
    assert "[[root:Evidence and delegation]]" not in agents


def test_project_rulebook_names_external_db_authority_and_investment_grade_gate() -> None:
    agents = _read("AGENTS.md")
    folder_contract = _read("directives/folder_structure.md")

    assert "production database authority is configured outside this repository" in agents
    assert "checkout-local database is never a live" in agents
    assert "is never a live, fallback, replica, or roster authority" in agents
    assert "## Financial-data contract" in agents
    assert "Missing evidence does not block work" in agents
    assert "Every consumer" in agents and "provenance-aware fact resolver" in agents
    assert "a Mac checkout-local `data/portfolio.db` is an invalid artifact" in folder_contract


def test_llm_documents_have_non_overlapping_live_owners() -> None:
    manifest = _entries()
    assert manifest["llm_calls.md"]["class"] == "canonical"
    assert manifest["model_eval_loop.md"]["class"] == "canonical"
    assert set(cast(list[str], manifest["model_eval_loop.md"]["authority_domains"])) == {
        "model_qualification",
        "llm_quality",
        "model_economics",
    }
    assert manifest["gemini_backend.md"]["class"] == "runbook"

    calls = _read("directives/llm_calls.md")
    model_loop = _read("directives/model_eval_loop.md")
    calls_flat = " ".join(calls.split())
    loop_flat = " ".join(model_loop.split())
    assert "## Financial narrative grounding" in calls
    assert "src/kernel/llm.py" in calls and "src/kernel/artifacts.py" in calls
    assert "The membership CLI is the only automatic transport" in calls_flat
    assert "an ambient key cannot switch a call to metered billing" in calls_flat
    assert "Setup, authorization, budget and parse failures never become a successful fallback" in (
        calls_flat
    )

    assert "src/kernel/modeleval.py" in model_loop
    assert "The kernel never switches its own model" in loop_flat
    assert "HOLD never switches or reverts production" in loop_flat
    assert "Never convert infrastructure failure into a quality result" in loop_flat
    assert "Unknown cost is unknown, never zero" in loop_flat

    forbidden_history = (
        re.compile(r"\bPR\s*#?\d+\b", re.IGNORECASE),
        re.compile(r"#[0-9]{3,}"),
        re.compile(r"[A-Z]:\\\\"),
        re.compile(r"\$\d+(?:\.\d+)?\s*/\s*M(?:Tok|tokens?)", re.IGNORECASE),
    )
    for name, text in {"llm_calls.md": calls, "model_eval_loop.md": model_loop}.items():
        assert not any(pattern.search(text) for pattern in forbidden_history), name

    # Provider/model brands are execution facts in the call contract, not a way
    # to qualify candidates in the qualification owner.
    assert not re.search(
        r"\b(?:Claude|Gemini|OpenRouter|Codex|Luna|Terra|Sol|Fable)\b",
        model_loop,
    )

    runbook = " ".join(_read("directives/gemini_backend.md").split())
    assert "Nothing in this runbook authorizes a production route" in runbook
    assert "A forced candidate fails rather than silently switching contestants" in runbook


def test_design_behavior_uses_the_live_interaction_contract_only() -> None:
    design = _read("directives/design_language.md")
    assert "all active interaction, doorway, overlay, and dismissal behavior" in design
    assert "`directives/interaction_contract.md`" in design
