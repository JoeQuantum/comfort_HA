"""Interactive sign-in and site selection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from helpers import HATestCase
from homeassistant.config_entries import ConfigEntries
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import TextSelector
from probatio import Invalid, to_field_list

from custom_components.kumo_cloud.api import KumoCloudAuthError, KumoCloudConnectionError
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
        self.validate_auth = auth.start()
        self.addCleanup(auth.stop)

    def assert_password_form(self, form, **other_fields):
        schema = form["data_schema"]
        self.assertIsInstance(schema.schema["password"], TextSelector)
        fields = to_field_list(schema, custom_serializer=cv.custom_serializer)
        password = next(field for field in fields if field["name"] == "password")
        self.assertEqual(password["selector"]["text"]["type"], "password")
        self.assertTrue(password["required"])
        self.assertNotIn("default", password)
        self.assertNotIn("suggested_value", password)
        with self.assertRaises(Invalid):
            schema(other_fields)
        with self.assertRaises(Invalid):
            schema({**other_fields, "password": 123})
        secret = "  synthetic passphrase!  "
        validated = schema({**other_fields, "password": secret})
        self.assertEqual(validated["password"], secret)
        return validated

    async def test_setup_password_selector(self):
        form = await self.flow.async_step_user()
        credentials = self.assert_password_form(form, username=self.user["username"])
        self.assertFalse(credentials["sensors_only"])
        result = await self.flow.async_step_user(credentials)
        self.validate_auth.assert_awaited_once_with(self.hass, credentials)
        self.assertNotIn("password", result["data"])

    async def test_reauth_password_selector(self):
        entry = SimpleNamespace(data={**self.user, "site_id": "site-a"})
        form = await self.flow.async_step_reauth(entry.data)
        self.assertEqual(form["step_id"], "reauth_confirm")
        credentials = self.assert_password_form(form)
        with (
            patch.object(self.flow, "_get_reauth_entry", return_value=entry),
            patch.object(self.flow, "async_update_reload_and_abort") as update,
        ):
            await self.flow.async_step_reauth_confirm(credentials)
        self.validate_auth.assert_awaited_once_with(
            self.hass, {"username": self.user["username"], **credentials}
        )
        self.assertNotIn("password", update.call_args.kwargs["data"])

    async def test_missing_site_password_selector(self):
        entry = SimpleNamespace(data={**self.user, "site_id": "site-b"})
        with patch.object(self.flow, "_get_reauth_entry", return_value=entry):
            form = await self.flow.async_step_reauth_confirm({"password": "replacement"})
        self.assertEqual(form["errors"], {"base": "site_missing"})
        self.assert_password_form(form)

    async def test_sign_in_errors_do_not_expose_passwords(self):
        entry = SimpleNamespace(data={**self.user, "site_id": "site-a"})
        secret = "synthetic-secret-in-error"
        for step, fields in (
            (self.flow.async_step_user, {"username": self.user["username"]}),
            (self.flow.async_step_reauth_confirm, {}),
        ):
            with (
                self.subTest(step=step.__name__),
                patch.object(self.flow, "_get_reauth_entry", return_value=entry),
            ):
                self.validate_auth.side_effect = [
                    KumoCloudAuthError(secret),
                    KumoCloudConnectionError(secret),
                    RuntimeError(secret),
                ]
                reasons = ("invalid_auth", "cannot_connect", "unknown")
                with self.assertLogs("custom_components.kumo_cloud", "DEBUG") as logs:
                    forms = [await step({**fields, "password": secret}) for _ in reasons]
                self.assertNotIn(secret, "\n".join(logs.output))
                for form, reason in zip(forms, reasons, strict=True):
                    self.assertEqual(form["errors"], {"base": reason})
                    self.assert_password_form(form, **fields)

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

    async def test_resends_are_an_option_off_by_default(self):
        from unittest.mock import PropertyMock

        entry = SimpleNamespace(options={})
        options = self.flow.async_get_options_flow(entry)
        options.hass = self.hass
        options.handler = "example"
        options.flow_id = "options"
        with patch.object(
            type(options), "config_entry", new_callable=PropertyMock, return_value=entry
        ):
            form = await options.async_step_init()
            self.assertIs(form["data_schema"]({})["resend_undone"], False)
            result = await options.async_step_init(
                {"sensors_only": False, "resend_undone": True}
            )
        self.assertIs(result["data"]["resend_undone"], True)
        entry.options = result["data"]
        with patch.object(
            type(options), "config_entry", new_callable=PropertyMock, return_value=entry
        ):
            form = await options.async_step_init()
        self.assertIs(form["data_schema"]({})["resend_undone"], True)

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
