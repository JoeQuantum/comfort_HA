"""Cloud push updates over the Kumo Cloud Socket.IO service.

The Comfort app receives device changes over Socket.IO. This client subscribes
to the same events and merges them into the coordinator's polled data. The
60-second poll keeps running unchanged, so any push failure falls back to it.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from time import monotonic
from typing import Any

import socketio
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .api import KumoCloudAPI, KumoCloudAuthError, KumoCloudError
from .const import (
    PUSH_CONNECT_TIMEOUT,
    PUSH_DEVICE_FIELDS,
    PUSH_RECONNECT_MAX,
    PUSH_RECONNECT_MIN,
    SOCKET_URL,
)
from .coordinator import KumoCloudDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

DEVICE_UPDATE = "device_update"
DEVICE_STATUS = "device_status_v2"
# connect_error texts that mean the cloud rejected the access token.
_AUTH_HINTS = ("auth", "token", "jwt", "expired", "unauthor", "401")


def _user_id(token: str) -> str | None:
    """Read the account id claim from an access token (not verified)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError, binascii.Error):
        return None
    user_id = claims.get("id") if isinstance(claims, dict) else None
    return None if user_id is None else str(user_id)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt_util.parse_datetime(value)
    except (ValueError, OverflowError):
        return None
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed


