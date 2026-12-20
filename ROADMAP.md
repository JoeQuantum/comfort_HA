# Mitsubishi Comfort development roadmap

## Baseline

The last published release at this review was [v1.4.3](https://github.com/JoeQuantum/comfort_HA/releases/tag/v1.4.3). [Main at e952cd2](https://github.com/JoeQuantum/comfort_HA/commit/e952cd223857ff98292a9b3d21f431197e582932) was seven commits ahead. Check current PR status before starting work.

- **1.4.2** introduced the bounded recent-telemetry fallback for false offline reports and HA temperature API fixes.
- **1.4.3** included [#4](https://github.com/JoeQuantum/comfort_HA/pull/4). Preserve combined commands, bounded authentication recovery, pending-state expiry, read ordering, profile retention, native Celsius handling and diagnostic redaction.
- **Merged after 1.4.3** in [#6](https://github.com/JoeQuantum/comfort_HA/pull/6): Socket.IO push and polling fallback. Verify subscription changes, reconnect backoff, stale events, token rotation and poll failure on the release candidate.

## Open reviews at the December 19, 2026 audit

All three proposals target main independently. The following is a suggested review order. Recheck each diff after any related merge.

| Proposal | Review question | Evidence needed |
| --- | --- | --- |
| [#7 · Preserve pushed humidity](https://github.com/JoeQuantum/comfort_HA/pull/7) | Can an older poll omit humidity without clearing a newer push? | Preserve the value and its field timestamp. A genuinely newer omission must still clear the reading. Run the ordering and push regressions together. |
| [#8 · Reconnect placeholders and auto mode](https://github.com/JoeQuantum/comfort_HA/pull/8) | Can a transient placeholder be distinguished from a real zero or an unknown mode? | Exercise full polls, single-device reads and pushes with and without prior values. Preserve real 0 °C. Verify that turn-on sends the settable auto mode rather than a reported auto stage. |
| [#9 · Command scheduling](https://github.com/JoeQuantum/comfort_HA/pull/9) | Does a five-second per-unit send interval and coalescing improve delivery enough to justify latency and earlier optimistic display? | Compare same-unit bursts with independent units. Test refusal of an earlier change copied into a later dual target, 429 backoff, timeout, conflicting reports and unload. Explicitly decide when intent becomes visible and whether to change the two-minute expiry. |

## Follow-up work from the upstream review

The November 13 review covered 24 issues and 21 pull requests in [the original repository](https://github.com/jjustinwilson/comfort_HA). Its reproductions used a pre-1.4.3 snapshot. Treat them as regression cases and leads. Confirm each on current code before describing it as a defect.

### Compatibility and configuration

- Verify the oldest advertised HA version by importing both platforms and exercising setup. Check availability of `AddConfigEntryEntitiesCallback` on that baseline. The two CI versions alone cannot establish minimum-version support.
- Evaluate multiple sites under one account. Site selection currently precedes a username-based unique ID. Design a migration that keeps existing entries and entity identities stable, prevents duplicate sites and supports reauthentication. Test two sites, renamed sites and reload.
- Check model and fan capabilities across profiles. Compare the vendor description with independently verified model metadata. If user overrides are needed, design a generic opt-in mechanism with a fallback. Keep installation-specific mappings private.

### Reliability and data quality

- Reproduce rate limits separately for normal requests and token refresh. Measure retry volume across units before proposing a shared account cooldown. Ensure an unavailable unit cannot block other units indefinitely.
- Document fractional Fahrenheit policy with table-boundary examples before changing rounding. Cover half-degree Celsius, dual targets and active versus idle inference. Inferred activity cannot establish compressor operation.
- Preserve real zero humidity, missing readings and optional wireless-sensor behavior. Investigate model-specific fan and vane labels with sanitized examples. Require evidence for schedule controls and new device associations before exposing them.

## Release evidence

Run the [documented checks](AGENTS.md) against the exact candidate. Keep a regression for older failed readbacks arriving after a successful poll, empty profile refreshes and DHCP discovery-key redaction. Record both HA versions and HACS status. Separately document any authorized live observations, including comparison with the vendor app, reconnects and command acknowledgement. Keep releases and hardware operations separate from automated regression runs.
