"""Catch a heat/cool command the adapter dropped or undid. No Home Assistant imports.

In heat/cool the adapter keeps its own copy of the two setpoints. After a command
it can send a late report with setpoints from before it. Usually the next report
corrects that, but sometimes the stale one is the last and the unit stays on the
old values. A stale report moves updatedAt like any other, so nothing in it marks it
as stale. Only reading the unit once its reports have settled can catch it.
Measurements: https://github.com/smack000/comfort_HA/blob/main/docs/cloud-behavior.md

A UnitCheck follows one unit from a command with explicit setpoints until a read
well after the last send shows them, or shows something else:

- a setpoint back on a value from before (held before the first send, sent and then
  replaced, or the unit's last heat/cool one) is lost, and is sent again, a limited
  number of times;
- any other value was set elsewhere. That key leaves the check.

The same late application can undo a mode command, off included: the unit turns
itself back on in cool. A mode command close behind a heat/cool one is therefore
read once that is no longer possible, and sent again once if it was undone. So is
heat/cool sent to a unit in another mode or off: the unit can fall back out of it, or
the cloud can drop the command before the unit gets it.

Any other mode command is read once for that last case alone (`copy_only`).

Meanwhile the entities keep showing what was sent (`cover`).

Limit: someone who sets a unit back to a value sent in the last minutes looks
exactly like a lost command and is overridden. No field separates the two.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

SETPOINTS = ("spHeat", "spCool")
# Setpoints move in 0.5 °C steps. Closer than this is the same one.
SETPOINT_TOLERANCE = 0.26

# Read the unit this long after the last accepted send. The latest stale report
# seen came 107 s after one.
CHECK_DELAY = 180
# A busy unit (a command waiting or out): look again.
BUSY_DELAY = 30
# A read that failed or showed no report newer than the send: try again.
RETRY_DELAY = 60
MAX_RETRIES = 2
# A read that takes longer counts as failed.
READ_TIMEOUT = 30
MAX_RESENDS = 2
# A check ends this long after it started, whatever happened.
DEADLINE = 15 * 60
# Values kept per key that a stale report may bring back.
MAX_STALE = 6
AUTO_STAGES = ("autoHeat", "autoCool")
_MODES = ("off", "auto", "heat", "cool", "dry", "vent")
# How long after a heat_cool command it may still undo a mode command: the latest
# late application seen came 107 s after its send.
LATE_WINDOW = 120
# A mode command is read this long after the last late application can have come,
# and not sooner after the command itself.
MODE_MARGIN = 5
MODE_DELAY_MIN = 30
# The cloud takes a mode command that the unit never got out of the record 145-151 s
# after it (seen once). Read soon after that: an idle unit reports about once a minute,
# and a newer report hides what happened.
COPY_DELAY = 160
# After a turn-on the unit's next report can still say off: 0.5-4.5 s after it in 28 of
# 156 (2026-12-22 and 12-25), and 5 s later the unit reported heat/cool. A missed push
# is made up for by the read 20 s after a send.
STILL_OFF = 30

OK = "ok"
LOST = "lost"
WAIT = "wait"
END = "end"


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same(a: float, b: float) -> bool:
    return not abs(float(a) - float(b)) > SETPOINT_TOLERANCE


def commanded_mode(record: dict[str, Any]) -> str | None:
    """The operationMode that would put a unit in the state a record shows."""
    if record.get("power") is None:
        return None
    if record["power"] == 0:
        return "off"
    mode = record.get("operationMode")
    if mode in AUTO_STAGES:
        return "auto"
    return mode if mode in _MODES else None


def setpoints(record: dict[str, Any]) -> dict[str, Any]:
    """The record's setpoints that are numbers."""
    return {key: record[key] for key in SETPOINTS if _number(record.get(key))}


