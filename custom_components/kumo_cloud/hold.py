"""When a second heat/cool setpoint command may follow the first. No HA imports.

In heat/cool the adapter seems to apply a setpoint command a second time, seconds to
more than a minute after it was sent. A different command sent in between can then be
overwritten, and the unit ends on the first one's values. So the second command waits
until the unit reports the first one's setpoints late enough to be more than the
command's echo, or until a cap.

This is the rule tested on live units: 0 of 32 pairs were lost behind it, against 3 of
12 sent 20 s apart the same day. Change it only with new measurements:
https://github.com/smack000/comfort_HA/blob/main/docs/cloud-behavior.md
A release does not prove that the second command stays. settle.py checks that.
"""

from __future__ import annotations

import statistics
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

from .settle import AUTO_STAGES, SETPOINTS, _number, _same, commanded_mode

# A report on the first command's setpoints dated this long after the send ends the
# hold. An earlier one is the command's echo: the latest echo seen was dated 11.3 s
# after it, the earliest late report 23.0 s. Half a second for the clock estimate.
MATCH_MIN = 15.5
# Without such a report: the hold ends here, or at CAP_OFF if the newest report shows
# other setpoints.
CAP = 110.0
CAP_OFF = 120.0
# Reads while a command is held: from this long after the send, this far apart.
READ_FROM = 20.0
READ_EVERY = 5.0
READ_TIMEOUT = 10.0
# How long after a send a report may bring an older setpoint back.
STALE_FOR = 180.0
# Two clocks: a stamp this far before the send, or ahead of the read, is not usable.
CLOCK_SLACK = 1.0

# The cloud's clock against ours. A sample from a quick answer is within about 1.5 s
# of the truth. One further off than this means a clock was set.
CLOCK_MIN_SAMPLES = 3
CLOCK_JUMP = 2.0

DETECTOR = "detector"
CAPPED = "cap110"
CAPPED_OFF = "cap120"


class CloudClock:
    """The cloud's clock, estimated from the Date header of its answers."""

    def __init__(self) -> None:
        self._samples: deque[float] = deque(maxlen=50)

    def note(self, headers: Mapping[str, str], started: float) -> None:
        """Take a sample from an answer to a request sent at `started`."""
        try:
            cloud = parsedate_to_datetime(headers["Date"]).timestamp()
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        now = time.time()
        if not 0 <= now - started <= CLOCK_JUMP:
            return  # Too slow to say when the cloud wrote it.
        # Half a second for the header's whole seconds.
        sample = cloud + 0.5 - (started + now) / 2
        if (
            self._samples
            and abs(sample - statistics.median(self._samples)) > CLOCK_JUMP
        ):
            self._samples.clear()
        self._samples.append(sample)

    def now(self) -> float | None:
        """The cloud's time in epoch seconds, None until it is known."""
        if len(self._samples) < CLOCK_MIN_SAMPLES:
            return None
        return time.time() + statistics.median(self._samples)


