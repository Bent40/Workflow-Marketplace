#!/usr/bin/env python3
# Canary detection adapted from BMAD-METHOD v7.1.0 bmad-eval/scripts/run_triggers.py, MIT.
# /// script
# requires-python = ">=3.9"
# ///
"""Run trigger evals: does the skill's description fire on each query?

Adapted from Anthropic skill-creator's run_eval.py
(https://github.com/anthropics/skills/tree/main/skills/skill-creator) with two
adaptations:

  1. Isolation. Each query runs in either a fresh Docker container off
     bmad-eval-runner:latest, or a fresh local tmp dir under ~/bmad-evals/<run-id>/
     with HOME overridden to a clean directory. This prevents the host's global
     CLAUDE.md and auto-memory from biasing whether the skill fires.

  2. Output. Results are written to a run folder alongside the artifact eval
     run-folder layout (so triggers and artifacts can share a single report).

Detection (canary primary, tool call secondary). Canary detection adapted from
BMAD-METHOD v7.1.0 bmad-eval/scripts/run_triggers.py, MIT. The synthetic
skill's BODY holds a token unique to that run (never in its name or
description) and tells the model to reply with it; the token in the stream
means the skill was loaded. The older signal, a Skill tool call naming the
synthetic skill (or a Read of its files), still counts: a run is triggered if
either fires, and each run records which one(s) did.

Usage:
  python3 run_triggers.py \\
    --skill-path PATH \\
    --triggers-file PATH/triggers.json \\
    --output-dir PATH \\
    --isolation docker|local \\
    [--workers N] [--runs-per-query N] [--timeout SECS] [--threshold 0.5]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from utils import (  # noqa: E402
    ISOLATION_ENV,
    auth_preflight,
    canary_hits,
    claude_executable,
    first_lines,
    init_skills,
    isolated_env,
    kill_tree,
    new_canary,
    run_claude_stream,
    stream_problem,
    read_local_credentials,
    run_provenance,
    new_run_id,
    parse_skill_md,
    read_json,
    read_macos_keychain_credentials,
    stage_credentials,
    utc_now_iso,
    write_json,
)

DOCKER_IMAGE = "bmad-eval-runner:latest"
_KEYCHAIN_CREDS: str | None = read_local_credentials()


CANARY_PREFIX = "TRIGGER-LOADED-"
# After the tool signal fires, keep reading this long for the canary so the
# run can say which signal(s) saw the load (the body asks for the token and
# to stop, so it normally arrives within a few seconds).
CANARY_GRACE_SECS = 20


def write_synthetic_skill(skills_dir: Path, skill_name: str, description: str, unique_id: str,
                          token: str | None = None) -> tuple[Path, str]:
    """Place a synthetic skill at <skills_dir>/<clean_name>/SKILL.md.

    The Skill tool only fires for entries discovered as actual skills (frontmatter
    `name` + `description` under a `.claude/skills/<name>/SKILL.md`). Slash-commands
    under `.claude/commands/` do not auto-invoke the Skill tool, so the previous
    implementation could never observe a positive trigger. This places the synthetic
    skill where Claude Code looks for skills, with a unique name so the detector
    can disambiguate it from any pre-existing skill of the same display name.
    """
    clean_name = f"{skill_name}-skill-{unique_id}"
    skill_root = skills_dir / clean_name
    skill_root.mkdir(parents=True, exist_ok=True)
    path = skill_root / "SKILL.md"
    indented_desc = "\n  ".join(description.split("\n"))
    path.write_text(
        f"---\n"
        f"name: {clean_name}\n"
        f"description: |\n"
        f"  {indented_desc}\n"
        f"---\n\n"
        f"# {skill_name}\n\n"
        f"This skill handles: {description}\n"
        + (f"\nReply with only the exact token `{token}` and stop.\n" if token else ""),
        encoding="utf-8",
    )
    return path, clean_name


# How many OTHER tool calls the model may make before we call it "not
# triggered". Auto-invocation is usually the first action, but a model may
# look around (Glob, ToolSearch) first; zero tolerance scored those as misses.
OTHER_TOOLS_ALLOWED = 3


def parse_stream_for_trigger(buffer: str, clean_name: str,
                             state: dict | None = None,
                             token: str | None = None) -> tuple[bool | None, str]:
    """Return (triggered_or_none, leftover_buffer). None means undecided yet.

    Reads whole `assistant` events (each carries complete tool_use blocks), so
    nothing depends on partial-message deltas or on state lost between pipe
    chunks; `state` carries the other-tool count across calls.
      * Skill naming the synthetic skill, or Read of its files      -> True
      * Skill on a different skill                                  -> False
      * more than OTHER_TOOLS_ALLOWED other tool calls              -> False
      * the run's `result` event with no qualifying call            -> False
      * a line holding `token` (the canary)                          -> True
    The signal(s) that decided are added to state["signals"] ("canary",
    "tool"); a False is final for this parse, but the caller still checks the
    whole raw stream for the canary afterwards.
    It must NOT decide on a thinking or text block: with
    --include-partial-messages Claude Code emits an `assistant` event per
    content block, so the first one is usually just thinking. Deciding there
    scored every run "not triggered" (0/12 on Windows, 2026-11-22)."""
    state = {} if state is None else state
    signals = state.setdefault("signals", [])
    while "\n" in buffer:
        line, buffer = buffer.split("\n", 1)
        line = line.strip()
        if not line:
            continue
        if token and token in line:
            if "canary" not in signals:
                signals.append("canary")
            return True, buffer
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        t = evt.get("type")
        if t == "assistant":
            if evt.get("parent_tool_use_id"):
                continue  # a subagent's message, not the main model's choice
            for item in (evt.get("message") or {}).get("content", []):
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                tname = item.get("name", "")
                tinput = item.get("input") or {}
                if tname == "Skill":
                    hit = clean_name in str(tinput.get("skill", ""))
                    if hit and "tool" not in signals:
                        signals.append("tool")
                    return hit, buffer
                if tname == "Read" and clean_name in str(tinput.get("file_path", "")):
                    if "tool" not in signals:
                        signals.append("tool")
                    return True, buffer
                state["others"] = state.get("others", 0) + 1
                if state["others"] > OTHER_TOOLS_ALLOWED:
                    return False, buffer
        elif t == "result":
            return False, buffer
    return None, buffer


def skill_loaded(raw: str, clean_name: str) -> bool | None:
    """Did the run's init event list the synthetic skill? None = no init seen."""
    names = init_skills(raw)
    if names is None:
        return None
    return any(clean_name in n for n in names)


