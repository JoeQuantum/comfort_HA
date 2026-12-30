"""Heat/cool commands the adapter dropped or undid are found and sent again."""

import asyncio
import unittest
from datetime import UTC, datetime
from unittest.mock import Mock

import aiohttp
from helpers import detail
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import ServiceValidationError
from virtual_cloud import WALL, VirtualCloudCase, stamp

from custom_components.kumo_cloud import settle
from custom_components.kumo_cloud.api import (
    CommandRejected,
    KumoCloudAuthError,
    KumoCloudConnectionError,
    RateLimited,
)
from custom_components.kumo_cloud.heat_cool import may_have_arrived
from custom_components.kumo_cloud.settle import UnitCheck

X = {"spHeat": 17, "spCool": 25}
Y = {"spHeat": 15.5, "spCool": 26.5}
LOG = "custom_components.kumo_cloud.heat_cool"


def at(second):
    return datetime.fromtimestamp(WALL + second, UTC)


def record(heat, cool, mode="autoCool", **more):
    return detail(operationMode=mode, spHeat=heat, spCool=cool, **more)


def check_after_pair():
    """Held 18/24, sent 17/25, then 15.5/26.5."""
    check = UnitCheck(started=0.0)
    check.sent(X, {"spHeat": 18, "spCool": 24}, at(0))
    check.sent(Y, X, at(1))
    return check


class JudgeTests(unittest.TestCase):
    def test_verdicts(self):
        for name, shown, result, lost, foreign in (
            ("the first command", record(17, 25), settle.LOST, X, {}),
            (
                "the held values",
                record(18, 24),
                settle.LOST,
                {"spHeat": 18, "spCool": 24},
                {},
            ),
            ("one of them", record(15.5, 25), settle.LOST, {"spCool": 25}, {}),
            ("the target", record(15.5, 26.5), settle.OK, {}, {}),
            ("one set elsewhere", record(15.5, 27.5), settle.OK, {}, {"spCool": 27.5}),
            (
                "both set elsewhere",
                record(19, 27.5),
                settle.END,
                {},
                {"spHeat": 19, "spCool": 27.5},
            ),
            ("another mode", record(17, 25, "heat"), settle.END, {}, {}),
            ("off", record(17, 25, power=0), settle.END, {}, {}),
            ("a missing setpoint", record(15.5, None), settle.WAIT, {}, {}),
            ("a placeholder", record(17, 25, "unset"), settle.WAIT, {}, {}),
            (
                "a disconnected unit",
                record(17, 25, connected=False),
                settle.WAIT,
                {},
                {},
            ),
            ("a command's echo", record(17, 25, "auto"), settle.WAIT, {}, {}),
            (
                "one still pending",
                record(17, 25, realValues={"spHeat": 18}),
                settle.WAIT,
                {},
                {},
            ),
        ):
            with self.subTest(name):
                verdict = check_after_pair().judge(shown, at(30))
                self.assertEqual(verdict.result, result)
                self.assertEqual(verdict.lost, lost)
                self.assertEqual(verdict.foreign, foreign)

    def test_no_report_since_the_send_waits(self):
        for updated in (at(1), None):
            self.assertEqual(
                check_after_pair().judge(record(17, 25), updated).result, settle.WAIT
            )

    def test_a_value_sent_again_is_not_an_old_one(self):
        check = check_after_pair()
        check.sent(X, {}, at(2))
        self.assertNotIn(17.0, check.stale["spHeat"])
        self.assertIn(15.5, check.stale["spHeat"])

    def test_a_repair_waits_while_a_newer_command_is_on_its_way(self):
        """Cool chosen elsewhere, not taken by the unit yet, looks like an undone off."""
        check = UnitCheck(started=0.0, mode="off", target=dict(X))
        undone = record(17, 25, mode="cool")
        off = {"operationMode": "off"}
        self.assertTrue(check.repair_due(undone, at(30), off))
        coming = {**undone, "realValues": {"operationMode": "off", "power": 0}}
        self.assertFalse(check.repair_due(coming, at(30), off))
        self.assertFalse(check.repair_due({**undone, "power": None}, at(30), off))
        self.assertFalse(check.repair_due({**undone, "connected": False}, at(30), off))
        lost = record(17, 25)
        self.assertTrue(check_after_pair().repair_due(lost, at(30), dict(Y)))
        for real in ({"spCool": 24}, {"operationMode": "cool"}):
            coming = {**lost, "realValues": real}
            self.assertFalse(check_after_pair().repair_due(coming, at(30), dict(Y)))

    def test_a_stage_from_before_the_send_proves_nothing(self):
        check = UnitCheck(started=0.0, back=True, report_stamp=at(10))
        check.watch_mode(record(17, 25), at(10), 1.0)
        self.assertFalse(check.confirmed)
        check.watch_mode(record(17, 25), at(11), 1.0)
        self.assertTrue(check.confirmed)

    def test_a_mode_chosen_elsewhere_needs_a_report_since_the_send(self):
        check = UnitCheck(started=0.0, back=True, report_stamp=at(10))
        dry = record(17, 25, mode="dry")
        self.assertTrue(check.elsewhere_mode(dry, at(30)))
        self.assertFalse(check.elsewhere_mode(dry, at(10)))
        self.assertFalse(check.elsewhere_mode(dry, None))
        coming = {**dry, "realValues": {"operationMode": "autoCool"}}
        self.assertFalse(check.elsewhere_mode(coming, at(30)))
        self.assertFalse(check.elsewhere_mode(record(17, 25), at(30)))

    def test_what_shows_that_a_unit_turned_on_is_running(self):
        """Its own report, not the cloud's copy of the command, which moves updatedAt."""
        copy = {"operationMode": "off"}
        for wanted, mode, second, real, still_off in (
            ("auto", "cool", 10, {}, True),  # As good as always from before an off.
            ("auto", "cool", 12, {}, False),
            ("auto", "autoHeat", 10, {}, False),
            ("auto", "auto", 20, {}, True),
            ("auto", "cool", 20, copy, True),
            ("auto", "cool", 5, {}, True),  # From before the command.
            ("auto", "cool", None, {}, True),
            ("cool", "cool", 10, {}, True),
            ("cool", "cool", 20, {}, False),
            ("cool", "off", 20, {}, True),
        ):
            with self.subTest(wanted=wanted, mode=mode, second=second, real=real):
                check = UnitCheck(started=0.0, report_stamp=at(5), back_at=10.0)
                check.back = wanted == "auto"
                check.mode = None if check.back else wanted
                check.mode_sent(at(9), at(11), "off")
                seen = record(17, 25, mode=mode, power=int(mode != "off"))
                stamp_seen = None if second is None else at(second)
                check.watch_mode({**seen, "realValues": real}, stamp_seen, 12.0)
                self.assertIs(check.known_off, still_off)
        check.mode_sent(at(9), at(11), "off")
        check.mode_pushed(at(12))
        self.assertFalse(check.known_off)

    def test_a_drop_is_not_judged_while_the_unit_is_disconnected(self):
        check = UnitCheck(
            started=0.0, back=True, took=at(10), target=dict(X), known_off=True
        )
        off = record(17, 25, mode="off", power=0)
        self.assertEqual(check.judge(off, at(10)).result, settle.LOST)
        gone = {**off, "connected": False}
        self.assertEqual(check.judge(gone, at(10)).result, settle.WAIT)

    def test_a_plain_mode_check_waits_for_a_unit_that_is_disconnected(self):
        check = UnitCheck(started=0.0, mode="off", copy_only=True)
        gone = record(18, 24, mode="cool", connected=False)
        self.assertEqual(check.judge(gone, at(30)).result, settle.WAIT)
        self.assertEqual(
            check.judge({**gone, "connected": True}, at(30)).result, settle.END
        )

    def test_a_repair_leaves_out_a_key_set_elsewhere(self):
        check = check_after_pair()
        verdict = check.judge(record(17, 28), at(30))
        self.assertEqual(verdict.payload(check.target), {"spHeat": 15.5})

    def test_overlay_corrects_an_old_value_only(self):
        check = check_after_pair()
        shown = record(17, 27.5)
        check.overlay(shown, set())
        self.assertEqual((shown["spHeat"], shown["spCool"]), (15.5, 27.5))
        busy = record(17, 25)
        check.overlay(busy, {"spHeat"})
        self.assertEqual((busy["spHeat"], busy["spCool"]), (17, 26.5))

    def test_the_cap_on_old_values_keeps_the_held_one(self):
        check = UnitCheck(started=0.0)
        check.sent({"spHeat": 10}, {"spHeat": 30}, at(0))
        for value in range(11, 20):
            check.sent({"spHeat": value}, {}, at(1))
        self.assertEqual(check.stale["spHeat"][0], 30.0)
        self.assertEqual(len(check.stale["spHeat"]), settle.MAX_STALE)

    def test_which_failures_may_have_reached_the_cloud(self):
        def failure(cause):
            err = KumoCloudConnectionError("failed")
            err.__cause__ = cause
            return err

        def status(code):
            return aiohttp.ClientResponseError(Mock(), (), status=code)

        for err, expected in (
            (failure(TimeoutError()), True),
            (failure(status(502)), True),
            (failure(aiohttp.ServerDisconnectedError()), True),
            (failure(None), True),
            (failure(status(429)), False),
            (failure(aiohttp.ClientConnectorError(Mock(), OSError())), False),
            (CommandRejected({}), False),
            (KumoCloudAuthError("failed"), False),
            (RateLimited(), False),
        ):
            with self.subTest(err=repr(err), cause=repr(err.__cause__)):
                self.assertEqual(may_have_arrived(err), expected)


class TurnOnTests(unittest.TestCase):
    """Heat/cool sent at second 10 to a unit that was off, taken by the cloud then."""

    def check(self, **more):
        check = UnitCheck(started=0.0, report_stamp=at(5), **more)
        check.mode_sent(at(10), at(11), "off" if check.from_off else "cool")
        return check

    def turned_on(self, from_off=True):
        return self.check(back=True, from_off=from_off, back_at=10.0)

    def test_an_off_reported_right_after_can_be_from_before(self):
        off = record(17, 25, "off", power=0)
        check = self.turned_on()
        self.assertTrue(check.still_off(off, at(12), 12.0))
        self.assertFalse(check.still_off(off, at(5), 12.0))  # From before the send.
        self.assertFalse(check.still_off(off, None, 12.0))
        self.assertFalse(check.still_off(off, at(12), 41.0))
        self.assertFalse(check.still_off(record(17, 25), at(12), 12.0))
        check.took = at(12)  # The cloud took its copy back.
        self.assertFalse(check.still_off(off, at(12), 12.0))
        check.took, check.confirmed = None, True
        self.assertFalse(check.still_off(off, at(12), 12.0))
        check = self.turned_on(from_off=False)
        self.assertFalse(check.still_off(off, at(12), 12.0))

    def test_an_off_that_stays_is_someones(self):
        off = record(17, 25, "off", power=0)
        check = self.turned_on()
        for second, now in ((12, 40.0), (5, 41.0)):  # Too soon; from before.
            self.assertFalse(check.watch_mode(off, at(second), now))
            self.assertTrue(check.back)
        copy = record(17, 25, "auto", power=0)
        self.assertFalse(check.watch_mode(copy, at(12), 41.0))
        on = self.turned_on()
        on.confirmed = True  # Once the unit has said it is on, at once.
        self.assertTrue(on.watch_mode(off, at(12), 20.0))
        self.assertTrue(check.watch_mode(off, at(12), 41.0))
        self.assertFalse(check.back)

    def test_the_clouds_copy_is_not_the_units_report(self):
        """It moves updatedAt by itself, and realValues can be empty in it."""
        check = self.turned_on()
        check.watch_copy(record(17, 25, "auto", realValues={}), at(20), at(20))
        self.assertEqual((check.confirmed, check.took), (False, at(20)))  # No stage.
        check.watch_copy(record(17, 25, realValues={}), at(21), at(21))
        self.assertEqual((check.confirmed, check.took), (True, None))
        off = record(17, 25, "off", power=0, realValues={})
        check = self.check(mode="off")
        check.watch_copy(off, at(11), at(12))
        self.assertEqual((check.confirmed, check.took), (False, at(11)))
        check.watch_copy(off, at(12), at(13))
        self.assertEqual((check.confirmed, check.took), (True, None))


