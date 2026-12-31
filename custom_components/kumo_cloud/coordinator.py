"""Data update coordinator and per-device wrapper for Kumo Cloud."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import KumoCloudAPI, KumoCloudAuthError, KumoCloudConnectionError
from .commands import CommandQueue
from .const import (
    COMMAND_CACHE_TTL,
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TELEMETRY_MAX_AGE,
    DOMAIN,
    PLACEHOLDER_FIELDS,
    PLACEHOLDER_VALUE,
)

if TYPE_CHECKING:
    from .push import KumoCloudPush

type KumoCloudConfigEntry = ConfigEntry["KumoCloudDataUpdateCoordinator"]

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingCommand:
    """An accepted setting awaiting device confirmation, never raw telemetry."""

    value: Any
    expires_at: float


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


def _powered_off(detail: dict[str, Any]) -> bool | None:
    """An adapter may keep its running mode while powered off."""
    if detail.get("power") == 0 or detail.get("operationMode") == "off":
        return True
    if detail.get("power") == 1 or detail.get("operationMode"):
        return False
    return None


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
        self.stopping = False
        self.sensors_only = False
        self._incomplete: dict[str, int] = {}
        self._adapter_issue = False
        self._polls: set[asyncio.Task] = set()
        self.device_revisions: dict[str, int] = {}
        # When each held device value was current, per field, so an older
        # reading or push cannot replace a newer one.
        self._field_stamps: dict[str, dict[str, FieldStamp]] = {}
        self._pending_expiry: asyncio.TimerHandle | None = None
        self.push: KumoCloudPush | None = None

    def next_device_revision(self, device_serial: str) -> int:
        """Order reads and accepted commands before they can update device state."""
        revision = self.device_revisions.get(device_serial, 0) + 1
        self.device_revisions[device_serial] = revision
        return revision

    def _observe_off(self, serial: str, detail: dict[str, Any]) -> None:
        """Remember a transition in accepted telemetry, never a repeated OFF."""
        queue = self.command_queues.get(serial)
        if queue is None or (off := _powered_off(detail)) is None:
            return
        was_running = queue.powered_off is False
        queue.powered_off = off
        if not was_running or not off or queue.sending_off:
            return
        pending = self.cached_commands.get((serial, "operationMode"))
        if pending and pending.value == "off":
            # A delayed confirmation of our own OFF can follow a newer turn-on.
            return
        stamps = self._field_stamps.get(serial, {})
        for field, value in (("power", 0), ("operationMode", "off")):
            if detail.get(field) == value and (stamp := stamps.get(field)):
                # A late report may predate the request. Never let a future
                # device timestamp block a turn-on requested after this report.
                queue.last_external_off = min(
                    stamp.state or stamp.seen, dt_util.utcnow()
                )
                return

    def check_queued_mode(self, serial: str, queued_at: datetime) -> None:
        """Reject a stale turn-on before dispatch and before each POST."""
        off = self.command_queues[serial].last_external_off
        if off is None or off <= queued_at:
            return
        # Do not let an earlier, unconfirmed mode hide the newer OFF.
        key = (serial, "operationMode")
        if (pending := self.cached_commands.get(key)) and pending.value != "off":
            del self.cached_commands[key]
            self._schedule_pending_expiry()
            self.async_update_listeners()
        raise ServiceValidationError("A newer OFF superseded the requested mode.")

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
        self._observe_off(device_serial, device_detail)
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
        self._process_pending_commands(device_serial, device_detail, changes)
        self._publish_device(device_serial, device_detail)
        return True

    def async_auth_failed(self) -> None:
        """Start reauthentication for failures outside scheduled coordinator polls."""
        self.last_update_success = False
        if self.config_entry:
            self.config_entry.async_start_reauth(self.hass)
        self.async_update_listeners()

    def cache_command(self, device_serial: str, command: str, value: Any) -> None:
        """Track an accepted setting for a bounded confirmation window."""
        self.cached_commands[(device_serial, command)] = PendingCommand(
            value, monotonic() + COMMAND_CACHE_TTL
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
        if queue.powered_off is None:
            queue.powered_off = _powered_off(self.device_data)
        await queue.submit(commands, preserve or set(), self._dispatch)

    async def _dispatch(
        self, commands: dict[str, Any], preserve: set[str], queued_at: datetime
    ) -> None:
        coordinator = self.coordinator
        serial = self.device_serial
        if serial not in coordinator.devices:
            raise KumoCloudConnectionError("Device removed while command was waiting")
        queue = coordinator.command_queues[serial]
        mode = commands.get("operationMode")

        def check_mode() -> None:
            coordinator.check_queued_mode(serial, queued_at)

        if mode and mode != "off":
            check_mode()
        state = self.control_data
        for key in preserve:
            if state.get(key) is not None:
                commands[key] = state[key]
        self.validate_command(commands)
        generation = queue.generation
        queue.sending_off = mode == "off"
        try:
            if mode and mode != "off":
                await coordinator.api.send_command(
                    serial, commands, before_post=check_mode
                )
            else:
                await coordinator.api.send_command(serial, commands)
        except KumoCloudAuthError as err:
            coordinator.async_auth_failed()
            raise ConfigEntryAuthFailed("Cloud authentication failed") from err
        finally:
            queue.sending_off = False
            queue.sent()

        # Acceptance still belongs to the caller. Never carry it across a
        # removal, even if a later poll has already rediscovered this serial.
        if queue.generation != generation:
            return
        coordinator.next_device_revision(serial)
        for key, value in commands.items():
            coordinator.cache_command(serial, key, value)
        coordinator.async_update_listeners()
        await asyncio.sleep(1)
        if queue.generation == generation:
            await coordinator.async_refresh_device(serial)
