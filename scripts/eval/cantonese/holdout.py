"""Fresh, shuffled, dictionary-only checks of rounded onsets and checked back vowels."""
from scripts.eval.cantonese.audit import BASE, bare
from scripts.eval.cantonese.checks import audition
import secrets

def draw():
    rows = [l.split('\t') for l in (BASE/'scores/inventory.tsv').read_text().splitlines()[1:]]
    rng = secrets.SystemRandom()
    for speed,tempo in [('fast',120),('slow',96)]:
        def sample(n, pred):
            return rng.sample([bare(r[4]) for r in rows if pred(r[5],r[6])],n)
        at = sample(5, lambda i,f:i=='gw') + sample(3,lambda i,f:i=='kw')
        uk = sample(7,lambda i,f:f=='uk')
        controls = sample(9, lambda i,f:i not in ('gw','kw') and f in ('ok','ung','u','yu','ong','oek'))
        label='hold-'+speed
        # The two bodies receive the same pool but in independent, hidden orders.
        audition(label,' '.join(at+uk+controls),'r10',tempo,True)
if __name__=='__main__':
    draw()
