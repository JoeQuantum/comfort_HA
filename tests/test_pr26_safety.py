"""Safety checks from the review of PR #26, and the cases that came out of it.

The first five are JoeQuantum's (`CommandSafetyTests`), run with automatic resends on.
The others cover what the revision changed: a removed unit gets nothing, a newer range
from elsewhere beats a held one, a repair is read and checked just before it goes out,
a held call returns when the cloud accepts it, and resends are an option, off by
default. They use the virtual clock, simulated reports and mock transport.
"""

import asyncio

from helpers import detail
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import ServiceValidationError
from virtual_cloud import VirtualCloudCase, stamp

from custom_components.kumo_cloud.api import (
    CommandRejected,
    CommandSuperseded,
    KumoCloudConnectionError,
)
from custom_components.kumo_cloud.commands import SEND_GAP, Request
from custom_components.kumo_cloud.coordinator import KumoCloudDataUpdateCoordinator
from custom_components.kumo_cloud.settle import RETRY_DELAY

FIRST = {"spHeat": 17, "spCool": 25}
SECOND = {"spHeat": 19, "spCool": 26}
OFF = {"operationMode": "off"}
LOG = "custom_components.kumo_cloud.heat_cool"


class Steps(VirtualCloudCase):
    """Sequences shared by the cases below."""

    async def first_range(self):
        await self.start_unit()
        await self.send(FIRST)
        self.report(5, 17, 25)
        await self.run_for(9)

    async def wait_to_retry(self, commands, heat, cool):
        await self.start_unit()
        await self.send(commands)
        self.report(5, heat, cool)
        self.report(60, 18, 24)
        await self.run_for(170)
        self.send_gate = asyncio.Event()
        await self.run_for(12)
        self.assertTrue(self.coordinator.command_queues["unit-a"].worker)
        self.assertEqual(len(self.sent), 1)

    async def release_paused(self, held=SECOND):
        """`held` waits behind FIRST, and its release stops before the HTTP request."""
        await self.first_range()
        call = await self.send(held)
        self.send_gate = asyncio.Event()
        self.report(20, 17, 25)
        await self.run_for(15)
        self.assertTrue(self.coordinator.command_queues["unit-a"].worker)
        self.assertEqual(self.sent, [FIRST])
        return call

    def remove_unit(self):
        self.api.get_zones.side_effect = lambda _: []
        return self.coordinator.async_refresh()

    def rediscover_unit(self):
        self.api.get_zones.side_effect = lambda _: [
            {"id": "zone-a", "name": "Bedroom", "adapter": detail()}
        ]
        return self.coordinator.async_refresh()

    async def settled(self):
        for _ in range(8):
            await asyncio.sleep(0)

    def answer_later(self):
        """From now on a request goes out, and its answer waits for the event."""
        answer = asyncio.Event()

        async def post(_serial, commands, still_wanted, started):
            await asyncio.sleep(0)
            if not await still_wanted():
                raise CommandSuperseded("No longer wanted")
            started()
            self.posts.append((round(self.t, 1), dict(commands)))
            await answer.wait()
            return {}

        self.api.send_command.side_effect = post
        return answer


