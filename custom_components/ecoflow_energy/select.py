"""Select platform for EcoFlow Energy.

Five settings so far: the PowerOcean work mode (self-use, AI schedule), the
STREAM AC 5000 work mode, the Delta 3 LCD screen timeout, and the PowerPulse 2
charging mode and phase setting. The first three use the same optimistic-lock
pattern as switch.py and number.py - after a SET the local state is updated
immediately and device updates for the same key are ignored for five seconds.
The two PowerPulse 2 ones apply nothing on their own: the coordinator returns
only once the wallbox has reported the new value, and that report is what
updates the store (PLAN-147, the same rule as its number in number.py).

The two work modes share the entity key and nothing else: their modes and
their wire values are unrelated, so each has its own branch.

They also differ in what the device reports back. A work mode arrives as a
label the parser has already resolved; the screen timeout arrives as a number
of seconds, because the parser keeps the device's own vocabulary so that a
diagnostics download shows what was actually said. A definition carrying a
`value_map` is of the second kind, and everything that reads or writes state
for it works in wire values rather than labels.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Literal, cast

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DELTA3_SELECTS,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERPULSE2,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_WAVE3,
    DOMAIN,
    POWEROCEAN_SELECTS,
    POWEROCEANLOCALONLY_SELECTS,
    POWERPULSE2_SELECTS,
    STREAM_SELECTS,
    STREAMAC5000_SELECTS,
    WAVE3_SELECTS,
    EcoFlowSelectDef,
    filter_defs_for_serial,
    powerpulse_control_allowed,
    powerpulse_own_charge_mode_allowed,
    supports_powerpulse_controls,
    supports_stream_ac5000_controls,
    supports_stream_work_mode_control,
)
from .coordinator import EcoFlowDeviceCoordinator
from .coordinator.local_modbus import EcoFlowLocalModbusCoordinator
from .coordinator.set_commands import StreamNotMainUnit
from .ecoflow.delta3_commands import build_select_command as build_delta3_select_command
from .ecoflow.wave3_commands import Wave3WriteRefused
from .entity import (
    EcoFlowWriteGateMixin,
    raise_set_failed,
    raise_set_not_main_unit,
    raise_set_rejected,
    raise_set_unsupported,
    reading_reported,
    stream_is_main,
    wallbox_control_withheld,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

OPTIMISTIC_LOCK_S = 5.0

# Maps the user-facing select option (state_key value) to the wire-level
# work-mode integer that goes into SysWorkModeSet (cmd_id=98) field 1.
# Verified 2026-05-06 against live device probe.
WORK_MODE_TO_INT: dict[str, int] = {
    "self_use": 0,
    "ai_schedule": 12,
    # Modes that need TouParam/BackupParam are intentionally out of scope:
    # "time_of_use": 1, "backup": 2 - device returns SetAck result=1
    # without the nested sub-params.
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up EcoFlow select entities from a config entry."""
    coordinators: dict[
        str, EcoFlowDeviceCoordinator | EcoFlowLocalModbusCoordinator
    ] = hass.data[DOMAIN][entry.entry_id]
    entities: list[SelectEntity] = []

    for source in coordinators.values():
        if isinstance(source, EcoFlowLocalModbusCoordinator):
            # A local entry gets its battery mode and nothing from the cloud
            # definition lists.
            entities.extend(
                EcoFlowLocalBatteryModeSelect(source, defn)
                for defn in POWEROCEANLOCALONLY_SELECTS
            )
            continue
        coordinator = source
        if (
            coordinator.device_type == DEVICE_TYPE_POWERPULSE2
            and not supports_powerpulse_controls(coordinator.device_sn)
        ):
            continue
        defs = filter_defs_for_serial(
            _get_select_defs(coordinator.device_type, coordinator.device_sn),
            coordinator.device_sn,
        )
        if coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            # Filter per definition by variant capability (#725) and active
            # write route: sibling PowerOcean vs standalone own channel.
            route = coordinator.charge_action_route()
            if route is None:
                continue
            defs = [
                defn
                for defn in defs
                if powerpulse_control_allowed(coordinator.device_sn, defn.key)
                and (
                    (route == "sibling" and defn.powerpulse_route in (None, "sibling"))
                    or (
                        route == "own"
                        and defn.powerpulse_route in (None, "own")
                        and (
                            defn.key != "ev_charge_mode"
                            or powerpulse_own_charge_mode_allowed(coordinator.device_sn)
                        )
                    )
                )
            ]
            if not defs:
                continue
        pending: list[EcoFlowSelectDef] = []
        registry = er.async_get(hass)
        for defn in defs:
            if defn.enhanced_only and not coordinator.enhanced_mode:
                continue
            if defn.accessory and (
                not reading_reported(coordinator, defn.state_key)
                or wallbox_control_withheld(coordinator, defn.key)
            ):
                pending.append(defn)
                continue
            if (
                coordinator.device_type == DEVICE_TYPE_STREAM
                and not stream_is_main(coordinator)
                and registry.async_get_entity_id(
                    "select", DOMAIN, f"{coordinator.device_sn}_{defn.key}"
                )
                is None
            ):
                # A system setting waits for the unit to report `main`. A unit
                # that was main before keeps its entity across a reload, it is
                # unavailable until the role is reported again (#738).
                pending.append(defn)
                continue
            entities.append(EcoFlowSelect(coordinator, defn))

        if pending:
            _watch_for_accessory(entry, coordinator, pending, async_add_entities)

    async_add_entities(entities)


