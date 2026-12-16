"""Data update coordinator and per-device wrapper for Kumo Cloud."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    KumoCloudAPI,
    KumoCloudAuthError,
    KumoCloudConnectionError,
    KumoCloudError,
)
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TELEMETRY_MAX_AGE,
    DOMAIN,
    MIN_SEND_GAP,
    PENDING_WINDOW,
    WINDOW_SLACK,
)
from .pending import IN_FLIGHT, QUEUED, SENT, PendingCommand, _own_keys

if TYPE_CHECKING:
    from .push import KumoCloudPush

type KumoCloudConfigEntry = ConfigEntry["KumoCloudDataUpdateCoordinator"]

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FieldStamp:
    """When a held device value was current.

    state is the cloud's updatedAt, which can trail a change by minutes.
    seen is when the value was observed: a push's send time (its arrival
    without one), or the moment a read started.
    """

    state: datetime | None
    seen: datetime

    def supersedes(self, held: FieldStamp) -> bool:
        """Whether a value stamped like this may replace the held one."""
        if self.state and held.state and self.state != held.state:
            # Two versions of the device record: the later one wins,
            # whenever each was read or pushed.
            return self.state > held.state
        if self.state and self.state > held.seen:
            return True  # Written after the held value was observed.
        if held.state and held.state > self.seen:
            return False  # The held value was written after this one was seen.
        # Same record, or no record time to compare: the later observation wins.
        return self.seen >= held.seen


def _parse_updated_at(value: Any) -> datetime | None:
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


class KumoCloudDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Kumo Cloud data."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: KumoCloudAPI,
        site_id: str,
        *,
        config_entry: KumoCloudConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            config_entry=config_entry,
        )
        self.api = api
        self.site_id = site_id
        self.zones: list[dict[str, Any]] = []
        self.devices: dict[str, dict[str, Any]] = {}
        # Record actual detail-fetch success before pending commands can make
        # an empty/failed response look like populated device data.
        self.device_update_success: dict[str, bool] = {}
        self.device_profiles: dict[str, list[dict[str, Any]]] = {}
        self.wireless_sensors: dict[str, dict[str, Any]] = {}
        self.device_statuses: dict[str, dict[str, Any]] = {}
        self.zone_notifications: dict[str, dict[str, Any]] = {}

        # Commands per unit, oldest first, until a read shows them. Shown over
        # self.devices, which holds only what the cloud reported.
        self.pending: dict[str, list[PendingCommand]] = {}
        self.command_locks: dict[str, asyncio.Lock] = {}
        # Event-loop time of the last send attempt to each unit.
        self._last_send: dict[str, float] = {}
        self._windows: dict[str, CALLBACK_TYPE] = {}
        self._shut_down = False
        self.device_revisions: dict[str, int] = {}
        # When each held device value was current, per field, so an older
        # reading or push cannot replace a newer one.
        self._field_stamps: dict[str, dict[str, FieldStamp]] = {}
        self.push: KumoCloudPush | None = None

    def next_device_revision(self, device_serial: str) -> int:
        """Order reads and accepted commands before they can update device state."""
        revision = self.device_revisions.get(device_serial, 0) + 1
        self.device_revisions[device_serial] = revision
        return revision

    def _clear_shown(
        self,
        device_serial: str,
        read: dict[str, Any],
        kept: dict[str, Any],
        read_from: float,
    ) -> None:
        """Clear the leading accepted commands a successful read shows.

        Only a read clears a command; a push or a held value never does, so a
        lagging read cannot bring the old value back with nothing pending over
        it. The read itself and the record kept must both show the command, and
        only keys no later accepted command sets again count: a value set again
        may never be reported. A report from before set-A-then-set-B may show
        neither, so it must not clear B (it can, when B sets A's setting back
        to the value that report holds).

        `read_from` is the loop time the read was started: it cannot show a
        command accepted after that. (The revision bump on acceptance already
        discards such a read; a command kept after its sender was cancelled
        mid-send is accepted without one.)

        A command whose window has ended (window_over_at) is dropped by a
        successful read started after that, shown or not, in the same step as
        the commands behind it that the read shows: dropped later, its old
        value could show again for a moment. A read started before the window
        ended may hold the value from before the command, so it cannot drop
        it. _end_window drops it after the window's read whether or not that
        read succeeds.
        """
        queue = self.pending.get(device_serial, [])
        cleared = False
        while queue and queue[0].state == SENT and queue[0].accepted_at <= read_from:
            command = queue[0]
            keys = _own_keys(command, queue[1:])
            ended = (
                command.window_over_at is not None
                and read_from >= command.window_over_at
            )
            if not (
                ended or (command.shown_by(read, keys) and command.shown_by(kept, keys))
            ):
                break
            queue.pop(0)
            cleared = True
        if cleared:
            # The timer may have been armed for the head that went.
            self._reschedule_window(device_serial)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Kumo Cloud."""
        try:
            # Get zones for the site
            zones = await self.api.get_zones(self.site_id)

            # Get device details for each zone
            devices = {}
            revisions = {}
            started = {}
            read_from = {}
            device_update_success = {}
            device_profiles = {}
            wireless_sensors = {}
            device_statuses = {}
            zone_notifications = {}

            for zone in zones:
                if zone.get("adapter"):
                    device_serial = zone["adapter"]["deviceSerial"]
                    revisions[device_serial] = self.next_device_revision(device_serial)
                    started[device_serial] = dt_util.utcnow()
                    read_from[device_serial] = self.hass.loop.time()
                    zone_id = zone["id"]
                    has_sensor = zone["adapter"].get("hasSensor", False)

                    # Build task list - fetch everything in parallel
                    task_keys = ["detail", "profile", "status", "notifications"]
                    tasks = [
                        self.api.get_device_details(device_serial),
                        self.api.get_device_profile(device_serial),
                        self.api.get_device_status(device_serial),
                        self.api.get_zone_notification_preferences(zone_id),
                    ]
                    # Also fetch wireless sensor data if the zone has one
                    if has_sensor:
                        task_keys.append("sensor")
                        tasks.append(self.api.get_wireless_sensor(device_serial))

                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    # Process results by key
                    result_map = {}
                    for key, result in zip(task_keys, results):
                        if isinstance(result, KumoCloudAuthError):
                            raise result
                        if isinstance(result, asyncio.CancelledError):
                            raise result
                        if isinstance(result, Exception):
                            _LOGGER.debug(
                                "Failed to fetch %s for %s: %s",
                                key,
                                device_serial,
                                result,
                            )
                            result_map[key] = None
                        else:
                            result_map[key] = result

                    device_detail = result_map.get("detail") or {}
                    device_update_success[device_serial] = bool(device_detail)

                    devices[device_serial] = device_detail
                    # Capabilities are stable metadata. A failed/empty optional
                    # response must not disable controls on an otherwise online unit.
                    device_profiles[device_serial] = result_map.get(
                        "profile"
                    ) or self.device_profiles.get(device_serial, [])

                    if result_map.get("status"):
                        device_statuses[device_serial] = result_map["status"]

                    if result_map.get("notifications"):
                        zone_notifications[zone_id] = result_map["notifications"]

                    if has_sensor and result_map.get("sensor"):
                        wireless_sensors[device_serial] = result_map["sensor"]

            # A poll can overlap another read or an accepted command while fetching
            # other endpoints/units. Only the latest request may publish device state.
            for serial, detail in devices.items():
                if revisions[serial] != self.device_revisions.get(serial, 0):
                    devices[serial] = self.devices.get(serial, {})
                    device_update_success[serial] = self.device_update_success.get(
                        serial, False
                    )
                else:
                    devices[serial] = kept = self._accept_read(
                        serial, detail, started[serial]
                    )
                    if detail:
                        self._clear_shown(serial, detail, kept, read_from[serial])

            # A unit gone from the zone list takes its commands with it.
            for gone in set(self.pending) - set(devices):
                del self.pending[gone]
                self._reschedule_window(gone)

            # Store the data for access by entities
            self.zones = zones
            self.devices = devices
            self.device_update_success = device_update_success
            self.device_profiles = device_profiles
            self.wireless_sensors = wireless_sensors
            self.device_statuses = device_statuses
            self.zone_notifications = zone_notifications

            return {
                "zones": zones,
                "devices": devices,
                "device_profiles": device_profiles,
                "wireless_sensors": wireless_sensors,
                "device_statuses": device_statuses,
                "zone_notifications": zone_notifications,
            }

        except KumoCloudAuthError as err:
            # The API has already attempted bounded recovery. Let HA reauthorize.
            raise ConfigEntryAuthFailed("Cloud authentication failed") from err
        except KumoCloudConnectionError as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            raise UpdateFailed(f"Connection error: {err}") from err

    async def async_refresh_device(self, device_serial: str) -> None:
        """Refresh a specific device's data immediately."""
        revision = self.next_device_revision(device_serial)
        started = dt_util.utcnow()
        read_from = self.hass.loop.time()
        try:
            # Get fresh device details
            device_detail = await self.api.get_device_details(device_serial)
            if revision != self.device_revisions.get(device_serial):
                return
            self.device_update_success[device_serial] = bool(device_detail)
            kept = self._accept_read(device_serial, device_detail, started)
            if device_detail:
                self._clear_shown(device_serial, device_detail, kept, read_from)

            self._publish_device(device_serial, kept)

            _LOGGER.debug("Refreshed device %s data", device_serial)

        except KumoCloudAuthError as err:
            # Authentication is account-wide, even when this read was superseded.
            self.device_update_success[device_serial] = False
            self.async_auth_failed()
            raise ConfigEntryAuthFailed("Cloud authentication failed") from err
        except (
            TimeoutError,
            KumoCloudConnectionError,
            aiohttp.ClientError,
            OSError,
        ) as err:
            if revision != self.device_revisions.get(device_serial):
                return
            self.device_update_success[device_serial] = False
            self.async_update_listeners()
            _LOGGER.warning("Failed to refresh device %s: %s", device_serial, err)

    def _publish_device(
        self, device_serial: str, device_detail: dict[str, Any]
    ) -> None:
        """Store one device's detail outside a full poll and notify entities."""
        self.devices[device_serial] = device_detail

        # Also update the zone data if it contains the same info
        for zone in self.zones:
            if zone.get("adapter") and zone["adapter"]["deviceSerial"] == device_serial:
                # Update adapter data with fresh device data
                zone["adapter"].update(
                    {
                        "roomTemp": device_detail.get("roomTemp"),
                        "operationMode": device_detail.get("operationMode"),
                        "power": device_detail.get("power"),
                        "fanSpeed": device_detail.get("fanSpeed"),
                        "airDirection": device_detail.get("airDirection"),
                        "spCool": device_detail.get("spCool"),
                        "spHeat": device_detail.get("spHeat"),
                        "humidity": device_detail.get("humidity"),
                    }
                )
                break

        # Update the coordinator's data dict
        self.data = {
            "zones": self.zones,
            "devices": self.devices,
            "device_profiles": self.device_profiles,
            "wireless_sensors": self.wireless_sensors,
            "device_statuses": self.device_statuses,
            "zone_notifications": self.zone_notifications,
        }

        # Notify all listeners without resetting the poll schedule. A push
        # source must never postpone the poll that serves as its fallback.
        self.async_update_listeners()

    def _accept_read(
        self,
        device_serial: str,
        device_detail: dict[str, Any],
        started: datetime,
    ) -> dict[str, Any]:
        """Keep each held value that is newer than the read's."""
        if not device_detail:
            return device_detail
        stamp = FieldStamp(_parse_updated_at(device_detail.get("updatedAt")), started)
        current = self.devices.get(device_serial, {})
        held = self._field_stamps.get(device_serial, {})
        merged = dict(device_detail)
        stamps = {}
        for field in merged:
            previous = held.get(field)
            if previous and field in current and not stamp.supersedes(previous):
                merged[field] = current[field]
                stamps[field] = previous
            else:
                stamps[field] = stamp
        self._field_stamps[device_serial] = stamps
        return merged

    def apply_push_update(
        self,
        device_serial: str,
        changes: dict[str, Any],
        sent_at: datetime | None = None,
    ) -> bool:
        """Merge pushed device values into the last read detail.

        A push needs a read baseline and never decides availability by
        itself: entities still require the last poll to have succeeded.
        Each field is dropped when the held value is newer than the push.
        """
        current = self.devices.get(device_serial)
        if not current or not changes:
            return False

        stamp = FieldStamp(
            _parse_updated_at(changes.get("updatedAt")), sent_at or dt_util.utcnow()
        )
        held = self._field_stamps.setdefault(device_serial, {})
        stale = [f for f in changes if f in held and not stamp.supersedes(held[f])]
        if stale:
            _LOGGER.debug("Ignoring stale %s for %s", stale, device_serial)
            changes = {f: v for f, v in changes.items() if f not in stale}
            if not changes:
                return False

        # A read already in flight compares its own stamp with these.
        for field in changes:
            held[field] = stamp

        # Never clears a command: only a read does (see _clear_shown).
        self._publish_device(device_serial, {**current, **changes})
        return True

    def async_auth_failed(self) -> None:
        """Start reauthentication for failures outside scheduled coordinator polls."""
        self.last_update_success = False
        if self.config_entry:
            self.config_entry.async_start_reauth(self.hass)
        self.async_update_listeners()

    def pending_commands(self, device_serial: str) -> dict[str, Any]:
        """Return requested settings no read has shown yet, separately from
        measured state. Later commands win per key."""
        requested: dict[str, Any] = {}
        for command in self.pending.get(device_serial, []):
            requested.update(command.commands)
        return requested

    @callback
    def _drop_pending(self, device_serial: str, commands: list[PendingCommand]) -> None:
        """Take commands off the unit's queue (PendingCommand compares by identity)."""
        queue = self.pending.get(device_serial, [])
        queue[:] = [c for c in queue if c not in commands]
        self._reschedule_window(device_serial)

    @callback
    def _reschedule_window(self, device_serial: str) -> None:
        """Arm the timer for the unit's earliest window still running.

        Each command's window ends PENDING_WINDOW after the cloud accepted it.
        """
        if cancel := self._windows.pop(device_serial, None):
            cancel()
        queue = self.pending.get(device_serial)
        if not queue:
            self.pending.pop(device_serial, None)
            return
        # Only accepted commands whose window has not ended: an unsent one gets
        # its window when the cloud accepts it, and an ended one's read is out.
        sent = [c for c in queue if c.state == SENT and c.window_over_at is None]
        if self._shut_down or not sent:
            return
        oldest = min(c.accepted_at for c in sent)
        delay = max(oldest + PENDING_WINDOW - self.hass.loop.time(), 0)

        @callback
        def _expire(_now: Any) -> None:
            self._windows.pop(device_serial, None)
            # Only commands whose own window has ended (or ends within the
            # slack, which also covers the timer firing a little early).
            # Commands not sent yet belong to a running call, which removes
            # them itself if they are never sent; ended ones have a read out.
            end = self.hass.loop.time() + WINDOW_SLACK
            expired = [
                c
                for c in self.pending.get(device_serial, [])
                if c.state == SENT
                and c.window_over_at is None
                and c.accepted_at + PENDING_WINDOW <= end
            ]
            if not expired:
                self._reschedule_window(device_serial)
                return
            for command in expired:
                command.window_over_at = self.hass.loop.time()
            end_window = self._end_window(device_serial, expired)
            name = f"kumo_cloud window refresh {device_serial}"
            if self.config_entry:
                # Cancelled with the entry when it unloads.
                self.config_entry.async_create_background_task(
                    self.hass, end_window, name
                )
            else:
                self.hass.async_create_background_task(end_window, name)

        self._windows[device_serial] = async_call_later(self.hass, delay, _expire)

    async def _end_window(
        self, device_serial: str, expired: list[PendingCommand]
    ) -> None:
        """Read the units, then drop the expired commands no read showed.

        Read first, so the entity never shows the old value for a moment when
        the read is about to show the command done. Dropped even if the read
        raises or is cancelled: their window is marked over, so no later
        window would drop them. The read also clears the commands behind them
        that it shows (see _clear_shown).
        """
        try:
            await self.async_refresh()
        finally:
            self._drop_pending(device_serial, expired)
            self.async_update_listeners()

    async def async_send(self, device_serial: str, commands: dict[str, Any]) -> None:
        """Send one call's commands to a unit, after the calls before it.

        The commands show immediately. Sends to a unit go one at a time, at least
        MIN_SEND_GAP apart; commands queued behind a send go out together in
        the next one (last write wins per key). Each caller gets its own
        result: a refused send raises in every call whose commands it carried,
        and a cancelled caller takes no other caller's commands with it.
        """
        entry = PendingCommand(dict(commands))
        try:
            self.pending.setdefault(device_serial, []).append(entry)
            self._reschedule_window(device_serial)
            self.async_update_listeners()
            lock = self.command_locks.setdefault(device_serial, asyncio.Lock())
            async with lock:
                if entry.state == QUEUED:
                    await self._send_queued(device_serial, entry)
        except BaseException:
            if entry.state == QUEUED:
                self._drop_pending(device_serial, [entry])
            elif entry.state == IN_FLIGHT:
                # Another caller's send carries it; if that send is cancelled
                # too, nobody is left to send it again.
                entry.abandoned = True
            self.async_update_listeners()
            raise
        if entry.error is not None:
            raise entry.error

    async def _send_queued(self, device_serial: str, owner: PendingCommand) -> None:
        """Send every queued command of the unit as one batch. Caller holds the lock."""
        loop = self.hass.loop
        last = self._last_send.get(device_serial)
        wait = 0 if last is None else last + MIN_SEND_GAP - loop.time()
        if wait > 0:
            _LOGGER.debug("Rate limiting device %s: waiting %.1fs", device_serial, wait)
            await asyncio.sleep(wait)
        batch = [c for c in self.pending.get(device_serial, []) if c.state == QUEUED]
        if owner not in batch:
            # A poll dropped the unit's queue during the wait (the unit left the
            # account). Sending would send nothing, or another call's commands,
            # and report success.
            raise KumoCloudError(
                f"Unit {device_serial} was dropped from the account "
                "while the command waited"
            )
        to_send: dict[str, Any] = {}
        for command in batch:
            to_send.update(command.commands)
            command.state = IN_FLIGHT
        try:
            await self.api.send_command(device_serial, to_send)
        except Exception as err:
            failure: BaseException = err
            if isinstance(err, KumoCloudAuthError):
                self.async_auth_failed()
                failure = ConfigEntryAuthFailed("Cloud authentication failed")
                failure.__cause__ = err
            _LOGGER.debug("Command to %s failed: %s", device_serial, err)
            for command in batch:
                command.error = failure
            self._drop_pending(device_serial, batch)
            self.async_update_listeners()
            return
        except BaseException:
            # Cancelled while the request was out: it may have arrived. The
            # owner's command is kept as sent, with a fresh window: its own
            # keys, with the values the request carried (a later command merged
            # into the send wins over its own). The others go back to the queue
            # for their own callers, unless those are gone.
            for command in batch:
                command.state = QUEUED
            owner.commands = {key: to_send[key] for key in owner.commands}
            owner.accept(loop.time())
            self._drop_pending(device_serial, [c for c in batch if c.abandoned])
            raise
        finally:
            self._last_send[device_serial] = loop.time()

        # The window runs from acceptance, not from the request: a command that
        # waited out the gap still gets the whole window to be reported.
        accepted = loop.time()
        for command in batch:
            command.accept(accepted)
        # A read that started before acceptance may not publish.
        self.next_device_revision(device_serial)
        self._reschedule_window(device_serial)

        # Failed readback does not make an accepted command a rejected one.
        # Skipped while a newer command waits to go out.
        await asyncio.sleep(1)
        if not any(c.state == QUEUED for c in self.pending.get(device_serial, [])):
            await self.async_refresh_device(device_serial)

    async def async_shutdown(self) -> None:
        """Cancel the pending-command windows when the entry unloads."""
        self._shut_down = True
        for cancel in self._windows.values():
            cancel()
        self._windows = {}
        await super().async_shutdown()


