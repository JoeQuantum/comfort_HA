"""A change stays shown until it has failed or someone else changed the unit."""

import asyncio

from homeassistant.components.climate import HVACMode
from virtual_cloud import VirtualCloudCase, stamp

from custom_components.kumo_cloud.api import CommandRejected, KumoCloudConnectionError

X = {"spHeat": 17, "spCool": 25}
Y = {"spHeat": 15.5, "spCool": 26.5}
LOG = "custom_components.kumo_cloud.heat_cool"
HEAT_COOL, COOL, OFF = HVACMode.HEAT_COOL, HVACMode.COOL, HVACMode.OFF


class CheckedTests(VirtualCloudCase):
    """While a check can still put it right."""

    resend_undone = True  # These cases test repairs; the default is off.

    async def test_a_range_never_jumps_back_while_it_is_checked(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(20, 18, 25)  # One target at a time, as seen live.
        self.report(25, 18, 24)
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(190)
        self.report(self.t, 17, 25)
        views += await self.watch(300)
        self.assertEqual(self.sent, [X, X])
        self.assertEqual(set(views), {(HEAT_COOL, 17, 25)})

    async def lost(self, seconds):
        """X undone for good."""
        await self.start_unit()
        await self.send(X)
        for second in range(5, 1000, 60):
            self.report(second, 18, 24)
        with self.assertLogs(LOG, "WARNING"):
            return await self.watch(seconds)

    async def test_the_old_range_shows_once_the_last_repeat_failed(self):
        views = await self.lost(700)
        self.assertEqual(self.sent, [X, X, X])
        self.assertEqual(views, [(HEAT_COOL, 17, 25), (HEAT_COOL, 18, 24)])

    async def test_a_refused_repeat_shows_the_old_range_at_once(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 18, 24)
        await self.watch(170)
        self.assertEqual(self.shown, (17, 25))
        self.send_errors = [CommandRejected({})]
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(15)
        self.assertEqual(self.shown, (18, 24))

    async def test_repeats_the_unit_never_reports_do_not_hide_the_failure(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 18, 24)
        await self.watch(170)
        self.report(175, 18, 24)
        self.guard.check.resends = 2
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(15)
        self.assertEqual(self.shown, (18, 24))

    async def test_no_answer_to_the_check_shows_what_was_reported_last(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 18, 24)
        await self.watch(50)
        self.read_error = KumoCloudConnectionError("timeout")
        await self.run_for(240)
        self.assertEqual(self.shown, (17, 25))
        await self.run_for(30)
        self.assertEqual(self.shown, (18, 24))

    async def test_a_change_made_elsewhere_shows(self):
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        await self.watch(40)
        self.report(self.t, 19, 27.5)
        await self.seen()
        self.assertEqual(self.shown, (19, 27.5))
        self.report(self.t, 17, 25, mode="dry")
        await self.seen()
        self.assertEqual(self.entity.hvac_mode, HVACMode.DRY)

    async def test_a_target_set_elsewhere_shows_after_an_unreported_command(self):
        await self.start_unit()
        await self.send(X)
        self.report(100, 19, 23)
        await self.watch(195)
        self.assertEqual(self.shown, (19, 23))

    async def off(self):
        await self.start_unit(15.5, 26.5)
        await self.send({"spHeat": 17.5, "spCool": 24})
        self.report(5, 17.5, 24)
        await self.run_for(25)
        await self.send({"operationMode": "off"}, preserve=())
        self.report(30, 17.5, 24, mode="off", power=0)

    async def test_an_undone_off_stays_shown_as_off(self):
        await self.off()
        self.report(67, 17.5, 24, mode="cool")
        with self.assertLogs(LOG, "WARNING"):
            views = await self.watch(105)
        self.report(self.t, 17.5, 24, mode="off", power=0)
        views += await self.watch(100)
        self.assertEqual({view[0] for view in views}, {OFF})
        self.assertEqual(self.sent[-1]["operationMode"], "off")

    async def test_an_undone_off_shows_when_the_repeat_is_refused(self):
        await self.off()
        self.report(67, 17.5, 24, mode="cool")
        await self.watch(90)
        self.assertEqual(self.entity.hvac_mode, OFF)
        self.send_errors = [CommandRejected({})]
        with self.assertLogs(LOG, "WARNING"):
            await self.run_for(20)
        self.assertEqual(self.entity.hvac_mode, COOL)

    async def test_a_unit_turned_on_elsewhere_shows_on(self):
        await self.off()
        self.report(60, 17.5, 22, mode="cool")
        await self.watch(40)
        self.assertEqual(self.view, (COOL, 17.5, 22))
        turn_on = asyncio.ensure_future(self.entity.async_turn_on())
        await self.run_for(3)
        await turn_on
        self.assertEqual(self.sent[-1]["operationMode"], "cool")

    async def test_a_range_from_minutes_ago_does_not_show_for_a_moment(self):
        """Recorded 2026-12-22: 15.5/26.5, two changes and four minutes before."""
        await self.start_unit(15.5, 26.5)
        await self.send({"spHeat": 17.5, "spCool": 24})
        self.report(5, 17.5, 24)
        await self.watch(30)
        await self.send({"operationMode": "off"}, preserve=())
        self.report(35, 17.5, 24, mode="off", power=0)
        await self.watch(240)
        await self.send({"operationMode": "auto", "spHeat": 17.5, "spCool": 24})
        sent = self.posts[-1][0]
        self.report(sent + 3, 17.5, 24)
        self.report(sent + 6, 15.5, 26.5)
        self.report(sent + 16, 17.5, 24)
        views = await self.watch(300)
        self.assertEqual(views, [(HEAT_COOL, 17.5, 24)])
        self.assertEqual(len(self.posts), 3)

    async def test_a_change_elsewhere_shows_though_the_off_was_never_reported(self):
        await self.start_unit(15.5, 26.5)
        await self.send({"spHeat": 17.5, "spCool": 24})
        await self.run_for(114)
        self.read_error = KumoCloudConnectionError("timeout")
        await self.send({"operationMode": "off"}, preserve=())
        await self.run_for(3)
        self.read_error = None
        self.assertEqual(self.entity.hvac_mode, OFF)
        self.report(self.t + 5, 19, 23, mode="cool")
        await self.run_for(35)
        self.assertEqual(self.view, (COOL, 19, 23))

    async def test_an_older_range_that_stays_is_someones(self):
        await self.start_unit(15.5, 26.5)
        for commands in ({"spHeat": 17.5, "spCool": 24}, X):
            await self.send(commands)
            self.report(self.t, *commands.values())
            await self.watch(200)
        await self.send({"spHeat": 16.5, "spCool": 25.5})
        self.report(self.t, 16.5, 25.5)
        await self.run_for(20)
        self.report(self.t, 15.5, 26.5)
        views = await self.watch(300)
        self.assertEqual(views, [(HEAT_COOL, 16.5, 25.5), (HEAT_COOL, 15.5, 26.5)])
        self.assertEqual(len(self.posts), 3)


class EchoTests(VirtualCloudCase):
    """The read a second after a send shows only what the cloud was sent."""

    resend_undone = True  # These cases test repairs; the default is off.

    async def test_a_report_from_before_a_command_does_not_flip_it(self):
        for commands, key, shown in (
            ({"operationMode": "off"}, "power", 0),
            ({"operationMode": "heat"}, "operationMode", "heat"),
            ({"spCool": 22}, "spCool", 22),
            ({"fanSpeed": "low"}, "fanSpeed", "low"),
            ({"airDirection": "vertical"}, "airDirection", "vertical"),
        ):
            with self.subTest(commands):
                self.t, self.reports, self.posts = 0.0, [], []
                self.coordinator.command_queues.clear()
                self.coordinator.cached_commands.clear()
                await self.start_unit(17, 25, mode="cool")
                await self.send(commands, preserve=())
                await self.run_for(2)
                self.assertFalse(self.coordinator.cached_commands)
                sent = self.posts[-1][0]
                self.reports.append((sent + 3, dict(self.reports[0][1])))
                values = {**self.reports[0][1], **commands}
                if key == "power":
                    values["power"] = 0
                self.reports.append((sent + 9, values))
                for _ in range(12):
                    await self.run_for(1)
                    await self.seen()
                    self.assertEqual(self.device.control_data[key], shown)
                self.assertFalse(self.guard._echoes)

    async def test_an_off_moves_the_timestamp_before_the_unit_has_it(self):
        await self.start_unit(17, 25, mode="cool")
        self.report(self.t + 0.3, 17, 25, mode="off", power=0)
        await self.send({"operationMode": "off"}, preserve=())
        self.report(self.t + 3, 17, 25, mode="cool")
        self.report(self.t + 9, 17, 25, mode="off", power=0)
        views = []
        for _ in range(12):
            await self.run_for(1)
            await self.seen()
            views.append(self.entity.hvac_mode)
        self.assertEqual(set(views), {OFF})

    async def cool_echo(self):
        await self.start_unit(17, 25, mode="cool")
        await self.send({"spCool": 22}, preserve=())
        await self.run_for(2)
        self.assertIn("spCool", self.guard._echoes)

    async def test_a_setting_the_unit_has_not_taken_is_the_clouds_copy(self):
        await self.cool_echo()
        self.report(3, 17, 22, mode="cool", realValues={"spCool": 25})
        await self.run_for(2)
        await self.seen()
        self.assertIn("spCool", self.guard._echoes)
        self.report(6, 17, 22, mode="cool")
        await self.run_for(3)
        await self.seen()
        self.assertNotIn("spCool", self.guard._echoes)

    async def test_an_echo_ends_after_thirty_seconds(self):
        await self.cool_echo()
        self.report(10, 17, 28, mode="cool")
        await self.run_for(20)
        await self.seen()
        self.assertEqual(self.shown, (17, 22))
        await self.run_for(10)
        self.assertEqual(self.shown, (17, 28))

    async def test_the_unit_is_read_before_an_old_report_shows(self):
        await self.cool_echo()
        self.coordinator.apply_push_update(
            "unit-a", {"spCool": 25, "updatedAt": stamp(self.t)}
        )
        self.assertEqual(self.shown, (17, 22))
        self.report(self.t + 5, 17, 22, mode="cool")
        self.reads.clear()
        await self.run_for(35)
        self.assertEqual(len(self.reads), 1)
        self.assertEqual(self.shown, (17, 22))

    async def test_no_read_when_the_record_still_shows_the_setting(self):
        await self.cool_echo()
        self.reads.clear()
        await self.run_for(35)
        self.assertEqual(self.reads, [])
        self.assertFalse(self.guard._echoes)

    async def test_a_read_that_never_answers_does_not_hold_the_setting(self):
        await self.cool_echo()
        self.coordinator.apply_push_update(
            "unit-a", {"spCool": 25, "updatedAt": stamp(self.t)}
        )
        self.api.get_device_details.side_effect = self.hang
        await self.run_for(45)
        self.assertEqual(self.shown, (17, 25))

    async def test_a_push_without_the_setting_does_not_end_an_echo(self):
        await self.cool_echo()
        self.coordinator.apply_push_update(
            "unit-a", {"roomTemp": 23, "updatedAt": stamp(self.t)}
        )
        self.assertIn("spCool", self.guard._echoes)

    async def test_a_command_does_not_copy_an_echo(self):
        await self.cool_echo()
        self.report(8, 17, 28, mode="cool")  # Set in the app.
        await self.run_for(8)
        await self.seen()
        await self.send({"operationMode": "heat"})
        self.assertEqual(self.sent[-1]["spCool"], 28)

    async def test_unload_and_removal_leave_nothing(self):
        await self.cool_echo()
        guard = self.guard
        self.api.get_zones.side_effect = lambda _: []
        await self.coordinator.async_refresh()
        self.assertFalse(guard._echoes)
        self.assertIsNone(guard._echo_timer)


class CutOffTests(VirtualCloudCase):
    """After a request that may or may not have arrived."""

    resend_undone = True  # These cases test repairs; the default is off.

    async def cut_off(self):
        """18/24 held, X taken, then Y timed out."""
        await self.start_unit()
        await self.send(X)
        self.report(5, 17, 25)
        self.report(20, 17, 25)
        await self.run_for(30)
        self.send_errors = [KumoCloudConnectionError("Request timeout")]
        await self.send(Y)
        self.assertEqual(self.sent, [X])
        self.assertEqual(self.shown, (17, 25))
        self.assertIsNone(self.guard.check)

    async def test_older_targets_stay_covered(self):
        await self.cut_off()
        self.report(self.t + 5, 18, 24)
        views = await self.watch(120)
        self.assertEqual(views, [(HEAT_COOL, 17, 25)])
        await self.watch(180)
        self.assertEqual(self.shown, (18, 24))
        self.assertEqual(self.sent, [X])

    async def test_a_mode_change_carries_the_last_targets_taken(self):
        await self.cut_off()
        self.report(self.t + 5, 18, 24)
        await self.watch(10)
        await self.send({"operationMode": "cool"})
        self.assertEqual(self.sent[-1], {"operationMode": "cool", **X})

    async def test_a_command_that_did_arrive_counts(self):
        await self.cut_off()
        self.report(self.t + 5, 15.5, 26.5)
        await self.watch(10)
        self.assertEqual(self.shown, (15.5, 26.5))
        self.report(self.t + 5, 17, 25)
        await self.watch(10)
        self.assertEqual(self.shown, (15.5, 26.5))
        await self.send({"operationMode": "cool"})
        self.assertEqual(self.sent[-1], {"operationMode": "cool", **Y})
