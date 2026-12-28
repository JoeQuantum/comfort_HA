# Mitsubishi Comfort development roadmap

## Published release

[**Mitsubishi Comfort v1.5.0**](https://github.com/JoeQuantum/comfort_HA/releases/tag/v1.5.0)
was published on December 20, 2026. [PR #22](https://github.com/JoeQuantum/comfort_HA/pull/22)
updated the manifest and changelog at [`f357615`](https://github.com/JoeQuantum/comfort_HA/commit/f357615d48dc057cfe9c44ce5f6156d505c6452b).
This release combines the work originally planned for 1.4.4 through 1.6.0.

See the [upgrade notes](CHANGELOG.md#150---2026-12-20) for sign-in changes,
command timing and switching to **Sensors only**. Live multi-site session
behavior remains unverified. The [remaining hardware and account checks](#remaining-hardware-and-account-checks)
describe what to test next.

The Socket.IO updates requested in [issue #5](https://github.com/JoeQuantum/comfort_HA/issues/5)
shipped in v1.5.0. The issue is ready to close with a link to the release.

## Changes shipped in v1.5.0

The 1.4.3 baseline includes the availability and native temperature fixes
from [#1](https://github.com/JoeQuantum/comfort_HA/pull/1) and [#3](https://github.com/JoeQuantum/comfort_HA/pull/3),
plus combined commands, bounded authentication recovery and ordered readbacks
from [#4](https://github.com/JoeQuantum/comfort_HA/pull/4).

| Pull request | What changed |
| --- | --- |
| [#6](https://github.com/JoeQuantum/comfort_HA/pull/6) | Socket.IO updates reconnect and resubscribe automatically. The independent one-minute poll still determines availability. |
| [#7](https://github.com/JoeQuantum/comfort_HA/pull/7) | Older snapshots that omit humidity preserve a newer pushed reading, including 0%, without restoring a stale connection flag. |
| [#10](https://github.com/JoeQuantum/comfort_HA/pull/10) | Climate and sensor entities agree on room temperature. Partial reconnect records preserve valid readings, and turning on either auto stage sends `auto`. |
| [#11](https://github.com/JoeQuantum/comfort_HA/pull/11) | Validate explicit and inherited targets together for limits, half-degree steps and auto range order. Explain rejected commands in English and French. The Fahrenheit lookup policy stays unchanged. |
| [#12](https://github.com/JoeQuantum/comfort_HA/pull/12) | Independent per-unit queues space sends five seconds apart and batch compatible changes. Concurrent site reads prioritize device details. An account-wide cooldown honors `Retry-After`. Diagnostics explain reading sources and availability. |
| [#13](https://github.com/JoeQuantum/comfort_HA/pull/13) | New sign-ins store tokens. Existing entries drop saved passwords after token verification. Missing or revoked tokens prompt sign-in. Tests cover legacy adapter flags, expiry and recovery. |
| [#14](https://github.com/JoeQuantum/comfort_HA/pull/14) | Optional **Sensors only** mode keeps monitoring and diagnostics active without cloud HVAC commands. Switching back restores the original climate IDs. |
| [#15](https://github.com/JoeQuantum/comfort_HA/pull/15) | A persistent incomplete adapter raises one Repairs issue after three polls. Recovery clears it. Diagnostics capture standby observations while HVAC activity remains inferred. |
| [#16](https://github.com/JoeQuantum/comfort_HA/pull/16) | Restored platform imports and options reloads on HA 2025.1.0 and added a minimum-version setup check to CI. |
| [#17](https://github.com/JoeQuantum/comfort_HA/pull/17) | One account can configure multiple sites. Existing identifiers stay stable, duplicate sites are blocked and reauthentication checks access to the original site. |
| [#18](https://github.com/JoeQuantum/comfort_HA/pull/18) | Profile updates respect explicit fan and vane exclusions. Missing model descriptions fall back to the material code. |
| [#19](https://github.com/JoeQuantum/comfort_HA/pull/19) | Fixed queue recovery after immediate rejection, redacted identifiers and cloud error text, kept automatic-only fans usable and expanded reload, rate-limit and hardware evidence tests. |
| [#20](https://github.com/JoeQuantum/comfort_HA/pull/20) | When a successful site poll drops a unit, clear its pending settings, fail unsent commands and ignore late responses. Four regressions cover removal, other units, delayed responses and rediscovery. |

### Jack Mathews’ contributions

- [#8](https://github.com/JoeQuantum/comfort_HA/pull/8) closed after #10 incorporated Jack’s
  reconnect and auto-mode fixes, all 12 of his regression tests and two additional review cases.
- [#9](https://github.com/JoeQuantum/comfort_HA/pull/9) closed after #12 and #19 adopted the
  per-unit scheduling approach and #20 incorporated Jack’s removal cleanup.
  A returning unit reporting 19 °C now keeps that target on the next mode
  change even if 24 °C was pending before removal. The queue resolves copied
  targets at dispatch, shows accepted changes until confirmation or two-minute
  expiry, and never automatically replays an uncertain send.

## Release verification

The [test suite](https://github.com/JoeQuantum/comfort_HA/actions/runs/50685062933),
[HACS validation](https://github.com/JoeQuantum/comfort_HA/actions/runs/50685062768)
and [release workflow](https://github.com/JoeQuantum/comfort_HA/actions/runs/50685062893)
passed on the v1.5.0 tag. The published notes matched the changelog, and
all 17 files in the [published ZIP](https://github.com/JoeQuantum/comfort_HA/releases/download/v1.5.0/kumo_cloud.zip)
matched the tested package.

On each of the four HA 2026 versions below, an isolated upgrade from v1.4.3
preserved all ten test entity IDs, including a renamed thermostat, through
mode changes and a restart. Home Assistant removed the saved password after
token verification and retained the rotated tokens. These checks used
installed Home Assistant packages with simulated cloud responses.

| Home Assistant | Python | Scope | Passed | Failures or errors | Skipped |
| --- | --- | --- | ---: | ---: | ---: |
| 2025.1.0 | 3.12 | Setup smoke test | 1 | 0 | 0 |
| 2026.10.0 | 3.14 | Integration suite | 199 | 0 | 0 |
| 2026.11.0 | 3.14 | Integration suite | 199 | 0 | 0 |
| 2026.12.0 | 3.14 | Integration suite | 199 | 0 | 0 |
| 2026.12.2 | 3.14 | Integration suite | 199 | 0 | 0 |

## Remaining hardware and account checks

Use [the evidence guide](EVIDENCE.md) to record sanitized observations.
These checks concern real equipment and vendor behavior. Keep the current
defaults until the evidence supports a change.

| Open question | Evidence to collect |
| --- | --- |
| Standby and HVAC activity | Compare cloud detail, status and pushes with LAN standby and the app during startup, heating, cooling and idle. Include delayed readings. Keep temperature-based inference. |
| Temperature offsets | Compare a nonzero `roomTempDisplayOffset` with simultaneous adapter, indoor, wireless and app readings in °C and °F. Establish units and sign before correcting readings. |
| Legacy availability | Compare connected and disconnected units with true, false and missing `isIoT`. Keep the five-minute telemetry limit for false or missing connection flags. |
| Kumo Station | Verify cloud station identity, outdoor temperature, Wi-Fi signal and their units. Cover absent, multiple, stale, zero and negative readings before adding sensors. |
| Models, fans and vanes | Compare model names with nameplates and pair each app label with its returned API value. Verify speed counts and quiet, auto and swing behavior before changing mappings. |
| Multi-site sessions | Check whether signing in or refreshing tokens for a second site invalidates the first session. Verify both sites after a restart. |
| Reconnects and acknowledgements | Compare app, push and poll timing after reconnects and physical remote overrides. Observe how quickly a manual change appears. [Late Heat/Cool reports](EVIDENCE.md#late-heatcool-reports) are measured. Never repeat a command just to measure a lost acknowledgement. |

### Deferred design work

- Use [Sensors only](README.md#use-cloud-sensors-with-local-climate-control) alongside
  the [built-in LAN integration](https://www.home-assistant.io/integrations/mitsubishi_comfort/)
  when one site needs local control. Revisit automatic fallback only with a
  clear owner for each unit and a way to reconcile state after recovery.
  Never resend an uncertain command over the other connection.
- Defer schedules, new device associations and per-device model overrides
  until the API behavior, identities and recovery paths are verified.
- Keep the Mitsubishi Fahrenheit table and current rounding rule. For
  example, 68.9 °F selects 69 °F (21 °C). Revisit fractional inputs with
  paired app and API observations around conversion boundaries.

## Planning history

The [December review baseline](https://github.com/JoeQuantum/comfort_HA/blob/b234474967a8ce8ded2933e6b6a75db5de8cfa7e/ROADMAP.md)
preserves the original acceptance criteria and links to individual upstream
reports. It drew on [11 issues](https://github.com/jjustinwilson/comfort_HA/issues?q=is%3Aissue+updated%3A2026-03-20..2026-12-20)
and [14 pull requests](https://github.com/jjustinwilson/comfort_HA/pulls?q=is%3Apr+updated%3A2026-03-20..2026-12-20)
active in the upstream repository from March 20 through December 20, 2026.
