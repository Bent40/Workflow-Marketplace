#!/usr/bin/env python3
"""wf-lock.py — repo-local concurrency-lease registry: claim a module (or a
contended shared file) before editing so parallel workers — multiple agents,
multiple sessions, or a solo dev on parallel branches — do not edit the same
subtree concurrently or cause merge collisions. The lease surface behind the
`collab.shared_file_lock` rule.

Granularity is the MODULE by default (a path-glob subtree); cross-cutting shared
files (manifests, migrations, central routers, base schemas) take their own
narrow exact-path claims so a one-line dependency bump never locks a whole
module. This tool only records and compares leases — it never edits code, never
touches git, never computes a trust boundary. The lease is advisory: it surfaces
only on a detected overlap, so a single worker sees no friction.

Registry: JSON at <dir>/leases.json (default <repo>/.bmad/locks; override with
--dir for tests). Each lease: {glob, worker, note, ts}. The dir/file are created
lazily on the first write.

Overlap model (deterministic, dependency-free — NOT a full glob engine):
  - Normalize a claim to a path PREFIX: strip a trailing `/**` or `/*`. A claim
    with no wildcard is an EXACT path (a shared-file claim).
  - Compare by PATH SEGMENT (split on `/`), never raw string prefix, so `src/a`
    does NOT match `src/ab`.
  - Two claims CONFLICT when one normalized prefix is a path-prefix of the other
    (module containment), OR they are the same exact path. Sibling sub-trees
    (`src/a/**` vs `src/b/**`) never conflict. A module claim conflicts with a
    file claim inside it. A shared-file claim conflicts only with another claim
    covering that same path.
  - A claim NEVER conflicts with another claim by the SAME worker (re-claim is
    idempotent).

  list                  — print active leases.
  claim <glob> --worker — record a lease unless a DIFFERENT worker holds an
                          overlapping one (then print it and exit 1, no write).
  release <glob> --worker / release --all --worker — drop the worker's matching
                          (or all) leases.
  check <glob>          — exit 1 + list overlaps if ANY live claim overlaps.

Exit codes: claim → 0 ok / 1 conflict. check → 0 clear / 1 overlap.
            release/list → 0. selftest → 0 pass / 1 fail. usage error → 2.

SHARED RESOURCES (resources.shared_resource_lock) — a second, separate registry
for things two PROJECTS or threads can contend for that are not repo paths (a
GPU, a shared machine, a test server, a CI-minutes budget). It lives OUTSIDE any
repo so every project on the machine sees it: `$WF_LOCK_REGISTRY`, else
`$GPU_RESERVATIONS_DIR`, else `~/.wf/locks`. One JSON file per reservation, in
the SAME format as the gpu-lock convention (`gpu_reserve.py`): {id, project,
purpose, start, end, vram_gb, exclusive, host, made, released?}, local times
`YYYY-MM-DDTHH:MM`, plus an optional `resource` (absent = "gpu") and `amount`
for non-GPU resources — so pointing the registry at an existing gpu-lock folder
makes both tools see the same bookings. Blocked → exit 3 (as gpu_reserve.py).

  reserve <resource> --worker P --purpose T --until WHEN [--start WHEN]
          [--amount N] [--exclusive] [--force]
                        — book once for the honest length; prints the id.
  extend <id> --worker P --until WHEN
                        — only into free time: refused (exit 3) if it would run
                          over another project's booking.
  unreserve <id> --worker P
                        — release YOUR booking (refused for another project's).
  status <resource> --worker P [--amount N] [--exclusive]
                        — exit 0 clear / 3 blocked, for starting now.
  resources             — list every booking with its state.
A booking blocks other projects from its start to its end (never after, never
once released); own-project bookings never block. Shareable resources set a
capacity with WF_LOCK_CAPACITY_<RESOURCE> (gpu: GPU_CARD_GB - 1); without one,
any overlap blocks. WHEN = local ISO or +N[m|h|d]. Schedule a wake-up for every
end time (orchestration.schedule_wakeup_for_timed_waits).

Usage:
    wf lock reserve <resource> --worker <project> --purpose <text> --until <when> [--start <when>] [--amount N] [--exclusive] [--force] [--registry PATH]
    wf lock extend <id> --worker <project> --until <when> [--registry PATH]
    wf lock unreserve <id> --worker <project> [--registry PATH]
    wf lock status <resource> --worker <project> [--amount N] [--exclusive] [--registry PATH]
    wf lock resources [--registry PATH]
    wf lock claim <glob> --worker <id> [--note <text>] [--dir PATH]
    wf lock release (<glob> | --all) --worker <id> [--dir PATH]
    wf lock check <glob> [--dir PATH]
    wf lock list [--dir PATH]
    wf lock --selftest
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import os
import re
import socket
import sys
import uuid
import tempfile
import time
from pathlib import Path

LEASES_FILE = "leases.json"


def _die(msg: str, code: int = 2) -> "NoReturn":  # type: ignore[name-defined]
    sys.stderr.write(f"wf lock: {msg}\n")
    raise SystemExit(code)


def _default_dir() -> Path:
    """<repo>/.bmad/locks — repo root is this script's parent's parent."""
    return Path(__file__).resolve().parent.parent / ".bmad" / "locks"


def _norm(claim: str) -> tuple[str, ...]:
    """Normalize a claim to a tuple of path segments (its prefix). Strips a
    trailing `/**` or `/*`, then splits on `/` dropping empty segments. A claim
    with no wildcard yields the exact path's segments."""
    c = claim.strip().strip("/")
    if c.endswith("/**"):
        c = c[:-3]
    elif c.endswith("/*"):
        c = c[:-2]
    elif c == "**" or c == "*":
        c = ""
    return tuple(seg for seg in c.split("/") if seg)


