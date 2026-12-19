"""Prepare repository workspaces and run repository verification."""

from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from os import fsdecode
from pathlib import Path, PurePosixPath
import subprocess
from tempfile import TemporaryDirectory

from .candidate import CandidateGenerator
from .demo import git
from .isolation import require_image, run_repository_check
from .model import ChatModel
from .proposer import create_llm_proposer
from .run import Candidate, Outcome, Run, Verification, execute

# A failed assertion describes behavior. Import/setup failures describe the check.
ACCEPTANCE_RUNNER = """\
import runpy
import traceback

try:
    runpy.run_path("/checks/acceptance.py", run_name="__main__")
except AssertionError:
    traceback.print_exc()
    raise SystemExit(1)
except Exception:
    traceback.print_exc()
    raise SystemExit(2)
"""


def initialize_repository_workspace(repo: Path, output: Path) -> tuple[Path, str]:
    """Reserve a run directory and check out an independent copy of its base."""
    repo = repo.resolve(strict=True)
    output = output.absolute()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    workspace = output / "workspace"
    git(output, "--no-replace-objects", "clone", "--no-local", "--no-checkout", "--",
        str(repo), str(workspace), check=True)
    base = git(workspace, "--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}",
               check=True).stdout.decode("ascii").strip()
    git(workspace, "--no-replace-objects", "checkout", "--detach", base, check=True)
    return workspace, base


def apply_workspace_patch(workspace: Path, patch: bytes) -> tuple[str, ...]:
    """Apply one patch to the saved checkout and stage its changes for verification."""
    # Git checks the entire patch against the index and working tree before applying it.
    git(workspace, "apply", "--index", "--whitespace=nowarn", "-", input=patch, check=True)
    result = git(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD", "--",
                 check=True)
    return tuple(fsdecode(path) for path in result.stdout.split(b"\0") if path)


def workspace_diff(workspace: Path, base_commit: str) -> bytes:
    """Export the staged candidate as a replayable diff against the pinned base."""
    return git(workspace, "--no-replace-objects", "diff", "--cached", "--binary", "--full-index",
               "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
               "--src-prefix=a/", "--dst-prefix=b/", base_commit, "--", check=True).stdout


@contextmanager
def repository_verifier(
    *, workspace: Path, base: str, output: Path, image: str,
    acceptance_script: bytes | None, regression: list[str], timeout: int,
    label_prefix: str = "verification",
):
    with TemporaryDirectory(prefix="patch-run-", dir=Path.home()) as directory:
        root = Path(directory)
        root.chmod(0o755)
        clone = root / "repository"
        # Verification gets its own index. Its disposable clone can borrow the saved objects.
        git(root, "clone", "--shared", "--no-checkout", "--", str(workspace),
            str(clone), check=True)
        check_dir = root / "checks"
        check_dir.mkdir(mode=0o755)
        acceptance_command = ["python", "-B", "-c", ACCEPTANCE_RUNNER]
        if acceptance_script is not None:
            script = check_dir / "acceptance.py"
            script.write_bytes(acceptance_script)
            script.chmod(0o644)

        invocation = 0

        def verify(diff: bytes, *, baseline: bool = False) -> Verification:
            nonlocal invocation
            invocation += 1
            label = "baseline" if baseline else f"{label_prefix}-{invocation}"
            try:
                git(clone, "read-tree", base, check=True)
                with TemporaryDirectory(dir=root, prefix="checkout-") as directory:
                    work = Path(directory)
                    work.chmod(0o755)
                    if diff:
                        applied = git(clone, "apply", "--cached", "-", input=diff)
                        if applied.returncode:
                            return Verification(Outcome.APPLY_FAILED, applied.stderr.decode(errors="replace"))
                    git(clone, "checkout-index", "--all", f"--prefix={work}/", check=True)
                    checks = []
                    if acceptance_script is not None:
                        checks.append(("acceptance", acceptance_command))
                    if regression and not baseline:
                        checks.append(("regression", regression))
                    for name, command in checks:
                        result = run_repository_check(work, check_dir, command, image, timeout)
                        detail = f"{name} exited with {result.returncode}\n{result.stdout}\n{result.stderr}"
                        (output / f"{label}-{name}.log").write_text(detail, encoding="utf-8")
                        if result.returncode:
                            return Verification(
                                Outcome.CHECK_FAILED if result.returncode == 1 else Outcome.EVALUATOR_ERROR,
                                detail[-4000:],
                            )
                    return Verification(Outcome.PASSED, "All configured checks passed")
            except subprocess.TimeoutExpired as exc:
                return Verification(Outcome.RUNNER_INTERRUPTED, str(exc))
            except (OSError, subprocess.CalledProcessError) as exc:
                return Verification(Outcome.EVALUATOR_ERROR, str(exc))

        yield clone, verify


