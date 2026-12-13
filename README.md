# Patch

Patch generates reviewable Python changes with local Ollama and verifies them in
Docker. The repository CLI targets one existing, tracked Python file at Git HEAD.

## Run against a repository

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
