import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from patch_harness.bedrock import bedrock_editor
from patch_harness.demo import run_demo
from patch_harness.isolation import run_checks
from patch_harness.run import Outcome


def response(source: str) -> dict:
    return {"stopReason": "end_turn", "output": {"message": {"content": [{"text": source}]}}}


class FakeBedrock:
    def __init__(self):
        self.contexts = []

    def converse(self, **request):
        context = json.loads(request["messages"][0]["content"][0]["text"])
        self.contexts.append(context)
        app = context["app.py"]
        if len(self.contexts) == 1:
            return response(app.replace("Query(20)", "Query(20, ge=1)"))
        return response(app.replace("Query(20, ge=1)", "Query(20, ge=1, le=100)"))


class IsolationTests(unittest.TestCase):
    def test_only_app_is_mounted_and_container_runs_without_network(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "app.py").write_text("pass\n")
            (work / "private.txt").write_text("not for the container")

            def docker(command, **kwargs):
                mount = command[command.index("--mount") + 1]
                path = mount.split(",")[1].removeprefix("source=")
                self.assertEqual([file.name for file in Path(path).iterdir()], ["app.py"])
                self.assertTrue(mount.endswith("target=/workspace,readonly"))
                self.assertIn("--network=none", command)
                self.assertIn("--read-only", command)
                self.assertIn("--user=65534:65534", command)
                self.assertIn("--cap-drop=ALL", command)
                return subprocess.CompletedProcess(command, 0, "[]", "")

            with patch("patch_harness.isolation.subprocess.run", side_effect=docker):
                self.assertEqual(run_checks(work, "checks", "image").returncode, 0)

    def test_timeout_removes_container(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "app.py").write_text("pass\n")
            with patch("patch_harness.isolation.subprocess.run") as invoke:
                invoke.side_effect = [subprocess.TimeoutExpired("docker", 20), None]
                with self.assertRaises(subprocess.TimeoutExpired):
                    run_checks(work, "checks", "image")
                run, cleanup = [call.args[0] for call in invoke.call_args_list]
                self.assertEqual(cleanup, ["docker", "rm", "-f", run[run.index("--name") + 1]])

    def test_model_receives_prior_source_and_failure_on_repair(self):
        model = FakeBedrock()
        with TemporaryDirectory() as directory:
            with patch("patch_harness.demo.require_image"), patch(
                "patch_harness.demo.run_checks",
                side_effect=[
                    subprocess.CompletedProcess([], 0, '["page_size=101 failed"]', ""),
                    subprocess.CompletedProcess([], 0, "[]", ""),
                ],
            ):
                run = run_demo(
                    Path(directory) / "run", docker_image="image", interrupt_once=True,
                    edit=bedrock_editor(model, "test-model"),
                )
        self.assertEqual(run.stop_reason, "passed")
        self.assertEqual(len(model.contexts), 2)
        self.assertEqual(model.contexts[1]["verification_failure"], "page_size=101 failed")
        self.assertIn("ge=1", model.contexts[1]["app.py"])
        self.assertEqual(run.candidates[0].verification[0].outcome, Outcome.RUNNER_INTERRUPTED)

    def test_model_is_rejected_without_docker(self):
        with self.assertRaisesRegex(ValueError, "requires? the Docker verifier"):
            run_demo(Path("unused"), edit=bedrock_editor(FakeBedrock(), "test-model"))
