"""Changes in the site inventory and sensor data after initial setup."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from helpers import IntegrationTestCase, detail
from homeassistant.const import UnitOfTemperature
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.kumo_cloud import climate, sensor


class LiveEntityTests(IntegrationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.entry = SimpleNamespace(
            runtime_data=self.coordinator, async_on_unload=Mock()
        )

    async def test_null_adapter_invalidates_sensors_until_same_unit_returns(self):
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        temperature, humidity = entities[:2]
        self.coordinator.devices["unit-a"]["humidity"] = 45
        self.assertEqual(humidity.native_value, 45)
        zones = self.api.get_zones.side_effect
        self.api.get_zones.side_effect = lambda _: [{"id": "zone-a", "adapter": None}]
        await self.coordinator.async_refresh()
        self.assertFalse(self.entity.available)
        self.assertIsNone(temperature.native_value)
        self.assertIsNone(humidity.native_value)
        self.assertIsNone(self.entity.current_humidity)
        self.assertEqual(self.device.control_data, {})
        self.assertTrue(all(not item.available for item in entities))
        self.api.get_zones.side_effect = zones
        self.api.get_device_details.side_effect = lambda _: detail(humidity=0)
        await self.coordinator.async_refresh()
        self.assertEqual(len(entities), 5)
        self.assertTrue(all(item.available for item in entities))
        self.assertEqual(humidity.native_value, 0)

    async def test_replacement_adapter_cannot_supply_old_entity_values(self):
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "adapter": detail(deviceSerial="unit-b", humidity=55)}
        ]
        self.api.get_device_details.side_effect = lambda s: detail(deviceSerial=s)
        await self.coordinator.async_refresh()
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.device.room_temperature)
        self.assertIsNone(self.entity.current_humidity)

    async def test_filter_timestamp_requires_timezone_and_recovers(self):
        item = sensor.KumoCloudFilterReminderSensor(self.device)
        values = self.coordinator.zone_notifications["zone-a"] = {}
        for bad in ("2026-12-01T12:00:00", "2026-12-01", "bad", 1, None):
            with self.subTest(bad=bad):
                values["filterDirtyReminderLastSent"] = bad
                self.assertIsNone(item.native_value)
        for good in ("2026-12-01T12:00:00Z", "2026-12-01T04:00:00-08:00"):
            values["filterDirtyReminderLastSent"] = good
            self.assertEqual(item.native_value, datetime(2026, 12, 1, 12, tzinfo=UTC))

    async def test_wireless_measurements_clear_invalid_values_and_preserve_zero(self):
        values = self.coordinator.wireless_sensors["unit-a"] = {}
        for field, cls in (
            ("humidity", sensor.KumoCloudWirelessHumiditySensor),
            ("temperature", sensor.KumoCloudWirelessTemperatureSensor),
        ):
            item = cls(self.device)
            for bad in ("unknown", True, {}, [], None, float("inf"), float("nan")):
                with self.subTest(field=field, bad=bad):
                    values[field] = bad
                    self.assertIsNone(item.native_value)
            for value, expected in ((0, 0), (23.46, 23.5), ("41.25", 41.2)):
                values[field] = value
                self.assertEqual(item.native_value, expected)

    async def test_indoor_readings_match_after_unit_changes(self):
        indoor = sensor.KumoCloudTemperatureSensor(self.device)
        indoor.hass = self.hass
        for units in (US_CUSTOMARY_SYSTEM, METRIC_SYSTEM, US_CUSTOMARY_SYSTEM):
            self.hass.config.units = units
            for reading in (22, 18, 22.5, 0, None):
                self.coordinator.devices["unit-a"]["roomTemp"] = reading
                self.assertEqual(indoor.unit_of_measurement, units.temperature_unit)
                self.assertEqual(indoor.state, self.entity.native_current_temperature)
                self.assertEqual(self.device.room_temperature, reading)
        self.coordinator.devices["unit-a"]["roomTemp"] = 22
        self.assertEqual(indoor.state, 71)
        self.assertEqual(indoor.unit_of_measurement, UnitOfTemperature.FAHRENHEIT)

    async def test_sensor_override_preserves_original_celsius(self):
        indoor = sensor.KumoCloudTemperatureSensor(self.device)
        indoor.registry_entry = SimpleNamespace(
            options={"sensor": {"unit_of_measurement": UnitOfTemperature.CELSIUS}}
        )
        self.coordinator.devices["unit-a"]["roomTemp"] = 20.5
        self.assertEqual(self.entity.native_current_temperature, 69)
        self.assertEqual(indoor.native_unit_of_measurement, UnitOfTemperature.CELSIUS)
        self.assertEqual(indoor.native_value, 20.5)

    async def test_reassigned_unit_keeps_sensor_ids_and_uses_current_zone(self):
        climates, sensors = [], []
        await climate.async_setup_entry(self.hass, self.entry, climates.extend)
        await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        ids = [item.unique_id for item in sensors]
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-b", "adapter": detail(humidity=35)}
        ]
        await self.coordinator.async_refresh()
        self.assertEqual([item.unique_id for item in sensors], ids)
        self.assertEqual(sensors[1].native_value, 35)
        self.assertEqual(len(climates), 2)
        self.assertFalse(climates[0].available)
        self.assertTrue(climates[1].available)

    async def test_invalid_humidity_range_does_not_hide_negative_temperature(self):
        humidity = sensor.KumoCloudWirelessHumiditySensor(self.device)
        temperature = sensor.KumoCloudWirelessTemperatureSensor(self.device)
        for bad in (-1, 101, "100.01"):
            self.coordinator.wireless_sensors["unit-a"] = {
                "humidity": bad,
                "temperature": -4.5,
            }
            self.assertIsNone(humidity.native_value)
            self.assertEqual(temperature.native_value, -4.5)

    async def test_discover_units_and_wireless_once_then_unsubscribe(self):
        climates, sensors = [], []
        await climate.async_setup_entry(self.hass, self.entry, climates.extend)
        await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        self.assertEqual((len(climates), len(sensors)), (1, 5))
        units = {"unit-a": False, "unit-b": False}
        self.api.get_zones.side_effect = lambda _: [
            {
                "id": name.replace("unit", "zone"),
                "adapter": detail(deviceSerial=name, hasSensor=wireless),
            }
            for name, wireless in units.items()
        ]
        self.api.get_device_details.side_effect = lambda s: detail(deviceSerial=s)
        self.api.get_wireless_sensor = AsyncMock(return_value={"battery": 70})
        await self.coordinator.async_refresh()
        self.assertEqual((len(climates), len(sensors)), (2, 10))
        units["unit-b"] = True
        await self.coordinator.async_refresh()
        self.assertEqual(len(sensors), 14)
        del units["unit-b"]
        await self.coordinator.async_refresh()
        units["unit-b"] = True
        await self.coordinator.async_refresh()
        self.coordinator.async_update_listeners()
        self.assertEqual((len(climates), len(sensors)), (2, 14))
        self.assertEqual(len({e.unique_id for e in sensors}), 14)
        for call in self.entry.async_on_unload.call_args_list:
            call.args[0]()
        units["unit-c"] = True
        await self.coordinator.async_refresh()
        self.assertEqual((len(climates), len(sensors)), (2, 14))
        self.api.send_command.assert_not_called()

    async def test_sensors_only_discovers_first_unit_after_empty_setup(self):
        zones = self.api.get_zones.side_effect
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        self.coordinator.sensors_only = True
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.api.get_zones.side_effect = zones
        await self.coordinator.async_refresh()
        self.assertEqual(len(entities), 5)
        self.assertTrue(all(isinstance(e, sensor.SensorEntity) for e in entities))
        self.api.send_command.assert_not_called()
