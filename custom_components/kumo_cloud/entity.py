"""Base entity for the Kumo Cloud integration."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import (
    KumoCloudConfigEntry,
    KumoCloudDataUpdateCoordinator,
    KumoCloudDevice,
)


class KumoCloudEntity(CoordinatorEntity[KumoCloudDataUpdateCoordinator]):
    """Base for every Kumo Cloud entity.

    Provides shared device_info so climate + sensors for the same indoor
    unit group under one HA device, and enables `has_entity_name` so each
    entity's friendly name composes with the device name automatically.
    """

    _attr_has_entity_name = True

    def __init__(self, device: KumoCloudDevice) -> None:
        """Initialize with the device wrapper (carries the coordinator)."""
        super().__init__(device.coordinator)
        self.device = device

    @property
    def available(self) -> bool:
        """Retain entity IDs on removal, but stop publishing the old readings."""
        return super().available and bool(self.device.zone_data)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info shared by every entity for this unit."""
        zone_data = self.device.zone_data
        device_data = self.device.device_data
        model_info = device_data.get("model") or {}

        return DeviceInfo(
            identifiers={(DOMAIN, self.device.device_serial)},
            name=zone_data.get("name", "Kumo Cloud Device"),
            manufacturer="Mitsubishi Electric",
            model=model_info.get("materialDescription") or model_info.get("material"),
            sw_version=model_info.get("serialProfile"),
            serial_number=device_data.get("serialNumber") if device_data else None,
        )


@callback
def async_track_devices(
    entry: KumoCloudConfigEntry,
    discover: Callable[[str, str, bool], None],
) -> None:
    """Scan the initial inventory and each completed poll, skipping pushes and partial reads."""
    coordinator = entry.runtime_data
    last_revision = -1

    @callback
    def scan() -> None:
        nonlocal last_revision
        if coordinator.stopping or coordinator.site_revision == last_revision:
            return
        last_revision = coordinator.site_revision
        for zone in coordinator.zones:
            adapter = zone.get("adapter") or {}
            if serial := adapter.get("deviceSerial"):
                discover(zone["id"], serial, bool(adapter.get("hasSensor")))

    scan()
    entry.async_on_unload(coordinator.async_add_listener(scan))
