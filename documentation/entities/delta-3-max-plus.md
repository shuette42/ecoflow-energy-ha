# Delta 3 Max Plus - Entity Reference

Full list of all entities created for Delta 3 devices. The entity set is shared
across the generation: Delta 3 Max Plus (`D3M1`), DELTA 3 Max (`D3N1`), DELTA 3 Classic (`P321`, `P322`), DELTA 3 Plus (`P351`) and base DELTA 3 (`P231`). The RIVER 3 (`R655`, `R653`), RIVER 3 Plus (`R631`) and RIVER 3 Plus Wireless (`R635`) send the same frames and are read-only, with 33 sensors, 1 binary sensor and no controls. The DELTA 3 Ultra Plus (`D511`) is read-only with 42 sensors, 4 binary sensors and no controls.

**Totals:** 47 sensors, 7 switches, 4 numbers, 5 selects. Units whose serial
starts with `D3M` add the port priority set: 3 switches, 3 numbers and 1 binary
sensor. A base DELTA 3 (`P231`) and a DELTA 3 Plus (`P351`) add the USB output switch in Enhanced Mode.

> Entities marked with *diagnostic* appear in the diagnostics section of the device page.

> **Other Delta 3 models:** only the Delta 3 Max Plus has been checked against real hardware end to end. A base DELTA 3 (`P231`) was confirmed to push the same three frames and to decode through the same field map, but a smaller unit has fewer ports, so port entities it does not have stay empty. The DELTA 3 Plus (`P351`) was added from an owner's capture: it sends the same three frames and the readings check each other, with the pack voltage matching the cell voltages behind it and the charge left matching the reported percentage. The DELTA 3 Max (`D3N1`) is recognized on the strength of the product family it belongs to rather than a capture, so a confirmation from an owner is welcome. Neither gets the port priority controls, because the EcoFlow app offers that menu only on serials starting `D3M` or `D51`. Raw quota diagnostics are available to help extend the mapping. The RIVER 3 (`R655`) sends the same frames as well. It is read-only, with 33 sensors, an AC Output binary sensor in place of the AC Output switch, and no controls. The sensors include Solar Input 1 and Solar Energy, though only a RIVER 3 has been seen with a solar panel so far. A RIVER 3 with serial `R653` was added from an owner's diagnostics download: it sends the same frames, reports the same 6-cell 12,800 mAh pack and gets exactly the RIVER 3 entity set, but the kept frames only caught idle moments at 98 to 100 %, so AC, USB and solar load readings and the AC output on state have not been seen on an `R653` yet. The RIVER 3 Plus (`R631`) was added from an owner's diagnostics download, not by analogy. It sends the same frames, and the readings match what the owner saw: the AC input passed through to a refrigerator, a phone on USB-C and the battery at 64 %. It gets exactly the RIVER 3 set. The RIVER 3 Plus Wireless (`R635`) was added from an owner's diagnostics download taken while the unit was charging from AC. It sends the same frames and gets exactly the RIVER 3 entity set. Solar input, USB-C and USB-A power, charge state, remaining times and the AC output state have not been seen on an R635 yet, because they were not in the short recording. That recording also contained no wireless-specific readings.

