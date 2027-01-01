#!/bin/sh
# Run from the SightSinger repository root. Additional flags such as --offline go to Cargo.
set -eu
case "$(rustc --version)" in
    "rustc 1.100.1 "*) ;;
    *) echo "Use Rust 1.100.1 for this release" >&2; exit 1 ;;
esac
cargo build --locked --release --target wasm32-unknown-unknown --manifest-path src/chimera/wrapper/Cargo.toml "$@"
python3 -m src.chimera.release
