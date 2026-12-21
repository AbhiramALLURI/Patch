# Decisions Log

One entry per non-trivial choice. Newest at the bottom.
Rule: if I can't fill in "Why" in my own words, I don't understand it yet.

---

## D-001: <short title>
- **Date:** YYYY-MM-DD
- **Context:** What problem or question forced a decision?
- **Options considered:**
  1. <option A> — pros / cons
  2. <option B> — pros / cons
- **Decision:** <what we chose>
- **Why:** <reasoning, in my own words>
- **Consequences:** What this makes easier/harder later; what would make us revisit it.

---

## D-002: <short title>
- **Date:**
- **Context:**
- **Options considered:**
- **Decision:**
- **Why:**
- **Consequences:**

---

## D-003: Provider-independent chat contract
- **Date:** 2026-12-11
- **Context:** Support multiple inference providers without changing callers.
- **Options considered:** Protocol; abstract base class; direct provider coupling.
- **Decision:** Use ChatModel Protocol with generate(system_prompt, user_prompt) -> str.
- **Why:** A common method contract separates model communication from orchestration.
- **Consequences:** Static structural typing; richer responses may require extending the contract.

## D-004: Direct Ollama HTTP adapter
- **Date:** 2026-12-11
- **Context:** Local inference without Bedrock access.
- **Options considered:** urllib; existing httpx dependency; LangChain.
- **Decision:** Use urllib and Ollama /api/chat.
- **Why:** Learn the HTTP boundary directly without introducing another dependency or framework.
- **Consequences:** HTTP errors propagate; retries and richer error handling are deferred.

## D-005: Synchronous non-streaming inference
- **Date:** 2026-12-11
- **Context:** Establish basic model communication first.
- **Options considered:** Blocking response; streaming; asynchronous inference.
- **Decision:** Return only message.content from a complete response.
- **Why:** Keep the first adapter simple to understand and test.
- **Consequences:** No live tokens or inference metrics yet.

## D-006: Configurable connection
- **Date:** 2026-12-11
- **Context:** Support different local models and deployment environments.
- **Options considered:** Constructor parameters; fixed constants; environment configuration.
- **Decision:** Configurable model, base URL and timeout, with qwen3:8b, localhost:11434 and 300 seconds as defaults.
- **Why:** Change connection settings without changing request logic.
- **Consequences:** Container networking and timeout tuning remain deployment concerns.

## D-007: Initial inference settings
- **Date:** 2026-12-11
- **Context:** Reduce complexity of the initial connectivity test.
- **Options considered:** Thinking enabled or disabled; configurable sampling.
- **Decision:** Disable thinking and use temperature zero initially.
- **Why:** Reduce response variability and avoid handling separate thinking output.
- **Consequences:** Coding quality may benefit from thinking; revisit during evaluation. Temperature zero does not guarantee determinism.

## D-008: Local development model
- **Date:** 2026-12-12
- **Context:** Qwen3 8B inference was too slow for local iteration.
- **Options considered:** Qwen3 1.7B; larger local models; hosted inference.
- **Decision:** Select Qwen3 1.7B explicitly for local development; retain configurable adapter defaults.
- **Why:** Measured response time improved from 650.91s to 19.63s in single-run benchmarks.
- **Consequences:** Lower coding capability may require stronger models for evaluation.

## D-009: Complete-file generation
- **Date:** 2026-12-12
- **Context:** Convert coding tasks into candidate changes.
- **Options considered:** Complete source; direct unified diffs; structured edits.
- **Decision:** Generate complete modified Python source initially.
- **Why:** Simplify model output and allow deterministic diff generation later.
- **Consequences:** Higher token usage for large files; diff generation is deferred.

## D-010: Candidate generator separation
- **Date:** 2026-12-12
- **Context:** Introduce task-specific prompting without coupling to Ollama.
- **Options considered:** Separate generator; generation logic inside adapter.
- **Decision:** Use CandidateGenerator with an injected ChatModel.
- **Why:** Separate application prompting from provider communication and enable fake-model testing.
- **Consequences:** Runner integration remains a separate step.