class SettleTests(VirtualCloudCase):
    resend_undone = True  # These cases test repairs; the default is off.

    async def lost_pair(self):
        """Y confirmed at first, then the unit goes back to X and stays there."""
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(40, 17, 25)
        await self.run_for(10)
        await self.send(Y)
        await self.run_for(40)
        self.assertEqual(self.sent, [X, Y])
        sent = self.posts[1][0]
        self.report(sent + 3, 15.5, 26.5)
        self.report(sent + 60, 17, 25)
        return sent

    async def test_a_lost_command_is_sent_again_once(self):
        sent = await self.lost_pair()
        await self.run_for(175 - (self.t - sent))
        self.assertEqual(self.sent, [X, Y])
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(10)
        self.assertEqual(self.sent, [X, Y, Y])
        self.assertTrue(180 <= self.posts[2][0] - sent <= 181, self.posts)
        self.assertNotIn("unit-a", logs.output[0])
        self.report(self.t + 3, 15.5, 26.5)
        await self.run_for(400)
        self.assertEqual(len(self.posts), 3)
        self.assertIsNone(self.guard.check)

    async def test_one_lost_target_is_sent_again_alone(self):
        await self.start_unit()
        call = asyncio.ensure_future(
            self.device.send_command({"spHeat": 18, "spCool": 26}, preserve={"spHeat"})
        )
        await self.run_for(2)
        self.report(self.t + 5, 18, 26)
        self.report(self.t + 60, 18, 24)
        await self.run_for(200)
        await call
        self.assertEqual(self.sent, [{"spHeat": 18, "spCool": 26}, {"spCool": 26}])

    async def test_a_command_that_stayed_is_not_sent_again(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(50, 18, 24)
        self.report(55, 17, 25)
        await self.run_for(400)
        self.assertEqual(self.sent, [X])
        self.assertIsNone(self.guard.check)

    async def test_a_change_made_elsewhere_is_left_alone(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(60, 16, 27)
        await self.run_for(400)
        self.assertEqual(self.sent, [X])

    async def test_resends_stop_after_two(self):
        await self.start_unit()
        await self.send(X)
        for second in range(5, 900, 60):
            self.report(second, 18, 24)
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(1000)
        self.assertEqual(self.sent, [X, X, X])
        self.assertIn("after 2 resends", logs.output[-1])

    async def test_no_report_since_the_send_ends_without_a_resend(self):
        await self.start_unit()
        await self.send(X)
        self.reads.clear()
        await self.run_for(500)
        self.assertEqual(self.sent, [X])
        # The readback, then the check's read and two more.
        self.assertEqual(len(self.reads), 4)
        self.assertIsNone(self.guard.check)

    async def test_a_failed_read_is_tried_again_and_keeps_the_unit_available(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 18, 24)
        await self.run_for(170)
        self.read_error = KumoCloudConnectionError("timeout")
        await self.run_for(20)
        self.assertTrue(self.coordinator.device_update_success["unit-a"])
        self.assertEqual(self.sent, [X])
        self.read_error = None
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(60)
        self.assertEqual(self.sent, [X, X])

    async def test_a_return_from_cool_that_kept_cools_setpoints(self):
        await self.start_unit(18, 24)
        await self.send({"operationMode": "cool", **X})
        self.report(4, 17, 25, mode="cool")
        await self.run_for(150)
        await self.send({"operationMode": "auto", **Y})
        sent = self.posts[1][0]
        self.assertAlmostEqual(sent, 151.6, delta=1)  # It never waits.
        self.report(sent + 20, 17, 25)
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(190)
        self.assertEqual(self.sent[-1], Y)
        self.assertEqual(len(self.posts), 3)

    async def test_a_mode_command_does_not_copy_a_late_report(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(40, 18, 24)
        await self.run_for(20)
        await self.coordinator.async_refresh_device("unit-a")
        await self.run_for(30)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.coordinator.devices["unit-a"]["spHeat"], 18)
        self.assertEqual(self.shown, (17, 25))
        await self.send({"operationMode": "auto"})
        self.assertEqual(self.sent[-1], {"operationMode": "auto", **X})

    async def newer_than_a_repair(self, newer):
        """The repair is decided while the queue still waits out its gap."""
        await self.start_unit()
        await self.send(X)
        await self.run_for(130)
        check = self.guard.check
        fan = await self.send({"fanSpeed": "low"}, preserve=())
        self.guard._repair = (check, check.generation, dict(X))
        repair = asyncio.ensure_future(self.guard._flush())
        await self.run_for(0.2)
        await self.send(newer)
        await self.run_for(20)
        await asyncio.gather(fan, repair)
        self.assertEqual(self.sent.count(X), 1)
        self.assertEqual(self.sent[-1]["spCool"], 23)
        self.assertEqual(len(self.posts), 3)

    async def test_newer_setpoints_win_over_a_repair(self):
        await self.newer_than_a_repair({"spHeat": 19, "spCool": 23})

    async def test_a_newer_mode_wins_over_a_repair(self):
        await self.newer_than_a_repair({"operationMode": "cool", "spCool": 23})

    async def test_a_newer_command_that_fails_leaves_the_check_running(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(130)
        check = self.guard.check
        self.guard._repair = (check, check.generation, dict(X))
        self.send_errors = [CommandRejected({})]
        await self.send({"spHeat": 19, "spCool": 23})
        self.assertIs(self.guard.check, check)
        self.assertIsNotNone(self.guard._timer)

    async def test_a_timeout_ends_the_check_and_nothing_is_replayed(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 18, 24)
        await self.run_for(130)
        self.send_errors = [KumoCloudConnectionError("Request timeout")]
        call = await self.send({"spHeat": 16, "spCool": 26})
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)
        await self.run_for(500)
        self.assertEqual(self.sent, [X])

    async def failed_repair(self, error):
        await self.start_unit()
        await self.send(X)
        for second in range(5, 900, 60):
            self.report(second, 18, 24)
        await self.run_for(170)
        self.send_errors = [error]
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(500)
        self.assertIn("could not send", logs.output[-1])
        self.assertEqual(self.sent, [X])

    async def test_a_refused_repair_is_not_tried_again(self):
        await self.failed_repair(CommandRejected({}))

    async def test_a_timed_out_repair_is_not_tried_again(self):
        await self.failed_repair(KumoCloudConnectionError("Request timeout"))

    async def test_no_check_outside_heat_cool(self):
        await self.start_unit(mode="cool")
        await self.send({"spCool": 25})
        self.assertIsNone(self.guard.check)

    async def test_unload_and_removal_end_the_check(self):
        await self.start_unit()
        await self.send(X)
        guard = self.guard
        self.assertIsNotNone(guard._timer)
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        self.assertIsNone(guard._timer)
        self.assertNotIn("unit-a", self.coordinator.guards)
        await self.run_for(200)
        self.assertEqual(self.sent, [X])


class ModeCheckTests(VirtualCloudCase):
    resend_undone = True  # These cases test repairs; the default is off.

    async def off_after(self, seconds=25):
        """17.5/24 sent, 16.5/25 waiting, then off."""
        await self.start_unit(15.5, 26.5)
        await self.send({"spHeat": 17.5, "spCool": 24})
        self.report(5, 17.5, 24)
        await self.run_for(10)
        await self.send({"spHeat": 16.5, "spCool": 25})
        await self.run_for(seconds - 10)
        await self.send({"operationMode": "off"}, preserve=())
        self.assertEqual(
            self.sent[-1], {"operationMode": "off", "spHeat": 16.5, "spCool": 25}
        )
        return self.posts[0][0]

    async def test_an_undone_off_is_sent_again_once(self):
        sent = await self.off_after()
        self.report(30, 16.5, 25, power=0)
        self.report(67, 17.5, 24, mode="cool")
        self.report(140, 17.5, 24, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(110)
        self.assertEqual(
            self.sent[2:], [{"operationMode": "off", "spHeat": 16.5, "spCool": 25}]
        )
        self.assertTrue(125 <= self.posts[2][0] - sent <= 126, self.posts)
        # Someone turns it on later, on the same setpoints. That stays.
        self.report(200, 17.5, 24, mode="cool")
        await self.run_for(500)
        self.assertEqual(len(self.posts), 3)

    async def off_after_a_timeout(self):
        """17.5/24 timed out, then off. The unit may or may not have taken it."""
        await self.start_unit(15.5, 26.5)
        self.send_errors = [KumoCloudConnectionError("Request timeout")]
        await self.send({"spHeat": 17.5, "spCool": 24})
        await self.run_for(8)
        await self.send({"operationMode": "off"}, preserve=())

    async def test_an_off_undone_twice_is_sent_again_only_once(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(10)
        await self.send({"operationMode": "off"}, preserve=())
        for second in range(40, 900, 20):
            self.report(second, 17, 25, mode="cool")
        await self.run_for(900)
        self.assertEqual(len(self.posts), 3)

    async def test_a_unit_running_without_targets_is_not_turned_off(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(10)
        await self.send({"operationMode": "off"}, preserve=())
        self.report(60, None, None, mode="heat")
        await self.run_for(400)
        self.assertEqual(len(self.posts), 2)

    async def test_an_off_check_never_replays_a_timed_out_command(self):
        await self.off_after_a_timeout()
        self.report(20, 15.5, 26.5, power=0)
        await self.run_for(300)
        self.assertEqual(self.sent, [{"operationMode": "off"}])

    async def test_an_off_undone_by_a_timed_out_command_is_sent_alone(self):
        await self.off_after_a_timeout()
        self.report(60, 17.5, 24, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(130)
        self.assertEqual(self.sent, [{"operationMode": "off"}] * 2)

    async def test_an_off_that_stayed_is_left_alone(self):
        await self.off_after()
        self.report(30, 16.5, 25, power=0)
        await self.run_for(400)
        self.assertEqual(len(self.posts), 2)
        self.assertIsNone(self.guard.check)

    async def test_setpoints_lost_while_off_are_sent_again_with_off(self):
        await self.off_after()
        self.report(30, 16.5, 25, power=0)
        self.report(67, 17.5, 24, power=0)
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(110)
        self.assertEqual(
            self.sent[2:], [{"operationMode": "off", "spHeat": 16.5, "spCool": 25}]
        )

    async def changed_elsewhere(self, *values):
        await self.off_after()
        self.report(60, *values)
        await self.run_for(300)
        self.assertEqual(len(self.posts), 2)

    async def test_other_setpoints_from_elsewhere_end_the_check(self):
        await self.changed_elsewhere(20, 22, "cool")

    async def test_dry_from_elsewhere_ends_the_check(self):
        await self.changed_elsewhere(17.5, 24, "dry")

    async def test_an_off_close_to_the_end_is_read_thirty_seconds_later(self):
        await self.start_unit(15.5, 26.5)
        await self.send({"spHeat": 17.5, "spCool": 24})
        await self.run_for(114)
        await self.send({"operationMode": "off"}, preserve=())
        off = self.posts[1][0]
        await self.run_for(5)
        self.reads.clear()
        await self.run_for(40)
        self.assertTrue(30 <= self.reads[0] - off <= 31, (off, self.reads))

    async def test_only_a_drop_is_checked_two_minutes_after_heat_cool(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(121)
        await self.send({"operationMode": "off"}, preserve=())
        self.assertTrue(self.guard.check.copy_only)

    async def test_a_heat_command_undone_into_cool_is_sent_again(self):
        await self.start_unit(15.5, 26.5)
        await self.send({"spHeat": 17.5, "spCool": 24})
        await self.run_for(6)
        await self.send({"operationMode": "heat"})
        self.report(60, 17.5, 24, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(130)
        self.assertEqual(self.sent[-1]["operationMode"], "heat")
        self.assertEqual(len(self.posts), 3)

    async def test_a_new_mode_or_turn_on_replaces_the_check(self):
        await self.off_after()
        self.report(30, 16.5, 25, power=0)
        self.report(50, 17.5, 24, power=0)  # Old setpoints, while off.
        await self.run_for(35)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertTrue(self.device.meant_off)
        turn_on = asyncio.ensure_future(self.entity.async_turn_on())
        await self.run_for(0.4)
        # Heat/cool again, on the setpoints that were asked for.
        self.assertEqual(
            self.sent[-1], {"operationMode": "auto", "spHeat": 16.5, "spCool": 25}
        )
        self.assertFalse(self.device.meant_off)
        self.assertIsNone(self.guard.check.mode)
        await self.run_for(2)
        await turn_on

    async def test_turn_on_after_an_undone_off_is_not_cool(self):
        """The unit is running again in cool. That is not a mode someone chose."""
        await self.off_after()
        self.report(60, 17.5, 24, mode="cool")
        await self.run_for(40)
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.device.device_data["operationMode"], "cool")
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        turn_on = asyncio.ensure_future(self.entity.async_turn_on())
        await self.run_for(3)
        await turn_on
        self.assertEqual(self.sent[-1]["operationMode"], "auto")

    async def test_setpoints_alone_do_not_cancel_an_off(self):
        await self.off_after()
        self.report(60, 17.5, 24, mode="cool")
        await self.run_for(40)
        await self.coordinator.async_refresh_device("unit-a")
        await self.send({"spCool": 23})
        self.assertEqual(self.guard.check.mode, "off")
        self.report(self.t + 3, 17.5, 23, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(130)
        self.assertEqual(
            self.sent[-1], {"operationMode": "off", "spHeat": 16.5, "spCool": 23}
        )


class ReturnTests(VirtualCloudCase):
    """Heat/cool sent to a unit that is off or in another mode."""

    resend_undone = True  # These cases test repairs; the default is off.

    async def turned_on(self):
        """Off, then on again. Recorded 2026-12-22: the unit said heat/cool at once,
        and cool 10 seconds later."""
        await self.start_unit(17, 24.5)
        await self.send({"operationMode": "off"}, preserve=())
        self.report(3, 17, 24.5, mode="off", power=0)
        await self.run_for(10)
        await self.send({"operationMode": "auto"})
        sent = self.posts[-1][0]
        self.report(sent + 1, 17, 24.5)
        return sent

    AUTO = {"operationMode": "auto", "spHeat": 17, "spCool": 24.5}

    async def test_a_return_that_falls_back_to_cool_is_sent_again_once(self):
        sent = await self.turned_on()
        for second in range(10, 900, 60):
            self.report(sent + second, 17, 24.5, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(175)
            self.assertEqual(views, [(HVACMode.HEAT_COOL, 17, 24.5)])
            await self.run_for(20)
        self.assertEqual(self.sent[2:], [self.AUTO])
        views = await self.watch(600)
        self.assertEqual(len(self.posts), 3)
        self.assertEqual(views[-1], (HVACMode.COOL, 17, 24.5))

    async def test_a_return_is_repeated_once_even_if_no_read_shows_the_repeat(self):
        sent = await self.turned_on()
        for second in range(10, 900, 60):
            self.report(sent + second, 17, 24.5, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(175)
            await self.run_for(5)
            self.read_error = KumoCloudConnectionError("timeout")
            await self.run_for(5)
        self.assertEqual(len(self.posts), 3)
        await self.run_for(60)
        self.read_error = None
        await self.run_for(500)
        self.assertEqual(len(self.posts), 3)

    async def test_a_mode_chosen_elsewhere_after_a_return_stays(self):
        for name, second, values, more in (
            ("another mode", 40, (17, 24.5, "dry"), {}),
            ("other targets", 40, (17, 22, "cool"), {}),
            ("off", 40, (17, 24.5, "off"), {"power": 0}),
            ("cool, once it is too late for the adapter", 130, (17, 24.5, "cool"), {}),
        ):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.report(sent + second, *values, **more)
                await self.watch(450)
                self.assertEqual(len(self.posts), 2)

    async def test_another_mode_proves_nothing_while_late_reports_come(self):
        """Dry, then off, while heat/cool still shows. The cloud refuses targets for a
        unit that is off, so nothing is lost by sending them."""
        await self.start_unit(17, 24.5, mode="cool")
        await self.send({"operationMode": "auto"})
        await self.run_for(2)
        self.report(self.t, 17, 22, mode="dry")
        self.report(self.t + 0.2, 17, 22, mode="off", power=0)
        await self.run_for(1)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        call = await self.send({"spHeat": 17, "spCool": 24.5})
        await self.run_for(8)
        self.assertIsNone(call.exception())
        self.assertEqual(self.sent[1:], [{"spHeat": 17, "spCool": 24.5}])

    async def test_targets_go_out_if_one_more_read_shows_heat_cool_again(self):
        """Cool from the app while they waited for the queue, and heat/cool after it."""
        await self.start_unit(17, 24.5)
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(2)
        call = await self.send(X)
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "cool", "power": 1, "updatedAt": stamp(self.t)}
        )
        self.report(self.t + 1, 17, 24.5)
        await self.run_for(8)
        self.assertIsNone(call.exception())
        self.assertEqual(self.sent[1:], [X])

    async def test_a_read_overtaken_at_the_same_stamp_is_repeated(self):
        """A switch between running modes in the app leaves updatedAt alone."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        for _ in range(26):
            await self.run_for(5)
            await self.seen()
        self.assertTrue(self.guard.fell_out())
        self.report(
            self.t,
            17,
            24.5,
            mode="dry",
            updatedAt=stamp(sent + 10),
            realValues={"operationMode": "cool"},
        )
        reads = []

        async def overtaken(serial):
            reads.append(serial)
            if len(reads) == 1:
                self.coordinator.next_device_revision("unit-a")
            return await self.get(serial)

        self.api.get_device_details.side_effect = overtaken
        call = await self.send(X)
        await self.run_for(6)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual((len(reads), len(self.posts)), (2, 2))

    async def test_an_off_does_not_wait_for_a_second_read(self):
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        for _ in range(26):
            await self.run_for(5)
            await self.seen()
        self.reads.clear()
        gate = asyncio.Event()

        async def overtaken(serial):
            await gate.wait()
            self.coordinator.next_device_revision("unit-a")
            return {**await self.get(serial), "updatedAt": stamp(self.t)}

        self.api.get_device_details.side_effect = overtaken
        call = await self.send(X)
        await self.send({"operationMode": "off"}, preserve=())
        gate.set()
        await self.run_for(0.4)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual(len(self.reads), 1)
        self.api.get_device_details.side_effect = self.get
        await self.run_for(6)
        self.assertEqual(self.sent[2:], [{"operationMode": "off"}])

    async def test_a_read_that_failed_is_not_tried_twice_before_targets(self):
        """What waits behind them, such as an off, would wait for both."""
        await self.start_unit(17, 24.5)
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(2)
        call = await self.send(X)
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "cool", "power": 1, "updatedAt": stamp(self.t)}
        )
        self.read_error = KumoCloudConnectionError("failed")
        self.reads.clear()
        await self.run_for(4)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual((len(self.reads), len(self.posts)), (1, 1))

    async def test_targets_are_not_refused_for_a_read_a_poll_overtook(self):
        await self.start_unit(17, 24.5)
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(2)
        call = await self.send(X)
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "cool", "power": 1, "updatedAt": stamp(self.t)}
        )
        self.report(self.t + 1, 17, 24.5)
        reads = []

        async def overtaken(serial):
            reads.append(serial)
            if len(reads) == 1:  # A poll starts, and is still out when this one ends.
                self.coordinator.next_device_revision("unit-a")
            return await self.get(serial)

        self.api.get_device_details.side_effect = overtaken
        await self.run_for(4)
        self.assertIsNone(call.exception() if call.done() else None)
        await self.run_for(4)
        self.assertEqual(self.sent[1:], [X])

    async def test_later_targets_do_not_extend_the_watch_on_a_return(self):
        sent = await self.turned_on()
        await self.run_for(60)
        await self.send(X)
        self.report(sent + 65, 17, 25)
        self.report(sent + 150, 17, 25, mode="cool")
        await self.watch(400)
        self.assertEqual(len(self.posts), 3)

    async def test_targets_set_while_the_unit_fell_back_go_with_the_mode(self):
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        await self.run_for(20)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        call = asyncio.ensure_future(
            self.entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
        )
        await self.run_for(3)
        self.assertFalse(call.done())
        self.assertEqual(len(self.posts), 2)  # They wait, like in heat/cool.
        await self.run_for(125)
        self.assertEqual(
            self.sent[2:], [{"operationMode": "auto", "spHeat": 16.5, "spCool": 25}]
        )
        await call  # With that request.

    async def targets(self):
        """A call from the thermostat card, and the error it ended with."""
        call = asyncio.ensure_future(
            self.entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
        )
        await self.run_for(3)
        return call.exception()

    async def test_targets_never_turn_on_a_unit_whose_off_was_not_seen_yet(self):
        """It fell back to cool by itself, then someone turned it off in the app."""
        for name, off_at, call_at in (("late", 125, 135), ("early", 40, 50)):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.report(sent + 10, 17, 24.5, mode="cool")
                await self.run_for(20)
                await self.seen()
                self.report(sent + off_at, 17, 24.5, mode="off", power=0)
                await self.run_for(call_at - 20)
                self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
                err = await self.targets()
                if name == "late":
                    self.assertIsInstance(err, ServiceValidationError)
                await self.watch(300)
                self.assertEqual(len(self.posts), 2)
                self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_the_same_targets_again_go_out_at_once(self):
        """They need not wait, unless the unit is not on yet (see below)."""
        for name, values, more, sends in (
            ("in heat/cool", (17, 24.5), {}, 1),
            ("fell back, then turned off in the app", (17, 24.5, "cool"), {}, 0),
        ):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.report(sent + 3, *values, **more)
                await self.run_for(8)
                await self.seen()
                if not sends:
                    self.record_off(sent + 9, stamp(sent + 9))
                    await self.run_for(4)
                call = await self.send({"spHeat": 17, "spCool": 24.5})
                await self.run_for(4)
                self.assertEqual(len(self.posts), 2 + sends)
                self.assertEqual(call.exception() is None, bool(sends))

    async def test_a_target_for_the_mode_shown_is_not_refused(self):
        """Cool from the app after a turn-on: a cool target is not a heat/cool one."""
        for wait in (70, 130, 170):
            with self.subTest(wait):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                await self.run_for(5)
                await self.seen()
                self.report(sent + 60, 17, 22, mode="cool")
                await self.run_for(60)
                await self.seen()
                self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
                await self.run_for(wait - 65)
                call = asyncio.ensure_future(
                    self.entity.async_set_temperature(temperature=73)
                )
                await self.run_for(3)
                self.assertIsNone(call.exception())
                self.assertEqual(self.sent[2:], [{"spHeat": 17, "spCool": 23}])

    async def test_targets_are_refused_if_the_unit_can_not_be_read(self):
        """It may have been turned off since the last read."""
        for name in ("no answer", "a record without a mode"):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.report(sent + 10, 17, 24.5, mode="cool")
                await self.run_for(20)
                await self.seen()
                await self.run_for(110)
                if name == "no answer":
                    self.read_error = KumoCloudConnectionError("failed")
                else:
                    self.report(self.t, None, None, mode=None, power=None)
                err = await self.targets()
                self.read_error = None
                self.assertIsInstance(err, ServiceValidationError)
                self.assertIn("could not be read", str(err))
                self.assertEqual(len(self.posts), 2)

    async def test_a_unit_that_left_during_the_read_gets_nothing(self):
        """Also if it is back by the time the read ends."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        await self.run_for(20)
        await self.seen()
        await self.run_for(110)

        async def gone(serial):
            self.coordinator.command_queues[serial].device_removed()
            return await self.get(serial)

        self.api.get_device_details.side_effect = gone
        self.assertIsInstance(await self.targets(), KumoCloudConnectionError)
        self.assertEqual(len(self.posts), 2)

    async def test_a_pushed_stage_shows_that_the_unit_took_heat_cool(self):
        await self.turned_on()
        self.reports.pop()
        self.guard.check.confirmed = False
        self.coordinator.apply_push_update(
            "unit-a",
            {"operationMode": "autoCool", "power": 1, "updatedAt": stamp(self.t)},
        )
        self.assertTrue(self.guard.check.confirmed)

    async def test_a_mode_on_its_way_from_the_app_is_not_a_fall_back(self):
        """Cool on the same targets, after the unit fell back to heat by itself."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="heat")
        await self.run_for(20)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        self.report(
            sent + 24,
            17,
            24.5,
            mode="cool",
            realValues={"operationMode": "heat"},
            updatedAt=stamp(sent + 10),
        )
        await self.run_for(4)
        call = await self.send({"spHeat": 17, "spCool": 24.5})
        await self.run_for(3)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
        self.report(sent + 40, 17, 24.5, mode="cool")
        self.assertEqual(await self.watch(300), [(HVACMode.COOL, 17, 24.5)])
        self.assertEqual(len(self.posts), 2)

    async def test_an_older_mode_still_in_a_read_is_not_a_newer_command(self):
        """That read was out when heat/cool was sent."""
        await self.turned_on()
        check = self.guard.check
        copy = record(17, 24.5, mode="cool", realValues={"operationMode": "off"})
        check.watch_copy(copy, at(0), check.reads_from)
        self.assertTrue(check.back)
        check.watch_copy(copy, at(0), at(3600))
        self.assertFalse(check.back)

    async def test_the_mode_shown_is_not_sent_ahead_of_a_newer_off(self):
        """Dry from the app shows late. The same targets again would send heat/cool."""
        for name in ("in the app", "from Home Assistant"):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                await self.start_unit(17, 24.5, mode="cool")
                self.reports.append((0.5, dict(self.reports[-1][1])))
                await self.send({"operationMode": "auto"})
                await self.run_for(2)
                self.report(self.t, 17, 22, mode="dry")
                await self.seen()
                self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
                self.send_gate = asyncio.Event()
                call = await self.send({"spHeat": 17, "spCool": 24.5})
                await self.run_for(5)
                if name == "in the app":
                    self.push_off()
                else:
                    await self.send({"operationMode": "off"}, preserve=())
                self.send_gate.set()
                await self.run_for(8)
                self.send_gate = None
                self.assertIsInstance(call.exception(), ServiceValidationError)
                self.assertEqual(
                    self.sent[1:], [{"operationMode": "off"}] * (name != "in the app")
                )

    async def test_a_fan_call_does_not_end_the_wait_after_a_fall_back(self):
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        await self.run_for(20)
        await self.seen()
        await self.send(X)
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(130)
        self.assertEqual(
            self.sent[2:], [{"fanSpeed": "low"}, {"operationMode": "auto", **X}]
        )
        self.assertGreaterEqual(self.posts[-1][0] - self.posts[-2][0], 100)

    async def test_a_range_does_not_change_the_target_of_a_newer_mode(self):
        """Cool in the app is seen while the range waits for the gap between requests."""
        for targets in ({"spHeat": 16, "spCool": 26}, {"spCool": 26}):
            with self.subTest(targets):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                await self.start_unit(17, 24.5)
                await self.run_for(130)
                await self.send({"fanSpeed": "low"}, preserve=())
                call = await self.send(targets)
                self.report(self.t, 17, 22, mode="cool")
                await self.seen()
                self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
                await self.run_for(8)
                self.assertIsInstance(call.exception(), ServiceValidationError)
                self.assertEqual(self.sent, [{"fanSpeed": "low"}])

    async def test_a_range_alone_is_stopped_by_a_newer_mode_too(self):
        """Cool from the app comes while the request waits for a new token."""
        await self.start_unit(17, 24.5)
        await self.run_for(130)
        self.send_gate = asyncio.Event()
        call = await self.send({"spHeat": 16, "spCool": 26})
        self.coordinator.apply_push_update(
            "unit-a",
            {
                "operationMode": "cool",
                "power": 1,
                "spCool": 22,
                "updatedAt": stamp(self.t),
            },
        )
        self.send_gate.set()
        await self.run_for(4)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual(self.posts, [])

    async def get_after_a_removal(self, *args):
        queue = self.coordinator.command_queues["unit-a"]
        if not queue.waiting:  # The read before a request, with its call taken.
            queue.device_removed()
        return await self.get(*args)

    async def test_a_range_takes_heat_cool_along_if_the_unit_falls_out_meanwhile(self):
        """The request waits for a new token."""
        repeated = {**X, "operationMode": "auto"}
        for then, out in (
            ("stays", [repeated]),
            ("off in the app", []),
            ("off not seen yet", []),
            ("cool on its way from the app", []),
            ("not read", []),
            ("the unit leaves the site and comes back during the read", []),
            ("off from Home Assistant", [{"operationMode": "off"}]),
        ):
            with self.subTest(then):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.report(sent + 20, 17, 24.5)
                await self.run_for(112)
                await self.seen()
                self.send_gate = asyncio.Event()
                call = await self.send(X)
                self.report(self.t, 17, 24.5, mode="cool")
                await self.seen()
                self.assertTrue(self.guard.fell_out())
                if then == "off in the app":
                    await self.run_for(1)
                    self.push_off()
                elif then == "off not seen yet":
                    await self.run_for(1)
                    self.report(self.t, 17, 24.5, mode="off", power=0)
                elif "on its way" in then:  # On the same targets.
                    copy = stamp(self.t)
                    await self.run_for(1)
                    self.report(
                        self.t,
                        17,
                        24.5,
                        mode="cool",
                        updatedAt=copy,
                        realValues={"operationMode": "autoCool"},
                    )
                elif then == "not read":
                    self.read_error = KumoCloudConnectionError("failed")
                elif "leaves" in then:
                    self.api.get_device_details.side_effect = self.get_after_a_removal
                elif then != "stays":
                    await self.send({"operationMode": "off"}, preserve=())
                self.send_gate.set()
                await self.run_for(3)
                self.send_gate = self.read_error = None
                self.api.get_device_details.side_effect = self.get
                self.assertEqual(self.sent[2:], out)
                self.assertEqual(call.exception() is None, then == "stays")
                if then == "stays":  # Checked like any other return to heat/cool.
                    self.report(self.t + 40, 17, 25, mode="cool")
                    await self.watch(200)
                    self.assertEqual(self.sent[2:], [repeated] * 2)

    async def test_a_fan_call_does_not_share_the_fate_of_a_range_that_waited(self):
        """The range came due as the fan call went out."""
        for name in ("not read", "cool in the app", "the unit leaves the site"):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                self.read_error = None
                sent = await self.turned_on()
                self.report(sent + 10, 17, 24.5, mode="cool")
                await self.run_for(20)
                await self.seen()
                await self.send(X)
                await self.send({"fanSpeed": "low"}, preserve=())
                await self.run_for(107)
                await self.send({"fanSpeed": "quiet"}, preserve=())
                call = await self.send({"fanSpeed": "auto"}, preserve=())
                self.assertEqual(self.guard.waiting, X)
                left = "leaves" in name
                if name != "cool in the app":
                    self.read_error = KumoCloudConnectionError("failed")
                    if left:
                        read = self.api.get_device_details
                        read.side_effect = self.get_after_a_removal
                else:
                    self.report(self.t, 17, 22, mode="cool")
                with self.assertLogs(LOG, "WARNING"):
                    await self.run_for(8)
                self.api.get_device_details.side_effect = self.get
                self.assertEqual(call.exception() is None, not left)
                fans = ("low", "quiet", "auto")[: 2 if left else 3]
                self.assertEqual(self.sent[2:], [{"fanSpeed": f} for f in fans])
                self.assertEqual(self.guard.waiting, {})

    async def test_a_target_that_a_range_joined_is_not_judged_twice(self):
        """Neither goes out, and what is behind them does not wait for more reads."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        await self.run_for(20)
        await self.seen()
        await self.send(X)
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(107)
        await self.send({"fanSpeed": "quiet"}, preserve=())
        await self.run_for(3)  # The wait is over, the gap between requests is not.
        call = await self.send({"spCool": 26}, preserve=())
        self.assertFalse(call.done())
        self.read_error = KumoCloudConnectionError("failed")
        reads = len(self.reads)
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(8)
        self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual(self.sent[2:], [{"fanSpeed": "low"}, {"fanSpeed": "quiet"}])
        self.assertEqual(len(self.reads) - reads, 1)

    async def test_heat_cool_asked_for_again_after_cool_in_the_app_is_sent(self):
        """Cool still shows as heat/cool then, soon after our own turn-on."""
        for commands in (
            {"operationMode": "auto"},
            {"operationMode": "auto", **X},
            {"operationMode": "auto", "spHeat": 17, "spCool": 24.5},
        ):
            with self.subTest(commands):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.reports.pop()
                self.report(sent + 2, 17, 24.5)  # Not seen here before cool is.
                await self.run_for(4.6)
                self.report(self.t, 17, 22, mode="cool")
                for _ in range(3):
                    await self.run_for(11)
                    await self.seen()
                self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
                call = await self.send(commands)
                await self.run_for(6)
                self.assertIsNone(call.exception())
                expected = {"spHeat": 17, "spCool": 22, **commands}
                self.assertEqual(self.sent[2:], [expected])
                self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)

    async def test_what_a_call_that_names_heat_cool_does_right_after_a_turn_on(self):
        """It goes out at once if the unit never got the last one. If the unit fell back
        by itself, it waits like any range."""
        call = {"operationMode": "auto", **X}
        for then in ("it fell back to cool", "the cloud dropped it"):
            with self.subTest(then):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                await self.run_for(5)
                await self.seen()
                if then == "it fell back to cool":
                    self.report(sent + 10, 17, 24.5, mode="cool")
                    await self.run_for(10)
                    await self.seen()
                    self.assertTrue(self.guard.fell_out())
                else:
                    self.reports.pop()
                    off = {**self.coordinator.devices["unit-a"], "operationMode": "off"}
                    self.coordinator.devices["unit-a"] = off
                    self.guard.fell_out = lambda: True
                await self.send(call)
                await self.run_for(4)
                goes = then == "the cloud dropped it"
                self.assertEqual(self.sent[2:], [call] * goes)
                self.assertEqual(self.guard.waiting, {} if goes else X)

    async def fan_with_a_range(self):
        """A fan call that a range joined, both waiting for a new token."""
        self.t, self.reports, self.posts = 0.0, [], []
        self.coordinator.command_queues.clear()
        self.coordinator.cached_commands.clear()
        sent = await self.turned_on()
        self.report(sent + 20, 17, 24.5)
        await self.run_for(5)
        await self.send(X)
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(107)
        await self.send({"fanSpeed": "quiet"}, preserve=())
        call = await self.send({"fanSpeed": "auto"}, preserve=())
        self.send_gate = asyncio.Event()
        await self.run_for(6)
        self.assertEqual((self.guard.waiting, self.guard.sending), ({}, X))
        return call

    async def test_a_fan_call_goes_out_if_the_range_with_it_is_no_longer_wanted(self):
        """The mode changes in the app meanwhile."""
        call = await self.fan_with_a_range()
        self.report(self.t, 17, 22, mode="cool")
        await self.seen()
        with self.assertLogs(LOG, "WARNING"):
            self.send_gate.set()
            await self.run_for(2)
        self.assertIsNone(call.exception())
        self.assertEqual(
            self.sent[2:], [{"fanSpeed": f} for f in ("low", "quiet", "auto")]
        )
        self.assertEqual((self.guard.waiting, self.guard.sending), ({}, {}))

    async def test_a_fan_call_does_not_go_to_a_unit_that_left_and_came_back(self):
        call = await self.fan_with_a_range()
        self.report(self.t, 17, 22, mode="cool")
        await self.seen()
        self.coordinator.command_queues["unit-a"].device_removed()
        with self.assertLogs(LOG, "WARNING"):
            self.send_gate.set()
            await self.run_for(2)
        self.assertIsNotNone(call.exception())
        self.assertEqual(self.sent[2:], [{"fanSpeed": f} for f in ("low", "quiet")])

    async def test_a_fan_call_whose_request_failed_with_a_range_is_not_sent_again(self):
        call = await self.fan_with_a_range()
        self.send_errors = [KumoCloudConnectionError("Request timeout")]
        with self.assertLogs(LOG, "WARNING"):
            self.send_gate.set()
            await self.run_for(20)
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)
        self.assertEqual(self.sent[2:], [{"fanSpeed": f} for f in ("low", "quiet")])

    async def test_an_off_read_while_a_poll_runs_counts(self):
        """The poll decides what is kept, and has not finished."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        await self.run_for(20)
        await self.seen()
        await self.run_for(110)
        self.report(self.t, 17, 24.5, mode="off", power=0)

        async def poll_started(serial):
            record = await self.get(serial)
            self.coordinator.next_device_revision(serial)
            return record

        self.api.get_device_details.side_effect = poll_started
        self.assertIsInstance(await self.targets(), ServiceValidationError)
        self.assertEqual(len(self.posts), 2)

    async def test_a_read_that_a_newer_push_beat_does_not_end_the_watch(self):
        """It shows cool on its way; the unit has reported heat/cool since."""
        sent = await self.turned_on()
        await self.run_for(5)
        self.report(
            sent + 5,
            17,
            24.5,
            mode="cool",
            realValues={"operationMode": "auto"},
            updatedAt=stamp(sent + 1),
        )

        async def overtaken(serial):
            record = await self.get(serial)
            self.coordinator.apply_push_update(
                "unit-a",
                {"operationMode": "autoHeat", "power": 1, "updatedAt": stamp(self.t)},
            )
            return record

        self.api.get_device_details.side_effect = overtaken
        await self.seen()
        self.assertTrue(self.guard.check.back)

    async def test_targets_after_a_drop_and_a_mode_chosen_elsewhere(self):
        await self.dropped()
        await self.run_for(20)
        await self.seen()
        self.report(self.t + 100, 17, 24.5, mode="dry")
        await self.run_for(102)
        self.assertIsInstance(await self.targets(), ServiceValidationError)
        self.assertEqual(len(self.posts), 2)

    async def test_waiting_targets_do_not_replace_a_mode_chosen_elsewhere(self):
        """Turned on in the app with its own target, after the cloud dropped ours."""
        await self.dropped()
        await self.run_for(10)
        await self.seen()
        call = asyncio.ensure_future(
            self.entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
        )
        await self.run_for(3)
        self.assertFalse(call.done())  # Held.
        self.report(self.t + 30, 17, 22, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(300)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.view, (HVACMode.COOL, 17, 22))
        self.assertIsInstance(call.exception(), ServiceValidationError)

    async def test_an_off_while_the_request_waits_stops_the_added_mode(self):
        """The request can wait for a cooldown or a new token."""
        for name in ("in the app", "not seen yet", "not read", "from Home Assistant"):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                sent = await self.turned_on()
                self.report(sent + 10, 17, 24.5, mode="cool")
                await self.run_for(20)
                await self.seen()
                await self.run_for(110)
                self.send_gate = asyncio.Event()
                call = asyncio.ensure_future(
                    self.entity.async_set_temperature(
                        target_temp_low=62, target_temp_high=77
                    )
                )
                await self.run_for(3)
                if name == "in the app":
                    self.push_off()
                elif name == "not seen yet":
                    # Recorded 2026-12-26, 3 seconds before the request went out.
                    await self.run_for(7)
                    self.report(self.t, 17, 24.5, mode="off", power=0)
                    await self.run_for(3)
                elif name == "not read":
                    await self.run_for(10)
                    self.read_error = KumoCloudConnectionError("failed")
                else:
                    await self.send({"operationMode": "off"}, preserve=())
                self.send_gate.set()
                await self.run_for(7)
                self.send_gate = self.read_error = None
                self.assertIsInstance(call.exception(), ServiceValidationError)
                self.assertEqual(
                    "not be read" in str(call.exception()), name == "not read"
                )
                self.assertEqual(
                    self.sent[2:],
                    [{"operationMode": "off"}] * (name == "from Home Assistant"),
                )

    async def gated_heat(self, mode="cool", **more):
        """Heat asked for here waits, as for a cooldown."""
        self.t, self.reports, self.posts, self.reads = 0.0, [], [], []
        self.coordinator.command_queues.clear()
        self.coordinator.cached_commands.clear()
        await self.start_unit(mode=mode, **more)
        await self.run_for(10)
        self.send_gate = asyncio.Event()

    async def test_a_mode_that_waited_does_not_undo_a_newer_off(self):
        """An off made elsewhere after it wins. Nothing else stops it."""
        for name, sent in (
            ("off in the app", False),
            ("off in the app, pushed", False),
            ("off before the call", True),
            ("still running", True),
            ("not read", True),
            ("cool in the app", True),
        ):
            with self.subTest(name):
                await self.gated_heat()
                if name == "off before the call":  # Not seen. The call is newer.
                    self.report(self.t, 18, 24, mode="off", power=0)
                    await self.run_for(3)
                call = await self.send({"operationMode": "heat"})
                await self.run_for(5)
                if name.startswith("off in the app"):
                    self.report(self.t, 18, 24, mode="off", power=0)
                elif name == "cool in the app":
                    self.report(self.t, 18, 22, mode="cool")
                elif name == "not read":
                    self.read_error = KumoCloudConnectionError("failed")
                if name == "off in the app, pushed":
                    self.push_off()
                await self.run_for(3)
                self.send_gate.set()
                await self.run_for(4)
                self.send_gate = self.read_error = None
                modes = [c["operationMode"] for c in self.sent]
                self.assertEqual(modes, ["heat"] * sent)
                if not sent:
                    self.assertIn("turned off elsewhere", str(call.exception()))
                    self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_a_unit_that_was_off_is_turned_on_after_a_wait(self):
        """A routine report gives the same off a newer date."""
        await self.gated_heat(mode="off")
        call = await self.send({"operationMode": "heat"})
        await self.run_for(5)
        self.report(self.t, 18, 24, mode="off", power=0)
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(4)
        self.assertIsNone(call.exception())
        self.assertEqual(self.sent[-1]["operationMode"], "heat")

    async def test_a_mode_behind_an_off_from_here_goes_out(self):
        """The off is dated after the call behind it, but it is Home Assistant's own."""
        for name in ("accepted", "may have arrived"):
            with self.subTest(name):
                await self.gated_heat()
                if name != "accepted":
                    self.send_errors = [KumoCloudConnectionError("timed out")]
                await self.send({"operationMode": "off"}, preserve=())
                call = await self.send({"operationMode": "heat"})
                await self.run_for(8)
                self.send_gate.set()
                await self.run_for(0.4)
                self.report(self.t, 18, 24, mode="off", power=0)
                await self.run_for(12)
                self.send_gate = None
                self.assertIsNone(call.exception())
                self.assertEqual(self.sent[-1]["operationMode"], "heat")

    async def test_a_mode_right_after_a_turn_on_does_not_undo_an_off(self):
        """The next report can still say off."""
        await self.start_unit(mode="off")
        await self.send({"operationMode": "cool"})
        self.send_gate = asyncio.Event()
        call = await self.send({"operationMode": "heat"})
        await self.run_for(7)
        self.report(self.t, 18, 24, mode="off", power=0)
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(4)
        self.assertIsNone(call.exception())
        self.assertEqual([c["operationMode"] for c in self.sent], ["cool", "heat"])

    async def test_off_and_on_again_within_seconds(self):
        """A push from before the off takes its place, and the unit's own off report is
        dated after the turn-on, which only waits for the gap."""
        await self.start_unit(mode="cool")
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(1)
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "cool", "power": 1, "updatedAt": stamp(self.t)}
        )
        call = await self.send({"operationMode": "heat"})
        await self.run_for(2)
        self.report(self.t, 18, 24, mode="off", power=0)
        await self.seen()
        await self.run_for(5)
        self.assertIsNone(call.exception())
        self.assertEqual([c["operationMode"] for c in self.sent], ["off", "heat"])

    async def test_an_older_mode_is_not_shown_over_the_off_that_dropped_one(self):
        await self.start_unit(mode="cool")
        await self.send({"operationMode": "heat"})
        self.report(self.t + 1, 18, 24, mode="heat")
        await self.run_for(3)
        self.guard._end_check()  # As after a fan call that timed out.
        self.send_gate = asyncio.Event()
        call = await self.send({"operationMode": "cool"})
        await self.run_for(7)
        self.report(self.t, 18, 24, mode="off", power=0)
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(1)
        self.assertIn("turned off elsewhere", str(call.exception()))
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.assertIsNone(self.guard.check)

    async def test_an_off_read_while_a_poll_starts_stops_a_mode_too(self):
        """The poll leaves the first answer unused, so the unit is read once more."""
        await self.gated_heat()
        call = await self.send({"operationMode": "heat"})
        await self.run_for(8)
        self.report(self.t, 18, 24, mode="off", power=0)
        reads = []

        async def overtaken(serial):
            reads.append(self.t)
            if len(reads) == 1:
                self.coordinator.next_device_revision(serial)
            return await self.get(serial)

        self.api.get_device_details.side_effect = overtaken
        self.send_gate.set()
        await self.run_for(2)
        self.assertEqual(len(reads), 2)
        self.assertIn("turned off elsewhere", str(call.exception()))
        self.assertEqual(self.sent, [])

    async def test_a_unit_the_read_found_running_was_not_turned_on_from_here(self):
        """Off when heat was asked for, then turned on in the app. An off after that is
        someone's."""
        await self.gated_heat(mode="off")
        await self.send({"operationMode": "heat"})
        await self.run_for(5)
        self.report(self.t, 18, 24, mode="cool")
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(0.4)
        self.send_gate.clear()
        self.assertEqual([c["operationMode"] for c in self.sent], ["heat"])
        self.assertFalse(self.guard.check.known_off)
        call = await self.send({"operationMode": "auto"})
        await self.run_for(7)
        self.report(self.t, 18, 24, mode="off", power=0)
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(4)
        self.assertIn("turned off elsewhere", str(call.exception()))
        self.assertEqual(len(self.sent), 1)

    async def test_an_off_after_a_turn_on_that_was_still_out_wins(self):
        """Off when the second mode was asked for. The first one turned the unit on."""
        await self.gated_heat(mode="off")
        await self.send({"operationMode": "heat"})
        call = await self.send({"operationMode": "cool"})
        self.send_gate.set()
        await self.run_for(1)
        self.send_gate.clear()
        await self.run_for(3)
        self.report(self.t, 18, 24, mode="heat")
        await self.run_for(1)
        await self.seen()
        await self.run_for(6)
        self.report(self.t, 18, 24, mode="off", power=0)
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(4)
        self.assertIn("turned off elsewhere", str(call.exception()))
        self.assertEqual([c["operationMode"] for c in self.sent], ["heat"])

    async def test_an_off_soon_after_a_change_between_running_modes_wins(self):
        """Only after a turn-on can a late report still say off."""
        for name in ("accepted", "may have arrived"):
            with self.subTest(name):
                await self.gated_heat()
                if name != "accepted":
                    self.send_errors = [KumoCloudConnectionError("timed out")]
                await self.send({"operationMode": "heat"})
                call = await self.send({"operationMode": "auto"})
                self.send_gate.set()
                await self.run_for(1)
                self.send_gate.clear()
                posts = len(self.posts)
                await self.run_for(8)
                self.report(self.t, 18, 24, mode="off", power=0)
                await self.run_for(3)
                self.send_gate.set()
                await self.run_for(4)
                self.send_gate = None
                self.assertIn("turned off elsewhere", str(call.exception()))
                self.assertEqual(len(self.posts), posts)

    async def test_a_mode_that_did_not_wait_goes_out_without_a_read(self):
        await self.start_unit(mode="cool")
        await self.run_for(50)
        self.reads.clear()
        await self.send({"operationMode": "heat"})
        self.assertTrue(self.sent)
        self.assertEqual(self.reads, [])

    async def test_a_repeat_that_waited_does_not_undo_an_off_not_seen_yet(self):
        """Heat/cool again for a unit that fell back to cool. That request waits."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        await self.run_for(20)
        await self.seen()
        self.send_gate = asyncio.Event()
        await self.run_for(sent + 185 - self.t)
        self.assertTrue(self.coordinator.command_queues["unit-a"].worker)
        posts = len(self.posts)
        self.report(self.t, 17, 24.5, mode="off", power=0)
        await self.run_for(3)
        self.send_gate.set()
        await self.run_for(300)
        await self.seen()
        self.assertEqual(len(self.posts), posts)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_an_off_seen_after_the_turn_on_ends_the_watch_on_it(self):
        """Then on again in cool, on the same targets: someone's choice, both."""
        sent = await self.turned_on()
        await self.run_for(5)
        await self.seen()
        self.report(sent + 60, 17, 24.5, mode="off", power=0)
        self.report(sent + 70, 17, 24.5, mode="cool")
        await self.watch(300)
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
        self.assertEqual(len(self.posts), 2)

    async def off_after_the_turn_on(self, turn_on=None, first=None):
        """Recorded 2026-12-25: the cloud's copy with a new updatedAt, then a report from
        before the turn-on. Targets follow 5 seconds after it."""
        await self.start_unit(17, 24.5)
        if first:
            await self.send(first)
            await self.run_for(20)
        self.posts.clear()
        await self.send({"operationMode": "off"}, preserve=())
        self.report(self.t + 2, 17, 24.5, mode="off", power=0)
        await self.run_for(10)
        await self.send(turn_on or {"operationMode": "auto"})
        sent = self.posts[-1][0]
        self.report(sent + 0.1, 17, 24.5, mode="auto")
        await self.run_for(1)
        await self.seen()
        self.report(sent + 1.4, 17, 24.5, mode="off", power=0)
        await self.run_for(2)
        await self.seen()
        self.assertEqual(self.coordinator.devices["unit-a"]["power"], 0)
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        return sent

    async def targets_after_the_turn_on(self, wanted, **how):
        sent = await self.off_after_the_turn_on(**how)
        call = await self.send(wanted)
        await self.run_for(2)
        self.assertFalse(call.done())  # It waits, and so does its call.
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.shown, tuple(wanted.values()))
        self.report(sent + 6.5, 17, 24.5)
        self.report(sent + 30, 17, 24.5)
        await self.run_for(40)
        self.assertEqual(self.sent[2:], [wanted])
        self.assertIsNone(call.exception())

    async def test_targets_wait_for_a_unit_that_still_reports_off(self):
        await self.targets_after_the_turn_on(Y)

    async def test_the_same_targets_wait_for_it_too(self):
        await self.targets_after_the_turn_on({"spHeat": 17, "spCool": 24.5})

    async def test_they_wait_after_a_turn_on_with_targets(self):
        await self.targets_after_the_turn_on(Y, turn_on=self.AUTO)

    async def test_they_wait_when_that_off_was_being_checked(self):
        await self.targets_after_the_turn_on(Y, first={"spHeat": 17, "spCool": 24.5})

    async def test_a_turn_on_with_targets_does_not_wait_for_it(self):
        """Its off can also be someone's: this call turns the unit on in any case."""
        await self.off_after_the_turn_on()
        await self.send({**Y, "operationMode": "auto"})
        await self.run_for(4)
        self.assertEqual(self.sent[2:], [{**Y, "operationMode": "auto"}])

    async def test_targets_for_a_unit_that_stays_off_are_not_sent(self):
        """Off in the app right after the turn-on looks the same until it stays."""
        await self.off_after_the_turn_on()
        with self.assertLogs(LOG, "WARNING"):
            await self.send(Y)
            await self.run_for(40)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def an_off_that_stays(self, sent):
        """Off in the app before the unit said it was on, then on there, in cool."""
        await self.run_for(35)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.report(sent + 60, 17, 24.5, mode="cool")
        views = await self.watch(250)
        self.assertEqual([v[0] for v in views], [HVACMode.OFF, HVACMode.COOL])
        self.assertEqual(len(self.posts), 2)

    async def test_an_off_that_stays_ends_the_watch_on_the_turn_on(self):
        await self.an_off_that_stays(await self.off_after_the_turn_on())

    async def test_an_off_that_stays_ends_it_if_no_read_showed_the_turn_on(self):
        sent = await self.turned_on()
        self.reports.pop()
        self.report(sent + 0.8, 17, 24.5, mode="off", power=0)
        await self.an_off_that_stays(sent)

    async def test_a_turn_on_with_targets_does_not_wait_if_no_read_showed_the_first(
        self,
    ):
        sent = await self.turned_on()
        self.reports.pop()
        self.report(sent + 0.8, 17, 24.5, mode="off", power=0)
        await self.run_for(2)
        await self.seen()
        await self.send({**Y, "operationMode": "auto"})
        await self.run_for(4)
        self.assertEqual(self.sent[2:], [{**Y, "operationMode": "auto"}])

    async def test_a_second_turn_on_with_targets_does_not_wait_without_a_read(self):
        """The first one may never reach the unit."""
        await self.start_unit(17, 24.5, mode="off")
        self.read_error = KumoCloudConnectionError("failed")
        first = await self.send({"operationMode": "auto"})
        await self.send({**Y, "operationMode": "auto"})
        await self.run_for(7)
        self.assertIsNone(first.exception())
        self.assertEqual(self.sent[1:], [{**Y, "operationMode": "auto"}])

    async def test_a_copy_of_the_turn_on_with_power_off_is_no_off(self):
        """Seen for the first time after the 30 seconds. Later the cloud takes it back."""
        sent = await self.turned_on()
        self.reports.pop()
        copied = stamp(sent + 0.1)
        self.report(
            sent + 0.1,
            17,
            24.5,
            mode="auto",
            power=0,
            updatedAt=copied,
            realValues={"operationMode": "off"},
        )
        self.record_off(sent + 150, copied)
        self.read_error = KumoCloudConnectionError("failed")
        await self.run_for(40)
        self.read_error = None
        with self.assertLogs(LOG, "WARNING"):
            await self.seen()
            views = await self.watch(155)
        self.assertEqual(views, [(HVACMode.HEAT_COOL, 17, 24.5)])
        self.assertEqual(self.sent[2:], [self.AUTO])

    async def test_a_unit_that_reported_off_first_is_put_back_in_heat_cool(self):
        sent = await self.off_after_the_turn_on()
        self.report(sent + 6.5, 17, 24.5)
        await self.run_for(5)
        await self.seen()
        self.report(sent + 26, 17, 24.5, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(200)
        self.assertEqual(self.sent[2:], [self.AUTO])
        self.assertEqual(views[0], (HVACMode.HEAT_COOL, 17, 24.5))

    async def refused_after_a_turn_on(self, answers):
        """Turned on in cool, and a fan call 6 seconds later, refused at first."""
        await self.start_unit(17, 24.5, mode="off")
        await self.send({"operationMode": "cool"})
        await self.run_for(5.6)
        self.send_errors = [CommandRejected({})] * answers
        return await self.send({"fanSpeed": "low"}, preserve=())

    async def test_a_command_refused_right_after_a_turn_on_is_tried_again(self):
        call = await self.refused_after_a_turn_on(1)
        self.assertFalse(call.done())
        await self.run_for(8)
        self.assertIsNone(call.exception())
        self.assertEqual(self.sent[1:], [{"fanSpeed": "low"}])

    async def test_a_command_refused_for_longer_fails(self):
        call = await self.refused_after_a_turn_on(9)
        await self.run_for(15)
        self.assertIsInstance(call.exception(), CommandRejected)
        self.assertEqual((len(self.posts), len(self.send_errors)), (1, 7))

    async def test_an_off_is_not_a_turn_on(self):
        await self.refused_after_a_turn_on(0)
        await self.run_for(6)
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(5)
        self.send_errors = [CommandRejected({})] * 2
        call = await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(1)
        self.assertIsInstance(call.exception(), CommandRejected)
        self.assertEqual(len(self.send_errors), 1)

    async def test_a_command_is_not_tried_again_for_a_removed_unit(self):
        call = await self.refused_after_a_turn_on(1)
        self.coordinator.command_queues["unit-a"].device_removed()
        await self.run_for(8)
        self.assertIsInstance(call.exception(), CommandRejected)
        self.assertEqual(len(self.posts), 1)

    async def test_off_does_not_wait_for_a_command_that_is_tried_again(self):
        call = await self.refused_after_a_turn_on(1)
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(1)
        self.assertIsInstance(call.exception(), CommandRejected)
        await self.run_for(5)
        self.assertEqual(self.sent[1:], [{"operationMode": "off"}])

    async def dropped(self):
        """turn_on 10 seconds after an off, recorded 2026-12-22. The cloud's record said
        auto, then off again, with updatedAt still from the moment of the command."""
        await self.start_unit(17, 24.5)
        await self.send({"operationMode": "off"}, preserve=())
        self.report(3, 17, 24.5, mode="off", power=0)
        await self.run_for(10)
        await self.turn_on_dropped()

    async def turn_on_dropped(self, power=0):
        self.copied = stamp(self.t + 0.2)
        self.report(
            self.t + 0.3,
            17,
            24.5,
            mode="auto",
            power=power,
            realValues={"operationMode": "off"},
            updatedAt=self.copied,
        )
        await self.send({"operationMode": "auto"})
        await self.run_for(2)
        self.posts_before = len(self.posts)
        self.record_off(self.t + 5, self.copied)

    def record_off(self, at, updated):
        self.report(at, 17, 24.5, mode="off", power=0, updatedAt=updated)

    async def test_a_turn_on_the_cloud_dropped_is_sent_again(self):
        await self.dropped()
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(200)
        self.assertEqual(self.sent[2:], [self.AUTO])
        self.assertEqual(views, [(HVACMode.HEAT_COOL, 17, 24.5)])

    async def test_a_second_turn_on_the_cloud_dropped_is_sent_again(self):
        """The unit took the first one. Someone turned it off, and the next was dropped."""
        await self.turned_on()
        await self.run_for(5)
        await self.seen()
        self.assertTrue(self.guard.check.confirmed)
        self.record_off(self.t + 5, stamp(self.t + 5))
        await self.run_for(10)
        await self.seen()
        await self.turn_on_dropped()
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(200)
        self.assertEqual(self.sent[1:], [self.AUTO] * 3)

    async def covered_an_off(self, call):
        """Seen live 2026-12-26, twice. Off in the app, a report from before it, and a
        mode from here 5 s later. The cloud took its copy back to off."""
        posts, copied = len(self.posts), stamp(self.t + 2)
        self.report(
            self.t + 0.3,
            17,
            24.5,
            mode=call["operationMode"],
            power=0,
            realValues={"operationMode": "off"},
            updatedAt=copied,
        )
        await self.send(call, preserve=())
        await self.run_for(2)
        self.record_off(self.t + 5, copied)
        await self.watch(200)
        self.assertEqual(len(self.posts), posts + 1)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_an_off_from_elsewhere_that_heat_cool_covered_stays(self):
        await self.start_unit(17, 24.5, mode="cool")
        await self.covered_an_off({"operationMode": "auto", **X})

    async def test_an_off_from_elsewhere_that_heat_covered_stays(self):
        await self.start_unit(17, 24.5, mode="cool")
        await self.covered_an_off({"operationMode": "heat"})

    async def test_an_off_covered_after_the_unit_ran_in_cool_stays(self):
        """It never named a stage of heat/cool, but it was on."""
        await self.start_unit(17, 24.5, mode="off")
        await self.send(self.AUTO)
        self.report(self.t + 5, 17, 24.5, mode="cool")
        await self.run_for(10)
        await self.seen()
        self.assertFalse(self.guard.check.confirmed)
        await self.covered_an_off(self.AUTO)

    async def test_an_off_no_read_showed_before_a_waiting_range_went_out_stays(self):
        """Seen live 2026-12-26, twice, as recorded. The unit did turn off. The cloud
        kept heat/cool for 150 seconds and then took it back."""
        sent = await self.turned_on()
        self.report(sent + 20, 17, 24.5)
        await self.run_for(110)
        await self.seen()
        self.send_gate = asyncio.Event()
        await self.send(X)
        self.report(self.t, 17, 24.5, mode="cool")
        await self.seen()
        posts, copied = len(self.posts), self.t + 2
        self.report(
            copied, 17, 25, mode="auto", power=0, realValues={"operationMode": "off"}
        )
        self.report(copied + 153, 17, 25, mode="off", power=0, updatedAt=stamp(copied))
        self.send_gate.set()
        await self.run_for(1)
        views = await self.watch(300)
        self.assertEqual(self.sent[posts:], [{**X, "operationMode": "auto"}])
        self.assertEqual([v[0] for v in views], [HVACMode.HEAT_COOL, HVACMode.OFF])

    async def test_an_off_covered_after_the_unit_took_a_turn_on_stays(self):
        await self.turned_on()
        await self.run_for(5)
        await self.seen()
        self.assertTrue(self.guard.check.confirmed)
        await self.covered_an_off(self.AUTO)

    async def test_a_second_command_before_the_unit_took_the_turn_on(self):
        """The cloud's copy says auto by then, but the unit never was."""
        await self.start_unit(17, 24.5, mode="off")
        await self.turn_on_dropped(power=1)
        await self.send(self.AUTO, preserve=())
        await self.run_for(2)
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(200)
        self.assertEqual(self.sent, [self.AUTO] * 3)

    async def test_another_mode_before_the_unit_took_the_turn_on(self):
        await self.start_unit(17, 24.5, mode="off")
        await self.turn_on_dropped(power=1)
        self.report(
            self.t,
            17,
            24.5,
            mode="heat",
            realValues={"operationMode": "off"},
            updatedAt=self.copied,
        )
        await self.send({"operationMode": "heat"})
        await self.run_for(2)
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(200)
        self.assertEqual([c["operationMode"] for c in self.sent[1:]], ["heat"] * 2)

    async def test_a_turn_on_the_cloud_drops_before_the_off_was_seen(self):
        """The unit was told off. That it is off again is not someone's doing."""
        await self.start_unit(17, 24.5)
        await self.send({"operationMode": "off"}, preserve=())
        await self.turn_on_dropped()
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(200)
        self.assertEqual(self.sent[2:], [self.AUTO])

    async def test_targets_after_a_dropped_turn_on_go_with_the_mode(self):
        await self.dropped()
        await self.run_for(20)
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        await self.send(X)
        await self.run_for(125)  # They can wait for the ones sent before them.
        self.assertEqual(self.sent[2:], [{"operationMode": "auto", **X}])

    async def test_a_turn_on_dropped_twice_shows_as_off(self):
        await self.dropped()
        with self.assertLogs(LOG, "WARNING"):
            await self.watch(200)
        self.record_off(self.t, stamp(self.t))
        await self.watch(600)
        self.assertEqual(len(self.posts), 3)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_an_off_from_elsewhere_after_a_turn_on_stays(self):
        await self.dropped()
        self.record_off(self.t + 30, stamp(self.t + 30))
        await self.watch(400)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_an_off_without_the_clouds_copy_before_it_stays(self):
        await self.dropped()
        self.guard.check.took = None  # No read saw it.
        await self.run_for(400)
        self.assertEqual(len(self.posts), 2)

    async def test_an_off_pushed_during_the_deciding_read_stays(self):
        await self.dropped()

        async def overtaken(serial):
            record = await self.get(serial)
            self.push_off()
            return record

        await self.run_for(150)
        self.api.get_device_details.side_effect = overtaken
        self.record_off(self.t, stamp(self.t))
        self.reports = [r for r in self.reports if r[1].get("updatedAt") == self.copied]
        await self.run_for(60)
        self.assertEqual(len(self.posts), 2)

    def push_off(self):
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "off", "power": 0, "updatedAt": stamp(self.t)}
        )

    async def test_an_off_seen_before_the_repair_goes_out_stops_it(self):
        await self.dropped()
        check = self.guard.check
        self.guard._repair = (check, check.generation, dict(self.AUTO))
        self.guard._timer.cancel()  # It has fired by the time a repair is due.
        self.guard._timer = None
        self.push_off()
        repair = asyncio.ensure_future(self.guard._flush())
        await self.run_for(10)
        await repair
        self.assertEqual(len(self.posts), 2)
        self.assertIsNotNone(self.guard._timer)  # Judged again.

    async def test_an_undated_off_pushed_after_a_dropped_turn_on_stays(self):
        await self.dropped()
        await self.run_for(20)
        await self.seen()
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "off", "power": 0}
        )
        await self.run_for(400)
        self.assertEqual(len(self.posts), 2)

    async def test_a_dropped_turn_on_is_not_repeated_to_a_disconnected_unit(self):
        await self.dropped()
        self.report(
            self.t + 6,
            17,
            24.5,
            mode="off",
            power=0,
            updatedAt=self.copied,
            connected=False,
        )
        await self.run_for(600)
        self.assertEqual(len(self.posts), 2)

    async def test_an_off_that_failed_stops_the_repeat_of_a_turn_on(self):
        """The unit is off, as last asked for."""
        await self.dropped()
        await self.run_for(60)
        self.send_errors = [CommandRejected(None)]
        call = await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(10)
        self.assertIsInstance(call.exception(), CommandRejected)
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        await self.run_for(300)
        self.assertEqual(len(self.posts), 2)

    async def test_a_newer_off_stops_a_repeat_whose_request_still_waits(self):
        """The request can wait for a cooldown or a new token."""
        for name in ("in the app", "from Home Assistant"):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                await self.dropped()
                await self.run_for(20)
                await self.seen()
                self.send_gate = asyncio.Event()
                await self.run_for(170)
                self.assertTrue(self.coordinator.command_queues["unit-a"].worker)
                if name == "in the app":
                    self.push_off()
                else:
                    await self.send({"operationMode": "off"}, preserve=())
                self.send_gate.set()
                await self.run_for(2)
                self.send_gate = None
                self.assertNotIn(self.AUTO, self.sent[2:])
                self.assertEqual(len(self.sent), 2 + (name != "in the app"))

    async def test_a_mode_chosen_after_the_unit_fell_out_stays(self):
        """Back in cool by itself, and later put in heat in the app."""
        sent = await self.turned_on()
        self.report(sent + 10, 17, 24.5, mode="cool")
        self.report(sent + 130, 17, 24.5, mode="heat")
        await self.watch(125)
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        await self.watch(300)
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT)
        self.assertEqual(len(self.posts), 2)

    async def waiting_repeat(self):
        """A lost range whose repeat waits for a cooldown."""
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(60, 18, 24)
        await self.run_for(170)
        self.send_gate = asyncio.Event()
        await self.run_for(15)
        self.assertTrue(self.coordinator.command_queues["unit-a"].worker)

    async def test_a_newer_target_in_the_app_is_left_out_of_a_repeat_that_waits(self):
        """The repeat is judged again at once on what the unit has: heat goes alone."""
        await self.waiting_repeat()
        self.coordinator.apply_push_update(
            "unit-a", {"spCool": 27, "updatedAt": stamp(self.t)}
        )
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [X, {"spHeat": 17.0}])

    async def test_a_repeat_no_longer_called_for_is_not_sent(self):
        for name, values in (
            ("cool in the app, on the same targets", {"operationMode": "cool"}),
            ("the unit took the range after all", dict(X)),
        ):
            with self.subTest(name):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                await self.waiting_repeat()
                self.coordinator.apply_push_update(
                    "unit-a", {**values, "updatedAt": stamp(self.t)}
                )
                self.send_gate.set()
                await self.run_for(5)
                self.send_gate = None
                self.assertEqual(self.sent, [X])
                # The repeat's own read shows why: judged at once, and over.
                self.assertIsNone(self.guard.check)
                self.assertIsNone(self.guard._timer)

    async def test_a_repeat_of_targets_never_takes_heat_cool_along(self):
        """That is for targets someone asked for. A repeat is judged again instead."""
        await self.waiting_repeat()
        self.coordinator.apply_push_update(
            "unit-a", {"spCool": 27, "updatedAt": stamp(self.t)}
        )
        self.guard.fell_out = lambda: True
        self.send_gate.set()
        await self.run_for(5)
        self.assertEqual(self.sent, [X, {"spHeat": 17.0}])  # No mode with it.

    async def test_a_fan_call_does_not_share_the_fate_of_a_repeat(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(60, 18, 24)
        await self.run_for(100)
        check = self.guard.check
        self.guard._repair = (check, check.generation, dict(X))
        call = await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(3)
        self.assertIsNone(call.exception())
        self.assertEqual(self.sent, [X, {"fanSpeed": "low"}])
        self.assertIsNotNone(self.guard._timer)

    async def test_a_refused_off_keeps_the_new_range_shown(self):
        """Before the unit has reported heat/cool or the range."""
        await self.start_unit(18, 23, mode="cool")
        self.read_error = KumoCloudConnectionError("failed")
        await self.send({"operationMode": "auto", **X})
        self.send_errors = [CommandRejected(None)]
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(8)
        self.assertEqual(self.view, (HVACMode.HEAT_COOL, 17, 25))
        self.assertFalse(self.guard.check.back)

    async def test_a_late_read_does_not_bring_the_clouds_copy_back(self):
        """A read shows the copy, but an undated off was pushed while it was out."""
        for changes in ({"operationMode": "off", "power": 0}, {"power": 0}):
            with self.subTest(changes):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                await self.dropped()
                self.reports.pop()  # The copy still stands.

                async def overtaken(serial, changes=changes):
                    record = await self.get(serial)
                    await self.run_for(0.4)
                    self.coordinator.apply_push_update("unit-a", changes)
                    return record

                await self.run_for(5)
                self.api.get_device_details.side_effect = overtaken
                await self.seen()
                self.api.get_device_details.side_effect = self.get
                self.assertIsNone(self.guard.check.took)
                await self.run_for(1)
                await self.seen()
                self.assertIsNotNone(self.guard.check.took)  # Newer than the push.

    async def test_the_clouds_copy_counts_for_the_newest_command_only(self):
        await self.dropped()
        await self.run_for(20)
        await self.seen()
        self.assertIsNotNone(self.guard.check.took)
        await self.send({"operationMode": "auto"})
        self.assertIsNone(self.guard.check.took)

    async def test_a_range_waiting_while_the_unit_falls_back_is_sent(self):
        sent = await self.turned_on()
        await self.run_for(5)
        call = await self.send(X)
        self.assertFalse(call.done())  # Held.
        self.report(sent + 10, 17, 24.5, mode="cool")
        self.assertEqual(await self.watch(120), [(HVACMode.HEAT_COOL, 17, 25)])
        self.assertEqual(self.sent[2:], [{**X, "operationMode": "auto"}])
        self.assertTrue(call.done() and not call.exception())

    async def test_the_clouds_copy_is_not_taken_from_a_push(self):
        await self.dropped()
        check = self.guard.check
        took = check.took
        self.assertEqual(took, datetime.fromisoformat(self.copied))
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "auto", "updatedAt": stamp(self.t)}
        )
        self.assertEqual(check.took, took)


