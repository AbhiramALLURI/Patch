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

    def propose(feedback: Verification | None) -> bytes:

        # Intelligent repair will be implemented separately.
        if feedback is not None:
            raise NotImplementedError(
                "Verification-driven repair is not implemented"
            )

        modified = generator.generate(
            task=task,
            source=source,
        )

        return generate_diff(
            file_path=file_path,
            original=source,
            modified=modified,
        )

    return propose
