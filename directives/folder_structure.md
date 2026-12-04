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

## Data preservation

- Raw evidence moves only through a typed intake path; do not silently delete it after derivation.
- Preserve source caches under `data/`, `ir_documents/` and `transcripts/` unless a specific
  recovery or deletion workflow authorizes mutation. `.tmp/` is safe to clear only when no
  active run or recovery path depends on it.