## D-011: JSON user prompts
- **Date:** 2026-12-12
- **Context:** Communicate task and source distinctly.
- **Options considered:** JSON serialization; plain-text templates.
- **Decision:** Serialize task and source as JSON.
- **Why:** Make input field boundaries explicit.
- **Consequences:** JSON input does not enforce output format or prevent prompt injection.

## D-012: Strict syntax validation
- **Date:** 2026-12-12
- **Context:** Model responses may contain prose, Markdown or invalid Python.
- **Options considered:** Reject malformed output; automatically clean or repair it; accept raw output.
- **Decision:** Reject empty responses and validate stripped source using ast.parse; append a newline.
- **Why:** Detect malformed source without executing it.
- **Consequences:** Syntax does not establish functional correctness; response cleaning is deferred.

## D-013: Deterministic diff generation
- **Date:** 2026-12-12
- **Decision:** Use Python difflib for single-file unified diffs.
- **Why:** Deterministic, lightweight, no LLM or subprocess required.
- **Options considered:** Native Git subprocess; LLM-generated diff.
- **Consequences:** Repository-level changes and unusual file formats remain out of scope.

## D-014: Independent diff function
- **Date:** 2026-12-12
- **Decision:** Implement generate_diff as a separate pure function.
- **Why:** No retained state or external dependencies are needed.
- **Options considered:** Class-based generator; integration into CandidateGenerator.
- **Consequences:** Independently testable without Ollama or Docker.

## D-015: Diff output contract
- **Date:** 2026-12-12
- **Decision:** Return UTF-8 encoded bytes.
- **Why:** Compatible with the existing runner and candidate hashing.
- **Options considered:** Return strings and encode in the runner.
- **Consequences:** Identical sources return empty bytes.

## D-016: Initial text file scope
- **Date:** 2026-12-12
- **Decision:** Require nonempty source strings to end in a newline.
- **Why:** Avoid malformed patches from missing final newlines.
- **Options considered:** Implement missing-newline handling immediately.
- **Consequences:** Only ordinary existing text files with trusted relative paths are supported initially; path validation, unusual line endings and broader file operations are deferred.

## D-017: Separate LLM proposer
- **Date:** 2026-12-12
- **Decision:** Compose candidate and diff generators in a separate proposer.
- **Why:** Preserve separation of responsibilities.
- **Options considered:** Direct runner integration.
- **Consequences:** Components remain independently testable.

## D-018: Preserve runner contract
- **Date:** 2026-12-12
- **Decision:** Keep the existing propose callback signature.
- **Why:** Decouple orchestration from model generation.
- **Options considered:** Modify the runner.
- **Consequences:** Existing runner and verifier remain unchanged.

## D-019: Incremental integration
- **Date:** 2026-12-12
- **Decision:** Implement initial generation before repair.
- **Why:** Validate each stage independently.
- **Options considered:** Implement the complete loop together.
- **Consequences:** Runner wiring and feedback-aware generation are deferred.

## D-020: Closure-based proposer
- **Date:** 2026-12-12
- **Decision:** Capture generation inputs in a closure.
- **Why:** Satisfy the existing callable contract without changing the runner.
- **Options considered:** Callable class.
- **Consequences:** Inference is deferred until the returned callback is invoked.

## D-021: Explicit unsupported repair
- **Date:** 2026-12-12
- **Decision:** Reject non-None verification feedback with NotImplementedError.
- **Why:** Prevent blind retries that ignore verification feedback.
- **Options considered:** Ignore feedback and regenerate.
- **Consequences:** A repair request currently ends the run with proposal_error; intelligent repair remains unsupported.

## D-022: Reuse pagination verification
- **Date:** 2026-12-12
- **Decision:** Keep existing pagination fixture and checks for initial LLM integration.
- **Why:** Isolate changes to candidate generation.
- **Options considered:** Introduce dynamic tests simultaneously.
- **Consequences:** Verification remains fixture-specific.

