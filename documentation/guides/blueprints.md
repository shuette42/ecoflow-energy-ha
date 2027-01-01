# Blueprints: three automations you import with one click

A blueprint is an automation with the entity choices left blank. You fill them in from lists instead of writing YAML. The three below are imported with one click. Nothing in the integration changes: no entity is added, renamed or read differently. A blueprint is a file that sits next to your own automations until you use it.

## Before you start

- Home Assistant 2025.6.0 or newer. The blueprints ask for that release as a minimum.
- The integration is set up, and the entities a recipe needs exist. Each section says which.
- Read the "Fits" line of a recipe before you import it. The entity pickers cannot tell device families apart, so they will offer switches and numbers that this recipe is not meant for.

## Charge when power is cheap

This switches the charge schedules you made in the EcoFlow app on when the power price is below your limit, and off again when it is at or above it. The price comes from a price sensor in Home Assistant, from any integration. The automation never creates or changes a schedule. It only turns the ones you pick on or off. It leaves a switch alone while it is unavailable. When the switch comes back, it gets the wanted state.

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import?blueprint_url=https%3A%2F%2Fgithub.com%2Fshuette42%2Fecoflow-energy-ha%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fecoflow_energy%2Fcharge_when_power_is_cheap.yaml)

File for importing by URL: [charge_when_power_is_cheap.yaml](https://github.com/shuette42/ecoflow-energy-ha/blob/main/blueprints/automation/ecoflow_energy/charge_when_power_is_cheap.yaml)

**Fits**, all in Enhanced Mode:

- PowerOcean: the switches Schedule N Enabled.
- STREAM AC 5000 and STREAM 5000: the switches Scheduled Charge Task N.
- Stream Ultra (BK11), main unit: the switches Scheduled Charge Task N.

It does not fit a PowerOcean on the Local connection, or a device in Standard Mode. They have no schedule switch this recipe uses.

**What you pick**

| Input | What to choose | Default |
|---|---|---|
| Price sensor | The sensor that shows the current power price, from any integration | none, you pick it |
| Price threshold | The price below which the schedules go on. At this price or above they go off. Use the same unit as your price sensor | none, you enter it |
| Schedule switches | One or more schedule switches from the list above | none, you pick them |

**Good to know**

- A schedule switch acts on whichever task holds that number at that moment. If you delete a task in the app and make a new one, the new task takes over the same switch. Check your schedules in the app before you choose the switches here.
- On a Stream Ultra, STREAM AC 5000 and STREAM 5000, scheduled tasks only take effect in Custom. Switching a task on from Home Assistant does not change the mode. On a Stream Ultra the app does not change it either.
- A once task on a Stream Ultra that is dated three or more days back is not switched on: Home Assistant shows an error and sends nothing.
- The automation runs when the price crosses your threshold, when Home Assistant starts, and when one of your switches comes back from unavailable. It does nothing while the price sensor has no number.

## Surplus solar to the car

This charges your car from the solar power your PowerOcean has left over. It starts the wallbox when the surplus is big enough for a while, adjusts the charging current every 30 seconds when your wallbox has a current number, and stops the wallbox when the surplus is gone for a while. It writes nothing to an EcoFlow device. It reads four PowerOcean sensors and controls your wallbox. To turn it off, turn off the automation. If the car is charging at that moment, the wallbox stays as it is: the charge goes on and nothing adjusts or stops it any more, so stop the wallbox yourself. The reasoning behind the numbers is in [Charging an electric car from solar surplus](pv-surplus-ev-charging.md).

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import?blueprint_url=https%3A%2F%2Fgithub.com%2Fshuette42%2Fecoflow-energy-ha%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fecoflow_energy%2Fsurplus_solar_to_the_car.yaml)

