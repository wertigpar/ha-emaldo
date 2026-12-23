![Emaldo Battery](assets/banner.png)

# Emaldo Battery — Home Assistant Custom Integration

[![GitHub Release](https://img.shields.io/github/release/wertigpar/ha-emaldo.svg?style=flat-square)](https://github.com/wertigpar/ha-emaldo/releases)
[![License](https://img.shields.io/github/license/wertigpar/ha-emaldo.svg?style=flat-square)](https://github.com/wertigpar/ha-emaldo/blob/main/LICENSE)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=flat-square)](https://github.com/hacs/integration)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=wertigpar&repository=ha-emaldo&category=integration)

> **Companion integration:** [Battery Optimizer](https://github.com/wertigpar/ha-battery-optimizer) — an optimizer/control layer that builds better schedules than the internal AI and pushes them to Emaldo via this component (manual-sell arbitrage, PV sell strategy, forced-sell control). Install both for enhanced battery control.

A Home Assistant custom integration for [Emaldo](https://emaldo.com/) battery systems. Provides real-time power monitoring, battery state tracking, schedule visualization, and full override control via services.

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Quick Start](#quick-start)
- [Configuration](#configuration)
- [Entities](#entities)
- [Multi-unit (parallel) installations](#multi-unit-parallel-installations)
- [Services](#services)
- [Battery range and markers](#battery-range-and-markers)
- [Slot Encoding](#slot-encoding)
- [Events](#events)
- [Emaldo app settings that affect the integration](#emaldo-app-settings-that-affect-the-integration)
- [Dashboard Examples](#dashboard-examples)
- [FAQ](#faq)
- [Troubleshooting](#troubleshooting)
- [Architecture](#architecture)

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
- **Peak shaving controls** — Fixed Peak Reserve switch, Peak/UPS reserve numbers and a status sensor
- **Accessory monitoring** — Cabinet water sensor(s) and inverter fan packs, as shown on the app's Accessories screen
- **Resilient polling** — On a failed schedule fetch, the schedule sensors keep their last-known values while exponential-backoff retries recover automatically (60 s → 120 s → 4 min → … capped at 30 min); realtime sensors restore their last value across restarts
- **Next-day schedule event** — Fires `emaldo_next_day_schedule_ready` when tomorrow's schedule appears
- **Reconfigure without removing** — Update credentials or app version via the Reconfigure menu
- **Multi-unit awareness** — Detects a parallel ("multi-unit") installation, reports which unit is the master, and exposes frame validity flags that distinguish a measured 0 W from a channel the backend did not populate

## How it works

The integration talks to the Emaldo cloud the same way the app does: HTTPS for account data,
daily totals and the AI schedule, and an end-to-end encrypted UDP channel through Emaldo's relay
for realtime readings and every write to the battery.

```mermaid
flowchart LR
    REST[REST poller] -->|HTTPS| API[Emaldo API]
    SCH[Schedule] -->|HTTPS| API
    RT[Realtime] <-->|UDP E2E| RELAY[E2E relay]
    SCH <-->|UDP E2E| RELAY
    CTRL[Controls] -->|UDP E2E| RELAY
    API --- BAT[Battery]
    RELAY --- BAT
```

| Node | What it is | Cadence |
|---|---|---|
| REST poller | `EmaldoCoordinator`: battery and power stats, daily energy totals, EV mode, multi-unit lookup | 60 s |
| Schedule | `EmaldoScheduleCoordinator`: AI schedule, prices and solar forecast over HTTPS, override slots and markers over E2E | **Schedule interval** option (default 600 s) |
| Realtime | `EmaldoRealtimeCoordinator`: power flow (stream or poll), battery-module scan, balancing, sell and peak-shaving state, accessories | 5 s |
| Controls | Switches, numbers, time entities and services; each write goes to the device over E2E | On demand |
| Emaldo API | `api.emaldo.com`, HTTPS 443 | |
| E2E relay | `e2e2.emaldo.com`, UDP 1050 | |

The protocol is documented in [docs/PROTOCOL.md](docs/PROTOCOL.md) and the session model in
[docs/architecture.md](docs/architecture.md).


| Component | Role |
|---|---|
| Battery and inverter | Execute commands within hardware and safety limits. |
| Emaldo app | Manages accounts, operating modes and installation settings. |
| Emaldo internal AI | Builds the battery’s own schedule. |
| Emaldo integration | Exposes readings, controls and actions in Home Assistant. |
| Battery Optimizer (optional) | Calculates an alternative plan and sends it through this integration. |
| Your automations | Apply any additional rules you configure. |

You can monitor the battery, build dashboards and control it manually without Battery Optimizer.

## Prerequisites

| Requirement | Details |
|---|---|
| **Home Assistant** | 2024.1.0 or newer (the minimum in `hacs.json`) |
| **Emaldo account** | Email + password for the Emaldo app. Use a separate account for Home Assistant, invited to the same home — see [one login per account](#the-official-emaldo-app-keeps-asking-me-to-sign-in-again) |
| **Network** | Internet access to `api.emaldo.com` (HTTPS) and outbound UDP to the E2E server `e2e2.emaldo.com` port 1050 |

## Installation

### HACS

1. Click the **Open your Home Assistant instance** badge above, or add `https://github.com/wertigpar/ha-emaldo` in **HACS → ⋮ → Custom repositories** with the category **Integration**.
2. Download **Emaldo Battery** in HACS.
3. Restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration → Emaldo Battery**.

### Manual

1. Copy the `emaldo` folder into your Home Assistant `custom_components/` directory.

   See the [Architecture](#architecture) section for the full file list.

2. Restart Home Assistant.

3. Go to **Settings → Devices & Services → Add Integration → Emaldo Battery**.

## Quick Start

1. **Create a second Emaldo account** for Home Assistant and invite it to your home from the app. The app and Home Assistant cannot share one login ([why](#the-official-emaldo-app-keeps-asking-me-to-sign-in-again)).
2. **Install** the integration ([HACS](#hacs)) and add it with the new account's email and password. Leave every other field at its pre-filled value.
3. **[Check the connection](#checking-the-realtime-connection):** the **Realtime connection** diagnostic sensor should read `connected` and **Battery power** should update every few seconds.
4. **Check the app settings** that work underneath the integration: [Emaldo app settings](#emaldo-app-settings-that-affect-the-integration).
5. **Optional:** run `emaldo.backfill_solar` once to fill the Energy Dashboard with past solar production, and add a card from [DASHBOARDS.md](DASHBOARDS.md).
6. **To let Home Assistant plan the battery**, install [Battery Optimizer](https://github.com/wertigpar/ha-battery-optimizer), which writes its plan through this integration.


## Configuration

### Config Flow

| Field | Description |
|---|---|
| **Email** | Your Emaldo account email |
| **Password** | Your Emaldo account password |
| **App ID** | *(only for testing)* Pre-filled with the default; leave it |
| **App Secret** | *(only for testing)* Pre-filled with the default; leave it |
| **App Version** | Pre-filled with the app version the integration was built against; change it only if Emaldo starts requiring a newer app version |
| **Home ID** | *(optional)* Leave empty to auto-detect |
| **Device ID** | *(optional, only for testing)* Leave empty for default |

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
| **Schedule interval** | Schedule polling interval in seconds (60–600). **Active mode** and **Plan source** also recompute every minute without an API call | `600` (10 minutes) |
| **Realtime stream mode** | Enable the realtime E2E stream for fast power updates. Turn it off (poll mode) if realtime data stalls on your network, for example behind a strict NAT or firewall that drops the device's pushed packets | `true` |

## Entities

### Power & Energy Sensors

Mixed source: slow REST polling (daily totals) and fast E2E polling (realtime power).

> **Startup behavior:** startup is non-blocking — the integration does not delay
> Home Assistant boot while the E2E session is established or the battery cabinet
> is scanned. On restart the realtime (E2E) sensors restore their last known
> value and keep it until the first successful E2E read (typically within ~30 s).

| Sensor | Unit | Description |
|---|---|---|
| **Battery SoC** | % | Current state of charge |
| **Total energy** | Wh | Energy stored right now, summed over all battery modules (E2E module scan). Attributes: `maximum_capacity_wh` (sum of the modules' maximum capacity) and `module_count` |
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

#### Understanding power direction

| Sensor | Positive power | Negative power |
|---|---|---|
| Battery power | Discharging | Charging |
| Grid power | Importing | Exporting |

For example, **−2,000 W** of battery power means the battery is charging at
2 kW. At the same time, **+3,000 W** of grid power means the home is importing 3 kW.

### Power Core-only Realtime Sensors

Available on Power Core models (e.g. `PC1-*`, `PC3-*`); not created for `PS1-BAK10-HS10`, `VB1-BAK5-HS10`, `HP5001`, `PSE1` or `PSE2`.

| Sensor | Unit | Description |
|---|---|---|
| **Solar power** | W | Instant PV production |
| **Solar string 1/2/3 energy today** | kWh | Per-MPPT-string solar energy today (integrated-MPPT models only) |
| **Car charge power** | W | Instant EV charging power |

### Per-Module Battery Sensors

One set of sensors per physical battery module, registered dynamically on the first successful battery poll. Slot-based `unique_id` values (module position, not serial) — stable across reconnects.

All module sensors are diagnostic entities, so they appear under **Diagnostic** on the device page and are left out of auto-generated dashboards. Each one carries the attributes `slot_index`, `serial_number` and `battery_soc`.

| Sensor | Unit | Description |
|---|---|---|
| **Battery Module N Model** | — | Module model (diagnostic) |
| **Battery Module N SoC** | % | Module state of charge (diagnostic) |
| **Battery Module N Current** | A | Module current (diagnostic) |
| **Battery Module N Health** | % | State of health / capacity retention (diagnostic) |
| **Battery Module N Cycles** | — | Charge/discharge cycle count (diagnostic) |
| **Battery Module N Stored energy** | Wh | Energy currently stored (diagnostic) |
| **Battery Module N Maximum capacity** | Wh | Maximum storable energy (diagnostic) |
| **Battery Module N Temperature** | °C | BMS temperature (diagnostic) |
| **Battery Module N Cell A temperature** | °C | Cell A temperature (diagnostic) |
| **Battery Module N Cell B temperature** | °C | Cell B temperature (diagnostic) |
| **Battery Module N Nominal capacity** | Wh | Rated capacity (diagnostic) |
| **Battery Module N Voltage** | V | Pack voltage (diagnostic) |
| **Battery Module N Serial** | — | Module serial number (diagnostic) |
| **Battery Module N Position** | — | Physical slot position, e.g. `Cabinet 1, Module 2` (diagnostic) |

**Reading the module sensors:**

- **Nominal capacity** is the rated capacity the module reports about itself. It can differ from the
  datasheet: a module sold as 5.12 kWh has been seen to report 5000 Wh.
- **Maximum capacity** is what the module's BMS currently measures as its full energy. It drifts with
  age and calibration and can be a little above or below the nominal value, so comparing the two
  tells you more than **Health** alone.
- **Cycles** are counted by each module's own BMS, not per pack. Partial cycles add up (two
  half-discharges count as one cycle), and modules in the same cabinet drift apart by a few cycles
  over time even though they always charge together.

### Accessory Sensors

The same accessories the app shows on its Accessories screen, read over E2E. They stay `unknown`
until the first accessory scan has completed.

| Sensor | States | Description |
|---|---|---|
| **Water sensor** | `dry`, `wet`, `unknown` | Water sensor in the battery cabinet. Installations with more than one cabinet get **Water sensor 2**, **3** and **4** once the scan has confirmed the extra cabinets |
| **Fan pack 01/02/03** | `stopped`, `running`, `fault`, `unknown` | Inverter fan pack per phase (diagnostic); `fault` when the inverter reports a fan exception |

### Schedule Sensors

Updated on the configured polling schedule.

| Sensor | Description |
|---|---|
| **Plan source** | Whether the current slot is `Internal` (AI schedule) or `Override` |
| **Active mode** | The effective action of the current slot (e.g. `Charge`, `Discharge`, `Idle`, `charge-high (72%)`) |
| **Schedule chart** | Numeric mode of current slot (1/0/−1) with full schedule data in attributes |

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
- `schedule[].price`: Market price × 100, i.e. cents (öre) per kWh in your currency
- `schedule[].solar`: Solar forecast value (W), `0` when no solar
- `schedule[].source`: `"override"` = set by user/optimizer, `"internal"` = battery AI schedule
- `ai_raw`: the AI schedule *before* overrides are applied, as `{t, mode}` pairs with `t` in Unix seconds — use it to compare your overrides with what the AI wanted
- `slot_count`: `96` until the next day's schedule is published, then `192` (see [Events](#events))

`schedule` and `ai_raw` are excluded from the recorder, so read them from the current state (as the
chart cards in [DASHBOARDS.md](DASHBOARDS.md) do), not from history.

### Real-time Balancing Sensor

Read via E2E together with the sell and manual-selling state: every 6th realtime read in poll mode (about every 30 s) and every 24th in stream mode (about every 2 minutes). Best-effort — unavailable when E2E is unreachable.

| Sensor | Description |
|---|---|
| **Balancing state** | Current grid frequency regulation state — one of the [values below](#balancing-state-values) |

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
| **Parallel status** | Whether the home is a multi-unit ("parallel") install, and whether this device is the master unit — see [Multi-unit (parallel) installations](#multi-unit-parallel-installations) |
| **Peak shaving status** | `on`/`off` for the Fixed Peak Reserve setting; attributes carry the reserve percentages and the peak schedule (`peak_shaving_peak_reserve_pct`, `peak_shaving_ups_reserve_pct`, `peak_shaving_all_day`, `peak_shaving_start_time`, `peak_shaving_end_time`, `peak_shaving_repeat_days`, `peak_shaving_min_peak_power_w`, …) |
| **Facility ID consumption** | Consumption metering point ID (GSRN) from the balance-contract info, when Emaldo has one |
| **Facility ID production** | Production metering point ID (GSRN) from the balance-contract info, when Emaldo has one |

#### Checking the realtime connection

| Realtime connection | Meaning | What to do |
|---|---|---|
| `connected` | Communication is working. | After startup, check `last_success` for the first fresh reading. |
| `stale` | No fresh frame for more than 28 seconds. | Check `last_success` and, in stream mode, `stream_last_frame_age_s`. |
| `reconnecting` | The last communication attempt failed. | Check internet access, UDP connectivity and account conflicts. |

Home Assistant may still display earlier values. Before using a reading in an
automation, check that the connection is healthy and the data is recent.

#### Power-flow validity attributes

The **Realtime connection** sensor also reports details of the latest frame.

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

A zero reading alone cannot tell you whether the device measured zero or the backend omitted data. See [Power sensor reads 0 W](#power-sensor-reads-0-w).

### Control Entities

| Entity | Type | Description |
|---|---|---|
| **Third-party PV** | Switch | Enables/disables external PV routing in Emaldo |
| **Sell Back to Grid** | Switch | Enables/disables selling surplus energy back to the grid (`set_virtualpowerplant` 0x05) |
| **Sell Limit** | Switch | Activates the daily grid-export limit protection (`set_sellingprotection` 0x5E) |
| **Sell Limit threshold** | Number | Daily export limit in kWh/day (1–300). Only effective when Sell Limit is ON |
| **Manual selling** | Switch | Starts direct grid-export via E2E; ON = start, OFF = stop (E2E opcode 0x80). Needs **Sell Back to Grid** ON — see [FAQ](#does-manual-selling-need-sell-back-to-grid) |
| **Manual selling target** | Number | Total kWh to sell before auto-stopping (1–100 kWh). Configure before enabling |
| **Emergency charge** | Switch | Starts a force-charge session for the configured time window; turns itself off when the window end passes, and can be turned off to cancel early |
| **Charge start** | Time | Emergency charge window start (`time.emaldo_battery_charge_start`). If unset when the switch is turned on, defaults to now |
| **Charge stop** | Time | Emergency charge window end (`time.emaldo_battery_charge_stop`). If unset when the switch is turned on, defaults to start + 1 hour |
| **AI Battery Range override** | Switch | When ON, AI is constrained to the Smart/Emergency reserve band |
| **AI Smart reserve** | Number | Upper SoC marker for AI battery range |
| **AI Emergency reserve** | Number | Lower SoC marker for AI battery range. A write that would put Smart below Emergency is refused (logged as `Refusing battery-range write`), so lower Emergency first and raise Smart first |
| **Peak shaving** | Switch | Turns the app's Fixed Peak Reserve (peak shaving) on or off (E2E 0x57) — see [Peak Shaving](#peak-shaving-fixed-peak-reserve) |
| **Peak reserve** | Number | Peak shaving reserve in % (0–100) |
| **UPS reserve** | Number | The second reserve value stored with peak shaving, in % (0–100). Writing either number keeps the other unchanged |
| **Export cloud identity** | Button | Saves the battery's cloud-issued identity to a private file — see [`emaldo.export_cloud_identity`](#emaldoexport_cloud_identity) |

The **Third-party PV**, **Sell Back to Grid**, **Sell Limit**, **Manual selling** and **Peak shaving**
switches verify their writes: the integration reads the setting back from the device and the
switch only changes state once the device confirms it. **Emergency charge** has no read-back (see below).

The markers behind **AI Smart reserve** and **AI Emergency reserve** are explained in
[Battery range and markers](#battery-range-and-markers).

#### Third-party PV behavior

- **ON**: third-party PV is enabled and solar is used to charge the battery.
- **OFF**: third-party PV is disabled and solar is exported to the grid.
- Third-party PV must be ON for the battery to charge from an external inverter's solar at all.
- The [Battery Optimizer](https://github.com/wertigpar/ha-battery-optimizer) can drive this switch slot-by-slot via its PV sell strategy (typically selling earlier solar, then re-enabling charge later so battery still reaches target SoC).

#### Emergency charge

Emergency charge forces the battery to charge from the grid during a specific time window — useful for pre-charging before a high-price period or ensuring a minimum SoC before an outage.

**Workflow:**
1. Set `Charge start` to the desired start time (or leave it blank to start immediately).
2. Set `Charge stop` to the desired end time (or leave it blank to end 1 hour after start).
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

### EV Charge Controls (Power Core models only)

These entities are created only for **Power Core** models (e.g. `PC1-BAK15-HS10`, `PC3-*`). They are hidden for models without an integrated EV charger: `PS1-BAK10-HS10` (Power Store), `VB1-BAK5-HS10` (Power Pulse), `HP5001`, `PSE1` and `PSE2`.

| Entity | Type | Description |
|---|---|---|
| **EV charge mode** | Select | Sets the EV charging strategy (see modes below) |
| **EV fixed charge amount** | Number | Target kWh for *Instant Fixed* mode (from 1 kWh; the maximum is 100 kWh, or the car's full amount when the charger reports a higher one) |

**EV charge mode options:**

| Option | Description |
|---|---|
| `lowest_price` | Smart — charge during the cheapest grid hours |
| `solar_only` | Smart — charge only from surplus solar PV |
| `scheduled` | Smart — charge on a configured weekday/weekend hour schedule |
| `instant_full` | Instant — charge at full power until the car is full |
| `instant_fixed` | Instant — charge exactly the configured kWh amount then stop |

The **EV fixed charge amount** only applies in `instant_fixed` mode, and setting it switches the charger to `instant_fixed`.

## Multi-unit (parallel) installations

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

## Services

Use the Emaldo `device_id` to target one battery. This is the ID from Emaldo,
not the Home Assistant device registry ID. Most actions target the first device when no ID is supplied.
**Reset and refresh apply to every configured device by default.**
Marker parameters (`high_marker`, `low_marker`) accept 1–100.

### Choosing a schedule

| | Scheduled mode | Slot overrides |
|---|---|---|
| Resolution | 1 hour | 15 minutes |
| Period | Recurring weekday and weekend patterns | 96 slots per day |
| Action | `emaldo.set_scheduled_mode` | `emaldo.set_slot_range` or `emaldo.apply_bulk_schedule` |
| Use case | Repeat a weekly routine | Adjust individual slots as prices or forecasts change |

### `emaldo.set_slot_range`

Override a time range with a specific charge/discharge action.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `start_time` | time | yes | Start time (HH:MM) |
| `end_time` | time | yes | End time (HH:MM) |
| `action` | select | yes | One of: `charge-low`, `charge-high`, `charge-100`, `idle`, `discharge-low`, `discharge-high`, `clear` |
| `high_marker` | int | no | High battery threshold %. Omit to reuse the device's current marker. |
| `low_marker` | int | no | Low battery threshold %. Omit to reuse the device's current marker. |
| `battery_range_override` | boolean | no | `true` constrains the AI to the band. `false` lets the AI choose. Omit to keep the current setting when available. |

```yaml
service: emaldo.set_slot_range
data:
  start_time: "01:00"
  end_time: "05:00"
  action: charge-low
```

### `emaldo.apply_bulk_schedule`

Push a full 96-slot override array. Used by the [Battery Optimizer](https://github.com/wertigpar/ha-battery-optimizer) integration or external optimizers.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `slots` | list[int] | yes | 96 integers (0–255) |
| `high_marker` | int | no | High battery threshold %. Omit to reuse the device's current marker. |
| `low_marker` | int | no | Low battery threshold %. Omit to reuse the device's current marker. |
| `battery_range_override` | boolean | no | `true` constrains the AI to the band. `false` lets the AI choose. Omit to keep the current setting when available. |

Slot 0 is 00:00–00:15 local time and slot 95 is 23:45–24:00; the values are explained in
[Slot Encoding](#slot-encoding). The example charges to 20 % at 01:00–02:00 and to 72 % at
02:00–03:00, discharges down to 72 % at 17:00–19:00 and idles at 20:00–21:00; every other slot
follows the AI.

Optimizers should always send the markers and the flag together:

```yaml
service: emaldo.apply_bulk_schedule
data:
  slots: [128, 128, 128, 128, 20, 20, 20, 20, 72, 72, 72, 72, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 184, 184, 184, 184, 184, 184, 184, 184, 128, 128, 128, 128, 0, 0, 0, 0, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128]
  high_marker: 55
  low_marker: 15
  battery_range_override: true
```

### `emaldo.reset_to_internal`

> [!WARNING]
> Without `device_id`, `emaldo.reset_to_internal` resets overrides on **all configured
> Emaldo devices**. Omitting both times resets all 96 slots, even if `all` is false.
> To limit the reset, provide a device ID, both times and leave `all` false.

Clear overrides, returning to the Emaldo AI schedule. Replace the placeholder in the second example with your Emaldo device ID.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `device_id` | string | no | Omit to reset all configured devices. |
| `start_time` | time | no | Start time (HH:MM). Omit for full reset. |
| `end_time` | time | no | End time (HH:MM). Omit for full reset. |
| `all` | boolean | no | If true, reset all 96 slots (default: false) |
| `high_marker` | int | no | High battery threshold %. Omit to reuse the device's current marker. |
| `low_marker` | int | no | Low battery threshold %. Omit to reuse the device's current marker. |
| `battery_range_override` | boolean | no | `true` constrains the AI to the band. `false` lets the AI choose. Omit to keep the current setting when available. |

```yaml
# Reset all slots on every configured device
service: emaldo.reset_to_internal
data:
  all: true
```

```yaml
# Reset a time range on one device
service: emaldo.reset_to_internal
data:
  device_id: "YOUR_EMALDO_DEVICE_ID"
  start_time: "01:00"
  end_time: "05:00"
```

### `emaldo.refresh_schedule`

Manually trigger an immediate schedule and override data refresh. Useful after API hiccups or when you want up-to-date data without waiting for the next polling cycle.

```yaml
service: emaldo.refresh_schedule
```

`emaldo.refresh_schedule` also covers all devices when the ID is omitted.

### `emaldo.set_ev_schedule`

Switches EV charging mode to `scheduled` and writes weekday/weekend allowed-hour bitmaps.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `weekdays` | list[int] | no | Allowed charging hours (0–23) for weekdays |
| `weekend` | list[int] | no | Allowed charging hours (0–23) for weekend days |
| `sync` | boolean | no | Mirror app "Sync" toggle to propagate schedule to other devices (default: false) |

```yaml
service: emaldo.set_ev_schedule
data:
  weekdays: [6, 7, 22, 23]
  weekend: [10, 11, 12]
  sync: false
```

### `emaldo.backfill_solar`

Imports historical solar production into Home Assistant long-term statistics (`emaldo:solar_energy_backfill`) for Energy Dashboard continuity.

Run this once after setup. Before importing, the integration attempts to clear
previously imported statistics under `emaldo:solar_energy_backfill`. Repeating
the import with a shorter period can remove older imported days. It also tries
to find the start of live solar sensor history to avoid counting the same days twice.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `days` | int | no | Number of days to fetch (1–90, default: 30) |

```yaml
service: emaldo.backfill_solar
data:
  days: 30
```

### `emaldo.set_battery_range`

Writes AI Battery Range (Smart/Emergency reserves) and optionally enables override mode. The existing per-slot overrides are sent back unchanged, so a range write does not wipe a slot plan.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `smart_pct` | int | yes | Upper SoC threshold (0–100) |
| `emergency_pct` | int | yes | Lower SoC threshold (0–100, must be `<= smart_pct`) |
| `enable` | boolean | no | `true` (default) = constrain AI to band, `false` = persist markers but let AI choose mode |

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

### `emaldo.export_cloud_identity`

Saves the battery's cloud-issued identity to a private file. Only Emaldo's cloud can hand
out this identity (the E2E end and group ids, the end and chat secrets, and the account
user id), and it cannot be recreated if the cloud goes away. A local takeover such as
[emaldo-local](https://github.com/wertigpar/emaldo-local) needs it, so it is worth keeping
a copy while the cloud still answers.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `device_id` | string | no | Target a specific device; defaults to the first |

The same action is available as the **Export cloud identity** button on each battery.

The file is written to `emaldo_cloud_identity/<device_id>.json` in the Home Assistant
config directory (directory mode `0700`, file mode `0600`). It contains:

| Section | Contents |
|---|---|
| `e2e_credentials` | The credentials the integration holds |
| `identity` | The same values under the field names of emaldo-local's `identity.json`. The battery's own `end_secret` and `reg_token` are never handed to the app, so they stay empty |
| `device` | The device record |
| `firmware` | The firmware versions the cloud reports, without the download URL (it expires within minutes) |

The export uses the credentials the integration already has, so it does not log in again
and does not disturb the live session. Called with a response, the service returns the
path:

```yaml
service: emaldo.export_cloud_identity
data:
  device_id: YOUR_DEVICE_ID
response_variable: export
```

> **The file holds secrets.** Anyone with it and network access can talk to the battery
> as your account. It is included in Home Assistant backups. Keep a copy somewhere private,
> such as a password manager, and never share or commit it. The secrets are not written to
> the log; a persistent notification gives the path.

## Battery range and markers

Two independent things travel in every override write, and confusing them is the
most common reason a marker appears to do nothing:

| What | Governed by | Effect |
|---|---|---|
| Per-slot actions | `action` / `slots` | Which 15-minute slots charge, discharge or idle |
| Battery range band | `high_marker` + `low_marker` + `battery_range_override` | The SoC window the AI is allowed to work within |

**The band only applies when override mode is on.** `battery_range_override` is
byte 2 of the override payload. With it set to `false`, the markers are
stored but the battery stays in **AI mode** and keeps choosing its own range, so
a read-back returns the AI's values instead of the ones you sent. The same flag
is exposed as a switch:

```yaml
service: switch.turn_on
target:
  entity_id: switch.emaldo_battery_ai_battery_range_override
```

**Omitted settings.** Slot writes and resets try to preserve the existing
`high_marker`, `low_marker` and `battery_range_override` values. If neither
cached nor current values are available, the integration falls back to default
markers and a disabled override. Set the values explicitly when they matter.

**Read back after refreshing.** The coordinator's override snapshot only updates
on the schedule poll (default 10 minutes) or on an explicit
`emaldo.refresh_schedule`. Reading immediately after a write shows the previous
pair.

### Examples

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
# Verify a write: force a refresh, then read number.emaldo_battery_ai_smart_reserve
service: emaldo.refresh_schedule
```

For `emaldo.apply_bulk_schedule` — which optimizers use — pass the markers and the
flag in the same call, exactly as the first example does.

If Battery Range override is off, omitting the flag leaves it off:

```yaml
service: emaldo.set_slot_range
data:
  start_time: "01:00"
  end_time: "05:00"
  action: charge-low
  high_marker: 55
  low_marker: 15
  # Omitted battery_range_override preserves the existing setting when available.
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

The event fires once per day, on the first poll that returns tomorrow's slots. That happens after
the next day's prices are published (for Nord Pool areas around 13:00 CET), so until then the
schedule ends at midnight.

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

## Emaldo app settings that affect the integration

Some settings in the Emaldo app work *underneath* anything Home Assistant writes. Check them
before you trust a schedule, especially if an optimizer drives the battery.

### Energy Settings

![Energy Settings in the Emaldo app](images/app-energy-settings.png)

| App setting | Entity | Notes |
|---|---|---|
| **Third-Party PV** | **Third-party PV** switch | Must be ON for the battery to charge from an external inverter's solar. The app requires a working smart meter for it |
| **Sell Back to Grid** | **Sell Back to Grid** switch | Allows the battery to export. Required for **Manual selling**. It does not stop an external PV inverter from exporting its own surplus |
| **Sell Limit** | **Sell Limit** switch + **Sell Limit threshold** | Daily export cap in kWh |
| **Sell Energy Manually** | **Manual selling** switch + **Manual selling target** | Sells a set amount of stored energy to the grid |

### Peak Shaving (Fixed Peak Reserve)

In the app: home screen → **Realtime Power** card → icon in the top right corner → **Peak Shaving**
→ **Fixed Peak Reserve**. The app treats a reserve of 10 % or less as off.

This is a reserve of its own, separate from **AI Smart reserve** and **AI Emergency reserve**, and an
override plan does not switch it off. When the state of charge falls to the reserve, the battery
charges back up from the grid in short, hard bursts (several kW for a minute or two) whatever the
price. If you do not pay a power (peak) tariff, keep it off; otherwise the reserve is a floor
under every schedule. In Home Assistant it is the **Peak shaving** switch with the **Peak reserve**
and **UPS reserve** numbers, and the **Peak shaving status** sensor shows the current setting.

### Battery mode and reserves

| Setting | What it controls |
|---|---|
| AI Smart reserve | Reserve target for the internal AI. |
| AI Emergency reserve | Emergency threshold used by the battery strategy. |
| Peak reserve | Capacity held for peak shaving. |
| UPS reserve | Capacity held for backup power on supported systems. |
| Battery Range override | Whether the AI must use the configured reserve band. |
| Battery Optimizer Min SoC | Lower planning limit in the optional optimizer. |

Battery Optimizer can also write the Emergency reserve. If a value keeps changing,
check which app, integration or automation writes it before adding another rule.

- **The app's AI mode re-applies its own battery range.** The AI Smart and Emergency reserves can
  jump back to the app's values on a fixed cadence (every 6 hours in one installation) without any
  write from Home Assistant ([#72](https://github.com/wertigpar/ha-emaldo/issues/72)). Switching the
  app to a manual schedule did not stop it there. If you need fixed reserves, write them back from an
  automation when they drift.
- **Plan source stays `Override` in both app modes.** The override slots written from Home Assistant
  were executed whether the app showed AI mode or Manual schedule. The app's mode is not exposed
  as an entity.
- **Total load** in the app is the per-phase load limit of the installation. It also caps how hard
  the battery can charge from the grid, and it is not exposed in Home Assistant.


## Dashboard Examples

Example cards live in [DASHBOARDS.md](DASHBOARDS.md):

| Example | Needs |
|---|---|
| [Battery Schedule Timeline](DASHBOARDS.md#apexcharts--battery-schedule-timeline) — charge/discharge/idle and internal vs override per slot, today and tomorrow | apexcharts-card |
| [Solar Forecast + Price](DASHBOARDS.md#apexcharts--solar-forecast--price) — the schedule's solar forecast and price on one chart | apexcharts-card |
| [Sensor Cards — Real-time Power](DASHBOARDS.md#sensor-cards--real-time-power) — SoC, battery, grid and load power in a row | built-in cards |
| [Button Card — Battery Modules](DASHBOARDS.md#button-card--battery-modules) — one card per module with SoC, stored energy, health and temperature | button-card |

![Battery schedule timeline](images/schedule-timeline.png)

## FAQ

| What you see | What to check first |
|---|---|
| The app keeps signing you out | Use a separate account for Home Assistant. See [Quick Start](#quick-start). |
| Power readings stop changing | Check [Realtime connection](#checking-the-realtime-connection) and the last successful update. |
| The battery charges in bursts at the same state of charge | Check [Peak Shaving](#peak-shaving-fixed-peak-reserve) in the app. |
| Charging starts and stops near 100% | Check for surplus solar production and [Third-party PV](#third-party-pv-behavior). |
| Reserve values change unexpectedly | Check [which controller writes each reserve](#battery-mode-and-reserves). |
| The battery ignores a schedule | Check Active mode, Plan source and [parallel installation limits](#multi-unit-parallel-installations). |
| A dashboard card is blank | Check [entity IDs and card requirements](DASHBOARDS.md#before-copying-a-card). |
| A module shows no charge level | Check the module’s SoC sensor in **Developer Tools → States** and confirm that realtime data is current. |
| Tomorrow’s schedule is missing | Check whether tomorrow’s prices and the next day’s schedule are available. See [Events](#events). |
| Charging power is lower than expected | Check [Total load and phase limits](#why-is-charging-power-below-the-rated-power). |

### Does the integration work without internet access?

No. Home Assistant uses Emaldo’s cloud API and relay infrastructure for authentication,
data and control. End-to-end encryption protects the device communication, but the
connection still needs internet access.

### Why is charging power below the rated power?

Check **Total load** under **Energy Settings** in the Emaldo app. A heavily loaded
phase can limit grid charging even when total household consumption looks low.
Battery temperature, state of charge and inverter limits can also reduce power.
Ask your installer before raising the limit so it stays within your installation’s rating.

### Why are my entity IDs not `sensor.emaldo_battery_*`?

Entity IDs are built from the device name Emaldo reports, so a Power Store usually gives
`sensor.power_store_*`. The examples in this README use `emaldo_battery`, the fallback name;
replace the prefix with your own.

### Can the app and Home Assistant use the same Emaldo account?

No. Only one login per account stays active, so they keep signing each other out. Use a second
account for Home Assistant — see [Troubleshooting](#the-official-emaldo-app-keeps-asking-me-to-sign-in-again).

### Does Manual selling need Sell Back to Grid?

Yes. With **Sell Back to Grid** off, turning **Manual selling** on is not accepted: the switch reads
back *off* and nothing is exported. With it on, the battery starts exporting within seconds at the
inverter's full power (not at a rate you choose), and the device turns **Manual selling** off by
itself once the target is reached. The target is whole kWh.

### Why does the battery pulse every couple of minutes when it is full?

At 99–100 % state of charge with solar surplus, the battery repeatedly tries to top up: the cells
reach their limit, charging stops, and about two minutes later it starts again. Emaldo has confirmed
this behaviour; there is no setting for it in the app. Turning **Third-party PV** off while the
battery is full stops it (turn it back on before the battery needs solar again).
[Battery Optimizer](https://github.com/wertigpar/ha-battery-optimizer) can do this automatically.

### Why does the battery charge from the grid at a fixed state of charge?

Check **Peak Shaving** in the app — see [Peak Shaving (Fixed Peak Reserve)](#peak-shaving-fixed-peak-reserve).

### Why does the schedule chart stop at midnight?

Tomorrow's schedule only arrives once the next day's prices are published. Until then
`slot_count` is 96; afterwards it is 192 and `emaldo_next_day_schedule_ready` fires.

### Is the AI Smart reserve a floor for my overrides?

Not reliably. With the plan source on `Override`, the battery has been seen to discharge below
the AI Smart reserve; what stopped it was each slot's own target. Use the slot values (see
[Slot Encoding](#slot-encoding)) to set where a discharge stops.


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

1. **Is override mode on?** `switch.emaldo_battery_ai_battery_range_override` must be
   `on`, otherwise the markers are stored but the AI keeps choosing the range.
2. **Were the markers actually passed?** Omitted `high_marker` / `low_marker` are
   echoed from the device, not defaulted to 72/20.
3. **Did you refresh before reading?** Call `emaldo.refresh_schedule` first;
   otherwise the snapshot lags by up to one poll interval.
4. **What does the Emaldo app itself show?** The app's AI mode re-applies its own
   range on a daily schedule and will overwrite markers written from Home
   Assistant. If the app displays the same pair, the app is winning — that is
   expected, not a failed write. See [Battery mode and reserves](#battery-mode-and-reserves).
5. **Is Smart below Emergency?** A slider write that would leave **AI Smart reserve**
   below **AI Emergency reserve** is refused and logged as `Refusing battery-range
   write`. Lower Emergency before Smart, and raise Smart before Emergency.

### Power sensor reads 0 W

A channel in `power_flow_zero_channels` returned exactly zero in the latest frame.
The list alone cannot distinguish a genuine zero from missing data. Its absence
does not confirm a measurement either.

| Reading | What to check |
|---|---|
| Battery at 0 W | State of charge, active schedule and reserves |
| Solar at 0 W in daylight | PV configuration and third-party PV settings |
| Several channels at 0 W | Connection freshness, available validity flags and the app at the same time |
| Frozen readings | Time of the last successful update |
| Parallel units at 0 W | Clustering diagnostics and the master unit |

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
├── coordinator.py           # REST coordinator (60s polling) + realtime E2E coordinator (5s)
├── manifest.json            # Integration manifest (version, requirements, dependencies)
├── number.py                # EV fixed charge, AI Battery Range, Sell Limit, Manual selling, Peak/UPS reserve
├── parallel_guard.py        # Multi-unit (parallel) detection and schedule-write guards
├── realtime_sanity.py       # Sanity checks for realtime E2E power-flow readings
├── schedule_coordinator.py  # Schedule + override coordinator (custom time triggers, E2E retry)
├── select.py                # EV charge mode select entity
├── sensor.py                # Realtime + daily energy, modules, accessories, schedule, balancing, diagnostics
├── services.py              # Override, scheduled mode, EV schedule, solar backfill, AI Battery Range services
├── services.yaml            # Service UI descriptions
├── shared_client.py         # Reference-counted REST client shared across config entries
├── storm_state.py           # Per-home reconnect-storm state kept across session rebuilds
├── strings.json             # Translation strings
├── switch.py                # Third-party PV, Sell Back to Grid, Sell Limit, Manual selling, Peak shaving,
│                            # Emergency charge and AI Battery Range override switches
├── time.py                  # Emergency charge start/stop time entities
├── uid_base.py              # Unique-ID scheme selection (home- or device-scoped)
├── version_notice.py        # Vendor app-version notice (advisory, never blocks setup)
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

More detail: [docs/architecture.md](docs/architecture.md) (accounts, sessions, coordinators) and
[docs/PROTOCOL.md](docs/PROTOCOL.md) (the E2E protocol and REST endpoints).