def resume_repository(
    *, output: Path, image: str, acceptance: Path | None,
    regression: list[str], timeout: int,
) -> Run:
    """Verify the candidate saved by a stopped workspace run."""
    import fcntl

    from .coding_runtime import load_pending_candidate

    if not (acceptance or regression) or timeout < 1:
        raise ValueError("Supply at least one check and a positive check timeout")
    output = output.resolve(strict=True)
    workspace = output / "workspace"
    descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Lock a stable inode because publishing run.json replaces its inode.
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        diff = load_pending_candidate(output)
        if diff is None:
            raise ValueError("No candidate awaiting verification in this run")

        report_path = output / "run.json"
        saved = json.loads(report_path.read_text(encoding="utf-8"))
        base = saved["base_commit"]
        if len(base) not in (40, 64) or any(c not in "0123456789abcdef" for c in base):
            raise ValueError("The saved base must be a full Git commit ID")
        history = [
            Candidate(item["diff"], item["sha256"], [
                Verification(**result) for result in item["verification"]
            ])
            for item in saved["candidates"]
        ]
        baseline = Verification(**saved["baseline"]) if saved["baseline"] else None
        run = Run(base, saved["task"], candidates=history, baseline=baseline)

        script = acceptance.read_bytes() if acceptance else None
        require_image(image)
        with repository_verifier(
            workspace=workspace, base=base, output=output, image=image,
            acceptance_script=script, regression=regression, timeout=timeout,
            label_prefix=f"resume-candidate-{len(history)}",
        ) as (_, verify):
            result = verify(diff)

        candidate = history[-1]
        candidate.verification.append(result)
        run.stop_reason = result.outcome
        if result.outcome == Outcome.PASSED:
            run.accepted_diff = candidate.diff
        pending = output / "run.json.tmp"
        pending.write_text(json.dumps(asdict(run), indent=2) + "\n", encoding="utf-8")
        pending.replace(report_path)
        return run
    finally:
        os.close(descriptor)


def run_repository(
    *, repo: Path, file_path: str | None, task: str, output: Path, image: str,
    model: ChatModel, acceptance: Path | None, regression: list[str], timeout: int,
) -> Run:
    path = PurePosixPath(file_path) if file_path is not None else None
    if path is not None and (
        path.is_absolute() or ".." in path.parts or path.suffix != ".py"
        or any(character.isspace() for character in str(path))
        or any(character in str(path) for character in "\\:")
    ):
        raise ValueError("--file must be a repository-relative Python path without whitespace")
    if path is None:
        from .coding_runtime import run_coding_loop

        tool_model = getattr(model, "respond_with_tools", None)
        if not callable(tool_model):
            raise ValueError("Workspace mode requires a model that supports tool calls")
    if not acceptance and not regression:
        raise ValueError("Supply --acceptance, --regression or both")
    if not task.strip() or timeout < 1:
        raise ValueError("Supply a nonempty task and a positive check timeout")
    acceptance_script = acceptance.read_bytes() if acceptance else None
    require_image(image)
    workspace, base = initialize_repository_workspace(repo, output)
    with repository_verifier(
        workspace=workspace, base=base, output=output, image=image,
        acceptance_script=acceptance_script, regression=regression, timeout=timeout,
    ) as (clone, verify):
        baseline_check = (lambda: verify(b"", baseline=True)) if acceptance else None
        if path is None:
            return run_coding_loop(
                workspace=workspace, base_commit=base, task=task, output=output,
                model=tool_model, verify=verify, baseline_check=baseline_check,
            )

        target = git(clone, "--literal-pathspecs", "ls-tree", base, "--", str(path), check=True).stdout
        if not target.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError("--file must name a regular tracked Python file at HEAD")
        source_bytes = git(clone, "show", f"{base}:{path}", check=True).stdout
        source = source_bytes.decode("utf-8")
        if len(source_bytes) > 48_000 or not source.endswith("\n") or "\r" in source:
            raise ValueError("The target must be a UTF-8 file of at most 48 KB with LF line endings")

        return execute(
            base_commit=base, task=task, output=output,
            propose=create_llm_proposer(CandidateGenerator(model), task, str(path), source),
            verify=verify, baseline_check=baseline_check,
            allow_empty_success=False, output_reserved=True,
        )