class CommandSafetyTests(Steps):
    """JoeQuantum's five cases, as he gave them, with resends on."""

    resend_undone = True

    async def test_removal_cancels_held_range_before_http_post(self):
        """Membership ends after the hold expires, before the HTTP request."""
        await self.first_range()
        await self.send(SECOND)
        self.assertEqual(self.guard.waiting, SECOND)
        self.send_gate = asyncio.Event()
        self.report(20, 17, 25)
        await self.run_for(15)
        self.assertTrue(self.coordinator.command_queues["unit-a"].worker)
        self.assertEqual(self.sent, [FIRST])
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        self.assertNotIn("unit-a", self.coordinator.devices)
        self.assertNotIn("unit-a", self.coordinator.guards)
        self.send_gate.set()
        await self.run_for(4)
        self.assertEqual(self.sent, [FIRST], self.posts)

    async def test_explicit_app_heat_after_confirmed_off_cancels_off_retry(self):
        """A read sees another controller's pending Heat command before it takes."""
        await self.first_range()
        await self.send(OFF, preserve=())
        self.report(15, 17, 25, mode="off", power=0)
        await self.run_for(10)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.assertTrue(self.guard.check.confirmed)

        self.report(
            30, 17, 25, mode="heat", power=1,
            realValues={"operationMode": "off", "power": 0},
        )
        await self.run_for(10)
        await self.seen()
        self.assertEqual(self.device.device_data["realValues"]["power"], 0)
        self.report(38, 17, 25, mode="heat", power=1)
        await self.watch(65)
        self.assertEqual(self.device.device_data["operationMode"], "heat")
        shown = self.entity.hvac_mode
        await self.run_for(45)
        self.assertEqual((self.sent, shown), ([FIRST, OFF], HVACMode.HEAT), self.posts)

    async def test_held_range_yields_to_a_new_distinct_app_range(self):
        """Both new targets are distinct from any value in HA's earlier commands."""
        await self.first_range()
        await self.send(SECOND)
        self.assertEqual(self.guard.waiting, SECOND)
        self.report(50, 20, 27)
        await self.run_for(70)
        self.assertEqual(self.device.device_data["spHeat"], 20)
        self.assertEqual(self.device.device_data["spCool"], 27)
        await self.run_for(60)
        self.assertEqual(self.sent, [FIRST], self.posts)

    async def test_retry_revalidates_both_bounds_after_a_push(self):
        """Sending the old heat target of 21 would exceed the new cool target of 20."""
        await self.wait_to_retry({"spHeat": 21}, 21, 24)
        self.report(184, 18, 20)
        await self.run_for(5)
        self.assertTrue(self.coordinator.apply_push_update(
            "unit-a", {"spCool": 20, "updatedAt": stamp(184)}
        ))
        self.assertEqual(self.device.device_data["spCool"], 20)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(len(self.sent), 1, self.posts)

    async def test_retry_checks_for_changes_after_cooldown_without_push(self):
        """The app changes both targets between the deciding read and the retry."""
        await self.wait_to_retry(FIRST, 17, 25)
        self.report(184, 20, 27)
        await self.run_for(5)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [FIRST], (self.posts, self.reads))


class MembershipTests(Steps):
    """Nothing delayed reaches a unit that left the site, even if it came back."""

    async def test_a_rediscovered_unit_never_gets_the_old_held_range(self):
        call = await self.release_paused()
        old = self.guard
        await self.remove_unit()
        await self.rediscover_unit()
        self.assertIn("unit-a", self.coordinator.devices)
        self.assertIsNot(self.guard, old)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)
        self.assertTrue(old.closed)
        self.assertEqual((old.waiting, old.sending, old.waiters), ({}, {}, []))
        self.assertFalse(old._tasks)

    async def test_an_attempt_stopped_by_a_removal_does_not_delay_the_next(self):
        """Nothing went out: the unit's next command is not spaced after it."""
        await self.release_paused()
        await self.remove_unit()
        await self.rediscover_unit()
        self.send_gate.set()
        await self.run_for(0.4)
        opened = self.t
        call = await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(1)
        self.assertEqual(self.sent, [FIRST, {"fanSpeed": "low"}], self.posts)
        self.assertLess(self.posts[1][0] - opened, SEND_GAP / 2, self.posts)
        self.assertIsNone(call.exception())

    async def test_a_gate_passed_before_a_cooldown_is_not_an_attempt(self):
        """The API asks the gate again after a cooldown that the gate's own read ran
        into. Only an attempt the API starts counts, and here none does."""
        await self.first_range()
        await self.run_for(10)
        queue = self.coordinator.command_queues["unit-a"]
        ready, marked = queue.ready_at, []

        async def post(_serial, commands, still_wanted, started):
            await asyncio.sleep(0)
            self.assertTrue(await still_wanted())
            marked.append(self.guard.going_out)
            # The account is throttled again: no attempt yet. The unit leaves.
            await self.remove_unit()
            await still_wanted()
            raise AssertionError("The gate let a removed unit through")

        self.api.send_command.side_effect = post
        call = await self.send({"operationMode": "cool"}, preserve=())
        await self.run_for(2)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertEqual(marked, [None])
        self.assertEqual(queue.ready_at, ready)
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)


