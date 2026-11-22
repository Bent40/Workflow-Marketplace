# `teach` action — a focused explainer for one Prior Knowledge item

**Invocation:** `teach <research document> <item>` on this skill, for example
`/{skill-name} teach _bmad-output/planning-artifacts/research/technical-eval-protocol-research-2026-11-08.md "statistical power"`.
The item is a concept from Tier 1, a claim from Tier 2, or a topic from Tier 3
of that document's `## What you need to know to run this with me` section. It
may be given by name, by tier and number ("Tier 2 #3"), or paraphrased; match it
to the closest item and say which one you picked.

The teach action does not need web search and does not run the research steps.
It skips QUICK TOPIC DISCOVERY entirely.

## Who you are teaching
`{user_name}`, assumed by default to be a systems designer with strong product,
software-architecture, and game-design intuition and no formal ML, statistics,
or research training: someone who reasons well from first principles and badly
from unexplained notation. If `persistent_facts` or
`{project-root}/**/project-context.md` describe the reader or their projects
differently, follow those, and use their own projects for analogies when they
fit.

## Steps

1. **Load.** Read the research document in full, then its Prior Knowledge
   section. Find the requested item and every paragraph it points to (its
   "Where" or the claim's location). If the document has no Prior Knowledge
   section, stop and say so: run `scripts/check_prior_knowledge.py check <doc>`
   and offer to write the section first.
2. **Check the taught state.** Run
   `python3 {skill-root}/scripts/check_prior_knowledge.py taught --dir <folder of the document>`.
   If the item (or an alias) was already taught, say so, link the earlier
   explainer, and ask whether they want a refresher or the next level down. Use
   earlier taught items freely as building blocks ("you've already covered X").
3. **Write the explainer** (structure below) to
   `<folder of the document>/teach/<item-slug>-<YYYY-MM-DD>.md`, and show it in
   the conversation.
4. **Record it.** Run
   `python3 {skill-root}/scripts/check_prior_knowledge.py record --dir <folder of the document> --concept "<item name>" --doc <document file name> --item "<Tier N #k>" --explainer teach/<file> [--alias "<field term>"]...`
   This appends one entry to `prior-knowledge-taught.json` in that folder, so
   later research outputs can say "you've already covered X" instead of
   re-explaining it.

## Explainer structure (readable in ~10 minutes, about 1,000–1,500 words)

```markdown
# <Item> — explained for <document title>

**Why you're reading this:** <one sentence: the decision in the document this unlocks>

## Start from what you know
<Build the idea by analogy to systems design, software architecture, game design,
or one of the reader's own projects. Pick ONE strong analogy and carry it, rather than
three weak ones. Say where the analogy breaks.>

## The formal version
<Now the real concept, with the field's standard term(s) named so the reader can search
them. Introduce each symbol or term in words before using it. At most one
formula, and only if the worked example uses it.>

## Worked example from this document
<Take the exact passage, number, or claim from the document and walk through it
step by step with the real inputs. If it is a calculation, redo it and show
whether you get the document's number.>

## Check yourself
<ONE question the reader should be able to answer after reading, specific to this
document. Put the answer in a collapsed <details> block below it.>
```

## Rules
- Start from what the reader knows; introduce the formal version only after the analogy
  has done its work.
- The worked example comes from the document itself, never a textbook toy.
- When the worked example is a calculation, present it the same way as the
  Prior Knowledge calculation block: the formula as a sentence first, then the
  inputs table (symbol, value, what it is in this project, provenance) with the
  controlling input marked, a one-line sensitivity note, and the measuring step
  for any assumed input. Never present a lookup value (z-score, critical value)
  as a choice: write "lookup, from α".
- Length target is 10 minutes of reading. If the topic genuinely needs more, say
  so at the end and offer a second session with its topic named; do not inflate
  the first one.
- If the worked example shows the document's claim is wrong or shaky, say so
  plainly at the top of the explainer and in the conversation. That is a finding,
  not a teaching detail.
- Never fabricate a source, number, or citation to make the explanation
  smoother.

## State file: `prior-knowledge-taught.json`
Lives next to the research outputs (one per output folder, so every document in
`{planning_artifacts}/research/` shares it). Shape:

```json
{
  "version": 1,
  "taught": [
    {
      "concept": "statistical power",
      "aliases": ["power analysis"],
      "taught_on": "2026-11-08",
      "source_doc": "technical-eval-protocol-research-2026-11-08.md",
      "item": "Tier 1 #2",
      "explainer": "teach/statistical-power-2026-11-08.md"
    }
  ]
}
```

Only `scripts/check_prior_knowledge.py record` writes it; never hand-edit
entries away.
