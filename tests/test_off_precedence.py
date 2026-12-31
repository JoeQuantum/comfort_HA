"""An external OFF received while a mode change waits must win."""

from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import test_auth as http
from helpers import IntegrationTestCase, detail
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.kumo_cloud import commands
from custom_components.kumo_cloud.api import KumoCloudAPI


class OffPrecedence(IntegrationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        baseline = datetime.fromisoformat(self.device.device_data["updatedAt"])
        self.api.get_device_details.side_effect = lambda _: detail(
            updatedAt=baseline.isoformat()
        )
        self.now = baseline + timedelta(seconds=10)
        self.enterContext(patch.object(dt_util, "utcnow", side_effect=lambda: self.now))
        self.enterContext(patch.object(commands, "monotonic", return_value=100))
        # Keep the real queue and readback, but advance through waits explicitly.
        self.sleep = self.enterContext(patch("asyncio.sleep"))
        self.fan = {"fanSpeed": "low"}

    def push(self, *, age=0, **values):
        stamp = self.now - timedelta(seconds=age)
        self.assertTrue(
            self.coordinator.apply_push_update(
                "unit-a", {**values, "updatedAt": stamp.isoformat()}
            )
        )

    def during_gap(self, update):
        async def wait(seconds):
            if seconds == commands.SEND_GAP:
                self.now += timedelta(seconds=2)
                update()

        self.sleep.side_effect = wait

    @property
    def sent(self):
        return [call.args[1] for call in self.api.send_command.await_args_list]

    async def test_newer_off_cancels_queued_heat(self):
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
        await self.device.send_command(self.fan)
        self.during_gap(lambda: self.push(operationMode="off", power=0))
        with self.assertRaisesRegex(ServiceValidationError, "superseded"):
            await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        self.sleep.assert_any_await(commands.SEND_GAP)
        self.assertEqual(self.sent, [self.fan])
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.assertEqual(self.coordinator.pending_commands("unit-a"), self.fan)

    async def test_older_pending_mode_does_not_hide_new_off(self):
        await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT)
        self.during_gap(lambda: self.push(power=0))
        with self.assertRaisesRegex(ServiceValidationError, "superseded"):
            await self.entity.async_set_hvac_mode(HVACMode.COOL)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_turn_on_after_off_even_if_off_is_reported_again(self):
        await self.device.send_command(self.fan)
        self.push(power=0)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.now += timedelta(seconds=1)
        self.during_gap(lambda: self.push(power=0, operationMode="off"))
        await self.entity.async_turn_on()
        self.assertEqual(self.sent[1]["operationMode"], "cool")

    async def test_delayed_confirmation_of_our_own_off_allows_heat(self):
        await self.entity.async_turn_off()
        self.assertEqual(self.device.device_data["power"], 1)
        self.during_gap(lambda: self.push(power=0))
        await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        self.assertEqual([c["operationMode"] for c in self.sent], ["off", "heat"])

    async def test_repeated_off_after_empty_read_does_not_cancel_turn_on(self):
        self.push(power=0)
        await self.device.send_command(self.fan)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

        async def wait(seconds):
            if seconds == commands.SEND_GAP:
                self.now += timedelta(seconds=2)
                self.api.get_device_details.side_effect = [
                    {},
                    detail(power=0, updatedAt=self.now.isoformat()),
                    detail(),
                ]
                await self.coordinator.async_refresh_device("unit-a")
                await self.coordinator.async_refresh_device("unit-a")

        self.sleep.side_effect = wait
        await self.entity.async_turn_on()
        self.assertEqual(self.sent[1]["operationMode"], "cool")

    async def test_off_dated_before_heat_but_delivered_later_allows_heat(self):
        await self.device.send_command(self.fan)
        self.during_gap(lambda: self.push(power=0, age=3))
        await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        self.assertEqual(self.sent[1]["operationMode"], "heat")

    async def test_poll_with_power_off_stops_combined_mode_and_temperature(self):
        await self.device.send_command(self.fan)

        async def wait(seconds):
            if seconds == commands.SEND_GAP:
                self.now += timedelta(seconds=2)
                self.api.get_device_details.side_effect = lambda _: detail(
                    power=0, updatedAt=self.now.isoformat()
                )
                await self.coordinator.async_refresh()

        self.sleep.side_effect = wait
        with self.assertRaisesRegex(ServiceValidationError, "superseded"):
            await self.entity.async_set_temperature(
                hvac_mode=HVACMode.HEAT, temperature=71
            )
        self.assertEqual(self.sent, [self.fan])
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    def command_api(self):
        session = Mock()
        with patch(
            "custom_components.kumo_cloud.api.async_get_clientsession",
            return_value=session,
        ):
            client = KumoCloudAPI(self.hass)
        client.access_token = "test-access"
        client.refresh_token = "test-refresh"
        self.api.send_command.side_effect = client.send_command
        return client

    async def test_mode_only_off_during_account_wait_stops_first_post(self):
        client = self.command_api()

        async def wait():
            self.now += timedelta(seconds=1)
            self.push(operationMode="off")

        client._wait_for_account = wait
        with self.assertRaisesRegex(ServiceValidationError, "superseded"):
            await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        client.session.post.assert_not_called()

    async def test_off_during_rate_limit_stops_retry(self):
        client = self.command_api()

        async def wait():
            if client.session.post.called:
                self.now += timedelta(seconds=1)
                self.push(power=0)

        client._wait_for_account = wait
        client.session.post.side_effect = [http.Response(429, retry="1"), http.Response()]
        with self.assertRaisesRegex(ServiceValidationError, "superseded"):
            await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        client.session.post.assert_called_once()
        self.assertEqual(self.coordinator.pending_commands("unit-a"), {})

    async def test_off_during_token_refresh_stops_retry(self):
        client = self.command_api()

        def post(url, **kwargs):
            if url.endswith("/devices/send-command"):
                return http.Response(401)
            self.now += timedelta(seconds=1)
            self.push(power=0)
            return http.Response(
                body={"access": "new-access", "refresh": "new-refresh"}
            )

        client.session.post.side_effect = post
        with self.assertRaisesRegex(ServiceValidationError, "superseded"):
            await self.entity.async_set_hvac_mode(HVACMode.HEAT)
        self.assertEqual(client.access_token, "new-access")
        self.assertEqual(client.session.post.call_count, 2)
