# Documentation

User-facing documentation for the EcoFlow Energy integration.

For installation and quick-start, see the main [README](../README.md). The [supported devices](supported-devices.md) table lists every serial prefix with its connection and update rate.

## Entity Reference

Complete list of all sensors, switches, numbers, and binary sensors per device:

- [PowerOcean](entities/powerocean.md) - 334 sensors, 69 binary sensors, 69 numbers on an `HJ31` (68 on every other model, without the LED Brightness number), 67 switches, 3 selects, all controls in Enhanced Mode only (`HJ31`, `HJ32`, `HJ35`, `HJ36`, `HJ37`, `J32B`, `J327`, `J329`, `J32D`, `J32E`, the Plus variants `R371`, `R372`, `R373`, `R374`, `HJ3C`, and the DC Fit `HC31`) on an account entry. A Local (Modbus/TCP) entry for a three-phase PowerOcean has 31 sensors, 4 binary sensors, 3 numbers, 1 select and 1 switch
- [Delta 2 Max](entities/delta-2-max.md) - 94 sensors, 4 binary sensors, 7 switches, 8 numbers (`R351`, `R331`)
- [Delta 3 Max Plus](entities/delta-3-max-plus.md) - 47 sensors, 7 switches, 4 numbers, 5 selects (`D3M1`, `D3N1`, `P321`, `P231`, `P322`, `P351`), plus 3 switches, 3 numbers and 1 binary sensor for port priority on `D3M` serials, and a USB output switch on `P231` and `P351` in Enhanced Mode
- [DELTA 3 Ultra Plus](entities/delta-3-max-plus.md) - 42 sensors and 4 binary sensors, read-only, Enhanced Mode (`D511`)
- [Smart Plug](entities/smart-plug.md) - 11 sensors, 1 binary sensor, 1 switch, 2 numbers (`HW52`)
- [Stream](entities/stream.md) - 68 sensors, 2 binary sensors, 0 numbers (`BK11`, `BK12`, `BK31`, `BK41`, `BK51`, `BK61`), plus 4 numbers on `BK31`, the LED Brightness number on `BK11` and `BK61` (Enhanced Mode), and the Max Charge SoC and Min Discharge SoC numbers on `BK11` and `BK61` (Enhanced Mode, on the main unit only), a Backup Reserve number on `BK61` (Enhanced Mode, main unit only, not beside a STREAM 5000 or STREAM AC 5000), 2 outlet switches on `BK31`, `BK11`, `BK12` and `BK61` (Enhanced Mode), 1 feed-in switch on `BK61` (Standard Mode), and one switch per scheduled task, and 1 Work Mode select on `BK11` (Enhanced Mode, main unit only)
- [Stream AC Pro outlet notes](entities/stream-ac-pro.md) - Enhanced Mode outlet controls and telemetry (`BK31`)
- [Stream Micro](entities/stream.md#stream-micro-bk01-bk02) - 25 sensors (`BK01`, `BK02`), 21 on the US model (`N011`) - a grid-tie inverter without a battery, so it gets a reduced version of the Stream entity set
- [PowerStream](entities/powerstream.md) - 25 sensors (`HW51`) - a microinverter, read-only, Standard Mode only
- [STREAM AC 5000](entities/stream-ac-5000.md) - 77 sensors, 2 binary sensors, 2 switches, 7 numbers, 1 select (`ES22` and `ES21`) - shares the Stream name but not the Stream protocol, so it has its own parser and entity set
- [Smart Meter](entities/smart-meter.md) - 18 sensors, 3 binary sensors (`BK21`) - a grid meter, read-only, Enhanced Mode only
- [Smart Meter Dual CT](entities/smart-meter.md#smart-meter-dual-ct-es81) - 27 sensors, 3 binary sensors (`ES81`) - a grid meter, read-only, Enhanced Mode only
- [Solar Tracker](entities/solar-tracker.md) - 6 sensors (`HZ31` and `S02F`) - one product under two serial prefixes, read-only in this release, Enhanced Mode only
- [WAVE 3](entities/wave-3.md) - 19 sensors, 5 binary sensors, 5 switches, 6 numbers, 5 selects, 1 climate (`AC71`) - a portable air conditioner, Enhanced Mode only
- [PowerPulse 2](entities/powerpulse-2.md) - 21 sensors, 1 binary sensor, 6 numbers, 2 selects, 5 switches, 2 buttons (`C376`, `C374`) - a wallbox, no PowerOcean required for the readings. Start and stop work with no PowerOcean or exactly one in the same integration entry. With exactly one PowerOcean, the maximum current, the solar minimum and custom charging currents, the charging mode, the phase setting, Continuous Charging, Block Battery Discharge, Plug-and-Play, the screen and the LED indicator, and their brightness can be set. With none, the charging current can. Enhanced Mode only
- [PowerPulse 2](entities/powerpulse-2.md) - 21 sensors, 1 binary sensor (`C371`) - the same readings as the `C376` and `C374`. With no PowerOcean it has 2 buttons and 1 number (start, stop and charging current); with one PowerOcean it has 3 numbers, 1 select and 2 buttons. Enhanced Mode only
- [Ocean 2](entities/ocean-2.md) - 54 sensors (55 on `RE17` and `RE42`, 39 on `RE16`) plus 12 per battery module (`RE11`, `RE16`, `RE17`, `RE41`, `RE42`, `RE43`) - a home battery, read-only apart from a Backup Reserve number on the `RE11`, `RE16`, `RE41` and `RE43` and a Storm Guard switch on the `RE11`, `RE16` and `RE41`, Enhanced Mode only
- [OCEAN Smart Electrical Panel 40](entities/smart-panel-40.md) - 19 sensors plus 3 sensors and 1 binary sensor per circuit, plus up to 40 switches for controllable 1- and 2-pole circuits on `HR61` (connected equipment circuits excluded; `HR62` remains read-only) - a US split-phase load panel, Enhanced Mode only
- [OCEAN Pro](entities/ocean-pro.md) - 32 sensors (`HR51`) - a home inverter and battery, recorded so far only in an installation with the Smart Electrical Panel 40, read-only, Enhanced Mode only
- [DELTA Pro Ultra](entities/delta-pro-ultra.md) - 21 sensors plus 2 per battery pack (`Y711`) - a home backup power station, read-only, Enhanced Mode only
- [DELTA Pro](entities/delta-pro.md) - 45 sensors, 7 binary sensors (`DCAB`) - read-only, Standard Mode only
- [Smart Home Panel 2](entities/smart-home-panel-2.md) - 9 sensors plus 2 sensors and 1 binary sensor per circuit, and 1 sensor per storage channel (`HD31`) - a US split-phase load panel with battery backup, read-only, Enhanced Mode only
- [RIVER 3](entities/delta-3-max-plus.md) - 33 sensors and 1 binary sensor (`R655`, `R653`) - a portable power station that reports through the Delta 3 messages. It gets the Delta 3 sensors its recorded frames confirm: battery level, input, output, AC input, USB-C and USB-A power, solar input power and solar energy, AC input and output energy, charge state, remaining times and the battery readings, plus whether the AC output is on. Read-only, Enhanced Mode only, with no switches, numbers or selects. The `R653` recording only caught idle moments at 98 to 100 %, so load readings and the AC output on state rest on the `R655` until confirmed on an `R653`
- [RIVER 3 Plus](entities/delta-3-max-plus.md) - 33 sensors and 1 binary sensor (`R631`) - sends the same Delta 3 messages as the RIVER 3 and gets the same sensors, plus whether the AC output is on. Read-only, Enhanced Mode only, with no switches, numbers or selects
- [RIVER 3 Plus Wireless](entities/delta-3-max-plus.md) - 33 sensors and 1 binary sensor (`R635`) - added from an owner's diagnostics download. It gets the same sensors and the same AC Output binary sensor as the RIVER 3 Plus. Solar input, USB-C and USB-A power, charge state, remaining times and the AC output state have not been seen on an R635 yet, because they were not in the short recording. Read-only, Enhanced Mode only, with no switches, numbers or selects
- [RIVER 2 Max](entities/delta-2-max.md#river-2-max) - 13 sensors (`R611`) - a portable power station that reports through the Delta 2 messages. It gets the Delta 2 sensors its recorded frames confirm: battery level, input and output totals, AC input and output power, USB-C (Type-C 1) and USB-A (USB 1) power, AC input and output voltage, AC output frequency, the AC input and output energy, and Remaining Time on battery. Read-only, recorded in Enhanced Mode (Standard Mode is untested), with no switches, numbers or selects

Counts are the device-specific entity definitions. Every account entry additionally exposes 2 universal diagnostic sensors (connection status and active mode) that are not included above. A Local entry exposes only the active mode sensor.

## Architecture

- [Architecture decisions](architecture/decisions.md) - the decision register (`ADR-NNN`) that code comments and tests cite: what was decided, why, what was rejected, and what it changed in the code. Start with [architecture/README.md](architecture/README.md) for how to read it.

## Guides

- [Moving from another EcoFlow integration](migration-from-another-integration.md) - what carries over, what has to be re-pointed by hand, and an order of steps that keeps the old entities running until the new ones are confirmed
- [Adding your device](add-your-device.md) - every file a new device touches, with the WAVE 3 as the worked example, and the four things a contributor cannot guess: the capture, the scaling, the read-back, the mode
- [A caravan on a limited campsite hookup](guides/caravan-limited-shore-power.md) - buffering a small pillar fuse with a Delta and a smart plug, the charge power regulation that keeps the plug from tripping, and the load shedding that keeps the lights on when it does anyway
- [Charging an electric car from solar surplus](guides/pv-surplus-ev-charging.md) - a package that hands PowerOcean surplus to a third-party wallbox, with the one number that decides between the car and the home battery, why the thresholds sit above the 6 A floor, and why a PowerPulse owner does not need any of it
- [Blueprints: three automations you import with one click](guides/blueprints.md) - charge when power is cheap, surplus solar to the car and ready before the storm: the devices each one fits, what you pick, and the cautions that come with it
- [Connecting a PowerOcean locally over Modbus](guides/powerocean-local-modbus.md) - the Local connection for a three-phase PowerOcean: what EcoFlow support has to enable, what it shows and leaves out, the Modbus Control switch, the numbers and the battery mode it can set, why three energy sensors are separate, and how to switch with Reconfigure
- [Running a PowerOcean with Predbat](guides/powerocean-predbat.md) - charging a PowerOcean battery from Predbat in Enhanced mode: the daily energy helpers, the scripts that switch an EcoFlow schedule, the `apps.yaml` inverter section, and what the guide leaves out (export control)
- [Connection modes](guides/connection-modes.md) - Standard, Enhanced and Local compared, with the serial prefixes that need the account sign-in
- [Energy Dashboard](guides/energy-dashboard.md) - which sensor goes into which slot, per device
- [Automation examples](guides/automation-examples.md) - ready-made automations for the battery, the backup reserve and the work mode
- [How it works](guides/how-it-works.md) - the design decisions, connection recovery, integration options, known limitations and removal
- [Troubleshooting](guides/troubleshooting.md) - no entities, no data updates, the local connection, credentials, diagnostics
- [Upgrading](guides/upgrading.md) - notes for owners who upgrade
