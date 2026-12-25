# Delta 2 Max - Entity Reference

Full list of all entities created for Delta 2 Max devices (`R351` and `R331` series).

**Totals:** 94 sensors, 4 binary sensors, 7 switches, 8 numbers

> Entities marked with *disabled* are available but hidden by default. Enable them in **Settings > Devices > EcoFlow Delta 2 Max > Entities**.

> **Other Delta models:** Delta 2, Delta Max, and similar devices should work automatically with this sensor set. The DELTA Pro has its own read-only sensor set, see [DELTA Pro](delta-pro.md). Serial numbers starting with R331 use a different command format. The switches use a separate R331 command table, but the number commands use the R351 form and are not confirmed on an R331. According to EcoFlow's R331 documentation, the 12V Port Timeout may change the AC standby time there instead.

---

## Sensors - Battery

| Entity | Unit | Description |
|:---|:---:|:---|
| SoC | % | State of charge (shown in device header) |
| Battery SoH | % | State of health |
| Precise SoC | % | High-resolution SoC |
| Battery Cycles | - | Charge cycle count (total increasing) |
| Battery Voltage | V | Pack voltage |
| Battery Current | A | Pack current |
| Battery Temp | C | Battery temperature |
| Remaining Capacity | mAh | Remaining capacity (disabled) |
| Full Capacity | mAh | Full charge capacity (disabled) |
| Max Cell Temp / Min Cell Temp | C | Cell temperature range (disabled) |
| Max MOSFET Temp | C | MOSFET temperature (disabled) |
| Max Cell Voltage / Min Cell Voltage | mV | Cell voltage range (disabled) |

## Sensors - Power

| Entity | Unit | Description |
|:---|:---:|:---|
| Input Total | W | Sum of all inputs |
| Output Total | W | Sum of all outputs |
| AC Input | W | AC charging power |
| AC Output | W | AC output power |
| Solar Input | W | MPPT 1 solar power |
| Solar 2 Input | W | MPPT 2 solar power |
| MPPT Output | W | Combined MPPT output |
| 12V Output | W | 12V DC output |
| DC-DC 12V | W | DC-DC converter power |
| Car Output | W | Car charger output |
| USB 1 / USB 2 | W | USB-A ports |
| USB QC 1 / USB QC 2 | W | USB Quick Charge ports |
| Type-C 1 / Type-C 2 | W | USB-C ports |
| AC Charge Rated Power | W | Current AC charge limit |

## Sensors - Voltage

| Entity | Unit | Description |
|:---|:---:|:---|
| AC Output Voltage | V | AC output |
| AC Input Voltage | V | AC input |
| DC Input Voltage | V | Solar/DC input |
| 12V Rail Voltage | V | 12V rail |

## Sensors - Current

| Entity | Unit | Description |
|:---|:---:|:---|
| AC Output Current | A | AC output |
| Solar Current | A | MPPT 1 input |
| Solar 2 Current | A | MPPT 2 input |

## Sensors - Temperature

| Entity | Unit | Description |
|:---|:---:|:---|
| Battery Temp | C | Battery pack |
| Inverter Temp | C | AC inverter |
| DC Input Temp | C | DC input stage |
| MPPT Temp | C | MPPT 1 controller |
| MPPT 2 Temp | C | MPPT 2 controller |

## Sensors - Timing

| Entity | Unit | Description |
|:---|:---:|:---|
| Remaining Time | min | Time to empty/full |
| Charge Time Remaining | min | Time to full charge |
| Discharge Time Remaining | min | Time to empty |

## Sensors - Frequency

| Entity | Unit | Description |
|:---|:---:|:---|
| AC Output Frequency | Hz | AC output |
| AC Input Frequency | Hz | AC input |

## Sensors - State / Diagnostic (disabled)

| Entity | Description |
|:---|:---|
| Fan Level | Current fan speed |
| Charge/Discharge State | Current battery direction |
| EMS Charge State | EMS-level charge state |
| Charger Type | Connected charger type |
| MPPT Charge State | Solar charge state |
| LCD SoC / EMS Precise SoC | Display/internal SoC |
| PD / Inverter / BMS / MPPT Error/Fault Code | Error indicators |

## Sensors - Energy Dashboard

These sensors are pre-configured for the HA Energy Dashboard (`total_increasing`, kWh).

| Entity | Dashboard Section |
|:---|:---|
| Solar Energy | Solar production (MPPT 1) |
| Solar 2 Energy | Solar production (MPPT 2) |
| AC Input Energy | Grid consumption |
| AC Output Energy | Device consumption |

## Sensors - Expansion Battery Packs (disabled)

Two expansion packs (Slave 1, Slave 2), each with 16 sensors. All disabled by default.

