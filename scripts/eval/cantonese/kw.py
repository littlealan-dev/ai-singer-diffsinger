"""Compare Cantonese kw against gw. Match pitch within each trial."""
from pathlib import Path
from xml.etree import ElementTree as ET
from scripts.eval.cantonese import checks
from scripts.eval.cantonese.audit import pack, BASE
import sys


def level(label,groups,bpm,body):
    root=ET.fromstring(pack(label,groups,bpm,body))
    for step in root.findall('.//pitch/step'):
        step.text='E'
    return ET.tostring(root,encoding='utf-8',xml_declaration=True)


if __name__ == '__main__':
    checks.pack=level
    checks.audition(sys.argv[1],sys.argv[2],sys.argv[3],int(sys.argv[4]),True)
