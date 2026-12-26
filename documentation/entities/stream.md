# Stream - Entity Reference

Full list of all entities created for Stream devices.

**Models:** Stream AC Pro (`BK31`), Stream Ultra (`BK11`), Stream Pro (`BK12`), Stream Max (`BK41`), Stream AC (`BK51`), Stream Ultra X (`BK61`). All six share the sensor and binary-sensor set below. The hardware-confirmed writable controls are limited to the AC Pro, apart from the two AC outlet switches, LED Brightness and, on an Ultra or Ultra X as main unit, the two SoC limits, all described below. The Stream Ultra (`BK11`) and the Stream Ultra X (`BK61`) also have LED Brightness in Enhanced Mode; an owner confirmed writing it from Home Assistant on one unit of each model: both followed within one to two seconds and the EcoFlow app showed the change. Both also have Max Charge SoC and Min Discharge SoC in Enhanced Mode. A unit gets them once it has reported itself as main, and only the main unit's numbers work. Recordings of both models show the app writing the two limits and the units reporting the new values. An owner changed both from Home Assistant on a Stream Ultra X that was the main unit of four linked Streams: the EcoFlow app followed within seconds, in both directions. On a Stream Ultra as the main unit, an owner confirmed both numbers from Home Assistant on a linked pair with an AC Pro: Max Charge SoC (95 to 90 %, with the AC Pro and the EcoFlow app following and surviving a restart) and Min Discharge SoC (20 to 5 %, with the Ultra and AC Pro reporting 5 % while Backup Reserve stayed at 23 %; raising Min Discharge SoC from 5 to 20 % in the app lifted Backup Reserve from 8 to 23 %). The two AC outlet switches exist on the Stream Ultra (`BK11`), the Stream Ultra X (`BK61`) and the Stream Pro (`BK12`) as well as on the AC Pro: on the Ultra, outlet 1 is confirmed by a recording of the app and outlet 2 by an owner switching it from Home Assistant. On the Ultra X and the Stream Pro both outlets were recorded. On the other models Backup Reserve is no longer a number. The Backup Reserve sensor shows the value. The Stream Pro (`BK12`) has been seen in Enhanced Mode only. It has not been tried in Standard Mode. Which of the entities below fill on it is not confirmed yet. On one Stream Pro in Enhanced Mode, AC Current stayed unknown, also while the unit reported about 800 W at its grid connection: the unit did not send a current reading.

