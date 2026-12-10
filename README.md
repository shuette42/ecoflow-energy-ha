![EcoFlow Energy. Your solar, battery and home. In Home Assistant, in your hands. A small house with solar panels, a home battery and an electric car at dusk, with a glowing line of light running from the roof to the battery.](./images/hero.webp)

See your EcoFlow solar, battery and power stations in Home Assistant, and control them too.

![Four illustrated tiles: Home battery, Balcony solar, Power station and EV charging.](./images/devices.webp)

<!-- ha-marketplace:exclude-start -->
[![Add to Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=shuette42&repository=ecoflow-energy-ha&category=integration)
<!-- ha-marketplace:exclude-end -->

This is an unofficial community project. It is not affiliated with or endorsed by EcoFlow.

## What you can see

![A sunny day on a house with solar panels, a home battery and a power station, with light flowing between them.](./images/see.webp)

Live power from your solar panels, your battery, the grid and your home. The numbers fit straight into the Home Assistant Energy Dashboard ([how to set it up](documentation/guides/energy-dashboard.md)). Everything is shown in English, German, French, Italian, Dutch and Polish. In Enhanced Mode values update about every 3 seconds, in Standard Mode about every 30 seconds.

## What you can control

![A tablet showing three large buttons, Charge, Hold and Discharge, in front of a house with a home battery. These buttons are the Battery Mode of a three-phase PowerOcean in Local mode.](./images/control.webp)

*The buttons in the picture are the Battery Mode of a three-phase PowerOcean in Local mode. Other devices offer other controls, listed below.*

"Enhanced" means you sign in with your EcoFlow account. "Standard" means you use free developer keys. "Local" talks to your PowerOcean inside your own network. Which one you need is explained under "Which connection do I need?" below.

| Device | Mode | You can control |
|:---|:---|:---|
| PowerOcean | Enhanced | Backup reserve, solar surplus threshold, work mode (Self-use or AI Schedule), and switch on or off and set the power of the charge and feed-in schedules you made in the EcoFlow app |
| PowerOcean, three-phase | Local | Battery mode (Automatic, Hold, Charge, Discharge), battery power from -5000 to 5000 W, backup reserve, indicator brightness. While Modbus Control is on, the EcoFlow app is locked. Measured on one unit |
| PowerOcean add-ons: PowerGlow heating rod, PowerPulse wallbox | Enhanced | Heating rod target power, temperature and mode. Wallbox charging mode, switches, start and stop |
| PowerPulse 2 wallbox | Enhanced | Start and stop charging. Next to one PowerOcean also charging mode, current limits, phase, screen and light settings |
| Delta 2 Max | Standard, Enhanced | AC, DC and 12 V outputs, beeper, X-Boost, AC charge speed (200 to 2400 W), charge limits, screen and timeouts |
| Delta 3, Delta 3 Max Plus | Standard, Enhanced | AC and 12 V outputs, backup reserve, X-Boost, beeper, AC charge power, charge limits. Enhanced adds screen timeout, idle shutdowns and the USB output of the `P231` |
| Smart Plug | Standard, Enhanced | Plug on or off, LED brightness, power limit (0 to 2500 W) |
| Stream AC Pro (`BK31`) | Enhanced | AC outlets 1 and 2, max charge and min discharge limits, backup reserve, LED brightness |
| Stream Ultra (`BK11`), Stream Pro (`BK12`) | Enhanced | AC outlets 1 and 2. The Stream Ultra also LED brightness |
| Stream Ultra X (`BK61`) | Standard, Enhanced | Standard: Feed-in Control switch. Enhanced: AC outlets 1 and 2, LED brightness |
| STREAM AC 5000, STREAM 5000 | Enhanced | Work mode, scheduled charge and discharge power, charge limits, backup reserve, backup socket, grid power limits, a switch for each task the unit reports |
| WAVE 3 | Enhanced | Power, mode, target temperature, fan, humidity, display and light, also as a Home Assistant climate entity |
| Ocean 2 (`RE11`, `RE41`, `RE43`) | Enhanced | Backup reserve, and Storm Guard on the `RE11` and `RE41` |

Everything else is read only for now: Stream Micro, PowerStream, Smart Meter, Solar Tracker, OCEAN Pro, Smart Panel 40, Smart Home Panel 2, DELTA Pro Ultra, DELTA 3 Ultra Plus, the RIVER 3 family and the RIVER 2 Max. Who may use a control is decided by Home Assistant, so keep its user accounts as tight as the devices behind them deserve.

## What you can automate

![A house at night with an electric car plugged in, and light flowing from the roof to the car.](./images/automate.webp)

- **Charge when power is cheap.** Switch the charge schedules you made in the EcoFlow app on and off when your price falls. [Predbat guide](documentation/guides/powerocean-predbat.md), [examples](documentation/guides/automation-examples.md).
- **Surplus solar to the car.** Hand the PowerOcean surplus to your wallbox. [Charging an electric car from solar surplus](documentation/guides/pv-surplus-ev-charging.md).
- **Keep a reserve before bad weather.** Raise the backup reserve or switch on Storm Guard when a storm is forecast. [Examples](documentation/guides/automation-examples.md). On a small campsite hookup, see the [caravan guide](documentation/guides/caravan-limited-shore-power.md).

## Does it work with my device?

- **Home batteries and inverters:** PowerOcean and PowerOcean Plus, Ocean 2, STREAM AC 5000 and STREAM 5000, the Stream family (AC Pro, Ultra, Ultra X, Pro, Max, AC). Read only: OCEAN Pro, Smart Panel 40, Smart Home Panel 2.
- **Power stations:** Delta 2 Max, Delta 3 and Delta 3 Max Plus. Read only: DELTA 3 Ultra Plus, DELTA Pro Ultra, RIVER 3 family, RIVER 2 Max. Other Delta models should work with the Delta sensors.
- **Plugs, climate and car charging:** Smart Plug, WAVE 3, PowerPulse 2.
- **Solar and meters, read only:** Stream Micro, PowerStream, Smart Meter, Smart Meter Dual CT, Solar Tracker.

The full table with serial numbers and update rates is in [supported devices](documentation/supported-devices.md). Each device has its own page with every entity, see the [entity reference](documentation/README.md).

## Which connection do I need?

| Connection | What you need | Good to know |
|:---|:---|:---|
| **Standard** | Free developer keys from [developer.ecoflow.com](https://developer.ecoflow.com) | The official EcoFlow route, about 30 seconds. Some devices cannot be linked to a key |
| **Enhanced** | Your EcoFlow email and password | About 3 seconds, and the only way for many devices. Unofficial, it may change without notice |
| **Local** | A three-phase PowerOcean, and EcoFlow support must switch on Modbus first | No account and no cloud, about 2 seconds. Measured on one unit |

Standard and Enhanced use the EcoFlow cloud. **PowerOcean: use Enhanced.** Details in [connection modes](documentation/guides/connection-modes.md).

## Install

1. **Install.** On Home Assistant 2026.11 or newer open the Marketplace, search for **EcoFlow Energy** and select **Install**. On older versions use HACS, or the button at the top. Home Assistant 2025.6 or newer is needed. Manual install: copy `custom_components/ecoflow_energy/` into your `config/custom_components/` and restart.
2. **Add the integration.** Settings > Devices & services > Add integration > **EcoFlow Energy**.
3. **Pick your connection** and sign in. Your devices appear on their own.

Coming from another EcoFlow integration? [Moving over](documentation/migration-from-another-integration.md) keeps your old entities running until the new ones work.

## Help

- Something not working? [Troubleshooting](documentation/guides/troubleshooting.md). To report a bug, download the diagnostics (Settings > Devices & services > EcoFlow Energy > three dots > Download diagnostics) and attach them to an [issue](https://github.com/shuette42/ecoflow-energy-ha/issues/new/choose).
- Questions and wishes: [Discussions](https://github.com/shuette42/ecoflow-energy-ha/discussions). [SUPPORT.md](SUPPORT.md) says what goes where.
- How it works and what happens when the connection drops: [how it works](documentation/guides/how-it-works.md). Upgrade notes: [upgrading](documentation/guides/upgrading.md), [CHANGELOG.md](CHANGELOG.md).

<!-- ha-marketplace:exclude-start -->
**MIT License**, [Contributing](CONTRIBUTING.md) welcome. Made by [huette.ai](https://huette.ai). When it has to work.

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-30D158?style=for-the-badge&logo=buy-me-a-coffee&logoColor=white)](https://www.buymeacoffee.com/shuette)

[![version](https://img.shields.io/github/v/release/shuette42/ecoflow-energy-ha?style=flat&label=version&labelColor=232B55&color=FFB23F)](https://github.com/shuette42/ecoflow-energy-ha/releases)
<!-- ha-marketplace:exclude-end -->
