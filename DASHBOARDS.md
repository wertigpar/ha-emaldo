# Dashboard Examples

Example Lovelace cards for the [Emaldo Battery integration](README.md).

## Before copying a card

Check the entity IDs under **Developer Tools → States**. For example, a Power
Store may use `sensor.power_store_battery_soc` instead of
`sensor.emaldo_battery_battery_soc`. Replace the prefix throughout each card.
For the module template, set `variables.device` once. Install ApexCharts Card
for the charts and Button Card for the modules through HACS.

The schedule charts read the [Schedule chart attributes](README.md#schedule-chart-attributes).

## Contents

- [ApexCharts — Battery Schedule Timeline](#apexcharts--battery-schedule-timeline)
- [ApexCharts — Solar Forecast + Price](#apexcharts--solar-forecast--price)
- [Sensor Cards — Real-time Power](#sensor-cards--real-time-power)
- [Button Card — Battery Modules](#button-card--battery-modules)


## ApexCharts — Battery Schedule Timeline

Requires [apexcharts-card](https://github.com/RomRider/apexcharts-card) from HACS.

Two stacked charts simulating a grouped timeline — **Battery State** shows Charge/Discharge/Idle, **Source** shows Internal vs User Override:

![Battery State and Source timeline](images/schedule-timeline.png)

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

## ApexCharts — Solar Forecast + Price

Requires [apexcharts-card](https://github.com/RomRider/apexcharts-card) from HACS.

Solar forecast and electricity price on a single chart:

![Solar forecast and price](images/solar-price.png)

The price series is the `price` attribute of each slot, which the integration already multiplies by 100 (cents per kWh in your currency; öre in Sweden).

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

## Sensor Cards — Real-time Power

Four built-in sensor cards in a row: state of charge, battery power, grid power and household load. No custom cards needed.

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
    entity: sensor.emaldo_battery_consumption
    name: Load
    icon: mdi:home-lightning-bolt
```

## Button Card — Battery Modules

One card per battery module with its SoC, stored energy, maximum capacity, health and
temperature, coloured red below 20 %, amber below 50 % and green from 50 % upward.
A missing or unavailable SoC displays a grey card and a dash. It reads the
[Per-Module Battery Sensors](README.md#per-module-battery-sensors), so it works for any number of
modules.

![Battery module cards](images/battery-modules.png)

Requires [button-card](https://github.com/custom-cards/button-card) from HACS. Add the
template once at the top of the dashboard (**Edit dashboard → ⋮ → Raw configuration
editor**), and set `device` to the device part of your entity IDs (`emaldo_battery` in
`sensor.emaldo_battery_module1_soc`):

```yaml
button_card_templates:
  emaldo_module:
    variables:
      device: emaldo_battery   # the device part of your entity IDs, e.g. power_store
      module: 1
    show_name: false
    show_icon: false
    show_state: false
    tap_action:
      action: none
    custom_fields:
      bat: |
        [[[
          const soc = parseFloat(states[`sensor.${variables.device}_module${variables.module}_soc`]?.state);
          if (!Number.isFinite(soc)) return "";
          return `<div class="shell"><div class="cap"></div>
                  <div class="fill" style="height:calc((100% - 6px) * ${soc / 100})"></div></div>`;
        ]]]
      txt: |
        [[[
          const v = k => parseFloat(states[`sensor.${variables.device}_module${variables.module}_${k}`]?.state);
          const f = (x, d) => !Number.isFinite(x) ? '–' : x.toFixed(d);
          return `<div class="lbl">Module ${variables.module}</div>
                  <div class="soc">${f(v('soc'), 0)} %</div>
                  <div class="sub">${f(v('stored_energy') / 1000, 2)} of ${f(v('maximum_capacity') / 1000, 2)} kWh
                  · health ${f(v('health'), 0)} % · ${f(v('temperature'), 0)} °C</div>`;
        ]]]
    styles:
      card:
        - height: 104px
        - padding: 0 16px
        - border-radius: 16px
        - background: |
            [[[
              const soc = parseFloat(states[`sensor.${variables.device}_module${variables.module}_soc`]?.state);
              const c = !Number.isFinite(soc) ? '#808080' : soc < 20 ? '#e53935' : soc < 50 ? '#f9a825' : '#43a047';
              return `linear-gradient(135deg, ${c}40, ${c}0f)`;
            ]]]
      grid:
        - grid-template-areas: '"bat txt"'
        - grid-template-columns: 60px 1fr
      custom_fields:
        txt:
          - justify-self: start
          - text-align: left
    extra_styles: |
      .shell { position: relative; width: 32px; height: 54px; border: 4px solid var(--primary-text-color);
               border-radius: 8px; box-sizing: border-box; }
      .cap { position: absolute; top: -9px; left: 6px; width: 12px; height: 6px;
             background: var(--primary-text-color); border-radius: 3px 3px 0 0; }
      .fill { position: absolute; left: 3px; right: 3px; bottom: 3px;
              background: var(--primary-text-color); border-radius: 3px; }
      .lbl { font-size: 12px; letter-spacing: .12em; opacity: .7; text-transform: uppercase; }
      .soc { font-size: 28px; font-weight: 700; line-height: 1.15; }
      .sub { font-size: 13px; opacity: .75; }
```

Then add one card per module:

```yaml
type: vertical-stack
cards:
  - type: custom:button-card
    template: emaldo_module
    variables:
      module: 1
  - type: custom:button-card
    template: emaldo_module
    variables:
      module: 2
  - type: custom:button-card
    template: emaldo_module
    variables:
      module: 3
```