| Entity (per pack) | Unit | Description |
|:---|:---:|:---|
| Slave N SoC | % | State of charge |
| Slave N SoH | % | State of health |
| Slave N Voltage | V | Pack voltage |
| Slave N Current | A | Pack current |
| Slave N Temp | C | Pack temperature |
| Slave N Cycles | - | Charge cycles |
| Slave N Input / Output | W | Power in/out |
| Slave N Remaining / Full Capacity | mAh | Capacity |
| Slave N Max/Min Cell Voltage | mV | Cell voltage range |
| Slave N Max/Min Cell Temp | C | Cell temp range |
| Slave N Max MOSFET Temp | C | MOSFET temperature |
| Slave N Error Code | - | Error indicator |

---

## Binary Sensors

| Entity | Description |
|:---|:---|
| AC Enabled | AC output is on |
| DC Output Enabled | DC output is on |
| 12V Enabled | 12V output is on |
| UPS Enabled | UPS mode active (diagnostic, disabled) |

---

## Switches

| Entity | Description |
|:---|:---|
| AC Output | Turn AC output on/off |
| DC Output | Turn DC output on/off |
| 12V Output | Turn 12V output on/off |
| Beeper | Enable/disable beeper |
| X-Boost | Enable/disable X-Boost (higher AC output) |
| AC Auto Restart | Auto-restore AC on power recovery |
| Backup Reserve | Enable/disable backup reserve mode |

---

## Numbers

| Entity | Unit | Range | Step | Description |
|:---|:---:|:---:|:---:|:---|
| AC Charge Speed | W | 200 - 2400 | 100 | AC charging power limit |
| Max Charge SoC | % | 50 - 100 | 1 | Stop charging at this level |
| Min Discharge SoC | % | 0 - 30 | 1 | Stop discharging at this level |
| Standby Timeout | min | 0 - 720 | 1 | Auto-off delay (0 = never) |
| 12V Port Timeout | min | 0 - 720 | 30 | 12V auto-off delay |
| Screen Brightness | % | 0 - 100 | 10 | Display brightness |
| Screen Timeout | s | 0 - 1800 | 10 | Display auto-off delay |
| Backup Reserve Level | % | 5 - 100 | 5 | Reserve SoC for backup mode |

---

## Notes

- Standard Mode polls over HTTP (~30s) and also receives MQTT push data for faster updates
- App-authenticated (WSS) connections receive the same MQTT push; the ~2-3s protobuf Enhanced Mode is exclusive to PowerOcean
- All sensors, switches, and numbers work regardless of connection type
- Delta devices with R331 serial numbers use a different command protocol. The switches use a separate R331 command table. The number commands use the R351 form and are not confirmed on an R331. If you own an R331, a diagnostics download and a note on what a number change did would help

---

## RIVER 2 Max

The RIVER 2 Max (`R611`) sends the Delta 2 messages, so it is read through the same parser as the Delta 2 Max. It was added from one owner's Enhanced Mode recording and is read-only: 13 sensors, no binary sensors, switches or numbers. Standard Mode has not been tried on it.

Sensors, with the reading each one was checked against in the recording:

- SoC: 97, 95 and 100 %, as in the app
- Input Total, Output Total: 0 and about 67 W on battery, about 68 W each through the unit, in line with the AC power
- AC Input: 710 W on AC charge (the app: about 700 W), about 67 W through the unit (the app: about 60 W)
- AC Output: about 67 W through the unit (the app: about 60 W)
- Type-C 1: 17 W with a power bank plugged in, as in the app
- USB 1: 11, 10 and 11 W with a power bank on each of the three USB-A ports in turn (the app: 11, 10 and 11 W). All three ports reported through this one reading. With two loads in two ports it read 20, 17 and 17 W, and with loads in all three 29 W, the sum each time and the same as the app
- AC Input Voltage, AC Output Voltage, AC Output Frequency: 117 to 121 V and 60 Hz, a North American mains. These were not compared with the app
- AC Input Energy, AC Output Energy: integrated by the integration from the AC power, not sent by the unit
- Remaining Time: the unit's runtime estimate, shown only while the unit runs from its battery (286 min, the app: 4 h 40 min). Full on AC, the unit sent 4092 min in one recording and 5999 min (99 h 59 min) in another, while the app and the unit's screen show 99 h 59 min. So the sensor stays empty whenever power comes in. It also stays empty while charging below 100 %: the app then shows a time to full of 5 min that does not count down, the same figure the unit sends

Left out until a recording backs them: battery voltage (the unit sends a whole number of 25 or 26 where the Delta 2 Max sends millivolts), the charge state, the USB 2 and QC USB readings (they stayed at 0 W with a load on each USB-A port) and the 12 V power, the solar input, and every switch and number. The unit pushes about every 1.5 seconds in the recording. The energy counters are integrated from the AC power, so they are approximate. If the USB-C reading drops out in the app once the unit reaches 100 %, the unit itself reports 0 W at that point.

## Overview

Battery SoC/SoH · All input/output power, temperatures, voltages · **Expansion battery packs** (up to 2, disabled by default) · **Switches:** AC, DC, 12V output, beeper, X-Boost, AC auto restart, backup reserve · **Numbers:** AC charge speed (200-2400 W), max/min SoC, standby timeout, screen brightness/timeout, 12V port timeout, backup reserve level · Real-time MQTT push for faster-than-polling updates.
