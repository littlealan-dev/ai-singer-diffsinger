"""Local matched listening comparisons for Cantonese. No change to the engine."""
import json
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from scripts.eval.cantonese.audit import BASE, render, pack, blocks

def audition(tag, pool, variants, bpm, shuffle=False):
    dest = BASE / 'checks' / tag
    dest.mkdir(parents=True)
    tests = {}
    rng = secrets.SystemRandom()
    for body in ('female', 'male'):
        names = variants.split()
        rng.shuffle(names)
        for idx, version in enumerate(names):
            phones = pool.split()
            if shuffle:
                rng.shuffle(phones)
            label = body[0] + str(idx)
            tests[label] = [body, version, phones]
    (dest / 'key.json').write_text(json.dumps(tests))
    def one(x):
        label,(body, version, phones) = x
        score = dest / (label + '.musicxml')
        score.write_bytes(pack('Cantonese',blocks(phones,8),bpm,body))
        render(score,dest / (label+'.wav'),body,version)
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(one,tests.items()))

if __name__=='__main__':
    audition(sys.argv[1],sys.argv[2],sys.argv[3],int(sys.argv[4]),len(sys.argv)>5)