@dataclass
class Verdict:
    result: str
    # Keys found on a third value: they left the check.
    foreign: dict[str, Any] = field(default_factory=dict)
    # Keys found back on a stale value, with that value.
    lost: dict[str, Any] = field(default_factory=dict)
    # Keys found on their target.
    ok: set[str] = field(default_factory=set)
    # The mode a repair sends along; None in heat_cool, where only setpoints go.
    mode: str | None = None
    # Waiting because the record is still the cloud's copy of the mode command.
    copy: bool = False

    def payload(self, target: dict[str, float]) -> dict[str, Any]:
        """What a repair sends: the targets of keys seen lost or right, never
        a key seen elsewhere or not seen (another controller may hold it)."""
        found = {
            k: value for k, value in target.items() if k in self.lost or k in self.ok
        }
        return found if self.mode is None else {"operationMode": self.mode, **found}


@dataclass(eq=False)
class UnitCheck:
    """One unit's check. Compared by identity: a newer check is another object."""

    started: float
    target: dict[str, float] = field(default_factory=dict)
    stale: dict[str, list[float]] = field(default_factory=dict)
    # The record's updatedAt when the newest send went out; a report must be
    # newer than this to say anything about the unit.
    report_stamp: datetime | None = None
    generation: int = 0
    resends: int = 0
    retries: int = 0
    # Bumped each time the check's timer is armed: a read started before is
    # not this check's to judge any more.
    arm: int = 0
    # The mode sent close behind a heat_cool command, when that is what is checked
    # (never "auto"), and until when that command may still be applied late.
    mode: str | None = None
    late_until: float = 0.0
    # No heat_cool command is near that could undo the mode. Only looked at is whether
    # the cloud dropped it (`dropped`). Anything else the unit does is someone's change.
    copy_only: bool = False
    # Heat_cool was sent to a unit in another mode or off: the mode is followed too, and
    # sent again once. Out of cool or heat; out of an off only if the command never
    # reached the unit (`dropped`): any other off is someone's.
    back: bool = False
    back_at: float = 0.0  # when that was sent; later setpoints do not extend it
    from_off: bool = False  # and that it was to a unit that was off
    # The unit was off, or told to be, when the newest mode command went out, and has
    # not reported running since. Only then an off can be a command the cloud dropped.
    known_off: bool = False
    # updatedAt of the cloud's own copy of the newest mode command, once a record showed
    # that copy (`watch_copy`). While it stands, nobody changed the mode since.
    took: datetime | None = None
    confirmed: bool = False  # The unit has reported that mode: nothing left to drop.
    # Reads that started before this say nothing about the mode: it was sent then, or a
    # push without a date said something about it.
    reads_from: datetime | None = None
    # An off or a turn-on moves updatedAt by itself, to the moment the cloud took it.
    copy_until: datetime | None = None
    # The mode the unit was seen in instead, None while it is in the one sent.
    left_mode: str | None = None
    # Keys whose target may never have reached the cloud: it only tells a late command
    # from someone's change, and is never shown or sent.
    unsure: set[str] = field(default_factory=set)
    # Setpoints from longer ago that a late report can still bring back for a moment.
    # For what is shown and what a call keeps: one that stays is taken for a change
    # made elsewhere, and not undone.
    older: dict[str, list[float]] = field(default_factory=dict)
    # Setpoints found changed elsewhere: they left the check, and show as reported.
    elsewhere: set[str] = field(default_factory=set)

    def sent(
        self,
        explicit: dict[str, Any],
        before: dict[str, Any],
        stamp: datetime | None,
        last_auto: dict[str, Any] | None = None,
    ) -> None:
        """A user send with explicit setpoints went out (accepted by the cloud).

        `before` is what the unit held when the send went out; `last_auto` the
        setpoints of its last report in auto, given only when it was not in auto.
        A replaced target becomes a value a stale report may bring back.
        """
        first = not self.target
        self.unsure = self.unsure - explicit.keys()
        for key in SETPOINTS:
            value = explicit.get(key)
            if not _number(value):
                continue
            old = self.target.get(key)
            self.target[key] = float(value)
            self.elsewhere.discard(key)
            self.stale[key] = [
                v for v in self.stale.get(key, []) if not _same(v, value)
            ]
            if old is not None:
                self._add_stale(key, old)
            else:
                # The key's first target in this check: what the unit held.
                sources = [before, last_auto] if first and last_auto else [before]
                for source in sources:
                    if _number(source.get(key)):
                        self._add_stale(key, source[key])
        self.generation += 1
        self.resends = 0
        self.retries = 0
        self.report_stamp = stamp

    def resent(self, stamp: datetime | None) -> None:
        """A repair, or a send without setpoints, went out: wait for its reports."""
        self.report_stamp = stamp
        self.retries = 0

    def add_stale(self, values: dict[str, Any]) -> None:
        """Setpoints a stale report may bring back, for keys the check follows."""
        for key, value in values.items():
            if key in self.target and _number(value):
                self._add_stale(key, value)

    def replaced(self, request: dict[str, Any], before: dict[str, Any]) -> None:
        """A caller's request set these keys over what the unit held: a late report can
        bring that back, also a value set elsewhere, or for a key the call only kept
        (seen live 2026-12-22, twice). A value kept as someone else set it is what is
        followed from here."""
        for key, target in list(self.target.items()):
            value = request.get(key)
            if not _number(value) or key in self.unsure:
                continue
            if not _same(value, target):
                self.target[key] = float(value)
                self.stale[key] = [
                    v for v in self.stale.get(key, []) if not _same(v, value)
                ]
                self._add_stale(key, target)
            if _number(before.get(key)):
                self._add_stale(key, before[key])

    def _add_stale(self, key: str, value: Any) -> None:
        target = self.target.get(key)
        values = self.stale.setdefault(key, [])
        if any(_same(v, value) for v in values):
            return
        if target is not None and _same(target, value):
            return
        values.append(float(value))
        if len(values) > MAX_STALE:
            # The first is what the unit held before the check: kept.
            del values[1]

    def is_stale(self, key: str, value: Any, older: bool = False) -> bool:
        known = [*self.stale.get(key, []), *(self.older.get(key, []) if older else [])]
        return _number(value) and any(_same(v, value) for v in known)

    def judge(self, record: dict[str, Any], updated_at: datetime | None) -> Verdict:
        """Judge a read of the unit taken once its reports should have settled."""
        if self.dropped(record, updated_at) and record.get("connected") is not False:
            return self._judge_mode(record, self.wanted, dropped=True)
        if self.copy_only:
            if self._pending(record):
                return Verdict(WAIT)  # Read late enough already: again a bit later.
            return Verdict(WAIT if record.get("connected") is False else END)
        if updated_at is None or (
            self.report_stamp is not None and updated_at <= self.report_stamp
        ):
            # No adapter report since the send: the record is our own echo.
            return Verdict(WAIT, copy=self._pending(record))
        mode = commanded_mode(record)
        if mode is None or record.get("connected") is False:
            # A placeholder record, or the cloud's copy of a unit it lost.
            return Verdict(WAIT)
        if self.mode is not None or (self.back and mode != "auto"):
            return self._judge_mode(record, mode)
        if mode != "auto":
            # Someone changed the mode; setpoints mean something else now.
            return Verdict(END)
        if record.get("operationMode") not in AUTO_STAGES or self._pending_setpoint(
            record
        ):
            # A command's echo ("auto"), or a setpoint the unit has not taken
            # yet: what is shown is a command, not what the unit holds.
            return Verdict(WAIT)
        verdict = Verdict(OK)
        unknown = False
        for key, target in list(self.target.items()):
            value = record.get(key)
            if not _number(value):
                unknown = True
            elif _same(value, target):
                verdict.ok.add(key)
            elif self.is_stale(key, value):
                verdict.lost[key] = value
            else:
                verdict.foreign[key] = value
                del self.target[key]
                self.elsewhere.add(key)
                self.stale.pop(key, None)
        if not self.target:
            verdict.result = END
        elif verdict.lost:
            verdict.result = LOST
        elif unknown:
            verdict.result = WAIT
        return verdict

    def _judge_mode(
        self, record: dict[str, Any], mode: str | None, dropped: bool = False
    ) -> Verdict:
        """Judge a read after a mode command: did the unit undo it, or not take it?"""
        if self._pending(record) or self._pending_setpoint(record):
            return Verdict(WAIT, copy=self._pending(record))
        held = {key: record[key] for key in self.target if _number(record.get(key))}
        verdict = Verdict(OK, mode=self.wanted)
        if dropped or mode != self.wanted:
            if not dropped and not self.undone(record):
                return Verdict(END)  # Someone else's change.
            verdict.lost["operationMode"] = record.get("operationMode")
        held = {key: value for key, value in held.items() if key not in self.unsure}
        for key, value in held.items():
            if _same(value, self.target[key]):
                verdict.ok.add(key)
            elif self.is_stale(key, value):
                verdict.lost[key] = value
            else:
                verdict.foreign[key] = value
                del self.target[key]
                self.elsewhere.add(key)
                self.stale.pop(key, None)
        if verdict.lost:
            verdict.result = LOST
        return verdict

    @property
    def wanted(self) -> str | None:
        """The mode this check follows, None if only the setpoints."""
        return self.mode or ("auto" if self.back else None)

    def mode_sent(
        self, now: datetime, copy_until: datetime | None, was: str | None
    ) -> None:
        """The mode this follows went out (again): what was seen of it so far is over.

        `copy_until`: up to which updatedAt a record is the cloud's own copy.
        `was`: the mode the unit was in, or had been told, just before.
        """
        self.known_off = "off" in (was, self.mode)
        self.took, self.confirmed, self.reads_from = None, False, now
        self.copy_until = copy_until

    def still_off(
        self, record: dict[str, Any], updated_at: datetime | None, now: float
    ) -> bool:
        """Whether an off reported since heat_cool turned the unit on can be from before.

        The unit had not taken the command yet when it wrote that report.
        """
        return (
            self.back
            and self.from_off
            and not self.confirmed
            and commanded_mode(record) == "off"
            and not self.dropped(record, updated_at)  # That one is over.
            and updated_at is not None
            and (self.report_stamp is None or updated_at > self.report_stamp)
            and now <= self.back_at + STILL_OFF
        )

    @staticmethod
    def _pending(record: dict[str, Any]) -> bool:
        """Whether a read shows a mode the unit has not taken yet."""
        real = record.get("realValues")
        return isinstance(real, dict) and ("operationMode" in real or "power" in real)

    @staticmethod
    def _pending_setpoint(record: dict[str, Any]) -> bool:
        """Whether a read shows a setpoint the unit has not taken yet, either one.

        Also one the check does not follow: it is a newer command, and a repair must
        fit what the unit is about to have.
        """
        real = record.get("realValues")
        return isinstance(real, dict) and any(key in real for key in SETPOINTS)

    def _runs(self, record: dict[str, Any], updated_at: datetime | None) -> bool:
        """Whether the unit itself reported running since the mode command."""
        mode = commanded_mode(record)
        if mode in (None, "off") or self._pending(record) or updated_at is None:
            return False
        if self.report_stamp is not None and updated_at <= self.report_stamp:
            return False
        if auto_setpoints(record):
            return True  # Only the adapter names a stage.
        # Else it can be the cloud's copy of the command. Another mode in the first second
        # is as good as always from before an off: a report soon after that follows it.
        return mode != "auto" and (
            self.copy_until is None or updated_at > self.copy_until
        )

    def watch_mode(
        self, record: dict[str, Any], updated_at: datetime | None, now: float
    ) -> bool:
        """Take a report during a return to heat_cool. Returns whether it shows that
        someone turned the unit off since.

        The unit seen live was in heat_cool first and fell back to cool 10 s after the
        send. Falling back later than a command can be applied late is someone's doing,
        also from the mode it fell back to into another one. Not for an off or another
        mode sent (`mode`): a unit that turned itself back on in time is often first
        seen later than that, and must still be turned off.
        """
        if self._runs(record, updated_at):
            self.known_off = False
        if (
            self.wanted == "auto"
            and auto_setpoints(record)
            and updated_at is not None
            and (self.report_stamp is None or updated_at > self.report_stamp)
        ):
            # Only the adapter names a stage, so a push of one counts too.
            self.took, self.confirmed = None, True
        if not self.back or commanded_mode(record) is None:
            return False
        if self.dropped(record, updated_at):
            return False  # Not the unit's doing, and not someone's.
        if commanded_mode(record) == "off" and (
            self.confirmed
            or (
                # By now it is not from before a turn-on either (`STILL_OFF`).
                now > self.back_at + STILL_OFF
                # The cloud's copy of the turn-on can say so with power 0.
                and record.get("operationMode") != "auto"
                and updated_at is not None
                and (self.report_stamp is None or updated_at > self.report_stamp)
            )
        ):
            self.back = False  # Heat_cool only ever turns a unit on: someone did this.
            return True
        if not self.undone(record, older=True):
            self.left_mode = None
        elif self.left_mode != commanded_mode(record):
            self.left_mode = commanded_mode(record)
            if now > self.back_at + LATE_WINDOW:
                self.back = False
        return False

    def mode_pushed(self, now: datetime) -> None:
        """A push without a date said something about the mode: it can be newer than the
        cloud's copy of the command, and than a read that is still out."""
        self.took, self.reads_from, self.known_off = None, now, False

    def watch_copy(
        self,
        record: dict[str, Any],
        updated_at: datetime | None,
        started: datetime,
        going_out: str | None = None,
    ) -> bool:
        """Note the cloud's own copy of the mode command: the mode sent, with the mode
        the unit still has in realValues. Only from a read: a push never says what the
        unit has not taken yet. `started`: when that read did; one that started before
        the mode went out says nothing. `going_out`: the mode of a request from here
        whose HTTP attempt went out and is not decided yet.

        Returns whether the read shows a newer mode from elsewhere instead. That ends
        the check, whatever it follows and also once the mode was confirmed: the unit
        is not judged against it any more, and nothing of it is sent again. The mode
        going out from here is not someone else's."""
        if self.wanted is None or updated_at is None:
            return False
        if self.reads_from is not None and started <= self.reads_from:
            return False
        others = (self.wanted, going_out, *AUTO_STAGES, None)
        if self._pending(record) and record.get("operationMode") not in others:
            # Another mode on its way to the unit is someone's newer command, also on
            # setpoints that would make it look like the unit's own doing.
            self.back = False
            return True
        if self.confirmed:
            return False
        if self._pending(record):
            # The copy of a mode sent to a unit that is off can still say power 0.
            if record.get("operationMode") == self.wanted:
                self.took = updated_at
        elif commanded_mode(record) == self.wanted and (
            self.report_stamp is None or updated_at > self.report_stamp
        ):
            if record.get("operationMode") == "auto" or (
                self.copy_until is not None and updated_at <= self.copy_until
            ):
                # Still the copy: the unit names a stage, and later.
                self.took = updated_at
            else:
                # The unit took it. A copy seen from here on is of someone's command.
                self.took, self.confirmed = None, True
        return False

    def dropped(self, record: dict[str, Any], updated_at: datetime | None) -> bool:
        """Whether the cloud took its copy of the mode command back: the record is in
        another mode, and updatedAt is still the copy's.

        Seen live 2026-12-22: `turn_on` 10 s after an off; the record said auto, and later
        off again. A report, or an off or turn-on made elsewhere, moves updatedAt, so
        that off is nobody's choice. (A switch between running modes made elsewhere
        before the unit's first report does not move it: undone once.)

        Not an off if the unit was on when the command went out: then someone turned it
        off just before, unseen, and the cloud's copy covered that (2026-12-26, twice).
        """
        mode = commanded_mode(record)
        return (
            self.wanted is not None
            and self.took is not None
            and updated_at == self.took
            and mode not in (None, self.wanted)
            and (mode != "off" or self.known_off)
        )

    def repair_due(
        self,
        record: dict[str, Any],
        updated_at: datetime | None,
        payload: dict[str, Any],
    ) -> bool:
        """Whether the newest record still calls for a repair decided on a read: it
        shows what was lost, and nothing someone set since. If not, the unit is judged
        again later."""
        if record.get("connected") is False:
            return False
        if self._pending(record) or self._pending_setpoint(record):
            # A newer command, made elsewhere, is on its way to the unit: also one
            # for the target the repair leaves alone, which it must fit.
            return False
        held = {key: record.get(key) for key in SETPOINTS if key in payload}
        old = [key for key, value in held.items() if self.is_stale(key, value)]
        if any(
            _number(value) and key not in old and not _same(value, payload[key])
            for key, value in held.items()
        ):
            return False  # Set elsewhere.
        mode = commanded_mode(record)
        if mode is None:
            return False  # A placeholder.
        if mode != payload.get("operationMode", "auto"):
            return "operationMode" in payload and (
                self.dropped(record, updated_at) or self.undone(record)
            )
        return bool(old)

    def elsewhere_mode(
        self, record: dict[str, Any], updated_at: datetime | None
    ) -> bool:
        """Whether a report since the send shows a mode someone chose over heat_cool. For
        a unit that did not fall out of it, once late reports can no longer come."""
        return (
            self.wanted == "auto"
            and commanded_mode(record) not in ("auto", None)
            and not self._pending(record)
            and updated_at is not None
            and (self.report_stamp is None or updated_at > self.report_stamp)
        )

    def undone(self, record: dict[str, Any], older: bool = False) -> bool:
        """Whether a report looks like a late heat_cool command undid the mode sent:
        running in heat_cool or one of its stages, on setpoints it was told before.

        After off the unit came back as "cool", the stage it had in heat_cool.
        `older`: also on setpoints from longer ago (for showing only: such a unit is
        not turned off again).
        """
        mode, wanted = commanded_mode(record), self.wanted
        held = {key: record[key] for key in self.target if _number(record.get(key))}
        return (
            wanted is not None
            and not self.copy_only
            and mode != wanted
            and mode in ("auto", "cool", "heat")
            # A record without setpoints says nothing about whose change it was.
            and bool(held or not self.target)
            and all(
                self.is_stale(key, value, older) or _same(value, self.target[key])
                for key, value in held.items()
            )
        )

    def cover(
        self,
        shown: dict[str, Any],
        report: dict[str, Any],
        busy: set[str],
        updated_at: datetime | None = None,
    ) -> None:
        """Keep showing what was sent where the unit's `report` undid it.

        `shown` is that report with the pending commands (`busy`: their keys)
        applied. Covered is what this check would send again, and setpoints from
        longer ago until it has judged the unit; anything else was changed elsewhere,
        and shows.
        """
        if "operationMode" not in busy and (
            self.undone(report, older=True) or self.dropped(report, updated_at)
        ):
            shown["operationMode"] = self.wanted
            shown["power"] = 0 if self.wanted == "off" else 1
            if self.copy_only:  # The setpoints went with it.
                for key, target in self.target.items():
                    if key not in busy and self.is_stale(key, report.get(key)):
                        shown[key] = target
        if self.mode in (None, commanded_mode(shown)):
            self.overlay(shown, busy, older=True)

    def overlay(
        self, record: dict[str, Any], busy: set[str], older: bool = False
    ) -> None:
        """Show the target for a setpoint whose held value is a stale one.

        For what the entities show (`cover`), for deciding, and for preserved
        keys: a mode command must carry the setpoints the unit was told, not a
        stale report's. Not for keys a pending command sets (`busy`): those are
        newer intent.
        """
        if self.copy_only:
            return  # The setpoints alone are not checked in other modes.
        if (
            self.mode is None
            and commanded_mode(record) != "auto"
            and not self.undone(record, older)
        ):
            return  # Setpoints of another mode mean something else.
        for key, target in self.target.items():
            if (
                key not in busy
                and key not in self.unsure
                and self.is_stale(key, record.get(key), older)
            ):
                record[key] = target

    def describe(self) -> dict[str, Any]:
        """For diagnostics."""
        return {
            "mode": self.mode,
            "target": dict(self.target),
            "older_values": {key: list(values) for key, values in self.stale.items()},
            "report_stamp": self.report_stamp.isoformat()
            if self.report_stamp
            else None,
            "generation": self.generation,
            "resends": self.resends,
            "retries": self.retries,
        }


def auto_setpoints(record: dict[str, Any]) -> dict[str, Any] | None:
    """The setpoints of an adapter report while the unit runs in auto, else None.

    Only the adapter reports the stage (autoHeat, autoCool); the cloud's echo of
    a command says "auto", and is not a report.
    """
    if record.get("power") != 1 or record.get("operationMode") not in AUTO_STAGES:
        return None
    return setpoints(record) or None
