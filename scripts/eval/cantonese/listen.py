"""Build the offline listening page and check every linked asset."""
import json
import wave
from scripts.eval.cantonese.audit import BASE, LINES, PAIRS, bare, blocks, read_line


def url(f):
    if not f.is_file():
        raise FileNotFoundError(f)
    if f.suffix == '.wav':
        with wave.open(str(f)) as wav:
            assert wav.getnframes() and wav.getnchannels() == 1, f
    return str(f.relative_to(BASE))


def groups(rows):
    return [(' '.join(r[3] for r in group),[r[4] for r in group],[r[7] for r in group]) for group in blocks(rows,8)]


def sources(name,demo=False):
    tracks={}
    for sex in ('female','male'):
        root=BASE/'octaves'/sex
        blind=name.startswith('d')
        xml=root/name/'trial.musicxml' if blind else root/'scores'/(name+'.musicxml')
        tracks[sex]={'score':url(xml)}
        for v in ['r8','r4']+(['original'] if demo else []):
            f=BASE/'blind'/name/f'{v}-{sex}.wav' if blind else BASE/'takes'/v/f'{name}-{sex}.wav'
            tracks[sex][v]=url(f)
    return tracks


def matched():
    cards=[]
    for name,bpm,title in [
        ('d04',98,'Everyday words · 1'),('d03',100,'Everyday words · 2'),
        ('d01',100,'Short and long vowels'),('d05',98,'Airflow and lip contact')]:
        root=BASE/'blind'/name
        lines,refs=json.loads((root/'key.json').read_text())
        cards.append([title,bpm,list(zip(lines,refs)),sources(name,True)])
    for i,lines in enumerate([LINES[:8],LINES[8:],PAIRS[:5],PAIRS[5:]]):
        name=['harbour-1','harbour-2','pairs-1','pairs-2'][i]
        title=['渡海 · Across the harbour','街市 · Market day','Initials and codas','Vowels and glides'][i]
        cards.append([title,108,[(s,read_line(s)) for s in lines],sources(name,i<2)])
    folder=BASE/'takes/r4'
    for f in sorted(folder.glob('grid-*.tsv')):
        rows=[r.split('\t') for r in f.read_text().splitlines()]
        cards.append(['Set '+f.stem[-2:],108,[g[:2] for g in groups(rows)],sources(f.stem)])
    cards.append(['Extra probes · includes um and up',108,[['','um up m ng hm hng a oet'.split()]],sources('edge')])
    assert len(cards)==20
    return cards


def sweep(sex,v):
    root=BASE/'sweeps'/v/sex if v=='r8' else BASE/('female' if sex=='female' else 'takes/r4')
    cards=[]
    count=0
    inventory=set()
    for f in sorted(root.glob('grid-*.tsv')):
        rows=[r.split('\t') for r in f.read_text().splitlines()]
        hits=sum(bare(r[4])==r[7] for r in rows)
        inventory.update(bare(r[4]) for r in rows)
        count+=hits
        audio=f.with_suffix('.wav') if v=='r8' else root/f'{f.stem}-{sex}.wav'
        xml=f.with_suffix('.musicxml') if v=='r8' or sex=='female' else BASE/'scores'/(f.stem+'.musicxml')
        cards.append([f'Set {f.stem[-2:]} · {hits} / {len(rows)}',108,groups(rows),{sex:{v:url(audio),'score':url(xml),'log':url(f)}}])
    assert len(inventory)==735 and len(cards)==11
    print(v,sex,count,'/ 735')
    return {'cards':cards,'hits':count}


def build():
    data={'matched':matched()}
    for sex in ('female','male'):
        data[sex]={v:sweep(sex,v) for v in ('r4','r8')}
    page=HTML.replace('DATA_HERE',json.dumps(data,ensure_ascii=False).replace('</','<\\/'))
    tmp=BASE/'listen.tmp.html'
    tmp.write_text(page)
    tmp.replace(BASE/'listen.html')


