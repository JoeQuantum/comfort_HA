"""Command ordering across overlapping service calls, with no cloud I/O."""

import asyncio
from unittest.mock import AsyncMock, patch

from helpers import IntegrationTestCase, detail
from homeassistant.components.climate import HVACMode

from custom_components.kumo_cloud.api import CommandSuperseded, KumoCloudConnectionError
from custom_components.kumo_cloud.coordinator import KumoCloudDevice


class SchedulingTests(IntegrationTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.sent = []

        async def submit(serial, values, still_wanted, started):
            # As the API does: the gate right before the attempt, which then starts.
            if not await still_wanted():
                raise CommandSuperseded("No longer wanted")
            started()
            self.sent.append((serial, values))
            if len(self.sent) == 1:
                self.entered.set()
                await self.release.wait()
                if self.failure:
                    raise self.failure

        self.failure = None
        self.api.send_command.side_effect = submit
        self.sleep = asyncio.sleep

    async def overlap(self):
        self.device.device_data.update(spHeat=19, operationMode="heat")
        self.api.get_device_details.side_effect = lambda _: detail(spHeat=19)
        with patch(
            "custom_components.kumo_cloud.coordinator.asyncio.sleep", new=AsyncMock()
        ) as delay:
            first = asyncio.create_task(
                self.entity.async_set_temperature(temperature=75)
            )
            await self.entered.wait()
            mode = asyncio.create_task(self.entity.async_set_hvac_mode(HVACMode.HEAT))
            await self.sleep(0)
            self.release.set()
            results = await asyncio.gather(first, mode, return_exceptions=True)
            self.assertIsNone(results[1])
            self.assertEqual(len(self.sent), 2)
            self.assertEqual(self.sent[0][1]["spHeat"], 24)
            self.assertEqual(self.sent[1][1]["spHeat"], 19 if self.failure else 24)
            self.assertTrue(any(4 < c.args[0] <= 5 for c in delay.await_args_list))
            return results[0]

    async def test_mode_inherits_accepted_temperature_at_dispatch(self):
        self.assertIsNone(await self.overlap())

    async def test_mode_cannot_resend_rejected_temperature(self):
        self.failure = KumoCloudConnectionError("rejected")
        self.assertIsInstance(await self.overlap(), KumoCloudConnectionError)

    async def test_second_device_runs_while_first_send_blocks(self):
        self.coordinator.devices["unit-b"] = detail(deviceSerial="unit-b")
        other = KumoCloudDevice(self.coordinator, "zone-b", "unit-b")
        with patch(
            "custom_components.kumo_cloud.coordinator.asyncio.sleep", new=AsyncMock()
        ):
            first = asyncio.create_task(self.device.send_command({"fanSpeed": "auto"}))
            await self.entered.wait()
            await asyncio.wait_for(other.send_command({"fanSpeed": "low"}), 1)
            self.release.set()
            await first
        self.assertEqual([s for s, _ in self.sent], ["unit-a", "unit-b"])

    async def test_cancelled_batch_owner_cannot_replay_other_settings(self):
        with patch(
            "custom_components.kumo_cloud.coordinator.asyncio.sleep", new=AsyncMock()
        ):
            owner = asyncio.create_task(self.device.send_command({"spCool": 23}))
            other = asyncio.create_task(self.device.send_command({"fanSpeed": "low"}))
            await self.entered.wait()
            owner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await owner
            self.release.set()
            await other
        self.assertEqual(self.sent, [("unit-a", {"spCool": 23, "fanSpeed": "low"})])

    async def test_unload_cancels_queued_and_in_flight(self):
        task = asyncio.create_task(self.device.send_command({"spCool": 23}))
        await self.entered.wait()
        queued = asyncio.create_task(self.device.send_command({"spCool": 22}))
        await self.sleep(0)
        await self.coordinator.async_shutdown()
        done, pending = await asyncio.wait({task, queued}, timeout=1)
        self.assertFalse(pending)
        for call in done:
            with self.assertRaises(asyncio.CancelledError):
                await call
        self.assertEqual(len(self.sent), 1)

    async def test_cancelled_queued_write_never_leaves_queue(self):
        with patch(
            "custom_components.kumo_cloud.coordinator.asyncio.sleep", new=AsyncMock()
        ):
            first = asyncio.create_task(self.device.send_command({"spCool": 23}))
            await self.entered.wait()
            queued = asyncio.create_task(self.device.send_command({"spCool": 21}))
            await self.sleep(0)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
            self.release.set()
            await first
        self.assertEqual(self.sent, [("unit-a", {"spCool": 23})])

    async def test_failed_batch_reaches_all_callers_once(self):
        self.failure = KumoCloudConnectionError("timeout")
        self.release.set()
        calls = [
            self.device.send_command({"spCool": 23}),
            self.device.send_command({"fanSpeed": "low"}),
        ]
        results = await asyncio.gather(*calls, return_exceptions=True)
        self.assertTrue(all(isinstance(r, KumoCloudConnectionError) for r in results))
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.coordinator.cached_commands)

    async def test_immediate_rejection_cannot_leave_a_finished_worker(self):
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            self.release.set()
            self.failure = KumoCloudConnectionError("refused")
            with self.assertRaises(KumoCloudConnectionError):
                await self.device.send_command({"spCool": 23})
            queue = self.coordinator.command_queues["unit-a"]
            self.assertIsNone(queue.worker)
            self.failure = None
            with patch(
                "custom_components.kumo_cloud.coordinator.asyncio.sleep",
                new=AsyncMock(),
            ):
                await asyncio.wait_for(self.device.send_command({"spCool": 24}), 1)
            self.assertEqual(len(self.sent), 2)
        finally:
            loop.set_task_factory(previous)
