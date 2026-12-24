# STREAM AC 5000 - Entity Reference

Full list of all entities created for the STREAM AC 5000.

**Models:** STREAM AC 5000 (`ES22`), STREAM 5000 (`ES21`).

**Both models get everything below.** The STREAM 5000 is the same product on a different model number and sends the same telemetry, so every reading applies to it. The controls did not, at first: each of those rebuilds a frame recorded from a real app session, a power setpoint writes a scheduled task into the battery rather than flipping a display setting, and no recording from a STREAM 5000 had shown one being accepted. One since has. An owner recorded his unit taking a setting change from the app and reporting the new value back, on the envelope and command these controls use, so they are enabled for both model numbers.

**This is not the Stream entity set.** Despite the shared product name, an `ES22` speaks a different protocol from the BK-series Stream devices: it sends none of their telemetry messages and describes power as a flow matrix rather than as individual readings. It therefore has its own device type, parser and entity list. See [Stream](stream.md) for the BK series.

**Totals:** 77 sensors, 2 binary sensors, 2 switches, 7 numbers, 1 select

> Entities marked with *disabled* are available but hidden by default. Enable them in **Settings > Devices > EcoFlow STREAM AC 5000 > Entities** (click the filter icon and show disabled entities).

> **Enhanced Mode only.** This device is not reachable through the IoT Developer API, so Standard Mode reports error 1006 and no entities fill. Set the integration up with an EcoFlow account e-mail and password.

> **Entities marked *accessory* are created only once the device actually reports the reading**, and they appear on their own the moment it does, without a restart. Whether a unit has solar wired to the EcoFlow itself, and which smart meter is linked in the app, are installation choices rather than model differences, so listing them for everyone would leave most owners with entities that can never fill.

---

## Sensors - Battery

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Battery SOC | % | - | enabled | State of charge, as shown in the app. With units linked this is the system figure, the mean across them |
| Battery SOC (Precise) | % | diagnostic | disabled | This unit's own state of charge, at higher resolution. On a single unit it tracks Battery SOC above; with units linked the two differ, and the app shows this one under the unit's name |
| BMS SoC | % | diagnostic | disabled | Pack-level SoC, straight from the BMS, and also this unit's own rather than the system figure. It runs slightly above Battery SOC (Precise) directly above it. The two names are easy to confuse |
| Battery SoH | % | - | enabled | State of health |
| Battery Cycles | - | - | enabled | Charge cycles the BMS has counted for this unit's pack. It tracks the lifetime energy through the pack divided by its capacity |
| Expansion Battery 1 SOC | % | - | *accessory* | Created when the unit reports the expansion battery's state of charge. 0% is a valid reading |
| Expansion Battery 1 Temp | °C | - | *accessory* | Created when the unit reports the expansion battery's temperature. 0 °C is a valid reading |
| Expansion Battery 2 SOC | % | - | *accessory* | Created when the unit reports the second expansion battery's state of charge. 0% is a valid reading |
| Expansion Battery 2 Temp | °C | - | *accessory* | Created when the unit reports the second expansion battery's temperature. 0 °C is a valid reading |
| Battery Power | W | - | enabled | Signed battery power (positive = charging, negative = discharging), derived from the flows the device reports, including the charge from its own PV strings where it has them and from a Smart Meter Dual CT (`ES81`) solar clamp. With units linked this is the system figure, the sum across them |
| Unit Battery Power | W | diagnostic | disabled | This unit's own share of the battery power above, positive = charging, negative = discharging. On a single unit it repeats that reading, which is why it is off by default. This is the figure the app shows under the unit's name |
| Unit Battery Charge Power | W | diagnostic | disabled | This unit's own charging power (always >= 0), split from Unit Battery Power |
| Unit Battery Discharge Power | W | diagnostic | disabled | This unit's own discharging power (always >= 0), split from Unit Battery Power |
| Battery Charge Power | W | - | enabled | Charging power (always >= 0). It is split from Battery Power, so with units linked it is the group figure: this unit plus every linked unit, such as a STREAM Ultra X. This unit's own share is Unit Battery Charge Power above |
| Battery Discharge Power | W | - | enabled | Discharging power (always >= 0). The group figure with units linked, like Battery Charge Power above. This unit's own share is Unit Battery Discharge Power |
| Battery Charge/Discharge State | - | diagnostic | disabled | `standby`, `charging` or `discharging` |

Battery Voltage, Battery Current, Battery Temp, Max MOSFET Temp, the capacity readings, Battery Cycles, Battery SoH and the cell readings describe the unit's own battery.