@dataclass(eq=False)
class Hold:
    """One accepted setpoint command (X), and what the reads after it showed."""

    # Both setpoints the unit was told to have; one that is not known is missing,
    # and then no report matches.
    target: dict[str, float]
    sent: float  # The monotonic clock when the cloud took it.
    # The same moment by the cloud's clock (epoch seconds), so that a report's stamp
    # is compared with it directly. None if that clock was not known: then no report
    # matches, and the cap decides.
    sent_cloud: float | None = None
    # The record's updatedAt before the send; only a newer one is a report.
    newest: datetime | None = None
    # Setpoints from before the send that a late report may bring back, per key,
    # each with the moment until which it may.
    stale: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    # Started again by a fan or vane command close behind the setpoints. Once only:
    # a run of them must not keep what waits from going out.
    restarted: bool = False
    matched: bool = False
    off_target: bool = False
    # Whether the cloud took it is not known. It is waited for all the same, but
    # what it asked for is not what the unit was told to have.
    uncertain: bool = False
    # Then: the last command it is known to have taken.
    accepted: Hold | None = None
    # Setpoints from longer ago that a late report can still bring back for a moment.
    older: dict[str, list[float]] = field(default_factory=dict)
    # A read failed: no more reads, the cap decides.
    read_failed: bool = False
    # Setpoints the unit was judged to have undone while resends are off: from then
    # on they show as reported (`overlay`). Display only: the release is unchanged.
    unshown: set[str] = field(default_factory=set)

    def feed(
        self,
        record: Any,
        updated_at: datetime | None,
        received: float | None,
    ) -> str:
        """Take a raw record from a read. Returns what it was, for the log.

        `received` is the cloud's time when it was read, None if not known.
        """
        if not isinstance(record, dict) or updated_at is None:
            return "no stamp"
        dated = updated_at.timestamp()
        if received is not None and dated > received + CLOCK_SLACK:
            # Not kept as the newest: it would hide every report after it.
            return "ahead of the read"
        if self.newest is None:
            # Nothing to be newer than: this one is the baseline.
            self.newest = updated_at
            return "baseline"
        if updated_at <= self.newest:
            return "no news"
        self.newest = updated_at
        if (
            record.get("connected") is not True
            or record.get("power") != 1
            or record.get("operationMode") not in AUTO_STAGES
        ):
            return "unusable"
        since = None if self.sent_cloud is None else dated - self.sent_cloud
        if since is not None and since < -CLOCK_SLACK:
            return "before the send"
        if not self.shows(record):
            self.off_target, self.matched = True, False
            return "off target"
        if isinstance(record.get("realValues"), dict) and record["realValues"]:
            return "still pending"
        if since is None or received is None:
            return "no clock"
        if since < MATCH_MIN:
            return "echo"
        self.matched, self.off_target = True, False
        return "match"

    def decide(self, now: float) -> str | None:
        """Why the next command may go now, or None: not yet."""
        elapsed = now - self.sent
        if self.matched:
            return DETECTOR
        if elapsed >= CAP_OFF:
            return CAPPED_OFF
        if elapsed >= CAP and not self.off_target:
            return CAPPED
        return None

    def deadline(self) -> float:
        """When the hold ends if no report ends it."""
        return self.sent + (CAP_OFF if self.off_target else CAP)

    def shows(self, values: dict[str, Any]) -> bool:
        """Whether both setpoints in `values` are the ones sent."""
        return all(
            key in self.target
            and _number(values.get(key))
            and _same(values[key], self.target[key])
            for key in SETPOINTS
        )

    def add_stale(
        self, values: dict[str, Any] | None, until: float | None = None
    ) -> None:
        until = self.sent + STALE_FOR if until is None else until
        for key in SETPOINTS:
            value = (values or {}).get(key)
            if not _number(value) or key not in self.target or until <= self.sent:
                continue
            known = self.stale.setdefault(key, [])
            if not any(
                _same(value, v) for v in (self.target[key], *(v for v, _ in known))
            ):
                known.append((float(value), until))

    def follow(self, before: Hold) -> None:
        """Take over what may still come back from the command before this one."""
        if self.uncertain:
            self.accepted = before.accepted if before.uncertain else before
        self.older = before.older
        self.add_stale(before.target, before.sent + STALE_FOR)
        for key, values in before.stale.items():
            for value, until in values:
                self.add_stale({key: value}, until)

    def overlay(
        self,
        record: dict[str, Any],
        busy: set[str],
        now: float,
        older: bool = False,
    ) -> None:
        """Show the setpoint sent over one a late report brought back.

        A key to keep takes its value from the record when a request is built: it
        must not be an older command's. Any other value is someone else's change
        and stays. Not for keys a pending command sets (`busy`). `older`: over
        setpoints from longer ago too.
        """
        if self.uncertain:
            if self.accepted:
                self.accepted.overlay(record, busy, now, older)
            return
        if commanded_mode(record) != "auto":
            return
        for key, target in self.target.items():
            if key in self.unshown:
                continue
            value = record.get(key)
            known = [v for v, until in self.stale.get(key, []) if now < until]
            if older and now < self.sent + STALE_FOR:
                known += self.older.get(key, [])
            if (
                key not in busy
                and _number(value)
                and any(_same(value, v) for v in known)
            ):
                record[key] = target

    def describe(self, now: float) -> dict[str, Any]:
        """For diagnostics."""
        return {
            "target": dict(self.target),
            "older_values": {
                key: [v for v, _ in values] for key, values in self.stale.items()
            },
            "seconds_since_send": round(now - self.sent, 1),
            "newest_report": self.newest.isoformat() if self.newest else None,
            "matched": self.matched,
            "off_target": self.off_target,
            "read_failed": self.read_failed,
        }
