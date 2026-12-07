import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from patch_harness.demo import run_demo
from patch_harness.run import Outcome


class CycleTests(unittest.TestCase):
    def test_repairs_failed_upper_bound(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            run = run_demo(output)
            failed, fixed = run.candidates
            self.assertEqual(failed.verification[0].outcome, Outcome.CHECK_FAILED)
            self.assertIn("page_size=101", failed.verification[0].detail)
            self.assertEqual(fixed.verification[0].outcome, Outcome.PASSED)
            self.assertEqual(run.stop_reason, "passed")
            self.assertTrue((output / failed.diff).is_file())
            self.assertIn("le=100", (output / fixed.diff).read_text())
            self.assertEqual(json.loads((output / "run.json").read_text())["base_commit"], run.base_commit)

    def test_interruption_retries_same_candidate(self):
        with TemporaryDirectory() as directory:
            run = run_demo(Path(directory) / "run", interrupt_once=True)
            self.assertEqual(len(run.candidates), 2)
            self.assertEqual(
                [check.outcome for check in run.candidates[0].verification],
                [Outcome.RUNNER_INTERRUPTED, Outcome.CHECK_FAILED],
            )
            self.assertEqual(run.stop_reason, "passed")

    def test_exhaustion_keeps_both_diffs(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            run = run_demo(output, never_fix=True)
            self.assertEqual(run.stop_reason, "repair_budget_exhausted")
            self.assertEqual(len(run.candidates), 2)
            for candidate in run.candidates:
                self.assertTrue((output / candidate.diff).is_file())
                self.assertEqual(candidate.verification[-1].outcome, Outcome.CHECK_FAILED)
