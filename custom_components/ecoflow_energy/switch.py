"""Switch platform for EcoFlow Energy.

Implements optimistic lock: after a SET command the local state is
updated immediately and MQTT updates for that key are ignored for 5 s.
This prevents switch flicker while the device confirms the change.

The PowerPulse 2 settings switches (Continuous Charging, Block Battery
Discharge, Plug-and-Play, Screen, LED Indicator) are the exception: they apply
nothing on their own. The coordinator write returns once the wallbox has
reported the new value, and that report is what moves the displayed state
(PLAN-172, the same rule as the wallbox numbers and selects).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DELTA2MAX_SWITCHES,
    DELTA3_SWITCHES,
    DELTA3USB_SWITCHES,
    DELTA_PROFILE_R331,
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_OCEAN2,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERPULSE2,
    DEVICE_TYPE_SMART_PANEL_40,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_WAVE3,
    DOMAIN,
    OCEAN2_SWITCHES,
    POWEROCEAN_SCHEDULE_PREFIXES,
    POWEROCEAN_SWITCHES,
    POWEROCEANLOCALONLY_SWITCHES,
    POWERPULSE1_SWITCH_KEYS,
    POWERPULSE2_SWITCHES,
    SMARTPANEL40_CIRCUIT_COUNT,
    SMARTPLUG_SWITCH_COMMANDS,
    SMARTPLUG_SWITCHES,
    STREAM_SWITCHES,
    STREAMAC5000_SWITCHES,
    STREAMFEEDIN_SWITCHES,
    SWITCH_COMMANDS_R331,
    SWITCH_COMMANDS_R351,
    SWITCH_DECLARATIVE_R331,
    SWITCH_DECLARATIVE_R351,
    WAVE3_SWITCHES,
    EcoFlowSwitchDef,
    filter_defs_for_serial,
    powerpulse_control_allowed,
    supports_delta3_usb_switch,
    supports_ocean2_storm_guard,
    supports_powerpulse_controls,
    supports_smart_panel_40_controls,
    supports_stream_ac5000_controls,
    supports_stream_feed_in_control,
    supports_stream_outlet_switches,
    supports_stream_task_controls,
)
from .coordinator import (
    DeviceValueNotReported,
    DeviceWriteRefused,
    EcoFlowDeviceCoordinator,
    StreamNotMainUnit,
    StreamOnceTaskDatePassed,
)
from .coordinator.local_modbus import EcoFlowLocalModbusCoordinator
from .ecoflow.delta3_commands import (
    build_switch_command as build_delta3_switch_command,
)
from .ecoflow.parsers.smart_panel_40_proto import resolve_hr61_circuit_target
from .ecoflow.parsers.smartplug import build_plug_switch_payload
from .ecoflow.wave3_commands import Wave3WriteRefused
from .entity import (
    EcoFlowWriteGateMixin,
    as_known_int,
    label_placeholders,
    raise_set_device_refused,
    raise_set_failed,
    raise_set_gone,
    raise_set_not_main_unit,
    raise_set_not_ready,
    raise_set_once_task_date_passed,
    raise_set_rejected,
    raise_set_unsupported,
    reading_reported,
    stream_is_main,
    wallbox_control_withheld,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

OPTIMISTIC_LOCK_S = 5.0

# The two kinds a STREAM AC 5000 task list entry carries (#681).
STREAM_TASK_KINDS = ("charge", "discharge")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up EcoFlow switches from a config entry."""
    coordinators: dict[
        str, EcoFlowDeviceCoordinator | EcoFlowLocalModbusCoordinator
    ] = hass.data[DOMAIN][entry.entry_id]
    entities: list[SwitchEntity] = []

    for source in coordinators.values():
        if isinstance(source, EcoFlowLocalModbusCoordinator):
            # A local entry gets its control switch and nothing from the cloud
            # definition lists.
            entities.extend(
                EcoFlowLocalControlSwitch(source, defn)
                for defn in POWEROCEANLOCALONLY_SWITCHES
            )
            continue
        coordinator = source
        if (
            coordinator.device_type == DEVICE_TYPE_POWERPULSE2
            and not supports_powerpulse_controls(coordinator.device_sn)
        ):
            continue
        defs = filter_defs_for_serial(
            _get_switch_defs(coordinator.device_type, coordinator.device_sn),
            coordinator.device_sn,
        )
        if coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            # A variant's row may withhold the settings and display controls
            # its writes are not confirmed for (#725, `POWERPULSE_CONTROLS`).
            defs = [
                defn
                for defn in defs
                if powerpulse_control_allowed(coordinator.device_sn, defn.key)
            ]
        if (
            coordinator.device_type == DEVICE_TYPE_POWERPULSE2
            and coordinator.charge_action_route() != "sibling"
        ):
            # The write goes through a PowerOcean on the wallbox's own
            # channel and has no evidenced route without exactly one (the
            # same rule as the wallbox numbers and selects): zero or
            # two-or-more PowerOceans in the entry gets no switch.
            continue
        pending: list[EcoFlowSwitchDef] = []
        for defn in defs:
            if defn.enhanced_only and not coordinator.enhanced_mode:
                continue
            if defn.standard_only and coordinator.enhanced_mode:
                continue
            if defn.accessory and (
                not reading_reported(coordinator, defn.state_key)
                or wallbox_control_withheld(coordinator, defn.key)
            ):
                pending.append(defn)
                continue
            entities.append(EcoFlowSwitch(coordinator, defn))

        if pending:
            _watch_for_accessory(entry, coordinator, pending, async_add_entities)

        if (
            coordinator.device_type == DEVICE_TYPE_STREAM_AC5000
            and supports_stream_ac5000_controls(coordinator.device_sn)
            and coordinator.enhanced_mode
        ):
            entities.extend(
                _watch_for_stream_tasks(entry, coordinator, async_add_entities)
            )
        elif (
            coordinator.device_type == DEVICE_TYPE_STREAM
            and supports_stream_task_controls(coordinator.device_sn)
            and coordinator.enhanced_mode
        ):
            # A system setting of a linked Stream system: created on the
            # unit that reports `main`, then kept (#738).
            entities.extend(
                _watch_for_stream_tasks(
                    entry, coordinator, async_add_entities, main_only=True
                )
            )
        elif (
            coordinator.device_type == DEVICE_TYPE_SMART_PANEL_40
            and supports_smart_panel_40_controls(coordinator.device_sn)
            and coordinator.enhanced_mode
        ):
            entities.extend(
                _watch_for_smart_panel_circuits(entry, coordinator, async_add_entities)
            )

    async_add_entities(entities)


