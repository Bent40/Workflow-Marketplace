#!/usr/bin/env python3
"""check_prior_knowledge.py — output checker + teach-state helper for the
research skills' mandatory Prior Knowledge section (see ../prior-knowledge.md).

  check FILE...        fail (exit 1) unless every FILE ends with a complete
                       "## What you need to know to run this with me" section:
                       Tier 1 (3-7 concepts, each with What it is / Why it
                       matters here / Where), Tier 2 (>=1 claim, each with
                       Claim / Rests on / Check it yourself / Confidence /
                       Wrong if, plus Inputs when it rests on a calculation),
                       optional Tier 3 (one line per topic), no placeholders.
  taught --dir DIR     list concepts already taught (prior-knowledge-taught.json).
  record --dir DIR ... append one taught item to that state file.
  --selftest           built-in fixtures (wired into wf-doctor).

Stdlib only, so it runs wherever the skill is installed (including a public
plugin install with no PyYAML).

Exit codes: 0 ok; 1 check failed; 2 usage / unreadable input.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys
import tempfile
from pathlib import Path

SECTION_TITLE = "What you need to know to run this with me"
STATE_FILE = "prior-knowledge-taught.json"
TIER1_MIN, TIER1_MAX = 3, 7

H2_RE = re.compile(r"^##\s+(.*?)\s*#*\s*$")
H3_RE = re.compile(r"^###\s+(.*?)\s*#*\s*$")
ITEM_RE = re.compile(r"^(?:\d+[.)]|[-*+])\s+\S")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
# Unfilled template text: <Concept>, <one plain sentence ...>, TODO, TBD, [...]
PLACEHOLDER_RE = re.compile(
    r"<(?!/?(?:details|summary|br|sub|sup|b|i|em|strong|code|a|kbd)\b)[A-Za-z][^<>\n]*>"
    r"|\bTODO\b|\bTBD\b|\[\.\.\.\]|\[…\]")
CALC_RE = re.compile(
    r"calculat|arithmetic|formula|computed|derived|estimate|power analysis|"
    r"sample[- ]size|projection|extrapolat", re.I)
CONFIDENCE_RE = re.compile(r"^(high|medium|low)\b", re.I)

TIER1_LABELS = ("What it is", "Why it matters here", "Where")
TIER2_LABELS = ("Claim", "Rests on", "Check it yourself", "Confidence", "Wrong if")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def _strip_frontmatter_and_fences(text: str) -> list[str]:
    # HTML comments (e.g. the template's reminder block) are not content; keep
    # line numbering stable by replacing each with the same number of newlines.
    text = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                lines = [""] * (i + 1) + lines[i + 1:]
                break
    out, in_fence = [], False
    for ln in lines:
        if FENCE_RE.match(ln):
            in_fence = not in_fence
            out.append("")
            continue
        out.append("" if in_fence else ln)
    return out


def _items(lines: list[str]) -> list[list[str]]:
    """Top-level list items. An item continues over indented or blank lines and
    ends at the next top-level item or at unindented non-list text."""
    items: list[list[str]] = []
    cur: list[str] | None = None
    for ln in lines:
        if ITEM_RE.match(ln):
            cur = [ln]
            items.append(cur)
        elif cur is not None and (not ln.strip() or ln[:1] in (" ", "\t")):
            cur.append(ln)
        else:
            cur = None
    for it in items:
        while it and not it[-1].strip():
            it.pop()
    return items


def _label(block: str, label: str) -> str | None:
    flat = block.replace("**", "").replace("__", "")
    m = re.search(re.escape(label) + r"[^:\n]{0,30}:[ \t]*([^\n]*)", flat, re.I)
    if not m:
        return None
    return m.group(1).strip()


# --------------------------------------------------------------------------- #
# Calculation block (Tier 2 claims that rest on a formula or calculation)
# --------------------------------------------------------------------------- #
PROVENANCE_RE = re.compile(
    r"^(your decision|measured|assumed[- ]guess|field convention|lookup, from \S.*)$", re.I)
LOOKUP_SYMBOL_RE = re.compile(r"^(z|t|χ²|chi)([₀-₉_\s(]|$)", re.I)
LOOKUP_WORDS_RE = re.compile(r"z[- ]?score|critical value|quantile|t[- ]?value", re.I)
CONTROLS = "(controls result)"


def _field(lines: list[str], label: str) -> str | None:
    """A label's value plus its deeper-indented continuation lines."""
    for i, ln in enumerate(lines):
        flat = ln.replace("**", "")
        m = re.match(r"^(\s*)[-*+]?\s*" + re.escape(label) + r"[^:\n]{0,30}:[ \t]*(.*)$", flat, re.I)
        if not m:
            continue
        ind = len(m.group(1))
        out = [m.group(2).strip()]
        for nxt in lines[i + 1:]:
            if not nxt.strip():
                out.append("")
                continue
            if len(nxt) - len(nxt.lstrip()) <= ind:
                break
            out.append(nxt.strip())
        return "\n".join(out).strip()
    return None


