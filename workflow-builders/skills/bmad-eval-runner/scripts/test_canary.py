#!/usr/bin/env python3
"""Offline tests for canary trigger detection in run_triggers.py (no claude CLI).
Run: python3 test_canary.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_triggers as rt  # noqa: E402
from utils import canary_hits, new_canary  # noqa: E402

NAME = "bmad-party-mode-skill-a8e3e45b"
TOKEN = "TRIGGER-LOADED-0123456789ab"


def se(event):
    return {"type": "stream_event", "event": event}


INIT = [{"type": "system", "subtype": "init", "skills": [NAME]},
        se({"type": "message_start", "message": {"model": "claude-opus-5"}})]
RESULT_OK = {"type": "result", "subtype": "success", "is_error": False, "result": "ok"}


def text(t):
    # partial deltas split the token, the complete assistant event carries it whole
    half = len(t) // 2
    return [se({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t[:half]}}),
            se({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t[half:]}}),
            {"type": "assistant", "message": {"model": "claude-opus-5", "content": [{"type": "text", "text": t}]}}]


def tool(name, inp):
    return [{"type": "assistant", "message": {"model": "claude-opus-5",
                                              "content": [{"type": "tool_use", "name": name, "input": inp}]}}]


def judge(events, token=TOKEN):
    raw = "".join(json.dumps(e) + "\n" for e in events)
    state = {}
    decided, _ = rt.parse_stream_for_trigger(raw, NAME, state, token)
    return rt.judge_stream(raw, NAME, token, decided, state.get("signals", []))


class Canary(unittest.TestCase):
    def test_canary_present_triggers(self):
        out = judge(INIT + text(TOKEN) + [{**RESULT_OK, "result": TOKEN}])
        self.assertIs(out["triggered"], True)
        self.assertEqual(out["signals"], ["canary"])

    def test_no_canary_no_tool_is_not_triggered(self):
        out = judge(INIT + text("Sure, here is a plan.") + [RESULT_OK])
        self.assertIs(out["triggered"], False)
        self.assertEqual(out["signals"], [])
        self.assertIsNone(out["error"])

    def test_error_stream_is_unmeasured(self):
        err = [{"type": "system", "subtype": "init", "skills": [NAME]},
               {"type": "assistant", "message": {"model": "<synthetic>",
                                                 "content": [{"type": "text", "text": "API Error: 401"}]}},
               {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 401"}]
        out = judge(err)
        self.assertIsNone(out["triggered"])
        self.assertIn("401", out["error"])

    def test_empty_stream_is_unmeasured(self):
        self.assertIsNone(rt.judge_stream("", NAME, TOKEN, None, [])["triggered"])

    def test_skill_not_loaded_is_unmeasured(self):
        ev = [{"type": "system", "subtype": "init", "skills": ["something-else"]}] + INIT[1:] + text("hi") + [RESULT_OK]
        self.assertIsNone(judge(ev)["triggered"])

    def test_tool_call_without_canary_triggers_via_tool(self):
        out = judge(INIT + tool("Skill", {"skill": NAME}) + [RESULT_OK])
        self.assertIs(out["triggered"], True)
        self.assertEqual(out["signals"], ["tool"])

    def test_both_signals_recorded(self):
        out = judge(INIT + tool("Skill", {"skill": NAME}) + text(TOKEN) + [RESULT_OK])
        self.assertEqual(out["signals"], ["canary", "tool"])

    def test_canary_overrides_early_no(self):
        # four look-around tools make the tool parser say "no", but the canary arrives later
        ev = INIT + sum((tool("Bash", {"command": str(i)}) for i in range(4)), []) + text(TOKEN) + [RESULT_OK]
        out = judge(ev)
        self.assertIs(out["triggered"], True)
        self.assertIn("canary", out["signals"])

    def test_negative_control_wrong_canary_not_matched(self):
        # The stream carries a DIFFERENT run's token: must not count. If the
        # detector matched loosely (e.g. on the prefix), this would trigger.
        other = "TRIGGER-LOADED-ffffffffffff"
        out = judge(INIT + text(other) + [RESULT_OK])
        self.assertIs(out["triggered"], False)
        self.assertEqual(canary_hits("... TRIGGER-LOADED- ...", {TOKEN: NAME}), [])
        # near miss: shares all but the last characters (a truncated/fuzzy match would hit)
        near = TOKEN[:-2] + "zz"
        self.assertIs(judge(INIT + text(near) + [RESULT_OK])["triggered"], False)
        self.assertEqual(canary_hits(near, {TOKEN: NAME}), [])

    def test_negative_control_broken_detector_would_fail(self):
        # Prove the canary test has teeth: with detection disabled (token None)
        # the canary-only stream reads as not triggered, which the first test forbids.
        out = judge(INIT + text(TOKEN) + [RESULT_OK], token=None)
        self.assertIs(out["triggered"], False)

    def test_token_never_in_name_or_description(self):
        with tempfile.TemporaryDirectory() as d:
            tok = new_canary(rt.CANARY_PREFIX)
            path, clean = rt.write_synthetic_skill(Path(d), "demo", "Use when testing.", "abcd1234", tok)
            body = path.read_text(encoding="utf-8")
            front, rest = body.split("---\n", 2)[1], body.split("---\n", 2)[2]
            self.assertNotIn(tok, front)
            self.assertNotIn(tok, clean)
            self.assertIn(tok, rest)

    def test_aggregate_keeps_fields_and_adds_signals(self):
        outcomes = [{"run": 0, "triggered": True, "signals": ["canary"], "error": None},
                    {"run": 1, "triggered": True, "signals": ["tool"], "error": None},
                    {"run": 2, "triggered": True, "signals": ["canary", "tool"], "error": None},
                    {"run": 3, "triggered": None, "signals": [], "error": "boom"},
                    {"run": 4, "triggered": False, "signals": [], "error": None}]
        r = rt.aggregate_query({"query": "q", "should_trigger": True}, outcomes, 6, 0.5)
        for k in ("query", "should_trigger", "trigger_rate", "triggers", "runs", "errored_runs", "pass"):
            self.assertIn(k, r)
        self.assertEqual((r["triggers"], r["runs"], r["errored_runs"]), (3, 4, 2))  # 1 None + 1 missing
        self.assertEqual(r["trigger_signals"], {"canary_only": 1, "tool_only": 1, "both": 1})
        self.assertTrue(r["pass"])
        none = rt.aggregate_query({"query": "q", "should_trigger": False},
                                  [{"run": 0, "triggered": None, "signals": [], "error": "x"}], 1, 0.5)
        self.assertFalse(none["pass"])  # all unmeasured: never a pass, even for should_trigger false


if __name__ == "__main__":
    unittest.main(verbosity=1)
