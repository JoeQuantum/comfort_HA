"""Stable identities and read-only cloud monitoring."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from helpers import IntegrationTestCase
from homeassistant.exceptions import ServiceValidationError

from custom_components.kumo_cloud import climate, sensor


class MonitoringTests(IntegrationTestCase):
    async def test_switch_keeps_all_sensor_ids_and_restores_climate(self):
        entry = SimpleNamespace(
            async_on_unload=self.addCleanup, runtime_data=self.coordinator
        )
        self.coordinator.zones[0]["adapter"]["hasSensor"] = True
        baseline = {}
        for mode in (False, True, True, False):
            self.coordinator.sensors_only = mode
            platforms = [sensor] if mode else [sensor, climate]
            for platform in platforms:
                entities = []
                await platform.async_setup_entry(self.hass, entry, entities.extend)
                ids = {entity.unique_id for entity in entities}
                self.assertEqual(len(ids), 9 if platform is sensor else 1)
                self.assertEqual(ids, baseline.setdefault(platform, ids))
        self.api.send_command.assert_not_called()

    async def test_no_cloud_writes_or_local_state_changes_during_outage(self):
        self.coordinator.sensors_only = True
        self.hass.states.async_set("climate.local", "heat")
        local = self.hass.states.get("climate.local")
        self.api.get_zones = AsyncMock(side_effect=TimeoutError)
        await self.coordinator.async_refresh()
        self.assertFalse(self.device.available)
        with self.assertRaises(ServiceValidationError):
            await self.device.send_command({"operationMode": "off"})
        self.api.send_command.assert_not_called()
        self.assertIs(self.hass.states.get("climate.local"), local)

    async def test_missing_adapter_does_not_create_station_sensors(self):
        entry = SimpleNamespace(
            async_on_unload=self.addCleanup, runtime_data=self.coordinator
        )
        self.coordinator.zones = [{"id": "auxiliary", "adapter": None}]
        self.coordinator.device_statuses = {"unknown": {"rssi": -74, "oat": 0}}
        entities = []
        await sensor.async_setup_entry(self.hass, entry, entities.extend)
        self.assertEqual(entities, [])

    async def test_lost_cloud_ack_does_not_invoke_local_control(self):
        from unittest.mock import patch

        from custom_components.kumo_cloud.api import KumoCloudConnectionError

        self.api.send_command.side_effect = KumoCloudConnectionError("lost response")
        with patch.object(
            type(self.hass.services), "async_call", new=AsyncMock()
        ) as local:
            with self.assertRaises(KumoCloudConnectionError):
                await self.device.send_command({"spCool": 23})
            await self.coordinator.async_refresh()
            local.assert_not_called()
        self.api.send_command.assert_awaited_once()
        self.assertEqual(self.coordinator.pending_commands("unit-a"), {})
