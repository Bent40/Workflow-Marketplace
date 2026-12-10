#!/usr/bin/env python3
"""Offline tests for run_matrix.py aggregation and detection (no claude CLI).
Run: python3 test_matrix.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_matrix as rm  # noqa: E402

TOK = {"ROUTED-aaaaaaaaaaaa": "skill-a", "ROUTED-bbbbbbbbbbbb": "skill-b", "ROUTED-cccccccccccc": "skill-c"}


def stream(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


INIT = {"type": "system", "subtype": "init", "skills": ["skill-a", "skill-b", "skill-c"]}
START = {"type": "stream_event", "event": {"type": "message_start", "message": {"model": "m"}}}


def say(t):
    return {"type": "assistant", "message": {"model": "m", "content": [{"type": "text", "text": t}]}}


OK = {"type": "result", "subtype": "success", "is_error": False, "result": ""}


def o(run, fired, err=None):
    return {"run": run, "fired": fired, "signals": {}, "error": err}


class Detection(unittest.TestCase):
    def test_canary_attributes_the_right_skill(self):
        out = rm.judge_matrix_run(stream(INIT, START, say("ROUTED-bbbbbbbbbbbb"), OK), TOK, "skill-a")
        self.assertEqual(out["fired"], ["skill-b"])
        self.assertEqual(out["signals"], {"skill-b": ["canary"]})

    def test_tool_signal_and_two_skills(self):
        tool = {"type": "assistant", "message": {"model": "m", "content": [
            {"type": "tool_use", "name": "Skill", "input": {"skill": "skill-c"}}]}}
        out = rm.judge_matrix_run(stream(INIT, START, tool, say("ROUTED-aaaaaaaaaaaa"), OK), TOK, "skill-a")
        self.assertEqual(out["fired"], ["skill-a", "skill-c"])
        self.assertEqual(out["signals"]["skill-c"], ["tool"])

    def test_none_fired_and_unmeasured(self):
        self.assertEqual(rm.judge_matrix_run(stream(INIT, START, say("hello"), OK), TOK, "skill-a")["fired"], [])
        self.assertIsNone(rm.judge_matrix_run("", TOK, "skill-a")["fired"])
        err = stream(INIT, {"type": "result", "subtype": "success", "is_error": True, "result": "401"})
        self.assertIsNone(rm.judge_matrix_run(err, TOK, "skill-a")["fired"])

    def test_outside_skill_is_named_not_none(self):
        # Claude Code's own built-in code-review taking the prompt must show as
        # outside:code-review, not "none"; an installed skill stays itself.
        call = lambda n: {"type": "assistant", "message": {"model": "m", "content": [
            {"type": "tool_use", "name": "Skill", "input": {"skill": n}}]}}
        out = rm.judge_matrix_run(stream(INIT, START, call("code-review"), OK), TOK, "skill-a")
        self.assertEqual(out["fired"], ["outside:code-review"])
        self.assertEqual(out["signals"], {"outside:code-review": ["outside"]})
        inst = rm.judge_matrix_run(stream(INIT, START, call("skill-b"), OK), TOK, "skill-a")
        self.assertEqual(inst["fired"], ["skill-b"])  # negative control: installed is not outside
        q = {"query": "q", "skill": "skill-a", "should_trigger": True}
        sc = rm.score_query(q, [dict(out, run=i) for i in range(3)], 3, 0.5)
        self.assertEqual((sc["pass"], sc["failure"], sc["stolen_by"]),
                         (False, "stolen", ["outside:code-review"]))

    def test_browsing_skill_files_is_not_a_fire(self):
        # The model Reads three SKILL.md files looking for a story skill; the
        # tool results echo every canary. None of them was loaded.
        def read(n):
            return {"type": "assistant", "message": {"model": "m", "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": f"/p/.claude/skills/{n}/SKILL.md"}}]}}
        def res(tok):
            return {"type": "user", "message": {"content": [
                {"type": "tool_result", "content": f"body ... reply with {tok}"}]}}
        toks = list(TOK)
        raw = stream(INIT, START, read("skill-a"), res(toks[0]), read("skill-b"), res(toks[1]),
                     read("skill-c"), res(toks[2]), say("No story skill here."), OK)
        self.assertEqual(rm.judge_matrix_run(raw, TOK, "skill-a")["fired"], [])
        # negative control: when the model then says skill-b's canary, skill-b fired
        raw2 = stream(INIT, START, read("skill-a"), res(toks[0]), read("skill-b"), res(toks[1]),
                      say(toks[1]), OK)
        self.assertEqual(rm.judge_matrix_run(raw2, TOK, "skill-a")["fired"], ["skill-b"])
        # a single Read is still a load (unchanged rule)
        raw3 = stream(INIT, START, read("skill-c"), res(toks[2]), say("ok"), OK)
        self.assertEqual(rm.judge_matrix_run(raw3, TOK, "skill-a")["fired"], ["skill-c"])

    def test_negative_control_wrong_canary(self):
        out = rm.judge_matrix_run(stream(INIT, START, say("ROUTED-dddddddddddd"), OK), TOK, "skill-a")
        self.assertEqual(out["fired"], [])
        near = rm.judge_matrix_run(stream(INIT, START, say("ROUTED-aaaaaaaaaazz"), OK), TOK, "skill-a")
        self.assertEqual(near["fired"], [])  # a fuzzy/prefix matcher would wrongly say skill-a


class Aggregation(unittest.TestCase):
    def setUp(self):
        qa = {"query": "plan a party", "skill": "skill-a", "should_trigger": True}
        qa2 = {"query": "brainstorm", "skill": "skill-a", "should_trigger": True}
        qb_neg = {"query": "review code", "skill": "skill-b", "should_trigger": False}
        qc = {"query": "write tests", "skill": "skill-c", "should_trigger": True}
        self.results = [
            # a fires twice; once a AND b fire on the same run
            rm.score_query(qa, [o(0, ["skill-a"]), o(1, ["skill-a", "skill-b"]), o(2, [])], 3, 0.5),
            # b steals a's query
            rm.score_query(qa2, [o(0, ["skill-b"]), o(1, ["skill-b"]), o(2, ["skill-a"])], 3, 0.5),
            # b fires on its own should-not query
            rm.score_query(qb_neg, [o(0, ["skill-b"]), o(1, ["skill-b"]), o(2, [])], 3, 0.5),
            # c: one unmeasured run, one none -> missed
            rm.score_query(qc, [o(0, None, "401"), o(1, []), o(2, [])], 3, 0.5),
        ]

    def test_confusion_table(self):
        self.assertEqual(rm.confusion_table(self.results), {
            "not skill-b": {"none": 1, "skill-b": 2},
            "skill-a": {"none": 1, "skill-a": 3, "skill-b": 3},
            "skill-c": {"none": 2},
        })

    def test_verdicts(self):
        r = {x["query"]: x for x in self.results}
        self.assertTrue(r["plan a party"]["pass"])
        self.assertEqual(r["plan a party"]["also_fired"], ["skill-b"])
        self.assertEqual((r["brainstorm"]["failure"], r["brainstorm"]["stolen_by"]), ("stolen", ["skill-b"]))
        self.assertEqual(r["review code"]["failure"], "false-fire")
        self.assertEqual((r["write tests"]["failure"], r["write tests"]["errored_runs"], r["write tests"]["runs"]),
                         ("missed", 1, 2))
        s = rm.summarize(self.results)
        self.assertEqual((s["passed"], s["failed"], s["errored_runs"], s["multi_fire_runs"]), (1, 3, 1, 1))

    def test_all_unmeasured_never_passes(self):
        r = rm.score_query({"query": "x", "skill": "skill-b", "should_trigger": False}, [o(0, None, "e")], 1, 0.5)
        self.assertFalse(r["pass"])
        self.assertEqual(r["failure"], "unmeasured")

    def test_report_renders(self):
        out = {"run_id": "t", "skill_count": 3, "runs_per_query": 3, "isolation": "local", "threshold": 0.5,
               "results": self.results, "confusion": rm.confusion_table(self.results),
               "summary": rm.summarize(self.results)}
        md = rm.render_report(out)
        self.assertIn("| skill-a | 3 | 3 | 1 |", md)
        self.assertIn("**stolen**", md)
        self.assertIn("**false-fire**", md)


class Discovery(unittest.TestCase):
    def test_queries_from_triggers_round_robin(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name, n in (("alpha", 3), ("beta", 2)):
                (root / name / "evals").mkdir(parents=True)
                (root / name / "SKILL.md").write_text(
                    f"---\nname: {name}\ndescription: Use for {name}.\n---\nbody\n", encoding="utf-8")
                (root / name / "evals" / "triggers.json").write_text(json.dumps(
                    [{"query": f"{name}{i}", "should_trigger": i == 0} for i in range(n)]), encoding="utf-8")
            (root / "gamma").mkdir()
            (root / "gamma" / "SKILL.md").write_text("---\nname: gamma\ndescription: g\n---\n", encoding="utf-8")
            skills = rm.discover_skills(root, None)
            self.assertEqual(sorted(skills), ["alpha", "beta"])  # gamma has no triggers.json
            qs = rm.build_queries(skills, 3)
            self.assertEqual([q["query"] for q in qs], ["alpha0", "beta0", "alpha1"])
            self.assertEqual([q["should_trigger"] for q in qs], [True, True, False])
            sub = rm.discover_skills(root, ["alpha", "gamma"])  # a listed skill without triggers still competes
            self.assertEqual(sorted(sub), ["alpha", "gamma"])
            self.assertEqual(len(rm.build_queries(sub)), 3)


if __name__ == "__main__":
    unittest.main(verbosity=1)
