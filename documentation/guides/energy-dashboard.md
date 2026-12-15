# Energy Dashboard

All energy sensors are pre-configured (`state_class: total_increasing`) - just select and go.

Three things to know:

1. **Energy fields:** use the counters in the tables below.
2. **Power and charge level:** newer Home Assistant versions ask for these too. Pick the sensors named in each block. For the battery power field, pick **Battery Power** and choose "Inverted".
3. **Suggested meters:** the Energy page may offer sensors of this integration that do not belong in any field. You can dismiss them.

Which Home Assistant version you need:

- Power fields next to the energy fields: Home Assistant 2025.12 or newer.
- Battery power with the "Inverted" option, or battery power as a pair of two sensors: 2026.2 or newer.
- Battery capacity taken from a sensor, and the suggested meters: 2026.12 or newer.
- The home meter block ("Home consumption" > "Add home meter", with the "Home power" field): I saw it on 2026.12.1, and the source code of 2026.9.1 does not have it. I do not know about the versions between them. If you are on one of those, check whether "Add home meter" is on your Energy page.

<details>
<summary><b>PowerOcean</b> - Grid, Solar, Battery, Home</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Grid consumption | **Grid Import Energy** (kWh) |
| Return to grid | **Grid Export Energy** (kWh) |
| Solar production | **Solar Energy** (kWh) |
| Battery charge | **Battery Charge Energy** (kWh) |
| Battery discharge | **Battery Discharge Energy** (kWh) |
| Home consumption | **Home Energy** (kWh) |

Power and charge level (the first four rows tested on a cloud entry):

