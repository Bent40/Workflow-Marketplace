#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# ///
"""Shared helpers for the eval runner."""

from __future__ import annotations

import codecs
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


def parse_skill_md(skill_path: Path) -> tuple[str, str, str]:
    """Return (name, description, body) from the skill's SKILL.md frontmatter."""
    text = (skill_path / "SKILL.md").read_text(encoding="utf-8")
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if not fm_match:
        raise ValueError(f"SKILL.md at {skill_path} is missing frontmatter")
    frontmatter, body = fm_match.group(1), fm_match.group(2)

    name = None
    description_lines: list[str] = []
    in_description = False
    for line in frontmatter.splitlines():
        if line.startswith("name:"):
            name = line.split(":", 1)[1].strip()
            in_description = False
        elif line.startswith("description:"):
            value = line.split(":", 1)[1].strip()
            if value in ("|", ">"):
                in_description = True
            else:
                description_lines = [value]
                in_description = False
        elif in_description and line.startswith(("  ", "\t")):
            description_lines.append(line.strip())
        elif in_description:
            in_description = False

    # Prefer a real YAML parse: the line scanner above keeps a quoted value's
    # quotes ('...') and does not know >- / |- or '' escapes, so the synthetic
    # skill was tested with a description that is not the real one.
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(frontmatter)
        if isinstance(data, dict):
            name = str(data.get("name") or name or "").strip() or None
            if isinstance(data.get("description"), str):
                description_lines = [" ".join(data["description"].split())]
    except Exception:
        desc = " ".join(description_lines).strip()
        if len(desc) >= 2 and desc[0] == desc[-1] and desc[0] in "'\"":
            desc = desc[1:-1].replace("''", "'") if desc[0] == "'" else desc[1:-1]
        description_lines = [desc]

    if not name:
        raise ValueError(f"SKILL.md at {skill_path} is missing a name")
    return name, " ".join(description_lines).strip(), body


def discover_project_root(skill_path: Path) -> Path:
    """Walk up from the skill looking for _bmad/ or .git; default to skill's grandparent."""
    for parent in [skill_path, *skill_path.parents]:
        if (parent / "_bmad").is_dir() or (parent / ".git").exists():
            return parent
    return skill_path.parent.parent


def discover_evals(
    skill_path: Path,
    project_root: Path,
    explicit: Path | None,
) -> dict[str, Path]:
    """Locate evals.json and triggers.json. Return dict with keys 'evals' and/or 'triggers'."""
    found: dict[str, Path] = {}

    def check_dir(d: Path) -> None:
        if not d.is_dir():
            return
        for key, fname in (("evals", "evals.json"), ("triggers", "triggers.json")):
            candidate = d / fname
            if candidate.is_file() and key not in found:
                found[key] = candidate

    if explicit is not None:
        explicit = explicit.resolve()
        if explicit.is_file():
            if explicit.name == "evals.json":
                found["evals"] = explicit
            elif explicit.name == "triggers.json":
                found["triggers"] = explicit
        elif explicit.is_dir():
            check_dir(explicit)
        return found

    skill_name = skill_path.name
    candidates: list[Path] = [
        skill_path / "evals",
        skill_path.parent.parent / "evals" / skill_name,
        project_root / "evals" / skill_name,
    ]
    for d in candidates:
        check_dir(d)
        if found:
            break

    if not found:
        evals_root = project_root / "evals"
        if evals_root.is_dir():
            for sub in evals_root.rglob(skill_name):
                if sub.is_dir():
                    check_dir(sub)
                    if found:
                        break

    return found


# Claude Code can hand subagents the whole parent conversation ("fork"
# subagents). An eval or blind round that inherits context is no longer
# independent, so every eval subprocess / container runs with forking off.
ISOLATION_ENV = {"CLAUDE_CODE_FORK_SUBAGENT": "0"}


def claude_executable() -> str:
    """The claude binary as the OS will run it. On Windows an npm install is a
    `claude.cmd` shim, which CreateProcess will not find from the bare name
    "claude"; shutil.which applies PATHEXT and finds it."""
    return shutil.which("claude") or "claude"


# Windows processes need these to start at all (Node dies without SYSTEMROOT),
# so an isolated env keeps them. USERPROFILE is Windows' HOME and is pointed at
# the throwaway home like HOME is.
_WINDOWS_KEEP = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
)