def _table(lines: list[str]) -> tuple[list[str], list[list[str]]] | None:
    rows = [l.strip() for l in lines if l.strip().startswith("|")]
    if len(rows) < 3:
        return None
    cells = [[c.strip() for c in r.strip("|").split("|")] for r in rows]
    if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells[1]):
        return None
    return [h.lower() for h in cells[0]], cells[2:]


def check_calculation(item: list[str]) -> list[str]:
    errs: list[str] = []
    words = _field(item, "Formula in words")
    if not words:
        errs.append('rests on a calculation: missing "Formula in words:" (the formula read as a sentence)')
    tbl = _table(item)
    first_table = next((i for i, l in enumerate(item) if l.strip().startswith("|")), None)
    words_at = next((i for i, l in enumerate(item) if "formula in words" in l.lower()), None)
    if tbl is None:
        errs.append('rests on a calculation: "Inputs:" must be a table '
                    "(Symbol | Value | What it is in this project | Provenance)")
    else:
        head, rows = tbl
        need = {"symbol": "symbol", "value": "value", "project": "what it is in this project",
                "provenance": "provenance"}
        col = {}
        for key, name in need.items():
            idx = next((i for i, h in enumerate(head) if key in h), None)
            if idx is None:
                errs.append(f'inputs table: missing column "{name}"')
            col[key] = idx
        if words_at is not None and first_table is not None and words_at > first_table:
            errs.append('"Formula in words" must come before the inputs table')
        if not rows:
            errs.append("inputs table has no rows")
        if None not in col.values():
            controls = 0
            assumed: list[str] = []
            for r in rows:
                r = r + [""] * (len(head) - len(r))
                sym = r[col["symbol"]].replace("**", "")
                if CONTROLS in sym.lower() or any(CONTROLS in c.lower().replace("**", "") for c in r):
                    controls += 1
                sym_clean = sym.replace(CONTROLS, "").strip() or "?"
                prov = r[col["provenance"]].replace("**", "").strip()
                for key in ("value", "project"):
                    if not r[col[key]].strip():
                        errs.append(f"inputs table: {sym_clean}: empty {need[key]!r} cell")
                if not PROVENANCE_RE.match(prov):
                    errs.append(f"inputs table: {sym_clean}: provenance {prov!r} is not one of "
                                "your decision / measured / assumed-guess / field convention / lookup, from X")
                looks_lookup = LOOKUP_SYMBOL_RE.search(sym_clean) or LOOKUP_WORDS_RE.search(r[col["project"]])
                if looks_lookup and not prov.lower().startswith("lookup"):
                    errs.append(f'inputs table: {sym_clean} looks like a lookup value (z/critical value); '
                                f'write its provenance as "lookup, from ..." not {prov!r}')
                if prov.lower().startswith("assumed"):
                    assumed.append(sym_clean)
            if controls != 1:
                errs.append(f'inputs table: mark exactly one input "{CONTROLS}" (found {controls})')
            if assumed:
                meas = _field(item, "To measure") or ""
                if not meas:
                    errs.append('assumed-guess inputs need a "To measure assumed inputs:" line '
                                "(the step that would measure each, and whether it blocks a decision)")
                else:
                    for a in assumed:
                        if a.lower() not in meas.lower():
                            errs.append(f'"To measure" does not cover assumed input {a}')
                    if "block" not in meas.lower():
                        errs.append('"To measure" must say whether the step blocks a decision')
    sens = _field(item, "Sensitivity")
    if not sens:
        errs.append('rests on a calculation: missing "Sensitivity:" '
                    "(which input, if wrong, moves the answer most, and by how much)")
    elif len([l for l in sens.splitlines() if l.strip()]) > 1:
        errs.append('"Sensitivity:" must be one line')
    return errs


