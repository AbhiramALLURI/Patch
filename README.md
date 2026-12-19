# Patch

Patch turns a task and a committed Git repository into a reviewable diff. In workspace mode,
the agent uses Ollama to inspect and edit multiple files. LangGraph routes baseline checks,
editing, final verification, and bounded repair. The Docker verifier checks each candidate
against the recorded Git commit.

## Run the workspace coding loop

Install Python 3.12+, Git, Docker, uv, and a tool-capable Ollama model. Start Docker and Ollama,
then build the verifier image with `docker build -t patch-verifier:local .`. Use an image with
the tools and dependencies required by the target project. For example:

```sh
uv run --with langgraph patch-harness runs/pagination \
  --repo /path/to/repository \
  --task "Enforce page_size 1 through 100 inclusive on GET /items" \
  --acceptance /tmp/check_pagination.py \
  --regression "bash scripts/verify.sh" \
  --ollama-model qwen3:8b
```

Supply `--acceptance`, `--regression`, or both. Omit the example regression command unless that
script exists in the target repository. The acceptance example below checks the pagination
behavior. A regression-only run skips the baseline because its suite may already pass before
the requested behavior exists.

1. **Baseline.** Patch pins the base commit and creates a private Git checkout. If you supply
   acceptance, Patch runs the configured checks at the base first. A passing baseline returns
   `already_satisfied`. A baseline assertion failure becomes context for the agent.
2. **Edit and inspect.** The model reads tracked files, stages unified diffs with
   `apply_patch`, and can use `run_check` for targeted commands in Docker. The model gets
   the command output and exit status as feedback. A targeted check does not accept a candidate.
3. **Verify.** Patch exports the staged diff against the base and records its digest. It
   applies that diff to a fresh snapshot and runs each configured check. A failed assertion or
   unappliable candidate permits one repair. A verifier interruption can retry the candidate
   once across the run. A baseline timeout also gets one retry. Infrastructure and setup errors
   remain distinct from assertion failures.
4. **Return the result.** `run.json` is the source of truth. `stop_reason: passed` and
   `accepted_diff` identify a verified patch. Use `git apply --check /path/to/candidate.diff`
   against the recorded base before applying it to your repository. The source checkout stays
   untouched. The model summary is supplementary.

### Checks and environments

Pass commands as arguments. Patch parses the CLI regression command into an argument list and
executes it directly. Use `bash scripts/verify.sh` when the project needs Bash. The agent tool
receives the equivalent argument array, `["bash", "scripts/verify.sh"]`. The image provides Bash,
language runtimes, dependencies, and environment defaults. A check can use writable space
under `/tmp`. The sandbox mounts a read-only source snapshot, has no network, and limits
processes, CPU, memory, elapsed time, and retained output. Targeted checks receive no copy of
the acceptance script. Install dependencies in the verifier image before the run.

Acceptance scripts should exit 0 on success and use assertions for unmet requirements.
Regression commands should exit 0 for success and 1 for a failing check. Patch treats other
exit codes as evaluator errors. Use committed, trusted checks or a trusted external acceptance
script. A project that requires network services or writes inside the source tree needs a
verifier environment or test setup adapted to those constraints.

### Resume an interrupted workspace run

```sh
uv run --with langgraph patch-harness runs/pagination --resume
```

New workspace runs snapshot the inputs. Resume takes the run directory, uses the original
commit and verification settings, and picks up from the last published phase. During an
interrupted edit, the next process starts the model conversation again from the last published
candidate, or the base if there is no candidate. During interrupted verification it checks
the published candidate again. A retry repeats a check that had no saved result, so configure
checks to be safe to rerun. Ollama must be reachable when recovery needs further model turns.
Keep the pinned Docker image available on the same Docker host or make it available on the host
that resumes the run. Older runs with a saved pending candidate can still be resumed with their
original verification flags.

| Run artifact | Purpose |
|---|---|
| `workspace/` | Private Git checkout with the original commit and staged edits. |
| `verification.json` | Saved image ID, regression arguments, timeout, acceptance digest, and Ollama settings. |
| `acceptance.py` | Exact acceptance script bytes, when supplied. |
| `run.json` | Current phase, base commit, candidate history, verification results, and accepted diff. |
| `candidate-N.diff` | Reviewable patch for a candidate. |
| `tools-*.json` and check logs | Completed tool call statuses and bounded verification output. |

The workspace path uses a Unix file lock and currently targets Linux and macOS. A local worker
can call `run_repository` and `resume_repository` directly. Worker onboarding and remote storage
are a separate rollout.

## Legacy single-file mode

Install Python 3.12 or later, Git, Docker, uv, and Ollama. Start Docker and Ollama,
then prepare the Python verifier image and a model:

