"""Placeholder records the cloud serves while an adapter reconnects.

Seen live on 2026-11-28: for one poll the cloud returned
operationMode, fanSpeed and airDirection as "unset" and roomTemp as 0, and the
climate entity reported the unit off at 32 F.
"""

from unittest.mock import AsyncMock

from helpers import IntegrationTestCase, detail
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components.kumo_cloud.coordinator import (
    KumoCloudDataUpdateCoordinator,
    KumoCloudDevice,
    _placeholders,
)
from custom_components.kumo_cloud.sensor import KumoCloudTemperatureSensor

# The record served at 18:03 that day.
PLACEHOLDER = {
    "roomTemp": 0,
    "spHeat": 22,
    "spCool": 25,
    "operationMode": "unset",
    "power": 1,
    "fanSpeed": "unset",
    "airDirection": "unset",
    "humidity": 43,
}


class PlaceholderTests(IntegrationTestCase):
    async def first_poll(self, record):
        """A coordinator and entity whose first poll returned record."""
        self.api.get_device_details.side_effect = lambda _: record
        coordinator = KumoCloudDataUpdateCoordinator(self.hass, self.api, "site-a")
        self.addAsyncCleanup(coordinator.async_shutdown)
        await coordinator.async_refresh()
        self.device = KumoCloudDevice(coordinator, "zone-a", "unit-a")
        return self.make_entity()

    async def test_placeholder_poll_keeps_last_values_not_off(self):
        self.api.get_device_details.side_effect = lambda _: detail(
            operationMode="autoHeat", airDirection="vertical"
        )
        await self.coordinator.async_refresh()
        before = (
            self.entity.hvac_mode,
            self.entity.native_current_temperature,
            self.entity.fan_mode,
            self.entity.swing_mode,
        )
        self.assertEqual(before[0], HVACMode.HEAT_COOL)

        self.api.get_device_details.side_effect = lambda _: detail(**PLACEHOLDER)
        await self.coordinator.async_refresh()
        # Before the fix: off, 32 F, and fan/vane "unset".
        self.assertTrue(self.entity.available)
        self.assertEqual(
            (
                self.entity.hvac_mode,
                self.entity.native_current_temperature,
                self.entity.fan_mode,
                self.entity.swing_mode,
            ),
            before,
        )

        # The next real record applies as usual.
        self.api.get_device_details.side_effect = lambda _: detail(
            operationMode="heat", roomTemp=21
        )
        await self.coordinator.async_refresh()
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT)
        self.assertEqual(self.device.device_data["roomTemp"], 21)

    async def test_placeholder_on_first_poll_is_unknown_not_off(self):
        entity = await self.first_poll(detail(**PLACEHOLDER))
        self.assertTrue(entity.available)
        self.assertIsNone(entity.hvac_mode)
        self.assertIsNone(entity.state)  # Home Assistant writes "unknown".
        self.assertIsNone(entity.hvac_action)
        self.assertIsNone(entity.native_current_temperature)
        self.assertIsNone(entity.fan_mode)
        self.assertIsNone(entity.swing_mode)

    async def test_turn_on_from_unknown_mode_sends_a_real_mode(self):
        entity = await self.first_poll(detail(**PLACEHOLDER))
        entity._send_command_and_refresh = AsyncMock()
        await entity.async_turn_on()
        command = entity._send_command_and_refresh.call_args.args[0]
        self.assertEqual(command["operationMode"], "cool")

        # Never sends back a mode it does not know; an auto stage sends auto.
        self.entity._send_command_and_refresh = AsyncMock()
        for mode, sent in (
            ("somethingNew", "cool"),
            ("unset", "cool"),
            ("off", "cool"),
            ("autoHeat", "auto"),
            ("autoCool", "auto"),
        ):
            with self.subTest(mode=mode):
                self.coordinator.devices["unit-a"]["operationMode"] = mode
                await self.entity.async_turn_on()
                command = self.entity._send_command_and_refresh.call_args.args[0]
                self.assertEqual(command["operationMode"], sent)

    async def test_placeholder_through_single_device_refresh(self):
        self.api.get_device_details.side_effect = lambda _: detail(**PLACEHOLDER)
        await self.coordinator.async_refresh_device("unit-a")
        device_data = self.device.device_data
        self.assertEqual(device_data["operationMode"], "cool")
        self.assertEqual(device_data["fanSpeed"], "auto")
        self.assertEqual(device_data["roomTemp"], 22)
        self.assertEqual(device_data["spHeat"], 22)  # A real field still applies.
        self.assertEqual(self.device.zone_data["adapter"]["roomTemp"], 22)

    async def test_placeholder_in_zone_list_does_not_reach_the_adapter(self):
        self.hass.config.units = METRIC_SYSTEM
        sensor = KumoCloudTemperatureSensor(self.device)
        self.assertEqual(sensor.native_value, 22)
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail(**PLACEHOLDER)}
        ]
        self.api.get_device_details.side_effect = lambda _: detail(**PLACEHOLDER)
        await self.coordinator.async_refresh()
        self.assertEqual(sensor.native_value, 22)
        adapter = self.device.zone_data["adapter"]
        self.assertNotIn("unset", adapter.values())
        self.assertEqual(adapter["operationMode"], "cool")

    async def test_adapter_keeps_fields_the_record_lacks(self):
        """A readback without humidity must not blank the zone list's value."""
        self.device.zone_data["adapter"]["humidity"] = 40
        self.assertNotIn("humidity", detail())
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.device.zone_data["adapter"]["humidity"], 40)
        self.assertEqual(self.entity.current_humidity, 40)

    async def test_room_temp_zero_is_a_placeholder_only_beside_one(self):
        self.assertEqual(
            _placeholders({"roomTemp": 0, "fanSpeed": "unset"}),
            {"roomTemp", "fanSpeed"},
        )
        self.assertEqual(_placeholders({"roomTemp": 0}), set())
        # A unit without vanes may always report airDirection "unset": that
        # alone never touches roomTemp, not even 0.
        for room_temp in (0, 21):
            self.assertEqual(
                _placeholders({"roomTemp": room_temp, "airDirection": "unset"}),
                {"airDirection"},
            )
        self.assertEqual(
            _placeholders({"roomTemp": 21, "fanSpeed": "unset"}), {"fanSpeed"}
        )
        self.assertEqual(
            _placeholders({"roomTemp": 21, "operationMode": "unset"}),
            {"roomTemp", "operationMode"},
        )

    async def test_unknown_mode_string_is_unknown_not_off(self):
        self.api.get_device_details.side_effect = lambda _: detail(
            operationMode="somethingNew"
        )
        await self.coordinator.async_refresh()
        self.assertIsNone(self.entity.hvac_mode)
        self.assertIsNone(self.entity.hvac_action)

        self.api.get_device_details.side_effect = lambda _: detail(
            operationMode="somethingNew", power=0
        )
        await self.coordinator.async_refresh()
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.assertEqual(self.entity.hvac_action, HVACAction.OFF)

    async def test_partial_placeholder_cannot_leak_adapter_zero(self):
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail(**PLACEHOLDER)}
        ]
        partial = detail(operationMode="unset")
        del partial["roomTemp"]
        self.api.get_device_details.side_effect = lambda _: partial
        await self.coordinator.async_refresh()
        self.assertEqual(self.device.room_temperature, 22)
        self.assertEqual(self.device.zone_data["adapter"]["roomTemp"], 22)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.device.room_temperature, 22)
        entity = await self.first_poll(partial)
        self.assertIsNone(entity.native_current_temperature)
        self.assertIsNone(self.device.zone_data["adapter"]["roomTemp"])

    async def test_adapter_placeholder_alone_with_partial_detail(self):
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail(**PLACEHOLDER)}
        ]
        partial = detail()
        del partial["roomTemp"]
        self.api.get_device_details.side_effect = lambda _: partial
        await self.coordinator.async_refresh()
        self.assertEqual(self.device.room_temperature, 22)
        entity = await self.first_poll(partial)
        self.assertIsNone(entity.native_current_temperature)
