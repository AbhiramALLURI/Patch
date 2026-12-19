"""Own candidate history, verification, and bounded retries."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from hashlib import sha256
import json
from pathlib import Path


class Outcome(StrEnum):
    PASSED = "passed"
    CHECK_FAILED = "check_failed"
    APPLY_FAILED = "apply_failed"
    RUNNER_INTERRUPTED = "runner_interrupted"
    NO_CHANGE = "no_change"
    EVALUATOR_ERROR = "evaluator_error"


@dataclass(frozen=True)
class Verification:
    outcome: Outcome
    detail: str


@dataclass
class Candidate:
    diff: str
    sha256: str
    verification: list[Verification] = field(default_factory=list)


@dataclass
class Run:
    base_commit: str
    task: str
    candidates: list[Candidate] = field(default_factory=list)
    stop_reason: str = "running"
    baseline: Verification | None = None
    accepted_diff: str | None = None
    phase: str | None = None
    summary: str | None = None


def save_run(output: Path, run: Run) -> None:
    pending = output / "run.json.tmp"
    pending.write_text(json.dumps(asdict(run), indent=2) + "\n", encoding="utf-8")
    pending.replace(output / "run.json")


def load_run(output: Path) -> Run:
    data = json.loads((output / "run.json").read_text(encoding="utf-8"))
    data["candidates"] = [
        Candidate(item["diff"], item["sha256"], [Verification(**r) for r in item["verification"]])
        for item in data["candidates"]
    ]
    if data["baseline"] is not None:
        data["baseline"] = Verification(**data["baseline"])
    return Run(**data)


def execute(
    *,
    base_commit: str,
    task: str,
    output: Path,
    propose: Callable[[Verification | None], bytes],
    verify: Callable[[bytes], Verification],
    baseline_check: Callable[[], Verification] | None = None,
    allow_empty_success: bool = True,
    output_reserved: bool = False,
) -> Run:
    """Run one original proposal, with one repair and one runner retry."""
    if not output_reserved:
        output.mkdir(parents=True, exist_ok=False)
    run = Run(base_commit, task)
    repairs_left = runner_retries_left = 1
    feedback = None

    def persist() -> None:
        save_run(output, run)

    persist()
    if baseline_check is not None:
        run.baseline = baseline_check()
        if run.baseline.outcome != Outcome.CHECK_FAILED:
            run.stop_reason = (
                "already_satisfied"
                if run.baseline.outcome == Outcome.PASSED
                else run.baseline.outcome
            )
            persist()
            return run
        feedback = run.baseline

    while True:
        try:
            diff = propose(feedback)
        except Exception as exc:
            run.stop_reason = "proposal_error"
            (output / "proposal-error.txt").write_text(str(exc), encoding="utf-8")
            persist()
            return run

        filename = f"candidate-{len(run.candidates) + 1}.diff"
        (output / filename).write_bytes(diff)
        candidate = Candidate(filename, sha256(diff).hexdigest())
        run.candidates.append(candidate)
        persist()

        while True:
            result = verify(diff)
            candidate.verification.append(result)
            persist()
            if result.outcome != Outcome.RUNNER_INTERRUPTED or not runner_retries_left:
                break
            runner_retries_left -= 1

        if result.outcome in (Outcome.CHECK_FAILED, Outcome.APPLY_FAILED):
            if repairs_left:
                repairs_left -= 1
                feedback = result
                continue
            run.stop_reason = "repair_budget_exhausted"
        elif result.outcome == Outcome.RUNNER_INTERRUPTED:
            run.stop_reason = "runner_retry_budget_exhausted"
        elif result.outcome == Outcome.PASSED and not diff:
            run.stop_reason = "already_satisfied" if allow_empty_success else Outcome.NO_CHANGE
        else:
            run.stop_reason = result.outcome
            if result.outcome == Outcome.PASSED:
                run.accepted_diff = filename
        persist()
        return run