def _is_wildcard(claim: str) -> bool:
    c = claim.strip().strip("/")
    return c.endswith(("/**", "/*")) or c in ("**", "*")


def _conflicts(a: str, b: str) -> bool:
    """True when claims a and b overlap under the module-containment model.

    One normalized prefix is a path-prefix of the other (by segment), OR they
    are the same exact path. A bare `**`/`*` (empty prefix) contains everything.
    A non-wildcard claim that equals a wildcard's prefix is a file-inside-module
    and conflicts; two distinct exact paths only conflict if one's segments are
    a prefix of the other (which, for files, means equality or nesting)."""
    pa, pb = _norm(a), _norm(b)
    n = min(len(pa), len(pb))
    if pa[:n] != pb[:n]:
        return False  # diverge before either ends — sibling subtrees
    # one prefix is a (segment) prefix of the other → containment / equality
    return True


def load_leases(reg_dir: Path) -> list[dict]:
    path = reg_dir / LEASES_FILE
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text() or "[]")
    except (json.JSONDecodeError, OSError) as e:
        _die(f"corrupt registry {path}: {e}")
    if not isinstance(data, list) or not all(isinstance(d, dict) for d in data):
        _die(f"corrupt registry {path}: expected a JSON list of leases")
    return data


def save_leases(reg_dir: Path, leases: list[dict]) -> None:
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / LEASES_FILE).write_text(json.dumps(leases, indent=2) + "\n")


def overlaps(leases: list[dict], glob: str, *, exclude_worker: str | None = None) -> list[dict]:
    """Live leases overlapping `glob`, optionally excluding one worker (so a
    re-claim by the same worker is not a self-conflict)."""
    out = []
    for lease in leases:
        if exclude_worker is not None and lease.get("worker") == exclude_worker:
            continue
        if _conflicts(glob, lease.get("glob", "")):
            out.append(lease)
    return out


def _fmt(lease: dict) -> str:
    g = lease.get("glob", "?")
    w = lease.get("worker", "?")
    note = lease.get("note") or ""
    ts = lease.get("ts", "")
    tail = f"  note={note!r}" if note else ""
    return f"{g}  worker={w}  ts={ts}{tail}"