def _stream_task_list_known(coordinator: EcoFlowDeviceCoordinator) -> bool:
    """Whether the coordinator holds a decoded STREAM AC 5000 task list.

    An empty list counts: the unit sent it and has no task. A list the parser
    withdrew (None) or that never arrived does not, because then nothing is
    known about which tasks stand.
    """
    return isinstance((coordinator.data or {}).get("scheduled_tasks"), list)


def _stream_task_ids(coordinator: EcoFlowDeviceCoordinator) -> list[tuple[int, str]]:
    """Return (number, kind) of every task in the decoded STREAM AC 5000 list."""
    tasks = (coordinator.data or {}).get("scheduled_tasks")
    if not isinstance(tasks, list):
        return []
    found: list[tuple[int, str]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        slot = task.get("slot")
        kind = task.get("kind")
        if type(slot) is not int or kind not in STREAM_TASK_KINDS:
            continue
        if (slot, kind) not in found:
            found.append((slot, kind))
    return found


# What follows the serial in a task switch's unique id (#681).
_TASK_SWITCH_ID = re.compile(r"scheduled_task_(\d+)_(charge|discharge)_enabled")


@callback
def _watch_for_stream_tasks(
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    async_add_entities: AddEntitiesCallback,
    main_only: bool = False,
) -> list[SwitchEntity]:
    """Keep the Stream task switches equal to the decoded task list.

    Returns the switches for the tasks listed now and keeps watching the list.
    A (number, kind) it has not seen gets a switch, also one added in the app
    later, the same way `_watch_for_accessory` waits for a reading. A task
    that leaves a decoded list loses its switch together with the registry
    entry: the unit takes a new number whenever the charge and the discharge
    power swap, so a kept switch per number would pile up without limit (#804).
    A list that is unknown (never arrived, or withdrawn because it did not
    decode) changes nothing.

    With `main_only` (Stream Ultra, #738) a task gets its switch only while
    the unit reports `main`, or when its switch is already registered from an
    earlier load. The role never removes a switch: on another role it reads
    unavailable, and only a task that leaves the list takes it away.
    """
    created: set[tuple[int, str]] = set()
    listed_before: set[tuple[int, str]] | None = None

    @callback
    def _remove_gone_switches(listed: set[tuple[int, str]]) -> None:
        """Remove this serial's task switches whose task the list no longer has.

        The scan reads the registry, not `created`, so the switches an earlier
        version left behind go too, on the first list after a load.
        """
        registry = er.async_get(coordinator.hass)
        prefix = f"{coordinator.device_sn}_"
        for existing in er.async_entries_for_config_entry(
            registry, config_entry.entry_id
        ):
            if existing.platform != DOMAIN or existing.domain != "switch":
                continue
            if not existing.unique_id.startswith(prefix):
                continue
            match = _TASK_SWITCH_ID.fullmatch(existing.unique_id[len(prefix) :])
            if match is None or (int(match[1]), match[2]) in listed:
                continue
            _LOGGER.debug(
                "Removing the switch of a task that is gone: %s", existing.entity_id
            )
            registry.async_remove(existing.entity_id)
        created.intersection_update(listed)

    def _sync() -> list[SwitchEntity]:
        """Remove what left the list, then return the switches still to add."""
        nonlocal listed_before
        if _stream_task_list_known(coordinator):
            listed = set(_stream_task_ids(coordinator))
            if listed != listed_before:
                listed_before = listed
                _remove_gone_switches(listed)
        fresh = [key for key in _stream_task_ids(coordinator) if key not in created]
        if main_only and not stream_is_main(coordinator):
            registry = er.async_get(coordinator.hass)
            fresh = [
                (slot, kind)
                for slot, kind in fresh
                if registry.async_get_entity_id(
                    "switch",
                    DOMAIN,
                    f"{coordinator.device_sn}_scheduled_task_{slot}_{kind}_enabled",
                )
                is not None
            ]
        created.update(fresh)
        return [
            EcoFlowStreamTaskSwitch(coordinator, slot, kind) for slot, kind in fresh
        ]

    @callback
    def _check_for_tasks() -> None:
        new = _sync()
        if new:
            async_add_entities(new)

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_tasks))
    return _sync()