## D-023: Inject proposer factory into demo
- **Date:** 2026-12-12
- **Decision:** Accept an optional factory receiving task, relative path and baseline source and returning the runner callback.
- **Why:** Reuse existing fixture setup, runner and verifier without duplicating logic.
- **Options considered:** Separate integration script; refactor fixture setup.
- **Consequences:** Existing scripted and Bedrock modes remain available; CLI wiring is deferred.

## D-025: Guard proposal strategy selection
- **Date:** 2026-12-12
- **Decision:** Reject conflicting edit/never_fix options with an injected proposer and require Docker for injected proposals.
- **Why:** Avoid ambiguous strategy selection and preserve the existing model verification isolation requirement.
- **Options considered:** Silently prioritize one strategy.
- **Consequences:** Callers must select one strategy explicitly.

## D-026: Treat empty diffs as no-change observations
- **Date:** 2026-12-12
- **Decision:** Skip Git patch application for empty bytes and verify the clean baseline.
- **Why:** Unchanged code may already satisfy the task; an empty diff is not inherently an error.
- **Options considered:** Reject empty diffs in the proposer or diff generator.
- **Consequences:** Existing verification outcomes remain unchanged for now.

## D-027: Verify requirement satisfaction before reporting existing implementation
- **Date:** 2026-12-12
- **Decision:** Require relevant verification evidence before concluding that unchanged code satisfies a task.
- **Why:** Neither an empty diff nor a model claim proves correctness.
- **Options considered:** Trust the model's assessment.
- **Consequences:** Empty candidates now reach verification; explicit already_satisfied reporting is deferred.

## D-031: Determine already_satisfied at the runner level
- **Date:** 2026-12-13
- **Decision:** Set the run stop reason to `already_satisfied` when an empty candidate passes verification.
- **Why:** The runner combines candidate changes and verification evidence while the verifier remains reusable.
- **Options considered:** Add a verifier outcome or introduce a separate run outcome enum.
- **Consequences:** Verification remains `passed`; only the run conclusion changes. Satisfaction is limited to the requirements covered by the checks. Baseline verification before generation is deferred.

## D-032: Run a caller-supplied acceptance check before model inference
- **Date:** 2026-12-13
- **Decision:** On repository runs, the runner executes the optional acceptance check at Git HEAD before generating a candidate. Regression checks run against candidates.
- **Why:** Only task-specific evidence can justify skipping implementation. Regression commands remain usable on their own.
- **Consequences:** A baseline assertion failure becomes the initial model feedback. A passing baseline stops the run before inference. Other baseline errors stop the run with diagnostics.

## D-033: Keep the local repository workflow focused on one tracked Python file
- **Date:** 2026-12-13
- **Decision:** Reuse the existing Ollama source editor and diff builder. Verify each candidate in an isolated copy of the same commit and record the accepted diff in the report.
- **Why:** Full-file generation fits the existing model interface and lets the runner rebuild a candidate diff for each attempt without changing the target checkout.
- **Consequences:** The CLI needs a repository-relative Python file and caller-provided checks. Multi-file edits and model-authored checks are future capabilities.

## D-034: Use an explicit graph for the coding runtime
- **Date:** 2026-12-15
- **Decision:** Use LangGraph for model and tool turns with an injected model callable.
- **Why:** Keep the turn sequence visible and test it with a scripted model.
- **Options considered:** A plain Python loop or extending the single-file proposer.
- **Consequences:** Provider integration can use the same tool contract in a later slice.

## D-035: Read the repository at the starting commit
- **Date:** 2026-12-15
- **Decision:** Give the read-only tool access to bounded UTF-8 text from the starting Git commit.
- **Why:** Make repeated reads independent of local, uncommitted workspace changes.
- **Options considered:** Read files directly from the working tree.
- **Consequences:** When the runtime gains editing, it will need to read its edits in a separate workspace.

## D-036: Bound the coding conversation
- **Date:** 2026-12-15
- **Decision:** Allow one tool call per turn and stop with a specific reason when the model-turn budget is exhausted.
- **Why:** Keep this first loop predictable and leave a model turn to consume each executed tool result.
- **Options considered:** Allow parallel tool calls and rely on LangGraph's recursion limit.
- **Consequences:** The final request is recorded when the budget expires before it can run.

