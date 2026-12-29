"""Build step: Verovio ships its music font only as a web font inside a CSS file. Save it as an ordinary one."""

import base64
import io
import re
import sys
from pathlib import Path

import verovio
from fontTools.ttLib import TTFont

css = (Path(verovio.__file__).parent / "data" / "Leipzig.css").read_text()
font = TTFont(io.BytesIO(base64.b64decode(re.search(r"base64,([A-Za-z0-9+/=]+)", css).group(1))))
font.flavor = None
font.save(sys.argv[1])
