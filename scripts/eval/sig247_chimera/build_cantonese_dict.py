"""Export ToJyutping's character and phrase dictionary for the SIG-247 test page (web/cantonese.txt.gz).

ToJyutping (BSD-2-Clause, CanCLID) is already a dependency of this repo (requirements.txt). The page
reads Han-character Cantonese lyrics the way ToJyutping does: at each character, the longest
dictionary entry that starts there wins, and a phrase's readings go to its characters. One line per
entry: the characters, a tab, the default reading (space-separated Jyutping for a phrase).

    .venv310/bin/python scripts/eval/sig247_chimera/build_cantonese_dict.py
"""

import gzip
import shutil
from pathlib import Path

import ToJyutping
from ToJyutping import Trie

WEB = Path(__file__).resolve().parent / "web"


def entries(node, prefix=""):
    if node.v:
        yield prefix, str(node.v[0])
    for ch, child in node.items():
        yield from entries(child, prefix + ch)


def main():
    lines = sorted(f"{k}\t{v}" for k, v in entries(Trie.root) if k)
    with gzip.open(WEB / "cantonese.txt.gz", "wt", encoding="utf-8", compresslevel=9) as f:
        f.write("\n".join(lines) + "\n")
    lic = Path(ToJyutping.__file__).resolve().parent.parent / f"ToJyutping-{ToJyutping.__version__}.dist-info" / "LICENSE"
    shutil.copy(lic, WEB / "CANTONESE-JYUTPING-LICENSE.txt")
    phrases = sum(1 for l in lines if len(l.split("\t")[0]) > 1)
    print(f"ToJyutping {ToJyutping.__version__}: {len(lines) - phrases} characters, {phrases} phrases → web/cantonese.txt.gz")


if __name__ == "__main__":
    main()