## D-037: Let the model choose literal repository searches
- **Date:** 2026-12-15
- **Decision:** Expose `search_repository` alongside `read_file`. The model supplies the term, and Patch runs `git grep` against the starting commit.
- **Why:** A question can lead to several searches while Patch controls the command, snapshot, and amount of context returned.
- **Options considered:** Start with directory listing or let the model supply shell commands.
- **Consequences:** The model sees bounded path and line matches and chooses which files to read.

## D-038: Use native Ollama tool calling for repository discovery
- **Date:** 2026-12-15
- **Decision:** Extend the existing Ollama HTTP adapter to send tool schemas and translate tool requests and results between Ollama and LangGraph.
- **Why:** The model can choose a tool using the task and previous results, and the single-file proposer can keep its text interface.
- **Options considered:** Parse tool requests from generated text or add a separate Ollama integration package.
- **Consequences:** Discovery requires an Ollama model that supports tool calling and a reachable Ollama endpoint.

## D-039: Guide the model toward code identifiers
- **Date:** 2026-12-15
- **Decision:** Explain literal search in the prompt and direct the model to vary a missed query and read promising matches.
- **Why:** A live run repeated natural-language terms and reached the turn limit without reading any file.
- **Options considered:** Increase the turn budget or expand queries in the search tool.
- **Consequences:** The model remains responsible for selecting search terms. The original pagination question can be rerun unchanged.

## D-040: List one repository directory at a time
- **Date:** 2026-12-15
- **Decision:** Use `git ls-tree` at the starting commit and page the entries of the requested directory.
- **Why:** The model can orient itself without loading a recursive file list. Stable offsets let it continue through wide directories.
- **Options considered:** Return a recursive list of tracked paths or build a repository symbol map first.
- **Consequences:** Listing, search, and file reads share the same snapshot. The model chooses which directories to explore.

## D-041: Allow bounded batches of read-only tools
- **Date:** 2026-12-15
- **Decision:** Allow up to three independent tool calls per model turn. Return an error for each requested call in an oversized batch so the model can retry.
- **Why:** The model can explore multiple leads in one turn while the runtime controls how many tools execute.
- **Options considered:** Require single calls or execute every requested call.
- **Consequences:** This replaces the single-call limit in D-036. Calls that depend on previous tool output still need a later model turn.

## D-042: Show tool results alongside requests in the CLI trace
- **Date:** 2026-12-15
- **Decision:** Group requests by model turn and pair them with tool results by call ID. Summarize results and distinguish skipped calls from errors.
- **Why:** The request-only output made it unclear whether pagination files were read before the turn limit.
- **Options considered:** Print full tool output or add live streaming events.
- **Consequences:** The CLI shows the completed run's trace without echoing full file contents or search excerpts.

## D-043: Return discovery evidence tied to its starting commit
- **Date:** 2026-12-16
- **Decision:** Return the starting commit, stop reason, paths from successful file reads, and transcript in a structured result.
- **Why:** The editing stage can use the same snapshot and tell which files the model actually read.
- **Options considered:** Parse paths from the final answer or treat all search matches as inspected files.
- **Consequences:** A run that reaches its turn limit can still report partial evidence. The caller uses the stop reason to decide whether to proceed.

## D-044: Store the detached checkout in the run directory
- **Decision:** Reserve a private run directory and make an independent Git clone at its starting commit. Give verification a disposable clone with its own index.
- **Why:** The agent's files can survive a process restart, and applying a candidate for verification cannot alter the agent's index or working tree.
- **Options considered:** A temporary clone for the entire run or a worktree linked to the caller's Git repository.
- **Consequences:** Each run owns a checkout on disk. Graph checkpoints and candidate recovery will use that workspace in subsequent slices.

## D-045: Stage applied workspace patches and export the candidate from Git
- **Decision:** Accept a bounded Git unified diff and apply it with `git apply --index`. Generate the candidate from the staged changes against the pinned base commit.
- **Why:** Git validates patch context, and its index records additions, edits, and deletions for the same candidate diff the verifier can replay.
- **Options considered:** Exact-text replacement and whole-file writes.
- **Consequences:** Each tool call returns the cumulative staged paths. The verifier receives a Git-generated diff, and the agent workflow must serialize mutations to a run's workspace.