class DroppedModeTests(VirtualCloudCase):
    """Any mode command can be dropped, with no heat/cool one near.

    Modeled on the turn-on recorded 2026-12-22. The cloud kept it for 150 seconds and
    then took it back, with updatedAt still the one of its copy.
    """

    resend_undone = True  # These cases test repairs; the default is off.

    async def start_in(self, mode):
        self.t, self.reports, self.posts = 0.0, [], []
        self.coordinator.command_queues.clear()
        self.coordinator.cached_commands.clear()
        await self.start_unit(18, 24, mode="cool" if mode == "off" else mode)
        if mode == "off":
            self.report(0.5, 18, 24, mode="off", power=0)
            await self.seen()

    async def drop(self, was, call, after=150, real=None):
        """Send a call the unit never gets, and have the cloud take it back."""
        old = {"mode": was, "power": 0 if was == "off" else 1}
        updated = self.coordinator.devices["unit-a"]["updatedAt"]
        if "off" in (was, call["operationMode"]):
            updated = stamp(self.t + 0.1)
        copy = {"spHeat": 18, "spCool": 24, **call}
        now = self.t + 0.1
        self.report(
            now,
            copy["spHeat"],
            copy["spCool"],
            mode=call["operationMode"],
            power=0 if "off" in (was, call["operationMode"]) else 1,
            realValues={"operationMode": was} if real is None else real,
            updatedAt=updated,
        )
        if after:
            self.report(now + after, 18, 24, **old, updatedAt=updated)
        await self.send(call, preserve=())
        self.t = round(self.t, 1)

    async def test_any_dropped_mode_is_sent_again_once_and_stays_shown(self):
        for was, call, view in (
            ("cool", {"operationMode": "off"}, (HVACMode.OFF, 18, 24)),
            (
                "off",
                {"operationMode": "cool", "spCool": 22},
                (HVACMode.COOL, 18, 22),
            ),
            (
                "cool",
                {"operationMode": "heat", "spHeat": 20},
                (HVACMode.HEAT, 20, 24),
            ),
            ("cool", {"operationMode": "dry"}, (HVACMode.DRY, 18, 24)),
        ):
            with self.subTest(call=call):
                await self.start_in(was)
                await self.drop(was, call)
                self.assertEqual(await self.watch(155), [view])
                with self.assertLogs(LOG, "WARNING"):
                    await self.run_for(15)
                self.assertEqual(self.sent, [call, call])
                self.assertIsNone(self.guard.check)

    async def test_a_copy_that_names_no_older_mode_counts_too(self):
        off = {"operationMode": "off"}
        await self.start_in("cool")
        await self.drop("cool", off, real={})
        with self.assertLogs(LOG, "WARNING"):
            self.assertEqual(await self.watch(170), [(HVACMode.OFF, 18, 24)])
        self.assertEqual(self.sent, [off, off])

    async def test_a_mode_the_unit_took_is_never_sent_again(self):
        for name, mode, more in (
            ("turned on again on the same targets", "cool", {}),
            ("heat", "heat", {}),
            ("heat/cool", "autoCool", {}),
            ("still off", "off", {"power": 0}),
        ):
            with self.subTest(name):
                await self.start_in("cool")
                await self.drop("cool", {"operationMode": "off"}, after=None)
                self.report(self.t + 3, 18, 24, mode="off", power=0)
                self.report(self.t + 60, 18, 24, mode=mode, **more)
                await self.watch(400)
                self.assertEqual(len(self.posts), 1)
                self.assertEqual(self.guard.state()["operationMode"], mode)
                self.assertIsNone(self.guard.check)

    async def test_heat_cool_dropped_by_a_unit_in_cool_is_sent_again(self):
        await self.start_in("cool")
        await self.drop("cool", {"operationMode": "auto", **X})
        self.assertEqual(await self.watch(175), [(HVACMode.HEAT_COOL, 17, 25)])
        await self.run_for(15)
        self.assertEqual(self.sent, [{"operationMode": "auto", **X}] * 2)

    async def test_heat_cool_dropped_with_targets_set_elsewhere_goes_again_alone(self):
        """The targets the unit has now are someone's: heat/cool goes again without
        any, and must fit them."""
        await self.start_in("cool")
        updated = self.coordinator.devices["unit-a"]["updatedAt"]
        back = self.t + 150.1
        await self.drop("cool", {"operationMode": "auto", **X}, after=None)
        self.report(back, 19, 23, mode="cool", updatedAt=updated)
        await self.watch(175)
        await self.run_for(15)
        self.assertEqual(
            self.sent, [{"operationMode": "auto", **X}, {"operationMode": "auto"}]
        )

    async def test_a_command_the_cloud_still_holds_is_read_after_it_gave_up(self):
        """An off 100 seconds after a range is first read after 30 seconds."""
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        await self.run_for(100)
        await self.seen()
        at = self.t + 0.1
        self.report(
            at,
            17,
            25,
            mode="off",
            power=0,
            realValues={"operationMode": "autoCool"},
            updatedAt=stamp(at),
        )
        self.report(at + 151, 17, 25, updatedAt=stamp(at))
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(175)
        self.assertEqual([c["operationMode"] for c in self.sent[1:]], ["off", "off"])

    async def test_a_running_mode_the_cloud_still_holds_is_read_late_enough(self):
        """Unlike an off it leaves updatedAt alone, so its copy looks like an old record."""
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        await self.run_for(107)
        await self.seen()
        at = self.t + 0.1
        self.report(
            at,
            17,
            25,
            mode="cool",
            realValues={"operationMode": "autoCool"},
            updatedAt=stamp(5),
        )
        self.report(at + 151, 17, 25, updatedAt=stamp(5))
        await self.send({"operationMode": "cool"}, preserve=())
        await self.watch(175)
        self.assertEqual([c["operationMode"] for c in self.sent[1:]], ["cool", "cool"])

    async def test_a_plain_mode_is_read_once(self):
        await self.start_in("cool")
        await self.send({"operationMode": "off"}, preserve=())
        self.report(self.t + 3, 18, 24, mode="off", power=0)
        await self.run_for(10)
        self.reads.clear()
        await self.run_for(400)
        self.assertEqual(len(self.reads), 1)

    async def test_a_running_mode_chosen_after_the_unit_reported_ours_stays(self):
        """Heat, taken. Then cool in the app, whose copy leaves updatedAt alone."""
        await self.start_in("cool")
        await self.send({"operationMode": "heat"}, preserve=())
        taken = self.t + 3
        self.report(taken, 18, 24, mode="heat")
        self.report(taken + 20, 18, 24, mode="cool", updatedAt=stamp(taken))
        await self.watch(300)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)

    async def test_a_copy_after_the_units_report_is_someone_elses(self):
        """Off, taken. On again in the app, and off again there, which is dropped."""
        await self.start_in("cool")
        await self.send({"operationMode": "off"}, preserve=())
        now = self.t
        self.report(now + 3, 18, 24, mode="off", power=0)
        self.report(now + 20, 18, 24, mode="cool")
        self.report(
            now + 30,
            18,
            24,
            mode="off",
            power=0,
            realValues={"operationMode": "cool"},
        )
        self.report(now + 150, 18, 24, mode="cool", updatedAt=stamp(now + 30))
        await self.watch(400)
        self.assertEqual(len(self.posts), 1)

    async def test_a_mode_the_cloud_drops_late_is_still_found(self):
        await self.start_in("cool")
        await self.drop("cool", {"operationMode": "off"}, after=200)
        await self.run_for(300)
        self.assertEqual(self.sent, [{"operationMode": "off"}] * 2)

    async def test_a_target_set_back_in_the_app_shows_at_once(self):
        await self.start_in("heat")
        await self.send({"operationMode": "cool", "spCool": 22}, preserve=())
        self.report(self.t + 2, 18, 22, mode="cool")
        self.report(self.t + 60, 18, 24, mode="cool")
        await self.watch(65)
        self.assertEqual(self.view, (HVACMode.COOL, 18, 24))
        self.assertEqual(self.device.command_data["spCool"], 24)
        await self.watch(300)
        self.assertEqual(len(self.posts), 1)

    async def test_a_range_after_the_app_chose_heat_cool_gets_its_own_check(self):
        await self.start_in("off")
        await self.send({"operationMode": "cool"}, preserve=())
        self.report(self.t + 2, 18, 24, mode="cool")
        self.report(self.t + 40, 18, 24)
        await self.watch(45)
        await self.send(X)
        self.assertIsNone(self.guard.check.mode)
        self.assertEqual(self.guard.check.target, X)

    async def test_turn_on_after_a_plain_off_is_not_taken_for_an_undone_one(self):
        await self.start_in("cool")
        await self.send({"operationMode": "off"}, preserve=())
        self.assertTrue(self.guard.check.copy_only)
        self.assertFalse(self.device.meant_off)