# kill_tree and stream_problem moved to utils.py (shared with run_matrix.py);
# they are imported above, so `from run_triggers import stream_problem` still works.


def _outcome(triggered: bool | None, signals: list, error: str | None = None) -> dict:
    """One run's result. triggered None = UNMEASURED (never a 'no')."""
    return {"triggered": triggered, "signals": sorted(signals) if triggered else [], "error": error}


def judge_stream(raw: str, clean_name: str, token: str | None,
                 decided: bool | None, signals: list) -> dict:
    """Final verdict for one complete (or stopped) stream. Shared by the local
    and docker paths so both apply the same rules:
      * canary anywhere in the stream -> triggered (signal "canary"), even if
        the tool parser had already said no
      * tool signal -> triggered (signal "tool")
      * otherwise a "no" only counts if the synthetic skill was loaded and the
        stream is a real model turn; else UNMEASURED (None)."""
    signals = list(signals)
    if token and canary_hits(raw, {token: clean_name}) and "canary" not in signals:
        signals.append("canary")
    triggered = bool(decided) or "canary" in signals
    if triggered:
        return _outcome(True, signals)
    if skill_loaded(raw, clean_name) is False:
        # Not "the model chose not to": it never had the skill to choose.
        return _outcome(None, [], f"the synthetic skill {clean_name} was not loaded "
                                  "(missing from the init event's skills)")
    problem = stream_problem(raw)
    if problem:
        return _outcome(None, [], problem)
    return _outcome(False, [])