def check_text(text: str) -> list[str]:
    """Return a list of problems (empty = pass)."""
    errs: list[str] = []
    lines = _strip_frontmatter_and_fences(text)
    h2 = [(i, H2_RE.match(l).group(1)) for i, l in enumerate(lines) if H2_RE.match(l)]
    hits = [i for i, t in h2 if t.strip().lower() == SECTION_TITLE.lower()]
    if not hits:
        return [f'missing section "## {SECTION_TITLE}"']
    if len(hits) > 1:
        errs.append(f'section "## {SECTION_TITLE}" appears {len(hits)} times; keep one')
    start = hits[-1]
    later = [t for i, t in h2 if i > start]
    if later:
        errs.append(f'section must be the last "##" section; found after it: {later[0]!r}')
        end = next(i for i, _ in h2 if i > start)
    else:
        end = len(lines)
    body = lines[start + 1:end]

    # Split into tiers by ### headings.
    tiers: dict[int, list[str]] = {}
    order: list[int] = []
    cur_tier: int | None = None
    for ln in body:
        m = H3_RE.match(ln)
        if m:
            t = re.match(r"tier\s*([123])\b", m.group(1).strip(), re.I)
            cur_tier = int(t.group(1)) if t else None
            if cur_tier is not None:
                if cur_tier in tiers:
                    errs.append(f"Tier {cur_tier} heading appears more than once")
                tiers[cur_tier] = []
                order.append(cur_tier)
            continue
        if cur_tier is not None:
            tiers[cur_tier].append(ln)
    if order != sorted(order):
        errs.append(f"tiers out of order: {order} (expected 1, 2, then optional 3)")

    # Tier 1 — to supervise
    if 1 not in tiers:
        errs.append('missing "### Tier 1 — To supervise"')
    else:
        items = _items(tiers[1])
        if not TIER1_MIN <= len(items) <= TIER1_MAX:
            errs.append(f"Tier 1 needs {TIER1_MIN}-{TIER1_MAX} concepts; found {len(items)}")
        for n, it in enumerate(items, 1):
            block = "\n".join(it)
            for lab in TIER1_LABELS:
                if not _label(block, lab):
                    errs.append(f'Tier 1 #{n}: missing or empty "{lab}:"')

    # Tier 2 — to audit
    if 2 not in tiers:
        errs.append('missing "### Tier 2 — To audit"')
    else:
        items = _items(tiers[2])
        if not items:
            errs.append("Tier 2 lists no load-bearing claims (needs at least one)")
        for n, it in enumerate(items, 1):
            block = "\n".join(it)
            for lab in TIER2_LABELS:
                if not _label(block, lab):
                    errs.append(f'Tier 2 #{n}: missing or empty "{lab}:"')
            conf = _label(block, "Confidence")
            if conf and not CONFIDENCE_RE.match(conf):
                errs.append(f'Tier 2 #{n}: Confidence must start with high, medium or low (got {conf[:30]!r})')
            rests = _label(block, "Rests on") or ""
            if CALC_RE.search(rests) or _label(block, "Formula") is not None:
                errs.extend(f"Tier 2 #{n}: {e}" for e in check_calculation(it))

    # Tier 3 — optional, one line each
    if 3 in tiers:
        for n, it in enumerate(_items(tiers[3]), 1):
            if len([l for l in it if l.strip()]) > 1:
                errs.append(f"Tier 3 #{n}: name the topic in one line; don't explain it")

    section_text = "\n".join(body)
    ph = PLACEHOLDER_RE.search(section_text)
    if ph:
        errs.append(f"unfilled placeholder in section: {ph.group(0)[:60]!r}")
    return errs


# --------------------------------------------------------------------------- #
# Teach state
# --------------------------------------------------------------------------- #
def _state_path(d: Path) -> Path:
    return d / STATE_FILE


def load_state(d: Path) -> dict:
    p = _state_path(d)
    if not p.is_file():
        return {"version": 1, "taught": []}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("taught"), list):
        raise ValueError(f"{p}: expected {{'version': 1, 'taught': [...]}}")
    return data


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def is_taught(state: dict, concept: str) -> dict | None:
    want = _norm(concept)
    for e in state["taught"]:
        names = [e.get("concept", "")] + list(e.get("aliases", []))
        if any(_norm(n) == want for n in names if n):
            return e
    return None


def record(d: Path, concept: str, doc: str, item: str, explainer: str,
           aliases: list[str], today: str | None = None) -> dict:
    state = load_state(d)
    entry = {
        "concept": concept,
        "aliases": aliases,
        "taught_on": today or _dt.date.today().isoformat(),
        "source_doc": doc,
        "item": item,
        "explainer": explainer,
    }
    state["taught"].append(entry)
    d.mkdir(parents=True, exist_ok=True)
    _state_path(d).write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return entry