class KumoCloudDevice:
    """Representation of a Kumo Cloud device."""

    def __init__(
        self,
        coordinator: KumoCloudDataUpdateCoordinator,
        zone_id: str,
        device_serial: str,
    ) -> None:
        """Initialize the device."""
        self.coordinator = coordinator
        self.zone_id = zone_id
        self.device_serial = device_serial
        self._zone_data: dict[str, Any] | None = None
        self._device_data: dict[str, Any] | None = None
        self._profile_data: list[dict[str, Any]] | None = None

    @property
    def zone_data(self) -> dict[str, Any]:
        """Get the zone data."""
        # Always get fresh data from coordinator
        for zone in self.coordinator.zones:
            if zone["id"] == self.zone_id:
                return zone
        return {}

    @property
    def device_data(self) -> dict[str, Any]:
        """Get the device data."""
        # Always get fresh data from coordinator
        return self.coordinator.devices.get(self.device_serial, {})

    @property
    def control_data(self) -> dict[str, Any]:
        """Combine latest readings and pending controls without changing telemetry."""
        pending = self.coordinator.pending_commands(self.device_serial)
        data = {**self.zone_data.get("adapter", {}), **self.device_data, **pending}
        if "operationMode" in pending:
            data["power"] = 0 if pending["operationMode"] == "off" else 1
        return data

    @property
    def profile_data(self) -> list[dict[str, Any]]:
        """Get the device profile data."""
        # Always get fresh data from coordinator
        return self.coordinator.device_profiles.get(self.device_serial, [])

    @property
    def has_wireless_sensor(self) -> bool:
        """Return True if this device has a wireless sensor attached."""
        zone = self.zone_data
        adapter = zone.get("adapter", {})
        return adapter.get("hasSensor", False)

    @property
    def wireless_sensor_data(self) -> dict[str, Any] | None:
        """Get the wireless sensor data (battery, temp, humidity, rssi)."""
        return self.coordinator.wireless_sensors.get(self.device_serial)

    @property
    def device_status_data(self) -> dict[str, Any] | None:
        """Get device status data (firmware, WiFi signal, router info)."""
        return self.coordinator.device_statuses.get(self.device_serial)

    @property
    def zone_notification_data(self) -> dict[str, Any] | None:
        """Get zone notification preferences (filter reminders, alert settings)."""
        return self.coordinator.zone_notifications.get(self.zone_id)

    @property
    def available(self) -> bool:
        """Require a successful refresh and evidence the device is online."""
        zone_data = self.zone_data
        device_data = self.device_data
        if (
            not self.coordinator.last_update_success
            or not self.coordinator.device_update_success.get(self.device_serial, False)
            or not zone_data
            or not device_data
        ):
            return False

        adapter = zone_data.get("adapter", {})
        adapter_connected = adapter.get("connected", False)
        device_connected = device_data.get("connected", adapter_connected)
        if device_connected is True:
            return True

        # The cloud can report connected=False for a working device. Only
        # override it when the device response itself has recent telemetry;
        # cached commands, zone metadata, and HTTP fetch time are not proof.
        updated = _parse_updated_at(device_data.get("updatedAt"))
        if updated is None:
            return False
        age = (dt_util.utcnow() - updated).total_seconds()
        return 0 <= age <= DEVICE_TELEMETRY_MAX_AGE

    @property
    def name(self) -> str:
        """Return the name of the device."""
        return self.zone_data.get("name", f"Zone {self.zone_id}")

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the device."""
        return f"{self.device_serial}_{self.zone_id}"

    async def send_command(self, commands: dict[str, Any]) -> None:
        """Send a command; see KumoCloudDataUpdateCoordinator.async_send."""
        await self.coordinator.async_send(self.device_serial, commands)
