"""Select inclusive ranges in draft order, retaining original PDF coordinates."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from lxml import etree

from .validate.pdfgate import pdf_layout


# MusicXML attributes order. Divisions and staff count are needed to interpret
# the notes even if they were last declared on a discarded page.
_ORDER = ("footnote", "level", "divisions", "key", "time", "staves", "part-symbol", "instruments", "clef")
_CARRY = {"divisions", "key", "time", "staves", "clef"}


def _key(el):
    return el.tag, el.get("number", "1" if el.tag == "clef" else "")


def _restore(measure, state):
    attrs = None
    present = set()
    for child in measure:
        if child.tag in ("note", "backup", "forward"):
            break
        if child.tag == "attributes":
            if attrs is None:
                attrs = child
            present.update(_key(el) for el in child)
    for key, value in state.items():
        tag, number = key
        if key in present or (number and (tag, "") in present):
            continue
        if attrs is None:
            attrs = etree.Element("attributes")
            position = 0
            while position < len(measure) and measure[position].tag in ("print", "barline"):
                position += 1
            measure.insert(position, attrs)
        position = next(
            (
                i
                for i, el in enumerate(attrs)
                if el.tag not in _ORDER or _ORDER.index(el.tag) > _ORDER.index(tag)
            ),
            len(attrs),
        )
        attrs.insert(position, deepcopy(value))


def _chosen(bar_ranges, count):
    indices = set()
    for start, stop in bar_ranges:
        if not 1 <= start <= stop <= count:
            raise ValueError("Bar ranges must be within the draft")
        indices.update(range(start, stop + 1))
    if not indices:
        raise ValueError("Select at least one bar")
    return indices


@dataclass(frozen=True)
class ChosenPart:
    """The part of a score to repair. `bars` are the printed numbers, `measures` the places in the draft."""

    bars: str
    measures: str
    count: int
    most: int  # the bars it can have: the first reading may have missed some that the PDF has
    whole: int  # the bars of the whole score, in the draft or in the PDF, whichever is fewer

    def refusal(self, xml: bytes) -> str | None:
        """Why a file is refused: it still holds the whole score. A file that doesn't open is the check's to report."""
        try:
            root = etree.fromstring(xml, etree.XMLParser(resolve_entities=False))
        except etree.XMLSyntaxError:
            return None
        count = max((len(part.findall("measure")) for part in root.findall("part")), default=0)
        if count < self.whole or count <= self.most:
            return None
        return f"This file has {count} bars. The task is bars {self.bars}: {self.count} bars."


def _listed(ranges) -> str:
    """23–33, 40 and 57–67."""
    items = [str(first) if first == last else f"{first}–{last}" for first, last in ranges]
    return " and ".join(filter(None, [", ".join(items[:-1]), items[-1]]))


def chosen_part(
    draft_xml: str, facts_full: dict, line_up: dict[int, int | None], bar_ranges: list[tuple[int, int]]
) -> ChosenPart | None:
    """None when every bar is chosen."""
    root = etree.fromstring(draft_xml.encode("utf-8"), etree.XMLParser(resolve_entities=False))
    measures = max((part.findall("measure") for part in root.findall("part")), key=len)
    chosen = _chosen(bar_ranges, len(measures))
    if len(chosen) == len(measures):
        return None
    numbers = [measure.get("number") for measure in measures]
    mapping = {int(k): v for k, v in line_up.items()}
    layout, _ = pdf_layout(facts_full)
    pdf_count = sum(len(system["bars"]) for system in layout)
    return ChosenPart(
        bars=_listed([(numbers[first - 1], numbers[last - 1]) for first, last in bar_ranges]),
        measures=_listed(bar_ranges),
        count=len(chosen),
        most=max(len(chosen), len(_pdf_bars(mapping, chosen, pdf_count))),
        whole=min(len(measures), pdf_count),
    )


def trim_to_bars(draft_xml: str, bar_ranges: list[tuple[int, int]]) -> str:
    root = etree.fromstring(draft_xml.encode("utf-8"), etree.XMLParser(resolve_entities=False))
    parts = root.findall("part")
    count = max(len(part.findall("measure")) for part in parts)
    chosen = _chosen(bar_ranges, count)
    if len(chosen) == count:
        return draft_xml
    starts = {start for start, _ in bar_ranges}
    for part in parts:
        state = {}
        for index, measure in enumerate(part.findall("measure"), 1):
            if index in starts:
                _restore(measure, state)
            for attrs in measure.findall("attributes"):
                for el in attrs:
                    if el.tag not in _CARRY:
                        continue
                    tag, number = _key(el)
                    if not number:
                        # A new signature for all staves replaces staff-specific ones.
                        state = {k: v for k, v in state.items() if k[0] != tag}
                    state[tag, number] = el
            if index not in chosen:
                part.remove(measure)
    # The score preview draws no file without this line.
    return '<?xml version="1.0"?>\n' + etree.tostring(root, encoding="unicode")


def _center(kind, item):
    if kind in ("glyphs", "words"):
        return (item[1] + item[2]) / 2, item[3]
    if kind == "vlines":
        return item[0], (item[1] + item[2]) / 2
    if kind == "hlines":
        return (item[0] + item[1]) / 2, item[2]
    if kind == "beams":
        return (item[0] + item[1]) / 2, (item[2] + item[3]) / 2
    return (item[0] + item[2]) / 2, (item[1] + item[3]) / 2


def _bar_at(systems, kind, item):
    x, y = _center(kind, item)
    if not systems:
        return None
    if kind == "words":
        system = next((s for s in systems if s["band"][0] <= y < s["band"][1]), None)
        if system is None:
            return None
    else:
        # The engraving check assigns signs to the nearest staff on the page.
        def distance(system):
            return min(max(st["top"] - y, y - st["bottom"], 0) for st in system["staves"])

        system = min(systems, key=distance)
    for index, (left, right) in enumerate(system["bars"]):
        if left <= x < right:
            return system["first"] + index
    if kind != "words" and system["bars"]:
        # Opening signatures can precede the first barline. The final
        # barline itself belongs with the last bar.
        return system["first"] + (0 if x < system["bars"][0][0] else len(system["bars"]) - 1)
    return None


def missing_bars(mapping: dict[int, int | None], pdf_count: int):
    """Yield (PDF index, draft anchor, before anchor) for each missing measure.

    Leading omissions belong to the first matched measure. All other gaps
    belong to the preceding match, even across extra draft measures.
    """
    previous_pdf = 0
    previous_file = None
    for file_index, pdf_index in sorted(mapping.items()):
        if pdf_index is None:
            continue
        for missing in range(previous_pdf + 1, pdf_index):
            yield missing, previous_file or file_index, previous_file is None
        previous_pdf, previous_file = pdf_index, file_index
    for missing in range(previous_pdf + 1, pdf_count + 1):
        yield missing, previous_file or 1, previous_file is None


def _pdf_bars(mapping: dict[int, int | None], chosen: set[int], pdf_count: int) -> set[int]:
    """The PDF's bars for the chosen bars of the draft, with those the first reading missed among them."""
    matched = {mapping[i] for i in chosen if mapping[i] is not None}
    return matched | {i for i, anchor, _ in missing_bars(mapping, pdf_count) if anchor in chosen}


