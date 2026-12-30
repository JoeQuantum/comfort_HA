"""A cloud and a clock under the test's control, for commands minutes apart.

The cloud writes a command into its record at once and leaves updatedAt alone. (For an
off or a turn-on the real one moves it: a test that needs that scripts it.) The unit's
reports, scripted per test, replace the record and move updatedAt.
"""

import asyncio
from datetime import UTC, datetime
from unittest.mock import patch

from helpers import IntegrationTestCase, detail

from custom_components.kumo_cloud.api import CommandSuperseded
from custom_components.kumo_cloud.coordinator import KumoCloudDevice

COORDINATOR = "custom_components.kumo_cloud.coordinator"
WALL = 1_800_000_000.0


def stamp(at):
    """The cloud's timestamp `at` seconds into the test."""
    return datetime.fromtimestamp(WALL + at, UTC).isoformat()


class VirtualCloudCase(IntegrationTestCase):
    step = 0.2  # Seconds that pass at a time.
    # The option that sends a command again when the unit undid it. Off by default,
    # as in the integration. A suite that tests those repairs sets it.
    resend_undone = False

    async def asyncSetUp(self):
        self.t = 0.0
        self.reports = []
        self.posts = []
        self.reads = []
        self.read_error = None
        self.send_errors = []
        self.send_gate = None
        await super().asyncSetUp()
        self.coordinator.resend_undone = self.resend_undone
        loop = asyncio.get_running_loop()
        self.base = loop.time()
        loop.set_debug(False)  # Time jumps while a step runs, and that is not slow.
        for target, value in (
            (f"{COORDINATOR}.monotonic", lambda: self.t),
            ("custom_components.kumo_cloud.commands.monotonic", lambda: self.t),
            (
                f"{COORDINATOR}.dt_util.utcnow",
                lambda: datetime.fromtimestamp(WALL + self.t, UTC),
            ),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(loop, "time", lambda: self.base + self.t)
        patcher.start()
        self.loop_patch = patcher
        self.api.clock.now = lambda: WALL + self.t
        self.api.get_device_details.side_effect = self.get
        self.api.send_command.side_effect = self.post

    async def asyncTearDown(self):
        await self.coordinator.async_shutdown()
        self.loop_patch.stop()
        await super().asyncTearDown()

    def report(self, at, heat, cool, mode="autoCool", **more):
        self.reports.append(
            (at, {"spHeat": heat, "spCool": cool, "operationMode": mode, **more})
        )
        self.reports.sort(key=lambda r: r[0])

    async def get(self, _serial="unit-a"):
        self.reads.append(round(self.t, 1))
        if self.read_error:
            raise self.read_error
        at, values = [r for r in self.reports if r[0] <= self.t][-1]
        record = detail(**{"updatedAt": stamp(at), "realValues": {}, **values})
        for sent_at, commands in self.posts:
            if sent_at > at:
                record.update(commands)
        return record

    async def post(self, _serial, commands, still_wanted, started):
        await asyncio.sleep(0)
        if self.send_gate:
            await self.send_gate.wait()  # A cooldown, or a new token.
        # As the API asks it: right before the HTTP attempt, which then starts.
        if not await still_wanted():
            raise CommandSuperseded("No longer wanted")
        started()
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.posts.append((round(self.t, 1), dict(commands)))
        return {}

    async def run_for(self, seconds):
        """Let time pass, and what is due at each step run."""
        for _ in range(round(seconds / self.step)):
            self.t = round(self.t + self.step, 1)
            for _ in range(8):
                await asyncio.sleep(0)

    async def seen(self):
        """What the unit reports by now reaches Home Assistant, as with a poll."""
        await self.coordinator.async_refresh_device("unit-a")

    async def watch(self, seconds):
        """Read every 5 seconds, and return everything the thermostat showed."""
        views = []
        for _ in range(round(seconds / 5)):
            await self.run_for(5)
            await self.seen()
            if not views or views[-1] != self.view:
                views.append(self.view)
        return views

    async def start_unit(self, heat=18, cool=24, mode="autoCool"):
        """The unit's record from before the test, read into the coordinator."""
        self.coordinator.devices.clear()
        self.coordinator.guards.clear()
        self.coordinator._field_stamps.clear()
        self.report(-60, heat, cool, mode)
        await self.coordinator.async_refresh_device("unit-a")
        self.device = KumoCloudDevice(self.coordinator, "zone-a", "unit-a")
        self.entity = self.make_entity()
        await self.run_for(1)

    async def hang(self, *_):
        """A request that is never answered."""
        await asyncio.Event().wait()

    async def send(self, commands, preserve=("spHeat", "spCool")):
        """Start a call. It can still be out when this returns."""
        keep = {key for key in preserve if key not in commands}
        task = asyncio.ensure_future(self.device.send_command(commands, preserve=keep))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        await self.run_for(max(0.4, self.step))
        return task

    @property
    def guard(self):
        return self.coordinator.guard("unit-a")

    @property
    def sent(self):
        return [commands for _, commands in self.posts]

    @property
    def shown(self):
        data = self.device.control_data
        return data["spHeat"], data["spCool"]

    @property
    def view(self):
        """Mode and targets as the thermostat shows them."""
        return self.entity.hvac_mode, *self.shown
