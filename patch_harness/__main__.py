import argparse
from pathlib import Path
import shlex
import subprocess

from .bedrock import bedrock_editor
from .demo import run_demo
from .isolation import DEFAULT_IMAGE
from .model import OllamaChatModel
from .repository import resume_repository, run_repository
from .run import Run


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate and verify a Python patch, or run the built-in demo")
    parser.add_argument("output", type=Path, help="Run directory for run.json and the candidate diffs")
    parser.add_argument("--resume", action="store_true", help="Continue an interrupted workspace run")
    parser.add_argument("--never-fix", action="store_true", help="Demonstrate repair exhaustion")
    parser.add_argument("--interrupt-once", action="store_true", help="Simulate a runner interruption")
    parser.add_argument("--docker", action="store_true", help="Run verification in Docker")
    parser.add_argument("--image", help=f"Local Docker verifier image (default: {DEFAULT_IMAGE})")
    parser.add_argument("--model-id", help="Bedrock model or inference profile ID")
    parser.add_argument("--region", help="AWS region for Bedrock")
    parser.add_argument("--repo", type=Path, help="Local Git repository to patch at HEAD")
    parser.add_argument("--file", help="Tracked Python file to edit, relative to the repository")
    parser.add_argument("--task", help="Requested change")
    parser.add_argument("--acceptance", type=Path, help="Trusted Python check for the full task")
    parser.add_argument("--regression", help="Regression command within the verifier image")
    parser.add_argument("--ollama-model", help="Local Ollama model (default: qwen3:8b)")
    parser.add_argument("--ollama-url", help="Ollama server URL (default: http://localhost:11434)")
    parser.add_argument("--check-timeout", type=int, help="Seconds per Docker check (default: 60)")
    args = parser.parse_args()
    if args.resume:
        if any((args.repo, args.file, args.task, args.model_id, args.region,
                args.ollama_model, args.ollama_url, args.never_fix, args.interrupt_once)):
            parser.error("--resume uses the saved repository and accepts verification options")
        try:
            run = resume_repository(
                output=args.output, image=args.image, acceptance=args.acceptance,
                regression=shlex.split(args.regression) if args.regression is not None else None,
                timeout=args.check_timeout,
            )
        except subprocess.CalledProcessError as exc:
            parser.error(exc.stderr.decode(errors="replace").strip())
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            parser.error(str(exc))
        return report(run, args.output)
    if args.repo is not None:
        if not args.task:
            parser.error("--repo requires --task")
        if args.model_id or args.region or args.never_fix or args.interrupt_once:
            parser.error("Bedrock and simulation flags are only available in demo mode")
        try:
            regression = shlex.split(args.regression) if args.regression else []
            run = run_repository(
                repo=args.repo, file_path=args.file, task=args.task, output=args.output,
                image=args.image or DEFAULT_IMAGE, acceptance=args.acceptance, regression=regression,
                model=OllamaChatModel(
                    model=args.ollama_model or "qwen3:8b",
                    base_url=args.ollama_url or "http://localhost:11434",
                ),
                timeout=args.check_timeout if args.check_timeout is not None else 60,
            )
        except ModuleNotFoundError as exc:
            if exc.name not in {"langgraph", "langchain_core"}:
                raise
            parser.error("Workspace mode needs LangGraph. Run with uv run --with langgraph patch-harness.")
        except FileExistsError:
            parser.error(f"Output directory already exists: {args.output}")
        except subprocess.CalledProcessError as exc:
            parser.error(exc.stderr.decode(errors="replace").strip())
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            parser.error(str(exc))
        return report(run, args.output)
    if any(value is not None for value in (
        args.file, args.task, args.acceptance, args.regression, args.ollama_model,
        args.ollama_url, args.check_timeout,
    )):
        parser.error("Repository run options require --repo")

    if args.model_id and args.never_fix:
        parser.error("--never-fix is only available for the scripted proposer")
    edit = None
    if args.model_id:
        try:
            import boto3
            from botocore.config import Config
        except ImportError:
            parser.error("Install the Bedrock extra with uv sync --extra bedrock")
        client = boto3.client(
            "bedrock-runtime", region_name=args.region,
            config=Config(connect_timeout=5, read_timeout=60, retries={"total_max_attempts": 1}),
        )
        edit = bedrock_editor(client, args.model_id)
    try:
        run = run_demo(
            args.output, never_fix=args.never_fix, interrupt_once=args.interrupt_once,
            docker_image=(args.image or DEFAULT_IMAGE) if args.docker or edit is not None else None,
            edit=edit,
        )
    except FileExistsError:
        parser.error(f"Output directory already exists: {args.output}")
    except ValueError as exc:
        parser.error(str(exc))

    return report(run, args.output)


def report(run: Run, output: Path) -> int:
    if run.baseline is not None:
        print(f"Baseline: {run.baseline.outcome}")
    for candidate in run.candidates:
        outcomes = ", ".join(result.outcome for result in candidate.verification)
        print(f"{candidate.diff}: {outcomes}")
    if run.summary and run.stop_reason in {"passed", "already_satisfied"}:
        print(run.summary)
    if run.accepted_diff:
        print(f"Verified diff: {output / run.accepted_diff}")
    print(f"{run.stop_reason} — {output / 'run.json'}")
    return 0 if run.stop_reason in {"passed", "already_satisfied"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