def facts_for_bars(
    facts_full: dict, line_up: dict[int, int | None], bar_ranges: list[tuple[int, int]]
) -> dict:
    """Keep matched bars and exactly the insertions quoted for the selected anchors.

    The alignment includes None for every unmatched file measure. Accept
    string keys too, since the gate is persisted as JSON between calls.
    """
    mapping = {int(k): v for k, v in line_up.items()}
    chosen = _chosen(bar_ranges, len(mapping))
    if len(chosen) == len(mapping):
        return facts_full
    layout, _ = pdf_layout(facts_full)
    keep = _pdf_bars(mapping, chosen, sum(len(system["bars"]) for system in layout))

    # PDF path pieces are read separately from the original PDF at check
    # time. Preserve the nearest-staff boundary even across omitted lines.
    for upper, lower in zip(layout, layout[1:], strict=False):
        if upper["page"] == lower["page"]:
            midpoint = (upper["staves"][-1]["bottom"] + lower["staves"][0]["top"]) / 2
            upper["mark_bottom"] = lower["mark_top"] = midpoint

    selected = []
    first = 1
    for source, system in zip(facts_full["systems"], layout, strict=True):
        system["first"] = first
        spans = [span for i, span in enumerate(system["bars"], first) if i in keep]
        first += len(system["bars"])
        if spans:
            # Store explicit boundaries so disjoint runs on one line don't
            # create phantom measures when the reduced page is read again.
            selected.append(
                dict(
                    source,
                    bar_spans=spans,
                    band=system["band"],
                    mark_bounds=(system.get("mark_top"), system.get("mark_bottom")),
                    cut=len(spans) != len(system["bars"]),
                )
            )

    pages = []
    for original in facts_full["pages"]:
        systems = [s for s in layout if s["page"] == original["page"]]
        page = dict(original)
        for kind in ("glyphs", "words", "vlines", "curves", "hlines", "beams", "diagonals"):
            if kind not in original:
                continue
            page[kind] = []
            for item in original[kind]:
                bar = _bar_at(systems, kind, item)
                if bar in keep or (kind == "words" and bar is None):
                    page[kind].append(item)
        pages.append(page)
    ordered = sorted(chosen)
    starts = {start for start, _ in bar_ranges if start > 1}
    return dict(
        facts_full,
        pages=pages,
        systems=selected,
        range_starts=[i for i, bar in enumerate(ordered) if bar in starts],
    )
