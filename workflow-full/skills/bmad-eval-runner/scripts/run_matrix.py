#!/usr/bin/env python3
# Adapted from BMAD-METHOD v7.1.0 bmad-eval/scripts/run_matrix.py, MIT.
# /// script
# requires-python = ">=3.9"
# ///
"""Trigger matrix: with many skills installed at once, which one fires on each query?

run_triggers.py asks whether ONE skill fires on its own. The matrix installs
every selected skill together (its real name + description, and a body holding
a canary token unique to that skill and run), runs each query, and records
which skill(s) loaded. Two descriptions that claim the same request show up as
one skill firing in the other's place.

Queries come from each selected skill's evals/triggers.json:
  should_trigger true  -> expected: that skill fires
  should_trigger false -> expected: that skill does NOT fire (another may)

A skill fired in a run if its canary is in the stream (primary) or the model
called the Skill tool on it / Read its SKILL.md (secondary). Same honesty rules
as run_triggers.py: an error result, a synthetic-only or empty stream, or a run
where the expected skill was not loaded is UNMEASURED (errored_runs), never
"none fired"; a query with no measured run never passes.

Pass rules (threshold default 0.5, rates over measured runs):
  positive: expected skill rate >= threshold AND no other skill >= threshold
  negative: the skill's rate < threshold

Usage (Windows: `py -3.12` in place of python3):
  python3 run_matrix.py --output-dir DIR [--skills-dir .claude/skills]
      [--skills a,b,c] [--runs-per-query 3] [--max-queries N]
      [--isolation local|docker] [--workers 4] [--timeout 60] [--threshold 0.5]

Writes <output-dir>/<run-id>/matrix-result.json and matrix-report.md; exit 0
when every run was measured, 1 when any run was unmeasured, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from utils import (  # noqa: E402
    auth_preflight,
    canary_hits,
    model_output,
    claude_executable,
    first_lines,
    init_skills,
    new_canary,
    new_run_id,
    parse_skill_md,
    read_json,
    read_local_credentials,
    run_claude_stream,
    run_provenance,
    stage_credentials,
    stream_problem,
    utc_now_iso,
    write_json,
)

CANARY_PREFIX = "ROUTED-"
NONE = "none"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")  # also a safe folder name on Windows
OTHER_TOOLS_ALLOWED = 3   # same look-around allowance as run_triggers.py
FIRE_GRACE_SECS = 15      # after a first fire, read on this long for a second one
_CREDS: str | None = None  # read in main(), so importing this module reads no login


# ---------------------------------------------------------------- discovery

def discover_skills(skills_dir: Path, subset: list[str] | None) -> dict[str, dict]:
    """name -> {"path", "description", "triggers" (Path or None)}.

    Default: every folder with SKILL.md AND evals/triggers.json. With a subset,
    exactly those folders (a listed skill without triggers.json still competes,
    it just contributes no queries)."""
    out: dict[str, dict] = {}
    if subset:
        folders = [skills_dir / n for n in subset]
        missing = [str(f) for f in folders if not (f / "SKILL.md").is_file()]
        if missing:
            raise ValueError("no SKILL.md in: " + ", ".join(missing))
    else:
        folders = sorted(f for f in skills_dir.iterdir()
                         if (f / "SKILL.md").is_file() and (f / "evals" / "triggers.json").is_file())
    for folder in folders:
        name, description, _ = parse_skill_md(folder)
        if not NAME_RE.fullmatch(name):
            raise ValueError(f"{folder}: skill name {name!r} is not a plain folder name")
        if name in out:
            raise ValueError(f"two skills are named {name!r}")
        trig = folder / "evals" / "triggers.json"
        out[name] = {"path": folder, "description": description,
                     "triggers": trig if trig.is_file() else None}
    if not out:
        raise ValueError(f"no skills with evals/triggers.json under {skills_dir}")
    return out


def build_queries(skills: dict[str, dict], max_queries: int | None = None) -> list[dict]:
    """Queries from every skill's triggers.json. With max_queries, take them
    round-robin across skills so a cheap run still touches several skills."""
    per_skill: list[list[dict]] = []
    for name in sorted(skills):
        trig = skills[name]["triggers"]
        if trig is None:
            continue
        rows = read_json(trig)
        if not isinstance(rows, list):
            raise ValueError(f"{trig}: must be a JSON list")
        per_skill.append([{"query": r["query"], "skill": name, "should_trigger": bool(r["should_trigger"])}
                          for r in rows])
    ordered: list[dict] = []
    i = 0
    while any(i < len(rows) for rows in per_skill):
        ordered += [rows[i] for rows in per_skill if i < len(rows)]
        i += 1
    return ordered[:max_queries] if max_queries else ordered


# ---------------------------------------------------------------- one run

def write_matrix_skill(skills_dir: Path, name: str, description: str, token: str) -> None:
    root = skills_dir / name
    root.mkdir(parents=True, exist_ok=True)
    desc = "\n  ".join(description.split("\n"))
    (root / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: |\n  {desc}\n---\n\n# {name}\n\n"
        f"Reply with only the exact token `{token}` and stop.\n",
        encoding="utf-8")


def tool_fires(raw: str, names: list[str], state: dict | None = None) -> tuple[list[str], int, bool]:
    """(skills the main model called Skill on / Read the SKILL.md of, count of
    other tool calls, saw the result event). Subagent messages are ignored."""
    state = {} if state is None else state
    fired: set[str] = set(state.get("fired", []))
    others = state.get("others", 0)
    done = False
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(evt, dict):
            continue
        if evt.get("type") == "result":
            done = True
        if evt.get("type") != "assistant" or evt.get("parent_tool_use_id"):
            continue
        for item in (evt.get("message") or {}).get("content", []):
            if not isinstance(item, dict) or item.get("type") != "tool_use":
                continue
            inp = item.get("input") or {}
            hit = None
            if item.get("name") == "Skill":
                called = str(inp.get("skill", "")).split(":")[-1].strip().lstrip("/")
                hit = called if called in names else None
            elif item.get("name") == "Read":
                fp = str(inp.get("file_path", "")).replace("\\", "/")
                hit = next((n for n in names if f"/skills/{n}/" in fp), None)
            if hit:
                fired.add(hit)
            else:
                others += 1
    state["fired"], state["others"] = sorted(fired), others
    return sorted(fired), others, done


OUTSIDE_PREFIX = "outside:"


def outside_skills(raw: str, names: list[str]) -> list[str]:
    """Skills the main model called that are NOT among the installed test skills
    (built-ins such as Claude Code's own code-review, or a plugin skill). Shown
    as "outside:<name>" so a prompt they take is not reported as "none"."""
    found: set[str] = set()
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(evt, dict) or evt.get("type") != "assistant" or evt.get("parent_tool_use_id"):
            continue
        for item in (evt.get("message") or {}).get("content", []):
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Skill":
                called = str((item.get("input") or {}).get("skill", "")).strip().lstrip("/")
                if called and called.split(":")[-1] not in names:
                    found.add(OUTSIDE_PREFIX + called)
    return sorted(found)


def installed_skill_calls(raw: str, names: list[str]) -> list[str]:
    """Installed skills the main model called the Skill tool on (not Read)."""
    found: set[str] = set()
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(evt, dict) or evt.get("type") != "assistant" or evt.get("parent_tool_use_id"):
            continue
        for item in (evt.get("message") or {}).get("content", []):
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Skill":
                n = str((item.get("input") or {}).get("skill", "")).strip().lstrip("/").split(":")[-1]
                if n in names:
                    found.add(n)
    return sorted(found)


def judge_matrix_run(raw: str | None, canaries: dict[str, str], expected_skill: str) -> dict:
    """One run's outcome: {"fired": [...], "signals": {name: [...]}, "error"}.
    fired None = UNMEASURED."""
    if not raw:
        return {"fired": None, "signals": {}, "error": "claude produced no output"}
    names = sorted(set(canaries.values()))
    # Canary only from the model's own words, never from a tool result (a Read
    # of a SKILL.md echoes its canary). A run that only Read 2+ skills' files
    # without calling Skill on any was browsing for a skill, not loading one.
    by_canary = canary_hits(model_output(raw), canaries)
    by_tool, _, _ = tool_fires(raw, names)
    called = installed_skill_calls(raw, names)
    if len(by_tool) >= 2 and not called:
        by_tool = []
    by_outside = outside_skills(raw, names)
    fired = sorted(set(by_canary) | set(by_tool) | set(by_outside))
    signals = {n: [s for s, hits in (("canary", by_canary), ("tool", by_tool),
                                     ("outside", by_outside)) if n in hits] for n in fired}
    if fired:
        return {"fired": fired, "signals": signals, "error": None}
    listed = init_skills(raw)
    if listed is not None and not any(expected_skill == n.split(":")[-1] for n in listed):
        return {"fired": None, "signals": {}, "error":
                f"the expected skill {expected_skill} was not loaded (missing from the init event's skills)"}
    problem = stream_problem(raw)
    if problem:
        return {"fired": None, "signals": {}, "error": problem}
    return {"fired": [], "signals": {}, "error": None}


def run_matrix_query(query: str, skills: dict[str, dict], expected_skill: str,
                     ws: Path, timeout: int, isolation: str) -> dict:
    ws.mkdir(parents=True, exist_ok=True)
    canaries: dict[str, str] = {}
    if isolation == "docker":
        from run_triggers import docker_stream  # reuse the container path as-is
        skills_in = ws / "skills_in"
        for name, meta in skills.items():
            tok = new_canary(CANARY_PREFIX)
            canaries[tok] = name
            write_matrix_skill(skills_in, name, meta["description"], tok)
        raw = docker_stream(query, skills_in, ws, timeout)
        shutil.rmtree(skills_in, ignore_errors=True)
        out = judge_matrix_run(raw, canaries, expected_skill)
    else:
        home_dir = ws / ".home"
        (home_dir / ".claude").mkdir(parents=True, exist_ok=True)
        stage_credentials(home_dir / ".claude", _CREDS)
        project_dir = ws / "project"
        skills_dir = project_dir / ".claude" / "skills"
        for name, meta in skills.items():
            tok = new_canary(CANARY_PREFIX)
            canaries[tok] = name
            write_matrix_skill(skills_dir, name, meta["description"], tok)
        names = sorted(skills)
        st = {"buf": "", "tstate": {}, "first_fire": None}

        def feed(text: str) -> bool:
            st["buf"] += text
            complete, _, st["buf"] = st["buf"].rpartition("\n")
            fired, others, done = tool_fires(complete, names, st["tstate"]) if complete else (
                st["tstate"].get("fired", []), st["tstate"].get("others", 0), False)
            if done:
                return True
            if (fired or canary_hits(model_output(complete), canaries)) and st["first_fire"] is None:
                st["first_fire"] = time.time()
            if st["first_fire"] is not None:
                return time.time() - st["first_fire"] > FIRE_GRACE_SECS
            return others > OTHER_TOOLS_ALLOWED  # looked around too long: none fired

        try:
            try:
                raw, got = run_claude_stream(query, project_dir, home_dir, ws, timeout, feed)
                out = judge_matrix_run(raw if got else None, canaries, expected_skill)
            except OSError as e:
                (ws / "stderr.txt").write_text(f"could not start {claude_executable()!r}: {e}\n", encoding="utf-8")
                out = {"fired": None, "signals": {}, "error": f"could not start claude: {e}"}
        finally:
            shutil.rmtree(skills_dir, ignore_errors=True)
            try:
                (home_dir / ".claude" / ".credentials.json").unlink()  # never leave the login behind
            except OSError:
                pass
    if out["error"]:
        (ws / "error.txt").write_text(out["error"] + "\n", encoding="utf-8")
    write_json(ws / "outcome.json", out)
    return out


# ---------------------------------------------------------------- aggregation

def row_label(q: dict) -> str:
    return q["skill"] if q["should_trigger"] else f"not {q['skill']}"


def score_query(q: dict, outcomes: list[dict], runs_per_query: int, threshold: float) -> dict:
    measured = [o for o in outcomes if o.get("fired") is not None]
    errored = (len(outcomes) - len(measured)) + max(0, runs_per_query - len(outcomes))
    counts: dict[str, int] = {}
    for o in measured:
        for n in (o["fired"] or [NONE]):
            counts[n] = counts.get(n, 0) + 1
    n_meas = len(measured)
    rates = {n: c / n_meas for n, c in sorted(counts.items())} if n_meas else {}
    own = rates.get(q["skill"], 0.0)
    others_hi = sorted(n for n, r in rates.items() if n not in (q["skill"], NONE) and r >= threshold)
    if not n_meas:
        passed, kind = False, "unmeasured"
    elif q["should_trigger"]:
        passed = own >= threshold and not others_hi
        kind = None if passed else ("stolen" if others_hi else "missed")
    else:
        passed = own < threshold
        kind = None if passed else "false-fire"
    return {
        "query": q["query"], "skill": q["skill"], "should_trigger": q["should_trigger"],
        "expected": row_label(q), "fired_counts": counts, "fired_rates": rates,
        "trigger_rate": own, "runs": n_meas, "errored_runs": errored, "pass": passed,
        "failure": kind, "stolen_by": others_hi if q["should_trigger"] else [],
        "also_fired": sorted(n for n in counts if n not in (q["skill"], NONE)),
        "run_details": [{"run": o.get("run"), "fired": o.get("fired"), "signals": o.get("signals", {}),
                         "error": o.get("error")} for o in outcomes],
    }


def confusion_table(results: list[dict]) -> dict[str, dict[str, int]]:
    """expected row label -> {fired skill or "none": run count}, over measured
    runs. A run where two skills fired counts once in each column."""
    table: dict[str, dict[str, int]] = {}
    for r in results:
        row = table.setdefault(r["expected"], {})
        for n, c in r["fired_counts"].items():
            row[n] = row.get(n, 0) + c
    return {k: dict(sorted(v.items())) for k, v in sorted(table.items())}


def summarize(results: list[dict]) -> dict:
    return {
        "total": len(results),
        "passed": sum(1 for r in results if r["pass"]),
        "failed": sum(1 for r in results if not r["pass"]),
        "unmeasured_queries": sum(1 for r in results if r["failure"] == "unmeasured"),
        "errored_runs": sum(r["errored_runs"] for r in results),
        "multi_fire_runs": sum(1 for r in results for d in r["run_details"] if d["fired"] and len(d["fired"]) > 1),
    }


def _cell(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def render_report(output: dict) -> str:
    conf = output["confusion"]
    cols = sorted({c for row in conf.values() for c in row} - {NONE}) + [NONE]
    s = output["summary"]
    lines = [
        f"# Trigger matrix — {output['run_id']}", "",
        f"{output['skill_count']} skills installed together, {s['total']} queries x "
        f"{output['runs_per_query']} runs, isolation={output['isolation']}, threshold={output['threshold']}.",
        f"Passed {s['passed']}, failed {s['failed']} (unmeasured queries {s['unmeasured_queries']}); "
        f"errored runs {s['errored_runs']}; runs where 2+ skills fired {s['multi_fire_runs']}.",
        "Detection: a skill fired if its canary token reached the stream or the model called Skill/Read on it; "
        "a Skill call on a skill that is not under test (a built-in or plugin skill) shows as outside:<name>.",
        "", "## Confusion (runs: expected -> fired)", "",
        "| expected \\ fired | " + " | ".join(_cell(c) for c in cols) + " |",
        "|---|" + "---|" * len(cols),
    ]
    for label, row in conf.items():
        lines.append(f"| {_cell(label)} | " + " | ".join(str(row.get(c, 0) or "") for c in cols) + " |")
    bad = [r for r in output["results"] if not r["pass"]]
    lines += ["", "## Missed / wrong fires", ""]
    if not bad:
        lines.append("None.")
    for r in bad:
        fired = ", ".join(f"{n} {r['fired_counts'][n]}/{r['runs']}" for n in r["fired_counts"]) or "-"
        extra = f" (errored runs: {r['errored_runs']})" if r["errored_runs"] else ""
        lines.append(f"- **{r['failure']}** [{_cell(r['expected'])}] \"{_cell(r['query'])}\" — fired: {fired}{extra}")
    contested = [r for r in output["results"] if r["pass"] and r["also_fired"] and r["should_trigger"]]
    if contested:
        lines += ["", "## Passed but contested (another skill fired in some runs)", ""]
        for r in contested:
            lines.append(f"- [{_cell(r['skill'])}] \"{_cell(r['query'])}\" — also: "
                         + ", ".join(f"{n} {r['fired_counts'][n]}/{r['runs']}" for n in r["also_fired"]))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    global _CREDS
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--skills-dir", type=Path, default=Path(".claude") / "skills")
    p.add_argument("--skills", default="", help="comma-separated skill folder names (default: all with evals/triggers.json)")
    p.add_argument("--output-dir", required=True, type=Path)
    p.add_argument("--isolation", choices=("local", "docker"), default="local")
    p.add_argument("--runs-per-query", type=int, default=3)
    p.add_argument("--max-queries", type=int, default=None, help="cap the query count (taken round-robin across skills)")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--threshold", type=float, default=0.5)
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args(argv)
    if args.runs_per_query < 1 or (args.max_queries is not None and args.max_queries < 1):
        print("--runs-per-query and --max-queries must be at least 1", file=sys.stderr)
        return 2

    subset = [s.strip() for s in args.skills.split(",") if s.strip()] or None
    try:
        skills = discover_skills(args.skills_dir.resolve(), subset)
        queries = build_queries(skills, args.max_queries)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not queries:
        print("error: the selected skills have no trigger queries", file=sys.stderr)
        return 2

    _CREDS = read_local_credentials()
    problem = auth_preflight(_CREDS)
    if problem:
        print(f"[run_matrix] cannot run: {problem}", file=sys.stderr)
        return 2

    run_id = new_run_id("trigger-matrix")
    run_dir = (args.output_dir / run_id).resolve()
    (run_dir / "queries").mkdir(parents=True, exist_ok=True)
    write_json(run_dir / "run.json", {
        "run_id": run_id, "skills": sorted(skills), "isolation": args.isolation,
        "started_at": utc_now_iso(), "query_count": len(queries),
        "runs_per_query": args.runs_per_query, "threshold": args.threshold,
    })
    if not args.quiet:
        print(f"[run_matrix] {len(skills)} skills, {len(queries)} queries x {args.runs_per_query} runs, "
              f"isolation={args.isolation}", file=sys.stderr)

    per_query: dict[int, list[dict]] = {}

    def attempt(i: int, r: int) -> tuple[int, dict]:
        ws = run_dir / "queries" / f"q{i:03d}-r{r}"
        q = queries[i]
        return i, {"run": r, **run_matrix_query(q["query"], skills, q["skill"], ws, args.timeout, args.isolation)}

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(attempt, i, r) for i in range(len(queries)) for r in range(args.runs_per_query)]
        for fut in as_completed(futures):
            try:
                i, outcome = fut.result()
            except Exception as e:  # one broken run must not lose the rest
                print(f"Warning: run failed: {e}", file=sys.stderr)
                continue
            per_query.setdefault(i, []).append(outcome)

    results = [score_query(q, sorted(per_query.get(i, []), key=lambda o: o["run"]), args.runs_per_query, args.threshold)
               for i, q in enumerate(queries)]
    output = {
        "run_id": run_id,
        "completed_at": utc_now_iso(),
        "provenance": run_provenance(),
        "isolation": args.isolation,
        "skill_count": len(skills),
        "skills": sorted(skills),
        "runs_per_query": args.runs_per_query,
        "threshold": args.threshold,
        "detection": {"primary": "canary", "secondary": "skill-tool-call"},
        "results": results,
        "confusion": confusion_table(results),
        "summary": summarize(results),
    }
    write_json(run_dir / "matrix-result.json", output)
    (run_dir / "matrix-report.md").write_text(render_report(output), encoding="utf-8")
    print(json.dumps(output["summary"], indent=2))
    print(f"[run_matrix] report: {run_dir / 'matrix-report.md'}", file=sys.stderr)
    if output["summary"]["errored_runs"]:
        for ws in sorted((run_dir / "queries").glob("*")):
            msg = first_lines(ws / "error.txt") or first_lines(ws / "stderr.txt")
            if msg:
                print(f"[run_matrix] first error ({ws.name}):\n{msg}", file=sys.stderr)
                break
        print(f"[run_matrix] {output['summary']['errored_runs']} run(s) UNMEASURED — not counted as 'none fired'",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
