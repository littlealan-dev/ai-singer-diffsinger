"""Run the native billing and HTTP tests against a private Firestore emulator."""

import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def main():
    jar = Path.home() / ".cache/firebase/emulators/cloud-firestore-emulator-v1.21.0.jar"
    if not jar.is_file():
        raise SystemExit(f"Firestore emulator required at {jar}")
    from_root = Path(__file__).resolve().parents[1]
    wasm = (
        from_root
        / "src/chimera/wrapper/target/wasm32-unknown-unknown/release/chimera_sing.wasm"
    )
    if not wasm.is_file():
        raise SystemExit("Build the CHIMERA wrapper first")
    project = "demo-chimera-" + uuid.uuid4().hex[:8]
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = dict(
        os.environ,
        FIRESTORE_EMULATOR_HOST=f"127.0.0.1:{port}",
        GCLOUD_PROJECT=project,
        GOOGLE_CLOUD_PROJECT=project,
        FIRESTORE_EMULATOR_AUTOSTART="0",
        APP_ENV="test",
        LLM_PROVIDER="none",
        BACKEND_USE_STORAGE="false",
    )
    with tempfile.TemporaryDirectory(prefix="chimera-test-") as directory:
        child = subprocess.Popen(
            [
                "java",
                "-jar",
                str(jar),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--project_id",
                project,
            ],
            cwd=directory,
            env=env,
        )
        try:
            for _ in range(150):
                if child.poll() is not None:
                    raise SystemExit("Private Firestore emulator failed to start")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise SystemExit("Private Firestore emulator did not become ready")
            return subprocess.call(
                [sys.executable, "-m", "pytest", "-q", "tests/test_chimera_credits.py"],
                cwd=from_root,
                env=env,
            )
        finally:
            child.terminate()
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
