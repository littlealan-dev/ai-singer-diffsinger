import hashlib
import json

import pytest

from src.musicxml.full_score import full_score_from_musicxml


def test_written_score_facts(tmp_path):
    path = tmp_path / "score.xml"
    path.write_text("""<score-partwise>
      <work><work-title>Example</work-title></work>
      <identification><creator type="composer">Example Composer</creator></identification>
      <credit page="1"><credit-type>lyricist</credit-type><credit-words>Poet</credit-words></credit>
      <part-list><score-part id="P"><part-name print-object="no">Keys</part-name>
        <midi-instrument id="I"><midi-program>3</midi-program></midi-instrument>
      </score-part></part-list>
      <part id="P"><measure number="0" implicit="yes">
        <attributes><divisions>3</divisions><key><fifths>-1</fifths></key><staves>2</staves></attributes>
        <direction><direction-type><wedge type="crescendo"/></direction-type></direction>
        <note><pitch><step>D</step><octave>4</octave></pitch><duration>1</duration><tie type="start"/>
          <beam number="1">begin</beam><notations><slur type="start"/></notations>
          <lyric number="2"><syllabic>single</syllabic><text>day</text><extend/></lyric></note>
        <note><chord/><pitch><step>F</step><octave>4</octave></pitch><duration>1</duration></note>
        <direction><direction-type><words>slow</words></direction-type></direction>
        <backup><duration>1</duration></backup>
        <note print-object="no"><rest/><duration>1</duration><voice>2</voice><staff>2</staff></note>
      </measure><measure number="1">
        <print new-page="yes"/><direction><direction-type><wedge type="stop"/></direction-type></direction>
        <note><pitch><step>D</step><octave>4</octave></pitch><duration>3</duration><tie type="stop"/>
          <notations><slur type="stop"/><fermata/><articulations><breath-mark/></articulations></notations></note>
        <barline><repeat direction="backward"/></barline>
      </measure></part></score-partwise>""")
    score = full_score_from_musicxml(path)
    assert score.to_json() == full_score_from_musicxml(path).to_json()
    assert json.loads(score.to_json())["schema_version"] == 1
    assert score.source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert score.meta["title"] == "Example" and score.meta["lyricist"] == "Poet"
    assert score.meta["composer"] == "Example Composer"
    (part,) = score.parts
    assert part["name_hidden"] and part["staves"] == 2 and part["instrument"]["midi_program"] == 3
    first, last = score.measures
    assert first["number"] == "0" and first["index"] == 1 and first["implicit"]
    assert first["attributes"][0]["key"]["fifths"] == -1
    assert first["directions"][1]["offset"] == "1/3"
    note, chord, rest = first["events"]
    assert note["lyrics"][0]["verse"] == "2" and note["lyrics"][0]["extend"]
    assert note["duration"] == "1/3" and chord["kind"] == "chord_member"
    assert note["offset"] == chord["offset"] == rest["offset"] == "0"
    assert rest["hidden"] and rest["staff"] == 2
    assert last["new_page"] and last["barlines"][0]["repeat"]["direction"] == "backward"
    assert last["events"][0]["fermata"] and last["events"][0]["breath"]
    assert {s["kind"] for s in score.spanners} == {"tie", "slur", "wedge"}
    assert all(s["start"]["measure"] == 1 and s["stop"]["measure"] == 2 for s in score.spanners)


def test_empty_score_is_unreadable(tmp_path):
    path = tmp_path / "empty.xml"
    path.write_text("<score-partwise/>")
    with pytest.raises(ValueError, match="No measures"):
        full_score_from_musicxml(path)
