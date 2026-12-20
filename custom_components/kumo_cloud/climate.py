"""Climate platform for Kumo Cloud HVAC units."""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError


from .api import CommandRejected
from .const import (
    DOMAIN,
    OPERATION_MODE_AUTO,
    OPERATION_MODE_AUTO_COOL,
    OPERATION_MODE_AUTO_HEAT,
    OPERATION_MODE_COOL,
    OPERATION_MODE_DRY,
    OPERATION_MODE_HEAT,
    OPERATION_MODE_OFF,
    OPERATION_MODE_VENT,
)
from .coordinator import KumoCloudConfigEntry, KumoCloudDevice
from .entity import KumoCloudEntity
from .last_hvac_mode import recall as recall_last_hvac_mode
from .last_hvac_mode import remember as remember_last_hvac_mode
from .temperature import c_to_f, f_to_c

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

_LOGGER = logging.getLogger(__name__)


# =============================================================================
# Fan speed mapping: Kumo Cloud API values <-> Comfort app UI labels
# =============================================================================
# The V3 API uses internal speed names that don't match what the Comfort app
# or physical remote displays. This mapping translates between the two.

API_TO_UI_FAN = {
    "auto": "auto",
    "superQuiet": "quiet",  # vendor "superQuiet"    -> UI "quiet"
    "quiet": "low",  # vendor "quiet"         -> UI "low"
    "low": "medium",  # vendor "low"           -> UI "medium"
    "powerful": "high",  # vendor "powerful"      -> UI "high"
    "superPowerful": "powerful",  # vendor "superPowerful" -> UI "powerful"
}
UI_TO_API_FAN = {
    "auto": "auto",
    "quiet": "superQuiet",
    "low": "quiet",
    "medium": "low",
    "high": "powerful",
    "powerful": "superPowerful",
}
# Order matters for HomeKit bucketing; keep low->high progression
UI_FAN_ORDER = ["auto", "quiet", "low", "medium", "high", "powerful"]


# =============================================================================
# Vane (air direction) mapping: Kumo Cloud API values <-> Comfort app UI labels
# =============================================================================

API_TO_UI_VANE = {
    "auto": "auto",
    "swing": "swing",
    "vertical": "lowest",
    "midvertical": "low",
    "midpoint": "middle",
    "midhorizontal": "high",
    "horizontal": "highest",
}
UI_TO_API_VANE = {
    "auto": "auto",
    "swing": "swing",
    "lowest": "vertical",
    "low": "midvertical",
    "middle": "midpoint",
    "high": "midhorizontal",
    "highest": "horizontal",
}
UI_VANE_ORDER = ["auto", "swing", "lowest", "low", "middle", "high", "highest"]


# =============================================================================
# HVAC mode mappings
# =============================================================================

KUMO_TO_HVAC_MODE = {
    OPERATION_MODE_OFF: HVACMode.OFF,
    OPERATION_MODE_COOL: HVACMode.COOL,
    OPERATION_MODE_HEAT: HVACMode.HEAT,
    OPERATION_MODE_DRY: HVACMode.DRY,
    OPERATION_MODE_VENT: HVACMode.FAN_ONLY,
    OPERATION_MODE_AUTO: HVACMode.HEAT_COOL,
    OPERATION_MODE_AUTO_COOL: HVACMode.HEAT_COOL,
    OPERATION_MODE_AUTO_HEAT: HVACMode.HEAT_COOL,
}

HVAC_TO_KUMO_MODE = {
    HVACMode.OFF: OPERATION_MODE_OFF,
    HVACMode.COOL: OPERATION_MODE_COOL,
    HVACMode.HEAT: OPERATION_MODE_HEAT,
    HVACMode.DRY: OPERATION_MODE_DRY,
    HVACMode.FAN_ONLY: OPERATION_MODE_VENT,
    HVACMode.HEAT_COOL: OPERATION_MODE_AUTO,
}

# =============================================================================
# HVAC action inference
# =============================================================================
# The Kumo Cloud REST API does not expose a "compressor running" signal.
# IDLE is inferred from the current-vs-target temperature delta using
# a 1.0 °F deadband.

HVAC_ACTION_DEADBAND_F = 1.0