def isolated_env(home_dir: Path, windows: bool | None = None) -> dict:
    """Environment for an isolated `claude -p`: a throwaway HOME/config dir, the
    caller's PATH, the API key only when one is set (an empty one is not 'no
    key'), and forking off."""
    env = {
        "HOME": str(home_dir),
        "CLAUDE_CONFIG_DIR": str(home_dir / ".claude"),
        "PATH": os.environ.get("PATH", ""),
        **ISOLATION_ENV,
    }
    # An API key, or a long-lived token from `claude setup-token`, beats a
    # copied login file: neither expires mid-run or needs a refresh written back.
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if (os.name == "nt") if windows is None else windows:
        for k in _WINDOWS_KEEP:
            if os.environ.get(k):
                env[k] = os.environ[k]
        env["USERPROFILE"] = str(home_dir)
    return env


def read_local_credentials() -> str | None:
    """The caller's Claude Code login, to stage into each isolated home.
    macOS keeps it in the Keychain; Linux and Windows keep it in
    <config dir>/.credentials.json. None when there is none (then only
    ANTHROPIC_API_KEY can authenticate the runs)."""
    creds = read_macos_keychain_credentials()
    if creds:
        return creds
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    try:
        text = (cfg / ".credentials.json").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def auth_preflight(credentials_json: str | None) -> str | None:
    """A reason the isolated runs cannot authenticate, or None if they may.

    The copied login file holds a short-lived access token. The real `claude`
    refreshes it on start, but an isolated copy cannot write the refresh back,
    so a stale token fails every run with a 401 a second in. Catch it before
    spending the runs."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    if not credentials_json:
        return ("no login found: set ANTHROPIC_API_KEY, or run `claude setup-token` and set "
                "CLAUDE_CODE_OAUTH_TOKEN to the token it prints")
    try:
        oauth = (json.loads(credentials_json) or {}).get("claudeAiOauth") or {}
        expires_ms = float(oauth.get("expiresAt") or 0)
    except (ValueError, TypeError, AttributeError):
        return None  # unknown shape: let the runs say what is wrong
    if expires_ms and expires_ms / 1000 < datetime.now(timezone.utc).timestamp() + 120:
        return ("your Claude Code login token has expired (or expires within 2 minutes). Open "
                "`claude` once to refresh it, or better, run `claude setup-token` and set "
                "CLAUDE_CODE_OAUTH_TOKEN, which does not expire mid-run")
    return None


def first_lines(path: Path, limit: int = 12) -> str:
    """The first few lines of a captured stderr file, for an error report."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return ""
    return "\n".join(lines[:limit])


def run_provenance() -> dict:
    """What produced this run: the Claude Code version and the model, so two
    eval results are only compared like-for-like. Fail-open: unknown -> None,
    never a guessed value."""
    version = None
    try:
        out = subprocess.run([claude_executable(), "--version"], capture_output=True,
                             text=True, timeout=15)
        if out.returncode == 0:
            version = out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        version = None
    return {
        "claude_code_version": version,
        "model": os.environ.get("ANTHROPIC_MODEL") or None,
        "fork_subagent": ISOLATION_ENV["CLAUDE_CODE_FORK_SUBAGENT"],
    }


# --- shared by run_triggers.py and run_matrix.py -------------------------------
# Canary detection adapted from BMAD-METHOD v7.1.0 bmad-eval/scripts/run_triggers.py, MIT.

def new_canary(prefix: str) -> str:
    """A token unique to one synthetic skill in one run. It goes only in the
    skill's BODY (never its name or description), so it can only reach the
    stream if the skill was actually loaded."""
    return prefix + uuid.uuid4().hex[:12]


def canary_hits(raw: str, canaries: dict) -> list:
    """Skill names whose canary token appears anywhere in the raw stream.
    `canaries` maps token -> skill name. Exact substring match: a token is
    alphanumerics and hyphens, so stream-json escaping cannot split it, and the
    complete `assistant`/`result` events carry it whole even when partial
    text deltas split it."""
    return sorted({name for token, name in canaries.items() if token and token in raw})


