#!/usr/bin/env python3
"""Offline tests for generate_report.py grading tallies (no claude CLI).
Only `passed is True` passes; a missing grading.json or a non-bool verdict
(e.g. "Cannot determine") is UNGRADED and must never read as all-passed.
Run: python3 test_report.py"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate_report as gr  # noqa: E402


def build(root: Path, gradings: dict) -> Path:
    """gradings: eval_id -> list of expectations, or None for no grading.json,
    or a raw string written as an (unreadable) grading.json."""
    (root / "run.json").write_text(json.dumps({"skill_name": "fx", "run_id": "r1"}))
    (root / "execution-summary.json").write_text(json.dumps({
        "total": len(gradings), "executed": len(gradings), "exec_failures": 0,
        "results": [{"eval_id": k, "return_code": 0} for k in gradings]}))
    for eid, exps in gradings.items():
        d = root / eid
        d.mkdir()
        if isinstance(exps, str):
            (d / "grading.json").write_text(exps)
        elif exps is not None:
            (d / "grading.json").write_text(json.dumps({"expectations": exps}))
    return root


def exp(passed):
    return {"text": "t", "evidence": "e", "passed": passed}


class Report(unittest.TestCase):
    def run_fixture(self, gradings):
        with tempfile.TemporaryDirectory() as td:
            html, t = gr.render_with_totals(build(Path(td), gradings))
        return html, t, gr.headline(t)

    def test_mixed_fixture_is_not_all_pass(self):
        html, t, head = self.run_fixture({
            "e1": [exp(True), exp(True)],
            "e2": None,
            "e3": [exp("Cannot determine")],
        })
        self.assertNotIn("ALL PASSED", head)
        self.assertNotIn("ALL PASSED", html)
        self.assertEqual(t["passed"], 2)
        self.assertEqual(t["total"], 3)
        self.assertEqual(t["ungraded_exps"], 1)
        self.assertEqual(t["ungraded_evals"], 1)
        self.assertEqual(t["ungraded_eval_ids"], ["e2"])
        self.assertIn("1 evals ungraded", head)
        self.assertIn("1 expectations ungraded", head)
        self.assertIn("UNGRADED", html)

    def test_truthy_non_bool_never_passes(self):
        for v in ("Cannot determine", "yes", 1, "true", None):
            self.assertEqual(gr.expectation_status({"passed": v}), "ungraded", v)
        self.assertEqual(gr.expectation_status({}), "ungraded")
        self.assertEqual(gr.expectation_status({"passed": True}), "pass")
        self.assertEqual(gr.expectation_status({"passed": False}), "fail")

    def test_false_is_failure(self):
        _, t, head = self.run_fixture({"e1": [exp(True), exp(False)]})
        self.assertEqual(t["failed"], 1)
        self.assertTrue(head.startswith("FAILURES"))

    def test_grading_error_is_ungraded_eval(self):
        html, t, head = self.run_fixture({"e1": [exp(True)], "e2": "{not json"})
        self.assertEqual(t["ungraded_evals"], 1)
        self.assertNotIn("ALL PASSED", head)
        self.assertIn("grading error", html)

    def test_negative_control_all_true_is_clean_pass(self):
        _, t, head = self.run_fixture({"e1": [exp(True), exp(True)],
                                       "e2": [exp(True)]})
        self.assertTrue(head.startswith("ALL PASSED"), head)
        self.assertEqual((t["passed"], t["total"], t["ungraded_evals"],
                          t["ungraded_exps"]), (3, 3, 0, 0))
        self.assertNotIn("ungraded", head)


if __name__ == "__main__":
    unittest.main()
