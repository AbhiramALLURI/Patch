"""Run a coding conversation against a Git snapshot or an editable workspace."""

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import unified_diff
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
from threading import Lock
from typing import Literal, TypedDict, cast
from urllib.error import URLError
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, ToolException, tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from .demo import git as run_git
from .model import OllamaChatModel
from .repository import apply_workspace_patch, workspace_diff
from .run import Candidate, Outcome, Run, Verification, load_run, save_run


MAX_FILE_BYTES = 32_768
MAX_SEARCH_MATCHES = 20
MAX_DIRECTORY_ENTRIES = 40
MAX_TOOL_CALLS_PER_TURN = 3
MAX_PATCH_BYTES = 128 * 1024


ConversationReason = Literal["answered", "model_turn_limit", "repeated_tool_calls"]


class RuntimeState(MessagesState):
    model_turns: int
    retried_empty_reply: bool
    repeated_batch: int


@dataclass
class DiscoveryResult:
    commit: str
    reason: ConversationReason
    files_read: tuple[str, ...]
    messages: list[BaseMessage]


@dataclass
class WorkspaceResult(DiscoveryResult):
    candidate_diff: bytes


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

        if not patch.startswith(("diff --git ", "--- ")):
            raise ToolException("Pass the raw unified diff text in patch, or use replace_text for an existing file")
        try:
            paths = apply_workspace_patch(workspace, data)
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", errors="replace").strip()
            raise ToolException(f"Git could not complete the edit: {detail[-2000:]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolException("Git timed out while processing the edit") from exc
        return json.dumps({"staged_paths": paths})

    return apply_patch


def workspace_replace_tool(workspace: Path, apply_patch: BaseTool) -> BaseTool:
    @tool
    def replace_text(path: str, old_text: str, new_text: str) -> str:
        """Replace one exact text span in a tracked file. Read it first and copy old_text verbatim."""
        relative = PurePosixPath(path)
        if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                or any(ord(char) < 32 for char in path) or any(char in path for char in '"\\')):
            raise ToolException("Provide a plain repository-relative file path")
        if len(new_text) > MAX_PATCH_BYTES:
            raise ToolException(f"Replacement exceeds the {MAX_PATCH_BYTES}-character limit")
        if not old_text or old_text == new_text or "\x00" in old_text + new_text:
            raise ToolException("Provide nonempty old_text and a different text replacement")
        path = relative.as_posix()
        try:
            entry = run_git(workspace, "--literal-pathspecs", "ls-files", "--stage", "-z",
                            "--", path, check=True).stdout
            if entry.count(b"\x00") != 1:
                raise ToolException("Path must name one tracked file")
            metadata, filename = entry[:-1].split(b"\t", 1)
            mode, oid, stage = metadata.split()
            if mode not in (b"100644", b"100755") or stage != b"0" or filename != os.fsencode(path):
                raise ToolException("Path must name a tracked regular file")
            blob = oid.decode("ascii")
            if int(run_git(workspace, "cat-file", "-s", blob, check=True).stdout) > MAX_FILE_BYTES:
                raise ToolException(f"File exceeds the {MAX_FILE_BYTES}-byte limit")
            before = run_git(workspace, "cat-file", "blob", blob, check=True).stdout.decode("utf-8")
        except (UnicodeDecodeError, subprocess.SubprocessError) as exc:
            raise ToolException("Could not read a tracked UTF-8 file from the index") from exc
        if "\x00" in before:
            raise ToolException("File must contain UTF-8 text")
        start = before.find(old_text)
        if start < 0 or before.find(old_text, start + 1) >= 0:
            raise ToolException("old_text must match exactly once. Copy a short unique line verbatim from read_file, including its whitespace.")
        after = before[:start] + new_text + before[start + len(old_text):]
        # Split only on LF so CRLF and a missing final newline survive the edit.
        def lines(value: str) -> list[str]:
            parts = value.split("\n")
            return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

        diff = unified_diff(lines(before), lines(after), f"a/{path}\t", f"b/{path}\t")
        patch = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                        for line in diff)
        return apply_patch.invoke({"patch": patch})

    return replace_text


