"""Offline setup smoke test also run on the advertised minimum HA."""

from inspect import isawaitable
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.kumo_cloud import (
    async_setup_entry,
    async_unload_entry,
    climate,
    config_flow,
    sensor,
)


class MinimumVersionTests(IsolatedAsyncioTestCase):
    async def test_setup_both_platforms_and_unload(self):
        self.assertTrue(config_flow.KumoCloudConfigFlow.VERSION)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        hass = HomeAssistant(directory.name)
        self.addAsyncCleanup(hass.async_stop)
        if hasattr(frame, "async_setup"):
            frame.async_setup(hass)
        callbacks = []
        entry = SimpleNamespace(
            data={
                "username": "test@example.invalid",
                "site_id": "site",
                "access_token": "access",
                "refresh_token": "refresh",
            },
            entry_id="example",
            title="Example",
            options={},
            async_on_unload=callbacks.append,
            add_update_listener=Mock(return_value=Mock()),
            pref_disable_polling=False,
            state=ConfigEntryState.SETUP_IN_PROGRESS,
        )
        entities = []

        async def forward(current, platforms):
            for platform in platforms:
                module = {"sensor": sensor, "climate": climate}[platform]
                await module.async_setup_entry(hass, current, entities.extend)

        hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=forward,
            async_unload_platforms=AsyncMock(return_value=True),
        )
        api = AsyncMock()
        api.get_zones.side_effect = lambda site: [
            {"id": f"zone-{site}", "adapter": {"deviceSerial": f"unit-{site}"}}
        ]
        api.get_device_details.return_value = {"roomTemp": 22, "connected": True}
        api.get_device_profile.return_value = []
        api.get_device_status.return_value = {}
        api.get_zone_notification_preferences.return_value = {}
        with (
            patch("custom_components.kumo_cloud.KumoCloudAPI", return_value=api),
            patch("custom_components.kumo_cloud.KumoCloudPush") as push,
        ):
            push.return_value.async_stop = AsyncMock()
            seen = {}
            for index, (site, monitoring) in enumerate(
                (
                    ("site", False),
                    ("other", True),
                    ("site", True),
                    ("site", True),
                    ("site", False),
                    ("other", False),
                ),
                1,
            ):
                entry.data["site_id"] = site
                entry.entry_id = site
                entry.title = f"Renamed {index}"
                entry.options = {"sensors_only": monitoring}
                entities.clear()
                callbacks.clear()
                await async_setup_entry(hass, entry)
                self.assertEqual(len(entities), 5 if monitoring else 6)
                self.assertEqual(push.return_value.start.call_count, index)
                if not monitoring:
                    self.assertEqual(entities[0].unique_id, f"unit-{site}_zone-{site}")
                    self.assertEqual(
                        entities[0].native_current_temperature, entities[1].native_value
                    )
                ids = {entity.unique_id for entity in entities[-5:]}
                self.assertEqual(ids, seen.setdefault(site, ids))
                self.assertTrue(await async_unload_entry(hass, entry))
                for callback in reversed(callbacks):
                    result = callback()
                    if isawaitable(result):
                        await result
                self.assertEqual(push.return_value.async_stop.await_count, index)
                api.send_command.assert_not_called()
            self.assertTrue(seen["site"].isdisjoint(seen["other"]))
