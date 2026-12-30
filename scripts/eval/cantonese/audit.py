"""Original MusicXML etudes, dry renders and write-once auditory trials.

Run from the project root. The blind key stays on disk until a guess is saved.
No audio recognition, conversion, tuning of waveforms or network access.
"""
import argparse
import hashlib
import json
from pathlib import Path
import random
import re
import secrets
import subprocess
import tempfile
import wave
import xml.etree.ElementTree as ET

import numpy as np
import ToJyutping
from ToJyutping.Trie import root

from src.api.score import parse_score
from src.chimera import engine

BASE = Path('tmp/yue')
NOTES = ('C','C#','D','Eb','E','F','F#','G','Ab','A','Bb','B')
LINES = [
    '白鴿飛過大橋', '婆婆推開木門', '今日一齊出發', '搭船過海睇花',
    '高山飄雪落石', '金魚游到水邊', '收起雨傘等車', '窗邊聽見雀仔',
    '藍天白雲好靚', '月亮照住我哋', '唔該幫我買餸', '五點食碗牛腩麵',
    '我想飲杯熱茶', '春風吹醒小城', '阿媽煮飯切菜', '大家唱首新歌',
]
PAIRS = [
    '巴扒打他家卡渣叉瓜誇', '男藍牙鴉泥梨我禾唔五',
    '街雞包兜交溝山身三心', '深新生尖煎精金斤更燈',
    '汁質則十實石立栗力', '分婚書輸雪說先酸旋',
    '紙子次此四試思絲詩', '雨丸願遠月越樹醉追',
    '高歌姑居腳角羊楊窗光', '甘急跟吉根骨光國古谷'
]
def dictionary(node=root, prefix=''):
    for entry in node.v or ():
        yield prefix, [entry] if hasattr(entry,'rhyme') else list(entry)
    for k,v in node.items():
        yield from dictionary(v, prefix+k)

def bare(s):
    return re.sub('[1-6]', '', s.lower())

