# Patch

Patch is a cloud-native harness for AI coding agents. This first slice runs a
scripted repair cycle against a built-in FastAPI fixture using Python 3.12 and Git.

## Run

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

The CLI accepts only the built-in fixture. It executes the trusted fixture on the
local host using a subprocess and a temporary checkout. The fixture and evaluator
are owned by this project. Container isolation and model integration are follow-up
work before supporting user-supplied repositories or generated code.
