#!/usr/bin/env python3
"""The PDF import's sandbox on Google's Agent Platform, in the app's Google project.

  create IMAGE       make a template from the image, try one sandbox, and print the two lines for env/prod.env
  test               try one sandbox of the template named in env/prod.env (a few minutes at most, about $0.21 an hour)
  list               the templates, and the sandboxes running now
  delete-template NAME

A template says what a sandbox is made from. Each new image needs a new one. The old one stays until you delete it:
do that only once the API and the repair job are deployed with the new name.

Once, before the first `create`: gcloud services enable aiplatform.googleapis.com --project=sightsinger-app
With DRY_RUN=1, `create` and `delete-template` print what they would do. Sign in first, as yourself:
gcloud auth login, and gcloud auth application-default login.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.backend.pdf_import import google_api, sandbox  # noqa: E402

PROJECT, REGION, NAME = "sightsinger-app", "us-central1", "pdf-import"
API = f"https://{REGION}-aiplatform.googleapis.com/{sandbox.API_VERSION}"
SIZE = {"cpu": "2", "memory": "4Gi"}
TRIES = (
    "id -u",
    "python -c 'import music21, verovio, pypdfium2, lxml, cv2, PIL; print(\"libraries ok\")'",
    "for t in pdftotext rsvg-convert; do command -v $t; done; ls /opt/runner",
)
NETWORK = (
    "python -c \"import socket\n"
    "for a in (('1.1.1.1', 443), ('metadata.google.internal', 80), ('169.254.169.254', 80)):\n"
    "    try: socket.create_connection(a, 4).close(); print('REACHED', a[0])\n"
    "    except OSError: print('closed', a[0])\""
)


def call(method, path, body=None):
    return google_api.call(method, f"{API}/{path}", body, project=PROJECT)


def everything(path, field):
    found, page = [], ""
    while True:
        answer = call("GET", f"{path}?pageSize=100" + (f"&pageToken={page}" if page else ""))
        found += answer.get(field) or []
        page = answer.get("nextPageToken")
        if not page:
            return found


def finished(work, seconds=900):
    """What the operation made."""
    deadline = time.monotonic() + seconds
    while not work.get("done"):
        if time.monotonic() > deadline:
            raise SystemExit(f"Google is not done after {seconds} s: {work['name']}")
        time.sleep(float(os.getenv("POLL_SECONDS", "3")))
        work = call("GET", work["name"])
    if "error" in work:
        raise SystemExit(f"Google could not do it: {work['error'].get('message')}")
    return work.get("response") or {}


def instances():
    found = everything(f"projects/{PROJECT}/locations/{REGION}/reasoningEngines", "reasoningEngines")
    return [instance for instance in found if instance.get("displayName") == NAME]


def allow_fetching(image):
    """Google's sandbox account fetches the image. It exists only after the project's first template."""
    number = subprocess.run(
        ["gcloud", "projects", "describe", PROJECT, "--format=value(projectNumber)"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(
        ["gcloud", "artifacts", "repositories", "add-iam-policy-binding", image.split("/")[2],
         f"--project={PROJECT}", f"--location={REGION}", "--role=roles/artifactregistry.reader", "--format=none",
         f"--member=serviceAccount:service-{number}@gcp-sa-vertex-sandbox.iam.gserviceaccount.com"],
        check=True,
    )  # fmt: skip


def test(instance, template):
    """One sandbox: started, tried and deleted."""
    started = time.monotonic()
    box = sandbox.GoogleSandbox(instance, template, ttl=600)
    try:
        print(f"a sandbox was ready in {time.monotonic() - started:.1f} s")
        for command in (*TRIES, NETWORK):
            reply = box.run(command, 60)
            print((reply.get("stdout") or "") + (reply.get("stderr") or ""), end="")
            if reply.get("returncode") != 0 or "REACHED" in reply["stdout"]:
                raise SystemExit(f"FAILED: {command}\n{reply}")
        data, started = os.urandom(1_200_000), time.monotonic()
        box.put("input/try.bin", data)
        if box.get("input/try.bin", len(data)) != data:
            raise SystemExit("FAILED: a file came back different")
        print(f"1.2 MB in and out in {time.monotonic() - started:.1f} s")
    finally:
        box.close()
    left = [s["name"] for s in everything(f"{instance}/sandboxEnvironments", "sandboxEnvironments") if s["name"] == box.name
            and s.get("state") not in ("STATE_DEPROVISIONING", "STATE_STOPPING", "STATE_DELETED", "STATE_TERMINATED")]
    print(f"NOT deleted, it ends by itself within 10 minutes: {left[0]}" if left else "the sandbox is deleted")


def create(image, dry_run):
    if not re.fullmatch(rf"{REGION}-docker\.pkg\.dev/{PROJECT}/[a-z-]+/[a-z-]+[:@][\w.:-]+", image):
        raise SystemExit("IMAGE is what scripts/build_pdf_import_sandbox_prod.sh printed")
    body = {
        "displayName": f"{NAME}-{re.split('[:@]', image)[-1]}",
        "customContainerEnvironment": {
            "customContainerSpec": {"imageUri": image},
            "resources": {"requests": SIZE, "limits": SIZE},
            "ports": [{"port": 8080, "protocol": "TCP"}],
        },
        "egressControlConfig": {"internetAccess": False},
    }
    if dry_run:
        print(f"Would use the Agent Platform instance {NAME!r} in {PROJECT}, or create it, and create this template:\n{body}")
        print("Then: let Google's sandbox account fetch the image, try one sandbox, delete it, print the names.")
        return
    instance = next(iter(instances()), None)
    if not instance:
        print("creating the instance …")
        instance = finished(call("POST", f"projects/{PROJECT}/locations/{REGION}/reasoningEngines", {"displayName": NAME}))
    print("creating the template: about 3 minutes …")
    template = finished(call("POST", f"{instance['name']}/sandboxEnvironmentTemplates", body))["name"]
    print(template)  # at once, so that it can be deleted should a later step fail
    allow_fetching(image)
    test(instance["name"], template)
    print(f"\nFor env/prod.env:\nPDF_IMPORT_SANDBOX_INSTANCE={instance['name']}\nPDF_IMPORT_SANDBOX_TEMPLATE={template}")


def setting(name):
    lines = (ROOT / "env/prod.env").read_text().splitlines()
    value = next((line.split("=", 1)[1].strip() for line in reversed(lines) if line.startswith(f"{name}=")), "")
    if not value:
        raise SystemExit(f"{name} is not set in env/prod.env")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create").add_argument("image")
    commands.add_parser("test")
    commands.add_parser("list")
    commands.add_parser("delete-template").add_argument("name")
    args, dry_run = parser.parse_args(), os.getenv("DRY_RUN") == "1"
    if args.command == "create":
        create(args.image, dry_run)
    elif args.command == "test":
        test(setting("PDF_IMPORT_SANDBOX_INSTANCE"), setting("PDF_IMPORT_SANDBOX_TEMPLATE"))
    elif args.command == "list":
        for instance in instances():
            print(instance["name"])
            for kind in ("sandboxEnvironmentTemplates", "sandboxEnvironments"):
                for item in everything(f"{instance['name']}/{kind}", kind):
                    print(f"  {item['name']}  {item.get('displayName')}  {item.get('state')}  {item.get('createTime')}")
    elif not re.fullmatch(rf"projects/[^/]+/locations/{REGION}/reasoningEngines/\w+/sandboxEnvironmentTemplates/\w+", args.name):
        raise SystemExit("NAME is a template's full name, as `list` prints it")
    elif dry_run:
        print(f"Would delete {args.name}")
    else:
        finished(call("DELETE", args.name))
        print("deleted")


if __name__ == "__main__":
    main()