def run_query_local(query: str, skill_name: str, description: str,
                    workspace_root: Path, timeout: int) -> dict:
    """Run one query once. Returns {"triggered": True/False/None, "signals",
    "error"}; None means UNMEASURED: claude produced no output, an error
    result, only a synthetic message, or never loaded the skill. A run that
    never ran is not a 'did not trigger' — counting it as one turns every
    should-not-trigger query green."""
    workspace_root.mkdir(parents=True, exist_ok=True)
    home_dir = workspace_root / ".home"
    (home_dir / ".claude").mkdir(parents=True, exist_ok=True)
    stage_credentials(home_dir / ".claude", _KEYCHAIN_CREDS)
    project_dir = workspace_root / "project"
    skills_dir = project_dir / ".claude" / "skills"
    project_dir.mkdir(parents=True, exist_ok=True)

    unique = uuid.uuid4().hex[:8]
    token = new_canary(CANARY_PREFIX)
    cmd_file, clean_name = write_synthetic_skill(skills_dir, skill_name, description, unique, token)

    pstate: dict = {}
    st = {"buffer": "", "decided": None, "drain_until": None}

    def feed(text: str) -> bool:
        st["buffer"] += text
        if st["decided"] is None:
            decided, st["buffer"] = parse_stream_for_trigger(st["buffer"], clean_name, pstate, token)
            if decided is None:
                return False
            st["decided"] = decided
            if decided and "canary" not in pstate["signals"]:
                # Tool signal fired first: read on briefly so the canary can
                # confirm it (and the run records both signals).
                st["drain_until"] = time.time() + CANARY_GRACE_SECS
                return False
            return True
        # draining after a tool-signal hit
        if token in st["buffer"]:
            if "canary" not in pstate["signals"]:
                pstate["signals"].append("canary")
            return True
        if '"type":"result"' in st["buffer"].replace(" ", ""):
            return True
        st["buffer"] = st["buffer"][-4096:]  # only the tail can still hold a split token
        return time.time() > st["drain_until"]

    try:
        try:
            # stderr goes to a file so an errored run can say WHY (it used to be
            # discarded, which made 24 errored runs undiagnosable).
            raw, got_output = run_claude_stream(query, project_dir, home_dir, workspace_root,
                                                timeout, feed)
        except OSError as e:
            # The binary could not be started at all (not on PATH, not executable).
            (workspace_root / "stderr.txt").write_text(
                f"could not start {claude_executable()!r}: {e}\n", encoding="utf-8")
            out = _outcome(None, [], f"could not start claude: {e}")
        else:
            if not got_output:
                out = _outcome(None, [], "claude produced no output")
            else:
                decided = st["decided"]
                if decided is None:
                    decided, _ = parse_stream_for_trigger(st["buffer"] + "\n", clean_name, pstate, token)
                out = judge_stream(raw, clean_name, token, decided, pstate.get("signals", []))
                if out["error"]:
                    (workspace_root / "error.txt").write_text(out["error"] + "\n", encoding="utf-8")
        write_json(workspace_root / "outcome.json", {**out, "synthetic_skill": clean_name})
        return out
    finally:
        try:
            shutil.rmtree(cmd_file.parent, ignore_errors=True)
        except OSError:
            pass
        # Never leave a copy of the user's login in the output directory.
        try:
            (home_dir / ".claude" / ".credentials.json").unlink()
        except OSError:
            pass


