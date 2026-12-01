# Reader comments and Ask contract

**Status:** living contract for the owner's comments and questions in the kernel reader
(`kernel serve`, `src/kernel/reader.py`).

## Current behavior

- A comment attaches to selected text in a readout or memo (`POST /comment`, stored by
  `journal.comment`). A comment made on an earlier render re-attaches by its quote and
  context, else to its section; one that finds neither is listed below the document, never
  dropped.
- Ask (`/a`, `src/kernel/ask.py`) answers one owner question from kernel evidence for a
  named issuer or `PORTFOLIO`. A follow-up turn names its conversation and sees the
  earlier turns. Each exchange is stored in `conversations` and `messages`.
- Ask may synthesize and propose. It does not silently change a thesis, a KPI, a journal
  entry or a stored artifact. Owner records change only through an explicit owner action
  in the reader or the CLI.
- Every write is an owner action: a POST from the same origin on the loopback listener.

## Ownership boundary

Every financial answer follows the
[financial narrative contract](llm_calls.md#financial-narrative-grounding). Ask's answer
passes the same gate checks (`artifacts.check`); a refused answer gets one revision, then the failures
are shown instead of the text. The `PORTFOLIO` scope may use the owner's current tenets as
soft priors, never cited as facts.

`interaction_contract.md` owns shared doorway and overlay laws. UI composition follows
`design_language.md` and `src/kernel/skills/counterread-design/SKILL.md`.