class HeldCallerTests(Steps):
    """A held call returns when the cloud accepts its targets, or fails with them."""

    async def test_removal_while_released_fails_the_held_call(self):
        call = await self.release_paused()
        self.assertFalse(call.done())
        old = self.guard
        await self.remove_unit()
        self.assertNotIn("unit-a", self.coordinator.guards)
        self.send_gate.set()
        await self.run_for(4)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertTrue(call.done())
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)
        queue = self.coordinator.command_queues["unit-a"]
        await self.coordinator.async_shutdown()
        self.assertIsNone(queue.worker)
        self.assertTrue(old.closed)
        self.assertEqual((old.waiting, old.sending, old.waiters), ({}, {}, []))
        self.assertFalse(old._tasks)

    async def test_a_held_heat_cool_call_fails_when_an_off_takes_its_range(self):
        """The off went out with its targets, not with its mode."""
        await self.first_range()
        call = await self.send({"operationMode": "auto", **SECOND})
        self.assertFalse(call.done())
        off = await self.send(OFF, preserve=())
        await self.run_for(2)
        self.assertEqual(self.sent, [FIRST, {**OFF, **SECOND}], self.posts)
        self.assertIsNone(off.exception())
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertIn("superseded", str(call.exception()))

    async def test_a_held_heat_cool_call_returns_with_its_targets(self):
        """The unit is in heat/cool, and was told so: the mode needs nothing sent."""
        await self.first_range()
        call = await self.send({"operationMode": "auto", **SECOND})
        await self.run_for(130)
        self.assertEqual(self.sent, [FIRST, SECOND], self.posts)
        self.assertIsNone(call.exception())

    async def test_unload_during_the_readback_keeps_the_accepted_calls(self):
        """A mode change took the held range along, and the cloud accepted both."""
        await self.first_range()
        held = await self.send(SECOND)
        mode = await self.send({"operationMode": "cool"}, preserve=())
        self.assertEqual(self.sent, [FIRST, {"operationMode": "cool", **SECOND}])
        await self.coordinator.async_shutdown()
        await self.settled()
        for call in (held, mode):
            self.assertTrue(call.done())
            self.assertFalse(call.cancelled())
            self.assertIsNone(call.exception())

    async def test_an_off_that_takes_a_held_range_along_never_waits_for_a_read(self):
        await self.start_unit()
        await self.send(FIRST)
        self.report(1, 17, 25)
        await self.run_for(1.6)
        self.api.get_device_details.side_effect = self.hang
        held = await self.send(SECOND)
        off = await self.send(OFF, preserve=())
        await self.run_for(4)
        self.assertEqual(self.sent, [FIRST, {**OFF, **SECOND}], self.posts)
        self.assertLessEqual(self.posts[1][0] - self.posts[0][0], SEND_GAP + 1)
        self.assertIsNone(off.exception())
        self.assertIsNone(held.exception())

    async def test_a_held_range_replaced_by_the_one_sent_fails_its_call(self):
        """Hold 19/26, then ask for 17/25 again: only 17/25 goes out."""
        await self.first_range()
        held = await self.send(SECOND)
        back = await self.send(FIRST)
        await self.run_for(10)
        self.assertEqual(self.sent, [FIRST, FIRST], self.posts)
        self.assertTrue(back.done())
        self.assertIsNone(back.exception())
        self.assertIsInstance(held.exception(), ServiceValidationError)
        self.assertIn("superseded", str(held.exception()))

    async def test_unload_with_the_release_paused_fails_every_caller(self):
        call = await self.release_paused()
        queue = self.coordinator.command_queues["unit-a"]
        await self.coordinator.async_shutdown()
        await self.settled()
        self.assertTrue(call.done())
        self.assertFalse(call.cancelled())
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)
        self.assertEqual(self.sent, [FIRST])
        self.assertIsNone(queue.worker)
        self.assertFalse(self.coordinator.guards["unit-a"]._tasks)

    async def test_a_cancelled_held_call_still_has_its_range_sent(self):
        await self.first_range()
        call = await self.send(SECOND)
        await self.run_for(20)
        self.assertTrue(call.cancel())
        await self.run_for(110)
        self.assertTrue(call.cancelled())
        self.assertEqual(self.sent, [FIRST, SECOND], self.posts)
        self.assertEqual(self.guard.hold.target, {"spHeat": 19.0, "spCool": 26.0})

    async def test_a_refused_release_fails_the_held_call(self):
        await self.first_range()
        call = await self.send(SECOND)
        self.send_errors = [CommandRejected({})]
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(130)
        self.assertEqual(self.sent, [FIRST])
        self.assertIsInstance(call.exception(), CommandRejected)

    async def test_a_mode_change_from_the_thermostat_takes_the_held_range_along(self):
        """The entity sends Cool with the targets it shows: the held ones go with it."""
        await self.first_range()
        held = await self.send(SECOND)
        mode = asyncio.ensure_future(self.entity.async_set_hvac_mode(HVACMode.COOL))
        await self.run_for(2)
        self.assertEqual(self.sent, [FIRST, {"operationMode": "cool", **SECOND}])
        self.assertIsNone(held.exception())
        self.assertTrue(mode.done())
        self.assertIsNone(mode.exception())

    async def test_a_fan_change_goes_alone_when_the_range_it_took_along_is_none(self):
        """Heat waited. Meanwhile cool was set below it in the app: the two make no
        range. The fan change that would take heat along goes out without it."""
        await self.first_range()
        held = await self.send({"spHeat": 21})
        self.assertEqual(self.guard.waiting, {"spHeat": 21})
        self.report(12, 17, 20)
        await self.run_for(3)
        await self.seen()
        self.send_gate = asyncio.Event()
        await self.send({"fanSpeed": "low"}, preserve=())
        fan = await self.send({"fanSpeed": "quiet"}, preserve=())
        await self.run_for(130)
        self.assertFalse(held.done())
        self.send_gate.set()
        await self.run_for(SEND_GAP + 2)
        self.assertEqual(
            self.sent,
            [FIRST, {"fanSpeed": "low"}, {"fanSpeed": "quiet"}],
            self.posts,
        )
        self.assertIsNone(fan.exception())
        self.assertIsInstance(held.exception(), ServiceValidationError)

    async def test_a_held_heat_cool_call_returns_when_the_unit_is_back_in_it(self):
        """Held while the unit had fallen out of heat/cool. By the release it reports
        heat/cool again, as told, and the targets go alone: the call succeeds."""
        await self.start_unit(mode="cool")
        await self.send({"operationMode": "auto", **FIRST})
        self.report(5, 17, 25)
        self.report(15, 17, 25, mode="cool")
        await self.run_for(16 - self.t)
        await self.seen()
        self.assertTrue(self.guard.fell_out())
        call = await self.send({"operationMode": "auto", **SECOND})
        self.assertEqual(self.guard.waiting, SECOND)
        self.report(20, 17, 25)
        await self.run_for(130)
        self.assertEqual(
            self.sent, [{"operationMode": "auto", **FIRST}, SECOND], self.posts
        )
        self.assertIsNone(call.exception())

    async def test_a_held_heat_cool_call_accepted_after_a_removal_succeeds(self):
        """The release went out to a unit in heat/cool, told so. The unit left the
        site before the answer, and the cloud accepted it: the call succeeds."""
        await self.first_range()
        call = await self.send({"operationMode": "auto", **SECOND})
        self.assertEqual(self.guard.waiting, SECOND)
        answer = self.answer_later()
        self.report(20, 17, 25)
        await self.run_for(130)
        self.assertEqual(self.sent, [FIRST, SECOND], self.posts)
        self.assertFalse(call.done())
        await self.remove_unit()
        self.assertNotIn("unit-a", self.coordinator.devices)
        answer.set()
        await self.run_for(2)
        self.assertTrue(call.done())
        self.assertIsNone(call.exception())

    async def test_kept_targets_the_unit_lost_leave_a_heat_cool_call_done(self):
        """Only kept targets waited, and the unit has none now: nothing is left to
        send. The heat/cool the call named is what the unit is in and was told."""
        await self.start_unit()
        result = asyncio.get_running_loop().create_future()
        request = Request({"operationMode": "auto"}, {"spHeat"}, result)
        guard = self.guard
        guard.waiting, guard.kept, guard.waiters = {"spHeat": 18}, {"spHeat"}, [request]
        self.coordinator.devices["unit-a"]["spHeat"] = None
        self.assertEqual(guard.not_accepted(), {})
        self.assertTrue(result.done())
        self.assertIsNone(result.exception())


