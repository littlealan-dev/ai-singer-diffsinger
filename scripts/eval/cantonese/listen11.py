"""Offline, matched demos for the Cantonese aspirated velar."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
from scripts.eval.cantonese.audit import pack, render
from scripts.eval.cantonese.kw import level

DEST = Path('output/cantonese-round-11')
EXERCISES = [
    ('light', level, 100, ['光狂光狂光狂光狂']),
    ('rising',pack,108,['光國江角光狂果歌']),
    ('more',level,112,['歸虧瓜誇軍群光狂']),
    ('wind',pack,108,['狂風過後見陽光','強光照亮了曠野']),
    ('fast',pack,148,['風光狂風光芒狂奔']),
]


def body(sex):
    root=DEST/sex
    root.mkdir(parents=True,exist_ok=True)
    for name,make,bpm,lines in EXERCISES:
        score=root/f'{name}.musicxml'
        score.write_bytes(make(name,lines,bpm,sex))
        for v in ('r10','r11'):
            out=root/f'{name}-{v}.wav'
            if not out.exists():
                render(score,out,sex,v)
                print(out,flush=True)


if __name__=='__main__':
    with ThreadPoolExecutor(2) as w:
        list(w.map(body,['female','male']))
    shutil.copyfile(Path(__file__).with_suffix('.html'),DEST/'listen.html')
