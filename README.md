# Mitsubishi Comfort for Home Assistant

Control Mitsubishi Electric indoor units through **Mitsubishi Comfort (Kumo Cloud)**
even when Home Assistant is on a different network. Each zone gets a
thermostat and separate sensors for dashboards and automations. Already
control your units locally? Choose
[**Sensors only**](#use-cloud-sensors-with-local-climate-control) to keep
your existing thermostats and add cloud readings.

[Install](#install) · [Set up a site](#set-up-a-site) · [Upgrade](#upgrade) · [Entities](#entities) · [Automation examples](#automation-examples) · [Troubleshooting](#troubleshooting)

**Before you start**, check that you can see your units in the Comfort app.
You need Home Assistant 2025.1.0 or newer, your Comfort account email and
password, and internet access. This community integration uses the Kumo
Cloud v3 service for both readings and commands.

## Choose how to control your units

Two integrations share the name **Mitsubishi Comfort**. This repository
provides the cloud integration (`kumo_cloud`). Home Assistant also offers a
[built-in local integration](https://www.home-assistant.io/integrations/mitsubishi_comfort/)
(`mitsubishi_comfort`) that communicates directly with reachable units
after setup.

| What you want | What to set up |
| --- | --- |
| Control a site through the cloud, including a remote property | Install this integration and leave **Sensors only** unchecked. |
| Keep local thermostats and add cloud readings, such as a wireless sensor's battery level | Use the built-in integration for control and enable **Sensors only** here. |
| Use local control without cloud monitoring | Set up the built-in integration on Home Assistant 2026.6 or newer. |

The setting applies to a whole site. You can keep local controls at home
and use cloud controls at a second property.

## Install

Choose one method below. For Marketplace or HACS, use this repository URL.

```text
https://github.com/JoeQuantum/comfort_HA
```

### Marketplace · Home Assistant 2026.11 and newer

[Open this repository in Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=JoeQuantum&repository=comfort_HA&category=integration)
or add it manually.

1. As an administrator, open **Settings → Marketplace → Add from link**.
2. Paste the repository URL into **GitHub link** and select **Add**.
   Connect GitHub if prompted. If asked for a type, choose **Integration**.
3. Open **Mitsubishi Comfort** by **JoeQuantum** and select **Install**.
   Restart Home Assistant if prompted, then [set up a site](#set-up-a-site).

Already installed through HACS? [Marketplace migrates existing installations](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs)
when you upgrade Home Assistant.

### HACS · Earlier Home Assistant versions

1. In [HACS](https://www.hacs.xyz/), open **⋮ → Custom repositories**.
2. Paste the repository URL, select **Integration**, then select **Add**.
3. Find **Mitsubishi Comfort**, download it and restart Home Assistant.

### Manual installation

Download [kumo_cloud.zip from the latest release](https://github.com/JoeQuantum/comfort_HA/releases/latest/download/kumo_cloud.zip).
Extract it into the `custom_components` folder beside `configuration.yaml`.
Create that folder if needed. Check the resulting layout, then restart Home Assistant.

```text
config/
├── configuration.yaml
└── custom_components/
    └── kumo_cloud/
        ├── __init__.py
        ├── manifest.json
        └── …
```

## Set up a site

1. [Start cloud setup](https://my.home-assistant.io/redirect/config_flow_start/?domain=kumo_cloud)
   or open **Settings → Devices & services → Add integration** and search
   for **Mitsubishi Comfort**. The cloud setup form includes **Sensors only**.
2. Enter the email and password you use in the Comfort app. Select
   **Sensors only** if you want monitoring without cloud controls.
3. Choose a site if prompted. Look for an entry named after your site,
   such as **Kumo Cloud - Home**. Check its devices and readings against
   the Comfort app.

Home Assistant may discover a Wi-Fi adapter on your network and offer the
first setup automatically. You can always start setup manually. No YAML
configuration is required.

**More than one site?** Add the integration again with the same account.
Only unconfigured sites appear. Each site has its own options and can
reload independently. Multi-site setup has been tested with simulated
sites. After a restart, check that all your sites stay signed in.

### Use cloud sensors with local climate control

Before switching an existing site, point dashboard controls and automations
at the local thermostat for each unit. In **Settings → Devices & services →
Mitsubishi Comfort**, choose **Configure** on the cloud entry, enable
**Sensors only** and save.

The site reloads. The cloud thermostats stop providing controls, and the
sensor IDs stay the same. Cloud readings still need internet access.
A failed local command never triggers a cloud command. Clear **Sensors only**
to restore the cloud thermostats with their original unique IDs.

## Upgrade

Use your installation method to update the integration, then restart Home
Assistant. For a manual update, replace the `kumo_cloud` folder with the
one from the new ZIP. **Keep the existing site entry** to preserve entity
IDs, dashboard cards and automations.

- **Coming from a version before 1.5.1?** Check Fahrenheit thresholds
  on the indoor temperature sensor. At 22 °C it now shows **71 °F**,
  matching the thermostat. Earlier versions showed 71.6 °F. An automation
  that triggers above 71.5 °F will no longer fire at that reading.
  Celsius readings and setpoints are unchanged.
- **Coming from 1.4.x?** Follow Home Assistant's sign-in prompt if it
  appears. After verifying the saved tokens, the integration removes the old
  password from the entry. Older backups may still contain it.

See the [changelog](CHANGELOG.md) for version-specific changes.

## Entities

Open an indoor unit's device page to find its entities. Home Assistant
generates the entity IDs from your installation, so copy the IDs from
that page when writing automations.

| Entity | What it provides |
| --- | --- |
| Climate | A thermostat with the modes and controls available for that unit. Omitted in **Sensors only** mode. |
| Temperature and Humidity | Separate indoor readings for graphs and automations. Humidity depends on the unit reporting it. |
| Firmware and WiFi Signal | The Wi-Fi adapter's firmware version and signal strength (dBm). |
| Filter Reminder | When Comfort **last sent** a filter reminder. Check `reminders_enabled` and `reminder_interval_days` for the reported settings. |
| Wireless Sensor Temperature and Humidity | Readings from the optional PAC-USWHS003-TH-1 at its own location. |
| Wireless Sensor Battery and Signal | The wireless sensor's battery percentage and signal strength in dBm. |

New indoor units and attached wireless sensors appear on the next successful
site poll. If an adapter disappears or is replaced, its old entities become
unavailable. The same adapter returning to its zone reuses its entities.
Kumo Station outdoor readings are outside the scope of this cloud integration.

## Thermostat controls

Supported modes include Heat, Cool, Dry, Fan only, Heat/Cool and Off.
Mitsubishi Auto appears as **Heat/Cool** (`heat_cool`) with a lower heating
target and an upper cooling target. Turning a unit back on restores the
last supported mode you selected in Home Assistant when available. That
memory survives an integration reload and clears on a Home Assistant restart.

- **Temperature targets** use 0.5 °C or 1 °F steps. The thermostat and indoor
  temperature sensor use Mitsubishi's Fahrenheit table. For example,
  68.9 °F rounds to 69 °F and selects 21 °C. The wireless sensor uses
  Home Assistant's standard conversion. You can set the indoor sensor
  to Celsius in its entity settings to see the original reading.
- **Fan** options can include `auto`, `quiet`, `low`, `medium`, `high` and
  `powerful`. **Swing** controls the vane with `auto`, `swing`, `lowest`,
  `low`, `middle`, `high` and `highest`. Choices depend on the device
  profile. Check the unit's controls before using a value in an automation.
- **Activity** (`hvac_action`) is an estimate. The integration compares
  room and target temperatures to infer heating, cooling and idle. Use
  a power meter to measure energy use.

When writing automations, use Home Assistant's labels. For example,
`medium` fan speed appears as `low` in the cloud diagnostics. See the
[fan and vane mappings](custom_components/kumo_cloud/climate.py) for the
full translation.

### Automation examples

These are individual Home Assistant actions. Replace `climate.living_room`
with your cloud thermostat's entity ID. Use temperatures in your Home
Assistant unit system and within the unit's supported range.

**Set Heat mode and a 71 °F target** on a Fahrenheit system. Sending the mode and
target together applies them in one command, even when the unit is off.

```yaml
action: climate.set_temperature
target:
  entity_id: climate.living_room
data:
  hvac_mode: heat
  temperature: 71
```

**Set an Auto range of 19 °C to 25.5 °C** on a Celsius system.
The heating target must be below the cooling target.

```yaml
action: climate.set_temperature
target:
  entity_id: climate.living_room
data:
  hvac_mode: heat_cool
  target_temp_low: 19
  target_temp_high: 25.5
```

## Troubleshooting

### Readings are delayed or unavailable

The integration receives live changes through Socket.IO and polls each
site every minute. If the live connection drops, polling continues while
the integration reconnects. After a failed site refresh, a successful
poll restores availability.

| Symptom | What to check |
| --- | --- |
| All units at one site are unavailable | Check internet access and the Comfort app. Look for a Home Assistant sign-in prompt. Cloud rate limits can pause requests for every site on the same account. |
| One thermostat is unavailable | Check the adapter and the unit in Comfort. A failed device refresh can affect just that thermostat. If the cloud reports a missing or false connection flag, a valid device timestamp can keep it available for up to five minutes. |
| A reading is `unknown` | The cloud may have omitted a value. Invalid wireless readings and filter timestamps without a time zone clear until valid data arrives. A genuine zero is valid. |
| A unit is missing or Repairs reports an incomplete adapter | Verify the zone pairing in Comfort. Three successful polls with no serial number for the same adapter trigger a warning. A complete poll clears it and discovers the unit. |
| Thermostats are missing but sensors work | Check **Sensors only** in the site's options. |

### A command is slow or the target changes back

Each unit waits five seconds between cloud write attempts. Compatible
changes can share a request, and other units can respond independently.
Once the cloud accepts a change, the thermostat displays the requested
value until the unit confirms it or two minutes pass.

If a request times out, check the app or wait for a fresh reading before
trying again. The unit may already have acted on it. The integration
doesn't automatically resend an uncertain command. If a site poll confirms
a unit has disappeared, the integration clears its pending and queued changes.

### Comfort rejects a temperature change

Check both targets in the Comfort app, including the one you left unchanged.
The integration checks each target against the unit's limits and 0.5 °C
steps. In Auto, the heating target must be lower than the cooling target.
If either target is invalid, the entire command fails.

### Home Assistant asks you to sign in again

Use **Re-authenticate** on the existing entry. Confirm the account still
has access to the original site in Comfort. The integration saves your
email, site ID and a pair of tokens that it refreshes automatically. It
uses the password only to sign in. Protect your Home Assistant configuration and backups.

### Report a problem

Choose **Download diagnostics** on the integration entry or device page.
Look for `last_poll`, `last_push` and `unavailable_reason`. For temperature
differences, compare the indoor and wireless readings. Diagnostics also
show the reported display offset, which the integration leaves unapplied.

[Open an issue](https://github.com/JoeQuantum/comfort_HA/issues/new) with
the Home Assistant and integration versions, the unit model, what you
expected and what you observed in the app and Home Assistant. Share only
the relevant, sanitized details. Keep credentials, device identifiers
and raw diagnostics private.

## Contributing and credits

See the [contributor guide](AGENTS.md) for the test matrix, the
[roadmap](ROADMAP.md#remaining-hardware-and-account-checks) for open
hardware questions and the [evidence guide](EVIDENCE.md) for how to help.

- [jjustinwilson](https://github.com/jjustinwilson/comfort_HA) created the original integration and reverse engineered the v3 API.
- [ekiczek](https://github.com/ekiczek/comfort_HA) contributed the Mitsubishi temperature tables.
- [smack000](https://github.com/smack000/comfort_HA) contributed command caching, the coordinator refactor, sensors and Auto mode.
- [tw3rp](https://github.com/tw3rp/comfort_HA) contributed dual targets, availability and rate limiting.
- [greginno](https://github.com/jjustinwilson/comfort_HA/issues/26) investigated humidity reporting. [mataiwilson](https://github.com/jjustinwilson/comfort_HA/pull/29) fixed sign-in error handling.
- [kris-anderson](https://github.com/JoeQuantum/comfort_HA/pull/6) contributed Socket.IO updates.
- Jack Mathews contributed [reconnect and Auto fixes](https://github.com/JoeQuantum/comfort_HA/pull/8), [command scheduling and removal cleanup](https://github.com/JoeQuantum/comfort_HA/pull/9), and regression tests.

This project adapts work from [dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo)
for diagnostics, mode memory, discovery and tooling,
[EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws) (MIT) for Socket.IO
and [nikolairahimi's Home Assistant integration](https://github.com/home-assistant/core/tree/dev/homeassistant/components/mitsubishi_comfort)
for entity and coordinator patterns.

[MIT license](LICENSE)
