# Earnings Summary

Earnings Summary is a local-first equity research platform. It collects public
company filings and earnings material, keeps source provenance, and turns that
evidence into gated readouts, research notes and valuation work.

All product code is the kernel in [`src/kernel/`](src/kernel/): one SQLite
database (`schema.sql`), typed tools, the earnings loop, the owner's reader
(`kernel serve`) and the skills under `src/kernel/skills/`. The project is
designed for one local operator and does not provide a hosted service.

Every generated number passes the verification gate in `src/kernel/artifacts.py`:
it must cite a stored fact, source passage, thesis rule or dated series, and match
it. Missing evidence is stated as a gap, never shown as zero.

## Quick start

Use Python 3.13 and install the hashed dependency lock plus the project:

```bash
python -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r src/kernel/requirements-dev.lock
pip install --no-deps -e .
python -m kernel --help
```

Always pass an explicit database path; a scratch one goes under `.tmp/`. SEC
requests need your contact in `EDGAR_USER_AGENT`. For example, one sync-only pass
and the reader:

```bash
python -m kernel loop --db .tmp/scratch.db --since 2025-01-01 --no-llm
python -m kernel serve --db .tmp/scratch.db --since 2025-01-01
```

Run the checks with `make check-fast` (or `make test` for the kernel suite). See
[AGENTS.md](AGENTS.md) for the project rules, [directives/](directives/README.md)
for the contracts, and [DEFINITIONS.md](DEFINITIONS.md) for domain vocabulary.

## Public boundary

This repository contains source code, tests, and selected anonymized
research fixtures. It does not contain a portfolio database,
account records, position or cost-basis details, generated reports, scheduler
state, or private runtime snapshots. Those stay in a local checkout and are
ignored by Git. Public research fixtures are not a source of personal
account truth. Tracked UI mockups use synthetic demo figures, not portfolio
records.

Do not commit credentials, OAuth tokens, local databases, downloaded documents,
generated reports, or files containing private holdings or account detail.
The public-tree guard in `execution/verify_public_tree.py` is deterministic and
can be run before sharing a checkout. It scans tracked and untracked,
non-ignored working-tree files; paths already deleted from the working tree are
skipped:

```bash
python execution/verify_public_tree.py
```

The application is pull-only and intended for localhost use. Provider access
and external publishing are outside this repository's public contract.
