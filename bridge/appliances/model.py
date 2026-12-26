"""One appliance as apps see it, whoever made it."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

Kind = Literal["dishwasher", "washer", "dryer", "fridge", "other"]
State = Literal["off", "ready", "scheduled", "running", "paused", "finished", "attention", "error", "unknown"]


class ApplianceError(Exception):
    """The appliance or its cloud did not do what was asked; the text is for the user."""


@dataclass
class Temperature:
    zone: str                    # "fridge", "freezer", ...
    target: float | None         # °C
    minimum: float | None = None  # with maximum: the target can be set
    maximum: float | None = None
    step: float = 1


@dataclass
class Appliance:
    id: str
    source: Literal["homeconnect", "thinq"]
    kind: Kind
    name: str
    brand: str
    model: str = ""
    online: bool = False
    state: State = "unknown"
    phase: str | None = None      # the maker's finer word for it: "Rinsing", "Drying"
    program: str | None = None
    ends_at: float | None = None  # epoch seconds
    progress: int | None = None   # percent
    door: Literal["open", "closed"] | None = None
    temperatures: list[Temperature] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)  # what can be asked of it right now
    updated: float = field(default_factory=time.time)

    def view(self) -> dict[str, Any]:
        return asdict(self)


def steady_end(previous: float | None, remaining: float | None, now: float) -> float | None:
    """When it finishes. Reports are rounded and late, so the time shown moves only when it really changed."""
    if remaining is None or remaining <= 0:
        return None
    end = now + remaining
    return previous if previous is not None and abs(previous - end) < 90 else end


def words(name: str) -> str:
    """`Eco50` -> `Eco 50`, `GlassCare` -> `Glass care`, `RINSE_HOLD` -> `Rinse hold`."""
    if "_" in name or name.isupper():
        return name.replace("_", " ").strip().capitalize()
    out = ""
    for prev, ch in zip(" " + name, name):
        if (ch.isupper() and prev.islower()) or (ch.isdigit() and prev.isalpha()):
            out += " "
        out += ch
    return out[:1].upper() + out[1:].lower()
