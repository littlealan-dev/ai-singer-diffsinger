"""The Reverb setting of a Song's mix: which room, and how much of it (SIG-258).

One setting per Song and score, stored as `player.reverb`. The toolbar and the chat change it
through the same rules here. No audio library is imported, so the share service can load this.
"""

from __future__ import annotations

from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ReverbSpace = Literal["off", "studio", "concert_hall", "church", "cathedral"]
PRESET_VERSION = "v1"
DEFAULT_AMOUNT_PERCENT = 30


class ReverbSetting(BaseModel):
    """`amount_percent` is kept while the room is Off, for the next room."""
    model_config = ConfigDict(extra="ignore", frozen=True)
    space: ReverbSpace = "off"
    amount_percent: int = Field(default=DEFAULT_AMOUNT_PERCENT, ge=0, le=100, strict=True)
    preset_version: Literal["v1"] = PRESET_VERSION

    @property
    def active(self) -> bool:
        """Whether the mix sounds different from the dry one."""
        return self.space != "off" and self.amount_percent > 0

    def stored(self) -> Dict[str, Any]:
        return {"space": self.space, "amountPercent": self.amount_percent,
                "presetVersion": self.preset_version}


DRY = ReverbSetting()
# The app's default: a Song has this until its owner chooses something else, Off included.
DEFAULT_REVERB = ReverbSetting(space="studio")


class ReverbChange(BaseModel):
    """What the user asked for in the chat; what they did not name stays as it is."""
    model_config = ConfigDict(extra="forbid")
    space: Optional[ReverbSpace] = None
    amount_percent: Optional[int] = Field(default=None, ge=0, le=100, strict=True)
    amount_change: Optional[int] = Field(default=None, ge=-100, le=100, strict=True)

    @property
    def names_amount(self) -> bool:
        return self.amount_percent is not None or self.amount_change is not None


def from_stored(value: Any) -> ReverbSetting:
    """A saved setting, or the default for a Song with none or with one no longer supported."""
    if not isinstance(value, dict):
        return DEFAULT_REVERB
    try:
        return ReverbSetting(space=value.get("space"), amount_percent=value.get("amountPercent"),
                             preset_version=value.get("presetVersion"))
    except ValidationError:
        return DEFAULT_REVERB


def of_player(player: Optional[Dict[str, Any]], score_id: Optional[str]) -> ReverbSetting:
    """The setting for the open score; another score's setting does not carry over."""
    if not player or player.get("scoreId") != score_id:
        return DEFAULT_REVERB
    return from_stored(player.get("reverb"))


def changed(current: ReverbSetting, change: ReverbChange) -> Optional[ReverbSetting]:
    """The setting after a chat request, or None when the user must first name a room."""
    space = change.space or current.space
    if space == "off" and change.space is None and change.names_amount:
        return None
    amount = current.amount_percent if change.amount_percent is None else change.amount_percent
    amount = min(100, max(0, amount + (change.amount_change or 0)))
    return ReverbSetting(space=space, amount_percent=amount)
