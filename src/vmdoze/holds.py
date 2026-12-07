"""Holds keep a VM from being hibernated.

Two sources:
* file holds: ``<HOLD_DIR>/<vm name>`` or ``<HOLD_DIR>/_all`` exists. Set by a human on the
  host (``touch``); indefinite; the agent cannot clear them and vm_sleep/vm_shutdown refuse.
* tool holds: set via vm_hold for a bounded number of minutes; in memory only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from vmdoze.clock import Clock

log = logging.getLogger(__name__)

ALL_VMS_HOLD = "_all"


@dataclass(frozen=True)
class HoldStatus:
    file_hold: bool
    tool_hold_remaining_s: float | None

    @property
    def active(self) -> bool:
        return self.file_hold or self.tool_hold_remaining_s is not None

    def as_dict(self) -> dict[str, object]:
        return {
            "active": self.active,
            "file_hold": self.file_hold,
            "tool_hold_remaining_seconds": (
                None if self.tool_hold_remaining_s is None else round(self.tool_hold_remaining_s)
            ),
        }


class Holds:
    def __init__(self, hold_dir: Path, clock: Clock) -> None:
        self._dir = hold_dir
        self._clock = clock
        self._tool_until: dict[str, float] = {}

    def _file_hold(self, name: str) -> bool:
        try:
            return (self._dir / name).exists() or (self._dir / ALL_VMS_HOLD).exists()
        except OSError as exc:
            log.warning("cannot check hold files in %s: %s", self._dir, exc)
            return False

    def status(self, name: str) -> HoldStatus:
        remaining: float | None = None
        until = self._tool_until.get(name)
        if until is not None:
            left = until - self._clock.monotonic()
            if left > 0:
                remaining = left
            else:
                del self._tool_until[name]
        return HoldStatus(file_hold=self._file_hold(name), tool_hold_remaining_s=remaining)

    def set_tool_hold(self, name: str, minutes: float) -> None:
        self._tool_until[name] = self._clock.monotonic() + minutes * 60

    def clear_tool_hold(self, name: str) -> bool:
        return self._tool_until.pop(name, None) is not None
