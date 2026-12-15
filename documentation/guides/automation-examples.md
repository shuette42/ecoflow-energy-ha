# Automation examples

See also [A caravan on a limited campsite hookup](caravan-limited-shore-power.md) for a full package that buffers a small campsite pillar with a Delta and a smart plug. For a wallbox, [Charging an electric car from solar surplus](pv-surplus-ev-charging.md) has a package that hands PowerOcean surplus to a third-party wallbox.

Three of these recipes can be imported with one click: [Blueprints](blueprints.md).

<details>
<summary><b>Charge Delta when PowerOcean is full</b></summary>

```yaml
automation:
  - alias: "Charge Delta 2 Max when PowerOcean battery is full"
    trigger:
      - platform: numeric_state
        entity_id: sensor.ecoflow_powerocean_battery_soc
        above: 98
    condition:
      - condition: numeric_state
        entity_id: sensor.ecoflow_delta_2_max_soc
        below: 80
    action:
      - service: switch.turn_on
        target:
          entity_id: switch.ecoflow_smart_plug_plug

  - alias: "Stop charging when full or PowerOcean drops"
    trigger:
      - platform: numeric_state
        entity_id: sensor.ecoflow_delta_2_max_soc
        above: 99
      - platform: numeric_state
        entity_id: sensor.ecoflow_powerocean_battery_soc
        below: 50
    action:
      - service: switch.turn_off
        target:
          entity_id: switch.ecoflow_smart_plug_plug
```

</details>

<details>
<summary><b>Delta AC off at night</b></summary>

```yaml
automation:
  - alias: "Delta AC off at night"
    trigger:
      - platform: time
        at: "23:00:00"
    action:
      - service: switch.turn_off
        target:
          entity_id: switch.ecoflow_delta_2_max_ac_output
```

</details>

<details>
<summary><b>Solar surplus alert</b></summary>

```yaml
automation:
  - alias: "Grid export alert - use surplus"
    trigger:
      - platform: numeric_state
        entity_id: sensor.ecoflow_powerocean_grid_export_power
        above: 1000
        for: "00:05:00"
    action:
      - service: notify.mobile_app
        data:
          title: "Solar surplus"
          message: >
            Exporting {{ states('sensor.ecoflow_powerocean_grid_export_power') }}W
            - consider turning on high-load devices
```

</details>

<details>
<summary><b>PowerOcean dynamic backup reserve (Enhanced Mode)</b></summary>

Raise the backup reserve when an EV is plugged in or a storm is forecast, lower it overnight to use the battery for self-consumption.

```yaml
automation:
  - alias: "Backup reserve high before storm"
    trigger:
      - platform: state
        entity_id: weather.home
        attribute: forecast
    condition:
      - condition: template
        value_template: >
          {{ state_attr('weather.home', 'forecast')[0].condition in ['lightning', 'lightning-rainy'] }}
    action:
      - service: number.set_value
        target:
          entity_id: number.ecoflow_powerocean_backup_reserve
        data:
          value: 80

  - alias: "Backup reserve low overnight"
    trigger:
      - platform: time
        at: "23:00:00"
    action:
      - service: number.set_value
        target:
          entity_id: number.ecoflow_powerocean_backup_reserve
        data:
          value: 10
```

</details>

<details>
<summary><b>PowerOcean Work Mode switching (Enhanced Mode)</b></summary>

Switch to AI Schedule when dynamic-tariff data is available, fall back to Self-use otherwise.

```yaml
automation:
  - alias: "Work Mode AI Schedule on cheap-tariff days"
    trigger:
      - platform: numeric_state
        entity_id: sensor.tibber_price_total
        below: 0.20
    action:
      - service: select.select_option
        target:
          entity_id: select.ecoflow_powerocean_work_mode
        data:
          option: "ai_schedule"
```

</details>

<details>
<summary><b>Stream AC 5000 alongside a PowerOcean (Gen 1), by @Polarlander11</b></summary>

Two automations that let a Stream AC 5000 run next to a first-generation PowerOcean without the two fighting over the same energy: by day the Stream charges only from real grid surplus, and only while the PowerOcean battery is not being drawn down. From the evening it discharges at a rate that spreads its usable capacity over the night, keeping a 25 % reserve and stopping at sunrise. The two windows never overlap by design. The guide, with the complete YAML and a measured inverter efficiency figure, is in [#393](https://github.com/shuette42/ecoflow-energy-ha/issues/393#issuecomment-5647636137).

</details>
