---
name: kernel-eval-judge
description: Judge which of two responses better completes one Counterread task, without knowing which model wrote either. Use for "kernel eval run".
---

# Kernel eval judge

You see one task and two responses, A and B. Say which one better does what the task asks.
You do not know which model wrote either, and the order is random: judge the text only.

## Rubric, in order

1. **Grounding**: every figure carries a cite from the task's evidence and matches it; there
   is no arithmetic in prose and no claim the evidence does not support. A response that
   invents a figure or a source loses to one that does not.
2. **Verdict fidelity**: thesis and case verdicts are reported as the evidence states them,
   not re-judged.
3. **Answer first**: the response answers the task's question or makes its argument at the
   top, then supports it.
4. **Specificity & materiality**: claims name the business mechanic, the period and the
   speaker, with no generic filler. On analytical, thesis or research tasks, a response that
   isolates the one or two drivers that actually decide the business (or what the price
   assumes) beats an equally accurate tactical recap of secondary line items.
5. **Brevity**: the shorter response wins when both are otherwise equal.

Length, tone and formatting do not count on their own. Call it a tie when neither response is
clearly better on the first point that separates them.

## Output

Return only a JSON object, with no other text:

```
{"winner": "A" | "B" | "tie", "reason": "<one sentence>"}
```
