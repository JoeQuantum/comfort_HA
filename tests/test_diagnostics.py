"""Diagnostic exports redact identities in both field values and map keys."""

import json
from copy import deepcopy
from types import SimpleNamespace

from helpers import IntegrationTestCase

from custom_components.kumo_cloud.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)


class DiagnosticsTests(IntegrationTestCase):
    async def test_account_and_device_map_identifiers_are_redacted_without_mutation(
        self,
    ):
        self.coordinator.devices["unit-a"].update(
            serialNumber="serial-secret",
            cryptoSerial="crypto-secret",
            macAddress="mac-secret",
            ssid="ssid-secret",
            ipAddress="ip-secret",
            nested={"unit-a": {"email": "nested@example.invalid"}},
        )
        self.coordinator.device_statuses["unit-a"] = {
            "firmwareVersion": "1.2.3",
            "routerSsid": "router-secret",
        }
        self.coordinator.wireless_sensors["unit-a"] = {"temperature": 22, "battery": 75}
        self.coordinator.zone_notifications["zone-a"] = {
            "filterDirtyReminderInterval": 90
        }
        data = {
            "username": "test@example.invalid",
            "password": "password-secret",
            "access_token": "access-secret",
            "refresh_token": "refresh-secret",
            "site_id": "site-secret",
        }
        entry_dict = {
            "unique_id": "test@example.invalid",
            "title": "My private property",
            "data": data,
            "version": 1,
        }
        entry = SimpleNamespace(
            runtime_data=self.coordinator, as_dict=lambda: entry_dict
        )
        original_devices = deepcopy(self.coordinator.devices)
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        encoded = json.dumps(result)
        for secret in [
            "unit-a",
            "zone-a",
            "Bedroom",
            "serial-secret",
            "crypto-secret",
            "mac-secret",
            "ssid-secret",
            "ip-secret",
            "router-secret",
            "nested@example.invalid",
            "My private property",
            *data.values(),
        ]:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, encoded)
        self.assertEqual(result["devices"]["device_1"]["roomTemp"], 22)
        self.assertEqual(
            result["device_statuses"]["device_1"]["firmwareVersion"], "1.2.3"
        )
        self.assertEqual(result["wireless_sensors"]["device_1"]["battery"], 75)
        self.assertIn("zone_1", result["zone_notifications"])
        self.assertEqual(self.coordinator.devices, original_devices)
        self.assertEqual(entry_dict["unique_id"], "test@example.invalid")

    async def test_device_diagnostics_redact_name_and_nested_identifiers(self):
        entry = SimpleNamespace(runtime_data=self.coordinator)
        device = SimpleNamespace(
            identifiers={("kumo_cloud", "unit-a")},
            name="Private bedroom",
            model="Model X",
            sw_version="1.2.3",
            manufacturer="Mitsubishi",
        )
        result = await async_get_device_diagnostics(self.hass, entry, device)
        encoded = json.dumps(result)
        self.assertNotIn("unit-a", encoded)
        self.assertNotIn("Private bedroom", encoded)
        self.assertEqual(result["device_info"]["model"], "Model X")
        self.assertEqual(result["device_data"]["roomTemp"], 22)

    async def test_real_config_entry_and_nested_readonly_mappings_are_redacted(self):
        from types import MappingProxyType

        from homeassistant.config_entries import ConfigEntry

        entry = ConfigEntry(
            data={
                "username": "real@example.invalid",
                "password": "password-secret",
                "nested": MappingProxyType({"refresh_token": "refresh-secret"}),
            },
            discovery_keys=MappingProxyType({}),
            domain="kumo_cloud",
            minor_version=1,
            options={},
            source="user",
            subentries_data=[],
            title="Private home",
            unique_id="real@example.invalid",
            version=1,
        )
        entry.runtime_data = self.coordinator
        encoded = json.dumps(await async_get_config_entry_diagnostics(self.hass, entry))
        for secret in (
            "real@example.invalid",
            "password-secret",
            "refresh-secret",
            "Private home",
        ):
            self.assertNotIn(secret, encoded)
        self.assertEqual(entry.data["password"], "password-secret")

    async def test_real_discovery_keys_do_not_expose_mac_or_hostname_after_serialization(
        self,
    ):
        from types import MappingProxyType

        import orjson
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.helpers.discovery_flow import DiscoveryKey

        mac = "aa:bb:cc:dd:ee:ff"
        hostname = "private-bedroom-adapter.local"
        for key in (mac, (mac, hostname)):
            with self.subTest(key=key):
                discovery = DiscoveryKey(domain="dhcp", key=key, version=1)
                entry = ConfigEntry(
                    data={
                        "username": "real@example.invalid",
                        "password": "password-secret",
                    },
                    discovery_keys=MappingProxyType({"dhcp": (discovery,)}),
                    domain="kumo_cloud",
                    minor_version=1,
                    options={},
                    source="dhcp",
                    subentries_data=[],
                    title="Private home",
                    unique_id="real@example.invalid",
                    version=1,
                )
                entry.runtime_data = self.coordinator
                result = await async_get_config_entry_diagnostics(self.hass, entry)
                encoded = orjson.dumps(result).decode()
                for secret in (
                    mac,
                    hostname,
                    "real@example.invalid",
                    "password-secret",
                    "Private home",
                ):
                    self.assertNotIn(secret, encoded)
                self.assertEqual(result["config_entry"]["source"], "dhcp")
                self.assertEqual(result["devices"]["device_1"]["roomTemp"], 22)
                self.assertIs(entry.discovery_keys["dhcp"][0], discovery)
                self.assertEqual(discovery.key, key)

    async def test_sources_readings_and_failures(self):
        entry = SimpleNamespace(runtime_data=self.coordinator, as_dict=dict)
        self.api.get_device_details.side_effect = lambda _: {"roomTemp": 23, "connected": True}
        await self.coordinator.async_refresh()
        self.coordinator.device_statuses["unit-a"] = {"roomTempDisplayOffset": 0}
        self.coordinator.wireless_sensors["unit-a"] = {"temperature": 24}
        self.coordinator.apply_push_update("unit-a", {"roomTemp": 25})
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        self.assertTrue(all(result["versions"].values()))
        obs = result["observations"]["device_1"]
        self.assertEqual(obs["source"], "push")
        self.assertTrue(obs["last_push"] and obs["last_poll"])
        self.assertEqual(obs["device_room_temp"], 25)
        self.assertEqual(obs["adapter_room_temp"], 22)
        self.assertEqual(obs["wireless_temperature"], 24)
        self.assertEqual(obs["roomTempDisplayOffset"], 0)
        self.assertIsNone(obs["unavailable_reason"])
        await self.coordinator.async_refresh_device("unit-a")
        self.assertEqual(self.coordinator.observations["unit-a"]["source"], "readback")
        self.api.get_device_details.side_effect = TimeoutError
        await self.coordinator.async_refresh()
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        obs = result["observations"]["device_1"]
        self.assertEqual(obs["unavailable_reason"], "device_refresh_failed_or_empty")
        self.assertNotIn("unit-a", json.dumps(result))

    async def test_the_options_in_effect_are_listed(self):
        entry = SimpleNamespace(runtime_data=self.coordinator, as_dict=dict)
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        self.assertIs(result["sensors_only"], False)
        self.assertIs(result["resend_undone"], False)
        self.coordinator.resend_undone = True
        result = await async_get_config_entry_diagnostics(self.hass, entry)
        self.assertIs(result["resend_undone"], True)

    async def test_logs_omit_identifiers_and_untrusted_failure_text(self):
        from custom_components.kumo_cloud.api import KumoCloudConnectionError

        self.api.get_device_details.side_effect = KumoCloudConnectionError("private-response")
        with self.assertLogs("custom_components.kumo_cloud", "DEBUG") as logs:
            self.coordinator.apply_push_update("unit-a", {"fanSpeed": "unset"})
            self.assertTrue(self.entity.fan_mode)
            await self.coordinator.async_refresh_device("unit-a")
        self.assertNotIn("unit-a", str(logs.output))
        self.assertNotIn("private-response", str(logs.output))

    async def test_nonzero_display_offset_is_informational(self):
        entry = SimpleNamespace(runtime_data=self.coordinator, as_dict=dict)
        for offset in (-1.5, 1.5):
            with self.subTest(offset=offset):
                self.coordinator.device_statuses["unit-a"] = {
                    "roomTempDisplayOffset": offset
                }
                exported = await async_get_config_entry_diagnostics(self.hass, entry)
                readings = exported["observations"]["device_1"]
                self.assertEqual(readings["roomTempDisplayOffset"], offset)
                self.assertEqual(readings["device_room_temp"], 22)
                self.assertEqual(readings["displayed_room_temp"], 22)
                self.assertEqual(self.device.room_temperature, 22)
                self.api.send_command.assert_not_awaited()
