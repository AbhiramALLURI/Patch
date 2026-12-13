from typing import Callable

from patch_harness.candidate import CandidateGenerator
from patch_harness.diff import generate_diff
from patch_harness.run import Verification


def create_llm_proposer(
    generator: CandidateGenerator,
    task: str,
    file_path: str,
    source: str,
) -> Callable[[Verification | None], bytes]:

    current = source

    def propose(feedback: Verification | None) -> bytes:
        nonlocal current
        current = generator.generate(
            task=task,
            source=current,
            file_path=file_path,
            verification_feedback=feedback.detail if feedback else None,
        )

        return generate_diff(
            file_path=file_path,
            original=source,
            modified=current,
        )

    return propose
