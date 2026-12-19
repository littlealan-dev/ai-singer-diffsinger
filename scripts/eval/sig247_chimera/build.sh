#!/bin/sh
# Build the SIG-247 CHIMERA test page: the wrapper wasm (engine pinned in sing-wasm/Cargo.toml) and
# the dictionaries the English, Mandarin and Cantonese readers use, and the score viewer. Needs Rust with the wasm32-unknown-unknown target.
set -eu
cd "$(dirname "$0")"
export PATH="$HOME/.cargo/bin:$PATH"
(cd sing-wasm && cargo build --release --target wasm32-unknown-unknown)
cp sing-wasm/target/wasm32-unknown-unknown/release/chimera_sing.wasm web/chimera_sing.wasm
# the dictionaries (English, Mandarin) and their licences come from the same pinned engine checkout
# cargo fetched; the Cantonese one from ToJyutping in the repo's .venv310 (a requirements.txt dependency)
REV=$(sed -n 's/.*chimera-vocal-synth", rev = "\([0-9a-f]\{7\}\).*/\1/p' sing-wasm/Cargo.toml)
SRC=$(find "$HOME/.cargo/git/checkouts" -path "*chimera-vocal-synth*/$REV*/public/data" -type d | head -1)
cp "$SRC/cmudict.txt.gz" "$SRC/CMUDICT-LICENSE.txt" "$SRC/mandarin.txt.gz" "$SRC/MANDARIN-PINYIN-LICENSE.txt" web/
../../../.venv310/bin/python build_cantonese_dict.py
# the score preview: OpenSheetMusicDisplay (BSD-3-Clause, VexFlow bundled: MIT) from the app's ui/ dependencies
OSMD=../../../ui/node_modules/opensheetmusicdisplay
cp "$OSMD/build/opensheetmusicdisplay.min.js" web/
cp "$OSMD/LICENSE" web/OSMD-LICENSE.txt
ls -la web/chimera_sing.wasm web/cmudict.txt.gz web/mandarin.txt.gz web/cantonese.txt.gz web/opensheetmusicdisplay.min.js
