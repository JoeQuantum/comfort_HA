"""Data update coordinator and per-device wrapper for Kumo Cloud."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CommandSuperseded,
    KumoCloudAPI,
    KumoCloudAuthError,
    KumoCloudConnectionError,
)
from .commands import CommandQueue, Request
from .const import (
    COMMAND_CACHE_TTL,
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TELEMETRY_MAX_AGE,
    DOMAIN,
    PLACEHOLDER_FIELDS,
    PLACEHOLDER_VALUE,
)
from .heat_cool import (
    CHANGED_ELSEWHERE,
    CHANGED_ON_UNIT,
    LONG_WAIT,
    NOT_READ,
    TURNED_OFF,
    HeatCoolGuard,
    accept_callers,
    fail_callers,
    may_have_arrived,
    show_settings,
)
from .heat_cool import parse_updated_at as _parse_updated_at
from .settle import SETPOINTS, commanded_mode, setpoints

if TYPE_CHECKING:
    from .push import KumoCloudPush

type KumoCloudConfigEntry = ConfigEntry["KumoCloudDataUpdateCoordinator"]

_LOGGER = logging.getLogger(__name__)

REMOVED = "Device removed while command was waiting"
STOPPED = "Not sent: the integration was unloaded"
NOT_SENT = "Not sent"


@dataclass(frozen=True)
class PendingCommand:
    """An accepted setting awaiting device confirmation, never raw telemetry."""

    value: Any
    expires_at: float
    # A record up to this updatedAt shows only the cloud's own copy of the setting.
    stamp: datetime | None = None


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


def _placeholders(record: dict[str, Any]) -> set[str]:
    """Fields of a device record that are cloud placeholders, not readings."""
    fields = {f for f in PLACEHOLDER_FIELDS if record.get(f) == PLACEHOLDER_VALUE}
    # In a placeholder record roomTemp 0 is not a reading either. A unit
    # without vanes may report airDirection "unset" on every read, so that
    # alone never touches roomTemp, and only a placeholder operationMode
    # makes a nonzero roomTemp suspect.
    if "operationMode" in fields or (
        "fanSpeed" in fields and record.get("roomTemp") == 0
    ):
        fields.add("roomTemp")
    return fields


# Device fields mirrored into the zone list's adapter, which some entities read.
_ADAPTER_FIELDS = (
    "roomTemp",
    "operationMode",
    "power",
    "fanSpeed",
    "airDirection",
    "spCool",
    "spHeat",
    "humidity",
)


def _sync_adapter(
    zones: list[dict[str, Any]], device_serial: str, device_detail: dict[str, Any]
) -> None:
    """Copy a unit's accepted device values into its zone's adapter."""
    for zone in zones:
        if (zone.get("adapter") or {}).get("deviceSerial") == device_serial:
            zone["adapter"].update(
                {f: device_detail[f] for f in _ADAPTER_FIELDS if f in device_detail}
            )
            break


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
        self.site_revision = 0
        self.devices: dict[str, dict[str, Any]] = {}
        # Record actual detail-fetch success before pending commands can make
        # an empty/failed response look like populated device data.
        self.device_update_success: dict[str, bool] = {}
        self.device_profiles: dict[str, list[dict[str, Any]]] = {}
        self.wireless_sensors: dict[str, dict[str, Any]] = {}
        self.device_statuses: dict[str, dict[str, Any]] = {}
        self.zone_notifications: dict[str, dict[str, Any]] = {}

        self.observations: dict[str, dict[str, Any]] = {}
        self.cached_commands: dict[tuple[str, str], PendingCommand] = {}
        self.command_queues: dict[str, CommandQueue] = {}
        self.guards: dict[str, HeatCoolGuard] = {}
        self.stopping = False
        self.sensors_only = False
        # Send a command again when a check finds the unit undid it. An option, off by
        # default: then the check still reads, logs and shows the unit's state.
        self.resend_undone = False
        self._incomplete: dict[str, int] = {}
        self._adapter_issue = False
        self._polls: set[asyncio.Task] = set()
        self.device_revisions: dict[str, int] = {}
        # When each held device value was current, per field, so an older
        # reading or push cannot replace a newer one.
        self._field_stamps: dict[str, dict[str, FieldStamp]] = {}
        self._pending_expiry: asyncio.TimerHandle | None = None
        self.push: KumoCloudPush | None = None

    def guard(self, device_serial: str) -> HeatCoolGuard:
        """The unit's heat/cool guard."""
        if device_serial not in self.guards:
            self.guards[device_serial] = HeatCoolGuard(self, device_serial)
        return self.guards[device_serial]

    def next_device_revision(self, device_serial: str) -> int:
        """Order reads and accepted commands before they can update device state."""
        revision = self.device_revisions.get(device_serial, 0) + 1
        self.device_revisions[device_serial] = revision
        return revision

    def _process_pending_commands(
        self,
        device_serial: str,
        device_detail: dict[str, Any],
        fields: Collection[str] | None = None,
    ) -> None:
        """Acknowledge matching values without altering the cloud response.

        With fields, only commands those fields report on are confirmed, so a
        partial update cannot confirm a setting it does not carry.
        """
        self._expire_pending_commands()
        for key, pending in list(self.cached_commands.items()):
            serial, command = key
            if serial != device_serial:
                continue
            if (
                fields is not None
                and command not in fields
                and (command != "operationMode" or "power" not in fields)
            ):
                continue
            actual = device_detail.get(command)
            if command == "operationMode":
                if actual in ("autoHeat", "autoCool"):
                    actual = "auto"
                # Some adapters retain their mode while powered off.
                if device_detail.get("power") == 0:
                    actual = "off"
            if actual == pending.value:
                del self.cached_commands[key]
                age = COMMAND_CACHE_TTL - (pending.expires_at - monotonic())
                self.guard(serial).confirmed(
                    command, pending.value, pending.stamp, age, device_detail
                )
        self._schedule_pending_expiry()

    async def _async_update_data(self) -> dict[str, Any]:
        """Keep cloud requests cancellable independently of HA's refresh task."""
        if self.stopping:
            raise asyncio.CancelledError
        poll = asyncio.create_task(self._poll_site())
        self._polls.add(poll)
        try:
            return await poll
        except KumoCloudAuthError as err:
            raise ConfigEntryAuthFailed("Cloud authentication failed") from err
        except (KumoCloudConnectionError, TimeoutError, aiohttp.ClientError, OSError) as err:
            raise UpdateFailed("Cloud site refresh failed") from err
        finally:
            self._polls.discard(poll)

    async def _poll_site(self) -> dict[str, Any]:
        """Queue detail first and share a deadline across the site's requests."""
        deadline = asyncio.get_running_loop().time() + 45
        async with asyncio.timeout_at(deadline):
            zones = await self.api.get_zones(self.site_id)
        units = {
            z["adapter"]["deviceSerial"]: z for z in zones
            if (z.get("adapter") or {}).get("deviceSerial")
        }
        slots = asyncio.Semaphore(4)

        async def read(fetch, key):
            try:
                async with asyncio.timeout_at(deadline), slots:
                    return await fetch(key)
            except KumoCloudAuthError:
                raise
            except (KumoCloudConnectionError, TimeoutError, aiohttp.ClientError, OSError, ValueError) as err:
                _LOGGER.debug("Cloud read failed (%s)", type(err).__name__)
                return None

        async def update(serial, zone):
            revision = self.next_device_revision(serial)
            started = dt_util.utcnow()
            detail = await read(self.api.get_device_details, serial) or {}
            adapter = zone["adapter"]
            observation = self.observations.setdefault(serial, {})
            observation["adapter_room_temp"] = adapter.get("roomTemp")
            missing = _placeholders(adapter) - detail.keys()
            for field in missing:
                adapter[field] = self.devices.get(serial, {}).get(field)
            if revision != self.device_revisions.get(serial):
                return
            if detail:
                observation.update(source="poll", last_poll=dt_util.utcnow().isoformat())
            self.device_update_success[serial] = bool(detail)
            detail = self._accept_read(serial, detail, started, missing)
            self._process_pending_commands(serial, detail)
            self.devices[serial] = detail
            if self.data is not None:
                # Expose a healthy unit while slower reads are still in flight.
                self.zones = [zone if z["id"] == zone["id"] else z for z in self.zones]
                self._publish_device(serial, detail)

        profiles, statuses, notifications, sensors = {}, {}, {}, {}

        async def optional(target, fetch, key):
            value = await read(fetch, key)
            if value:
                target[key] = value

        jobs = [update(serial, zone) for serial, zone in units.items()]
        for serial, zone in units.items():
            jobs.extend((
                optional(profiles, self.api.get_device_profile, serial),
                optional(statuses, self.api.get_device_status, serial),
                optional(notifications, self.api.get_zone_notification_preferences, zone["id"]),
            ))
            if zone["adapter"].get("hasSensor"):
                jobs.append(optional(sensors, self.api.get_wireless_sensor, serial))
        tasks = [asyncio.create_task(job) for job in jobs]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        # Only a successful site listing establishes removal. A failed
        # detail request still leaves the unit in the site.
        removed = self.devices.keys() - units.keys()
        if removed:
            for serial in removed:
                self.next_device_revision(serial)  # Discard outstanding readbacks.
                self._field_stamps.pop(serial, None)
                if queue := self.command_queues.get(serial):
                    queue.device_removed()
                if guard := self.guards.pop(serial, None):
                    guard.close("the unit left the site")
            for key in list(self.cached_commands):
                if key[0] in removed:
                    del self.cached_commands[key]
            self._schedule_pending_expiry()

        # A command readback or push may already have superseded a detail.
        self.zones = zones
        self.devices = {s: self.devices.get(s, {}) for s in units}
        self.observations = {s: self.observations.get(s, {}) for s in units}
        self.device_update_success = {
            s: self.device_update_success.get(s, False) for s in units
        }
        for serial in units:
            _sync_adapter(zones, serial, self.devices[serial])
            profiles.setdefault(serial, self.device_profiles.get(serial, []))
        self.device_profiles = profiles
        self.device_statuses = statuses
        self.zone_notifications = notifications
        self.wireless_sensors = sensors
        self._check_adapters()
        self.site_revision += 1
        return self._snapshot()

    def _check_adapters(self) -> None:
        """Warn once per entry after the same adapter is incomplete for three polls."""
        if not self.config_entry:
            return
        self._incomplete = {
            z["id"]: self._incomplete.get(z["id"], 0) + 1
            for z in self.zones
            if z.get("adapter") and not z["adapter"].get("deviceSerial")
        }
        if any(count >= 3 for count in self._incomplete.values()):
            if not self._adapter_issue:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    f"incomplete_adapter_{self.config_entry.entry_id}",
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="incomplete_adapter",
                    translation_placeholders={"entry": self.config_entry.title},
                )
                self._adapter_issue = True
        elif not self._incomplete:
            self._clear_adapter_issue()

    def _clear_adapter_issue(self) -> None:
        if self._adapter_issue and self.config_entry:
            ir.async_delete_issue(
                self.hass, DOMAIN, f"incomplete_adapter_{self.config_entry.entry_id}"
            )
            self._adapter_issue = False

    async def async_refresh_device(self, device_serial: str) -> None:
        """Refresh a specific device's data immediately."""
        revision = self.next_device_revision(device_serial)
        started = dt_util.utcnow()
        try:
            # Get fresh device details
            device_detail = await self.api.get_device_details(device_serial)
            if revision != self.device_revisions.get(device_serial):
                return
            self.device_update_success[device_serial] = bool(device_detail)
            if device_detail:
                self.observations.setdefault(device_serial, {})["source"] = "readback"
            device_detail = self._accept_read(device_serial, device_detail, started)

            # Process pending commands for the device
            self._process_pending_commands(device_serial, device_detail)

            self._publish_device(device_serial, device_detail)

            _LOGGER.debug("Device readback succeeded")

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
            _LOGGER.warning("Device readback failed (%s)", type(err).__name__)

    async def async_read_record(self, device_serial: str) -> dict[str, Any] | None:
        """Read a unit for its guard. None if something newer overtook the read.

        Unlike a readback, a failure is the caller's to handle and says nothing
        about the unit's availability.
        """
        revision = self.device_revisions.get(device_serial)
        started = dt_util.utcnow()
        try:
            record = await self.api.get_device_details(device_serial)
        except KumoCloudAuthError:
            self.async_auth_failed()
            raise
        if not isinstance(record, dict) or not record:
            raise KumoCloudConnectionError("Empty device record")
        if device_serial not in self.devices:
            return None
        if revision == self.device_revisions.get(device_serial):
            kept = self._accept_read(device_serial, record, started)
            self._process_pending_commands(device_serial, kept)
            self._publish_device(device_serial, kept)
        held = self.devices[device_serial]
        fields = (*SETPOINTS, "operationMode", "power", "connected", "updatedAt")
        if all(held.get(field) == record.get(field) for field in fields):
            return record
        # A poll that started meanwhile decides what is kept, but this is still what
        # the cloud held, unless a newer record is already here.
        ours, theirs = (_parse_updated_at(r.get("updatedAt")) for r in (record, held))
        return record if ours and theirs and ours > theirs else None

    def _publish_device(
        self, device_serial: str, device_detail: dict[str, Any]
    ) -> None:
        """Store one device's detail outside a full poll and notify entities."""
        self.devices[device_serial] = device_detail

        # Also update the zone data if it contains the same info
        _sync_adapter(self.zones, device_serial, device_detail)

        self.data = self._snapshot()
        # Notify all listeners without resetting the poll schedule. A push
        # source must never postpone the poll that serves as its fallback.
        self.async_update_listeners()

    def _snapshot(self) -> dict[str, Any]:
        return {
            "zones": self.zones,
            "devices": self.devices,
            "device_profiles": self.device_profiles,
            "wireless_sensors": self.wireless_sensors,
            "device_statuses": self.device_statuses,
            "zone_notifications": self.zone_notifications,
        }

    def _accept_read(
        self,
        device_serial: str,
        device_detail: dict[str, Any],
        started: datetime,
        missing: set[str] | None = None,
    ) -> dict[str, Any]:
        """Keep newer readings, including omitted humidity and placeholder fields."""
        if not device_detail:
            return device_detail
        stamp = FieldStamp(_parse_updated_at(device_detail.get("updatedAt")), started)
        current = self.devices.get(device_serial, {})
        held = self._field_stamps.get(device_serial, {})
        merged = dict(device_detail)
        stamps = dict.fromkeys(merged, stamp)
        placeholders = _placeholders(device_detail) | (missing or set())
        for field in placeholders:
            merged[field] = current.get(field)
            stamps.pop(field, None)
            if field in held and field in current:
                stamps[field] = held[field]
        for field, previous in held.items():
            # Other omissions have their own fallbacks. In particular, a missing
            # connected flag must defer to the adapter's current status.
            if field not in merged and field != "humidity":
                continue
            if field in current and not stamp.supersedes(previous):
                merged[field] = current[field]
                stamps[field] = previous
        self._field_stamps[device_serial] = stamps
        self.guard(device_serial).note_report(merged, device_detail, started=started)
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
        Each field is dropped when the held value is newer than the push, and
        so is each placeholder field.
        """
        current = self.devices.get(device_serial)
        if not current or not changes:
            return False
        placeholders = _placeholders(changes)
        if placeholders:
            _LOGGER.debug(
                "Ignoring pushed placeholder %s", sorted(placeholders),
            )
            changes = {f: v for f, v in changes.items() if f not in placeholders}
            if not changes:
                return False

        stamp = FieldStamp(
            _parse_updated_at(changes.get("updatedAt")), sent_at or dt_util.utcnow()
        )
        held = self._field_stamps.setdefault(device_serial, {})
        stale = [f for f in changes if f in held and not stamp.supersedes(held[f])]
        if stale:
            _LOGGER.debug("Ignoring stale fields %s", stale)
            changes = {f: v for f, v in changes.items() if f not in stale}
            if not changes:
                return False

        # A read already in flight compares its own stamp with these.
        for field in changes:
            held[field] = stamp

        device_detail = {**current, **changes}
        self.observations.setdefault(device_serial, {}).update(
            source="push", last_push=dt_util.utcnow().isoformat()
        )
        self.guard(device_serial).note_report(device_detail, pushed=changes)
        self._process_pending_commands(device_serial, device_detail, changes)
        self._publish_device(device_serial, device_detail)
        return True

    def async_auth_failed(self) -> None:
        """Start reauthentication for failures outside scheduled coordinator polls."""
        self.last_update_success = False
        if self.config_entry:
            self.config_entry.async_start_reauth(self.hass)
        self.async_update_listeners()

    def cache_command(
        self,
        device_serial: str,
        command: str,
        value: Any,
        stamp: datetime | None = None,
    ) -> None:
        """Track an accepted setting for a bounded confirmation window."""
        self.cached_commands[(device_serial, command)] = PendingCommand(
            value, monotonic() + COMMAND_CACHE_TTL, stamp
        )
        self._schedule_pending_expiry()

    def pending_commands(self, device_serial: str) -> dict[str, Any]:
        """Return unexpired requested settings separately from measured state."""
        self._expire_pending_commands()
        return {
            command: pending.value
            for (serial, command), pending in self.cached_commands.items()
            if serial == device_serial
        }

    def _expire_pending_commands(self) -> None:
        now = monotonic()
        for key, pending in list(self.cached_commands.items()):
            if now >= pending.expires_at:
                del self.cached_commands[key]

    def _schedule_pending_expiry(self) -> None:
        if self._pending_expiry:
            self._pending_expiry.cancel()
            self._pending_expiry = None
        if self.cached_commands:
            delay = max(
                0,
                min(p.expires_at for p in self.cached_commands.values()) - monotonic(),
            )
            self._pending_expiry = self.hass.loop.call_later(
                delay, self._pending_expired
            )

    def _pending_expired(self) -> None:
        self._pending_expiry = None
        self._expire_pending_commands()
        self._schedule_pending_expiry()
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Cancel active and queued work before unloading."""
        self.stopping = True
        workers = list(self._polls)
        for poll in workers:
            poll.cancel()
        for guard in self.guards.values():
            workers.extend(guard.close("the integration was unloaded"))
        for queue in self.command_queues.values():
            queue.cancel_waiting()
            if queue.worker:
                workers.append(queue.worker)
                queue.worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self._pending_expiry:
            self._pending_expiry.cancel()
            self._pending_expiry = None
        self._clear_adapter_issue()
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
        # A zone can remain listed with a null adapter or a replacement unit.
        for zone in self.coordinator.zones:
            adapter = zone.get("adapter") or {}
            if zone["id"] == self.zone_id and adapter.get("deviceSerial") == self.device_serial:
                return zone
        return {}

    @property
    def device_data(self) -> dict[str, Any]:
        """Get the device data."""
        # Always get fresh data from coordinator
        return self.coordinator.devices.get(self.device_serial, {})

    @property
    def room_temperature(self) -> float | None:
        """Use device telemetry for both entities, including explicit null and zero."""
        return self.device_data.get("roomTemp", self.zone_data.get("adapter", {}).get("roomTemp"))

    @property
    def control_data(self) -> dict[str, Any]:
        """What the unit was told to do, over its latest readings.

        Telemetry is not changed. A late report that undid a command does not show
        while the command can still be put right (heat_cool.py).
        """
        data = {**self.zone_data.get("adapter", {}), **self.device_data}
        pending = self.coordinator.pending_commands(self.device_serial)
        # A unit that just left the site has no guard, and must not get a new one.
        if guard := self.coordinator.guards.get(self.device_serial):
            guard.show(data, pending)
        else:
            show_settings(data, pending)
        return data

    @property
    def command_data(self) -> dict[str, Any]:
        """control_data to build a command from.

        A setpoint a late report brought back must not be copied into a command.
        """
        data = self.control_data
        if guard := self.coordinator.guards.get(self.device_serial):
            state = guard.state()
            for key in SETPOINTS:
                if key not in guard.not_accepted() and state.get(key) is not None:
                    data[key] = state[key]
        return data

    @property
    def meant_off(self) -> bool:
        """Off was just sent behind a heat/cool command that may still undo it."""
        guard = self.coordinator.guards.get(self.device_serial)
        return guard is not None and guard.meant_off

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
        return self.unavailable_reason is None

    @property
    def unavailable_reason(self) -> str | None:
        """Explain the same availability decision to diagnostics."""
        zone_data = self.zone_data
        device_data = self.device_data
        if not self.coordinator.last_update_success:
            return "site_refresh_failed"
        if not self.coordinator.device_update_success.get(self.device_serial, False):
            return "device_refresh_failed_or_empty"
        if not zone_data or not device_data:
            return "missing_zone_or_detail"

        adapter = zone_data.get("adapter", {})
        adapter_connected = adapter.get("connected", False)
        device_connected = device_data.get("connected", adapter_connected)
        if device_connected is True:
            return None

        # The cloud can report connected=False for a working device. Only
        # override it when the device response itself has recent telemetry;
        # cached commands, zone metadata, and HTTP fetch time are not proof.
        updated = _parse_updated_at(device_data.get("updatedAt"))
        if updated is None:
            return "missing_or_invalid_telemetry"
        age = (dt_util.utcnow() - updated).total_seconds()
        return None if 0 <= age <= DEVICE_TELEMETRY_MAX_AGE else "stale_or_future_telemetry"

    @property
    def name(self) -> str:
        """Return the name of the device."""
        return self.zone_data.get("name", f"Zone {self.zone_id}")

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the device."""
        return f"{self.device_serial}_{self.zone_id}"

    def validate_command(self, commands: dict[str, Any]) -> None:
        """Check both explicit and inherited setpoints before a write."""
        if not {"spHeat", "spCool"}.intersection(commands) and commands.get("operationMode") != "auto":
            return
        profile = self.profile_data or {}
        if isinstance(profile, list):
            profile = profile[0]
        for field, setting in (("spHeat", "heat"), ("spCool", "cool")):
            if field not in commands:
                continue
            value = commands[field]
            minimum = (profile.get("minimumSetPoints") or {}).get(setting, 16)
            maximum = (profile.get("maximumSetPoints") or {}).get(setting, 30)
            if (
                type(value) not in (float, int)
                or not math.isfinite(value)
                or not minimum <= value <= maximum
                or value % 0.5
            ):
                raise ServiceValidationError(
                    f"Use a {setting} setpoint from {minimum} to {maximum} °C in 0.5 °C steps"
                )
        mode = commands.get("operationMode", self.control_data.get("operationMode"))
        if mode in ("auto", "autoHeat", "autoCool") and (
            not {"spHeat", "spCool"}.issubset(commands)
            or commands["spHeat"] >= commands["spCool"]
        ):
            raise ServiceValidationError(
                "Auto mode requires a heat setpoint below the cool setpoint"
            )

    async def send_command(
        self, commands: dict[str, Any], *, preserve: set[str] | None = None
    ) -> None:
        """Queue explicit changes separately from inherited targets."""
        if self.coordinator.sensors_only:
            raise ServiceValidationError("Cloud controls are disabled in sensors-only mode")
        if self.coordinator.stopping:
            raise asyncio.CancelledError
        if self.device_serial not in self.coordinator.devices:
            raise KumoCloudConnectionError("Device is no longer on this site")
        queue = self.coordinator.command_queues.setdefault(self.device_serial, CommandQueue())
        guard = self.coordinator.guard(self.device_serial)
        guard.submit = lambda: queue.submit({}, set(), self._dispatch, self._hold)
        heat_cool = bool(setpoints(commands)) and "operationMode" not in commands
        heat_cool = heat_cool and commanded_mode(self.control_data) == "auto"
        await queue.submit(
            commands,
            preserve or set(),
            self._dispatch,
            self._hold,
            heat_cool,
            asked=self.coordinator.api.clock.now(),
            was=commanded_mode(guard.state()),
        )

    def _hold(
        self,
        explicit: dict[str, Any],
        preserve: set[str],
        callers: tuple[Request, ...],
    ) -> bool:
        """Take over setpoints that must wait for the last ones, once validated, with
        the calls that asked for them."""
        guard = self.coordinator.guard(self.device_serial)
        state = {key: self.command_data.get(key) for key in SETPOINTS}
        wanted = {key: explicit[key] for key in SETPOINTS if key in explicit}
        kept = "operationMode" in explicit and not wanted
        if kept:
            wanted = state
        reported = commanded_mode(self.coordinator.devices.get(self.device_serial, {}))
        if (
            not explicit.keys() <= {"operationMode", *SETPOINTS}
            or explicit.get("operationMode", "auto") != "auto"
            or None in wanted.values()
            # This turns on a unit that did stay off, or never got the last turn-on. Or it
            # undoes a mode someone chose elsewhere, which can show as heat/cool still.
            or (
                "operationMode" in explicit
                and reported != "auto"
                and (reported == "off" or not guard.fell_out())
            )
            or not (
                commanded_mode(guard.state()) == "auto"
                or guard.fell_out()
                or guard.still_off()
            )
        ):
            return False
        # Already in heat/cool, so a call that names that mode waits like any other.
        # First, so that an error reaches its own caller and not the next one.
        self.validate_command({**state, **wanted})
        if not guard.holds(wanted):
            return False
        guard.wait(wanted, preserve, callers, kept)
        self.coordinator.async_update_listeners()
        return True

    async def _dispatch(
        self,
        commands: dict[str, Any],
        preserve: set[str],
        batch: tuple[Request, ...] = (),
    ) -> None:
        """Send one batch of the queue; `batch` is its requests.

        The batch, and the held calls whose setpoints it takes along
        (`HeatCoolGuard.merge`), are settled as soon as the cloud accepts it, before
        the readback: an unload during that cannot undo their result. The held calls
        are settled here on every other way out too: refused, any error, cancelled.
        """
        callers: list[Request] = []
        try:
            await self._send(commands, preserve, callers, batch)
        except asyncio.CancelledError:
            fail_callers(callers, KumoCloudConnectionError(STOPPED))
            raise
        except Exception as err:
            fail_callers(callers, err)
            raise
        finally:
            fail_callers(callers, KumoCloudConnectionError(NOT_SENT))

    async def _send(
        self,
        commands: dict[str, Any],
        preserve: set[str],
        callers: list[Request],
        batch: tuple[Request, ...],
    ) -> None:
        coordinator = self.coordinator
        serial = self.device_serial
        if serial not in coordinator.devices or coordinator.stopping:
            raise KumoCloudConnectionError(REMOVED)
        guard = coordinator.guard(serial)
        queue = coordinator.command_queues[serial]
        generation = queue.generation

        def current() -> bool:
            """Whether the unit is still the one this request was for.

            A removal moves the generation and closes the guard. If the unit comes
            back, it gets a new guard: this one stays closed.
            """
            return (
                queue.generation == generation
                and not guard.closed
                and not coordinator.stopping
            )

        background = not commands  # A release or a repair: no caller waits for it.
        asked, keep = dict(commands), set(preserve)
        late, repair, taken = guard.merge(commands, preserve)
        callers.extend(taken)
        if not commands:
            return  # What was to go out went with another request.
        # What the callers asked for goes out without a range that joined it and can't.
        others = asked if late and not setpoints(asked) else {}
        still_wanted = None
        if not repair and "operationMode" not in commands and setpoints(commands):
            try:
                # Others are meant for another mode, the one that showed.
                heat_cool = late or queue.heat_cool
                if heat_cool and await guard.needs_mode():
                    still_wanted = guard.targets_wanted
            except ServiceValidationError as err:
                guard.failed(err, commands, late, {}, repair)
                fail_callers(callers, err)
                if others and current():
                    return await self._dispatch(others, keep, batch)
                raise
            if not current():
                raise KumoCloudConnectionError(REMOVED)
            shown = commanded_mode(self.control_data)
            told = commanded_mode(guard.state())
            if still_wanted:
                # It fell out of heat/cool, or never got it.
                commands["operationMode"] = "auto"
            elif shown not in (None, "off", told) and told != "off":
                # The unit has not reported the mode shown yet. The setpoints are meant
                # for it. They do not undo an off that can have come from elsewhere.
                commands["operationMode"] = shown
                still_wanted = partial(guard.still_told, told)
            elif heat_cool:
                still_wanted = guard.alone_wanted
        # Without the setpoints only kept (`preserve`): those go as found.
        explicit = {k: v for k, v in commands.items() if k not in preserve}
        before = dict(coordinator.devices[serial])
        unsent, why = False, CHANGED_ELSEWHERE
        named = queue.mode
        went_out = False  # Whether an HTTP attempt was made. Only that is spaced from.
        left_in: str | None = None  # The mode the last attempt leaves the unit in.

        def resolve() -> None:
            """Fill in the setpoints the request keeps, and check it whole.

            As the unit was told them (`HeatCoolGuard.state`: its newest record, and
            what the checks know of late reports), never a value only shown, such as one
            that still waits. Again right before each attempt, after the gate's reads.
            Nothing goes out if this raises.
            """
            nonlocal unsent
            state = guard.state()
            for key in preserve:
                if state.get(key) is None:
                    commands.pop(key, None)
                else:
                    commands[key] = state[key]
            try:
                if repair:
                    self._validate_repair(commands)
                else:
                    self.validate_command(commands)
            except ServiceValidationError:
                # A range taken along that is no range by now: the rest of the request
                # can still go out without it (below).
                unsent = True
                raise

        async def wanted() -> bool:
            nonlocal why, before
            waited = monotonic() - (named or queue).called
            if repair:
                if not await guard.repair_gate(commands, waited, self._validate_repair):
                    return False
                before = dict(coordinator.devices.get(serial, before))
                return True
            if commands.get("operationMode") == "off":
                # An off never waits for a read. A range it took along gives way to one
                # set elsewhere, as reports showed it (`HeatCoolGuard.superseded`), and
                # the off goes alone.
                if late and guard.superseded:
                    why = CHANGED_ON_UNIT
                    return False
                return True
            # An off made elsewhere may not have been seen yet.
            look_for_off = commands.get("operationMode") is not None and not (
                named and waited <= LONG_WAIT
            )
            if late or look_for_off:
                read = await guard.look_after_a_wait(waited)
                if not current():
                    raise KumoCloudConnectionError(REMOVED)
                # The unit as that read found it is what the request changes.
                before = dict(coordinator.devices[serial])
                if late and guard.superseded:
                    # A report since the hold released them showed a range set
                    # elsewhere (`HeatCoolGuard.note_report`).
                    why = CHANGED_ON_UNIT
                    return False
                if look_for_off and named and guard.turned_off_since(named):
                    why = TURNED_OFF
                    guard.turned_off()
                    return False
                if look_for_off and not named and not read:
                    why = NOT_READ
                    return False
            return still_wanted is None or still_wanted()

        async def gate() -> bool:
            """Asked right before each HTTP attempt, after any cooldown or new token.

            The one gate of every command: no await between its last look at the
            unit's membership and the request.
            """
            if not current():
                raise KumoCloudConnectionError(REMOVED)
            ok = await wanted()
            if not current():
                raise KumoCloudConnectionError(REMOVED)
            if ok and not repair:
                resolve()  # Its range as the unit has it by now. It can raise.
            return ok

        def started() -> None:
            """The transport starts an HTTP attempt now, after the gate let it through.

            Only then: a cooldown can still come between the two, and the gate is
            asked again after it. The mode it leaves the unit in is taken now: a
            removal before the answer takes the unit's record away.
            """
            nonlocal went_out, left_in
            guard.attempt(commands)
            went_out, left_in = True, guard.left_in(commands)

        send = partial(coordinator.api.send_command, serial, commands, gate, started)
        try:
            resolve()  # Early, so that a request that cannot go out fails at once.
            try:
                try:
                    await queue.send(commands, send)
                except CommandSuperseded:
                    if (
                        repair
                        or why is not CHANGED_ELSEWHERE
                        or "operationMode" in commands
                        or not guard.fell_out()
                    ):
                        raise
                    # It fell out of heat/cool while the request waited for a cooldown
                    # or a new token. The targets take heat/cool along, after the same
                    # look as above.
                    unsent = True
                    await guard.needs_mode()
                    if not current():
                        raise KumoCloudConnectionError(REMOVED) from None
                    commands["operationMode"] = explicit["operationMode"] = "auto"
                    before = dict(coordinator.devices[serial])
                    unsent, still_wanted = False, guard.targets_wanted
                    await queue.send(commands, send)
            except CommandSuperseded as err:
                unsent = True
                if not repair:
                    raise ServiceValidationError(why) from err
            finally:
                if went_out:
                    queue.sent()
            if unsent:
                guard.repair_refused()
                return
        except Exception as err:
            # The calls whose setpoints were taken along fail with this request. A part
            # sent again alone below is not theirs.
            fail_callers(callers, err)
            # The guard is this membership's own (a closed one does nothing more). The
            # queue outlives a removal: its bookkeeping, and a retry, are not touched
            # then.
            guard.failed(err, commands, late, before, repair)
            if current():
                if commands.get("operationMode") == "off" and may_have_arrived(err):
                    queue.mode_went_out(None)  # An off seen from here on may be this one.
                # A newer range from elsewhere replaced the one taken along, or it is
                # no range with the unit's other target by now, and nothing went out:
                # the rest of the request goes out without it.
                retry = asked if why is CHANGED_ON_UNIT else others
                if retry and unsent:
                    return await self._dispatch(retry, keep, batch)
            if isinstance(err, KumoCloudAuthError):
                coordinator.async_auth_failed()
                raise ConfigEntryAuthFailed("Cloud authentication failed") from err
            raise

        # The cloud took it: its calls are settled first, whatever comes after.
        for request in batch:
            if not request.result.done():
                request.result.set_result(None)
        accept_callers(callers, commands, left_in)  # As of the attempt the cloud took.
        # Never carry the acceptance across a removal into the unit's bookkeeping, even
        # if a later poll has already rediscovered this serial.
        if not current():
            return
        if mode := commands.get("operationMode"):
            queue.turned_on = -math.inf if mode == "off" else monotonic()
            queue.mode_went_out(mode)
        coordinator.next_device_revision(serial)
        stamp = guard.echo_stamp(before)
        for key, value in commands.items():
            coordinator.cache_command(serial, key, value, stamp)
        guard.sent(commands, explicit, before, repair)
        coordinator.async_update_listeners()
        if background:
            guard.read_back()  # Apart from the queue, so that an off need not wait.
            return
        await asyncio.sleep(1)
        if current():
            await coordinator.async_refresh_device(serial)

    def _validate_repair(self, payload: dict[str, Any]) -> None:
        """A repair can be one setpoint, or heat/cool without any. It must fit the
        targets it leaves alone, as the unit's newest record has them: never as shown,
        which can be a command's. A repair of another mode alone sets no target, and
        is not held to them."""
        record = self.coordinator.devices.get(self.device_serial, {})
        ranged = setpoints(payload) or payload.get("operationMode") == "auto"
        bounds = setpoints(record) if ranged else {}
        self.validate_command(
            {"operationMode": commanded_mode(record), **bounds, **payload}
        )
