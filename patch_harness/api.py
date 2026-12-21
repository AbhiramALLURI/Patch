"""Local, single-worker HTTP interface to the Patch workspace CLI."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import fcntl
from hashlib import sha256
import logging
import json
import os
import re
from pathlib import Path
import signal
import sys
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .registry import Registry


# Linux 6.9+ pidfd.h. Target the original process group even if the PID is reused.
PIDFD_SIGNAL_PROCESS_GROUP = 1 << 2
CANCEL_GRACE = 2.0


def signal_group(fd: int, sig: int) -> None:
    signal.pidfd_send_signal(fd, sig, None, PIDFD_SIGNAL_PROCESS_GROUP)


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    timeout_seconds: int | None = Field(None, strict=True, ge=1, le=86400)
    profile: str = Field("default", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    task: str = Field(min_length=1, max_length=8192, pattern=r"^[^\x00]+$")


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    repo: Path
    regression: str | None = Field(None, min_length=1, pattern=r"^[^\x00]+$")
    acceptance: Path | None = None
    image: str | None = Field(None, min_length=1, pattern=r"^[^\x00]+$")
    model: str | None = Field(None, min_length=1, pattern=r"^[^\x00]+$")

    def digest(self) -> str:
        if self.regression and not any((self.acceptance, self.image, self.model)):
            return sha256(json.dumps([str(self.repo), self.regression]).encode()).hexdigest()
        payload = self.model_dump(mode="json")
        if self.acceptance:
            payload["acceptance_digest"] = sha256(self.acceptance.read_bytes()).hexdigest()
        return sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def arguments(self) -> list[str]:
        return [f"{flag}={value}" for flag, value in (
            ("--regression", self.regression), ("--acceptance", self.acceptance),
            ("--image", self.image), ("--ollama-model", self.model),
        ) if value is not None]


def load_profiles() -> dict[str, Profile]:
    manifest = os.getenv("PATCH_PROFILES")
    if manifest:
        path = Path(manifest).resolve(strict=True)
        raw = json.loads(path.read_bytes())
        base = path.parent
    else:
        raw = {"default": {"repo": os.environ["PATCH_REPO"], "regression": os.environ["PATCH_REGRESSION"]}}
        base = Path.cwd()
    if not isinstance(raw, dict) or not raw:
        raise ValueError("Configure at least one repository profile")
    profiles = {}
    for name, data in raw.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError(f"Invalid profile name: {name!r}")
        profile = Profile.model_validate(data)
        profile.repo = (base / profile.repo).resolve(strict=True)
        if not profile.repo.is_dir() or not (profile.regression or profile.acceptance):
            raise ValueError(f"Profile {name} needs a repository directory and a check")
        if profile.acceptance:
            profile.acceptance = (base / profile.acceptance).resolve(strict=True)
            if not profile.acceptance.is_file():
                raise ValueError(f"Profile {name} acceptance path must be a file")
        profiles[name] = profile
    return profiles


def create_app() -> FastAPI:
    profiles = load_profiles()
    root = Path(os.getenv("PATCH_RUNS", "runs")).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    launch_lock = asyncio.Lock()
    wake = asyncio.Event()
    stopping = False
    registry = Registry(root / "runs.sqlite3")
    monitors: dict[str, asyncio.Task[int | None]] = {}

    cancellations: dict[str, asyncio.Task] = {}

    timers: set[asyncio.Task] = set()

    async def enforce_timeout(run_id: str, watcher: asyncio.Task) -> None:
        record = await asyncio.to_thread(registry.get, run_id)
        if record["timeout_seconds"] is None or not record["started_at"]:
            return
        started = datetime.fromisoformat(record["started_at"])
        remaining = record["timeout_seconds"] - (datetime.now(UTC) - started).total_seconds()
        # asyncio.wait leaves the monitor alive to collect the real exit status.
        done, _ = await asyncio.wait([watcher], timeout=max(0, remaining))
        if not done:
            try:
                await request_stop(run_id, "timing_out")
            except HTTPException as exc:
                if not watcher.done() and run_id not in cancellations:
                    logging.warning("Timeout for %s could not stop worker: %s", run_id, exc.detail)

    def supervise(run_id: str, watcher: asyncio.Task) -> None:
        monitors[run_id] = watcher
        timer = asyncio.create_task(enforce_timeout(run_id, watcher))
        timers.add(timer)
        timer.add_done_callback(timers.discard)

    def active(run_id: str) -> bool:
        try:
            with (root / f"{run_id}.lock").open("rb") as lease:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except FileNotFoundError:
            pass
        return False

    def terminate(record: dict) -> int:
        run_id, pid = record["run_id"], record["pid"]
        if not pid or pid <= 1:
            raise HTTPException(409, "Missing worker identity")
        try:
            fd = os.pidfd_open(pid)
            try:
                # The lock proves liveness. Verify the saved PID belongs to this run too.
                env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                if (os.getsid(pid) != pid or not active(run_id)
                        or f"PATCH_RUN_ID={run_id}".encode() not in env):
                    raise HTTPException(409, "Worker identity mismatch")
                signal_group(fd, signal.SIGTERM)
                return fd
            except BaseException:
                os.close(fd)
                raise
        except (ProcessLookupError, FileNotFoundError) as exc:
            raise HTTPException(409, "Worker already exited") from exc
        except OSError as exc:
            raise HTTPException(503, "Cannot safely signal this process group") from exc

    async def stop_group(run_id: str, fd: int) -> None:
        try:
            deadline = asyncio.get_running_loop().time() + CANCEL_GRACE
            while asyncio.get_running_loop().time() < deadline:
                signal_group(fd, 0)
                await asyncio.sleep(0.05)
            signal_group(fd, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            os.close(fd)

    async def wait_for_stop(run_id: str) -> None:
        # A fast worker can exit during the thread handoff after SIGTERM.
        async with cancel_lock:
            task = cancellations.get(run_id)
        if task:
            await asyncio.shield(task)
            cancellations.pop(run_id, None)

    cancel_lock = asyncio.Lock()

    def reconcile(run_id: str) -> None:
        pending = registry.get(run_id)["status"]
        if pending in ("cancelling", "timing_out"):
            registry.recover(run_id, "timed_out" if pending == "timing_out" else "cancelled")
            return
        status = "unknown"
        try:
            snapshot = json.loads((root / run_id / "run.json").read_bytes())
        except (OSError, ValueError):
            snapshot = {}
        if isinstance(snapshot, dict) and snapshot.get("phase") == "done":
            reason = snapshot.get("stop_reason")
            if isinstance(reason, str) and reason and reason != "running":
                status = "succeeded" if reason in ("passed", "already_satisfied") else "failed"
        registry.recover(run_id, status)

    async def follow(run_id: str) -> None:
        try:
            while await asyncio.to_thread(active, run_id):
                await asyncio.sleep(0.2)
            await wait_for_stop(run_id)
            await asyncio.to_thread(reconcile, run_id)
        finally:
            monitors.pop(run_id, None)
            wake.set()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal stopping
        stopping = False
        for run_id in await asyncio.to_thread(registry.unfinished):
            if await asyncio.to_thread(active, run_id):
                record = await asyncio.to_thread(registry.get, run_id)
                if record["status"] in ("cancelling", "timing_out"):
                    try:
                        fd = await asyncio.to_thread(terminate, record)
                    except HTTPException:
                        await asyncio.to_thread(registry.recover, run_id, "running")
                    else:
                        cancellations[run_id] = asyncio.create_task(stop_group(run_id, fd))
                else:
                    await asyncio.to_thread(registry.recover, run_id, "running")
                supervise(run_id, asyncio.create_task(follow(run_id)))
            else:
                await asyncio.to_thread(reconcile, run_id)
        await dispatch()
        scheduler = asyncio.create_task(schedule())
        try:
            yield
        finally:
            stopping = True
            wake.set()
            await scheduler
            async with cancel_lock:
                pending_timers = list(timers)
                for timer in pending_timers:
                    timer.cancel()
            await asyncio.gather(*pending_timers, return_exceptions=True)
            await asyncio.gather(*cancellations.values(), return_exceptions=True)
            pending = list(monitors.values())
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    app = FastAPI(title="Patch", lifespan=lifespan)

    async def monitor(run_id: str, worker: asyncio.subprocess.Process) -> int:
        code = await worker.wait()
        try:
            await wait_for_stop(run_id)
            await asyncio.to_thread(registry.finish, run_id, code)
        finally:
            monitors.pop(run_id, None)
            wake.set()
        return code

    def lookup(run_id: str) -> dict:
        record = registry.get(run_id)
        if record is None:
            raise HTTPException(404, "Unknown run")
        return record

    async def schedule():
        while not stopping:
            await wake.wait()
            wake.clear()
            async with launch_lock:
                await dispatch()

    async def dispatch(submitted: str | None = None):
        # Caller serializes admission with queued cancellation and other dispatches.
        while not stopping and len(monitors) < 4:
            job = await asyncio.to_thread(registry.claim)
            if job is None:
                break
            profile = profiles.get(job["profile"])
            try:
                config = profile.digest() if profile else None
            except OSError:
                config = None
            if profile is None or config is None or job["queue_config"] != config:
                await asyncio.to_thread(registry.finish, job["run_id"], None,
                                        "Repository profile configuration changed")
                continue
            launched = await launch(job["run_id"], job["task"], profile)
            if not launched and job["run_id"] == submitted:
                raise HTTPException(503, "Worker launch failed")

    @app.get("/profiles")
    def available_profiles():
        return sorted(profiles)

    @app.post("/runs", status_code=202)
    async def submit(request: Submission):
        profile = profiles.get(request.profile)
        if profile is None:
            raise HTTPException(422, "Unknown repository profile")
        try:
            config = await asyncio.to_thread(profile.digest)
        except OSError as exc:
            raise HTTPException(503, "Profile check is unavailable") from exc
        run_id = uuid4().hex
        async with launch_lock:
            await asyncio.to_thread(registry.enqueue, run_id, request.task,
                                    request.timeout_seconds, config, request.profile)
            await dispatch(run_id)
        return {"run_id": run_id}

    async def launch(run_id: str, task: str, profile: Profile) -> bool:
        try:
            # A separate descriptor keeps liveness independent of stdout redirection.
            with (root / f"{run_id}.lock").open("xb") as lease, (root / f"{run_id}.log").open("xb") as log:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                worker = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "patch_harness", str(root / run_id),
                    "--repo", str(profile.repo), f"--task={task}", *profile.arguments(),
                    pass_fds=(lease.fileno(),), start_new_session=True,
                    env={**os.environ, "PATCH_RUN_ID": run_id},
                    stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=asyncio.subprocess.STDOUT,
                )
        except OSError:
            await asyncio.to_thread(registry.finish, run_id, None)
            return False
        try:
            await asyncio.to_thread(registry.start, run_id, worker.pid)
        finally:
            # Even a failed PID write must leave the live process supervised.
            supervise(run_id, asyncio.create_task(monitor(run_id, worker)))
        return True

    @app.post("/runs/{run_id}/cancel", status_code=202)
    async def cancel(run_id: str):
        async with launch_lock:
            if await asyncio.to_thread(registry.cancel_queued, run_id):
                return {"run_id": run_id, "status": "cancelled"}
        return await request_stop(run_id, "cancelling")

    async def request_stop(run_id: str, reason: str):
        async with cancel_lock:
            record = await asyncio.to_thread(lookup, run_id)
            if record["status"] == "cancelled":
                return {"run_id": run_id, "status": "cancelled"}
            if record["status"] in ("cancelling", "timing_out"):
                return {"run_id": run_id, "status": record["status"]}
            if run_id not in cancellations:
                if record["status"] != "running" or run_id not in monitors:
                    raise HTTPException(409, "Run is not active")
                fd = await asyncio.to_thread(terminate, record)
                cancellations[run_id] = asyncio.create_task(stop_group(run_id, fd))
                await asyncio.to_thread(registry.stopping, run_id, reason)
            return {"run_id": run_id, "status": reason}

    @app.get("/runs")
    def history(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
        return registry.recent(limit, offset)

    @app.get("/runs/{run_id}")
    def status(run_id: str):
        record = lookup(run_id)
        try:
            snapshot = json.loads((root / run_id / "run.json").read_bytes())
        except FileNotFoundError:
            snapshot = {}
        return {**record,
                "phase": snapshot.get("phase"), "stop_reason": snapshot.get("stop_reason"),
                "accepted_diff": snapshot.get("accepted_diff")}

    @app.get("/runs/{run_id}/patch")
    def patch_artifact(run_id: str):
        record = status(run_id)
        name = record["accepted_diff"]
        if record["status"] != "succeeded" or not name or not re.fullmatch(r"candidate-[0-9]+\.diff", name):
            raise HTTPException(404, "No verified patch available")
        path = root / run_id / name
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, "Verified patch file is missing")
        return FileResponse(path, media_type="text/x-diff", filename=name)

    @app.get("/runs/{run_id}/events")
    async def events(run_id: str, last_event_id: int = Header(0, ge=0)):
        watcher = monitors.get(run_id)
        record = await asyncio.to_thread(lookup, run_id)
        watcher = watcher or monitors.get(run_id)
        if watcher is None and record["status"] == "unknown":
            raise HTTPException(409, "No attached worker for this run")
        path = root / run_id / "events.jsonl"

        async def stream():
            current = record
            attached = watcher
            while attached is None and current["status"] in (
                "queued", "starting", "running", "cancelling", "timing_out"
            ):
                yield f': {current["status"]}\n\n'
                await asyncio.sleep(0.2)
                current = await asyncio.to_thread(lookup, run_id)
                attached = monitors.get(run_id)
            offset = 0
            while True:
                # Sample exit before reading so the final iteration drains all writes.
                done = attached is None or attached.done()
                if path.exists():
                    with path.open("rb") as log:
                        log.seek(offset)
                        for line in log:
                            if not line.endswith(b"\n"):
                                break
                            offset += len(line)
                            event = json.loads(line)
                            if event["sequence"] > last_event_id:
                                yield f"id: {event['sequence']}\ndata: {line.decode()}\n"
                if done:
                    code = attached.result() if attached else current["exit_code"]
                    # Setup can fail before the runtime creates its first event.
                    yield f'event: worker.exit\ndata: {{"exit_code":{json.dumps(code)}}}\n\n'
                    return
                await asyncio.sleep(0.2)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
