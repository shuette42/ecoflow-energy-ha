# WAVE 3 - Entity Reference

Full list of all entities created for the EcoFlow WAVE 3 portable air conditioner (`AC71` series).

**Totals:** 19 sensors, 5 binary sensors, 5 switches, 6 numbers, 5 selects, 1 climate

The WAVE 3 reports through the account connection only, so it needs **Enhanced Mode**. The Developer API lists the unit but refuses every reading from it with error 1006, which means a Standard Mode entry cannot select it and its entities would never fill.

Nothing is polled. The device sends two messages by itself: the full status every 120 seconds, and a runtime block every 300 seconds carrying the temperatures inside the refrigerant loop, the supply voltage and current, and the firmware. While the unit is running it also pushes its input power roughly every 2 seconds.

Every control sends the frame the EcoFlow app sends for the same setting, one setting per frame, and the device answers with its new value in a push of its own, usually within 2 seconds. Home Assistant shows the requested value for 5 seconds and from then on what the device reports.

---

## Climate

| Entity | Default | Description |
|:---|:---:|:---|
| WAVE 3 | enabled | The whole unit as one thermostat card, under the device's own name rather than its own label |

The card's power toggle is the same standby the Power switch below sends: off puts the unit into standby, and turning it on again from off sends the power-on command first and the mode second, the same two frames a manual power-off from the app leaves behind. Cooling and heating map to Cool and Heat, fan to Fan only, dehumidify to Dry, and constant temperature to Heat/cool, where the card shows a band of two temperatures instead of one setpoint - the range the unit holds itself between.

The band can now be set from the card as a pair, which is the way the app itself writes it. In a recording of the app setting the band twelve times, both limits always travelled in one message and the device acknowledged each one straight away, naming the upper limit only. The lower limit is therefore confirmed by the unit's own next status report rather than by the acknowledgment, same as any other control here.

The sixteen individual controls below stay next to this card and are not replaced by it: an automation that only ever touches the fan speed, or a dashboard tile for just the target temperature, keeps using those directly.