class ReplacedInTheAppTests(VirtualCloudCase):
    """The app changed a target, and a Home Assistant change replaced it."""

    resend_undone = True  # These cases test repairs; the default is off.

    async def from_the_app(self, cool):
        await self.start_unit(17, 22)
        await self.send(X)
        self.report(5, 17, 25)
        await self.run_for(30)
        self.report(self.t, 17, cool)
        await self.seen()

    async def test_the_apps_target_coming_back_is_undone(self):
        """Recorded 2026-12-22: 10 to 24 seconds later the unit was back on it."""
        await self.from_the_app(28)
        await self.send(X)
        await self.run_for(100)  # It had to wait.
        sent = self.posts[-1][0]
        self.assertEqual(self.sent, [X, X])
        self.report(sent + 3, 17, 25)
        self.report(sent + 24, 17, 28)
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(200)
        self.assertEqual(self.sent, [X, X, X])
        self.assertEqual(views, [(HVACMode.HEAT_COOL, 17, 25)])

    async def test_the_apps_target_a_call_kept_is_followed_from_there(self):
        await self.from_the_app(28)
        await self.send({"operationMode": "auto"})
        await self.run_for(100)  # It had to wait.
        kept = {"spHeat": 17, "spCool": 28}
        self.assertEqual(self.sent, [X, kept])
        sent = self.posts[-1][0]
        self.report(sent + 3, 17, 28)
        self.report(sent + 24, 17, 25)
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(200)
        self.assertEqual(self.sent[-1], kept)
        self.assertEqual(views, [(HVACMode.HEAT_COOL, 17, 28)])

    async def test_the_apps_target_a_call_kept_is_not_undone(self):
        await self.from_the_app(28)
        await self.send({"operationMode": "auto"})
        self.report(self.t + 3, 17, 28)
        await self.watch(400)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.shown, (17, 28))
