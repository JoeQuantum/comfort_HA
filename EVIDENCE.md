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

## Recording physical checks

Use one row per observation. Omit unavailable fields. Do not send commands
to produce evidence without the equipment owner's agreement.

| Elapsed time | Anonymous unit | Source | Connected / isIoT | Device timestamp age | Mode / standby | Room / offset / units | Independent observation |
| --- | --- | --- | --- | --- | --- | --- | --- |
| | | | | | | | |

For reconnect or acknowledgement comparisons, record when the app changed,
when a push arrived and when polling confirmed it. Record lost
acknowledgements without retrying the command to obtain a measurement.
