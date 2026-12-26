"""Locations always refer to the score, independent of printed measure labels."""

from dataclasses import dataclass, field


@dataclass
class Problem:
    category: str
    bars: list[int]
    staves: list[int]
    page: int | None
    detail: str


@dataclass
class Validation:
    p0: list[Problem] = field(default_factory=list)
    p1: list[Problem] = field(default_factory=list)
    p2: list[Problem] = field(default_factory=list)
    # One-based file index -> one-based PDF index in reading order, or no match.
    line_up: dict[int, int | None] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """Only P0 fails a file. P1 can be a false alarm, so the agent's judgement stands (Alan, 2026-12-25)."""
        return not self.p0
