"""Actionable adapter problems and transient cloud failures."""

from types import SimpleNamespace
from unittest.mock import patch

from helpers import IntegrationTestCase, detail
from homeassistant.helpers import issue_registry as ir

from custom_components.kumo_cloud import climate, sensor


class AdapterRepairTests(IntegrationTestCase):
    async def test_incomplete_adapter_skipped_until_recovered(self):
        entry = SimpleNamespace(
            async_on_unload=self.addCleanup,
            runtime_data=self.coordinator,
            pref_disable_polling=False,
            entry_id="entry-a",
            title="Example",
        )
        self.coordinator.config_entry = entry
        good = {"id": "zone-a", "adapter": detail()}
        bad = {"id": "zone-b", "adapter": {"connected": False}}
        zones = [good, bad]
        self.api.get_zones.side_effect = lambda _: zones
        with (
            patch.object(ir, "async_create_issue") as create,
            patch.object(ir, "async_delete_issue") as delete,
        ):
            await self.coordinator.async_refresh()
            for platform, expected in ((sensor, 5), (climate, 1)):
                entities = []
                await platform.async_setup_entry(self.hass, entry, entities.extend)
                self.assertEqual(len(entities), expected)
            zones.remove(bad)
            await self.coordinator.async_refresh()
            create.assert_not_called()
            zones.append(bad)
            for _ in range(2):
                await self.coordinator.async_refresh()
            create.assert_not_called()
            for _ in range(3):
                await self.coordinator.async_refresh()
            create.assert_called_once()
            self.assertEqual(
                create.call_args.kwargs["translation_key"], "incomplete_adapter"
            )
            self.assertNotIn("zone-b", str(create.call_args))
            zones.remove(bad)
            await self.coordinator.async_refresh()
            delete.assert_called_once_with(*create.call_args.args)