## D-046: Route workspace edits through a dedicated graph node
- **Decision:** Execute `apply_patch` alone, then refresh the staged snapshot used by repository tools. Export the candidate against the starting commit.
- **Why:** Each read batch sees a consistent version of the files, and a successful edit is visible on the next turn.
- **Options considered:** Run edits in the read-tool batch or use a separate editing workflow after discovery.
- **Consequences:** The model retries a mixed batch with the edit on its own turn. The result carries both the candidate diff and the stop reason so callers can distinguish a completed turn sequence from a partial edit.

## D-047: Route workspace verification and repair through LangGraph
- **Decision:** Enter the workspace graph when a repository task omits `--file`. Put baseline, editing, and candidate verification in graph nodes.
- **Why:** Verification determines whether to stop, retry the same candidate after interruption, or give the model one repair attempt against its staged edits.
- **Options considered:** Use the existing runner to route verification, or combine editing and checking into one node.
- **Consequences:** The graph uses the existing Docker checker and reports. Normal proposals and repairs each get 12 model turns. A turn-limited diff remains available for inspection.

## Durable workspace coding loop

- **DECISION:** Save verification inputs once in `verification.json` and copy the acceptance script — preserves original arguments and exact script bytes across restarts — require the caller to supply the original flags at every restart.
- **DECISION:** Resolve the verifier image to its local Docker image ID — a mutable tag can point to different contents after a restart — persist the tag alone. The same image must still be present wherever the run resumes.
- **DECISION:** Persist the current phase and its result together in the run report — recovery can derive the next node and remaining candidate retry budget from the same history — save LangGraph's entire model conversation to a separate checkpoint database.
- **DECISION:** Replay the last published Git diff before starting a recovered edit — a process can stop midway through a model conversation and leave staged changes — continue from whatever is currently staged. The model conversation restarts at that boundary.
- **DECISION:** Serialize workspace ownership with a file lock — two processes advancing one run could overwrite verification results or corrupt its index — rely on the CLI caller to prevent simultaneous resumes.
- **DECISION:** Give the model a targeted Docker command tool and run configured final checks independently — test output helps the model iterate, and the final result uses the original checks against the exact candidate — let the model decide when its own tests are sufficient.
- **DECISION:** Execute argument lists in Docker, with explicit Bash support — preserves shell scripts where projects need them and keeps simple commands literal — invoke every command through a shell.
- **DECISION:** Record tool call names, IDs, and statuses plus bounded check output — provides a debugging record with predictable retained output — persist the complete prompt and conversation transcript.
- **DECISION:** Keep one model repair and one candidate verifier retry — bounds calls and distinguishes failed assertions from interruptions — retry both indefinitely or apply a single shared budget.
- **DECISION:** Keep compatibility for older pending-candidate runs — they already have a recorded diff and base commit — require all historical runs to be regenerated with the new workspace settings.

### Workspace execution events

- **DECISION:** Append one JSON object per line to `events.jsonl` so observers can follow a run with `tail -F` without polling the full snapshot. Each event has a stable `run_id`, a one-based `sequence`, a UTC `timestamp`, a `type`, and a `data` object.
- **DECISION:** Keep `run.json` authoritative for recovery. The two files are written separately, so a crash can leave gaps in the observed lifecycle. Resume discards an unfinished trailing line and continues the last complete sequence. One process owns each output directory and a lock orders concurrent tool callbacks.
- **DECISION:** Record tool names, callback IDs and statuses. Keep prompts, arguments, tool output and exception text out of the timeline. Check `outcome` on completed checks and `stop_reason` on completed runs to determine success.

### Local execution API