# Modes that map directly to an action with no delta-based IDLE.
_DIRECT_MODE_ACTIONS: dict[str, HVACAction] = {
    OPERATION_MODE_DRY: HVACAction.DRYING,
    OPERATION_MODE_VENT: HVACAction.FAN,
}

# Modes with temperature-based IDLE inference. The tuple is
# (action-when-active, setpoint-property-name, sign) where
# sign = +1 -> HEATING (IDLE when current >= target + deadband)
# sign = -1 -> COOLING (IDLE when current <= target - deadband)
_DELTA_MODE_ACTIONS: dict[str, tuple[HVACAction, str, int]] = {
    OPERATION_MODE_HEAT: (HVACAction.HEATING, "native_target_temperature", +1),
    OPERATION_MODE_AUTO_HEAT: (HVACAction.HEATING, "native_target_temperature_low", +1),
    OPERATION_MODE_COOL: (HVACAction.COOLING, "native_target_temperature", -1),
    OPERATION_MODE_AUTO_COOL: (
        HVACAction.COOLING,
        "native_target_temperature_high",
        -1,
    ),
}

# Each unit has an independent command queue.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KumoCloudConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kumo Cloud climate devices."""
    coordinator = entry.runtime_data

    entities = []
    for zone in coordinator.zones:
        if (zone.get("adapter") or {}).get("deviceSerial"):
            device_serial = zone["adapter"]["deviceSerial"]
            zone_id = zone["id"]

            device = KumoCloudDevice(coordinator, zone_id, device_serial)
            entities.append(KumoCloudClimate(device))

    async_add_entities(entities)


