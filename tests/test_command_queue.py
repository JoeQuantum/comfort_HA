"""Commands per unit: shown immediately, spaced, merged, and cleared only by reads."""

import asyncio
import logging
from datetime import timedelta
from types import MappingProxyType
from unittest.mock import patch

from helpers import IntegrationTestCase, accept, detail
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import EntityPlatform

from custom_components.kumo_cloud import climate as climate_platform
from custom_components.kumo_cloud.api import (
    KumoCloudConnectionError,
    KumoCloudError,
)
from custom_components.kumo_cloud.climate import KumoCloudClimate
from custom_components.kumo_cloud.const import MIN_SEND_GAP
from custom_components.kumo_cloud.coordinator import (
    KumoCloudDataUpdateCoordinator,
    KumoCloudDevice,
)
from custom_components.kumo_cloud.pending import IN_FLIGHT, SENT

REAL_SLEEP = asyncio.sleep
SLEEP = "custom_components.kumo_cloud.coordinator.asyncio.sleep"
WINDOW = "custom_components.kumo_cloud.coordinator.PENDING_WINDOW"
SLACK = "custom_components.kumo_cloud.coordinator.WINDOW_SLACK"
MODE = {"operationMode": "heat", "spHeat": 21.5}
SCHEDULE = {"spCool": 23.5, "spHeat": 20.5}
MANUAL = {"spCool": 22.0, "spHeat": 18.0}


async def settle():
    for _ in range(20):
        await REAL_SLEEP(0)


def wait(awaitable, timeout=2):
    """Every wait in these tests is bounded: a broken test fails, never hangs."""
    return asyncio.wait_for(awaitable, timeout)


class QueueHarness(IntegrationTestCase):
    """Gated cloud calls and instant send gaps; no tests of its own."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sleeps = []
        self.gap = None  # set to an Event to hold every wait but the 1 s one
        self.readback_gate = None  # set to an Event to hold the 1 s readback delay
        self.send_gate = None
        self.send_results = []
        self.sent = []
        self.detail_gates = []
        self.zone_gates = []
        self.detail_waiting = 0  # detail requests that met a gate

        async def sleep(delay, *_):
            self.sleeps.append(delay)
            if self.gap is not None and delay != 1:
                await self.gap.wait()
            if self.readback_gate is not None and delay == 1:
                await self.readback_gate.wait()
            await REAL_SLEEP(0)

        async def send_command(serial, commands):
            if self.send_gate is not None:
                await self.send_gate.wait()
            self.sent.append((serial, dict(commands)))
            if self.send_results:
                result = self.send_results.pop(0)
                if isinstance(result, Exception):
                    raise result
            return {}

        self.details = {"unit-a": detail()}

        async def get_device_details(serial):
            # What the cloud holds when the request goes out.
            record = dict(self.details.get(serial) or detail(deviceSerial=serial))
            if self.detail_gates:
                self.detail_waiting += 1
                await self.detail_gates.pop(0).wait()
            return record

        zones = self.api.get_zones.side_effect

        async def get_zones(site):
            if self.zone_gates:
                await self.zone_gates.pop(0).wait()
            return zones(site)

        self.patcher = patch(SLEEP, new=sleep)
        self.patcher.start()
        self.api.send_command.side_effect = send_command
        self.api.get_device_details.side_effect = get_device_details
        self.api.get_zones.side_effect = get_zones

    async def asyncTearDown(self):
        self.patcher.stop()
        await super().asyncTearDown()

    def gaps(self):
        """Waits before sends: every sleep but the 1 s readback delay."""
        return [delay for delay in self.sleeps if delay != 1]

    def commands(self):
        return [commands for _, commands in self.sent]

    def pending(self):
        return self.coordinator.pending.get("unit-a", [])

    def queue(self):
        return [c.commands for c in self.coordinator.pending.get("unit-a", [])]

    async def until(self, condition):
        """Wait, bounded, for a condition the loop will make true."""

        async def check():
            while not condition():
                await REAL_SLEEP(0.005)

        await wait(check())

    def report(self, **changes):
        """What the cloud reports for unit-a from now on."""
        self.details["unit-a"] = detail(**changes)


class CommandQueueTests(QueueHarness):
    # ---- the gap between sends ---------------------------------------------

    async def test_back_to_back_sends_to_one_unit_are_spaced(self):
        await wait(self.device.send_command({"spCool": 22.5}))
        self.assertEqual(self.gaps(), [])
        await wait(self.device.send_command({"spCool": 23}))
        self.assertEqual(len(self.gaps()), 1)
        self.assertAlmostEqual(self.gaps()[0], MIN_SEND_GAP, delta=0.5)
        # Time already passed counts toward the gap.
        self.coordinator._last_send["unit-a"] -= 2
        await wait(self.device.send_command({"spCool": 23.5}))
        self.assertAlmostEqual(self.gaps()[1], MIN_SEND_GAP - 2, delta=0.5)
        self.coordinator._last_send["unit-a"] -= MIN_SEND_GAP
        await wait(self.device.send_command({"spCool": 24}))
        self.assertEqual(len(self.gaps()), 2)
        self.assertEqual(len(self.sent), 4)

    async def test_mode_then_setpoints_go_out_in_order(self):
        """A scheduler sets the mode, then the setpoints a few ms later."""
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await REAL_SLEEP(0)
        await wait(asyncio.gather(first, self.device.send_command(dict(SCHEDULE))))
        self.assertEqual(self.commands(), [MODE, SCHEDULE])
        self.assertEqual(len(self.gaps()), 1)

    async def test_sends_to_different_units_do_not_wait_for_each_other(self):
        other = KumoCloudDevice(self.coordinator, "zone-b", "unit-b")
        await wait(self.device.send_command({"spCool": 22.5}))
        await wait(other.send_command({"spCool": 22.5}))
        self.assertEqual(self.gaps(), [])
        self.assertEqual(len(self.sent), 2)

    async def test_failed_send_still_counts_toward_the_gap(self):
        self.send_results = [KumoCloudConnectionError("rejected")]
        with self.assertRaises(KumoCloudConnectionError):
            await wait(self.device.send_command({"spCool": 22.5}))
        await wait(self.device.send_command({"spCool": 22.5}))
        self.assertEqual(len(self.gaps()), 1)
        self.assertAlmostEqual(self.gaps()[0], MIN_SEND_GAP, delta=0.5)

    async def test_value_shows_at_once_and_a_cancelled_wait_sends_nothing(self):
        self.coordinator._last_send["unit-a"] = self.hass.loop.time()
        self.gap = asyncio.Event()
        task = asyncio.create_task(self.device.send_command({"spCool": 22.5}))
        await settle()
        self.assertEqual(len(self.gaps()), 1)  # waiting out the gap
        self.assertEqual(self.entity.native_target_temperature, 72)  # shown now
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait(task)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.coordinator.pending, {})
        self.assertEqual(self.entity.native_target_temperature, 77)
        self.assertFalse(self.coordinator.command_locks["unit-a"].locked())

    async def test_unit_gone_during_the_gap_fails_the_call(self):
        """A poll that drops the unit during the wait: no empty send, no success."""
        self.coordinator._last_send["unit-a"] = self.hass.loop.time()
        self.gap = asyncio.Event()
        task = asyncio.create_task(self.device.send_command(dict(MANUAL)))
        await settle()
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        self.gap.set()
        with self.assertRaisesRegex(KumoCloudError, "dropped from the account"):
            await wait(task)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.coordinator.pending, {})

    async def test_command_to_another_unit_is_not_held_by_a_gap(self):
        """Through the entity platform's call limit, as a service call runs.

        Home Assistant runs each entity service call through
        async_request_call, under the semaphore the platform builds from
        PARALLEL_UPDATES. With PARALLEL_UPDATES = 1 every climate call waited
        for the one before it, so unit A's gap held unit B's command for up to
        5 s.
        """
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail()},
            {
                "id": "zone-b",
                "name": "Office",
                "adapter": detail(deviceSerial="unit-b"),
            },
        ]
        await self.coordinator.async_refresh()
        platform = EntityPlatform(
            hass=self.hass,
            logger=logging.getLogger(__name__),
            domain="climate",
            platform_name="kumo_cloud",
            platform=climate_platform,
            scan_interval=timedelta(seconds=60),
            entity_namespace=None,
        )
        # What async_add_entities gives each entity of an async platform
        # (adding them for real needs the integration loader and registries).
        limit = platform._get_parallel_updates_semaphore(False)
        entities = []
        for zone_id, serial in (("zone-a", "unit-a"), ("zone-b", "unit-b")):
            entity = KumoCloudClimate(
                KumoCloudDevice(self.coordinator, zone_id, serial)
            )
            entity.hass = self.hass
            entity.entity_id = f"climate.{serial.replace('-', '_')}"
            entity.async_write_ha_state = lambda: None
            entity.parallel_updates = limit
            entities.append(entity)
        unit_a, unit_b = entities

        self.coordinator._last_send["unit-a"] = self.hass.loop.time()
        self.gap = asyncio.Event()
        call_a = asyncio.create_task(
            unit_a.async_request_call(unit_a.async_set_fan_mode("low"))
        )
        await settle()
        self.assertEqual(len(self.gaps()), 1)  # unit A waits out its gap
        await wait(unit_b.async_request_call(unit_b.async_set_fan_mode("low")))
        self.assertEqual(self.sent, [("unit-b", {"fanSpeed": "quiet"})])
        self.gap.set()
        await wait(call_a)
        self.assertEqual(self.sent[-1], ("unit-a", {"fanSpeed": "quiet"}))

    # ---- pending state -------------------------------------------------------

    async def test_accepted_command_shows_until_a_read_shows_it(self):
        await wait(self.device.send_command(dict(MANUAL)))
        self.assertEqual(self.coordinator.devices["unit-a"]["spCool"], 25)
        self.assertEqual(self.device.control_data["spCool"], 22.0)
        await self.coordinator.async_refresh_device("unit-a")  # lags
        self.assertEqual(self.device.control_data["spCool"], 22.0)
        self.report(**MANUAL)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.coordinator.pending, {})
        self.report(spCool=26.0)  # changed at the remote afterwards
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.device.control_data["spCool"], 26.0)

    async def test_read_clears_only_leading_commands(self):
        """A then B: a read showing B but not A clears neither."""
        await wait(self.device.send_command({"spCool": 22.0, "spHeat": 18.0}))
        await wait(self.device.send_command({"spCool": 25.5}))
        self.report(spCool=25.5)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(len(self.queue()), 2)
        self.report(spCool=22.0, spHeat=18.0)  # the cloud has done A
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.queue(), [{"spCool": 25.5}])
        self.assertEqual(self.device.control_data["spCool"], 25.5)

    async def test_superseded_command_does_not_hold_the_queue(self):
        """72, then 74 while dragging the card: 72 is never reported."""
        await wait(self.device.send_command({"spCool": 22.0}))
        await wait(self.device.send_command({"spCool": 23.5}))
        self.report(spCool=23.5)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.coordinator.pending, {})

    async def test_read_before_the_send_is_accepted_does_not_confirm_it(self):
        self.send_gate = asyncio.Event()
        task = asyncio.create_task(self.device.send_command({"spCool": 22.0}))
        await settle()
        self.report(spCool=22.0)  # set at the remote meanwhile
        await self.coordinator.async_refresh_device("unit-a")
        self.report(spCool=25)  # and back
        self.send_gate.set()
        await wait(task)
        await self.coordinator.async_refresh_device("unit-a")  # lags the command
        self.assertEqual(self.device.control_data["spCool"], 22.0)

    async def test_removed_unit_takes_its_commands_with_it(self):
        await wait(self.device.send_command(dict(MANUAL)))
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        self.assertEqual(self.coordinator.pending, {})
        self.assertEqual(self.coordinator._windows, {})

    # ---- failures, merging and cancellation ---------------------------------

    async def test_failed_send_does_not_strand_the_queued_command(self):
        """The mode send fails while the setpoints wait behind it."""
        self.send_gate = asyncio.Event()
        self.send_results = [KumoCloudConnectionError("HTTP error: 500")]
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        second = asyncio.create_task(self.device.send_command(dict(SCHEDULE)))
        await settle()
        self.send_gate.set()
        results = await wait(asyncio.gather(first, second, return_exceptions=True))
        self.assertIsInstance(results[0], KumoCloudConnectionError)
        self.assertIsNone(results[1])
        await wait(self.device.send_command(dict(MANUAL)))
        self.assertEqual(self.commands(), [MODE, SCHEDULE, MANUAL])

    async def test_error_reaches_every_caller_of_the_failed_batch(self):
        self.send_gate = asyncio.Event()
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        second = asyncio.create_task(self.device.send_command({"spCool": 25.5}))
        third = asyncio.create_task(self.device.send_command({"spHeat": 19.0}))
        await settle()
        self.send_results = [None, KumoCloudConnectionError("HTTP error: 500")]
        self.send_gate.set()
        results = await wait(
            asyncio.gather(first, second, third, return_exceptions=True)
        )
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], KumoCloudConnectionError)
        self.assertIsInstance(results[2], KumoCloudConnectionError)
        self.assertEqual(self.commands(), [MODE, {"spCool": 25.5, "spHeat": 19.0}])
        # The refused values are not shown; the accepted mode still is.
        self.assertEqual(self.device.control_data["spHeat"], 21.5)
        self.assertEqual(self.device.control_data["spCool"], 25)

    async def test_commands_queued_behind_a_send_merge_last_write_wins(self):
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await REAL_SLEEP(0)
        await wait(
            asyncio.gather(
                first,
                self.device.send_command({"spCool": 25.5, "spHeat": 20.5}),
                self.device.send_command({"spCool": 24.0}),
            )
        )
        self.assertEqual(self.commands(), [MODE, {"spCool": 24.0, "spHeat": 20.5}])
        self.report(operationMode="heat", spCool=24.0, spHeat=20.5)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.coordinator.pending, {})

    async def test_cancelled_sender_does_not_drop_the_queued_command(self):
        self.send_gate = asyncio.Event()
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        second = asyncio.create_task(self.device.send_command(dict(SCHEDULE)))
        await settle()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait(first)
        self.send_gate.set()
        await wait(second)
        self.assertEqual(self.commands(), [SCHEDULE])
        # MODE may have reached the cloud, so it stays shown, SCHEDULE after it.
        self.assertEqual(self.queue(), [MODE, SCHEDULE])

    async def test_cancelled_queued_caller_sends_nothing(self):
        self.send_gate = asyncio.Event()
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        second = asyncio.create_task(self.device.send_command({"spCool": 30.0}))
        await settle()
        self.assertEqual(self.device.control_data["spCool"], 30.0)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait(second)
        self.assertEqual(self.device.control_data["spCool"], 25)
        self.send_gate.set()
        await wait(first)
        self.assertEqual(self.commands(), [MODE])

    async def test_cancelled_sender_puts_back_the_commands_it_carried(self):
        """A's send also carries B's command; A is cancelled while it is out."""
        self.send_gate = first_gate = asyncio.Event()
        earlier = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        a = asyncio.create_task(self.device.send_command({"spCool": 25.5}))
        b = asyncio.create_task(self.device.send_command({"spHeat": 19.0}))
        await settle()
        self.send_gate = asyncio.Event()  # holds the next send, A's batch
        first_gate.set()
        await wait(earlier)

        async def batch_out():
            while self.coordinator.pending["unit-a"][1].state != IN_FLIGHT:
                await REAL_SLEEP(0)

        await wait(batch_out())
        a.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait(a)
        self.send_gate.set()
        await wait(b)
        self.assertEqual(self.commands(), [MODE, {"spHeat": 19.0}])

    async def test_both_callers_cancelled_leave_no_orphan_command(self):
        """B rides in A's send; B is cancelled, then A: nobody is left to send B."""
        self.send_gate = first_gate = asyncio.Event()
        earlier = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        a = asyncio.create_task(self.device.send_command({"spCool": 25.5}))
        b = asyncio.create_task(self.device.send_command({"spHeat": 19.0}))
        await settle()
        self.send_gate = asyncio.Event()
        first_gate.set()
        await wait(earlier)

        async def batch_out():
            while self.coordinator.pending["unit-a"][1].state != IN_FLIGHT:
                await REAL_SLEEP(0)

        await wait(batch_out())
        for task in (b, a):
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await wait(task)
        self.send_gate.set()
        await settle()
        self.assertEqual(self.commands(), [MODE])
        # A's request may have arrived, so it stays shown; B is gone.
        self.assertEqual(self.queue(), [MODE, {"spCool": 25.5}])
        self.assertFalse(self.coordinator.command_locks["unit-a"].locked())

    async def test_cancelled_sender_shows_what_it_sent(self):
        """A sets 22, B sets 24 and the fan; A's send carries 24. Both callers
        cancelled while it is out: A's setting shows the 24 that went out, not
        its own 22, and A does not take B's fan setting."""
        self.send_gate = first_gate = asyncio.Event()
        earlier = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        a = asyncio.create_task(self.device.send_command({"spCool": 22.0}))
        b = asyncio.create_task(
            self.device.send_command({"spCool": 24.0, "fanSpeed": "quiet"})
        )
        await settle()
        self.send_gate = asyncio.Event()
        first_gate.set()
        await wait(earlier)

        async def batch_out():
            while self.coordinator.pending["unit-a"][1].state != IN_FLIGHT:
                await REAL_SLEEP(0)

        await wait(batch_out())
        for task in (b, a):
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await wait(task)
        self.assertEqual(self.queue(), [MODE, {"spCool": 24.0}])
        self.assertEqual(self.device.control_data["spCool"], 24.0)
        self.assertEqual(self.device.control_data["fanSpeed"], "auto")
        self.report(operationMode="heat", spHeat=21.5, spCool=24.0)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.coordinator.pending, {})

    async def test_readback_waits_for_the_last_queued_command(self):
        """No readback after a send while another command waits to go out."""
        self.send_gate = asyncio.Event()
        first = asyncio.create_task(self.device.send_command(dict(MODE)))
        await settle()
        second = asyncio.create_task(self.device.send_command(dict(SCHEDULE)))
        await settle()
        reads = self.api.get_device_details.await_count
        self.send_gate.set()
        await wait(asyncio.gather(first, second))
        self.assertEqual(self.commands(), [MODE, SCHEDULE])
        self.assertEqual(self.api.get_device_details.await_count, reads + 1)

    async def test_empty_readback_does_not_clear_a_superseded_command(self):
        """22 then 23: 22 is never reported, but an empty read shows nothing."""
        await wait(self.device.send_command({"spCool": 22.0}))
        self.readback_gate = asyncio.Event()  # 23's own readback would clear 22
        task = asyncio.create_task(self.device.send_command({"spCool": 23.0}))
        await self.until(lambda: [c.state for c in self.pending()] == [SENT, SENT])
        self.api.get_device_details.side_effect = lambda _: {}
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.queue(), [{"spCool": 22.0}, {"spCool": 23.0}])
        self.readback_gate.set()
        await wait(task)

    async def test_empty_poll_does_not_clear_a_superseded_command(self):
        await wait(self.device.send_command({"spCool": 22.0}))
        self.readback_gate = asyncio.Event()  # 23's own readback would clear 22
        task = asyncio.create_task(self.device.send_command({"spCool": 23.0}))
        await self.until(lambda: [c.state for c in self.pending()] == [SENT, SENT])
        self.api.get_device_details.side_effect = lambda _: {}
        await self.coordinator.async_refresh()
        self.assertEqual(self.queue(), [{"spCool": 22.0}, {"spCool": 23.0}])
        self.readback_gate.set()
        await wait(task)

    async def test_listeners_see_the_value_when_it_is_queued(self):
        seen = []
        remove = self.coordinator.async_add_listener(
            lambda: seen.append(self.device.control_data["spCool"])
        )
        self.send_gate = asyncio.Event()
        task = asyncio.create_task(self.device.send_command({"spCool": 22.0}))
        await settle()
        self.assertEqual(seen, [22.0])  # before the send went out
        self.send_gate.set()
        await wait(task)
        remove()

    async def test_listeners_see_a_refused_value_go(self):
        seen = []
        remove = self.coordinator.async_add_listener(
            lambda: seen.append(self.device.control_data["spCool"])
        )
        self.send_results = [KumoCloudConnectionError("rejected")]
        with self.assertRaises(KumoCloudConnectionError):
            await wait(self.device.send_command({"spCool": 22.0}))
        remove()
        self.assertEqual(seen[-1], 25)

    # ---- the pending window --------------------------------------------------

    async def test_window_does_not_drop_a_command_not_yet_sent(self):
        """The window starts when the cloud accepts the command."""
        with patch(WINDOW, 0.1):
            self.send_gate = asyncio.Event()
            polls = self.api.get_zones.await_count
            task = asyncio.create_task(self.device.send_command(dict(MANUAL)))
            await REAL_SLEEP(0.3)  # longer than the window, still not sent
            self.assertEqual(self.device.control_data["spCool"], 22.0)
            self.assertEqual(self.api.get_zones.await_count, polls)
            self.send_gate.set()
            await wait(task)
            self.assertEqual(self.device.control_data["spCool"], 22.0)
            await REAL_SLEEP(0.3)
            await settle()
        self.assertEqual(self.api.get_zones.await_count, polls + 1)
        self.assertEqual(self.device.control_data["spCool"], 25)

    async def test_window_end_drops_its_commands_even_if_the_read_raises(self):
        tasks = []

        async def raising_refresh():
            tasks.append(asyncio.current_task())
            raise RuntimeError("a listener raised")

        with patch(WINDOW, 0.05):
            await wait(self.device.send_command(dict(MANUAL)))
            with patch.object(self.coordinator, "async_refresh", raising_refresh):
                await REAL_SLEEP(0.2)
                await settle()
        self.assertEqual(self.coordinator.pending, {})
        self.assertEqual(self.device.control_data["spCool"], 25)
        # The window's task raised the read's error; retrieved here, it is not
        # reported as never retrieved.
        (task,) = tasks
        self.assertIsInstance(task.exception(), RuntimeError)

    async def test_send_during_the_window_end_read_reads_once(self):
        """Accepted while the window's read is out: no second read, own window."""
        with patch(WINDOW, 0.05) as _:
            await wait(self.device.send_command(dict(MANUAL)))
            polls = self.api.get_zones.await_count
            gate = asyncio.Event()
            self.detail_gates = [gate]
            await REAL_SLEEP(0.15)  # the window ended; its read waits on the gate
            self.assertEqual(self.api.get_zones.await_count, polls + 1)
            self.send_gate = asyncio.Event()
            task = asyncio.create_task(self.device.send_command({"spHeat": 17.0}))
            await REAL_SLEEP(0.05)
        with patch(WINDOW, 300):
            self.send_gate.set()  # accepted while the read is still out
            await wait(task)
            gate.set()
            await REAL_SLEEP(0.05)
            await settle()
        self.assertEqual(self.api.get_zones.await_count, polls + 1)
        self.assertEqual(self.queue(), [{"spHeat": 17.0}])
        self.assertIn("unit-a", self.coordinator._windows)
        self.assertEqual(self.device.control_data["spHeat"], 17.0)

    async def test_failed_send_during_the_window_end_read_reads_once(self):
        with patch(WINDOW, 0.05):
            await wait(self.device.send_command(dict(MANUAL)))
            polls = self.api.get_zones.await_count
            gate = asyncio.Event()
            self.detail_gates = [gate]
            await REAL_SLEEP(0.15)
            self.assertEqual(self.api.get_zones.await_count, polls + 1)
            self.send_results = [KumoCloudConnectionError("500")]
            with self.assertRaises(KumoCloudConnectionError):
                await wait(self.device.send_command({"spHeat": 17.0}))
            await REAL_SLEEP(0.05)
            gate.set()
            await REAL_SLEEP(0.2)
            await settle()
        self.assertEqual(self.api.get_zones.await_count, polls + 1)
        self.assertEqual(self.coordinator.pending, {})