@callback
def _watch_for_accessory(
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    pending: list[EcoFlowSwitchDef],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add accessory switches as soon as the device first reports their state.

    The gate is the definition's read-back key, because that is the reading
    the control steers and the only one the device sends. Every definition
    that reaches this path names the same string for both, so the two are
    interchangeable today; the read-back key is the one named because it is
    the one a control has to wait for. A PowerOcean schedule can be created
    in the app while Home Assistant runs, so the wait has no deadline.
    """

    @callback
    def _check_for_accessory() -> None:
        ready = [
            definition
            for definition in pending
            if reading_reported(coordinator, definition.state_key)
            and not wallbox_control_withheld(coordinator, definition.key)
        ]
        for definition in ready:
            pending.remove(definition)
        if ready:
            async_add_entities(
                [EcoFlowSwitch(coordinator, definition) for definition in ready]
            )

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_accessory))


@callback
def _watch_for_smart_panel_circuits(
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    async_add_entities: AddEntitiesCallback,
) -> list[SwitchEntity]:
    """Create HR61 circuit switches once full-state controllability arrives."""
    created: set[int] = set()

    @callback
    def _discover() -> list[SwitchEntity]:
        data = (
            coordinator.data
            if coordinator.data is not None
            else coordinator.device_data
        )
        added: list[SwitchEntity] = []
        for circuit in range(1, SMARTPANEL40_CIRCUIT_COUNT + 1):
            if circuit in created:
                continue
            if resolve_hr61_circuit_target(data, circuit) is None:
                continue
            created.add(circuit)
            added.append(EcoFlowSmartPanelCircuitSwitch(coordinator, circuit))
        return added

    @callback
    def _check_for_circuits() -> None:
        new = _discover()
        if new:
            async_add_entities(new)

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_circuits))
    return _discover()


class EcoFlowSmartPanelCircuitSwitch(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowDeviceCoordinator],
    SwitchEntity,
):
    """Switch entity for one controllable HR61 panel circuit (1-pole or 2-pole).

    Deliberately omits RestoreEntity and optimistic locking: breaker state
    comes exclusively from panel read-back (``circuit_{n}_on``), and writes
    settle only after both a matching ``254/18`` acknowledgement and ``254/21``
    read-back confirmation.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EcoFlowDeviceCoordinator,
        circuit: int,
    ) -> None:
        """Initialize the HR61 circuit switch."""
        super().__init__(coordinator)
        self._circuit = circuit
        self._attr_unique_id = f"{coordinator.device_sn}_circuit_{circuit}_switch"
        self._attr_translation_key = "circuit_switch"
        placeholders = label_placeholders(
            coordinator, str(circuit), f"circuit_{circuit}_name"
        )
        if placeholders is not None:
            self._attr_translation_placeholders = placeholders

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def available(self) -> bool:
        """Return True while the panel is reachable and this circuit is controllable."""
        return (
            self.coordinator.device_available
            and super().available
            and resolve_hr61_circuit_target(self.coordinator.data or {}, self._circuit)
            is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if all legs are on, False if all off, None on disagreement."""
        data = self.coordinator.data or {}
        target = resolve_hr61_circuit_target(data, self._circuit)
        if target is None:
            return None
        states = [data.get(f"circuit_{ch}_on") for ch in target.channels]
        if not all(isinstance(state, bool) for state in states):
            return None
        if all(states):
            return True
        if not any(states):
            return False
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose controlled circuit slot numbers and pole count."""
        target = resolve_hr61_circuit_target(self.coordinator.data or {}, self._circuit)
        if target is None:
            return None
        return {"circuits": list(target.channels), "poles": len(target.channels)}

    def _gate_value(self) -> tuple[bool | None, tuple[int, ...] | None]:
        """Deduplicate state writes across state and pairing changes."""
        target = resolve_hr61_circuit_target(self.coordinator.data or {}, self._circuit)
        return (self.is_on, target.channels if target is not None else None)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the circuit on and wait for panel ack and read-back."""
        await self.coordinator.async_set_hr61_circuit(self._circuit, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the circuit off and wait for panel ack and read-back."""
        await self.coordinator.async_set_hr61_circuit(self._circuit, False)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._write_state_if_changed(self._gate_value())


_SWITCH_CATEGORY_MAP = {
    "diagnostic": EntityCategory.DIAGNOSTIC,
    "config": EntityCategory.CONFIG,
}


class EcoFlowSwitch(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowDeviceCoordinator],
    SwitchEntity,
    RestoreEntity,
):
    """An EcoFlow switch entity with optimistic lock and state restore."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EcoFlowDeviceCoordinator,
        definition: EcoFlowSwitchDef,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.key
        self._attr_icon = definition.icon
        if definition.entity_category:
            self._attr_entity_category = _SWITCH_CATEGORY_MAP.get(
                definition.entity_category
            )

        # Optimistic lock state
        self._optimistic_value: bool | None = None
        self._optimistic_lock_until: float = 0.0
        # Seeded from the coordinator, not from zero: an entity added after a
        # rollback already happened must not read that rollback as its own.
        self._seen_rollback_generation: int = getattr(
            coordinator, "_write_rollback_generation", 0
        )

        self._restored_is_on: bool | None = None
        self._last_written_value: bool | None = None

    @property
    def available(self) -> bool:
        """Return True if entity is available.

        The PowerPulse 2 settings switches only ever exist on the sibling
        route (see `async_setup_entry`) and their write goes through the
        sibling PowerOcean's own MQTT connection, so availability also follows
        that connection, the same rule the wallbox's numbers and charging-mode
        select apply. The sibling is resolved fresh on every read: it is None
        with no PowerOcean in the entry, with two or more (a second one can
        join after setup, when the route is no longer unambiguous) and while
        the entry's coordinator table is gone during teardown, which is
        exactly `charge_action_route() == "sibling"`. Every other switch keeps
        the plain device availability.
        """
        if not (self.coordinator.device_available and super().available):
            return False
        if self.coordinator.device_type != DEVICE_TYPE_POWERPULSE2:
            return True
        sibling = self.coordinator.powerocean_sibling()
        return (
            sibling is not None
            and sibling.mqtt_client is not None
            and sibling.mqtt_client.is_connected()
        )

    async def async_added_to_hass(self) -> None:
        """Restore the last known on/off state when the entity is added.

        Enhanced Mode devices can take up to two minutes before the first
        full status frame arrives. Without a restored state HA renders the
        switch as unknown for that whole window. The restored state is only
        a placeholder: as soon as live data delivers the key, the live
        value always wins (see ``is_on``).
        """
        await super().async_added_to_hass()
        data = self.coordinator.data
        if data is not None and self._definition.state_key in data:
            return  # live value already present, nothing to restore
        last = await self.async_get_last_state()
        if last is None or last.state not in ("on", "off"):
            return  # discard unavailable/unknown restored states
        self._restored_is_on = last.state == "on"
        # Seed the write gate so an identical first live frame does not
        # trigger a redundant recorder write (mirrors the sensor restore).
        self._last_written_value = self._restored_is_on

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def is_on(self) -> bool | None:
        """Return true if the switch is on.

        During the optimistic lock window, returns the locally set value
        instead of the coordinator data to prevent flicker. When the key
        is missing from the coordinator data (e.g. right after a restart,
        before the first full status frame), falls back to the restored
        state. A live value always beats the restored one.

        The PowerPulse 2 settings switches show only what the wallbox
        reported: each one bit of the settings switch bits, or for Screen and
        LED Indicator (no bit mask) the on/off value of their own state key.
        Unknown (never off) while the report is absent, and no lock window or
        restored state.
        """
        if self.coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            reported = (self.coordinator.data or {}).get(self._definition.state_key)
            mask = self._definition.bit_mask
            if mask is None:
                return reported if isinstance(reported, bool) else None
            bits = as_known_int(reported)
            if bits is None:
                return None
            return bool(bits & mask)

        if time.monotonic() < self._optimistic_lock_until:
            return self._optimistic_value

        data = self.coordinator.data
        if data is not None and self._definition.state_key in data:
            value = data[self._definition.state_key]
            if value is None:
                return None
            if isinstance(value, (int, float)):
                return value != 0
            return bool(value)
        return self._restored_is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await self._send_command(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        await self._send_command(False)

    async def _send_command(self, turn_on: bool) -> None:
        """Send a SET command; apply the optimistic lock only on success.

        A failed send must not flip the UI to a state the device never
        received - the switch would show the wrong state for the whole
        lock window and then snap back.
        """
        if self.coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            # No optimistic state: the coordinator returns once the wallbox
            # has reported the new bits, and that report moves the switch.
            mask = self._definition.bit_mask
            if mask is None:
                # Screen and LED Indicator: a display value, not a bit.
                await self.coordinator.async_set_powerpulse_display(
                    self._definition.key, int(turn_on)
                )
                return
            await self.coordinator.async_set_powerpulse_switch_bit(
                mask, turn_on, self._definition.key
            )
            return

        if (
            self.coordinator.device_type == DEVICE_TYPE_POWEROCEAN
            and self._definition.key in POWERPULSE1_SWITCH_KEYS
        ):
            # PowerPulse 1 setting (#731). No optimistic state: the
            # coordinator returns once the PowerOcean's 209/8 report carries
            # the new value, and that report moves the switch.
            await self.coordinator.async_set_wallbox_setting(
                self._definition.key, turn_on
            )
            return

        schedule_slot = self._schedule_slot()
        if schedule_slot is not None:
            prefix, slot = schedule_slot
            try:
                ok = await self.coordinator.async_set_powerocean_schedule_armed(
                    prefix, slot, turn_on
                )
            except DeviceValueNotReported:
                # The slot is not in the device's task list. The switch is
                # still here because a retracted reading keeps its entity, but
                # there is no task behind it to arm.
                raise_set_gone(self.entity_id)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        # SmartPlug app-auth: use protobuf SET (JSON cmdCode only works on /open/ topic)
        if (
            self.coordinator.device_type == DEVICE_TYPE_SMARTPLUG
            and self.coordinator.enhanced_mode
            and self._definition.key == "plug_switch"
        ):
            payload = build_plug_switch_payload(
                turn_on, device_sn=self.coordinator.device_sn
            )
            ok = await self.coordinator.async_send_proto_set_command(
                payload, "plug_switch"
            )
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        if self.coordinator.device_type == DEVICE_TYPE_OCEAN2:
            try:
                ok = await self.coordinator.async_set_ocean2_storm_guard(turn_on)
            except DeviceValueNotReported:
                # The unit has not reported the switch yet. Temporary, so not
                # "unsupported".
                raise_set_not_ready(self.entity_id)
            except DeviceWriteRefused as err:
                raise_set_device_refused(self.entity_id, str(err))
            except ValueError as err:
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        if self.coordinator.device_type == DEVICE_TYPE_WAVE3:
            try:
                if self._definition.key == "do_not_disturb_enabled":
                    ok = await self.coordinator.async_send_wave3_do_not_disturb(turn_on)
                else:
                    ok = await self.coordinator.async_send_wave3_set(
                        self._definition.key, turn_on
                    )
            except DeviceValueNotReported:
                # No 1258 record yet since the restart. Temporary, so not
                # "unsupported".
                raise_set_not_ready(self.entity_id)
            except Wave3WriteRefused as err:
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        if self.coordinator.device_type == DEVICE_TYPE_STREAM_AC5000:
            ok = await self._async_set_stream_ac5000(turn_on)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        if (
            self.coordinator.device_type == DEVICE_TYPE_STREAM
            and self._definition.key == "feed_in_control_switch"
        ):
            ok = await self.coordinator.async_set_stream_feed_in_control(turn_on)
            if not ok:
                raise_set_failed(self.entity_id)
            # Seed the store with the value just written. The refresh the write
            # triggers usually reads the quota before the unit has applied the
            # change, and any push that arrives after the lock would otherwise
            # bring the old value back. The next report that carries the
            # feed-in mode overwrites the seed with device truth.
            state_key = self._definition.state_key
            self.coordinator.set_device_value(state_key, turn_on)
            if self.coordinator.data is not None:
                self.coordinator.data[state_key] = turn_on
            self._apply_optimistic(turn_on)
            return

        if (
            self.coordinator.device_type == DEVICE_TYPE_STREAM
            and self.coordinator.enhanced_mode
            and self._definition.key in ("ac_outlet_1_switch", "ac_outlet_2_switch")
        ):
            outlet = 1 if self._definition.key == "ac_outlet_1_switch" else 2
            ok = await self.coordinator.async_set_stream_ac_outlet(outlet, turn_on)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        if (
            self.coordinator.device_type == DEVICE_TYPE_DELTA3
            and (stem := self._port_priority_stem()) is not None
        ):
            # Flag and cutoff share one wire item, so the coordinator reads the
            # cutoff and sends both under its config lock, then seeds the flag:
            # a slider move before the device echoes the flag back must not
            # read the stale one and revert this switch.
            try:
                ok = await self.coordinator.async_set_delta3_port_priority(
                    stem, limited=turn_on
                )
            except DeviceValueNotReported:
                _LOGGER.debug(
                    "Port priority write for %s skipped - no cutoff reported yet",
                    self.entity_id,
                )
                raise_set_not_ready(self.entity_id)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic(turn_on)
            return

        command = self._build_command(turn_on)
        if command is None:
            raise_set_unsupported(self.entity_id)

        if self.coordinator.device_type == DEVICE_TYPE_DELTA3:
            ok = await self.coordinator.async_send_delta3_set(command)
        else:
            ok = await self.coordinator.async_send_set_command(command)
        if not ok:
            raise_set_failed(self.entity_id)
        self._apply_optimistic(turn_on)

    # Same NoReturn gap as number.py's _async_set_stream_value:
    # raise_set_unsupported always raises, ruff's RET503 does not see it
    # across the import from entity.py.
    async def _async_set_stream_ac5000(self, turn_on: bool) -> bool:  # noqa: RET503
        """Send one of the two STREAM AC 5000 switches as a config write.

        Both halves go out through the coordinator so they queue behind any
        other config write to this device rather than beside it.
        """
        key = self._definition.key

        if key == "backup_socket_switch":
            return await self.coordinator.async_set_stream_ac5000_backup_socket(turn_on)

        if key == "backup_reserve_switch":
            # Config field 30 holds the on/off and the reserve level, so the
            # level the user set has to travel with the switch. The number
            # entity owns that level, so this is the one config write whose
            # two halves sit on different platforms and the coordinator is
            # the only place that can serialise them.
            try:
                return await self.coordinator.async_set_stream_ac5000_backup_reserve(
                    enabled=turn_on
                )
            except DeviceValueNotReported:
                raise_set_not_ready(self.entity_id)
            except ValueError as err:
                raise_set_rejected(self.entity_id, str(err))

        raise_set_unsupported(self.entity_id)

    def _apply_optimistic(self, turn_on: bool) -> None:
        """Apply optimistic lock: immediately reflect the new state."""
        self._optimistic_value = turn_on
        self._optimistic_lock_until = time.monotonic() + OPTIMISTIC_LOCK_S
        self._write_state_always(turn_on)

    def _schedule_slot(self) -> tuple[str, int] | None:
        """Return the (family prefix, slot) for a PowerOcean schedule switch.

        Two families share this shape - the charge schedule (`schedule_`) and
        the feed-to-grid schedule (`feed_schedule_`) - and the prefix travels
        with the slot so the caller can route the write to the right task
        list without a second lookup.
        """
        if self.coordinator.device_type != DEVICE_TYPE_POWEROCEAN:
            return None
        key = self._definition.key
        for prefix in POWEROCEAN_SCHEDULE_PREFIXES:
            head = f"{prefix}_"
            if key.startswith(head) and key.endswith("_enabled"):
                return prefix, int(key[len(head) : -len("_enabled")])
        return None

    def _port_priority_stem(self) -> str | None:
        """Return the port stem for a port priority switch, else None."""
        key = self._definition.key
        if key.startswith("port_priority_") and key.endswith("_switch"):
            return key[len("port_priority_") : -len("_switch")]
        return None

    def _build_command(self, turn_on: bool) -> dict[str, Any] | None:
        """Build a SET command from legacy or declarative templates."""
        if self.coordinator.device_type == DEVICE_TYPE_DELTA3:
            return build_delta3_switch_command(self._definition.key, turn_on)

        if self.coordinator.device_type == DEVICE_TYPE_DELTA:
            commands = _get_delta_switch_commands(self.coordinator.delta_profile)
            declarative_templates = _get_delta_switch_declarative(
                self.coordinator.delta_profile
            )
        else:
            commands = _get_switch_commands(self.coordinator.device_type)
            declarative_templates = {}

        # Check declarative templates first (new switches)
        decl = declarative_templates.get(self._definition.key)
        if decl is not None:
            invert = decl.get("invert", False)
            value = (0 if turn_on else 1) if invert else (1 if turn_on else 0)

            params = {decl["param_key"]: value}
            if "extra_params" in decl:
                params.update(decl["extra_params"])

            return {
                "moduleType": decl["moduleType"],
                "operateType": decl["operateType"],
                "params": params,
            }

        # Legacy on/off templates
        cmd_key = "on" if turn_on else "off"
        return commands.get(self._definition.key, {}).get(cmd_key)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        rollback = getattr(self.coordinator, "_write_rollback_generation", 0)
        if rollback != self._seen_rollback_generation:
            self._seen_rollback_generation = rollback
            if self.coordinator.device_type == DEVICE_TYPE_OCEAN2:
                # A write of ours was refused or never confirmed and the
                # coordinator put the device value back. Holding the optimistic
                # lock now would keep showing the value the device did not take.
                # Scoped to the Ocean 2: other devices bump the generation for
                # writes that are not this switch's. On the Ocean 2 a rollback
                # of the Backup Reserve lifts the lock too, which is harmless:
                # the store holds this switch's own value, so nothing visible
                # changes.
                self._optimistic_lock_until = 0.0
        self._write_state_if_changed(self.is_on)


class EcoFlowStreamTaskSwitch(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowDeviceCoordinator],
    SwitchEntity,
):
    """One Stream schedule task, switched on or off by number and kind (#681, #738).

    The task is the entry with this number and kind in `scheduled_tasks`, the
    list the Scheduled Tasks sensor shows. For the kind's settable task the
    state is `scheduled_{kind}_enabled`, which the coordinator holds after a
    write against the stale report that follows it; for every other task it
    is the list entry. Unavailable while the list is unknown. A decoded list
    without this number and kind removes the switch
    (`_watch_for_stream_tasks`); the unavailable state only covers the moment
    until that removal lands.

    On a Stream Ultra (#738) the task list is a system setting: the switch is
    available only while the unit reports `main`, and the write goes through
    the shared role check.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self, coordinator: EcoFlowDeviceCoordinator, slot: int, kind: str
    ) -> None:
        """Initialize the switch for task `slot` of `kind`."""
        super().__init__(coordinator)
        self._slot = slot
        self._kind = kind
        self._attr_unique_id = (
            f"{coordinator.device_sn}_scheduled_task_{slot}_{kind}_enabled"
        )
        self._attr_translation_key = (
            "scheduled_charge_task" if kind == "charge" else "scheduled_discharge_task"
        )
        self._attr_translation_placeholders = {"slot": str(slot)}
        self._optimistic_value: bool | None = None
        self._optimistic_lock_until: float = 0.0

    def _task(self) -> dict[str, Any] | None:
        """Return this task's entry from the decoded list, None when absent."""
        tasks = (self.coordinator.data or {}).get("scheduled_tasks")
        if not isinstance(tasks, list):
            return None
        return next(
            (
                task
                for task in tasks
                if isinstance(task, dict)
                and task.get("slot") == self._slot
                and task.get("kind") == self._kind
            ),
            None,
        )

    @property
    def available(self) -> bool:
        """Return True while the device is reachable and lists this task."""
        if not (self.coordinator.device_available and super().available):
            return False
        if self._is_stream_system_task() and not stream_is_main(self.coordinator):
            return False
        return self._task() is not None

    def _is_stream_system_task(self) -> bool:
        """Whether this is a Stream Ultra task, a main-unit system setting."""
        return self.coordinator.device_type == DEVICE_TYPE_STREAM

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def is_on(self) -> bool | None:
        """Return the task's on/off state, the sent one during the lock."""
        if time.monotonic() < self._optimistic_lock_until:
            return self._optimistic_value
        task = self._task()
        if task is None:
            return None
        data = self.coordinator.data or {}
        if as_known_int(data.get(f"scheduled_{self._kind}_task_slot")) == self._slot:
            held = data.get(f"scheduled_{self._kind}_enabled")
            if isinstance(held, bool):
                return held
        enabled = task.get("enabled")
        return enabled if isinstance(enabled, bool) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the task's window and charging source."""
        task = self._task()
        if task is None:
            return None
        return {key: task.get(key) for key in ("start", "end", "source")}

    def _gate_value(self) -> tuple[Any, ...]:
        """The state plus attributes, so a window edit reaches the recorder."""
        attributes = self.extra_state_attributes or {}
        return (
            self.is_on,
            attributes.get("start"),
            attributes.get("end"),
            attributes.get("source"),
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch the task on."""
        await self._send_command(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the task off."""
        await self._send_command(False)

    async def _send_command(self, turn_on: bool) -> None:
        """Send the task's update entry; apply the optimistic lock only on success."""
        try:
            if self._is_stream_system_task():
                ok = await self.coordinator.async_set_stream_task_enabled(
                    self._slot, self._kind, turn_on
                )
            else:
                ok = await self.coordinator.async_set_stream_ac5000_task_enabled(
                    self._slot, self._kind, turn_on
                )
        except StreamNotMainUnit:
            raise_set_not_main_unit(self.entity_id)
        except StreamOnceTaskDatePassed as err:
            raise_set_once_task_date_passed(self.entity_id, err.task_date)
        except DeviceValueNotReported:
            if self._task() is not None or not isinstance(
                (self.coordinator.data or {}).get("scheduled_tasks"), list
            ):
                # The list or the current task's write settings are pending.
                raise_set_not_ready(self.entity_id)
            # The list is known and this task is not in it any more.
            raise_set_gone(self.entity_id)
        except ValueError as err:
            raise_set_rejected(self.entity_id, str(err))
        if not ok:
            raise_set_failed(self.entity_id)
        self._apply_optimistic(turn_on)

    def _apply_optimistic(self, turn_on: bool) -> None:
        """Show the sent state at once and hold it for the lock window."""
        self._optimistic_value = turn_on
        self._optimistic_lock_until = time.monotonic() + OPTIMISTIC_LOCK_S
        self._write_state_always(self._gate_value())

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._write_state_if_changed(self._gate_value())


class EcoFlowLocalControlSwitch(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowLocalModbusCoordinator],
    SwitchEntity,
):
    """Modbus control of a local entry: the heartbeat that takes control from the app.

    Deliberately not a RestoreEntity and not optimistic. The state is the
    coordinator's `control_enabled` flag, which is off after every restart,
    reload or reconfigure and turns off by itself when the heartbeat lapses;
    the coordinator announces that through its listeners, so the entity never
    holds a state of its own.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EcoFlowLocalModbusCoordinator,
        definition: EcoFlowSwitchDef,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.key
        self._attr_icon = definition.icon

    @property
    def available(self) -> bool:
        """Return True while the device answers its polls, or while control is on.

        An unavailable entity is skipped by Home Assistant's service calls, so
        a switch that is on stays available: "off" must always be reachable.
        """
        if self.coordinator.control_enabled:
            return True
        return self.coordinator.device_available and super().available

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return True while this integration sends the control heartbeat."""
        return self.coordinator.control_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Take control: write the first beat and start the heartbeat."""
        await self.coordinator.async_set_control(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the heartbeat; the unit hands control back to the app by itself."""
        await self.coordinator.async_set_control(False)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle a poll, a confirmed write or a lapsed heartbeat."""
        self._write_state_if_changed(self.is_on)


def _get_switch_defs(device_type: str, device_sn: str = "") -> list[EcoFlowSwitchDef]:
    """Return switch definitions based on device type.

    ``device_sn`` gates the STREAM AC 5000, Stream and Ocean 2 controls, which
    are confirmed on the variants that have produced a write frame of their
    own. See STREAM_AC5000_CONTROL_PREFIXES, STREAM_OUTLET_CONTROL_PREFIXES,
    STREAM_FEED_IN_CONTROL_PREFIXES and
    OCEAN2_CONTROLS (the Storm Guard switch is gated on the row's
    ``storm_param_full``).
    """
    if device_type == DEVICE_TYPE_DELTA:
        return DELTA2MAX_SWITCHES
    if device_type == DEVICE_TYPE_POWEROCEAN:
        return POWEROCEAN_SWITCHES
    if device_type == DEVICE_TYPE_SMARTPLUG:
        return SMARTPLUG_SWITCHES
    if device_type == DEVICE_TYPE_STREAM:
        defs = STREAM_SWITCHES if supports_stream_outlet_switches(device_sn) else []
        if supports_stream_feed_in_control(device_sn):
            defs = defs + STREAMFEEDIN_SWITCHES
        return defs
    if device_type == DEVICE_TYPE_DELTA3:
        if supports_delta3_usb_switch(device_sn):
            return DELTA3_SWITCHES + DELTA3USB_SWITCHES
        return DELTA3_SWITCHES
    if device_type == DEVICE_TYPE_STREAM_AC5000:
        if not supports_stream_ac5000_controls(device_sn):
            return []
        return STREAMAC5000_SWITCHES
    if device_type == DEVICE_TYPE_OCEAN2:
        if not supports_ocean2_storm_guard(device_sn):
            return []
        return OCEAN2_SWITCHES
    if device_type == DEVICE_TYPE_WAVE3:
        return WAVE3_SWITCHES
    if device_type == DEVICE_TYPE_POWERPULSE2:
        return POWERPULSE2_SWITCHES
    return []


def _get_switch_commands(device_type: str) -> dict[str, dict[str, dict[str, Any]]]:
    """Return command templates based on device type."""
    if device_type == DEVICE_TYPE_SMARTPLUG:
        return SMARTPLUG_SWITCH_COMMANDS
    return SWITCH_COMMANDS_R351


def _get_delta_switch_commands(
    delta_profile: str,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return Delta switch command templates for the selected profile."""
    if delta_profile == DELTA_PROFILE_R331:
        return SWITCH_COMMANDS_R331
    return SWITCH_COMMANDS_R351


def _get_delta_switch_declarative(delta_profile: str) -> dict[str, dict[str, Any]]:
    """Return Delta declarative switch templates for the selected profile."""
    if delta_profile == DELTA_PROFILE_R331:
        return SWITCH_DECLARATIVE_R331
    return SWITCH_DECLARATIVE_R351
