"""Command runner inside the PDF repair sandbox.

  POST /exec {"command", "cwd"?, "timeout"?} -> {"stdout","stderr","returncode","duration_ms"}
  POST /put  {"path", "b64"}                 -> {"ok", "size"}   (file in, under /workspace)
  POST /get  {"path"}                         -> {"b64", "size"}  (file out, under /workspace)
  POST /                                      -> {"ok": true}     (readiness)
  POST /stop                                  -> {"ok": true}, then everything here ends

The repair job reaches these routes over HTTP. Nothing else can.

Standard library only. Runs as the non-root user set in the Dockerfile.
"""

import base64
import json
import os
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WORKSPACE = os.environ.get("WORKSPACE", "/workspace")
MAX_OUTPUT = 1_000_000  # bytes per stream; the worker cuts further for the model
MAX_FILE = 25 * 1024 * 1024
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


def _stop(req: dict) -> dict:
    # After the reply. The container ends with this process.
    threading.Timer(0.2, os._exit, [0]).start()
    return {"ok": True}


ROUTES = {"/": lambda req: {"ok": True}, "/exec": _exec, "/put": _put, "/get": _get, "/stop": _stop}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
