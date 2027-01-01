"""The PDF import's build and deploy scripts, with a gcloud that only writes down what it was asked."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAMES = "PDF_IMPORT_SANDBOX_INSTANCE=projects/p1/locations/r/reasoningEngines/1\nPDF_IMPORT_SANDBOX_TEMPLATE=t/2\n"
FAKE = """#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  *"${MISSING:-nothing}"*) exit 1 ;;
  *print-identity-token*) echo a-token ;;
  *"services describe"*traffic*) echo '{"status": {}}' ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    """Runs a script of a copy of the repository's scripts and settings, without the sandbox's names
    and with PDF import off. Returns what gcloud was asked, and the output."""
    for folder in ("scripts", "env"):
        (tmp_path / folder).mkdir()
    for path in [*ROOT.glob("scripts/*_prod.sh"), *ROOT.glob("scripts/lib/*.sh"), *ROOT.glob("env/prod*.env")]:
        if path.name != "prod.private.env":
            (tmp_path / path.relative_to(ROOT)).parent.mkdir(exist_ok=True)
            shutil.copy(path, tmp_path / path.relative_to(ROOT))
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, text in dict(gcloud=FAKE, gh="#!/bin/bash\n", git="#!/bin/bash\n[[ $* == *rev-parse* ]] && echo abc123\nexit 0\n",
                           curl="#!/bin/bash\ncat > /dev/null\necho \"curl $*\" >> \"$CALLS\"\n").items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    calls = tmp_path / "calls"

    def go(script, ok=True, **more):
        calls.write_text("")
        env = dict(PATH=f"{tools}:{os.environ['PATH']}", HOME=str(tmp_path), CALLS=str(calls), **more)
        done = subprocess.run(["bash", str(tmp_path / "scripts" / script)], env=env, capture_output=True, text=True, check=False)
        assert (done.returncode == 0) == ok, done.stdout + done.stderr
        return calls.read_text().splitlines(), done.stdout + done.stderr

    go.settings = tmp_path / "env/prod.env"
    settings = re.sub(r"(?m)^(PDF_IMPORT_SANDBOX_(?:INSTANCE|TEMPLATE)=).*", r"\1", go.settings.read_text())
    go.settings.write_text(re.sub(r"(?m)^PDF_IMPORT_ENABLED=.*", "PDF_IMPORT_ENABLED=false", settings))
    go.private = tmp_path / "env/prod.private.env"
    return go


def _one(calls, start):
    (found,) = [call for call in calls if call.startswith(start)]
    return found


SCRIPTS = [
    "build_fermata_reader_prod.sh", "deploy_fermata_reader_prod.sh", "build_pdf_import_job_prod.sh",
    "deploy_pdf_import_job_prod.sh", "build_pdf_import_sandbox_prod.sh", "clean_up_pdf_imports_prod.sh",
]


@pytest.mark.parametrize("script", SCRIPTS)
def test_a_dry_run_contacts_nothing(run, script):
    run.settings.write_text(run.settings.read_text() + NAMES)
    calls, out = run(script, DRY_RUN="1")
    assert calls == [] and "gcloud " in out
    run(script, ok=False, DRY_RUN="yes")


