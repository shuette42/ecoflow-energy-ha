"""PowerOcean edits that must not lose their other half.

Two cases, both about a value the unit has not yet confirmed:

* Backup reserve and solar surplus travel as one pair. A second edit made
  before the unit reports the first one must carry the first one's value, not
  the old report that arrives in between.
* A failed schedule power publish restores the old value only while nobody
  else has changed it since.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.ecoflow_energy.const import POWEROCEAN_NUMBERS
from custom_components.ecoflow_energy.number import EcoFlowNumber

from . import test_powerocean_schedule_controls as P

MONOTONIC = "custom_components.ecoflow_energy.coordinator.set_commands.time.monotonic"

REPORTED = {"ems_discharge_lower_limit_pct": 20, "ems_app_surplus_pct": 80}


async def _pair_rig(hass: HomeAssistant, delivers: bool = True):
    coordinator, _, _, _ = await P._setup(hass)
    coordinator._apply_data(dict(REPORTED))
    coordinator.async_set_powerocean_soc = AsyncMock(return_value=delivers)
    defs = {d.key: d for d in POWEROCEAN_NUMBERS}
    reserve = P._prepare(EcoFlowNumber(coordinator, defs["backup_reserve"]), hass)
    surplus = P._prepare(
        EcoFlowNumber(coordinator, defs["solar_surplus_threshold"]), hass
    )
    return coordinator, reserve, surplus


async def test_old_report_between_two_edits_does_not_erase_the_first(
    hass: HomeAssistant,
) -> None:
    coordinator, reserve, surplus = await _pair_rig(hass)

    await reserve.async_set_native_value(40)
    # The unit reports the reserve it still holds before it has seen the edit.
    coordinator._apply_data({"ems_discharge_lower_limit_pct": 20})
    await surplus.async_set_native_value(90)
    await coordinator._flush_powerocean_soc()

    coordinator.async_set_powerocean_soc.assert_awaited_once_with(40, 90)


async def test_old_report_after_the_send_is_ignored_for_five_seconds(
    hass: HomeAssistant,
) -> None:
    coordinator, reserve, surplus = await _pair_rig(hass)

    await reserve.async_set_native_value(40)
    await coordinator._flush_powerocean_soc()
    assert coordinator._powerocean_soc_cycle_open is False
    requested_at = coordinator._powerocean_soc_requested[1]
    # The write succeeded, the unit still reports the old reserve.
    coordinator._apply_data({"ems_discharge_lower_limit_pct": 20})

    with patch(MONOTONIC, return_value=requested_at + 4.9):
        await surplus.async_set_native_value(90)
    await coordinator._flush_powerocean_soc()

    assert coordinator.async_set_powerocean_soc.await_args_list[-1].args == (40, 90)


async def test_report_counts_again_after_five_seconds(hass: HomeAssistant) -> None:
    coordinator, reserve, surplus = await _pair_rig(hass)

    await reserve.async_set_native_value(40)
    await coordinator._flush_powerocean_soc()
    requested_at = coordinator._powerocean_soc_requested[1]
    # The app changed the reserve in the meantime and the unit reports it.
    coordinator._apply_data({"ems_discharge_lower_limit_pct": 30})

    with patch(MONOTONIC, return_value=requested_at + 5.1):
        await surplus.async_set_native_value(90)
    await coordinator._flush_powerocean_soc()

    assert coordinator.async_set_powerocean_soc.await_args_list[-1].args == (30, 90)


async def test_failed_write_hands_the_partner_back_to_the_report(
    hass: HomeAssistant,
) -> None:
    coordinator, reserve, surplus = await _pair_rig(hass, delivers=False)

    await reserve.async_set_native_value(40)
    await coordinator._flush_powerocean_soc()
    # The failed cycle rolled the store back to what the unit reported.
    assert coordinator.device_data["ems_discharge_lower_limit_pct"] == 20

    await surplus.async_set_native_value(90)
    await coordinator._flush_powerocean_soc()

    assert coordinator.async_set_powerocean_soc.await_args_list[-1].args == (20, 90)


async def test_unknown_partner_is_still_refused_with_a_request_on_file(
    hass: HomeAssistant,
) -> None:
    """The helper runs after the refusal: a unit that never reports the
    surplus (#631) is refused even when a value was requested earlier."""
    coordinator, reserve, _ = await _pair_rig(hass)

    await reserve.async_set_native_value(40)
    coordinator._apply_data({"ems_app_surplus_pct": None})
    coordinator.data["ems_app_surplus_pct"] = None

    other = P._prepare(
        EcoFlowNumber(
            coordinator,
            next(d for d in POWEROCEAN_NUMBERS if d.key == "backup_reserve"),
        ),
        hass,
    )
    with pytest.raises(HomeAssistantError) as err:
        await other.async_set_native_value(50)
    assert err.value.translation_key == "set_command_surplus_unreported"
    await coordinator._flush_powerocean_soc()


@pytest.mark.parametrize("delivers", [True, False])
async def test_failed_schedule_power_publish_keeps_a_value_the_app_set(
    hass: HomeAssistant, delivers: bool
) -> None:
    """A failed publish restores the old power only while the store still
    holds the value this write seeded. A successful publish keeps the new
    value even when the old report lands inside it."""
    coordinator, _, numbers, _ = await P._setup(
        hass, P.LIST_ARMED_1000W, delivers=delivers
    )
    number = P._prepare(P._by_key(numbers, "schedule_1_power_w"), hass)
    reported = 1200 if not delivers else 1000

    async def send(payload: bytes, label: str) -> bool:
        coordinator._apply_data({"schedule_1_power_w": reported})
        return delivers

    coordinator.async_send_proto_set_command = send
    if delivers:
        await number.async_set_native_value(1500)
        assert coordinator.device_data["schedule_1_power_w"] == 1500
    else:
        with pytest.raises(HomeAssistantError):
            await number.async_set_native_value(1500)
        assert coordinator.device_data["schedule_1_power_w"] == 1200


async def test_failed_schedule_power_publish_restores_when_nothing_changed(
    hass: HomeAssistant,
) -> None:
    coordinator, _, numbers, _ = await P._setup(
        hass, P.LIST_ARMED_1000W, delivers=False
    )
    number = P._prepare(P._by_key(numbers, "schedule_1_power_w"), hass)

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(1500)

    assert coordinator.device_data["schedule_1_power_w"] == 1000
