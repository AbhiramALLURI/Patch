"""Run the fixture evaluator in a disposable Docker container."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

DEFAULT_IMAGE = "patch-verifier:local"


def run_checks(work: Path, checks: str, image: str) -> subprocess.CompletedProcess:
    name = f"patch-verify-{uuid4().hex}"
    with TemporaryDirectory(prefix="patch-input-") as directory:
        inputs = Path(directory)
        inputs.chmod(0o755)
        # Copy only the candidate file. No git metadata or wider host mounts.
        app = inputs / "app.py"
        app.write_bytes((work / "app.py").read_bytes())
        app.chmod(0o644)
        command = [
            "docker", "run", "--rm", "--name", name, "--pull=never",
            "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user=65534:65534",
            "--pids-limit=64", "--memory=256m", "--cpus=1", "--log-driver=none",
            "--mount", f"type=bind,source={inputs},target=/workspace,readonly",
            "--workdir", "/workspace", "--entrypoint", "python", image,
            "-B", "-c", checks,
        ]
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            # Killing the Docker CLI alone can leave the container running.
            subprocess.run(
                ["docker", "rm", "-f", name], capture_output=True, timeout=10
            )
            raise


def require_image(image: str) -> None:
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", "--", image],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Docker is unavailable: {exc}") from exc
    if result.returncode:
        raise ValueError(f"Cannot load verifier image {image}: {result.stderr.strip()}")


def run_repository_check(
    work: Path, check_dir: Path, argv: list[str], image: str, timeout: int,
) -> subprocess.CompletedProcess:
    """Run a check against a clean snapshot of the committed repository."""
    name = f"patch-verify-{uuid4().hex}"
    command = [
        "docker", "run", "--rm", "--name", name, "--pull=never",
        "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--user=65534:65534",
        "--pids-limit=64", "--memory=512m", "--cpus=1", "--log-driver=none",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m",
        "--env", "PYTHONPATH=/workspace", "--env", "PYTHONDONTWRITEBYTECODE=1",
        "--mount", f"type=bind,source={work},target=/workspace,readonly",
        "--mount", f"type=bind,source={check_dir},target=/checks,readonly",
        "--workdir", "/workspace", "--entrypoint", argv[0], "--", image, *argv[1:],
    ]
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise
