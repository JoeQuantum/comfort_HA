"""Socket.IO push: reconnects, token refresh, stale updates and availability."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from helpers import IntegrationTestCase, detail
from homeassistant.components.climate import HVACMode
from socketio.exceptions import ConnectionError as SocketConnectionError

from custom_components.kumo_cloud.api import (
    KumoCloudAuthError,
    KumoCloudConnectionError,
)
from custom_components.kumo_cloud.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.kumo_cloud.push import KumoCloudPush
from custom_components.kumo_cloud.sensor import KumoCloudHumiditySensor


def jwt(user_id="user-1", tag="a"):
    claims = base64.urlsafe_b64encode(json.dumps({"id": user_id}).encode()).decode()
    return f"header.{claims.rstrip('=')}.sig-{tag}"


def stamp(seconds=0):
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


class FakeClient:
    """Stands in for socketio.AsyncClient; outcomes come from the test."""

    def __init__(self, harness, **kwargs):
        self.harness = harness
        self.kwargs = kwargs
        self.handlers = {}
        self.emitted = []
        self.headers = self.auth = None
        self.disconnected = False
        harness.clients.append(self)

    def on(self, event, handler):
        self.handlers[event] = handler

    async def connect(self, url, *, headers, auth, transports, wait_timeout):
        self.headers = await headers()
        self.auth = await auth()
        outcome = self.harness.outcomes.pop(0) if self.harness.outcomes else "ok"
        if outcome == "ok":
            await self.handlers["connect"]()
            return
        await self.handlers["connect_error"]({"message": outcome})
        raise SocketConnectionError(outcome)

    async def emit(self, event, data):
        if (event, data) in self.harness.emit_failures:
            raise ConnectionResetError(event)
        self.emitted.append((event, data))

    async def disconnect(self):
        self.disconnected = True

    async def fire(self, event, payload):
        await self.handlers[event](payload)

    async def drop(self):
        await self.handlers["disconnect"]("transport close")


class PushTests(IntegrationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clients = []
        self.outcomes = []
        self.emit_failures = set()
        self.delays = []
        self.ticks = asyncio.Semaphore(0)
        self.push_api = SimpleNamespace(
            access_token=jwt(),
            token_generation=1,
            async_get_access_token=AsyncMock(
                side_effect=lambda: self.push_api.access_token
            ),
            refresh_access_token=AsyncMock(),
        )
        self.push = KumoCloudPush(
            self.hass,
            self.push_api,
            self.coordinator,
            client_factory=lambda **kw: FakeClient(self, **kw),
            sleep=self.sleep,
        )
        self.coordinator.push = self.push

    async def asyncTearDown(self):
        await self.push.async_stop()
        await super().asyncTearDown()

    async def sleep(self, delay):
        self.delays.append(delay)
        await self.ticks.acquire()

    async def settle(self, check=lambda: True):
        for _ in range(200):
            await asyncio.sleep(0)
            if check():
                return
        self.fail("condition not reached")

    async def start(self):
        self.push.start()
        await self.settle(lambda: self.push.connected or self.delays)

    @property
    def polled(self):
        # The record time of the last read: the cloud can keep it for minutes
        # while values change.
        return self.coordinator.devices["unit-a"]["updatedAt"]

    @property
    def client(self):
        return self.clients[-1]

    async def update(self, **changes):
        payload = {"deviceSerial": "unit-a", "date": stamp(), **changes}
        await self.client.fire("device_update", payload)

    async def test_connect_subscribes_account_and_polled_devices(self):
        await self.start()
        self.assertTrue(self.push.connected)
        self.assertEqual(self.client.headers, {"Authorization": f"Bearer {jwt()}"})
        self.assertEqual(self.client.auth, {"token": jwt()})
        self.assertFalse(self.client.kwargs["reconnection"])
        self.assertEqual(
            self.client.emitted,
            [
                ("subscribe", ("", "user-1")),
                ("subscribe", "unit-a"),
                ("device_status_v2", "unit-a"),
                ("force_adapter_request", ("unit-a", "iuStatus")),
            ],
        )

    async def test_malformed_token_skips_account_subscription(self):
        self.push_api.access_token = "not-a-jwt"
        await self.start()
        self.assertNotIn(("subscribe", ("", "user-1")), self.client.emitted)
        self.assertIn(("subscribe", "unit-a"), self.client.emitted)

    async def test_push_updates_entities_without_postponing_the_poll(self):
        await self.start()
        with patch.object(self.coordinator, "async_set_updated_data") as set_data:
            await self.update(roomTemp=20, spCool=22.5, humidity=None, isSimulator=True)
        set_data.assert_not_called()
        self.assertEqual(self.device.device_data["roomTemp"], 20)
        self.assertEqual(self.device.zone_data["adapter"]["roomTemp"], 20)
        self.assertEqual(self.entity.native_target_temperature, 72)
        self.assertNotIn("isSimulator", self.device.device_data)
        # A null pushed value never blanks a polled one.
        self.coordinator.devices["unit-a"]["humidity"] = 40
        await self.update(humidity=None)
        self.assertEqual(self.device.device_data["humidity"], 40)
        self.assertEqual(self.push.events, 2)

    async def test_out_of_order_event_is_ignored(self):
        await self.start()
        await self.client.fire(
            "device_update", {"deviceSerial": "unit-a", "date": stamp(), "roomTemp": 21}
        )
        await self.client.fire(
            "device_update",
            {"deviceSerial": "unit-a", "date": stamp(-5), "roomTemp": 30},
        )
        self.assertEqual(self.device.device_data["roomTemp"], 21)

    async def test_push_older_than_polled_detail_is_ignored(self):
        await self.start()
        polled = self.device.device_data["updatedAt"]
        await self.update(roomTemp=30, updatedAt=stamp(-120))
        self.assertEqual(self.device.device_data["roomTemp"], 22)
        self.assertEqual(self.device.device_data["updatedAt"], polled)

    async def test_push_supersedes_a_readback_that_started_earlier(self):
        await self.start()
        readback, release = await self.slow_read(
            lambda: self.coordinator.async_refresh_device("unit-a"),
            roomTemp=25,
            updatedAt=self.polled,
        )
        await self.update(roomTemp=19)
        release.set()
        await readback
        self.assertEqual(self.device.device_data["roomTemp"], 19)

    async def test_push_supersedes_a_poll_that_started_earlier(self):
        await self.start()
        poll, release = await self.slow_read(
            self.coordinator.async_refresh, roomTemp=25, updatedAt=self.polled
        )
        await self.update(roomTemp=19)
        release.set()
        await poll
        self.assertTrue(self.coordinator.last_update_success)
        self.assertEqual(self.device.device_data["roomTemp"], 19)
        self.assertTrue(self.entity.available)

    async def test_push_confirms_a_pending_command(self):
        await self.start()
        self.coordinator.cache_command("unit-a", "spCool", 22.5)
        await self.update(spCool=22.5)
        self.assertEqual(self.coordinator.pending_commands("unit-a"), {})

    async def test_pushed_placeholder_keeps_previous_values(self):
        await self.start()
        await self.update(
            operationMode="unset", fanSpeed="unset", roomTemp=0, spCool=24
        )
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
        self.assertEqual(self.device.device_data["roomTemp"], 22)
        self.assertEqual(self.device.device_data["fanSpeed"], "auto")
        self.assertEqual(self.device.zone_data["adapter"]["roomTemp"], 22)
        self.assertEqual(self.device.device_data["spCool"], 24)  # A real field.

    async def test_partial_pushed_placeholder_drops_its_room_temp(self):
        await self.start()
        await self.update(roomTemp=0, fanSpeed="unset")
        self.assertEqual(self.device.device_data["roomTemp"], 22)
        self.assertEqual(self.device.device_data["fanSpeed"], "auto")
        await self.update(roomTemp=0)  # Alone, 0 is a reading.
        self.assertEqual(self.device.device_data["roomTemp"], 0)

    async def test_room_temp_zero_beside_unset_vane_is_a_reading(self):
        await self.start()
        await self.update(roomTemp=0, airDirection="unset")
        self.assertEqual(self.device.device_data["roomTemp"], 0)
        self.assertNotIn("airDirection", self.device.device_data)

    async def test_placeholder_read_keeps_the_held_stamp(self):
        """A push is ordered against the last real value, not the placeholder."""
        await self.start()
        self.api.get_device_details.side_effect = lambda _: detail(
            operationMode="unset", updatedAt=stamp(120)
        )
        await self.coordinator.async_refresh()
        self.assertEqual(self.device.device_data["operationMode"], "cool")
        # Older than the real read: dropped.
        await self.update(operationMode="heat", updatedAt=stamp(-60))
        self.assertEqual(self.device.device_data["operationMode"], "cool")
        # Between the real read and the placeholder: applied.
        await self.update(operationMode="dry", updatedAt=stamp(60))
        self.assertEqual(self.device.device_data["operationMode"], "dry")

    async def test_status_event_feeds_existing_offline_detection(self):
        await self.start()
        self.coordinator.devices["unit-a"]["updatedAt"] = stamp(-3600)
        await self.client.fire(
            "device_status_v2",
            {"deviceSerial": "unit-a", "date": stamp(), "status": "disconnected"},
        )
        self.assertFalse(self.entity.available)
        await self.client.fire(
            "device_status_v2",
            {"deviceSerial": "unit-a", "date": stamp(1), "status": "connected"},
        )
        self.assertTrue(self.entity.available)

    async def test_events_for_unsubscribed_devices_are_ignored(self):
        await self.start()
        await self.client.fire(
            "device_update", {"deviceSerial": "unit-b", "date": stamp(), "roomTemp": 5}
        )
        await self.client.fire("device_update", ["not", "a", "mapping"])
        self.assertNotIn("unit-b", self.coordinator.devices)
        self.assertEqual(self.push.events, 0)

    async def test_poll_keeps_entities_current_while_socket_is_down(self):
        self.outcomes = ["transport error"] * 3
        await self.start()
        self.assertFalse(self.push.connected)
        self.api.get_device_details.side_effect = lambda _: detail(roomTemp=18)
        await self.coordinator.async_refresh()
        self.assertTrue(self.entity.available)
        self.assertEqual(self.device.device_data["roomTemp"], 18)
        self.push_api.refresh_access_token.assert_not_awaited()

    async def test_failed_poll_stays_unavailable_while_push_arrives(self):
        await self.start()
        self.api.get_zones.side_effect = KumoCloudConnectionError("offline")
        await self.coordinator.async_refresh()
        await self.update(roomTemp=19)
        self.assertFalse(self.entity.available)
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail()}
        ]
        await self.coordinator.async_refresh()
        self.assertTrue(self.entity.available)

    async def test_server_disconnect_reconnects_and_resubscribes(self):
        self.coordinator.sensors_only = True
        await self.start()
        first = self.client
        await first.drop()
        await self.settle(lambda: self.delays == [2])
        self.assertTrue(first.disconnected)
        self.assertFalse(self.push.connected)
        self.ticks.release()
        await self.settle(lambda: len(self.clients) == 2 and self.push.connected)
        self.assertIn(("subscribe", "unit-a"), self.client.emitted)
        self.assertEqual(self.push.connects, 2)
        self.api.send_command.assert_not_called()

    async def test_failed_connects_back_off_to_the_cap(self):
        self.outcomes = ["transport error"] * 8
        await self.start()
        for attempt in range(2, 9):
            self.ticks.release()
            await self.settle(lambda attempt=attempt: len(self.delays) == attempt)
        self.assertEqual(self.delays, [2, 4, 8, 16, 32, 60, 60, 60])
        self.ticks.release()
        await self.settle(lambda: self.push.connected)

    async def test_long_connection_resets_backoff(self):
        self.outcomes = ["transport error", "transport error"]
        clock = [0.0]
        with patch(
            "custom_components.kumo_cloud.push.monotonic", side_effect=lambda: clock[0]
        ):
            await self.start()
            self.ticks.release()
            await self.settle(lambda: len(self.delays) == 2)
            self.ticks.release()
            await self.settle(lambda: self.push.connected)
            clock[0] += 61
            await self.client.drop()
            await self.settle(lambda: len(self.delays) == 3)
        self.assertEqual(self.delays, [2, 4, 2])

    async def test_rejected_token_is_refreshed_once_for_its_generation(self):
        self.outcomes = ["jwt expired"]

        async def rotate(*, generation):
            self.push_api.access_token = jwt(tag="b")
            self.push_api.token_generation = generation + 1

        self.push_api.refresh_access_token.side_effect = rotate
        await self.start()
        self.push_api.refresh_access_token.assert_awaited_once_with(generation=1)
        self.ticks.release()
        await self.settle(lambda: self.push.connected)
        self.assertEqual(self.client.auth, {"token": jwt(tag="b")})

    async def test_connection_error_does_not_refresh_the_token(self):
        self.outcomes = ["websocket connection failed"]
        await self.start()
        self.push_api.refresh_access_token.assert_not_awaited()

    async def test_failed_refresh_keeps_retrying_without_crashing(self):
        self.outcomes = ["unauthorized", "unauthorized"]
        self.push_api.refresh_access_token.side_effect = KumoCloudAuthError("revoked")
        await self.start()
        self.ticks.release()
        await self.settle(lambda: len(self.delays) == 2)
        self.assertEqual(self.push_api.refresh_access_token.await_count, 2)
        self.ticks.release()
        await self.settle(lambda: self.push.connected)

    async def test_waits_for_reauthentication_before_connecting(self):
        self.push_api.async_get_access_token.side_effect = KumoCloudAuthError("reauth")
        await self.start()
        self.assertEqual(self.delays, [2])
        self.assertFalse(self.push.connected)
        self.push_api.async_get_access_token.side_effect = lambda: jwt()
        self.ticks.release()
        await self.settle(lambda: self.push.connected)

    async def test_polled_device_changes_update_subscriptions(self):
        await self.start()
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-b", "name": "Office", "adapter": detail(deviceSerial="unit-b")}
        ]
        self.api.get_device_details.side_effect = lambda serial: detail(
            deviceSerial=serial
        )
        await self.coordinator.async_refresh()
        await self.settle(lambda: self.push.subscribed == {"unit-b"})
        self.assertIn(("unsubscribe", "unit-a"), self.client.emitted)
        self.assertIn(("subscribe", "unit-b"), self.client.emitted)

    async def test_stop_disconnects_and_stops_reconnecting(self):
        await self.start()
        client = self.client
        await self.push.async_stop()
        self.assertTrue(client.disconnected)
        self.assertFalse(self.push.connected)
        self.ticks.release()
        await asyncio.sleep(0)
        self.assertEqual(len(self.clients), 1)
        # Listener removal: a poll after stop must not schedule subscriptions.
        await self.coordinator.async_refresh()
        self.assertEqual(
            client.emitted[-1], ("force_adapter_request", ("unit-a", "iuStatus"))
        )

    async def test_diagnostics_report_push_state_without_identifiers(self):
        await self.start()
        await self.update(roomTemp=21)
        entry = SimpleNamespace(
            runtime_data=self.coordinator, as_dict=Mock(return_value={})
        )
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        self.assertEqual(
            result["push"],
            {
                "connected": True,
                "subscribed_devices": 1,
                "connects": 1,
                "events": 1,
                "seconds_since_last_event": 0,
            },
        )
        self.assertNotIn("unit-a", json.dumps(result["push"]))

    async def slow_read(self, start, **values):
        """Hold a detail read open; returns (entered, release)."""
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_detail(_):
            entered.set()
            await release.wait()
            return detail(**values)

        self.api.get_device_details.side_effect = slow_detail
        task = asyncio.create_task(start())
        await asyncio.wait_for(entered.wait(), timeout=2)
        return task, release

    async def test_push_sent_before_the_polled_detail_cannot_roll_it_back(self):
        await self.start()
        self.api.get_device_details.side_effect = lambda _: detail(spCool=23)
        await self.coordinator.async_refresh()
        # A short event (no updatedAt) sent before the poll's detail arrives late.
        await self.client.fire(
            "device_update",
            {"deviceSerial": "unit-a", "date": stamp(-30), "spCool": 22},
        )
        self.assertEqual(self.device.device_data["spCool"], 23)

    async def test_push_sent_before_a_readback_cannot_roll_it_back(self):
        await self.start()
        self.api.get_device_details.side_effect = lambda _: detail(spCool=23)
        await self.coordinator.async_refresh_device("unit-a")
        await self.client.fire(
            "device_update",
            {"deviceSerial": "unit-a", "date": stamp(-30), "spCool": 22},
        )
        self.assertEqual(self.device.device_data["spCool"], 23)

    async def test_newer_read_wins_over_a_push_that_arrived_during_it(self):
        await self.start()
        poll, release = await self.slow_read(
            self.coordinator.async_refresh, spCool=23, updatedAt=stamp(30)
        )
        await self.update(spCool=22)
        release.set()
        await poll
        self.assertEqual(self.device.device_data["spCool"], 23)

    async def test_status_event_does_not_block_later_device_fields(self):
        await self.start()
        await self.client.fire(
            "device_status_v2",
            {"deviceSerial": "unit-a", "date": stamp(30), "status": "connected"},
        )
        await self.update(roomTemp=19, updatedAt=stamp(10))
        self.assertEqual(self.device.device_data["roomTemp"], 19)

    async def test_partial_push_keeps_fields_a_concurrent_poll_read(self):
        await self.start()
        poll, release = await self.slow_read(
            self.coordinator.async_refresh, fanSpeed="high", updatedAt=self.polled
        )
        await self.update(roomTemp=19)
        release.set()
        await poll
        self.assertEqual(self.device.device_data["roomTemp"], 19)
        self.assertEqual(self.device.device_data["fanSpeed"], "high")

    async def test_partial_push_keeps_fields_a_concurrent_readback_read(self):
        await self.start()
        readback, release = await self.slow_read(
            lambda: self.coordinator.async_refresh_device("unit-a"),
            fanSpeed="high",
            updatedAt=self.polled,
        )
        await self.update(roomTemp=19)
        release.set()
        await readback
        self.assertEqual(self.device.device_data["roomTemp"], 19)
        self.assertEqual(self.device.device_data["fanSpeed"], "high")

    async def test_partial_push_confirms_only_fields_it_carries(self):
        await self.start()
        # The polled spCool already equals the request, but no reading has
        # confirmed it since the command was accepted.
        self.coordinator.cache_command("unit-a", "spCool", 25)
        self.coordinator.cache_command("unit-a", "operationMode", "cool")
        await self.update(roomTemp=21)
        self.assertEqual(
            self.coordinator.pending_commands("unit-a"),
            {"spCool": 25, "operationMode": "cool"},
        )
        # power reports on operationMode, so it confirms the mode request.
        await self.update(power=1)
        self.assertEqual(self.coordinator.pending_commands("unit-a"), {"spCool": 25})

    async def test_failed_device_read_keeps_the_subscription(self):
        await self.start()
        self.api.get_device_details.side_effect = KumoCloudConnectionError("offline")
        await self.coordinator.async_refresh()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(self.push.subscribed, {"unit-a"})
        self.assertNotIn(("unsubscribe", "unit-a"), self.client.emitted)

    async def test_reconnect_during_a_failed_device_read_still_subscribes(self):
        await self.start()
        self.api.get_device_details.side_effect = KumoCloudConnectionError("offline")
        await self.coordinator.async_refresh()
        await self.client.drop()
        await self.settle(lambda: self.delays == [2])
        self.ticks.release()
        await self.settle(lambda: len(self.clients) == 2 and self.push.connected)
        self.assertEqual(self.push.subscribed, {"unit-a"})

    async def test_failed_subscribe_is_retried(self):
        self.emit_failures = {("subscribe", "unit-a")}
        await self.start()
        self.assertEqual(self.push.subscribed, frozenset())
        self.emit_failures.clear()
        await self.coordinator.async_refresh()
        await self.settle(lambda: self.push.subscribed == {"unit-a"})
        self.assertIn(("subscribe", "unit-a"), self.client.emitted)

    async def test_failed_account_subscribe_is_retried(self):
        self.emit_failures = {("subscribe", ("", "user-1"))}
        await self.start()
        self.emit_failures.clear()
        await self.coordinator.async_refresh()
        await self.settle(lambda: ("subscribe", ("", "user-1")) in self.client.emitted)

    async def test_read_started_after_a_push_wins(self):
        await self.start()
        # Without a date, only the read order tells which is newer.
        await self.client.fire(
            "device_update", {"deviceSerial": "unit-a", "roomTemp": 19}
        )
        self.assertEqual(self.device.device_data["roomTemp"], 19)
        self.api.get_device_details.side_effect = lambda _: detail(
            roomTemp=25, updatedAt=stamp(-60)
        )
        await self.coordinator.async_refresh()
        self.assertEqual(self.device.device_data["roomTemp"], 25)

    async def test_push_sent_before_a_read_cannot_roll_back_a_lagging_updated_at(self):
        await self.start()
        # updatedAt can trail a setting change by minutes; the read still saw it.
        self.api.get_device_details.side_effect = lambda _: detail(
            spCool=23, updatedAt=self.polled
        )
        await self.coordinator.async_refresh()
        await self.client.fire(
            "device_update",
            {"deviceSerial": "unit-a", "date": stamp(-30), "spCool": 22},
        )
        self.assertEqual(self.device.device_data["spCool"], 23)
        await self.update(spCool=24)
        self.assertEqual(self.device.device_data["spCool"], 24)

    async def test_read_of_an_older_record_cannot_roll_back_a_push(self):
        reads = {
            "poll": self.coordinator.async_refresh,
            "readback": lambda: self.coordinator.async_refresh_device("unit-a"),
        }
        await self.start()
        for name, read in reads.items():
            with self.subTest(name):
                pushed = stamp(60 if name == "poll" else 120)
                await self.update(spCool=22.5, updatedAt=pushed)
                # The read starts after the push, but returns the record
                # from before it.
                self.api.get_device_details.side_effect = lambda _: detail(
                    spCool=25, updatedAt=stamp(-30)
                )
                await read()
                self.assertEqual(self.device.device_data["spCool"], 22.5)
                self.assertEqual(self.device.device_data["updatedAt"], pushed)

    async def test_full_push_with_the_read_updated_at_wins(self):
        await self.start()
        lagging = self.polled
        self.api.get_device_details.side_effect = lambda _: detail(
            spCool=25, updatedAt=lagging
        )
        await self.coordinator.async_refresh()
        # updatedAt has not moved yet, but the push was sent after the read.
        await self.update(spCool=22.5, updatedAt=lagging)
        self.assertEqual(self.device.device_data["spCool"], 22.5)

    async def test_older_poll_omitting_humidity_keeps_newer_push_reading(self):
        await self.start()
        older = self.polled
        await self.update(humidity=47, updatedAt=stamp())
        self.assertEqual(self.entity.current_humidity, 47)

        self.api.get_device_details.side_effect = lambda _: detail(updatedAt=older)
        await self.coordinator.async_refresh()
        self.assertEqual(self.entity.current_humidity, 47)

        # A newer snapshot can still clear a humidity reading it no longer reports.
        self.api.get_device_details.side_effect = lambda _: detail()
        await self.coordinator.async_refresh()
        self.assertIsNone(self.entity.current_humidity)

    async def test_zero_humidity_survives_older_readbacks_until_newer_null(self):
        await self.start()
        sensor = KumoCloudHumiditySensor(self.device)
        baseline = datetime.fromisoformat(self.polled)

        def record_time(seconds):
            return (baseline + timedelta(seconds=seconds)).isoformat()

        await self.update(humidity=0, updatedAt=record_time(5))
        stamps = self.coordinator._field_stamps
        pushed = stamps["unit-a"]["humidity"]
        self.api.get_device_details.side_effect = None
        for offset in (1, 3):
            self.api.get_device_details.return_value = detail(
                updatedAt=record_time(offset)
            )
            await self.coordinator.async_refresh_device("unit-a")
            self.assertEqual(self.entity.current_humidity, 0)
            self.assertEqual(sensor.native_value, 0)
            self.assertEqual(stamps["unit-a"]["humidity"], pushed)

        await self.update(humidity=56, updatedAt=record_time(4))
        self.assertEqual(sensor.native_value, 0)

        self.api.get_device_details.return_value = detail(
            updatedAt=record_time(6), humidity=None
        )
        await self.coordinator.async_refresh()
        self.assertIsNone(self.entity.current_humidity)
        self.assertIsNone(sensor.native_value)

    async def test_omitted_connection_flag_respects_offline_adapter(self):
        """An older detail without connected must not revive stale online state."""
        baseline = datetime.fromisoformat(self.polled)
        later = baseline + timedelta(minutes=10)
        adapter = detail(connected=False, updatedAt=later.isoformat())
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": adapter}
        ]
        older = detail(updatedAt=(baseline - timedelta(minutes=1)).isoformat())
        del older["connected"]
        self.api.get_device_details.side_effect = lambda _: older

        self.assertTrue(self.entity.available)
        with patch(
            "custom_components.kumo_cloud.coordinator.dt_util.utcnow", return_value=later
        ):
            await self.coordinator.async_refresh()
            self.assertTrue(self.coordinator.device_update_success["unit-a"])
            self.assertFalse(self.entity.available)

    async def test_room_sensor_tracks_climate_across_poll_readback_and_push(self):
        from homeassistant.util.unit_system import METRIC_SYSTEM

        from custom_components.kumo_cloud.sensor import KumoCloudTemperatureSensor

        self.hass.config.units = METRIC_SYSTEM
        sensor = KumoCloudTemperatureSensor(self.device)
        await self.start()

        def check(value):
            self.assertEqual(self.entity.native_current_temperature, value)
            self.assertEqual(sensor.native_value, value)

        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail(roomTemp=21)}
        ]
        await self.coordinator.async_refresh()
        check(22)
        self.api.get_device_details.side_effect = lambda _: detail(roomTemp=23)
        await self.coordinator.async_refresh_device("unit-a")
        check(23)
        await self.update(roomTemp=0)
        check(0)
        await self.update(roomTemp=24)
        check(24)

    async def test_confirmed_command_then_remote_override_beats_lagging_poll(self):
        await self.start()
        baseline = datetime.fromisoformat(self.polled)
        self.coordinator.cache_command("unit-a", "spCool", 22)
        accepted = (baseline + timedelta(seconds=1)).isoformat()
        await self.update(spCool=22, updatedAt=accepted)
        self.assertFalse(self.coordinator.pending_commands("unit-a"))
        await self.update(spCool=24, updatedAt=(baseline + timedelta(seconds=2)).isoformat())
        self.assertEqual(self.entity.native_target_temperature, 75)
        self.api.get_device_details.side_effect = lambda _: detail(spCool=22, updatedAt=accepted)
        await self.coordinator.async_refresh()
        self.assertEqual(self.entity.native_target_temperature, 75)

    async def test_unverified_standby_is_diagnostic_only(self):
        from homeassistant.components.climate import HVACAction

        await self.start()
        await self.update(roomTemp=29, spCool=22, operationMode="cool", standby=True)
        self.assertEqual(self.entity.hvac_action, HVACAction.COOLING)
        observations = self.coordinator.observations["unit-a"]
        self.assertTrue(observations["push_standby"])
        await self.update(standby="false")
        self.assertTrue(observations["push_standby"])
        await self.update(roomTemp=18, standby=False)
        self.assertFalse(observations["push_standby"])
        self.assertEqual(self.entity.hvac_action, HVACAction.IDLE)

    async def test_standby_metadata_is_not_a_live_transition(self):
        await self.start()
        before = self.entity.hvac_action
        await self.update(displayConfig={"standby": True}, hasStandby=True)
        self.assertNotIn("push_standby", self.coordinator.observations["unit-a"])
        self.assertEqual(self.entity.hvac_action, before)
        await self.update(standby=False)
        await self.update(displayConfig={"standby": True})
        self.assertFalse(self.coordinator.observations["unit-a"]["push_standby"])
        self.assertEqual(self.entity.hvac_action, before)
