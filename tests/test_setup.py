"""Entry setup persists rotated credentials and preserves account configuration."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_auth as http
from helpers import HATestCase
from homeassistant.config_entries import ConfigEntries
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from custom_components.kumo_cloud import async_setup_entry


class SetupTests(HATestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.session = Mock()
        self.entry = SimpleNamespace(
            data={
                "username": "test@example.invalid",
                "password": "password-secret",
                "site_id": "site-a",
                "access_token": "old-access",
                "refresh_token": "old-refresh",
            },
            async_on_unload=Mock(), add_update_listener=Mock(), options={}, entry_id="example",
        )
        self.coordinator = SimpleNamespace(async_config_entry_first_refresh=AsyncMock())
        self.push = Mock()

    async def setup_entry(self):
        def persist(entry, *, data):
            entry.data = data

        def coordinator(hass, api, site_id, *, config_entry):
            self.assertIs(config_entry, self.entry)
            self.coordinator.api = api
            return self.coordinator

        with (
            patch(
                "custom_components.kumo_cloud.api.async_get_clientsession",
                return_value=self.session,
            ),
            patch(
                "custom_components.kumo_cloud.KumoCloudDataUpdateCoordinator",
                side_effect=coordinator,
            ),
            patch.object(
                self.hass.config_entries, "async_update_entry", side_effect=persist
            ) as update,
            patch.object(
                self.hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
            ) as forward,
            patch(
                "custom_components.kumo_cloud.KumoCloudPush", return_value=self.push
            ) as push_class,
        ):
            self.forward = forward
            self.push_class = push_class
            await async_setup_entry(self.hass, self.entry)
            return update

    async def test_setup_refresh_persists_both_tokens_and_preserves_site(
        self,
    ):
        self.session.get.side_effect = [http.Response(401), http.Response()]
        self.session.post.return_value = http.Response(
            body={"access": "new-access", "refresh": "new-refresh"}
        )
        update = await self.setup_entry()
        self.assertTrue(update.called)
        self.assertEqual(
            self.entry.data,
            {
                "username": "test@example.invalid",
                "site_id": "site-a",
                "access_token": "new-access",
                "refresh_token": "new-refresh",
            },
        )
        self.assertIs(self.entry.runtime_data, self.coordinator)
        self.coordinator.async_config_entry_first_refresh.assert_awaited_once()

    async def test_interrupted_migration_then_restart(self):
        self.session.get.side_effect = OSError
        with self.assertRaises(ConfigEntryNotReady):
            await self.setup_entry()
        self.assertIn("password", self.entry.data)
        self.session.get.side_effect = [http.Response(), http.Response()]
        await self.setup_entry()
        self.assertNotIn("password", self.entry.data)
        self.assertEqual(self.entry.data["site_id"], "site-a")
        update = await self.setup_entry()
        update.assert_not_called()
        self.session.post.assert_not_called()

    async def test_missing_token_requires_interactive_login(self):
        del self.entry.data["refresh_token"]
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.setup_entry()
        self.session.post.assert_not_called()
        self.assertIn("password", self.entry.data)

    async def test_old_runtime_cannot_replace_reauthenticated_pair(self):
        self.session.get.return_value = http.Response()
        await self.setup_entry()
        self.entry.data["refresh_token"] = "reauthenticated"
        self.session.post.return_value = http.Response(
            body={"access": "late", "refresh": "obsolete"}
        )
        with patch.object(self.hass.config_entries, "async_update_entry") as update:
            await self.coordinator.api.refresh_access_token()
        update.assert_not_called()

    async def test_exhausted_setup_auth_raises_config_entry_auth_failed(self):
        self.session.get.return_value = http.Response(401)
        self.session.post.return_value = http.Response(403)
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.setup_entry()
        self.assertEqual(self.entry.data["refresh_token"], "old-refresh")
        self.session.post.assert_called_once()
        self.assertIn("password", self.entry.data)
        self.coordinator.async_config_entry_first_refresh.assert_not_awaited()

    async def test_runtime_rotations_use_entry_persistence_callback(self):
        self.session.get.return_value = http.Response()
        await self.setup_entry()
        api = self.entry.runtime_data.api
        for proactive in (True, False):
            with self.subTest(proactive=proactive):
                api.token_expires_at = datetime.now() + timedelta(
                    seconds=-1 if proactive else 1200
                )
                self.session.get.side_effect = (
                    [http.Response()]
                    if proactive
                    else [http.Response(401), http.Response()]
                )
                pair = {
                    "access": f"access-{proactive}",
                    "refresh": f"refresh-{proactive}",
                }
                self.session.post.return_value = http.Response(body=pair)

                def persist(entry, *, data):
                    entry.data = data

                with patch.object(
                    self.hass.config_entries, "async_update_entry", side_effect=persist
                ):
                    await api.get_sites()
                self.assertEqual(self.entry.data["access_token"], pair["access"])
                self.assertEqual(self.entry.data["refresh_token"], pair["refresh"])

    async def test_push_starts_after_setup_and_stops_on_unload(self):
        self.session.get.return_value = http.Response()
        await self.setup_entry()
        self.push_class.assert_called_once_with(
            self.hass, self.coordinator.api, self.coordinator
        )
        self.assertIs(self.coordinator.push, self.push)
        self.push.start.assert_called_once_with()
        self.entry.async_on_unload.assert_any_call(self.push.async_stop)

    async def test_failed_setup_never_starts_push(self):
        self.session.get.return_value = http.Response(401)
        self.session.post.return_value = http.Response(403)
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.setup_entry()
        self.push_class.assert_not_called()

    async def test_mode_switch_and_restart_unload_exact_loaded_platforms(self):
        from custom_components.kumo_cloud import async_unload_entry

        self.session.get.return_value = http.Response()
        for mode in (False, True, True, False):
            self.entry.options = {"sensors_only": mode}
            await self.setup_entry()
            expected = ["sensor"] if mode else ["climate", "sensor"]
            self.forward.assert_awaited_once_with(self.entry, expected)
            self.entry.options["sensors_only"] = not mode
            with patch.object(
                self.hass.config_entries, "async_unload_platforms", new=AsyncMock()
            ) as unload:
                await async_unload_entry(self.hass, self.entry)
                unload.assert_awaited_once_with(self.entry, expected)
        self.session.post.assert_not_called()

    async def test_token_updates_do_not_reload_options(self):
        self.session.get.return_value = http.Response()
        await self.setup_entry()
        listener = self.entry.add_update_listener.call_args.args[0]
        with patch.object(self.hass.config_entries, "async_reload", new=AsyncMock()) as reload:
            await listener(self.hass, self.entry)
            reload.assert_not_called()
            self.entry.options = {"sensors_only": True}
            await listener(self.hass, self.entry)
            reload.assert_awaited_once_with("example")

    async def test_resends_are_off_by_default(self):
        self.session.get.return_value = http.Response()
        await self.setup_entry()
        self.assertIs(self.coordinator.resend_undone, False)

    async def test_the_resend_option_applies_without_a_reload(self):
        """A reload would fail the calls that wait for their setpoints to go out."""
        self.session.get.return_value = http.Response()
        self.entry.options = {"resend_undone": True}
        await self.setup_entry()
        self.assertIs(self.coordinator.resend_undone, True)
        listener = self.entry.add_update_listener.call_args.args[0]
        with patch.object(self.hass.config_entries, "async_reload", new=AsyncMock()) as reload:
            self.entry.options = {"resend_undone": False}
            await listener(self.hass, self.entry)
            self.assertIs(self.coordinator.resend_undone, False)
            self.entry.options = {"resend_undone": True}
            await listener(self.hass, self.entry)
            self.assertIs(self.coordinator.resend_undone, True)
            reload.assert_not_called()
