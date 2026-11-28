<!-- Keep this short. Delete sections that don't apply. -->

## What & why

<!-- One or two lines: what this changes and the reason. -->

## Operations & Governance impact

<!-- Select exactly one for changes that can affect operations, data governance, or operator actions. Add the reason/evidence inline. -->

- [ ] None — reason:
- [ ] Existing dynamic projection remains truthful — evidence:
- [ ] Surface/registry/freshness/action contract updated — evidence:

## Frontend / visual check (delete if this PR renders nothing)

Follow `src/ui/skills/counterread-design/SKILL.md` and `directives/design_language.md`:

- [ ] Uses shared tokens (`src/ui/tokens.py`) and kit primitives (`.k-btn`, `.k-pill`, `.k-chip`, `.k-well`, `.k-card`, `ticker_label`, `render_prose`) without re-defining or shadowing `.k-*` classes.
- [ ] Verified rendered appearance in a browser (desktop + narrow): box edges align, borders/radii/typography match surrounding surfaces, and states/provenance are explicit.
- [ ] If a report renderer changed: regenerated workspace goldens (`GOLDEN_REGEN=1 python -m pytest tests/test_workspace_golden.py`) and reviewed the diff.

## Verification

<!-- Tests run / how you confirmed it works. -->
