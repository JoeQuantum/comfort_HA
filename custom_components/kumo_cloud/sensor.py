"""Platform for Kumo Cloud sensors.

Provides standalone sensor entities for each Mitsubishi zone:
- Temperature (from indoor unit's built-in thermistor)
- Humidity (from indoor unit)
- WiFi Adapter Firmware Version (diagnostic, from /status)
- WiFi Signal Strength (diagnostic, routerRssi from /status)
- Filter Reminder (diagnostic, from /notification-preferences)

For zones with a wireless sensor (PAC-USWHS003-TH-1) attached:
- Wireless Sensor Battery (%)
- Wireless Sensor Signal Strength (RSSI dBm)
- Wireless Sensor Temperature (from the remote sensor itself)
- Wireless Sensor Humidity (from the remote sensor itself)

API endpoints discovered via Proxyman traffic capture of the Comfort app:
- /v3/devices/{serial}/sensor  (wireless sensor data)
- /v3/devices/{serial}/status  (firmware, WiFi signal, router info)
- /v3/zones/{zoneId}/notification-preferences  (filter reminders)
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant

from .coordinator import KumoCloudConfigEntry, KumoCloudDevice
from .entity import KumoCloudEntity, async_track_devices
from .temperature import c_to_f

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KumoCloudConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kumo Cloud sensor devices."""
    devices: dict[str, KumoCloudDevice] = {}
    wireless: set[str] = set()

    def discover(zone_id: str, serial: str, has_sensor: bool) -> None:
        # Sensor IDs follow the serial even when a unit moves to another zone.
        device = devices.get(serial)
        entities: list[SensorEntity] = []
        if device is None:
            device = devices[serial] = KumoCloudDevice(
                entry.runtime_data, zone_id, serial
            )
            entities.extend(
                (
                    KumoCloudTemperatureSensor(device),
                    KumoCloudHumiditySensor(device),
                    KumoCloudFirmwareSensor(device),
                    KumoCloudWiFiSignalSensor(device),
                    KumoCloudFilterReminderSensor(device),
                )
            )
        else:
            device.zone_id = zone_id
        if has_sensor and serial not in wireless:
            wireless.add(serial)
            entities.extend(
                (
                    KumoCloudWirelessBatterySensor(device),
                    KumoCloudWirelessSignalSensor(device),
                    KumoCloudWirelessTemperatureSensor(device),
                    KumoCloudWirelessHumiditySensor(device),
                )
            )
        if entities:
            async_add_entities(entities)

    async_track_devices(entry, discover)


# =============================================================================
# Indoor unit sensors
# =============================================================================


class KumoCloudTemperatureSensor(KumoCloudEntity, SensorEntity):
    """Temperature from the indoor unit's built-in thermistor."""

    _attr_name = "Temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_temperature"

    @property
    def native_unit_of_measurement(self) -> str:
        """Use the same display scale as climate unless the sensor has an override."""
        if self.registry_entry:
            unit = self.registry_entry.options.get("sensor", {}).get(
                "unit_of_measurement"
            )
            if unit is not None:
                # Keep exact Celsius for HA to convert to any other requested unit.
                if unit == UnitOfTemperature.FAHRENHEIT:
                    return UnitOfTemperature.FAHRENHEIT
                return UnitOfTemperature.CELSIUS
        return self.coordinator.hass.config.units.temperature_unit

    @property
    def native_value(self) -> float | None:
        value = self.device.room_temperature
        if self.native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT:
            return c_to_f(value)
        return value


class KumoCloudHumiditySensor(KumoCloudEntity, SensorEntity):
    """Humidity from the indoor unit."""

    _attr_name = "Humidity"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_humidity"

    @property
    def native_value(self) -> float | None:
        adapter = self.device.zone_data.get("adapter", {})
        device_data = self.device.device_data
        return device_data.get("humidity", adapter.get("humidity"))


# =============================================================================
# Diagnostic sensors from /devices/{serial}/status
# =============================================================================


