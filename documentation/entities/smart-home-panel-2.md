# Smart Home Panel 2 - Entity Reference

Full list of all entities created for the EcoFlow Smart Home Panel 2.

**Totals:** 9 panel sensors, plus 2 sensors and 1 binary sensor per circuit (up to 12) and 1 sensor per storage channel (up to 3)

The panel reports through the account connection, so it needs **Enhanced Mode**. The only data on record came over that connection, and Standard Mode does not offer the device.

Serial prefix `HD31`. The panel is a US split-phase unit, so the grid current is read per leg, L1 and L2.

Read-only. There are no controls.

There are no energy counters. None appear in what the panel sends, and the integration does not derive energy from power for it.

Mapped from one owner's two diagnostics downloads on #464. The circuits add up to the home power within 1.5 W on every frame checked, and the grid leg currents match the circuit currents in 21 of 22 frames. The battery behind the panel was idle while they were recorded, so the storage channel's charging and discharging power is not read yet.

---

## Sensors

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Grid Power | W | - | enabled | Power drawn from the grid |
| Home Power | W | - | enabled | Total power of the circuits behind the panel |
| Grid L1 Current | A | - | enabled | Leg current |
| Grid L2 Current | A | - | enabled | Leg current |
| Grid Voltage | V | - | enabled | Grid voltage as the panel reports it |
| Battery SOC | % | - | enabled | Charge of the battery storage behind the panel, as the panel reports it |
| Battery Remaining Energy | Wh | - | enabled | Energy left in the battery storage, as the panel reports it |
| Battery Full Capacity | Wh | diagnostic | enabled | Capacity of the battery storage when full, as the panel reports it |
| Backup Runtime | min | - | enabled | How long the battery storage would carry the current home load, as the panel estimates it |

The three battery sensors show unknown while none of the panel's storage channels reports itself as ready or connected, so a panel without a battery never shows a charge of 0 %.

## Sensors - Circuits (up to 12)

Each circuit creates 2 sensors (1 enabled by default, 1 disabled). They are created once the panel reports the circuit, with or without a name set in the EcoFlow app.

The circuit's name from the EcoFlow app follows its number in the entity name, for example "Circuit 5 Kitchen Power". A circuit that still has its default name, or none, shows only its number. The name is read when the entity is created. A name changed later in the app shows after the next reload of the integration.

**Enabled by default:**

| Entity | Unit | Description |
|:---|:---:|:---|
| Circuit N Power | W | Power the circuit draws |

**Disabled by default:**

| Entity | Unit |
|:---|:---:|
| Circuit N Current | A |

## Binary Sensors - Circuits (up to 12)

One per circuit, created once the panel reports the circuit's name and state. All are read-only.

On and off are the panel's own relay state. On does not prove that the circuit has power, for example when a breaker further down the line has tripped.

A change can take about 5 minutes to show, because the state has only been seen in the full report that the integration requests at that interval. A circuit shows unknown when the panel reports neither on nor off, for example during an emergency stop. So far only on has been recorded from a panel, so an off reading has not been seen on one yet.

| Entity | Category | Default | Description |
|:---|:---:|:---:|:---|
| Circuit 1 On | - | enabled | Whether the panel reports circuit 1 as on |
| Circuit 2 On | - | enabled | Whether the panel reports circuit 2 as on |
| Circuit 3 On | - | enabled | Whether the panel reports circuit 3 as on |
| Circuit 4 On | - | enabled | Whether the panel reports circuit 4 as on |
| Circuit 5 On | - | enabled | Whether the panel reports circuit 5 as on |
| Circuit 6 On | - | enabled | Whether the panel reports circuit 6 as on |
| Circuit 7 On | - | enabled | Whether the panel reports circuit 7 as on |
| Circuit 8 On | - | enabled | Whether the panel reports circuit 8 as on |
| Circuit 9 On | - | enabled | Whether the panel reports circuit 9 as on |
| Circuit 10 On | - | enabled | Whether the panel reports circuit 10 as on |
| Circuit 11 On | - | enabled | Whether the panel reports circuit 11 as on |
| Circuit 12 On | - | enabled | Whether the panel reports circuit 12 as on |

## Sensors - Storage Channels (up to 3)

Each storage channel with a battery attached creates 1 sensor, once the panel reports the channel as ready or connected with a charge above 0 %. A channel that later reports itself as neither ready nor connected, for example when its battery is switched off, shows unknown instead of its last level.

| Entity | Unit | Description |
|:---|:---:|:---|
| Storage Channel N SOC | % | Charge of the battery on this channel |
