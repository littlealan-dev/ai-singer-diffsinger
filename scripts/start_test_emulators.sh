#!/usr/bin/env bash
# Firestore (8181) and Storage (9198) emulators for tests, beside the local stack.
# Runs until it is stopped with Ctrl-C or kill.
#
# They get a temporary folder of their own: a storage emulator deletes the uploaded files
# in TMPDIR when it stops, which would be the local stack's files too.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OWN_DIR="$(mktemp -d)"
mkdir "${OWN_DIR}/tmp"
cp "${ROOT_DIR}"/{storage.rules,firestore.rules,firestore.indexes.json} "${OWN_DIR}/"
cat >"${OWN_DIR}/firebase.json" <<'JSON'
{
  "storage": {"rules": "storage.rules"},
  "firestore": {"rules": "firestore.rules", "indexes": "firestore.indexes.json"},
  "emulators": {
    "firestore": {"port": 8181, "websocketPort": 9151},
    "storage": {"port": 9198},
    "hub": {"port": 4401},
    "logging": {"port": 4501},
    "ui": {"enabled": false}
  }
}
JSON
cd "${OWN_DIR}"
export TMPDIR="${OWN_DIR}/tmp"
exec firebase emulators:start --project demo-sig253-local --only firestore,storage
