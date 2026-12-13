import ast
import json

from patch_harness.model import ChatModel


SYSTEM_PROMPT = """
You are a Python code editing assistant.

Modify the provided source code to satisfy the task.

Rules:
- Return the complete modified Python file.
- Preserve unrelated code.
- Do not include explanations.
- Do not include Markdown code fences.
- Return only valid Python source code.
""".strip()


class CandidateGenerator:

    def __init__(self, model: ChatModel):
        self.model = model

    def generate(
        self, task: str, source: str, *, file_path: str = "",
        verification_feedback: str | None = None,
    ) -> str:
        user_prompt = json.dumps({
            "task": task,
            "file_path": file_path,
            "source": source,
            "verification_feedback": verification_feedback,
        })

        response = self.model.generate(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt
        )

        candidate = response.strip()

        if not candidate:
            raise ValueError("Model returned empty source code")

        # Check Python syntax without executing the code.
        ast.parse(candidate)

        return candidate + "\n"
