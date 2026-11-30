#!/usr/bin/env python3
"""Pin parse_stream_for_trigger against the stream shapes Claude Code 2.1.223
actually prints with --include-partial-messages (captured on Windows,
2026-11-22). Run: python3 test_parse_stream.py"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_triggers import parse_stream_for_trigger, stream_problem, skill_loaded  # noqa: E402

NAME = "bmad-party-mode-skill-a8e3e45b"


def se(event):
    return {"type": "stream_event", "event": event}


HEAD = [
    {"type": "system", "subtype": "init", "skills": [NAME]},
    {"type": "system", "subtype": "status", "status": "requesting"},
    {"type": "rate_limit_event"},
    se({"type": "message_start", "message": {"model": "claude-opus-5"}}),
    se({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
    {"type": "system", "subtype": "thinking_tokens"},
    se({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}}),
    se({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "x"}}),
    # the per-block assistant event that used to end the run as "not triggered"
    {"type": "assistant", "message": {"model": "claude-opus-5", "content": [{"type": "thinking", "thinking": ""}]}},
    se({"type": "content_block_stop", "index": 0}),
]


def tool(name, inp, idx=1):
    js = json.dumps(inp)
    return [
        se({"type": "content_block_start", "index": idx, "content_block": {"type": "tool_use", "name": name, "input": {}}}),
        se({"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": js[:10]}}),
        se({"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": js[10:]}}),
        {"type": "assistant", "message": {"model": "claude-opus-5", "content": [{"type": "tool_use", "name": name, "input": inp}]}},
        se({"type": "content_block_stop", "index": idx}),
    ]


TEXT = [
    se({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
    se({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Sure"}}),
    {"type": "assistant", "message": {"model": "claude-opus-5", "content": [{"type": "text", "text": "Sure"}]}},
    se({"type": "content_block_stop", "index": 1}),
    se({"type": "message_stop"}),
]
RESULT = [{"type": "result", "subtype": "success", "is_error": False, "result": "Sure"}]


def run(events, chunk=None):
    raw = "".join(json.dumps(e) + "\n" for e in events)
    buf, decided, state = "", None, {}
    step = chunk or len(raw)
    for i in range(0, len(raw), step):  # feed in chunks like the pipe does
        buf += raw[i:i + step]
        decided, buf = parse_stream_for_trigger(buf, NAME, state)
        if decided is not None:
            break
    return decided, raw


cases = [
    ("Ben's real prefix alone is UNDECIDED, not 'no'", HEAD, None),
    ("thinking then Skill(our skill) -> yes", HEAD + tool("Skill", {"skill": NAME}) + RESULT, True),
    ("thinking then Read(our SKILL.md, Windows path) -> yes",
     HEAD + tool("Read", {"file_path": f"C:\\\\x\\\\.claude\\\\skills\\\\{NAME}\\\\SKILL.md"}) + RESULT, True),
    ("Read of another file, then Skill(ours) -> yes",
     HEAD + tool("Read", {"file_path": "C:\\\\x\\\\README.md"}) + tool("Skill", {"skill": NAME}, 2) + RESULT, True),
    ("thinking then text then end -> no", HEAD + TEXT + RESULT, False),
    ("text in one message, Skill in the next -> yes",
     HEAD + TEXT + [se({"type": "message_start", "message": {}})] + tool("Skill", {"skill": NAME}) + RESULT, True),
    ("first tool is Bash -> no", HEAD + tool("Bash", {"command": "ls"}) + RESULT, False),
    ("Glob then Skill(ours) -> yes (looking around first is allowed)",
     HEAD + tool("Glob", {"pattern": "*"}) + tool("Skill", {"skill": NAME}, 2) + RESULT, True),
    ("four other tools before anything -> no",
     HEAD + sum((tool("Bash", {"command": str(i)}, i + 1) for i in range(4)), []) + tool("Skill", {"skill": NAME}, 9) + RESULT, False),
    ("Skill on a different skill -> no", HEAD + tool("Skill", {"skill": "code-review"}) + RESULT, False),
]
fails = 0
for label, events, want in cases:
    for chunk in (None, 97):
        got, raw = run(events, chunk)
        if got is not want:
            fails += 1
            print(f"FAIL {label} (chunk={chunk}): got {got}, want {want}")
    if want is not None and stream_problem(run(events)[1]):
        fails += 1
        print(f"FAIL {label}: stream_problem flagged a real model turn")
raw_head = "".join(json.dumps(e) + "\n" for e in HEAD)
if skill_loaded(raw_head, NAME) is not True:
    fails += 1; print("FAIL skill_loaded should see the skill in init")
if skill_loaded(raw_head, "other-skill-123") is not False:
    fails += 1; print("FAIL skill_loaded should report a missing skill")
if skill_loaded(json.dumps({"type": "assistant"}) + "\n", NAME) is not None:
    fails += 1; print("FAIL no init event must mean unknown")
print("parse_stream selftest: " + ("PASS" if not fails else f"FAIL ({fails})"))
sys.exit(1 if fails else 0)
