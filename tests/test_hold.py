"""Heat/cool setpoints wait for the ones sent just before them."""

import asyncio
import json
import unittest
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

from helpers import detail
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import ServiceValidationError
from virtual_cloud import WALL, VirtualCloudCase, stamp

from custom_components.kumo_cloud import hold as hold_rule
from custom_components.kumo_cloud.api import (
    CommandRejected,
    KumoCloudAuthError,
    KumoCloudConnectionError,
)
from custom_components.kumo_cloud.diagnostics import _observations
from custom_components.kumo_cloud.hold import (
    CAPPED,
    CAPPED_OFF,
    DETECTOR,
    CloudClock,
    Hold,
)

X = {"spHeat": 17, "spCool": 25}
Y = {"spHeat": 15.5, "spCool": 26.5}
Z = {"spHeat": 16, "spCool": 26}
LOG = "custom_components.kumo_cloud.heat_cool"


def new_hold(**overrides):
    values = {
        "target": {"spHeat": 17.0, "spCool": 25.0},
        "sent": 100.0,
        "sent_cloud": WALL,
        "newest": datetime.fromtimestamp(WALL - 60, UTC),
    }
    return Hold(**{**values, **overrides})


def feed(hold, dated, heat=17, cool=25, read=None, **record):
    """A read whose report is dated `dated` seconds after the send."""
    raw = detail(
        **{
            "operationMode": "autoCool",
            "spHeat": heat,
            "spCool": cool,
            "realValues": {},
            **record,
        }
    )
    return hold.feed(
        raw,
        datetime.fromtimestamp(WALL + dated, UTC),
        WALL + (dated if read is None else read),
    )


class RuleTests(unittest.TestCase):
    def test_a_late_report_on_target_releases_and_an_echo_does_not(self):
        hold = new_hold()
        self.assertEqual(feed(hold, 4), "echo")
        self.assertIsNone(hold.decide(105))
        self.assertEqual(feed(hold, 30), "match")
        self.assertEqual(hold.decide(130), DETECTOR)

    def test_the_line_between_echo_and_match(self):
        self.assertEqual(feed(new_hold(), 15.0), "echo")
        self.assertEqual(feed(new_hold(), 15.5), "match")

    def test_silence_ends_at_the_cap(self):
        hold = new_hold()
        self.assertIsNone(hold.decide(209.9))
        self.assertEqual(hold.decide(210), CAPPED)

    def test_off_target_waits_for_the_later_cap(self):
        hold = new_hold()
        self.assertEqual(feed(hold, 20, 18, 24), "off target")
        self.assertIsNone(hold.decide(219.9))
        self.assertEqual(hold.decide(220), CAPPED_OFF)

    def test_the_newest_report_counts(self):
        hold = new_hold()
        feed(hold, 20, 17, 24)
        self.assertEqual(feed(hold, 25), "match")
        self.assertEqual(feed(hold, 30, 17, 24), "off target")
        self.assertIsNone(hold.decide(131))

    def test_other_values_under_an_old_stamp_are_ignored(self):
        hold = new_hold()
        self.assertEqual(feed(hold, -60), "no news")
        feed(hold, 20)
        self.assertEqual(feed(hold, 20, 18, 24), "no news")
        self.assertTrue(hold.matched)

    def test_the_first_record_is_the_baseline_when_none_was_known(self):
        hold = new_hold(newest=None)
        self.assertEqual(feed(hold, 600, read=30), "ahead of the read")
        self.assertEqual(feed(hold, 30), "baseline")
        self.assertFalse(hold.matched)
        self.assertEqual(feed(hold, 35), "match")

    def test_records_that_confirm_nothing(self):
        for record, what in (
            ({"realValues": {"spCool": 24}}, "still pending"),
            ({"connected": False}, "unusable"),
            ({"power": 0}, "unusable"),
            ({"operationMode": "auto"}, "unusable"),
            ({"operationMode": "cool"}, "unusable"),
        ):
            with self.subTest(record=record):
                hold = new_hold()
                self.assertEqual(feed(hold, 30, **record), what)
                self.assertIsNone(hold.decide(135))

    def test_an_unknown_clock_never_matches(self):
        hold = new_hold(sent_cloud=None)
        self.assertEqual(feed(hold, 30), "no clock")
        self.assertIsNone(hold.decide(140))
        self.assertEqual(hold.decide(210), CAPPED)

    def test_an_unknown_setpoint_never_matches(self):
        self.assertEqual(feed(new_hold(target={"spHeat": 17.0}), 30), "off target")

    def test_an_old_setpoint_does_not_stay_old_for_good(self):
        first = new_hold(sent=0.0)
        first.add_stale({"spCool": 24})
        second = new_hold(sent=150.0, target={"spHeat": 17.0, "spCool": 26.0})
        second.follow(first)
        for now, shows in ((160, 26), (190, 24)):
            record = {
                "spHeat": 17,
                "spCool": 24,
                "operationMode": "autoCool",
                "power": 1,
            }
            second.overlay(record, set(), now)
            self.assertEqual(record["spCool"], shows)

    def test_an_uncertain_command_is_never_copied(self):
        """The last command known to be accepted corrects a late report."""
        accepted = new_hold(sent=0.0)
        accepted.add_stale({"spCool": 24})
        lost = new_hold(
            sent=10.0, target={"spHeat": 17.0, "spCool": 28.0}, uncertain=True
        )
        lost.follow(accepted)
        record = {"spHeat": 17, "spCool": 24, "operationMode": "autoCool", "power": 1}
        lost.overlay(record, set(), 60)
        self.assertEqual(record["spCool"], 25)


