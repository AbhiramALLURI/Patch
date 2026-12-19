"""Prepare repository workspaces and run repository verification."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from os import fsdecode
from pathlib import Path, PurePosixPath
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from .candidate import CandidateGenerator
from .demo import git
from .isolation import DEFAULT_IMAGE, require_image, run_repository_check, verifier_image_id
from .model import ChatModel, OllamaChatModel
from .proposer import create_llm_proposer
from .run import Outcome, Run, Verification, execute, load_run, save_run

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

        empty_checks = root / "tool-checks"
        empty_checks.mkdir(mode=0o755)
        invocation = tool_invocation = 0
        tool_lock = Lock()

        @contextmanager
        def checkout(diff: bytes):
            git(clone, "read-tree", base, check=True)
            with TemporaryDirectory(dir=root, prefix="checkout-") as directory:
                work = Path(directory)
                work.chmod(0o755)
                if diff:
                    git(clone, "apply", "--cached", "-", input=diff, check=True)
                git(clone, "checkout-index", "--all", f"--prefix={work}/", check=True)
                yield work

        def render_result(label, result):
            return f"{label} exited with {result.returncode}\n{result.stdout}\n{result.stderr}"

        def verify(diff: bytes, *, baseline: bool = False, include_regression: bool = False) -> Verification:
            nonlocal invocation
            invocation += 1
            label = (f"{label_prefix}-baseline-{invocation}" if baseline and include_regression else
                     "baseline" if baseline else f"{label_prefix}-{invocation}")
            checks = []
            if acceptance_script is not None:
                checks.append(("acceptance", acceptance_command))
            if regression and (not baseline or include_regression):
                checks.append(("regression", regression))

            # Report every completed check and prefer infrastructure errors over assertions.
            failures = []
            try:
                with checkout(diff) as work:
                    for name, command in checks:
                        try:
                            mount = check_dir if name == "acceptance" else empty_checks
                            result = run_repository_check(work, mount, command, image, timeout)
                            detail = render_result(name, result)
                            outcome = (Outcome.CHECK_FAILED if result.returncode == 1 else
                                       Outcome.EVALUATOR_ERROR if result.returncode else Outcome.PASSED)
                        except subprocess.TimeoutExpired as exc:
                            detail, outcome = str(exc), Outcome.RUNNER_INTERRUPTED
                        except OSError as exc:
                            detail, outcome = str(exc), Outcome.EVALUATOR_ERROR
                        (output / f"{label}-{name}.log").write_text(detail, encoding="utf-8")
                        if outcome != Outcome.PASSED:
                            failures.append(Verification(outcome, detail[-4000:]))
            except subprocess.CalledProcessError as exc:
                detail = exc.stderr.decode(errors="replace")
                if exc.cmd[3:5] == ["apply", "--cached"]:
                    return Verification(Outcome.APPLY_FAILED, detail[-4000:])
                return Verification(Outcome.EVALUATOR_ERROR, detail[-4000:])
            except subprocess.TimeoutExpired as exc:
                return Verification(Outcome.RUNNER_INTERRUPTED, str(exc))
            except OSError as exc:
                return Verification(Outcome.EVALUATOR_ERROR, str(exc))

            for outcome in (Outcome.EVALUATOR_ERROR, Outcome.RUNNER_INTERRUPTED, Outcome.CHECK_FAILED):
                if any(result.outcome == outcome for result in failures):
                    return Verification(outcome, "\n".join(result.detail for result in failures))
            return Verification(Outcome.PASSED, "All configured checks passed")

        def check(argv: list[str]) -> str:
            nonlocal tool_invocation
            # Parallel tool calls share the disposable Git index, so serialize snapshots.
            with tool_lock:
                tool_invocation += 1
                label = f"{label_prefix}-tool-{tool_invocation}"
                diff = workspace_diff(workspace, base)
                with checkout(diff) as work:
                    result = run_repository_check(work, empty_checks, argv, image, timeout)
                detail = render_result(label, result)
                (output / f"{label}.log").write_text(detail, encoding="utf-8")
                return detail[:6000] if len(detail) <= 6000 else detail[:500] + "\n…\n" + detail[-5497:]

        yield clone, verify, check


@contextmanager
def lock_workspace(workspace: Path):
    import fcntl

    git_dir = workspace / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise ValueError("The run must contain its private Git workspace")
    descriptor = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Hold the lock on a stable inode while the report is atomically replaced.
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("This run already has an active process") from exc
        yield
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class VerificationSettings:
    image: str
    regression: list[str]
    timeout: int
    acceptance_digest: str | None
    model: str | None
    model_url: str | None
    version: int = 1

    def save(self, output: Path) -> None:
        pending = output / "verification.json.tmp"
        pending.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        pending.replace(output / "verification.json")

    @classmethod
    def load(cls, output: Path) -> "VerificationSettings | None":
        try:
            raw = (output / "verification.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        settings = cls(**json.loads(raw))
        if settings.version != 1:
            raise ValueError("Unsupported saved verification settings version")
        return settings


def continue_workspace(
    *, workspace: Path, output: Path, run: Run, settings: VerificationSettings,
    model: ChatModel | None,
) -> Run:
    from .coding_runtime import run_coding_loop

    if run.stop_reason != "running":
        return run
    script = None
    if settings.acceptance_digest is not None:
        script = (output / "acceptance.py").read_bytes()
        if sha256(script).hexdigest() != settings.acceptance_digest:
            raise ValueError("Saved acceptance script does not match the original check")
    require_image(settings.image)

    def respond(messages, tools):
        # A run paused before verification can succeed without contacting the model.
        if model is not None:
            responder = getattr(model, "respond_with_tools", None)
        elif settings.model is not None and settings.model_url is not None:
            responder = OllamaChatModel(settings.model, settings.model_url).respond_with_tools
        else:
            responder = None
        if not callable(responder):
            raise ValueError("This run needs a tool-capable model to continue editing")
        return responder(messages, tools)

    with repository_verifier(
        workspace=workspace, base=run.base_commit, output=output, image=settings.image,
        acceptance_script=script, regression=settings.regression, timeout=settings.timeout,
        label_prefix=f"verification-{uuid4().hex[:12]}",
    ) as (_, verify, check):
        baseline_check = (lambda: verify(b"", baseline=True, include_regression=True)) if script is not None else None
        return run_coding_loop(
            workspace=workspace, run=run, output=output,
            model=respond, verify=verify, baseline_check=baseline_check, check=check,
        )


def resume_repository(
    *, output: Path, image: str | None = None, acceptance: Path | None = None,
    regression: list[str] | None = None, timeout: int | None = None,
    model: ChatModel | None = None,
) -> Run:
    """Resume a durable workspace or verify a saved candidate from an older run."""
    from .coding_runtime import load_pending_candidate

    output = output.resolve(strict=True)
    workspace = output / "workspace"
    with lock_workspace(workspace):
        run = load_run(output)
        base = run.base_commit
        if len(base) not in (40, 64) or any(c not in "0123456789abcdef" for c in base):
            raise ValueError("The saved base must be a full Git commit ID")
        settings = VerificationSettings.load(output)
        if settings is not None:
            if any(v is not None for v in (acceptance, image, regression, timeout)):
                raise ValueError("This run uses its saved verification settings. Omit verification flags.")
            return continue_workspace(
                workspace=workspace, output=output, run=run, settings=settings, model=model,
            )
        if run.phase is not None:
            raise ValueError("This workspace run is missing verification.json")

        timeout = 60 if timeout is None else timeout
        if timeout < 1:
            raise ValueError("Supply a positive check timeout")
        saved_acceptance = output / "acceptance.py"
        if saved_acceptance.exists():
            if acceptance is not None:
                raise ValueError("This run already has a saved acceptance script. Omit --acceptance.")
            acceptance = saved_acceptance
        if acceptance is None and not regression:
            raise ValueError("Supply --acceptance or --regression for a run without saved settings")
        diff = load_pending_candidate(output)
        if diff is None:
            raise ValueError("No candidate awaiting verification in this legacy run")

        image = image or DEFAULT_IMAGE
        script = acceptance.read_bytes() if acceptance else None
        require_image(image)
        with repository_verifier(
            workspace=workspace, base=base, output=output, image=image,
            acceptance_script=script, regression=regression or [], timeout=timeout,
            label_prefix=f"resume-candidate-{len(run.candidates)}",
        ) as (_, verify, _):
            result = verify(diff)

        candidate = run.candidates[-1]
        candidate.verification.append(result)
        run.stop_reason = result.outcome
        if result.outcome == Outcome.PASSED:
            run.accepted_diff = candidate.diff
        save_run(output, run)
        return run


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
        tool_model = getattr(model, "respond_with_tools", None)
        if not callable(tool_model):
            raise ValueError("Workspace mode requires a model that supports tool calls")
    if not acceptance and not regression:
        raise ValueError("Supply --acceptance, --regression or both")
    if not task.strip() or timeout < 1:
        raise ValueError("Supply a nonempty task and a positive check timeout")
    acceptance_script = acceptance.read_bytes() if acceptance else None
    if path is None:
        image = verifier_image_id(image)
        ollama = model if isinstance(model, OllamaChatModel) else None
        if ollama is not None and urlsplit(ollama.base_url).username is not None:
            raise ValueError("Ollama URLs saved with a run must not contain credentials")
    else:
        require_image(image)
    workspace, base = initialize_repository_workspace(repo, output)

    if path is None:
        with lock_workspace(workspace):
            if acceptance_script is not None:
                (output / "acceptance.py").write_bytes(acceptance_script)
            settings = VerificationSettings(
                image=image, regression=list(regression), timeout=timeout,
                acceptance_digest=sha256(acceptance_script).hexdigest() if acceptance_script is not None else None,
                model=ollama.model if ollama else None, model_url=ollama.base_url if ollama else None,
            )
            run = Run(base, task, phase="baseline")
            save_run(output, run)
            settings.save(output)
            return continue_workspace(
                workspace=workspace, output=output, run=run, settings=settings, model=model,
            )

    if acceptance_script is not None:
        (output / "acceptance.py").write_bytes(acceptance_script)
    with repository_verifier(
        workspace=workspace, base=base, output=output, image=image,
        acceptance_script=acceptance_script, regression=regression, timeout=timeout,
    ) as (clone, verify, _):
        baseline_check = (lambda: verify(b"", baseline=True)) if acceptance else None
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