> **DELTA 3 Ultra Plus (`D511`):** added from an owner's diagnostics download and read-only in Enhanced Mode; Standard Mode has not been tried on this model. It sends the same three frames and the readings check each other. It has the battery level, total input and output power, AC input power, AC 2 output power, the maximum charge and minimum discharge levels, the remaining charge time and discharge time, the charge state, the power of the USB-A port and the three USB-C ports, the position of the AC charging speed switch (Fast or Adjust), the charging power set for Adjust, the battery pack readings and four energy sensors. Port priority shows read-only: whether it is in effect, which outlets are set as non-essential (AC 1, AC 2, DC) and the cutoff level of AC 1 and DC. AC 2 output power, port priority, the remaining charge time, the charging speed switch and the Adjust power were compared on one unit and matched; so were the discharge time (855 minutes against 14 h 15 min in the app) and the charge state while charging and discharging. The four USB ports were loaded one at a time and each reading closed on the output total, with the position of each port taken from the owner's Bluetooth readings of one run on one unit: USB QC 1 is the USB-A port, Type-C 1 the left port, Type-C 2 the centre left and Type-C 3 the centre right. The charge state while idle has not been compared with the app on this model. The discharge time is current only while Charge/Discharge State reads discharging: after the unit goes idle the last discharge value can stay displayed. Apart from the AC input power, which matched, the other readings have not been compared either. Port priority cannot be changed here on this model. The charging speed switch and its power, the two charge levels, the non-essential outlets and the cutoff levels arrive in answers to a full read. The integration asks for one when it connects and about every five minutes after that, so a change made on the unit or in the app can take about five minutes to show. The remaining charge time is renewed the same way. After a restart or a lost connection, the switch position, the Adjust power, the remaining charge time and the discharge time show unknown until the unit reports them again. The discharge time is taken only from the regular reports, so after a restart it can take up to about two minutes to show. A USB load that is unplugged can show for up to about five minutes, until the next full read reports 0 W. A loaded port can also read 0 W for a short time after a full read, until the next regular report carries its power again. The AC charging power set for Adjust applies only while the switch stands on Adjust; on Fast the unit charges faster than that value. Left out for now: AC 1 output power, which only read zero. The AC 2 cutoff level, which the app hides while AC 2 is essential. The second USB-A power, because the unit has one USB-A port and the value reads 0 W in every full read. Solar, which only read zero. 12 V and Anderson power, which only read zero. All controls, because the recording shows no command that changes a setting.

---

## Sensors - Battery

| Entity | Unit | Description |
|:---|:---:|:---|
| SoC | % | State of charge (shown in device header) |
| Charge/Discharge State | - | `idle`, `charging` or `discharging` |
| Charge Time Remaining | min | Only while charging, otherwise unknown |
| Discharge Time Remaining | min | While discharging or idle, otherwise unknown. On the DELTA 3 Ultra Plus it is current only while Charge/Discharge State reads discharging: after the unit goes idle the last value can stay displayed |
| Max Charge SoC | % | Current charge limit (diagnostic, mirrors the number) |
| Min Discharge SoC | % | Current discharge limit (diagnostic, mirrors the number) |
| AC Charge Power Limit | W | The charge speed set in the EcoFlow app, 200 W to 2400 W (diagnostic, EcoFlow account sign-in only) |
| AC Charging Speed Switch | - | DELTA 3 Ultra Plus only: the position of the switch on the unit, Fast or Adjust (EcoFlow account sign-in only) |
| AC Charging Power (Adjust Setting) | W | DELTA 3 Ultra Plus only: the charging power that applies while the switch stands on Adjust (diagnostic, EcoFlow account sign-in only) |

## Sensors - Power

| Entity | Unit | Description |
|:---|:---:|:---|
| Input Total | W | Sum of all inputs |
| Output Total | W | Sum of all outputs |
| AC Input | W | AC charging power |
| Solar Input 1 | W | Solar / DC input 1 |
| Solar Input 2 | W | Solar / DC input 2 |
| AC Output 1 | W | First AC outlet group |
| AC Output 2 | W | Second AC outlet group |
| 12V Output | W | 12 V DC output |
| Anderson Output | W | Anderson port output |
| Type-C 1 / Type-C 2 / Type-C 3 | W | USB-C ports |
| USB QC 1 / USB QC 2 | W | USB Quick Charge ports |

## Sensors - Energy Dashboard

Integrated from the live power telemetry (the device exposes no native energy counters), so these accumulate over time and can be added to the Home Assistant Energy Dashboard.

| Entity | Unit | Description |
|:---|:---:|:---|
| Solar Energy | kWh | Cumulative solar input 1 |
| Solar 2 Energy | kWh | Cumulative solar input 2 |
| AC Input Energy | kWh | Cumulative AC charging |
| Output Energy | kWh | Cumulative total output (AC + DC + USB) |

---

## Sensors - Battery Health (Enhanced Mode only)

These come from the battery management system, which reports them only over the
live telemetry connection. With developer keys the polled data carries no
battery health at all, so these entities stay empty in Standard Mode.

The two lifetime energy counters are read from the battery rather than
calculated from power over time, so they carry the device's own history and can
be used in the Energy Dashboard without accumulating drift.

