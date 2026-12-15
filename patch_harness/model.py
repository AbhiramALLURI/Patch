"""Minimal chat model contract and local Ollama implementation."""

from collections.abc import Sequence
import json
from typing import TYPE_CHECKING, Protocol
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from langchain_core.messages import AIMessage, BaseMessage
    from langchain_core.tools import BaseTool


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
        result = self._chat([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ])
        return result["content"]

    def respond_with_tools(
        self, messages: "list[BaseMessage]", tools: "Sequence[BaseTool]",
    ) -> "AIMessage":
        from uuid import uuid4

        from langchain_core.messages import AIMessage, ToolMessage
        from langchain_core.utils.function_calling import convert_to_openai_tool

        roles = {"human": "user", "system": "system", "ai": "assistant", "tool": "tool"}

        def function_call(name: str, arguments: dict) -> dict:
            return {"type": "function", "function": {"name": name, "arguments": arguments}}

        history = []
        for message in messages:
            entry = {"role": roles[message.type], "content": message.content}
            if isinstance(message, AIMessage) and message.tool_calls:
                entry["tool_calls"] = [function_call(call["name"], call["args"]) for call in message.tool_calls]
            if isinstance(message, ToolMessage):
                entry["tool_name"] = message.name
            history.append(entry)

        reply = self._chat(history, tools=[convert_to_openai_tool(tool) for tool in tools])
        # LangGraph uses call IDs to pair requests and results. Ollama's native API uses names.
        return AIMessage(content=reply.get("content", ""), tool_calls=[
            {"name": call["function"]["name"], "args": call["function"]["arguments"], "id": uuid4().hex}
            for call in reply.get("tool_calls", [])
        ])

    def _chat(self, messages: list[dict], *, tools: list[dict] | None = None) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
        }
        if tools:
            payload["tools"] = tools
        request = Request(
            url=f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=self.timeout) as response:
            return json.load(response)["message"]