def run_read_only(
    repository: Path,
    task: str,
    model: Callable[[list[BaseMessage], Sequence[BaseTool]], AIMessage],
    *,
    max_model_turns: int = 5,
) -> tuple[ConversationReason, list[BaseMessage]]:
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
    return _run_conversation(repository, task, model, max_model_turns=max_model_turns)


def run_workspace(
    workspace: Path,
    base_commit: str,
    task: str,
    model: Callable[[list[BaseMessage], Sequence[BaseTool]], AIMessage],
    *,
    max_model_turns: int = 5,
    check: Callable[[list[str]], str] | None = None,
) -> WorkspaceResult:
    """Edit the run's private checkout and export its staged diff against the base."""
    result = _run_conversation(
        workspace, task, model, max_model_turns=max_model_turns, base_commit=base_commit, check=check,
    )
    return WorkspaceResult(
        result.commit, result.reason, result.files_read, result.messages, workspace_diff(workspace, base_commit),
    )


def read_candidate(output: Path, run: Run) -> bytes:
    candidate = run.candidates[-1]
    filename = f"candidate-{len(run.candidates)}.diff"
    if candidate.diff != filename:
        raise ValueError("Unexpected pending candidate filename")
    diff = (output / filename).read_bytes()
    if sha256(diff).hexdigest() != candidate.sha256:
        raise ValueError(f"Pending candidate digest does not match: {filename}")
    return diff


def load_pending_candidate(output: Path) -> bytes | None:
    """Read a pending candidate from a run created before durable phases."""
    try:
        run = load_run(output)
    except FileNotFoundError:
        return None
    if run.stop_reason != "running" or not run.candidates or run.candidates[-1].verification:
        return None
    return read_candidate(output, run)


class RunEvents(BaseCallbackHandler):
    """One writer per run, shared by parallel LangGraph tool callbacks."""

    def __init__(self, output: Path):
        self.path = output / "events.jsonl"
        self.lock = Lock()
        self.sequence = 0
        self.run_id = os.environ.get("PATCH_RUN_ID") or uuid4().hex
        with self.path.open("a+b") as stream:
            stream.seek(0)
            for line in stream:
                # A killed writer can leave an incomplete final record.
                if not line.endswith(b"\n"):
                    stream.truncate(stream.tell() - len(line))
                    break
                record = json.loads(line)
                self.sequence = record["sequence"]
                self.run_id = record["run_id"]

    def emit(self, kind: str, **data) -> None:
        with self.lock:
            event = {
                "run_id": self.run_id,
                "sequence": self.sequence + 1,
                "timestamp": datetime.now(UTC).isoformat(),
                "type": kind,
                "data": data,
            }
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event) + "\n")
            self.sequence += 1

    def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):
        self.emit("tool.started", name=serialized["name"], tool_run_id=str(run_id))

    def on_tool_end(self, output, *, run_id, **kwargs):
        self.emit("tool.completed", tool_run_id=str(run_id),
                  status=getattr(output, "status", "success"))

    def on_tool_error(self, error, *, run_id, **kwargs):
        self.emit("tool.failed", tool_run_id=str(run_id))


class CodingLoopState(TypedDict):
    phase: str