# --------------------------------------------------------------------------- #
# Selftest
# --------------------------------------------------------------------------- #
GOOD = f"""---
title: x
---
# Report

## Findings
Some text.

## {SECTION_TITLE}

### Tier 1 — To supervise

1. **Statistical power** (the field calls this "power")
   - **What it is:** the chance the test notices a real difference of the size you care about.
   - **Why it matters here:** it sets how many tasks the protocol needs.
   - **Where:** §3, sample-size table.
2. **Paired design**
   - **What it is:** both variants run on the same task, so task difficulty cancels out.
   - **Why it matters here:** it is why the protocol needs fewer tasks.
   - **Where:** §2.
3. **Effect size**
   - **What it is:** how big a difference you are trying to detect.
   - **Why it matters here:** the 5-point target drives the task count.
   - **Where:** §3.

### Tier 2 — To audit

1. **Claim:** "~650 paired tasks give 80% power at 5pp" (§3)
   - **Rests on:** a power calculation for paired proportions.
   - **Formula in words:** tasks needed = (false-alarm margin + miss margin)² × disagreement rate ÷ difference².
   - **Formula:** n ≈ (z₁₋α/₂ + z₁₋β)² × p_d ÷ δ²
   - **Inputs:**

     | Symbol | Value | What it is in this project | Provenance |
     |---|---|---|---|
     | δ **(controls result)** | 0.05 | smallest improvement worth acting on | your decision |
     | α | 0.05 | accepted false-alarm rate | field convention |
     | z₁₋α/₂ | 1.96 | false-alarm margin | lookup, from α |
     | z₁₋β | 0.84 | miss margin | lookup, from power |
     | p_d | 0.21 | share of tasks where exactly one variant succeeds | assumed-guess |

   - **Sensitivity:** p_d at 0.30 instead of 0.21 raises tasks needed ~43%.
   - **To measure assumed inputs:** p_d — run 50 tasks through both variants; blocks the eval budget.
   - **Check it yourself (<15 min):** redo it in a free online McNemar sample-size calculator.
   - **Confidence:** medium — the discordant rate is a guess.
   - **Wrong if:** discordance is much higher than 0.3; then more tasks are needed.

### Tier 3 — To go deep (optional)

- Sequential testing — needed only to stop the eval early.

Ask me to teach any item above.
"""


