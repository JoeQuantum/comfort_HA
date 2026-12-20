# Mitsubishi Comfort development roadmap

## Next release

**All planned code changes through [PR #20](https://github.com/JoeQuantum/comfort_HA/pull/20)
are on [`main` at c6a8362](https://github.com/JoeQuantum/comfort_HA/commit/c6a83625000a2cc20ab233cf99cfbd4591c242aa).**
The latest published version is [v1.4.3](https://github.com/JoeQuantum/comfort_HA/releases/tag/v1.4.3).
The [manifest](custom_components/kumo_cloud/manifest.json) still says `1.4.3`,
and the [changelog](CHANGELOG.md) lists the new features under **Unreleased**.

**We recommend one 1.5.0 release.** The earlier 1.4.4, 1.4.5,
1.5.0 and 1.6.0 milestones were planning targets. The features and their
follow-up fixes now share one branch. Releasing them together keeps sensors-only
mode with its compatibility fixes and the command queues with their recovery
and removal fixes.

### Before tagging

- [ ] **Prepare a release PR.** Confirm the version, update the manifest and
  give the release a dated, nonempty changelog section such as `## [1.5.0] - YYYY-MM-DD`.
  Explain when users may need to sign in again, the five-second spacing between
  commands to one unit, and how to reassign automations before enabling
  **Sensors only**. Keep **Climate and sensors** as the default.
- [ ] **Verify the final commit.** Run the [documented tests](AGENTS.md) with
  Socket.IO installed. Check the minimum-version setup, the full [HA matrix](.github/workflows/tests.yml)
  and [HACS validation](.github/workflows/validate.yml). Record the commit and
  results. Give particular attention to upgrades from 1.4.3, token migration,
  reloads, stable entity IDs and removal followed by rediscovery.
- [ ] **Review the multi-site limitation.** The tests simulate two sites.
  If an authorized account is available, check that signing in to a second
  site leaves the first session working. Otherwise, disclose this unverified
  vendor behavior in the release notes.
- [ ] **Check the package and notes.** From a clean checkout, reproduce the
  [release workflow](.github/workflows/release.yml). Confirm that `kumo_cloud.zip`
  contains the updated `kumo_cloud/manifest.json` and translations, and that the proposed
  tag selects the correct changelog section. A local archive of `c6a8362`
  passed its integrity check but still contains the 1.4.3 manifest.
- [ ] **Get release approval.** Pushing a `v*` tag publishes a GitHub release.
  Once authorized, tag the verified commit and check the published notes,
  ZIP and HACS update path.

[Issue #5](https://github.com/JoeQuantum/comfort_HA/issues/5) remains open.
Its Socket.IO request landed in #6. Link the release there and close the
issue as follow-up. The hardware investigations below can continue separately.

## Merged changes

The 1.4.3 baseline includes the availability and native temperature fixes
from [#1](https://github.com/JoeQuantum/comfort_HA/pull/1) and [#3](https://github.com/JoeQuantum/comfort_HA/pull/3),
plus combined commands, bounded authentication recovery and ordered readbacks
from [#4](https://github.com/JoeQuantum/comfort_HA/pull/4).

| Merged since 1.4.3 | What changed |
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

## Verification through #20

[GitHub Tests](https://github.com/JoeQuantum/comfort_HA/actions/runs/50681363276)
and [HACS Validation](https://github.com/JoeQuantum/comfort_HA/actions/runs/50681363319)
passed on `c6a8362`. Local tests used installed Home Assistant packages with
synthetic cloud responses. The minimum-version run exercised setup, both
platforms, mode changes, two simulated sites and unload.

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
| Reconnects and acknowledgements | Compare app, push and poll timing after reconnects and physical remote overrides. Observe how quickly a manual change appears. Never repeat a command just to measure a lost acknowledgement. |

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
