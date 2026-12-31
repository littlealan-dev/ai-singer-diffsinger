"""Where the repair agent's commands run: a machine of its own, with no internet and no keys.

The job reaches it over HTTP and nothing else. What comes back was made by code that the model wrote: it is only
ever read as text, a PNG or a score.
"""

from __future__ import annotations

import base64
import json
import os
import time
from contextlib import suppress

import httpx

IMAGE = "sightsinger-pdf-sandbox:local"
START_SECONDS = 60
MAX_REPLY = 40 * 1024 * 1024


class SandboxError(RuntimeError):
    """The sandbox can't be started, or has gone."""


class Sandbox:
    """The routes of docker/pdf-import-sandbox/runner.py. A subclass says how a request reaches them."""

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


class HttpSandbox(Sandbox):
    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.closed = False
        self._wait()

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
        try:
            # trust_env=False: no proxy, and no saved password for the host.
            with (
                httpx.Client(timeout=httpx.Timeout(timeout, connect=10), trust_env=False) as client,
                client.stream("POST", self.url + route, json=body) as reply,
            ):
                data = bytearray()
                for piece in reply.iter_bytes():
                    data += piece
                    if len(data) > MAX_REPLY:
                        raise SandboxError("the sandbox's answer is too long")
            answer = json.loads(data)
        except httpx.HTTPError as exc:
            raise SandboxError(f"sandbox {route}: {type(exc).__name__}: {exc}") from exc
        except ValueError as exc:
            raise SandboxError("the sandbox gave no readable answer") from exc
        if not isinstance(answer, dict):
            raise SandboxError("the sandbox gave no readable answer")
        return answer

    def close(self) -> None:
        """End it, with whatever still runs in it. What started it takes it away."""
        if not self.closed:
            with suppress(SandboxError):
                self.call("/stop", {}, 10)
            self.closed = True


def image() -> str:
    return os.getenv("PDF_IMPORT_SANDBOX_IMAGE", IMAGE)


def _url() -> str:
    return os.getenv("PDF_IMPORT_SANDBOX_URL", "").strip()


def check_ready() -> None:
    if not _url():
        raise SandboxError(
            "PDF_IMPORT_SANDBOX_URL is not set. In local dev, set PDF_IMPORT_JOB_TRANSPORT=docker: the repair "
            "then runs in its own container, next to its sandbox"
        )


def open_sandbox() -> Sandbox:
    check_ready()
    return HttpSandbox(_url())
