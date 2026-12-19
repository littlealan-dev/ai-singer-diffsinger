#!/bin/sh
# Render the SIG-247 CHIMERA evaluation set (Node + wasm, 4 at a time), then measure pitch/timing.
#   bench/run_eval.sh [outdir]     (default: <repo>/output/sig247_chimera)
set -eu
cd "$(dirname "$0")/.."
OUT=${1:-$(git rev-parse --show-toplevel)/output/sig247_chimera}
S=scores
jobs() {
  # stem | score | options
  for v in soprano tenor; do
    echo "listening/en_o_come_$v|$S/en_o_come_all_ye_faithful.musicxml|lang=en voice=$v"
    echo "listening/la_adeste_$v|$S/la_adeste_fideles.musicxml|lang=la voice=$v"
    echo "listening/de_ode_$v|$S/de_ode_an_die_freude.musicxml|lang=de voice=$v"
    echo "listening/de_stille_nacht_$v|$S/de_stille_nacht.musicxml|lang=de voice=$v"
  done
  echo "pitch/en_o_come_soprano_straight|$S/en_o_come_all_ye_faithful.musicxml|lang=en voice=soprano style=straight intensity=1"
  echo "pitch/en_o_come_tenor_straight|$S/en_o_come_all_ye_faithful.musicxml|lang=en voice=tenor style=straight intensity=1"
  echo "pitch/la_adeste_soprano_straight|$S/la_adeste_fideles.musicxml|lang=la voice=soprano style=straight intensity=1"
  echo "pitch/de_ode_soprano_straight|$S/de_ode_an_die_freude.musicxml|lang=de voice=soprano style=straight intensity=1"
  echo "pitch/de_stille_nacht_soprano_straight|$S/de_stille_nacht.musicxml|lang=de voice=soprano style=straight intensity=1"
  for st in neutral straight warm bright breathy belt fry cry whisper growl operatic; do
    echo "styles/stille_nacht_soprano_$st|$S/de_stille_nacht.musicxml|lang=de voice=soprano style=$st intensity=0.8"
    echo "styles/o_come_tenor_$st|$S/en_o_come_all_ye_faithful.musicxml|lang=en voice=tenor style=$st intensity=0.8"
  done
  for v in soprano alto tenor bass child bigbass; do
    echo "singers/de_ode_$v|$S/de_ode_an_die_freude.musicxml|lang=de voice=$v"
  done
}
jobs | while IFS='|' read -r stem score opts; do echo "$OUT/$stem $score $opts"; done |
  xargs -P 4 -L 1 sh -c 'stem=$0; score=$1; shift; node bench/render.mjs "$score" "$stem" "$@" | head -1'
for d in listening pitch singers; do
  ls "$OUT/$d"/*.wav | sed 's/\.wav$//' | xargs "$(git rev-parse --show-toplevel)/.venv310/bin/python" bench/measure.py > "$OUT/$d/measure.jsonl"
done
echo done
