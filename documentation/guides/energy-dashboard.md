# Energy Dashboard

All energy sensors are pre-configured (`state_class: total_increasing`) - just select and go.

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

> Select **Two sensors** for battery power - charge and discharge separately for higher accuracy.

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

</details>

<details>
<summary><b>Stream</b> - AC-coupled Battery</summary>

| Dashboard Section | Sensor |
|:---|:---|
| Battery charge | **Battery Charge Energy** (kWh) |
| Battery discharge | **Battery Discharge Energy** (kWh) |

Solar and home energy sensors exist as diagnostics but are disabled by default because the Stream only reports meaningful home/grid/solar flow values when an EcoFlow-compatible meter is paired in the app. A per-string counter (PV 1 Energy to PV 4 Energy) is available as well, also disabled by default because the solar energy sensor already covers the total. For normal AC-coupled battery use, select the two battery energy sensors above.

On a **Stream Micro** there is no battery, so solar production is the whole picture: enable **PV 1 Energy** and **PV 2 Energy** and add them under **Solar production**.

</details>