class PendingWindowTests(QueueHarness):
    """Each accepted command's own window, and which reads may clear it."""

    def window(self, length, slack=0.01):
        for name, value in ((WINDOW, length), (SLACK, slack)):
            patcher = patch(name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def polls(self):
        return self.api.get_zones.await_count

    async def test_each_command_has_its_own_window(self):
        """A command no read shows ends with its own window, while others keep
        coming; later commands do not extend it."""
        self.window(0.4)
        await wait(self.device.send_command({"fanSpeed": "quiet"}))  # not reported
        for setpoint in (22.0, 22.5, 23.0):
            await REAL_SLEEP(0.15)
            self.details["unit-a"]["spCool"] = setpoint  # the cloud takes these
            await wait(self.device.send_command({"spCool": setpoint}))
        await REAL_SLEEP(0.15)  # 0.6 s: past the fan's window, not the last one's
        await settle()
        self.assertEqual(self.device.control_data["fanSpeed"], "auto")
        self.assertEqual(self.device.control_data["spCool"], 23.0)
        await self.until(lambda: not self.coordinator.pending)

    async def test_windows_ending_together_end_with_one_read(self):
        """A mode change and the setpoints a gap later: one read at the end."""
        self.window(0.1, slack=0.1)
        await wait(self.device.send_command({"operationMode": "heat"}))
        await REAL_SLEEP(0.04)  # the send gap, scaled down
        await wait(self.device.send_command({"spCool": 22.0}))
        polls = self.polls()
        await self.until(lambda: not self.coordinator.pending)
        await REAL_SLEEP(0.1)
        await settle()
        self.assertEqual(self.polls(), polls + 1)

    async def test_a_later_command_keeps_its_own_window(self):
        self.window(0.4)
        await wait(self.device.send_command({"fanSpeed": "quiet"}))  # not reported
        await REAL_SLEEP(0.2)
        await wait(self.device.send_command({"spHeat": 17.0}))  # nor this
        await REAL_SLEEP(0.26)  # 0.46: the fan's window is over, not this one
        await settle()
        self.assertEqual(self.device.control_data["fanSpeed"], "auto")
        self.assertEqual(self.device.control_data["spHeat"], 17.0)
        await self.until(lambda: not self.coordinator.pending)
        self.assertEqual(self.device.control_data["spHeat"], 20)

    async def test_window_end_read_clears_the_commands_behind(self):
        """The read that ends a window also clears the later commands it shows."""
        self.window(0.4)
        await wait(self.device.send_command({"fanSpeed": "quiet"}))  # not reported
        await REAL_SLEEP(0.3)
        self.details["unit-a"]["spCool"] = 22.0  # the cloud takes this one
        await wait(self.device.send_command({"spCool": 22.0}))
        polls = self.polls()
        await REAL_SLEEP(0.15)  # 0.45: the fan's window has ended
        await settle()
        self.assertEqual(self.coordinator.pending, {})
        self.assertEqual(self.polls(), polls + 1)
        await REAL_SLEEP(0.4)  # past the spCool command's own window
        await settle()
        self.assertEqual(self.polls(), polls + 1)  # no second read

    async def test_ended_command_goes_with_the_read_that_clears_the_one_behind(self):
        """A sets the fan and 22, B sets 25: the entity never shows 22 again."""
        self.window(0.4)
        await wait(self.device.send_command({"fanSpeed": "quiet", "spCool": 22.0}))
        await REAL_SLEEP(0.2)
        self.details["unit-a"]["spCool"] = 25.0
        await wait(self.device.send_command({"spCool": 25.0}))
        seen = []
        remove = self.coordinator.async_add_listener(
            lambda: seen.append(self.device.control_data["spCool"])
        )
        await REAL_SLEEP(0.3)  # past A's window, before B's
        await settle()
        remove()
        self.assertEqual(self.coordinator.pending, {})
        self.assertTrue(seen)
        self.assertNotIn(22.0, seen)

    async def test_clearing_the_oldest_command_re_times_the_window(self):
        """A, B, C accepted 0.2 s apart; a read shows A: B and C end with one read."""
        # Windows end at 0.8, 1.0 and 1.2. Armed for B (1.0), the slack takes C
        # too; left armed for A (0.8), it would take B but not C.
        self.window(0.8, slack=0.3)
        await wait(self.device.send_command({"spCool": 22.0}))
        await REAL_SLEEP(0.2)
        await wait(self.device.send_command({"fanSpeed": "quiet"}))  # not reported
        await REAL_SLEEP(0.2)
        await wait(self.device.send_command({"spHeat": 17.0}))  # not reported
        await REAL_SLEEP(0.1)
        self.details["unit-a"]["spCool"] = 22.0
        await self.coordinator.async_refresh_device("unit-a")  # shows A
        self.assertEqual(self.queue(), [{"fanSpeed": "quiet"}, {"spHeat": 17.0}])
        polls = self.polls()
        await self.until(lambda: not self.coordinator.pending)
        await REAL_SLEEP(0.3)
        await settle()
        self.assertEqual(self.polls(), polls + 1)

    async def test_a_read_started_before_acceptance_cannot_clear_it(self):
        """A slow read out before the command was accepted, returning before the
        readback: it may hold the commanded value, but it neither clears the
        command nor publishes its older record."""
        self.report(spCool=22.0)
        gate = asyncio.Event()
        self.detail_gates = [gate]
        slow = asyncio.create_task(self.coordinator.async_refresh_device("unit-a"))
        await settle()  # out, holding 22
        self.readback_gate = asyncio.Event()
        send = asyncio.create_task(self.device.send_command({"spCool": 22.0}))
        await self.until(lambda: 1 in self.sleeps)  # accepted; readback not yet
        gate.set()
        await wait(slow)
        self.assertEqual(self.queue(), [{"spCool": 22.0}])
        self.assertEqual(self.coordinator.devices["unit-a"]["spCool"], 25)
        self.readback_gate.set()
        await wait(send)  # the readback, started after acceptance, shows it
        self.assertEqual(self.coordinator.pending, {})

    async def test_a_read_out_before_a_cancelled_send_cannot_clear_its_command(self):
        """The sender is cancelled mid-send: the command is kept from then on,
        and a read that left before cannot clear it, whatever it holds."""
        self.report(spCool=22.0)
        gate = asyncio.Event()
        self.detail_gates = [gate]
        slow = asyncio.create_task(self.coordinator.async_refresh_device("unit-a"))
        await settle()  # out, holding 22
        self.send_gate = asyncio.Event()
        send = asyncio.create_task(self.device.send_command({"spCool": 22.0}))
        await settle()
        send.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wait(send)
        gate.set()
        await wait(slow)
        self.assertEqual(self.queue(), [{"spCool": 22.0}])
        await self.coordinator.async_refresh_device("unit-a")  # a read after it
        self.assertEqual(self.coordinator.pending, {})

    async def test_a_read_out_when_the_window_ends_cannot_drop_the_command(self):
        """A readback holding the old 25 returns after the window ended, before
        the window's own read: it neither shows nor drops the command."""
        self.window(0.3)
        await wait(self.device.send_command({"spCool": 22.0}))  # still reports 25
        await REAL_SLEEP(0.2)
        old = asyncio.Event()
        self.detail_gates = [old]
        readback = asyncio.create_task(self.coordinator.async_refresh_device("unit-a"))
        await settle()  # out, holding 25
        self.details["unit-a"]["spCool"] = 22.0  # the cloud takes it
        zones = asyncio.Event()
        self.zone_gates = [zones]  # holds the window's read before it starts
        seen = []
        remove = self.coordinator.async_add_listener(
            lambda: seen.append(self.device.control_data["spCool"])
        )
        command = self.coordinator.pending["unit-a"][0]
        await self.until(lambda: command.window_over_at is not None)
        old.set()
        await wait(readback)
        self.assertEqual(self.device.control_data["spCool"], 22.0)
        zones.set()
        await self.until(lambda: not self.coordinator.pending)
        remove()
        self.assertNotIn(25, seen)

    async def test_empty_read_does_not_drop_an_ended_command(self):
        """The window's read is out; an empty readback started after the window
        ended reads nothing, so it drops nothing."""
        self.window(0.05)
        await wait(self.device.send_command(dict(MANUAL)))
        gate = asyncio.Event()
        self.detail_gates = [gate]
        await self.until(lambda: self.detail_waiting == 1)  # the window's read
        self.api.get_device_details.side_effect = lambda _: {}
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.queue(), [MANUAL])
        gate.set()
        await self.until(lambda: not self.coordinator.pending)

    async def test_ended_command_arms_no_window_while_its_read_is_out(self):
        """A refused send while the window's read is out arms no timer for it."""
        self.window(0.05)
        await wait(self.device.send_command(dict(MANUAL)))
        gate = asyncio.Event()
        self.detail_gates = [gate]
        await self.until(lambda: self.detail_waiting == 1)  # the window's read
        self.assertNotIn("unit-a", self.coordinator._windows)
        self.send_results = [KumoCloudConnectionError("500")]
        with self.assertRaises(KumoCloudConnectionError):
            await wait(self.device.send_command({"spHeat": 17.0}))
        self.assertEqual(self.queue(), [MANUAL])
        self.assertNotIn("unit-a", self.coordinator._windows)
        gate.set()
        await self.until(lambda: not self.coordinator.pending)

    async def test_a_later_window_does_not_end_an_ended_command_again(self):
        """A's window ended at 0.4 with its read out; B's ends at 0.7. A
        readback started between them may drop A, not B."""
        self.window(0.4)
        await wait(self.device.send_command({"fanSpeed": "quiet"}))  # A
        await REAL_SLEEP(0.3)
        await wait(self.device.send_command({"spHeat": 17.0}))  # B
        window_read, readback_gate = asyncio.Event(), asyncio.Event()
        self.detail_gates = [window_read, readback_gate]
        await self.until(lambda: self.detail_waiting == 1)  # A's window read
        a, b = self.coordinator.pending["unit-a"]
        self.assertIsNotNone(a.window_over_at)
        self.assertIsNone(b.window_over_at)
        # A refused send re-arms the timer, for B only.
        self.send_results = [KumoCloudConnectionError("500")]
        with self.assertRaises(KumoCloudConnectionError):
            await wait(self.device.send_command({"spCool": 25.0}))
        self.assertIn("unit-a", self.coordinator._windows)
        readback = asyncio.create_task(self.coordinator.async_refresh_device("unit-a"))
        await self.until(lambda: self.detail_waiting == 2)
        zones = asyncio.Event()
        self.zone_gates = [zones]  # B's window read waits before it starts
        await self.until(lambda: b.window_over_at is not None)
        self.assertEqual(self.coordinator.pending["unit-a"], [a, b])
        readback_gate.set()
        await wait(readback)
        self.assertEqual(self.coordinator.pending["unit-a"], [b])
        window_read.set()
        zones.set()
        await self.until(lambda: not self.coordinator.pending)


