"""Serialize writes per unit. A service caller never owns a shared HTTP request."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Any

from homeassistant.util import dt as dt_util

from .api import KumoCloudConnectionError

SEND_GAP = 5.0


@dataclass
class Request:
    explicit: dict[str, Any]
    preserve: set[str]
    result: asyncio.Future[None]
    queued_at: datetime


class CommandQueue:
    """One worker per active unit, independent of the other units."""

    def __init__(self) -> None:
        self.waiting: deque[Request] = deque()
        self.worker: asyncio.Task | None = None
        self.ready_at = 0.0
        self.generation = 0
        self.powered_off: bool | None = None
        self.last_external_off: datetime | None = None
        self.sending_off = False

    def device_removed(self) -> None:
        """Fail unsent requests and invalidate results from the old membership."""
        # Keep the worker and pacing deadline. An in-flight send may still
        # complete, even if the unit rejoins before the cloud responds.
        self.generation += 1
        self.powered_off = None
        self.last_external_off = None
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
        dispatch: Callable[[dict[str, Any], set[str], datetime], Awaitable[None]],
    ) -> None:
        result = asyncio.get_running_loop().create_future()
        explicit = {k: v for k, v in commands.items() if k not in preserve}
        self.waiting.append(Request(explicit, preserve, result, dt_util.utcnow()))
        if self.worker is None:
            worker = asyncio.create_task(self._run(dispatch))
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
            if batch and (
                "operationMode" in keys
                or "operationMode" in item.explicit
                or keys.intersection(item.explicit)
            ):
                break
            keys.update(item.explicit)
            batch.append(self.waiting.popleft())
        return batch

    async def _run(self, dispatch) -> None:
        try:
            while self.waiting:
                delay = self.ready_at - monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                batch = self._take_batch()
                if not batch:
                    continue
                explicit = {k: v for item in batch for k, v in item.explicit.items()}
                preserve = set.union(*(r.preserve for r in batch)) - explicit.keys()
                try:
                    # A mode change is always the only request in its batch.
                    await dispatch(explicit, preserve, batch[0].queued_at)
                except asyncio.CancelledError:
                    for request in batch:
                        request.result.cancel()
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

    def cancel_waiting(self) -> None:
        while self.waiting:
            self.waiting.popleft().result.cancel()

    def sent(self) -> None:
        """Measure spacing from the end of the cloud attempt, including retries."""
        self.ready_at = monotonic() + SEND_GAP
