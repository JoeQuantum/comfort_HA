# Changelog

## [Unreleased]

### Changed

- In Heat/Cool, new targets wait for the last ones to settle. On live units, two
  different range changes 5 to 65 seconds apart ended on the first one in 11 of
  36 tries. A second change now waits until the unit has confirmed the first,
  for up to two minutes. The thermostat shows the new targets at once. The
  action returns when the cloud takes them, so it can take as long as the wait,
  or longer if a fan or vane change restarts it; that is the wait, not a
  timeout. It fails if the cloud refuses them, if a later action replaced them
  before they went out, if someone set another range on the unit meanwhile, or
  if the unit is removed or the integration unloaded first. An action that also
  named Heat/Cool fails if another mode, such as an off, took its targets along.
  An action the cloud accepted keeps its result, even if the integration unloads
  during the read after it. Turning a unit off or changing its mode never waits
  for this. A target an action only kept, such as both targets of a plain switch
  to Heat/Cool, goes out as the unit has it right before the send, also when it
  was changed in the app after the wait. If waiting targets no longer make a
  range with the unit's other target when a fan or vane change takes them along,
  that change goes out without them and only the targets' action fails. When an
  app range replaces waiting targets, the thermostat goes straight to it.
- Sending a command again after a unit undid it is an option, **Send a command
  again when the unit undoes it**, off by default. The integration still reads
  each unit at the same times after a change, and logs a warning when the unit
  undid it; the thermostat then shows what the unit reports. The repeats listed
  under Fixed need the option on. It applies at once, without a reload, and is
  listed in diagnostics.
- An accepted change stays on the thermostat until it has failed. A late report
  could show the old target, or a unit that was just turned off as running,
  while the integration was already correcting it. The reported state now shows
  when the last repeat fails, when a check finds the unit undid it and resends
  are off, or when someone changed the unit elsewhere.
- An accepted change also stays shown until the unit itself reports it, for up
  to 30 seconds. The read right after a command only returns the cloud's copy,
  and the next report could still be from before it. This covers every mode, fan
  speeds and vanes. A change made elsewhere in those 30 seconds shows that much
  later.
- Targets set while a unit has dropped out of Heat/Cool are sent with that mode.
  The unit is read once more first. If someone turned it off or chose another
  mode, or the read fails, nothing is sent and the action fails. Targets that
  were waiting only leave a warning in the log.

### Fixed

Each repeat below, of a command the cloud accepted, happens only with the resend
option on.

- Heat/Cool targets that a unit dropped are sent again. The integration reads
  the unit three minutes after a change and repeats it, at most twice, if the
  unit went back to older targets.
- A unit that turns itself back on after an off is turned off again. This also
  covers other mode changes within two minutes of a Heat/Cool command. The
  check runs once and repeats the change once.
- Heat/Cool sent to a unit that is off or in another mode is checked too. If the
  unit falls back to Cool or Heat within two minutes, Heat/Cool is sent again
  once.
- A mode change that the cloud dropped before the unit got it is sent again once,
  whichever mode it was. The unit is read 160 seconds after a plain mode change,
  because the cloud holds a command for about 150 seconds before it gives up. New
  targets set after such a drop are sent with Heat/Cool too. An off made anywhere
  else is never undone this way.
- Each repeat reads the unit just before it goes out, unless a read answered in the
  last 2 seconds. It isn't sent if someone changed the unit since, if a change
  of either target is still on its way to the unit, if the read shows it is no
  longer needed, if resends were turned off meanwhile, or if the range no longer
  fits the unit's other target and limits; that last case is logged once, as an
  invalid range, and ends the check. A repeat of Heat/Cool alone is checked
  against the targets the unit has. What that read shows is judged at once: a
  target still undone goes out alone, without one set elsewhere. A read that
  fails is tried again a minute later, a bounded number of times.
- A newer mode command from elsewhere, seen on its way to the unit, ends the check
  of the last command, also once an off was confirmed. The off is not sent again.
  A mode Home Assistant is sending at that moment is not taken for one from
  elsewhere.