def model_output(raw: str) -> str:
    """Only what the MAIN model itself wrote: assistant text blocks, text
    deltas and the final result string. Tool results are left out, because a
    Read of a SKILL.md puts that skill's canary into the stream without the
    model ever acting on the skill (it was only looking around)."""
    out: list[str] = []
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(evt, dict) or evt.get("parent_tool_use_id"):
            continue
        t = evt.get("type")
        if t == "assistant":
            for item in (evt.get("message") or {}).get("content", []) or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    out.append(str(item.get("text", "")))
        elif t == "result" and isinstance(evt.get("result"), str):
            out.append(evt["result"])
        elif t == "stream_event":
            d = (evt.get("event") or {}).get("delta") or {}
            if d.get("type") == "text_delta":
                out.append(str(d.get("text", "")))
    return "\n".join(out)


def kill_tree(proc) -> None:
    """Stop claude AND its children. On Windows a claude.cmd shim runs under
    cmd.exe, and killing only that leaves node running."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    proc.wait()


def stream_problem(raw: str) -> str | None:
    """Why a claude stream is NOT a real model turn, or None if it is one.

    An auth failure, a refused flag or an API error still prints a stream: a
    synthetic assistant message and a `result` with is_error. The parser read
    that as "did not trigger", so a run that never reached the model scored as
    a clean non-trigger (and every should-not-trigger query passed)."""
    saw_model = False
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(evt, dict):
            continue
        t = evt.get("type")
        if t == "result" and (evt.get("is_error") or str(evt.get("subtype", "")).startswith("error")):
            return f"claude reported an error: {str(evt.get('result') or evt.get('subtype'))[:400]}"
        if t == "assistant":
            msg = evt.get("message") or {}
            if msg.get("model") == "<synthetic>" or evt.get("error"):
                text = " ".join(c.get("text", "") for c in msg.get("content", []) if isinstance(c, dict))
                why = (text or str(evt.get('error')))[:400]
                if "401" in why or "authenticate" in why.lower():
                    why += (" — HINT: open `claude` once to refresh the login, or run "
                            "`claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN")
                return f"no model reply, only a synthetic message: {why}"
            saw_model = True
        if t == "stream_event" and (evt.get("event") or {}).get("type") == "message_start":
            saw_model = True
    if not saw_model:
        return "the stream has no model turn at all"
    return None


def init_skills(raw: str) -> list | None:
    """Skill and slash-command names the run's init event listed; None = no init seen."""
    for line in raw.splitlines():
        try:
            evt = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(evt, dict) and evt.get("type") == "system" and evt.get("subtype") == "init":
            return [str(n) for n in list(evt.get("skills") or []) + list(evt.get("slash_commands") or [])]
    return None


CLAUDE_STREAM_FLAGS = ["--output-format", "stream-json", "--verbose",
                       "--include-partial-messages", "--dangerously-skip-permissions"]


def run_claude_stream(query: str, project_dir: Path, home_dir: Path, log_dir: Path,
                      timeout: int, feed) -> tuple[str, bool]:
    """Run one isolated `claude -p <query>` in project_dir and stream its stdout.

    feed(text) is called with each decoded chunk, and with "" about every 50 ms
    while nothing arrives (so it can apply its own grace deadlines); it returns
    True to stop the run now. Returns (raw stream, got_output). stderr goes to
    <log_dir>/stderr.txt and the raw stream to <log_dir>/stdout.jsonl. No
    shell, the whole process tree is killed on stop. Raises OSError when the
    binary cannot be started."""
    env = isolated_env(home_dir)
    cmd = [claude_executable(), "-p", query, *CLAUDE_STREAM_FLAGS]
    raw = ""
    got_output = False
    stderr_file = (log_dir / "stderr.txt").open("wb")
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=stderr_file,
                                stdin=subprocess.DEVNULL, cwd=str(project_dir), env=env)
        # A reader thread feeds a queue so the timeout and feed("") grace
        # checks run even while claude prints nothing (a blocking read1 on
        # the pipe would hold the loop until the next byte). Portable: no
        # select/fcntl, which do not work on Windows pipes.
        chunks: "queue.Queue[bytes | None]" = queue.Queue()

        def _reader() -> None:
            try:
                while True:
                    b = proc.stdout.read1(8192) if hasattr(proc.stdout, "read1") else proc.stdout.read(8192)
                    if not b:
                        break
                    chunks.put(b)
            except (OSError, ValueError):
                pass
            finally:
                chunks.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        # Incremental decode: a multi-byte UTF-8 character split across two
        # chunks must not become two replacement characters.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        start = time.time()
        try:
            while time.time() - start < timeout:
                try:
                    chunk = chunks.get(timeout=0.05)
                except queue.Empty:
                    if feed(""):
                        break
                    continue
                if chunk is None:  # EOF: claude closed stdout (it has exited or is exiting)
                    feed("")
                    break
                got_output = True
                text = decoder.decode(chunk)
                raw += text
                if feed(text):
                    break
        finally:
            if proc.poll() is None:
                kill_tree(proc)
    finally:
        stderr_file.close()
        (log_dir / "stdout.jsonl").write_text(raw, encoding="utf-8")
    return raw, got_output


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(skill_name: str) -> str:
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{skill_name}"


