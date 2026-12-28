from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BUDGET_BYTES = 1_024


def test_agents_md_stays_within_byte_budget() -> None:
    size = (ROOT / "AGENTS.md").stat().st_size
    assert size <= BUDGET_BYTES, (
        f"AGENTS.md is {size} bytes (budget {BUDGET_BYTES}). Encode new rules in "
        "checks/lints or directives outside AGENTS.md instead of raising the budget."
    )