def pack(label, groups, bpm=108, singer='male'):
    # One measure per phrase. A short written rest separates blind items.
    doc=ET.Element('score-partwise',version='4.0')
    def add(parent,tag,s=None,**attrs):
        child=ET.SubElement(parent,tag,**attrs)
        if s is not None: child.text=str(s)
        return child
    add(add(doc,'work'),'work-title','海風 / '+label)
    add(add(add(doc,'part-list'),'score-part',id='P1'),'part-name','Voice')
    part=add(doc,'part',id='P1')
    prev=None
    for i,group in enumerate(groups):
        m=add(part,'measure',number=str(i+1))
        attr=add(m,'attributes')
        if i==0: add(attr,'divisions',2)
        if len(group)!=prev:
            time=add(attr,'time')
            add(time,'beats',len(group)+1)
            add(time,'beat-type',4)
        prev=len(group)
        if i==0:
            clef=add(attr,'clef')
            add(clef,'sign','G' if singer=='female' else 'F')
            add(clef,'line',2 if singer=='female' else 4)
            direct=add(m,'direction')
            met=add(add(direct,'direction-type'),'metronome')
            add(met,'beat-unit','quarter')
            add(met,'per-minute',bpm)
            add(direct,'sound',tempo=str(bpm))
        for j,sy in enumerate([*group,None]):
            n=add(m,'note')
            if sy is None:
                add(n,'rest')
            else:
                midi=(60 if singer=='female' else 48)+[(0,2,4,7,5,4,2,0),(4,2,0,2,5,7,4,2),(2,5,4,2,0,4,2,0)][i%3][j%8]
                pitch=add(n,'pitch')
                add(pitch,'step',NOTES[midi%12])
                add(pitch,'octave',midi//12-1)
            add(n,'duration',2)
            add(n,'type','quarter')
            if sy is not None:
                ly=add(n,'lyric',number='1')
                add(ly,'syllabic','single')
                add(ly,'text',sy)
    ET.indent(doc)
    return ET.tostring(doc,encoding='utf-8',xml_declaration=True)

def blocks(a,n):
    return [a[i:i+n] for i in range(0,len(a),n)]

def read_line(s):
    return [v for k,v in ToJyutping.get_jyutping_list(s)]

def generate():
    cases={}
    for word,items in dictionary():
        if len(items)==1 and len(word)==1:
            jp=items[0]
            syl=jp.onset+jp.rhyme
            row=[word,str(jp),jp.onset,jp.rhyme]
            if syl not in cases or (0x4e00<=ord(word)<=0x9fff and read_line(word)==[str(jp)]):
                cases[syl]=row
    out=BASE/'scores'
    out.mkdir(exist_ok=True,parents=True)
    keys=sorted(cases)
    random.Random(273).shuffle(keys)
    (out/'inventory.tsv').write_text('score\tmeasure\tnote\tcharacter\tjyutping\tonset\tfinal\n'+'\n'.join(
        f'grid-{i//72+1:02}\t{i%72//8+1}\t{i%8+1}\t'+'\t'.join(cases[k]) for i,k in enumerate(keys))+'\n')
    for i,chunk in enumerate(blocks(keys,72)):
        label=f'grid-{i+1:02}'
        (out/(label+'.musicxml')).write_bytes(pack(label,blocks([cases[k][1] for k in chunk],8),108))
    for label,groups in [('harbour-1',LINES[:8]),('harbour-2',LINES[8:]),('pairs-1',PAIRS[:5]),('pairs-2',PAIRS[5:]),('edge',[['um','up','m','ng','hm','hng','a','oet']])]:
        (out/(label+'.musicxml')).write_bytes(pack(label,groups))
    print(len(keys),'syllables',len(set(v[2] for v in cases.values())),'onsets including zero',len(set(v[3] for v in cases.values())),'attested finals')

def render(xml,path,singer,version):
    score=parse_score(xml,verse_number=1)
    args=dict(part_id=score['parts'][0]['part_id'],language='yue')
    if version=='original':
        # Baseline gets identical readings. Never let a missing dictionary become an /a/ fallback.
        notes=score['parts'][0]['notes']
        for group in blocks_by_rest(notes):
            if all(re.fullmatch('[a-z]+[1-6]?',n['lyric']) for n in group):
                for n in group: n['lyric']=bare(n['lyric'])
                continue
            jp=read_line(''.join(n['lyric'] for n in group))
            for n,reading in zip(group,jp,strict=True): n['lyric']=bare(reading)
    proj=engine.project(score,args,'alto' if singer=='female' else 'bass','written',120)
    p=BASE/version
    if version=='active': p=Path('src/chimera')
    wasm=p/'chimera_sing.wasm'
    if not wasm.exists():wasm=Path('src/chimera/wrapper/target/wasm32-unknown-unknown/release/chimera_sing.wasm')
    controls={'body':{'female':int(singer=='female'),'child':0},'vibrato':10}
    payload=dict(projection=proj,controls=controls,limit=120)
    with tempfile.TemporaryDirectory() as tmp:
        raw=Path(tmp)/'voice.f32'
        answer=json.loads(subprocess.check_output(['node',str(p/'worker.mjs'),str(wasm),str(raw)],input=json.dumps(payload).encode(),timeout=180))
        if 'error' in answer: raise RuntimeError(answer['error'])
        x=np.fromfile(raw,'<f4')
    assert len(x)==answer['render_frames'] and np.isfinite(x).all() and np.max(abs(x))>0
    path.parent.mkdir(parents=True,exist_ok=True)
    with wave.open(str(path),'wb') as f:
        f.setparams((1,2,48000,0,'NONE',''))
        f.writeframes((x*(28000/np.max(abs(x)))).astype('<i2').tobytes())

def blocks_by_rest(notes):
    group=[]
    for n in notes:
        if n.get('is_rest'):
            if group:yield group
            group=[]
        else:group.append(n)
    if group:yield group
def trial(name,singer,version,kind,bpm):
    folder=BASE/'blind'/name
    rng=secrets.SystemRandom()
    if not folder.exists():
        folder.mkdir(parents=True)
        if kind=='words':
            pool={}
            for word,seq in dictionary():
                if len(word)==len(seq)==3 and re.fullmatch('[一-龥]+',word):
                    jp=tuple(map(str,seq))
                    if read_line(word)==list(jp): pool[jp]=word
            keys=rng.sample(list(pool),6)
            words=[pool[k] for k in keys]
            readings=[list(k) for k in keys]
            groups=words
        else:
            phones=sorted(set(bare(str(x)) for w,a in dictionary() for x in a))
            if kind=='boundary':
                pairs=['si gaa','sik aa','siu baa','sip aa','saa baa','saap aa','saa daa','saat aa','saak aa','saa gaa','so go','sok o','si dai','sit ai','si gu','sik wu','zi gu','zik wu','sai gaa','sai daa','si dou','sit ou','sip fu','si fu']
                groups=[(a+' '+b).split() for a,b in blocks(rng.sample(pairs,12),2)]
            elif kind=='mixed':
                groups=[[rng.choice('san saan seon soeng sang saang sam saam soeng syun seng sing sin seng sap saap sak saak sek sat saat sik seot syut'.split()) for _ in range(5)] for _ in range(4)]
            elif kind=='length':
                groups=[[rng.choice(['saan','san','saam','sam','saang','sang','saat','sat','saak','sak','saap','sap']) for _ in range(4)] for _ in range(4)]
            elif kind=='labial':
                groups=[[rng.choice(['faa','haa','faan','haan','fan','han','fo','ho','fu','wu','fui','wui']) for _ in range(4)] for _ in range(4)]
            elif kind=='contrast':
                choices=[('baa','paa'),('daa','taa'),('gaa','kaa'),('zaa','caa'),('gwai','kwai'),('zau','cau'),('do','to'),('gou','kou'),('bei','pei'),('zi','ci')]
                groups=[[rng.choice(p) for p in rng.sample(choices,4)] for _ in range(4)]
            elif kind=='codas':
                groups=[[rng.choice(('s','j','g','d','f'))+'a'+rng.choice(['m','n','ng','p','t','k']) for _ in range(4)] for _ in range(4)]
            elif kind=='nasals':
                groups=[[rng.choice(['m','ng','am','ang','ngaa','ngaam','aam','aa']) for _ in range(4)] for _ in range(4)]
            elif kind=='glides':
                groups=[[rng.choice(['sai','saai','sau','saau','siu','seoi','sou','soi','sei','se','so','syu','sui','saa','si']) for _ in range(4)] for _ in range(4)]
            else:groups=blocks(rng.sample(phones,16),4)
            words=[' '.join(g) for g in groups]
            readings=groups
        (folder/'key.json').write_text(json.dumps([words,readings],ensure_ascii=False))
        (folder/'trial.musicxml').write_bytes(pack(name,groups,bpm,singer))
    render(folder/'trial.musicxml',folder/f'{version}-{singer}.wav',singer,version)
    print(name,singer,version,hashlib.sha256((folder/'key.json').read_bytes()).hexdigest()[:12])

def score_it(name,tag,guess,heard):
    folder=BASE/'blind'/name
    words,readings=json.loads((folder/'key.json').read_text())
    rows=guess.lower().split('/')
    if [len(a.split()) for a in rows]!=list(map(len,readings)):raise ValueError('Check transcript length')
    with (folder/f'{tag}.json').open('x') as f:json.dump(dict(guess=guess,heard=heard),f,ensure_ascii=False)
    total=right=whole=0
    for title,row,ans in zip(words,rows,readings,strict=True):
        hit=[g==bare(a) for g,a in zip(row.split(),ans,strict=True)]
        total+=len(hit);right+=sum(hit);whole+=all(hit)
        print(title,' '.join(map(bare,ans)),'←',row,' '.join('✓' if x else '×' for x in hit))
    print(f'{right}/{total} syllables, {whole}/{len(words)} groups')

def record_grid(version, first, guesses):
    rows=(BASE/'scores/inventory.tsv').read_text().splitlines()[1:]
    for i, transcript in enumerate(guesses,first):
        entries=[r.split('\t') for r in rows if r.startswith(f'grid-{i:02}\t')]
        guesses=transcript.replace('/',' ').split()
        assert len(entries)==len(guesses), (i,len(entries),len(guesses))
        wrong=[]
        with (BASE/'takes'/version/f'grid-{i:02}.tsv').open('x') as f:
            for e,s in zip(entries,guesses):
                f.write('\t'.join([*e,s])+'\n')
                if bare(e[4])!=s:wrong.append(s+'→'+bare(e[4]))
        print(i,len(entries)-len(wrong),'/',len(entries),' '.join(wrong))

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('cmd')
    p.add_argument('name',nargs='?')
    p.add_argument('--singer',default='male',choices=['male','female'])
    p.add_argument('--version',default='active')
    p.add_argument('--kind',default='words')
    p.add_argument('--bpm',type=int,default=100)
    p.add_argument('--guess')
    p.add_argument('--heard',default='')
    a=p.parse_args()
    if a.cmd=='generate': generate()
    elif a.cmd=='trial':trial(a.name,a.singer,a.version,a.kind,a.bpm)
    elif a.cmd=='score':score_it(a.name,a.version,a.guess,a.heard)
    elif a.cmd=='render':
        for xml in sorted((BASE/'scores').glob(a.name+'.musicxml')):
            render(xml,BASE/'takes'/a.version/(xml.stem+'-'+a.singer+'.wav'),a.singer,a.version)
            print(a.version,xml.stem,a.singer,flush=True)
