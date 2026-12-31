"""A bar printed over a line's end, put together again: a bar ends at a barline, not where its line ends.

The PDF reader gives the score one bar for it, so the facts from the PDF that the checks compare the
score with are given the same. The rule is the reader's own (fm-vector, longbars.rs): a line that ends
with no barline ends inside a bar, and the next line goes on with that bar up to its first barline (a line
with no barline at all is the middle of one). A line that opens with a time signature of its own starts a bar.
"""

from .pdfgate import HEAD_KIND, REST, bar_edges

ACCIDENTALS = range(0xE260, 0xE26B)
TIME_SIGNATURE = range(0xE080, 0xE090)

# each kind of shape on a page: which of its numbers go from left to right, and which from top to bottom
SHAPES = dict(
    glyphs=((1, 2), (3,)),
    vlines=((0,), (1, 2)),
    hlines=((0, 1), (2,)),
    beams=((0, 1), (2, 3, 4, 5)),
    curves=((0, 2), (1, 3, 4, 5)),
    diagonals=((0, 2), (1, 3)),
)


def _middle(item, places):
    return sum(item[i] for i in places) / len(places)


class _Line:
    """One line of music, and what is printed on it."""

    def __init__(self, systems, k, pages):
        self.page = pages[systems[k]["page"]]
        self.staves, self.left, self.right, self.edges = bar_edges(systems[k], self.page)
        self.sp = self.staves[0]["sp"]
        self.open = self.edges[-1] == self.right + self.sp  # where bar_edges ends a line with no barline there
        top, bottom = self.staves[0]["top"], self.staves[-1]["bottom"]

        def on_page(i):
            same = 0 <= i < len(systems) and systems[i]["page"] == systems[k]["page"]
            return systems[i]["staves"] if same else None

        before, after = on_page(k - 1), on_page(k + 1)
        # a sign is the nearest line's; words are the line's they are under (as in pdf_layout)
        self.signs = (
            (before[-1]["lines"][4] + top) / 2 if before else top - 8 * self.sp,
            (bottom + after[0]["lines"][0]) / 2 if after else bottom + 25 * self.sp,
        )
        self.text = (
            top - (2.5 if before else 8) * self.sp,
            after[0]["lines"][0] - 2.5 * self.sp if after else bottom + 25 * self.sp,
        )

    def glyphs(self, a, b):
        lo, hi = self.signs
        return [g for g in self.page["glyphs"] if a <= _middle(g, (1, 2)) < b and lo < g[3] < hi]

    def rows(self, k):
        """The baselines of the words under staff k, down to the next staff."""
        end = self.staves[k + 1]["top"] if k + 1 < len(self.staves) else self.text[1]
        return sorted({round(w[3]) for w in self.page["words"] if self.staves[k]["bottom"] < w[3] < end})

    def staff(self, y):
        return min(
            range(len(self.staves)),
            key=lambda k: max(self.staves[k]["top"] - y, y - self.staves[k]["bottom"], 0),
        )


def _notes(glyphs):
    return [g for g in glyphs if g[0] in HEAD_KIND or g[0] in REST]


def _start(line):
    """Where the end of the bar before begins on this line, or None when the line starts a bar."""
    glyphs = line.glyphs(line.left, line.edges[1])
    notes = _notes(glyphs)
    if not notes:
        return None
    start = min(g[1] for g in notes)
    if any(g[0] in TIME_SIGNATURE and g[1] < start for g in glyphs):
        return None
    # the first note's own accidentals stand close to it, the key signature further off
    while near := [g[1] for g in glyphs if g[0] in ACCIDENTALS and g[1] < start and start - g[2] < line.sp]:
        start = min(near)
    return start


def _move(above, below, start):
    """Moves what is printed on the lower line, from start to its first barline, to the end of the upper
    line. Returns the upper line's new right end."""
    sp, end = above.sp, below.edges[1]
    lo, hi = below.text
    words = [
        w for w in below.page["words"] if start - sp < _middle(w, (1, 2)) < end and lo <= w[3] < hi
    ]
    left = min([start, *(w[1] for w in words)])  # a syllable can begin before its note
    dx = above.right + 0.5 * sp - left

    def row(y):
        """A verse's baseline on the line above: the rows of words there are the same, in order."""
        k = max((k for k, st in enumerate(below.staves) if st["bottom"] < y), default=None)
        if k is None:
            return y + above.staves[0]["top"] - below.staves[0]["top"]
        rows, to = below.rows(k), above.rows(k)
        if round(y) in rows and len(rows) == len(to):
            return to[rows.index(round(y))]
        return y + above.staves[k]["bottom"] - below.staves[k]["bottom"]

    def barline(v):
        ends = zip(*((st["top"], st["bottom"]) for st in below.staves), strict=True)
        near = [any(abs(y - e) < 0.2 * sp for e in es) for y, es in zip(v[1:3], ends, strict=True)]
        return v[0] > end - 1.2 * sp and all(near)

    # an accidental printed again after the line's end only repeats what the bar already has
    def place(line, g):
        k = line.staff(g[3])
        return g[0], k, round((line.staves[k]["bottom"] - g[3]) / (sp / 2))

    accidentals = [g for g in above.glyphs(*above.edges[-2:]) if g[0] in ACCIDENTALS]
    given = {place(above, g) for g in accidentals}

    placed = {"words": [[w[0], w[1] + dx, w[2] + dx, row(w[3]), *w[4:]] for w in words]}
    moved = {id(w) for w in words}
    lo, hi = below.signs
    for kind, (xs, ys) in SHAPES.items():
        placed[kind] = []
        for item in below.page.get(kind, ()):
            x, y = _middle(item, xs), _middle(item, ys)
            wide = max(item[i] for i in xs) - min(item[i] for i in xs) > end - start
            if wide or not (start <= x < end and lo < y < hi) or (kind == "vlines" and barline(item)):
                continue
            moved.add(id(item))
            if kind == "glyphs" and item[0] in ACCIDENTALS and place(below, item) in given:
                continue
            k = below.staff(y)
            dy = above.staves[k]["top"] - below.staves[k]["top"]
            placed[kind].append([v + dx * (i in xs) + dy * (i in ys) for i, v in enumerate(item)])
    for kind, items in placed.items():
        if kind in below.page:
            below.page[kind] = [i for i in below.page[kind] if id(i) not in moved]
            above.page[kind] = [*above.page.get(kind, ()), *items]
    return above.right + 0.5 * sp + end - left


def join(facts):
    """The facts with each split bar whole, at the end of the line it starts on. The facts given are
    left as they are."""
    pages = {p["page"]: dict(p) for p in facts["pages"]}
    systems = list(facts["systems"])
    joined = False
    for k in range(len(systems) - 1, 0, -1):  # from the last line up: a bar can run over several
        above, below = _Line(systems, k - 1, pages), _Line(systems, k, pages)
        # (nothing but a signature after the last barline: the line ends with that barline)
        if not above.open or not _notes(above.glyphs(*above.edges[-2:])):
            continue
        start = _start(below)
        if start is None or len(above.staves) != len(below.staves):
            continue
        right = _move(above, below, start)
        systems[k - 1] = dict(
            systems[k - 1], staves=[dict(st, right=right) for st in systems[k - 1]["staves"]]
        )
        joined = True
    return dict(facts, pages=[pages[p["page"]] for p in facts["pages"]], systems=systems) if joined else facts
