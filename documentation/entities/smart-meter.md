# Smart Meter - Entity Reference

Full list of all entities created for the EcoFlow Smart Meter (`BK21`) and Smart Meter Dual CT (`ES81`).

**Totals:** 28 sensors, 3 binary sensors (18 sensors on `BK21`, 27 sensors on `ES81`)

> Entities marked with *disabled* are available but hidden by default. Enable them in **Settings > Devices > EcoFlow Smart Meter > Entities**.

The meter is read-only. It reports through the account connection only, so it needs **Enhanced Mode**; the Developer API answers for it with an empty response, which is why a Standard Mode setup skips it and says so in the log.

## Smart Meter Dual CT (ES81)

The Dual CT uses 27 of the 28 sensors and all 3 binary sensors listed below and appears as its own Home Assistant device named Smart Meter Dual CT. It requires **Enhanced Mode**. The Power Factor entity is excluded for ES81 because the unit read 0.0 in every full report recorded so far. Besides the grid measurements, **Solar Clamp Power** reports what a solar clamp on the second CT channel measures. The entity is created once that clamp reads non-zero and is kept from then on, so a unit without a solar clamp does not get it. After a restart or a reconnect it shows unknown until the meter reports the clamp again. Wi-Fi signal diagnostics are not exposed.

**CT2 Phase A Power**, **CT2 Phase B Power** and **CT2 Phase C Power** show the three phases of the second CT one by one, so its clamps can also measure single house circuits. Each is created once its phase reads non-zero, and behaves like Solar Clamp Power after a restart or a reconnect.

**Each phase of the second CT also has two energy counters**, one for the energy consumed and one for the energy generated. They are lifetime counters the meter keeps itself. Both only rise, so a clamp on a house circuit can go straight into the Energy Dashboard as an individual device. A counter is created once it reads non-zero, so a circuit that never feeds in gets no generated counter. The consumed counters were followed across local midnight on one unit and none of them reset. For the generated counters, that they do not reset rests on the multi-day values of a recorded solar installation, not on a midnight check. **CT2 Phase A Generated Energy** has not been seen with a non-zero value on hardware yet; it is mapped from the order of the other five.

**The sign differs from Solar Clamp Power.** The three phase sensors keep the sign the meter sends, like the grid phases: positive while the clamped circuit consumes, negative while it feeds in. Solar Clamp Power is their total with the sign turned around, so that solar production reads positive. With clamps on house circuits the phase sensors are therefore positive and Solar Clamp Power is negative.

**Single-phase installations:** when Phase B Voltage and Phase C Voltage show about 120 V instead of about 240 V, phases B and C of the second CT read roughly half of the real power, and their energy counters rise at that same rate. This was measured on one single-phase unit with a kettle: 2837 W more on the grid, about 1405 W more on phase B. Phase A was right. The integration passes the readings on as the meter sends them and does not correct them.

A linked STREAM shows the same clamp in its Third-Party Solar Power. The STREAM also keeps its own lifetime counter for it, Third-Party Solar Energy. If you have both devices, add **either** the STREAM's **Third-Party Solar Energy** **or** the meter's **CT2 Phase A Generated Energy**, **CT2 Phase B Generated Energy** and **CT2 Phase C Generated Energy** to the solar production slot of the Energy Dashboard, not both. They measure the same clamps, so adding both counts the solar energy twice.

The import and export counter values can differ from the app. Choose one source for overlapping grid readings when a linked STREAM also exposes the meter's measurements.

The phases are keyed L1, L2 and L3 on the wire and lettered A, B and C in the EcoFlow app. The entity names follow the app.

---

## Sensors

| Entity | Unit | Category | Default | Description |
|:---|:---:|:---:|:---:|:---|
| Grid Power | W | - | enabled | Total power at the grid connection, the figure the app shows |
| Phase A Power | W | - | enabled | Active power on phase A |
| Phase B Power | W | - | enabled | Active power on phase B |
| Phase C Power | W | - | enabled | Active power on phase C |
| Solar Clamp Power | W | - | *accessory* | `ES81` only. Power measured by the solar clamp, positive while the panels produce. Created once the clamp reads non-zero |
| CT2 Phase A Power | W | - | *accessory* | `ES81` only. Power on phase A of the second CT, positive while the clamped circuit consumes, negative while it feeds in. Created once it reads non-zero |
| CT2 Phase B Power | W | - | *accessory* | `ES81` only. Power on phase B of the second CT, positive while the clamped circuit consumes, negative while it feeds in. Created once it reads non-zero |
| CT2 Phase C Power | W | - | *accessory* | `ES81` only. Power on phase C of the second CT, positive while the clamped circuit consumes, negative while it feeds in. Created once it reads non-zero |
| Phase A Voltage | V | - | enabled | Line voltage on phase A |
| Phase B Voltage | V | - | enabled | Line voltage on phase B |
| Phase C Voltage | V | - | enabled | Line voltage on phase C |
| Phase A Current | A | - | enabled | Current on phase A |
| Phase B Current | A | - | enabled | Current on phase B |
| Phase C Current | A | - | enabled | Current on phase C |
| Power Factor | - | diagnostic | enabled | Power factor at the grid connection, see the note below |
| Grid Connection State | - | diagnostic | enabled | Drawing from the grid, feeding into it, not connected, or invalid |