def cmd_claim(reg_dir: Path, glob: str, worker: str, note: str | None) -> int:
    leases = load_leases(reg_dir)
    conflict = overlaps(leases, glob, exclude_worker=worker)
    if conflict:
        sys.stderr.write(
            f"wf lock: claim {glob!r} blocked — overlapping live claim(s) by "
            f"another worker:\n")
        for c in conflict:
            sys.stderr.write(f"  {_fmt(c)}\n")
        return 1
    # idempotent re-claim: same worker + same glob already present → no dup
    for lease in leases:
        if lease.get("worker") == worker and lease.get("glob") == glob:
            print(f"already held: {_fmt(lease)}")
            return 0
    leases.append({
        "glob": glob,
        "worker": worker,
        "note": note or "",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    save_leases(reg_dir, leases)
    print(f"claimed: {glob}  worker={worker}")
    return 0


def cmd_release(reg_dir: Path, glob: str | None, worker: str, all_: bool) -> int:
    leases = load_leases(reg_dir)
    if all_:
        kept = [l for l in leases if l.get("worker") != worker]
    else:
        kept = [l for l in leases
                if not (l.get("worker") == worker and l.get("glob") == glob)]
    removed = len(leases) - len(kept)
    if removed:
        save_leases(reg_dir, kept)
    target = "all leases" if all_ else repr(glob)
    print(f"released {removed} lease(s) for worker={worker} ({target}).")
    return 0


def cmd_check(reg_dir: Path, glob: str) -> int:
    leases = load_leases(reg_dir)
    hits = overlaps(leases, glob)
    if hits:
        print(f"OVERLAP: {glob} overlaps {len(hits)} live claim(s):")
        for h in hits:
            print(f"  {_fmt(h)}")
        return 1
    print(f"clear: {glob} overlaps no live claim.")
    return 0


def cmd_list(reg_dir: Path) -> int:
    leases = load_leases(reg_dir)
    if not leases:
        print("no active leases.")
        return 0
    print(f"active leases ({len(leases)}):")
    for lease in leases:
        print(f"- {_fmt(lease)}")
    return 0


# ---------------------------------------------------------------------------
# Shared-resource reservations (resources.shared_resource_lock)
#
# FORMAT-COMPATIBLE with the gpu-lock convention already used on the owner's PC
# (gpu_reserve.py, D8): one JSON file per reservation in a folder outside any
# repo, fields {id, project, purpose, start, end, vram_gb, exclusive, host, made,
# released?}, times local "YYYY-MM-DDTHH:MM". We add one optional field,
# `resource` (absent = "gpu"), so the same folder can hold other resources, and
# `amount` for non-GPU resources (GPU keeps `vram_gb`). Point WF_LOCK_REGISTRY (or
# GPU_RESERVATIONS_DIR) at an existing gpu-lock folder and both tools see the same
# bookings. Blocked exits 3, like gpu_reserve.py.
# ---------------------------------------------------------------------------
RES_FMT = "%Y-%m-%dT%H:%M"
BLOCKED = 3


def _default_registry() -> Path:
    env = os.environ.get("WF_LOCK_REGISTRY") or os.environ.get("GPU_RESERVATIONS_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".wf" / "locks"


def _now() -> datetime.datetime:
    return datetime.datetime.now().replace(second=0, microsecond=0)


def parse_when(text: str, base: datetime.datetime | None = None) -> datetime.datetime:
    """Local ISO (2026-11-08T14:13) or relative +90m / +2h / +1d (from now)."""
    base = base or _now()
    t = (text or "").strip()
    m = re.fullmatch(r"\+(\d+(?:\.\d+)?)([mhd])", t)
    if m:
        n = float(m.group(1))
        mins = {"m": 1, "h": 60, "d": 1440}[m.group(2)] * n
        return base + datetime.timedelta(minutes=mins)
    try:
        d = datetime.datetime.fromisoformat(t)
    except ValueError:
        _die(f"time {text!r}: not local ISO (YYYY-MM-DDTHH:MM) or +N[m|h|d]")
    if d.tzinfo is not None:  # store local naive, like gpu_reserve.py
        d = d.astimezone().replace(tzinfo=None)
    return d.replace(second=0, microsecond=0)


def _res_of(r: dict) -> str:
    return r.get("resource") or "gpu"


def _amount_of(r: dict) -> float:
    v = r.get("amount", r.get("vram_gb"))
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _capacity(resource: str) -> float | None:
    """Usable capacity of a shareable resource, or None (= any overlap blocks).
    WF_LOCK_CAPACITY_<RESOURCE> (e.g. WF_LOCK_CAPACITY_GPU=15). For "gpu", falls
    back to GPU_CARD_GB minus 1 GB for the desktop (gpu_reserve.py's rule)."""
    key = "WF_LOCK_CAPACITY_" + re.sub(r"[^A-Za-z0-9]", "_", resource).upper()
    if os.environ.get(key):
        return float(os.environ[key])
    if resource == "gpu" and os.environ.get("GPU_CARD_GB"):
        return float(os.environ["GPU_CARD_GB"]) - 1
    return None


def _res_dir(reg: Path, resource: str) -> Path:
    """GPU bookings live at the registry top level, exactly where gpu_reserve.py
    looks; every other resource gets its own sub-folder, so gpu_reserve.py (which
    reads only top-level *.json) never mistakes a test-server booking for a GPU one."""
    if resource == "gpu":
        return reg
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", resource) or resource in ("schedule", "bookings"):
        _die(f"resource name {resource!r}: use letters, digits, '-', '_', '.' (not 'schedule'/'bookings')")
    return reg / resource


def load_reservations(reg: Path, resource: str | None = None) -> list[dict]:
    """One resource's bookings, or (resource=None) every resource's."""
    if resource is not None:
        dirs = [_res_dir(reg, resource)]
    else:
        dirs = [reg] + (sorted(d for d in reg.iterdir() if d.is_dir()
                               and d.name not in ("schedule", "bookings"))
                        if reg.is_dir() else [])
    out = []
    for d in dirs:
        out.extend(_load_dir(d, None if d == reg else d.name))
    return out


def _load_dir(d: Path, resource: str | None) -> list[dict]:
    out = []
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            datetime.datetime.fromisoformat(r["start"])
            datetime.datetime.fromisoformat(r["end"])
            if not r.get("id") or not r.get("project"):
                raise KeyError("id/project")
        except (OSError, ValueError, KeyError, TypeError) as e:
            sys.stderr.write(f"wf lock: skipping unreadable reservation {f.name}: {e}\n")
            continue
        if resource is not None:
            r["resource"] = resource  # the folder decides, not the file
        out.append(r)
    return out


def _write_reservation(reg: Path, r: dict, new: bool = False) -> None:
    d = _res_dir(reg, _res_of(r))
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{r['id']}.json"
    data = json.dumps(r, indent=1, ensure_ascii=False)
    if new:  # O_EXCL: two writers can never create the same id
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        return
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, p)


def _span(r: dict) -> tuple[datetime.datetime, datetime.datetime]:
    return (datetime.datetime.fromisoformat(r["start"]),
            datetime.datetime.fromisoformat(r["end"]))


def _state(r: dict, now: datetime.datetime) -> str:
    s, e = _span(r)
    if r.get("released"):
        return "released"
    if s <= now < e:
        return "LIVE"
    return "future" if now < s else "expired"


def blockers(items: list[dict], resource: str, project: str, amount: float,
             exclusive: bool, start: datetime.datetime, end: datetime.datetime,
             ignore_id: str | None = None) -> list[dict]:
    """Other projects' unreleased reservations of `resource` overlapping
    [start, end) that are in the way. Own-project bookings never block."""
    cap = _capacity(resource)
    out = []
    for r in items:
        if _res_of(r) != resource or r.get("project") == project or r.get("released"):
            continue
        if ignore_id and r.get("id") == ignore_id:
            continue
        s, e = _span(r)
        if not (s < end and start < e):
            continue
        if (r.get("exclusive") or exclusive or cap is None
                or _amount_of(r) + float(amount or 0) > cap):
            out.append(r)
    return out


def _fmt_reservation(r: dict, now: datetime.datetime) -> str:
    amt = _amount_of(r)
    unit = " GB" if _res_of(r) == "gpu" else ""
    return (f"{r.get('id', '?'):<8} {_state(r, now):<8} {_res_of(r):<10} "
            f"{r.get('project', '?'):<14} {r.get('start')} -> {r.get('end')}"
            f"{f'  {amt:g}{unit}' if amt else ''}{' exclusive' if r.get('exclusive') else ''}"
            f"  {r.get('purpose', '')}")


def cmd_reserve(reg: Path, resource: str, project: str, purpose: str, until: str,
                start: str | None = None, amount: float = 0.0, exclusive: bool = False,
                force: bool = False, now: datetime.datetime | None = None) -> int:
    now = now or _now()
    s = parse_when(start, now) if start else now
    e = parse_when(until, now)
    if e <= s:
        _die("--until must be after the start")
    b = blockers(load_reservations(reg, resource), resource, project, amount, exclusive, s, e)
    if b and not force:
        print("CLASH, not reserved:")
        for r in b:
            print("  " + _fmt_reservation(r, now))
        return BLOCKED
    rid = uuid.uuid4().hex[:8]
    rec = {"id": rid, "project": project, "purpose": purpose,
           "start": s.strftime(RES_FMT), "end": e.strftime(RES_FMT),
           "vram_gb" if resource == "gpu" else "amount": float(amount or 0),
           "exclusive": bool(exclusive), "host": socket.gethostname(),
           "made": now.strftime(RES_FMT)}
    if resource != "gpu":
        rec["resource"] = resource
    _write_reservation(reg, rec, new=True)
    print(rid)
    sys.stderr.write(f"wf lock: reserved {resource} until {rec['end']} — schedule a "
                     "wake-up for that time (orchestration.schedule_wakeup_for_timed_waits)\n")
    return 0


def _own(reg: Path, rid: str, project: str) -> dict:
    rows = {r["id"]: r for r in load_reservations(reg)}
    if rid not in rows:
        _die(f"no reservation {rid}")
    r = rows[rid]
    if r.get("project") != project:
        _die(f"reservation {rid} belongs to {r.get('project')!r}, not {project!r} — "
             "never touch another project's reservation", code=BLOCKED)
    return r


def cmd_extend(reg: Path, rid: str, project: str, until: str,
               now: datetime.datetime | None = None) -> int:
    """Extend only into free time: an extension that would run over another
    project's booking is refused (book once honestly; never extend over a slot)."""
    now = now or _now()
    r = _own(reg, rid, project)
    if r.get("released"):
        _die(f"reservation {rid} is already released — reserve again")
    _, old_end = _span(r)
    new_end = parse_when(until, now)
    if new_end <= old_end:
        _die("--until must be later than the current end (release early instead)")
    b = blockers(load_reservations(reg, _res_of(r)), _res_of(r), project, _amount_of(r),
                 bool(r.get("exclusive")), old_end, new_end, ignore_id=rid)
    if b:
        print("CLASH, not extended (would run over another booking):")
        for x in b:
            print("  " + _fmt_reservation(x, now))
        return BLOCKED
    r["end"] = new_end.strftime(RES_FMT)
    _write_reservation(reg, r)
    print(_fmt_reservation(r, now))
    return 0


def cmd_unreserve(reg: Path, rid: str, project: str,
                  now: datetime.datetime | None = None) -> int:
    now = now or _now()
    r = _own(reg, rid, project)
    r["released"] = now.strftime(RES_FMT)
    r["end"] = min(r["end"], now.strftime(RES_FMT))
    _write_reservation(reg, r)
    print(_fmt_reservation(r, now))
    return 0


def cmd_status(reg: Path, resource: str, project: str, amount: float = 0.0,
               exclusive: bool = False, now: datetime.datetime | None = None) -> int:
    now = now or _now()
    b = blockers(load_reservations(reg, resource), resource, project, amount, exclusive,
                 now, now + datetime.timedelta(minutes=1))
    if not b:
        print("clear")
        return 0
    for r in b:
        print("BLOCKED by " + _fmt_reservation(r, now))
    return BLOCKED


def cmd_resources(reg: Path) -> int:
    now = _now()
    items = load_reservations(reg)
    if not items:
        print(f"no reservations in {reg}")
        return 0
    for r in items:
        print(_fmt_reservation(r, now))
    return 0


def _selftest_resources(problems: list[str]) -> None:
    t0 = datetime.datetime(2026, 1, 1, 12, 0)
    saved = {k: os.environ.pop(k, None) for k in
             ("WF_LOCK_CAPACITY_GPU", "GPU_CARD_GB", "WF_LOCK_CAPACITY_TEST_SERVER")}
    try:
        with tempfile.TemporaryDirectory() as dd, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            reg = Path(dd)
            # R1 reserve on empty registry; file is gpu_reserve.py-shaped
            if cmd_reserve(reg, "gpu", "proj-a", "train", "+2h", amount=6, now=t0) != 0:
                problems.append("R1: reserve on empty registry failed")
            files = list(reg.glob("*.json"))
            rec = json.loads(files[0].read_text()) if files else {}
            for k in ("id", "project", "purpose", "start", "end", "vram_gb", "exclusive", "host", "made"):
                if k not in rec:
                    problems.append(f"R1: gpu record lacks gpu_reserve field {k!r}")
            if "resource" in rec:
                problems.append("R1: gpu record carries a resource field (breaks byte-compat)")
            a_id = rec.get("id", "")
            # R2 no capacity known -> any overlapping other-project booking blocks
            if cmd_reserve(reg, "gpu", "proj-b", "clip", "+1h", amount=4, now=t0) != BLOCKED:
                problems.append("R2: overlap without a capacity did not block")
            # R3 with capacity: fits -> ok; overflow -> blocked; exclusive -> blocked
            os.environ["GPU_CARD_GB"] = "16"
            if cmd_status(reg, "gpu", "proj-b", amount=4, now=t0) != 0:
                problems.append("R3: 6+4 GB on a 16 GB card was blocked")
            if cmd_status(reg, "gpu", "proj-b", amount=10, now=t0) != BLOCKED:
                problems.append("R3: 6+10 GB (> 15 usable) was not blocked")
            if cmd_status(reg, "gpu", "proj-b", amount=1, exclusive=True, now=t0) != BLOCKED:
                problems.append("R3: exclusive request did not block on a live booking")
            # R4 own project never blocks itself
            if cmd_status(reg, "gpu", "proj-a", amount=15, exclusive=True, now=t0) != 0:
                problems.append("R4: own project's booking blocked itself")
            # R5 future window: a booking later blocks an extension into it
            if cmd_reserve(reg, "gpu", "proj-b", "slot", "2026-01-01T15:00",
                           start="2026-01-01T14:30", amount=12, now=t0) != 0:
                problems.append("R5: future non-overlapping window was refused")
            if cmd_extend(reg, a_id, "proj-a", "2026-01-01T15:00", now=t0) != BLOCKED:
                problems.append("R5: extension over another project's slot was not refused")
            if cmd_extend(reg, a_id, "proj-a", "2026-01-01T14:30", now=t0) != 0:
                problems.append("R5: extension into free time was refused")
            # R6 never touch another project's reservation
            try:
                cmd_unreserve(reg, a_id, "proj-b", now=t0)
                problems.append("R6: another project released proj-a's reservation")
            except SystemExit as e:
                if e.code != BLOCKED:
                    problems.append(f"R6: wrong exit for foreign release: {e.code}")
            # R7 release ends it; history file kept
            cmd_unreserve(reg, a_id, "proj-a", now=t0 + datetime.timedelta(minutes=30))
            os.environ.pop("GPU_CARD_GB", None)
            t1 = t0 + datetime.timedelta(minutes=31)
            if cmd_status(reg, "gpu", "proj-d", amount=1, now=t1) != 0:
                problems.append("R7: released booking still blocked")
            if not (reg / f"{a_id}.json").is_file():
                problems.append("R7: release deleted the history file")
            # R8 expired booking stops blocking
            if cmd_status(reg, "gpu", "proj-d", amount=1,
                          now=datetime.datetime(2026, 1, 1, 16, 0)) != 0:
                problems.append("R8: expired booking still blocked")
            # R9 other resources are independent and tagged
            if cmd_reserve(reg, "test-server", "proj-b", "boot", "+1h", now=t0) != 0:
                problems.append("R9: distinct resource was blocked by gpu bookings")
            if cmd_status(reg, "test-server", "proj-a", now=t0) != BLOCKED:
                problems.append("R9: test-server booking did not block another project")
            if list((reg / "test-server").glob("*.json")) == [] or \
                    any(json.loads(f.read_text()).get("resource") for f in reg.glob("*.json")):
                problems.append("R9: non-GPU booking not isolated in its own sub-folder "
                                "(gpu_reserve.py would read it as a GPU booking)")
            # R10 a gpu_reserve.py-written file (no resource field) is read as gpu
            (reg / "legacy01.json").write_text(json.dumps({
                "id": "legacy01", "project": "proj-c", "purpose": "eval", "start": "2026-01-01T20:00",
                "end": "2026-01-01T21:00", "vram_gb": 15.0, "exclusive": True, "host": "x", "made": "x"}))
            if cmd_status(reg, "gpu", "proj-a", now=datetime.datetime(2026, 1, 1, 20, 30)) != BLOCKED:
                problems.append("R10: a gpu_reserve.py record was not honoured")
            (reg / "junk.json").write_text("{not json")
            load_reservations(reg)  # must skip, not crash
            # R11 time parsing
            if parse_when("+90m", t0) != datetime.datetime(2026, 1, 1, 13, 30):
                problems.append("R11: +90m misparsed")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def selftest() -> int:
    problems: list[str] = []
    with tempfile.TemporaryDirectory() as dd:
        reg = Path(dd) / "locks"

        # 1. claim succeeds on empty registry
        if cmd_claim(reg, "src/auth/**", "w1", None) != 0:
            problems.append("1: first claim on empty registry did not succeed")

        # 2. a second claim on the SAME module by a different worker is rejected,
        #    registry unchanged
        before = (reg / LEASES_FILE).read_text()
        if cmd_claim(reg, "src/auth/**", "w2", None) != 1:
            problems.append("2: same-module claim by another worker was not rejected")
        if (reg / LEASES_FILE).read_text() != before:
            problems.append("2: rejected claim mutated the registry (not fail-closed)")

        # 3. sibling sub-tree claim by a different worker SUCCEEDS
        if cmd_claim(reg, "src/billing/**", "w2", None) != 0:
            problems.append("3: sibling subtree was falsely blocked")

        # 4. a file claim INSIDE a claimed module by a different worker is rejected
        if cmd_claim(reg, "src/auth/login.py", "w3", None) != 1:
            problems.append("4: file inside a claimed module was not rejected")

        # 5. a shared-file claim does not block a disjoint module, but blocks a
        #    second claim of the same file
        if cmd_claim(reg, "package.json", "w4", None) != 0:
            problems.append("5a: shared-file claim on free path did not succeed")
        if cmd_claim(reg, "src/api/**", "w5", None) != 0:
            problems.append("5b: disjoint module was blocked by a shared-file claim")
        if cmd_claim(reg, "package.json", "w6", None) != 1:
            problems.append("5c: second package.json claim was not blocked")

        # 6. re-claim by the SAME worker is idempotent
        n_before = len(load_leases(reg))
        if cmd_claim(reg, "src/auth/**", "w1", None) != 0:
            problems.append("6: re-claim by same worker was not idempotent (exit)")
        if len(load_leases(reg)) != n_before:
            problems.append("6: re-claim by same worker duplicated the lease")

        # 7. release clears the lease so a previously-blocked worker can claim
        cmd_release(reg, "src/auth/**", "w1", all_=False)
        if cmd_check(reg, "src/auth/**") != 0:
            problems.append("7a: release did not clear the auth lease")
        if cmd_claim(reg, "src/auth/**", "w2", None) != 0:
            problems.append("7b: previously-blocked worker could not claim after release")

        # 8. check mirrors claim's conflict decision across a battery of cases
        with tempfile.TemporaryDirectory() as dd2:
            reg2 = Path(dd2) / "locks"
            cmd_claim(reg2, "src/auth/**", "h1", None)
            cmd_claim(reg2, "shared/config.yaml", "h1", None)
            cases = [
                ("src/auth/sub/**", True),    # nested under module → overlap
                ("src/auth/login.py", True),  # file inside module → overlap
                ("src/authz/**", False),      # segment-distinct sibling → clear
                ("src/billing/**", False),    # disjoint → clear
                ("shared/config.yaml", True), # same exact shared file → overlap
                ("shared/configy.yaml", False),  # near-miss filename → clear
                ("src/**", True),             # parent module contains auth → overlap
            ]
            for glob, expect_conflict in cases:
                claim_blocked = (overlaps(load_leases(reg2), glob,
                                          exclude_worker="other") != [])
                check_overlap = (cmd_check(reg2, glob) == 1)
                if claim_blocked != expect_conflict:
                    problems.append(f"8: conflict decision wrong for {glob!r} "
                                    f"(got {claim_blocked}, want {expect_conflict})")
                if check_overlap != claim_blocked:
                    problems.append(f"8: check disagrees with claim for {glob!r}")

    _selftest_resources(problems)

    if problems:
        print("wf lock selftest: FAIL — " + "; ".join(problems))
        return 1
    print("wf lock selftest: PASS (claim/reject/sibling/file-in-module, "
          "shared-file carve-out, idempotent re-claim, release-then-claim, "
          "check mirrors claim; resources: gpu_reserve.py-compatible records, "
          "capacity/exclusive/own-project rules, no extension over another slot, "
          "no touching others' bookings, release + expiry, other resources, "
          "legacy records honoured, junk skipped)")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="wf lock")
    ap.add_argument("action", nargs="?",
                    choices=["claim", "release", "check", "list",
                             "reserve", "extend", "unreserve", "status", "resources"])
    ap.add_argument("glob", nargs="?",
                    help="path-glob module or exact file claim; a resource name; or a reservation id")
    ap.add_argument("--worker", default=None, help="worker/lease owner id")
    ap.add_argument("--note", default=None, help="claim: optional note")
    ap.add_argument("--all", action="store_true",
                    help="release: drop all leases owned by --worker")
    ap.add_argument("--dir", default=None,
                    help="registry dir (default: <repo>/.bmad/locks)")
    ap.add_argument("--purpose", default=None, help="reserve: what the job is (required)")
    ap.add_argument("--until", default=None,
                    help="reserve/extend: end time, local ISO or +N[m|h|d] (required)")
    ap.add_argument("--start", default=None, help="reserve: later start (default now)")
    ap.add_argument("--amount", type=float, default=0.0,
                    help="reserve/status: share of a shareable resource (gpu: VRAM GB)")
    ap.add_argument("--exclusive", action="store_true",
                    help="reserve/status: needs the whole resource")
    ap.add_argument("--force", action="store_true",
                    help="reserve: record even on a clash (say why in --purpose)")
    ap.add_argument("--registry", default=None,
                    help="resource registry dir (default: $WF_LOCK_REGISTRY, $GPU_RESERVATIONS_DIR, or ~/.wf/locks)")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if not args.action:
        ap.error("an action (claim|release|check|list|reserve|extend|unreserve|status|resources) "
                 "or --selftest is required")

    if args.action in ("reserve", "extend", "unreserve", "status", "resources"):
        reg = Path(args.registry).expanduser() if args.registry else _default_registry()
        if args.action == "resources":
            return cmd_resources(reg)
        if not args.glob:
            what = "<id>" if args.action in ("extend", "unreserve") else "<resource>"
            ap.error(f"'{args.action}' requires a {what} argument")
        if not args.worker:
            ap.error(f"'{args.action}' requires --worker (your project)")
        if args.action == "status":
            return cmd_status(reg, args.glob, args.worker, args.amount, args.exclusive)
        if args.action == "unreserve":
            return cmd_unreserve(reg, args.glob, args.worker)
        if not args.until:
            ap.error(f"'{args.action}' requires --until")
        if args.action == "extend":
            return cmd_extend(reg, args.glob, args.worker, args.until)
        if not args.purpose:
            ap.error("'reserve' requires --purpose")
        return cmd_reserve(reg, args.glob, args.worker, args.purpose, args.until,
                           start=args.start, amount=args.amount,
                           exclusive=args.exclusive, force=args.force)

    reg_dir = Path(args.dir) if args.dir else _default_dir()

    if args.action == "list":
        return cmd_list(reg_dir)

    if args.action == "check":
        if not args.glob:
            ap.error("'check' requires a <glob> argument")
        return cmd_check(reg_dir, args.glob)

    if args.action == "claim":
        if not args.glob:
            ap.error("'claim' requires a <glob> argument")
        if not args.worker:
            ap.error("'claim' requires --worker")
        return cmd_claim(reg_dir, args.glob, args.worker, args.note)

    # release
    if not args.worker:
        ap.error("'release' requires --worker")
    if args.all:
        return cmd_release(reg_dir, None, args.worker, all_=True)
    if not args.glob:
        ap.error("'release' requires a <glob> argument or --all")
    return cmd_release(reg_dir, args.glob, args.worker, all_=False)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