- A command waiting for its turn, or Heat/Cool targets waiting for the last ones,
  is never sent to a unit that was removed meanwhile, also when the same unit is
  found again. Every command checks this just before it goes out. One stopped
  this way does not delay the unit's next command, and neither does one held back
  by the cloud's rate limit after that check: only an attempt that starts counts.
- Heat/Cool targets waiting for the last ones are dropped when the unit reports
  another range set elsewhere meanwhile, also once they are on their way. The
  thermostat shows that range. A range the unit had in the last 15 minutes looks
  like the unit going back, and doesn't drop them. Only the targets an action
  asked for count: the other one of a one-sided change goes out as the unit has
  it just before the request, from the app too. An off never waits for a read
  to see this; targets it took along that another range replaced are left out
  of it.
- A command that can turn a unit on and had to wait, for a cooldown or a new token, reads
  the unit once more before it goes out. If someone turned the unit off elsewhere in the
  meantime, it isn't sent, and the action fails.
- Changes made right after turning a unit on are no longer refused. The unit's next
  report can still say off, and the cloud takes no targets or fan speeds for a unit
  that is off. Heat/Cool targets now wait until the unit reports that it is on. Other
  changes are tried again for up to 15 seconds after the turn-on. If the unit still
  says off after 30 seconds, it's taken as turned off elsewhere, and nothing is sent.
- A target from the Comfort app that a Home Assistant change replaced is corrected
  if it comes back.
- Targets from a command that timed out are not copied into later commands unless a
  read shows that they arrived.
- A mode or single-target change no longer copies an old target from a late
  cloud report.