## Sensors - Energy Dashboard

| Entity | Unit | Default | Description |
|:---|:---:|:---:|:---|
| Grid Import Energy | Wh | enabled | Lifetime counter, energy drawn from the grid |
| Grid Export Energy | Wh | enabled | Lifetime counter, energy fed back into the grid |
| Grid Net Energy | Wh | enabled | Lifetime counter, import minus export |
| Phase A Net Energy | Wh | enabled | Lifetime counter, phase A import minus export |
| Phase B Net Energy | Wh | enabled | Lifetime counter, phase B import minus export |
| Phase C Net Energy | Wh | enabled | Lifetime counter, phase C import minus export |
| CT2 Phase A Consumed Energy | Wh | *accessory* | `ES81` only. Lifetime counter, energy consumed on phase A of the second CT. Created once it reads non-zero |
| CT2 Phase B Consumed Energy | Wh | *accessory* | `ES81` only. Lifetime counter, energy consumed on phase B of the second CT. Created once it reads non-zero |
| CT2 Phase C Consumed Energy | Wh | *accessory* | `ES81` only. Lifetime counter, energy consumed on phase C of the second CT. Created once it reads non-zero |
| CT2 Phase A Generated Energy | Wh | *accessory* | `ES81` only. Lifetime counter, energy generated on phase A of the second CT. Created once it reads non-zero |
| CT2 Phase B Generated Energy | Wh | *accessory* | `ES81` only. Lifetime counter, energy generated on phase B of the second CT. Created once it reads non-zero |
| CT2 Phase C Generated Energy | Wh | *accessory* | `ES81` only. Lifetime counter, energy generated on phase C of the second CT. Created once it reads non-zero |

> **Grid Import Energy** and **Grid Export Energy** are the two entities for the Energy Dashboard, on the grid consumption and return-to-grid slots. Both are lifetime counters the meter keeps itself, so they survive restarts and gaps without being rebuilt from power readings. **Grid Net Energy** and the three phase figures are import minus export, so they fall whenever the house feeds power back into the grid. That is a real reading, not a fault, which is exactly why these four are published as a plain total and not as a monotonic one, and why they do not belong in the dashboard's grid slots.

---

## Binary Sensors

| Entity | Category | Default | Description |
|:---|:---:|:---:|:---|
| Phase A Connected | diagnostic | enabled | Whether the meter sees phase A |
| Phase B Connected | diagnostic | enabled | Whether the meter sees phase B |
| Phase C Connected | diagnostic | enabled | Whether the meter sees phase C |

---

## Controls

None. The meter measures and reports; it has nothing to set.

---

## Notes

The recording notes below describe the original BK21 qualification.

**Where the readings come from.** Support was built from a recording an owner took on 2026-08-31 with the EcoFlow app open beside it, and the values above match what the app showed at that moment: 407 W total, 318 W on phase B and 89 W on phase C with phase A idle, and 1345 Wh imported. The meter sends a short frame every few seconds and a full one less often; voltages, currents, the power factor and the connection flags only appear in the full frames, so those entities update more slowly than the power readings. A second recording of 18 hours and 40 minutes spanning local midnight, together with a short deliberate export test, settled the six energy counters: none of them reset at midnight, and the export test moved only the export counter and the exporting phase's net figure.

**No daily counter is on the wire.** All six grid energy entities are lifetime counters; the meter does not send anything that resets at midnight. The midnight recording showed every counter holding its value across the reset point instead of dropping back to zero. Owners who want a daily figure can derive one from **Grid Import Energy** with the Energy Dashboard's own daily view or a Utility Meter helper.

**Grid Export Energy is a genuine counter, not a derived value.** It stays at zero on an installation that has never fed power back into the grid. During the export test it climbed from 25 Wh to 28 Wh while the exporting phase's own net figure fell, and the app agreed on the import, export and net figures at that moment. **Grid Connection State** already reports feeding into the grid on its own, so together the two show both that export happened and how much.

**Power Factor reads unknown while power flows.** The field is sent in every full frame and was zero throughout both recordings, on two separate installations, with power and current non-zero at the time. A power factor of zero while several hundred watts are flowing is not a value the meter can have measured, so the field is empty rather than measured, and an impossible number is worse than none. The entity is kept and reports nothing in that case. A zero while no power flows is left alone, because then there is nothing it contradicts, and the entity stays the cheapest way for an owner to see whether it ever moves.

**Readings that are defined but never sent.** The meter's message also has room for reactive power, apparent power and a signal strength value. None of them appeared once in the recording, so none of them became entities. A recording from a second installation is what settles whether they exist on other units or nowhere at all.