@callback
def _watch_for_accessory(
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    pending: list[EcoFlowSelectDef],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add accessory selects as soon as the device first reports their value.

    The same rule as the accessory numbers in number.py: the gate is the
    definition's read-back key, and the wait has no deadline because the
    wallbox may only send its settings report after Home Assistant started.
    """

    @callback
    def _check_for_accessory() -> None:
        ready = [
            definition
            for definition in pending
            if (
                stream_is_main(coordinator)
                if coordinator.device_type == DEVICE_TYPE_STREAM
                else reading_reported(coordinator, definition.state_key)
                and not wallbox_control_withheld(coordinator, definition.key)
            )
        ]
        for definition in ready:
            pending.remove(definition)
        if ready:
            async_add_entities(
                [EcoFlowSelect(coordinator, definition) for definition in ready]
            )

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_accessory))


_SELECT_CATEGORY_MAP = {
    "diagnostic": EntityCategory.DIAGNOSTIC,
    "config": EntityCategory.CONFIG,
}


class EcoFlowSelect(CoordinatorEntity[EcoFlowDeviceCoordinator], SelectEntity):
    """An EcoFlow select entity with optimistic lock."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EcoFlowDeviceCoordinator,
        definition: EcoFlowSelectDef,
    ) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.key
        self._attr_icon = definition.icon
        self._attr_options = list(definition.options)
        if definition.entity_category:
            self._attr_entity_category = _SELECT_CATEGORY_MAP.get(
                definition.entity_category
            )
        self._optimistic_value: str | None = None
        self._optimistic_lock_until: float = 0.0
        # Availability last published while the write lock held (None: no
        # lock started yet).
        self._lock_available: bool | None = None

    @property
    def available(self) -> bool:
        """Return True if the coordinator is available.

        The PowerPulse 2 charging-mode control only ever exists on the
        sibling route (PLAN-147 decision 1), so availability also follows
        the sibling PowerOcean's own MQTT connection, resolved fresh on every
        read - the same rule the wallbox's number and buttons apply.
        """
        if not (self.coordinator.device_available and super().available):
            return False
        if self.coordinator.device_type == DEVICE_TYPE_STREAM:
            # A main-unit system setting (#738).
            return stream_is_main(self.coordinator)
        if self.coordinator.device_type != DEVICE_TYPE_POWERPULSE2:
            return True
        route = self.coordinator.charge_action_route()
        if (
            self._definition.powerpulse_route is not None
            and route != self._definition.powerpulse_route
        ):
            return False
        if route == "sibling":
            sibling = self.coordinator.powerocean_sibling()
            return (
                sibling is not None
                and sibling.mqtt_client is not None
                and sibling.mqtt_client.is_connected()
            )
        if route == "own":
            if self._definition.key == "ev_charge_mode" and not (
                powerpulse_own_charge_mode_allowed(self.coordinator.device_sn)
            ):
                return False
            return (
                self.coordinator.mqtt_client is not None
                and self.coordinator.mqtt_client.is_connected()
            )
        return False

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data, honoring the optimistic lock window."""
        if time.monotonic() < self._optimistic_lock_until:
            # Still within lock - ignore the device-reported value, but never
            # the availability: a lost connection or role is announced once
            # and must not wait for the lock to end.
            if self.available != self._lock_available:
                self._lock_available = self.available
                self.async_write_ha_state()
            return
        self._optimistic_value = None
        super()._handle_coordinator_update()

    @property
    def current_option(self) -> str | None:
        """Return the currently selected option."""
        if (
            self._optimistic_value is not None
            and time.monotonic() < self._optimistic_lock_until
        ):
            return self._optimistic_value
        if self.coordinator.data is None:
            return None
        value = self.coordinator.data.get(self._definition.state_key)
        if value is None:
            return None
        # Some settings are reported as a number rather than as a label. The
        # parser keeps the raw value, so translate it here. A value the device
        # reports outside the known set leaves the entity unknown rather than
        # showing a neighbouring option that is not what is actually set.
        if self._definition.value_map is not None:
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            return self._definition.value_map.get(value)
        # Coordinator stores the human-readable enum label (e.g. "self_use").
        # If it's not in our exposed options, return None so the UI shows
        # an empty selection rather than an invalid one.
        if value in self._definition.options:
            return value
        return None

    async def async_select_option(self, option: str) -> None:
        """Send a SET command to change the selected option."""
        if option not in self._definition.options:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_select_option",
                translation_placeholders={
                    "option": option,
                    "entity": self.entity_id or self._definition.key,
                },
            )

        if self.coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            # No optimistic apply: the coordinator returns only once the
            # wallbox has reported the new mode, on its settings report or
            # its heartbeat, and that report is what updates the store.
            # `smart` and an unknown option are refused inside the
            # coordinator before anything is published (PLAN-147 decision 3).
            # The phase setting is the same kind of write: nothing is applied
            # here, the wallbox's own settings report is what moves the
            # displayed option (PLAN-172).
            if self._definition.key == "ev_phase_setting":
                await self.coordinator.async_set_powerpulse_phase_setting(option)
            else:
                await self.coordinator.async_set_powerpulse_charge_mode(option)
            return

        if self._definition.key == "ev_charge_mode":
            # PowerPulse 1 on a PowerOcean (#731): confirmed on the next
            # 209/8 report, which is what moves the option.
            await self.coordinator.async_set_wallbox_setting(
                self._definition.key, option
            )
            return

        if self._definition.key == "heating_rod_operating_mode":
            # PowerGlow heating rod (#7). Nothing is applied here: the
            # coordinator returns only once the rod's own 212/8 report carries
            # the new state, and that report is what moves the option. A
            # refusal or a missing confirmation is raised there as a
            # translated error.
            await self.coordinator.async_set_powerglow_operating_mode(
                cast(Literal["off", "solar", "manual"], option)
            )
            return

        if self._definition.key == "work_mode":
            if self.coordinator.device_type == DEVICE_TYPE_STREAM:
                # A system setting of a linked Stream system (#738): written
                # from the unit that reports `main`, read back from 393.
                try:
                    ok = await self.coordinator.async_set_stream_work_mode(option)
                except StreamNotMainUnit:
                    raise_set_not_main_unit(self.entity_id)
                except ValueError as err:
                    raise_set_rejected(self.entity_id, str(err))
                if not ok:
                    raise_set_failed(self.entity_id)
                self._apply_optimistic_select(option)
                return

            if self.coordinator.device_type == DEVICE_TYPE_STREAM_AC5000:
                # A different device family with its own modes, so it does not
                # share the PowerOcean wire values.
                ok = await self.coordinator.async_set_stream_ac5000_work_mode(option)
                if not ok:
                    raise_set_failed(self.entity_id)
                self._apply_optimistic_select(option)
                return

            wire_value = WORK_MODE_TO_INT.get(option)
            if wire_value is None:
                raise_set_unsupported(self.entity_id)
            if self.coordinator.device_type != DEVICE_TYPE_POWEROCEAN:
                raise_set_unsupported(self.entity_id)
            ok = await self.coordinator.async_set_powerocean_work_mode(wire_value)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_select(option)
            return

        if self.coordinator.device_type == DEVICE_TYPE_DELTA3:
            wire_value = self._wire_value(option)
            if wire_value is None:
                raise_set_unsupported(self.entity_id)
            command = build_delta3_select_command(self._definition.key, wire_value)
            if command is None:
                raise_set_unsupported(self.entity_id)
            ok = await self.coordinator.async_send_delta3_set(command)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_select(option)
            return

        if self.coordinator.device_type == DEVICE_TYPE_WAVE3:
            # A definition with a value_map (screen_off_time_s) is written in
            # wire values, like the Delta 3 screen timeout above. Everything
            # else is an enum control the device already reports as a label.
            if self._definition.value_map is not None:
                wire_value = self._wire_value(option)
                if wire_value is None:
                    raise_set_unsupported(self.entity_id)
                send_value: Any = wire_value
            else:
                send_value = option
            try:
                ok = await self.coordinator.async_send_wave3_set(
                    self._definition.key, send_value
                )
            except Wave3WriteRefused as err:
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_select(option)
            return

        raise_set_unsupported(self.entity_id)

    def _wire_value(self, option: str) -> int | None:
        """Return the device value behind an option label."""
        value_map = self._definition.value_map
        if value_map is None:
            return None
        for wire, label in value_map.items():
            if label == option:
                return wire
        return None

    def _apply_optimistic_select(self, option: str) -> None:
        """Apply the optimistic lock so the UI reflects the change immediately.

        The coordinator keeps the value in the shape the device reports it, not
        the label, so that the optimistic write and the push that follows it are
        the same kind of thing. Otherwise the label would sit in the data until
        the next push and `current_option` would try to map a label as if it
        were a wire value.

        The stored value is derived from the option here rather than passed in,
        so a caller cannot store None by forgetting an argument.
        """
        state_key = self._definition.state_key
        stored: Any = option
        if self._definition.value_map is not None:
            wire_value = self._wire_value(option)
            if wire_value is None:
                # Cannot happen after the option check above; storing the label
                # would poison a key the rest of the entity reads as an int.
                return
            stored = wire_value
        self.coordinator.set_device_value(state_key, stored)
        if self.coordinator.data is not None:
            self.coordinator.data[state_key] = stored
        self._optimistic_value = option
        self._optimistic_lock_until = time.monotonic() + OPTIMISTIC_LOCK_S
        self._lock_available = self.available
        self.async_write_ha_state()


def _get_select_defs(device_type: str, device_sn: str = "") -> list[EcoFlowSelectDef]:
    """Return select definitions based on device type.

    ``device_sn`` gates the STREAM AC 5000 controls, which are confirmed on
    the variants that have produced a write frame of their own. See
    STREAM_AC5000_CONTROL_PREFIXES.
    """
    if device_type == DEVICE_TYPE_POWEROCEAN:
        return POWEROCEAN_SELECTS
    if device_type == DEVICE_TYPE_DELTA3:
        return DELTA3_SELECTS
    if device_type == DEVICE_TYPE_STREAM_AC5000:
        if not supports_stream_ac5000_controls(device_sn):
            return []
        return STREAMAC5000_SELECTS
    if device_type == DEVICE_TYPE_STREAM:
        if not supports_stream_work_mode_control(device_sn):
            return []
        return STREAM_SELECTS
    if device_type == DEVICE_TYPE_WAVE3:
        return WAVE3_SELECTS
    if device_type == DEVICE_TYPE_POWERPULSE2:
        return POWERPULSE2_SELECTS
    return []


class EcoFlowLocalBatteryModeSelect(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowLocalModbusCoordinator],
    SelectEntity,
):
    """Battery mode of a local entry, as the status word and the setpoint show it.

    Not optimistic: the coordinator confirms every mode from the status word
    before it returns, and the entity renders what the coordinator derived. A
    mode it cannot derive stays unknown. Every command needs the control
    switch on; the coordinator's refusal reaches the caller unchanged.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EcoFlowLocalModbusCoordinator,
        definition: EcoFlowSelectDef,
    ) -> None:
        """Initialize the select."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.key
        self._attr_icon = definition.icon
        self._attr_options = list(definition.options)

    @property
    def available(self) -> bool:
        """Return True while the device answers its polls."""
        return self.coordinator.device_available and super().available

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def current_option(self) -> str | None:
        """Return the derived mode, or None while it is not known."""
        mode = (self.coordinator.data or {}).get(self._definition.state_key)
        return mode if mode in self._definition.options else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Say whether the backup reserve stops the discharge that is asked for."""
        return {"discharge_blocked_by_reserve": self._discharge_blocked()}

    def _discharge_blocked(self) -> bool:
        data = self.coordinator.data or {}
        soc = data.get("soc_pct")
        reserve = data.get("ems_backup_ratio_pct")
        if soc is None or reserve is None or soc > reserve:
            return False
        # Only an asked-for discharge: in Automatic the setpoint register keeps
        # its last value, which the unit ignores there.
        return self.current_option == "discharge"

    async def async_select_option(self, option: str) -> None:
        """Run the mode change; the coordinator confirms it before returning."""
        if option not in self._definition.options:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_select_option",
                translation_placeholders={
                    "option": option,
                    "entity": self.entity_id or self._definition.key,
                },
            )
        await self.coordinator.async_set_battery_mode(option)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle a poll or a confirmed mode change."""
        self._write_state_if_changed((self.current_option, self._discharge_blocked()))