A command that timed out is still never sent again. See the
[measurements](https://github.com/smack000/comfort_HA/blob/main/docs/cloud-behavior.md) behind these rules.

## [1.5.4] - 2026-12-29

### Licensing

- Added the missing MIT copyright notices for ENUMC and Doug Larrick.
- Included the full MIT license in the integration folder so it ships with
  HACS installations and manual ZIP downloads.

This release leaves integration behavior and settings unchanged.

## [1.5.3] - 2026-12-29

### Fixed

- Setup and reauthentication now explicitly tell Home Assistant to mask the
  password, including when the selected site is missing and you need to retry.
- Unexpected sign-in errors now log only the error type and which step failed
  so that exception messages cannot reveal credentials.

Existing installations can upgrade without signing in again.

## [1.5.2] - 2026-12-22

### Added

- Bundled the Mitsubishi icon at standard and high resolutions for Home
  Assistant versions that support local brand images.
- Added the heat pumps and air conditioning category to the integration manifest.
- Enabled all HACS checks, including brand validation, and added Hassfest
  validation on every push and pull request.

This update leaves existing entities, settings and climate controls unchanged.

## [1.5.1] - 2026-12-21

### Fixed

- When an adapter disappears or is replaced, its sensors become unavailable.
  A returning unit reuses its existing entity IDs.
- Filter reminders with missing or invalid time zones now show unknown
  until a valid timestamp arrives.
- Invalid wireless humidity and temperature readings now clear to unknown.
  A genuine zero remains visible.
- Newly added indoor units and wireless sensors appear on the next successful
  site poll without reloading the integration. Sensors-only sites stay read-only.
- The indoor temperature sensor now uses the same Mitsubishi Fahrenheit
  conversion as the thermostat. Celsius readings and setpoint behavior are
  unchanged. Fahrenheit automations may see slightly different readings.

## [1.5.0] - 2026-12-20

### Upgrading from 1.4.3

- Update the integration and restart Home Assistant. Keep the existing
  entry to preserve entity IDs. Climate and sensors remain enabled by default.
- Existing entries remove the stored password after verifying the saved
  tokens. If tokens are missing or revoked, follow Home Assistant’s sign-in
  prompt. Older backups may still contain your password.
- To use local climate controls alongside cloud monitoring, reassign any
  automations and dashboard controls that target the cloud thermostat before
  selecting **Sensors only** in the site’s integration options. Switching
  back restores the cloud thermostat with the same unique ID.
- Commands to one unit wait five seconds after the previous send attempt.
  Compatible settings can share a request. Other units have independent
  queues. Changes appear after cloud acceptance and remain pending until
  confirmed or until the two-minute timeout.

### Known limitation

- Multi-site setup and reloads were tested with simulated sites. We have
  not verified whether signing in or refreshing tokens for a second site
  affects the first session on a live Mitsubishi account.

### Added

- Live Socket.IO updates with independent one-minute polling and automatic
  resubscription after a disconnect. Thanks to @kris-anderson for PR #6.
- Per-unit command queues, concurrent polling, shared rate-limit handling
  and diagnostics for reading sources and availability.
- Optional sensors-only mode and separate site entries for one account.
  Add the integration again to select another site.
- Repairs warning for persistent incomplete adapter records.

### Changed

- New sign-ins store tokens and discard the password.
- Fan and vane options follow explicit profile capabilities. The device
  model falls back to its material code when the description is absent.

### Fixed

- Adapted Jack Mathews’ per-unit scheduling and removal cleanup from PR #9.
  Removing a unit clears pending settings and queued commands so old targets
  cannot be resent when it returns.
- Validate explicit and inherited setpoints together and explain cloud
  rejections in English and French. Resolve preserved values again when
  queued commands run. Recover after an immediate rejection.
- Restore platform imports and options reloads on HA 2025.1.0.
- Keep serial numbers and raw cloud error text out of device logs.
- Room temperature now uses the same accepted reading on both entities.
  An older snapshot missing humidity preserves newer humidity without
  restoring an obsolete connection flag.
- Adapted Jack Mathews’ reconnect and auto-mode fixes from PR #8. Partial
  adapter records retain the last real readings or show unknown, including
  when device detail omits the temperature. Turning on an auto stage sends
  the settable `auto` mode.

## [1.4.3] - 2026-12-01

### Fixed

- Combined mode/temperature service calls apply the requested mode and the
  corresponding setpoint in one command, with validation before sending.
- Authentication recovery is bounded and shared across concurrent requests.
  Token rotations are persisted, and exhausted polling or command authentication
  starts Home Assistant reauthentication.
- Pending commands are tracked only after cloud acceptance, separately from
  telemetry. Matching values confirm them; otherwise they expire after two
  minutes. Command timeouts are not automatically replayed. Older polls and
  command readbacks cannot overwrite newer device state or availability.
- Temporary failures or empty responses from the optional device-profile
  endpoint retain the last valid capabilities and temperature limits. A later
  successful profile refresh updates them; removed devices drop their profiles.
- Celsius readings and setpoints avoid the Fahrenheit lookup round trip.
  Fahrenheit app mappings are preserved, and live HA unit changes are supported.
- Diagnostics redact account identity, device and zone map keys, and private
  names while preserving useful measurements and anonymous device correlation.
  Discovery metadata is also redacted so DHCP MAC addresses and hostnames cannot
  leak through serialized Home Assistant discovery-key objects.

### Validation

- 87 regression tests pass on Home Assistant 2026.10.0 and 2026.11.0. Coverage
  includes climate services, authentication concurrency and
  persistence, pending command expiry and rejection, diagnostics, and the
  existing availability cases. All cloud I/O is mocked.

## [1.4.2] - 2026-11-13

Fixes Home Assistant 2026.11 temperature API warnings and incorrect
unavailability reports while preserving offline detection.

### Fixed

- **Native climate temperature API.** Provides the new `native_*`
  temperature properties and unit, removing all five deprecation warnings
  on Home Assistant 2026.11. Legacy properties remain available for older
  Home Assistant versions. Thanks to @kris-anderson for the report and
  [PR #3](https://github.com/JoeQuantum/comfort_HA/pull/3).
- **Incorrect connection flags.** A false or missing cloud connection
  flag can be overridden by device telemetry up to five minutes old.
  Re-fetching an old snapshot does not extend that window. Failed site or
  device-detail refreshes and missing data still make the thermostat
  unavailable, and stale telemetry cannot override an offline flag.
  A successful refresh restores availability when the device is connected
  or has fresh telemetry. Thanks to @billg118 for the
  report and initial fix in
  [PR #1](https://github.com/JoeQuantum/comfort_HA/pull/1).
- **Pending commands and invalid timestamps.** Cached commands no longer
  mask failed device refreshes, and malformed update timestamps no longer
  interrupt pending-command processing.

### Validation

- 27 availability regression tests pass on both Home Assistant 2026.10.0
  and 2026.11.0. HACS validation passes.
- Temperature behavior was checked across Celsius and Fahrenheit,
  including 28 state cases and 42 command cases on each HA version.
- Cloud responses are mocked in tests; the availability fallback is a
  bounded telemetry heuristic rather than a direct reachability probe.

### Updating

Update Mitsubishi Comfort in HACS, then restart Home Assistant.

## [1.4.1] - 2026-05-29

A cohesion pass: aligns module headers, finishes the exception-narrowing
work started in 1.3.0, drops dead constants, centralizes token keys,
removes vestigial helpers, and clarifies a couple of design choices in
inline comments. No runtime behavior changes; entity registry IDs
preserved.

### Added

- **Comparison to other Mitsubishi integrations** in the README. Side-by-side
  framing of when to pick this integration vs. HA Core `mitsubishi_comfort`
  vs. dlarrick/hass-kumo.
- **`CONF_ACCESS_TOKEN` / `CONF_REFRESH_TOKEN`** constants. Token keys were
  previously bare string literals repeated across `__init__.py` and
  `config_flow.py`.

### Changed

- **Complete exception-narrowing pass.** Three remaining bare
  `except Exception` sites that the 1.3.0 narrowing missed:
  `coordinator.async_refresh_device`, `KumoCloudDevice.send_command`,
  and `config_flow.validate_auth`. Programming errors now propagate
  with real tracebacks; only the network/timeout family is caught.
- **`coordinator.py` module header.** Adds the missing module docstring
  and `from __future__ import annotations` for parity with the rest
  of the integration.
- **`climate.py` cleanup.** Removed the redundant `_debug()` wrapper
  around `_LOGGER.debug` (the latter already short-circuits when
  DEBUG is disabled); dropped the misleading leading-underscore
  aliases on `c_to_f` / `f_to_c` imports.
- **Fork-heritage attributions** removed from module docstrings.
  Contributors are credited in the README's Credits section.

### Removed

- **Dead constants** `DEVICE_SERIAL`, `ZONE_ID`, `SITE_ID` from
  `const.py`. They were never imported; the code uses string literals
  inline.

### Documentation

- `last_hvac_mode.py`: docstring now explains why the cache lives on
  `hass.data[DOMAIN]` instead of `entry.runtime_data` (must survive
  config-entry reload).
- `coordinator.py`: a brief comment above the reactive-auth-refresh
  branch describes its relationship to `api._ensure_token_valid`.

## [1.4.0] - 2026-05-29

A handful of additions inspired by patterns from
[dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo). Cloud-only
architecture is unchanged; nothing in this release requires a network
change.

### Added

- **HA Download Diagnostics support.** The integration page and each
  device page now have a "Download Diagnostics" button that produces
  a JSON snapshot of the coordinator's state. Credentials, tokens,
  serial numbers, MAC addresses, and SSIDs are redacted from the
  output. See `diagnostics.py`.
- **Remember last HVAC mode across off/on cycles.** When a user turns
  a unit off and back on via the HA UI, restore whichever mode they
  had set previously instead of falling back to the device-reported
  mode (which can stale to cool). In-memory only; an HA restart while
  a unit is off falls back to the previous behavior. See
  `last_hvac_mode.py`.
- **DHCP discovery.** Five Mitsubishi WiFi-adapter MAC prefixes
  (24CD8D, 388D3D, 5026EF, 707414, 7087A7) are now registered. HA's
  "Discovered" panel will surface the integration when a Mitsubishi
  adapter joins the network. Clicking through routes to the normal
  credentials step, or aborts cleanly if the account is already set up.
- **Declared HA minimum version `2025.1.0`** in both `manifest.json`
  and `hacs.json`. HACS now gates installs on the HA version.

### Changed

- **F<->C conversion extracted into `temperature.py`.** The Mitsubishi
  lookup tables and helper functions are now an independent module,
  unit-testable in isolation. No behavior change for `climate.py`
  callers.

### Dev infrastructure

- **`.pre-commit-config.yaml` + `.codespellrc`** added. Contributors
  who install pre-commit get automatic ruff lint/format, codespell
  typo detection, and basic file-hygiene hooks. Not used at runtime.

## [1.3.0] - 2026-05-29

A quality pass aligning the integration with current Home Assistant
patterns, partly inspired by the upstream `mitsubishi_comfort`
integration that landed in HA Core (`dev` branch, May 2026). No
runtime behaviour changes; entity registry IDs are preserved.

### Added

- **`KumoCloudEntity` base class** in `entity.py`. Shared scaffolding
  (coordinator wiring, `device_info`, `has_entity_name = True`) lifted
  out of every entity. Side effect: sensors now also report `model`,
  `sw_version`, and `serial_number` -- previously only the climate
  entity did.
- **HACS Validation workflow** runs `hacs/action` on every push and PR
  (the `brands` check is ignored pending an upstream brands submission).

### Changed

- **`hvac_action` now uses lookup tables** (`_DIRECT_MODE_ACTIONS`,
  `_DELTA_MODE_ACTIONS`) instead of a ~70-line if/elif chain. The
  1.0 °F deadband is now a single tunable `HVAC_ACTION_DEADBAND_F`
  module constant.
- **Coordinator is stored on `entry.runtime_data`** instead of
  `hass.data[DOMAIN][entry.entry_id]`. New typed alias
  `KumoCloudConfigEntry = ConfigEntry[KumoCloudDataUpdateCoordinator]`.
- **`PARALLEL_UPDATES = 1`** on both climate and sensor platforms to
  prevent bursty Lovelace calls from piling up against the cloud API.
- **`_enable_turn_on_off_backwards_compatibility = False`** on the
  climate entity (opts out of the deprecated HA shim).
- **Coordinator `_async_update_data` catches narrower exceptions**
  (`aiohttp.ClientError`, `OSError`, `asyncio.TimeoutError`) instead
  of a bare `except Exception`. Programming errors propagate normally.
- **Manifest:** added `integration_type: hub`, `quality_scale: bronze`;
  dropped the `aiohttp>=3.8.0` pin (HA pins its own).

### Fixed

- **`string.json` -> `strings.json`.** HA's loader expects the plural
  form; the mistyped filename meant translations were silently ignored
  and config flow strings fell back to keys.

### Removed

- **Unused legacy constants:** `KUMO_FAN_SPEEDS`, `KUMO_AIR_DIRECTIONS`,
  and the `FAN_SPEED_*` / `AIR_DIRECTION_*` set in `const.py` that only
  fed those lists. Live fan/vane handling has used the `API_TO_UI_*` /
  `UI_TO_API_*` mapping dicts for some time.
- **Duplicate `device_info` properties** across all entity classes
  (replaced by `KumoCloudEntity.device_info`).

## [1.2.1] - 2026-05-29

### Changed

- **CI: HACS validation workflow.** Adds `validate.yml` running `hacs/action` against this repo as an integration on every push and pull request, catching HACS-side problems (missing fields, disabled Issues, missing topics) before they surface to end users. The `brands` check is currently ignored.
- **CI: release notes now auto-populated from CHANGELOG.md.** The tag-triggered release workflow extracts the matching `## [VERSION]` section from `CHANGELOG.md` and uses it as the GitHub release body. The workflow hard-fails if the tag has no corresponding entry, preventing empty releases from shipping.

No runtime changes — the `kumo_cloud` integration artifact is identical to v1.2.0.

## [1.2.0] - 2026-05-29

### Added
- **`current_humidity` property on climate entities.** The V3 API adapter payload
  includes a humidity reading for zones with a wireless sensor (PAC-USWHS003-TH-1).
  Mapping it to `ClimateEntity`'s canonical property means standard HA cards
  (tile, thermostat) render humidity automatically — no templating needed.
  Requested in jjustinwilson/comfort_HA#26 by @greginno.

### Changed
- **Breaking: removed the `humidity` extra_state_attribute.** The same value is
  now exposed as `current_humidity` (see above). Templates that previously
  referenced `state_attr('climate.X', 'humidity')` should switch to
  `state_attr('climate.X', 'current_humidity')`.

### Fixed
- **`hvac_action` now reports `IDLE` when at setpoint.** The Kumo Cloud V3 API
  does not expose a real "compressor running" signal, so the integration
  previously reported `HEATING`/`COOLING` continuously whenever a unit was on
  in that mode — wrong for tile glow, energy dashboards, history graphs, and
  any automation keyed on `hvac_action`. Mirrors the generic-AUTO branch's
  existing temp-delta heuristic: HEAT/COOL/AUTO_HEAT/AUTO_COOL flip to `IDLE`
  once the room passes setpoint by ≥1.0 °F.
- **Wrong password at initial login now triggers re-auth, not a retry loop.**
  `KumoCloudAuthError` raised on HTTP 403 was being swallowed by the broad
  `except Exception` handler in `login()` and re-wrapped as
  `KumoCloudConnectionError`, so HA saw `ConfigEntryNotReady` (retry forever)
  instead of `ConfigEntryAuthFailed` (re-auth prompt in the UI).
  Inspired by jjustinwilson/comfort_HA#29 by @mataiwilson.

## [1.1.1] - 2026-05-11

### Fixed
- **Transient DNS/network failures no longer permanently break setup.** During HA boot, if
  `app-prod.kumocloud.com` is unreachable (DNS general failure, connection refused, socket
  error), `async_setup_entry` now raises `ConfigEntryNotReady` instead of propagating a raw
  exception. HA will retry with exponential backoff until the cloud API is reachable.
- **`_request()` now wraps all connection-layer errors.** `aiohttp.ClientError` and `OSError`
  (which includes `aiodns.error.DNSError` surfaced as `ClientConnectorDNSError`) are caught
  and re-raised as `KumoCloudConnectionError` so they never propagate raw to the setup machinery.
- **`refresh_access_token()` gets the same treatment** — DNS/socket errors during a token
  refresh are now wrapped as `KumoCloudConnectionError`.
- **403 responses now trigger the reauth flow** (not a connection error). A 403 from the API
  raises `KumoCloudAuthError`, which maps to `ConfigEntryAuthFailed` in setup.
- **Coordinator token-refresh retry path can no longer leak bare exceptions.** A connection
  error that occurs while retrying after a 401 is now wrapped in `UpdateFailed` so the
  coordinator degrades gracefully instead of crashing.

## [1.1.0] - 2026-03-09

### Added
- Mitsubishi proprietary F/C temperature lookup tables (ekiczek PR #23, PR #199)
- Fan speed mapping: API values now correctly translate to Comfort app labels
- Vane position mapping: API values now correctly translate to Comfort app labels
- Command caching with `updatedAt` comparison to prevent state bounce (smack000)
- Standalone temperature and humidity sensor entities per zone (smack000)
- Wireless sensor support: battery level, signal strength (RSSI), temperature, and humidity
  from PAC-USWHS003-TH-1 sensors via /v3/devices/{serial}/sensor endpoint
- Diagnostic sensors: WiFi adapter firmware version and signal strength via /v3/devices/{serial}/status
- Filter maintenance tracking via /v3/zones/{id}/notification-preferences
- Updated API app version from 3.0.9 to 3.2.4 to match current Comfort app
- Auto heat/cool mode with dual setpoint support (smack000 / tw3rp)
- Refactored architecture: API client and coordinator in separate modules (smack000)
- API retry logic with exponential backoff for 429 rate limits (smack000 / tw3rp)
- Improved entity availability: prevents false automation triggers during transient API errors (tw3rp)
- Debug logging for fan speed and vane position translations

### Fixed
- Temperature setpoints now match the Comfort app exactly (no more ~1 F drift)
- Fan speed display matches Comfort app labels (was showing raw API values)
- Vane position display matches Comfort app labels (was showing raw API values)
- State bouncing after sending commands (cached commands maintained until server confirms)
- Sensor entities now inherit from CoordinatorEntity for automatic updates

## [0.1.1-alpha.1] - Previous upstream release
- Initial Kumo Cloud V3 API integration by jjustinwilson
