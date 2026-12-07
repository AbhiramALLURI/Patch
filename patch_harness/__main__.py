import argparse
from pathlib import Path

from .bedrock import bedrock_editor
from .demo import run_demo
from .isolation import DEFAULT_IMAGE


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the trusted Patch pagination demo")
    parser.add_argument("output", type=Path, help="New directory for run.json and the candidate diffs")
    parser.add_argument("--never-fix", action="store_true", help="Demonstrate repair exhaustion")
    parser.add_argument("--interrupt-once", action="store_true", help="Simulate a runner interruption")
    parser.add_argument("--docker", action="store_true", help="Run verification in Docker")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="Local Docker verifier image")
    parser.add_argument("--model-id", help="Bedrock model or inference profile ID")
    parser.add_argument("--region", help="AWS region for Bedrock")
    args = parser.parse_args()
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
            docker_image=args.image if args.docker or edit is not None else None,
            edit=edit,
        )
    except FileExistsError:
        parser.error(f"Output directory already exists: {args.output}")
    except ValueError as exc:
        parser.error(str(exc))

    for candidate in run.candidates:
        outcomes = ", ".join(result.outcome for result in candidate.verification)
        print(f"{candidate.diff}: {outcomes}")
    print(f"{run.stop_reason} — {args.output / 'run.json'}")
    return 0 if run.stop_reason == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