class RepairGateTests(Steps):
    """A repair is read again and checked whole just before it goes out."""

    resend_undone = True

    async def test_a_repair_that_no_longer_fits_ends_the_check(self):
        await self.wait_to_retry({"spHeat": 21}, 21, 24)
        self.report(184, 18, 20)
        await self.run_for(5)
        self.coordinator.apply_push_update(
            "unit-a", {"spCool": 20, "updatedAt": stamp(184)}
        )
        with self.assertLogs(LOG, "WARNING") as logs:
            self.send_gate.set()
            await self.run_for(300)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("invalid range", logs.output[0])
        self.assertEqual(len(self.sent), 1, self.posts)
        self.assertEqual(self.shown, (18, 20))
        self.assertIsNone(self.guard.check)

    async def test_a_pending_change_to_the_other_target_stops_a_repair(self):
        """The app's new cool target is on its way: the unit has not taken it yet."""
        await self.wait_to_retry({"spHeat": 21}, 21, 24)
        self.report(184, 18, 25, realValues={"spCool": 24})
        await self.run_for(5)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(len(self.sent), 1, self.posts)

    async def test_a_repair_with_one_target_set_in_the_app_sends_the_other_now(self):
        """The read before it shows cool set elsewhere, and heat still undone."""
        await self.wait_to_retry(FIRST, 17, 25)
        self.report(184, 18, 26)
        await self.run_for(5)
        opened = self.t
        self.send_gate.set()
        await self.run_for(3)
        self.assertEqual(self.sent, [FIRST, {"spHeat": 17.0}], self.posts)
        self.assertLess(self.posts[1][0] - opened, 2, self.posts)

    async def test_a_mode_repair_is_not_held_to_the_targets(self):
        """Only a repair that sets a target must fit the one it leaves alone."""
        await self.start_unit(17.3, 24, mode="cool")
        self.device._validate_repair({"operationMode": "off"})
        with self.assertRaises(ServiceValidationError):
            self.device._validate_repair({"spCool": 24.5})

    async def test_a_heat_cool_repair_is_held_to_the_targets_it_keeps(self):
        """Heat/cool alone, to a unit in cool: its range is the unit's targets."""
        await self.start_unit(18, 24, mode="cool")
        self.device._validate_repair({"operationMode": "auto"})
        await self.start_unit(24, 18, mode="cool")
        with self.assertRaises(ServiceValidationError):
            self.device._validate_repair({"operationMode": "auto"})

    async def test_removal_during_the_repairs_own_read_sends_nothing(self):
        await self.wait_to_retry(FIRST, 17, 25)

        async def removing(serial):
            await self.remove_unit()
            return await self.get(serial)

        self.api.get_device_details.side_effect = removing
        await self.run_for(5)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(len(self.sent), 1, self.posts)
        self.assertNotIn("unit-a", self.coordinator.devices)

    async def test_a_repair_whose_read_fails_is_tried_later(self):
        await self.wait_to_retry(FIRST, 17, 25)
        await self.run_for(5)
        self.read_error = KumoCloudConnectionError("timeout")
        failed_at = self.t
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(len(self.sent), 1, self.posts)
        self.read_error = None
        await self.run_for(RETRY_DELAY + 10)
        self.assertEqual(len(self.sent), 2, self.posts)
        # As after any read that failed: not the shorter wait for a busy queue.
        self.assertGreaterEqual(self.posts[1][0] - failed_at, RETRY_DELAY, self.posts)

    async def test_a_repair_that_cannot_be_read_gives_up(self):
        await self.wait_to_retry(FIRST, 17, 25)
        await self.run_for(5)
        self.read_error = KumoCloudConnectionError("timeout")
        self.send_gate.set()
        await self.run_for(600)
        self.assertEqual(len(self.sent), 1, self.posts)
        self.assertIsNone(self.guard.check)