| Entity | Unit | Description | Default |
|:---|:---:|:---|:---:|
| Battery SoH | % | State of health | enabled |
| Battery Cycles | - | Charge cycles counted by the battery | enabled |
| Battery Lifetime Charge Energy | kWh | Energy charged over the battery's life | enabled |
| Battery Lifetime Discharge Energy | kWh | Energy discharged over the battery's life | enabled |
| Battery Voltage | V | Pack voltage | enabled |
| Battery Current | A | Pack current, negative while discharging | enabled |
| Battery Temp | °C | Pack temperature | enabled |
| Battery Max/Min Cell Temp | °C | Warmest and coldest cell | disabled |
| Battery Max/Min MOSFET Temp | °C | MOSFET temperatures | disabled |
| Battery Max/Min Cell Voltage | mV | Highest and lowest cell voltage | disabled |
| Battery Cell Voltage Spread | mV | Difference between the two, a balance indicator | disabled |
| Battery Remaining/Full/Design Capacity | mAh | Capacity values | disabled |
| Battery Cell Count | - | Cells in series | disabled |
| Battery Real Health | % | Health before the display rounding | disabled |
| Battery Calendar Health | % | Ageing attributed to time | disabled |
| Battery Cycle Health | % | Ageing attributed to use | disabled |
| Battery Error Code | - | Aggregated BMS error code | disabled |

> Environment temperature is not exposed. The hardware reports the "no sensor
> fitted" placeholder for it, which would show as -127 °C.

---

## Switches

| Entity | Description |
|:---|:---|
| AC Output | First AC outlet group on/off |
| AC Output 2 | Second AC outlet group on/off |
| 12V Output | 12 V DC output on/off |
| Backup Reserve | Enable the backup reserve function |
| X-Boost | X-Boost for high-power appliances |
| Beeper | Device buzzer |
| Bypass Output Disabled | Block pass-through output while charging from AC |
| AC 1 non-essential | Mark the first AC outlet group as non-essential |
| AC 2 non-essential | Mark the second AC outlet group as non-essential |
| DC non-essential | Mark the DC output as non-essential |
| USB output | All USB-A and USB-C ports on/off. Base DELTA 3 (`P231`) and DELTA 3 Plus (`P351`) only, Enhanced Mode only. The state is read back from the port status the device reports |

---

## Numbers

| Entity | Unit | Range | Step | Description |
|:---|:---:|:---:|:---:|:---|
| Backup Reserve Level | % | Min Discharge SoC + 5 to Max Charge SoC; 5 - 100 until both are reported | 1 | Reserve SoC kept for backup. The device keeps it at least 5 % above Min Discharge SoC, and raises it when Min Discharge SoC moves up (measured on a base DELTA 3) |
| Max Charge SoC | % | 50 - 100 | 1 | Stop charging at this level |
| Min Discharge SoC | % | 0 - 30 | 1 | Stop discharging at this level |
| AC Charge Power | W | 200 - 2400 | 100 | How fast to charge from the grid, the same setting as the charge speed slider in the EcoFlow app. Enhanced Mode only |
| AC 1 cutoff level | % | dynamic | 1 | Battery level at which a non-essential AC 1 stops being powered |
| AC 2 cutoff level | % | dynamic | 1 | Battery level at which a non-essential AC 2 stops being powered |
| DC cutoff level | % | dynamic | 1 | Battery level at which a non-essential DC output stops being powered |

---

## Selects

| Entity | Options | Description |
|:---|:---|:---|
| Screen Timeout | 10 s, 30 s, 1 min, 5 min, 30 min, Never | How long the display stays lit after the last interaction. The same setting as "LCD screen timeout" under automatic shutdown in the EcoFlow app. Enhanced Mode only |
| Device Idle Shutdown | 30 min, 1 h, 2 h, 4 h, 6 h, 12 h, 24 h, Never | Powers the whole unit down after this long with no load connected and no activity. Enhanced Mode only |
| AC 1 Idle Shutdown | same | Switches off AC outlet 1 under the same condition. Enhanced Mode only |
| AC 2 Idle Shutdown | same | Switches off AC outlet 2 under the same condition. Enhanced Mode only |
| 12 V Idle Shutdown | same | Switches off the 12 V DC group under the same condition. Enhanced Mode only |

These five are the EcoFlow app's whole "automatic shutdown" page. **Never means
it never switches off**, on all of them - it is the last option in each list,
with the shortest span first.

### The screen

