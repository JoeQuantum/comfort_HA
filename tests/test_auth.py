"""Token rotation, concurrency, bounded retries and HA reauthorization."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientResponseError
from helpers import HATestCase, IntegrationTestCase
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.kumo_cloud.api import (
    CommandSuperseded,
    KumoCloudAPI,
    KumoCloudAuthError,
    KumoCloudConnectionError,
)


async def wanted():
    """A command's gate that always lets it go."""
    return True


def started():
    """What a command's sender is told when an attempt starts: nothing here."""


class Response:
    def __init__(self, status=200, body=None, retry=None):
        self.status = status
        self.headers = {"Retry-After": retry} if retry else {}
        self.body = {} if body is None else body
        self.content_type = "application/json"

    async def __aenter__(self):
        # Yield so concurrency cases exercise overlapping requests, not serial mocks.
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *_):
        pass

    def raise_for_status(self):
        if self.status >= 400:
            raise ClientResponseError(
                SimpleNamespace(real_url="https://example.invalid"),
                (),
                status=self.status,
                headers=self.headers,
            )

    async def json(self):
        return self.body


class APIAuthTests(HATestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.session = Mock()
        self.persist = Mock()
        with patch(
            "custom_components.kumo_cloud.api.async_get_clientsession",
            return_value=self.session,
        ):
            self.api = KumoCloudAPI(self.hass, self.persist)
        self.api.access_token = "old-access"
        self.api.refresh_token = "old-refresh"

    def rotation(self):
        return Response(body={"access": "new-access", "refresh": "new-refresh"})

    async def test_rejected_access_token_recovers_once_with_new_headers(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.session.get.side_effect = [
                    Response(status),
                    Response(body={"ok": True}),
                ]
                self.session.post.return_value = self.rotation()
                self.session.post.reset_mock()
                self.persist.reset_mock()
                self.assertEqual(await self.api.get_account_info(), {"ok": True})
                self.session.post.assert_called_once()
                self.persist.assert_called_once()
                self.assertEqual(
                    self.session.get.call_args.kwargs["headers"]["Authorization"],
                    "Bearer new-access",
                )
                self.assertEqual(self.api.refresh_token, "new-refresh")

    async def test_proactive_rotation_notifies_persistence(self):
        self.api.token_expires_at = datetime.now() - timedelta(seconds=1)
        self.session.post.return_value = self.rotation()
        self.session.get.return_value = Response()
        await self.api.get_sites()
        self.persist.assert_called_once()
        self.assertEqual(
            self.session.get.call_args.kwargs["headers"]["Authorization"],
            "Bearer new-access",
        )

    async def test_access_token_helper_refreshes_near_expiry_for_push(self):
        self.api.token_expires_at = datetime.now() + timedelta(seconds=1200)
        self.assertEqual(await self.api.async_get_access_token(), "old-access")
        self.session.post.assert_not_called()
        generation = self.api.token_generation
        self.api.token_expires_at = datetime.now() - timedelta(seconds=1)
        self.session.post.return_value = self.rotation()
        self.assertEqual(await self.api.async_get_access_token(), "new-access")
        self.assertEqual(self.api.token_generation, generation + 1)
        self.persist.assert_called_once()
        # A push names the generation it was rejected with; an older one is a no-op.
        await self.api.refresh_access_token(generation=generation)
        self.session.post.assert_called_once()

    async def test_access_token_helper_requires_reauth_after_failed_refresh(self):
        self.api.token_expires_at = datetime.now() - timedelta(seconds=1)
        self.session.post.return_value = Response(401)
        for _ in range(2):
            with self.assertRaises(KumoCloudAuthError):
                await self.api.async_get_access_token()
        self.session.post.assert_called_once()

    async def test_repeated_rejection_is_bounded_and_requires_reauth(self):
        self.session.get.return_value = Response(401)
        self.session.post.return_value = self.rotation()
        for _ in range(2):
            with self.assertRaises(KumoCloudAuthError):
                await self.api.get_sites()
        self.assertEqual(self.session.get.call_count, 2)
        self.assertEqual(self.session.post.call_count, 1)

    async def test_refresh_401_and_403_are_auth_errors_without_repeated_rotation(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.api._auth_failed = False
                self.session.get.return_value = Response(401)
                self.session.post.return_value = Response(status)
                self.session.post.reset_mock()
                for _ in range(2):
                    with self.assertRaises(KumoCloudAuthError):
                        await self.api.get_sites()
                self.session.post.assert_called_once()

    async def test_concurrent_rejected_requests_share_one_refresh(self):
        self.session.get.side_effect = [
            Response(401),
            Response(401),
            Response(),
            Response(),
        ]
        self.session.post.return_value = self.rotation()
        await asyncio.gather(self.api.get_sites(), self.api.get_account_info())
        self.session.post.assert_called_once()
        self.persist.assert_called_once()
        self.assertEqual(self.session.get.call_count, 4)

    async def test_concurrent_rejected_refreshes_do_not_start_a_refresh_storm(self):
        self.session.get.return_value = Response(401)
        self.session.post.return_value = Response(403)
        results = await asyncio.gather(
            self.api.get_sites(), self.api.get_account_info(), return_exceptions=True
        )
        self.assertTrue(
            all(isinstance(result, KumoCloudAuthError) for result in results)
        )
        self.session.post.assert_called_once()
        self.persist.assert_not_called()

    async def test_concurrent_proactive_requests_share_one_refresh(self):
        self.api.token_expires_at = datetime.now() - timedelta(seconds=1)
        self.session.post.return_value = self.rotation()
        self.session.get.return_value = Response()
        await asyncio.gather(self.api.get_sites(), self.api.get_account_info())
        self.session.post.assert_called_once()
        self.persist.assert_called_once()

    async def test_command_recovers_explicit_auth_rejection_and_persists_rotation(self):
        self.session.post.side_effect = [
            Response(401),
            self.rotation(),
            Response(body={"success": True}),
        ]
        self.assertEqual(
            await self.api.send_command("unit-a", {"spHeat": 20}, wanted, started), {"success": True}
        )
        self.assertEqual(self.session.post.call_count, 3)
        self.persist.assert_called_once()
        self.assertEqual(
            self.session.post.call_args.kwargs["headers"]["Authorization"],
            "Bearer new-access",
        )

    async def test_account_throttle_blocks_new_reads_and_refresh(self):
        self.session.get.return_value = Response(429, retry="90")
        errors = await asyncio.gather(
            self.api.get_device_details("a"), self.api.get_device_details("b"),
            return_exceptions=True,
        )
        self.assertTrue(all(isinstance(e, KumoCloudConnectionError) for e in errors))
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.get_sites()
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.refresh_access_token()
        self.assertEqual(self.session.get.call_count, 2)
        self.session.post.assert_not_called()
        self.assertFalse(self.api._auth_failed)

    async def test_refresh_throttle_retries_under_lock(self):
        self.session.post.side_effect = [Response(429, retry="0"), self.rotation()]
        await asyncio.gather(
            self.api.refresh_access_token(), self.api.refresh_access_token()
        )
        self.assertEqual(self.session.post.call_count, 2)
        self.persist.assert_called_once()

    async def test_sites_share_throttling_only_for_the_same_account(self):
        self.api.username = "Test@example.invalid"
        self.session.get.return_value = Response(429, retry="60")
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.get_sites()
        with patch(
            "custom_components.kumo_cloud.api.async_get_clientsession",
            return_value=self.session,
        ):
            other = KumoCloudAPI(self.hass)
        other.access_token = "separate-token"
        other.username = "test@example.invalid"
        self.session.get.return_value = Response()
        with self.assertRaises(KumoCloudConnectionError):
            await other.get_sites()
        other.username = "another@example.invalid"
        await other.get_sites()
        self.assertEqual(self.session.get.call_count, 2)
        self.assertEqual(self.api.access_token, "old-access")

    async def test_short_throttle_is_bounded(self):
        self.session.get.return_value = Response(429, retry="0")
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.get_sites()
        self.assertEqual(self.session.get.call_count, 3)

    async def test_a_command_no_longer_wanted_after_a_cooldown_is_not_sent(self):
        self.session.post.return_value = Response(429, retry="0")
        wanted = AsyncMock(side_effect=[True, False])
        with self.assertRaises(CommandSuperseded):
            await self.api.send_command("unit-a", {"operationMode": "auto"}, wanted, started)
        self.session.post.assert_called_once()

    async def throttled_reads(self, answers):
        """Send a command whose own read runs into the limit, and count the asks.

        `self.starts` gets the number of POSTs made each time the API says that an
        attempt starts."""
        self.session.post.return_value = Response(body={})
        asked, self.starts = [], []

        async def wanted():
            asked.append(None)
            if len(asked) < answers[0]:
                error = ClientResponseError(Mock(), (), status=429)
                self.api._throttle(error, 0)
            return len(asked) < answers[1]

        async def pause(seconds):
            if seconds:
                self.api._cooldowns.clear()

        with patch("custom_components.kumo_cloud.api.asyncio.sleep", pause):
            try:
                await self.api.send_command(
                    "unit-a",
                    {"operationMode": "auto"},
                    wanted,
                    lambda: self.starts.append(self.session.post.call_count),
                )
            finally:
                self.asked = len(asked)

    async def test_a_command_is_judged_again_after_a_cooldown_its_read_ran_into(self):
        await self.throttled_reads((2, 9))
        self.assertEqual(self.asked, 2)
        self.session.post.assert_called_once()
        # Once, right before the POST: not when the first gate passed.
        self.assertEqual(self.starts, [0])

    async def test_a_command_no_longer_wanted_after_that_cooldown_is_not_sent(self):
        with self.assertRaises(CommandSuperseded):
            await self.throttled_reads((2, 2))
        self.session.post.assert_not_called()
        self.assertEqual(self.starts, [])

    async def test_a_command_gives_up_when_its_reads_stay_throttled(self):
        with self.assertRaises(KumoCloudConnectionError):
            await self.throttled_reads((9, 9))
        self.assertEqual(self.asked, 3)
        self.session.post.assert_not_called()
        self.assertEqual(self.starts, [])

    async def test_command_timeout_is_not_replayed(self):
        self.session.post.side_effect = TimeoutError
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.send_command("unit-a", {"spHeat": 20}, wanted, started)
        self.session.post.assert_called_once()
        self.persist.assert_not_called()

    async def test_http_success_with_rejected_command_body_raises(self):
        for body in (
            {"success": False},
            {"errors": ["invalidSetpoint"]},
            {"error": "invalidMode"},
        ):
            with self.subTest(body=body):
                self.session.post.return_value = Response(body=body)
                with self.assertRaises(KumoCloudConnectionError):
                    await self.api.send_command("unit-a", {"spHeat": 20}, wanted, started)

    async def test_invalid_token_pair_does_not_partially_rotate_or_persist(self):
        self.session.post.return_value = Response(body={"access": "new-access"})
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.refresh_access_token()
        self.assertEqual(
            (self.api.access_token, self.api.refresh_token),
            ("old-access", "old-refresh"),
        )
        self.persist.assert_not_called()

    async def test_successful_login_clears_auth_failure_and_persists(self):
        self.api._auth_failed = True
        self.session.post.return_value = Response(
            body={"token": {"access": "login-access", "refresh": "login-refresh"}}
        )
        await self.api.login("test@example.invalid", "test-password")
        self.assertFalse(self.api._auth_failed)
        self.assertEqual(self.api.refresh_token, "login-refresh")
        self.persist.assert_called_once()

    async def test_login_401_and_403_are_auth_errors(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.session.post.return_value = Response(status)
                with self.assertRaises(KumoCloudAuthError):
                    await self.api.login("test@example.invalid", "wrong")

    async def test_refresh_transport_failure_is_not_classified_as_invalid_credentials(
        self,
    ):
        self.session.post.side_effect = OSError("offline")
        with self.assertRaises(KumoCloudConnectionError):
            await self.api.refresh_access_token()
        self.assertFalse(self.api._auth_failed)


class CoordinatorAuthTests(IntegrationTestCase):
    async def test_account_auth_failure_is_not_recursively_retried(self):
        self.api.get_zones.side_effect = KumoCloudAuthError("expired")
        self.api.get_zones.reset_mock()
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.coordinator._async_update_data()
        self.api.get_zones.assert_awaited_once()
        self.api.refresh_access_token.assert_not_awaited()

    async def test_parallel_endpoint_auth_errors_reach_ha(self):
        for endpoint in (
            "get_device_details",
            "get_device_profile",
            "get_device_status",
            "get_zone_notification_preferences",
        ):
            method = getattr(self.api, endpoint)
            previous = method.side_effect
            with self.subTest(endpoint=endpoint):
                method.side_effect = KumoCloudAuthError("expired")
                with self.assertRaises(ConfigEntryAuthFailed):
                    await self.coordinator._async_update_data()
                method.side_effect = previous
        self.api.refresh_access_token.assert_not_awaited()

    async def test_direct_readback_auth_failure_starts_reauth(self):
        self.coordinator.config_entry = Mock()
        self.api.get_device_details.side_effect = KumoCloudAuthError("expired")
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.coordinator.async_refresh_device("unit-a")
        self.coordinator.config_entry.async_start_reauth.assert_called_once_with(
            self.hass
        )
        self.assertFalse(self.entity.available)

    async def test_scheduled_poll_uses_ha_reauthentication_and_marks_unavailable(self):
        self.coordinator.config_entry = Mock()
        self.api.get_device_details.side_effect = KumoCloudAuthError("expired")
        await self.coordinator.async_refresh()
        self.coordinator.config_entry.async_start_reauth_if_available.assert_called_once_with(
            self.hass
        )
        self.assertFalse(self.entity.available)
        self.assertIsInstance(self.coordinator.last_exception, ConfigEntryAuthFailed)


class CommandRejectionTests(IntegrationTestCase):
    @patch("custom_components.kumo_cloud.commands.SEND_GAP", 0)
    async def test_cloud_validation_translated_without_raw_error(self):
        import json
        from pathlib import Path

        from homeassistant.exceptions import HomeAssistantError

        translations = Path(__file__).parents[1] / "custom_components/kumo_cloud/translations"
        french = json.loads((translations / "fr.json").read_text())["exceptions"]
        session = Mock()
        with patch("custom_components.kumo_cloud.api.async_get_clientsession", return_value=session):
            api = KumoCloudAPI(self.hass)
        api.access_token = "test-token"
        self.coordinator.api = api
        for status, code, key in (
            (400, "invalidSpHeatIncrement", "heat_increment"),
            (200, "invalidSpCoolIncrement", "cool_increment"),
            (400, "private-value", "command_rejected"),
        ):
            with self.subTest(status=status, code=code):
                session.post.return_value = Response(status, {
                    "error": {"commands": code, "account": "private-value"}
                })
                with self.assertRaises(HomeAssistantError) as failure:
                    await self.entity.async_set_temperature(temperature=71)
                err = failure.exception
                self.assertEqual(err.translation_domain, "kumo_cloud")
                self.assertEqual(err.translation_key, key)
                self.assertEqual(err.translation_placeholders, {"device": "Bedroom"})
                message = french[key]["message"].format(**err.translation_placeholders)
                self.assertIn("Bedroom", message)
                if key != "command_rejected":
                    self.assertIn("0,5", message)
                self.assertNotIn("private-value", str(err))
                self.assertNotIn("unit-a", str(err))
                self.assertFalse(self.coordinator.cached_commands)


class ThrottleHeaderTests(HATestCase):
    async def test_seconds_http_dates_and_invalid_values(self):
        from datetime import UTC
        from email.utils import format_datetime

        from custom_components.kumo_cloud.api import _retry_delay

        self.assertEqual(_retry_delay("17", 1), 17)
        future = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
        self.assertTrue(118 < _retry_delay(future, 1) <= 120)
        self.assertEqual(_retry_delay("Sat, 01 Jan 2000 00:00:00 GMT", 1), 0)
        self.assertEqual(_retry_delay("invalid", 1), 2)
