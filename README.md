![EcoFlow Energy. Your solar, battery and home. In Home Assistant, in your hands. A house at dusk with solar panels on the roof, a home battery on the wall by the front door and an electric car in the driveway. A glowing line of light runs from the roof panels down to the battery.](./images/hero.webp)

Your [EcoFlow](https://www.ecoflow.com) solar, battery and power stations, right on your Home Assistant dashboard. See where your power goes, change settings on supported devices, and build automations that fit your day.

![Four illustrated tiles: a home battery on a house wall, solar panels on a balcony, a power station with a lamp, and a car at a charging post. The captions read Home battery, Balcony solar, Power station and EV charging.](./images/devices.webp)

<!-- ha-marketplace:exclude-start -->
[![Add to Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=shuette42&repository=ecoflow-energy-ha&category=integration)
<!-- ha-marketplace:exclude-end -->

This is an unofficial community project. It is not affiliated with or endorsed by EcoFlow.

## See where your power goes

![A house in daylight with solar panels on the roof, a home battery by the front door and a car in the driveway. A line of light runs from the roof down to the battery.](./images/see.webp)

Live power from your solar panels, your battery, the grid and your home. The numbers fit straight into the Home Assistant Energy Dashboard ([how to set it up](documentation/guides/energy-dashboard.md)). The integration is available in English, German, French, Italian, Dutch and Polish. Values update about every 3 seconds in Enhanced Mode and about every 30 seconds in Standard Mode.

## Take control from your dashboard

![A tablet showing a battery level, a slider and three large buttons, Charge, Hold and Discharge, with Charge lit. Next to it a house at dusk with solar panels and a home battery.](./images/control.webp)

*The buttons in the picture are the Battery Mode of a three-phase PowerOcean in Local mode. Other devices offer other controls, listed below.*

Switch an outlet or set your backup reserve, depending on your device. The table below shows what yours can do, and the same controls can be used in your automations.

| Device | Mode | What you can do |
|:---|:---|:---|
| PowerOcean | Enhanced | Set the backup reserve, the solar surplus threshold and the work mode (Self-use or AI Schedule). Switch the charge and feed-in schedules you made in the EcoFlow app on or off and set their power |
| PowerOcean, three-phase | Local | Choose the battery mode (Automatic, Hold, Charge, Discharge), set battery power from -5000 to 5000 W, the backup reserve and the indicator brightness |
| PowerOcean add-ons: PowerGlow heating rod, PowerPulse wallbox | Enhanced | Heating rod: target power, temperature and mode. Wallbox: charging mode, switches, start and stop |
| PowerPulse 2 wallbox | Enhanced | Start and stop charging. Next to one PowerOcean also charging mode, current limits, phase, screen and light settings |
| Delta 2 Max | Standard, Enhanced | AC, DC and 12 V outputs, beeper, X-Boost, AC charge speed (200 to 2400 W), charge limits, screen and timeouts |
| Delta 3, Delta 3 Max Plus | Standard, Enhanced | AC and 12 V outputs, backup reserve, X-Boost, beeper, charge limits. Enhanced adds AC charge power, screen timeout, idle shutdowns and the USB output of the `P231` and `P351` |
| Smart Plug | Standard, Enhanced | Plug on or off, LED brightness, power limit (0 to 2500 W) |
| Stream AC Pro (`BK31`) | Enhanced | AC outlets 1 and 2, max charge and min discharge limits, backup reserve, LED brightness |
| Stream Ultra (`BK11`) | Enhanced | AC outlets 1 and 2, LED brightness, max charge and min discharge limits (main unit only). Also on the main unit: scheduled tasks on or off, work mode |
| Stream Pro (`BK12`) | Enhanced | AC outlets 1 and 2 |
| Stream Ultra X (`BK61`) | Standard, Enhanced | Standard: Feed-in Control switch. Enhanced: AC outlets 1 and 2, LED brightness, max charge and min discharge limits (main unit only), backup reserve (main unit only, not beside a STREAM 5000 or STREAM AC 5000) |
| STREAM AC 5000, STREAM 5000 | Enhanced | Work mode, scheduled charge and discharge power, charge limits, backup reserve, backup socket, grid power limits, a switch for each task the unit reports |
| WAVE 3 | Enhanced | Power, mode, target temperature, fan, humidity, display, light, switch-off timer and Do Not Disturb, also as a Home Assistant climate entity |
| Ocean 2 (`RE11`, `RE16`, `RE17`) | Enhanced | Backup reserve, and Storm Guard on the `RE11` and `RE16` |
| Ocean 2 (`RE41`, `RE43`) | Enhanced | Backup reserve, and Storm Guard on the `RE41` |
| OCEAN Smart Electrical Panel 40 (`HR61`) | Enhanced | Switch controllable 1-pole and 2-pole circuits on or off (connected equipment circuits stay read-only) |

Enhanced means you sign in with your EcoFlow account, Standard uses free developer keys, Local needs no account (see "Which connection do I need?" below). Local control was measured on one unit. While Modbus Control is on, the EcoFlow app is locked.

Everything else is read only for now: Stream Micro, PowerStream, Smart Meter, Solar Tracker, OCEAN Pro, OCEAN Smart Panel (`HR62`), Smart Home Panel 2, DELTA Pro, DELTA Pro Ultra, DELTA 3 Ultra Plus, the RIVER 3 family and the RIVER 2 Max.

## Automate it your way

![A house at night under a crescent moon. An electric car stands in the driveway, plugged into a wall box, and a green line of light runs from the home battery by the front door along the garden path.](./images/automate.webp)

Home Assistant can use your tariff and the weather in the rules you set. Now it can act on your EcoFlow system too.

- **Charge when power is cheap.** Your tariff drops after midnight. Home Assistant switches on the charge schedules you made in the EcoFlow app, and off again when the price rises. [Predbat guide](documentation/guides/powerocean-predbat.md), [examples](documentation/guides/automation-examples.md). [Import it as a blueprint](documentation/guides/blueprints.md#charge-when-power-is-cheap).
- **Surplus solar to the car.** The sun is out and the house needs less than the roof makes. The PowerOcean surplus goes to your wallbox. [Charging an electric car from solar surplus](documentation/guides/pv-surplus-ev-charging.md). [Import it as a blueprint](documentation/guides/blueprints.md#surplus-solar-to-the-car).
- **Ready before the storm.** A storm is in tomorrow's forecast. Your automation raises the backup reserve, or switches on Storm Guard where your Ocean 2 has it. [Import it as a blueprint](documentation/guides/blueprints.md#ready-before-the-storm). On a small campsite hookup, see the [caravan guide](documentation/guides/caravan-limited-shore-power.md).

## Does it work with my device?

Most likely, if it is on this list. Read only means you can see the values but not change them.

- **Home batteries and inverters:** PowerOcean and PowerOcean Plus, Ocean 2, OCEAN Smart Electrical Panel 40 (`HR61`), STREAM AC 5000 and STREAM 5000, the Stream family (AC Pro, Ultra, Ultra X, Pro, Max, AC). Read only: OCEAN Pro, OCEAN Smart Panel (`HR62`), Smart Home Panel 2.
- **Power stations:** Delta 2 Max, Delta 3 and Delta 3 Max Plus. Read only: DELTA Pro, DELTA 3 Ultra Plus, DELTA Pro Ultra, RIVER 3 family, RIVER 2 Max. Other Delta models such as the Delta 2 and Delta Max should work with the Delta 2 Max sensors.
- **Plugs, climate and car charging:** Smart Plug, WAVE 3, PowerPulse 2.
- **Solar and meters, read only:** Stream Micro, PowerStream, Smart Meter, Smart Meter Dual CT, Solar Tracker.

The full table with serial numbers and update rates is in [supported devices](documentation/supported-devices.md). Each device has its own page with every entity, see the [entity reference](documentation/README.md).

## Which connection do I need?

| Connection | What you need | Good to know |
|:---|:---|:---|
| **Standard** | Free developer keys from [developer.ecoflow.com](https://developer.ecoflow.com) | The official EcoFlow route, about 30 seconds. Some devices cannot be linked to a key |
| **Enhanced** | Your EcoFlow email and password | About 3 seconds, and the only way for many devices. Unofficial, it may change without notice |
| **Local** | A three-phase PowerOcean, and EcoFlow support must switch on Modbus first | No account and no cloud, about 2 seconds |

Standard and Enhanced use the EcoFlow cloud. **PowerOcean: use Enhanced.** Details in [connection modes](documentation/guides/connection-modes.md).

## Install

1. **Install.** On Home Assistant 2026.11 or newer open the Marketplace, search for **EcoFlow Energy** and select **Install**. On older versions install it through HACS, then restart Home Assistant. Home Assistant 2025.6 or newer is needed. Manual install: copy `custom_components/ecoflow_energy/` into your `config/custom_components/` and restart.
2. **Add the integration.** Settings > Devices & services > Add integration > **EcoFlow Energy**.
3. **Pick your connection** and sign in. Your devices appear on their own.

Coming from another EcoFlow integration? Both can run side by side while you switch, see [moving from another integration](documentation/migration-from-another-integration.md).

**Remove.** Open **Settings > Devices & services > EcoFlow Energy**, select the three dots on the entry and choose **Delete** (this also clears any local PowerPulse charging history). Then remove **EcoFlow Energy** in the Home Assistant Marketplace or HACS and restart Home Assistant.

## Help

- Something not working? [Troubleshooting](documentation/guides/troubleshooting.md). To report a bug, download the diagnostics (Settings > Devices & services > EcoFlow Energy > three dots > Download diagnostics) and attach them to an [issue](https://github.com/shuette42/ecoflow-energy-ha/issues/new/choose).
- Questions and wishes: [Discussions](https://github.com/shuette42/ecoflow-energy-ha/discussions). [SUPPORT.md](SUPPORT.md) says what goes where.
- How it works and what happens when the connection drops: [how it works](documentation/guides/how-it-works.md). Upgrade notes: [upgrading](documentation/guides/upgrading.md), [CHANGELOG.md](CHANGELOG.md).
- Who may use a control is decided by Home Assistant, so give its user accounts only to people you trust with your devices.

<!-- ha-marketplace:exclude-start -->
**MIT License**, [Contributing](CONTRIBUTING.md) welcome. Made by [huette.ai](https://huette.ai). When it has to work.

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-30D158?style=for-the-badge&logo=buy-me-a-coffee&logoColor=white)](https://www.buymeacoffee.com/shuette)

[![version](https://img.shields.io/github/v/release/shuette42/ecoflow-energy-ha?style=flat&label=version&labelColor=232B55&color=FFB23F)](https://github.com/shuette42/ecoflow-energy-ha/releases)
<!-- ha-marketplace:exclude-end -->