class EntryWindowTests(IntegrationTestCase):
    """The window's read as the config entry's background task."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.entry = ConfigEntry(
            data={},
            discovery_keys=MappingProxyType({}),
            domain="kumo_cloud",
            minor_version=1,
            options={},
            source="user",
            subentries_data=[],
            title="Comfort",
            unique_id="site",
            version=1,
        )
        await self.coordinator.async_shutdown()
        self.coordinator = KumoCloudDataUpdateCoordinator(
            self.hass, self.api, "site", config_entry=self.entry
        )
        await self.coordinator.async_refresh()
        # As async_config_entry_first_refresh does.
        self.entry.async_on_unload(self.coordinator.async_shutdown)
        window = patch(WINDOW, 0.05)
        window.start()
        self.addCleanup(window.stop)
        self.gate = asyncio.Event()

        async def slow_detail(_):
            await self.gate.wait()
            return detail()

        self.api.get_device_details.side_effect = slow_detail

    async def window_read(self):
        """The entry's one background task: the window's read, still out."""

        async def started():
            while not self.entry._background_tasks:
                await REAL_SLEEP(0.005)

        await wait(started())
        await settle()
        (task,) = self.entry._background_tasks
        return task

    async def test_window_read_runs_as_an_entry_task(self):
        accept(self.coordinator, "unit-a", spCool=22.5)
        task = await self.window_read()
        self.assertEqual(self.coordinator.pending_commands("unit-a"), {"spCool": 22.5})
        self.gate.set()
        await wait(task)
        self.assertEqual(self.coordinator.pending, {})

    async def test_unloading_the_entry_cancels_the_window_read(self):
        accept(self.coordinator, "unit-a", spCool=22.5)
        later = accept(self.coordinator, "unit-a", spHeat=18)
        later.accepted_at += 100  # its window is still running
        self.coordinator._reschedule_window("unit-a")
        task = await self.window_read()
        await self.entry._async_process_on_unload(self.hass)
        self.assertTrue(task.cancelled())
        # The ended command is dropped all the same; no window is armed again.
        self.assertEqual(self.coordinator.pending["unit-a"], [later])
        self.assertEqual(self.coordinator._windows, {})
