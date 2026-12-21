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


class WorkspaceRecoveryTests(unittest.TestCase):
    def test_restarts_verify_and_repair_with_original_checks(self):
        import os
        from subprocess import CompletedProcess
        from unittest.mock import patch

        from langchain_core.messages import AIMessage, ToolMessage

        from patch_harness.demo import git
        from patch_harness.repository import resume_repository, run_repository
        from patch_harness.run import load_run

        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "source"
            repo.mkdir()
            git(repo, "init", check=True)
            (repo / "app.py").write_text("limit = 0\n")
            script = repo / "check.sh"
            script.write_text("python -c 'from app import limit; assert limit > 0'\n")
            git(repo, "add", ".", check=True)
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "-m", "Baseline", check=True)
            acceptance = root / "acceptance.py"
            acceptance.write_text("from app import limit\nassert limit == 10\n")
            output = root / "run"
            seen = []

            class Model:
                def __init__(self, previous, wanted):
                    self.previous = previous
                    self.wanted = wanted
                    self.verified_tool = False

                def respond_with_tools(self, messages, tools):
                    last = messages[-1]
                    if not isinstance(last, ToolMessage):
                        diff = ("diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
                                f"@@ -1 +1 @@\n-limit = {self.previous}\n+limit = {self.wanted}\n")
                        return AIMessage(content="", tool_calls=[
                            {"name": "apply_patch", "args": {"patch": diff}, "id": "edit"},
                        ])
                    if last.name == "apply_patch":
                        self_test.assertEqual(last.status, "success", last.content)
                        return AIMessage(content="", tool_calls=[
                            {"name": "run_check", "args": {"argv": ["bash", "check.sh"]}, "id": "check"},
                        ])
                    self_test.assertIn("exited with 0", last.content)
                    self.verified_tool = True
                    return AIMessage(content="Updated limit")

            class PausedModel:
                def respond_with_tools(self, messages, tools):
                    raise KeyboardInterrupt

            self_test = self
            from patch_harness.isolation import run_repository_check as docker_check

            pause_on_candidate = True

            def verify(work, checks, command, image, timeout):
                nonlocal pause_on_candidate
                value = int((work / "app.py").read_text().split("=")[1])
                acceptance_check = (checks / "acceptance.py").exists()
                self.assertFalse((work / ".git").exists())
                self.assertEqual(timeout, 20)
                if acceptance_check:
                    self.assertIn("limit == 10", (checks / "acceptance.py").read_text())
                seen.append((value, acceptance_check))
                if acceptance_check and value == 5 and pause_on_candidate:
                    pause_on_candidate = False
                    raise KeyboardInterrupt
                if os.environ.get("PATCH_TEST_DOCKER") == "1":
                    return docker_check(work, checks, command, image, timeout)
                return CompletedProcess(command, int(value != 10 if acceptance_check else value <= 0),
                                        "check output", "")

            from contextlib import ExitStack
            with ExitStack() as stack:
                stack.enter_context(patch("patch_harness.repository.run_repository_check", side_effect=verify))
                if os.environ.get("PATCH_TEST_DOCKER") != "1":
                    stack.enter_context(patch("patch_harness.repository.verifier_image_id", return_value="test-image"))
                    stack.enter_context(patch("patch_harness.repository.require_image"))
                first = Model(0, 5)
                with self.assertRaises(KeyboardInterrupt):
                    run_repository(repo=repo, file_path=None, task="Set limit to 10", output=output,
                                   model=first, image="patch-verifier:local", acceptance=acceptance,
                                   regression=["bash", "check.sh"], timeout=20)
                self.assertTrue(first.verified_tool)
                self.assertEqual(load_run(output).phase, "verify")
                log = output / "events.jsonl"
                original = log.read_bytes()
                self.assertIn(b'"patch.generated"', original)
                with log.open("ab") as stream:
                    stream.write(b'{"sequence":')
                acceptance.unlink()

                with self.assertRaises(KeyboardInterrupt):
                    resume_repository(output=output, model=PausedModel())
                self.assertEqual(load_run(output).phase, "edit")
                self.assertEqual(load_run(output).candidates[0].verification[0].outcome, Outcome.CHECK_FAILED)

                repair = Model(5, 10)
                verified = resume_repository(output=output, model=repair)
                self.assertTrue(repair.verified_tool)
                self.assertEqual(verified.phase, "done")
                self.assertEqual(verified.accepted_diff, "candidate-2.diff")
                self.assertEqual((repo / "app.py").read_text(), "limit = 0\n")
                self.assertIn((5, False), seen)
                self.assertIn((10, False), seen)
                self.assertEqual(resume_repository(output=output), verified)
                self.assertTrue(log.read_bytes().startswith(original))
                events = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual(len({e["run_id"] for e in events}), 1)
                self.assertEqual([e["sequence"] for e in events], list(range(1, len(events) + 1)))
                kinds = [e["type"] for e in events]
                self.assertEqual(kinds[0], "run.started")
                self.assertEqual(kinds.count("run.resumed"), 2)
                self.assertEqual(kinds.count("tool.started"), 4)
                self.assertEqual(kinds.count("tool.completed"), 4)
                self.assertEqual(kinds.count("patch.generated"), 2)
                self.assertEqual(kinds.count("run.completed"), 1)
                self.assertEqual(kinds[-1], "run.completed")
                self.assertEqual(events[-1]["data"]["accepted_diff"], verified.accepted_diff)
                self.assertNotIn("Set limit to 10", log.read_text())
                traces = [
                    json.loads(path.read_text()) for path in output.glob("tools-*.json")
                ]
                self.assertEqual(len(traces), 2)
                for trace in traces:
                    self.assertEqual([item["name"] for item in trace], ["apply_patch", "run_check"])
                    self.assertTrue(all(item["status"] == "success" for item in trace))

    def test_rejected_patch_records_tool_error(self):
        from unittest.mock import patch

        from langchain_core.messages import AIMessage, ToolMessage

        from patch_harness.coding_runtime import run_coding_loop
        from patch_harness.demo import git
        from patch_harness.run import Run

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            git(workspace, "init", check=True)
            (workspace / "app.py").write_text("limit = 0\n")
            git(workspace, "add", "app.py", check=True)
            git(workspace, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "-m", "Baseline", check=True)
            commit = git(workspace, "rev-parse", "HEAD", check=True).stdout.decode().strip()
            output = workspace / "output"
            output.mkdir()

            def model(messages, tools):
                if isinstance(messages[-1], ToolMessage):
                    if messages[-1].name == "apply_patch":
                        return AIMessage(content="", tool_calls=[
                            {"name": "read_file", "args": {"path": "missing.py"}, "id": "read"}
                        ])
                    return AIMessage(content="Edit rejected")
                return AIMessage(content="", tool_calls=[
                    {"name": "apply_patch", "args": {"patch": "diff --git a/app.py b/app.py\ninvalid diff\n"}, "id": "edit"}
                ])

            def verify(diff):
                self.fail("A rejected patch should not produce a candidate")

            for enabled in ("0", "1"):
                with patch.dict("os.environ", {"PATCH_DEBUG_PATCH_INPUT": enabled}):
                    run = run_coding_loop(
                        workspace=workspace, output=output,
                        run=Run(commit, "Change the limit", phase="edit"),
                        model=model, verify=verify, baseline_check=None,
                    )
                self.assertEqual(run.stop_reason, Outcome.NO_CHANGE)
                self.assertIsNone(run.summary)
                trace_path = next(output.glob("tools-*.json"))
                trace = json.loads(trace_path.read_text())
                trace_path.unlink()
                self.assertEqual(trace[0]["status"], "error")
                self.assertIn("Git could not complete the edit", trace[0]["error"])
                if enabled == "1":
                    self.assertEqual(trace[0]["patch_input"], "diff --git a/app.py b/app.py\ninvalid diff\n")
                    self.assertEqual(trace[1]["tool_input"], {"path": "missing.py"})
                else:
                    self.assertNotIn("patch_input", trace[0])
                    self.assertNotIn("tool_input", trace[1])
                events = (output / "events.jsonl").read_text()
                self.assertNotIn("Git could not complete the edit", events)
                self.assertNotIn("invalid diff", events)

    def test_exact_replacement_recovers_empty_reply_and_verifies_candidate(self):
        from langchain_core.messages import AIMessage
        from patch_harness.coding_runtime import run_coding_loop
        from patch_harness.demo import git
        from patch_harness.run import Run, Verification

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            git(workspace, "init", check=True)
            source = workspace / "app.py"
            source.write_text("limit = 0")
            git(workspace, "add", "app.py", check=True)
            git(workspace, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "-m", "Baseline", check=True)
            commit = git(workspace, "rev-parse", "HEAD", check=True).stdout.decode().strip()
            output = workspace / "output"
            output.mkdir()

            replies = iter([
                AIMessage(content=""),
                AIMessage(content="", tool_calls=[
                    {"name": "replace_text", "args": {
                        "path": "app.py", "old_text": "limit = 0", "new_text": "limit = 10",
                    }, "id": "edit"},
                ]),
                AIMessage(content="", tool_calls=[
                    {"name": "read_file", "args": {"path": "app.py"}, "id": "read"},
                ]),
                AIMessage(content="Updated limit"),
            ])

            def model(messages, tools):
                if getattr(messages[-1], "name", None) == "read_file":
                    self.assertEqual(messages[-1].content, "limit = 10")
                return next(replies)

            def verify(diff):
                self.assertIn(b"+limit = 10\n\\ No newline at end of file", diff)
                return Verification(Outcome.PASSED, "test passed")

            run = run_coding_loop(
                workspace=workspace, output=output, run=Run(commit, "Update limit", phase="edit"),
                model=model, verify=verify, baseline_check=None,
            )
            self.assertEqual(run.accepted_diff, "candidate-1.diff")

    def test_replacement_rejects_nonunique_or_outside_paths(self):
        from langchain_core.tools import ToolException

        from patch_harness.coding_runtime import workspace_edit_tool, workspace_replace_tool
        from patch_harness.demo import git

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            git(workspace, "init", check=True)
            source = workspace / "app.py"
            source.write_text("aaa\n")
            git(workspace, "add", "app.py", check=True)
            replace = workspace_replace_tool(workspace, workspace_edit_tool(workspace))
            for path, old_text in (("app.py", "aa"), ("app.py", "missing"), ("../app.py", "aaa")):
                with self.subTest(path=path, old_text=old_text), self.assertRaises(ToolException):
                    replace.invoke({"path": path, "old_text": old_text, "new_text": "b"})
            self.assertEqual(source.read_text(), "aaa\n")

    def test_repeated_tool_calls_stop_before_turn_limit(self):
        from langchain_core.messages import AIMessage
        from patch_harness.coding_runtime import run_coding_loop
        from patch_harness.demo import git
        from patch_harness.run import Run

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            git(workspace, "init", check=True)
            git(workspace, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "--allow-empty", "-m", "Baseline", check=True)
            commit = git(workspace, "rev-parse", "HEAD", check=True).stdout.decode().strip()
            output = workspace / "output"
            output.mkdir()
            turns = 0

            def model(messages, tools):
                nonlocal turns
                turns += 1
                if turns == 4:
                    self.assertIn("already ran twice", messages[-1].content)
                return AIMessage(content="", tool_calls=[
                    {"name": "read_file", "args": {"path": "missing.py"}, "id": str(turns)},
                ])

            def verify(diff):
                self.fail("No staged candidate")

            run = run_coding_loop(
                workspace=workspace, output=output, run=Run(commit, "Update file", phase="edit"),
                model=model, verify=verify, baseline_check=None,
            )
            self.assertEqual(run.stop_reason, "repeated_tool_calls")
            self.assertEqual(turns, 4)
            events = [json.loads(line)["type"] for line in (output / "events.jsonl").read_text().splitlines()]
            self.assertEqual(events.count("tool.started"), 2)

    def test_search_retries_when_git_lacks_match_limit(self):
        import subprocess
        from unittest.mock import patch

        from langchain_core.messages import AIMessage
        from patch_harness.coding_runtime import discover_repository
        from patch_harness.demo import git

        with TemporaryDirectory() as directory:
            repo = Path(directory)
            git(repo, "init", check=True)
            (repo / "app.py").write_text("limit = 20\n")
            git(repo, "add", "app.py", check=True)
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
                "commit", "-m", "Baseline", check=True)
            actual_run = subprocess.run
            searches = []

            def legacy_git(args, **kwargs):
                if "grep" in args:
                    searches.append(args)
                    if "-m" in args:
                        return subprocess.CompletedProcess(args, 129, b"", b"error: unknown switch `m'\n")
                return actual_run(args, **kwargs)

            def model(messages, tools):
                if len(messages) == 2:
                    return AIMessage(content="", tool_calls=[
                        {"name": "search_repository", "args": {"query": "limit"}, "id": "grep"},
                    ])
                self.assertEqual(json.loads(messages[-1].content)["matches"][0]["path"], "app.py")
                return AIMessage(content="Found the limit")

            with patch("patch_harness.coding_runtime.subprocess.run", side_effect=legacy_git):
                discover_repository(repo, "Find the limit", model)
            self.assertEqual(len(searches), 2)
            self.assertNotIn("-m", searches[-1])
