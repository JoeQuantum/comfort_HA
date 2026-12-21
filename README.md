# Mitsubishi Comfort Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)

Home Assistant integration for Mitsubishi Electric climate systems that use the
Kumo Cloud / Comfort cloud service (API v3). Provides full climate control,
multi-zone support, and per-zone temperature, humidity, diagnostic, and
wireless-sensor entities.

## Features

- Full climate control: target temperature, HVAC mode, fan speed, vane position
- Heat, Cool, Dry, Fan-only, and Auto (HEAT_COOL) modes with dual setpoints in Auto
- Per-zone temperature and humidity sensor entities
- Wireless sensor support (PAC-USWHS003-TH-1): battery, signal strength,
  temperature, humidity — auto-detected via the zone's `hasSensor` flag
- Diagnostic sensors: WiFi adapter firmware version, WiFi signal strength,
  filter maintenance reminders
- Fan speed and vane position labels (no raw API strings
  surfacing in the UI)
- Mitsubishi-accurate Fahrenheit/Celsius conversion (no setpoint drift)
- `HVACAction.IDLE` reported when a zone is at setpoint, so tiles, energy
  dashboards, and automations don't see a unit as always heating/cooling
- Live updates over the Comfort cloud's push channel (Socket.IO), the same one
  the Comfort app uses, with the one-minute poll kept as the fallback
- Command caching to prevent state bouncing while the cloud API catches up
  (the API can lag the actual device by up to a minute)
- Automatic token refresh, rate-limit handling with exponential backoff,
  graceful degradation through transient API failures
- Remembers the last HVAC mode you set, so toggling a unit off and back on
  through the HA UI restores your previous mode instead of defaulting to cool
- DHCP discovery: when a Mitsubishi WiFi adapter joins the LAN, HA's
  "Discovered" panel surfaces the integration as a setup prompt
- HA Download Diagnostics support on the integration and device pages,
  with credentials, tokens, serials, and MACs redacted

## Supported devices

Any Mitsubishi Electric indoor unit paired with a Kumo Cloud / Comfort cloud
adapter and visible through the Mitsubishi Comfort app. Optional
PAC-USWHS003-TH-1 wireless temperature/humidity sensors are detected
automatically.

## Installation

### HACS (recommended)