class AppRangeTests(Steps):
    """A range set elsewhere while HA's next one waits wins over it."""

    async def test_a_value_from_minutes_ago_does_not_drop_a_held_range(self):
        await self.start_unit(16, 23)
        self.report(1, 18, 24)
        await self.run_for(200)
        await self.seen()
        begin = self.t
        await self.send(FIRST)
        self.report(begin + 4, 17, 25)
        await self.run_for(9)
        call = await self.send(SECOND)
        self.report(begin + 50, 16, 23)  # The unit's values of 4 minutes ago.
        await self.run_for(130)
        self.assertEqual(self.sent, [FIRST, SECOND], self.posts)
        self.assertIsNone(call.exception())

    async def test_a_stale_report_after_the_app_range_does_not_bring_it_back(self):
        await self.first_range()
        call = await self.send(SECOND)
        await self.run_for(50 - self.t)
        self.coordinator.apply_push_update(
            "unit-a",
            {
                "spHeat": 20,
                "spCool": 27,
                "operationMode": "autoCool",
                "updatedAt": stamp(50),
            },
        )
        self.report(53, 17, 25)
        await self.run_for(100)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertIn("elsewhere", str(call.exception()))

    async def test_an_app_range_seen_before_the_call_does_not_cancel_it(self):
        await self.start_unit()
        await self.send(FIRST)
        self.report(5, 17, 25)
        self.report(8, 20, 27)
        await self.run_for(9)
        await self.seen()
        call = await self.send(SECOND)
        await self.run_for(130)
        self.assertEqual(self.sent, [FIRST, SECOND], self.posts)
        self.assertIsNone(call.exception())

    async def test_an_app_range_during_a_paused_release_stops_it(self):
        call = await self.release_paused()
        self.report(24, 20, 27)
        await self.run_for(5)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual(self.shown, (20, 27))

    async def test_a_kept_target_changed_in_the_app_still_goes_with_the_other(self):
        """Only the held targets can be superseded: a kept one follows the app."""
        await self.first_range()
        call = await self.send({"spHeat": 16})
        self.report(30, 17, 27)
        await self.run_for(130)
        self.assertEqual(self.sent, [FIRST, {"spHeat": 16, "spCool": 27}])
        self.assertIsNone(call.exception())

    async def test_the_same_after_the_release_with_the_other_as_it_is_by_then(self):
        """The cool target is taken from the read just before the request."""
        call = await self.release_paused({"spHeat": 16})
        self.report(24, 17, 27)
        await self.run_for(5)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [FIRST, {"spHeat": 16, "spCool": 27}], self.posts)
        self.assertIsNone(call.exception())

    async def test_a_one_sided_range_the_app_turned_around_is_not_sent(self):
        """Heat was set above the held cool target: together they are no range."""
        call = await self.release_paused({"spCool": 20})
        self.report(24, 21, 25)
        await self.run_for(5)
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertIsInstance(call.exception(), ServiceValidationError)

    async def test_a_mode_change_that_took_a_range_along_goes_alone_after_an_app_range(
        self,
    ):
        await self.first_range()
        held = await self.send(SECOND)
        self.send_gate = asyncio.Event()
        mode = await self.send({"operationMode": "cool"})
        self.report(self.t, 20, 27)
        await self.seen()
        self.send_gate.set()
        await self.run_for(3)
        self.assertEqual(
            self.sent,
            [FIRST, {"operationMode": "cool", "spHeat": 20, "spCool": 27}],
            self.posts,
        )
        self.assertIsInstance(held.exception(), ServiceValidationError)
        self.assertIn("elsewhere", str(held.exception()))
        self.assertIsNone(mode.exception())

    async def test_a_bare_heat_cool_call_sends_the_kept_targets_as_the_unit_has_them(
        self,
    ):
        """Heat/cool named alone keeps the unit's targets. They follow the app up to
        the request, also after the release: cool moved to 28 then."""
        await self.first_range()
        self.report(10, 20, 27)
        await self.run_for(1)
        await self.seen()
        call = asyncio.ensure_future(
            self.entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
        )
        await self.run_for(1)
        self.assertEqual(self.guard.kept, {"spHeat", "spCool"})
        self.send_gate = asyncio.Event()
        await self.run_for(130)
        self.assertTrue(self.coordinator.command_queues["unit-a"].worker)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.report(self.t, 20, 28)
        await self.seen()
        shown = self.shown
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [FIRST, {"spHeat": 20, "spCool": 28}], self.posts)
        self.assertEqual(shown, (20, 28))
        self.assertTrue(call.done())
        self.assertIsNone(call.exception())

    async def held_then_replaced(self, arrive):
        """SECOND shows over the last record, 17/25, until the app's 20/27 arrives.
        Returns every view the thermostat published meanwhile."""
        await self.first_range()
        call = await self.send(SECOND)
        self.assertEqual(self.shown, (19, 26))
        views = []
        remove = self.coordinator.async_add_listener(
            lambda: views.append(self.shown)
        )
        try:
            await arrive()
        finally:
            remove()
        await self.settled()
        self.assertIsInstance(call.exception(), ServiceValidationError)
        return views

    async def test_an_app_range_pushed_replaces_the_held_one_in_one_step(self):
        async def push():
            self.coordinator.apply_push_update(
                "unit-a",
                {"spHeat": 20, "spCool": 27, "updatedAt": stamp(self.t)},
            )

        self.assertEqual(await self.held_then_replaced(push), [(20, 27)])

    async def test_an_app_range_read_replaces_the_held_one_in_one_step(self):
        async def read():
            self.report(self.t, 20, 27)
            await self.seen()

        self.assertEqual(await self.held_then_replaced(read), [(20, 27)])

    async def test_a_read_that_ends_a_check_updates_the_thermostat_once(self):
        """It shows someone's newer mode on its way: one update, with that read."""
        await self.first_range()
        await self.send(OFF, preserve=())
        self.report(15, 17, 25, mode="off", power=0)
        await self.run_for(10)
        await self.seen()
        self.assertIsNotNone(self.guard.check)
        self.report(
            30, 17, 25, mode="heat", power=1,
            realValues={"operationMode": "off", "power": 0},
        )
        await self.run_for(10)
        views = []
        remove = self.coordinator.async_add_listener(
            lambda: views.append(self.entity.hvac_mode)
        )
        try:
            await self.seen()
        finally:
            remove()
        self.assertIsNone(self.guard.check)
        self.assertEqual(len(views), 1, views)

    async def test_a_range_beyond_the_other_target_is_refused_at_the_call(self):
        """Heat/cool, one target: it must fit the other one as shown."""
        await self.start_unit()  # 18 and 24 °C, about 64 and 75 °F.
        for one_sided in ({"target_temp_high": 62}, {"target_temp_low": 77}):
            with self.subTest(one_sided), self.assertRaises(ServiceValidationError):
                await self.entity.async_set_temperature(**one_sided)
        self.assertEqual(self.posts, [])

    async def test_a_read_during_its_own_mode_command_keeps_the_check(self):
        """The read shows that command on its way: it is not someone else's."""
        await self.first_range()
        await self.send(OFF, preserve=())
        self.report(15, 17, 25, mode="off", power=0)
        await self.run_for(10)
        await self.seen()
        check = self.guard.check
        self.assertEqual(check.mode, "off")
        answer = self.answer_later()
        call = await self.send({"operationMode": "heat", **FIRST}, preserve=())
        self.assertEqual(self.sent[-1]["operationMode"], "heat")
        self.report(
            self.t, 17, 25, mode="heat", power=1,
            realValues={"operationMode": "off", "power": 0},
        )
        await self.seen()
        self.assertIs(self.guard.check, check)
        answer.set()
        await self.run_for(2)
        self.assertIsNone(call.exception())


