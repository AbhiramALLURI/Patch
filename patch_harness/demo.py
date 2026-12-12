"""Trusted, built-in FastAPI fixture and scripted candidate generator."""

from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .isolation import require_image, run_checks
from .run import Outcome, Verification, execute

TASK = "Accept page_size values from 1 through 100 inclusive."
SOURCE = """from fastapi import FastAPI, Query

app = FastAPI()


@app.get("/items")
def list_items(page_size: int = Query(20)):
    return {"page_size": page_size}
"""
CHECKS = """
import json
from fastapi.testclient import TestClient
from app import app

failures = []
with TestClient(app) as client:
    for value, status in ((0, 422), (1, 200), (20, 200), (100, 200), (101, 422)):
        response = client.get("/items", params={"page_size": value})
        if response.status_code != status:
            failures.append(f"page_size={value}: expected HTTP {status}, got {response.status_code}")
        elif status == 200 and response.json() != {"page_size": value}:
            failures.append(f"page_size={value}: response body changed")
    response = client.get("/items")
    if response.status_code != 200 or response.json() != {"page_size": 20}:
        failures.append("Default page_size behavior changed")
print(json.dumps(failures))
"""


def git(repo: Path, *args: str, **kwargs) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    for name in tuple(env):
        if name.startswith("GIT_"):
            del env[name]
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    env.update(GIT_AUTHOR_DATE="2000-01-01T00:00:00+00:00",
               GIT_COMMITTER_DATE="2000-01-01T00:00:00+00:00")
    return subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        timeout=15,
        **kwargs,
    )


def run_demo(
    output: Path,
    *,
    never_fix: bool = False,
    interrupt_once: bool = False,
    docker_image: str | None = None,
    edit: Callable[[str, str, Verification | None], str] | None = None,
    proposer_factory: Callable[[str, str, str], Callable[[Verification | None], bytes]] | None = None,
):
    if proposer_factory is not None and (edit is not None or never_fix):
        raise ValueError("Choose one proposal strategy")
    if (edit is not None or proposer_factory is not None) and docker_image is None:
        raise ValueError("Model proposals require the Docker verifier")
    if docker_image is not None:
        require_image(docker_image)
    with TemporaryDirectory(prefix="patch-demo-") as temp:
        root = Path(temp)
        source = root / "source"
        source.mkdir()
        git(source, "init", "--template=", check=True)
        (source / "app.py").write_text(SOURCE, encoding="utf-8")
        git(source, "add", "app.py", check=True)
        git(source, "-c", "user.name=Patch Fixture", "-c", "user.email=fixture@example.test",
            "commit", "-m", "Baseline pagination", check=True)
        base = git(source, "rev-parse", "HEAD", check=True).stdout.decode().strip()

        def propose(feedback: Verification | None) -> bytes:
            bounds = "ge=1"
            if feedback and not never_fix:
                bounds = "ge=1, le=100"
            app = source / "app.py"
            revised = (
                edit(TASK, app.read_text(encoding="utf-8"), feedback)
                if edit is not None
                else SOURCE.replace("Query(20)", f"Query(20, {bounds})")
            )
            app.write_text(revised, encoding="utf-8")
            return git(source, "diff", "--no-ext-diff", "--binary", base, "--", "app.py",
                       check=True).stdout

        def verify(diff: bytes) -> Verification:
            nonlocal interrupt_once
            if interrupt_once:
                interrupt_once = False
                return Verification(Outcome.RUNNER_INTERRUPTED, "Simulated runner interruption")
            try:
                with TemporaryDirectory(dir=root, prefix="verify-") as checkout:
                    work = Path(checkout)
                    git(work, "clone", "--no-local", "--no-checkout", str(source), ".", check=True)
                    git(work, "checkout", "--detach", base, check=True)
                    # An empty diff represents an unchanged baseline.
                    # Verify it without attempting to apply a patch.
                    if diff:
                        applied = git(work, "apply", "--index", "-", input=diff)
                        if applied.returncode:
                            return Verification(Outcome.APPLY_FAILED, applied.stderr.decode(errors="replace"))
                    if docker_image is None:
                        checked = subprocess.run(
                            [sys.executable, "-B", "-c", CHECKS], cwd=work,
                            capture_output=True, text=True, timeout=15,
                        )
                    else:
                        checked = run_checks(work, CHECKS, docker_image)
                    if checked.returncode:
                        outcome = (
                            Outcome.EVALUATOR_ERROR
                            if docker_image and checked.returncode in (125, 126, 127)
                            else Outcome.CHECK_FAILED
                        )
                        return Verification(outcome, checked.stderr[-4000:])
                    failures = json.loads(checked.stdout)
                    if not isinstance(failures, list) or any(
                        not isinstance(item, str) for item in failures
                    ):
                        raise ValueError("Expected a JSON list of check failures")
                    if failures:
                        return Verification(Outcome.CHECK_FAILED, "\n".join(failures))
                    return Verification(Outcome.PASSED, "All pagination checks passed")
            except subprocess.TimeoutExpired as exc:
                return Verification(Outcome.RUNNER_INTERRUPTED, str(exc))
            except (OSError, subprocess.CalledProcessError, ValueError) as exc:
                return Verification(Outcome.EVALUATOR_ERROR, str(exc))

        # Build the injected callback from the same baseline used by verification.
        selected_proposer = (
            proposer_factory(TASK, "app.py", SOURCE)
            if proposer_factory is not None
            else propose
        )
        return execute(base_commit=base, task=TASK, output=output,
                       propose=selected_proposer, verify=verify)
