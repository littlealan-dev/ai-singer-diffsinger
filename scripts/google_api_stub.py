#!/usr/bin/env python3
"""Stands in for the two Google APIs that the PDF import calls, for local dev and tests. Nothing reaches Google.

  Cloud Run      POST   run.googleapis.com/v2/projects/P/locations/R/jobs/J:run          starts our job's container
  Agent Platform POST   R-aiplatform.googleapis.com/v1beta1/INSTANCE/sandboxEnvironments  starts our sandbox's container
                 GET    …/v1beta1/OPERATION                                               is it ready?
                 POST   …/v1beta1/SANDBOX:execute                                         hands a request to our runner
                 DELETE …/v1beta1/SANDBOX                                                 removes the container
                 and what scripts/setup_pdf_import_sandbox.py asks for: instances, templates and lists

The formats are those of Google's REST reference. What it doesn't say comes from our trial of December 2026: how
`execute` reaches the runner, and that a request over about 2 MB fails with UNAVAILABLE. Whether Google still does
the same, only a run against Google can show.

To use it, in env/local.env:
  PDF_IMPORT_SANDBOX=google
  PDF_IMPORT_SANDBOX_INSTANCE=projects/stub/locations/us-central1/reasoningEngines/1
  PDF_IMPORT_SANDBOX_TEMPLATE=projects/stub/locations/us-central1/reasoningEngines/1/sandboxEnvironmentTemplates/1
  GOOGLE_API_STUB_URL=http://127.0.0.1:8095
and for the job's start as well:
  PDF_IMPORT_JOB_TRANSPORT=cloud_run
  PDF_IMPORT_JOB=projects/stub/locations/us-east4/jobs/pdf-import-repair
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
JOB_SCRIPT = ROOT / "scripts" / "run_pdf_import_job_local.sh"
MAX_REQUEST = 2 * 1024 * 1024
PREFIX = "sightsinger-google-stub-"
PLACE = r"projects/[^/]+/locations/[^/]+"
INSTANCE = rf"{PLACE}/reasoningEngines/[^/]+"
# The sandbox has no network at all, so its runner is reached from inside it.
FORWARD = (
    "import sys, urllib.request as u\n"
    "r = u.Request('http://127.0.0.1:' + sys.argv[2] + sys.argv[1], sys.stdin.buffer.read())\n"
    "sys.stdout.buffer.write(u.build_opener(u.ProxyHandler({})).open(r).read())"
)
LIMITS = ["--init", "--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256"]


class Refused(Exception):
    def __init__(self, status: int, name: str, message: str):
        super().__init__(message)
        self.status, self.name = status, name


def _need(true, message):
    if not true:
        raise Refused(400, "INVALID_ARGUMENT", message)


def _docker(*args, data=None):
    return subprocess.run(["docker", *args], input=data, capture_output=True, check=False)


class GoogleStub(ThreadingHTTPServer):
    """`faults[what]` lists what the next calls of that kind get instead: (HTTP status, name), or seconds to wait."""

    daemon_threads = True

    def __init__(self, port=0, job_env=None, log=None):
        super().__init__(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.job_env, self.log = job_env or {}, log or ROOT / "logs" / "pdf_import_job.log"
        self.calls, self.faults = [], defaultdict(list)
        self.sandboxes, self.operations, self.made = {}, {}, {}

    # ---- Cloud Run ---------------------------------------------------------------------------

    def run_job(self, job, body):
        _need(set(body) <= {"overrides", "validateOnly", "etag"}, "unknown field")
        containers = body.get("overrides", {}).get("containerOverrides", [])
        _need(len(containers) == 1 and set(containers[0]) <= {"name", "args", "env", "clearArgs"}, "containerOverrides")
        env = {item["name"]: item["value"] for item in containers[0].get("env", [])}
        _need(set(env) == {"PDF_IMPORT_ID"}, "the import's ID is the only override")
        self.log.parent.mkdir(exist_ok=True)
        with self.log.open("ab") as log:
            subprocess.Popen(
                [str(JOB_SCRIPT), env["PDF_IMPORT_ID"], "1"], env=dict(os.environ, **self.job_env, **env),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        return {"name": f"{job.split('/jobs/')[0]}/operations/{uuid4()}", "done": False}

    # ---- Agent Platform ----------------------------------------------------------------------

    def create(self, instance, body):
        _need(set(body) <= {"displayName", "sandboxEnvironmentTemplate", "ttl", "expireTime", "owner"}, "unknown field")
        _need(body.get("displayName"), "displayName is required")
        _need(re.fullmatch(f"{INSTANCE}/sandboxEnvironmentTemplates/[^/]+", body.get("sandboxEnvironmentTemplate", "")),
              "sandboxEnvironmentTemplate")
        ttl = re.fullmatch(r"(\d+)(\.\d+)?s", body.get("ttl", ""))
        _need(ttl, "ttl is a duration, such as 3600s")
        identifier = uuid4().hex[:12]
        done = _docker(
            "run", "--detach", "--rm", "--name", PREFIX + identifier, "--network", "none", *LIMITS,
            "--memory", "4g", "--memory-swap", "4g", "--cpus", "2",
            os.getenv("PDF_IMPORT_SANDBOX_IMAGE", "sightsinger-pdf-sandbox:local"),
            "timeout", "--kill-after=10", ttl[1], "python", "/opt/runner/runner.py",
        )
        if done.returncode:
            raise Refused(500, "INTERNAL", done.stderr.decode()[-300:])
        name = f"{instance}/sandboxEnvironments/{identifier}"
        self.sandboxes[name] = PREFIX + identifier
        operation = f"{name}/operations/{uuid4().int % 10**12}"
        self.operations[operation] = {"name": name, "displayName": body["displayName"], "state": "STATE_RUNNING"}
        return {"name": operation, "done": False}

    def operation(self, name):
        if name not in self.operations:
            raise Refused(404, "NOT_FOUND", "no such operation")
        return {"name": name, "done": True, "response": self.operations[name]}

    def execute(self, name, body):
        _need(set(body) == {"inputs"} and len(body["inputs"]) == 3, "inputs")
        parts = {part["mimeType"]: base64.b64decode(part["data"], validate=True) for part in body["inputs"]}
        kinds = {"application/x.sandbox-request-uri", "application/x.sandbox-request-port", "application/json"}
        _need(set(parts) == kinds, "mimeType")
        route, port = (parts[f"application/x.sandbox-request-{part}"].decode() for part in ("uri", "port"))
        done = _docker("exec", "-i", self.container(name), "python", "-c", FORWARD, route, port,
                       data=parts["application/json"])
        if done.returncode:
            raise Refused(503, "UNAVAILABLE", "The service is currently unavailable.")
        return {"outputs": [{"mimeType": "application/json", "data": base64.b64encode(done.stdout).decode()}]}

    def delete(self, name):
        _docker("rm", "--force", self.container(name))
        del self.sandboxes[name]
        return {"name": f"{name}/operations/{uuid4().int % 10**12}", "done": True, "response": {}}

    # ---- the set-up --------------------------------------------------------------------------

    def make(self, path, body):
        """An instance or a template."""
        _need(body.get("displayName"), "displayName is required")
        if path.endswith("Templates"):
            box = body["customContainerEnvironment"]
            _need(set(body) == {"displayName", "customContainerEnvironment", "egressControlConfig"}, "unknown field")
            _need(set(box) == {"customContainerSpec", "resources", "ports"}, "customContainerEnvironment")
            _need(box["customContainerSpec"]["imageUri"], "imageUri")
            _need(body["egressControlConfig"] == {"internetAccess": False}, "egressControlConfig")
        name = f"{path}/{len(self.made) + 1}"
        self.made[name] = {**body, "name": name, "state": "ACTIVE"}
        self.operations[f"{name}/operations/1"] = self.made[name]
        return {"name": f"{name}/operations/1", "done": False}

    def show(self, path):
        kind = path.rsplit("/", 1)[1]
        if kind == "sandboxEnvironments":
            return {kind: [{"name": name, "state": "STATE_RUNNING"} for name in self.sandboxes]}
        return {kind: [item for name, item in self.made.items() if name.rsplit("/", 1)[0] == path]}

    def unmake(self, name):
        if not self.made.pop(name, None):
            raise Refused(404, "NOT_FOUND", "no such template")
        return {"name": f"{name}/operations/2", "done": True, "response": {}}

    def container(self, name):
        if name not in self.sandboxes:
            raise Refused(404, "NOT_FOUND", f"SandboxEnvironment {name} is not found.")
        return self.sandboxes[name]

    def end(self):
        for container in self.sandboxes.values():
            _docker("rm", "--force", container)
        self.shutdown()
        self.server_close()


ROUTES = (
    ("run", "POST", r"run\.googleapis\.com/v2/(projects/[^/]+/locations/[^/]+/jobs/[^/:]+):run", "run_job"),
    ("create", "POST", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({INSTANCE})/sandboxEnvironments", "create"),
    ("execute", "POST", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({INSTANCE}/sandboxEnvironments/[^/:]+):execute",
     "execute"),
    ("operation", "GET", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({INSTANCE}/.*operations/[^/]+)", "operation"),
    ("delete", "DELETE", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({INSTANCE}/sandboxEnvironments/[^/:]+)",
     "delete"),
    ("make", "POST", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({PLACE}/reasoningEngines|{INSTANCE}/sandboxEnvironmentTemplates)",
     "make"),
    ("show", "GET", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({PLACE}/reasoningEngines|{INSTANCE}/sandboxEnvironment\w*)",
     "show"),
    ("unmake", "DELETE", rf"[a-z0-9-]+-aiplatform\.googleapis\.com/v1beta1/({INSTANCE}/sandboxEnvironmentTemplates/[^/:]+)", "unmake"),
)


class Handler(BaseHTTPRequestHandler):
    def _answer(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        data, stub = self.rfile.read(length), self.server
        try:
            for what, verb, pattern, work in ROUTES:
                found = re.fullmatch(pattern, self.path.lstrip("/").split("?")[0])
                if verb == method and found:
                    break
            else:
                raise Refused(404, "NOT_FOUND", f"{method} {self.path}")
            stub.calls.append((what, length))
            fault = stub.faults[what].pop(0) if stub.faults[what] else None
            if isinstance(fault, tuple):
                raise Refused(*fault, "a made-up fault")
            if fault:
                time.sleep(fault)
            if not self.headers.get("Authorization", "").startswith("Bearer "):
                raise Refused(401, "UNAUTHENTICATED", "Request is missing required authentication credential.")
            if length > MAX_REQUEST:
                raise Refused(503, "UNAVAILABLE", "The service is currently unavailable.")
            try:
                status, answer = 200, getattr(stub, work)(found[1], *([json.loads(data)] if verb == "POST" else []))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise Refused(400, "INVALID_ARGUMENT", f"{type(exc).__name__}: {exc}") from exc
        except Refused as exc:
            status, answer = exc.status, {"error": {"code": exc.status, "message": str(exc), "status": exc.name}}
        reply = json.dumps(answer).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
        except OSError:
            pass  # the caller hung up

    def do_GET(self):
        self._answer("GET")

    def do_POST(self):
        self._answer("POST")

    def do_DELETE(self):
        self._answer("DELETE")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8095)
    server = GoogleStub(parser.parse_args().port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"The Google API stub is at {server.url}. Ctrl-C stops it and its sandboxes.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.end()
