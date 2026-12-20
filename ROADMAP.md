# Mitsubishi Comfort development roadmap

## Review status

The implementation is staged as dependent pull requests. Review from the
top down. After merging each base, retarget the next PR to main and rerun
checks. Preserve commit ancestry or rebase the remaining branches after
squashing. No release tags are part of this work.

| Review order | Scope | Status |
| --- | --- | --- |
| [#10](https://github.com/JoeQuantum/comfort_HA/pull/10) | 1.4.4 readings, humidity and reconnects | Includes Jack Mathews’ changes from #8 with additional fixes. |
| [#11](https://github.com/JoeQuantum/comfort_HA/pull/11) | 1.4.5 command validation and English and French errors | Keeps the existing Fahrenheit selection policy. |
| [#12](https://github.com/JoeQuantum/comfort_HA/pull/12) | 1.5.0 command queues, concurrent reads, cooldowns and diagnostics | Alternative to #9. Keep the two-minute window and display changes after acceptance. |
| [#13](https://github.com/JoeQuantum/comfort_HA/pull/13) | 1.6.0 token migration and legacy adapter regressions | Retain the existing freshness rule. |
| [#14](https://github.com/JoeQuantum/comfort_HA/pull/14) | Sensors-only setup and options | Optional per site. Climate and sensors remain the default. |
| [#15](https://github.com/JoeQuantum/comfort_HA/pull/15) | Repairs, standby diagnostics, station and local control evaluation | Ship only evidence-backed behavior. See [hardware checks](EVIDENCE.md). |
| [#16](https://github.com/JoeQuantum/comfort_HA/pull/16) | HA 2025.1.0 compatibility and CI | Include the import and options reload fixes in any release containing #14. |
| [#17](https://github.com/JoeQuantum/comfort_HA/pull/17) | Multiple sites | Preserve existing IDs and check site access on sign-in. |
| [#18](https://github.com/JoeQuantum/comfort_HA/pull/18) | Profile capabilities and model fallback | Respect explicit exclusions. Verify model-specific labels independently. |
| [#19](https://github.com/JoeQuantum/comfort_HA/pull/19) | Queue recovery, log privacy, auto-only fan support and reload checks | Include the queue and privacy fixes in any release containing #12. |

Do not merge #8 or #9 on top of the overlapping replacements without a
fresh comparison. The original acceptance criteria below describe the
starting point at the time of planning. [Evidence and decisions](EVIDENCE.md)
separate offline findings from the remaining physical checks.

## Proposed releases

The December 20, 2026 review compared [main at e576e8b](https://github.com/JoeQuantum/comfort_HA/commit/e576e8b9da0066064e78a04bee948f1376c23347) with [11 issues](https://github.com/jjustinwilson/comfort_HA/issues?q=is%3Aissue+updated%3A2026-03-20..2026-12-20) and [14 pull requests](https://github.com/jjustinwilson/comfort_HA/pulls?q=is%3Apr+updated%3A2026-03-20..2026-12-20) active from March 20 through December 20. These versions are planning targets. [#7](https://github.com/JoeQuantum/comfort_HA/pull/7), [#8](https://github.com/JoeQuantum/comfort_HA/pull/8) and [#9](https://github.com/JoeQuantum/comfort_HA/pull/9) targeted main independently. #7 has since merged. #8 and #9 remain open. Recheck each diff after related changes land.

| Target | Goal | Evidence needed before release |
| --- | --- | --- |
| 1.4.4 | Consistent readings after polls, pushes and reconnects | Both room-temperature entities agree and older snapshots cannot erase newer readings. |
| 1.4.5 | Validate complete commands and explain cloud rejections | Every outgoing setpoint passes validation, including values copied from device state. |
| 1.5.0 | Schedule commands per unit and handle account rate limits | Concurrent calls preserve user intent without replaying failed commands or blocking unrelated units indefinitely. |
| 1.6.0 | Remove stored passwords and verify legacy adapter behavior | Existing entries survive migration and restart. Offline detection still rejects stale data. |

## 1.4.4 · Consistent readings

- **Ship Socket.IO push with polling fallback.** [#6](https://github.com/JoeQuantum/comfort_HA/pull/6) merged after 1.4.3. Verify subscription changes, reconnect backoff, stale events and token rotation. A fresh poll must restore availability when connectivity returns. Push must never postpone the one-minute poll or revive a unit after a failed poll.
- **Preserve newer humidity ([#7](https://github.com/JoeQuantum/comfort_HA/pull/7), merged).** Keep this behavior specific to humidity so an omitted connection flag still falls back to the adapter. An older poll omitting humidity must keep the pushed value and its field timestamp. A genuinely newer omission can clear it. Test zero, null and omission separately.
- **Use one accepted room-temperature reading.** With mocked device detail at 22 °C and the zone adapter at 21 °C, the [climate entity](custom_components/kumo_cloud/climate.py) showed 22 °C while the [standalone sensor](custom_components/kumo_cloud/sensor.py) showed 21 °C. Test full polls, single-device readbacks and pushes against the same source. Keep the optional wireless sensor independent. See [upstream #5](https://github.com/jjustinwilson/comfort_HA/issues/5) and [upstream #47](https://github.com/jjustinwilson/comfort_HA/issues/47).
- **Handle partial reconnect records in [#8](https://github.com/JoeQuantum/comfort_HA/pull/8).** When the adapter reports an unset mode and 0 °C but device detail omits temperature, retain the last valid reading or show unknown on first load. Preserve a genuine 0 °C. Verify that an unknown mode does not imply off and that `turn_on` sends `auto` for either reported auto stage. See [upstream #14](https://github.com/jjustinwilson/comfort_HA/issues/14).

## 1.4.5 · Command validation and cloud errors

[upstream #46](https://github.com/jjustinwilson/comfort_HA/issues/46) and [upstream #47](https://github.com/jjustinwilson/comfort_HA/issues/47) describe rejected Fahrenheit commands. On this branch a mocked 71 °F heat request produced a valid 22 °C target. With a synthetic cooling value of 26.4444444 °C, the same request copied that value into the outgoing payload after validation. Whether real adapters supply such a value is unconfirmed.

- **Validate the final payload before sending.** Check explicit and preserved setpoints for finite values, profile limits and 0.5 °C increments. Check the order of dual targets in auto mode. Cover single targets, partial ranges, combined mode changes and `turn_on`. Reject invalid combinations before any write. Never send an automatic off command after an auto-mode failure.
- **Keep the conversion policy explicit.** Preserve native Celsius steps and the Mitsubishi lookup for whole Fahrenheit values. Record that 68.9 °F currently selects 69 °F (21 °C). [upstream #35](https://github.com/jjustinwilson/comfort_HA/issues/35) and [upstream #40](https://github.com/jjustinwilson/comfort_HA/pull/40) propose 20.5 °C. Test both sides of table boundaries and live unit changes before revising the policy.
- **Translate command errors.** Use Home Assistant translation keys for known rejections such as `invalidSpHeatIncrement`. Identify the affected unit and explain how to correct the setting. Test a known error in a second language and a generic fallback for unknown codes. Verify redaction of credentials and identifiers and exclude raw response bodies from logs.

## 1.5.0 · Command scheduling, throttling and diagnostics

- **Revise [#9](https://github.com/JoeQuantum/comfort_HA/pull/9) after the earlier fixes.** Compare five-second spacing and coalescing for one unit with simultaneous requests to different units. In a mocked test of the PR branch, a heat-mode request resent 24 °C after the cloud rejected a change from 19 °C to 24 °C. Resolve copied settings from accepted state at send time while preserving explicit changes. Test successful batches, refusal, cancellation after dispatch, timeouts and unload. Never replay a command whose delivery is uncertain.
- **Keep pending settings separate from telemetry.** Show settings after cloud acceptance and clear them on matching reports. Retain the two-minute expiry while evaluating immediate display and a longer window. Test a matching push, a physical remote override and a lagging poll in sequence. Measure how quickly the override becomes visible. See [upstream #31](https://github.com/jjustinwilson/comfort_HA/pull/31).
- **Isolate device refreshes.** Simulate a timeout on one unit while a second unit reports a new temperature. The healthy unit should publish its reading on schedule. Compare per-device coordinators with bounded concurrent reads. Keep account-wide authentication and rate limits shared. Test recovery, out-of-order responses and unload during a retry.
- **Coordinate HTTP 429 responses** ([upstream #20](https://github.com/jjustinwilson/comfort_HA/pull/20)). Current request retries can sleep for 60, 120 and 240 seconds. Measure simultaneous throttling across units and test token refresh separately. Evaluate an account cooldown that honors `Retry-After`, bounded retries with jitter and less frequent profile reads. Prioritize device state and measure setup time before imposing any global delay.
- **Explain what the user sees.** Include integration and HA versions, update source, last successful poll and push times, and the reason for unavailability in redacted diagnostics. Compare device, adapter and wireless readings alongside `roomTempDisplayOffset`. Verify its units and meaning on hardware before applying any correction.

## 1.6.0 · Credentials and legacy adapters

- **Migrate to token-only storage** ([upstream #37](https://github.com/jjustinwilson/comfort_HA/issues/37), [upstream #43](https://github.com/jjustinwilson/comfort_HA/pull/43)). [Config flow](custom_components/kumo_cloud/config_flow.py) still saves passwords and [setup](custom_components/kumo_cloud/__init__.py) uses them as a fallback. Use passwords only during interactive login or reauthentication. Remove legacy passwords after successful authentication and persistence of replacement tokens. Test new installs, interrupted migration, restart, concurrent token rotation and revoked credentials. Keep entry and entity IDs stable. Explain when users will need to sign in again.
- **Verify legacy connection flags** ([upstream #36](https://github.com/jjustinwilson/comfort_HA/issues/36), [upstream #41](https://github.com/jjustinwilson/comfort_HA/pull/41)). Collect sanitized examples for `isIoT=false`, true and missing. Compare successful polls with confirmed device connectivity. Keep the five-minute, timezone-aware telemetry check for false or absent connection flags. A repeated stale record must never extend that window. Test failed polls, empty details and recovery before changing availability rules.

## Working alongside the built-in integration

The [built-in Mitsubishi Comfort integration](https://www.home-assistant.io/integrations/mitsubishi_comfort/) controls indoor units over the LAN. The cloud integration can serve remote properties and provide additional sensors where Home Assistant already handles local control. The proposals below have no assigned release. The 1.4.5 plan covers translated errors, and 1.5.0 covers independent device refreshes.

### Optional sensors-only mode · Medium priority

Let a household use `mitsubishi_comfort` for local climate control and `kumo_cloud` for monitoring without adding a second thermostat for each zone.

- Offer **Sensors only** per configuration entry during setup and in integration options. Keep **Climate and sensors** as the default for new and existing installations. Allow either mode without requiring the built-in integration.
- In sensors-only mode, load the sensor platform and skip cloud climate entities. Keep Socket.IO updates, polling fallback and diagnostics. Retain room temperature, humidity, Wi-Fi signal, firmware, filter reminders and supported wireless sensor readings, including battery and signal strength.
- Verify that setup, mode changes, reconnects and reloads send no HVAC commands in sensors-only mode. Test a cloud outage alongside local control. The cloud integration must leave the built-in entities untouched.
- Test switching both ways and restarting. Preserve sensor IDs and history, restore the original cloud climate IDs when re-enabled, and avoid duplicate subscriptions. Explain that automations targeting a cloud thermostat need to be reassigned before disabling it.

### Other proposals

- **High priority · Verify reported standby.** The [built-in climate entity](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/mitsubishi_comfort/climate.py) uses the unit’s standby flag to report idle. Look for an equivalent in sanitized cloud detail, status and push records. Compare transitions against local readings during startup, idle and heating or cooling. Keep temperature-based inference when evidence is missing or stale. Avoid treating either signal as proof of compressor operation.
- **Medium priority · Home Assistant Repairs.** Raise one actionable issue for persistent, user-correctable problems such as unsupported adapter configurations. Use the existing reauthentication flow for expired credentials. Test that transient failures stay quiet, repeated errors do not create duplicates and recovery clears the issue.
- **Medium priority · Investigate Kumo Station.** Verify whether the cloud exposes outdoor temperature and Wi-Fi signal, how to identify the station and which units the readings use. Require sanitized examples and tests for missing data before adding read-only sensors.
- **Long term · Evaluate optional local control with cloud fallback.** Compare the benefit with running sensors-only mode alongside the built-in integration. Preserve cloud-only operation for remote sites. Define which connection controls each unit and how state is reconciled after recovery. Test lost acknowledgements and never replay a command over the other connection when delivery is uncertain.

## Existing coverage and remaining work

The release baseline is [v1.4.3](https://github.com/JoeQuantum/comfort_HA/releases/tag/v1.4.3).

- **1.4.2** introduced the bounded recent-telemetry fallback for false offline reports and HA temperature API fixes.
- **1.4.3** included [#4](https://github.com/JoeQuantum/comfort_HA/pull/4). Preserve combined commands, bounded authentication recovery, pending-state expiry, read ordering, profile retention, native Celsius handling and diagnostic redaction.
- **Other protections to retain** include native climate humidity, safe handling of malformed timestamps, distinct authentication and transport errors, and the release workflow that attaches `kumo_cloud.zip`.

The November 13 review covered 24 issues and 21 pull requests in [the original repository](https://github.com/jjustinwilson/comfort_HA). Its reproductions used a pre-1.4.3 snapshot. Treat them as regression cases and leads. Confirm each on current code before describing it as a defect.

### Compatibility and configuration

- Verify the oldest advertised HA version by importing both platforms and exercising setup. Check availability of `AddConfigEntryEntitiesCallback` on that baseline. The CI matrix alone cannot establish minimum-version support.
- Evaluate multiple sites under one account. Site selection currently precedes a username-based unique ID. Design a migration that keeps existing entries and entity identities stable, prevents duplicate sites and supports reauthentication. Test two sites, renamed sites and reload.
- Check model and fan capabilities across profiles. Compare the vendor description with independently verified model metadata. If user overrides are needed, design a generic opt-in mechanism with a fallback. Keep installation-specific mappings private.
- Investigate model-specific fan and vane labels with sanitized examples. Require evidence for schedule controls and new device associations before exposing them. Inferred HVAC activity cannot establish compressor operation.

## Release evidence

The initial December 20 review used isolated methods. The current stack
has since run against installed Home Assistant packages with synthetic cloud
responses. These are integration regression tests, separate from the HA
Core project suite and physical-device testing.

| Home Assistant | Python | Local result | Failures | Skips |
| --- | --- | --- | --- | --- |
| 2025.1.0 | 3.12 | 1 setup smoke test passed | 0 | 0 |
| 2026.10.0 | 3.14 | 195 passed | 0 | 0 |
| 2026.11.0 | 3.14 | 195 passed | 0 | 0 |
| 2026.12.0 | 3.14 | 195 passed | 0 | 0 |
| 2026.12.2 | 3.14 | 195 passed | 0 | 0 |

GitHub Tests and HACS Validation passed on #10 through #18. Check the
final review branch and rerun after integration. A passing workflow does
not establish the hardware observations in EVIDENCE.md.

Run the [documented checks](AGENTS.md) against the exact candidate. Keep a regression for older failed readbacks arriving after a successful poll, empty profile refreshes and DHCP discovery-key redaction. Record results separately for every Home Assistant version in the [CI matrix](.github/workflows/tests.yml) and report HACS status. Separately document any authorized live observations, including comparison with the vendor app, reconnects and command acknowledgement. Keep releases and hardware operations separate from automated regression runs.