def test_the_job_gets_its_settings_and_only_the_roles_it_needs(run):
    _, out = run("deploy_pdf_import_job_prod.sh", ok=False)
    assert "PDF_IMPORT_SANDBOX_INSTANCE is not set" in out
    run.settings.write_text(run.settings.read_text() + NAMES)
    calls, _ = run("deploy_pdf_import_job_prod.sh", MISSING="service-accounts describe")
    assert _one(calls, "iam service-accounts create").startswith("iam service-accounts create pdf-import-job ")
    job = _one(calls, "run jobs deploy")
    for text in ("--max-retries=0", "--task-timeout=7200s", "APP_ENV=prod,", "PDF_IMPORT_SANDBOX=google,",
                 "PDF_IMPORT_SANDBOX_TEMPLATE=t/2", "PDF_IMPORT_GEMINI_API_KEY=pdf-import-agent-gemini-key:latest"):
        assert text in job, text
    given = {(re.search(r"--role=(\S+)", c)[1], c.split()[1], "p1" in c.split()) for c in calls if "--role=" in c}
    assert given == {
        ("roles/datastore.user", "add-iam-policy-binding", False), ("roles/storage.objectAdmin", "buckets", False),
        ("roles/secretmanager.secretAccessor", "add-iam-policy-binding", False),
        ("roles/aiplatform.user", "add-iam-policy-binding", True),
        ("roles/serviceusage.serviceUsageConsumer", "add-iam-policy-binding", True),
        ("roles/run.jobsExecutorWithOverrides", "jobs", False),
    }
    calls, out = run("deploy_pdf_import_job_prod.sh", ok=False, MISSING="secrets versions describe")
    assert "has no value yet" in out and len(calls) == 1  # nothing was changed


def test_the_reader_is_private_and_a_new_version_waits(run):
    calls, out = run("deploy_fermata_reader_prod.sh", MISSING="run services describe")
    assert "--no-allow-unauthenticated" in _one(calls, "run deploy") and "--no-traffic" not in _one(calls, "run deploy")
    assert "https://fermata-reader-" in out and "update-traffic" not in out
    calls, out = run("deploy_fermata_reader_prod.sh")
    assert "--no-traffic --tag=next" in _one(calls, "run deploy") and "https://next---fermata-reader-" in out
    assert "update-traffic" not in " ".join(calls)
    calls, _ = run("deploy_fermata_reader_prod.sh", DEPLOY_TRAFFIC="all")
    assert "--no-traffic" not in _one(calls, "run deploy") and _one(calls, "run services update-traffic")


def test_the_clean_up_calls_the_api_as_the_jobs_account(run):
    calls, _ = run("clean_up_pdf_imports_prod.sh")
    assert "--impersonate-service-account=pdf-import-job@" in calls[0]
    assert calls[1].startswith("curl ") and "/internal/pdf-imports/sweep" in calls[1] and "a-token" not in calls[1]


def test_the_api_never_opens_pdf_import_to_everyone_by_accident(run):
    api = "deploy_backend_cpu_prod.sh"
    run(api)  # off
    run.settings.write_text(run.settings.read_text() + "PDF_IMPORT_ENABLED=true\n")
    calls, out = run(api, ok=False)
    assert "opens it to every user" in out and calls == []
    run.private.write_text("PDF_IMPORT_ALLOWLIST=someone\n")
    _, out = run(api, ok=False)
    assert "not set: PDF_IMPORT_SANDBOX_INSTANCE, PDF_IMPORT_SANDBOX_TEMPLATE" in out
    run.settings.write_text(run.settings.read_text() + NAMES)
    calls, out = run(api)
    assert _one(calls, "run services update sightsinger-api") and "someone" not in " ".join(calls) + out
    run.private.unlink()
    run(api, PDF_IMPORT_FOR_EVERYONE="1")


@pytest.mark.parametrize("line", [
    "PDF_IMPORT_FEEDBACK_PERCENT=101", "PDF_IMPORT_FEEDBACK_PERCENT=a quarter", "PDF_IMPORT_FEEDBACK_ENDS_AT=30/06/2027",
])
def test_a_wrong_feedback_setting_is_not_deployed(run, line):
    settings = run.settings.read_text()
    run.settings.write_text(settings + "PDF_IMPORT_FEEDBACK_PERCENT=0\nPDF_IMPORT_FEEDBACK_ENDS_AT=2027-06-30T23:59:59Z\n")
    run("deploy_backend_cpu_prod.sh")
    run.settings.write_text(settings + line + "\n")
    calls, out = run("deploy_backend_cpu_prod.sh", ok=False)
    assert line.split("=")[0] in out and calls == []
