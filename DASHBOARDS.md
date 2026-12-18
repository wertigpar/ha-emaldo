# Dashboard Examples

Example Lovelace cards for the [Emaldo Battery integration](README.md). The entity IDs assume the device is
called *Emaldo Battery* (`sensor.emaldo_battery_*`); replace the prefix with your own device name, for example
`sensor.power_store_*`. The schedule charts read the [Schedule chart attributes](README.md#schedule-chart-attributes).

## Contents

- [ApexCharts — Battery Schedule Timeline](#apexcharts--battery-schedule-timeline)
- [ApexCharts — Solar Forecast + Price](#apexcharts--solar-forecast--price)
- [Sensor Cards — Real-time Power](#sensor-cards--real-time-power)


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