```sh
uv sync
docker build -t patch-verifier:local .
ollama pull qwen3:8b
```

The bundled image includes FastAPI and HTTPX. Use `--image` for a local image
with your repository's dependencies preinstalled. On macOS with Colima, the
active Docker context must be able to bind-mount your home directory.

For a repository with `app.py` exposing `GET /items`, save the following
acceptance check as `/tmp/check_pagination.py`. Adapt the import and route to
your repository.

```python
from fastapi.testclient import TestClient
from app import app

with TestClient(app) as client:
    for size, expected in [(0, 422), (1, 200), (100, 200), (101, 422)]:
        result = client.get("/items", params={"page_size": size})
        assert result.status_code == expected, (size, expected, result.status_code)
```

```sh
uv run patch-harness runs/pagination \
  --repo /path/to/repository --file app.py \
  --task "Enforce page_size 1 through 100 inclusive on GET /items" \
  --acceptance /tmp/check_pagination.py --ollama-model qwen3:8b
```

Provide an acceptance check, a regression command, or both. For example,
`--regression "python -m unittest discover -s tests"` runs the repository
suite in the verifier image. Commands run without a shell. Checks use exit
status 0 for success and 1 for failing assertions. Other exit statuses indicate
verification errors. For Python acceptance scripts, Patch distinguishes
assertions from ordinary exceptions such as missing dependencies.

- A passing acceptance check at HEAD produces `already_satisfied` without
  calling Ollama. The acceptance script should cover the entire request.
- When the baseline fails an assertion, Patch sends the failure to the model.
  A failed candidate can trigger one repair. Every candidate is applied to the
  same recorded commit and checked in a fresh Docker run.
- Regression-only runs skip the baseline. A passing suite verifies only the
  behavior it exercises. An empty candidate produces `no_change`.
- The report records the base commit, baseline result, candidate attempts, and
  accepted diff filename. Check logs and candidate diffs are saved alongside
  `run.json`. Only `passed` and `already_satisfied` exit with status 0.

Review the accepted diff, confirm the target checkout matches the report's
base commit, then use `git apply --check /absolute/path/to/candidate-N.diff`
followed by `git apply /absolute/path/to/candidate-N.diff` to apply it.
Patch uses only committed source and leaves the target checkout untouched.
Acceptance tests are supplied by the caller and mounted separately from the
candidate snapshot. The test and application still run in the same Docker
sandbox.

## Run the built-in demo

```sh
uv sync
uv run patch-harness runs/repair
uv run patch-harness runs/interruption --interrupt-once
uv run patch-harness runs/exhausted --never-fix
uv run python -m unittest discover -s tests -v
```

Use a new output directory per invocation. The exhausted case exits with code 1.
The other two cases exit with code 0 when verification passes.

## How it works

1. The CLI creates a fixture repository and records its base commit. The scripted
   proposer writes a lower-bound constraint and generates a diff against that commit.
2. The evaluator clones the fixture into a disposable checkout, pins it to the
   recorded commit, and applies the diff. It runs HTTP checks with FastAPI's
   TestClient. The evaluator code is supplied by the harness.
3. The first candidate accepts 101. The harness gives the proposer the failed
   check, and the second candidate adds the upper bound. A fresh checkout runs
   the entire suite again, including both boundaries and the default value.
4. One runner interruption can retry the same candidate. One check or apply
   failure can request a revised candidate. These budgets are independent and
   shared across the run. An evaluator error ends the run.
5. The output directory contains each original diff and an atomically updated
   run.json with the base commit, candidate digests, verification attempts, and
   stop reason.

## Verify in Docker

```sh
docker build -t patch-verifier:local .
uv run patch-harness runs/docker-repair --docker
```

Docker runs the checks with a read-only root filesystem and one read-only
mount containing only the candidate's `app.py`. It runs as an unprivileged user
with networking disabled and CPU, memory, process, and time limits. Patch
creates fresh inputs per verification and removes a timed-out container. The
host runs Git and saves the artifacts. The local subprocess remains available
for the built-in scripted proposer.

## Use a Bedrock model

```sh
uv sync --extra bedrock
uv run patch-harness runs/model-repair --model-id "$PATCH_MODEL_ID" --region ap-south-1
```

Set `PATCH_MODEL_ID` to a Converse-compatible model or inference profile you
can invoke. Use your configured AWS credentials on the host. The model flag
requires the Docker verifier and sends only the fixture source, task, and
available failure details to Bedrock. Patch parses the returned Python,
writes it to the fixture, and asks Git to produce the diff.

The Bedrock integration remains a single-file demo. The checks and candidate share a Python
process inside Docker, so the reported result is intended for quality
evaluation of a proposal, rather than a tamper-proof verdict.
