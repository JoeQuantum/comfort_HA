"""Profile flags control availability, without guessing speed names from counts."""

from unittest.mock import AsyncMock

from helpers import IntegrationTestCase
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.exceptions import ServiceValidationError


class ProfileTests(IntegrationTestCase):
    async def test_profile_changes_replace_flags_without_recreating_entity(self):
        self.assertTrue(self.entity.supported_features & ClimateEntityFeature.FAN_MODE)
        self.coordinator.device_profiles["unit-a"] = [
            {"numberOfFanSpeeds": 0, "hasVaneDir": False, "hasVaneSwing": False}
        ]
        self.assertFalse(self.entity.supported_features & ClimateEntityFeature.FAN_MODE)
        self.assertFalse(
            self.entity.supported_features & ClimateEntityFeature.SWING_MODE
        )
        self.assertFalse(self.entity.fan_modes)
        self.assertIsNone(self.entity.swing_modes)

    async def test_explicit_unsupported_options_cannot_be_sent(self):
        profile = self.device.profile_data[0]
        profile.update(hasFanSpeedAuto=False, hasVaneDir=True, hasVaneSwing=False)
        self.assertNotIn("auto", self.entity.fan_modes)
        self.assertNotIn("swing", self.entity.swing_modes)
        self.assertIn("middle", self.entity.swing_modes)
        self.entity._send_command_and_refresh = AsyncMock()
        with self.assertRaises(ServiceValidationError):
            await self.entity.async_set_fan_mode("auto")
        with self.assertRaises(ServiceValidationError):
            await self.entity.async_set_swing_mode("swing")
        self.entity._send_command_and_refresh.assert_not_called()
        profile.update(hasVaneDir=False, hasVaneSwing=True)
        self.assertEqual(self.entity.swing_modes, ["swing"])

    async def test_five_speed_profile_round_trips_existing_labels(self):
        self.device.profile_data[0].update(
            numberOfFanSpeeds=5,
            hasFanSpeedAuto=True,
            hasVaneDir=True,
            hasVaneSwing=True,
        )
        self.device.device_data.update(fanSpeed="low", airDirection="midpoint")
        self.entity._send_command_and_refresh = AsyncMock()
        self.assertEqual(self.entity.fan_mode, "medium")
        await self.entity.async_set_fan_mode(self.entity.fan_mode)
        self.entity._send_command_and_refresh.assert_awaited_with({"fanSpeed": "low"})
        self.assertEqual(self.entity.swing_mode, "middle")
        await self.entity.async_set_swing_mode(self.entity.swing_mode)
        self.entity._send_command_and_refresh.assert_awaited_with(
            {"airDirection": "midpoint"}
        )

    async def test_model_metadata_prefers_description_then_material(self):
        def model():
            info = self.entity.device_info
            return info.model if hasattr(info, "model") else info["model"]

        self.device.device_data["model"] = {
            "materialDescription": "Example indoor unit",
            "material": "MODEL-X",
        }
        self.assertEqual(model(), "Example indoor unit")
        del self.device.device_data["model"]["materialDescription"]
        self.assertEqual(model(), "MODEL-X")
        self.device.device_data["model"] = None
        self.assertIsNone(model())

    async def test_auto_only_fan_profile(self):
        self.device.profile_data[0].update(numberOfFanSpeeds=0, hasFanSpeedAuto=True)
        self.assertEqual(self.entity.fan_modes, ["auto"])
        self.assertTrue(self.entity.supported_features & ClimateEntityFeature.FAN_MODE)
