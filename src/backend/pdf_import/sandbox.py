"""Where the repair agent's commands run: a machine of its own, with no internet and no keys.

PDF_IMPORT_SANDBOX says which one: `local`, a container beside the job, or `google`, one that Google runs. The agent
sees no difference. The job reaches it through `call` and nothing else. What comes back was made by code that the model wrote: it is only
ever read as text, a PNG or a score.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from contextlib import suppress

import httpx

from . import google_api
from .budget import max_seconds

logger = logging.getLogger(__name__)

IMAGE = "sightsinger-pdf-sandbox:local"
START_SECONDS = 60
MAX_REPLY = 40 * 1024 * 1024
PIECE = 500_000  # bytes of a file per request. Google takes up to about 2 MB, and packing almost doubles it.
API_VERSION = "v1beta1"  # the one our trial ran on, with a container of our own
RETRY_WAITS = (1, 2, 4, 8)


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
        for start in range(0, len(data) or 1, PIECE):
            piece = data[start : start + PIECE]
            body = {"path": path, "offset": start, "b64": base64.b64encode(piece).decode("ascii")}
            reply = self.call("/put", body, 60)
            if not reply.get("ok") or reply.get("size") != start + len(piece):
                raise SandboxError(f"could not copy {path} in: {reply.get('error') or 'a piece is missing'}")

    def get(self, path: str, max_bytes: int) -> bytes:
        """Raises ValueError with the reason when the file can't be handed over: the agent sees it."""
        data = bytearray()
        while True:
            reply = self.call("/get", {"path": path, "offset": len(data), "length": PIECE}, 60)
            if "b64" not in reply:
                raise ValueError(str(reply.get("error", "no such file"))[:500])
            piece, size = base64.b64decode(reply["b64"]), int(reply["size"])
            if max(size, len(data) + len(piece)) > max_bytes:
                raise ValueError(f"the file is {size} bytes; at most {max_bytes} can be read")
            data += piece
            if len(data) >= size:
                return bytes(data)
            if not piece:
                raise ValueError("the file changed while it was read")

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


class HttpSandbox(Sandbox):
    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.closed = False
        self._wait()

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