The card sends the same writes those controls send, and it has been used against a unit: turning it on from off, setting the temperature band as a pair, setting a setpoint on its own, having a setpoint refused in a mode that does not take one, and turning it off again. The band was the one write whose frame had never left this integration before that test, and the device reported both new limits back 1.5 seconds later. Only one unit is on record, so a report of what your unit does with the card is welcome on [#161](https://github.com/shuette42/ecoflow-energy-ha/issues/161).

---

## Switches

| Entity | Default | Description |
|:---|:---:|:---|
| Power | enabled | On starts the unit. Off puts it into standby, which is what the button in the app does; the hard power-off is never sent. Reads back from the running flag |
| Buzzer | enabled | The beep on every key press |
| Automatic Drainage | enabled | Lets the unit pump out condensate on its own |
| Pet Care | enabled | The pet care alarm, with its threshold in Pet Care Warning Temperature |
| Do Not Disturb | enabled | Switches the unit's do-not-disturb mode on and off. The time window is set in the EcoFlow app; see the note below |

---

## Numbers

| Entity | Unit | Range | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Target Temperature | °C | 15.5 to 30, in steps of 0.5 | enabled | The setpoint of the mode that is running. Written in cooling and heating. Constant temperature shows its own setpoint here but is set through a band of two temperatures, now offered on the Climate card above; fan and dehumidify have no setpoint |
| Fan Speed | % | 20, 40, 60, 80 or 100 | enabled | The five steps the app offers. Refused in constant temperature mode, where the unit picks the speed itself |
| Target Humidity | % | 40 to 80 | enabled | The setpoint of dehumidify mode, and accepted in that mode only |
| Screen Brightness | % | 10 to 100 | enabled | Brightness of the unit's own display |
| Pet Care Warning Temperature | °C | 25 to 45 | enabled | The room temperature at which the pet care alarm triggers |
| Switch-off Timer | min | 0, or 5 to 1439 | enabled | Puts the unit into standby after this many minutes. 0 cancels the timer. Set only while the unit is running; see the note below |

---

## Selects

| Entity | Options | Default | Description |
|:---|:---|:---:|:---|
| Operating Mode | cooling, heating, fan, dehumidify, constant temperature | enabled | Switching the mode brings that mode's own setpoint, fan speed and submode with it |
| Operating Submode | none, normal, max, sleep, eco | enabled | Shown for every mode. Written in cooling and heating only, and only as max, sleep or eco, the three the app itself sends |
| Display Temperature | ambient, outlet | enabled | Which temperature the unit's display shows |
| Mood Light | off, on, screen time | enabled | The light strip; screen time means it follows the display |
| Screen Timeout | 10s, 30s, 1min, 5min, 10min, never | enabled | How long the display stays on after the last key press |

---

## Sensors

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Ambient Temperature | °C | - | enabled | The room temperature the unit measures |
| Ambient Humidity | % | - | enabled | The room humidity the unit measures |
| AC Input Power | W | - | enabled | What the unit draws from the mains right now |
| Outdoor Temperature | °C | - | enabled | The temperature on the exhaust side |
| AC Input Energy | kWh | - | enabled | Lifetime energy taken from the mains, integrated from the input power. Ready for the Energy Dashboard |
| Switch-off Time Remaining | min | - | enabled | Minutes left until the switch-off timer puts the unit into standby. 0 when no timer is set |
| Supply Air Temperature | °C | diagnostic | enabled | The air leaving the unit |
| Return Air Temperature | °C | diagnostic | enabled | The air entering the unit |
| AC Input Voltage | V | diagnostic | enabled | Mains voltage at the unit |
| AC Input Current | A | diagnostic | enabled | Mains current at the unit |
| Condenser Temperature | °C | diagnostic | disabled | Inside the refrigerant loop |
| Evaporator Temperature | °C | diagnostic | disabled | Inside the refrigerant loop |
| Compressor Discharge Temperature | °C | diagnostic | disabled | Inside the refrigerant loop |
| Battery | % | diagnostic | disabled | Charge of the add-on battery. See the note below on why it is off by default |
| Battery Voltage | V | diagnostic | disabled | Add-on battery |
| Battery Current | A | diagnostic | disabled | Add-on battery |
| Battery Power | W | diagnostic | disabled | Add-on battery |
| PV Input Power | W | diagnostic | disabled | Solar going into the unit |
| Condensate Water Level | - | diagnostic | disabled | Carries no unit. The only value ever observed is 0 |

---

## Binary Sensors

| Entity | Category | Default | Description |
|:---|:---:|:---:|:---|
| AC Input Connected | diagnostic | enabled | Whether it is plugged into the mains |
| Fault | diagnostic | enabled | The unit reports a fault |
| Draining | diagnostic | enabled | The unit is pumping out condensate |
| Pet Care Alarm | diagnostic | disabled | The pet care alarm has triggered |
| Battery Communication Error | diagnostic | disabled | Reads on for every unit without an add-on battery, which is why it is off by default |

---

## Notes

### Four of the values belong to the mode that is running

Target Temperature, Fan Speed, Target Humidity and Operating Submode are the values of the currently active mode. The device keeps a separate set for each mode, so switching from cooling to heating changes all four at once, and Home Assistant follows within one push. A setpoint you saw in cooling is not lost when you switch away; it simply is not the one being reported any more.

The submode presets carry their own values. Choosing sleep or max also sets that preset's temperature and fan speed (sleep in cooling set 26 °C and 20 % on the unit here), and writing a temperature or a fan speed afterwards leaves the preset, so the submode reads normal again. That is the device's own behaviour, the app does the same.

A write goes to the running mode as well. That is why a setpoint is refused outside cooling and heating, a humidity target outside dehumidify, and a fan speed in constant temperature: the app does not offer those either, and the one it does offer differently, the constant temperature band, is set through the Climate card instead. The refusal arrives as an error on the entity naming the reason, and nothing is sent to the device.

### Switch-off timer and Do Not Disturb

The Switch-off Timer counts in minutes. 0 cancels it, otherwise the unit takes 5 to 1439 minutes, the same range the EcoFlow app offers; any other value is refused with an error and nothing is sent. The timer can only be set while the unit is running. In the app's own traffic every timer write went out with the unit running, and when the unit goes into standby it clears the timer by itself, so Switch-off Timer and Switch-off Time Remaining both read 0 again. Switch-off Time Remaining is the countdown the unit reports, about once a minute.

Do Not Disturb only switches the mode on and off. The time window is the one the unit reports, and it is set in the EcoFlow app; Home Assistant sends that same window back unchanged with every switch, exactly as the app does. A unit on which the setting was never opened in the app still reports a default window (21:00 to 07:00 on the unit here), and switching on uses that one. Right after a restart the switch answers "cannot be set yet" until the unit has sent its next full status, at most two minutes later.

### What the energy counter samples

AC Input Energy is integrated from AC Input Power at whatever rate the device sends that power. That is every 2 seconds while the unit runs, measured with the EcoFlow app closed as well as open, and every 120 seconds in standby, where the draw is under a watt.

### Why the battery entities are off by default

The add-on battery is optional. A unit without one still reports the battery fields, and reports them as zero, which reads as a flat battery rather than as an absent one. The battery communication alarm on the same unit reads on for the same reason. All five stay disabled by default; if your unit has the battery, enable them under **Settings > Devices & services > Entities**.

### If you installed the first pre-release

v1.20.0-beta.1 shipped the WAVE 3 read-only, with Operating Mode, Target Temperature, Fan Speed, Operating Submode, Target Humidity and Screen Brightness as sensors and Running as a binary sensor. Those seven are the controls now, under the same identifiers, so on the first start after the update the old sensor entities are removed and the number, select and switch entities take their place. A dashboard or automation that referred to one of them by entity id needs the new domain, for example `select.` instead of `sensor.` for the operating mode.

### One unit on record

Everything here was measured on a single WAVE 3. If you own one of the other AC71 variants and something reads differently, or an entity stays empty that should not, please say so on [#161](https://github.com/shuette42/ecoflow-energy-ha/issues/161).