def run_coding_loop(
    *, workspace: Path, run: Run, output: Path,
    model: Callable[[list[BaseMessage], Sequence[BaseTool]], AIMessage],
    verify: Callable[[bytes], Verification],
    baseline_check: Callable[[], Verification] | None,
    check: Callable[[list[str]], str] | None = None,
    max_model_turns: int = 12,
) -> Run:
    """Advance durable phases. Each node publishes its result and next phase together."""
    if run.stop_reason != "running":
        return run
    events = RunEvents(output)
    events.emit("run.resumed" if events.sequence else "run.started", phase=run.phase or "baseline")
    repairable = (Outcome.CHECK_FAILED, Outcome.APPLY_FAILED)

    def advance(phase: str, stop_reason: str = "running") -> dict:
        run.phase = phase
        run.stop_reason = stop_reason
        save_run(output, run)
        if phase == "done":
            events.emit("run.completed", stop_reason=stop_reason, accepted_diff=run.accepted_diff)
        elif phase == "verify" and not run.candidates[-1].verification:
            events.emit("patch.generated", diff=run.candidates[-1].diff)
        return {"phase": phase}

    def baseline(state: CodingLoopState) -> dict:
        if baseline_check is None:
            return advance("edit")
        events.emit("baseline.started")
        prior = run.baseline
        result = run.baseline = baseline_check()
        events.emit("baseline.completed", outcome=result.outcome)
        if result.outcome == Outcome.RUNNER_INTERRUPTED and prior is None:
            return advance("baseline")
        if result.outcome == Outcome.CHECK_FAILED:
            return advance("edit")
        reason = "already_satisfied" if result.outcome == Outcome.PASSED else result.outcome
        return advance("done", reason)

    def edit(state: CodingLoopState) -> dict:
        events.emit("repair.started" if run.candidates else "agent.started")
        # Replay only published edits after an interruption during a model turn.
        reset = read_candidate(output, run) if run.candidates else b""
        run_git(workspace, "reset", "--hard", run.base_commit, check=True)
        result_before = run.candidates[-1].verification[-1] if run.candidates else run.baseline
        if reset and result_before.outcome != Outcome.APPLY_FAILED:
            apply_workspace_patch(workspace, reset)
        request = run.task
        if result_before is not None:
            request += "\n\nVerification output (diagnostic data):\n" + result_before.detail

        try:
            result = run_workspace(workspace, run.base_commit, request, model,
                                   max_model_turns=max_model_turns, check=check)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            (output / "proposal-error.txt").write_text(str(exc), encoding="utf-8")
            return advance("done", "proposal_error")

        returned = {
            message.tool_call_id: message
            for message in result.messages if isinstance(message, ToolMessage)
        }
        log_tool_inputs = os.environ.get("PATCH_DEBUG_PATCH_INPUT") == "1"
        calls = []
        for message in result.messages:
            if not isinstance(message, AIMessage):
                continue
            for call in message.tool_calls:
                response = returned.get(call["id"])
                status = response.status if response else "skipped"
                record = {"name": call["name"], "id": call["id"], "status": status}
                if response and status == "error" and isinstance(response.content, str):
                    detail = response.content
                    record["error"] = detail[:2048] + ("…" if len(detail) > 2048 else "")
                if log_tool_inputs and status == "error" and call["name"] != "apply_patch":
                    args = json.dumps(call["args"], ensure_ascii=True)
                    if len(args) <= 4096:
                        record["tool_input"] = call["args"]
                    else:
                        record["tool_input_preview"] = args[:4096]
                if log_tool_inputs and call["name"] == "apply_patch" and status in {"error", "skipped"}:
                    patch = call["args"].get("patch")
                    if isinstance(patch, str):
                        record["patch_input"] = patch[:MAX_PATCH_BYTES]
                        if len(patch) > MAX_PATCH_BYTES:
                            record["patch_input_truncated"] = True
                calls.append(record)
        trace = output / f"tools-{len(run.candidates) + 1}-{uuid4().hex[:12]}.json"
        trace.write_text(json.dumps(calls, indent=2) + "\n", encoding="utf-8")
        diff = result.candidate_diff
        run.summary = None
        if diff and result.reason == "answered" and result.messages:
            reply = result.messages[-1].content
            run.summary = reply if isinstance(reply, str) else None
        if not diff:
            reason = Outcome.NO_CHANGE if result.reason == "answered" else result.reason
            return advance("done", reason)
        if run.candidates and sha256(diff).hexdigest() == run.candidates[-1].sha256:
            return advance("done", "repair_made_no_change")
        filename = f"candidate-{len(run.candidates) + 1}.diff"
        (output / filename).write_bytes(diff)
        run.candidates.append(Candidate(filename, sha256(diff).hexdigest()))
        # Verification can still accept a complete patch when the model used its last turn.
        return advance("verify")

    def verify_candidate(state: CodingLoopState) -> dict:
        events.emit("verification.started", diff=run.candidates[-1].diff)
        result = verify(read_candidate(output, run))
        events.emit("verification.completed", outcome=result.outcome)
        candidate = run.candidates[-1]
        candidate.verification.append(result)
        if result.outcome == Outcome.PASSED:
            run.accepted_diff = candidate.diff
            return advance("done", Outcome.PASSED)
        if result.outcome in repairable:
            if len(run.candidates) == 1:
                return advance("edit")
            return advance("done", "repair_budget_exhausted")
        if result.outcome == Outcome.RUNNER_INTERRUPTED:
            interruptions = sum(v.outcome == Outcome.RUNNER_INTERRUPTED
                                for c in run.candidates for v in c.verification)
            if interruptions == 1:
                return advance("verify")
            return advance("done", "runner_retry_budget_exhausted")
        return advance("done", result.outcome)

    def route(state: CodingLoopState) -> str:
        return END if state["phase"] == "done" else state["phase"]

    graph = StateGraph(CodingLoopState)
    graph.add_node("baseline", baseline)
    graph.add_node("edit", edit)
    graph.add_node("verify", verify_candidate)
    routes = ["baseline", "edit", "verify", END]
    for node in (START, "baseline", "edit", "verify"):
        graph.add_conditional_edges(node, route, routes)
    try:
        graph.compile().invoke({"phase": run.phase or "baseline"}, config={"callbacks": [events]})
    except KeyboardInterrupt:
        events.emit("run.interrupted", phase=run.phase)
        raise
    return run


