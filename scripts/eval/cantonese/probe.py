"""Randomized crossover diagnostics for a single change in a frozen wrapper."""
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import secrets

from scripts.eval.cantonese.audit import BASE, bare, pack, blocks, render

POOLS = {
    'central': 'seon syun ceon cyun zeon zyun leot lyut seot syut ceot cyut zeot zyut soeng sang san sik sat saa seoi sai sin sing'.split(),
    'place': 'haak kaak haa kaa hiu kiu haau kaau hei kei ho ko hou kou hau kau hing king hin kin ham kam haai kaai'.split(),
    'join': ['si gaa','sik aa','si baa','sip aa','saa baa','saap aa','saa daa','saat aa','saak aa','saa gaa','so go','sok o','si dai','sit ai','si gu','sik wu','zi gu','zik wu','sai gaa','sai daa','si dou','sit ou','sip fu','si fu'],
    'rounded': 'kwong gong wong gwong gwai kwai wai gai kwan gwan wan gan gwut gut kwut wut go wo gwo ko kwaa gwaa waa waa'.split(),
}
def challenge(code,pool,old,new,bpm=108):
    folder=BASE / 'trials' / code
    folder.mkdir(parents=True)
    rng=secrets.SystemRandom()
    details={}
    def make(label):
        data=details[label]
        xml=folder/(label+'.musicxml')
        xml.write_bytes(pack('Diction',data['rows'],bpm,data['body']))
        render(xml,folder/(label+'.wav'),data['body'],data['recipe'])
        print(label,flush=True)
    for sex in ('male','female'):
        choices=[old,new]
        rng.shuffle(choices)
        for index,v in enumerate(choices):
            phones=POOLS[pool].copy()
            rng.shuffle(phones)
            rows=blocks(' '.join(phones).split(),8)
            label=sex[0]+str(index)
            details[label]=dict(body=sex,recipe=v,rows=rows)
    (folder/'key.json').write_text(json.dumps(details))
    with ThreadPoolExecutor(2) as w:
        list(w.map(make, details))
def judge(code,guesses):
    folder=BASE/'trials'/code
    key=json.loads((folder/'key.json').read_text())
    answers={}
    for label,entry in key.items():
        true=[bare(s) for g in entry['rows'] for s in g]
        guess=guesses[label].replace('/',' ').split()
        if len(true)!=len(guess):raise ValueError((label,len(true),len(guess)))
        answers[label]=[(a,b) for a,b in zip(true,guess) if a!=b]
    with (folder/'transcript.json').open('x') as f:json.dump(guesses,f)
    for label,errors in answers.items():
        total=len(key[label]['rows'])*8
        print(label,key[label]['recipe'],total-len(errors),'/',total,' '.join(a+'→'+b for a,b in errors))
if __name__=='__main__':challenge(*sys.argv[1:])
