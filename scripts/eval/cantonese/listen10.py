"""Reproduce the matched listening clips from frozen SightSinger wrapper versions."""
from concurrent.futures import ThreadPoolExecutor
from scripts.eval.cantonese.audit import BASE, render, pack, blocks
from pathlib import Path
import shutil

DEST = Path('output/cantonese-round-10')
SETS = {
    'rounded': ('gwong1 gwok3 gong1 gok3 gwong1 kwong4 gwo2 go1',108),
    'checked': ('hoi1 muk6 mun4 gu2 guk1 luk6 zuk1 uk1',108),
    'contrast': ('muk6 mok6 guk1 gok3 luk6 lok6 uk1 ok3 fu1 fuk1 fung1 jyu4 mung4 mun4 muk6 muk6',100),
    'onsets': ('gwaa1 gwai1 gwat1 gwang1 gwing1 kwai1 kwaa1 kwan4 gaan1 gaai1 gwaan1 gwan1 waa1 wan1 gai1 gwaai1',108),
}

def body(sex):
    root = DEST/sex
    root.mkdir(exist_ok=True,parents=True)
    for name in ('pairs-2','harbour-1'):
        shutil.copyfile(BASE/'octaves'/sex/'scores'/(name+'.musicxml'),root/(name+'.musicxml'))
        shutil.copyfile(BASE/'takes/r8'/f'{name}-{sex}.wav',root/(name+'-r8.wav'))
    for name,(syllables,tempo) in SETS.items():
        (root/(name+'.musicxml')).write_bytes(pack(name,blocks(syllables.split(),8),tempo,sex))
    for name in [*SETS,'pairs-2','harbour-1']:
        for version in ('r8','r10'):
            out=root/f'{name}-{version}.wav'
            if not out.exists():
                render(root/(name+'.musicxml'),out,sex,version)
                print(out,flush=True)


if __name__ == '__main__':
    with ThreadPoolExecutor(2) as w:
        list(w.map(body,['male','female']))
    shutil.copyfile(Path(__file__).with_suffix(".html"), DEST / "listen.html")