class KumoCloudFirmwareSensor(KumoCloudEntity, SensorEntity):
    """WiFi adapter firmware version."""

    _attr_name = "Firmware"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:chip"

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_firmware"

    @property
    def native_value(self) -> str | None:
        status = self.device.device_status_data
        if status is None:
            return None
        return status.get("firmwareVersion")


class KumoCloudWiFiSignalSensor(KumoCloudEntity, SensorEntity):
    """WiFi adapter signal strength to the router."""

    _attr_name = "WiFi Signal"
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_wifi_rssi"

    @property
    def native_value(self) -> int | None:
        status = self.device.device_status_data
        if status is None:
            return None
        return status.get("routerRssi")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Include router SSID as an attribute."""
        status = self.device.device_status_data
        if status and status.get("routerSsid"):
            return {"router_ssid": status["routerSsid"]}
        return {}


class KumoCloudFilterReminderSensor(KumoCloudEntity, SensorEntity):
    """Last filter dirty reminder date."""

    _attr_name = "Filter Reminder"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:air-filter"

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_filter_reminder"

    @property
    def native_value(self) -> datetime | None:
        notifications = self.device.zone_notification_data
        if not isinstance(notifications, dict):
            return None
        last_sent = notifications.get("filterDirtyReminderLastSent")
        if not isinstance(last_sent, str):
            return None
        try:
            timestamp = datetime.fromisoformat(last_sent)
            if timestamp.tzinfo is None:
                return None
            return timestamp.astimezone(UTC)
        except (ValueError, OverflowError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Include reminder interval as an attribute."""
        notifications = self.device.zone_notification_data
        if isinstance(notifications, dict) and notifications:
            attrs = {}
            interval = notifications.get("filterDirtyReminderInterval")
            if interval is not None:
                attrs["reminder_interval_days"] = interval
            enabled = notifications.get("filterDirty")
            if enabled is not None:
                attrs["reminders_enabled"] = enabled
            return attrs
        return {}


# =============================================================================
# Wireless sensor entities (PAC-USWHS003-TH-1)
# =============================================================================


def _wireless_reading(data: dict[str, Any] | None, field: str) -> float | None:
    """Accept finite numbers and numeric strings, including zero."""
    if not isinstance(data, dict):
        return None
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or (field == "humidity" and not 0 <= number <= 100):
        return None
    return round(number, 1)


class KumoCloudWirelessBatterySensor(KumoCloudEntity, SensorEntity):
    """Battery level of the wireless temperature/humidity sensor."""

    _attr_name = "Wireless Sensor Battery"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_wireless_battery"

    @property
    def native_value(self) -> int | None:
        sensor_data = self.device.wireless_sensor_data
        if sensor_data is None:
            return None
        return sensor_data.get("battery")


class KumoCloudWirelessSignalSensor(KumoCloudEntity, SensorEntity):
    """Signal strength (RSSI) of the wireless sensor to the WiFi adapter."""

    _attr_name = "Wireless Sensor Signal"
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_wireless_rssi"

    @property
    def native_value(self) -> int | None:
        sensor_data = self.device.wireless_sensor_data
        if sensor_data is None:
            return None
        return sensor_data.get("rssi")


class KumoCloudWirelessTemperatureSensor(KumoCloudEntity, SensorEntity):
    """Temperature reading from the wireless sensor itself."""

    _attr_name = "Wireless Sensor Temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_wireless_temperature"

    @property
    def native_value(self) -> float | None:
        return _wireless_reading(self.device.wireless_sensor_data, "temperature")


class KumoCloudWirelessHumiditySensor(KumoCloudEntity, SensorEntity):
    """Humidity reading from the wireless sensor itself."""

    _attr_name = "Wireless Sensor Humidity"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, device: KumoCloudDevice) -> None:
        super().__init__(device)
        self._attr_unique_id = f"{device.device_serial}_wireless_humidity"

    @property
    def native_value(self) -> float | None:
        return _wireless_reading(self.device.wireless_sensor_data, "humidity")