File for importing by URL: [surplus_solar_to_the_car.yaml](https://github.com/shuette42/ecoflow-energy-ha/blob/main/blueprints/automation/ecoflow_energy/surplus_solar_to_the_car.yaml)

**Fits**

- A PowerOcean with account sign-in: the readings update about every 3 seconds.
- A three-phase PowerOcean on the Local connection: about every 2 seconds.
- A PowerOcean on developer keys: about every 30 seconds, so the current follows clouds a step late.
- The wallbox is one that has a switch in Home Assistant to start and stop charging.

**What you pick**

The blueprint groups its inputs in three sections. The last one, "Thresholds and timing", is collapsed until you open it.

| Input | What to choose | Default |
|---|---|---|
| Grid Export Power | The sensor Grid Export Power of your PowerOcean | none, you pick it |
| Battery Charge Power | The sensor Battery Charge Power of your PowerOcean | none, you pick it |
| Battery SOC | The sensor Battery SOC of your PowerOcean | none, you pick it |
| Solar Power | The sensor Solar Power of your PowerOcean | none, you pick it |
| Wallbox charging power | The sensor that shows how much power the wallbox draws now | none, you pick it |
| Wallbox charging switch | The switch that starts and stops charging | none, you pick it |
| Wallbox charging current (optional) | The number that sets the charging current in amperes. Leave it empty if your wallbox has none. Then the wallbox is only started and stopped, and the current is not adjusted | empty |
| Battery hand-over level | From this battery level up, the car may also take the power the home battery is charging with. Below it, the car only gets what would be exported | 80 % |
| Watts per ampere | About 230 for a single-phase wallbox and about 690 for a three-phase one | 690 W |
| Start threshold | The car starts when the budget stays at or above this power. A wallbox cannot charge below 6 A, so use that power plus a margin: about 4400 W for three phases, about 1600 W for one | 4400 W |
| Stop threshold | The car stops when the budget stays below this power. Keep it lower than the start threshold: about 3800 W for three phases, about 1200 W for one | 3800 W |
| Minimum current | The lowest charging current to set. The charging standard allows 6 A | 6 A |
| Maximum current | The highest charging current to set | 16 A |
| Start delay | Minutes the budget must stay above the start threshold before the car starts. Do not go below 1 | 3 min |
| Stop delay | Minutes the budget must stay below the stop threshold before the car stops. A longer delay rides out clouds | 5 min |

The car's budget is the power the PowerOcean exports, plus the power the home battery takes once its charge is at or above the hand-over level, plus what the car draws now. With less than 300 W of solar power the budget is zero.

**Good to know**

- This blueprint is a template, not a measured setup. The thresholds are starting points with reasons behind them, not values watched on a real charging car. Run it once with your own wallbox, watch the first charge, and change the thresholds to fit.
- Do not use it with an EcoFlow PowerPulse. The PowerOcean drives a PowerPulse itself. Use the Solar Surplus Threshold number instead. The PowerPulse case is explained at the top of [the surplus guide](pv-surplus-ev-charging.md).
- After a restart of Home Assistant, or a reload of automations, a car that is charging with the budget already below the stop threshold is stopped once the stop delay has passed.
- The thresholds in the table are defaults for a three-phase wallbox. With a single-phase wallbox, change the watts per ampere, the start threshold and the stop threshold together, to the single-phase values in the table.

## Ready before the storm

This looks at your weather forecast every hour. If a storm is coming, it raises the backup reserve of your EcoFlow battery and switches on Storm Guard. When the forecast clears, it lowers the reserve again. You can use the reserve alone, Storm Guard alone, or both: leave a field empty if your device has no such control.

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import?blueprint_url=https%3A%2F%2Fgithub.com%2Fshuette42%2Fecoflow-energy-ha%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fecoflow_energy%2Fready_before_the_storm.yaml)

File for importing by URL: [ready_before_the_storm.yaml](https://github.com/shuette42/ecoflow-energy-ha/blob/main/blueprints/automation/ecoflow_energy/ready_before_the_storm.yaml)

**Fits**

- The backup reserve, in Enhanced Mode: PowerOcean, Ocean 2 (RE11, RE16, RE17, RE41, RE43) and Stream AC Pro (BK31). Also a three-phase PowerOcean on the Local connection.
- Storm Guard, in Enhanced Mode: Ocean 2 (RE11, RE16 and RE41) only.

It does not fit DELTA 3 and DELTA 3 Max Plus, STREAM AC 5000, the other Stream models, or a device in Standard Mode.

**What you pick**

| Input | What to choose | Default |
|---|---|---|
| Weather | The weather entity that gives you a forecast | none, you pick it |
| Forecast type | Daily, hourly or twice a day. Your weather service must offer it | Daily |
| How many forecast entries to look at | The first entries of the forecast are checked. With a daily forecast, 2 means today and tomorrow. With an hourly forecast, 2 means the next two hours | 2 |
| What counts as a storm | A forecast entry with one of these conditions counts as a storm. Choose from Thunderstorm, Thunderstorm with rain, Exceptional weather, Hail, Pouring rain, Windy, Windy and cloudy, Snow, Snow and rain, Rain, Fog | Thunderstorm, Thunderstorm with rain, Exceptional weather |
| Backup reserve (optional) | The number Backup Reserve of your EcoFlow device | empty |
| Reserve before a storm | The backup reserve to set when a storm is in the forecast | 80 % |
| Normal reserve | The backup reserve to set again when the forecast clears | 10 % |
| Storm Guard (optional) | The switch Storm Guard of your Ocean 2 | empty |
| Switch Storm Guard off again | Switch Storm Guard off when the forecast clears | off |

**Good to know**

- The reserve is raised only if it is lower than the storm level. It is lowered to the normal level only if it still equals the storm level. So a reserve you set by hand to exactly the storm level is lowered too. After a storm the reserve goes to the normal level, not back to an earlier value you had set below the storm level. Any other value you set by hand is left alone.
- Storm Guard exists on the Ocean 2 RE11, RE16 and RE41 only. It is switched off again only if you turn "Switch Storm Guard off again" on. By default it stays on after the storm.
- Nothing is changed while the forecast is empty. A control that is unavailable is left alone.
- On a PowerOcean the integration sends the reserve together with the Solar Surplus Threshold, and refuses the write if it cannot.

## After the import

The blueprint shows up under Settings > Automations & scenes > Blueprints, saved under `shuette42/`. Select it there, fill in the fields and select Save.

A blueprint does not update itself. To get a newer version, open the three dots menu on the blueprint and select Re-import blueprint. This overwrites the blueprint you have, so check your automations afterwards. If you ran into a problem, or a device you own fits a recipe but is not on its list, open an issue in [the repository](https://github.com/shuette42/ecoflow-energy-ha/issues) and name the blueprint, your device and what you picked.