class ResendOptionTests(Steps):
    """Resends are off by default. Readback still runs, and the unit's state shows."""

    async def test_the_default_is_off(self):
        fresh = KumoCloudDataUpdateCoordinator(self.hass, self.api, "site-b")
        self.assertIs(fresh.resend_undone, False)

    async def test_an_undone_off_is_logged_and_not_sent_again(self):
        await self.first_range()
        await self.send(OFF, preserve=())
        self.report(15, 17, 25, mode="off", power=0)
        self.report(38, 17, 25, mode="cool")
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(130)
        self.assertEqual(self.sent, [FIRST, OFF], self.posts)
        self.assertIn("not sent again", logs.output[-1])
        self.assertTrue(any(120 <= read <= 130 for read in self.reads), self.reads)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
        self.assertIsNone(self.guard.check)

    async def test_an_undone_range_is_logged_and_shown_as_reported(self):
        await self.start_unit()
        await self.send(FIRST)
        self.report(5, 17, 25)
        self.report(60, 18, 24)
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(200)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertIn("not sent again", logs.output[-1])
        self.assertEqual(self.shown, (18, 24))
        self.assertIsNone(self.guard.check)

    async def test_an_undone_range_after_a_fan_change_shows_as_reported(self):
        await self.start_unit()
        await self.send(FIRST)
        self.report(5, 17, 25)
        self.report(60, 18, 24)
        await self.run_for(99)
        await self.send({"fanSpeed": "low"}, preserve=())
        self.assertTrue(self.guard.hold.restarted)
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(200)
        self.assertEqual(self.sent, [FIRST, {"fanSpeed": "low"}], self.posts)
        self.assertIn("not sent again", logs.output[-1])
        self.assertEqual(self.shown, (18, 24))
        self.assertIsNone(self.guard.check)

    async def test_the_option_takes_effect_on_a_loaded_entry(self):
        await self.start_unit()
        await self.send(FIRST)
        self.report(5, 17, 25)
        self.report(60, 18, 24)
        await self.run_for(100)
        self.coordinator.resend_undone = True  # As the options listener sets it.
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(100)
        self.assertEqual(self.sent, [FIRST, {"spHeat": 17.0, "spCool": 25.0}])

    async def test_turning_resends_off_stops_a_repair_that_waits(self):
        """Off while the repair waits for a cooldown: it is read, not sent."""
        self.coordinator.resend_undone = True
        await self.wait_to_retry(FIRST, 17, 25)
        self.coordinator.resend_undone = False  # As the options listener sets it.
        with self.assertLogs(LOG, "WARNING") as logs:
            self.send_gate.set()
            await self.run_for(5)
        self.assertEqual(self.sent, [FIRST], self.posts)
        self.assertIn("resends are off", logs.output[-1])
        self.assertIsNone(self.guard.check)
        self.assertEqual(self.shown, (18, 24))
