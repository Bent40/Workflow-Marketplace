"""_rule_traits.py — filter the generated rulebook by what the project IS (A3).

A rule may declare `requires_traits: [ui | service | deploy]` in core/rules.
An activation profile (core/activations/<id>.yaml) may declare
`traits: [...]`: the kinds of surface that project type has. When a project's
activation profile is known, a rule whose traits the project has NONE of is
left out of the project's generated CLAUDE.generated.md (and so of its spine).

Fail-open toward MORE rules, never fewer:
  * no activation profile, an unknown one, or one without a `traits:` key
    -> no filtering (every rule ships, as before);
  * a rule without `requires_traits` always ships.

Used by wf scaffold, wf install and wf start; validated by generate-adapters
(rule side) and `wf start --check` (profile side). Pure apart from reading
core/; stdlib + PyYAML only.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RULES_DIR = REPO_ROOT / "core" / "rules"
ACTIVATIONS_DIR = REPO_ROOT / "core" / "activations"

# ui      — a browser / screen UI people use (e2e, a11y, browser storage, UI language)
# service — a network service or app backend (auth, SQL, list endpoints)
# deploy  — the project is deployed as a running service/image
KNOWN_TRAITS = ("ui", "service", "deploy")

_MARK_RE = re.compile(r"^<!-- rule:(\S+) severity:\w+ -->$")


def _yaml(path: Path):
    try:
        import yaml  # type: ignore
    except ImportError:
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return None


def profile_traits(activation: str | None) -> set[str] | None:
    """The activation profile's traits, or None meaning 'do not filter'."""
    if not activation:
        return None
    data = _yaml(ACTIVATIONS_DIR / f"{activation}.yaml")
    if not isinstance(data, dict) or "traits" not in data:
        return None
    traits = data.get("traits") or []
    if not isinstance(traits, list):
        return None
    return {str(t) for t in traits}


def rule_traits() -> dict[str, list[str]]:
    """rule id -> its requires_traits (only rules that declare some)."""
    out: dict[str, list[str]] = {}
    for path in sorted(RULES_DIR.glob("*.yaml")):
        data = _yaml(path)
        if isinstance(data, dict) and data.get("requires_traits"):
            out[str(data.get("id") or path.stem)] = [str(t) for t in data["requires_traits"]]
    return out


def excluded_rule_ids(traits: set[str] | None,
                      table: dict[str, list[str]] | None = None) -> set[str]:
    """Rules to leave out for a project with `traits` (None -> leave none out)."""
    if traits is None:
        return set()
    table = rule_traits() if table is None else table
    return {rid for rid, need in table.items() if not set(need) & traits}


def filter_rulebook(text: str, drop: set[str]) -> str:
    """Remove each dropped rule's section from a rendered Claude rulebook.
    A section is the `## ` heading line above the rule's marker comment up to
    (not including) the next heading of level 1-2. Text outside rule sections
    is kept byte-for-byte."""
    if not drop:
        return text
    lines = text.splitlines(keepends=True)
    keep = [True] * len(lines)
    for i, line in enumerate(lines):
        m = _MARK_RE.match(line.strip())
        if not m or m.group(1) not in drop:
            continue
        start = i - 1 if i and lines[i - 1].startswith("## ") else i
        end = i + 1
        while end < len(lines) and not re.match(r"^#{1,2} ", lines[end]):
            end += 1
        for j in range(start, end):
            keep[j] = False
    return "".join(l for l, k in zip(lines, keep) if k)


def activation_from_boot(project: Path) -> str | None:
    """The confirmed activation profile recorded by wf start, if any."""
    try:
        boot = json.loads((project / "_workflow" / "boot.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    act = boot.get("activation") if isinstance(boot, dict) else None
    if isinstance(act, dict) and act.get("confirmed") and act.get("profile"):
        return str(act["profile"])
    return None


def filtered_for(text: str, activation: str | None) -> tuple[str, set[str]]:
    """(filtered rulebook, dropped ids) for an activation profile."""
    drop = excluded_rule_ids(profile_traits(activation))
    return filter_rulebook(text, drop), drop


def selftest() -> list[str]:
    problems: list[str] = []
    book = ("# T\n\nintro\n\n"
            "## Keep me.\n<!-- rule:a.keep severity:high -->\n\nbody a\n\n"
            "## Drop me.\n<!-- rule:b.ui severity:medium -->\n\nbody b\n\n"
            "## Keep too.\n<!-- rule:c.keep severity:low -->\n\nbody c\n")
    table = {"b.ui": ["ui"], "d.svc": ["service", "deploy"]}
    if excluded_rule_ids(None, table):
        problems.append("traits None must exclude nothing (fail-open)")
    if excluded_rule_ids({"ui"}, table) != {"d.svc"}:
        problems.append("ui project must keep the ui rule and drop the service rule")
    if excluded_rule_ids({"deploy"}, table) != {"b.ui"}:
        problems.append("any-match: a deploy project keeps a service-or-deploy rule")
    out = filter_rulebook(book, {"b.ui"})
    if "Drop me" in out or "body b" in out or "b.ui" in out:
        problems.append("filter_rulebook left the dropped section in")
    if "body a" not in out or "body c" not in out or "intro" not in out:
        problems.append("filter_rulebook removed text it should keep")
    if filter_rulebook(book, set()) != book:
        problems.append("empty drop set must return the text unchanged")
    if profile_traits(None) is not None or profile_traits("no-such-profile") is not None:
        problems.append("missing/unknown activation must mean no filtering")
    return problems


if __name__ == "__main__":
    import sys
    p = selftest()
    for x in p:
        print(f"  FAIL: {x}")
    print("_rule_traits selftest: " + ("PASS" if not p else f"FAIL ({len(p)})"))
    sys.exit(1 if p else 0)