**Battery Power counts the flows, not the pack.** It is the figure the app's flow chart shows, and the unit's own consumption is not one of those flows. On one owner's unit the pack supplied a steady 45 to 61 W while the unit stood idle, and Battery Power showed little or none of it. At the backup reserve the same unit reported part of that consumption as a charge from the grid: for a minute Battery Power read 26 to 45 W charging, and in the one report that carried both readings it read 45 W charging while the pack was discharging at about 61 W. Battery Current, under Battery Diagnostics, shows the pack's real direction, but only for this unit's own pack: with units linked, Battery Power is the sum across them, so compare the two only while the linked unit's battery is idle. Battery Charge Energy and Battery Discharge Energy are integrated from Battery Power and carry the same gap. A load on the AC socket was not part of it: at the reserve the socket ran from the grid, and apart from a brief rise in the second a load of about 100 W was plugged in, the pack drew no more than before.

## Sensors - Power Flow

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Home Power | W | - | enabled | Total house consumption |
| Grid Power | W | - | enabled | Signed grid power from the linked smart meter (positive = drawing, negative = feeding in). Absent while no meter is linked in the EcoFlow app |
| Grid Import Power | W | - | enabled | Power drawn from the grid, derived from the flow matrix. It counts what the house, the battery and the AC socket draw, so a load on the socket is included |
| AC Output Power | W | - | *accessory* | Power at the AC socket. Created once a load has drawn power from the socket, and it reads 0 W when the load is unplugged |
| AC Grid Connection Power | W | - | enabled | This unit's own power at its AC grid connection, negative = into the unit (charging from the grid, or the AC socket passing grid power through), positive = out of it (discharging or solar feeding the house or the grid). The same reading and sign as on the [Stream](stream.md). Not the AC socket, which is AC Output Power. It comes from a block the device does not send while the unit is idle, so it can keep its last reading for a while after the unit goes idle. A report that lists the unit without this value reads 0 W |
| Grid Export Power | W | - | enabled | Power fed into the grid, derived from the flow matrix. It counts what the battery, the PV strings of this unit or of a linked Stream, and third-party solar feed in |
| Home From Battery | W | diagnostic | disabled | House load covered by the battery |
| Home From Grid | W | diagnostic | disabled | House load covered by the grid |
| Battery Charge From Grid | W | diagnostic | disabled | Battery charging from the grid, from the unit's flow report. Included in Grid Import Power and counted in Battery Power. With units linked this is the group figure, like Battery Charge Energy. At the backup reserve it can include the unit's own consumption, see [the note on Battery Power](#sensors---battery) |
| Home From Solar | W | diagnostic | *accessory*, disabled | House load covered by solar from the PV strings of this unit or of a linked Stream, or from the solar clamp of a Smart Meter Dual CT (`ES81`). Created once solar has fed the house. It reads 0 W at night |
| Third-Party Solar Power | W | - | *accessory* | Solar the app attributes to panels that are not wired to this unit. It shows this as "Other" beside the unit's own strings and adds the two for its solar total. The app notes that third-party solar is not detected accurately: the figure is what is left of the house's solar after home consumption, so it is inferred rather than measured. On a unit with no PV wired to the EcoFlow it is the whole solar reading. On a unit whose solar is measured by a Smart Meter Dual CT (`ES81`) with a solar clamp, the unit reports the clamp's figure here instead, close to what the app showed on one owner's unit. Solar from the clamp that charges the battery is included in Battery Power. See the note below |

## Sensors - PV Strings

The MPPT reading, and a different quantity from Third-Party Solar Power above. The EcoFlow app shows the unit's own strings and a separate third-party figure side by side, and adds them for the solar total it displays. Each of these five appears once that string has actually produced something, so a unit with no PV on the EcoFlow gains none of them and a string that is never wired does not become an entity reading zero forever. Once a string has its entity it keeps it, and reads 0 W overnight rather than holding the last daylight value. This holds across a restart of Home Assistant as well: a string the owner already has is created at once and reads 0 W until the sun is back, rather than sitting unavailable until the first daylight reading.

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| PV Total Power | W | - | *accessory* | Total across the strings; equals the sum of the four below |
| PV 1 Power | W | - | *accessory* | String 1 |
| PV 2 Power | W | - | *accessory* | String 2 |
| PV 3 Power | W | - | *accessory* | String 3 |
| PV 4 Power | W | - | *accessory* | String 4 |

With units linked, the strings are the unit's own: the device reports one set of string readings per linked unit, each stamped with that unit's serial, and a unit publishes only the set that carries its own. On a linked pair the reporting travels on one unit's connection, and which one is not fixed, so a set stamped with the other unit's serial is handed to that unit and published there. A linked Stream (for example a Stream Ultra) is never handed a set: it reads its PV strings and its AC Grid Connection Power from its own reporting. When both connections carry a unit's set, the unit's own connection is preferred for 60 seconds after it last delivered one, because the copy that travels on the neighbour's connection is rounded to whole watts. A string absent from a set is read as 0 W only while the strings present account for the set's total, which is how the device reports an idle string; a relayed set whose total says otherwise leaves that sensor at its last reading. The `linked_units` section of a diagnostics download counts the sets each unit saw on its own connection, handed over, received, held and kept back from a linked Stream, and shows the state of charge the unit's own set carries next to the unit's precise state of charge from the same message, which is how a masked download can still tell whether the set stamped with the unit's serial is the unit's own.

## Sensors - Smart Meter

Only an EcoFlow P1 meter reports per-phase values. A meter that reports a single total, such as a Tibber Pulse, feeds Grid Power above and creates none of these.

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Grid Phase A/B/C Power | W | diagnostic | *accessory*, disabled | Active power per phase |
| Grid Phase A/B/C Voltage | V | diagnostic | *accessory*, disabled | Voltage per phase |
| Grid Phase A/B/C Current | A | diagnostic | *accessory*, disabled | Current per phase |
| AC Frequency | Hz | diagnostic | *accessory*, disabled | Grid frequency |

## Sensors - Configuration

The settings that also have a control read back here, so an automation can see what the device reports rather than what was last requested.

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Work Mode | - | diagnostic | enabled | `self_powered`, `intelligent_plus` or `custom` |
| Max Charge SoC | % | diagnostic | enabled | Upper SoC limit set in the app |
| Min Discharge SoC | % | diagnostic | enabled | Lower SoC limit set in the app |
| Backup Reserve | % | diagnostic | enabled | Reserve level held for a power cut |
| Max Grid-tied Output Power | W | diagnostic | enabled | The app's "Max grid-tied output power". Also writable, see the number of the same name. Its ceiling is raised by asking EcoFlow. A task power above the setting is clamped, not refused |
| Max Grid Input Power | W | diagnostic | enabled | The app's "Max grid input power", and the setting that actually governs grid charging. Also writable, see the number of the same name. In the app it sits under "netzgekoppelte Eingangsleistung" |
| Scheduled Discharge Power | W | diagnostic | enabled | Power of the discharge task, mirrors the number of the same name. Unknown when the schedule holds no discharge task or more than one |
| Scheduled Charge Power | W | diagnostic | enabled | Power of the charge task that charges from solar and grid, mirrors the number of the same name. Unknown when the schedule holds no such task or more than one |
| Scheduled Charge Target SoC | % | diagnostic | enabled | The charge task's own SoC target, shown in the app as "Charge limit". Preserved on every power write |
| Scheduled Tasks | - | - | enabled | Number of schedule tasks switched on, 0 when the unit holds none. Every task is listed in the `tasks` attribute |

### Scheduled Tasks

The Scheduled Tasks sensor shows the schedule tasks the unit holds, as the unit reports them. Its state is the number of tasks that are switched on. The `tasks` attribute lists every task, switched on or off, with its `slot`, `kind` (`charge` or `discharge`), `enabled`, `start` and `end` time, and for a charge task its `source` (`grid` or `solar_only`) and `soc_target`. `power_w` is the task's power. It is empty for a solar-only charge task, which has no power in the app. The sensor is read-only: a task is switched on and off with its own switch, described below, or in the EcoFlow app. The repeat setting of a task is not shown.

A template can read one task, for example whether the second task in the list is on (use your own entity id):

```yaml
{{ state_attr('sensor.stream_ac_5000_scheduled_tasks', 'tasks')[1].enabled }}
```

The list follows the unit's own report. After a power change made in Home Assistant, the Scheduled Charge Power number shows the new value at once, and the list follows once the unit sends its next task list. The state is unknown until the unit has reported its task list.

### Scheduled Task switches

Each schedule task the unit holds gets its own switch, named **Scheduled Charge Task N** or **Scheduled Discharge Task N**. The switch is on while the task is switched on in the unit and off while it is switched off. Turning it on or off from Home Assistant sends a single-task update whose entry matches what the EcoFlow app writes for that task (the app itself sends the whole task list), and only that task changes: its time window, power, charging source and SoC target stay as they are. Switches appear on their own as the unit reports its tasks, without a restart, and are enabled by default. Enhanced Mode only, on the STREAM AC 5000 (`ES22`) and the STREAM 5000 (`ES21`).

- **N is the unit's own task number, not the task's position in the app list.** After tasks have been deleted the two can differ. The `slot` field in the `tasks` attribute of the Scheduled Tasks sensor shows the number each switch uses.
- **A deleted task and a new one can share a switch.** If a task is deleted and a task of the same kind is created again and the unit gives it the same number, its switch controls the new task, so an automation aimed at it then acts on the new task. A click always acts on the task the switch is showing at that moment.
- **Weekly and monthly tasks are refused for now.** The switch of a task that repeats weekly or monthly reports an error when it is used, and nothing is sent. A daily task or a task that runs once can be switched.
- **The state follows the unit's task list.** The switch is a read-back of what the unit reports, not of what was last sent. After a switch from Home Assistant it shows the new state at once and holds it for a few seconds. If the unit has not reported the change by then, the switch can show the old state until the unit sends a new task list or the integration reloads.
- **A task that disappears loses its switch.** When the unit's task list no longer holds a task, its switch is removed from Home Assistant, and an automation that names it reports a missing entity. The unit takes a new task number whenever the Scheduled Charge Power and the Scheduled Discharge Power swap, so a switch kept for every number would pile up with each swap. A task that comes back gets its switch again under the same entity id if that id is still free, and recent Home Assistant versions restore the name and area as well. A list the integration could not read removes nothing, and every switch is unavailable until the unit has reported its task list. Updating from 1.28.0 removes the switches that were left behind, as soon as the unit reports its task list.
- Confirmed on hardware: the switch and the power edit on a single STREAM AC 5000 (`ES22`), and the grouped switch and per-unit power edit on two linked STREAM 5000 (`ES21`) units. A single STREAM 5000 and a linked pair of STREAM AC 5000 units have no hardware test yet.

## Sensors - Battery Diagnostics

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Battery Voltage | V | - | enabled | Pack voltage |
| Battery Current | A | diagnostic | disabled | Pack current (positive = charging) |
| Battery Temp | C | - | enabled | Pack temperature |
| Max Cell Temp | C | diagnostic | disabled | Highest cell temperature |
| Min Cell Temp | C | diagnostic | disabled | Lowest cell temperature |
| Max MOSFET Temp | C | diagnostic | disabled | Highest MOSFET temperature |
| Max Cell Voltage | mV | diagnostic | disabled | Highest cell voltage |
| Min Cell Voltage | mV | diagnostic | disabled | Lowest cell voltage |
| Design Capacity | mAh | diagnostic | disabled | Nameplate capacity |
| Full Capacity | mAh | diagnostic | disabled | Present full-charge capacity |
| Remaining Capacity | mAh | diagnostic | disabled | Charge left in the pack |
| Expansion Battery 1 SOH | % | diagnostic | *accessory*, disabled | State of health of expansion battery 1, created once reported |
| Expansion Battery 1 Cycles | - | diagnostic | *accessory*, disabled | Charge cycles counted for expansion battery 1, created once reported |
| Expansion Battery 2 SOH | % | diagnostic | *accessory*, disabled | State of health of expansion battery 2, created once reported |
| Expansion Battery 2 Cycles | - | diagnostic | *accessory*, disabled | Charge cycles counted for expansion battery 2, created once reported |
| Battery Packs Online | - | diagnostic | disabled | Number of online battery packs reported by the unit (own pack plus expansion packs) |

## Sensors - Energy Dashboard

All nine are integrated from a power reading, so they only ever count up.

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Battery Charge Energy | kWh | - | enabled | Lifetime energy into the battery. With units linked this is the group: it counts this unit and every linked unit, such as a STREAM Ultra X, because it is integrated from Battery Charge Power |
| Battery Charge Energy From Grid | kWh | - | enabled | Lifetime energy into the battery from the grid, integrated from Battery Charge From Grid. It counts from the update on, earlier days are not filled in. With units linked this is the group figure, like Battery Charge Energy. It is not the energy stored in the pack (grid-side input includes charging losses). On one owner's setup during an overnight grid charge, it counted 5.25 kWh, matching the grid energy drawn for charging on both the utility meter (5.26 kWh) and the EcoFlow smart meter (5.25 kWh), while the EcoFlow app (4.80 kWh) and the Modbus charge counter (4.806 kWh) sat about 9 % lower, consistent with energy after charging losses. During active grid charging on that setup it tracked the grid energy drawn for charging (fitting a charging-cost view) rather than the lower post-loss figure in the app. While idle at the backup reserve, the unit can still report part of its own self-consumption as Battery Charge From Grid, which gets counted here too, see [the note on Battery Power](#sensors---battery). Grid Import Energy already contains it, so adding both as grid consumption in the Energy Dashboard counts it twice. |
| Battery Discharge Energy | kWh | - | enabled | Lifetime energy out of the battery. The group figure with units linked, like Battery Charge Energy above |
| Unit Battery Charge Energy | kWh | diagnostic | disabled | Lifetime energy into this unit's own battery, without the linked units. With units linked, Battery Charge Energy above counts the whole group |
| Unit Battery Discharge Energy | kWh | diagnostic | disabled | Lifetime energy out of this unit's own battery, without the linked units |
| Grid Import Energy | kWh | - | enabled | Lifetime energy drawn from the grid |
| Grid Export Energy | kWh | - | enabled | Lifetime energy fed into the grid |
| Home Energy | kWh | diagnostic | disabled | Lifetime house consumption |
| Third-Party Solar Energy | kWh | - | *accessory* | Lifetime solar measured by the solar clamp of a Smart Meter Dual CT (`ES81`). Created only on a unit that reports that clamp, so a unit without one never gets it. It counts the clamp's own reading, never the inferred Third-Party Solar Power figure, and reads no further at night once the clamp reports nothing. A clamp removed later leaves the counter in place, reading no further, because a report without the clamp looks the same as a report at night |

**Linked units in the Energy Dashboard: use one set, never both.** With units linked, the STREAM AC 5000's Battery Charge Energy and Battery Discharge Energy count the whole group. Each unit computes them from the system's flow report. Which units carry that group figure depends on what is linked:

- **A STREAM Ultra X (or another Stream) linked.** Only the STREAM AC 5000 carries it. The Stream's own Battery Charge Energy and Battery Discharge Energy stop counting while it is linked, because it does not compute the system figure.
- **Two STREAM AC 5000 or STREAM 5000 units linked.** Both units receive the same flow report, so both carry it. Each unit's Battery Charge Energy and Battery Discharge Energy count the whole pair, and adding both counts the pair twice.

Pick one of the two set-ups:

- **The group figure alone.** Add Battery Charge Energy and Battery Discharge Energy of one STREAM AC 5000 only. Leave every other unit's battery counters out of the battery section.
- **Each battery by itself.** Enable Unit Battery Charge Energy and Unit Battery Discharge Energy on every STREAM AC 5000 (both are disabled by default). Add them together with a linked Stream's Unit Battery Charge Energy and Unit Battery Discharge Energy (enabled by default on a Stream, Enhanced Mode only). Leave every Battery Charge Energy and Battery Discharge Energy out. This needs Unit Battery Power to show a value on each STREAM AC 5000's device page.

In one owner's data the two sets differed by about 5 percent, in either direction. The same applies to the power readings: Battery Charge Power is the group, Unit Battery Charge Power is this unit's share, so while both units charge the group value is higher than what the app shows under the STREAM AC 5000's own name. The Ultra X's Unit Battery counters exist in Enhanced Mode only.

**Linked units sharing one solar clamp: add one counter per clamp.** Third-Party Solar Energy counts the clamp on the unit that reports it. If more than one linked unit shows this counter for the same physical clamp, add only one of them to the Energy Dashboard, otherwise the same production counts twice.

Third-Party Solar Power and the PV strings deliberately have no counter of their own, see the note below. Third-Party Solar Energy above counts only the clamp's measurement.

## Binary Sensors

| Entity | Category | Default | Description |
|:---|:---:|:---:|:---|
| Backup Reserve | diagnostic | enabled | Whether a reserve is held for a power cut |
| Backup Socket | diagnostic | enabled | Whether the backup socket is switched on |

## Numbers

> **The two power numbers are setpoints, not the device's limits.** The EcoFlow app calls them "Max discharging power" and "Max grid charging power". For discharging, a maximum is what it is only while a smart meter is linked; with none linked the device delivers the figure asked for. For charging that has not held up in measurement, and the note further down says what is known. They are named after the sensors that report them back instead, and they sit close enough to the Max Grid-tied Output Power and Max Grid Input Power readings to be mistaken for those. Those two are the limits, and both can now be set from Home Assistant as well, on the numbers of the same name. The input one is the one that governs grid charging. Asking a setpoint for more than a limit allows is accepted, acknowledged and then clamped by the device, so no value set here can drive the unit past the limit its owner configured.

| Entity | Unit | Range | Description |
|:---|:---:|:---:|:---|
| Scheduled Discharge Power | W | 0-3000 | Discharge power setpoint, not a limit. This is the entity an external optimiser writes. The app calls it "Max discharging power" |
| Scheduled Charge Power | W | 0-3000 | Charge power setpoint. Grid charging, so it is meant to drive a cheap-tariff charge, but whether the device acts on the figure is unsettled: see the note below. The app calls it "Max grid charging power" |
| Max Charge SoC | % | 50-100 | Upper SoC limit. Both limits are one setting on the wire, so changing either sends both |
| Min Discharge SoC | % | 0-30 | Lower SoC limit |
| Backup Reserve | % | 0-100, in 1 % steps | Level held back for a power cut. Field 30 holds this and the on/off flag together, so changing either sends both |
| Max Grid-tied Output Power | W | 0 to the device's ceiling | The app's "Max grid-tied output power". The upper end is the ceiling the device reports, which only EcoFlow raises. It has been seen from 600 W to 7200 W, depending on the unit and the installation. Until the unit has reported it, the range ends at 2500 W |
| Max Grid Input Power | W | 0-3000, in 100 W steps | The app's "netzgekoppelte Eingangsleistung", and what a grid charge is actually held to. The steps are the app's own. Nothing on the wire reports a ceiling for it the way the output side has one, so the range ends at 3000 W, the highest figure a unit has reported back on a tester's installation. A unit that reports more shows a reading above the range. A setpoint the unit dislikes is clamped silently rather than refused. That a value set here is kept at all is confirmed at 1800 W, where the device reported the written value back |

## Selects

| Entity | Options | Description |
|:---|:---|:---|
| Work Mode | Self-powered, Intelligent Mode+, Custom | The device's operating mode |

## Switches

| Entity | Description |
|:---|:---|
| Backup Reserve | Whether a reserve is held back for a power cut. Writes the on/off flag together with the level, since the device holds both in one field |
| Backup Socket | The app's backup socket control |
| Scheduled Charge Task N | One switch per charge task, created as the unit reports the task, so these are not counted in the totals above. See [Scheduled Task switches](#scheduled-task-switches) |
| Scheduled Discharge Task N | The same for each discharge task |

## Driving this battery from an optimiser

### Whether a smart meter is linked changes what the controls mean

This is the single most important thing about this device, and it is not obvious.

**With a smart meter linked in the EcoFlow app**, the device runs closed loop against that meter. It will not discharge into an export, so the power setpoint acts only as a ceiling on covering house load. Request 1400 W into a house that needs 200 W and you get 200 W. This was measured, including with feed-in explicitly enabled, which does not change it.

**With no meter linked**, the device runs open loop. The app's own help text says it plainly: *"When no meter is linked, power from the system's grid-tied ports goes to the home, and any unused power will flow to the grid."* The discharge setpoint then becomes an absolute power command. Confirmed on hardware: unlinking a Tibber Pulse turned a 1400 W request that had been delivering nothing extra into a measured 1400 W discharge. A second owner reproduced it independently, measuring 789 W of discharge against an 800 W setpoint while 1.8 kW was going to the grid.

**The charge setpoint is a different case, and it is open.** The same owner set it to 1250 W and measured a full overnight grid charge running at about 2330 W anyway, with an external meter in the supply line. An earlier charge with no setpoint at all ran at about 2570 W for the same energy, so the setting made no difference either way. The value does reach the device: the frame is a reproduction of a write recorded from the EcoFlow app for this setting, and the device reports the new figure back within seconds. So it is accepted and stored, and then not acted on. Stored is meant literally: the figure was still standing nine hours later, across the whole charge and well past it. On a STREAM 5000 with one expansion battery, a grid charge ran at about 3000 W with both the charge task and Max Grid Input Power at 3000 W, which shows the rate the hardware reaches, not which of the two settings governed it.

What outranked it is not established, and there are three candidates. Backup Reserve stood at 100% in that run, which is a standing demand to keep the pack full. The charge block carries a further field whose meaning is unknown here, and a second one that has since turned out to be the charging source, set to solar and grid in that run. And the window is one the app itself was never recorded sending: the power write in that run covered the whole day, while the recorded app write covered an afternoon. That last one is weak evidence against the whole-day window, since the discharge setpoint uses exactly the same window and does act. A fourth candidate has been ruled out: a task is only acted on in Custom mode at all, and the run above was in Custom mode.

**What does limit grid charging is Max Grid Input Power.** The app calls it "netzgekoppelte Eingangsleistung" and adjusts it in 100 W steps. Set to 1200 W in the app, the running charge followed it to 1200 W, and the reading in Home Assistant picked the change up about 30 seconds later. That is the same installation whose 1250 W charge setpoint changed nothing. So the limit that works is the one to set, and it can now be set from here: the number of the same name writes it, reproducing the app's own frame from a recording of an owner changing it four times in a row.

Until it is settled, treat this control as unproven and verify against your own metering before building an automation on it. The discharge side is unaffected.

So for an optimiser that wants to command power rather than cap it, **unlink the meter from the EcoFlow app** and let the optimiser do the metering. The device then no longer self-consumes on its own, which is the point.

Two readings go with the meter, and it is worth knowing which before unlinking. Measured on a unit four days after its meter was removed:

- **Third-Party Solar Power goes to 0 W and stays there.** It is inferred from the house flows rather than measured, so with no meter there is nothing to infer it from; it no longer goes unavailable. The PV String sensors are unaffected: those come from the unit's own MPPT and need no meter.
- **Grid Power and the per-phase meter values stop updating.** They do not go unavailable: on the unit measured, Grid Power held a single value taken shortly after startup and never moved again. Treat it as stale rather than as a reading.

Home Power is unaffected and keeps arriving at the usual rate, as does everything read from the flow matrix, which is why battery power, grid import and grid export and their counters keep working normally with no meter at all.

### The rest

- **The setpoint is a scheduled task**, because that is the only power control this device has. A power write changes the power of the task the reading shows and nothing else: its time window, its on/off switch, its charging source and its charge limit stay as set in the app, the same way the app itself edits one task. The task's repeat (daily, weekly, monthly or once) also goes back as the device reported it, so a power write does not turn a weekly or once task into a daily one; until the device has reported the repeat, a power write is refused as not ready. A task switched off in the app stays off, and the new power applies when it is switched back on. On a device with no task of that kind, one is created that covers the whole day (00:00 to 23:59) and is switched on, so the value asked for is the value that acts. Before release 1.27.0 every power write replaced the task with such a whole-day task, whatever window had been set in the app.
- **Shared charge tasks.** A power edit changes only the selected unit's watts. After a shared task changes, each unit needs to report the new settings before you can edit that task on it again during the next 10 seconds. Other groups can use the same task number independently. If an active discharge task covers 00:00 to 23:59, Home Assistant refuses a power edit on an active shared charge task. Switch off the discharge task and wait for the unit to report it off before retrying.
- **Several tasks of one kind are refused, not guessed.** A charge task counts only when it charges from solar and grid; "Solar only" has no power to set. With more than one such task, or more than one discharge task, the reading is unknown and a power write is refused with a message, and nothing is sent. Creating the whole-day task is refused too when the schedule holds a task of the other kind with its own time window, because the two would overlap. Keep one task of each kind in the app, or change the power in the app.
- **Zero means idle**, not "no setting". Writing 0 stops the battery entirely rather than falling back to self-consumption. That is the way to park it.
- **A setpoint is only acted on in Custom mode.** In self-powered or Intelligent Mode+ the device follows its own logic. The write is still accepted, so nothing reports an error; a warning goes to the log instead.
- **A setpoint above one of the app's power limits is clamped, not refused.** Max Grid-tied Output Power and Max Grid Input Power report them, and both are controls here. The input one is what a grid charge is actually held to. Above the output limit sits an account ceiling that only EcoFlow can raise, and the output control offers that ceiling as its upper end, because a range above it would do nothing. The input side has no such reported ceiling, so its control stops at the highest figure a unit has reported back. Setting it from here does take effect: at 1800 W the device reported the written value back, with the output setpoint beside it untouched.

Response is quick: a change settles in 10 to 20 seconds in either direction.

## Both limits travel together

Max Charge SoC and Min Discharge SoC are one setting on the wire, so changing either sends both. The one you did not touch goes out at the value the device last reported. If that value has not arrived yet the write is refused rather than guessed at, and the device itself rejects a discharge limit at or above the charge limit. A unit that reports a Min Discharge SoC above 30 keeps it, the number shows it, and it travels unchanged when Max Charge SoC is set. From Home Assistant it can be lowered into 0 to 30 and not raised above 30 again.

## Notes

- **Grid import and export come from the flow matrix, not from the meter.** The device reports the grid split as separate paths, so both counters are non-negative by construction, which is what the Energy Dashboard needs. Grid Power carries the signed meter reading alongside them.
- **Third-party solar can appear on a unit with no PV wired to the EcoFlow.** The device derives this figure from the house flows, and the app shows it too, under "Other" in its solar breakdown. It is reported here as the device reports it. On an installation whose PV is a separate system this figure is the EcoFlow's inference, not a measurement of that system, unless a Smart Meter Dual CT (`ES81`) measures that system with its solar clamp, in which case the figure comes from the clamp. That is also why Third-Party Solar Power has no lifetime counter of its own: a counter of that kind only ever goes up and cannot be corrected later, so an inferred figure would permanently credit the Energy Dashboard with production that never happened. The one solar counter, Third-Party Solar Energy, counts only the clamp's measurement and exists only on a unit with that clamp.
- **Cycle count is not reported.** One field looks like one but was observed at 497, 499 and 1311 within minutes, so it is left out rather than exposed as a counter that would read as a meter reset.
- **The schedule arrives whole.** Every task list the device sends carries all its tasks, an empty one included, so a task deleted in the app takes its readings to unknown with the next list. Until the first list after a start has arrived, a power write is refused as "not ready" for a moment instead of guessing what the schedule holds.
- **A task set to zero watts reports zero, not nothing.** Zero is a real setpoint on this device rather than an absence, and the wire format leaves a zero out altogether, so a task parked at 0 W arrives with its settings block and no power inside it. It is read back as the zero it is. That matters more than it sounds: the power reading is what says a task of that kind exists at all, so a task whose power went missing would never be replaced and a later setpoint would land on top of it.
- **A whole-day task of the other kind is removed first.** A whole-day task is the shape this integration writes and one the app cannot set, so it is taken to be the integration's own. Writing the charge power removes a single whole-day discharge task before the write, and the other way round, because two whole-day tasks overlap and the device then acts on neither. A task with a window set in the app is never removed.
- **A task deleted from Home Assistant clears immediately**, because the integration knows what it deleted and does not wait for a readback that will never come. The charge task's SoC target is kept until the device reports a schedule without a charge task, so a charge task created right after the removal still stops at 80% if that was set, rather than charging to 100%. Every removal and every update names the task by the number the device itself reported for it, because the app numbers tasks its own way and a frame naming the wrong one would silently miss. Right after the integration has created a task, a second power write waits for the device to report that task's number, which takes a few seconds, and is refused as "not ready" until then.
- **Linked units are reported as one system.** EcoFlow allows several of these on one account, and the device then describes them as a single battery: Battery SOC is the mean across the units and Battery Power their sum, which is what the app calls System SOC. Each unit still gets its own device page with the full entity set, and the readings that come from its own battery hardware are already its own there: Battery Voltage, Battery Temp, Battery Current, the cell values, Remaining Capacity, and the state of charge under Battery SOC (Precise). Unit Battery Power adds the one figure that was missing, with its charge and discharge split and the two energy counters, and all of them and the precise state of charge are off by default because on a single unit they repeat the system reading. The device reports the unit's power without a sign, so the direction is taken only from the same message: the unit's own signed reading where the message carries it, or the system battery power when this unit is the only one moving power. A message that proves neither keeps the last reading rather than guessing a direction. A Stream (BK series) linked to this unit takes its battery power from its own battery management, not from this report, so one pack never has two readings. If a unit's own entry never arrives its Unit Battery Power stays empty rather than showing a neighbour's value, and a diagnostics download says which of the two cases it is under `linked_units`. The PV String sensors follow the same rule, and the same section counts them separately.
- **Battery Power is derived from the flow matrix**, not taken from the device's own live battery field. That field stops being sent the moment the unit goes idle and holds its last active value, so it reports a charge or discharge that has already stopped. The flow edges do not have that problem.

## Overview

Despite the name these are not Stream devices. They send none of the BK-series messages and report power as a matrix of flows between grid, battery, house and solar rather than as separate readings, so they have their own parser and their own entity set: 77 sensors and 2 binary sensors.

Battery state and per-unit readings on a linked installation · grid import and export, each counting in one direction so the Energy Dashboard can use them · house consumption · the power drawn by the AC socket, once a load has used it · the unit's own PV strings (PV 1-4 and their total) where panels are wired to the EcoFlow · Third-Party Solar Power, which is the app's separate "Other" figure and not a measurement of your strings · per-phase smart meter readings where a meter is linked in the app.

**Controls, both models:** work mode, both SoC limits, backup reserve and its level, the app's backup socket, a scheduled charge and discharge power setpoint, and the grid-tied output power. A setpoint on this device writes a whole-day task rather than flipping a switch, and whether a smart meter is linked in the app decides whether the discharge setpoint acts as a ceiling or as an absolute power command. The charge setpoint has not held up in measurement and is described as unproven in the entity reference. Both are worth knowing before automating them.

**The STREAM 5000 was read-only until an `ES21` proved otherwise.** Every write to this family is a rebuild of a frame recorded from a real app session, and reading alike is not evidence of writing alike, so this model had the readings and none of the controls. An owner then recorded his own unit taking a setting change from the app and reporting the new value back, on the same envelope and the same command these controls use, which is what turned them on.

**Enhanced Mode only.** Neither model is reachable through the Developer API.