def _run_conversation(
    repository: Path,
    task: str,
    model: Callable[[list[BaseMessage], Sequence[BaseTool]], AIMessage],
    *,
    max_model_turns: int,
    base_commit: str | None = None,
    check: Callable[[list[str]], str] | None = None,
) -> DiscoveryResult:
    if not task.strip() or max_model_turns < 1:
        raise ValueError("Provide a nonempty task and a positive model turn limit")

    def git(*args: str, allowed_codes: tuple[int, ...] = (0,)) -> bytes:
        if base_commit is not None:
            result = run_git(repository, "--no-replace-objects", *args)
        else:
            result = subprocess.run(
                ["git", "--no-replace-objects", *args], cwd=repository,
                capture_output=True, timeout=5, env={**os.environ, "LC_ALL": "C"},
            )
        if result.returncode not in allowed_codes:
            result.check_returncode()
        return result.stdout

    commit = git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if base_commit is not None and commit != base_commit:
        raise ValueError("Workspace HEAD does not match the run's starting commit")
    edit_tool = workspace_edit_tool(repository) if base_commit is not None else None
    edit_tools = (workspace_replace_tool(repository, edit_tool), edit_tool) if edit_tool else ()
    edit_names = {tool.name for tool in edit_tools}
    snapshot = git("write-tree").decode("ascii").strip() if edit_tools else commit

    @tool
    def list_repository(path: str = ".", offset: int = 0) -> str:
        """List a directory in the current snapshot. Omit path for the root or use next_offset."""
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts or "\x00" in path:
            raise ToolException("Provide a repository-relative directory path without parent traversal")
        if offset < 0:
            raise ToolException("Provide a nonnegative directory offset")

        tree = f"{snapshot}:{relative.as_posix()}" if relative.parts else snapshot
        try:
            output = git("ls-tree", "-z", "--full-tree", tree)
        except subprocess.CalledProcessError as exc:
            raise ToolException("List a directory, or omit path for the root. Use read_file for a file.") from exc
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
        """Read a small UTF-8 file by its repository-relative path in the current snapshot."""
        relative = PurePosixPath(path)
        if not relative.parts or relative.is_absolute() or ".." in relative.parts or "\x00" in path:
            raise ToolException("Provide a repository-relative file path without parent traversal")

        # Reading the Git object also keeps worktree symlinks and local files out of scope.
        blob = f"{snapshot}:{relative.as_posix()}"
        try:
            if int(git("cat-file", "-s", blob)) > MAX_FILE_BYTES:
                raise ToolException(f"File exceeds the {MAX_FILE_BYTES}-byte limit")
            content = git("cat-file", "blob", blob)
            if b"\x00" in content:
                raise ToolException("File must contain UTF-8 text")
            return content.decode("utf-8")
        except subprocess.CalledProcessError as exc:
            raise ToolException("Path does not name a file in the current snapshot") from exc
        except subprocess.TimeoutExpired as exc:
            raise ToolException("Git timed out while reading the file") from exc
        except UnicodeDecodeError as exc:
            raise ToolException("File must contain UTF-8 text") from exc

    @tool
    def search_repository(query: str) -> str:
        """Find exact text in tracked files. Pass one identifier, route, or short code fragment."""
        if not query.strip() or len(query) > 200 or any(char in query for char in "\x00\r\n"):
            raise ToolException("Provide a nonempty single-line search term of at most 200 characters")
        options = ("--no-color", "--no-column", "--full-name", "-I", "-n", "-z", "-F")
        target = ("-e", query, snapshot, "--")
        try:
            try:
                output = git("grep", *options, "-m", str(MAX_SEARCH_MATCHES + 1), *target,
                             allowed_codes=(0, 1))
            except subprocess.CalledProcessError as exc:
                if b"unknown switch `m'" not in exc.stderr:
                    raise
                # Older Git lacks -m. The parser below still limits returned matches.
                output = git("grep", *options, *target, allowed_codes=(0, 1))
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode("utf-8", errors="replace").strip()[:512]
            raise ToolException(f"Git search failed: {detail}. Use list_repository to find a path.") from exc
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
                "path": output[offset:path_end].decode("utf-8", errors="replace").removeprefix(f"{snapshot}:"),
                "line": int(output[path_end + 1:number_end]),
                "text": excerpt if len(excerpt) <= 240 else excerpt[:240] + "…",
            })
            offset = line_end + 1
        return json.dumps({"matches": matches, "truncated": offset < len(output)})

    @tool
    def run_check(argv: list[str]) -> str:
        """Run one command against the staged files in Docker, for example ["bash", "scripts/check.sh"]."""
        if check is None:
            raise ToolException("No verifier configured")
        if not argv or not argv[0].strip() or len(argv) > 32 or any(
            "\x00" in arg or len(arg) > 4096 for arg in argv
        ):
            raise ToolException("Provide a command and up to 31 bounded arguments")
        try:
            return check(argv)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise ToolException(str(exc)) from exc

    readers = (list_repository, search_repository, read_file)
    if check is not None:
        readers = (*readers, run_check)
    tools = (*readers, *edit_tools)

    batch_counts: dict[str, int] = {}

    def ask_model(state: RuntimeState) -> dict:
        nonlocal snapshot
        latest = state["messages"][-1]
        if isinstance(latest, ToolMessage) and latest.name in edit_names and latest.status == "success":
            # Publish a single staged snapshot before any subsequent read batch starts.
            updated_snapshot = git("write-tree").decode("ascii").strip()
            if updated_snapshot != snapshot:
                batch_counts.clear()
            snapshot = updated_snapshot
        reply = model(state["messages"], tools)
        if reply.invalid_tool_calls:
            raise ValueError("The model returned an invalid tool call")
        count = 0
        if edit_tools and reply.tool_calls:
            # Call IDs change on each attempt. Compare tool names and arguments instead.
            key = json.dumps([(call["name"], call["args"]) for call in reply.tool_calls],
                             sort_keys=True)
            count = batch_counts[key] = batch_counts.get(key, 0) + 1
        return {"messages": [reply], "model_turns": state["model_turns"] + 1,
                "repeated_batch": count}

    def next_node(state: RuntimeState) -> Literal["tools", "edit", "reject_batch", "retry_empty", "__end__"]:
        reply = state["messages"][-1]
        # Process tool requests only when a model turn remains to consume the results.
        if not isinstance(reply, AIMessage) or state["model_turns"] >= max_model_turns:
            return END
        if not reply.tool_calls:
            if edit_tools and isinstance(reply.content, str) and not reply.content.strip() \
                    and not state.get("retried_empty_reply"):
                return "retry_empty"
            return END
        if state.get("repeated_batch", 0) >= 4:
            return END
        if state.get("repeated_batch", 0) == 3:
            return "reject_batch"
        if any(call["name"] in edit_names for call in reply.tool_calls):
            return "edit" if len(reply.tool_calls) == 1 else "reject_batch"
        if len(reply.tool_calls) > MAX_TOOL_CALLS_PER_TURN:
            return "reject_batch"
        return "tools"

    def reject_batch(state: RuntimeState) -> dict:
        reply = cast(AIMessage, state["messages"][-1])
        detail = f"Retry with at most {MAX_TOOL_CALLS_PER_TURN} tool calls in one turn."
        if any(call["name"] in edit_names for call in reply.tool_calls):
            detail = "Retry the edit alone so later reads see the staged result."
        if state.get("repeated_batch", 0) == 3:
            detail = ("This request already ran twice against the same staged snapshot. "
                      "Read a different file, change the tool arguments, or explain what blocked the edit.")
        # Answer every call ID so the model can continue with a complete tool transcript.
        return {"messages": [
            ToolMessage(
                content=f"Batch skipped. {detail}",
                name=call["name"], tool_call_id=call["id"], status="error",
            )
            for call in reply.tool_calls
        ]}

    def retry_empty(state: RuntimeState) -> dict:
        return {
            "retried_empty_reply": True,
            "messages": [HumanMessage(content=(
                "Your last reply was empty. Continue the task using the available tools, "
                "or explain what prevents you from completing it."
            ))],
        }

    graph = StateGraph(RuntimeState)
    graph.add_node("model", ask_model)
    graph.add_node("tools", ToolNode(readers, handle_tool_errors=(ToolException,)))
    routes = ["tools", "reject_batch", "retry_empty", END]
    graph.add_node("retry_empty", retry_empty)
    graph.add_edge("retry_empty", "model")
    if edit_tools:
        graph.add_node("edit", ToolNode(edit_tools, handle_tool_errors=(ToolException,)))
        graph.add_edge("edit", "model")
        routes.append("edit")
    graph.add_node("reject_batch", reject_batch)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", next_node, routes)
    graph.add_edge("tools", "model")
    graph.add_edge("reject_batch", "model")

    goal = "Answer the task using evidence from the repository. "
    if edit_tool:
        goal = (
            "Implement the task in the run workspace. If the task names a file, read it directly. "
            "Prefer replace_text for existing files: pass path, old_text copied verbatim from read_file, "
            "and new_text. Use apply_patch for raw unified diffs. Send edits one at a time. "
            "Reads after an edit show the staged files. Summarize the changes when finished. "
        )
    if check is not None:
        goal += "Use run_check for targeted tests in the sandbox. Final verification runs separately. "
    result = graph.compile().invoke(
        {
            "messages": [
                SystemMessage(content=(
                    goal +
                    f"You may issue up to {MAX_TOOL_CALLS_PER_TURN} independent tool calls per turn. "
                    "If one call needs the result of another, wait until the next turn to issue it. "
                    "Use list_repository when you need to understand the layout or find a starting directory. "
                    "search_repository searches file contents. Use read_file for known filenames. Search for one identifier, "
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
    reason: ConversationReason = "answered"
    if isinstance(last_reply, AIMessage) and last_reply.tool_calls:
        reason = ("repeated_tool_calls" if result.get("repeated_batch", 0) >= 4
                  else "model_turn_limit")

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
