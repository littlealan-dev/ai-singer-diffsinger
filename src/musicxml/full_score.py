"""Written-order MusicXML facts for PDF import. Durations are exact quarter-note ratios."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from lxml import etree


@dataclass
class FullScore:
    source_sha256: str
    meta: dict
    parts: list[dict]
    measures: list[dict]
    spanners: list[dict]
    schema_version: int = 1

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _meta(root):
    def creator(role):
        return root.findtext(f"identification/creator[@type='{role}']")

    credits = []
    for credit in root.findall("credit"):
        text = "".join("".join(el.itertext()) for el in credit.findall("credit-words"))
        if text:
            credits.append(
                dict(text=text, page=int(credit.get("page", 1)), kind=credit.findtext("credit-type"))
            )

    def credit_text(kind):
        return next((c["text"] for c in credits if c["kind"] == kind), None)

    return dict(
        title=root.findtext("work/work-title") or root.findtext("movement-title") or credit_text("title"),
        subtitle=credit_text("subtitle"),
        composer=creator("composer") or credit_text("composer"),
        lyricist=creator("lyricist") or creator("poet") or credit_text("lyricist"),
        arranger=creator("arranger") or credit_text("arranger"),
        rights=root.xpath("identification/rights/text()"),
        credits=credits,
    )


def _part(part, definition):
    program = definition.findtext("midi-instrument/midi-program")
    return dict(
        id=part.get("id"),
        name=definition.findtext("part-name") or part.get("id"),
        abbreviation=definition.findtext("part-abbreviation"),
        name_hidden=definition.find("part-name[@print-object='no']") is not None,
        instrument=dict(
            name=definition.findtext("score-instrument/instrument-name"),
            midi_program=int(program) if program else None,
        ),
        staves=max(
            [1, *map(int, part.xpath("measure/attributes/staves/text() | measure/note/staff/text()"))]
        ),
    )


def _facts(element):
    """Keep repeated and composite MusicXML markings, including their text."""
    return dict(
        kind=element.tag.replace("-", "_"),
        value=element.text,
        attributes=dict(element.attrib),
        children=[_facts(child) for child in element],
    )


def _attributes(attrs, part):
    by_staff = {}
    for el in attrs:
        if el.tag not in ("clef", "key", "time", "transpose"):
            continue
        staff = int(el.get("number", 1)) if el.tag == "clef" or el.get("number") else None
        item = by_staff.setdefault(staff, dict(part=part, staff=staff))
        data = {e.tag.replace("-", "_"): e.text for e in el}
        if el.tag == "time":
            data["symbol"] = el.get("symbol")
        if el.tag == "key" and data.get("fifths"):
            data["fifths"] = int(data["fifths"])
        data["hidden"] = el.get("print-object") == "no"
        data["elements"] = [_facts(child) for child in el]
        item[el.tag] = data
    return by_staff.values()


def _barline(el, part):
    repeat = el.find("repeat")
    ending = el.find("ending")
    location = el.get("location", "right")
    return dict(
        part=part,
        **{location: el.findtext("bar-style")},
        repeat=dict(direction=repeat.get("direction"), times=repeat.get("times"))
        if repeat is not None
        else None,
        ending=dict(numbers=ending.get("number"), type=ending.get("type")) if ending is not None else None,
    )


def _directions(el, part, offset, divisions):
    offset += Fraction(el.findtext("offset") or "0") / divisions
    common = dict(
        part=part,
        staff=int(el.findtext("staff") or 1),
        offset=str(offset),
        placement=el.get("placement"),
        hidden=el.get("print-object") == "no",
    )
    for mark in el.findall("direction-type/*"):
        kind = mark.tag.replace("-", "_")
        d = dict(common, kind=kind, notation=_facts(mark))
        if kind == "dynamics":
            for dynamic in mark:
                yield dict(d, kind="dynamic", value=dynamic.text or dynamic.tag)
            continue
        if kind in ("words", "rehearsal"):
            d.update(text=mark.text, style=dict(mark.attrib))
            if kind == "words" and el.find("sound[@tempo]") is not None:
                d["kind"] = "tempo_text"
        elif kind == "metronome":
            d.update(
                unit=mark.findtext("beat-unit"),
                dots=len(mark.findall("beat-unit-dot")),
                per_minute=mark.findtext("per-minute"),
            )
        elif kind in ("octave_shift", "pedal", "wedge"):
            d.update(type=mark.get("type"), id=mark.get("number", "1"))
            if kind == "octave_shift":
                d["size"] = int(mark.get("size", 8))
        yield d


def _lyric(el):
    return dict(
        verse=el.get("number", "1"),
        name=el.get("name"),
        text="".join(el.xpath("text/text()")),
        syllabic=el.findtext("syllabic"),
        extend=el.find("extend") is not None,
        elision=el.findtext("elision"),
        elements=[_facts(c) for c in el],
    )


def _event(el, part, offset, duration):
    p = el.find("pitch")
    pitch = None
    if p is not None:
        pitch = dict(
            step=p.findtext("step"),
            alter=float(p.findtext("alter") or 0),
            octave=int(p.findtext("octave")),
            accidental=el.findtext("accidental"),
        )
    ratio = el.find("time-modification")
    tied = {x.get("type") for x in el.xpath("tie | notations/tied")}

    def markings(group):
        return [_facts(x) for x in el.findall(f"notations/{group}/*")]

    return dict(
        part=part,
        staff=int(el.findtext("staff") or 1),
        voice=el.findtext("voice") or "1",
        offset=str(offset),
        duration=str(duration),
        kind="chord_member"
        if el.find("chord") is not None
        else "rest"
        if el.find("rest") is not None
        else "note",
        pitch=pitch,
        type=el.findtext("type"),
        dots=len(el.findall("dot")),
        tuplet=dict(actual=int(ratio.findtext("actual-notes")), normal=int(ratio.findtext("normal-notes")))
        if ratio is not None
        else None,
        grace=el.find("grace") is not None,
        cue=el.find("cue") is not None,
        hidden=el.get("print-object") == "no",
        tie=dict(start="start" in tied, stop="stop" in tied),
        slurs=[
            dict(number=s.get("number", "1"), type=s.get("type"), placement=s.get("placement"))
            for s in el.findall("notations/slur")
        ],
        articulations=markings("articulations"),
        ornaments=markings("ornaments"),
        fermata=el.find("notations/fermata") is not None,
        breath=el.find("notations/articulations/breath-mark") is not None,
        technical=markings("technical"),
        notehead=el.findtext("notehead"),
        stem=el.findtext("stem"),
        beams=[dict(number=b.get("number", "1"), value=b.text) for b in el.findall("beam")],
        lyrics=[_lyric(ly) for ly in el.findall("lyric")],
    )


def _spanners(measures):
    opened = {}
    for m in measures:
        for group in ("events", "directions"):
            for index, item in enumerate(m[group]):
                ref = dict(measure=m["index"], group=group, index=index)
                spans = []
                if group == "events":
                    spans.extend(("slur", s["number"], s["type"]) for s in item["slurs"])
                    if item["pitch"]:
                        p = item["pitch"]
                        key = (item["voice"], item["staff"], p["step"], p["alter"], p["octave"])
                        spans.extend(
                            ("tie", key, action) for action in ("stop", "start") if item["tie"][action]
                        )
                elif item["kind"] in ("wedge", "octave_shift"):
                    spans.append((item["kind"], (item["staff"], item["id"]), item["type"]))
                for kind, number, action in spans:
                    key = (item["part"], kind, number)
                    if action == "stop" and key in opened:
                        yield dict(kind=kind, start=opened.pop(key), stop=ref)
                    elif action in ("start", "crescendo", "diminuendo", "up", "down"):
                        opened[key] = ref


def _read_measure(m, part, measure, divisions):
    cursor = previous = Fraction(0)
    for el in m:
        if el.tag == "attributes":
            divisions = Fraction(el.findtext("divisions") or divisions)
            measure["attributes"].extend(_attributes(el, part))
        elif el.tag == "print":
            for flag in ("new-system", "new-page"):
                if el.get(flag) == "yes":
                    measure[flag.replace("-", "_")] = True
        elif el.tag == "barline":
            measure["barlines"].append(_barline(el, part))
        elif el.tag == "direction":
            measure["directions"].extend(_directions(el, part, cursor, divisions))
        elif el.tag in ("note", "forward", "backup"):
            length = Fraction(el.findtext("duration") or 0) / divisions
            if el.tag == "note":
                if el.find("chord") is None:
                    previous = cursor
                    cursor += length
                measure["events"].append(_event(el, part, previous, length))
            else:
                cursor += length if el.tag == "forward" else -length
    return divisions


def full_score_from_musicxml(path: Path) -> FullScore:
    data = Path(path).read_bytes()
    root = etree.fromstring(
        data, etree.XMLParser(resolve_entities=False, remove_comments=True, remove_pis=True)
    )
    if root.tag != "score-partwise":
        raise ValueError("Expected a partwise score")
    definitions = {p.get("id"): p for p in root.findall("part-list/score-part")}
    measures = []
    parts = []
    for part in root.findall("part"):
        pid = part.get("id")
        if not pid or pid not in definitions:
            raise ValueError("Missing part definition")
        parts.append(_part(part, definitions[pid]))
        divisions = Fraction(1)
        for i, m in enumerate(part.findall("measure"), 1):
            if i > len(measures):
                measures.append(
                    dict(
                        index=i,
                        number=m.get("number", str(i)),
                        implicit=m.get("implicit") == "yes",
                        new_system=False,
                        new_page=False,
                        attributes=[],
                        barlines=[],
                        directions=[],
                        events=[],
                    )
                )
            divisions = _read_measure(m, pid, measures[i - 1], divisions)
    if not measures:
        raise ValueError("No measures")
    return FullScore(
        hashlib.sha256(data).hexdigest(), _meta(root), parts, measures, list(_spanners(measures))
    )
