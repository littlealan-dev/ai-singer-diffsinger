"""The picture of its own file that the repair agent looks at: engraved and turned into a PDF in the sandbox."""

import importlib.util
import os
import re
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "docker/pdf-import-sandbox"
ENGRAVER = ROOT / "src/backend/pdf_import/validate/engrave.py"
SIGNS = ROOT / "tests/fixtures/pdf_import/signs_as_text.musicxml"
SVG = '<svg xmlns="http://www.w3.org/2000/svg">{}</svg>'


def _load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


picture = _load(IMAGE / "picture.py")


def test_the_sandbox_and_the_check_engrave_with_the_same_verovio():
    """The picture and the comparison are engraved apart, so the versions must match."""
    pins = re.findall(r"verovio==([\d.]+)", (IMAGE / "Dockerfile").read_text())
    assert pins == [metadata.version("verovio")] * 2


def test_a_character_without_a_font_is_named():
    fonts = [("Leipzig", picture.ranges("20 e0a0-e0a5 eca5")), ("Words", picture.ranges("20-7e e9 eca7"))]
    text = '<text>Caf\u00e9 \u4f60<tspan font-family="Leipzig">\ueca5\ueca7</tspan>\u4f60\u200b</text>'
    # U+ECA7 is in the other font, but a music sign must come from the music font.
    assert picture.without_font([SVG.format(text)], fonts) == ["\u4f60 (U+4F60)", "\ueca7 (U+ECA7)"]
    assert picture.without_font([SVG.format("<text>Caf\u00e9</text><path d='M0 0'/>")], fonts) == []


def test_long_engravings_are_cut_into_pages_between_lines():
    engrave = _load(ENGRAVER)  # on its own, as in the image: it imports nothing else of ours
    (svg,) = engrave.render(str(SIGNS), set(range(15)))
    pages = engrave.pages([svg])
    boxes = [re.search(r'definition-scale"[^>]*viewBox="0 ([\d.]+) [\d.]+ ([\d.]+)"', p).groups() for p in pages]
    assert len(pages) > 1
    at = 0.0
    for top, height in boxes:
        assert float(top) == pytest.approx(at)
        at += float(height)
    assert at == pytest.approx(float(re.search(r'definition-scale"[^>]*viewBox="0 0 [\d.]+ ([\d.]+)"', svg).group(1)))


@pytest.fixture
def in_the_image(tmp_path):
    """Runs a command in the real image, with tmp_path as its workspace."""
    if os.getenv("SIG246_DOCKER") != "1":
        pytest.skip("Set SIG246_DOCKER=1 to test the real container")
    tmp_path.chmod(0o777)
    base = ["docker", "run", "--rm", "--network", "none", "--volume", f"{tmp_path}:/workspace"]

    def run(*command):
        done = subprocess.run(
            [*base, os.getenv("PDF_IMPORT_SANDBOX_IMAGE", "sightsinger-pdf-sandbox:local"), *command],
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    return run


def test_the_image_has_this_engraver(in_the_image):
    """If this fails, build the image again: scripts/build_pdf_import_sandbox_local.sh."""
    assert in_the_image("cat", "/opt/runner/engrave.py") == ENGRAVER.read_text()
    assert in_the_image("cat", "/opt/runner/picture.py") == (IMAGE / "picture.py").read_text()


def test_no_boxes_in_the_picture(in_the_image, tmp_path):
    shutil.copy(SIGNS, tmp_path / "score.musicxml")
    out = in_the_image("python", "/opt/runner/picture.py", "score.musicxml", "check/engraved.pdf", "--lines", "0,7")
    assert picture.json.loads(out) == {"pages": 1, "no_font": []}
    # A box has no text behind it: every character must be readable in the PDF.
    text = in_the_image("pdftotext", "check/engraved.pdf", "-")
    tempo_notes = "\ueca2\ueca3\ueca5\ueca7\ueca9\uecab\uecb7"
    for sign in tempo_notes + "\ue551\uea64\uea66" + "\u266d\u2669\u266a" + "\u4f60\u3042\ud55c\u0416\u0151\u05e9":
        assert sign in text, f"U+{ord(sign):04X}"
    fonts = in_the_image("pdffonts", "check/engraved.pdf")
    assert "Leipzig" in fonts and "NotoSansCJK" in fonts


def test_a_script_without_a_font_is_reported(in_the_image, tmp_path):
    text = SIGNS.read_text(encoding="utf-8").replace("\u4f60", "\u12a0")  # Ethiopic
    (tmp_path / "score.musicxml").write_text(text, encoding="utf-8")
    out = in_the_image("python", "/opt/runner/picture.py", "score.musicxml", "check/engraved.pdf")
    assert picture.json.loads(out)["no_font"] == ["\u12a0 (U+12A0)"]
