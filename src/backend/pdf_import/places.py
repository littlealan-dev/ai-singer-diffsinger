"""Where the draft's bars and staves are on the PDF's own pages, from the reader's boxes."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from pydantic import BaseModel

from src.musicxml.full_score import FullScore

from .fermata import Box, FermataReview, StaffBar

logger = logging.getLogger(__name__)


class Staff(BaseModel):
    partId: str
    partName: str
    staff: int
    staffCount: int


@dataclass
class Place:
    """One bar as printed: a box for each staff that its line shows. A long rest is one place for several bars."""

    page: int  # from 1
    line: int  # its line of music, counted through the PDF
    number: str
    boxes: list[StaffBar] = field(default_factory=list)


def places(review: FermataReview) -> list[Place]:
    # A place's horizontal extent repeats across the staves, and the next line starts back at the left margin.
    found = []
    line = -1
    for page in review.pages:
        last = None
        for box in page.bars:
            extent = (box.number, box.bbox[0], box.bbox[2])
            if extent != last:
                if last is None or extent[1] < last[2] - 0.5:
                    line += 1
                found.append(Place(page.page, line, box.number))
                last = extent
            found[-1].boxes.append(box)
    return found


def score_staves(score: FullScore) -> list[Staff]:
    return [
        Staff(partId=part["id"], partName=part["name"], staff=num, staffCount=part["staves"])
        for part in score.parts
        for num in range(1, part["staves"] + 1)
    ]


def staff_names(score: FullScore, found: list[Place]) -> dict[str, Staff]:
    """The staff each of the reader's labels means."""
    staves = score_staves(score)
    parts = {part["id"]: part for part in score.parts}
    names = {}
    for staff in staves:
        part = parts[staff.partId]
        for name in (part["id"], part["name"], part["abbreviation"]):
            if name:
                names.setdefault(name, staff)
                names[f"{name}.{staff.staff}"] = staff
    # Labels can differ from the MusicXML's names. Infer the unknown ones from the vertical order of a full line.
    for place in found:
        if len(place.boxes) == len(staves):
            for box, staff in zip(sorted(place.boxes, key=lambda b: b.bbox[1]), staves, strict=True):
                names.setdefault(box.staff, staff)
    return names


def bar_places(score: FullScore, found: list[Place]) -> list[int]:
    """The place of each of the draft's bars, in score order. Both are in reading order."""
    count = len(score.measures)
    if len(found) == count:
        return list(range(count))
    # A long rest's place has its first bar's number: the bars up to the next place's number belong to it.
    out = []
    at = 0
    for measure in score.measures:
        if out and at + 1 < len(found) and found[at + 1].number == measure["number"]:
            at += 1
        out.append(at)
    if at != len(found) - 1:
        logger.warning("pdf_import_places_unmatched bars=%d places=%d", count, len(found))
        return [min(i, len(found) - 1) for i in range(count)]
    return out


def _shared(a: Box, b: Box) -> float:
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def occurrence(candidates: list[int], printed: dict[int, Place], page: int, spot: list[Box]) -> int | None:
    """Measure labels can restart, even on one page. Never guess between equally plausible bars."""
    here = [i for i in candidates if printed[i].page == page]
    if len(here) <= 1:
        return here[0] if here else None
    overlaps = {
        i: sum(_shared(area, box.bbox) for area in spot for box in printed[i].boxes)
        for i in here
    }
    best = max(overlaps.values())
    matches = [i for i in here if overlaps[i] == best]
    return matches[0] if len(matches) == 1 else None


def doubtful_staves(line: list[Place], names: dict[str, Staff], spot: list[Box]) -> list[Staff]:
    """The staves the reader's boxes are on, limited to the identified system."""
    boxes = [box for place in line for box in place.boxes]
    staves = {}
    for area in spot:
        box = max(boxes, key=lambda b: _shared(area, b.bbox), default=None)
        if box and _shared(area, box.bbox) and box.staff in names:
            staff = names[box.staff]
            staves[staff.partId, staff.staff] = staff
    return list(staves.values())


def mapped_boxes(place: Place, names: dict[str, Staff]) -> Iterator[tuple[StaffBar, Staff]]:
    """Only a box the picker can draw can incur a circle charge."""
    for box in place.boxes:
        if box.staff in names:
            yield box, names[box.staff]


def staff_bars(score: FullScore, review: FermataReview) -> list[int]:
    """How many staves the PDF shows in each of the draft's bars, in score order."""
    found = places(review)
    return [len(found[place].boxes) for place in bar_places(score, found)]


def page_map(score: FullScore, review: FermataReview) -> dict:
    """The PDF's pages, with each bar's box on every staff they show: what the page picker draws circles from."""
    found = places(review)
    names = staff_names(score, found)
    order = {(s.partId, s.staff): i for i, s in enumerate(score_staves(score), 1)}
    bars = defaultdict(list)
    for bar, place in enumerate(bar_places(score, found), 1):
        bars[place].append(bar)
    pages = {
        p.page: dict(page=p.page, width=p.width_pt, height=p.height_pt, bars=[]) for p in review.pages
    }
    for i, place in enumerate(found):
        for k, bar in enumerate(bars[i]):
            cells = []
            for box, staff in mapped_boxes(place, names):
                left, top, right, bottom = box.bbox
                width = (right - left) / len(bars[i])  # a long rest's bars share its width
                cells.append(
                    dict(
                        staff=order[staff.partId, staff.staff],
                        x=round(left + k * width, 1),
                        y=round(top, 1),
                        w=round(width, 1),
                        h=round(bottom - top, 1),
                    )
                )
            label = score.measures[bar - 1]["number"]
            pages[place.page]["bars"].append(dict(bar=bar, label=label, line=place.line, staves=cells))
    return dict(pages=list(pages.values()))