class GoogleSandbox(Sandbox):
    """One sandbox on Google's Agent Platform, from our own image. Google hands each request to the runner in it."""

    def __init__(self, instance: str, template: str, ttl: int):
        self.closed = False
        _, self.project, _, region, *_ = instance.split("/")
        self.api = f"https://{region}-aiplatform.googleapis.com/{API_VERSION}"
        self.name = self._create(instance, template, ttl)
        logger.info("pdf_import_google_sandbox %s", self.name)
        try:
            self._wait()
        except BaseException:
            self.close()
            raise

    def _google(self, method: str, path: str, body: dict | None = None, *, timeout: float = 30, again=True) -> dict:
        """One call, tried again while Google is busy. `again`: also when it may have reached the sandbox."""
        for wait in (*RETRY_WAITS, None):
            try:
                return google_api.call(
                    method, f"{self.api}/{path}", body, timeout=timeout, max_reply=MAX_REPLY, project=self.project
                )
            except google_api.GoogleApiError as exc:
                busy = exc.status == 429 or (again and (exc.status is None or exc.status >= 500))
                if wait is None or not busy or (self.closed and method != "DELETE"):
                    raise
            time.sleep(wait)
        raise AssertionError("not reached")

    def _create(self, instance: str, template: str, ttl: int) -> str:
        body = {
            "displayName": f"pdf-import-{os.getenv('PDF_IMPORT_ID', 'test')}",
            "sandboxEnvironmentTemplate": template,
            "ttl": f"{ttl}s",  # it ends by itself, whatever becomes of the job
        }
        deadline = time.monotonic() + START_SECONDS
        try:
            # Not again after an unclear answer: that could leave a second one running.
            work = self._google("POST", f"{instance}/sandboxEnvironments", body, again=False)
            while not work.get("done"):
                if time.monotonic() > deadline:
                    raise SandboxError(f"Google did not start a sandbox in {START_SECONDS} s")
                time.sleep(0.5)
                work = self._google("GET", work["name"])
            if "error" in work:
                raise SandboxError(f"Google could not start a sandbox: {work['error'].get('message', '')[:300]}")
            return work["response"]["name"]
        except google_api.GoogleApiError as exc:
            raise SandboxError(f"Google could not start a sandbox: {exc}") from exc
        except (KeyError, TypeError, AttributeError) as exc:
            raise SandboxError("Google's answer names no sandbox") from exc

    def call(self, route: str, body: dict, timeout: float) -> dict:
        if self.closed:
            raise SandboxError("the sandbox is closed")
        parts = (
            ("application/x.sandbox-request-uri", route),
            ("application/x.sandbox-request-port", "8080"),
            ("application/json", json.dumps(body)),
        )
        inputs = [{"mimeType": kind, "data": base64.b64encode(text.encode()).decode("ascii")} for kind, text in parts]
        try:
            # A command is never sent twice: it may have run.
            reply = self._google(
                "POST", f"{self.name}:execute", {"inputs": inputs}, timeout=timeout, again=route != "/exec"
            )
            data = next(part["data"] for part in reply.get("outputs") or [] if part.get("data"))
            answer = json.loads(base64.b64decode(data))
        except google_api.GoogleApiError as exc:
            raise SandboxError(f"sandbox {route}: {exc}") from exc
        except (StopIteration, ValueError, TypeError, AttributeError) as exc:
            raise SandboxError("the sandbox gave no readable answer") from exc
        if not isinstance(answer, dict):
            raise SandboxError("the sandbox gave no readable answer")
        return answer

    def run(self, command: str, timeout: int) -> dict:
        try:
            return super().run(command, timeout)
        except SandboxError:
            self.call("/", {}, 10)  # fails too when the sandbox has gone
            return {"error": "the connection was lost while the command ran; it may have run"}

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._google("DELETE", self.name)
        except google_api.GoogleApiError as exc:
            if exc.status != 404:  # it has ended already
                logger.warning("pdf_import_sandbox_not_deleted %s %s", self.name, exc)


def on_google() -> bool:
    where = os.getenv("PDF_IMPORT_SANDBOX", "").strip() or "local"
    if where not in ("local", "google"):
        raise SandboxError("PDF_IMPORT_SANDBOX must be local or google")
    return where == "google"


def image() -> str:
    """What the sandbox is made from, for the records."""
    return _google_names()[1] if on_google() else os.getenv("PDF_IMPORT_SANDBOX_IMAGE", IMAGE)


def _url() -> str:
    return os.getenv("PDF_IMPORT_SANDBOX_URL", "").strip()


def _google_names() -> tuple[str, str]:
    return tuple(os.getenv(f"PDF_IMPORT_SANDBOX_{name}", "").strip() for name in ("INSTANCE", "TEMPLATE"))


def check_ready() -> None:
    if on_google():
        instance, template = _google_names()
        if "/locations/" not in instance or not template:
            raise SandboxError(
                "PDF_IMPORT_SANDBOX=google needs PDF_IMPORT_SANDBOX_INSTANCE and PDF_IMPORT_SANDBOX_TEMPLATE, "
                "each with its full name (projects/PROJECT/locations/REGION/reasoningEngines/…)"
            )
    elif not _url():
        raise SandboxError(
            "PDF_IMPORT_SANDBOX_URL is not set. In local dev, set PDF_IMPORT_JOB_TRANSPORT=docker: the repair "
            "then runs in its own container, next to its sandbox"
        )


def open_sandbox() -> Sandbox:
    check_ready()
    if on_google():
        return GoogleSandbox(*_google_names(), ttl=max_seconds() + 600)
    return HttpSandbox(_url())
