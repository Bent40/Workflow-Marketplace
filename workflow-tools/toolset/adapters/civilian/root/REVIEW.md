<!-- GENERATED FILE — do not edit by hand. -->
<!-- Source of truth: core/rules/*.yaml + core/profiles/*.yaml + core/targets/*.yaml. Regenerate with scripts/generate-adapters.py. -->
<!-- This is the REVIEW.md that Claude Code's built-in /code-review reads (root of the default branch). -->

# REVIEW.md — code-review rules (profile: civilian)

Guidance for Claude Code's built-in `/code-review` (the default for a plain "review this code"). Explicit adversarial / BMAD / multi-layer reviews use the `bmad-code-review` skill instead.

## Scope
- Review only what changed; do not broaden scope or start new work.
- Check the change against its stated intent / acceptance criteria.
- Separate validated findings from suspected ones; never fake a green check.

# Review rules

## Meaningful changes get an independent review, not just the author's self-check.
<!-- rule:review.require_independent_review_for_meaningful_changes severity:high -->

**Meaningful changes need an independent review pass, not only self-review.**

A meaningful change — non-trivial logic, security-relevant code, or a change to
public behavior — should get an independent review (a distinct pass with fresh
eyes, separate from whoever wrote it) before it is treated as done.

This is the universal intent. The mechanism differs by target: use a true
separate review worker/subagent where the target supports one; otherwise use a
distinct review pass or checklist in fresh context.

## Reviews are input, not orders: adopt what is correct, push back in writing where you disagree, record both; among same-direction opinions prefer the stricter unless it harms the end result.
<!-- rule:review.reviews_are_input severity:high -->

**Reviews (human or AI, outside or the pipeline's own gates) are input: adopt what you believe is correct, push back in writing where you disagree, record both. Several opinions in the same direction at different strictness → prefer the stricter, unless it harms the end result.**

No review is accepted as-is — from a human or an AI, an outside reviewer, a
second model, a reviewer subagent, or the pipeline's own review gates. The
thread:

- adopts what it believes is correct, and fixes it;
- pushes back in writing, with evidence, where it disagrees;
- records both (what was adopted, what was rejected and why) where the review
  lives — the PR thread, the review file, or the decision log.

When several opinions point in the same direction with different levels of
strictness, prefer the stricter one, as long as it does not harm the end
result (review.stricter_review_wins). "Harms the end result" must be argued
in writing (what gets worse, for whom), never just asserted to unblock a merge.

Silently ignoring a finding and silently obeying one are both defects.
Security and honesty findings (review.security_probe_baseline,
honesty.no_fake_green) need evidence to reject, never just disagreement.

## A security review checks a fixed minimum probe set, especially for apps storing user/customer input.
<!-- rule:review.security_probe_baseline severity:high -->

**Always probe the baseline set — XSS, URL-scheme sanitization, SQLi/LIKE, traversal, validation, pagination, error leakage, response security headers; for agentic/LLM systems also probe prompt-injection, unrestricted tool use, exfiltration, and malicious tool/skill definitions.**

When a project stores or renders user/customer-supplied text (names, notes,
emails, websites, activity text — i.e. most CRUD/CRM apps), the security review
checks a FIXED minimum set every time, not an ad-hoc subset:
  - stored XSS · reflected XSS
  - URL-scheme sanitization (block javascript:, data:, vbscript:)
  - SQL injection · LIKE wildcard escaping
  - path traversal
  - malformed JSON / request-body handling
  - enum / allowed-value bypass
  - negative / invalid money values · overlong fields
  - missing pagination / LIMIT
  - destructive-action safety · error/stack-trace leakage
  - response security headers on HTML/API responses: a Content-Security-Policy,
    X-Content-Type-Options: nosniff, a clickjacking guard (X-Frame-Options:
    DENY or CSP frame-ancestors 'none'), and HSTS when served over TLS
This header baseline is part of the floor, not an extra: a lean / least-code
build (e.g. under the ponytail skill) may NOT drop it to save code — escaping
output AND shipping the headers are both required (defense in depth).
For an AGENTIC / LLM system — one that reads untrusted content and can call
tools (which this framework itself BUILDS) — add a second fixed probe set:
  - prompt injection via untrusted content (a page/file/issue that tries to
    redirect the agent or escalate its access)
  - unrestricted / over-broad tool use (a capability the task did not need)
  - data-exfiltration paths (untrusted-input + private-data + an outbound
    channel — the Lethal Trifecta; see bmad-security-decision-framing)
  - malicious tool/skill DEFINITIONS (instructions hidden in tool metadata /
    descriptions, not just behavior — the dominant client-side MCP vuln)
Run these as a DETERMINISTIC FLOOR (a fixed checklist that is reproducible),
with LLM judgement layered ON TOP — the floor must not be judgement-dependent.
Findings follow review.finding_protocol. (Real builds shipped a javascript:-URL
stored XSS, and a lean build that escaped output but shipped NO security headers —
both are what a fixed checklist, not taste, reliably catches.)

## Among review opinions pointing the same way at different strictness, the stricter one wins unless it harms the end result.
<!-- rule:review.stricter_review_wins severity:high -->

**Reviews point the same way at different strictness → the stricter governs, unless it demonstrably harms the end result (argued in writing).**

When review passes point in the same direction with different levels of
strictness (e.g. a correctness review asks for a test, a security review
blocks until the input is validated), the stricter verdict governs. Do not
average the verdicts or take the lenient one to unblock a merge — resolve to
the stricter outcome and address what it raised before proceeding.

Exception: the stricter verdict does not govern where following it would
harm the end result (makes the product worse for its users, not merely
slower to ship). That must be argued in writing and recorded with the review.
Reviews are input, not orders (review.reviews_are_input): a finding the thread
believes is wrong is pushed back on with evidence, not silently obeyed.

## Score each review finding for confidence and scope to the change — but never threshold-suppress a binary security/honesty bar.
<!-- rule:review.confidence_scored_findings severity:medium -->

**Give each finding a 0-100 confidence + change-only scope; filter low-confidence noise — EXCEPT security/honesty bars, which are never suppressed (allowlist, not denylist).**

A review gate only stays binding if its output is trusted — a noisy gate trains
the reader to ignore it. Two cheap noise controls, both first-party-proven:
  - CONFIDENCE SCORE: give each finding a 0-100 confidence with a stated basis,
    then apply a single post-hoc threshold so nitpicks, pre-existing issues, and
    linter-catchable items drop before they reach the human.
  - CHANGE-ONLY SCOPE: flag issues in the MODIFIED code, not pre-existing ones in
    untouched files (that is a separate, deliberate audit). A CLAUDE.md/guideline
    "violation" must cite a guideline that EXPLICITLY names the problem — never an
    inferred one (anti-fabrication).
  - For security findings, add an exploitability re-judge: a documented exclusion
    list (e.g. theoretical DoS, generic input-validation-without-proven-impact)
    plus a second pass that confirms each surviving finding is genuinely
    exploitable.
HARD FLOOR — this NEVER weakens a binary bar. A zero-tolerance security or honesty
gate (review.security_probe_baseline, honesty.no_fake_green, the strict-side
adjudication in review.stricter_review_wins) is NOT threshold-suppressed: the
exclusion list is an ALLOWLIST of narrow, documented, individually-overridable
cases, never a denylist that lets a real exploitable finding through. Confidence
scoring trims nitpick noise; it must never trim the floor.

## Every review finding uses a fixed repro/fix/regression structure — never vague prose.
<!-- rule:review.finding_protocol severity:medium -->

**Report each finding as Finding/Severity/Repro/Evidence/Root-cause/Fix/Regression-test/fail-before-pass-after; the affected suite must also pass before AND after (no silent regression); then sweep for sibling instances and prefer a durable detector over a one-off test.**

A review — self-review or a reviewer subagent — must report each finding in this
fixed structure, so findings are actionable and verifiable instead of vague
prose:
  Finding · Severity · Reproduction · Evidence · Likely root cause ·
  Suggested fix · Regression test to add · Fail-before/pass-after status.
A finding without a reproduction and a regression test is not yet resolved. The
fail-before/pass-after status is what proves the fix actually addresses the bug
(not just that a test now passes). This keeps review.security_probe_baseline and
any code review concrete.
RESOLVED requires BOTH transitions, not one. The new test must FAIL before the
fix and PASS after (FAIL_TO_PASS — the fix is real), AND the affected suite or
package must PASS both before AND after the change (PASS_TO_PASS — nothing
regressed). A fix that makes its own test pass while quietly breaking a sibling
test is NOT resolved. Scope the regression-preservation check to the affected
suite/package, not the whole repo, so it stays right-sized.
Then do a VARIANT SWEEP: a real bug usually has SIBLINGS — the same mistake
pattern (the same unsafe call, the same missing check) recurs elsewhere, and the
gate caught one instance, not the class. Search for the other instances and fix
them too. Where the pattern is mechanically detectable, prefer authoring a
DURABLE DETECTOR (a lint / grep / semgrep-style rule) over a single test: the
rule IS the regression test and catches every future reintroduction everywhere,
not just the one spot you happened to find.
Make sure the new test has TEETH, not just green: line coverage proves a line ran,
not that a test would catch a bug. Where it matters, run a mutation pass on the
changed code (`wf mutate <file> --test <cmd>`) — a SURVIVING mutant (tests still
pass with an operator flipped) is objective proof the test is tautological; fix it.

# Rookie-mistake checklist

Look for these in the code area each item names.

- **Protected routes and actions must enforce authentication and authorization.** _(area: security)_ Verify every protected route/handler/action enforces authentication AND the correct per-resource authorization; flag UI-only gating and authentication-without-authorization.  <!-- rule:rookie.no_missing_auth_check severity:critical review -->
- **Never build queries by string concatenation — parameterize them.** _(area: security)_ Flag any query assembled by string concatenation/interpolation of request-derived values; confirm parameterized queries, bound parameters, or a vetted ORM/query builder.  <!-- rule:rookie.no_sql_injection severity:critical review -->
- **Validate user-facing inputs before trusting or persisting them.** _(area: backend)_ Confirm inputs crossing a trust boundary (request bodies, params, uploads, external payloads) are validated for type/range/length/shape before use or persistence; flag raw trust.  <!-- rule:rookie.no_missing_input_validation severity:high review -->
- **List endpoints that can grow unbounded must paginate or limit results.** _(area: backend)_ Flag list/query endpoints with no pagination or explicit limit; confirm bounded result sets and the absence of N+1 cascades.  <!-- rule:rookie.no_unbounded_list_endpoint severity:high review -->
- **Don't store sensitive data in localStorage or unflagged cookies.** _(area: frontend)_ Flag tokens, credentials, or sensitive data placed in localStorage or in cookies missing HttpOnly/Secure/SameSite; confirm storage matches the data's sensitivity.  <!-- rule:rookie.no_unsafe_browser_storage severity:high review -->
- **Handle loading, empty, and error states for async operations.** _(area: frontend)_ Confirm async paths handle loading, empty, and error states; flag happy-path-only UIs and unhandled external-call failures.  <!-- rule:rookie.no_missing_error_state severity:medium review -->
