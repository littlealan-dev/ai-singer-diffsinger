"""Stage a verified local release or its private build mirror for both GPU images."""

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src/soulx"
DEST = ROOT / "baked_soulx"


def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--source", type=Path, default=ROOT.parent / "soulx-svc-eval")
    args.add_argument(
        "--prompts",
        type=Path,
        default=ROOT.parent
        / "ai-singer-diffsinger/output/german-pronunciation/selected-satb/inputs/prompts",
    )
    args.add_argument(
        "--bucket", help="Build only. Mirror of the verified local bundle"
    )
    opts = args.parse_args()
    index = json.loads((SRC / "bundle.json").read_text())
    if opts.bucket:
        for rel, expected in index["sha256"].items():
            target = DEST / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            uri = f"gs://{opts.bucket}/soulx/{index['bundle']}/{rel}"
            subprocess.run(["gcloud", "storage", "cp", uri, str(target)], check=True)
            if checksum(target) != expected:
                raise SystemExit("Mismatched private asset " + rel)
        return
    code = opts.source / "code"
    head = subprocess.check_output(
        ["git", "-C", str(code), "rev-parse", "HEAD"], text=True
    ).strip()
    if head != index["soulx_revision"]:
        raise SystemExit("Expected SoulX " + index["soulx_revision"])
    for rel, expected in index["sha256"].items():
        if rel == "chimera_sing.wasm":
            asset = (
                ROOT / "src/chimera/wrapper/target/wasm32-unknown-unknown/release" / rel
            )
        elif rel.startswith("prompts/"):
            asset = opts.prompts / Path(rel).name
        else:
            asset = opts.source / rel
        if checksum(asset) != expected:
            raise SystemExit("Mismatched source artifact " + rel)
        target = DEST / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or checksum(target) != expected:
            shutil.copyfile(asset, target)
    print("Verified", len(index["sha256"]), "offline assets in", DEST)


if __name__ == "__main__":
    main()