class KumoCloudClimate(KumoCloudEntity, ClimateEntity):
    """Representation of a Kumo Cloud climate device."""

    _attr_name = None
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, device: KumoCloudDevice) -> None:
        """Initialize the climate device."""
        super().__init__(device)
        self._attr_unique_id = device.unique_id

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Use the most recently accepted profile, including after recovery."""
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_OFF
            | ClimateEntityFeature.TURN_ON
        )

        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile

            # Check for fan speed support
            if profile_data.get("numberOfFanSpeeds", 0) > 0:
                features |= ClimateEntityFeature.FAN_MODE

            # Check for vane/swing support
            if profile_data.get("hasVaneSwing", False):
                features |= ClimateEntityFeature.SWING_MODE
            if profile_data.get("hasVaneDir", False):
                features |= ClimateEntityFeature.SWING_MODE

            # Check if device supports both heat and cool (for dual setpoint support)
            if profile_data.get("hasModeHeat", False):
                features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE

        return features

    # ---- Temperature properties ---------------------------------------------

    @property
    def native_temperature_unit(self) -> str:
        """Keep native values in HA's unit system, including live unit changes."""
        return self.coordinator.hass.config.units.temperature_unit

    # Home Assistant before 2026.11 reads the legacy name.
    temperature_unit = native_temperature_unit

    def _from_celsius(self, value: float | None) -> float | None:
        if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return c_to_f(value)
        return value

    def _to_celsius(self, value: float) -> float:
        if not math.isfinite(value):
            raise ServiceValidationError("Temperature must be finite")
        if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return f_to_c(value)
        return round(value * 2) / 2

    @property
    def native_current_temperature(self) -> float | None:
        """Return room temperature in the configured native unit."""
        return self._from_celsius(self.device.room_temperature)

    @property
    def current_humidity(self) -> float | None:
        """Return the current humidity from the wireless sensor, if present."""
        adapter = self.device.zone_data.get("adapter", {})
        device_data = self.device.control_data
        return device_data.get("humidity", adapter.get("humidity"))

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature for single-setpoint modes."""
        hvac_mode = self.hvac_mode

        if hvac_mode == HVACMode.COOL:
            return self._from_celsius(self.device.control_data.get("spCool"))
        elif hvac_mode == HVACMode.HEAT:
            return self._from_celsius(self.device.control_data.get("spHeat"))

        # HEAT_COOL uses native_target_temperature_high/low instead
        return None

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return the upper bound temperature for heat/cool mode."""
        if self.hvac_mode == HVACMode.HEAT_COOL:
            adapter = self.device.zone_data.get("adapter", {})
            device_data = self.device.control_data
            return self._from_celsius(device_data.get("spCool", adapter.get("spCool")))
        return None

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return the lower bound temperature for heat/cool mode."""
        if self.hvac_mode == HVACMode.HEAT_COOL:
            adapter = self.device.zone_data.get("adapter", {})
            device_data = self.device.control_data
            return self._from_celsius(device_data.get("spHeat", adapter.get("spHeat")))
        return None

    # Home Assistant before 2026.11 reads these names instead of the native ones.
    current_temperature = native_current_temperature
    target_temperature = native_target_temperature
    target_temperature_high = native_target_temperature_high
    target_temperature_low = native_target_temperature_low

    @property
    def min_temp(self) -> float:
        """Return minimum temperature."""
        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile
            min_setpoints = profile_data.get("minimumSetPoints", {})
            min_c = min(min_setpoints.get("heat", 16), min_setpoints.get("cool", 16))
            return self._from_celsius(min_c)
        return self._from_celsius(16.0)

    @property
    def max_temp(self) -> float:
        """Return maximum temperature."""
        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile
            max_setpoints = profile_data.get("maximumSetPoints", {})
            max_c = max(max_setpoints.get("heat", 30), max_setpoints.get("cool", 30))
            return self._from_celsius(max_c)
        return self._from_celsius(30.0)

    @property
    def target_temperature_step(self) -> float:
        """Return the supported step of target temperature."""
        return (
            1.0 if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT else 0.5
        )

    # ---- HVAC mode ----------------------------------------------------------

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return current HVAC mode, or None for a mode this does not know."""
        adapter = self.device.zone_data.get("adapter", {})
        device_data = self.device.control_data

        operation_mode = device_data.get(
            "operationMode", adapter.get("operationMode", OPERATION_MODE_OFF)
        )
        power = device_data.get("power", adapter.get("power", 0))

        # If power is 0, device is off regardless of operation mode
        if power == 0:
            return HVACMode.OFF

        # Not off: off is a real state that automations act on.
        return KUMO_TO_HVAC_MODE.get(operation_mode)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return the list of available HVAC modes."""
        modes = [HVACMode.OFF]

        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile
            max_setpoints = profile_data.get("maximumSetPoints", {})

            if profile_data.get("hasModeHeat", False) or "heat" in max_setpoints:
                modes.append(HVACMode.HEAT)
            if profile_data.get("hasModeCool", False) or "cool" in max_setpoints:
                modes.append(HVACMode.COOL)
            if profile_data.get("hasModeDry", False):
                modes.append(HVACMode.DRY)
            if profile_data.get("hasModeFan", False) or profile_data.get(
                "hasModeVent", False
            ):
                modes.append(HVACMode.FAN_ONLY)
            if profile_data.get("hasModeAuto", False) or "auto" in max_setpoints:
                modes.append(HVACMode.HEAT_COOL)
        else:
            modes.extend([HVACMode.HEAT, HVACMode.COOL])

        return modes

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return the current running HVAC operation."""
        device_data = self.device.control_data
        adapter = self.device.zone_data.get("adapter", {})

        operation_mode = device_data.get(
            "operationMode", adapter.get("operationMode", OPERATION_MODE_OFF)
        )
        power = device_data.get("power", adapter.get("power", 0))

        if operation_mode == OPERATION_MODE_OFF or power == 0:
            return HVACAction.OFF

        if operation_mode not in KUMO_TO_HVAC_MODE:
            return None

        if operation_mode in _DIRECT_MODE_ACTIONS:
            return _DIRECT_MODE_ACTIONS[operation_mode]

        deadband = HVAC_ACTION_DEADBAND_F
        if self.native_temperature_unit == UnitOfTemperature.CELSIUS:
            deadband *= 5 / 9

        if operation_mode in _DELTA_MODE_ACTIONS:
            action, setpoint_attr, sign = _DELTA_MODE_ACTIONS[operation_mode]
            current = self.native_current_temperature
            target = getattr(self, setpoint_attr)
            if current is not None and target is not None:
                if sign > 0 and current >= target + deadband:
                    return HVACAction.IDLE
                if sign < 0 and current <= target - deadband:
                    return HVACAction.IDLE
            return action

        if operation_mode == OPERATION_MODE_AUTO:
            current = self.native_current_temperature
            target = (
                self.native_target_temperature_high or self.native_target_temperature
            )
            if current is not None and target is not None:
                diff = current - target
                if diff > deadband:
                    return HVACAction.COOLING
                if diff < -deadband:
                    return HVACAction.HEATING

        return HVACAction.IDLE

    # ---- Fan mode -----------------------------------------------------------

    @property
    def fan_mode(self) -> str | None:
        """Return current fan mode (canonical lowercase UI label)."""
        device_data = self.device.control_data
        adapter = self.device.zone_data.get("adapter", {})
        fan_speed = device_data.get("fanSpeed", adapter.get("fanSpeed"))
        _LOGGER.debug(
            "API returned fanSpeed for %s: %s", self.device.device_serial, fan_speed
        )
        ui_label = API_TO_UI_FAN.get(fan_speed, fan_speed)
        _LOGGER.debug(
            "HA presenting fan mode for %s as: %s", self.device.device_serial, ui_label
        )
        return ui_label

    @property
    def fan_modes(self) -> list[str]:
        """Return the list of available fan modes."""
        profile = self.device.profile_data
        data = (profile[0] if isinstance(profile, list) and profile else profile) or {}
        if data.get("numberOfFanSpeeds") == 0:
            return []
        if data.get("hasFanSpeedAuto") is False:
            return [mode for mode in UI_FAN_ORDER if mode != "auto"]
        return UI_FAN_ORDER.copy()

    # ---- Swing (vane) mode --------------------------------------------------

    @property
    def swing_mode(self) -> str | None:
        """Return current vane position (canonical lowercase UI label)."""
        device_data = self.device.control_data
        adapter = self.device.zone_data.get("adapter", {})
        swing = device_data.get("airDirection", adapter.get("airDirection"))
        _LOGGER.debug(
            "API returned airDirection for %s: %s", self.device.device_serial, swing
        )
        return API_TO_UI_VANE.get(swing, swing)

    @property
    def swing_modes(self) -> list[str] | None:
        """Return the list of available swing modes."""
        profile = self.device.profile_data
        if not profile:
            return None

        profile_data = profile[0] if isinstance(profile, list) else profile
        if not (
            profile_data.get("hasVaneDir", False)
            or profile_data.get("hasVaneSwing", False)
        ):
            return None

        if profile_data.get("hasVaneDir") is False:
            return ["swing"]
        if profile_data.get("hasVaneSwing") is False:
            return [mode for mode in UI_VANE_ORDER if mode != "swing"]
        return UI_VANE_ORDER.copy()

    # ---- Misc properties ----------------------------------------------------

    @property
    def available(self) -> bool:
        """Return availability based on refresh success and device telemetry."""
        return self.coordinator.data is not None and self.device.available

    # ---- Commands -----------------------------------------------------------

    async def _send_command_and_refresh(
        self, commands: dict[str, Any], *, preserve: set[str] | None = None
    ) -> None:
        """Send command, cache it to prevent bounce, and refresh."""
        try:
            await self.device.send_command(commands, preserve=preserve)
        except CommandRejected as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=err.key,
                translation_placeholders={"device": self.device.name},
            ) from None

        # Write state again after refresh
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target HVAC mode."""
        if hvac_mode == HVACMode.OFF:
            await self._send_command_and_refresh({"operationMode": OPERATION_MODE_OFF})
        else:
            kumo_mode = HVAC_TO_KUMO_MODE.get(hvac_mode)
            if kumo_mode:
                commands = {"operationMode": kumo_mode}

                # Include current setpoints to maintain them
                adapter = self.device.zone_data.get("adapter", {})
                device_data = self.device.control_data

                sp_cool = device_data.get("spCool", adapter.get("spCool"))
                sp_heat = device_data.get("spHeat", adapter.get("spHeat"))

                if sp_cool is not None:
                    commands["spCool"] = sp_cool
                if sp_heat is not None:
                    commands["spHeat"] = sp_heat

                self.device.validate_command(commands)
                await self._send_command_and_refresh(commands, preserve={"spHeat", "spCool"})

        remember_last_hvac_mode(self.hass, self._attr_unique_id, hvac_mode)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Validate mode and temperatures together, then submit one cloud command."""
        mode = kwargs.get(ATTR_HVAC_MODE, self.hvac_mode)
        if mode not in self.hvac_modes:
            raise ServiceValidationError(f"Unsupported HVAC mode: {mode}")
        state = self.device.control_data
        commands: dict[str, Any] = {}
        low = kwargs.get(ATTR_TARGET_TEMP_LOW)
        high = kwargs.get(ATTR_TARGET_TEMP_HIGH)
        target = kwargs.get(ATTR_TEMPERATURE)
        if low is not None or high is not None:
            if mode != HVACMode.HEAT_COOL or target is not None:
                raise ServiceValidationError(
                    "A temperature range requires heat/cool mode"
                )
            if low is not None:
                commands["spHeat"] = self._to_celsius(low)
            if high is not None:
                commands["spCool"] = self._to_celsius(high)
        elif target is not None:
            target_c = self._to_celsius(target)
            if mode == HVACMode.HEAT:
                commands["spHeat"] = target_c
            elif mode == HVACMode.COOL:
                commands["spCool"] = target_c
            elif mode == HVACMode.HEAT_COOL:
                # Preserve the integration's existing single-target auto behavior.
                commands.update(spHeat=target_c - 1, spCool=target_c)
            else:
                raise ServiceValidationError(
                    "Temperature requires heat, cool, or heat/cool mode"
                )
        else:
            return

        preserve = {"spHeat", "spCool"} - commands.keys()
        for field in ("spHeat", "spCool"):
            if field not in commands and state.get(field) is not None:
                commands[field] = state[field]
        if ATTR_HVAC_MODE in kwargs:
            commands["operationMode"] = HVAC_TO_KUMO_MODE[mode]
        self.device.validate_command(commands)
        await self._send_command_and_refresh(commands, preserve=preserve)
        if ATTR_HVAC_MODE in kwargs:
            remember_last_hvac_mode(self.hass, self._attr_unique_id, mode)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set new target fan mode (accepts UI label, sends API value)."""
        if fan_mode.lower() not in self.fan_modes:
            raise ServiceValidationError("Select a supported fan speed")
        api_value = UI_TO_API_FAN[fan_mode.lower()]
        _LOGGER.debug("Setting fan mode: UI '%s' -> API '%s'", fan_mode, api_value)
        await self._send_command_and_refresh({"fanSpeed": api_value})

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set vane position (accepts UI label, sends API value)."""
        if swing_mode.lower() not in (self.swing_modes or []):
            raise ServiceValidationError("Select a supported vane position")
        api_value = UI_TO_API_VANE[swing_mode.lower()]
        _LOGGER.debug("Setting swing mode: UI '%s' -> API '%s'", swing_mode, api_value)
        await self._send_command_and_refresh({"airDirection": api_value})

    async def async_turn_on(self) -> None:
        """Turn the entity on.

        Restores the last mode the user explicitly set if we remember it,
        otherwise falls back to whatever the device reports (or COOL if
        the device is currently OFF).
        """
        adapter = self.device.zone_data.get("adapter", {})
        device_data = self.device.control_data

        last = recall_last_hvac_mode(self.hass, self._attr_unique_id, self.hvac_modes)
        if last is not None:
            operation_mode = HVAC_TO_KUMO_MODE.get(last, OPERATION_MODE_COOL)
        else:
            operation_mode = device_data.get(
                "operationMode", adapter.get("operationMode", OPERATION_MODE_COOL)
            )
            # Never send back off, or a mode this does not know. autoHeat and
            # autoCool are what auto is doing, not modes to set: send auto.
            if operation_mode in (OPERATION_MODE_AUTO_HEAT, OPERATION_MODE_AUTO_COOL):
                operation_mode = OPERATION_MODE_AUTO
            elif operation_mode not in KUMO_TO_HVAC_MODE or (
                operation_mode == OPERATION_MODE_OFF
            ):
                operation_mode = OPERATION_MODE_COOL

        commands = {"operationMode": operation_mode}

        sp_cool = device_data.get("spCool", adapter.get("spCool"))
        sp_heat = device_data.get("spHeat", adapter.get("spHeat"))

        if sp_cool is not None:
            commands["spCool"] = sp_cool
        if sp_heat is not None:
            commands["spHeat"] = sp_heat

        self.device.validate_command(commands)
        await self._send_command_and_refresh(commands, preserve={"spHeat", "spCool"})

    async def async_turn_off(self) -> None:
        """Turn the entity off."""
        await self._send_command_and_refresh({"operationMode": OPERATION_MODE_OFF})