class ClockTests(unittest.TestCase):
    def note(self, clock, offset, took=0.2):
        header = format_datetime(
            datetime.fromtimestamp(int(WALL + offset), UTC), usegmt=True
        )
        with patch.object(hold_rule.time, "time", return_value=WALL):
            clock.note({"Date": header}, WALL - took)
            return clock.now()

    def test_the_offset_needs_three_quick_samples(self):
        clock = CloudClock()
        self.assertIsNone(self.note(clock, 100))
        self.assertIsNone(self.note(clock, 100, took=5))
        self.assertIsNone(self.note(clock, 100))
        self.assertAlmostEqual(self.note(clock, 100), WALL + 100, delta=1)

    def test_a_clock_that_was_set_starts_over(self):
        clock = CloudClock()
        for _ in range(4):
            self.note(clock, 0)
        self.assertIsNone(self.note(clock, 60))

    def test_a_missing_or_malformed_header_is_ignored(self):
        clock = CloudClock()
        clock.note({}, WALL)
        clock.note({"Date": "soon"}, WALL)
        self.assertIsNone(clock.now())


class HoldTests(VirtualCloudCase):
    resend_undone = True  # These cases test repairs; the default is off.

    async def pair(self, second=Y, **unit):
        """X, then a second command 10 s later. Returns that one's call."""
        await self.start_unit(**unit)
        first = await self.send(X)
        self.report(5, 17, 25)
        await self.run_for(9.6)
        self.assertTrue(first.done())
        self.assertIsNone(first.exception())
        return await self.send(second)

    async def test_a_different_second_command_waits_and_so_does_its_call(self):
        """It shows at once. The call returns when the cloud takes it."""
        call = await self.pair()
        self.assertFalse(call.done())
        self.assertEqual(self.sent, [X])
        self.assertEqual(self.shown, (15.5, 26.5))
        self.assertEqual(self.coordinator.cached_commands, {})
        await self.run_for(60)
        self.assertEqual(self.sent, [X])
        self.assertFalse(call.done())
        await self.run_for(60)
        self.assertEqual(self.sent, [X, Y])
        self.assertTrue(call.done())
        self.assertIsNone(call.exception())

    async def test_it_goes_out_right_after_the_confirming_report(self):
        await self.pair()
        self.report(40, 17, 24)  # The late application, in two steps.
        self.report(45, 17, 25)
        await self.run_for(60)
        self.assertEqual(self.sent, [X, Y])
        self.assertTrue(45 < self.posts[1][0] <= 51, self.posts)

    async def test_without_a_report_it_goes_out_at_the_cap(self):
        await self.pair()
        await self.run_for(130)
        self.assertEqual(self.sent, [X, Y])
        self.assertTrue(110 <= self.posts[1][0] - self.posts[0][0] <= 111, self.posts)

    async def test_off_target_it_goes_out_at_the_later_cap(self):
        await self.pair()
        self.report(50, 18, 24)
        await self.run_for(130)
        self.assertTrue(120 <= self.posts[1][0] - self.posts[0][0] <= 121, self.posts)

    async def test_a_push_never_ends_the_wait(self):
        await self.pair()
        self.read_error = KumoCloudConnectionError("timeout")
        await self.run_for(30)
        self.coordinator.apply_push_update(
            "unit-a", {**X, "operationMode": "autoCool", "updatedAt": stamp(self.t)}
        )
        await self.run_for(30)
        self.assertEqual(self.sent, [X])

    async def test_reads_start_after_twenty_seconds_and_end_with_the_wait(self):
        await self.pair()
        self.reads.clear()
        await self.run_for(97)
        during = list(self.reads)
        self.assertGreaterEqual(during[0] - self.posts[0][0], hold_rule.READ_FROM)
        self.assertTrue(
            all(4.8 <= b - a <= 5.6 for a, b in zip(during, during[1:])), during
        )
        self.assertLessEqual(len(during), 21)
        await self.run_for(43)
        # At most the last one, and the readback of Y.
        self.assertLessEqual(len(self.reads) - len(during), 3)

    async def test_no_reads_without_a_waiting_command(self):
        await self.start_unit()
        await self.send(X)
        self.reads.clear()
        await self.run_for(100)
        self.assertEqual(len(self.reads), 1)  # The readback.

    async def test_a_slider_drag_sends_the_first_and_the_last(self):
        await self.start_unit()
        first, between, last = [await self.send(X), await self.send(Z), await self.send(Y)]
        await self.run_for(130)
        self.assertEqual(self.sent, [X, Y])
        self.assertTrue(first.done() and last.done())
        self.assertIsNone(first.exception())
        self.assertIsNone(last.exception())
        # Never sent: Y replaced it while it waited.
        self.assertIsInstance(between.exception(), ServiceValidationError)

    async def test_back_to_the_values_sent_needs_no_wait(self):
        await self.pair()
        await self.send(X)
        await self.run_for(150)
        self.assertEqual(self.sent, [X, X])

    async def test_after_the_cap_a_command_goes_out_at_once(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(121)
        await self.send(Y)
        self.assertEqual(self.sent, [X, Y])

    async def test_off_goes_out_at_once_with_the_waiting_setpoints(self):
        await self.pair()
        await self.send({"operationMode": "off"}, preserve=())
        self.assertEqual(self.sent, [X, {**Y, "operationMode": "off"}])
        self.assertIsNone(self.guard.hold)
        await self.run_for(150)
        self.assertEqual(len(self.posts), 2)

    async def test_cool_goes_out_at_once_and_its_setpoint_wins(self):
        await self.pair()
        await self.send({"operationMode": "cool", "spCool": 23})
        self.assertEqual(
            self.sent[1], {"spHeat": 15.5, "spCool": 23, "operationMode": "cool"}
        )
        await self.run_for(150)
        self.assertEqual(len(self.posts), 2)

    async def test_an_off_queued_behind_a_release_goes_out_with_it(self):
        """The wait ends while a fan command keeps the queue busy, then off comes."""
        await self.pair()
        self.report(30, 17, 25)
        await self.run_for(18.6)
        await self.send({"fanSpeed": "low"}, preserve=())
        self.guard.hold = None
        await self.run_for(3)
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(10)
        self.assertEqual(
            self.sent, [X, {"fanSpeed": "low"}, {**Y, "operationMode": "off"}]
        )

    async def test_no_wait_outside_heat_cool(self):
        await self.start_unit(mode="cool")
        await self.send({"spCool": 25})
        await self.run_for(6)
        await self.send({"spCool": 26})
        self.assertEqual([c["spCool"] for c in self.sent], [25, 26])

    async def test_the_return_to_auto_goes_at_once_and_the_next_setpoints_wait(self):
        """A scheduler's pattern: the mode, then the setpoints seconds later."""
        await self.start_unit(17, 25, mode="cool")
        await self.send({"operationMode": "auto"})
        self.assertEqual(self.sent, [{"operationMode": "auto", **X}])
        self.report(5, 17, 25)
        await self.run_for(6)
        await self.send(Y)
        await self.run_for(5)
        self.assertEqual(len(self.posts), 1)
        self.report(35, 17, 25)
        await self.run_for(35)
        self.assertEqual(self.sent[1], Y)

    async def test_naming_the_mode_it_is_in_does_not_skip_the_wait(self):
        """Automations often send heat_cool along with every range."""
        await self.start_unit()
        await self.send({"operationMode": "auto", **X})
        await self.run_for(6)
        call = await self.send({"operationMode": "auto", **Y})
        self.assertFalse(call.done())
        self.assertEqual(self.guard.waiting, Y)
        again = await self.send({"operationMode": "auto"})
        self.assertFalse(again.done())
        self.report(30, 17, 25)
        await self.run_for(40)
        self.assertEqual(self.sent, [{"operationMode": "auto", **X}, Y])
        # Both went out with that request: the mode they named is the one it is in.
        self.assertIsNone(call.exception())
        self.assertIsNone(again.exception())

    async def test_a_fan_command_goes_past_and_restarts_the_wait_once(self):
        await self.pair()
        for speed in ("low", "quiet", "low", "quiet", "low"):
            await self.send({"fanSpeed": speed}, preserve=())
            await self.run_for(40)
        self.assertEqual(self.sent[1], {"fanSpeed": "low"})
        sent = [at for at, commands in self.posts if "spHeat" in commands]
        self.assertEqual(len(sent), 2)
        self.assertTrue(120 < sent[1] - sent[0] < 131, sent)

    async def test_a_kept_setpoint_is_not_a_late_reports(self):
        """Back from cool with 17/25, then heat to 16 waits. A late report shows the
        old heat/cool 24.5, but the request keeps 25, which nobody changed."""
        await self.start_unit(17.5, 24.5)
        await self.send({"operationMode": "cool", **X})
        self.report(4, 17, 25, mode="cool")
        await self.run_for(20)
        await self.send({"operationMode": "auto"})
        self.report(24, 17, 25)
        await self.run_for(8)
        await self.send({"spHeat": 16})
        self.report(50, 17, 24.5)
        await self.run_for(130)
        self.assertEqual(self.sent[-1], {"spHeat": 16, "spCool": 25})

    async def test_a_kept_setpoint_changed_in_the_app_stays(self):
        await self.pair(second={"spHeat": 16})
        self.report(30, 17, 27)
        await self.run_for(130)
        self.assertEqual(self.sent[1], {"spHeat": 16, "spCool": 27})

    async def test_a_release_goes_by_the_command_sent_last(self):
        await self.pair()
        self.report(40, 17, 25)
        await self.run_for(35)
        self.assertEqual(self.sent, [X, Y])
        sent = self.posts[1][0]
        await self.send(Z)
        self.report(sent + 6, 15.5, 26.5)
        await self.run_for(40)
        self.assertEqual(len(self.posts), 2)
        self.report(sent + 50, 15.5, 26.5)
        await self.run_for(20)
        self.assertEqual(self.sent[2], Z)

    async def test_a_failed_read_leaves_it_to_the_cap(self):
        await self.pair()
        self.reads.clear()
        self.read_error = KumoCloudConnectionError("timeout")
        self.report(40, 17, 25)
        await self.run_for(130)
        self.assertEqual(len([t for t in self.reads if t < self.posts[1][0]]), 1)
        self.assertTrue(110 <= self.posts[1][0] - self.posts[0][0] <= 111)

    async def test_a_stuck_read_does_not_move_the_cap(self):
        await self.pair()
        self.api.get_device_details.side_effect = self.hang
        await self.run_for(130)
        self.assertTrue(110 <= self.posts[1][0] - self.posts[0][0] <= 111, self.posts)

    async def test_an_unknown_cloud_clock_leaves_it_to_the_cap(self):
        self.api.clock.now = lambda: None
        await self.pair()
        self.report(40, 17, 25)
        await self.run_for(130)
        self.assertTrue(110 <= self.posts[1][0] - self.posts[0][0] <= 111, self.posts)

    async def test_a_newer_push_keeps_an_older_read_from_releasing(self):
        await self.pair()
        self.report(30, 17, 25)

        async def overtaken(serial):
            record = await self.get(serial)
            if record["updatedAt"] == stamp(30):
                self.coordinator.apply_push_update(
                    "unit-a", {"spCool": 24, "updatedAt": stamp(31)}
                )
            return record

        self.api.get_device_details.side_effect = overtaken
        await self.run_for(40)
        self.assertEqual(self.sent, [X])

    async def test_a_poll_during_a_read_does_not_cost_the_match(self):
        await self.pair()
        self.report(30, 17, 25)

        async def overlapped(serial):
            record = await self.get(serial)
            self.coordinator.next_device_revision(serial)
            return record

        self.api.get_device_details.side_effect = overlapped
        await self.run_for(30)
        self.assertEqual(self.sent, [X, Y])

    async def test_a_late_refusal_is_logged_without_details_and_undone(self):
        await self.pair()
        self.send_errors = [CommandRejected({"error": "private text"})]
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(130)
        text = "\n".join(logs.output)
        self.assertIn("were not sent (CommandRejected)", text)
        self.assertNotIn("private text", text)
        self.assertNotIn("unit-a", text)
        self.assertEqual(self.sent, [X])
        self.assertEqual(self.shown, (17, 25))
        self.assertFalse(self.guard.waiting)

    async def test_a_timed_out_release_is_not_sent_again(self):
        await self.pair()
        self.send_errors = [KumoCloudConnectionError("Request timeout")]
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(130)
        self.assertIsNone(self.guard.check)
        await self.run_for(400)
        self.assertEqual(self.sent, [X])

    async def test_a_command_that_may_have_arrived_is_waited_for_too(self):
        await self.start_unit()
        self.send_errors = [KumoCloudConnectionError("Request timeout")]
        call = await self.send(X)
        self.assertIsInstance(call.exception(), KumoCloudConnectionError)
        await self.run_for(8)
        await self.send(Y)
        self.assertEqual(self.sent, [])
        await self.run_for(130)
        self.assertEqual(self.sent, [Y])

    async def test_a_rejected_command_is_not_waited_for(self):
        await self.start_unit()
        self.send_errors = [CommandRejected({})]
        await self.send(X)
        await self.run_for(8)
        await self.send(Y)
        self.assertEqual(self.sent, [Y])

    async def test_a_mode_set_in_the_app_ends_the_wait(self):
        await self.pair()
        self.report(30, 17, 23, mode="cool")
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.run_for(130)
        self.assertIn("no longer in heat/cool", logs.output[0])
        self.assertEqual(self.sent, [X])
        self.assertEqual(self.shown, (17, 23))

    async def test_a_fan_command_does_not_take_what_waits_into_cool(self):
        await self.pair()
        self.coordinator.apply_push_update(
            "unit-a",
            {"operationMode": "cool", "spCool": 23, "updatedAt": stamp(self.t)},
        )
        self.report(self.t, 17, 23, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            await self.send({"fanSpeed": "low"}, preserve=())
            await self.run_for(130)
        self.assertEqual(self.sent, [X, {"fanSpeed": "low"}])

    async def test_unload_during_a_wait_sends_nothing(self):
        await self.pair()
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.coordinator.async_shutdown()
        self.assertIn("unloaded", logs.output[0])
        guard = self.guard
        await self.run_for(130)
        self.assertEqual(self.sent, [X])
        self.assertFalse(guard._tasks)
        self.assertIsNone(guard._timer)

    async def test_a_unit_that_left_the_site_during_a_wait(self):
        await self.pair()
        guard = self.guard
        self.api.get_zones.side_effect = lambda _: []
        with self.assertLogs(LOG, "WARNING") as logs:
            await self.coordinator.async_refresh()
        self.assertIn("left the site", logs.output[0])
        await self.run_for(130)
        self.assertEqual(self.sent, [X])
        self.assertNotIn("unit-a", self.coordinator.guards)
        self.assertFalse(guard._tasks)

    async def test_a_unit_that_left_with_its_request_out_leaves_nothing(self):
        await self.start_unit()
        gate = asyncio.Event()

        async def slow(*_):
            await gate.wait()
            return {}

        self.api.send_command.side_effect = slow
        await self.send({"operationMode": "auto", **Y})
        guard = self.guard
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        gate.set()
        await self.run_for(3)
        self.assertIsNone(guard.hold)
        self.assertIsNone(guard.check)
        self.assertEqual(self.coordinator.guards, {})

    async def test_a_wait_that_breaks_does_not_keep_showing_its_values(self):
        await self.pair()
        with (
            patch.object(self.guard, "_hold_read", side_effect=RuntimeError("boom")),
            self.assertLogs(LOG, "WARNING"),
        ):
            await self.run_for(30)
        self.assertEqual(self.shown, (17, 25))
        self.assertIsNone(self.guard._hold_task)

    async def test_waiting_setpoints_are_validated_before_the_call_returns(self):
        await self.pair()
        for commands in ({"spHeat": 26, "spCool": 25}, {"spHeat": 27}, {"spCool": 40}):
            with self.subTest(commands=commands):
                call = await self.send(commands)
                self.assertIsInstance(call.exception(), ServiceValidationError)
        self.assertEqual(self.guard.waiting, Y)

    async def test_the_entity_shows_what_waits_and_turns_off_at_once(self):
        await self.start_unit()
        # The entity uses Fahrenheit here.
        first = asyncio.ensure_future(
            self.entity.async_set_temperature(target_temp_low=62, target_temp_high=77)
        )
        await self.run_for(8)
        await first
        waiting = asyncio.ensure_future(
            self.entity.async_set_temperature(target_temp_low=60, target_temp_high=80)
        )
        await self.run_for(0.2)
        self.assertFalse(waiting.done())  # Until the cloud takes it.
        self.assertEqual(self.entity.target_temperature_low, 60)
        self.assertEqual(self.entity.target_temperature_high, 80)
        self.assertEqual(len(self.posts), 1)
        off = asyncio.ensure_future(self.entity.async_turn_off())
        await self.run_for(0.4)
        self.assertEqual(self.sent[1]["operationMode"], "off")
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        await self.run_for(2)
        await off
        await waiting  # It went out with the off.

    async def test_diagnostics_describe_the_wait(self):
        await self.pair()
        described = _observations(self.coordinator, "unit-a")["heat_cool"]
        self.assertEqual(
            described["last_sent"]["target"], {"spHeat": 17.0, "spCool": 25.0}
        )
        self.assertEqual(described["waiting"], Y)
        json.dumps(described)


class RecordedPairTests(VirtualCloudCase):
    """Report sequences recorded from three units, with commands seconds apart.

    Each pair has the setpoints before, X, Y and the reports between them as
    [seconds after X, heat, cool, mode, realValues].
    """

    resend_undone = True  # These cases test repairs; the default is off.

    step = 0.5

    async def test_recorded_pairs(self):
        pairs = json.loads((Path(__file__).parent / "hold_pairs.json").read_text())
        for number, pair in enumerate(pairs):
            with self.subTest(pair=number):
                await self.replay(pair)
                self.assertFalse(self.guard.waiting and pair["gap"] >= 125)
            for guard in self.coordinator.guards.values():
                with patch(f"{LOG}._LOGGER"):
                    guard.close("the next pair")
            self.coordinator.cached_commands.clear()
            await self.run_for(6)
            self.t = round(self.t)
            self.reports.clear()
            self.posts.clear()

    async def replay(self, pair):
        heat, cool, mode = pair["before"]
        begin = self.t
        self.coordinator.devices.clear()
        self.coordinator.guards.clear()
        self.coordinator._field_stamps.clear()
        self.report(begin - 30, heat, cool, mode)
        await self.coordinator.async_refresh_device("unit-a")
        await self.send(pair["x"], preserve=())
        sent = self.posts[0][0]
        for at, heat, cool, mode, real in pair["reports"]:
            self.report(round(sent + at, 1), heat, cool, mode, realValues=real)
        await self.run_for(9.6)
        call = await self.send(pair["y"], preserve=())
        self.assertFalse(call.done() and call.exception())  # Held, or sent.
        gap = pair["gap"]
        await self.run_for(min(gap, 125) + 8 - 10)
        target = (pair["x"]["spHeat"], pair["x"]["spCool"])
        out = [at - sent for at, _ in self.posts[1:]]
        if out:  # The call returned when the cloud took it.
            self.assertTrue(call.done())
            self.assertIsNone(call.exception())
        if pair["arm"] == "ctl20":
            # Sent after 20 s regardless. The rule would still be waiting.
            self.assertTrue(not out or out[0] > gap, out)
            return
        self.assertLessEqual(len(out), 1)
        if pair["arm"] == "smart":
            matches = [
                r[0]
                for r in pair["reports"]
                if r[0] >= 15.5 and (r[1], r[2]) == target and not r[4]
            ]
            earliest = min(matches) if matches else 110
            self.assertTrue(out and earliest <= out[0] <= gap + 6, (out, gap))
            self.assertEqual(pair["release"] == "detector", out[0] < 109.9)
        for at in out:
            late = [r for r in pair["reports"] if r[0] > at and (r[1], r[2]) != target]
            self.assertFalse(late)


class QueueOrderTests(VirtualCloudCase):
    """Setpoints that must wait, called while others are still in the queue."""

    resend_undone = True  # These cases test repairs; the default is off.

    async def test_a_newer_range_is_not_lost_behind_the_last_one_repeated(self):
        await self.start_unit()
        await self.send(X)
        await self.send(X)
        call = await self.send(Y)
        await self.run_for(140)
        self.assertTrue(call.done() and not call.exception())
        self.assertEqual(self.sent[-1], Y)
        self.assertEqual(self.shown, (15.5, 26.5))

    async def test_a_new_target_does_not_go_out_early_with_a_repeated_one(self):
        await self.start_unit()
        await self.send(X)
        await self.send({"spHeat": 17})
        await self.send({"spCool": 27})
        await self.run_for(20)
        self.assertEqual(self.sent, [X])
        await self.run_for(120)
        self.assertEqual(self.sent[1:], [{"spHeat": 17, "spCool": 27}])

    async def test_a_target_set_back_goes_with_the_one_that_waits(self):
        """The app moves heat; one call sets it back and the next sets cool."""
        await self.start_unit()
        await self.send(X)
        self.report(2, 19, 25)
        await self.run_for(1.6)
        await self.seen()
        await self.send({"spHeat": 17})
        await self.send({"spCool": 27})
        await self.run_for(140)
        self.assertEqual(self.sent, [X, {"spHeat": 17, "spCool": 27}])

    async def test_a_range_behind_a_queued_off_does_not_pass_it(self):
        await self.start_unit()
        await self.send(X)
        await self.send({"operationMode": "off"}, preserve=())
        await self.send({"operationMode": "auto", **Y})
        await self.run_for(20)
        self.assertEqual(
            self.sent, [X, {"operationMode": "off"}, {"operationMode": "auto", **Y}]
        )

    async def test_targets_a_waiting_call_only_kept_follow_the_app(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        await self.run_for(30)
        self.report(self.t, 17, 28)
        await self.seen()
        await self.send({"operationMode": "auto"})
        await self.run_for(10)
        self.report(self.t, 17, 29)
        await self.seen()
        self.assertEqual(self.shown, (17, 29))
        await self.run_for(130)
        self.assertEqual(self.sent, [X, {"spHeat": 17, "spCool": 29}])

    async def test_a_target_a_waiting_call_only_kept_can_be_cleared(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        await self.run_for(30)
        self.report(self.t, 17, 28)
        await self.seen()
        await self.send({"operationMode": "auto"})
        self.assertEqual(self.shown, (17, 28))
        self.report(self.t, 17, None)
        await self.seen()
        self.assertEqual(self.shown, (17, None))
        self.report(self.t, None, None)
        await self.seen()
        self.assertEqual(self.shown, (None, None))
        self.report(self.t, 17, 28)
        await self.seen()
        self.assertEqual(self.shown, (17, 28))
        self.assertFalse(self.guard.waiting)

    async def test_an_invalid_target_fails_its_own_call_only(self):
        await self.start_unit()
        await self.send(X)
        wrong = await self.send({"spHeat": 17.25})
        right = await self.send({"spCool": 27})
        await self.run_for(130)
        self.assertIsInstance(wrong.exception(), ServiceValidationError)
        self.assertIsNone(right.exception())
        self.assertEqual(self.sent[1:], [{"spHeat": 17, "spCool": 27}])

    async def test_a_call_cancelled_by_a_listener_leaves_the_queue_working(self):
        await self.start_unit()
        await self.send(X)
        call = asyncio.ensure_future(self.device.send_command(Y, preserve=set()))
        self.coordinator.async_add_listener(
            lambda: self.guard.waiting and call.cancel()
        )
        await self.run_for(10)
        self.assertTrue(call.cancelled())
        await self.send({"fanSpeed": "low"}, preserve=())
        await self.run_for(6)
        self.assertEqual(self.sent[-1], {"fanSpeed": "low"})

    async def test_an_off_does_not_wait_for_the_read_after_a_release(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(10)
        await self.send(Y)
        await self.run_for(80)
        self.assertEqual(self.sent, [X])
        self.read_error = KumoCloudConnectionError("failed")
        while len(self.posts) < 2:
            await self.run_for(0.2)
        self.api.get_device_details.side_effect = self.hang
        await self.run_for(2)
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(5)
        self.assertEqual(self.sent[2:], [{"operationMode": "off"}])

    async def test_a_target_does_not_undo_an_off_from_the_app(self):
        """Cool was just set, the app turns the unit off, and then a queued target
        goes out: without a mode, though the thermostat still shows cool."""
        await self.start_unit(20, 25, mode="heat")
        mode = asyncio.ensure_future(self.entity.async_set_hvac_mode(HVACMode.COOL))
        await self.run_for(2)
        target = asyncio.ensure_future(
            self.entity.async_set_temperature(temperature=76)
        )
        await self.run_for(1)
        self.coordinator.apply_push_update(
            "unit-a", {"operationMode": "off", "power": 0, "updatedAt": stamp(self.t)}
        )
        await self.run_for(10)
        await asyncio.gather(mode, target)
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("operationMode", self.sent[-1])

    async def test_a_guard_read_starts_reauthentication(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(3)
        await self.send(Y)
        self.read_error = KumoCloudAuthError("failed")
        with patch.object(self.coordinator, "async_auth_failed") as failed:
            await self.run_for(40)
        failed.assert_called()

    async def test_removal_does_not_bring_the_guard_back(self):
        await self.start_unit()
        await self.send(X)
        await self.run_for(3)
        await self.send(Y)
        self.coordinator.async_add_listener(lambda: self.device.control_data)
        self.api.get_zones.side_effect = lambda _: []
        with self.assertLogs(LOG, "WARNING"):
            await self.coordinator.async_refresh()
        self.assertEqual(self.coordinator.guards, {})
