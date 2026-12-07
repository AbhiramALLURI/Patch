import argparse
from pathlib import Path

from .demo import run_demo


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the trusted Patch pagination demo")
    parser.add_argument("output", type=Path, help="New directory for run.json and the candidate diffs")
    parser.add_argument("--never-fix", action="store_true", help="Demonstrate repair exhaustion")
    parser.add_argument("--interrupt-once", action="store_true", help="Simulate a runner interruption")
    args = parser.parse_args()
    try:
        run = run_demo(args.output, never_fix=args.never_fix, interrupt_once=args.interrupt_once)
    except FileExistsError:
        parser.error(f"Output directory already exists: {args.output}")

    for candidate in run.candidates:
        outcomes = ", ".join(result.outcome for result in candidate.verification)
        print(f"{candidate.diff}: {outcomes}")
    print(f"{run.stop_reason} — {args.output / 'run.json'}")
    return 0 if run.stop_reason == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
