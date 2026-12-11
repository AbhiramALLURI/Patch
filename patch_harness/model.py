"""Minimal chat model contract and local Ollama implementation."""

import json
from typing import Protocol
from urllib.request import Request, urlopen


class ChatModel(Protocol):
    def generate(self, system_prompt: str, user_prompt: str) -> str: ...


class OllamaChatModel:
    def __init__(
        self,
        model: str = "qwen3:8b",
        base_url: str = "http://localhost:11434",
        timeout: int = 300,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
        }
        request = Request(
            url=f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=self.timeout) as response:
            result = json.load(response)

        # Keep provider-specific response metadata outside the initial contract.
        return result["message"]["content"]