**The Stream Micro (`BK01`, `BK02`) does not.** It is a grid-tie inverter with two solar strings and no battery, and it gets a reduced set. See [Stream Micro (BK01, BK02)](#stream-micro-bk01-bk02) at the end of this page.

**Totals:** 68 sensors, 2 binary sensors, no numbers. Stream AC Pro (`BK31`) adds 2 switches and 4 numbers. Stream Ultra (`BK11`) adds 2 switches and 3 numbers in Enhanced Mode, two of them on the main unit only, plus one switch per scheduled task, one power number per discharge task and the Work Mode select on the main unit. Stream Ultra X (`BK61`) adds 1 switch in Standard Mode and 2 switches and 3 numbers in Enhanced Mode, two of them on the main unit only, and a fourth number (Backup Reserve) on the main unit only (not beside a STREAM 5000 or STREAM AC 5000). Stream Pro (`BK12`) adds 2 switches in Enhanced Mode. Eleven of the 68 are *accessory* entities and exist only on a unit that reports them: PV 3 and PV 4 (power, voltage, current and energy), Linked System Role, and Work Mode and Scheduled Tasks (Enhanced Mode).

> Entities marked with *disabled* are available but hidden by default. Enable them in **Settings > Devices > EcoFlow Stream > Entities** (click the filter icon and show disabled entities).

> **Both modes are supported.** Standard Mode polls the official Developer API (~30 s), Enhanced Mode uses the real-time connection (~3 s). Writable numbers and the AC outlet switches require Enhanced Mode, and the Stream Ultra X has its Feed-in Control switch in Standard Mode only. The sensors differ in solar detail: Standard Mode reports all four strings, Enhanced Mode reports PV 1 and PV 2 with their input voltage and current, plus the power, voltage and current of strings 3 and 4. One owner compared them with the app and reports that string 3 and string 4 are the right way round.

> **Entities marked *accessory* are created only once the device actually reports that reading**, and they appear on their own the moment it does, without a restart. Solar strings 3 and 4 carry that mark: only the larger units drive them, so listing them for everyone would leave most owners with entities that can never fill. They wait for a reading above zero, because a Stream AC Pro has no such inputs and still sends both as 0. The voltage and the current wait for a non-zero reading of their own as well. A unit with an idle string input can read about 2.6 V on it, so it can show a disabled PV 3 or PV 4 Voltage entity, but no current or power for that string until it carries load. A string that is dark when Home Assistant starts shows up with its first daylight reading.

---

## Sensors - Battery

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Battery SOC | % | - | enabled | State of charge (shown in device header). On two units joined by a parallel cable this is the system figure the app shows for the pair. A linked unit that does not compute the system figure shows its own battery |
| Unit Battery SOC | % | diagnostic | disabled | This unit's own battery state of charge. On a single unit it repeats Battery SOC, which is why it is off by default |
| Battery SOC (Precise) | % | diagnostic | disabled | High-resolution SoC |
| Battery SoH | % | - | enabled | State of health |
| Battery Cycles | - | - | enabled | Charge cycles the BMS has counted for this unit's pack. It tracks the lifetime energy through the pack divided by its capacity. In Standard Mode, this is filled from the unit's pack 0 readings (observed on a STREAM Max). |
| Battery Power | W | - | enabled | Battery power as the app's flow chart shows it, positive = charging, negative = discharging. It is the system figure and leaves out the unit's own consumption, so it balances with Grid, Solar and Home Power in the Energy Dashboard. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown. One frame of such a unit can still read 0 W, because a follower frame whose system state of charge equals its own cannot be told from an idle leader. In Standard Mode the value comes from the Developer API as before. This unit's own pack figure is Unit Battery Power, available in Enhanced Mode only |
| Battery Charge Power | W | - | enabled | Charging power (always >= 0), split from Battery Power |
| Battery Discharge Power | W | - | enabled | Discharging power (always >= 0), split from Battery Power |
| Unit Battery Power | W | - | enabled | This unit's own battery, positive = charging, negative = discharging. Measured at the battery (DC side) and updated about once a minute, so it includes the unit's own consumption and can differ from Battery Power by tens of watts. On linked units each unit shows its own battery, not the group. **Enhanced Mode only.** |
| Unit Battery Charge Power | W | - | enabled | Charging power of this unit's battery (always >= 0), split from Unit Battery Power. **Enhanced Mode only.** |
| Unit Battery Discharge Power | W | - | enabled | Discharging power of this unit's battery (always >= 0), split from Unit Battery Power. **Enhanced Mode only.** |
| Battery Voltage | V | - | enabled | Pack voltage |
| Battery Temp | C | - | enabled | Battery temperature |
| Backup Reserve | % | diagnostic | enabled | Current reserve level. On the Stream AC Pro (`BK31`) and the Stream Ultra X (`BK61`) main unit it mirrors the Backup Reserve number; the other models show the value only. The value is also reported in Standard Mode |
| Battery Charge/Discharge State | - | diagnostic | disabled | `standby`, `charging` or `discharging`. It is derived from Battery Power, so on a linked unit that does not report Battery Power it keeps its last value or stays empty |

## Sensors - Solar

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| PV 1 Power | W | - | enabled | Solar string 1 |
| PV 2 Power | W | - | enabled | Solar string 2 |
| PV 3 Power | W | - | *accessory*, disabled | Solar string 3, larger units only. In Enhanced Mode one owner reports strings 3 and 4 match the app |
| PV 4 Power | W | - | *accessory*, disabled | Solar string 4, larger units only. In Enhanced Mode one owner reports strings 3 and 4 match the app |
| Solar Power | W | diagnostic | disabled | Total solar input, meter-dependent. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown |
| PV Voltage | V | diagnostic | disabled | Input voltage of string 1 |
| PV Current | A | diagnostic | disabled | Input current of string 1 |
| PV 2 Voltage | V | diagnostic | disabled | Input voltage of string 2 |
| PV 2 Current | A | diagnostic | disabled | Input current of string 2 |
| PV 3 Voltage | V | diagnostic | *accessory*, disabled | Input voltage of string 3, larger units only. Enhanced Mode only; an unused string input can read about 2.6 V |
| PV 3 Current | A | diagnostic | *accessory*, disabled | Input current of string 3, larger units only. Enhanced Mode only |
| PV 4 Voltage | V | diagnostic | *accessory*, disabled | Input voltage of string 4, larger units only. Enhanced Mode only; an unused string input can read about 2.6 V |
| PV 4 Current | A | diagnostic | *accessory*, disabled | Input current of string 4, larger units only. Enhanced Mode only |

## Sensors - Power Flow

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| AC Grid Connection Power | W | - | enabled | Signed grid connection ("Netz-Anschluss": negative = input, positive = output/feed-in). In Enhanced Mode on linked units, the unit that computes the system shows the system's figure and the others their own; an update that carries no system figure shows the unit's own |
| Home Power | W | diagnostic | disabled | Total home consumption, meter-dependent. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown |
| Grid Power | W | diagnostic | disabled | Net grid power, meter-dependent. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown |
| Home From Solar | W | diagnostic | disabled | Home consumption covered by solar |
| Home From Battery | W | diagnostic | disabled | Home consumption covered by the battery. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown |
| Home From Grid | W | diagnostic | disabled | Home consumption covered by the grid. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown |
| Grid Connection Power | W | diagnostic | disabled | Raw grid connection reading |
| System Grid Connection Power | W | diagnostic | disabled | System-level grid connection reading. In Enhanced Mode on linked units, only the unit that computes the system reports it, the others show unknown |

## Sensors - AC Output

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| AC Voltage | V | - | enabled | AC line voltage |
| AC Current | A | - | enabled | AC line current |
| AC Frequency | Hz | - | enabled | AC line frequency |
| Grid Connection State | - | diagnostic | enabled | `feed_grid`, `grid_in`, `not_online` or `invalid`. In Standard Mode, `grid_in` and `feed_grid` are recognized so far. Any other reported state shows as unknown. |
| Feed-in Power Limit | W | diagnostic | enabled | The feed-in cap configured in the EcoFlow app (read-only here) |
| AC Outlet 1 Power | W | diagnostic | disabled | Power drawn by outlet 1 |
| AC Outlet 2 Power | W | diagnostic | disabled | Power drawn by outlet 2 |
| LED Brightness | % | diagnostic | disabled | Current LED brightness |

## Sensors - Device Diagnostics

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Linked System Role | - | diagnostic | enabled | `Main`, `Secondary` or `Not leading`: the role the unit reports in a linked system. *accessory*, Enhanced Mode only |
| WiFi Signal | dBm | diagnostic | disabled | Signal strength of the device's WiFi module (negative, closer to zero is better) |

## Sensors - Work Mode and Tasks

Both sensors appear on any Stream except the Stream Micro once the unit reports them. The mode names and the task fields were checked against the EcoFlow app on a Stream Ultra (`BK11`) and a Stream AC Pro (`BK31`). Recordings of a Stream Ultra X (`BK61`) and a Stream Pro (`BK12`) carry the same fields, but were not compared with the app, and the Stream Pro recordings hold an empty task list. No recording of a Stream Max (`BK41`) or Stream AC (`BK51`) has shown them yet. If one task holds more than one time window, Scheduled Tasks shows unknown and lists no task, including the others.

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Work Mode | - | diagnostic | *accessory*, enabled | `self_powered`, `custom` or `ai_mode`, as the unit reports it. Read-only. **Enhanced Mode only.** |
| Scheduled Tasks | - | - | *accessory*, enabled | Number of tasks that are switched on. The `tasks` attribute lists every task with its number, kind (charge or discharge), on or off state, whether it is running, start and end time, repeat (`daily`, `weekly`, `once`, or no value for any other code) and power; a weekly task also lists its `weekdays` (`monday` to `sunday`), and a once task its `date` (`YYYY-MM-DD`; in the reporter's recordings the day the task was saved) when the unit reports a valid one. A charge task also carries its source (`grid` or `solar_only`, as on the STREAM AC 5000) and the SoC target and power of this unit, read from the unit's own entry; a `solar_only` task has no power, as in the app. Read-only. **Enhanced Mode only.** |

## Sensors - Battery Diagnostics

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Design Capacity | mAh | diagnostic | disabled | Nominal pack capacity |
| Remaining Capacity | mAh | - | disabled | Remaining capacity |
| Full Capacity | mAh | - | disabled | Full charge capacity |
| Max Cell Temp / Min Cell Temp | C | diagnostic | disabled | Cell temperature range |
| Max MOSFET Temp | C | diagnostic | disabled | MOSFET temperature |
| Max Cell Voltage / Min Cell Voltage | mV | diagnostic | disabled | Cell voltage range |

## Sensors - Energy Dashboard

| Entity | Unit | Default | Dashboard Section |
|:---|:---:|:---:|:---|
| Battery Charge Energy | kWh | enabled | Battery charge, integrated from Battery Charge Power. On linked units it counts only while this unit reports the system figure, so a unit that does not compute it stops counting. On the unit that does compute it, the counters cover the whole group. Use one set in the Energy Dashboard, never both: either the group counters of that unit alone, or the Unit counters of every unit, so no unit is counted twice |
| Battery Discharge Energy | kWh | enabled | Battery discharge, integrated from Battery Discharge Power. Same limit on linked units |
| Unit Battery Charge Energy | kWh | enabled | Lifetime energy into this unit's own battery, integrated from Unit Battery Charge Power. Starts at 0 when first created. **Enhanced Mode only.** |
| Unit Battery Discharge Energy | kWh | enabled | Lifetime energy out of this unit's own battery, integrated from Unit Battery Discharge Power. Starts at 0 when first created. **Enhanced Mode only.** |
| Solar Energy | kWh | disabled | Solar production (needs a paired meter) |
| Home Energy | kWh | disabled | Home consumption (needs a paired meter) |
| PV 1 Energy to PV 4 Energy | kWh | disabled | Per-string solar production. The counters for strings 3 and 4 follow their power readings: *accessory*, so they exist only on a unit that reports those strings |

Also available as disabled diagnostics: **Battery Charge Capacity** and **Battery Discharge Capacity** (Ah). These are cumulative charge counters, not energy, and are not suitable for the Energy Dashboard.

> The Stream is modeled as an AC-coupled battery. For normal use select the two battery energy sensors. Solar and home energy only report meaningful values when an EcoFlow-compatible meter is paired in the app, which is why they ship disabled.

---

## Binary Sensors

| Entity | Default | Description |
|:---|:---:|:---|
| AC Outlet 1 State | enabled | Outlet 1 on/off state (read-only) |
| AC Outlet 2 State | enabled | Outlet 2 on/off state (read-only) |

---

## Selects

| Entity | Options | Description |
|:---|:---|:---|
| Work Mode | Self-powered, Custom, AI Mode | The system's work mode (BK11 only, **Enhanced Mode only**, main unit only). The read-only Work Mode sensor stays. |

Stream Ultra (`BK11`), Enhanced Mode: the work mode belongs to the whole linked system, so a unit gets the select the first time it reports itself as main, and it works only while it is main. If another unit takes over, it stays and shows as unavailable. The options are the modes the unit reports. After a change the select and the read-only Work Mode sensor show the sent mode until the unit's next report of its mode, which then decides. Recordings of the app on one Stream Ultra show the change to each of the three modes, each acknowledged by the unit; the frame Home Assistant sends is identical to the app's. Scheduled tasks only take effect in Custom: switching a task on does not change the mode, in the app either. Other Stream models do not get the select yet.

## Switches

Stream AC Pro (`BK31`), Stream Ultra (`BK11`), Stream Ultra X (`BK61`) and Stream Pro (`BK12`): two switches, `AC Outlet 1` and `AC Outlet 2`, in Enhanced Mode. Both are confirmed writable on a live AC Pro. On the Ultra, switching outlet 1 is confirmed by a recording of the app. Outlet 2 uses the same message with its own field. It has not been recorded from the app. An owner switched it on and off from Home Assistant on 1.28.0, and the read-only state and the app followed (@StudioCuda). On the Ultra X, recordings of three units confirm both outlets: the app switching outlet 2 on and off, and the app switching outlet 1 on and off, each time acknowledged by the unit, which reported the new outlet state (recordings by @KEV-github for outlet 1 and by @StudioCuda for both outlets on two units). On the Stream Pro, a recording of the app shows outlet 2 switched on and outlet 1 switched off and on, each write acknowledged by the unit, with the report of outlet 2 on following 0.2 s after the write and the report of outlet 1 on two seconds after its acknowledgement. The recording does not hold the two off states, which come from the owner's Logbook in Home Assistant (the read-only outlet states went Off within about two seconds of each acknowledgement). Switching from Home Assistant has not been tried on a Stream Pro yet, so a note from an owner would settle it. Stream Ultra X (`BK61`) also has one switch, `Feed-in Control`, in Standard Mode only. The other models have only the read-only binary sensors above and no switch, since nothing confirms their write path.

| Entity | Default | Description |
|:---|:---:|:---|
| AC Outlet 1 | enabled | Outlet 1 on/off control (BK31, BK11, BK61 and BK12, Enhanced Mode) |
| AC Outlet 2 | enabled | Outlet 2 on/off control (BK31, BK11, BK61 and BK12, Enhanced Mode) |
| Feed-in Control | enabled | Feed-in control on/off (BK61 only, **Standard Mode only**). Reads the unit's feed-in mode (2 = on, 1 = off, any other value shows as unknown). The write follows the IoT Developer API description of the feed-in command. Switching on and off from Home Assistant has been confirmed on a unit, and the app followed within about two seconds each time. After a change the switch keeps the new state and follows the next report from the unit; if the unit did not take the change, the next poll (about every 30 seconds) puts the old state back. Tested only on a system with a single unit: in a system with several Stream units the setting may have to be sent to the main unit, which is not handled yet, so if the switch returns to its old state there, please report it. |

### Scheduled Task switches

Stream Ultra (`BK11`), Enhanced Mode: each task in Scheduled Tasks gets a switch, named **Scheduled Charge Task N** or **Scheduled Discharge Task N**, that turns it on or off, the same switch as on the STREAM AC 5000. N is the task number in the `slot` field of the Scheduled Tasks sensor. The task list belongs to the whole linked system, so a unit gets the switches the first time it reports itself as main, and they work only while it is main. If another unit takes over, they stay and show as unavailable. Only a task that leaves the list removes its switch. The write sends the task back as the unit last reported it, with only the on/off state changed; its window, repeat, weekdays, power and the per-unit SoC targets are not touched. Daily, weekly and once tasks can be switched. A task the unit reports without a repeat (repeat 0, as it shows a once task that has run out), or with another repeat, is refused. A once task that is off with a date in the past still reports its repeat, so switching it on sends it back with that old date. In two recorded cases a once task lost its repeat after it was switched on, once from the app, on the day of its date and after its window, and once from Home Assistant, a few seconds after the switch, on a task dated 25 days back. Home Assistant refuses a task without a repeat. A once task dated three or more days before today (Home Assistant's date) is therefore not switched on: Home Assistant shows an error naming the date and sends nothing. Switching off is never refused. A task dated one or two days back is still sent, because an overnight window ends the day after its date and the exact meaning of the date is not proven. What is not proven: whether the date or the end of the window decides, what happens with a date one to two days back, and the unit's own clock and time zone. A task from today whose window has already ended is not covered. The STREAM AC 5000 is not changed. To use such a task again, create it in the EcoFlow app. Because the switch sends the task back as the unit last reported it, a change made in the app a moment earlier, before the unit reported it, is undone by the switch. After a write the switch keeps the new state for five seconds, then it follows the unit's report. Recordings of the app on one Stream Ultra show nine toggles of daily, weekly and once tasks, charge and discharge, each acknowledged by the unit, most followed by a report of the new state; the frame Home Assistant sends is identical to the app's. Of these, the two switch-ons of once tasks have no report of the new state, and one of them is the case above in which the unit ended the task, so for once tasks only switching off was seen to round-trip. Other Stream models do not get the switches yet.

---

## Numbers

| Entity | Unit | Range | Step | Models | Description |
|:---|:---:|:---:|:---:|:---|:---|
| Max Charge SoC | % | 3 - 100 (`BK11`, `BK61`: 50 - 100) | 1 | Stream AC Pro (`BK31`), Stream Ultra (`BK11`), Stream Ultra X (`BK61`) | Maximum charging SoC. **Enhanced Mode only.** On the Ultra and Ultra X: created once the unit has reported itself as main, usable only while it is main. Whole numbers only. |
| Min Discharge SoC | % | 0 - 95 (`BK11`, `BK61`: 0 - 30) | 1 | Stream AC Pro (`BK31`), Stream Ultra (`BK11`), Stream Ultra X (`BK61`) | Minimum discharging SoC. **Enhanced Mode only.** On the Ultra and Ultra X: created once the unit has reported itself as main, usable only while it is main. Whole numbers only. |
| LED Brightness | % | 0 - 100 | 5 | Stream AC Pro (`BK31`), Stream Ultra (`BK11`), Stream Ultra X (`BK61`) | LED brightness. **Enhanced Mode only.** |
| Backup Reserve | % | Min Discharge SoC + 3 up to Max Charge SoC (3 - 95 until both are reported) | 1 | Stream AC Pro (`BK31`), Stream Ultra X (`BK61`, while it is the main unit) | Minimum SoC the system keeps in reserve. **Enhanced Mode only.** On the Ultra X: created once the unit has reported itself as main, usable only while it is main. See the note below. |
| Scheduled Discharge Task N Power | W | 100 up to the maximum the unit reports (800 until it is reported) | 100 | Stream Ultra (`BK11`, while it is the main unit) | Discharge power of task N in Scheduled Tasks. **Enhanced Mode only.** One number per discharge task, none for charge tasks. See the note below. |

**Scheduled Discharge Task N Power on the Stream Ultra (`BK11`):** the number belongs to the task like its switch: it is created once the unit has reported itself as main, shows as unavailable while another unit is main, and goes away when the task leaves the list. It accepts 100 W steps and the reported maximum itself, also when that is not a multiple of 100 (790 W on the recorded unit: 100, 200 ... 700 and 790). Any other value is refused and nothing is sent. A task the app set to another power is shown as reported. The write sends the task back as the unit last reported it, with only the power changed; its window, repeat, weekdays and on/off state are not touched. Changing the power and switching the same task within a few seconds keeps both changes; a change made in the app in between, once the unit reports it, is kept too. A task the switch refuses because it has no repeat or another one is refused here too. One recorded power change in the app (300 to 400 W, acknowledged and reported back) is identical to the frame Home Assistant sends.

**Backup Reserve on the Stream Ultra X (`BK61`):** the number works on a single Ultra X and on an Ultra X that is the main unit of a linked system of Stream battery units (for example Ultra X, Ultra, AC Pro, plus a Stream Micro or a Smart Meter). A unit gets it the first time it reports itself as main (Linked System Role sensor). If another unit takes over, the number stays and shows as unavailable, and a second Ultra X gets its own number once it is main. The linked units follow the main unit's setting. No Ultra X gets the number while a STREAM 5000 or STREAM AC 5000 is set up in any entry of this Home Assistant: in such a system the reserve belongs to the 5000, and a number that already exists shows as unavailable. The Stream Ultra (`BK11`), Stream Max (`BK41`) and Stream AC (`BK51`) get no Backup Reserve number. The rule is checked again at every write: a write on a unit that is no longer main, or once a STREAM 5000 or STREAM AC 5000 shows up, is refused and nothing is sent. On one single Ultra X, changes to 30 % and 20 % made from Home Assistant showed in the EcoFlow app, and the unit acknowledged a third change, to 10 %, which was not looked at in the app. In a recording of a linked system with two Ultra X, an Ultra, an AC Pro and a Micro, the app sent its reserve changes (13 to 15 to 18 to 13 %) to the Ultra X main unit only, with the same command Home Assistant sends, and the linked Ultra and AC Pro units that reported during the recording followed with the new value. An Ultra X that reports main while a STREAM 5000 sits in another EcoFlow account could still get the number. To change the reserve from an automation when the main unit can move, list the Backup Reserve number of every Ultra X in the system, as shown below for Max Charge SoC.

**Linked Stream units:** Max Charge SoC, Min Discharge SoC and Backup Reserve are settings of the whole linked system. In recordings of one linked system the app sent them to the main unit.

- **Stream Ultra (`BK11`) and Stream Ultra X (`BK61`):** Max Charge SoC and Min Discharge SoC are settings of the whole system. The app writes them to the main unit (see the Linked System Role sensor), so Home Assistant writes to the main unit only. A unit gets the two numbers the first time it reports itself as main. A unit that has never been main does not have them. If another unit takes over, its numbers stay and show as unavailable. After a restart or a lost connection they are unavailable until the unit reports its role again. A single unit that reports itself as main gets them too. The range is 50 - 100 % for Max Charge SoC and 0 - 30 % for Min Discharge SoC. If the main unit is a Stream AC Pro, a Stream Pro or a STREAM AC 5000, the Ultra and Ultra X in that system get no limit number, and one they already have shows as unavailable. An AC Pro in the same system keeps its own numbers.
- **The main unit can change**, also within one night. In an automation, list the number of every Ultra and Ultra X in the linked system, including units that do not have it yet. Home Assistant changes the one that is available and skips the others. While the main unit is not an Ultra or Ultra X, none is available and nothing is changed:

  ```yaml
  action: number.set_value
  target:
    entity_id:
      - number.ecoflow_garage_max_charge_soc
      - number.ecoflow_cellar_max_charge_soc
  data:
    value: 90
  ```

  For a unit without the number yet, take the ID of its LED Brightness number and replace the ending with the one your main unit's number has (`max_charge_soc` in an English Home Assistant). This works while the IDs are the ones Home Assistant gave them. If you renamed one, check the ID once the unit has been main for the first time. Home Assistant writes one warning per run to its log that names the skipped numbers. If no Ultra or Ultra X reports itself as main at that moment, nothing is changed and that warning is the only sign. Do not use a label here: a number that is created later does not carry it, and nothing is logged.
- **Min Discharge SoC and Backup Reserve:** in the tests so far, Backup Reserve stayed at least 3 points above Min Discharge SoC. Raising Min Discharge SoC lifted the reserve with it, and the reserve does not come back down when you lower the limit again (10 to 15 moved the reserve from 15 to 18 on all four units of one system, and it stayed at 18 when the limit went back to 10; on a Stream Ultra, moving Min Discharge SoC from 5 to 20 in the app lifted Backup Reserve from 8 to 23). Backup Reserve is not a number on the Ultra: set it back in the EcoFlow app, the sensor shows its value. On an Ultra X as the main unit, set it back with its Backup Reserve number.
- **Max Charge SoC and Backup Reserve:** the Backup Reserve number ends at the reported Max Charge SoC, up to 100 %, and at 95 % until Max Charge SoC has been reported. On one linked system led by an Ultra X, the EcoFlow app capped the reserve the same way (80 % with Max Charge SoC at 80, 96 % with it at 96), and a reserve of 96 % was lowered to 80 % by the device when Max Charge SoC went to 80. A value above Max Charge SoC, also from an automation or script, is refused by Home Assistant with an out-of-range error and nothing is sent. A reserve that is already above a lowered Max Charge SoC is shown as reported until the device lowers it.
- **Tried from Home Assistant:** on a Stream Ultra X as the main unit, both numbers were changed from Home Assistant and set back, and the EcoFlow app followed. On a Stream Ultra as the main unit, an owner confirmed both numbers from Home Assistant on a linked pair with an AC Pro: Max Charge SoC (95 to 90 % twice, with the AC Pro and the EcoFlow app following and surviving a restart) and Min Discharge SoC (20 to 5 %, with the Ultra reporting 5 % within seconds and the AC Pro following, while Max Charge SoC stayed at 95 % and Backup Reserve stayed at 23 %; moving back from the app restored 20 %). After a change, check the value in the EcoFlow app, and please report it if it goes back or differs.
- **Stream AC Pro (`BK31`):** the numbers stay on every unit, in every role, with their own range of 3 - 100 % and 0 - 95 %. An owner of four linked AC Pro units reported in September 2026 that any Max Charge SoC value from 50 to 95 set on one unit changed all four. That is an owner report, not a recording with a read-back. A day later the owner set 35: charging stopped at 35, but the units and the app kept showing 95. That is why the Ultra and Ultra X numbers start at 50.

The AC Pro holds both limits and Backup Reserve as one grouped setting, so every write of a limit carries all three. The values you did not change are sent back exactly as the device last reported them, never as a default, and a limit write is refused until all three have arrived. A Backup Reserve write sends the reserve alone. A combination where the limits cross is rejected instead of silently changing another setting.

The capture baseline showed Max Charge SoC 95%, Min Discharge SoC 20% and Backup Reserve 23% in the app, matching raw ConfigWrite fields `33=95`, `34=20` and `102=23`. Both Home Assistant controls were then exercised on the live AC Pro and confirmed in the EcoFlow app and in the telemetry the device sent afterwards. The device's immediate reply can name field `33` even when field `34` was the value that changed, so it is the telemetry that follows, not the reply, that confirms a write.

The LED control reproduces the app ConfigWrite field `384` with its `from="ios"` header, a write that is hardware-confirmed on the Stream AC Pro (`BK31`). The immediate reply carries the requested target, so only the subsequent live telemetry field `994` is treated as the actual brightness state. On the Stream Ultra (`BK11`) and the Stream Ultra X (`BK61`) the recorded evidence is the unit acknowledging field `384` and reporting field `994` after the app changed the brightness, from 0 to 20 and back. An owner confirmed writing it from Home Assistant on one unit of each model: both followed within one to two seconds and the EcoFlow app showed the change. Only 0 and 20 were observed there; if a unit rounds a value, the number shows the level the unit reports.

---

## Notes

- Every device additionally exposes 2 universal diagnostic sensors (connection status and active mode) that are not included in the totals above.
- Solar strings 3 and 4 are reported in both modes. In Enhanced Mode they also carry input voltage and current. One owner compared them with the app and reports that string 3 and string 4 are the right way round.
- Home, grid and total solar values depend on an EcoFlow-compatible meter being paired in the app. Without one they may be absent or misleading, so they ship as disabled diagnostics.
- The Standard Mode values are read as plain watts. If a power reading looks off by a constant factor compared to the EcoFlow app, please report it with a diagnostics download so the scaling can be corrected.
- In Standard Mode, AC Grid Connection Power and the AC Outlet 1 State and AC Outlet 2 State sensors come from the regular poll. AC Voltage, AC Current, AC Frequency and AC Outlet 2 Power are filled only when the unit sends them, which the regular poll of a Stream AC Pro, Ultra and Ultra X has not been seen to do. On a STREAM Ultra and a STREAM AC Pro in Standard Mode, an owner still saw AC Voltage and AC Frequency with values on both units and AC Outlet 2 Power on the Ultra, while AC Current stayed unknown on both. AC Grid Connection Power is the unit's own figure in Standard Mode, so on the leading unit of linked units it can differ from what Enhanced Mode shows.
- In Standard Mode, Battery Temp, Battery Voltage, Remaining Capacity, Full Capacity, Design Capacity, Battery Cycles, Cell Voltage (Max), Cell Voltage (Min), Cell Temp (Max) and Cell Temp (Min) are filled when the device sends readings for pack 0. Feed-in Power Limit is filled whenever the device reports it. Grid Connection State shows `grid_in` when the unit reports `PANEL_GRID_IN` and `feed_grid` when it reports `PANEL_FEED_GRID`. These updates were observed in Developer API pushes from a STREAM Max (`BK41`), and `PANEL_FEED_GRID` was also observed on a Stream Micro (`BK02`). MOSFET Temp (Max), Battery Charge Capacity and Battery Discharge Capacity are filled in Enhanced Mode only.
- Linked System Role is read in Enhanced Mode only. Standard Mode never reports it. `Main` and `Secondary` are the unit's own report. A reported 0 is shown as `Not leading`. That reading is an assumption: the value has been recorded on a Stream Ultra, a Stream AC Pro and, once, a Stream Ultra X. A value outside these three shows as unknown. When the connection to the broker ends, the role shows as unknown until the unit reports it again. After ten minutes without telemetry the sensor shows as unavailable, like every other entity of the unit, and once data flows again the role stays unknown until the unit reports it. After unlinking without a reconnect, the old role can remain until the next disconnect.
- Switching a device between Standard and Enhanced Mode does not duplicate entities, since both paths produce the same entity keys.

---

## Stream Micro (`BK01`, `BK02`)

The Stream Micro is a grid-tie solar inverter: two solar strings, one single-phase grid connection, no battery and no AC outlets. It speaks the same protocol as the rest of the Stream family and shares this parser, but not the whole entity set.

**Totals:** 25 sensor definitions, no binary sensors, no numbers. 17 are listed in the table below; the other 8 are the PV 3/4 power, voltage, current and energy sensors, which stay in the shared Stream definition list and are created only for a string that reports a reading - see the note after the table.

**Modes.** The `BK01` is not exposed through the EcoFlow Developer API, so it needs the EcoFlow account sign-in (Enhanced Mode). The `BK02` is listed under the same product name in the EcoFlow app and also reports in Standard Mode. A `BK02` has been seen sending only the power of its two solar strings and the PV voltage, and the two energy sensors are integrated from that power. The other sensors in the table stayed empty on that unit.

**US model (`N011`).** The STREAM Microinverter (US) runs at 120 V and 60 Hz and has four panel connectors on three solar inputs: connectors PV2 and PV3 share one input, which the unit reports on its PV 3 fields. The EcoFlow app shows it as "PV2+PV3" and as PV 1 and PV 4 beside it. An `N011` therefore gets 21 sensor definitions instead of 25: PV 2 Power, PV 2 Voltage, PV 2 Current and PV 2 Energy are not created, because the unit reports 0 W on that input in every recording. The middle pair of panels arrives as PV 3 Power. PV 3 and PV 4 are disabled by default and appear once they report a reading. It has been seen in Enhanced Mode only, and Standard Mode is untested. No recording tells PV 1 and PV 4 apart yet, because both showed the same power each time.

## Sensors - Stream Micro (`BK01`, `BK02`)

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| PV 1 Power | W | - | enabled | Solar string 1 |
| PV 2 Power | W | - | enabled | Solar string 2 |
| PV Voltage | V | diagnostic | disabled | Input voltage of string 1 |
| PV Current | A | diagnostic | disabled | Input current of string 1 |
| PV 2 Voltage | V | diagnostic | disabled | Input voltage of string 2 |
| PV 2 Current | A | diagnostic | disabled | Input current of string 2 |
| AC Voltage | V | - | enabled | AC line voltage |
| AC Current | A | - | enabled | AC line current |
| AC Frequency | Hz | - | enabled | AC line frequency |
| AC Grid Connection Power | W | - | enabled | Signed grid connection ("Netz-Anschluss": negative = input, positive = output/feed-in) |
| Grid Connection Power | W | diagnostic | disabled | Raw grid connection reading |
| Grid Connection State | - | diagnostic | enabled | `feed_grid`, `grid_in`, `not_online` or `invalid`. In Standard Mode, `grid_in` and `feed_grid` are recognized so far. Any other reported state shows as unknown. |
| Feed-in Power Limit | W | diagnostic | enabled | The feed-in cap configured in the EcoFlow app (read-only here) |
| WiFi Signal | dBm | diagnostic | disabled | Signal strength of the device's WiFi module (negative, closer to zero is better) |
| LED Brightness | % | diagnostic | disabled | Current LED brightness |
| PV 1 Energy | kWh | diagnostic | disabled | Per-string solar production, disabled by default (enable it for **Solar production**) |
| PV 2 Energy | kWh | diagnostic | disabled | Per-string solar production, disabled by default (enable it for **Solar production**) |

PV 3 and PV 4 are not listed here, whether power, voltage, current or energy. They are *accessory* entities across the whole Stream family, so they exist only for a string the unit reports a reading for.

### What it deliberately does not get

No battery entities (state of charge, health, power, voltage, temperature, capacity, charge and discharge energy), no backup reserve sensor and no backup reserve number, no AC outlet binary sensors or outlet power, and none of the meter-dependent house flow values (Solar Power, Home Power, Grid Power, Home From Solar / Battery / Grid, Home Energy, Solar Energy). It has no Linked System Role sensor either.

Home Assistant keeps an entity in the registry once it has been created, even if a later release stops creating it. An entity this device can never fill would therefore sit at "unknown" forever on that installation, so it is not created in the first place.

## Overview

Battery SoC/SoH · signed battery power · battery charge/discharge power · **per-string solar power (PV 1-4)** · signed AC grid connection power ("Netz-Anschluss": negative=input, positive=output/feed-in) · AC outlet states and per-outlet power · AC voltage and frequency · battery temperature, capacity and cell voltage diagnostics · LED brightness diagnostics · **Numbers (Stream AC Pro `BK31`, Enhanced Mode):** Backup Reserve (3-95%), Max Charge SoC, Min Discharge SoC and LED Brightness · **Numbers (Stream Ultra `BK11` and Stream Ultra X `BK61`, Enhanced Mode):** LED Brightness, plus Max Charge SoC (50-100%) and Min Discharge SoC (0-30%), which Home Assistant writes to the main unit only (the app's writes were recorded on both models and went to the main unit). A unit gets the two limits once it has reported itself as main, and they are unavailable while another unit is main. The write from Home Assistant is confirmed on an Ultra X as the main unit in both directions, and for Max Charge SoC on an Ultra as the main unit (Min Discharge SoC shares the same command and was changed in the app) · **Stream AC Pro, Stream Ultra, Stream Ultra X and Stream Pro switches:** AC outlets 1 and 2 in Enhanced Mode (outlet 2 has not been recorded from the app on a Stream Ultra, but an owner has confirmed switching it from Home Assistant, and switching from Home Assistant has not been tried on a Stream Pro yet) · **Stream Ultra X switch:** Feed-in Control in Standard Mode (switching it off from Home Assistant is confirmed on a unit, switching it on has not been reported yet).

The Stream is treated as an AC-coupled battery. House, grid and total solar flow values depend on an EcoFlow-paired meter and are disabled by default as diagnostic entities. The hardware-confirmed AC Pro LED number reproduces the app's ConfigWrite field `384` with its `from="ios"` header; only subsequent live telemetry field `994` is treated as the actual brightness state. The AC Pro limit controls reproduce the app's grouped ConfigWrite containing its timestamp, charge limit, discharge limit and backup reserve. Raising the discharge limit also raises backup reserve to at least three percentage points above it, matching the behavior confirmed on hardware; lowering the discharge limit leaves backup reserve unchanged. The outlet switches reproduce the app's confirmed ConfigWrite fields `380` and `381` plus its required `from="ios"` header. On the Stream Ultra only field `380` has been recorded so far. An owner has switched outlet 2 (field `381`) on a Stream Ultra from Home Assistant, and the unit reported both states. On the Stream Ultra X both were recorded: field `381` from the Android app, field `380` from the iOS app. The unit acknowledged each write and then reported the relay state. On the Stream Pro the Android app was recorded writing field `381` (outlet 2 on) and field `380` (outlet 1 off and on). The unit acknowledged each write. Live telemetry reports the relay states through fields `980`/`982` and per-outlet power through `1210`/`1211`.

**Both modes are supported, and they differ in solar detail.** Standard Mode reads the Stream through the official Developer API (~30 s) and reports all four solar strings: PV 1 and PV 2 are enabled by default, PV 3 and PV 4 are disabled by default because only the larger units drive that many strings. Enhanced Mode updates faster (~3 s) and reports PV 1 and PV 2 with their input voltage and current, plus the power, voltage and current of strings 3 and 4. One owner compared those two readings with the app and reports that string 3 and string 4 are the right way round. Strings 3 and 4 are created only for a unit that actually reports them, rather than sitting at unknown for good on every other one. Only Enhanced Mode reports MOSFET Temp (Max), Battery Charge Capacity, Battery Discharge Capacity and the Unit Battery sensors except Unit Battery SOC, which Standard Mode also fills from the unit's `soc` reading. Standard Mode fills battery temperature, voltage, remaining, full and design capacity, the battery cycle count and the highest and lowest cell voltage and cell temperature when the unit sends them. It shows Grid Connection State when the unit reports that it is drawing from or feeding into the grid. These readings were observed on a STREAM Max, and feeding into the grid was also observed on a Stream Micro (`BK02`). Linked System Role, a diagnostic sensor for the role a unit reports in a linked system, is Enhanced Mode only. Controls differ by mode as well: the writable numbers and the AC outlet switches require Enhanced Mode, and the Feed-in Control switch of the Stream Ultra X is available in Standard Mode only.

All six models are recognized by serial prefix and appear under their correct model name: Stream AC Pro (`BK31`), Stream Ultra (`BK11`), Stream Pro (`BK12`), Stream Max (`BK41`), Stream AC (`BK51`), Stream Ultra X (`BK61`). The Stream Pro (`BK12`) has been seen in Enhanced Mode only. It has not been tried in Standard Mode. Its only writable controls are the two AC outlet switches in Enhanced Mode. Switching them from Home Assistant has not been tried yet. Which of the entities fill on it is not confirmed yet.

## Stream Micro overview

Per-string solar power, voltage and current for both strings · single-phase grid connection with voltage, current, frequency and power · grid connection state · the feed-in limit configured in the EcoFlow app · WiFi signal strength.

The Stream Micro feeds solar directly into the grid and has no battery and no AC outlets, so it gets a smaller entity set than the rest of the Stream family: no state of charge, no battery power or energy, no backup reserve and no outlet entities. Home Assistant keeps an entity in the registry once it has been created, so entities a device can never fill are not created in the first place.

**Modes.** The `BK01` is not exposed through the EcoFlow Developer API at all, so it needs the EcoFlow account sign-in (Enhanced Mode only). The `BK02` is listed under the same product name in the EcoFlow app and runs in Standard Mode. It sends its data in bursts over MQTT, and the regular poll fails for it.

**US model.** The STREAM Microinverter (US) (`N011`, 120 V / 60 Hz) has three solar inputs for four panel connectors. Its second and third connector share one input, which the integration shows as PV 3 Power, so it has no PV 2 entities. PV 3 and PV 4 are created once they report a reading and are disabled by default, like on the other Stream units. It is read-only and has been seen in Enhanced Mode only.
