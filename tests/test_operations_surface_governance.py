from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_targeted_fact_resolution_is_deliberately_internal_only() -> None:
    cli = (PROJECT_ROOT / "execution" / "backfill_financial_fact_resolutions.py").read_text(
        encoding="utf-8"
    )
    registry = (PROJECT_ROOT / "src" / "operations" / "registry.py").read_text(encoding="utf-8")

    assert '"--fact-table"' in cli
    assert '"--fact-row-id"' in cli
    assert '"--apply"' in cli
    assert 'owner="targeted-fact-resolution"' in cli
    assert "backfill_financial_fact_resolutions" not in registry


def test_surface_directive_states_the_complete_decision_contract() -> None:
    directive = (PROJECT_ROOT / "directives" / "operations_governance_surface.md").read_text(
        encoding="utf-8"
    )

    for required in (
        "Target sources",
        "Output schema",
        "Refresh cadence",
        "Logical Idempotency Key",
        "Rate-limit budget",
        "Failure-mode policy",
        "Trigger matrix",
        "Removal contract",
        "Operator-action boundary",
        "Required evidence",
    ):
        assert required in directive
    assert "Missing, Stale, Invalid, or Unavailable" in directive
    assert "Do not copy current task names" in directive
