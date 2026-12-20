"""Emit the internal release manifest after checking the compiled engine."""

import json
import subprocess

from .catalog import WASM, _compatible
from .engine import release_manifest, revision


def main():
    node = subprocess.check_output(["node", "--version"], text=True).strip()
    if node != "v25.2.1":
        raise SystemExit("Use Node v25.2.1 for this release")
    if not _compatible(WASM, WASM.stat().st_mtime_ns):
        raise SystemExit("WASM revision or articulator catalog mismatch")
    print(
        json.dumps(
            {**release_manifest(), "node": node, "release": revision()}, indent=2
        )
    )


if __name__ == "__main__":
    main()
