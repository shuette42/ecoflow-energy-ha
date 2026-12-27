# DELTA Pro - Entity Reference

Full list of all entities created for the EcoFlow DELTA Pro.

**Totals:** 45 sensors, 7 binary sensors

The DELTA Pro reports through the IoT Developer API, so it needs **Standard Mode** with Developer API keys. An account sign-in entry (Enhanced Mode) lists the unit but skips it with a "requires Standard Mode" notice.

Serial prefix `DCAB`.

Read-only. There are no switches, numbers or selects yet. The settings the unit reports back (charge limits, backup reserve, AC charging speed, timeouts) are shown as diagnostic sensors.

Updates every 30 seconds by HTTP polling. If the unit also pushes its readings over MQTT, those arrive in between.

Mapped from the diagnostics download of two units in the US (120 V, 60 Hz), one idle with AC output off and one passing grid power through to the AC outlets, and checked against the EcoFlow app.

The battery readings describe the main battery inside the unit. An extra battery attached to the unit is not read yet.

### Not read yet

The two units had nothing connected to these ports, so every value was 0 and the unit of measurement could not be confirmed:

- Solar input
- USB-A and USB-C outputs
- 12 V car output
- Extra batteries

If you use one of these, a diagnostics download (Settings, Devices and Services, EcoFlow Energy, three-dot menu, Download diagnostics) taken while that port is in use settles it. Attach it to a GitHub issue.

---

## Sensors

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| SoC | % | - | enabled | Battery level as the unit shows it |
| Precise SoC | % | - | enabled | Battery level with decimals, from the battery |
| EMS Precise SoC | % | - | disabled | Battery level with decimals, from the energy management system |
| Battery SoH | % | - | enabled | Battery health |
| Battery Cycles | - | - | enabled | Charge cycles of the battery |
| Battery Voltage | V | - | enabled | Battery voltage |
| Battery Current | A | - | enabled | Battery current, negative while discharging |
| Battery Temp | °C | - | enabled | Battery temperature |
| Max Cell Temp | °C | - | disabled | Highest cell temperature |
| Min Cell Temp | °C | - | disabled | Lowest cell temperature |
| Max Cell Voltage | mV | diagnostic | disabled | Highest cell voltage |
| Min Cell Voltage | mV | diagnostic | disabled | Lowest cell voltage |
| Battery Cell Voltage Spread | mV | diagnostic | disabled | Difference between the highest and lowest cell voltage |
| Battery Max MOSFET Temp | °C | diagnostic | disabled | Highest temperature of the battery's power switches |
| Battery Min MOSFET Temp | °C | diagnostic | disabled | Lowest temperature of the battery's power switches |
| Remaining Capacity | mAh | - | disabled | Charge left in the battery |
| Full Capacity | mAh | - | disabled | Capacity of the battery when full, as it is today |
| Design Capacity | mAh | diagnostic | disabled | Capacity of the battery when new |
| Remaining Time | min | - | enabled | The unit's own runtime estimate |
| Input Total | W | - | enabled | Total input power |
| Output Total | W | - | enabled | Total output power |
| AC Input | W | - | enabled | AC charging or pass-through input power |
| AC Output | W | - | enabled | AC outlet power |
| AC Input Voltage | V | - | enabled | Voltage at the AC input |
| AC Input Frequency | Hz | - | enabled | Frequency at the AC input |
| AC Output Voltage | V | - | enabled | Voltage at the AC outlets |
| AC Output Current | A | - | enabled | Current at the AC outlets |
| AC Output Frequency | Hz | - | enabled | Frequency at the AC outlets |
| AC Output Voltage Setting | V | diagnostic | enabled | The AC output voltage the unit is set to |
| AC Output Frequency Setting | Hz | diagnostic | enabled | The AC output frequency the unit is set to, 50 or 60 Hz. Any other value is not shown |
| Inverter Temp | °C | - | enabled | Inverter temperature |
| MPPT Temp | °C | - | enabled | Temperature of the solar charge controller |
| Max Charge SoC | % | diagnostic | enabled | Charge limit set in the app |
| Min Discharge SoC | % | diagnostic | enabled | Discharge limit set in the app |
| Backup Reserve | % | diagnostic | enabled | Backup reserve level set in the app. It applies while the Backup Reserve binary sensor is on |
| AC Charge Power Limit | W | diagnostic | enabled | AC charging speed set in the app |
| Smart Generator Start SoC | % | diagnostic | enabled | Battery level at which a connected Smart Generator starts |
| Smart Generator Stop SoC | % | diagnostic | enabled | Battery level at which a connected Smart Generator stops |
| Car Input Current | A | diagnostic | enabled | Charging current set for the car input |
| Screen Brightness | % | diagnostic | enabled | Screen brightness set on the unit |
| Screen Timeout | s | diagnostic | enabled | Time until the screen turns off, 0 means never |
| Unit Timeout | min | diagnostic | enabled | Time until the idle unit turns off, 0 means never |
| AC Timeout | min | diagnostic | enabled | Time until the idle AC output turns off, 0 means never |
| AC Input Energy | kWh | - | enabled | AC input energy for the Energy Dashboard, integrated from AC Input |
| AC Output Energy | kWh | - | enabled | AC output energy for the Energy Dashboard, integrated from AC Output |

## Binary Sensors

| Entity | Category | Default | Description |
|:---|:---:|:---:|:---|
| AC Enabled | - | enabled | AC output is on |
| X-Boost | diagnostic | enabled | X-Boost is on |
| DC Output Enabled | - | enabled | DC output is on |
| 12V Enabled | - | enabled | 12 V car output is on |
| AC Always On | diagnostic | enabled | AC output turns on by itself when the unit starts |
| Backup Reserve | diagnostic | enabled | Backup reserve is on |
| Beeper | diagnostic | enabled | The unit's beeper is on |
