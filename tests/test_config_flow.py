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
        auth = patch(
            "custom_components.kumo_cloud.config_flow.validate_auth",
            new=AsyncMock(return_value=self.info),
        )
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
        update.assert_called_once_with(
            entry,
            data={
                "username": self.user["username"],
                "site_id": "site-a",
                "access_token": "access",
                "refresh_token": "refresh",
            },
        )

    async def test_sensors_only_in_setup_and_options(self):
        from unittest.mock import PropertyMock

        result = await self.flow.async_step_user({**self.user, "sensors_only": True})
        self.assertEqual(result["options"], {"sensors_only": True})
        entry = SimpleNamespace(options=result["options"])
        options = self.flow.async_get_options_flow(entry)
        options.hass = self.hass
        options.handler = "example"
        options.flow_id = "options"
        with patch.object(
            type(options), "config_entry", new_callable=PropertyMock, return_value=entry
        ):
            form = await options.async_step_init()
            self.assertTrue(form["data_schema"]({})["sensors_only"])
            result = await options.async_step_init({"sensors_only": False})
            self.assertFalse(result["data"]["sensors_only"])

    async def test_renamed_site_already_owned_by_legacy_entry(self):
        old = SimpleNamespace(
            data={"site_id": "site-a"}, unique_id=self.user["username"]
        )
        self.info["sites"][0]["name"] = "Renamed"
        with patch.object(self.flow, "_async_current_entries", return_value=[old]):
            result = await self.flow.async_step_user(self.user)
        self.assertEqual(result["reason"], "already_configured")
        self.assertEqual(old.unique_id, self.user["username"])

    async def test_second_site_separate_identity_and_options(self):
        self.info["sites"].append({"id": "site-b", "name": "Other"})
        old = SimpleNamespace(
            data={"site_id": "site-a"}, unique_id=self.user["username"]
        )
        with patch.object(self.flow, "_async_current_entries", return_value=[old]):
            form = await self.flow.async_step_user({**self.user, "sensors_only": True})
            self.assertEqual(form["step_id"], "site")
            result = await self.flow.async_step_site({"site_id": "site-b"})
        self.assertEqual(result["data"]["site_id"], "site-b")
        self.assertTrue(result["options"]["sensors_only"])
        self.assertEqual(self.flow.unique_id, "site:site-b")

    async def test_duplicate_selection_rechecked_before_create(self):
        self.info["sites"].append({"id": "site-b", "name": "Other"})
        await self.flow.async_step_user(self.user)
        old = SimpleNamespace(data={"site_id": "site-b"}, unique_id="site:site-b")
        with patch.object(self.flow, "_async_current_entries", return_value=[old]):
            result = await self.flow.async_step_site({"site_id": "site-b"})
        self.assertEqual(result["reason"], "already_configured")

    async def test_reauth_cannot_redirect_a_site(self):
        entry = SimpleNamespace(data={**self.user, "site_id": "site-b"})
        with (
            patch.object(self.flow, "_get_reauth_entry", return_value=entry),
            patch.object(self.flow, "async_update_reload_and_abort") as update,
        ):
            result = await self.flow.async_step_reauth_confirm(
                {"password": "replacement"}
            )
        update.assert_not_called()
        self.assertEqual(result["errors"]["base"], "site_missing")
