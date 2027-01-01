"""Paired renders on the listening page. The blind sweeps have their own order."""
from concurrent.futures import ThreadPoolExecutor
import sys

from scripts.eval.cantonese.audit import BASE
from scripts.eval.cantonese.dual import batch, transpose


def tasks(sex, version):
    for name in ('d01', 'd03', 'd04', 'd05', 'w801', 'w802', 'w803', 'w804'):
        root = BASE / 'blind' / name
        yield transpose(root / 'trial.musicxml', sex), root / f'{version}-{sex}.wav', sex, version
    for score in sorted((BASE / 'scores').glob('*.musicxml'), key=lambda x: x.name.startswith('grid')):
        yield transpose(score, sex), BASE / 'takes' / version / f'{score.stem}-{sex}.wav', sex, version


if __name__ == '__main__':
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(batch, tasks(sex, sys.argv[1])) for sex in ('male', 'female')]
        for future in futures:
            future.result()
