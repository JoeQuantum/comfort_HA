"""Stable identities and read-only cloud monitoring."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from helpers import IntegrationTestCase
from homeassistant.exceptions import ServiceValidationError

from custom_components.kumo_cloud import climate, sensor


class MonitoringTests(IntegrationTestCase):
    async def test_switch_keeps_all_sensor_ids_and_restores_climate(self):
        entry = SimpleNamespace(runtime_data=self.coordinator)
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