class KumoCloudPush:
    """Own one Socket.IO connection and reconnect it with backoff."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: KumoCloudAPI,
        coordinator: KumoCloudDataUpdateCoordinator,
        *,
        client_factory: Callable[..., Any] = socketio.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        url: str = SOCKET_URL,
    ) -> None:
        """Initialize the push client; start() connects in the background."""
        self.hass = hass
        self.api = api
        self.coordinator = coordinator
        self._factory = client_factory
        self._sleep = sleep
        self._url = url
        self._client: Any = None
        self._connected = False
        self._connected_at = 0.0
        self._disconnected = asyncio.Event()
        self._subscribed: set[str] = set()
        self._account_subscribed = False
        self._last_event_time: dict[tuple[str, str], datetime] = {}
        self._token_generation: int | None = None
        self._auth_rejected = False
        self._task: asyncio.Task[None] | None = None
        self._remove_listener: CALLBACK_TYPE | None = None
        self.connects = 0
        self.events = 0
        self.last_event: float | None = None

    @property
    def connected(self) -> bool:
        """Return True while the socket is connected."""
        return self._connected

    @property
    def subscribed(self) -> frozenset[str]:
        """Device serials subscribed on the live connection."""
        return frozenset(self._subscribed)

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Connection state without identifiers."""
        return {
            "connected": self._connected,
            "subscribed_devices": len(self._subscribed),
            "connects": self.connects,
            "events": self.events,
            "seconds_since_last_event": (
                None
                if self.last_event is None
                else round(monotonic() - self.last_event)
            ),
        }

    @callback
    def start(self) -> None:
        """Connect in the background; setup never waits for the socket."""
        self._remove_listener = self.coordinator.async_add_listener(
            self._handle_coordinator_update
        )
        self._task = self.hass.async_create_background_task(
            self._run(), "kumo_cloud push"
        )

    async def async_stop(self) -> None:
        """Disconnect and stop reconnecting."""
        if self._remove_listener:
            self._remove_listener()
            self._remove_listener = None
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task})
        await self._drop_client()

    async def _run(self) -> None:
        """Connect, wait for a disconnect, back off, repeat."""
        delay = PUSH_RECONNECT_MIN
        while True:
            try:
                await self._connect()
            except KumoCloudAuthError:
                # The poll owns reauthentication; retry once it has new tokens.
                _LOGGER.debug("Cloud push waiting for authentication")
            except Exception as err:  # noqa: BLE001 - the poll is the fallback
                _LOGGER.debug("Cloud push connect failed: %s", type(err).__name__)
            else:
                await self._disconnected.wait()
                if monotonic() - self._connected_at >= PUSH_RECONNECT_MAX:
                    delay = PUSH_RECONNECT_MIN
            await self._drop_client()
            if self._auth_rejected:
                await self._refresh_rejected_token()
            await self._sleep(delay)
            delay = min(delay * 2, PUSH_RECONNECT_MAX)

    async def _refresh_rejected_token(self) -> None:
        """Rotate the token the socket rejected, unless a request already did."""
        self._auth_rejected = False
        try:
            await self.api.refresh_access_token(generation=self._token_generation)
        except KumoCloudError as err:
            _LOGGER.debug("Cloud push token refresh failed: %s", type(err).__name__)

    async def _connect(self) -> None:
        client = self._factory(reconnection=False, logger=False, engineio_logger=False)
        self._register(client)
        self._client = client
        self._disconnected.clear()
        await client.connect(
            self._url,
            headers=self._headers,
            auth=self._auth,
            transports=["websocket", "polling"],
            wait_timeout=PUSH_CONNECT_TIMEOUT,
        )

    async def _drop_client(self) -> None:
        client, self._client = self._client, None
        self._connected = False
        self._subscribed.clear()
        self._account_subscribed = False
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001 - already giving the client up
            _LOGGER.debug("Cloud push disconnect failed: %s", type(err).__name__)

    async def _token(self) -> str:
        """A current token per connect attempt; python-socketio calls this."""
        token = await self.api.async_get_access_token()
        self._token_generation = self.api.token_generation
        return token

    async def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self._token()}"}

    async def _auth(self) -> dict[str, str]:
        return {"token": await self._token()}

    def _register(self, client: Any) -> None:
        async def on_connect() -> None:
            if client is self._client:
                await self._on_connect()

        async def on_disconnect(*_: Any) -> None:
            if client is self._client:
                self._on_disconnect()

        async def on_connect_error(data: Any = None, *_: Any) -> None:
            if client is self._client:
                self._on_connect_error(data)

        def handler(event: str) -> Callable[..., Awaitable[None]]:
            async def handle(payload: Any = None, *_: Any) -> None:
                if client is self._client:
                    self._on_event(event, payload)

            return handle

        client.on("connect", on_connect)
        client.on("disconnect", on_disconnect)
        client.on("connect_error", on_connect_error)
        client.on(DEVICE_UPDATE, handler(DEVICE_UPDATE))
        client.on(DEVICE_STATUS, handler(DEVICE_STATUS))

    async def _on_connect(self) -> None:
        _LOGGER.debug("Cloud push connected")
        self._connected = True
        self._connected_at = monotonic()
        self.connects += 1
        self._subscribed.clear()
        self._account_subscribed = False
        await self._sync_subscriptions()

    def _on_disconnect(self) -> None:
        _LOGGER.debug("Cloud push disconnected")
        self._connected = False
        self._subscribed.clear()
        self._account_subscribed = False
        self._disconnected.set()

    def _on_connect_error(self, data: Any) -> None:
        text = str(data).lower()
        if any(hint in text for hint in _AUTH_HINTS):
            self._auth_rejected = True
        _LOGGER.debug(
            "Cloud push connect error: %s",
            "authentication" if self._auth_rejected else "connection",
        )

    def _on_event(self, event: str, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return
        serial = payload.get("deviceSerial")
        if not isinstance(serial, str) or serial not in self._subscribed:
            return

        # Events carry the cloud's send time. Drop one older than the last
        # applied event of the same kind for this device.
        sent = _parse_time(payload.get("date"))
        if sent is not None:
            key = (serial, event)
            last = self._last_event_time.get(key)
            if last is not None and sent < last:
                _LOGGER.debug("Ignoring out-of-order %s for %s", event, serial)
                return
            self._last_event_time[key] = sent

        if event == DEVICE_STATUS:
            status = payload.get("status")
            changes = (
                {"connected": status == "connected"} if isinstance(status, str) else {}
            )
        else:
            changes = {
                key: payload[key]
                for key in PUSH_DEVICE_FIELDS
                if payload.get(key) is not None
            }
        # Keep boolean evidence for comparison with local readings. Capability
        # and display configuration fields are not live operating state.
        if isinstance(payload.get("standby"), bool):
            self.coordinator.observations.setdefault(serial, {}).update(
                push_standby=payload["standby"],
                push_standby_at=(sent or dt_util.utcnow()).isoformat(),
            )
        self.events += 1
        self.last_event = monotonic()
        if self.coordinator.apply_push_update(serial, changes, sent):
            _LOGGER.debug("Applied %s %s for %s", event, sorted(changes), serial)

    def _wanted(self) -> set[str]:
        # Every adapter in the last zone list, including one whose detail
        # read just failed: a failed poll must not drop its subscription.
        return set(self.coordinator.devices)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow devices added or removed by a poll, and retry failed sends."""
        if not self._connected:
            return
        if self._wanted() != self._subscribed or not self._account_subscribed:
            self.hass.async_create_background_task(
                self._sync_subscriptions(), "kumo_cloud push subscriptions"
            )

    async def _sync_subscriptions(self) -> None:
        """Subscribe what is missing; a failed send is retried on the next poll."""
        if not self._account_subscribed:
            user_id = _user_id(self.api.access_token or "")
            # A token without an account id has nothing to subscribe.
            self._account_subscribed = not user_id or await self._emit(
                "subscribe", ("", user_id)
            )
        wanted = self._wanted()
        for serial in sorted(self._subscribed - wanted):
            self._subscribed.discard(serial)
            self._last_event_time.pop((serial, DEVICE_UPDATE), None)
            self._last_event_time.pop((serial, DEVICE_STATUS), None)
            await self._emit("unsubscribe", serial)
        for serial in sorted(wanted - self._subscribed):
            if not self._connected:
                return
            # Claim the serial first so a concurrent sync skips it.
            self._subscribed.add(serial)
            sent = (
                await self._emit("subscribe", serial)
                and await self._emit(DEVICE_STATUS, serial)
                # Ask the adapter for its current state, as the app does on open.
                and await self._emit("force_adapter_request", (serial, "iuStatus"))
            )
            if not sent:
                self._subscribed.discard(serial)

    async def _emit(self, event: str, data: Any) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            await client.emit(event, data)
        except Exception as err:  # noqa: BLE001 - the poll is the fallback
            _LOGGER.debug("Cloud push emit %s failed: %s", event, type(err).__name__)
            return False
        return True
