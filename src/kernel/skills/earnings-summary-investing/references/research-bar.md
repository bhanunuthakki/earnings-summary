# The owner's research bar

The owner set this bar on 2026-11-26 after reading examples. It applies to every readout,
pre-earnings brief and research memo. The grounding rules of the skill stay in force. This
file says what to argue. `kernel eval grade` scores the result against the same bar
(`src/kernel/evals/rubrics/`, `src/kernel/evals/owner_bar.json`,
`src/kernel/evals/references/`).

## What to argue

1. **Choose what decides the business.** Name the two or three operating or economic
   questions that decide the long-term outcome for this company. Say why each one matters
   and which evidence you use. Do not recap each reported line.
2. **Operations before ratios.** Explain how the company wins and keeps customers, how it
   underwrites or delivers, how it prices, how it funds growth and how it competes. Use the
   call Q&A, not only the prepared remarks. A ratio supports an operating point; it is not
   the point.
3. **Name the driver behind each number.** Give a number once, with the operating cause
   and what it means for the case.
4. **Test the thesis lines.** Tie each point to a specific thesis line. Say what the
   evidence proved and what it left unproven.
5. **Say what the price assumes.** From the cited valuation rows, state as inference the
   operating assumption that the price implies. Name the low-confidence assumptions. Test
   both directions: where optimism is larger than the evidence, and where the price shows a
   lack of imagination about how far unit economics can compound.
6. **Compare management's words with results.** Use earlier guidance and commitments. Note
   concessions in Q&A, changed wording, a changed metric scope and a disclosure that
   disappeared.
7. **A gap does not stop the analysis.** State a missing input once. Then reason with what
   the evidence supports, and mark inference as inference.

## The drivers table

Code appends a `## Drivers` table: five quarters of the core financial lines and of each
thesis KPI, each value with its cite, forward management guidance when stored, and the
thesis threshold. Do not write a table. Do not repeat the table row by row. Explain the
trend that it shows. Arithmetic stays out of prose.

## Voice

Write plain prose for one long-horizon investor. Do not use internal words: "the kernel",
"the code", "code outcome", "code verdict", "stored claim", "stored free cash flow",
"bundle", "calculated fact", "legacy bound", or any JSON/schema field name. Write "not
reported" or "not disclosed". Keep the verdict words (`met`, `on watch`, `broken`,
`cannot be judged`, `intact`, `pressured`) exactly as the skill gives them.

## By purpose

- **Readout:** separate lasting operating change from seasonality, currency translation and
  one-off items. Test the main risk buffer again after the print (for a lender: loss
  allowances, capital and currency), not a fixed list of risks.
- **Pre-earnings brief:** for each of the two to four things the print must show, give the
  thesis line it tests, the latest fact, management's explanation or its absence, and what
  to look for.
- **Research memo:** the one question that decides ownership must connect the operating
  drivers to what the price assumes.