HTML = r"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>海風 · Cantonese listening room</title>
<style>
*{box-sizing:border-box}body{font:16px/1.5 system-ui;background:#0d2224;color:#f7f3e8;margin:auto;max-width:880px;padding:20px}
h1{font:clamp(30px,6vw,50px) Georgia,serif;margin:30px 0 10px}h2{font-size:22px;margin:0}p{color:#c3d6cf;margin:8px 0 18px}header,a{color:#82e9c9}header{letter-spacing:.15em;font-size:13px}article{background:#163132;border:1px solid #345451;border-radius:18px;margin:22px 0;padding:clamp(12px,3vw,26px)}
button,nav{font:inherit}button{color:inherit;background:#213e3d;border:1px solid #456762;border-radius:10px;padding:8px 12px;cursor:pointer;margin:3px 0}button.chosen{color:#0d2224;background:#93ebcf}button:hover{border-color:white}audio{display:block;width:100%;margin:15px 0}
.tools,nav,.phrase,.jp{display:flex;gap:12px;align-items:center}.tools,nav,.jp{flex-wrap:wrap;font-size:14px}.phrase{border-top:1px solid #345451;margin-top:10px;padding-top:10px}.phrase button{flex-shrink:0;font-size:14px}.jp{gap:4px 13px;color:#9ce5d0;align-items:start;font:15px/1.5 ui-monospace,monospace}.miss,small{color:#ffb289}small{display:block;font-size:12px}strong{font-size:20px;font-weight:500}body.hidden section{visibility:hidden}section{min-width:0}body.hidden article p{visibility:hidden}nav{position:sticky;top:0;background:#0d2224;padding:10px 0;z-index:2}input{accent-color:#93ebcf}

body.hidden section,body.hidden article p{visibility:hidden}nav{gap:6px 16px;border-bottom:1px solid #345451}div[role=group]{display:flex;gap:4px;align-items:center}nav button{padding:6px 10px}.mode{display:flex;gap:10px;flex-wrap:wrap}.stats{display:grid;gap:12px;grid-template-columns:1fr 1fr;margin:18px 0}.stats>div{padding:14px;background:#183638;border-radius:12px}.stats b{display:block;font-size:clamp(18px,4vw,24px);color:#92eccf}.stats span{color:#c3d6cf;font-size:14px}a{white-space:nowrap}article,h1{scroll-margin-top:150px}button[aria-pressed=true]{color:#0d2224;background:#93ebcf}.tag{color:#93ebcf;font-size:14px;margin-top:5px}button[data-start].chosen{background:#ffe3b7}.tools{margin-bottom:20px}body.hidden .phrase{height:76px;overflow:hidden}body.hidden .jp{display:none}
@media(max-width:480px){.tools{gap:8px}body{padding:12px}nav{gap:4px 10px}nav button{font-size:13px}.stats>div{padding:10px}.stats span{font-size:13px}.phrase{gap:8px}.phrase button{padding:8px}}
</style>
<header>SIGHTSINGER · CHIMERA ONLY · ROUND 08</header>
<h1>海風 · Cantonese</h1>
<p>Non-tonal Hong Kong Cantonese. The melody sets the pitch. Tone numbers are shown for reference. Each comparison now has both voices, singing one octave apart.</p>
<div class="stats"></div>
<p>Blind matches out of 735 tone-free dictionary readings. I listened to each voice in its own shuffle. Different neighbouring sounds can affect the scores. These are my transcriptions, without speech recognition.</p>
<div class="mode"><button id="paired">Compare takes</button><button id="blind">Scored recordings</button></div>
<nav><div role="group" aria-label="Voice"><button data-sex="female">Female</button><button data-sex="male">Male</button></div>
<div role="group" aria-label="Wrapper version"><button data-v="r8">Round 8</button><button data-v="r4">Round 4</button></div>
<label><input id="hide" type="checkbox"> Hide lyrics</label>
<div class="tools" id="jump" style="margin:0"><a href="#words">Words</a><a href="#songs">Songs</a><a href="#grid">735 syllables</a></div></nav>
<div id="intro"></div><main></main>
<script>
const data=DATA_HERE;
const $=s=>document.querySelector(s),all=s=>document.querySelectorAll(s);
let sex='female',v='r8',blind=false,current;
const title=s=>s[0].toUpperCase()+s.slice(1),version=x=>x==='original'?'Demo reader':'Round '+x.slice(1);
const esc=s=>s.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
$('.stats').innerHTML=['female','male'].map(s=>{
 const r=data[s],n=r.r8.hits;
 return '<div>'+title(s)+' · Round 8<b>'+n+' / 735</b><span>'+ (100*n/735).toFixed(1)+'% · Round 4 was '+r.r4.hits+'</span></div>'
}).join('');
function refresh(){
 for(const b of all('[data-sex]')) b.setAttribute('aria-pressed',sex===b.dataset.sex);
 for(const b of all('[data-v]')) b.setAttribute('aria-pressed',v===b.dataset.v);
 $('#paired').setAttribute('aria-pressed',!blind);$('#blind').setAttribute('aria-pressed',blind);
 $('#jump').hidden=blind;$('#jump').style.display=blind?'none':'flex';
}
function show(){
 if(current)current.pause();current=null;
 refresh();
 $('#intro').innerHTML=blind?'<p>The exact audio I transcribed, with each first guess in orange where it differed. Switching voice or round loads a different shuffle. Use Compare takes for the same notes and syllables.</p>':'<p>Switch voices or rounds during playback to compare the same moment. Round 8 adjusts eon and eot, distinguishes k from h and separates a checked ending from the next vowel. The original demo reader is available on six exercises.</p>';
 const main=$('main');main.replaceChildren();
 const cards=blind?data[sex][v].cards:data.matched;
 cards.forEach(([heading,bpm,lines,files],idx)=>{
  if(!blind){
   if(idx===0) main.insertAdjacentHTML('beforeend','<h1 id="words">Words & contrasts</h1>');
   if(idx===4) main.insertAdjacentHTML('beforeend','<h1 id="songs">Connected singing</h1><p>Original short exercises, excluded from the blind scores.</p>');
   if(idx===8) main.insertAdjacentHTML('beforeend','<h1 id="grid">All 735 syllables</h1><p>Same order for both voices and rounds. Characters illustrate possible meanings. These comparison takes are separate from the randomized audits. <a href="scores/inventory.tsv" download>Inventory</a></p>');
  }
  const c=document.createElement('article');main.append(c);
  c.innerHTML='<h2>'+esc(heading)+'</h2><div class="tag"></div><audio controls preload="none"></audio><div class="tools"><label><input type="checkbox"> Repeat selection</label><button data-start="0">Full take</button>'+(files[sex].original?'<button class="demo">Demo reader</button>':'')+'<a class="score" download>MusicXML</a><a class="wav" download>Save WAV</a>'+(blind?'<a class="log" download>Transcript</a>':'')+'</div>';
  let start=0,end=Infinity,t=0,mode=v;
  const a=c.querySelector('audio'),loop=c.querySelector('input'),demo=c.querySelector('.demo');
  for(const [line,phones,guess] of lines){
   const until=t+(phones.length+1)*60/bpm;
   const row=phones.map((p,i)=>{
    const miss=guess&&guess[i]!==p.replace(/[1-6]$/,'');
    return '<span class="'+(miss?'miss':'')+'">'+esc(p)+(miss?'<small>heard '+esc(guess[i])+'</small>':'')+'</span>'
   }).join('');
   c.insertAdjacentHTML('beforeend','<div class="phrase"><button data-start="'+t+'" data-end="'+until+'">▶ '+Math.floor(t/60)+'∶'+String(Math.floor(t%60+1e-5)).padStart(2,'0')+'</button><section><strong>'+esc(line)+'</strong><div class="jp">'+row+'</div></section></div>');
   t=until
  }
  a.onplay=()=>{if(current&&current!==a)current.pause();current=a};
  a.ontimeupdate=()=>{if(!a.paused&&a.currentTime>=end){if(loop.checked)a.currentTime=start;else a.pause()}};
  a.onended=()=>{if(loop.checked){a.currentTime=start;a.play()}};
  c.swap=(how)=>{
   if(how==='version')mode=v;
   const f=files[sex],at=a.currentTime,running=!a.paused;
   c.querySelector('.tag').textContent=title(sex)+' · '+version(mode)+' · '+bpm+' BPM';
   c.querySelector('.score').href=f.score;c.querySelector('.wav').href=f[mode];
   if(blind)c.querySelector('.log').href=f.log;
   if(demo)demo.setAttribute('aria-pressed',mode==='original');
   if(a.getAttribute('src')!==f[mode]){
    a.src=f[mode];if(at)a.currentTime=at;if(running)a.play();
   }
  };
  if(demo)demo.onclick=()=>{mode=mode==='original'?v:'original';c.swap()};
  for(const b of c.querySelectorAll('[data-start]'))b.onclick=()=>{
   start=Number(b.dataset.start);end=Number(b.dataset.end||Infinity);
   for(const x of c.querySelectorAll('[data-start]'))x.classList.toggle('chosen',x===b);
   a.currentTime=start;a.play()
  };
  c.swap()
 })
}
function update(how){if(blind)show();else{refresh();for(const c of all('article'))c.swap(how)}}
for(const b of all('[data-sex]'))b.onclick=()=>{sex=b.dataset.sex;update('voice')};
for(const b of all('[data-v]'))b.onclick=()=>{v=b.dataset.v;update('version')};
$('#hide').onchange=e=>document.body.classList.toggle('hidden',e.target.checked);
$('#paired').onclick=()=>{blind=false;show()};$('#blind').onclick=()=>{blind=true;show()};
show();
</script></html>"""


if __name__=='__main__':
    build()