- **DECISION:** Use a single FastAPI process and up to four concurrent CLI subprocesses. The server owns repository and regression settings. Only trusted local users should have access. Subprocesses share host permissions. Live monitors end on restart and workers may outlive the server. Output files remain on disk.
- **DECISION:** Use the same UUID for the URL, directory and runtime timeline. SSE replays complete records after Last-Event-ID and follows the file every 200 ms. Close the browser EventSource on worker.exit, including when setup fails before run.started. Worker diagnostics live at runs/<id>.log.

With Docker, the verifier image and Ollama ready, run from the Patch checkout using a trusted target and a regression command supported by the image.

```sh
PATCH_REPO=/absolute/path/to/repo PATCH_REGRESSION='python -m unittest discover' \
  uv run --with langgraph --with uvicorn uvicorn patch_harness.api:create_app --factory --host 127.0.0.1
```

From another terminal, submit a task and follow it.

```sh
url=http://127.0.0.1:8000/runs
id=$(curl -fsS "$url" --json '{"task":"Fix the failing pagination test"}' | python -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
curl -N "$url/$id/events"
curl "$url/$id"
```

### Persistent run history

- **DECISION:** Store new API submissions in `PATCH_RUNS/runs.sqlite3` (default `runs/runs.sqlite3`). Keep this directory private because it contains task text and logs. The CLI still owns `run.json` and the event log. Older directories are not imported.
- **DECISION:** Commit each transition separately. Insert `starting` before launch, record `running` and the PID after spawn, then have a background monitor save `succeeded` or `failed` after exit. SQLite writes run in threads so waiting for a database lock does not block the event loop.
- **DECISION:** Use one API instance per registry. Reconcile unfinished runs at startup before accepting requests. Completed timelines support replay.
- Retrieve newest submissions first with `GET /runs?limit=50&offset=0` (maximum 100 per page). Use `GET /runs/{run_id}` for the latest runtime snapshot alongside the registry record.

### Local worker recovery

- **DECISION:** On Linux, acquire an exclusive flock on a dedicated per-run file before spawn. Pass its descriptor to the worker in a separate session. The API closes its copy after spawn. Keep lock files in place because replacing a locked inode would invalidate the check.
- **DECISION:** A busy lock reserves a worker slot and enables SSE after restart. Check it every 200 ms until released. A restarted API cannot wait on a former child or infer identity from a PID, so recovery only signals a verified worker with a pending cancellation and never relaunches it.
- **DECISION:** When the lock is free, use a completed run.json to classify the coding outcome. Leave exit_code and finished_at null because the original process exit was unobserved. Missing or incomplete results stay unknown. Workers launched before lock support cannot be tracked live. Use local storage with flock support.

### Run cancellation

- **DECISION:** POST /runs/{run_id}/cancel returns 202 for an accepted or repeated cancellation, 404 for a missing run and 409 for other inactive or mismatched runs. Read the final status via GET after worker.exit. SQLite records cancelling and then cancelled. The coding snapshot retains the last checkpoint.
- **DECISION:** Require Linux 6.9+ process-group pidfd signalling and readable /proc. Check the session leader, run environment and lock before signalling. Unsupported signalling returns 503. Never fall back to a numeric PID. SIGTERM gives the group two seconds to exit before SIGKILL. Detached descendants and Docker daemon workloads need separate cleanup.
- **DECISION:** On restart retry a pending cancellation when its worker can still be verified. A released lock permits finalizing the cancellation but does not establish the original exit code.

### Execution timeouts

- **DECISION:** Accept an optional integer `timeout_seconds` from 1 through 86400 on POST /runs. Omission or null leaves the run unlimited. A nullable SQLite column preserves existing history. The budget starts at worker launch and covers the whole run, including checks and repairs.
- **DECISION:** Subtract elapsed UTC time from the original budget on startup. A live API uses an asyncio timer. A stopped API cannot enforce deadlines, so overdue active workers receive a stop request on recovery. Enforcement requires the same Linux signal support and identity checks as cancellation.
- **DECISION:** Serialize stop requests with the cancellation lock. The first accepted reason wins. Expiry moves through timing_out to timed_out after exit. Allow the same two-second grace period as manual cancellation. GET /runs/{run_id} distinguishes these outcomes even when the OS exit code is identical.

### Persistent FIFO queue

