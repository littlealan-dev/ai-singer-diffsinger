"""Command runner inside the PDF repair sandbox.

  POST /exec {"command", "cwd"?, "timeout"?} -> {"stdout","stderr","returncode","duration_ms"}
  POST /put  {"path", "b64"}                 -> {"ok", "size"}   (file in, under /workspace)
  POST /get  {"path"}                         -> {"b64", "size"}  (file out, under /workspace)
  GET  /                                      -> {"ok": true}     (readiness)

A cloud sandbox reaches these routes over HTTP. The local container has no network, so the
backend goes through `docker exec -i NAME python runner.py call ROUTE`, which reads the JSON
request on stdin, sends it to the server on the container's loopback and prints the answer.

Standard library only. Runs as the non-root user set in the Dockerfile.
"""

import base64
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WORKSPACE = os.environ.get("WORKSPACE", "/workspace")
MAX_OUTPUT = 1_000_000  # bytes per stream; the worker cuts further for the model
MAX_FILE = 25 * 1024 * 1024
MAX_REPLY = 40 * 1024 * 1024
DEFAULT_TIMEOUT = 120


def _inside_workspace(path: str) -> str:
    full = os.path.realpath(os.path.join(WORKSPACE, path))
    if not (full == WORKSPACE or full.startswith(WORKSPACE + os.sep)):
        raise ValueError(f"path outside {WORKSPACE}: {path}")
    return full


def _exec(req: dict) -> dict:
    command = req["command"]
    cwd = _inside_workspace(req.get("cwd") or ".")
    timeout = int(req.get("timeout") or DEFAULT_TIMEOUT)
    start = time.monotonic()
    # Its own process group, so that a timeout also ends what the command left in the background:
    # that would hold the output pipes open.
    proc = subprocess.Popen(
        ["/bin/bash", "-lc", command],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        err += f"\n[runner] killed after {timeout}s".encode()
        rc = 124
    return {
        "stdout": out[:MAX_OUTPUT].decode("utf-8", "replace"),
        "stderr": err[:MAX_OUTPUT].decode("utf-8", "replace"),
        "returncode": rc,
        "duration_ms": int((time.monotonic() - start) * 1000),
    }


def _put(req: dict) -> dict:
    data = base64.b64decode(req["b64"])
    if len(data) > MAX_FILE:
        raise ValueError("file too large")
    full = _inside_workspace(req["path"])
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as fh:
        fh.write(data)
    return {"ok": True, "size": len(data)}


def _get(req: dict) -> dict:
    full = _inside_workspace(req["path"])
    size = os.path.getsize(full)
    if size > MAX_FILE:
        raise ValueError("file too large")
    with open(full, "rb") as fh:
        return {"b64": base64.b64encode(fh.read()).decode("ascii"), "size": size}


ROUTES = {"/exec": _exec, "/put": _put, "/get": _get}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._send(200, {"ok": True})

    def do_POST(self):  # noqa: N802
        route = ROUTES.get(self.path.split("?")[0])
        if route is None:
            self._send(404, {"error": f"no route {self.path}"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
            self._send(200, route(req))
        except Exception as exc:  # report, never crash the server
            self._send(400, {"error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, fmt, *args):
        pass


def call(route: str) -> None:
    """Pass one request from stdin to the server in this container."""
    url = f"http://127.0.0.1:{os.environ.get('PORT', '8080')}{route}"
    body = sys.stdin.buffer.read() if route != "/" else None
    try:
        reply = urllib.request.urlopen(url, data=body)
    except urllib.error.HTTPError as exc:
        reply = exc
    sys.stdout.buffer.write(reply.read(MAX_REPLY))


if __name__ == "__main__":
    if sys.argv[1:2] == ["call"]:
        call(sys.argv[2])
        sys.exit()
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