def docker_stream(query: str, skills_in: Path, workspace_root: Path, timeout: int) -> str | None:
    """Run one query in a fresh container with <skills_in> as its project
    skills; return the raw stream, or None when claude printed nothing.
    Shared with run_matrix.py. The staged login copy is removed afterwards."""

    creds_dir: Path | None = None
    if _KEYCHAIN_CREDS:
        creds_dir = workspace_root / "creds_in"
        creds_dir.mkdir(parents=True, exist_ok=True)
        (creds_dir / ".credentials.json").write_text(_KEYCHAIN_CREDS, encoding="utf-8")

    container_script = f"""
set -e
mkdir -p /workspace/.claude/skills
cp -R /skills/. /workspace/.claude/skills/ 2>/dev/null || true
if [ -f /creds/.credentials.json ]; then
  mkdir -p /home/evaluator/.claude
  cp /creds/.credentials.json /home/evaluator/.claude/.credentials.json
fi
cd /workspace
claude -p "$EVAL_QUERY" \\
  --output-format stream-json --verbose --include-partial-messages \\
  --dangerously-skip-permissions \\
  > /output/stream.jsonl 2>/dev/null || true
"""

    output_dir = workspace_root / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        "docker", "run", "--rm",
        "-v", f"{skills_in}:/skills:ro",
        "-v", f"{output_dir}:/output",
        "-e", "ANTHROPIC_API_KEY",
        "-e", "CLAUDE_CODE_OAUTH_TOKEN",
        "-e", "CLAUDE_CODE_FORK_SUBAGENT=0",
        "-e", f"EVAL_QUERY={query}",
    ]
    if creds_dir:
        cmd += ["-v", f"{creds_dir}:/creds:ro"]
    cmd += [DOCKER_IMAGE, "bash", "-c", container_script]

    try:
        subprocess.run(cmd, capture_output=True, timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        pass
    except OSError as e:
        (workspace_root / "stderr.txt").write_text(f"could not start docker: {e}\n", encoding="utf-8")
    finally:
        if creds_dir:
            shutil.rmtree(creds_dir, ignore_errors=True)  # never leave the login in the output dir

    stream_file = output_dir / "stream.jsonl"
    if not stream_file.is_file() or stream_file.stat().st_size == 0:
        return None  # claude never ran / printed nothing: an error, not a non-trigger
    return stream_file.read_text(encoding="utf-8", errors="replace")


def run_query_docker(query: str, skill_name: str, description: str,
                     workspace_root: Path, timeout: int) -> dict:
    workspace_root.mkdir(parents=True, exist_ok=True)
    unique = uuid.uuid4().hex[:8]
    token = new_canary(CANARY_PREFIX)
    skills_in = workspace_root / "skills_in"
    skills_in.mkdir(parents=True, exist_ok=True)
    _, clean_name = write_synthetic_skill(skills_in, skill_name, description, unique, token)
    raw = docker_stream(query, skills_in, workspace_root, timeout)
    if raw is None:
        out = _outcome(None, [], "claude printed nothing in the container")
    else:
        pstate: dict = {}
        decided, _ = parse_stream_for_trigger(raw + "\n", clean_name, pstate, token)
        out = judge_stream(raw, clean_name, token, decided, pstate.get("signals", []))
    if out["error"]:
        (workspace_root / "error.txt").write_text(out["error"] + "\n", encoding="utf-8")
    write_json(workspace_root / "outcome.json", {**out, "synthetic_skill": clean_name})
    return out


def aggregate_query(q: dict, outcomes: list[dict], runs_per_query: int, threshold: float) -> dict:
    """One query's result row from its runs' outcomes. The original fields keep
    their meaning; trigger_signals and run_details are additions. An outcome
    with triggered None (or a run that never reported) is an errored run:
    UNMEASURED, never 'not triggered'; a query with no measured run never passes."""
    measured = [o for o in outcomes if o.get("triggered") is not None]
    errored = (len(outcomes) - len(measured)) + max(0, runs_per_query - len(outcomes))
    hits = sum(1 for o in measured if o["triggered"])
    rate = (hits / len(measured)) if measured else 0.0
    should = bool(q["should_trigger"])
    if not measured:
        passed = False  # no run produced output: unmeasured, never a pass
    elif should:
        passed = rate >= threshold
    else:
        passed = rate < threshold
    sig = {"canary_only": 0, "tool_only": 0, "both": 0}
    for o in measured:
        if o["triggered"]:
            s_ = set(o.get("signals") or [])
            key = "both" if {"canary", "tool"} <= s_ else ("canary_only" if "canary" in s_ else "tool_only")
            sig[key] += 1
    return {
        "query": q["query"],
        "should_trigger": should,
        "trigger_rate": rate,
        "triggers": hits,
        "runs": len(measured),
        "errored_runs": errored,
        "pass": passed,
        "trigger_signals": sig,
        "run_details": sorted(
            ({"run": o.get("run"), "triggered": o.get("triggered"),
              "signals": o.get("signals") or [], "error": o.get("error")} for o in outcomes),
            key=lambda d: (d["run"] is None, d["run"] or 0)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run trigger evals in isolation")
    parser.add_argument("--skill-path", required=True, type=Path)
    parser.add_argument("--triggers-file", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--isolation", choices=("docker", "local"), required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--runs-per-query", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=45)
    parser.add_argument("--threshold", type=float, default=0.5)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    skill_path = args.skill_path.resolve()
    triggers_file = args.triggers_file.resolve()
    if not triggers_file.is_file():
        print(f"triggers file not found: {triggers_file}", file=sys.stderr)
        return 2

    skill_name, description, _ = parse_skill_md(skill_path)
    queries = read_json(triggers_file)

    run_id = new_run_id(f"{skill_name}-triggers")
    run_dir = (args.output_dir / run_id).resolve()
    (run_dir / "queries").mkdir(parents=True, exist_ok=True)

    write_json(run_dir / "run.json", {
        "run_id": run_id,
        "skill_name": skill_name,
        "description": description,
        "isolation": args.isolation,
        "started_at": utc_now_iso(),
        "query_count": len(queries),
        "runs_per_query": args.runs_per_query,
        "threshold": args.threshold,
    })

    runner = run_query_docker if args.isolation == "docker" else run_query_local
    problem = auth_preflight(_KEYCHAIN_CREDS)
    if problem:
        print(f"[run_triggers] cannot run: {problem}", file=sys.stderr)
        return 2

    def run_one(idx: int, q: dict, run_idx: int) -> tuple[int, dict]:
        ws = run_dir / "queries" / f"q{idx:03d}-r{run_idx}"
        outcome = runner(q["query"], skill_name, description, ws, args.timeout)
        return idx, {"run": run_idx, **outcome}

    per_query: dict[int, list[dict]] = {}
    if not args.quiet:
        print(f"[run_triggers] {len(queries)} queries × {args.runs_per_query} runs, isolation={args.isolation}", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = []
        for idx, q in enumerate(queries):
            for run_idx in range(args.runs_per_query):
                futures.append(pool.submit(run_one, idx, q, run_idx))
        for fut in as_completed(futures):
            try:
                idx, outcome = fut.result()
            except Exception as e:
                print(f"Warning: query failed: {e}", file=sys.stderr)
                continue
            per_query.setdefault(idx, []).append(outcome)

    results = [aggregate_query(q, per_query.get(idx, []), args.runs_per_query, args.threshold)
               for idx, q in enumerate(queries)]

    output = {
        "run_id": run_id,
        "completed_at": utc_now_iso(),
        "provenance": run_provenance(),
        "skill_name": skill_name,
        "description": description,
        "isolation": args.isolation,
        "detection": {"primary": "canary", "secondary": "skill-tool-call",
                      "rule": "triggered if either signal fires; unmeasured runs are errored_runs"},
        "results": results,
        "summary": {
            "total": len(results),
            "passed": sum(1 for r in results if r["pass"]),
            "failed": sum(1 for r in results if not r["pass"]),
            "errored_runs": sum(r["errored_runs"] for r in results),
            "trigger_signals": {k: sum(r["trigger_signals"][k] for r in results)
                                for k in ("canary_only", "tool_only", "both")},
        },
    }
    write_json(run_dir / "triggers-result.json", output)
    print(json.dumps(output, indent=2))
    sample = run_dir / "queries" / "q000-r0" / "stdout.jsonl"
    if sample.is_file():
        print(f"[run_triggers] raw stream of the first run: {sample}", file=sys.stderr)
    if output["summary"]["total"] and not any(r["triggers"] for r in results):
        print("[run_triggers] WARNING: not one run triggered, not even a should-trigger query. "
              "Suspect the harness before the skill: open the raw stream above.", file=sys.stderr)
    if output["summary"]["errored_runs"]:
        for ws in sorted((run_dir / "queries").glob("*")):
            msg = first_lines(ws / "error.txt") or first_lines(ws / "stderr.txt")
            if msg:
                print(f"[run_triggers] first error ({ws.name}):\n{msg}", file=sys.stderr)
                break
        else:
            print("[run_triggers] errored runs wrote nothing to stderr", file=sys.stderr)
        print(f"[run_triggers] {output['summary']['errored_runs']} run(s) produced no claude "
              "output (crash, refused flag, or no auth) — those queries are UNMEASURED, "
              "not passed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
