# Mitsubishi Comfort for Home Assistant

Control Mitsubishi Electric indoor units through Kumo Cloud and use each
zone's temperature and humidity in dashboards and automations.

## How does this differ from Home Assistant Core?

Features vary by unit. This comparison covers [Home Assistant Core 2026.12.3](https://github.com/home-assistant/core/tree/2026.12.3/homeassistant/components/mitsubishi_comfort).

| Feature | This integration | Home Assistant Core |
| --- | --- | --- |
| Control | Kumo Cloud | Local network after setup |
| Status updates | Live updates plus 60-second polling | 60-second polling |
| Remote properties | No direct connection to the units needed | Home Assistant must reach each unit |
| Mode, fan and vane controls | ✅ | ✅ |
| Dual targets in Auto | ✅ | ✅ |
| Temperature and humidity | Standalone sensors and thermostat attributes | Thermostat attributes |
| Wireless sensor battery and signal | ✅ | ❌ |
| Adapter firmware and Wi-Fi signal sensors | ✅ | ❌ |
| Filter reminders | ✅ | ❌ |
| Sensors-only mode | ✅ | ❌ |
| Heating, cooling and idle | Estimated from mode and temperatures | Device mode and standby flag |
| Control during an internet outage | ❌ | ✅ While already running |

**Use both** for local control and extra sensors. Set up the
[built-in thermostat](https://www.home-assistant.io/integrations/mitsubishi_comfort/)
and select [**Sensors only**](#use-cloud-sensors-with-local-climate-control)
here to avoid duplicate controls.

## Install

1. In **Settings → Marketplace** or **HACS**, search for **Mitsubishi Comfort**.
2. Select the listing by **JoeQuantum** and choose **Install** in Marketplace
   or **Download** in HACS.
3. Restart Home Assistant, then [set up a site](#set-up-a-site).

You can also [open Mitsubishi Comfort directly in Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=JoeQuantum&repository=comfort_HA&category=integration).

**Manual installation** — Extract
[kumo_cloud.zip](https://github.com/JoeQuantum/comfort_HA/releases/latest/download/kumo_cloud.zip)
into `config/custom_components/` and restart Home Assistant. The manifest
belongs at `config/custom_components/kumo_cloud/manifest.json`.

## Set up a site

1. [Start cloud setup](https://my.home-assistant.io/redirect/config_flow_start/?domain=kumo_cloud)
   or go to **Settings → Devices & services → Add integration** and search for
   **Mitsubishi Comfort**. The cloud version (`kumo_cloud`) has a **Sensors only**
   checkbox.
2. Sign in with your Comfort app account. Leave **Sensors only** unchecked for
   cloud control.
3. Select a site if prompted. Add the integration again for each additional site.

Each site has its own settings. Multi-site sessions have only been tested with
simulated accounts.

### Use cloud sensors with local climate control

Before switching, point automations and dashboard controls at your local
thermostats. Open **Configure** on the **Kumo Cloud** entry and enable
**Sensors only** for that site.

Sensors keep their IDs and still need internet access. Turn off **Sensors only**
to restore the cloud thermostats with their original unique IDs.

### Send a command again when the unit undoes it

In Heat/Cool, a unit can go back to older settings minutes after taking a command.
The integration reads each unit after a change and logs a warning when that
happened. Open **Configure** on the **Kumo Cloud** entry and turn on **Send a
command again when the unit undoes it** to have it also send the change again, at
most twice. It's off by default: then the thermostat shows what the unit reports.
The setting applies at once, without a restart, also to a repeat already waiting to
go out. A newer change made elsewhere takes precedence when the unit's record shows
it as one. A few such changes look the same as the unit going back: see
[the limits](#troubleshooting) under "A change made in the Comfort app is undone".

## Upgrading

After updating, restart Home Assistant. Keep your existing site entry to preserve
entity IDs, even if you're asked to sign in again.

If you use Fahrenheit, review your automation thresholds. Room temperatures
may display slightly differently after [v1.5.1](CHANGELOG.md).

## Entities

| Entity | What it reports or controls |
| --- | --- |
| Climate | Mode, target temperature, fan speed and vane position, depending on the unit. |
| Temperature and Humidity | Plot room temperatures side by side. On units with humidity data, you can also send an alert when humidity exceeds 60%. |
| Firmware and WiFi Signal | Adapter firmware and Wi-Fi signal strength (dBm). |
| Filter Reminder | Check whether reminders are enabled and how often they repeat. |
| Wireless sensors | Temperature, humidity, battery and signal strength from an optional PAC-USWHS003-TH-1 sensor. |

New units and wireless sensors appear on the next successful site poll. If an
adapter disappears, its entities become unavailable. The same adapter returning to
its zone reuses those entities.

## Climate controls

Mitsubishi Auto appears as **Heat/Cool** (`heat_cool`). Set the heating target
below the cooling target. Use 0.5 °C or 1 °F steps.

- **Power** — Turning a unit back on restores your last selected mode when
  available. Restarting Home Assistant clears that memory.
- **Fan and vane** — Use the labels shown on the thermostat. For example, `medium`
  fan speed appears as `low` in cloud diagnostics.
- **Quick changes in Heat/Cool** — A second range change can take up to two minutes
  to reach the unit. The adapter could otherwise undo it with the first one. The
  thermostat shows the new range right away, and only the latest one is sent. The
  action returns when the cloud takes the range, so it can take that long too, or
  longer if a fan or vane change restarts the wait. That is the wait, not a timeout.
  The action fails if a later range from Home Assistant replaced its range before
  it went out, or if someone set another range on the unit meanwhile; that range
  stays. A one-sided change keeps the other target as the unit has it when the
  change goes out, also if it was set in the app meanwhile, and fails if the two
  no longer make a range. An action that named Heat/Cool fails if another mode,
  such as an off, went out with its targets. Restarting Home Assistant or removing the unit drops a change that's still
  waiting, and fails its action. Turning a unit off or changing its mode never
  waits for this.
- **Changes stay shown** — In Heat/Cool the adapter can briefly go back to older
  settings. The thermostat keeps showing your change while the integration checks
  it, and corrects it if [resends](#send-a-command-again-when-the-unit-undoes-it)
  are on. If that fails, if resends are off, or if someone chose another mode or
  range elsewhere, you see what the unit reports.
- **Activity** — Home Assistant estimates `hvac_action` from room and target
  temperatures. An `idle` reading doesn't guarantee the compressor has stopped.

### Automation examples

Replace `climate.living_room` with your thermostat’s entity ID and use your Home
Assistant temperature units.

**Heat to 71 °F** on a Fahrenheit system. The mode and target go in one command.

```yaml
action: climate.set_temperature
target:
  entity_id: climate.living_room
data:
  hvac_mode: heat
  temperature: 71
```

**Set an Auto range of 19–25.5 °C** on a Celsius system.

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

Socket.IO delivers live updates. Home Assistant also polls each site every minute,
so readings continue to update if the live connection drops.

| Symptom | What to check |
| --- | --- |
| All units are unavailable | Check the Comfort app and look for a sign-in prompt. A failed site refresh needs a successful poll to recover. |
| One unit is missing | Check its adapter pairing in Comfort. Three successful polls without a serial number trigger a Repairs warning. |
| A sensor shows `unknown` | Check for missing data, invalid wireless readings or a filter timestamp without a time zone. |
| A temperature change is rejected | Check both targets against the unit’s limits, including the target you left unchanged. |
| A command is delayed or the target changes back | Writes to one unit are spaced five seconds apart. Home Assistant shows an accepted target for up to two minutes while awaiting confirmation. In Heat/Cool, the unit can go back to old targets, sometimes after a fan change about half a minute later. The thermostat keeps showing yours. With [resends](#send-a-command-again-when-the-unit-undoes-it) on, they're sent again after about three minutes, and the old targets come back on the thermostat if that failed twice. With resends off, the log says so and the thermostat shows the old targets. |
| A unit turns itself back on | In Heat/Cool, the adapter can undo an off sent within two minutes of a range change. With resends on, the integration turns the unit off again, usually within about two minutes, and the thermostat shows off meanwhile. With them off, the log says so and the thermostat shows the unit running. |
| A change made in the Comfort app is undone | A newer change takes precedence when the unit's record shows it as one. Some don't show that way. Going back to targets Home Assistant sent or replaced in the last few minutes looks the same as a dropped command. So does putting a unit in Cool or Heat, on the same targets, within two minutes of Home Assistant setting Heat/Cool or turning it off. Both happen only with resends on. Make the change again. A range waiting for the last one to settle is sent over an app range only if the unit had that range in the last 15 minutes: that looks like the unit going back. |
| A change made in the Comfort app shows late | Within 30 seconds of a change from Home Assistant, it can take that long to appear. Targets the unit had in the last 15 minutes can take three minutes in Heat/Cool. An off made right after Home Assistant turned the unit on, before it has seen the unit running, takes 30 seconds and until the next read. |
| An action fails with "turned off elsewhere while this waited" | The command had to wait more than six seconds, and the unit was off when its turn came. Turn it on again if you still want it on. |
| An action fails with "another range was set on the unit elsewhere while they waited" | The range waited for the last one to settle, and meanwhile the unit reported a range from the Comfort app or the remote. That range stays. A late cloud report of an app range Home Assistant never saw does the same. Set yours again if you still want it. |
| An action fails with "superseded by a newer change from Home Assistant" | A later action replaced its range before it went out. The later one is sent. |
| Dry turns itself off again | In rooms at 62 to 65 °F, the tested units left Dry by themselves within two minutes and went back to the mode before it. The thermostat then shows that mode. Sending Dry again didn't help. |

**If a command times out**, check the app before trying again. The unit may
already have acted on it. The integration won't resend it automatically. It only
repeats a command the cloud accepted, after a read shows that the unit went back to
older settings or that the cloud dropped the command, and only with resends on.

For more detail, choose **Download diagnostics** on the site or device and check
`last_poll`, `last_push` and `unavailable_reason`. `heat_cool` shows targets that
are waiting and commands still being checked.

[Report an issue](https://github.com/JoeQuantum/comfort_HA/issues/new) with the
unit model, Home Assistant and integration versions, and what you saw in the app
and Home Assistant. Keep raw diagnostics, credentials and device identifiers
private.

## Contributing and credits

[Contributor guide](AGENTS.md) ·
[Roadmap](ROADMAP.md#remaining-hardware-and-account-checks) ·
[Hardware evidence guide](EVIDENCE.md)

- [jjustinwilson](https://github.com/jjustinwilson/comfort_HA) created the original integration and reverse engineered the v3 API.
- [ekiczek](https://github.com/ekiczek/comfort_HA) contributed the Mitsubishi temperature tables.
- [tw3rp](https://github.com/tw3rp/comfort_HA) contributed dual targets, availability and rate limiting.
- [greginno](https://github.com/jjustinwilson/comfort_HA/issues/26) investigated humidity reporting. [mataiwilson](https://github.com/jjustinwilson/comfort_HA/pull/29) fixed sign-in error handling.
- [kris-anderson](https://github.com/JoeQuantum/comfort_HA/pull/6) contributed Socket.IO updates.
- [Jack Mathews (@smack000)](https://github.com/smack000) contributed sensors, command caching, the coordinator refactor, Auto mode, [reconnect fixes](https://github.com/JoeQuantum/comfort_HA/pull/8), [command scheduling and removal cleanup](https://github.com/JoeQuantum/comfort_HA/pull/9), and regression tests.

This project adapts work from [dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo)
for diagnostics, mode memory, discovery and tooling,
[EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws) (MIT) for Socket.IO
and [nikolairahimi's Home Assistant integration](https://github.com/home-assistant/core/tree/dev/homeassistant/components/mitsubishi_comfort)
for entity and coordinator patterns.

The Mitsubishi icon comes from [Home Assistant Brands](https://github.com/home-assistant/brands/tree/e154ec99916596f7c4507ced5f47d5ca6199e43f/core_integrations/mitsubishi_comfort).
It identifies the supported equipment and does not imply endorsement.

[MIT license](LICENSE)