def selftest() -> int:
    fails: list[str] = []
    ran = [0]

    def expect(name: str, text: str, want_ok: bool, needle: str = "") -> None:
        ran[0] += 1
        errs = check_text(text)
        ok = not errs
        if ok != want_ok or (needle and not any(needle in e for e in errs)):
            fails.append(f"{name}: ok={ok} errs={errs}")

    expect("good", GOOD, True)
    expect("missing", "# R\n\n## Findings\nx\n", False, "missing section")
    expect("not-last", GOOD + "\n## Appendix\nx\n", False, "last")
    expect("tier1-too-few", re.sub(r"2\. \*\*Paired design\*\*.*?(?=### Tier 2)", "", GOOD, flags=re.S),
           False, "Tier 1 needs")
    expect("tier1-label", GOOD.replace("   - **Where:** §2.\n", ""), False, 'Tier 1 #2: missing or empty "Where:"')
    expect("tier2-missing", re.sub(r"### Tier 2.*?(?=### Tier 3)", "", GOOD, flags=re.S), False, "Tier 2")
    expect("calc-no-table", re.sub(r"\n     \|.*", "", GOOD), False, "must be a table")
    expect("calc-no-words", GOOD.replace("   - **Formula in words:** tasks needed = (false-alarm margin + miss margin)² × disagreement rate ÷ difference².\n", ""),
           False, "Formula in words")
    expect("calc-words-after-table", GOOD.replace("   - **Formula in words:** tasks needed = (false-alarm margin + miss margin)² × disagreement rate ÷ difference².\n", "").replace(
        "   - **Sensitivity:**", "   - **Formula in words:** tasks needed = margins squared times p_d over delta squared.\n   - **Sensitivity:**"),
           False, "before the inputs table")
    expect("lookup-as-choice", GOOD.replace("| 1.96 | false-alarm margin | lookup, from α |", "| 1.96 | false-alarm margin | your decision |"),
           False, "looks like a lookup value")
    expect("bad-provenance", GOOD.replace("| 0.05 | accepted false-alarm rate | field convention |", "| 0.05 | accepted false-alarm rate | standard |"),
           False, "provenance")
    expect("no-controls", GOOD.replace(" **(controls result)**", ""), False, "exactly one input")
    expect("two-controls", GOOD.replace("| α | 0.05 |", "| α **(controls result)** | 0.05 |"), False, "found 2")
    expect("no-sensitivity", GOOD.replace("   - **Sensitivity:** p_d at 0.30 instead of 0.21 raises tasks needed ~43%.\n", ""),
           False, "Sensitivity")
    expect("assumed-unmeasured", GOOD.replace("   - **To measure assumed inputs:** p_d — run 50 tasks through both variants; blocks the eval budget.\n", ""),
           False, "To measure")
    expect("measure-no-block", GOOD.replace("; blocks the eval budget.", "."), False, "blocks a decision")
    expect("measured-needs-no-step", GOOD.replace("| assumed-guess |", "| measured |").replace(
        "   - **To measure assumed inputs:** p_d — run 50 tasks through both variants; blocks the eval budget.\n", ""), True)
    expect("confidence-word", GOOD.replace("**Confidence:** medium", "**Confidence:** fairly sure"), False, "Confidence must")
    expect("placeholder", GOOD.replace("the chance the test", "<one plain sentence> the chance"), False, "placeholder")
    expect("tier3-long", GOOD.replace("- Sequential testing — needed only to stop the eval early.",
                                      "- Sequential testing\n  explained at length here."), False, "Tier 3 #1")
    expect("no-tier3-ok", re.sub(r"### Tier 3.*?(?=Ask me)", "", GOOD, flags=re.S), True)
    expect("fenced-example-ignored", "# R\n```\n## " + SECTION_TITLE + "\n```\n", False, "missing section")
    tmpl_comment = "<!-- REQUIRED LAST SECTION:\n## " + SECTION_TITLE + "\n### Tier 1 -->\n"
    expect("template-comment-ignored", "# R\n" + tmpl_comment, False, "missing section")
    expect("template-comment-plus-real", "# R\n" + tmpl_comment + GOOD, True)
    expect("no-cheap-check-ok", GOOD.replace(
        "redo it in a free online McNemar sample-size calculator.",
        "No cheap check exists; this rests on trusting the cited source."), True)

    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        if load_state(d)["taught"]:
            fails.append("state: empty dir should have no taught items")
        ran[0] += 1
        record(d, "statistical power", "r.md", "Tier 1 #1", "teach/power.md", ["power analysis"], "2026-11-08")
        st = load_state(d)
        if not is_taught(st, "Power Analysis") or is_taught(st, "effect size"):
            fails.append(f"state: alias lookup wrong: {st}")

    for f in fails:
        print(f"  FAIL {f}")
    print(f"check_prior_knowledge selftest: {'FAIL' if fails else 'OK'} ({ran[0] - len(fails)}/{ran[0]})")
    return 1 if fails else 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv == ["--selftest"]:
        return selftest()
    ap = argparse.ArgumentParser(prog="check_prior_knowledge.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate research outputs")
    c.add_argument("files", nargs="+", type=Path)
    t = sub.add_parser("taught", help="list taught items")
    t.add_argument("--dir", type=Path, required=True)
    t.add_argument("--json", action="store_true")
    r = sub.add_parser("record", help="record a taught item")
    r.add_argument("--dir", type=Path, required=True)
    r.add_argument("--concept", required=True)
    r.add_argument("--doc", required=True)
    r.add_argument("--item", required=True)
    r.add_argument("--explainer", required=True)
    r.add_argument("--alias", action="append", default=[])
    a = ap.parse_args(argv)

    if a.cmd == "check":
        bad = 0
        for f in a.files:
            try:
                text = f.read_text(encoding="utf-8")
            except OSError as e:
                print(f"{f}: cannot read ({e})", file=sys.stderr)
                return 2
            errs = check_text(text)
            if errs:
                bad += 1
                print(f"FAIL {f}")
                for e in errs:
                    print(f"  - {e}")
            else:
                print(f"PASS {f}")
        return 1 if bad else 0
    try:
        if a.cmd == "taught":
            st = load_state(a.dir)
            if a.json:
                print(json.dumps(st, indent=2))
            elif not st["taught"]:
                print("nothing taught yet")
            else:
                for e in st["taught"]:
                    al = f" (aka {', '.join(e['aliases'])})" if e.get("aliases") else ""
                    print(f"{e['taught_on']}  {e['concept']}{al}  <- {e['source_doc']} {e['item']}  -> {e['explainer']}")
            return 0
        if a.cmd == "record":
            e = record(a.dir, a.concept, a.doc, a.item, a.explainer, a.alias)
            print(f"recorded: {e['concept']} ({e['taught_on']}) in {_state_path(a.dir)}")
            return 0
    except (ValueError, json.JSONDecodeError) as e:
        print(f"state file error: {e}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
