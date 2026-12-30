# earnings-summary

Product code lives in `src/kernel/` (`PYTHONPATH=src python -m kernel --help`).
Run `make check-fast`, `make typecheck`, and targeted serial `pytest` with temporary DBs.
`src/kernel/skills/<name>/SKILL.md` files loaded by `loop.skill()` are runtime product prompts, not repo docs.
Project tradeoffs and success measures: `.agents/skills/design-principles/SKILL.md`, `.agents/skills/project-goals/SKILL.md`.
Always pass an explicit `--db <path>` (under `.tmp/` or `tmp_path`); never create `data/portfolio.db`.
