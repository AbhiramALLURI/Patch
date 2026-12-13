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


class RepositoryCycleTests(unittest.TestCase):
    def setUp(self):
        from patch_harness.demo import git

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", check=True)
        self.app = self.repo / "app.py"
        self.app.write_text("limit = 0\n")
        git(self.repo, "add", "app.py", check=True)
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "-m", "Baseline", check=True)
        self.app.write_text("limit = 99\n")
        self.acceptance = self.root / "acceptance.py"
        self.acceptance.write_text("from app import limit\nassert limit == 10\n")

    def run_cycle(self, proposals, *, acceptance=True, runtime_error=False):
        from subprocess import CompletedProcess
        from unittest.mock import Mock, patch

        from patch_harness.repository import run_repository

        model = Mock()
        model.generate.side_effect = proposals

        def verify(work, checks, command, image, timeout):
            self.assertFalse((work / ".git").exists())
            self.assertEqual((checks / "acceptance.py").exists(), acceptance)
            limit = (work / "app.py").read_text().strip()
            code = 2 if runtime_error else int(limit != "limit = 10")
            return CompletedProcess(command, code, limit, "")

        with patch("patch_harness.repository.require_image"), patch(
            "patch_harness.repository.run_repository_check", side_effect=verify,
        ):
            run = run_repository(
                repo=self.repo, file_path="app.py", task="Set limit to 10",
                output=self.root / "run", image="image", model=model,
                acceptance=self.acceptance if acceptance else None,
                regression=[] if acceptance else ["python", "check.py"], timeout=10,
            )
        self.assertEqual(self.app.read_text(), "limit = 99\n")
        return run, model

    def test_baseline_failure_then_repair_against_original_commit(self):
        run, model = self.run_cycle(["limit = 5", "limit = 10"])
        self.assertEqual(run.baseline.outcome, Outcome.CHECK_FAILED)
        self.assertEqual(run.stop_reason, "passed")
        self.assertEqual(run.accepted_diff, "candidate-2.diff")
        accepted = (self.root / "run" / run.accepted_diff).read_text()
        self.assertIn("-limit = 0\n+limit = 10", accepted)
        first, second = model.generate.call_args_list
        self.assertIn("limit = 0", first.kwargs["user_prompt"])
        self.assertEqual(json.loads(second.kwargs["user_prompt"])["source"], "limit = 5\n")
        self.assertIn("limit = 5", json.loads(second.kwargs["user_prompt"])["verification_feedback"])

    def test_passing_baseline_skips_model(self):
        from patch_harness.demo import git

        self.app.write_text("limit = 10\n")
        git(self.repo, "add", "app.py", check=True)
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
            "commit", "-m", "Satisfied", check=True)
        self.app.write_text("limit = 99\n")
        run, model = self.run_cycle([])
        model.generate.assert_not_called()
        self.assertEqual(run.stop_reason, "already_satisfied")
        self.assertEqual(run.candidates, [])

    def test_baseline_environment_error_skips_model(self):
        run, model = self.run_cycle([], runtime_error=True)
        model.generate.assert_not_called()
        self.assertEqual(run.stop_reason, Outcome.EVALUATOR_ERROR)

    def test_regression_only_can_verify_a_change(self):
        run, _ = self.run_cycle(["limit = 10"], acceptance=False)
        self.assertIsNone(run.baseline)
        self.assertEqual(run.stop_reason, "passed")
