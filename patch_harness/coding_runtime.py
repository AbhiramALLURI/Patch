"""Run a read-only coding conversation against one Git commit."""

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import subprocess
from typing import Literal, cast
from urllib.error import URLError

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, ToolException, tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from .model import OllamaChatModel
from .repository import apply_workspace_patch


MAX_FILE_BYTES = 32_768
MAX_SEARCH_MATCHES = 20
MAX_DIRECTORY_ENTRIES = 40
MAX_TOOL_CALLS_PER_TURN = 3
MAX_PATCH_BYTES = 128 * 1024


class RuntimeState(MessagesState):
    model_turns: int


@dataclass
class DiscoveryResult:
    commit: str
    reason: Literal["answered", "model_turn_limit"]
    files_read: tuple[str, ...]
    messages: list[BaseMessage]


def workspace_edit_tool(workspace: Path) -> BaseTool:
    """Bind the edit tool to a workspace created for this run."""
    @tool
    def apply_patch(patch: str) -> str:
        """Apply a Git unified diff with a/ and b/ paths. Return all staged paths for the run."""
        try:
            data = patch.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ToolException("Provide a UTF-8 patch") from exc
        if not data.strip() or len(data) > MAX_PATCH_BYTES:
            raise ToolException(f"Provide a nonempty patch of at most {MAX_PATCH_BYTES} bytes")

        try:
            paths = apply_workspace_patch(workspace, data)
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", errors="replace").strip()
            raise ToolException(f"Git could not complete the edit: {detail[-2000:]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolException("Git timed out while processing the edit") from exc
        return json.dumps({"staged_paths": paths})

    return apply_patch


def run_read_only(
    repository: Path,
    task: str,
    model: Callable[[list[BaseMessage], Sequence[BaseTool]], AIMessage],
    *,
    max_model_turns: int = 5,
) -> tuple[Literal["answered", "model_turn_limit"], list[BaseMessage]]:
    """Return the stop reason and transcript for one bounded coding attempt."""
    result = discover_repository(repository, task, model, max_model_turns=max_model_turns)
    return result.reason, result.messages


def discover_repository(
    repository: Path,
    task: str,
    model: Callable[[list[BaseMessage], Sequence[BaseTool]], AIMessage],
    *,
    max_model_turns: int = 5,
) -> DiscoveryResult:
    """Return discovery evidence tied to the commit that the tools inspected."""
    if not task.strip() or max_model_turns < 1:
        raise ValueError("Provide a nonempty task and a positive model turn limit")

    def git(*args: str, allowed_codes: tuple[int, ...] = (0,)) -> bytes:
        result = subprocess.run(
            ["git", "--no-replace-objects", *args], cwd=repository,
            capture_output=True, timeout=5,
        )
        if result.returncode not in allowed_codes:
            result.check_returncode()
        return result.stdout

    commit = git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()

    @tool
    def list_repository(path: str = ".", offset: int = 0) -> str:
        """List one directory at the starting commit. Omit path for the root or use next_offset to continue."""
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts or "\x00" in path:
            raise ToolException("Provide a repository-relative directory path without parent traversal")
        if offset < 0:
            raise ToolException("Provide a nonnegative directory offset")

        tree = f"{commit}:{relative.as_posix()}" if relative.parts else commit
        try:
            output = git("ls-tree", "-z", "--full-tree", tree)
        except subprocess.CalledProcessError as exc:
            raise ToolException("Path does not name a directory at the starting commit") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolException("Git timed out while listing the directory") from exc

        # NUL-delimited records preserve filenames containing tabs or newlines.
        records = output.split(b"\x00")[:-1]
        end = offset + MAX_DIRECTORY_ENTRIES
        entry_types = {b"040000": "directory", b"120000": "symlink", b"160000": "submodule"}
        entries = []
        for record in records[offset:end]:
            metadata, name = record.split(b"\t", 1)
            mode = metadata.split(b" ", 1)[0]
            entries.append({
                "path": (relative / name.decode("utf-8", errors="surrogateescape")).as_posix(),
                "type": entry_types.get(mode, "file"),
            })
        return json.dumps({
            "directory": relative.as_posix(),
            "entries": entries,
            "next_offset": end if end < len(records) else None,
        })

    @tool
    def read_file(path: str) -> str:
        """Read a small UTF-8 file by its repository-relative path at the starting commit."""
        relative = PurePosixPath(path)
        if not relative.parts or relative.is_absolute() or ".." in relative.parts or "\x00" in path:
            raise ToolException("Provide a repository-relative file path without parent traversal")

        # Reading the Git object also keeps worktree symlinks and local files out of scope.
        blob = f"{commit}:{relative.as_posix()}"
        try:
            if int(git("cat-file", "-s", blob)) > MAX_FILE_BYTES:
                raise ToolException(f"File exceeds the {MAX_FILE_BYTES}-byte limit")
            content = git("cat-file", "blob", blob)
            if b"\x00" in content:
                raise ToolException("File must contain UTF-8 text")
            return content.decode("utf-8")
        except subprocess.CalledProcessError as exc:
            raise ToolException("Path does not name a file at the starting commit") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolException("Git timed out while reading the file") from exc
        except UnicodeDecodeError as exc:
            raise ToolException("File must contain UTF-8 text") from exc

    @tool
    def search_repository(query: str) -> str:
        """Find exact text in tracked files. Pass one identifier, route, or short code fragment."""
        if not query.strip() or len(query) > 200 or any(char in query for char in "\x00\r\n"):
            raise ToolException("Provide a nonempty single-line search term of at most 200 characters")
        try:
            output = git(
                "grep", "--no-color", "--no-column", "--full-name", "-I", "-n", "-z", "-F",
                "-m", str(MAX_SEARCH_MATCHES + 1), "-e", query, commit, "--", allowed_codes=(0, 1),
            )
        except subprocess.CalledProcessError as exc:
            raise ToolException("Git could not search the starting commit") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolException("Git timed out while searching the repository") from exc

        matches = []
        offset = 0
        # Git separates the path and line number with NULs, so colons in paths are safe.
        while offset < len(output) and len(matches) < MAX_SEARCH_MATCHES:
            path_end = output.index(b"\x00", offset)
            number_end = output.index(b"\x00", path_end + 1)
            line_end = output.index(b"\n", number_end + 1)
            excerpt = output[number_end + 1:line_end].decode("utf-8", errors="replace")
            matches.append({
                "path": output[offset:path_end].decode("utf-8", errors="replace").removeprefix(f"{commit}:"),
                "line": int(output[path_end + 1:number_end]),
                "text": excerpt if len(excerpt) <= 240 else excerpt[:240] + "…",
            })
            offset = line_end + 1
        return json.dumps({"matches": matches, "truncated": offset < len(output)})

    tools = (list_repository, search_repository, read_file)

    def ask_model(state: RuntimeState) -> dict:
        reply = model(state["messages"], tools)
        if reply.invalid_tool_calls:
            raise ValueError("The model returned an invalid tool call")
        return {"messages": [reply], "model_turns": state["model_turns"] + 1}

    def next_node(state: RuntimeState) -> Literal["tools", "reject_batch", "__end__"]:
        reply = state["messages"][-1]
        # Process tool requests only when a model turn remains to consume the results.
        if not isinstance(reply, AIMessage) or not reply.tool_calls or state["model_turns"] >= max_model_turns:
            return END
        if len(reply.tool_calls) > MAX_TOOL_CALLS_PER_TURN:
            return "reject_batch"
        return "tools"

    def reject_batch(state: RuntimeState) -> dict:
        reply = cast(AIMessage, state["messages"][-1])
        # Answer every call ID so the model can continue with a complete tool transcript.
        return {"messages": [
            ToolMessage(
                content=f"Batch skipped. Retry with at most {MAX_TOOL_CALLS_PER_TURN} tool calls in one turn.",
                name=call["name"], tool_call_id=call["id"], status="error",
            )
            for call in reply.tool_calls
        ]}

    graph = StateGraph(RuntimeState)
    graph.add_node("model", ask_model)
    graph.add_node("tools", ToolNode(tools, handle_tool_errors=(ToolException,)))
    graph.add_node("reject_batch", reject_batch)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", next_node)
    graph.add_edge("tools", "model")
    graph.add_edge("reject_batch", "model")

    result = graph.compile().invoke(
        {
            "messages": [
                SystemMessage(content=(
                    "Answer the task using evidence from the repository. "
                    f"You may issue up to {MAX_TOOL_CALLS_PER_TURN} independent tool calls per turn. "
                    "If one call needs the result of another, wait until the next turn to issue it. "
                    "Use list_repository when you need to understand the layout or find a starting directory. "
                    "search_repository matches exact text. Search for one likely code identifier, "
                    "route, or short code fragment. Translate phrases into code spelling when useful "
                    "(for example, 'request timeout' suggests 'request_timeout' or 'timeout'). "
                    "If a search returns no matches, try a shorter term or a different code spelling. "
                    "Do not repeat an unsuccessful query. When a match looks relevant, call read_file "
                    "with its path to verify the behavior. Cite the files you read and say what you "
                    "could not establish from the available evidence."
                )),
                HumanMessage(content=task),
            ],
            "model_turns": 0,
        },
        config={"recursion_limit": 2 * max_model_turns + 1},
    )
    messages = result["messages"]
    last_reply = messages[-1]
    reason: Literal["answered", "model_turn_limit"] = "answered"
    if isinstance(last_reply, AIMessage) and last_reply.tool_calls:
        reason = "model_turn_limit"

    # Search matches and pending requests do not prove the model saw the file.
    successful_reads = {
        message.tool_call_id for message in messages
        if isinstance(message, ToolMessage) and message.name == "read_file" and message.status == "success"
    }
    files_read = dict.fromkeys(
        PurePosixPath(call["args"]["path"]).as_posix()
        for message in messages if isinstance(message, AIMessage)
        for call in message.tool_calls
        if call["name"] == "read_file" and call["id"] in successful_reads
    )
    return DiscoveryResult(commit, reason, tuple(files_read), messages)


def print_tool_trace(messages: Sequence[BaseMessage]) -> None:
    # Call IDs keep the results paired with the right requests inside a batch.
    results = {message.tool_call_id: message for message in messages if isinstance(message, ToolMessage)}
    turns = (message for message in messages if isinstance(message, AIMessage))
    for turn, reply in enumerate(turns, start=1):
        if not reply.tool_calls:
            print(f"Turn {turn}: answer")
            continue

        print(f"Turn {turn}:")
        for call in reply.tool_calls:
            name = call["name"]
            result = results.get(call["id"])
            if result is None:
                summary = "skipped (model turn limit reached)"
            elif len(reply.tool_calls) > MAX_TOOL_CALLS_PER_TURN:
                summary = "skipped (batch exceeded the tool call limit)"
            elif result.status == "error":
                summary = f"error ({result.content})"
            elif name == "search_repository":
                data = json.loads(result.content)
                suffix = " (truncated)" if data["truncated"] else ""
                summary = f"ran, {len(data['matches'])} matches{suffix}"
            elif name == "list_repository":
                data = json.loads(result.content)
                suffix = f" (next offset: {data['next_offset']})" if data["next_offset"] is not None else ""
                summary = f"ran, {len(data['entries'])} directory entries{suffix}"
            else:
                summary = f"ran, read {len(result.content)} characters"
            print(f"  {name}({json.dumps(call['args'])}): {summary}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Explore a local Git repository with Ollama")
    parser.add_argument("repository", type=Path)
    parser.add_argument("task")
    parser.add_argument("--model", default="qwen3:8b")
    parser.add_argument("--ollama-url", default="http://localhost:11434")
    args = parser.parse_args()
    ollama = OllamaChatModel(model=args.model, base_url=args.ollama_url)
    try:
        reason, messages = run_read_only(args.repository, args.task, ollama.respond_with_tools)
    except URLError as exc:
        parser.exit(1, f"Ollama request to {ollama.base_url} failed: {exc.reason}\n")
    print_tool_trace(messages)
    print(f"Outcome: {reason}")
    if reason == "answered":
        print(messages[-1].content)
    return 0 if reason == "answered" else 1


if __name__ == "__main__":
    raise SystemExit(main())
