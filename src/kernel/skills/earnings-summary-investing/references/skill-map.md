# Project skill map

Generated from tracked `agents/openai.yaml` routing metadata and [routes](routes.md). Do not edit by hand.

## Handoff diagram

```mermaid
flowchart TD
  skill_earnings_summary_investing["earnings-summary-investing (router)<br/>Trigger: Company research, earnings previews/readouts, thesis re...<br/>Entrypoints: 11"]
  skill_next_dollar_allocation["next-dollar-allocation (specialist)<br/>Trigger: Next-dollar allocation, cash deployment, tax-aware reba...<br/>Entrypoints: 6"]
  skill_ownership_disclosure_scan["ownership-disclosure-scan (specialist)<br/>Trigger: On-demand Form 13F institutional holdings change or con...<br/>Entrypoints: 2"]
  skill_earnings_summary_investing -->|"Capital allocation, cash deployment, sizing... | Approval: Owner approval required for target sizing c..."| skill_next_dollar_allocation
  skill_earnings_summary_investing -->|"13F institutional holdings changes or congr... | Approval: Foreground on-demand owner request; read-on..."| skill_ownership_disclosure_scan
  skill_next_dollar_allocation -->|"Candidate needs initiating coverage, thesis... | Approval: Owner scope/effort agreement before new col..."| skill_earnings_summary_investing
  skill_ownership_disclosure_scan -->|"Disclosed holding or manager activity warra... | Approval: Owner request required to initiate coverage..."| skill_earnings_summary_investing
  skill_ownership_disclosure_scan -->|"Reviewed research finding informs portfolio... | Approval: Owner approval required for any capital mov..."| skill_next_dollar_allocation
```

## Skill waterfall and node details

```text
ROUTER: earnings-summary-investing (Earnings Summary Investing)
  +-> next-dollar-allocation [routes.md:yes]
      when: Capital allocation, cash deployment, sizing, tax-aware funding, or buy/add/trim/sell trade-offs
      approval: Owner approval required for target sizing changes, permitted sales, and trade execution
  +-> ownership-disclosure-scan [routes.md:yes]
      when: 13F institutional holdings changes or congressional PTR disclosure research
      approval: Foreground on-demand owner request; read-only scan with no DB writes or trade inference
FEEDBACK / CROSS-SKILL HANDOFFS FROM next-dollar-allocation:
  +-> earnings-summary-investing
      when: Candidate needs initiating coverage, thesis refresh, or DCF valuation update before sizing
      approval: Owner scope/effort agreement before new collection; explicit owner approval for thesis or DCF mutations
FEEDBACK / CROSS-SKILL HANDOFFS FROM ownership-disclosure-scan:
  +-> earnings-summary-investing
      when: Disclosed holding or manager activity warrants full company research or new-company evaluation
      approval: Owner request required to initiate coverage or add ticker to evaluation scope
  +-> next-dollar-allocation
      when: Reviewed research finding informs portfolio positioning or incremental capital allocation
      approval: Owner approval required for any capital move or constraint change

NODES:
- earnings-summary-investing [router]
  trigger: Company research, earnings previews/readouts, thesis review/revision, valuation, investment decisions, ETF context, or portfolio risk
  inputs:
    - Approved theses (micro_thesis/holdings/<TICKER>.json)
    - Kernel database: admitted facts, passages, artifacts and coverage
    - Transcripts, issuer documents, and SEC filings acquired by the kernel
    - Roster (python -m kernel roster list)
  outputs:
    - Gated research memos, pre-earnings briefs, post-earnings readouts, lenses, thesis verdicts, thesis amendment proposals, and DCF runs
  entrypoints:
    - src/kernel/__main__.py
    - src/kernel/research.py
    - src/kernel/prebrief.py
    - src/kernel/loop.py
    - src/kernel/thesis.py
    - src/kernel/lenses.py
    - src/kernel/valuation.py
    - src/kernel/dcf.py
    - src/kernel/acquire.py
    - src/kernel/transcripts.py
    - src/kernel/ask.py
- next-dollar-allocation [specialist]
  trigger: Next-dollar allocation, cash deployment, tax-aware rebalancing, consolidating exploratory positions, or position sizing
  inputs:
    - Full holdings, cash, and account tax treatment (Portfolio Tracker read-only API)
    - Book weights and risk posture (python -m kernel portfolio show, kernel risk show)
    - Recorded sizing intents, owner constraints and tenets (kernel journal list, kernel tenets list)
    - Company theses, case verdicts, valuation line and DCF runs
  outputs:
    - One preferred tax-aware capital-allocation plan with funding sequence and before/after weights (privately saved when requested)
  entrypoints:
    - src/kernel/portfolio.py
    - src/kernel/risk.py
    - src/kernel/ask.py
    - src/kernel/journal.py
    - src/kernel/tenets.py
    - src/kernel/valuation.py
- ownership-disclosure-scan [specialist]
  trigger: On-demand Form 13F institutional holdings change or congressional Periodic Transaction Report scans
  inputs:
    - Bounded manager/member/ticker/window scope
    - Official SEC EDGAR 13F filings and House Clerk / Senate eFD disclosure records
  outputs:
    - Amendment-aware diff, claim-level official links, and per-target/chamber coverage receipts
  entrypoints:
    - src/kernel/skills/ownership-disclosure-scan/SKILL.md
    - src/kernel/skills/ownership-disclosure-scan/references/methodology.md
```

## Regeneration and validation

```bash
python3 scripts/check_investing_skill.py render-skill-map --write src/kernel/skills/earnings-summary-investing/references/skill-map.md
python3 scripts/check_investing_skill.py check-skill-map
```