1. Install [HACS](https://hacs.xyz) if you haven't already
2. Go to **HACS → Integrations → ⋮ menu → Custom repositories**
3. Add `JoeQuantum/comfort_HA` with category **Integration**
4. Search for **Mitsubishi Comfort** and install
5. Restart Home Assistant

### Manual

1. Copy `custom_components/kumo_cloud/` into your Home Assistant
   `config/custom_components/` directory
2. Restart Home Assistant

## Configuration

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **Mitsubishi Comfort**
3. Enter your Kumo Cloud / Comfort app credentials and optionally select **Sensors only**
4. Select a site if your account has more than one

Each site has its own entry. To add another site, repeat **Add Integration**
with the same account and choose an unconfigured site. A renamed site keeps
its original identity and your entry title. Existing entries keep their
identifiers. Sites share an account cooldown while each entry manages its
own login, monitoring options and reloads. Reauthentication checks access
to the original site.

All zones in the selected site are discovered automatically. New units and
wireless sensors appear on the next successful site poll without a reload.

The password is used only during sign-in. Home Assistant stores the account
name, site and token pair. Protect your configuration and backups accordingly.
Existing passwords are removed from the active entry once its saved tokens work.
Older backups may still contain them. If tokens are missing or revoked, use
the Home Assistant reauthentication prompt to keep the same entities.

If a Mitsubishi WiFi adapter is already on your network when HA boots, the
integration will also appear in **Settings → Devices & Services → Discovered**
as a one-click setup prompt.

### Use cloud sensors with local climate control

Climate and sensors are enabled by default. Choose **Sensors only** at
setup or under **Settings → Devices & services → Mitsubishi Comfort →
Configure** for the cloud entry. Reassign automations and dashboard
controls that target the cloud thermostat before switching. The entry
reloads and stops providing the cloud climate entity. Switch back to
restore it with the same unique ID.

Sensor IDs stay the same. Polling, Socket.IO, diagnostics and supported
wireless sensors continue to work. A cloud outage can still make these
sensors unavailable. The built-in LAN integration is optional and manages
its own entities. This integration never sends a failed local command
through the cloud.

## Entities created

Per zone:

| Entity | Notes |
|---|---|
| `climate.<zone>` | Full climate control. Exposes `current_temperature`, `current_humidity` (when the API reports it), target setpoint(s), HVAC mode, fan speed, vane position |
| `sensor.<zone>_temperature` | Room temperature |
| `sensor.<zone>_humidity` | Room humidity (when reported) |
| `sensor.<zone>_firmware` | WiFi adapter firmware version (diagnostic) |
| `sensor.<zone>_wifi_signal` | WiFi adapter RSSI (diagnostic) |
| `sensor.<zone>_filter_reminder` | Next filter maintenance date (diagnostic) |

When a PAC-USWHS003-TH-1 wireless sensor is attached:

| Entity | Notes |
|---|---|
| `sensor.<zone>_wireless_sensor_battery` | Battery level |
| `sensor.<zone>_wireless_sensor_signal` | Wireless sensor RSSI |
| `sensor.<zone>_wireless_sensor_temperature` | Wireless sensor temperature |
| `sensor.<zone>_wireless_sensor_humidity` | Wireless sensor humidity |

All entities for a given indoor unit are grouped under a single HA device. The device page shows the vendor model description (falling back to the material code), the unit's firmware (`serialProfile`), and the serial number reported by the Comfort cloud.

## Behavior notes

### Availability

If an adapter disappears or is replaced, its entities become unavailable.
The same adapter returning to its zone reuses the original entities.
An invalid wireless temperature or humidity reading and a filter reminder
without a valid time zone show as unknown until valid data arrives.

The thermostat becomes unavailable when a site poll or its device-detail
refresh fails, or when its zone/device data is missing. Cached commands do
not count as a successful refresh.

Some working units are incorrectly reported as disconnected by the cloud.
When the connection flag is false or missing, the integration accepts the
device response's `updatedAt` timestamp as a fallback for up to five minutes.
Repeatedly fetching the same old response does not extend that window.
Missing, invalid, timezone-less, or future timestamps cannot override an
offline flag. With normal one-minute polling, expiration is reflected on
the next poll. This is a bounded cloud-telemetry heuristic, not a direct
network reachability check.

### Live updates

After setup, the integration also connects to the Comfort cloud's Socket.IO
service, the push channel the Comfort app uses, and subscribes to each polled
unit. Device changes (room temperature, setpoints, mode, fan, vane and the
connection flag) then reach Home Assistant within seconds instead of at the next
poll, and a pushed reading that matches a pending command confirms it.

The one-minute poll keeps running unchanged and stays the source of truth:

- A push only updates a unit that already has polled data, and it never makes
  an entity available on its own. Availability still follows the poll (see
  Availability above); a failed poll makes entities unavailable even while
  pushes arrive.
- A pushed reading older than the polled one (by `updatedAt`), or older than the
  last applied push (by the event's send time), is ignored. A push supersedes a
  poll or command readback that started before it. A `null` pushed value never
  replaces a polled one. If an older poll or command readback omits humidity,
  Home Assistant keeps the newer reading, including 0%. A newer snapshot can
  still clear the reading.
- When the socket drops or cannot connect, the integration reconnects with
  backoff from 2 s up to 60 s, and the poll alone keeps entities current in
  the meantime. A token the socket rejects gets one shared refresh; an account
  that needs reauthentication waits for the poll's reauthentication flow.

Download Diagnostics shows the push connection state and event count.

### HVAC idle inference

The Kumo Cloud V3 API does not expose a "compressor running" signal — only the
configured operation mode and power state. Without inference, `hvac_action`
would report `HEATING`/`COOLING` continuously whenever a unit is on in that
mode, which is wrong for tile glow, energy dashboards, history graphs, and any
automation keyed on `hvac_action`.

The integration infers `HVACAction.IDLE` from the current vs. target
temperature delta: in HEAT, COOL, AUTO_HEAT, and AUTO_COOL, it flips to `IDLE`
once the room is past setpoint by 1.0 °F. This is a proxy — inverter mini
splits modulate, so a unit reading `IDLE` may still be drawing a small amount
of power.

### Polling and diagnostics

Each site shares four concurrent reads. Device details go first. A healthy
unit can publish while another unit waits. The site has a 45-second read
budget. A rate limit pauses requests on the same account, including token
refresh. Short waits allow up to two retries with jitter. Longer waits
defer work to a later poll and commands can fail during the cooldown.

Downloaded diagnostics show versions, the latest update source, successful
poll and push times and an availability reason for each unit. Compare the
accepted room temperature with the zone adapter before synchronization and
any wireless sensor. The reported display offset is shown without applying
a correction.

### Command caching

Cloud writes to one unit wait five seconds after the previous attempt.
Compatible queued changes can share one request. Mode changes and conflicting
values keep their order. Other units have independent queues.

The Comfort cloud API can take up to a minute to reflect a command. After the
cloud accepts a setting, the climate entity displays it while waiting for a
matching device reading. Pending settings are kept separately from telemetry
and expire after two minutes, even if `updatedAt` is missing or malformed.
Rejected commands do not become pending state, and a timed-out command is not
automatically resent because the cloud may already have accepted it.
Overlapping polls and command readbacks use a shared request sequence so an
older response cannot overwrite newer readings or availability.

When a successful site poll no longer lists a unit, the integration clears
its pending settings and fails any commands still waiting to be sent.
If the unit returns, mode changes use its newly reported targets. A failed
poll alone does not clear pending settings.

Combined `climate.set_temperature` calls validate the requested HVAC mode and
temperature together, then submit one command. For example, a call with
`hvac_mode: heat` sets the heating target even when the unit is currently cooling
or off.

Temporary failures or empty responses from the optional device-profile endpoint
retain the last valid capabilities and temperature limits, allowing controls to
continue working. A successful profile refresh replaces the cached profile.

Every outgoing setpoint, including the other target preserved on a mode
change, must be finite, within the device limits and on a 0.5 °C step.
An invalid auto range stops the entire command. For increment errors the
integration reports which target needs correction without logging the
cloud response.

### Command scheduling

Each indoor unit waits five seconds after a cloud write attempt before the next
write. Different units can send concurrently. Independent changes waiting for
the same unit can share a request. Conflicting values and mode changes stay in
order. A mode change picks up accepted targets at dispatch time. Cancelling a
queued call withdraws it. Once dispatched, the request finishes independently
and is never replayed because a caller cancelled.

### Temperature conversion

Mitsubishi systems store temperatures in 0.5 °C steps but use a proprietary
Fahrenheit-to-Celsius mapping that diverges from standard arithmetic at
several setpoints (64–66 °F and 69–72 °F). The integration uses Mitsubishi's
lookup table for setpoints and display, eliminating the ~1 °F drift that
standard rounding causes for Fahrenheit users. Values outside the lookup
table fall back to standard conversion.

The indoor temperature sensor and thermostat both display 22 °C as 71 °F.
Before 1.5.1, the standalone sensor reported 71.6 °F for that reading.
Check automations with Fahrenheit thresholds near the old values. A sensor
set explicitly to Celsius retains the original reading. The optional wireless
sensor measures a separate temperature and uses Home Assistant’s conversion.

When Home Assistant uses Celsius, readings and setpoints stay in Celsius and
use 0.5 °C setpoint steps. Changing HA's unit system updates the climate entity's
conversion behavior without requiring a reload. Fractional Fahrenheit inputs
use the nearest whole Fahrenheit entry within the table. For example,
68.9 °F selects 69 °F, which Mitsubishi maps to 21 °C.

### Authentication failures

An authenticated request rejected with 401 or 403 gets one token refresh and
one retry. Concurrent requests share token rotation, and replacement tokens
are saved to the config entry. If authentication still fails, Home Assistant
prompts for reauthentication. This applies to polling and command requests;
network failures remain connection errors.

## Comparison to other Mitsubishi integrations

Several Home Assistant integrations talk to Mitsubishi mini-splits. They make
different tradeoffs; pick whichever matches your setup.

### vs. [Home Assistant's built-in Mitsubishi Comfort integration](https://www.home-assistant.io/integrations/mitsubishi_comfort/)

The built-in `mitsubishi_comfort` integration was introduced in Home Assistant
2026.6. It polls and controls indoor units directly over your local network.
During setup, it uses your Kumo Cloud account to discover devices and retrieve
their local credentials.

**Choose the built-in integration** if Home Assistant can reach your units over
the local network and you want local control. Updates ship with Home Assistant.

**Choose this integration** if you need cloud control without direct network
access to your units, or if you want these features:
- Per-zone **standalone temperature and humidity sensor entities**, independent
  of the climate entity — usable in history graphs, templates, and automations
  without `state_attr()` indirection
- **Wireless sensor (PAC-USWHS003-TH-1) entities**: battery, signal strength,
  temperature, humidity
- **Filter maintenance reminder** sensor
- **WiFi adapter firmware and signal strength** as diagnostic sensors
- **Last-mode memory** across off/on cycles

Different domain names (`kumo_cloud` vs `mitsubishi_comfort`) mean both can be
installed simultaneously without conflict.

### vs. [dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo)

`hass-kumo` is the long-running community integration. Architecturally it's
**local-first**: it controls units over your LAN via the encrypted CoAP
protocol (using the [`pykumo`](https://github.com/dlarrick/pykumo) library),
with the Kumo Cloud contacted only during initial setup.

**Choose `hass-kumo` if you want:**
- **Local control** — no cloud round-trips during normal operation; works
  during internet outages
- **Outdoor temperature** reporting from a Kumo Station accessory
- The Mitsubishi Kumo Station thermostat hub features

**Choose this integration if you want:**
- **Pure cloud setup** with no LAN requirements — your HA instance and your
  mini-splits don't need to be on the same network
- Standalone per-zone sensor entities (in `hass-kumo` these live on the
  climate entity's attributes)
- **Filter maintenance reminders**
- No `pykumo` dependency

Different domain names (`kumo_cloud` vs `kumo`) mean both can be installed
simultaneously without conflict.

## Fan Speed Reference

These are the default label mappings. The integration honors explicit
profile exclusions for automatic fan speed, fixed vane positions and
swing. A speed count alone cannot identify the names of the supported
speeds. Compare the choices with your model’s Comfort app and remote.

| HA Label | Comfort App | API Value |
|----------|-------------|-----------|
| auto     | Auto        | auto      |
| quiet    | Quiet       | superQuiet |
| low      | Low         | quiet     |
| medium   | Medium      | low       |
| high     | High        | powerful  |
| powerful | Powerful    | superPowerful |

## Vane Position Reference

| HA Label | Comfort App | API Value |
|----------|-------------|-----------|
| auto     | Auto        | auto      |
| swing    | Swing       | swing     |
| lowest   | Lowest      | vertical  |
| low      | Low         | midvertical |
| middle   | Middle      | midpoint  |
| high     | High        | midhorizontal |
| highest  | Highest     | horizontal |

## Credits

### Individual contributors

- [jjustinwilson](https://github.com/jjustinwilson/comfort_HA) — Original integration and V3 API reverse engineering
- [ekiczek](https://github.com/ekiczek/comfort_HA) — Mitsubishi F/C temperature lookup tables (PR #23, hass-kumo PR #199)
- [smack000](https://github.com/smack000/comfort_HA) — Command caching, coordinator refactor, sensor entities, auto heat/cool mode
- [tw3rp](https://github.com/jjustinwilson/comfort_HA/pull/2#issuecomment-2974732965) — Dual setpoint support for auto heat/cool, improved entity availability, API rate limiting with exponential backoff
- [greginno](https://github.com/jjustinwilson/comfort_HA/issues/26) — Reported and prototyped the `current_humidity` property mapping
- [mataiwilson](https://github.com/jjustinwilson/comfort_HA/pull/29) — Identified and fixed the swallowed `KumoCloudAuthError` in `login()`

### Patterns adapted from sibling projects

- [dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo) — Diagnostics support, last-HVAC-mode memory pattern, DHCP MAC prefixes, pre-commit configuration, temperature-module extraction.
- [EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws) (MIT) — Kumo Cloud Socket.IO endpoint, subscription events, and the reconnect and token-rejection handling used for live updates.
- HA Core [mitsubishi_comfort](https://github.com/home-assistant/core/tree/dev/homeassistant/components/mitsubishi_comfort) (by [@nikolairahimi](https://github.com/nikolairahimi)) — `KumoCloudEntity` base class, `ConfigEntry.runtime_data` migration, `hvac_action` lookup-table style.

## License

MIT — see [LICENSE](LICENSE).

### Troubleshooting incomplete adapters

If a paired adapter lacks a serial number on three successful site polls,
Home Assistant raises one Repairs warning for the entry. Other units keep
working. Verify the pairing in Comfort and reload the entry to discover
entities that were missing at setup. A complete poll clears the warning.

The cloud integration continues to infer idle from temperatures. A boolean
standby value in a push, if present, is recorded with its timestamp for
diagnosis only. Neither inferred idle nor standby establishes compressor
operation.
