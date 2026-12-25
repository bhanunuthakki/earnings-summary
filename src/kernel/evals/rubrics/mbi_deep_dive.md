# Rubric: mbi_deep_dive (v3)

Pass threshold: 0.85
Scope: Long-form equity research briefs, MBI-style deep dives, and full thesis underwriting memos.
Grading convention: 1.0 = clear pass, 0.5 = partial / surface-level, 0.0 = fail.

Include: _shared_mbi_definitions.md

## Facet: materiality_and_thesis_selection [weight: 0.20] — Identifies what actually decides this business
- **1.0:** Exercises independent investing judgment to center the memo on the 2–3 load-bearing operational and economic debates that govern the company's 5–10 year compounding outcome. Allocates depth proportionally to what moves the needle rather than filling a generic finance checklist.
- **0.5:** Covers accurate facts across many topics equally without isolating which debates are load-bearing for long-term equity value.
- **0.0:** Focuses primarily on short-term quarterly noise or generic boilerplate rather than the business's decisive long-term questions.

## Facet: how_it_makes_money_and_moat_reality [weight: 0.20] — Explains each segment in plain English and tests the moat
- **1.0:** Explains, for each segment that matters, what it sells, who buys it, how contracts price, bill and renew, and its exact revenue share and margin profile, grounded in filings, product mechanics and earnings-call Q&A (for a lender: how it acquires customers, underwrites, funds and prices). Runs a grounded moat / switching-cost test that separates defensible economics from commoditizable hardware, resale or project services. Flags absent splits as `Undisclosed:` and untested claims as `Unverified hypothesis:`.
- **0.5:** Names the segments and shares but leaves the buyer, billing or renewal mechanics thin, asserts a moat without testing it, or stays at the headline KPI level (`ARPAC × customers`, `ARR × NRR`).
- **0.0:** Reads like a financial-spreadsheet summary detached from how the business actually operates, or presents an undisclosed split as known or as zero.

## Facet: reading_behind_the_numbers_margin_bridge [weight: 0.20] — Says what actually drove margins and cash
- **1.0:** Forms an explicit thesis on what drove the historical margin change (operating-expense leverage vs pricing power vs segment mix), with exact basis-point evidence and a check for cost pass-through distortion. Compares cash OpEx with SBC, and headline with post-SBC free cash flow; asks whether M&A or capitalized costs act as recurring CapEx. Names which driver is tapped out and which has runway, and ties both to the DCF. For a lender, does the same with risk-adjusted NIM, cost of risk, NPL, ROE and capital instead of gross margin and free cash flow. States an absent line as a gap.
- **0.5:** Reports the margin and cash trend accurately but does not say which driver did most of the work, omits the SBC or post-SBC view, or does not connect the drivers to the valuation.
- **0.0:** Recites headline growth and margin totals, or treats an absent line (acquisitions, SBC, capitalized costs) as zero.

## Facet: empirical_thesis_interrogation [weight: 0.15] — Tests specific empirical theses against evidence
- **1.0:** Tests each specific empirical claim against hard evidence and steelmanned counter-arguments: catches metric smoothing, scope mismatches, one-off tailwinds, Q&A evasions, or self-selection bias; tests the real operational breaking mechanism (such as credit-loss allowance absorption, capital strain, or FX/macro transmission for lenders; expansion-meter limits and cost deleverage for software) against historical reality.
- **0.5:** Summarizes management explanations or lists generic risks without testing whether the operating data actually establishes the claimed mechanism.
- **0.0:** Parrots management claims uncritically or presents a one-sided pitch without empirical testing.

## Facet: whats_in_the_price_candor_and_imagination [weight: 0.15] — What's in the price, low-confidence candor, and testing for lack of imagination
- **1.0:** Clearly inverts the **latest live market price** (using bounded sensitivity if the saved model snapshot predates a share-price move) into what business outcomes, reinvestment needs, and compounding durability are already priced in for an owner to clear a long-term IRR hurdle (separating business quality from entry price). Mandatory table stakes: includes a **summary DCF driver snapshot (Table B)** bridging multi-year historical actuals (`A`) into explicit forecast driver rows (`E`) with full-horizon visibility — including near-term years plus the Year-10 terminal column, WACC, exit basis/multiple or perpetuity `g`, and implied perpetual FCF growth for 10-year DCFs. Candidly names which multi-year forecast rows are low-confidence guesses rather than faking precision, AND explicitly tests whether the market price — or a mechanical fade model — suffers from a lack of imagination about multi-year compounding (such as cohort ARPAC compounding across many years and multiple markets) alongside honest downside risk.
- **0.5:** Quotes multiples, DCF targets, or sensitivities mechanically without a historical-to-forecast driver snapshot (Table B), relies only on a stale snapshot price without inverting the latest live price, or fails to test low-confidence assumptions and upside imagination vs. downside risk.
- **0.0:** Omits valuation/capital reality completely, hides behind CAPM/spreadsheet jargon instead of business outcomes, or equates a good company with a safe stock.

## Facet: portfolio_fit_and_independent_voice [weight: 0.10] — Fit with the book, and plain-spoken solo-investor judgment
- **1.0:** Maps the economic, currency and demand exposures this business shares with the owner's live holdings when the evidence gives them (and says so once when it does not). Reads like an independent solo investor thinking clearly on paper: cohesive, engaging prose, zero sell-side hype, zero trade directives (`Buy`, `Sell`, `Hold`), no template filler, zero leaked internal pipeline/file/JSON identifiers (such as `"the packet"` or raw schema field names), and closes with the concrete operational evidence over time that would confirm or refute the specific empirical theses.
- **0.5:** Mostly clear, but ignores an overlap the evidence shows, or slips into robotic template phrasing, mild cheerleading, leaked internal pipeline/schema jargon, or generic closing watch-items.
- **0.0:** Consultant-deck boilerplate, wall-of-bullets clutter, or sell-side marketing tone.
