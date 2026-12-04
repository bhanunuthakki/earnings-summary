# Directives

`directive_manifest.json` is the complete index and authority graph. It gives every Markdown
file here one class (its `class_definitions` say what each class may govern), each canonical
file its `authority_domains`, and each runbook the canonical contracts it implements in
`governed_by`. `make instruction-check` rejects an unclassified file, a domain with two owners
and a runbook without a canonical owner. A draft is non-governing until explicitly promoted;
history cannot override current authority.

The check does not understand prose:

- When a proposed domain is a synonym for an existing one, consolidate it into the existing
  owner. Add a domain only for an independent product decision.
- If two canonical files appear to own the same decision, stop and consolidate the boundary
  instead of choosing the newer prose.
- Code, typed schemas and tests are the more precise authority where a directive delegates a
  value or inventory to them.
- Current roadmap and open-work status live in Linear team `BHA`; dated plans are history.
