# Prior Knowledge section — required in every research output

Every research deliverable this skill produces (report, protocol, literature
review, decision doc) MUST end with the section below. It is the last `##`
section of the document. `scripts/check_prior_knowledge.py check <file>` fails
the output if the section is missing, misplaced, or incomplete, so run it before
you call the research complete.

**Why it exists.** The reader is assumed to be a strong systems and product designer with no
formal ML, statistics, or research training. A methodology can be correct and
still unusable to them if they cannot tell what it depends on. They do not know
in advance what they would need to know, so the writer decides that for them,
per document, and offers to teach any item on request (`teach.md`).

**It is a map, not a textbook.** Keep it short. Never pad: if the document has
two load-bearing claims, list two.

## Exact shape

```markdown
## What you need to know to run this with me

### Tier 1 — To supervise

1. **<Concept>** (the field calls this "<standard term>")
   - **What it is:** <one plain sentence, no jargon; define any unavoidable term inline>
   - **Why it matters here:** <one sentence about THIS document, not in general>
   - **Where:** <pointer to the section(s)/paragraph(s) where it is load-bearing, e.g. "§3.2, the sample-size table">

(3 to 7 items.)

### Tier 2 — To audit

1. **Claim:** "<the claim, verbatim or near>" (<where it appears>)
   - **Rests on:** <assumption | calculation | cited source | field convention — name which, and what exactly>
   - (When it rests on a formula or calculation, add the calculation block below here.)
   - **Check it yourself (<15 min):** <a concrete test, a sanity number, a source to open, or a question to ask a reviewer — or "No cheap check exists; this rests on trusting <source>.">
   - **Confidence:** <high | medium | low> — <one clause on why>
   - **Wrong if:** <what would make it wrong, and what changes in the conclusion if it is>

(One item per load-bearing claim. At least one.)

Calculation block, required for any claim that rests on a formula or calculation
(it goes inside that claim's item, between "Rests on" and "Check it yourself"):

   - **Formula in words:** <the formula read as a sentence, before any symbols>
   - **Formula:** <the same formula in symbols, each symbol listed in the table>
   - **Inputs:**

     | Symbol | Value | What it is in this project | Provenance |
     |---|---|---|---|
     | <symbol> **(controls result)** | <value> | <plain words, about THIS project> | <your decision / measured / assumed-guess / field convention / lookup, from X> |

   - **Sensitivity:** <one line: which single input, if wrong, moves the answer most, and by roughly how much>
   - **To measure assumed inputs:** <for each assumed-guess input: the concrete step that would measure it, and "blocks <decision>" or "doesn't block">

### Tier 3 — To go deep (optional)

- <Topic> — <one line: why you would need it to CHANGE the method, not run it>
```

## How to fill each tier

### Tier 1 — To supervise (always present, 3–7 items)
The concepts a non-specialist must hold to follow the reasoning and make the
decisions this document asks of them. Pick them by asking: "which decision in
this document would they get wrong, or rubber-stamp, without this?" A concept that
no decision depends on does not belong here.

- **What it is:** one sentence, plain language. Build from first principles; do
  not lean on notation or another undefined term.
- **Why it matters here:** one sentence tied to this document's decision.
- **Where:** a pointer precise enough to find the paragraph in seconds.

### Tier 2 — To audit (always present)
The document's load-bearing claims: the ones where, if wrong, the conclusion
changes. Find them by walking the conclusion backwards and asking of each
supporting statement "if this were false, would the recommendation change?"

