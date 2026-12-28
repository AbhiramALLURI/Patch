"""A long-lived Docker container that commands can be run in, one after another."""

import docker
from docker.errors import NotFound

DEFAULT_IMAGE = "python:3.12-slim"


class Sandbox:
    def __init__(self, image: str = DEFAULT_IMAGE):
        self.image = image
        # Reads DOCKER_HOST. It ignores the Docker CLI's "context", so Colima needs the export.
        self._client = docker.from_env()
        self._container = None  # None means "no container is running"

    def create(self) -> None:
        if self._container is not None:
            # Overwriting the reference would leave the first container running forever.
            raise RuntimeError("Sandbox already created")
        self._container = self._client.containers.run(
            self.image,
            # A container stops when its main process exits, so give it one that never does.
            command=["sleep", "infinity"],
            detach=True,  # return a handle now instead of waiting for sleep to finish
        )

    def exec(self, cmd: list[str]) -> tuple[int, str]:
        """Return the exit code, and stdout and stderr combined."""
        if self._container is None:
            raise RuntimeError("Call create() before exec()")
        result = self._container.exec_run(cmd)
        # Output is raw bytes. "replace" keeps a stray non-UTF-8 byte from crashing the harness.
        return result.exit_code, result.output.decode("utf-8", errors="replace")

    def destroy(self) -> None:
        if self._container is None:
            return  # makes destroy() safe to call twice, or before create()
        try:
            self._container.remove(force=True)  # force kills the running sleep first
        except NotFound:
            pass  # someone already removed it, which is the state we wanted
        self._container = None
