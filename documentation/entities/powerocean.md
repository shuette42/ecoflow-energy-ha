# PowerOcean - Entity Reference

Full list of all entities created for PowerOcean devices.

**Serial prefixes:** `HJ31`, `HJ32`, `HJ35`, `HJ36`, `HJ37` (standard) · `J32B`, `J327`, `J329`, `J32D`, `J32E` (European variants) · `R371`, `R372`, `R373`, `R374`, `HJ3C` (PowerOcean Plus) · `HC31` (PowerOcean DC Fit, recorded in Enhanced Mode, Standard Mode untested). All share the entity set below. The HC31 may leave some grid and phase entities empty until an owner confirms what it reports.

A Local (Modbus/TCP) entry for a three-phase PowerOcean creates only these shared sensors: Solar Power, Home Power, Grid Power, Battery Power, Battery Charge Power, Battery Discharge Power, Grid Import Power, Grid Export Power, Battery SOC, Battery Charge Energy, Battery Discharge Energy, Grid Frequency, Battery Packs Online (EMS), MPPT String 1 and 2 Voltage and Current, Feed Power Limit, EMS Backup Ratio and Total Battery Capacity. It has no shared binary sensors, numbers or switches. The sections marked Local Modbus Only below come on top. The serial prefix does not decide whether Local works: the inverter reports its own model, and only the three-phase PowerOcean is accepted.

> **Note:** The European variants (`J327`, `J32D`, `J32E`) and the PowerOcean Plus units (`R371`, `R372`, `R373`, `R374`, `HJ3C`) are currently not exposed through the EcoFlow Developer API and therefore require Enhanced Mode. In Standard Mode these devices report error 1006 and all entities stay unavailable. Single-phase variants (`J327`, `J329`, `J32E`) report only the phases that are physically present; the remaining phase entities stay empty. Whether `J32B` and `J329` can be linked to an API key has not been tested, so Standard Mode is unproven for those prefixes.

> **The heating rod readings are optional and work in Standard and Enhanced
> Mode, not on a Local entry.** They belong to the PowerGlow accessory, so they
> are only created once your system actually reports a heating rod. A
> PowerOcean without one gets no heating rod entities. They are enabled by
> default since 1.25.0; one you had disabled before stays disabled.
> The power split by source (from PV, Battery and Grid) and the tank volume
> arrive on the real-time stream only, so they exist in Enhanced Mode.
> In Standard Mode they come from the API quota. With EcoFlow
> account sign-in they arrive on the PowerOcean's real-time stream instead, in
> one report roughly every seventeen seconds, so a PowerGlow attached to a unit
> that only works in Enhanced Mode (`J327`, `J32D`, `J32E`, and the PowerOcean
> Plus prefixes) should be readable as well - those units run the same parser,
> though no capture from one with a heating rod exists yet. A rod that is off reports 0 W rather than
> nothing, so an idle reading is a real one. If you ran an earlier 1.16.0 beta,
> the four entities were created on every PowerOcean; leftover ones are removed
> automatically as soon as your system reports data without a heating rod,
> unless you had enabled them, in which case they are kept along with their
> history.
>
> Heating Rod Power and its three shares (from PV, Battery and Grid) update
> their `last_reported` time on every report that carries them, even when the
> value stays the same. This adds no rows to the recorder history. In our
> recordings the rod sends Heating Rod Power only when it changes, so its
> `last_reported` time goes stale while the rod is off. The rod sends the three
> shares about every five seconds. For the three shares an automation can therefore tell a
> fresh 0 W from missing data: while the rod is known to be off, a share report
> without any power reads 0 W for all three shares, also right after a restart.

