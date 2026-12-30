# Mitsubishi Comfort contributor guide

This repository provides the Home Assistant custom integration for the Mitsubishi Comfort / Kumo Cloud v3 service. Keep the domain and installation path `custom_components/kumo_cloud/` stable. The similarly named built-in integration and upstream forks have different contracts. Reproduce issues on the target branch before carrying over fixes.

Start with [README.md](README.md) for behavior, [CHANGELOG.md](CHANGELOG.md) for releases and [ROADMAP.md](ROADMAP.md) for open proposals. Check the branch and commit first. Version 1.4.3 in the manifest alone cannot identify whether a checkout includes Socket.IO push.

## Work locally or in Codex Cloud

Follow the [test matrix](.github/workflows/tests.yml) with Python 3.14. Use a separate environment for each Home Assistant version in the matrix. From the repository root, the following POSIX shell commands reproduce the matrix without modifying a global installation.

```sh
set -eu
venvs="$(mktemp -d)"
for ha in 2026.10.0 2026.11.0 2026.12.0 2026.12.2
do
  python3.14 -m venv "$venvs/$ha"
  py="$venvs/$ha/bin/python"
  "$py" -m pip install "homeassistant==$ha" 'python-socketio[client]>=5.11.0'
  "$py" -m unittest discover -s tests -v
done
```

Reuse prepared environments when the Home Assistant version and dependencies match. Create isolated environments for any missing versions. Run the suite once per version and report versions, counts, failures and skips separately. No live account, private network, HVAC commands or running HA server are needed.

GitHub runs [HACS validation](.github/workflows/validate.yml) and [Hassfest](.github/workflows/hassfest.yml) on pushes and pull requests. Keep all checks enabled. Declare the minimum Home Assistant version in [hacs.json](hacs.json). Hassfest rejects the `homeassistant` key in the integration manifest.

Separately run the minimum-version setup test using Python 3.12 in an
isolated environment with `homeassistant==2025.1.0` and
`python-socketio[client]>=5.11.0` installed.

```sh
python -m unittest discover -s tests -p test_minimum.py -v
```

## Code and regression map

| Area | Preserve | Tests |
| --- | --- | --- |
| `api.py`, `config_flow.py`, `__init__.py` | Session lifecycle, authentication, setup, site selection and unload | [Authentication](tests/test_auth.py), [setup](tests/test_setup.py) |
| `coordinator.py`, `push.py` | Poll authority, field timestamps, subscription cleanup and pending state | [Ordering](tests/test_refresh_order.py), [availability](tests/test_availability.py), [push](tests/test_push.py), [cache](tests/test_command_cache.py) |
| `commands.py`, `heat_cool.py`, `hold.py`, `settle.py` | Send order and spacing, waiting Heat/Cool targets, and the later checks | [Scheduling](tests/test_scheduling.py), [waiting](tests/test_hold.py), [checks](tests/test_settle.py), [display](tests/test_display.py) |
| `climate.py`, `temperature.py`, `last_hvac_mode.py` | Mode semantics, dual targets, conversions and power transitions | [Climate commands](tests/test_climate_commands.py) |
| `entity.py`, `sensor.py`, `diagnostics.py` | Stable identities, per-device availability, optional wireless readings and privacy | [Availability](tests/test_availability.py), [diagnostics](tests/test_diagnostics.py) |

## Review rules

- Add a deterministic failing case before fixing a race. Use synthetic records, controlled timestamps and explicit completion order. Exercise both the stale response and the later legitimate update. Reuse [test helpers](tests/helpers.py).
- Keep the one-minute poll authoritative for availability. Push can refresh an already polled unit. It cannot revive a failed poll. A false or absent connected flag requires a valid, timezone-aware device timestamp within five minutes. Repeated reads of old data must not extend that window.
- Preserve per-field ordering across polls, command readbacks and pushes. Distinguish an omitted field from an explicit null or a valid zero. Check that older failures cannot undo newer successes. Retain the last valid optional profile on transient failure and remove it when its device disappears.
- Validate combined HVAC mode and temperature requests together and send one command. Keep accepted pending values separate from telemetry. Confirm by matching values, expire pending state after two minutes and never automatically replay a timed-out command. Test rejection, concurrent changes and late reports.
- Keep showing an accepted change until the unit reports it, its last repeat fails, a check finds it undone while resends are off, or someone changes the unit elsewhere. A read right after a send holds only the cloud's copy of it. Build preserved values from reports and checks, never from what is only shown. A change made elsewhere must still appear, and a newer off always wins over a repeat.
- Treat the times and limits in `hold.py` and `settle.py` as measurements. Change them only with new [live evidence](https://github.com/smack000/comfort_HA/blob/main/docs/cloud-behavior.md). A repair needs a report newer than the send that shows an older value. The one exception is a mode command whose copy the cloud took back, proven by the exact `updatedAt` of that copy. A repair goes through the queue and gives way to any newer command. Use [the virtual cloud](tests/virtual_cloud.py) to test commands minutes apart.
- Every device command goes through `KumoCloudAPI.send_command` with both callbacks: `still_wanted`, the gate that checks membership and resolves kept targets right before each attempt, and `started`, which alone marks an attempt as made. Test mocks must await `still_wanted` and call `started`; a mock that takes fewer arguments raises a `TypeError` that can hang a test instead of failing it. Code called from `HeatCoolGuard.note_report` must not update the entities: the coordinator publishes once, after it stores the report.
- Preserve half-degree Celsius steps without a Fahrenheit round trip. Use the Mitsubishi table for Fahrenheit and keep fractional-input behavior explicit. Test unit changes without reloading, both auto bounds and the distinction between requested mode and inferred activity.
- Bound authentication recovery. Share refresh across concurrent requests, persist rotated credentials and surface exhausted authentication through reauthentication. Distinguish transport errors from invalid credentials. Test socket rejection and unload without leaking background tasks.
- Use fictitious identifiers in fixtures. Check redaction in dictionary keys, nested values and serialized discovery objects, including DHCP metadata. Never commit household model overrides, credentials, raw diagnostics or captured account data.

## Delivery

Keep fixes scoped to the affected behavior. Check open PRs before implementing overlapping work. Update user-facing documentation when behavior changes. Report mocked, installed-HA and physical-device evidence separately. For an authorized release, align the manifest version and exact changelog heading before tagging. The [release workflow](.github/workflows/release.yml) publishes `kumo_cloud.zip` on a `v*` tag.
