# Mitsubishi Comfort implementation and evidence

## Monitoring and local control

Use one owner for each unit. For sites with reliable LAN control, set the
cloud entry to **Sensors only** and point controls at the built-in
integration. Remote sites can keep cloud climate entities. The current
choice applies to a whole site. A mixed-connectivity site would need
per-unit ownership before enabling automatic fallback.

The benefit of a second local client would be automatic routing before a
send. It would also require duplicate pairing, account-to-device mapping
and ordering between two clocks. Defer that client. Never transfer an
in-flight command to the other connection. If delivery is unknown, return
the error and read state again. On recovery, accept fresh reports under
the existing timestamp rules and let a user make a new request. The
monitoring tests simulate a lost cloud response and an independent local
entity during a cloud outage. There is no local writer to fail over to.

## Hardware evidence gates

| Question | Current decision | Evidence needed to change it |
| --- | --- | --- |
| Standby | HA 2026.12.2 reads the LAN status flag. Cloud capability and display fields alone cannot tell us the operating state. Keep temperature inference. | Compare time-aligned cloud detail, status, boolean pushes, local standby and the app during startup, active heat or cool and idle. Include a delayed record. |
| Display offset | Show the reported value without adjusting temperature. A zero cannot establish units or sign. | Compare a nonzero offset and simultaneous adapter, indoor, wireless and app temperatures in both unit systems. |
| Legacy adapters | [Upstream #36](https://github.com/jjustinwilson/comfort_HA/issues/36) reports fresh data alongside a false flag. Keep five minutes from the actual telemetry timestamp. | Compare connected and disconnected states against an independent observation for legacy and unknown adapters. Synthetic false, true and omitted flags cover expiry, empty data, failure and recovery. |
| Kumo Station | [pykumo #16](https://github.com/dlarrick/pykumo/issues/16) reports local `eqc.oat` in Celsius. The cloud v3 identifier, temperature, Wi-Fi signal path and units remain unverified. Do not label another device's RSSI as station signal. | Obtain sanitized site, station detail and status records plus independent readings. Require tests for no station, missing values, a real zero, negative readings, stale timestamps and more than one station before exposing sensors. |

Keep the comparison time relative to the first observation and replace all
account, site, zone and device identifiers with fictitious labels. Exclude
credentials, network information, property names and raw diagnostic files.

### What public records establish

- A [public legacy fixture](https://github.com/hughobrien/comfortd/blob/f138bc5337040aa56f983f98164b5b7129114be6/pkg/kumo/kumotest/fixtures/device_house.json)
  pairs `isIoT=false` with `connected=true`. Together with upstream #36,
  this rules out treating adapter type as a connection state. The synthetic
  transition test uses the same device timestamp for a positive and then
  a negative report, and requires fresh telemetry for recovery.
- The [v3 device example](https://github.com/dlarrick/pykumo/blob/e756fd2e52e28dc7410fb0a1b4e0b96bfca254f9/Cloud_api_v3.md)
  places `standby` inside `displayConfig`. The profile has a separate
  `hasStandby` capability. Neither field has been verified as a live
  operating signal. The push regression keeps both separate from a
  top-level boolean observation.
- [Another integration](https://github.com/EnumC/ha_kumo_ws/blob/8f4c8ec25487d878a3024ef47079cb6bd9ae0af5/custom_components/ha_kumo_ws/number.py)
  expresses calibration in Celsius. That does not establish whether
  cloud `roomTemp` already includes the correction. Diagnostics tests
  preserve positive and negative offsets without changing the reading.
- [The v3 API notes](https://github.com/ventz/mitsubishi-comfort-api-kumo/blob/4a3557b082eeb46cb3df0de175ddf5aee93cd0fa/KUMO-API-V3-DOC.md)
  describe `GET /v3/sites/{site_id}/kumo-station?refresh=false`. The
  example returns `kumoStationNotFound`. A successful response with
  verified units is still needed. Do not probe this optional endpoint
  on every site or infer station presence from a failed request.

## Models and controls

Use the vendor description with a material-code fallback. A registry value
derived from the same cloud data cannot independently verify the model.
Compare against a nameplate or independently provisioned LAN controller
before proposing a correction. No per-household overrides are shipped.
If verified discrepancies require an override, make it an optional label
per device, resettable to the vendor value, and keep it independent of
identity and control capabilities.

[Upstream #6](https://github.com/jjustinwilson/comfort_HA/issues/6) reports
quiet and auto vane labels and [#7](https://github.com/jjustinwilson/comfort_HA/issues/7)
reports a rejected speed. The tests exercise three and five speed profiles,
zero speeds, explicit exclusions, and round trips for `low` and `midpoint`.
That verifies internal consistency only. Require a paired app label and
returned API value for each model before narrowing speed lists by count.
Keep schedules and new device associations out until read and write
semantics, identities and recovery behavior are documented.

The [0.6.3 library](https://pypi.org/project/mitsubishi-comfort/0.6.3/)
reads Kumo Station temperature at `eqc.oat` and Wi-Fi signal under
`adapter.status.localNetwork.stationMode.RSSI` on the LAN. Its cloud
indoor-unit path handles automatic fan speed independently of the count of
manual speeds. Its three-speed mapping omits the two extreme speeds. Its
four-speed mapping omits the quietest. Use those as comparison cases for
future device checks. The controls here retain automatic fan speed when
explicitly supported on a unit with zero manual speeds.

## Timing and recovery experiments

- With four synthetic endpoints taking 20 ms each after zone lookup, the
  four-slot poll took approximately 21 ms, 41 ms and 164 ms for one, two
  and eight units. This measures the coordinator with mocked network I/O.
  A separate test holds one unit open until the other publishes. Sharing
  the site poll avoids a new timer and zone-list request per device.
- Two simultaneous 429 responses previously scheduled independent 60-second
  retries. With a 90-second Retry-After, both calls now end without another
  attempt and the same account defers new reads and refresh. Short waits
  allow two retries. A second account stays independent. Keep profiles
  behind detail reads. Reducing their frequency would delay detection of
  changed limits and capability recovery.
- A matching push clears an accepted pending value. The next remote
  override is visible in that event's callback, before a lagging poll
  finishes. This measures processing order, not network latency. A longer
  window would prolong a disagreement when confirmation is lost.
- Each setup smoke run loads and unloads two simulated sites across six
  cycles with one push start and stop per cycle. Token invalidation between
  two real vendor sessions remains a live check.

## Late Heat/Cool reports

Jack Mathews measured commands and reports on three units with PAC-USWHS002-WF-2
adapters from December 20 to 27, 2026. The [findings and raw logs](https://github.com/smack000/comfort_HA/blob/main/docs/cloud-behavior.md)
are in the smack000 fork. They come from one house and one adapter model.

| Measured | Result |
| --- | --- |
| One Heat/Cool command alone | 0 of 167 lost, though 99 briefly showed older targets |
| Two different ones, 5 to 65 seconds apart | 11 of 36 ended on the first |
| The second one sent by the rule in `hold.py` | 0 of 32 lost, against 3 of 12 at a fixed 20 seconds the same day |
| Cool, then back to Heat/Cool | 10 of 39 kept the targets from Cool |
| Off soon after a Heat/Cool command | The unit turned itself back on 3 times |
| Heat or Cool alone | 0 lost in 24 and 5 trials |
| Turning a unit on 10 seconds after an off | The cloud dropped the command in 1 of 30 |
| Heat/Cool sent soon after a change in the app | The unit went back to the app's target in 3 of 9 |
| Turning a unit on | In 28 of 156 the unit's next report, 0.5 to 4.5 seconds later, still said off. The one after it, 5 to 10 seconds later, was right |
| A fan change 25 to 36 seconds after a Heat/Cool command | 7 of 33 went back to the older targets. At 5 seconds, or with the fan change first, none of 39 did |
| Dry, in rooms at 62 to 65 °F | 22 of 22 went back to the mode before it within two minutes: Heat/Cool, Cool, Fan only or off |

The fork was then tested through Home Assistant on the same units, with a second
cloud session reading each one.

| Fork version | Ended right | Thermostat showed something nobody asked for |
| --- | --- | --- |
| Waits, and checks targets | 83 of 87, 2 of them after a repeat | 113 of 153, both rows together (3 could not be judged) |
| 1.6.0, also checks off and mode changes | 69 of 69, some after a repeat | See above |
| Next build, also keeps changes shown | 59 of 66, 2 of them after a repeat | 3 of 66 |
| Same, with two of the causes fixed | 39 of 39, 1 of them after a repeat | 0 of 39, but 3 changes from the app showed late |
| All rules but the wait after a turn-on | 41 of 51, 2 of them after a repeat | Not counted: 9 of the 10 others were Dry or Cool picked in the app |
| The same with that wait, tested on turn-ons | 42 of 42, 1 of them after a repeat | 1 of 42, for a tenth of a second |
| With the fixes from reviews | 53 of 54, 4 of them after a repeat | 0 of 54 |
| Also leaves an unseen off alone | 59 of 60, 3 of them after a repeat | 1 of 60, for under a tenth of a second |
| Also reads the unit before a command that waited | 59 of 60, 5 of them after a repeat | 0 of 60 |

- Four of the 7 failures in the third row were app changes made 20 to 40 seconds
  after one from Home Assistant. Nothing in the record separates those two.
- The 3 late ones were units turned off in the app within about a second of
  being turned on from Home Assistant. They stayed off, but showed as on until
  the check three minutes later.
- The 10 in the fifth row: Dry didn't stay on (3). Cool picked in the app stayed on, but a
  single target from Home Assistant was refused because it still showed Heat/Cool (4), or
  the test wrongly expected Heat/Cool to win (2). One was the failure that the wait after a
  turn-on fixes: a range was refused, and the unit fell back to Cool and stayed there.
- The one in the seventh row was a range lost to a fan change, repeated and
  lost again. The trial ended before the second repeat. The one in the eighth row was Cool
  picked in the app, which stayed on. The test wrongly expected Heat/Cool. In the last row, the
  test stopped watching 25 seconds before the unit came back to the right targets by itself.
- An off made in the app just before a command went out was undone in 2 of 6 tries, on a
  test build that made commands wait as they do for a rate limit. The cloud's
  copy of the command hid the off, and when the cloud took the copy back, that looked like a
  dropped turn-on. An off now counts as one only if the unit was already off. With that, 16 of 17
  held. In the other, the command went out before anything showed the off. Since then a
  command that waited reads the unit once more before it goes out. With that, 24 of 24 offs held, made 1, 3
  or 5 seconds before the command was due. In one of them a late report hid the off from that read too. The unit didn't take
  the command, but showed as Heat/Cool for two and a half minutes.
- After a repeat, the older targets can come back once more. In 3 of 7 they did, 10 to 25 seconds after it,
  and the right ones were back 85 to 100 seconds after it with nothing more sent.
- The repeat after a turn-on the cloud really dropped has only run in tests that replay the
  recorded failure.

- A read right after a command returns that command, not the unit's answer. An off
  or a turn-on moves `updatedAt` to the moment the cloud took it, and other changes
  leave it alone. Only a later `updatedAt` is a report from the adapter.
- A late report also has a new `updatedAt`. It looks the same as a manual change,
  so accepting the newest report cannot catch it.
- Pushes missed some of these reports. The waits and checks use reads only.
- The likely cause is that the adapter applies a Heat/Cool command a second time,
  up to about 100 seconds later. That fits the measurements but is not confirmed.
- The code in this repository was tested only with simulated and recorded reports.
  The live runs used the same rules in the fork, on three units in one house, with
  resends on. The resend option and its default (off), the rule that a range set
  elsewhere drops one that waits, and actions that wait for the cloud to accept
  their targets were tested on the simulated cloud only.

## Recording physical checks

Use one row per observation. Omit unavailable fields. Do not send commands
to produce evidence without the equipment owner's agreement.

| Elapsed time | Anonymous unit | Source | Connected / isIoT | Device timestamp age | Mode / standby | Room / offset / units | Independent observation |
| --- | --- | --- | --- | --- | --- | --- | --- |
| | | | | | | | |

For reconnect or acknowledgement comparisons, record when the app changed,
when a push arrived and when polling confirmed it. Record lost
acknowledgements without retrying the command to obtain a measurement.