**There is no way to switch the display off.** The device has no such command,
and the EcoFlow app has no such control either - the shortest timeout is as
close as it gets. Turning the brightness down to zero does not do it: that is a
backlight level and the panel stays lit at the bottom of the range.

### The four idle shutdowns

They are **idle** shutdowns rather than timers: the device only switches an
output off when it detects no load connected and no activity for the configured
span. Something that keeps drawing power keeps its output alive.

Worth knowing before automating them: a load the device does not detect as one -
a trickle charger, or a standby draw below its threshold - looks like nothing
connected, and the output goes away. That is how the device behaves in the app
too, not something this integration adds.

---

## Port priority

Available on units whose serial starts with `D3M`, matching where the EcoFlow
app offers the setting. It needs EcoFlow account sign-in: the device reports
these values on the live connection only.

Each output port is either essential or non-essential. Non-essential ports stop
being powered once the battery falls to their own cutoff level, which leaves
more runtime for the essential ones. The switch is on when a port is
non-essential, which is the wording the wire uses.

The feature only engages when the unit runs on battery or solar with no AC or
grid input and no smart generator or microinverter connected. The **Port
Priority Active** binary sensor reports whether it is currently in effect, so on
a grid-connected unit it stays off - the settings still apply, they are simply
not in play yet.

That sensor turns on as soon as the AC input drops, not when a port is actually
switched off, and the device reports the change within about a second. It is
therefore usable as a fast mains-failure trigger for automations, independently
of whether any port ever reaches its cutoff.

The cutoff range is not fixed. The device derives it from the battery's own
charge and discharge limits, and so does this integration: the lower end is the
discharge limit (capped at 30) plus 5, the upper end is the charge limit (at
least 50) minus 5. With the limits at their defaults of 0 and 100 that gives a
range of 5 % to 95 %, which is what the app's own slider allows even though its
scale is drawn from 0 to 100.

Changing either half of a port's setting sends both, because the device treats
them as one value. The other two ports are never touched by a write. The half
you did not change is taken from what the device last reported, so right after
a restart - before the first status frame arrives - a change is refused with a
note to try again in a moment. Guessing the other half there would overwrite a
setting made in the app.

---

## Notes

- **Standard Mode (~30 s)** delivers all sensors and controls except AC Charge Power. Commands go through the official HTTP endpoint.
- **AC Charge Power needs EcoFlow account sign-in.** The device reports it only on the live connection, never in the polled data, so with developer keys there would be nothing to read the setting back from.
- **Setting a charge power switches the device to the app's custom charging mode**, exactly as moving the slider in the app does. The device treats the wattage and the charging mode as one setting and ignores a change to either on its own, so both always travel together. Switching back to Battery optimised or Silent is done in the app: those modes report themselves only when they change, which is too rarely for an entity to show the truth.
- **Enhanced Mode (~2 s)** delivers the same sensors with the same entity IDs, so switching modes keeps history and dashboards intact. Switches and numbers work here as well: commands travel on the live device connection instead of the HTTP endpoint, and the device confirms each one.
- Energy Dashboard sensors (solar, solar 2, AC input, total output) are integrated from the live power telemetry, since the device exposes no native energy counters. Values accumulate over time and start at 0 on a fresh install.
- The remaining charge time is only reported while the battery is charging. The remaining discharge time is reported while it is discharging or idle. The device keeps both values populated at all times and parks the one not in use on a placeholder, which would otherwise show a runtime of several hundred hours. While discharging, the discharge time is the runtime estimate the app shows. The long estimate shown while idle has not been compared with the app on every model. On the DELTA 3 Ultra Plus the discharge time is current only while the unit discharges. After the unit goes idle, the last discharge value can stay displayed.

## Overview

Battery SoC and its precise reading · input and output power per port · solar input on both strings · AC input and output · temperatures, voltages and cycle count · four energy counters (solar 1 and 2, AC in, output).

**Switches and numbers:** AC and DC output, X-Boost, beeper, backup reserve and its level, charge and discharge limits. In Enhanced Mode also AC charge power. `D3M` serials add port priority for three ports, each with its own cutoff, and a binary sensor reporting which port is currently served.

**Enhanced Mode only:** the screen timeout, the four idle shutdowns (AC, DC, car and unit), the AC charge power and the port priority cutoffs. These settings never appear in the polled data, so they need the EcoFlow account sign-in. Everything else works in both modes.
