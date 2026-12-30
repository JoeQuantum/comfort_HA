"""Serialize writes per unit. A service caller never owns a shared HTTP request."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from .api import CommandRejected, KumoCloudConnectionError

SEND_GAP = 5.0
# The cloud refuses setpoints and a fan speed for a unit whose record says off, and after
# a turn-on the unit's next report can still say that. Such a request is tried again
# until this long after the turn-on.
TURNING_ON = 15.0


@dataclass
class Request:
    explicit: dict[str, Any]
    preserve: set[str]
    result: asyncio.Future[None]
    heat_cool: bool = False  # Targets asked for while the thermostat showed heat/cool.
    called: float = field(default_factory=lambda: monotonic())
    asked: float | None = None  # The same moment by the cloud's clock (epoch seconds).
    # The mode the unit was told to be in by then. A mode sent before this goes out
    # replaces it. None if not known.
    was: str | None = None


class CommandQueue:
    """One worker per active unit, independent of the other units."""

    def __init__(self) -> None:
        self.waiting: deque[Request] = deque()
        self.worker: asyncio.Task | None = None
        self.ready_at = 0.0
        self.generation = 0
        self.heat_cool = False  # Whether the batch being sent has such targets.
        self.called = 0.0  # When the first call in that batch was made.
        self.mode: Request | None = None  # The call in it that names a mode.
        # When the cloud last took a mode other than off.
        self.turned_on = -math.inf

    def device_removed(self) -> None:
        """Fail unsent requests and invalidate results from the old membership."""
        # Keep the worker and pacing deadline. An in-flight send may still
        # complete, even if the unit rejoins before the cloud responds.
        self.generation += 1
        while self.waiting:
            result = self.waiting.popleft().result
            if not result.done():
                result.set_exception(
                    KumoCloudConnectionError("Device removed while command was waiting")
                )

    async def submit(
        self,
        commands: dict[str, Any],
        preserve: set[str],
        dispatch: Callable[
            [dict[str, Any], set[str], tuple[Request, ...]], Awaitable[None]
        ],
        hold: Callable[
            [dict[str, Any], set[str], tuple[Request, ...]], bool
        ] = lambda *_: False,
        heat_cool: bool = False,
        asked: float | None = None,
        was: str | None = None,
    ) -> None:
        """Send commands in order and return once they are accepted.

        dispatch gets the batch's requests too: it settles them as soon as the cloud
        accepts the batch, before whatever it does after that. hold may take over
        setpoints that must go out later (heat_cool.py), with their callers: those then
        return when the cloud accepts them, or fail with them. An empty request asks
        dispatch to send what was taken over.
        """
        result = asyncio.get_running_loop().create_future()
        explicit = {k: v for k, v in commands.items() if k not in preserve}
        request = Request(explicit, preserve, result, heat_cool, asked=asked, was=was)
        self.waiting.append(request)
        if self.worker is None:
            worker = asyncio.create_task(self._run(dispatch, hold))
            # An eager task can already have finished and cleared self.worker.
            if not worker.done():
                self.worker = worker
        # Cancellation withdraws this request only while still queued. Once
        # dispatched, a lost acknowledgement must never cause a second send.
        await result

    def _take_batch(self) -> list[Request]:
        batch = []
        keys = set()
        while self.waiting:
            item = self.waiting[0]
            if item.result.cancelled():
                self.waiting.popleft()
                continue
            # Preserve order for conflicting writes and across mode changes.
            # Never acknowledge a caller whose value was silently overwritten.
            # An empty request sends nothing of its own, so it joins what follows.
            if keys and (
                "operationMode" in keys
                or "operationMode" in item.explicit
                or keys.intersection(item.explicit)
            ):
                break
            keys.update(item.explicit)
            batch.append(self.waiting.popleft())
        return batch

    def _hand_over(self, hold) -> None:
        """Give setpoints that must wait to hold, with their callers.

        From then on hold owns those callers: it settles each one when the request
        that carries its setpoints is decided. The worker never waits for them.
        """
        ahead: list[Request] = []  # Setpoints before them that need not wait.
        for item in list(self.waiting):
            if item.result.done() or not item.explicit:
                continue
            # Judged with those ahead, so that neither overtakes the other.
            merged, preserve = {}, set()
            for request in (*ahead, item):
                merged.update(request.explicit)
                preserve |= request.preserve
            try:
                held = hold(merged, preserve - merged.keys(), (*ahead, item))
            except Exception as err:  # noqa: BLE001 - forward to the caller
                item.result.set_exception(err)
                self.waiting.remove(item)
                continue
            if held:
                for request in (*ahead, item):
                    self.waiting.remove(request)
                ahead = []
            elif item.explicit.keys() <= {"spHeat", "spCool"}:
                ahead.append(item)
            elif item.explicit.keys() & {"operationMode", "spHeat", "spCool"}:
                return  # What follows a mode change depends on it.

    async def _run(self, dispatch, hold) -> None:
        try:
            while self.waiting:
                self._hand_over(hold)
                if not self.waiting:
                    break
                delay = self.ready_at - monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                    self._hand_over(hold)
                batch = self._take_batch()
                if not batch:
                    continue
                explicit = {k: v for item in batch for k, v in item.explicit.items()}
                preserve = set.union(*(r.preserve for r in batch)) - explicit.keys()
                self.heat_cool = any(item.heat_cool for item in batch)
                self.called = min(item.called for item in batch)
                named = [item for item in batch if "operationMode" in item.explicit]
                self.mode = named[0] if named else None
                try:
                    await dispatch(explicit, preserve, tuple(batch))
                except asyncio.CancelledError:
                    for request in batch:
                        request.result.cancel()  # Not one already accepted.
                    raise
                except Exception as err:  # noqa: BLE001 - forward errors to every caller
                    for request in batch:
                        if not request.result.done():
                            request.result.set_exception(err)
                else:
                    for request in batch:
                        if not request.result.done():
                            request.result.set_result(None)
        finally:
            self.worker = None
            self.cancel_waiting()

    def changes_waiting(self) -> bool:
        """Whether a caller waits to change the mode or a setpoint."""
        return any(
            item.explicit.keys() & {"operationMode", "spHeat", "spCool"}
            for item in self.waiting
            if not item.result.done()
        )

    def mode_went_out(self, mode: str | None) -> None:
        """The unit was told to be in `mode`. None if that may not have arrived."""
        for item in self.waiting:
            item.was = mode

    def mode_waiting(self) -> bool:
        """Whether a caller waits to change the mode."""
        return any(
            "operationMode" in item.explicit
            for item in self.waiting
            if not item.result.done()
        )

    async def send(
        self, commands: dict[str, Any], request: Callable[[], Awaitable[Any]]
    ) -> None:
        """Send, and again while the cloud refuses it because the unit was off before.

        A request with a mode is never refused for that. This turns nothing on: a unit
        that someone turned off stays off, and the refusal stands.
        """
        generation = self.generation
        while True:
            try:
                await request()
            except CommandRejected:
                again = monotonic() + SEND_GAP
                if "operationMode" in commands or again > self.turned_on + TURNING_ON:
                    raise
                while monotonic() < again:
                    await asyncio.sleep(0.5)
                    if self.mode_waiting() or self.generation != generation:
                        raise
            else:
                return

    def cancel_waiting(self) -> None:
        while self.waiting:
            self.waiting.popleft().result.cancel()

    def sent(self) -> None:
        """Measure spacing from the end of the cloud attempt, including retries."""
        self.ready_at = monotonic() + SEND_GAP
