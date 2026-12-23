# Emaldo Battery — Home Assistant Custom Integration

[![GitHub Release](https://img.shields.io/github/release/wertigpar/ha-emaldo.svg?style=flat-square)](https://github.com/wertigpar/ha-emaldo/releases)
[![License](https://img.shields.io/github/license/wertigpar/ha-emaldo.svg?style=flat-square)](https://github.com/wertigpar/ha-emaldo/blob/main/LICENSE)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=flat-square)](https://github.com/hacs/integration)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=wertigpar&repository=ha-emaldo&category=integration)

> **Companion integration:** [Battery Optimizer](https://github.com/wertigpar/ha-battery-optimizer) — an optimizer/control layer that builds better schedules than the internal AI and pushes them to Emaldo via this component (manual-sell arbitrage, PV sell strategy, forced-sell control). Install both for enhanced battery control.

A Home Assistant custom integration for [Emaldo](https://emaldo.com/) battery systems. Provides real-time power monitoring, battery state tracking, schedule visualization, and full override control via services.

## Features

- **Real-time + daily energy sensors** — Battery SoC/capacity/power, grid power/import/export, load power/energy, solar power/energy, EV charge power
- **Schedule visualization** — Exposes the Emaldo AI schedule and override data as chart-ready attributes
- **Override services** — Set time-range overrides, push full 96-slot schedules, or reset to the internal AI plan
- **Advanced services** — EV smart schedule writes, historical solar backfill for Energy Dashboard, and AI Battery Range write
- **Scheduled mode** — Drive the battery's own hourly plan (the one set in the app under Battery Strategies) via `emaldo.set_scheduled_mode`, including the reserve mode and battery range it runs with
- **E2E communication** — Reads and writes override slots via Emaldo's end-to-end encrypted channel
- **EV charge control** — Select EV charging mode, set fixed charge amount, and write weekday/weekend EV schedule (Power Core models only)
- **Third-party PV control** — Built-in switch for external PV routing; used by Battery Optimizer PV sell strategy
- **Grid export controls** — Sell Back to Grid toggle and Sell Limit switch + daily threshold slider (kWh/day)
- **Manual selling** — Switch + target kWh number for direct E2E grid-export selling (opcode 0x80/0x81)
- **Emergency charge** — Force-charge the battery during a scheduled time window; configure start/end time entities then activate the switch (or automate via a service call)
- **AI Battery Range controls** — Smart/Emergency reserve sliders and override switch
- **Resilient polling** — On API failures, sensors keep their last-known values while exponential-backoff retries recover automatically (60 s → 120 s → 4 min → … capped at 30 min)
- **Next-day schedule event** — Fires `emaldo_next_day_schedule_ready` when tomorrow's schedule appears
- **Reconfigure without removing** — Update credentials or app version via the Reconfigure menu
- **Multi-unit awareness** — Detects a parallel ("multi-unit") installation, reports which unit is the master, and exposes frame validity flags that distinguish a measured 0 W from a channel the backend did not populate

## Prerequisites

| Requirement | Details |
|---|---|
| **Home Assistant** ||
| **Emaldo account** | Email + password for the Emaldo app |
| **Network** | Internet access to `api.emaldo.com` and UDP access to the E2E server |

## Installation

1. Copy the `emaldo` folder into your Home Assistant `custom_components/` directory.

   See the [Architecture](#architecture) section for the full file list.

2. Restart Home Assistant.

3. Go to **Settings → Devices & Services → Add Integration → Emaldo Battery**.

## Configuration

### Config Flow

| Field | Description |
|---|---|
| **Email** | Your Emaldo account email |
| **Password** | Your Emaldo account password |
| **App ID** | *(optional, only for testing)* Leave empty for default |
| **App Secret** | *(optional, only for testing)* Leave empty for default |
| **App Version** | *(optional, only for testing)* Leave empty for default |
| **Device ID** | *(optional, only for testing)* Leave empty for default |
| **Home ID** | *(optional)* Leave empty to auto-detect |

### Reconfiguring credentials

To update your email, password, app version, or encryption keys without removing the integration:

**Settings → Devices & Services → Emaldo → ⋮ (three-dot menu) → Reconfigure**

All current values are pre-filled. After saving, the integration reloads automatically with the new credentials.

### Multiple cabinets

Each Emaldo cabinet gets its own config entry. Add the integration once per cabinet — the flow discovers every battery device in the home and skips cabinets that are already configured, so the second entry picks the remaining cabinet automatically. The first cabinet added for a home is the primary; the rest are non-primary and use device-scoped unique IDs so their sensors never collide.

**Settings → Devices & Services → Add Integration → Emaldo Battery** (repeat for each cabinet)

If every cabinet in the home is already configured, the flow aborts with "All battery devices in this home are already configured."

### Options

After setup, configure the integration via **Configure**:

| Option | Description | Default |
|---|---|---|
| **Schedule interval** | Schedule polling interval in seconds (60–600) | `600` (10 minutes) |
| **Realtime stream mode** | Enable the realtime E2E stream for fast power updates | `true` |

## Sensors

### Power & Energy Sensors

Mixed source: slow REST polling (daily totals) and fast E2E polling (realtime power).

> **Startup behavior:** startup is non-blocking — the integration does not delay
> Home Assistant boot while the E2E session is established or the battery cabinet
> is scanned. On restart the realtime (E2E) sensors restore their last known
> value and keep it until the first successful E2E read (typically within ~30 s).

| Sensor | Unit | Description |
|---|---|---|
| **Battery SoC** | % | Current state of charge |
| **Total energy** | Wh | Battery lifetime energy; `maximum_capacity_wh` attribute exposes total capacity |
| **Battery charged today** | kWh | Energy charged today (cumulative) |
| **Battery discharged today** | kWh | Energy discharged today (cumulative) |
| **Solar energy today** | kWh | Total solar production today (internal strings + third-party PV) |
| **Third-party solar energy today** | kWh | Third-party/external PV production today |
| **Grid import today** | kWh | Total imported energy today |
| **Grid export today** | kWh | Total exported energy today |
| **Load energy today** | kWh | Total household consumption today |
| **Battery power** | W | Net battery power (HA convention: positive = discharging to home, negative = charging) |
| **Grid power** | W | Net grid power (positive = importing, negative = exporting) |
| **Consumption** | W | Household load power |
| **Additional load power** | W | Additional household load (positive = consuming) |
| **Other load power** | W | Other household load (positive = consuming) |

### Power Core-only Realtime Sensors

Available on Power Core models (e.g. `PC1-*`, `PC3-*`).

| Sensor | Unit | Description |
|---|---|---|
| **Solar power** | W | Instant PV production |
| **Solar string 1/2/3 energy today** | kWh | Per-MPPT-string solar energy today (integrated-MPPT models only) |
| **Car charge power** | W | Instant EV charging power |

### Per-Module Battery Sensors

One set of sensors per physical battery module, registered dynamically on the first successful battery poll. Slot-based `unique_id` values (module position, not serial) — stable across reconnects.

| Sensor | Unit | Description |
|---|---|---|
| **Battery Module N Model** | — | Module model (diagnostic) |
| **Battery Module N SoC** | % | Module state of charge |
| **Battery Module N Current** | A | Module current (diagnostic) |
| **Battery Module N Health** | % | State of health / capacity retention (diagnostic) |
| **Battery Module N Cycles** | — | Charge/discharge cycle count (diagnostic) |
| **Battery Module N Stored energy** | Wh | Energy currently stored (diagnostic) |
| **Battery Module N Maximum capacity** | Wh | Maximum storable energy (diagnostic) |
| **Battery Module N Temperature** | °C | BMS temperature |
| **Battery Module N Cell A temperature** | °C | Cell A temperature (diagnostic) |
| **Battery Module N Cell B temperature** | °C | Cell B temperature (diagnostic) |
| **Battery Module N Nominal capacity** | Wh | Rated capacity (diagnostic) |
| **Battery Module N Voltage** | V | Pack voltage (diagnostic) |
| **Battery Module N Serial** | — | Module serial number (diagnostic) |
| **Battery Module N Position** | — | Physical slot position (diagnostic) |

### Grid Rewards Sensors

The balancing income shown on the app's Grid Rewards page. One set per home, read from
the FCR revenue summary at most once an hour; the last values are kept across restarts
and failed fetches. Amounts are in the currency the backend reports (e.g. SEK).

| Sensor | Description |
|---|---|
| **Grid Rewards total** | Total income paid so far — the app's *Total Income*. A running total (`state_class: total`, no daily reset), so it works in long-term statistics. Attributes: `today_estimate`, `model_type`, `fetched_at` |
| **Grid Rewards this month** | Estimate for the current month, until the month is settled |
| **Grid Rewards last month** | Estimate for the previous month, until it is paid and included in the total |

### Diagnostic Sensors

| Sensor | Description |
|---|---|
| **Realtime connection** | E2E realtime session health/state, plus power-flow frame validity (see below) |
| **Parallel status** | Whether the home is a multi-unit ("parallel") install, and whether this device is the master unit |

#### Power-flow validity attributes

The **Realtime connection** sensor carries attributes describing the last power-flow frame, so
that a reading of exactly 0 W can be told apart from a channel the backend did not populate:

| Attribute | Meaning |
|---|---|
| `power_flow_grid_valid` | The device reports a valid grid CT reading |
| `power_flow_bsensor_valid` | The device reports a valid battery sensor |
| `power_flow_solar_efficiency` | Reported PV efficiency (`0` unknown, `1` low, `2` normal, `3` high) |
| `power_flow_thirdparty_pv_on` | Third-party PV routing is enabled on the device |
| `power_flow_zero_channels` | Channels that came back as exactly 0 in the last frame — any of `battery`, `solar`, `grid`, `load` |
| `power_flow_source` | `clustering` when battery/PV/grid/SOC of this poll came from a fresh master clustering-iostate read, `clustering_cached` when they were re-applied from the cached read (multi-unit installations only) |
| `power_flow_clustering` | The decoded clustering-iostate payload the overlay used |
| `power_flow_clustering_gate` | Why the clustering probe is armed: `master` (backend named this device the master) or `home_units` (the integration sees more than one unit for the home); absent when the probe is disabled |
| `power_flow_clustering_probe` | Outcome of the last clustering probe: `result` (`ok`, `empty`, `error`), `gate`, `device_id`, `leader` (the unit that produced the shared reading) and the decoded values when it succeeded |

A channel listed in `power_flow_zero_channels` while its matching `power_flow_*_valid` flag
is `true` means the device has the sensor, but the backend did not fill that channel in the
frame — the value is not a measurement.

### Multi-unit (parallel) installations

Official app 3.0.0 introduced multi-unit ("parallel") installations, where several Power
Stores are coordinated as a single system. The integration detects the parallel
configuration and reports it, but does not yet reproduce the app's multi-unit behaviour in
full.

The **Parallel status** sensor reports one of these states:

| State | Meaning |
|---|---|
| `single` | This home is not a multi-unit install |
| `master` | The backend named this device as the home's master unit |
| `slave` | The backend named a different device as the master |
| `unknown` | Several units are configured, but the master could not be determined |

Its attributes are `parallel_unit_count` (units this integration manages for the home,
counted across every config entry that shares the same home), `parallel_entry_unit_count`
(units managed by this config entry only), `parallel_reported_unit_count` (the backend's own
count, when it reports one), `parallel_master_device_id`, `parallel_master_device_name`,
`parallel_master_device_model`, `parallel_bmt_models`, `parallel_home_dual_power_open`
(home-level dual-power state), `parallel_is_master_device`, and
`parallel_master_lookup_status`.

If a multi-unit installation is configured as several config entries, one Power Store per entry, the
sensor still counts the whole home: entries that share a `home_id` are summed.
`parallel_entry_unit_count` shows the share managed by this entry.

`parallel_master_lookup_status` says what happened during the master lookup:

| Status | Meaning |
|---|---|
| `pending` | Not looked up yet |
| `ok` | The backend reported a master unit |
| `no_master` | The backend answered that this home has no master unit — the normal answer for a home that is not a multi-unit install |
| `failed` | The lookup could not be completed; `parallel_master_lookup_error` holds the reason |

**Known limitation:** on a multi-unit install the ordinary power-flow frame (0x30) reports the
battery and solar channels as literal zeros, so the per-unit power sensors used to read 0 W.
The integration now reads those two channels plus grid and SOC from the master unit with the same
command the official app uses (`get_clustering_iostate`, 0x49), at most every 30 seconds and
only while the ordinary frame still shows 0 W there. The probe runs when the backend named this
device the master, or when the integration itself sees more than one unit for the home — the
backend often refuses to name a master (`no_master`), especially on a half-paired home. Only one
unit per home probes: the reading is cached per home and shared, because only the master answers
0x49 and a slave's probe comes back as an unrelated frame. The cached answer is refreshed every
30 seconds and kept for 180 seconds, so a failed refresh keeps showing the previous reading
instead of falling back to 0 W. Battery/PV/grid and SOC come from the probe, the remaining loads
still come from 0x30. Check `power_flow_source`, `power_flow_clustering_gate` and
`power_flow_clustering_probe` on the **Realtime connection** sensor to see whether the overlay
applied and which unit is leading. Tracked in
[issue #77](https://github.com/wertigpar/ha-emaldo/issues/77).

**Schedule writes are per device.** `set_slot_range`, `apply_bulk_schedule` and
`set_scheduled_mode` write to the selected unit's own schedule. On a parallel home the cluster
master re-applies the family plan afterwards, so the relay accepts the write but the Emaldo app
can keep showing AI mode; the integration logs a warning on every such write. Cluster-scoped
schedule writes are not implemented yet —
[issue #88](https://github.com/wertigpar/ha-emaldo/issues/88).

### Schedule Sensors

Updated on the configured polling schedule.

| Sensor | Description |
|---|---|
| **Plan source** | Whether the current slot is `Internal` (AI schedule) or `Override` |
| **Active mode** | The effective action of the current slot (e.g. `Charge`, `Discharge`, `Idle`, `charge-high (72%)`) |
| **Schedule chart** | Numeric mode of current slot (1/0/−1) with full schedule data in attributes |

### Real-time Balancing Sensor

Read via E2E on every coordinator poll (best-effort — unavailable when E2E is unreachable).

| Sensor | Description |
|---|---|
| **Balancing state** | Current grid frequency regulation state (`idle`, `pre_balancing`, `fcr_n`, `fcr_d_up`, `fcr_d_down`, `fcr_d_up_down`, `mfrr_up`, `mfrr_down`, `balancing_failed`) |

### EV Charge Controls (Power Core models only)

These entities are created only for **Power Core** models (e.g. `PC1-BAK15-HS10`, `PC3-*`). They are hidden for models without an integrated EV charger such as `PS1-BAK10-HS10`.

| Entity | Type | Description |
|---|---|---|
| **EV charge mode** | Select | Sets the EV charging strategy (see modes below) |
| **EV fixed charge amount** | Number | Target kWh for *Instant Fixed* mode (1–100 kWh) |

**EV charge mode options:**

| Option | Description |
|---|---|
| `lowest_price` | Smart — charge during the cheapest grid hours |
| `solar_only` | Smart — charge only from surplus solar PV |
| `scheduled` | Smart — charge on a configured weekday/weekend hour schedule |
| `instant_full` | Instant — charge at full power until the car is full |
| `instant_fixed` | Instant — charge exactly the configured kWh amount then stop |

The **EV fixed charge amount** number is only effective when mode is `instant_fixed`.

#### Balancing State Values

| Value | Meaning |
|---|---|
| `idle` | Battery is not participating in any grid balancing service |
| `pre_balancing` | Battery is on hold, balancing is imminent |
| `fcr_n` | Actively providing FCR-N (Normal Frequency Containment Reserve) |
| `fcr_d_up` | Actively providing FCR-D Up (Disturbance reserve, upward regulation) |
| `fcr_d_down` | Actively providing FCR-D Down (Disturbance reserve, downward regulation) |
| `fcr_d_up_down` | Actively providing FCR-D Up+Down (bidirectional disturbance reserve) |
| `mfrr_up` | Providing mFRR Up (manual Frequency Restoration Reserve, upward) |
| `mfrr_down` | Providing mFRR Down (manual Frequency Restoration Reserve, downward) |
| `balancing_failed` | The balancing session ended with an error reported by the Emaldo server |

The sensor uses `device_class: enum`. It is best-effort — if the E2E connection fails it returns `unknown` until the next successful poll.

### Control Entities

| Entity | Type | Description |
|---|---|---|
| **Third-party PV** | Switch | Enables/disables external PV routing in Emaldo |
| **Sell Back to Grid** | Switch | Enables/disables selling surplus energy back to the grid (`set_virtualpowerplant` 0x05) |
| **Sell Limit** | Switch | Activates the daily grid-export limit protection (`set_sellingprotection` 0x5E) |
| **Sell Limit threshold** | Number | Daily export limit in kWh/day (1–300). Only effective when Sell Limit is ON |
| **Manual selling** | Switch | Starts direct grid-export via E2E; ON = start, OFF = stop (E2E opcode 0x80) |
| **Manual selling target** | Number | Total kWh to sell before auto-stopping (1–100 kWh). Configure before enabling |
| **Emergency charge** | Switch | Starts a force-charge session for the configured time window; turns itself off when the window end passes, and can be turned off to cancel early |
| **Emergency charge start** | Time | Window start time. If unset when the switch is turned on, defaults to now |
| **Emergency charge end** | Time | Window end time. If unset when the switch is turned on, defaults to start + 1 hour |
| **AI Battery Range override** | Switch | When ON, AI is constrained to the Smart/Emergency reserve band |
| **AI Smart reserve** | Number | Upper SoC marker for AI battery range |
| **AI Emergency reserve** | Number | Lower SoC marker for AI battery range |

#### Third-party PV behavior

- **ON**: third-party PV is enabled and solar is used to charge the battery.
- **OFF**: third-party PV is disabled and solar is exported to the grid.
- The [Battery Optimizer](../battery_optimizer/README.md) can drive this switch slot-by-slot via its PV sell strategy (typically selling earlier solar, then re-enabling charge later so battery still reaches target SoC).

#### Emergency charge

Emergency charge forces the battery to charge from the grid during a specific time window — useful for pre-charging before a high-price period or ensuring a minimum SoC before an outage.

**Workflow:**
1. Set `Emergency charge start` to the desired start time (or leave it blank to start immediately).
2. Set `Emergency charge end` to the desired end time (or leave it blank to end 1 hour after start).
3. Turn on the `Emergency charge` switch.

The integration sends the start/end Unix timestamps directly to the battery. The official app restricts the inputs to full hours; this integration accepts any minute-level precision.

To cancel an active session, turn the switch off.

The switch follows the session it started: once the end time passes the battery stops charging and the switch turns itself off, the same way the Emaldo app shows it. The armed window is stored on disk, so a Home Assistant restart in the middle of a session keeps the switch on (a window that ended while Home Assistant was down is dropped). There is no read-back command for this session in the device protocol, so a session started or cancelled from the app is not reflected by the switch.

**Automation example** — pre-charge every night at 02:00 until 05:00:

```yaml
automation:
  - alias: "Nightly emergency charge"
    trigger:
      - platform: time
        at: "01:55:00"
    action:
      - service: time.set_value
        target:
          entity_id: time.emaldo_battery_charge_start
        data:
          time: "02:00:00"
      - service: time.set_value
        target:
          entity_id: time.emaldo_battery_charge_stop
        data:
          time: "05:00:00"
      - service: switch.turn_on
        target:
          entity_id: switch.emaldo_battery_emergency_charge
```

### Schedule Chart Attributes

The **Schedule chart** sensor exposes the full schedule as extra state attributes for dashboard visualization:

```json
{
  "start_date": "2026-03-19",
  "schedule": [
    {
      "t": "2026-03-19T00:00:00+02:00",
      "mode": 0,
      "state": "Idle",
      "price": 1.23,
      "solar": 0,
      "source": "internal"
    },
    {
      "t": "2026-03-19T01:00:00+02:00",
      "mode": 1,
      "state": "Charge",
      "price": 2.45,
      "solar": 0,
      "source": "override"
    },
    ...
  ],
  "slot_count": 192,
  "gap_minutes": 15
}
```

- `schedule[].t`: ISO 8601 timestamp with timezone
- `schedule[].mode`: `1` = charge, `−1` = discharge, `0` = idle
- `schedule[].state`: `"Charge"`, `"Discharge"`, or `"Idle"` — human-readable label for timeline charts
- `schedule[].price`: Market price in cents/kWh
- `schedule[].solar`: Solar forecast value (W), `0` when no solar
- `schedule[].source`: `"override"` = set by user/optimizer, `"internal"` = battery AI schedule

## Services

### `emaldo.set_slot_range`

Override a time range with a specific charge/discharge action.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `start_time` | time | yes | Start time (HH:MM) |
| `end_time` | time | yes | End time (HH:MM) |
| `action` | select | yes | One of: `charge-low`, `charge-high`, `charge-100`, `idle`, `discharge-low`, `discharge-high`, `clear` |
| `high_marker` | int | no | High battery threshold %. Omit to reuse the device's current marker — the integration never invents a value. |
| `low_marker` | int | no | Low battery threshold %. Omit to reuse the device's current marker. |
| `battery_range_override` | boolean | no | true = constrain the AI to the marker band; false (default) leaves Battery Range in AI mode, where the markers are stored but not applied |

```yaml
service: emaldo.set_slot_range
data:
  start_time: "01:00"
  end_time: "05:00"
  action: charge-low
```

### `emaldo.apply_bulk_schedule`

Push a full 96-slot override array. Used by the [Battery Optimizer](../battery_optimizer/) integration or external optimizers.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `slots` | list[int] | yes | 96 integers (0–255) |
| `high_marker` | int | no | High battery threshold %. Omit to reuse the device's current marker — the integration never invents a value. |
| `low_marker` | int | no | Low battery threshold %. Omit to reuse the device's current marker. |
| `battery_range_override` | boolean | no | true = constrain the AI to the marker band; false (default) leaves Battery Range in AI mode, where the markers are stored but not applied |

```yaml
service: emaldo.apply_bulk_schedule
data:
  slots: [128, 128, 128, 128, 20, 20, 20, 20, 72, 72, 72, 72, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 184, 184, 184, 184, 184, 184, 184, 184, 128, 128, 128, 128, 0, 0, 0, 0, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128]
```

Optimizers should always send the markers and the flag together:

```yaml
service: emaldo.apply_bulk_schedule
data:
  slots: [128, 128, 128, 128, 20, 20, 20, 20, 72, 72, 72, 72, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 184, 184, 184, 184, 184, 184, 184, 184, 128, 128, 128, 128, 0, 0, 0, 0, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128]
  high_marker: 55
  low_marker: 15
  battery_range_override: true
```

### Battery range and markers

Two independent things travel in every override write, and confusing them is the
most common reason a marker appears to do nothing:

| What | Governed by | Effect |
|---|---|---|
| Per-slot actions | `action` / `slots` | Which 15-minute slots charge, discharge or idle |
| Battery range band | `high_marker` + `low_marker` + `battery_range_override` | The SoC window the AI is allowed to work within |

**The band only applies when override mode is on.** `battery_range_override` is
byte 2 of the override payload. With it `false` — the default — the markers are
stored but the battery stays in **AI mode** and keeps choosing its own range, so
a read-back returns the AI's values instead of the ones you sent. The same flag
is exposed as a switch:

```yaml
service: switch.turn_on
target:
  entity_id: switch.power_store_ai_battery_range_override
```

**Omitted markers are echoed back, not defaulted.** If you leave `high_marker` or
`low_marker` out of a call, the integration re-writes the device's current
markers instead of guessing. This is deliberate — it stops an unrelated override
write from silently resetting your battery range. Pass them explicitly whenever
the value matters.

**Read back after refreshing.** The coordinator's override snapshot only updates
on the schedule poll (default 10 minutes) or on an explicit
`emaldo.refresh_schedule`. Reading immediately after a write shows the previous
pair.

#### Examples

```yaml
# Full control: slots + explicit markers + override mode on
service: emaldo.set_slot_range
data:
  start_time: "01:00"
  end_time: "05:00"
  action: charge-low
  high_marker: 55
  low_marker: 15
  battery_range_override: true
```

```yaml
# Setting the reserve band itself - preferred over raw markers for reserves
service: emaldo.set_battery_range
data:
  smart_pct: 55
  emergency_pct: 15
  enable: true
```

```yaml
# Verify a write: force a refresh, then read number.power_store_ai_smart_reserve
service: emaldo.refresh_schedule
```

For `emaldo.apply_bulk_schedule` — which optimizers use — pass the markers and the
flag in the same call, exactly as the first example does.

The most common cause of "my markers are ignored" is the flag being left out:

```yaml
service: emaldo.set_slot_range
data:
  start_time: "01:00"
  end_time: "05:05"
  action: charge-low
  high_marker: 55
  low_marker: 15
  # battery_range_override omitted -> AI keeps choosing the range
```

### `emaldo.reset_to_internal`

Clear overrides, returning to the Emaldo AI schedule.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `start_time` | time | no | Start time (HH:MM). Omit for full reset. |
| `end_time` | time | no | End time (HH:MM). Omit for full reset. |
| `all` | boolean | no | If true, reset all 96 slots (default: false) |
| `high_marker` | int | no | High battery threshold %. Omit to reuse the device's current marker — the integration never invents a value. |
| `low_marker` | int | no | Low battery threshold %. Omit to reuse the device's current marker. |
| `battery_range_override` | boolean | no | true = constrain the AI to the marker band; false (default) leaves Battery Range in AI mode, where the markers are stored but not applied |

```yaml
# Reset all overrides
service: emaldo.reset_to_internal
data:
  all: true

# Reset a time range
service: emaldo.reset_to_internal
data:
  start_time: "01:00"
  end_time: "05:00"
```

### `emaldo.refresh_schedule`

Manually trigger an immediate schedule and override data refresh. Useful after API hiccups or when you want up-to-date data without waiting for the next polling cycle.

```yaml
service: emaldo.refresh_schedule
```

### `emaldo.set_ev_schedule`

Switches EV charging mode to `scheduled` and writes weekday/weekend allowed-hour bitmaps.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `weekdays` | list[int] | no | Allowed charging hours (0–23) for weekdays |
| `weekend` | list[int] | no | Allowed charging hours (0–23) for weekend days |
| `sync` | boolean | no | Mirror app "Sync" toggle to propagate schedule to other devices |

```yaml
service: emaldo.set_ev_schedule
data:
  weekdays: [6, 7, 22, 23]
  weekend: [10, 11, 12]
  sync: false
```

### `emaldo.backfill_solar`

Imports historical solar production into Home Assistant long-term statistics (`emaldo:solar_energy_backfill`) for Energy Dashboard continuity.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `days` | int | no | Number of days to fetch (1–90, default: 30) |

```yaml
service: emaldo.backfill_solar
data:
  days: 30
```

### `emaldo.set_battery_range`

Writes AI Battery Range (Smart/Emergency reserves) and optionally enables override mode.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `smart_pct` | int | yes | Upper SoC threshold (0–100) |
| `emergency_pct` | int | yes | Lower SoC threshold (0–100, must be `<= smart_pct`) |
| `enable` | boolean | no | `true` = constrain AI to band, `false` = persist markers but let AI choose mode |

```yaml
service: emaldo.set_battery_range
data:
  smart_pct: 50
  emergency_pct: 10
  enable: true
```

### `emaldo.set_scheduled_mode`

Switches the battery to **Scheduled mode** and writes the hourly schedule (E2E opcode `0x19`).

A scheduled-mode hour carries a *target percentage*, not an on/off flag, so each hour takes one
of six actions: `neither`, `charge_to_emergency`, `charge_to_smart`, `charge_to_full`,
`discharge_to_smart`, `discharge_to_emergency`. An integer works too — positive charges up to
N%, negative discharges down to N%. Hours left out are `neither`.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `weekday_hours` | dict[int, str\|int] | no | `{hour: action}` for Mon–Fri |
| `weekend_hours` | dict[int, str\|int] | no | `{hour: action}` for Sat–Sun; only takes effect when `sync: false` |
| `sync` | boolean | no | Default `true`. On: the battery discards `weekend_hours` and applies the weekday schedule all week |
| `smart_pct` | int | no | Upper SoC threshold (0–100). Omit to keep the battery's current value |
| `emergency_pct` | int | no | Lower SoC threshold (0–100). Omit to keep the battery's current value |
| `device_id` | string | no | Target a specific device; defaults to the first |

The named actions resolve against the battery range **being written in the same call**, so
changing `smart_pct` and using `charge_to_smart` together encodes against the new value.

`smart_pct`/`emergency_pct` cannot be skipped on the wire — opcode `0x19` carries them in bytes
2–3 on every write — so omitting them makes the service read the current range from `0x5B` and
send it back unchanged.

```yaml
# Charge overnight, discharge through the evening peak
service: emaldo.set_scheduled_mode
data:
  weekday_hours:
    0: charge_to_full
    1: charge_to_full
    2: charge_to_full
    17: discharge_to_emergency
    18: discharge_to_emergency
  sync: true
```

```yaml
# Different weekend plan, with an explicit range
service: emaldo.set_scheduled_mode
data:
  weekday_hours: { 3: charge_to_smart, 18: discharge_to_emergency }
  weekend_hours: { 10: charge_to_full, 20: discharge_to_smart }
  smart_pct: 80
  emergency_pct: 20
  sync: false
```

## Slot Encoding

The Emaldo battery uses single-byte override values per 15-minute slot:

| Value | Meaning |
|---|---|
| `0` | Idle — battery does nothing |
| `1–100` | Charge until battery reaches N% SoC |
| `128` (0x80) | No override — follow internal AI schedule |
| `129–255` | Discharge down to (256 − value)% SoC |

**Named actions** map to these byte values via `high_marker` and `low_marker`:

| Action | Byte Value |
|---|---|
| `charge-low` | `low_marker` |
| `charge-high` | `high_marker` |
| `charge-100` | `100` |
| `idle` | `0` |
| `discharge-low` | `256 − low_marker` |
| `discharge-high` | `256 − high_marker` |
| `clear` / `none` | `128` |

The marker-derived values use whichever `high_marker` / `low_marker` the write
carries. Omit them in a service call and the integration re-uses the device's
current markers rather than defaulting to 72/20 — see
[Battery range and markers](#battery-range-and-markers).

## Events

| Event | Payload | Description |
|---|---|---|
| `emaldo_next_day_schedule_ready` | `{"entry_id": "..."}` | Fired when the next-day schedule is fully available (more than 96 slots fetched in one poll) |

Use this to trigger automations when the next-day schedule becomes available:

```yaml
automation:
  - alias: "Run optimizer when next-day schedule arrives"
    trigger:
      - platform: event
        event_type: emaldo_next_day_schedule_ready
    action:
      - service: battery_optimizer.run_optimizer
        data:
          reason: "next_day_schedule"
          force: true
```

## Dashboard Examples

### ApexCharts — Battery Schedule Timeline

Requires [apexcharts-card](https://github.com/RomRider/apexcharts-card) from HACS.

Two stacked charts simulating a grouped timeline — **Battery State** shows Charge/Discharge/Idle, **Source** shows Internal vs User Override:

```yaml
type: vertical-stack
cards:
  - type: custom:apexcharts-card
    header:
      title: Battery State
      show: true
      show_states: false
    graph_span: 48h
    span:
      start: day
    now:
      show: true
      label: Now
      color: red
    apex_config:
      chart:
        height: 150px
        stacked: true
      plotOptions:
        bar:
          columnWidth: 100%
      legend:
        show: true
      yaxis:
        - show: false
          min: 0
          max: 1.1
    series:
      - entity: sensor.emaldo_battery_schedule_chart
        name: Charge
        type: column
        color: '#2ecc71'
        opacity: 0.9
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const schedule = entity.attributes.schedule || [];
          return schedule.map(s => [
            new Date(s.t).getTime(),
            s.state === 'Charge' ? 1 : null
          ]);
      - entity: sensor.emaldo_battery_schedule_chart
        name: Discharge
        type: column
        color: '#e74c3c'
        opacity: 0.9
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const schedule = entity.attributes.schedule || [];
          return schedule.map(s => [
            new Date(s.t).getTime(),
            s.state === 'Discharge' ? 1 : null
          ]);
      - entity: sensor.emaldo_battery_schedule_chart
        name: Idle
        type: column
        color: '#95a5a6'
        opacity: 0.5
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const schedule = entity.attributes.schedule || [];
          return schedule.map(s => [
            new Date(s.t).getTime(),
            s.state === 'Idle' ? 1 : null
          ]);
  - type: custom:apexcharts-card
    header:
      title: Source
      show: true
      show_states: false
    graph_span: 48h
    span:
      start: day
    now:
      show: true
      label: Now
      color: red
    apex_config:
      chart:
        height: 150px
        stacked: true
      plotOptions:
        bar:
          columnWidth: 100%
      legend:
        show: true
      yaxis:
        - show: false
          min: 0
          max: 1.1
    series:
      - entity: sensor.emaldo_battery_schedule_chart
        name: Internal
        type: column
        color: '#95a5a6'
        opacity: 0.5
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const schedule = entity.attributes.schedule || [];
          return schedule.map(s => [
            new Date(s.t).getTime(),
            s.source === 'internal' ? 1 : null
          ]);
      - entity: sensor.emaldo_battery_schedule_chart
        name: User Override
        type: column
        color: '#3498db'
        opacity: 0.9
        show:
          in_header: false
          legend_value: false
        data_generator: |
          const schedule = entity.attributes.schedule || [];
          return schedule.map(s => [
            new Date(s.t).getTime(),
            s.source === 'override' ? 1 : null
          ]);
```

### ApexCharts — Solar Forecast + Price

Solar forecast and electricity price on a single chart:

```yaml
type: custom:apexcharts-card
header:
  title: Emaldo Solar & Price Tables
  show: true
  show_states: false
graph_span: 48h
span:
  start: day
now:
  show: true
  label: Now
  color: red
apex_config:
  chart:
    height: 300px
  legend:
    show: true
  yaxis:
    - id: solar
      decimalsInFloat: 0
      title:
        text: Solar (W)
    - id: price
      opposite: true
      decimalsInFloat: 1
      title:
        text: c/kWh
series:
  - entity: sensor.emaldo_battery_schedule_chart
    name: Solar Forecast
    type: area
    yaxis_id: solar
    stroke_width: 1
    opacity: 0.3
    color: orange
    show:
      in_header: false
      legend_value: false
    data_generator: |
      const schedule = entity.attributes.schedule || [];
      return schedule.map(s => [new Date(s.t).getTime(), s.solar * 10]);
  - entity: sensor.emaldo_battery_schedule_chart
    name: Price
    type: line
    yaxis_id: price
    stroke_width: 2
    color: '#3498db'
    show:
      in_header: false
      legend_value: false
    data_generator: |
      const schedule = entity.attributes.schedule || [];
      return schedule.map(s => [new Date(s.t).getTime(), s.price]);
```

### Mini Graph — Real-time Power

```yaml
type: horizontal-stack
cards:
  - type: sensor
    entity: sensor.emaldo_battery_battery_soc
    name: Battery
    icon: mdi:battery
  - type: sensor
    entity: sensor.emaldo_battery_battery_power
    name: Battery Power
    icon: mdi:battery-charging
  - type: sensor
    entity: sensor.emaldo_battery_grid_power
    name: Grid
    icon: mdi:transmission-tower
  - type: sensor
    entity: sensor.emaldo_battery_dual_power
    name: Load
    icon: mdi:home-lightning-bolt
```

## Troubleshooting

### Sign-in after the app 3.0.1 authentication change (UAC/OAuth)

The integration first uses a stored UAC refresh token, then logs in through
the app 3.0.1 UAC endpoint (`uac.emaldo.com/api/v1/auth/login-protected`)
with your saved account and password, and only falls back to the legacy
`/user/login/` if UAC fails while the vendor still accepts it. A successful
UAC login stores the rotating refresh token in
`.storage/emaldo_auth_<hash>.json`, so later restarts sign in headlessly.

If UAC login fails with a Turnstile/captcha message, the vendor is requiring
an interactive challenge that cannot be solved from Home Assistant; the
password cannot be used headlessly in that state. Set `EMALDO_FORCE_LEGACY=1`
in the Home Assistant environment to skip UAC (only works while the legacy
API still answers).

### The official Emaldo app keeps asking me to sign in again

The vendor API allows **one active login per account**: every `/home/e2e-login/`
call rotates the home session secret server-side and the relay then sends a
`force-logout` to the other live client. Home Assistant and the mobile app on
the *same* account therefore invalidate each other in a loop, which looks like
"the integration logs the app out".

Use a **separate Emaldo account** for Home Assistant (invite it to the same home
from the app). That is the only supported arrangement today; there is no client
side setting that lets two logins on one account coexist.

### "Authentication failed"

- Verify email and password work in the Emaldo app.

### "No battery devices found"

- The Home ID may be wrong. Leave it empty to auto-detect.
- Log in to the Emaldo app with same account and verify your battery appears.

### "Failed to read E2E overrides"

- E2E communication uses UDP — ensure no firewall blocks outbound UDP to the Emaldo E2E server (port 1050).

### Schedule not updating

- Check the schedule polling options: default interval is 10 minutes.
- Force a refresh: call `emaldo.refresh_schedule` from Developer Tools → Services.
- Check logs for `emaldo` entries.

### Battery range or markers don't change

Work through these in order:

1. **Is override mode on?** `switch.power_store_ai_battery_range_override` must be
   `on`, otherwise the markers are stored but the AI keeps choosing the range.
2. **Were the markers actually passed?** Omitted `high_marker` / `low_marker` are
   echoed from the device, not defaulted to 72/20.
3. **Did you refresh before reading?** Call `emaldo.refresh_schedule` first;
   otherwise the snapshot lags by up to one poll interval.
4. **What does the Emaldo app itself show?** The app's AI mode re-applies its own
   range on a daily schedule and will overwrite markers written from Home
   Assistant. If the app displays the same pair, the app is winning — that is
   expected, not a failed write.

### Power sensor reads 0 W

- Check the `power_flow_zero_channels` attribute on the **Realtime connection** sensor. A
  channel listed there came back as exactly 0 in the last frame.
- If the channel is listed *and* the matching `power_flow_*_valid` flag is `true`, the device
  has the sensor but the backend did not fill that channel in the frame — the value is not a
  measurement. See [Power-flow validity attributes](#power-flow-validity-attributes).
- If the channel is *not* listed, the reading is a real measurement of zero.
- In a multi-unit ("parallel") install this is known backend behaviour — see
  [Multi-unit (parallel) installations](#multi-unit-parallel-installations). Check
  `power_flow_clustering_gate` (is the probe armed at all?) and `power_flow_clustering_probe`
  (`result`: `ok` / `empty` / `error`, `device_id` and `leader`) to see whether the master
  answered and which unit probed.
- Compare against the official app: if it shows a different value for the same moment, the two
  are reading different sources.

## Architecture

```
emaldo/
├── __init__.py              # Entry setup, platform forwarding, options listener
├── config_flow.py           # Config + options + reconfigure flow
├── const.py                 # Integration constants and defaults
├── coordinator.py           # Power/battery data coordinator (60s polling)
├── manifest.json            # Integration manifest (version, requirements, dependencies)
├── number.py                # EV fixed charge amount + AI Battery Range number entities
├── realtime_sanity.py       # Sanity checks for realtime E2E power-flow readings
├── schedule_coordinator.py  # Schedule + override coordinator (custom time triggers, E2E retry)
├── select.py                # Control priority + EV charge mode select entities
├── sensor.py                # Realtime + daily energy sensors, schedule sensors, balancing, diagnostics
├── services.py              # Override, EV schedule, solar backfill, AI Battery Range services
├── services.yaml            # Service UI descriptions
├── shared_client.py         # Reference-counted REST client shared across config entries
├── strings.json             # Translation strings
├── switch.py                # Third-party PV, AI Battery Range override, and Emergency charge switches
├── time.py                  # Emergency charge start/end time entities
├── brand/                   # Integration branding icons (logo, icon.png)
├── translations/            # Locale strings
│   ├── da.json
│   ├── en.json
│   ├── fi.json
│   ├── nb.json
│   └── sv.json
└── emaldo_lib/              # Bundled Emaldo client library
    ├── __init__.py           # Re-exports EmaldoClient + exceptions
    ├── client.py             # REST API client (login, get_battery, get_power, etc.)
    ├── const.py              # App params, API endpoints, slot encoding/decoding
    ├── crypto.py             # Encryption utilities
    ├── e2e.py                # E2E encrypted UDP communication
    └── exceptions.py         # EmaldoError, EmaldoAuthError, etc.
```
