"""Repeat an exercise at each body's octave and randomize the female audit independently."""
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree as ET
import secrets
import sys
from scripts.eval.cantonese.audit import BASE, render, pack, blocks, bare


def transpose(xml, singer):
    target = BASE / 'octaves' / singer / xml.parent.name / xml.name
    target.parent.mkdir(parents=True, exist_ok=True)
    tree = ET.parse(xml)
    octave = "4" if singer == 'female' else "3"
    for pitch in tree.findall(".//pitch/octave"):
        pitch.text = octave
    tree.find(".//clef/sign").text = "G" if singer == 'female' else "F"
    tree.find(".//clef/line").text = "2" if singer == 'female' else "4"
    tree.write(target, encoding='utf-8',xml_declaration=True)
    return target


def shuffled():
    target = BASE / 'female'
    target.mkdir(exist_ok=True)
    key = target / 'inventory.tsv'
    if not key.exists():
        lines = (BASE/'scores/inventory.tsv').read_text().splitlines()
        pool = [row.split('\t')[3:] for row in lines[1:]]
        secrets.SystemRandom().shuffle(pool)
        with key.open('x') as f:
            print(lines[0],file=f)
            for i,row in enumerate(pool):
                print(f'grid-{i//72+1:02}', i%72//8+1, i%8+1, *row, sep='\t', file=f)
    phones=[row.split('\t')[4] for row in key.read_text().splitlines()[1:]]
    assert len(set(map(bare,phones))) == 735
    for i,group in enumerate(blocks(phones,72),1):
        xml=target/f'grid-{i:02}.musicxml'
        xml.write_bytes(pack(xml.stem,blocks(group,8),108,'female'))
        yield xml, target/(xml.stem+'-female.wav'), 'female', 'r4'


def matched():
    for f, sex in [('d04','male'),('d03','female'),('d01','male'),('d05','male')]:
        root=BASE/'blind'/f
        xml=transpose(root/'trial.musicxml',sex)
        for v in ('r4','original'):
            yield xml,root/f'{v}-{sex}.wav',sex,v
    for xml in sorted((BASE/'scores').glob('*.musicxml'),key=lambda x:x.name.startswith('grid')):
        for v in (['r4','original'] if 'harbour' in xml.name else ['r4']):
            yield transpose(xml,'female'),BASE/'takes'/v/(xml.stem+'-female.wav'),'female',v


def batch(tasks):
    for xml,dest,sex,version in tasks:
        if not dest.exists():
            render(xml,dest,sex,version)
            print(dest,flush=True)


if __name__ == '__main__':
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(batch,g()) for g in (shuffled,matched)]
        for future in futures:future.result()
