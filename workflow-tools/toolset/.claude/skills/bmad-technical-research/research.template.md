---
stepsCompleted: []
inputDocuments: []
workflowType: 'research'
lastStep: 1
research_type: '{{research_type}}'
research_topic: '{{research_topic}}'
research_goals: '{{research_goals}}'
user_name: '{{user_name}}'
date: '{{date}}'
web_research_enabled: true
source_verification: true
prior_knowledge_section: required # see prior-knowledge.md; checked by scripts/check_prior_knowledge.py
---

# Research Report: {{research_type}}

**Date:** {{date}}
**Author:** {{user_name}}
**Research Type:** {{research_type}}

---

## Research Overview

[Research overview and methodology will be appended here]

---

<!-- Content will be appended sequentially through research workflow steps -->

<!-- REQUIRED LAST SECTION, written at completion (final step) per prior-knowledge.md:
## What you need to know to run this with me
### Tier 1 — To supervise   (3-7 concepts: What it is / Why it matters here / Where)
### Tier 2 — To audit       (every load-bearing claim: Claim / Rests on / Inputs for calculations / Check it yourself (<15 min) / Confidence / Wrong if)
### Tier 3 — To go deep     (optional, one line per topic)
The output fails `scripts/check_prior_knowledge.py check` without it. Keep it the last "##" section. -->