| Field | Sensor |
|:---|:---|
| Grid power (single sensor) | **Grid Power** (positive = import, same as Home Assistant expects) |
| Battery power | **Battery Power** with "Inverted" (the integration's value is positive while charging, Home Assistant expects positive while discharging) |
| Battery power, two sensors | **Battery Discharge Power** first, **Battery Charge Power** second |
| State of charge | **Battery SOC** |
| Battery capacity | Type the usable capacity in kWh |
| Solar production power | **Solar Power** |
| Home power (home meter) | **Home Power** |

In a test on Home Assistant 2026.9.1 with a PowerOcean cloud entry, Home Assistant's own check accepted the sensors in the first four rows. On 2026-12-12 I looked at a finished dashboard on Home Assistant 2026.12.1, also with a PowerOcean cloud entry. I had set up the counters of the table above except **Home Energy**, **Grid Power**, **Solar Power**, and **Battery Discharge Power** with **Battery Charge Power** as the pair. The Summary, Electricity and Now views showed the energy flow and the power curves. The Solar line was there and read 0 W at the time, as it was night. I did not set up **Battery Power** with "Inverted", **Battery SOC**, battery capacity or the home meter there, so I have not seen those on a dashboard. I did not test **Home Power**. The test instance ran only for minutes at a time, so the curves have long gaps and I know nothing about a full day.

On a Local entry the three solar and grid sensors are named **Solar Lifetime Energy**, **Grid Import Lifetime Energy** and **Grid Export Lifetime Energy**. Pick these instead. A Local entry has no Home Energy sensor. Battery Charge Energy and Battery Discharge Energy are the same in all three connection types.

</details>

<details>
<summary><b>Delta 2 Max</b> - Solar, AC Input, AC Output</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Solar (MPPT 1) | **Solar Energy** (kWh) |
| Solar (MPPT 2) | **Solar 2 Energy** (kWh) |
| AC input | **AC Input Energy** (kWh) |
| AC output | **AC Output Energy** (kWh) |

</details>

<details>
<summary><b>Smart Plug</b> - Device Energy</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Individual device | **Energy** (kWh) |

Add under **Energy > Individual Devices**.

The device dialog also has "Device power consumption" (W): pick **Power**. "Upstream device" is optional. I did not test this field.

</details>

<details>
<summary><b>Stream</b> - AC-coupled Battery</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Battery charge | **Battery Charge Energy** (kWh) |
| Battery discharge | **Battery Discharge Energy** (kWh) |

Solar and home energy sensors exist as diagnostics but are disabled by default because the Stream only reports meaningful home/grid/solar flow values when an EcoFlow-compatible meter is paired in the app. A per-string counter (PV 1 Energy to PV 4 Energy) is available as well, also disabled by default because the solar energy sensor already covers the total. For normal AC-coupled battery use, select the two battery energy sensors above.

The Stream has no grid energy counters. Its grid figure is **Grid Power**.

On a **Stream Micro** there is no battery, so solar production is the whole picture: enable **PV 1 Energy** and **PV 2 Energy** and add them under **Solar production**.

Power and charge level:

| Field | Sensor |
|:---|:---|
| Battery power | **Battery Power** with "Inverted" |
| Battery power, two sensors | **Battery Discharge Power** first, **Battery Charge Power** second |
| State of charge | **Battery SOC** (not Unit Battery SOC or Battery SOC (Precise)) |
| Battery capacity | Type the usable capacity in kWh. The capacity sensors of the Stream are in mAh and do not fit |
| Solar production power | **Solar Power**, disabled by default: enable it first. It reports meaningful values only with a meter paired in the app |
| Home power (home meter) | **Home Power**, disabled by default: enable it first. It reports meaningful values only with a meter paired in the app |

**Linked Streams:** use one set of battery counters, never both. Either the Battery Charge Energy and Battery Discharge Energy of the one unit that reports the system figure, or the Unit Battery Charge Energy and Unit Battery Discharge Energy of every unit. Using both counts the energy twice. The Unit counters exist in Enhanced Mode only.

</details>

<details>
<summary><b>STREAM AC 5000</b> - AC-coupled Battery</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Grid consumption | **Grid Import Energy** (kWh) |
| Return to grid | **Grid Export Energy** (kWh) |
| Battery charge | **Battery Charge Energy** (kWh) |
| Battery discharge | **Battery Discharge Energy** (kWh) |
| Home consumption | **Home Energy** (kWh), disabled by default: enable it first |

Power and charge level:

| Field | Sensor |
|:---|:---|
| Grid power (single sensor) | **Grid Power** (positive = import). It exists only while a meter is linked in the EcoFlow app |
| Battery power | **Battery Power** with "Inverted" |
| Battery power, two sensors | **Battery Discharge Power** first, **Battery Charge Power** second |
| State of charge | **Battery SOC** |
| Battery capacity | Type the usable capacity in kWh. The capacity sensors are in mAh and do not fit |
| Home power (home meter) | **Home Power** |

**Linked units:** with units linked, Battery Charge Energy and Battery Discharge Energy count the whole group. Add them from one STREAM AC 5000 only, or use the Unit Battery Charge Energy and Unit Battery Discharge Energy of every unit (disabled by default: enable them first). Never both. The entity page of the [STREAM AC 5000](../entities/stream-ac-5000.md) lists which setup carries the group figure.

</details>

<details>
<summary><b>Ocean 2</b> - Grid, Solar, Battery, Home</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Grid consumption | **Grid Import Energy** (kWh) |
| Return to grid | **Grid Export Energy** (kWh) |
| Solar production | **Solar Energy** (kWh) |
| Battery charge | **Battery Charge Energy** (kWh) |
| Battery discharge | **Battery Discharge Energy** (kWh) |
| Home consumption | **Home Energy** (kWh) |

Power and charge level:

| Field | Sensor |
|:---|:---|
| Grid power (single sensor) | **Grid Power** (positive = import) |
| Grid power, two sensors | **Grid Import Power** and **Grid Export Power** |
| Battery power | **Battery Power** with "Inverted" |
| Battery power, two sensors | **Battery Discharge Power** first, **Battery Charge Power** second |
| State of charge | **Battery SOC** |
| Battery capacity | Type the usable capacity in kWh |
| Solar production power | **Solar Power** |
| Home power (home meter) | **Home Power** |

**Do not pick Battery Remaining Energy or a Module Remaining Energy sensor as the capacity.** More on this under "Battery capacity in general" below.

</details>

**Battery capacity in general:** typing the number is the safe way. The capacity field takes a sensor from Home Assistant 2026.12. Its filter (unit Wh, kWh or MWh) also lists the energy counters of this integration, and in the list I read on a PowerOcean none of the sensors was the usable capacity. Never pick a sensor that shows the energy left in the pack: Battery Remaining Capacity or Pack 1 Remaining Capacity (PowerOcean), Battery Remaining Energy or Module 1 Remaining Energy (Ocean 2). Home Assistant's check does not reject them and nothing warns you, but the capacity you get is wrong. This comes from reading the sensor lists of a Home Assistant 2026.12.1 test instance with a PowerOcean cloud entry. The page labels in this guide come from the Energy settings page of a 2026.12.1 instance without devices of this integration, opened in a browser on 2026-12-12. I did not see the pickers with the sensors of this integration there.

**Battery energy fields:** in the same reading on a PowerOcean, the list of energy sensors also showed Battery Remaining Capacity and Pack 1 and Pack 2 Remaining Capacity. For battery charge and discharge, pick only the sensors named in the table of your device, for example Battery Charge Energy and Battery Discharge Energy.

**Page labels:** these are the names as the Energy settings page showed them on Home Assistant 2026.12.1 in English. The battery dialog opens with "What does your battery measure?". Pick "Only total in and out", because the tables above list only total charge and discharge counters. The other form, "Separately for grid, solar, and home", has eight fields. Power is chosen under "Type of power measurement": "No power sensor", "Standard", "Inverted" or "Two sensors". With "Two sensors" the battery asks for "Discharge power" first and "Charge power" second, the grid for "Power imported from grid" and "Power exported to grid". Charge level goes in "Battery state of charge sensor". Capacity goes in "Battery capacity": "Enter manually" or "Use a sensor" (the second from 2026.12). "Solar production power" sits in the solar block, "Home power" under "Home consumption" > "Add home meter". I did not test the Home Power sensor in its field. It is a power sensor in W, the unit the field filters on.

**Suggested meters:** from Home Assistant 2026.12 the Energy page offers sensors it has not seen used yet. Some enabled counters of this integration will show up there although they fit no field, for example the Wallbox Session counters, Grid Net Energy and the Phase Net Energy counters of the Smart Meter. Dismiss them once.
