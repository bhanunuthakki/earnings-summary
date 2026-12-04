# Folder structure contract

**Class:** canonical. This document owns repository topology; the validator reads
the embedded contract below. Runtime-only directories may be absent in a clean
checkout and are created only by their named producer.

## Owner cleanup policy

The owner confirmed on October 25, 2026 that approval of a cleanup includes the
in-scope feature's existing inputs, stored data, history, pending state and unused
libraries. Do not retain compatibility code, old outputs or inputs solely because
they existed before the cleanup. Identify retained categories and active
dependencies so the owner can name exceptions. Future cleanup requests use this
default unless the owner explicitly requests retention.

Current theses, owner process settings and the decision time series are the
provisional retained product scope. Most other inputs are cleanup candidates.
If removal affects an active fact, report or calculation, identify that dependency
and remove or revise the dependent product in the same scoped change. Do not leave
broken references or present missing evidence as verified. A retirement must stop
its producer as well as remove accumulated state.

This policy does not expand a cleanup to unrelated user work or credentials.
Canonical-host, current-version deployment and active-writer boundaries still
apply. Source retirement and actual canonical data deletion are separate states.

## Machine contract

<!-- folder-contract:start -->
```json
{
  "required_source_directories": [
    "directives",
    "docs",
    "execution",
    "instruction_tests",
    "micro_thesis",
    "scripts",
    "src"
  ],
  "required_state_directories": [],
  "optional_runtime_directories": [
    ".cache",
    ".tmp",
    "_inbox",
    "data",
    "ir_documents",
    "output",
    "transcripts"
  ],
  "tooling_directories": [
    ".claude",
    ".codex",
    ".githooks",
    ".github",
    ".harden"
  ],
  "registered_exception_directories": ["outputs"],
  "forbidden_top_level_directories": [
    "cache",
    "tmp_tests",
    "transcripts_in"
  ],
  "forbidden_paths": ["data/portfolio.db"]
}
```
<!-- folder-contract:end -->

`execution/validate_folder_contract.py` enforces this contract.

## Ownership and lifecycle

| Root | Authority and lifecycle |
|---|---|
| `src/` | The kernel (`src/kernel/`): schema, store, typed tools, skills, reader, schedules and evals. |
| `execution/` | Repository gate scripts (directive manifest, folder contract, public tree). No ad-hoc scripts. |
| `directives/` | Canonical contracts, runbooks, drafts, and history classified by `directive_manifest.json`. |
| `instruction_tests/` | Standalone instruction, hook and gate-script tests; never imports kernel test fixtures or opens the app DB. |
| `data/` | Durable source caches and host-owned application state. A checkout holds no database (the validator rejects `data/portfolio.db`). Preserve legitimate source caches unless a specific recovery or deletion workflow authorizes mutation. |
| `.tmp/` | Resumable intermediates, checkpoints, and disposable task state. Safe to clear only when no active run or recovery path depends on it. |
| `.cache/` | Optional reproducible cache with an explicit TTL or invalidation rule. |
| `output/` | Generated deliverables (DCF workbooks and research notes). Reproducible unless a directive says otherwise. |
| `_inbox/` | Optional user drop zone. Successful intake moves content into a canonical source store. |
| `ir_documents/` | Optional durable issuer-document store, organized by ticker and period/event. |
| `transcripts/` | Optional raw/processed transcript source store. |
| `scratch/` | Registered compatibility exception for still-referenced one-offs and historical plans. New durable product logic is prohibited here. |
| `outputs/` | Registered artifact-tool output. It is not the application `output/` destination and must not be read by product code. |

## Rules

1. Intermediates and debug artifacts go under `.tmp/`, not a new root.
2. Product deliverables go under `output/` or a directive-declared external destination.
3. Raw evidence moves only through a typed intake path; do not silently delete it after derivation.
4. Root-level scripts and memos are prohibited. Use `execution/`, `scripts/`, `docs/`, or a registered historical location.
5. A path's lifecycle comes from this contract and the owning directive, not from whether it is currently gitignored or absent.
