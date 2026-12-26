"""Where the repair agent's commands run: a container with no network, keys or host folders."""

from __future__ import annotations

import atexit
import base64
import json
import os
import re
import subprocess
import time
from contextlib import suppress

IMAGE = "sightsinger-pdf-sandbox:local"
RUNNER = "/opt/runner/runner.py"
START_SECONDS = 30


class SandboxError(RuntimeError):
    """The sandbox can't be started, or has gone."""


class Sandbox:
    """The runner's three routes. A subclass says how a request reaches them."""

    def call(self, route: str, body: dict, timeout: float) -> dict:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def run(self, command: str, timeout: int) -> dict:
        return self.call("/exec", {"command": command, "timeout": timeout}, timeout + 30)

    def put(self, path: str, data: bytes) -> None:
        reply = self.call("/put", {"path": path, "b64": base64.b64encode(data).decode("ascii")}, 60)
        if not reply.get("ok"):
            raise SandboxError(f"could not copy {path} in: {reply.get('error')}")

    def get(self, path: str, max_bytes: int) -> bytes:
        """Raises ValueError with the reason when the file can't be handed over: the agent sees it."""
        reply = self.call("/get", {"path": path}, 60)
        if "b64" not in reply:
            raise ValueError(str(reply.get("error", "no such file"))[:500])
        data = base64.b64decode(reply["b64"])
        if len(data) > max_bytes:
            raise ValueError(f"the file is {len(data)} bytes; at most {max_bytes} can be read")
        return data


def _docker(*args: str, data: bytes | None = None, timeout: float = 30) -> bytes:
    try:
        done = subprocess.run(["docker", *args], input=data, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(f"docker {args[0]}: {type(exc).__name__}") from exc
    if done.returncode:
        raise SandboxError(f"docker {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()[-500:]}")
    return done.stdout


def _image() -> str:
    return os.getenv("PDF_IMPORT_SANDBOX_IMAGE", IMAGE)


class DockerSandbox(Sandbox):
    """Local dev only: a container isolates model-written code less than Google's sandbox does."""

    def __init__(self, name: str, ttl_seconds: int):
        self.name = name
        self.closed = False
        # Left over from a backend that died in the middle of the same repair.
        self._remove()
        _docker(
            *("run", "--detach", "--rm", "--init", "--name", name),
            *("--network", "none", "--user", "1000:1000", "--cap-drop", "ALL"),
            *("--security-opt", "no-new-privileges", "--pids-limit", "256"),
            *("--memory", "4g", "--memory-swap", "4g", "--cpus", "2"),
            _image(),
            # The container ends by itself, whatever becomes of the backend.
            *("timeout", "--kill-after=10", str(ttl_seconds), "python", RUNNER),
        )
        atexit.register(self.close)
        try:
            self._wait()
        except BaseException:
            self.close()
            raise

    def _remove(self) -> None:
        # It fails when there is none, or Docker is down: starting one says which.
        with suppress(SandboxError):
            _docker("rm", "--force", self.name)

    def _wait(self) -> None:
        deadline = time.monotonic() + START_SECONDS
        while True:
            try:
                if self.call("/", {}, 10).get("ok"):
                    return
            except SandboxError:
                if time.monotonic() > deadline:
                    raise
            time.sleep(0.3)

    def call(self, route: str, body: dict, timeout: float) -> dict:
        if self.closed:
            raise SandboxError("the sandbox is closed")
        out = _docker(
            *("exec", "--interactive", self.name, "python", RUNNER, "call", route),
            data=json.dumps(body).encode(),
            timeout=timeout,
        )
        try:
            reply = json.loads(out)
        except ValueError as exc:
            raise SandboxError("the sandbox gave no readable answer") from exc
        if not isinstance(reply, dict):
            raise SandboxError("the sandbox gave no readable answer")
        return reply

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            atexit.unregister(self.close)
            self._remove()


def check_ready() -> None:
    """Raise SandboxError when a sandbox can't be started here, saying what to do."""
    kind = os.getenv("PDF_IMPORT_SANDBOX", "")
    if kind != "docker":
        raise SandboxError("PDF_IMPORT_SANDBOX must be docker: no other sandbox is built yet")
    if os.getenv("APP_ENV") != "dev":
        raise SandboxError("the docker sandbox is for local dev only (APP_ENV=dev)")
    try:
        _docker("image", "inspect", "--format", "{{.Id}}", _image(), timeout=10)
    except SandboxError as exc:
        raise SandboxError(
            f"{exc}. Start Docker, and build the image with scripts/build_pdf_import_sandbox_local.sh"
        ) from exc


def open_sandbox(identifier: str, ttl_seconds: int) -> Sandbox:
    check_ready()
    return DockerSandbox("sightsinger-pdf-" + re.sub(r"[^a-zA-Z0-9_.-]", "", identifier), ttl_seconds)
