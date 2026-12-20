"""Interactive sign-in and site selection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from helpers import HATestCase
from homeassistant.config_entries import ConfigEntries

from custom_components.kumo_cloud.config_flow import KumoCloudConfigFlow


class ConfigFlowTests(HATestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.flow = KumoCloudConfigFlow()
        self.flow.hass = self.hass
        self.flow.context = {"source": "user"}
        self.flow.flow_id = "test"
        self.user = {"username": "user@example.invalid", "password": "private"}
        self.info = {
            "api": SimpleNamespace(access_token="access", refresh_token="refresh"),
            "sites": [{"id": "site-a", "name": "Home"}],
        }
        auth = patch("custom_components.kumo_cloud.config_flow.validate_auth",
                     new=AsyncMock(return_value=self.info))
        auth.start()
        self.addCleanup(auth.stop)

    async def test_new_entry_drops_password(self):
        result = await self.flow.async_step_user(self.user)
        self.assertEqual(result["data"]["site_id"], "site-a")
        self.assertEqual(result["data"]["refresh_token"], "refresh")
        self.assertNotIn("password", result["data"])
        self.assertNotIn("password", self.flow.data)

    async def test_reauth_replaces_data_on_same_entry(self):
        entry = SimpleNamespace(data={**self.user, "site_id": "site-a"})
        with (
            patch.object(self.flow, "_get_reauth_entry", return_value=entry),
            patch.object(self.flow, "async_update_reload_and_abort") as update,
        ):
            await self.flow.async_step_reauth_confirm({"password": "replacement"})
        update.assert_called_once_with(entry, data={
            "username": self.user["username"], "site_id": "site-a",
            "access_token": "access", "refresh_token": "refresh",
        })
