"""Build fresh independent first-listen tests from every dictionary reading."""
from concurrent.futures import ThreadPoolExecutor
import secrets
import sys
from scripts.eval.cantonese.audit import BASE, pack, blocks, render, bare

def sweep(version,sex):
    root=BASE/'sweeps'/version/sex
    root.mkdir(parents=True,exist_ok=True)
    key=root/'inventory.tsv'
    if not key.exists():
        lines=(BASE/'scores/inventory.tsv').read_text().splitlines()
        pool=[row.split('\t')[3:] for row in lines[1:]]
        secrets.SystemRandom().shuffle(pool)
        with key.open('x') as f:
            print(lines[0],file=f)
            for i,row in enumerate(pool):
                print(f'grid-{i//72+1:02}',i%72//8+1,i%8+1,*row,sep='\t',file=f)
    phones=[row.split('\t')[4] for row in key.read_text().splitlines()[1:]]
    assert len(set(map(bare,phones)))==len(phones)==735
    for i,group in enumerate(blocks(phones,72),1):
        label=f'grid-{i:02}'
        path=root/(label+'.wav')
        if path.exists():continue
        xml=root/(label+'.musicxml')
        xml.write_bytes(pack(label,blocks(group,8),108,sex))
        render(xml,path,sex,version)
        print(version,sex,label,flush=True)

def grade(root,first,transcripts):
    lines=(root/'inventory.tsv').read_text().splitlines()[1:]
    for i,s in enumerate(transcripts,first):
        entries=[r.split('\t') for r in lines if r.startswith(f'grid-{i:02}\t')]
        guesses=s.replace('/',' ').split()
        assert len(entries)==len(guesses), (i,len(entries),len(guesses))
        wrong=[]
        with (root/f'grid-{i:02}.tsv').open('x') as f:
            for e,sy in zip(entries,guesses,strict=True):
                print(*e,sy,file=f,sep='\t')
                if bare(e[4])!=sy:wrong.append(sy+'→'+bare(e[4]))
        print(i,len(entries)-len(wrong),'/',len(entries))

if __name__=='__main__':
    with ThreadPoolExecutor(2) as t:
        jobs=[t.submit(sweep,sys.argv[1],s) for s in ('male','female')]
        for j in jobs:j.result()