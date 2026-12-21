import asyncio
import json
import os
import subprocess
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from patch_harness.api import create_app


class ApiTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.root = root
        self.enterContext(patch.dict(os.environ, PATCH_REPO=str(root), PATCH_RUNS=str(root),
                                     PATCH_REGRESSION="python -m unittest"))
        self.client = self.enterContext(TestClient(create_app()))

    def test_validation(self):
        for body in ({"task": " "}, {"task": "fix", "repo": "/tmp"}):
            self.assertEqual(self.client.post("/runs", json=body).status_code, 422)
        for suffix in ("", "/events"):
            self.assertEqual(self.client.get("/runs/unknown" + suffix).status_code, 404)

    def test_background_worker_and_replay(self):
        spawn = asyncio.create_subprocess_exec
        script = """
import os, sys, time
from pathlib import Path
from patch_harness.coding_runtime import RunEvents
root = Path(sys.argv[1])
root.mkdir()
events = RunEvents(root)
events.emit("run.started")
for _ in range(500):
    if (root.parent / "finish").exists():
        break
    time.sleep(.01)
else:
    sys.exit(2)
(root / "run.json").write_text('{"phase":"done","stop_reason":"passed"}')
events.emit("run.completed")
"""
        async def worker(*args, **kwargs):
            self.assertEqual(args[1:3], ("-m", "patch_harness"))
            self.assertIn("--task=--help", args)
            return await spawn(sys.executable, "-c", script, args[3], **kwargs)

        with patch("asyncio.create_subprocess_exec", worker):
            response = self.client.post("/runs", json={"task": "--help", "timeout_seconds": 60})
        self.assertEqual(response.status_code, 202)
        run_id = response.json()["run_id"]
        url = "/runs/" + run_id
        self.assertEqual(self.client.get(url).json()["status"], "running")
        (self.root / "finish").touch()
        stream = self.client.get(url + "/events")
        self.assertIn("text/event-stream", stream.headers["content-type"])
        self.assertIn("id: 1\n", stream.text)
        self.assertIn("event: worker.exit", stream.text)
        self.assertEqual(json.loads(stream.text.splitlines()[1][6:])["run_id"], run_id)
        replay = self.client.get(url + "/events", headers={"Last-Event-ID": "1"})
        self.assertNotIn("id: 1\n", replay.text)
        self.assertIn("id: 2\n", replay.text)
        self.assertEqual(self.client.get(url).json()["stop_reason"], "passed")

        with TestClient(create_app()) as restarted:
            row = restarted.get("/runs").json()[0]
            self.assertEqual(row["run_id"], run_id)
            self.assertEqual(row["status"], "succeeded")
            self.assertEqual(row["exit_code"], 0)
            self.assertTrue(row["pid"])
            self.assertTrue(row["finished_at"])
            self.assertEqual(restarted.get(url).json()["stop_reason"], "passed")
            self.assertEqual(restarted.get(url + "/events").text, stream.text)

    def test_launch_failure_and_history(self):
        with patch("asyncio.create_subprocess_exec", side_effect=OSError):
            for task in ("fix user's test", "second"):
                self.assertEqual(self.client.post("/runs", json={"task": task}).status_code, 503)
        with TestClient(create_app()) as restarted:
            rows = restarted.get("/runs").json()
            self.assertEqual([r["task"] for r in rows], ["second", "fix user's test"])
            self.assertEqual(restarted.get("/runs?limit=1&offset=1").json(), rows[1:])
            self.assertEqual(rows[0]["status"], "failed")
            self.assertIsNone(rows[0]["pid"])
            self.assertEqual(rows[0]["error"], "Worker launch failed")

    def test_unobserved_worker_after_restart(self):
        from patch_harness.registry import Registry
        registry = Registry(self.root / "runs.sqlite3")
        registry.create("unfinished", "fix")
        registry.start("unfinished", 123)
        with TestClient(create_app()) as restarted:
            row = restarted.get("/runs/unfinished").json()
            self.assertEqual(row["status"], "unknown")
            self.assertIsNone(row["exit_code"])
            self.assertEqual(restarted.get("/runs/unfinished/events").status_code, 409)

    def test_missing_git_repository(self):
        run_id = self.client.post("/runs", json={"task": "fix"}).json()["run_id"]
        url = "/runs/" + run_id
        self.assertIn("event: worker.exit", self.client.get(url + "/events").text)
        self.assertEqual(self.client.get(url).json()["status"], "failed")

    def test_worker_survives_api_exit(self):
        # Kill the API process after submission, leaving four real child processes.
        worker = """
import sys, time
from pathlib import Path
root = Path(sys.argv[1])
root.mkdir()
for _ in range(500):
    if (root.parent / 'release').exists():
        break
    time.sleep(.02)
else:
    sys.exit(2)
(root / 'events.jsonl').write_text('{"sequence":1,"type":"run.completed"}' + chr(10))
(root / 'run.json').write_text('{"phase":"done","stop_reason":"passed"}')
"""
        parent = """
import asyncio, os, sys
from fastapi.testclient import TestClient
from patch_harness.api import create_app
spawn = asyncio.create_subprocess_exec
async def launch(*args, **kwargs):
    return await spawn(sys.executable, '-c', sys.argv[1], args[3], **kwargs)
asyncio.create_subprocess_exec = launch
with TestClient(create_app()) as client:
    for _ in range(5):
        assert client.post('/runs', json={'task':'test'}).status_code == 202
    os._exit(0)
"""
        subprocess.run([sys.executable, "-c", parent, worker], check=True, timeout=15)
        with TestClient(create_app()) as restarted:
            rows = restarted.get("/runs").json()
            queued = rows.pop(0)
            self.assertEqual(queued["status"], "queued")
            self.assertEqual([r["status"] for r in rows], ["running"] * 4)
            waiting = "/runs/" + queued["run_id"]
            self.assertEqual(restarted.post(waiting + "/cancel").json()["status"], "cancelled")
            self.assertIsNone(restarted.get(waiting).json()["pid"])
            from patch_harness.registry import Registry
            registry = Registry(self.root / "runs.sqlite3")
            target = rows.pop()
            cancelled = "/runs/" + target["run_id"]
            # A stale PID might point to another valid Patch session.
            registry.start(target["run_id"], rows[0]["pid"])
            self.assertEqual(restarted.post(cancelled + "/cancel").status_code, 409)
            registry.start(target["run_id"], target["pid"])
            self.assertEqual(restarted.post(cancelled + "/cancel").status_code, 202)
            self.assertIn("worker.exit", restarted.get(cancelled + "/events").text)
            self.assertEqual(restarted.get(cancelled).json()["status"], "cancelled")
            (self.root / "release").touch()
            for row in rows:
                url = "/runs/" + row["run_id"]
                stream = restarted.get(url + "/events")
                self.assertIn("run.completed", stream.text)
                self.assertIn("worker.exit", stream.text)
                result = restarted.get(url).json()
                self.assertEqual(result["status"], "succeeded")
                self.assertIsNone(result["exit_code"])

    def test_offline_completion(self):
        from patch_harness.registry import Registry
        registry = Registry(self.root / "runs.sqlite3")
        for reason in ("already_satisfied", "proposal_error"):
            registry.create(reason, "task")
            output = self.root / reason
            output.mkdir()
            (output / "run.json").write_text(json.dumps({"phase": "done", "stop_reason": reason}))
        with TestClient(create_app()) as restarted:
            self.assertEqual(restarted.get("/runs/already_satisfied").json()["status"], "succeeded")
            self.assertEqual(restarted.get("/runs/proposal_error").json()["status"], "failed")

    def test_cancel_escalation(self):
        spawn = asyncio.create_subprocess_exec
        script = """
import signal, subprocess, sys, time
from pathlib import Path
child = "import signal,sys,time,pathlib; p=pathlib.Path(sys.argv[1]); signal.signal(signal.SIGTERM, lambda *_: sys.exit(p.with_suffix('.stopped').touch())); p.touch(); time.sleep(8)"
subprocess.Popen([sys.executable, "-c", child, sys.argv[1]])
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(8)
"""
        ready = self.root / "ready"

        async def worker(*args, **kwargs):
            return await spawn(sys.executable, "-c", script, str(ready), **kwargs)

        with patch("asyncio.create_subprocess_exec", worker):
            run_id = self.client.post("/runs", json={"task": "wait"}).json()["run_id"]
        for _ in range(200):
            if ready.exists():
                break
            time.sleep(.01)
        self.assertTrue(ready.exists())
        url = "/runs/" + run_id
        with patch("patch_harness.api.CANCEL_GRACE", .25):
            self.assertEqual(self.client.post(url + "/cancel").status_code, 202)
            self.assertEqual(self.client.post(url + "/cancel").status_code, 202)
            self.assertIn("worker.exit", self.client.get(url + "/events").text)
        row = self.client.get(url).json()
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["exit_code"], -9)
        self.assertTrue(ready.with_suffix(".stopped").exists())
        self.assertEqual(self.client.post(url + "/cancel").json()["status"], "cancelled")
        with TestClient(create_app()) as restarted:
            self.assertEqual(restarted.get(url).json()["status"], "cancelled")

    def test_cancel_unavailable(self):
        self.assertEqual(self.client.post("/runs/missing/cancel").status_code, 404)
        with patch("asyncio.create_subprocess_exec", side_effect=OSError):
            self.client.post("/runs", json={"task": "fail"})
        row = self.client.get("/runs").json()[0]
        self.assertEqual(self.client.post(f"/runs/{row['run_id']}/cancel").status_code, 409)

    def test_timeout_validation(self):
        for value in (0, -1, True, "10", 1.5, 86401):
            response = self.client.post("/runs", json={"task": "wait", "timeout_seconds": value})
            self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/runs").json(), [])

    def test_timeout_and_manual_cancel(self):
        spawn = asyncio.create_subprocess_exec

        async def worker(*args, **kwargs):
            return await spawn(sys.executable, "-c", "import time; time.sleep(8)", **kwargs)

        with patch("asyncio.create_subprocess_exec", worker):
            urls = ["/runs/" + self.client.post("/runs", json={
                "task": "wait", "timeout_seconds": 1
            }).json()["run_id"] for _ in range(2)]
        self.client.post(urls[0] + "/cancel")
        for url in urls:
            self.assertIn("worker.exit", self.client.get(url + "/events").text)
        self.assertEqual(self.client.get(urls[0]).json()["status"], "cancelled")
        row = self.client.get(urls[1]).json()
        self.assertEqual(row["status"], "timed_out")
        self.assertEqual(row["timeout_seconds"], 1)
        self.assertEqual(row["exit_code"], -15)
        with TestClient(create_app()) as restarted:
            self.assertEqual(restarted.get(urls[1]).json()["status"], "timed_out")

    def test_restart_enforces_expired_budget(self):
        import fcntl
        from patch_harness.registry import Registry
        registry = Registry(self.root / "runs.sqlite3")
        run_id = "expired"
        registry.create(run_id, "wait", 300)
        with (self.root / "expired.lock").open("xb") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            worker = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(8)"],
                pass_fds=(lease.fileno(),), start_new_session=True,
                env={**os.environ, "PATCH_RUN_ID": run_id},
            )
        try:
            registry.start(run_id, worker.pid)
            registry.write("UPDATE runs SET started_at=? WHERE run_id=?",
                           "2020-01-01T00:00:00+00:00", run_id)
            with TestClient(create_app()) as restarted:
                self.assertEqual(worker.wait(timeout=4), -15)
                restarted.get("/runs/expired/events")
                row = restarted.get("/runs/expired").json()
                self.assertEqual(row["status"], "timed_out")
                self.assertIsNone(row["exit_code"])
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait()

    def test_upgrade_preserves_existing_history(self):
        from patch_harness.registry import Registry
        path = self.root / "legacy.sqlite3"
        legacy = Registry(path)
        legacy.create("old", "keep this")
        legacy.finish("old", 0)
        legacy.write("ALTER TABLE runs DROP COLUMN timeout_seconds")
        upgraded = Registry(path)
        row = upgraded.get("old")
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["task"], "keep this")
        self.assertIsNone(row["timeout_seconds"])

    def test_queue_order_and_timeout_budget(self):
        spawn = asyncio.create_subprocess_exec
        launched = []
        script = """
import sys, time
from pathlib import Path
for _ in range(800):
    if Path(sys.argv[1]).exists():
        break
    time.sleep(.01)
"""
        async def worker(*args, **kwargs):
            name = args[6].split("=", 1)[1]
            launched.append(name)
            if name == "bad":
                raise OSError("launch failed")
            return await spawn(sys.executable, "-c", script, str(self.root / name), **kwargs)

        with patch("asyncio.create_subprocess_exec", worker):
            try:
                names = ["a", "b", "c", "d", "bad", "f", "g"]
                urls = {}
                for name in names:
                    body = {"task": name}
                    if name == "f":
                        body["timeout_seconds"] = 1
                    response = self.client.post("/runs", json=body)
                    self.assertEqual(response.status_code, 202)
                    urls[name] = "/runs/" + response.json()["run_id"]
                self.assertEqual(launched, names[:4])
                time.sleep(1.1)
                row = self.client.get(urls["f"]).json()
                self.assertEqual(row["status"], "queued")
                self.assertIsNone(row["started_at"])
                (self.root / "a").touch()
                stream = self.client.get(urls["f"] + "/events")
                self.assertIn("worker.exit", stream.text)
                self.assertEqual(self.client.get(urls["bad"]).json()["status"], "failed")
                self.assertEqual(self.client.get(urls["f"]).json()["status"], "timed_out")
                for _ in range(100):
                    if len(launched) == len(names):
                        break
                    time.sleep(.01)
                self.assertEqual(launched, names)
            finally:
                for name in names:
                    (self.root / name).touch()
            for url in urls.values():
                self.client.get(url + "/events")

    def test_startup_drains_waiting_tasks(self):
        from hashlib import sha256
        from patch_harness.registry import Registry
        registry = Registry(self.root / "runs.sqlite3")
        config = sha256(json.dumps([str(self.root.resolve()), "python -m unittest"]).encode()).hexdigest()
        registry.enqueue("wrong", "first", None, "old-config")
        registry.enqueue("next", "second", None, config)
        spawn = asyncio.create_subprocess_exec

        async def worker(*args, **kwargs):
            self.assertIn("--task=second", args)
            return await spawn(sys.executable, "-c", "pass", **kwargs)

        with patch("asyncio.create_subprocess_exec", worker), TestClient(create_app()) as restarted:
            self.assertIn("changed", restarted.get("/runs/wrong").json()["error"])
            restarted.get("/runs/next/events")
            self.assertEqual(restarted.get("/runs/next").json()["status"], "succeeded")

    def test_select_repository_profiles_and_download_patch(self):
        backend = self.root / "backend"
        backend.mkdir()
        frontend = self.root / "frontend"
        frontend.mkdir()
        (self.root / "acceptance.py").write_text("assert True\n")
        manifest = self.root / "profiles.json"
        manifest.write_text(json.dumps({
            "python": {"repo": "backend", "acceptance": "acceptance.py", "model": "small"},
            "web": {"repo": "frontend", "regression": "npm test", "image": "patch-node:local"},
        }))
        spawn = asyncio.create_subprocess_exec
        launched = []
        script = """
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
root.mkdir()
(root / 'candidate-1.diff').write_text('verified patch')
(root / 'run.json').write_text(json.dumps({'phase': 'done', 'accepted_diff': 'candidate-1.diff'}))
"""

        async def worker(*args, **kwargs):
            launched.append(args)
            return await spawn(sys.executable, "-c", script, args[3], **kwargs)

        with patch.dict(os.environ, PATCH_PROFILES=str(manifest)), \
                patch("asyncio.create_subprocess_exec", worker), TestClient(create_app()) as client:
            self.assertEqual(client.get("/profiles").json(), ["python", "web"])
            self.assertEqual(client.post("/runs", json={"task": "fix"}).status_code, 422)
            for profile in ("python", "web"):
                response = client.post("/runs", json={"task": "fix", "profile": profile})
                self.assertEqual(response.status_code, 202)
                url = "/runs/" + response.json()["run_id"]
                self.assertIn("worker.exit", client.get(url + "/events").text)
                self.assertEqual(client.get(url).json()["profile"], profile)
                self.assertEqual(client.get(url + "/patch").text, "verified patch")
            self.assertIn(str(backend), launched[0])
            self.assertIn(f"--acceptance={self.root / 'acceptance.py'}", launched[0])
            self.assertIn("--ollama-model=small", launched[0])
            self.assertIn(str(frontend), launched[1])
            self.assertIn("--regression=npm test", launched[1])
            self.assertIn("--image=patch-node:local", launched[1])
