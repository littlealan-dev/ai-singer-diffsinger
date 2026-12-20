#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../services/fermata-reader"
export PORT=8091
export PATH="$HOME/.cargo/bin:$PATH"
exec cargo run --release -- --local