def have_docker() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


def docker_image_present(image: str = "bmad-eval-runner:latest") -> bool:
    if not have_docker():
        return False
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def read_macos_keychain_credentials() -> str | None:
    """Read the Claude Code OAuth credentials JSON from the macOS Keychain.

    Returns the raw JSON string stored under service "Claude Code-credentials",
    or None if unavailable (non-macOS, entry missing, or access denied).

    Called in the parent process — which owns the Keychain ACL — so the credential
    can be staged into each isolated workspace's `.claude/.credentials.json` before
    `claude -p` is launched. Without this, an isolated subprocess with HOME pointed
    at an empty dir has no auth and every eval fails with "Not logged in."
    """
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
            capture_output=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        val = result.stdout.decode("utf-8", errors="replace").strip()
        return val if val else None
    except Exception:
        return None


def stage_credentials(claude_dir: Path, credentials_json: str | None) -> None:
    """Write credentials_json to <claude_dir>/.credentials.json. No-op if None."""
    if not credentials_json:
        return
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / ".credentials.json").write_text(credentials_json, encoding="utf-8")


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_skill_dependencies(skill_path: Path) -> list[str]:
    """Return skill names declared under 'dependencies:' in SKILL.md frontmatter."""
    try:
        text = (skill_path / "SKILL.md").read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return []
    fm = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not fm:
        return []
    deps: list[str] = []
    in_deps = False
    for line in fm.group(1).splitlines():
        if re.match(r"^dependencies\s*:", line):
            in_deps = True
        elif in_deps:
            m = re.match(r"^\s+-\s+(\S+)", line)
            if m:
                deps.append(m.group(1))
            elif not line.startswith((" ", "\t")):
                break
    return deps


def discover_setup_dirs(evals_file: Path, eval_id: str | None = None) -> list[Path]:
    """Return ordered list of setup overlay dirs that exist.

    base:     <evals_dir>/setup/
    per-eval: <evals_dir>/<eval_id>/setup/

    Applied base-first so per-eval overlays win on conflict.
    """
    evals_dir = evals_file.parent
    dirs: list[Path] = []
    base = evals_dir / "setup"
    if base.is_dir():
        dirs.append(base)
    if eval_id:
        per_eval = evals_dir / eval_id / "setup"
        if per_eval.is_dir():
            dirs.append(per_eval)
    return dirs


def apply_setup_overlay(setup_dirs: list[Path], dest: Path) -> None:
    """Rsync each setup dir onto dest in order (base first, per-eval last)."""
    dest.mkdir(parents=True, exist_ok=True)
    for src in setup_dirs:
        if not src.is_dir():
            continue
        subprocess.run(
            ["rsync", "-a", f"{src}/", f"{dest}/"],
            check=False,
        )


__all__ = [
    "parse_skill_md",
    "discover_project_root",
    "discover_evals",
    "utc_now_iso",
    "ISOLATION_ENV",
    "run_provenance",
    "new_run_id",
    "have_docker",
    "docker_image_present",
    "read_macos_keychain_credentials",
    "stage_credentials",
    "write_json",
    "read_json",
    "parse_skill_dependencies",
    "discover_setup_dirs",
    "apply_setup_overlay",
    "new_canary",
    "canary_hits",
    "kill_tree",
    "stream_problem",
    "init_skills",
    "run_claude_stream",
]
