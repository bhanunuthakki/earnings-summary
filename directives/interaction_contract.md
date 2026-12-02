# Living interaction contract

**Status:** canonical interaction boundary for the kernel reader (`kernel serve`).

## Current laws

- **Identity before source:** user-visible labels, rank, actions, and links derive from stored
  semantic identity through the shared resolver, never source-table names, raw enums, or render-time
  string heuristics.
- **Depth is a doorway:** a datum with a deeper view is an accessible link or button with one
  shell-handled action. Tooltips supplement rather than replace a doorway; stable fact references
  are handles, not display labels.
- **Transient surfaces share the overlay contract:** use the registered overlay/open-surface stack
  with appropriate close, Escape, scrim, and focus behavior. A panel under labeled navigation does
  not reprint its navigation title or stack more than one operating band.
- **One content boundary per kind:** stored prose uses the canonical prose renderer; existing
  shared renderers for toolbars, provenance, ticker labels, and other registered primitives remain
  the executable owner.
- **Collapsible support preserves context:** secondary navigation and supporting panels use
  a named button with `aria-expanded` and `aria-controls`. Keep the expand control available
  when closed. Hide closed content from keyboard focus and assistive navigation. Closing or
  reopening preserves the selected company, section, edition, question, and unsaved content.
  Keep focus on the toggle after the action. Presentation preferences do not change research
  identity or persistent report state.
- **Compact detail stays accessible:** use native `details`/`summary` for inline disclosures,
  or the registered overlay contract for larger context. Hover may supplement a labeled
  button, but cannot be the only route to information. Exact section or fact handoffs open
  containing disclosures before locating the target.
- **Truthful interaction:** controls disclose their read-only or mutating effect and route to their
  typed behavior/state owner. Comments and Ask behavior live in
  `directives/report_comments_and_chat.md`; provenance meaning in the `AGENTS.md` financial-data
  contract.
- **DCF owns valuation:** the DCF editor owns valuation assumptions and recomputation. Other
  pages may read the current DCF state and link to it, but they do not mutate DCF truth. A
  completed edit states that the change and recomputation happened in the DCF.
- **One searchable single-select:** every closed single-value dropdown uses the shared app-owned
  trigger and listbox. Typing filters the open or focused control; a surface may nominate one
  default control when focus is elsewhere and the event did not originate in editable content.
  The trigger temporarily becomes the typed buffer with no search icon, prefix, count, or separate
  input. Backspace edits; Escape or outside dismissal restores the committed label; arrows move the
  active option; Enter or Space commits and returns focus. Unmatched text never creates a value.
- **Related facets stay mutually truthful:** a table or library facet computes its available
  options and exact counts against the other committed facets. An incompatible retained value
  clears deterministically. Counts render only from a complete result universe or an exact server
  summary; pagination or partial hydration never masquerades as completeness.

`src/kernel/reader_style.py` (controls and their script), `src/kernel/reader.py` and the
reader tests are the executable detail authorities.
Navigation proposals remain non-governing until owner approval.
