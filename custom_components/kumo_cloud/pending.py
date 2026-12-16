"""One pending command and how a report shows it. No Home Assistant imports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Setpoints are stored at 0.5 C steps; a report within this shows the command.
SETPOINT_TOLERANCE = 0.26
AUTO_MODES = ("auto", "autoCool", "autoHeat")

QUEUED = "queued"
IN_FLIGHT = "in_flight"
SENT = "sent"


@dataclass(eq=False)
class PendingCommand:
    """One call's commands for one unit. Compared by identity."""

    commands: dict[str, Any]
    state: str = QUEUED
    # loop.time() when the cloud accepted it (or its sender was cancelled
    # mid-send); the window runs from here. Set exactly when state becomes SENT.
    accepted_at: float = 0.0
    error: BaseException | None = None
    # The caller was cancelled while another caller's send carried this command.
    abandoned: bool = False
    # loop.time() when its window ended, None while it runs. Once set, the read
    # before it is dropped is out: it no longer sets when the unit's next window
    # ends, and only a read started after this may drop it unshown.
    window_over_at: float | None = None

    def accept(self, now: float) -> None:
        self.state = SENT
        self.accepted_at = now

    def shown_by(self, report: dict[str, Any], keys: set[str]) -> bool:
        """Whether a report shows these commands done, judged on `keys` only."""
        return all(
            _shows(report, key, value)
            for key, value in self.commands.items()
            if key in keys
        )


def _shows(report: dict[str, Any], key: str, value: Any) -> bool:
    """Whether a report shows one commanded value."""
    reported = report.get(key)
    if key == "operationMode":
        if value == "off":
            return report.get("power") == 0 or reported == "off"
        on_mode = reported in AUTO_MODES if value == "auto" else reported == value
        return on_mode and report.get("power") != 0
    if isinstance(value, (int, float)) and isinstance(reported, (int, float)):
        return not abs(float(value) - float(reported)) > SETPOINT_TOLERANCE
    return reported == value


def _own_keys(command: PendingCommand, later: list[PendingCommand]) -> set[str]:
    """The keys of a command that no later accepted command sets again.

    Only these can show in a report: a value set again later is never shown
    and may never be reported (73 F while the card was dragged on to 74 F), so
    it must not hold the commands behind it.
    """
    keys = set(command.commands)
    for newer in later:
        if newer.state == SENT:
            keys -= set(newer.commands)
    return keys