- **DECISION:** POST /runs saves each task as queued. When four workers are active, HTTP 202 still returns a run ID. GET /runs/{run_id} shows queued with null pid and started_at. The timeout begins at worker start. POST /runs/{run_id}/cancel can cancel a waiting task without launching it. SSE stays connected while the task waits.
- **DECISION:** One API process owns scheduling. At startup, recover active workers first. On submission and slot release, fill available capacity in insertion order. SQLite UPDATE RETURNING (SQLite 3.35+) claims the oldest queued row as starting in one statement. A failed launch frees capacity for the next row. A crash after claiming but before launching can leave an unknown run. Do not automatically replay ambiguous work.
- **DECISION:** Store a fingerprint of the resolved repository path and regression command. Fail queued tasks if these settings change before dispatch. Workers check out HEAD at launch. The queue has no configured length limit and is intended for trusted local clients.

- **DECISION:** Save a bounded tool error message in the local tool trace when a tool returns a text error. This preserves Git rejection details without adding full tool responses to the live event stream.

- **DECISION:** Enable local rejected-patch input capture with `PATCH_DEBUG_PATCH_INPUT=1`. The tool trace stores the patch alongside its error. Oversized input is capped at the edit limit and marked as truncated. Patch text can contain source code.

### Coding tool reliability

- **DECISION:** Prefer replace_text for precise edits to existing tracked UTF-8 files. Read the staged blob and require one exact match before generating a unified diff. Apply that diff through the same git apply --index path used by apply_patch, then verify the exported candidate in Docker.
- **DECISION:** Route both edit tools through a single-call edit step and refresh the staged snapshot after a successful edit. Explain how to recover when a model sends a filename to directory listing or a command-line flag to apply_patch.
- **DECISION:** Retry one empty model reply in workspace mode within the existing model turn limit. A second empty reply can end the run and any staged candidate still goes through verification.

- **DECISION:** In workspace mode allow two identical tool batches per staged snapshot. The third receives feedback without executing, and the fourth stops with repeated_tool_calls. A changed staged snapshot resets the counts. A staged diff still goes through candidate verification after a stop.

- **DECISION:** Retry search without git grep -m when legacy Git reports that the option is unsupported. Keep the response match limit. A run that stages no candidate has no model change summary.

### Repository profiles and patch delivery

- **DECISION:** Configure trusted repository profiles with `PATCH_PROFILES`, a path to a JSON manifest. A request selects a profile by name. The operator controls local paths, checks, verifier images, and models. Paths in the manifest are relative to the manifest file unless absolute. Existing PATCH_REPO and PATCH_REGRESSION deployments continue to provide the default profile.
- **DECISION:** Store the profile name with the queued task. Validate its configuration fingerprint at dispatch, including the acceptance script contents if supplied. Those contents must remain available to the worker. The local CLI still checks out HEAD at worker launch. Use a dedicated checkout if the base must stay fixed while queued.
- **DECISION:** Serve the accepted diff via GET /runs/{run_id}/patch. Return 404 for runs without an available verified diff. GET /profiles lists available names. The API still assumes a trusted local client and one Linux worker host.

Example `profiles.json` with a pagination acceptance script outside the target repo.

```json
{
  "pagination": {
    "repo": "./patch-test",
    "acceptance": "./check_pagination.py",
    "image": "patch-verifier:local",
    "model": "qwen3:1.7b"
  }
}
```

Run from the Patch checkout with Ollama and the verifier image available.

```sh
PATCH_PROFILES=./profiles.json uv run --with langgraph --with uvicorn \
  uvicorn patch_harness.api:create_app --factory --host 127.0.0.1
```

From a second terminal:

```sh
api=http://127.0.0.1:8000
curl -fsS "$api/profiles"
id=$(curl -fsS "$api/runs" \
  --json '{"profile":"pagination","task":"Enforce page_size from 1 through 100 inclusive. Keep the default of 20."}' \
  | python -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')
curl -fsSN "$api/runs/$id/events"
curl -fsS "$api/runs/$id"
curl -fsS "$api/runs/$id/patch" -o "$id.diff"
```
