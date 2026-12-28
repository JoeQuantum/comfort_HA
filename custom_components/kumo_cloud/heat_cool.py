"""Keep heat/cool commands from being undone by the one before them.

One HeatCoolGuard per unit. It decides when setpoints wait (hold.py), and reads the
unit again later to see whether a command stayed (settle.py). Requests still go
through the unit's CommandQueue. An empty one asks the queue to send what waits here,
so a newer command in the queue always wins.

It also decides what the entities show. An accepted command stays shown until the unit
has reported it, and while a check can still put it right. The unit's own report shows
once that has failed, or when someone changed the unit elsewhere.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from . import hold as hold_rule
from . import settle
from .api import CommandRejected, KumoCloudAuthError, RateLimited
from .commands import SEND_GAP, Request
from .hold import Hold
from .settle import SETPOINTS, UnitCheck, _number, _same, commanded_mode, setpoints

if TYPE_CHECKING:
    from .coordinator import KumoCloudDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# How long after its send a setting stays shown that reads show only as the cloud's own
# copy. A report from before the command can follow, seen up to 11.5 s after the send.
ECHO_FOR = 30.0
# The cloud's clock is known to about half a second.
ECHO_SLACK = 1.0
# How long a setpoint a unit had in heat/cool can come back for a moment after a later
# command: seen 4 and 10 minutes after it.
RECENT_FOR = 15 * 60
# A request that can turn a unit on and waited longer than this (a cooldown, a new token,
# the request before it) reads the unit first. An off elsewhere may not have been seen.
LOOK_AFTER = 2.0
# A mode asked for here gives way to such an off only after a longer wait than for the
# request before it. In the seconds after an off from here, that one can look the same.
LONG_WAIT = SEND_GAP + 1.0


CHANGED_ELSEWHERE = (
    "Targets not sent: they were meant for heat/cool, and the unit was turned off or "
    "put in another mode"
)
NOT_READ = (
    "Targets not sent: the unit left heat/cool, and could not be read to see whether "
    "someone changed it"
)
TURNED_OFF = "Not sent: the unit was turned off elsewhere while this waited"


@dataclass(eq=False)
class Echo:
    """A confirmed setting that reads show so far only as the cloud's copy of it.

    For showing only. Nothing that is sent, or decided about the unit, uses it.
    """

    value: Any
    until: float  # loop.time()
    stamp: datetime | None  # Up to this updatedAt, a record is not the unit's report.


def _shows(record: dict[str, Any], key: str, value: Any) -> bool:
    """Whether a record shows one setting."""
    if key == "operationMode":
        return commanded_mode(record) == value
    actual = record.get(key)
    if _number(actual) and _number(value):
        return _same(actual, value)
    return actual == value


def show_settings(data: dict[str, Any], settings: dict[str, Any]) -> None:
    """Put settings over a record, with the power that goes with their mode."""
    data.update(settings)
    if "operationMode" in settings:
        data["power"] = 0 if settings["operationMode"] == "off" else 1


def _is_echo(record: dict[str, Any], key: str, stamp: datetime | None) -> bool:
    """Whether a record shows a setting only as the cloud wrote it.

    updatedAt moves with the unit's reports. realValues keeps what the unit last had
    for a setting it has not taken yet.
    """
    if stamp and ((updated := _updated_at(record)) is None or updated <= stamp):
        return True
    real = record.get("realValues")
    return isinstance(real, dict) and (
        key in real or (key == "operationMode" and "power" in real)
    )


def parse_updated_at(value: Any) -> datetime | None:
    """Read a timezone-aware device timestamp without trusting malformed data."""
    if not isinstance(value, str):
        return None
    try:
        updated = dt_util.parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    if updated is None or updated.tzinfo is None:
        return None
    return updated


def _updated_at(record: dict[str, Any]) -> datetime | None:
    return parse_updated_at(record.get("updatedAt"))


def may_have_arrived(err: Exception) -> bool:
    """Whether the cloud may have taken a command whose request failed."""
    if isinstance(
        err, (ServiceValidationError, CommandRejected, KumoCloudAuthError, RateLimited)
    ):
        return False
    cause = err.__cause__
    if isinstance(cause, aiohttp.ClientResponseError):
        return cause.status >= 500
    return not isinstance(cause, aiohttp.ClientConnectorError)


class HeatCoolGuard:
    """What one unit was told in heat/cool, and what still has to be checked."""

    def __init__(
        self, coordinator: KumoCloudDataUpdateCoordinator, serial: str
    ) -> None:
        self.coordinator = coordinator
        self.serial = serial
        self.closed = False
        # Puts an empty request in the unit's queue. Set with each user command.
        self.submit: Callable[[], Awaitable[None]] | None = None
        # The last heat/cool setpoints the cloud took, and the ones waiting for them.
        # The callers of those were already told they succeeded.
        self.hold: Hold | None = None
        self.waiting: dict[str, Any] = {}
        self.waiting_preserve: set[str] = set()
        # The waiting ones a call only kept: a change made elsewhere replaces them.
        self.kept: set[str] = set()
        # Those of them in the request that is out, shown until it is decided.
        self.sending: dict[str, Any] = {}
        self._hold_task: asyncio.Task[None] | None = None
        self.check: UnitCheck | None = None
        self._timer: asyncio.TimerHandle | None = None
        # What a check wants sent again: the check, its generation and the commands.
        self._repair: tuple[UnitCheck, int, dict[str, Any]] | None = None
        # Older setpoints a late report may bring back: the unit's last ones in
        # heat/cool, those sent in another mode, and those carried by a mode command.
        self._last_auto: dict[str, Any] | None = None
        # When the last read with an answer started.
        self.read_at: datetime | None = None
        self._other_mode: dict[str, Any] = {}
        self._carried: tuple[float, list[dict[str, Any]]] = (-math.inf, [])
        # Setpoints the unit reported in heat/cool, and until when they may come back.
        self._recent: dict[str, dict[float, float]] = {}
        self._echoes: dict[str, Echo] = {}
        self._echo_timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ---- state ---------------------------------------------------------------

    def _now(self) -> float:
        return self.coordinator.hass.loop.time()

    def state(self) -> dict[str, Any]:
        """The unit as it was told to be.

        Accepted commands over its last report, and the setpoints sent over ones
        that a late report brought back.
        """
        pending = self.coordinator.pending_commands(self.serial)
        record = dict(self.coordinator.devices.get(self.serial, {}))
        show_settings(record, pending)
        if self.check:
            self.check.overlay(record, set(pending), older=True)
        if self.hold:
            self.hold.overlay(record, set(pending), self._now(), older=True)
        return record

    def not_accepted(self) -> dict[str, Any]:
        """Setpoints asked for that the cloud has not accepted yet."""
        if self.kept:
            now = setpoints(self.state())
            for key in self.kept - now.keys():
                self.waiting.pop(key, None)  # The unit has none any more.
            self.kept &= now.keys()
            self.waiting.update({key: now[key] for key in self.kept})
        return {**self.sending, **self.waiting}

    def show(self, data: dict[str, Any], pending: dict[str, Any]) -> None:
        """Change a unit's report to what the entities show.

        Over it, in this order: settings the unit has not reported yet, `pending`
        ones, what a late report undid and a check can still put right, and setpoints
        the cloud has not accepted yet. A change made elsewhere is not covered.
        """
        values = {key: echo.value for key, echo in self._echoes.items()} | pending
        show_settings(data, values)
        busy = set(values)
        if self.check:
            report = self.coordinator.devices.get(self.serial, {})
            self.check.cover(data, report, busy, _updated_at(report))
            # The check knows better about the setpoints it follows, or followed.
            busy |= self.check.target.keys() | self.check.elsewhere
        if self.hold:
            # Without a check: after a request that was cut off.
            self.hold.overlay(data, busy, self._now(), older=True)
        data.update(self.not_accepted())

    @property
    def meant_off(self) -> bool:
        """An off behind a heat/cool command is still being checked.

        A unit seen running meanwhile was turned on by that command.
        """
        check = self.check
        return check is not None and check.mode == "off" and not check.copy_only

    def note_report(
        self,
        record: dict[str, Any],
        read: dict[str, Any] | None = None,
        pushed: dict[str, Any] | None = None,
        started: datetime | None = None,
    ) -> None:
        """Take the unit's newest record, and the `read` or push it came from.

        `started`: when that read did.

        Only a read says what the unit has not taken yet, so only a read ends an echo
        or shows the cloud's copy of a command.
        """
        now = self._now()
        if read and started:
            self.read_at = started
        if auto := settle.auto_setpoints(record):
            self._last_auto = auto
            for key, value in auto.items():
                self._recent.setdefault(key, {})[float(value)] = now + RECENT_FOR
        if self.check:
            if (
                read
                and started
                # A push that beat this read knows better.
                and all(
                    read.get(k) == record.get(k) for k in ("operationMode", "power")
                )
            ):
                if self.check.watch_copy(read, _updated_at(read), started):
                    self._forget_shown()
            elif (
                pushed
                and pushed.keys() & {"operationMode", "power"}
                and not _updated_at(pushed)
            ):
                self.check.mode_pushed(dt_util.utcnow())
            if self.check.watch_mode(record, _updated_at(record), now):
                self._forget_shown()
        if not read:
            return
        for key, echo in list(self._echoes.items()):
            if (
                _shows(read, key, echo.value)
                and _shows(record, key, echo.value)
                and not _is_echo(read, key, echo.stamp)
            ):
                del self._echoes[key]
        if (
            self.hold
            and self.hold.uncertain
            and commanded_mode(read) == "auto"
            and self.hold.shows(read)
        ):
            self.hold.uncertain = False  # The cloud did take it.

    def confirmed(
        self,
        key: str,
        value: Any,
        stamp: datetime | None,
        age: float,
        record: dict[str, Any],
    ) -> None:
        """A record shows a setting accepted `age` seconds ago.

        It stays shown if that is only the cloud's copy, until the unit reports it or
        ECHO_FOR is over: a command that changes nothing may get no report.
        """
        self._echoes.pop(key, None)
        if not self.closed and age < ECHO_FOR and _is_echo(record, key, stamp):
            self._echoes[key] = Echo(value, self._now() + ECHO_FOR - age, stamp)
        self._arm_echoes()

    def echo_stamp(self, before: dict[str, Any]) -> datetime | None:
        """Up to which updatedAt a record is the cloud's own.

        An off or a turn-on moves it at once, to the moment the cloud took it.
        """
        stamp, now = _updated_at(before), self.coordinator.api.clock.now()
        if stamp is None or now is None:
            return stamp
        return max(stamp, datetime.fromtimestamp(now + ECHO_SLACK, UTC))

    def _arm_echoes(self) -> None:
        if self._echo_timer:
            self._echo_timer.cancel()
            self._echo_timer = None
        if self._echoes and not self.closed:
            first = min(echo.until for echo in self._echoes.values())
            self._echo_timer = self.coordinator.hass.loop.call_later(
                max(first - self._now(), 0), self._echoes_over
            )

    def _echoes_over(self) -> None:
        self._echo_timer = None
        now = self._now() + 0.05  # A timer can fire a little early.
        over = {k: echo for k, echo in self._echoes.items() if echo.until <= now}
        record = self.coordinator.devices.get(self.serial, {})
        if all(_shows(record, key, echo.value) for key, echo in over.items()):
            self._drop_echoes(over)
        else:
            self._task(self._end_echoes(over), "readback")

    async def _end_echoes(self, over: dict[str, Echo]) -> None:
        """Read the unit before its last report shows again.

        That one can be from before the command, with the push of a newer one missed.
        """
        await self._read_within(hold_rule.READ_TIMEOUT)
        self._drop_echoes(over)
        self.coordinator.async_update_listeners()

    def _drop_echoes(self, over: dict[str, Echo]) -> None:
        for key, echo in over.items():
            if self._echoes.get(key) is echo:
                del self._echoes[key]
        self._arm_echoes()

    def describe(self) -> dict[str, Any]:
        """For diagnostics."""
        return {
            "last_sent": self.hold and self.hold.describe(self._now()),
            "waiting": dict(self.waiting),
            "check": self.check and self.check.describe(),
            "not_reported_yet": sorted(self._echoes),
        }

    def _name(self) -> str:
        for zone in self.coordinator.zones:
            if (zone.get("adapter") or {}).get("deviceSerial") == self.serial:
                return zone.get("name") or "A unit"
        return "A unit"

    def _task(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        """Start a task that Home Assistant cancels at stop, and close() before."""
        task = self.coordinator.hass.async_create_background_task(
            coro, f"kumo_cloud {name}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def close(self, why: str) -> set[asyncio.Task[Any]]:
        """The unit left the site, or the entry unloads. Nothing more goes out."""
        self.closed = True
        self._end_check()
        self._drop_waiting(why)
        self.hold = self._repair = None
        self._echoes.clear()
        self._arm_echoes()
        for task in self._tasks:
            task.cancel()
        return set(self._tasks)

    # ---- before a request ----------------------------------------------------

    def holds(self, explicit: dict[str, Any]) -> bool:
        """Whether these setpoints must wait for the ones sent before them.

        Not in another mode, and not if they are what the unit was sent last.
        """
        if self.closed or not self.hold or self.hold.decide(self._now()):
            return False
        state = self.state()
        if self.still_off():
            return True  # The cloud takes no setpoints before the unit is on.
        if commanded_mode(state) != "auto" and not self.fell_out():
            return False
        return not self.hold.shows(
            {**setpoints(state), **self.not_accepted(), **explicit}
        )

    def wait(
        self, explicit: dict[str, Any], preserve: set[str], kept: bool = False
    ) -> None:
        """Keep setpoints until they may go. Newer ones replace older ones.

        `kept`: the call named only heat/cool, and these are the unit's own.
        """
        if kept:
            self.kept |= explicit.keys() - self.waiting.keys()
        else:
            self.kept -= explicit.keys()
        self.waiting.update(explicit)
        self.waiting_preserve = (self.waiting_preserve | preserve) - self.waiting.keys()
        if self._hold_task is None or self._hold_task.done():
            self._hold_task = self._task(self._run_hold(), "hold")
            self._hold_task.add_done_callback(self._hold_done)

    def merge(self, commands: dict[str, Any], preserve: set[str]) -> tuple[dict, bool]:
        """Add what waits here to a request about to go out, if its time has come.

        Returns the setpoints added that had waited, and whether the request is a
        check's repair.
        """
        changes = commands.keys() & {"operationMode", *SETPOINTS}
        repair, self._repair = self._repair, None
        if repair and repair[0] is self.check and repair[1] == self.check.generation:
            payload = repair[2]
            # Alone, so that no caller's request shares its fate.
            if not commands and self.repair_wanted(payload):
                commands.update(payload)
                return {}, True
            self.repair_later()
        if "operationMode" not in commands:
            self._drop_outdated()
        if not self.waiting or not (
            changes or self.hold is None or self.hold.decide(self._now())
        ):
            return {}, False
        # A mode command, off included, takes them along as one request.
        waiting = self.not_accepted()
        late = {k: v for k, v in waiting.items() if k not in commands}
        commands.update(late)
        preserve |= self.waiting_preserve
        preserve -= commands.keys()
        self.sending = late
        self._clear_waiting()
        return late, False

    def repair_wanted(self, payload: dict[str, Any]) -> bool:
        """Whether a repair should still go out, asked right before it does."""
        queue = self.coordinator.command_queues.get(self.serial)
        if not self.check or self.waiting or (queue and queue.changes_waiting()):
            return False
        record = self.coordinator.devices.get(self.serial, {})
        # Someone, or the unit itself, can have changed it since the check's read.
        return self.check.repair_due(record, _updated_at(record), payload)

    def repair_later(self) -> None:
        """A newer command comes first.

        If the cloud takes it, that arms the check for its own time.
        """
        self._arm(settle.BUSY_DELAY)

    def _clear_waiting(self) -> None:
        self.waiting, self.waiting_preserve, self.kept = {}, set(), set()

    def _drop_waiting(self, why: str) -> None:
        """Give up on setpoints whose callers were told they succeeded."""
        if self.waiting:
            self._warn_not_sent(self.waiting, why)
            self._clear_waiting()
            self.coordinator.async_update_listeners()

    def _warn_not_sent(self, values: dict[str, Any], why: str) -> None:
        _LOGGER.warning(
            "%s: waiting setpoints %s were not sent (%s)", self._name(), values, why
        )

    def fell_out(self) -> bool:
        """Whether the unit left the heat/cool it was sent by itself.

        A late command undid it, or the cloud dropped it. The check sends it again.
        """
        record = self.coordinator.devices.get(self.serial, {})
        return (
            self.check is not None
            and self.check.wanted == "auto"
            and (
                self.check.undone(record)
                or self.check.dropped(record, _updated_at(record))
            )
        )

    async def needs_mode(self) -> bool:
        """Whether targets about to go out need heat/cool with them.

        They were set for heat/cool, and the unit is not in it. It is read once more
        first: an
        off or another mode chosen elsewhere may not have been seen yet. The targets
        are refused then. They were meant for heat/cool, and that choice is newer.
        """
        if not self.fell_out() and self.not_elsewhere():
            return False
        # Again once: a poll that was out at the same time can leave its answer unused.
        read = await self._look()
        if read is False and not self._mode_waits():
            read = await self._look(again=True)
        if not read:
            raise ServiceValidationError(NOT_READ)
        if self.fell_out():
            return True
        if not self._in_heat_cool():
            raise ServiceValidationError(CHANGED_ELSEWHERE)
        return False

    async def look_after_a_wait(self, waited: float) -> bool:
        """Read the unit if a request about to turn it on `waited` for longer.

        False if it could not be read.
        """
        if self.read_at:
            waited = min(waited, (dt_util.utcnow() - self.read_at).total_seconds())
        if waited <= LOOK_AFTER:
            return True
        read = await self._look()
        # Again once: a poll that was out at the same time can leave its answer unused.
        return bool(await self._look(again=True) if read is False else read)

    def turned_off_since(self, call: Request) -> bool:
        """Whether someone turned the unit off after `call` asked for a mode here."""
        record = self.coordinator.devices.get(self.serial, {})
        at = _updated_at(record)
        return (
            commanded_mode(record) == "off"
            and call.was not in ("off", None)
            and None not in (at, call.asked)
            and at.timestamp() > call.asked + ECHO_SLACK
            # The first reports after a turn-on from here can still say off.
            and not (self.check and self.check.known_off)
        )

    def turned_off(self) -> None:
        """Someone did that. Nothing sent before is checked or shown over it."""
        self._end_check()
        self._forget_shown()
        self.coordinator.async_update_listeners()

    async def _look(self, again: bool = False) -> bool | None:
        """Read the unit. Whether the record kept is what the cloud holds.

        None if there was no answer that says. False also if another record overtook
        the read. If that happens `again`, that record decides.
        """
        read = await self._read_within(hold_rule.READ_TIMEOUT)
        record = self.coordinator.devices.get(self.serial, {})
        answer = read.result() if read else {}
        if answer is None:
            return again and commanded_mode(record) is not None
        if commanded_mode(answer) is None:
            return None
        return all(
            answer.get(key) == record.get(key)
            for key in ("operationMode", "power", "updatedAt")
        )

    def not_elsewhere(self) -> bool:
        """Whether nothing shows that someone chose another mode over heat/cool."""
        if self.hold and not self.hold.decide(self._now()):
            return True  # Late reports still come: another mode proves nothing.
        if self.fell_out():
            return True
        if self.check and self.check.wanted == "auto":
            record = self.coordinator.devices.get(self.serial, {})
            return not self.check.elsewhere_mode(record, _updated_at(record))
        return commanded_mode(self.state()) in ("auto", None)

    def still_off(self) -> bool:
        """Whether the unit's off is from before heat/cool turned it on."""
        record = self.coordinator.devices.get(self.serial, {})
        return self.check is not None and self.check.still_off(
            record, _updated_at(record), self._now()
        )

    def _in_heat_cool(self) -> bool:
        """Whether the unit is in heat/cool, or left it by itself."""
        record = self.coordinator.devices.get(self.serial, {})
        return commanded_mode(record) == "auto" or self.fell_out()

    def targets_wanted(self) -> bool:
        """Whether targets that heat/cool was added to should still go out.

        Asked right before they do.
        """
        return self._in_heat_cool() and not self._mode_waits()

    def alone_wanted(self) -> bool:
        """The same for targets that go alone, to a unit in heat/cool.

        If it fell out of that while the request waited, the caller looks again.
        """
        return not self.fell_out() and self.not_elsewhere()

    def still_told(self, told: str | None) -> bool:
        """Whether the unit's mode is still `told`, and no caller waits to change it."""
        return commanded_mode(self.state()) == told and not self._mode_waits()

    def _mode_waits(self) -> bool:
        queue = self.coordinator.command_queues.get(self.serial)
        return bool(queue and queue.mode_waiting())

    def _drop_outdated(self) -> None:
        """A mode set elsewhere is newer than the heat/cool range that waits."""
        if (
            self.waiting
            and commanded_mode(self.state()) not in ("auto", None)
            and not self.fell_out()
            and not self.still_off()
        ):
            self._drop_waiting("the unit is no longer in heat/cool")

    # ---- after a request -----------------------------------------------------

    def failed(
        self,
        err: Exception,
        commands: dict[str, Any],
        late: dict[str, Any],
        before: dict[str, Any],
        repair: bool,
    ) -> None:
        """The request did not succeed. Nothing here sends it again."""
        self.sending = {}
        if self.closed:
            return
        if late:
            self._warn_not_sent(late, type(err).__name__)
            self.coordinator.async_update_listeners()
        if repair:
            _LOGGER.warning(
                "%s: could not send %s again (%s)",
                self._name(),
                commands,
                type(err).__name__,
            )
            self._end_and_show()
        elif self.check and self.check.wanted not in (
            None,
            commands.get("operationMode", self.check.wanted),
        ):
            self._mode_refused(self.check)
        if may_have_arrived(err):
            # What the unit holds now is unknown, so a repair could undo a command
            # that did arrive. It can also be applied late like any other.
            self._end_check()
            self._note_setpoints(commands, before, uncertain=True)

    def _mode_refused(self, check: UnitCheck) -> None:
        """Another mode was asked for after the one a check follows, and failed.

        Sending the one before it again would be nobody's wish. Setpoints are still
        checked, and what the unit has not reported yet stays shown.
        """
        record = self.coordinator.devices.get(self.serial, {})
        at, since = _updated_at(record), check.report_stamp
        # Undone in a report, and not just the record from before the command.
        undone = check.dropped(record, at) or (
            check.undone(record) and at and since and at > since
        )
        if check.mode is None:
            check.back = False
        else:
            self._end_check()
        if undone:
            self._forget_shown()
        self.coordinator.async_update_listeners()

    def sent(
        self,
        commands: dict[str, Any],
        explicit: dict[str, Any],
        before: dict[str, Any],
        repair: bool,
    ) -> None:
        """The cloud accepted `commands`, of which `explicit` was asked for.

        `before` is the unit's record from before the request.
        """
        self.sending = {}
        if self.closed:
            return
        for key in commands:
            self._echoes.pop(key, None)  # An older command's.
        self._arm_echoes()
        self._follow(commands, {} if repair else explicit, before, repair)
        self._note_setpoints(commands, before)
        if not repair and commands.keys() & {"operationMode", *SETPOINTS}:
            older = self._older(commands, before)
            for watcher in (self.check, self.hold):
                if watcher:
                    watcher.older = older

    def _older(
        self, commands: dict[str, Any], before: dict[str, Any]
    ) -> dict[str, list[float]]:
        """Setpoints from longer ago that may come back after this request.

        Not the one held for a key the request does not set: that may be someone's
        change.
        """
        now, older = self._now(), {}
        for key, values in self._recent.items():
            self._recent[key] = {v: end for v, end in values.items() if end > now}
            keep = commands.get(key, before.get(key))
            older[key] = [v for v in self._recent[key] if v != keep]
        return older

    def _note_setpoints(
        self, commands: dict[str, Any], before: dict[str, Any], uncertain: bool = False
    ) -> None:
        """Keep what the next different setpoints have to wait for."""
        state = self.state()
        if (commands.get("operationMode") or commanded_mode(state)) != "auto" and (
            "operationMode" in commands or not self.fell_out()
        ):
            self.hold = None  # Only heat/cool applies a command twice.
            return
        now, last = self._now(), self.hold
        sets_temperature = "operationMode" in commands or bool(setpoints(commands))
        if sets_temperature:
            target = {**setpoints(state), **setpoints(commands)}
        elif last is None or last.restarted or now - last.sent >= hold_rule.CAP_OFF:
            return
        else:
            # A fan or vane command close behind the setpoints. Whether the adapter
            # applies those again with it is not known, so wait for a later report.
            target, uncertain = last.target, last.uncertain
        hold = Hold(
            target={key: float(value) for key, value in target.items()},
            sent=now,
            sent_cloud=self.coordinator.api.clock.now(),
            newest=_updated_at(before),
            restarted=not sets_temperature,
            uncertain=uncertain,
        )
        # What the unit showed just now first: it may come back for the whole time.
        hold.add_stale(before)
        hold.add_stale(self._last_auto)
        if last:
            hold.follow(last)
        self.hold = hold

    def _follow(
        self,
        commands: dict[str, Any],
        explicit: dict[str, Any],
        before: dict[str, Any],
        repair: bool,
    ) -> None:
        """Start, extend or re-arm the unit's check after an accepted request."""
        now, stamp, check = self._now(), _updated_at(before), self.check
        mode = explicit.get("operationMode")
        asked = setpoints(explicit)
        was = commanded_mode(before)
        # The record can be a copy of the last command, or from before it.
        told = "off" if check and check.known_off else was
        in_auto = commanded_mode(self.state()) == "auto"
        if not in_auto:
            self._other_mode.update(setpoints(commands))
        if mode not in (None, "auto"):
            self._carried = (-math.inf, [])
            self._end_check()
            self._check_mode(mode, commands, stamp, check)
            if self.check is None:
                self._check_copy(mode, commands, before)
            self.check.mode_sent(dt_util.utcnow(), self.echo_stamp(before), told)
            return
        if check and check.copy_only and (in_auto or mode == "auto"):
            self._end_check()
            check = None
        if check and check.mode is not None:
            self._mode_check_sent(check, mode, asked, commands, before, repair)
            if mode == "auto":
                check.add_stale(self._other_mode)
                self._other_mode = {}
            return
        carried_along = {} if repair else setpoints(commands)
        other_mode: dict[str, Any] = {}
        if in_auto:
            other_mode, self._other_mode = self._other_mode, {}
        if asked:
            if not in_auto:
                self._end_check()
                return
            first = check is None
            if check is None:
                check = self.check = UnitCheck(started=now)
            check.started = now  # New setpoints get the whole time again.
            check.sent(
                asked,
                setpoints(before),
                stamp,
                None if was == "auto" else self._last_auto,
            )
            since, carried = self._carried
            self._carried = (-math.inf, [])
            if first and now - since <= settle.CHECK_DELAY:
                # A mode command just before brought these along.
                for values in carried:
                    check.add_stale(values)
            check.add_stale(other_mode)
            check.replaced(carried_along, before)
            if mode == "auto":
                check.mode_sent(dt_util.utcnow(), self.echo_stamp(before), told)
                if told != "auto":
                    check.back, check.back_at = True, now
                    check.from_off = told == "off"
        elif mode == "auto" and told not in ("auto", None):
            # Heat/cool alone, to a unit in another mode or off. It can fall back out
            # of it, so the mode is checked with the setpoints sent along.
            if check is None:
                check = self.check = UnitCheck(started=now)
            check.started = check.back_at = now
            check.back, check.from_off = True, told == "off"
            check.mode_sent(dt_util.utcnow(), self.echo_stamp(before), told)
            check.sent(setpoints(commands), setpoints(before), stamp, self._last_auto)
            check.replaced(carried_along, before)
            check.add_stale(other_mode)
        elif check:
            if repair:
                check.resends += 1
                if "operationMode" in commands:
                    check.back = False  # Once. From here on it is someone's.
            check.replaced(carried_along, before)
            if mode == "auto":
                check.mode_sent(dt_util.utcnow(), self.echo_stamp(before), told)
            check.resent(stamp)
        else:
            values = [v for v in (setpoints(commands), other_mode) if v]
            if values:
                since, earlier = self._carried
                if now - since <= settle.CHECK_DELAY:
                    values += [v for v in earlier if v not in values]
                self._carried = (now, values[: settle.MAX_STALE])
            return
        self._arm(settle.CHECK_DELAY, sent=True)

    def _check_mode(
        self,
        mode: str,
        commands: dict[str, Any],
        stamp: datetime | None,
        last: UnitCheck | None,
    ) -> None:
        """Check a mode command, off included, sent close behind a heat/cool one."""
        if last and last.mode is not None:
            # A second mode command. What may come late is still the same.
            late_until, target, unsure = last.late_until, last.target, last.unsure
            older = [{k: v} for k, values in last.stale.items() for v in values]
        elif self.hold:
            late_until, target = self.hold.sent + settle.LATE_WINDOW, self.hold.target
            unsure = set(target) if self.hold.uncertain else set()
            older = [{k: v} for k, values in self.hold.stale.items() for v, _ in values]
        else:
            return
        if late_until <= self._now():
            return
        check = UnitCheck(
            started=self._now(),
            target={**target, **{k: float(v) for k, v in setpoints(commands).items()}},
            report_stamp=stamp,
            mode=mode,
            late_until=late_until,
            unsure=unsure - setpoints(commands).keys(),
        )
        for values in (target, *older):
            check.add_stale(values)
        self.check = check
        self._arm_mode_check(check)

    def _check_copy(
        self, mode: str, commands: dict[str, Any], before: dict[str, Any]
    ) -> None:
        """Check whether the cloud drops a mode command that nothing else can undo."""
        self.check = UnitCheck(started=self._now(), mode=mode, copy_only=True)
        self.check.sent(setpoints(commands), setpoints(before), _updated_at(before))
        self._arm_mode_check(self.check)

    def _mode_check_sent(
        self,
        check: UnitCheck,
        mode: str | None,
        asked: dict[str, Any],
        commands: dict[str, Any],
        before: dict[str, Any],
        repair: bool,
    ) -> None:
        """A request without another mode went out while a mode is checked."""
        stamp = _updated_at(before)
        if repair:
            # Once only, after the late command's time. A unit in another mode
            # from here on was put there by someone.
            self._end_check()
            return
        if mode == "auto":
            # Back in heat/cool, where the setpoints are what counts.
            was = commanded_mode(before)
            check.from_off = "off" in (check.mode, was)
            check.mode, check.back = None, True
            check.mode_sent(
                dt_util.utcnow(),
                self.echo_stamp(before),
                "off" if check.known_off else was,
            )
            check.started = check.back_at = self._now()
            check.sent(setpoints(commands), setpoints(before), stamp)
            check.replaced(commands, before)
            self._arm(settle.CHECK_DELAY, sent=True)
            return
        if asked:
            # Only a call that names a mode replaces the one being checked.
            check.sent(asked, setpoints(before), stamp)
            if commanded_mode(self.state()) == "auto":
                check.late_until = self._now() + settle.LATE_WINDOW
        else:
            check.resent(stamp)
        self._arm_mode_check(check)

    # ---- the hold ------------------------------------------------------------

    def _hold_done(self, task: asyncio.Task[None]) -> None:
        if self._hold_task is not task:
            return
        self._hold_task = None
        err = None if task.cancelled() else task.exception()
        if err:
            _LOGGER.error("Waiting for the last setpoints failed", exc_info=err)
        self._drop_waiting("the wait was stopped")

    async def _run_hold(self) -> None:
        """Read the unit until what waits may go out, and have it sent."""
        last_read = -math.inf
        while self.waiting and not self.closed:
            self._drop_outdated()
            if not self.waiting:
                return
            now, hold = self._now(), self.hold
            if hold is None or hold.decide(now):
                await self._flush()
                continue
            due = max(hold.sent + hold_rule.READ_FROM, last_read + hold_rule.READ_EVERY)
            if hold.read_failed or due > now:
                wake = (
                    hold.deadline() if hold.read_failed else min(due, hold.deadline())
                )
                # Never long: a newer command can change what is waited for.
                await asyncio.sleep(min(max(wake - now, 0.05), hold_rule.READ_EVERY))
                continue
            last_read = now
            await self._hold_read(hold, hold.deadline() - now)

    async def _flush(self) -> None:
        """Have the queue send what waits here, or a repair."""
        if self.submit is None or self.closed:
            return
        try:
            await self.submit()
        except Exception as err:  # noqa: BLE001 - failed() already reported it
            _LOGGER.debug("A delayed command was not sent (%s)", type(err).__name__)

    def read_back(self) -> None:
        """Read the unit shortly after a release or repair, apart from the queue."""

        async def read() -> None:
            await asyncio.sleep(1)
            await self._read_within(settle.READ_TIMEOUT)

        self._task(read(), "readback")

    async def _read_within(self, seconds: float) -> asyncio.Task[Any] | None:
        """A finished read of the unit, or None if it failed or took too long."""
        # Left to finish when it is late: it may be out rotating the tokens.
        read = self._task(self.coordinator.async_read_record(self.serial), "read")
        done, _ = await asyncio.wait({read}, timeout=seconds)
        if not done or read.cancelled() or read.exception():
            read.add_done_callback(lambda r: r.cancelled() or r.exception())
            return None
        return read

    async def _hold_read(self, hold: Hold, left: float) -> None:
        """One read during a hold, never past the moment the hold ends."""
        read = await self._read_within(max(min(left, hold_rule.READ_TIMEOUT), 0.1))
        if read is None:
            hold.read_failed = True  # The cap ends the hold.
        elif (record := read.result()) is not None and self.hold is hold:
            what = hold.feed(
                record, _updated_at(record), self.coordinator.api.clock.now()
            )
            _LOGGER.debug("Read while setpoints wait: %s", what)

    # ---- the check -----------------------------------------------------------

    def _end_and_show(self) -> None:
        """End the check. From now on the entities show what the unit reports."""
        if self.check:
            self._end_check()
            self._forget_shown()
            self.coordinator.async_update_listeners()

    def _forget_shown(self) -> None:
        """The unit was judged. Nothing sent for these shows over its report now."""
        for key in (*SETPOINTS, "operationMode"):
            self._echoes.pop(key, None)
            self.coordinator.cached_commands.pop((self.serial, key), None)

    def _end_check(self) -> None:
        self.check = None
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def _arm_mode_check(self, check: UnitCheck) -> None:
        if check.copy_only:
            self._arm(settle.COPY_DELAY, sent=True)
            return
        left = check.late_until - self._now()
        self._arm(max(left + settle.MODE_MARGIN, settle.MODE_DELAY_MIN), sent=True)

    def _arm(self, delay: float, sent: bool = False) -> None:
        """Judge the unit after `delay`. A read started before this is not used.

        `sent`: a request was just accepted, and nothing has judged that yet.
        """
        if self._timer:
            self._timer.cancel()
            self._timer = None
        check = self.check
        if check is None or self.closed:
            return
        if self._now() + delay > check.started + settle.DEADLINE:
            self._end_check() if sent else self._end_and_show()
            return
        check.arm += 1
        self._timer = self.coordinator.hass.loop.call_later(
            delay, self._due, check, check.arm
        )

    def _due(self, check: UnitCheck, arm: int) -> None:
        self._timer = None
        self._task(self._settle(check, arm), "check")

    def _busy(self) -> bool:
        queue = self.coordinator.command_queues.get(self.serial)
        return bool(self.waiting or (queue and (queue.worker or queue.waiting)))

    async def _settle(self, check: UnitCheck, arm: int) -> None:
        """Read the unit once its reports should have settled, and judge it."""

        def current() -> bool:
            return not self.closed and self.check is check and check.arm == arm

        if not current():
            return
        if self._busy():
            self._arm(settle.BUSY_DELAY)
            return
        read = await self._read_within(settle.READ_TIMEOUT)
        record = read.result() if read else None
        if not current():
            return
        if self._now() > check.started + settle.DEADLINE:
            self._end_and_show()
            return
        if self._busy():
            self._arm(settle.BUSY_DELAY)
            return
        verdict = record and check.judge(record, _updated_at(record))
        if not verdict or verdict.result == settle.WAIT:
            check.retries += 1
            if check.retries > settle.MAX_RETRIES:
                self._end_and_show()
            else:
                # A command still in the cloud: not before the cloud has given up on it.
                copy = bool(verdict and verdict.copy)
                left = check.started + settle.COPY_DELAY - self._now() if copy else 0
                self._arm(max(settle.RETRY_DELAY, left))
            return
        # A value set elsewhere must not stay hidden behind a command never reported.
        self._forget_shown()
        if verdict.result != settle.LOST:
            self._end_and_show()
        elif check.resends >= settle.MAX_RESENDS:
            _LOGGER.warning(
                "%s still shows %s after %d resends of %s",
                self._name(),
                verdict.lost,
                check.resends,
                verdict.payload(check.target),
            )
            self._end_and_show()
        else:
            payload = verdict.payload(check.target)
            _LOGGER.warning(
                "%s dropped a command. It shows %s, sent %s. Sending it again",
                self._name(),
                verdict.lost,
                payload,
            )
            self._repair = (check, check.generation, payload)
            await self._flush()