> **The wallbox readings are optional and need Enhanced Mode.** They belong to
> a PowerPulse 1 wallbox coupled to your PowerOcean, so they are only created once
> your system actually reports a charging session. A PowerOcean without a
> wallbox gets no wallbox entities. Coupled to a PowerOcean the wallbox reports
> its session through the PowerOcean rather than on its own, and that message
> does not reach the Developer API, so it needs the EcoFlow account sign-in. All
> five readings describe the **current charging session** and reset when the next
> one starts, so the session energy restarts at 0 each time. It is a
> `total_increasing` sensor, so Home Assistant books each restart as a new
> cycle. A PowerPulse 1 also gets four controls and two buttons, see
> [Wallbox Controls](#wallbox-controls-powerpulse-1-enhanced-mode).
>
> **The PowerPulse 2 is a device of its own** and is not listed here. It
> reports straight from the box on its own channel and needs no PowerOcean
> at all - see [PowerPulse 2](powerpulse-2.md).

> **The schedule readings are optional and need Enhanced Mode.** A PowerOcean
> only has a schedule if you created one yourself in the EcoFlow app, and most
> systems never do, so having no schedule entities at all is the normal case
> and not a fault. Four entities appear for each schedule your system reports:
> a switch that turns it on and off, its power, the time of day it runs
> and whether it is running right now. This holds for both kinds of schedule
> the app offers, the charge schedule and the feed-to-grid schedule, each
> with its own entities. Every change is confirmed against the list the
> PowerOcean sends back, so the switch shows what the device did and not
> merely what was asked of it. The list travels on the PowerOcean's real-time
> stream, which is why these entities need the EcoFlow account sign-in.
>
> **Creating and deleting a schedule stays in the EcoFlow app.** Home Assistant
> can operate a schedule you made there, not invent one: without a way to
> create, a delete from Home Assistant would be a one-way door. Delete one in
> the app and its entities go back to unknown rather than staying on their last
> value, and a write against it is refused with a message saying the schedule
> is gone.
>
> The number in a schedule's name comes from the PowerOcean, not from Home
> Assistant. A schedule created after a delete can therefore take the freed
> number. An owner who deleted Schedule 1 in the app and made a new one saw the
> new one appear as Schedule 1.
>
> Where the settings live in the app: **Settings > Automation > Schedule
> charging and discharging**. Peak shaving sits on the same page and is a
> different function; it limits what you draw from the grid and creates no
> schedule.

> **PowerOcean Plus** units report more of the same entity set than a standard PowerOcean: per-phase reactive power (var) and apparent power (VA), plus MPPT strings 3 and 4. Those entities are disabled by default, so enable the ones you need after adding a Plus device.

**Totals:** an account entry (Standard or Enhanced Mode) has 334 sensors (the eight PowerHeat sensors in Enhanced Mode only) and 69 binary sensors, and in Enhanced Mode also 69 numbers, 67 switches and 3 selects. A Standard Mode entry has no numbers, switches or selects. These are the most a system can show: schedule entities exist only for the slots your PowerOcean reports, and EMS LED Brightness as a number only on an `HJ31` in Enhanced Mode. A Local (Modbus/TCP) entry has 31 sensors (20 of the sensors below plus the 11 in the Local-only section), 4 binary sensors, 3 numbers, 1 select and 1 switch.

> Entities marked with *disabled* are available but hidden by default. Enable them in **Settings > Devices > EcoFlow PowerOcean > Entities** (click the filter icon and show disabled entities).

---

## Sensors - Core Power

| Entity | Unit | Description |
|:---|:---:|:---|
| Solar Power | W | Total solar input |
| Home Power | W | Total home consumption |
| Grid Power | W | Net grid power (positive = import, negative = export) |
| Battery Power | W | Net battery power (positive = charge, negative = discharge) |
| Battery Charge Power | W | Battery charging power (always >= 0) |
| Battery Discharge Power | W | Battery discharging power (always >= 0) |
| Grid Import Power | W | Power drawn from grid (always >= 0) |
| Grid Export Power | W | Power fed to grid (always >= 0) |

## Sensors - Battery

| Entity | Unit | Description |
|:---|:---:|:---|
| Battery SOC | % | State of charge (shown in device header) |
| Battery SOH | % | State of health |
| Battery Cycles | - | Charge cycle count (total increasing) |
| Battery Remaining Capacity | Wh | Remaining energy across all packs |

## Sensors - Energy Dashboard

These sensors are pre-configured for the HA Energy Dashboard (`total_increasing`, kWh).

| Entity | Dashboard Section |
|:---|:---|
| Solar Energy | Solar production |
| Home Energy | Home consumption |
| Grid Import Energy | Grid consumption |
| Grid Export Energy | Return to grid |
| Battery Charge Energy | Battery systems (charge) |
| Battery Discharge Energy | Battery systems (discharge) |

> **Tip:** Select "Two sensors" for battery power in the Energy Dashboard for higher accuracy.

## Sensors - Battery Diagnostics (disabled)

| Entity | Unit | Description |
|:---|:---:|:---|
| Battery Voltage | V | Pack voltage |
| Battery Current | A | Pack current |
| Battery Max Cell Temp | C | Highest cell temperature |
| Battery Min Cell Temp | C | Lowest cell temperature |
| Battery Environment Temp | C | Ambient temperature |
| Battery Max MOSFET Temp | C | Highest MOSFET temperature |
| Battery Cell Max Voltage | mV | Highest cell voltage |
| Battery Cell Min Voltage | mV | Lowest cell voltage |
| Battery Real SOC | % | Internal SOC (before calibration) |
| Battery Real SOH | % | Internal SOH (before calibration) |
| Battery Min SOC Limit | % | Configured minimum discharge limit |
| Battery Max SOC Limit | % | Configured maximum charge limit |

## Sensors - Grid (3-Phase)

| Entity | Unit | Category | Default |
|:---|:---:|:---:|:---:|
| Grid Phase A/B/C Voltage | V | diagnostic | enabled |
| Grid Phase A/B/C Active Power | W | diagnostic | enabled |
| Grid Phase A/B/C Current | A | diagnostic | enabled |
| Grid Phase A/B/C Reactive Power | var | diagnostic | disabled |
| Grid Phase A/B/C Apparent Power | VA | diagnostic | disabled |
| Grid Frequency | Hz | diagnostic | enabled |

## Sensors - MPPT (Solar Strings)

| Entity | Unit | Category |
|:---|:---:|:---:|
| MPPT String 1 Power | W | diagnostic |
| MPPT String 1 Voltage | V | diagnostic |
| MPPT String 1 Current | A | diagnostic |
| MPPT String 2 Power | W | diagnostic |
| MPPT String 2 Voltage | V | diagnostic |
| MPPT String 2 Current | A | diagnostic |
| MPPT String 3 Power | W | diagnostic (disabled) |
| MPPT String 3 Voltage | V | diagnostic (disabled) |
| MPPT String 3 Current | A | diagnostic (disabled) |
| MPPT String 4 Power | W | diagnostic (disabled) |
| MPPT String 4 Voltage | V | diagnostic (disabled) |
| MPPT String 4 Current | A | diagnostic (disabled) |

> **MPPT String 3 and 4** only carry data on PowerOcean Plus units (`R371`, `R372`, `R373`, `R374`, `HJ3C`), which have more than two PV inputs. They are disabled by default because ordinary PowerOcean units report two strings and would leave these entities empty.
| PV Inverter Power | W | diagnostic (disabled) |

## Sensors - EMS / System (diagnostic)

| Entity | Description | Default |
|:---|:---|:---:|
| EMS Feed Mode | Current feed-in mode | enabled |
| EMS Work Mode | Current operating mode | enabled |
| Grid Status | Explicit EMS connection state: `ok` (shown as On-grid) when the grid is connected, `not_detected` (shown as Off-grid) when the system runs off-grid; unknown codes remain unknown | enabled |
| Battery Charge/Discharge State | Current battery direction | enabled |
| PCS Running State | Inverter running state | disabled |
| Power Factor | Grid power factor | disabled |
| Feed Power Limit | Max feed-in power. The effective limit the system applies after its own safety rules, also read in Local (Modbus/TCP) mode | disabled |
| Feed Ratio | Feed-in ratio | disabled |
| EMS Charge Upper Limit | Configured max charge SOC | disabled |
| EMS Discharge Lower Limit | Configured min discharge SOC | disabled |
| EMS Keep SoC | Keep-alive SoC target | disabled |
| EMS Backup Ratio | Backup reserve ratio | disabled |
| MPPT 1/2 Fault Code | A raw code from the device, passed through unchanged. EcoFlow publishes no meaning for the values, so nothing here translates them, and "fault" is their field name rather than a verdict. An owner tracing one unit found the code following sunrise and sunset with no alert in the EcoFlow app, which points at a producing / not producing state rather than an error. Read it as unlabelled: for automations the power reading of the string itself is the better signal. | disabled |
| PCS AC/DC Error Code | Inverter error codes | disabled |
| PCS AC Warning Code | Inverter warnings | disabled |
| WiFi/Ethernet/4G Status | Connectivity status | disabled |
| EMS LED Brightness | LED brightness setting, in percent. Standard Mode reads it from the cloud, Enhanced Mode from the PowerOcean's own report | disabled |
| EMS Work State | Internal work state | disabled |
| Total Battery Capacity | System battery capacity | disabled |
| PCS Max Output/Input Power | Inverter power limits | disabled |
| Battery Max Charge/Discharge Power | Battery power limits | disabled |
| Battery Packs Online | Number of packs currently reporting | disabled |
| Battery Packs Online (EMS) | Pack count as reported by the EMS | disabled |
| Heating Rod Power | Power drawn by an attached PowerGlow heating rod, in watts. Reported through the PowerOcean itself, so no separate device is needed. Only created on systems that report a heating rod (see note above). | enabled |
| Heating Rod Water Temperature | Current water temperature at the heating rod, in whole degrees. | enabled |
| Heating Rod Target Power | The power limit configured for the heating rod, in watts. | enabled |
| Heating Rod Target Temperature | The water temperature the heating rod is set to reach. | enabled |
| Heating Rod Power from PV | The part of the heating rod's power that comes from solar, in watts. Enhanced Mode only. | enabled |
| Heating Rod Power from Battery | The part of the heating rod's power that comes from the battery, in watts. Enhanced Mode only. | enabled |
| Heating Rod Power from Grid | The part of the heating rod's power that comes from the grid, in watts. Enhanced Mode only. A share the rod leaves out while it reports its total counts as 0 W. | enabled |
| Heating Rod Tank Volume | The water tank size set for the heating rod in the EcoFlow app, in liters. Enhanced Mode only. | enabled |
| EMS Max Internal Temp | Highest of the internal temperature probes | enabled |
| MPPT 1/2 Warning Code | MPPT warnings, separate from the fault codes. Unlabelled in the same way, and only reported on the real-time connection. | disabled |
| AFCI Self-Test Result | Result of the arc-fault detector self-test | disabled |
| EMS Self-Check State | Result of the system self-check | disabled |
| System Heating State | Whether the system is heating itself | disabled |
| SoC Calibration State | Whether a battery calibration run is active | disabled |
| Parallel Mode | Parallel-operation topology reported by the unit | disabled |
| Battery Limit Reason | Why the system is limiting the battery | disabled |
| SG Ready State | Current SG Ready operating state | disabled |

---

## Sensors - PowerHeat Heat Pump (accessory, Enhanced Mode)

Created once a PowerOcean Plus reports a PowerHeat heat pump, in Enhanced Mode only. The readings travel on the PowerOcean's real-time stream, about once a second, and were confirmed on one PowerOcean Plus against the EcoFlow app, and an owner of a second PowerOcean Plus reports the temperature and power sensors working. They are diagnostic entities on the PowerOcean device and enabled by default. When no heat pump report arrives for two minutes, every reading turns unknown until the next report. There are no controls and no energy counter: for the heat pump's consumption, add Home Assistant's Integral helper on PowerHeat Power.

| Entity | Description | Default |
|---|---|---|
| PowerHeat Outdoor Temperature | Outdoor temperature measured by the heat pump, in °C. | enabled |
| PowerHeat Flow Temperature | Water temperature leaving the heat pump, in °C. | enabled |
| PowerHeat Return Temperature | Water temperature coming back to the heat pump, in °C. | enabled |
| PowerHeat Zone A Temperature | Current temperature of heating zone A, in °C. | enabled |
| PowerHeat Zone B Temperature | Current temperature of heating zone B, in °C. | enabled |
| PowerHeat Hot Water Temperature | Current hot water temperature, in °C. | enabled |
| PowerHeat Hot Water Target Temperature | The hot water temperature the heat pump is set to reach, in °C. | enabled |
| PowerHeat Power | Power of the heat pump, in watts. | enabled |

## Scheduled Charge Tasks (accessory, Enhanced Mode)

Created only for the schedules your system actually reports. The number in a schedule's name comes from the PowerOcean, so a name can run up to 32. See the note at the top.

| Entity | Type | Description | Default |
|:---|:---:|:---|:---:|
| Schedule 1 Enabled | Switch | Turns the schedule on and off. Reads back from the list the device sends, so it shows the state the PowerOcean actually holds | enabled |
| Schedule 1 Charge Power | Number | The maximum power the schedule uses, in watts | enabled |
| Schedule 1 Window | Sensor | The time of day the schedule runs, written as `20:00-20:30` | enabled |
| Schedule 1 Running | Binary sensor | Whether the schedule is running right now. Stays off while the schedule exists but its window has not opened yet | enabled |

Further schedules follow the same pattern: Schedule 2 Enabled, Schedule 2 Charge Power, and so on up to Schedule 32. The EcoFlow app itself lets you create six schedules, but the PowerOcean numbers them itself, so a name does not count from 1: numbers up to 18 have been seen on a PowerOcean Plus.

Charge Power takes the same range the app offers for the same setting. It moves in steps of 100 W, its minimum is 100 W for every online battery pack your system reports (200 W with two packs), and its maximum comes from the model: 10000 W on the three-phase 10 kW unit, 8000 W on the 8 kW one, 12000 W on the 12 kW one, 6000 W on the 6 kW and single-phase units, and 29900 W on a PowerOcean Plus. On a single-phase parallel pair the ceiling is multiplied by the number of linked inverters the pair reports through its per-inverter readings, so two J329 6 kW units are offered 12000 W. A value outside that range, or one that is not a multiple of 100, is refused rather than quietly rounded.

A schedule set in the app to run loads from the battery rather than to charge it keeps the same four entities, and its power is the discharge limit. Which direction a schedule has is set in the app and is not shown as an entity.

An owner tested these controls on a PowerOcean Plus (`R372`). The schedule was a whole-day charge schedule, created in the app at 3000 W and left switched off. Switching Schedule 1 Enabled on from Home Assistant started charging the battery from the grid at about 2.98 kW within about 10 seconds. Lowering Schedule 1 Charge Power to 1500 W brought the battery to about 1.45 kW within about 13 seconds. Switching the schedule off stopped the charge. Deleting the schedule in the app turned both entities unknown.

---

## Sensors - Parallel Pair, per Inverter (accessory, Enhanced Mode)

Two PowerOcean inverters running as a parallel pair appear as one device, and Solar Power, Battery Power and Battery SOC above show the whole system. The pair also reports each inverter's own share, and these sensors carry it. They are created once the pair has reported them, so a single PowerOcean never gets them.

| Entity | Unit | Description |
|:---|:---:|:---|
| Inverter 1 Solar Power | W | Solar input of the first inverter. Reads 0 on an inverter with no panels connected |
| Inverter 1 Battery Power | W | Battery power of the first inverter (positive = charge, negative = discharge) |
| Inverter 1 Battery SOC | % | Charge level of the batteries on the first inverter |
| Inverter 2 Solar Power | W | Same for the second inverter |
| Inverter 2 Battery Power | W | Same for the second inverter |
| Inverter 2 Battery SOC | % | Same for the second inverter |

The two inverters are numbered in the order of their serial numbers, so each keeps its number across restarts. Inverter 1 is the one whose serial sorts first; the serials are listed in the EcoFlow app.

There is no grid sensor per inverter. The grid figure the pair reports per inverter is the power flowing between the two inverters, not the connection to the grid, and Grid Power stays the sensor for that.

---

## Sensors - Local Modbus Only

These eleven sensors exist only in a Local (Modbus/TCP) entry. Standard Mode and Enhanced Mode never create them. The three energy counters are the device's own lifetime counters, read as the device reports them. System Battery Voltage, System Battery Current and System Battery Temp describe the whole battery system, not a single pack. System Battery Current is positive while the system charges and negative while it discharges, and System Battery Temp is the average over the battery packs.

| Entity | Unit | Category | Default |
|:---|:---:|:---:|:---:|
| Solar Lifetime Energy | kWh | - | enabled |
| Grid Import Lifetime Energy | kWh | - | enabled |
| Grid Export Lifetime Energy | kWh | - | enabled |
| Fault Count | - | diagnostic | enabled |
| System Battery Voltage | V | - | enabled |
| System Battery Current | A | - | enabled |
| System Battery Temp | °C | - | enabled |
| System Alerts | - | diagnostic | enabled |
| Active Fault Codes | - | diagnostic | enabled |
| Modbus Feed-in Mode | - | diagnostic | enabled |
| Modbus Feed-in Limit | W | diagnostic | enabled |

System Alerts lists the alerts the PowerOcean reports as codes separated by commas, in a fixed order and without spaces, for example `fan_failure,battery_overheating`. It shows `none` while no alert is active, and stays unknown until the PowerOcean has reported its alert state. The codes are system_shutdown, upgrade_shutdown, epo_triggered, low_power_mode, fan_failure, system_failure, battery_reverse_connection, battery_disconnected, auxiliary_power_failure, pcs_timeout, pcs_failure, igbt_self_test_failure, high_temperature_protection, battery_overheating, ntc_circuit_failure, system_reset, hardware_version_error, parallel_sync_error, low_temperature_protection, parallel_master_slave_conflict, parallel_slave_setting_error, parallel_inverter_error and parallel_meter_fault. An alert this integration does not know yet shows as `bit_` and its number. When so many alerts are active that the list would not fit in a Home Assistant state, the first ones are listed and the rest are counted at the end, for example `...,high_temperature_protection,+10`. Use it to send a notification when the state is not `none`.

Active Fault Codes lists the fault codes the PowerOcean reports, in decimal and separated by commas, for example `100,521`. It shows `none` while no fault is active. The `faults` attribute pairs each code with its name in your Home Assistant language, for example `{"code": 100, "name": "Power outage"}`, and the name is empty for a code without one. The names are translated into German, the other languages show the English names. They follow the list published by @MaxGrmm in EF-PowerOcean-TcpModbus and have not been checked against another source. The sensor stays unknown while the inverter has not answered the fault registers, which does not affect the other readings.

Modbus Feed-in Mode and Modbus Feed-in Limit show the grid feed-in setting stored on the Modbus side of the inverter, as listed in EcoFlow's published Modbus protocol. Both are read only, nothing is written. The mode is Limited (W), Unlimited or Limited (%). The limit shows a value only in Limited (W), where 0 W means no feed-in. In the other modes it is unknown, and also for a stored value above 65535 W, which no real limit reaches. This is not the feed-in limit set in the EcoFlow app: the inverter takes the app's value once when Modbus is first used, and after that the two are not kept in step. Feed Power Limit remains the limit the system actually applies. Measured on one three-phase PowerOcean, which reports Unlimited.

---

## Binary Sensors - Local Modbus Only

A Local (Modbus/TCP) entry also creates these three binary sensors. Standard Mode and Enhanced Mode never create them. All three come from the system status the PowerOcean reports over Modbus, so they work without the EcoFlow cloud and stay unknown until the PowerOcean has reported that status.

| Entity | Description | Category | Default |
|:---|:---|:---:|:---:|
| Off-Grid | On while the PowerOcean runs off-grid, off while it is connected to the grid. Not a diagnostic entity, so it is available for outage automations | - | enabled |
| System Abnormal | On while the PowerOcean reports its system status as abnormal, off while it reports normal | diagnostic | enabled |
| Battery Connection | On while the PowerOcean reports its battery management system as connected, off while it reports it as not connected | diagnostic | enabled |

---

## Controls - Local Modbus Only

A Local (Modbus/TCP) entry also creates these entities. Standard Mode and Enhanced Mode never create them.

| Entity | Type | Description | Default |
|:---|:---:|:---|:---:|
| Modbus Control | Switch | Takes control of the PowerOcean over Modbus. While it is on, the EcoFlow app is locked and does not accept changes. After you switch it off, the app stays locked for about a minute before the PowerOcean hands control back. The switch is always off after Home Assistant or the integration restarts, and it turns itself off when the PowerOcean stops answering the keep-alive messages | enabled |
| Backup Reserve | Number | The battery charge level kept in reserve, from 0 to 100 %. It works with Modbus Control off. Home Assistant shows the value the PowerOcean holds after the write, so a change the PowerOcean does not take leaves the old value in place and reports an error | enabled |
| Indicator Brightness | Number | The brightness of the PowerOcean's indicator light, from 0 to 100 %. Listed as a configuration entity. It works with Modbus Control off and confirms a change the same way as Backup Reserve | enabled |
| Battery Mode | Select | What the battery does: Automatic (the PowerOcean decides), Hold, Charge or Discharge. Needs Modbus Control on. Charge and Discharge use the power of Battery Power Setpoint. Hold means the battery neither charges nor discharges. It returns to Automatic when Modbus Control goes off and when the integration is unloaded. When Home Assistant stops, and whenever the heartbeat ends, the PowerOcean returns to Automatic by itself about a minute after the last heartbeat. Hold, and Charge and Discharge at 1000, 2500 and 5000 W, were measured on a single three-phase PowerOcean (HJ31, firmware V5.1.37.13). Other units are untested. Unknown while the PowerOcean has not reported its state. The attribute "Discharge blocked by backup reserve" is on while the battery charge is at or below Backup Reserve and a discharge is asked for | enabled |
| Battery Power Setpoint | Number | The battery power in W, positive to charge and negative to discharge, from -5000 to 5000 W. The box steps by 50 W, and any whole watt is taken. Values closer to zero than 50 W are refused. Needs Modbus Control on. Setting a value switches Battery Mode to Charge or Discharge, except in Automatic. Shows -1 W while Battery Mode is Hold. After a restart it starts from the value the PowerOcean holds when that is at least 50 W; otherwise Charge and Discharge use 500 W until a value is set | enabled |
| Modbus Control Active | Binary sensor | Whether the PowerOcean itself reports that Modbus Control is active. A diagnostic entity, unknown until the PowerOcean has reported it | enabled |

Backup Reserve and Indicator Brightness keep the value you wrote after Modbus Control ends. Switching Modbus Control off does not undo them. The sensor EMS Backup Ratio and the number Backup Reserve show the same device value.

The PowerOcean accepts one Modbus client at a time. While this integration holds that connection, another Modbus client, for example a second integration, cannot connect. Two integrations can share the device only when both use Home Assistant's shared Modbus connection and enter the same host string.

---

## Feed-to-Grid Schedules (accessory, Enhanced Mode)

Created only for the feed-to-grid schedules your system actually reports, numbered by the PowerOcean up to 32. These are the schedules the app calls "feed power to grid": a time of day during which the PowerOcean exports a set power from the battery to the grid. They are a separate list from the charge schedules above, numbered on their own, so Feed Schedule 3 and Schedule 3 are two different schedules. See the note at the top.

| Entity | Type | Description | Default |
|:---|:---:|:---|:---:|
| Feed Schedule 1 Enabled | Switch | Turns the feed-to-grid schedule on and off. Reads back from the list the device sends, so it shows the state the PowerOcean actually holds | enabled |
| Feed Schedule 1 Export Power | Number | The power the schedule exports to the grid, in watts | enabled |
| Feed Schedule 1 Window | Sensor | The time of day the schedule runs, written as `21:00-21:30`. A feed-to-grid schedule can have two windows, shown as `21:00-21:30, 22:00-23:00` | enabled |
| Feed Schedule 1 Running | Binary sensor | Whether the schedule is exporting right now. Stays off while the schedule exists but its window has not opened yet | enabled |

Further schedules follow the same pattern: Feed Schedule 2 Enabled, Feed Schedule 2 Export Power, and so on up to Feed Schedule 32.

Export Power moves in steps of 100 W from a minimum of 100 W. Its maximum is your system's own **Feed Power Limit** once the PowerOcean has reported it; until that reading arrives the slider shows 5000 W, and a write is refused rather than sent against an unknown limit. A value outside the range, or one that is not a multiple of 100, is refused rather than quietly rounded. To export nothing, switch the schedule off rather than setting the power to zero. One owner reports that the EcoFlow app accepts a power above the Feed Power Limit and that the PowerOcean then limits the output to that limit. Home Assistant accepts values only up to the Feed Power Limit. A schedule set higher in the app can be lowered from Home Assistant, but not set back.

The PowerOcean confirms a changed power or repeat setting with a fresh list right away. After a plain on or off it has not been seen to send one on its own, so the switch keeps the state it was set to until the next list arrives, and that list is the device's word. The days a schedule repeats on, or the single date it runs on, are set in the app and are not shown as an entity.

---

## Binary Sensors (diagnostic)

These come from the Enhanced Mode telemetry only. All are disabled by default,
because they say nothing while the system is healthy.

| Entity | Description | Default |
|:---|:---|:---:|
| AFCI Fault String 1 | Arc fault detected on solar string 1 | disabled |
| AFCI Fault String 2 | Arc fault detected on solar string 2 | disabled |
| Battery Line Disconnected | Battery line reported as disconnected | disabled |
| Battery Relay Fault | Battery relay failed to close | disabled |
| SG Ready Enabled | Whether SG Ready is switched on | disabled |

## Sensors - Battery Packs (up to 6x BP5000)

Each battery pack creates 24 sensors (7 core + 17 diagnostic). Pack 1 core sensors are enabled by default, all others are disabled.

**Core sensors per pack:**

| Entity | Unit | Description |
|:---|:---:|:---|
| Pack N SoC | % | State of charge |
| Pack N Power | W | Charge/discharge power |
| Pack N SoH | % | State of health |
| Pack N Cycles | - | Charge cycle count |
| Pack N Voltage | V | Pack voltage |
| Pack N Current | A | Pack current |
| Pack N Remaining Capacity | Wh | Remaining energy |

**Diagnostic sensors per pack (all disabled):**

| Entity | Unit |
|:---|:---:|
| Pack N Max/Min Cell Temp | C |
| Pack N Environment Temp | C |
| Pack N Calendar/Cycle SoH | % |
| Pack N Lifetime Charge/Discharge Energy | kWh |
| Pack N Max MOSFET / HV MOSFET / LV MOSFET Temp | C |
| Pack N Bus Voltage | V |
| Pack N PTC Heater Temp | C |
| Pack N Max/Min Cell Voltage | mV |
| Pack N Design/Full Capacity | mAh |
| Pack N Error Code | - |

> **Multi-pack users:** Enable additional pack sensors in the entity list. Each physical BP5000 pack maps to Pack 1, Pack 2, etc.

---

## Heating Rod Controls (accessory, Enhanced Mode)

Created once the PowerOcean reports a PowerGlow heating rod, and only with account sign-in. They are configuration entities on the PowerOcean device. Each change waits until the heating rod reports the new value back. If that report does not arrive within 20 seconds, Home Assistant shows an error and keeps the reported value. Switching from Off to Solar or Manual is two steps with 20 seconds each.

| Entity | Type | Description | Default |
|:---|:---:|:---|:---:|
| Heating Rod Target Power | Number | The heating power the rod is limited to, in watts. The upper end follows the rod: 9000 W on an `HF33`, 6000 W on an `HF32`, 3500 W on other models | enabled |
| Heating Rod Target Temperature | Number | The water temperature the rod heats to, from 10 to 80 °C | enabled |
| Heating Rod Mode | Select | Off, Solar or Manual. Switching from Off to Solar or Manual sets the mode first and then switches the rod on | enabled |

---

## Wallbox Controls (PowerPulse 1, Enhanced Mode)

Created once the PowerOcean reports the settings of a coupled PowerPulse 1, and only with account sign-in. They are not created for any other wallbox: a PowerPulse 2 has its own controls on its own device. Each change waits up to 20 seconds for the wallbox's next settings report to carry the new value. If that report does not arrive in time, Home Assistant shows an error and keeps the reported value.

| Entity | Type | Description | Default |
|:---|:---:|:---|:---:|
| Wallbox Charging Mode | Select | Fast charging or Solar Mode, as in the EcoFlow app | enabled |
| Wallbox Plug-and-Play | Switch | As in the EcoFlow app | enabled |
| Wallbox Continuous Charging | Switch | As in the EcoFlow app | enabled |
| Wallbox Block Battery Discharge | Switch | On means the home battery does not feed the car ("Disable battery discharge" in the app) | enabled |
| Wallbox Start Charging | Button | Starts a charging session, as in the EcoFlow app | enabled |
| Wallbox Stop Charging | Button | Ends the running charging session, as in the EcoFlow app | enabled |

The two buttons are created once the PowerOcean reports the wallbox's charging status. A press is sent only in a matching state: Start while Wallbox Charging Status reads Charging session ended or Vehicle connected, Stop while it reads Charging or Paused by Charger. In any other state Home Assistant shows an error and sends nothing. After a press Home Assistant waits up to 20 seconds for Wallbox Charging Status to follow (Charging or Paused by Charger after a start, Charging session ended or Unplugged after a stop) and shows an error if it does not. The buttons are not counted in the totals above.

---

## Sensors - PowerPulse Wallbox (accessory, Enhanced Mode)

Session readings are created once a coupled wallbox reports a charging session; the schedule sensor appears once it reports its schedule. See the note at the top. These are the PowerPulse 1; the PowerPulse 2 has [its own page](powerpulse-2.md).

| Entity | Description | Default |
|---|---|---|
| Wallbox Charging Power | Power currently going into the vehicle, in watts | enabled |
| Wallbox Session Energy | Energy delivered in the current charging session, in watt hours. Resets when the next session starts, so it is not a lifetime counter | enabled |
| Wallbox Session Duration | How long the current session has been running, in seconds | enabled |
| Wallbox Charging Status | Unplugged, vehicle connected, charging, paused by charger, paused by vehicle, charging session ended, or fault | enabled |
| Wallbox Vehicle | The vehicle the charger has recognized. Empty until a car is identified | enabled |
| Wallbox Charging Schedule | Number of enabled tasks. The `tasks` attribute lists each task's number, enabled state, current in A, time window, repeat (`daily`, `weekly`, or empty for any other kind), and weekdays (only for weekly, checked against one recording of a Monday and Thursday task). Repeat `once` is shown as empty until a recording shows it. Enhanced Mode only; appears once the wallbox has reported its schedule | enabled |

---

## Controls

| Entity | Type | Range / Options | Mode |
|:---|:---:|:---:|:---|
| Backup Reserve | Number | 0 - 100 % | Enhanced only |
| Solar Surplus Threshold | Number | 0 - 100 % | Enhanced only |
| EMS LED Brightness | Number | 10 - 100 % | Enhanced only, `HJ31` only |
| Work Mode | Select | Self-use / AI Schedule | Enhanced only |
| Heating Rod Target Power | Number | 0 - 9000 W (by model) | Enhanced only |
| Heating Rod Target Temperature | Number | 10 - 80 °C | Enhanced only |
| Heating Rod Mode | Select | Off / Solar / Manual | Enhanced only |

Backup Reserve and Solar Surplus Threshold are sent to the PowerOcean as one pair, so each write repeats the value of the other. If the unit has not reported the other value, the write is refused and nothing is sent. The message names the missing value and points to the EcoFlow app. Backup Reserve is refused for as long as the Solar Surplus Threshold is missing, and the Solar Surplus Threshold for as long as the Backup Reserve is missing. A PowerOcean Plus `R372` does not send the Solar Surplus Threshold in that message. In the two diagnostics downloads from one unit it arrives in another report field that moves in the same second as a change in the EcoFlow app, so the integration reads that field as the Solar Surplus Threshold when the unit sends no value the other way. Writing the pair from Home Assistant on that unit was tested on v1.26.1-beta.2: each value reached the unit in the same second and the other value stayed where it was.

EMS LED Brightness sets the brightness of the PowerOcean's LED, from 10 to 100 %, the range the EcoFlow app offers. It is a configuration entity and exists only on an `HJ31` in Enhanced Mode, the one model on which the app's write was recorded: the unit acknowledged it and reported the new level within a second. Writing it from Home Assistant has not been tried on any unit yet, so a note from an `HJ31` owner who uses it would settle it. Other models keep the EMS LED Brightness sensor only.

---

## Notes

- All power sensors show integers (no decimal places) for clean dashboard display
- Energy sensors show 2 decimal places (0.01 kWh resolution)
- Enhanced Mode (~3s updates) unlocks every control (69 numbers on an `HJ31`, 68 on every other model, 67 switches, 3 selects) and faster data
- Standard Mode (~30s polling) provides the sensors the Developer API reports. Some readings need Enhanced Mode, for example the schedules, the wallbox, the parallel pair and several diagnostics.
- Local (Modbus/TCP, three-phase only) refreshes every 2 seconds, needs no account, and creates the shared sensors and Local-only entities listed above.

## Overview

3-phase grid monitoring (voltage, current, power per phase) · MPPT per-string tracking (up to 4 strings, device-dependent) · **Multi-battery-pack support** (up to 6 BP5000 packs - per-pack SoC, power, SoH, cycles, temperatures, lifetime energy) · Battery diagnostics (cell temps & voltages, MOSFET temps) · EMS state, work mode, feed mode, grid status, power factor · System diagnostics (fault codes, connectivity status, capacity limits)

**PowerOcean Plus** (`R371`, `R372`, `R373`, `R374`, `HJ3C`) are the higher-power 3-phase hybrid units. They use the same entity set as a standard PowerOcean and are supported in Enhanced Mode. Beyond a standard unit they report per-phase **reactive power** (var) and **apparent power** (VA), and drive **MPPT strings 3 and 4**. These entities ship disabled by default so that standard units are not left with permanently empty sensors, so enable the ones you need after adding a Plus device. Field coverage is based on diagnostics from live Plus hardware; if your unit reports a value that no entity picks up, the raw data is available via **Download Diagnostics**.

## Enhanced Mode controls

Verified against the official EcoFlow app.

- **Backup Reserve** (`number`, 0-100%) - minimum SoC the system keeps in reserve. Same slider as "Backup-Reserve" in the EcoFlow app.
- **Solar Surplus Threshold** (`number`, 0-100%) - SoC above which surplus solar is routed to controllable devices. Same slider as "Prioritize controllable devices (Beta)" in the app.
- **Work Mode** (`select`) - Self-use ("Eigenstromversorgung") or AI Schedule ("Intelligenter Modus"). TOU and Backup modes are deferred (require additional sub-parameters).
- **Schedules** (`switch` and `number` per schedule) - turn a charge or feed-to-grid schedule you created in the EcoFlow app on and off, and set its power. They appear only for the schedules your system reports. Creating and deleting a schedule stays in the app. See [PowerOcean entities](powerocean.md#scheduled-charge-tasks-accessory-enhanced-mode).

The integration enforces the app's `backup_reserve <= solar_surplus_threshold` constraint automatically.

**Note:** All credentials (API keys or email/password) are stored in Home Assistant's encrypted configuration storage (`.storage/core.config_entries`). This is standard Home Assistant behavior.