- **Every number derived by calculation goes here**, always: sample sizes, power,
  thresholds, effect sizes, cost and time estimates, capacity figures. Each gets
  the calculation block, so the reader can redo the arithmetic with a calculator,
  a spreadsheet, or a named free tool:
  1. **Formula in words first.** Read the formula as a sentence before showing
     symbols, e.g. "tasks needed ≈ (margin against a false alarm + margin
     against a miss)² × how often the two variants disagree ÷ (the difference
     you want to detect)²". Then give the symbolic version.
  2. **Inputs table**, one row per input: symbol, value, what it represents in
     THIS project in plain words, and its provenance. Provenance is exactly one
     of: `your decision`, `measured`, `assumed-guess`, `field convention`, or
     `lookup, from <the input it is looked up from>`. Mark the one input that
     most controls the result with **(controls result)** in its Symbol cell.
  3. **Sensitivity**, one line: the single input that, if wrong, moves the answer
     most, and by roughly how much ("if the disagreement rate is 0.30 rather than
     0.21, tasks needed rise ~43%, 659 → 942"). It may differ from the
     controlling input: a decision you set can control the result while a guess
     is what is most likely to be wrong.
  4. **To measure assumed inputs.** For every `assumed-guess` row, the concrete
     step that would measure it, and whether that step blocks a decision (name
     the decision) or not.
- **A lookup value is never a knob.** z-scores, critical values, t-values and
  quantiles are read off a table from another input. Write their provenance as
  "lookup, from α" (or from power, etc.) so the reader knows that changing them
  means changing that other input, not the lookup itself.
- **Check it yourself** must be doable in under 15 minutes with no background: a
  sanity number to compare against, a two-line spreadsheet, a specific page to
  open, or a precise question to put to a reviewer.
- If you cannot state how a claim could be checked, say so explicitly
  ("No cheap check exists; this rests on trusting <source>") — never omit the
  claim because it is hard to check.
- **Confidence** is the writer's own confidence in the claim, stated honestly.

### Tier 3 — To go deep (optional)
Only topics the reader would need to *change* the method rather than run it. Name them;
don't explain them. One line each. Leave the tier out if nothing qualifies.

### Worked example of a calculation block
For the claim "~650 paired tasks give 80% power at 5pp":

   - **Formula in words:** tasks needed ≈ (margin against a false alarm + margin against a miss)² × how often the two variants disagree on a task ÷ (the difference you want to detect)².
   - **Formula:** n ≈ (z₁₋α/₂ + z₁₋β)² × p_d ÷ δ²  (the textbook approximation for a paired test of two success rates, McNemar's test)
   - **Inputs:**

     | Symbol | Value | What it is in this project | Provenance |
     |---|---|---|---|
     | δ **(controls result)** | 0.05 | the smallest improvement in task success rate worth acting on (5 points) | your decision |
     | α | 0.05 | how often you accept being fooled by a difference that isn't real | field convention |
     | 1−β | 0.80 | how often you want to catch a real 5-point difference | field convention |
     | z₁₋α/₂ | 1.96 | the false-alarm margin | lookup, from α |
     | z₁₋β | 0.84 | the miss margin | lookup, from 1−β |
     | p_d | 0.21 | share of tasks where exactly one of the two variants succeeds | assumed-guess |

   - **Sensitivity:** p_d is the input most likely to be wrong: at 0.30 instead of 0.21, tasks needed rise ~43% (≈ 659 → 942). δ controls most: 4 points instead of 5 raises it ~56%.
   - **To measure assumed inputs:** p_d — run 50 tasks through both variants and count the tasks where exactly one succeeds; blocks committing to the eval budget.

## Rules
- Write for someone who reasons well from first principles and badly from
  unexplained notation. No formulas without the words for what each symbol is.
- Whenever the document reinvents something, or describes it informally, name
  the field's standard term ("this is what the literature calls X") so the
  reader can search it. Put the term in the Tier 1 heading line.
- Never pad. Fewer, load-bearing items beat a full-looking list.
- Never leave template brackets, `TODO`, or `TBD` in the section.
- **Already taught?** Before writing Tier 1, read the taught-items state file
  (`prior-knowledge-taught.json` in the same folder as the output, see
  `teach.md`). For a concept already taught, keep the item but
  replace "What it is" with "You've already covered this (<date>, <explainer
  path>)." Do not re-explain it.
- Close the section by offering the teach action in one line, naming this file
  and a real item, e.g. *"Ask me to teach any item above (for example
  `teach research/eval-protocol.md "statistical power"`) for a 10-minute
  explainer."* This line may follow the tiers; it is not a tier. Don't write
  angle-bracket placeholders in it: the checker rejects them.
