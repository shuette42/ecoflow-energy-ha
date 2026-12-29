"""Number platform for EcoFlow Energy."""

from __future__ import annotations

import logging
import math
import time
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DELTA2MAX_NUMBERS,
    DELTA3_NUMBERS,
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_OCEAN2,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERPULSE2,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_WAVE3,
    DOMAIN,
    NUMBER_COMMANDS,
    OCEAN2_NUMBERS,
    POWEROCEAN_NUMBERS,
    POWEROCEAN_SCHEDULE_PREFIXES,
    POWEROCEANLOCALONLY_NUMBERS,
    POWERPULSE2_NUMBERS,
    SMARTPLUG_NUMBER_COMMANDS,
    SMARTPLUG_NUMBERS,
    STREAM_MAIN_SOC_BOUNDS,
    STREAM_NUMBERS,
    STREAMAC5000_NUMBERS,
    WAVE3_NUMBERS,
    EcoFlowNumberDef,
    filter_defs_for_serial,
    ocean2_controls,
    powerpulse_control_allowed,
    stream_number_allowed,
    stream_number_controls,
    stream_reserve_floor_offset,
    supports_ocean2_reserve,
    supports_powerpulse_controls,
    supports_stream_ac5000_controls,
    supports_stream_task_controls,
)
from .coordinator import (
    DeviceValueNotReported,
    EcoFlowDeviceCoordinator,
    ScheduleTaskConflict,
    StreamNotMainUnit,
    StreamReserveBlockedByStream5000,
)
from .coordinator.local_modbus import (
    BATTERY_SETPOINT_CAP_W,
    EcoFlowLocalModbusCoordinator,
)
from .ecoflow.const import (
    POWEROCEAN_FEED_SCHEDULE_POWER_MIN_W,
    powerocean_parallel_units,
    schedule_power_max_w,
    schedule_power_min_w,
    supports_powerocean_led_write,
)
from .ecoflow.delta3_commands import (
    BACKUP_RESERVE_SOC_KEY,
    backup_reserve_soc_bounds,
    port_priority_soc_bounds,
)
from .ecoflow.delta3_commands import (
    build_number_command as build_delta3_number_command,
)
from .ecoflow.energy_stream import (
    STREAM_BACKUP_RESERVE_MAX,
    STREAM_TASK_POWER_MIN_W,
    STREAM_TASK_POWER_STEP_W,
    powerglow_max_power_w,
    powerpulse_controls,
    stream_backup_reserve_ceiling,
    stream_backup_reserve_floor,
    stream_task_power_upper_w,
)
from .ecoflow.parsers.smartplug import (
    build_plug_brightness_payload,
    build_plug_max_watts_payload,
)
from .ecoflow.stream_ac5000_commands import grid_output_upper_w
from .ecoflow.wave3_commands import Wave3WriteRefused
from .entity import (
    EcoFlowWriteGateMixin,
    as_known_int,
    raise_set_failed,
    raise_set_gone,
    raise_set_not_main_unit,
    raise_set_not_ready,
    raise_set_partner_unreported,
    raise_set_rejected,
    raise_set_reserve_blocked_by_stream5000,
    raise_set_schedule_conflict,
    raise_set_unsupported,
    reading_reported,
    stream_is_main,
    stream_reserve_bk_main,
    stream_task,
    stream_task_unique_id,
    watch_stream_tasks,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up EcoFlow numbers from a config entry."""
    coordinators: dict[
        str, EcoFlowDeviceCoordinator | EcoFlowLocalModbusCoordinator
    ] = hass.data[DOMAIN][entry.entry_id]
    entities: list[NumberEntity] = []

    for source in coordinators.values():
        if isinstance(source, EcoFlowLocalModbusCoordinator):
            # A local entry gets its two settings and nothing from the cloud
            # definition lists.
            entities.extend(
                (
                    EcoFlowLocalBatterySetpointNumber
                    if defn.key == "local_battery_setpoint_w"
                    else EcoFlowLocalNumber
                )(source, defn)
                for defn in POWEROCEANLOCALONLY_NUMBERS
            )
            continue
        coordinator = source
        if (
            coordinator.device_type == DEVICE_TYPE_POWERPULSE2
            and not supports_powerpulse_controls(coordinator.device_sn)
        ):
            continue
        defs = filter_defs_for_serial(
            _get_number_defs(
                coordinator.device_type,
                coordinator.device_sn,
                enhanced_mode=coordinator.enhanced_mode,
            ),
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
        if coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            # Each PowerPulse 2 number exists on exactly one write route
            # (PLAN-140/146), named by its own definition - a def without a
            # route restriction (none exist today) passes through unfiltered.
            route = coordinator.charge_action_route()
            defs = [
                defn
                for defn in defs
                if defn.powerpulse_route is None or defn.powerpulse_route == route
            ]
        pending: list[EcoFlowNumberDef] = []
        registry = er.async_get(hass)
        for defn in defs:
            if defn.enhanced_only and not coordinator.enhanced_mode:
                continue
            if defn.accessory and not reading_reported(coordinator, defn.state_key):
                pending.append(defn)
                continue
            if (
                _is_main_only_limit(coordinator, defn)
                and not stream_is_main(coordinator)
                and registry.async_get_entity_id(
                    "number", DOMAIN, f"{coordinator.device_sn}_{defn.key}"
                )
                is None
            ):
                # A system setting waits for the unit to report `main`. A unit
                # that was main before keeps its entity across a reload, it
                # is unavailable until the role is reported again (#753).
                pending.append(defn)
                continue
            if (
                _is_bk_main_only_reserve(coordinator, defn)
                and not stream_reserve_bk_main(coordinator)
                and registry.async_get_entity_id(
                    "number", DOMAIN, f"{coordinator.device_sn}_{defn.key}"
                )
                is None
            ):
                # The reserve waits until the unit reports `main` with no
                # STREAM 5000 / AC 5000 in Home Assistant (#865). One that was
                # created before keeps its entity, unavailable while the
                # condition fails (another unit is main).
                pending.append(defn)
                continue
            entities.append(EcoFlowNumber(coordinator, defn))

        if pending:
            _watch_for_accessory(entry, coordinator, pending, async_add_entities)

        if (
            coordinator.device_type == DEVICE_TYPE_STREAM
            and supports_stream_task_controls(coordinator.device_sn)
            and coordinator.enhanced_mode
        ):
            entities.extend(
                watch_stream_tasks(
                    entry,
                    coordinator,
                    async_add_entities,
                    domain="number",
                    suffix="power",
                    factory=EcoFlowStreamTaskPowerNumber,
                    kinds=frozenset({"discharge"}),
                    main_only=True,
                )
            )

    async_add_entities(entities)


def _is_main_only_limit(coordinator: Any, defn: EcoFlowNumberDef) -> bool:
    """Return whether `defn` is a Stream limit offered on the main unit only.

    The two SoC limits of a model whose row says `soc_main_only` (#753). The
    AC Pro keeps its numbers in every role and never answers True here.
    """
    if coordinator.device_type != DEVICE_TYPE_STREAM:
        return False
    if defn.key not in STREAM_MAIN_SOC_BOUNDS:
        return False
    row = stream_number_controls(coordinator.device_sn)
    return row is not None and row.soc_main_only


def _is_bk_main_only_reserve(coordinator: Any, defn: EcoFlowNumberDef) -> bool:
    """Return whether `defn` is a Stream Backup Reserve offered on a BK main only.

    The row of the model says `reserve_bk_main_only` (Stream Ultra X). The AC
    Pro keeps its reserve number in every role and never answers True here.
    """
    if coordinator.device_type != DEVICE_TYPE_STREAM or defn.key != "backup_reserve":
        return False
    row = stream_number_controls(coordinator.device_sn)
    return row is not None and row.reserve_bk_main_only


def _pending_ready(coordinator: Any, defn: EcoFlowNumberDef) -> bool:
    """Return whether a waiting number may be created now."""
    if _is_main_only_limit(coordinator, defn):
        return stream_is_main(coordinator)
    if _is_bk_main_only_reserve(coordinator, defn):
        return stream_reserve_bk_main(coordinator)
    return reading_reported(coordinator, defn.state_key)


@callback
def _watch_for_accessory(
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    pending: list[EcoFlowNumberDef],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add accessory numbers as soon as the device first reports their value.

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
            if _pending_ready(coordinator, definition)
        ]
        for definition in ready:
            pending.remove(definition)
        if ready:
            async_add_entities(
                [EcoFlowNumber(coordinator, definition) for definition in ready]
            )

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_accessory))


# The PowerPulse 2 current numbers whose ceiling follows the wallbox's row in
# `POWERPULSE_CONTROLS` (#725): every PowerPulse 2 number in amps.
_POWERPULSE_CURRENT_KEYS: frozenset[str] = frozenset(
    defn.key for defn in POWERPULSE2_NUMBERS if defn.unit == "A"
)

# Stream models whose LED write is still a test (#753): the device report is
# its only proof, so an acknowledged write never lands in the shared data. The
# BK31 write was exercised on hardware and keeps the shared optimistic value.
_STREAM_LED_READ_BACK_PREFIXES: frozenset[str] = frozenset({"BK11", "BK61"})

_NUMBER_CATEGORY_MAP = {
    "diagnostic": EntityCategory.DIAGNOSTIC,
    "config": EntityCategory.CONFIG,
}


class EcoFlowNumber(
    EcoFlowWriteGateMixin, CoordinatorEntity[EcoFlowDeviceCoordinator], RestoreNumber
):
    """An EcoFlow number entity with state restore across restarts."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: EcoFlowDeviceCoordinator,
        definition: EcoFlowNumberDef,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.key
        self._attr_icon = definition.icon
        self._attr_native_unit_of_measurement = definition.unit
        self._attr_native_min_value = definition.min_value
        self._attr_native_max_value = definition.max_value
        self._attr_native_step = definition.step
        if definition.slider:
            self._attr_mode = NumberMode.SLIDER
        if definition.entity_category:
            self._attr_entity_category = _NUMBER_CATEGORY_MAP.get(
                definition.entity_category
            )

        self._restored_value: float | None = None
        self._last_written_value: float | None = None
        self._last_written_bounds: tuple[float, float] | None = None
        self._optimistic_lock_until: float = 0.0
        # The requested value of a write whose proof is the read-back: held
        # by this entity alone during the lock, never written into the shared
        # coordinator data, so only a device report moves the sensor.
        self._local_optimistic_value: float | None = None
        # Seeded from the coordinator rather than from zero: an entity added
        # after a rollback already happened must not read that rollback as
        # one of its own.
        self._seen_rollback_generation: int = getattr(
            coordinator, "_write_rollback_generation", 0
        )

    @property
    def available(self) -> bool:
        """Return True if entity is available.

        Each PowerPulse 2 number exists on exactly one write route
        (PLAN-140/146), named by its own definition. Availability requires
        both that the coordinator's currently resolved route
        (`charge_action_route()`, fresh on every read) still matches the
        definition's route - not just any route - and that the connection
        matching route is up: a "sibling" control follows its PowerOcean's
        own MQTT connection, an "own" control follows the wallbox's own
        connection. The route match also covers teardown (the entry's
        coordinator table gone resolves to no route at all) and a route that
        has since become ambiguous, the same two cases
        `EcoFlowButton.available` handles for the wallbox start/stop
        controls, which are the ones created on both routes at once.
        """
        if not (self.coordinator.device_available and super().available):
            return False
        if _is_main_only_limit(
            self.coordinator, self._definition
        ) and not stream_is_main(self.coordinator):
            return False
        if _is_bk_main_only_reserve(
            self.coordinator, self._definition
        ) and not stream_reserve_bk_main(self.coordinator):
            return False
        if self.coordinator.device_type != DEVICE_TYPE_POWERPULSE2:
            return True
        defn_route = self._definition.powerpulse_route
        if defn_route is None:
            return True
        if self.coordinator.charge_action_route() != defn_route:
            return False
        if defn_route == "sibling":
            sibling = self.coordinator.powerocean_sibling()
            return (
                sibling is not None
                and sibling.mqtt_client is not None
                and sibling.mqtt_client.is_connected()
            )
        return (
            self.coordinator.mqtt_client is not None
            and self.coordinator.mqtt_client.is_connected()
        )

    async def async_added_to_hass(self) -> None:
        """Restore the last known value when the entity is added.

        Enhanced Mode devices can take up to two minutes before the first
        full status frame arrives. Without a restored value HA renders the
        number as an empty field for that whole window. The restored value
        is only a placeholder: as soon as live data delivers the key, the
        live value always wins (see ``native_value``).
        """
        await super().async_added_to_hass()
        data = self.coordinator.data
        if data is not None and self._definition.state_key in data:
            return  # live value already present, nothing to restore
        last = await self.async_get_last_number_data()
        if last is None or last.native_value is None:
            return  # nothing restorable (e.g. state was unknown/unavailable)
        value = float(last.native_value)
        upper = self.native_max_value
        if self._is_stream_backup_reserve():
            # The charge limit is not reported yet at restore time, so the
            # live ceiling is the declared fallback. A stored reserve above it
            # (up to a reported Max Charge SoC of 100) is still valid.
            upper = float(STREAM_BACKUP_RESERVE_MAX)
        if value < self.native_min_value or value > upper:
            return  # out-of-range restored values are discarded
        self._restored_value = value
        # Seed the write gate so an identical first live frame does not
        # trigger a redundant recorder write (mirrors the sensor restore).
        self._last_written_value = value

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        rollback = getattr(self.coordinator, "_write_rollback_generation", 0)
        if rollback != self._seen_rollback_generation:
            # A write of ours was rejected and the coordinator restored the
            # device value. Holding the optimistic lock now would keep showing
            # the value the device refused, and on a dead connection no later
            # update would ever correct it.
            self._seen_rollback_generation = rollback
            self._optimistic_lock_until = 0.0
        elif time.monotonic() < self._optimistic_lock_until:
            # The hold keeps the value, never the availability: a lost
            # connection or role is announced once and must not wait for the
            # next report.
            if self.available != self._last_written_available:
                self._write_state_always(self.native_value)
            return
        self._local_optimistic_value = None
        if self._bounds_moved():
            # Home Assistant snapshots min/max into the state machine only on
            # a state write, and the gate skips writes when the value did not
            # move. A battery-limit change would otherwise leave stale bounds
            # published: the frontend then offers cutoffs the service call
            # rejects, or refuses cutoffs that became legal. Checked after the
            # lock on purpose - the next push (about a second later) catches
            # up, and writing mid-lock could resurface the bounced value the
            # lock exists to suppress.
            self._write_state_always(self.native_value)
            return
        self._write_state_if_changed(self.native_value)

    @property
    def native_value(self) -> float | None:
        """Return the current value, falling back to the restored one.

        Only a MISSING key falls back to the restored value. A key present
        with value None is an explicit clear and shows as unknown. A live
        value always beats the restored one.
        """
        data = self.coordinator.data
        if (
            self._local_optimistic_value is not None
            and time.monotonic() < self._optimistic_lock_until
        ):
            value: Any = self._local_optimistic_value
        elif data is None or self._definition.state_key not in data:
            return self._restored_value
        else:
            value = data[self._definition.state_key]
        if value is None:
            return None
        try:
            fval = float(value)
            # Show clean integers when step is >= 1 (no fractional steps)
            if self._attr_native_step and self._attr_native_step >= 1:
                return round(fval)
            return fval
        except (TypeError, ValueError):
            return None

    @property
    def native_min_value(self) -> float:
        """Return the lower bound, narrowed where the device derives it."""
        bounds = self._derived_bounds()
        if bounds is None:
            return self._attr_native_min_value
        return bounds[0]

    @property
    def native_max_value(self) -> float:
        """Return the upper bound, narrowed where the device derives it."""
        bounds = self._derived_bounds()
        if bounds is None:
            return self._attr_native_max_value
        return bounds[1]

    def _derived_bounds(self) -> tuple[float, float] | None:
        """Return the runtime bounds, or None where the declared range holds.

        Three controls have a range the device moves under them. Two follow a
        battery limit the user can change while HA runs, the Delta 3 port
        priority cutoffs and the Stream backup reserve. The third, the STREAM
        AC 5000 grid-tied output, follows a ceiling only EcoFlow can raise.
        The scheduled charge power is a fourth of a different kind: its floor
        follows the reported pack count, its ceiling the model. The
        feed-to-grid schedule's export power is a fifth: its floor is fixed
        and its ceiling follows the device's own feed limit once reported,
        the declared range otherwise. The Delta 3 backup reserve is a sixth: it
        runs from five points above the discharge limit to the charge limit.
        The PowerGlow heating rod's target power is a seventh: its ceiling
        follows the prefix of the rod's own serial (`heating_rod_sn`), the
        declared range until that serial is reported.
        The PowerPulse 2 current numbers are an eighth: each ends at its
        wallbox row's ceiling (16 A Solar Minimum on every variant), and both
        Custom Charging Current and Charging Current Setpoint also end at the
        reported Maximum Current, rounded down to whole amps and never below
        the 6 A floor (#725, #899).
        Every other number keeps the range its definition declares.
        """
        if _is_main_only_limit(self.coordinator, self._definition):
            low, high = STREAM_MAIN_SOC_BOUNDS[self._definition.key]
            return float(low), float(high)
        schedule_slot = self._schedule_slot()
        if schedule_slot is not None:
            return self._schedule_power_bounds(schedule_slot[0])
        if self._port_priority_stem() is not None:
            lower, upper = self._port_priority_bounds()
            return float(lower), float(upper)
        if self._is_delta3_backup_reserve():
            lower, upper = self._delta3_backup_reserve_bounds()
            return float(lower), float(upper)
        if self._is_stream_ac5000_grid_output():
            ceiling = as_known_int(
                (self.coordinator.data or {}).get("_grid_output_ceiling_w")
            )
            # The reported ceiling is used directly, also above the declared
            # 2500 W (3500 on #872, 7200 on a linked pair, #401). A ceiling
            # not yet reported, 0, or above the plausible maximum falls back
            # to the declared top. The coordinator checks a write against the
            # same function, so the range offered is the range enforced.
            # Named apart from `upper` above: mypy infers a function-scope
            # variable's type from its first binding (the `tuple[int, int]`
            # unpack a few lines up), and this branch never runs alongside
            # that one. Reusing the name would make the checker flag its
            # own float here as incompatible with that unrelated int.
            ceiling_upper = float(grid_output_upper_w(ceiling))
            return self._attr_native_min_value, ceiling_upper
        if self._is_stream_backup_reserve():
            data = self.coordinator.data or {}
            # Read through `as_known_int`, not raw: HA hands `number.set_value`
            # a float, so for the seconds between a discharge-limit write and
            # the device echoing it back the key holds 40.0 rather than 40. A
            # strict check there would drop the floor to the declared 3 for
            # exactly as long as the value is in flight.
            floor = stream_backup_reserve_floor(
                as_known_int(data.get("min_discharge_soc_pct")),
                int(self._attr_native_min_value),
                int(self._attr_native_max_value),
            )
            # The ceiling follows the reported charge limit (D871), the
            # declared maximum until it is reported. Named apart from
            # `ceiling` and `upper` above for the same mypy reason.
            stream_upper = stream_backup_reserve_ceiling(
                as_known_int(data.get("max_charge_soc_pct")),
                floor,
                int(self._attr_native_max_value),
            )
            return float(floor), float(stream_upper)
        if self._is_ocean2_backup_reserve():
            # The reserve can never exceed the device's own SoC ratio (field
            # 92): both readings of that field give reserve <= 92, and every
            # captured pair satisfies it. The floor is the model's own row in
            # OCEAN2_CONTROLS (RE11 1, RE41 0, RE43 1), not the declared
            # minimum. An unknown 92 keeps the full range from that floor to
            # the declared maximum; the write is refused then anyway. A model
            # with `reserve_ceiling_follows` (RE41) is not capped by 92 at
            # all (see below). Read through `as_known_int` for the same
            # reason as the Stream branch above.
            row = ocean2_controls(self.coordinator.device_sn)
            if row is None or row.reserve_floor is None:
                return None
            # Named apart from `floor` in the Stream branch above, for the
            # reason given at `ceiling_upper`: one name, two inferred types.
            reserve_floor = float(row.reserve_floor)
            if row.reserve_ceiling_follows:
                # RE41: the write raises field 92 with the reserve (as the
                # app does), so the slider runs to the declared maximum
                # whatever 92 reads, and also while 92 is unknown.
                return reserve_floor, self._attr_native_max_value
            ratio = as_known_int(
                (self.coordinator.data or {}).get("edev_soc_ratio_pct")
            )
            if ratio is None:
                return reserve_floor, self._attr_native_max_value
            # Named apart from `upper` in the Delta 3 branch above, for the
            # reason given at `ceiling_upper`: one name, two inferred types.
            ratio_upper = min(self._attr_native_max_value, float(ratio))
            if ratio_upper < reserve_floor:
                # Never invert the range: a ratio below the floor would leave
                # a control whose slider ends cross.
                return None
            return reserve_floor, ratio_upper
        if self._is_powerglow_target_power():
            # The app caps the prompt by the rod's serial prefix, and only the
            # rod's own 212/8 report carries that serial. A missing or
            # malformed one keeps the declared (highest) range; the
            # coordinator re-checks the value against the same ceiling.
            rod_sn = (self.coordinator.data or {}).get("heating_rod_sn")
            if not isinstance(rod_sn, str) or len(rod_sn) != 16:
                return None
            return self._attr_native_min_value, float(powerglow_max_power_w(rod_sn))
        if (
            self.coordinator.device_type == DEVICE_TYPE_POWERPULSE2
            and self._definition.key in _POWERPULSE_CURRENT_KEYS
        ):
            # The declared range is the widest of all variants; each wallbox
            # runs to its own row's ceiling (#725), never past the declared one.
            # Named apart from `row` in the Ocean 2 branch above, for the
            # reason given at `ceiling_upper`: one name, two inferred types.
            pulse_row = powerpulse_controls(self.coordinator.device_sn)
            if pulse_row is None:
                return None
            key = self._definition.key
            if key == "ev_solar_min_current_a":
                # The app stops the Solar Minimum Current at the row's own
                # ceiling, below a C371's 32 A Maximum (#725).
                pulse_upper = float(pulse_row.solar_min_current_a)
            else:
                pulse_upper = float(pulse_row.max_current_a)
            if key in ("ev_custom_current_a", "ev_charge_current_a"):
                # The app keeps Custom Charging Current and standalone Charging
                # Current Setpoint at or below the reported Maximum Current,
                # and the setters refuse above it. Whole amps only, so a
                # non-whole maximum rounds down; one at or below the floor
                # collapses the range to the floor. An unreported maximum keeps
                # the row ceiling: never guessed.
                maximum = (self.coordinator.data or {}).get("ev_max_current_a")
                if (
                    isinstance(maximum, (int, float))
                    and not isinstance(maximum, bool)
                    and math.isfinite(maximum)
                    and maximum < pulse_upper
                ):
                    pulse_upper = max(
                        float(self._attr_native_min_value),
                        float(math.floor(maximum)),
                    )
            return self._attr_native_min_value, min(
                pulse_upper, self._attr_native_max_value
            )
        return None

    def _is_powerglow_target_power(self) -> bool:
        """Return True for the PowerGlow heating rod's target power setpoint.

        The key is shared with the diagnostic sensor, which lives on another
        platform; the device type keeps the rule off every other device.
        """
        return (
            self._definition.key == "heating_rod_target_power_w"
            and self.coordinator.device_type == DEVICE_TYPE_POWEROCEAN
        )

    def _is_stream_ac5000_grid_output(self) -> bool:
        """Return True for the grid-tied output setpoint on this family.

        Its upper bound is the device's own ceiling on `f10.6`, not a
        constant: EcoFlow sets it per account and installation, and it has
        been seen from 600 W to 7200 W. Any fixed figure would offer some
        owners a range the device does not honour and stop others short of
        the one it does (`grid_output_upper_w`).
        """
        return (
            self._definition.key == "max_grid_output_power_w"
            and self.coordinator.device_type == DEVICE_TYPE_STREAM_AC5000
        )

    def _is_stream_backup_reserve(self) -> bool:
        """Return True for the Stream backup reserve on a write-gated model.

        The key alone does not identify it: the STREAM AC 5000 carries a
        backup reserve of its own. The gate is the row's reserve floor offset
        in STREAM_NUMBER_CONTROLS, not the presence of a row: a row may admit
        the LED alone. The number is only created behind that gate
        (`_get_number_defs`), so the check is a second line of defence.
        """
        return (
            self._definition.key == "backup_reserve"
            and self.coordinator.device_type == DEVICE_TYPE_STREAM
            and stream_reserve_floor_offset(self.coordinator.device_sn) is not None
        )

    def _is_ocean2_backup_reserve(self) -> bool:
        """Return True for the Ocean 2 backup reserve.

        The key alone does not identify it: Stream, STREAM AC 5000 and
        PowerOcean carry a `backup_reserve` of their own, each with its own
        bounds rule. The device type separates them; the entity only exists on
        a serial `supports_ocean2_reserve` lets through.
        """
        return (
            self._definition.key == "backup_reserve"
            and self.coordinator.device_type == DEVICE_TYPE_OCEAN2
        )

    def _schedule_power_bounds(self, prefix: str) -> tuple[float, float] | None:
        """Return the power range the app would offer for this unit's slot.

        The charge schedule (`schedule`) keeps its existing rule: the floor is
        100 W per online battery pack and the ceiling comes from the serial
        prefix, which is exactly how the app builds this prompt - neither is
        a device-reported rating, and no frame carries one. A pack count that
        has not arrived yet gives the one-pack floor rather than zero, because
        the app cannot send zero and what the device would do with it has
        never been seen.

        The feed-to-grid schedule (`feed_schedule`) has a fixed floor and a
        ceiling that is a real device reading, `ems_feed_power_limit_w`, once
        it has been reported. Before that - or if it reads back at or below
        the floor, which no capture has ever shown - `None` falls through to
        the declared range so the control still has bounds to offer.
        """
        if prefix == "feed_schedule":
            ceiling = as_known_int(
                (self.coordinator.data or {}).get("ems_feed_power_limit_w")
            )
            if ceiling is None or ceiling <= POWEROCEAN_FEED_SCHEDULE_POWER_MIN_W:
                return None
            return float(POWEROCEAN_FEED_SCHEDULE_POWER_MIN_W), float(ceiling)

        data = self.coordinator.data or {}
        packs = as_known_int(data.get("bp_online_sum"))
        upper = schedule_power_max_w(
            self.coordinator.device_sn, powerocean_parallel_units(data)
        )
        lower = schedule_power_min_w(packs)
        if lower > upper:
            # More packs than the model's ceiling allows for at 100 W each.
            # No installation looks like this, and a floor above the ceiling
            # would leave a control that cannot be moved at all.
            lower = schedule_power_min_w(None)
        return float(lower), float(upper)

    def _port_priority_stem(self) -> str | None:
        """Return the port stem for a port priority cutoff, else None."""
        key = self._definition.key
        if key.startswith("port_priority_") and key.endswith("_soc"):
            return key[len("port_priority_") : -len("_soc")]
        return None

    def _port_priority_bounds(self) -> tuple[int, int]:
        """Return the cutoff bounds derived from the device's battery limits."""
        data = self.coordinator.data or {}
        return port_priority_soc_bounds(
            data.get("max_charge_soc_pct"), data.get("min_discharge_soc_pct")
        )

    def _is_delta3_backup_reserve(self) -> bool:
        """Return True for the Delta 3 backup reserve level."""
        return (
            self._definition.key == BACKUP_RESERVE_SOC_KEY
            and self.coordinator.device_type == DEVICE_TYPE_DELTA3
        )

    def _delta3_backup_reserve_bounds(self) -> tuple[int, int]:
        """Return the reserve bounds derived from the device's battery limits.

        Read through `as_known_int`: HA hands `number.set_value` a float, so a
        limit just written holds 80.0 until the device echoes it back.
        """
        data = self.coordinator.data or {}
        return backup_reserve_soc_bounds(
            as_known_int(data.get("max_charge_soc_pct")),
            as_known_int(data.get("min_discharge_soc_pct")),
        )

    def _bounds_moved(self) -> bool:
        """Return True after recording a change of the derived slider bounds.

        A number with a declared range keeps it for good and never reports a
        move; only the controls with runtime bounds can.
        """
        bounds = self._derived_bounds()
        if bounds is None:
            return False
        if bounds == self._last_written_bounds:
            return False
        self._last_written_bounds = bounds
        return True

    async def async_set_native_value(self, value: float) -> None:
        """Set a new value via the EcoFlow IoT API."""
        if self.coordinator.device_type == DEVICE_TYPE_POWERPULSE2:
            # No optimistic apply: the coordinator returns only once the
            # wallbox has reported the new value on its own settings report
            # or heartbeat, and that report is what updates the store
            # (PLAN-146, PLAN-140).
            key = self._definition.key
            if key in ("ev_screen_brightness_pct", "ev_led_brightness_pct"):
                # Display brightness (PLAN-188): percent, four steps. The
                # setter refuses any other value with its own message, so the
                # amps guard below must not speak for these two.
                requested: float = int(value) if value.is_integer() else value
                await self.coordinator.async_set_powerpulse_display(key, requested)
                return
            if int(value) != value:
                raise_set_rejected(self.entity_id, "whole amps only")
            if key == "ev_charge_current_a":
                await self.coordinator.async_set_powerpulse_charge_current(int(value))
            elif key == "ev_solar_min_current_a":
                await self.coordinator.async_set_powerpulse_solar_min_current(
                    int(value)
                )
            elif key == "ev_custom_current_a":
                await self.coordinator.async_set_powerpulse_custom_current(int(value))
            else:
                await self.coordinator.async_set_powerpulse_max_current(int(value))
            return
        # PowerOcean uses protobuf SET via Enhanced Mode (WSS)
        if self.coordinator.device_type == DEVICE_TYPE_POWEROCEAN:
            await self._async_set_powerocean_value(value)
            return
        if self.coordinator.device_type == DEVICE_TYPE_STREAM:
            ok = await self._async_set_stream_value(self._definition.key, value)
            if not ok:
                raise_set_failed(self.entity_id)
            # Shown and stored as sent: a fraction left in the store would make
            # the next grouped write treat this limit as unreported.
            value = float(int(value))
            if (
                self._definition.key == "led_brightness"
                and self.coordinator.device_sn[:4] in _STREAM_LED_READ_BACK_PREFIXES
            ):
                self._apply_local_optimistic_number(value)
            else:
                self._apply_optimistic_number(value)
            return
        if self.coordinator.device_type == DEVICE_TYPE_STREAM_AC5000:
            ok = await self._async_set_stream_ac5000_value(self._definition.key, value)
            if not ok:
                raise_set_failed(self.entity_id)
            # Stored as sent: a fraction would read as "not reported" to the
            # partner control of the next write.
            value = float(int(value))
            self._apply_optimistic_number(value)
            return
        if self._is_ocean2_backup_reserve():
            try:
                ok = await self.coordinator.async_set_ocean2_backup_reserve(int(value))
            except DeviceValueNotReported:
                # No fresh snapshot to take the ceiling from. Temporary, so not
                # "unsupported".
                raise_set_not_ready(self.entity_id)
            except ValueError as err:
                # Above the device's own ratio, or outside the model's floor..100.
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_number(value)
            return
        if self.coordinator.device_type == DEVICE_TYPE_WAVE3:
            try:
                ok = await self.coordinator.async_send_wave3_set(
                    self._definition.key, value
                )
            except Wave3WriteRefused as err:
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            if (
                self._definition.key == "switch_off_timer_min"
                and self.coordinator.data is not None
                and not self.coordinator.data.get("running")
            ):
                # Standby arrived while the write was in flight and reset the
                # timer to 0; do not overwrite that reset with the stale value.
                return
            self._apply_optimistic_number(value)
            return
        if self.coordinator.device_type == DEVICE_TYPE_DELTA3:
            stem = self._port_priority_stem()
            if stem is not None:
                # Flag and cutoff share one wire item: the coordinator reads
                # the flag and sends both under its config lock, then seeds
                # the cutoff only. The cutoff is clamped to the battery limits
                # and the clamped value is what the entity shows.
                lower, upper = self._port_priority_bounds()
                clamped = max(lower, min(upper, int(round(value))))
                try:
                    ok = await self.coordinator.async_set_delta3_port_priority(
                        stem, cutoff_soc=clamped
                    )
                except DeviceValueNotReported:
                    _LOGGER.debug(
                        "Port priority write for %s skipped - port state not "
                        "reported yet",
                        self.entity_id,
                    )
                    raise_set_not_ready(self.entity_id)
                if not ok:
                    raise_set_failed(self.entity_id)
                self._apply_optimistic_number(clamped)
                return
            if self._is_delta3_backup_reserve():
                lower, upper = self._delta3_backup_reserve_bounds()
                value = max(lower, min(upper, value))
            command = build_delta3_number_command(self._definition.key, value)
            if command is None:
                raise_set_unsupported(self.entity_id)
            ok = await self.coordinator.async_send_delta3_set(command)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_number(value)
            return

        # Smart Plug number commands
        sp_template = SMARTPLUG_NUMBER_COMMANDS.get(self._definition.key)
        if sp_template is not None:
            # App-auth: use protobuf SET (JSON cmdCode only works on /open/ topic)
            if self.coordinator.enhanced_mode:
                ok = await self._async_set_smartplug_proto(self._definition.key, value)
                if not ok:
                    raise_set_failed(self.entity_id)
                self._apply_optimistic_number(value)
                return

            # Standard Mode: JSON cmdCode format
            scale = sp_template.get("scale", 1)
            command = {
                "sn": self.coordinator.device_sn,
                "cmdCode": sp_template["cmdCode"],
                "params": {sp_template["param_key"]: int(value * scale)},
            }
            ok = await self.coordinator.async_send_set_command(command)
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_number(value)
            return

        # Delta uses moduleType/operateType format
        cmd_template = NUMBER_COMMANDS.get(self._definition.key)
        if cmd_template is None:
            raise_set_unsupported(self.entity_id)

        params = {cmd_template["param_key"]: int(value)}
        # Mirror the value into additional param keys (e.g. acChgCfg sends
        # the same watts as slowChgWatts and fastChgWatts, issue #95).
        for extra_key in cmd_template.get("value_params", []):
            params[extra_key] = int(value)
        if "extra_params" in cmd_template:
            params.update(cmd_template["extra_params"])

        command = {
            "moduleType": cmd_template["moduleType"],
            "operateType": cmd_template["operateType"],
            "params": params,
        }

        ok = await self.coordinator.async_send_set_command(command)
        if not ok:
            raise_set_failed(self.entity_id)
        self._apply_optimistic_number(value)

    def _apply_optimistic_number(self, value: float) -> None:
        """Apply optimistic lock: immediately reflect the new value."""
        state_key = self._definition.state_key
        self.coordinator.set_device_value(state_key, value)
        if self.coordinator.data is not None:
            self.coordinator.data[state_key] = value
        self._optimistic_lock_until = time.monotonic() + 5.0
        self._write_state_always(float(value))

    def _apply_local_optimistic_number(self, value: float) -> None:
        """Show the requested value on this entity only, for the lock.

        For a write whose proof is the device's read-back: the shared data
        (and the read-only sensor on the same key) keeps the reported value,
        and after the lock the next update shows what the device reports.
        """
        self._local_optimistic_value = float(value)
        self._optimistic_lock_until = time.monotonic() + 5.0
        self._write_state_always(float(value))

    async def _async_set_smartplug_proto(self, key: str, value: float) -> bool:
        """Set a SmartPlug number value via WSS Protobuf (app-auth mode)."""
        sn = self.coordinator.device_sn
        if key == "led_brightness":
            # User sets 0-100%, device expects 0-1023
            raw_brightness = int(round(value * 1023.0 / 100.0))
            payload = build_plug_brightness_payload(raw_brightness, device_sn=sn)
            label = "brightness"
        elif key == "max_watts":
            payload = build_plug_max_watts_payload(int(value), device_sn=sn)
            label = "max_watts"
        else:
            # Nothing was ever sent, so "did not reach the device" would be
            # the wrong thing to tell the user.
            raise_set_unsupported(self.entity_id)
        return await self.coordinator.async_send_proto_set_command(payload, label)

    async def _async_set_powerocean_value(self, value: float) -> None:
        """Set a PowerOcean number value via WSS Protobuf.

        SysBatChgDsgSet (cmd_id=112) is sent as an app-replay payload:
        field 1=100 constant, field 2=backup_reserve_pct, field 4=
        solar_surplus_pct (app-UI state), plus field 3 with the same value
        (EMS state) on every unit except the PowerOcean Plus family, whose
        app sends fields 1, 2 and 4 only. The unchanged value is read from
        coordinator data so both slider positions stay consistent with the
        device and the EcoFlow app.

        SET delivery goes through the coordinator's debouncer so that
        rapid-fire slider drags coalesce into a single frame.
        """
        key = self._definition.key
        int_value = int(value)

        if key == "ems_led_brightness":
            # LED brightness (Discussion #638), cmd 96/119. The device echoes
            # the level on 96/8 within a second; the optimistic value covers
            # that gap and a write of the level already set, which gets no echo.
            # It stays on this entity: the read-back is the proof of the write.
            if int_value != value:
                raise_set_rejected(self.entity_id, "whole numbers only")
            try:
                ok = await self.coordinator.async_set_powerocean_led_brightness(
                    int_value
                )
            except ValueError as err:
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_local_optimistic_number(value)
            return

        if key in ("heating_rod_target_power_w", "heating_rod_target_temp_c"):
            # PowerGlow heating rod (#7). No optimistic apply: the coordinator
            # returns only once the rod's own 212/8 report carries the value,
            # and that report is what updates the store. Range and offline
            # refusals are raised there as translated errors.
            if int_value != value:
                raise_set_rejected(self.entity_id, "whole numbers only")
            if key == "heating_rod_target_power_w":
                await self.coordinator.async_set_powerglow_value(
                    "target_power", int_value
                )
            else:
                await self.coordinator.async_set_powerglow_value(
                    "target_temp", int_value
                )
            return

        schedule_slot = self._schedule_slot()
        if schedule_slot is not None:
            prefix, slot = schedule_slot
            try:
                ok = await self.coordinator.async_set_powerocean_schedule_power(
                    prefix, slot, int_value
                )
            except DeviceValueNotReported:
                # The write needs four fields the device owns, and composing
                # one would rewrite the recurrence the owner set in the app.
                # Two different situations reach here and they need different
                # words: a schedule the device has stopped reporting is gone
                # and will not come back on its own, while a slot that simply
                # has not been reported yet resolves with the next frame. The
                # armed flag tells them apart, because a retracted slot
                # publishes it as None.
                if not isinstance(
                    self.coordinator.device_data.get(f"{prefix}_{slot}_enabled"),
                    bool,
                ):
                    raise_set_gone(self.entity_id)
                raise_set_not_ready(self.entity_id)
            except ValueError as err:
                raise_set_rejected(self.entity_id, str(err))
            if not ok:
                raise_set_failed(self.entity_id)
            # The int, not the float Home Assistant handed in: the coordinator
            # has already seeded this key with the int it put on the wire, and
            # re-seeding the same key as a float would leave the type of a
            # stored reading depending on which path last wrote it.
            self._apply_optimistic_number(int_value)
            return

        if self.coordinator.data is None:
            # Both PowerOcean sliders are sent as a pair, so the unchanged
            # one has to be read from coordinator data. Without data there
            # is nothing to send, and silently doing nothing would look
            # like a successful write. Nothing was sent either, so this is
            # "not ready", not "did not reach the device".
            raise_set_not_ready(self.entity_id)

        if key == "backup_reserve":
            # Read the current solar-surplus from the user-side mirror
            # (ems_app_surplus_pct = dev_soc), not from the EMS-side
            # ems_backup_ratio_pct which can be clamped/derived. The
            # constraint backup <= solar must hold against the user's
            # actual surplus setting.
            #
            # A missing key or an explicit None (the device reported no
            # value for this field, see ADR-011) means the surplus is
            # unknown. Guessing a pair would either send the device a
            # placeholder or silently move the app-side surplus to a value
            # the user never chose - a refusal that names the missing half
            # is the honest failure. Not "did not reach the device" (nothing
            # was sent) and not "try again" (a unit that sends the surplus in no
            # message we read, for example an R372 before field 352 was
            # read, #631, would never clear it).
            current_solar = self.coordinator.data.get("ems_app_surplus_pct")
            if current_solar is None:
                raise_set_partner_unreported(
                    self.entity_id, "set_command_surplus_unreported"
                )
            backup = int_value
            solar = max(int(current_solar), backup)  # enforce backup <= solar
            self.coordinator.mark_user_surplus_set()
            ok = await self.coordinator.async_set_powerocean_soc_debounced(
                backup, solar
            )
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_number(value)
            return

        if key == "solar_surplus_threshold":
            # Mirror of the backup_reserve branch above (ADR-011 decision 4,
            # amended): a missing key or an explicit None means the
            # discharge lower limit is unknown. Guessing 0 here would move
            # it to the value that lets the battery discharge fully - a
            # setting the user never chose - so the write is refused the
            # same way the other half of the pair already is.
            current_backup = self.coordinator.data.get("ems_discharge_lower_limit_pct")
            if current_backup is None:
                raise_set_partner_unreported(
                    self.entity_id, "set_command_backup_unreported"
                )
            solar = int_value
            backup = min(int(current_backup), solar)  # enforce backup <= solar
            self.coordinator.mark_user_surplus_set()
            ok = await self.coordinator.async_set_powerocean_soc_debounced(
                backup, solar
            )
            if not ok:
                raise_set_failed(self.entity_id)
            self._apply_optimistic_number(value)
            return

        raise_set_unsupported(self.entity_id)

    def _schedule_slot(self) -> tuple[str, int] | None:
        """Return the (family prefix, slot) for a PowerOcean schedule number.

        The device type is checked before the key, as the switch does: the
        write this routes to is a PowerOcean frame, so a key of the same shape
        on another device must not reach it. No other device defines one
        today, and this is here so that adding one cannot quietly change where
        it is sent. Two families share this shape - the charge schedule
        (`schedule_`) and the feed-to-grid schedule (`feed_schedule_`) - and
        the prefix travels with the slot so the caller can route the write to
        the right task list without a second lookup.
        """
        if self.coordinator.device_type != DEVICE_TYPE_POWEROCEAN:
            return None
        key = self._definition.key
        for prefix in POWEROCEAN_SCHEDULE_PREFIXES:
            head = f"{prefix}_"
            if key.startswith(head) and key.endswith("_power_w"):
                return prefix, int(key[len(head) : -len("_power_w")])
        return None

    # Every path through this function either returns or ends in
    # raise_set_unsupported/raise_set_not_ready/raise_set_rejected, all typed
    # NoReturn in entity.py. Ruff's RET503 does not resolve NoReturn across
    # that import, so it sees the trailing call as a fall-through.
    async def _async_set_stream_value(self, key: str, value: float) -> bool:  # noqa: RET503
        """Set a Stream AC Pro number value via WSS Protobuf SET.

        JSON SET does not work on the /app/ WSS topic (SmartPlug proves
        this). Stream numbers are sent as protobuf ConfigWrite frames.
        """
        if key == "backup_reserve":
            try:
                return await self.coordinator.async_set_stream_backup_reserve(
                    int(value)
                )
            except StreamNotMainUnit:
                raise_set_not_main_unit(self.entity_id)
            except StreamReserveBlockedByStream5000:
                raise_set_reserve_blocked_by_stream5000(self.entity_id)
        if key in ("stream_charge_limit", "stream_discharge_limit"):
            if (
                _is_main_only_limit(self.coordinator, self._definition)
                and not float(value).is_integer()
            ):
                raise_set_rejected(self.entity_id, "whole numbers only")
            try:
                if key == "stream_charge_limit":
                    return await self.coordinator.async_set_stream_soc_limits(
                        charge=int(value)
                    )
                return await self.coordinator.async_set_stream_soc_limits(
                    discharge=int(value)
                )
            except DeviceValueNotReported:
                raise_set_not_ready(self.entity_id)
            except StreamNotMainUnit:
                raise_set_not_main_unit(self.entity_id)
            except ValueError as err:
                raise_set_rejected(self.entity_id, str(err))
        if key == "led_brightness":
            try:
                return await self.coordinator.async_set_stream_led_brightness(
                    int(value)
                )
            except ValueError as err:
                raise_set_rejected(self.entity_id, str(err))

        # Nothing was ever sent, so "did not reach the device" would be the
        # wrong thing to tell the user.
        raise_set_unsupported(self.entity_id)

    # Same NoReturn gap as _async_set_stream_value above: raise_set_unsupported
    # always raises, ruff's RET503 does not see it across the import.
    async def _async_set_stream_ac5000_value(self, key: str, value: float) -> bool:  # noqa: RET503
        """Set a STREAM AC 5000 number via a 254/38 config write.

        Most of these read a value the device reported before they can send:
        two of the config fields hold two settings each, and a power setpoint
        is a remove-then-write across two frames. The coordinator owns those
        sequences so they cannot interleave with each other. The grid input
        setpoint is the exception, because the app writes it on its own.
        """
        try:
            if key == "max_charge_soc_pct":
                return await self.coordinator.async_set_stream_ac5000_soc_limits(
                    charge=int(value)
                )
            if key == "min_discharge_soc_pct":
                return await self.coordinator.async_set_stream_ac5000_soc_limits(
                    discharge=int(value)
                )
            if key == "backup_reserve":
                return await self.coordinator.async_set_stream_ac5000_backup_reserve(
                    reserve_pct=int(value)
                )
            if key in ("scheduled_charge_power_w", "scheduled_discharge_power_w"):
                kind = "charge" if key == "scheduled_charge_power_w" else "discharge"
                return await self.coordinator.async_set_stream_ac5000_task_power(
                    kind, int(value)
                )
            if key == "max_grid_output_power_w":
                return await self.coordinator.async_set_stream_ac5000_grid_output_power(
                    int(value)
                )
            if key == "max_grid_input_power_w":
                return await self.coordinator.async_set_stream_ac5000_grid_input_power(
                    int(value)
                )
        except DeviceValueNotReported:
            # Sending a guessed counterpart would change a setting the user did
            # not touch. Temporary, so not "unsupported".
            raise_set_not_ready(self.entity_id)
        except ScheduleTaskConflict:
            raise_set_schedule_conflict(self.entity_id)
        except ValueError as err:
            # The device holds both SoC limits in one field and refuses a pair
            # where they cross. The entity ranges no longer meet (charge from
            # 50, discharge to 30), so this is reached only when the unit holds
            # a discharge limit above 30 and the charge limit is set at or
            # below it.
            raise_set_rejected(self.entity_id, str(err))

        raise_set_unsupported(self.entity_id)


class EcoFlowLocalNumber(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowLocalModbusCoordinator],
    NumberEntity,
):
    """A setting of a local Modbus entry, shown as the device holds it.

    Not a RestoreNumber and not optimistic: the coordinator writes the register,
    reads it back and publishes what the device holds, and the entity renders
    that. A write the device does not confirm raises, and the entity keeps its
    last confirmed value. It does not depend on the control switch: the device
    takes these two writes without a heartbeat.
    """

    _attr_has_entity_name = True
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: EcoFlowLocalModbusCoordinator,
        definition: EcoFlowNumberDef,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.key
        self._attr_icon = definition.icon
        self._attr_native_unit_of_measurement = definition.unit
        self._attr_native_min_value = definition.min_value
        self._attr_native_max_value = definition.max_value
        self._attr_native_step = definition.step
        if definition.slider:
            self._attr_mode = NumberMode.SLIDER
        if definition.entity_category:
            self._attr_entity_category = _NUMBER_CATEGORY_MAP.get(
                definition.entity_category
            )

    @property
    def suggested_object_id(self) -> str | None:
        """Keep the entity id apart from the cloud number of the same name.

        The cloud number "Backup Reserve" and the local one slug to the same
        object id, so a cloud entry reconfigured to Local would otherwise get
        its new number as `..._backup_reserve_2`. Both Home Assistant 2025.6
        (the minimum) and 2026.4 build the entity id from this property, with
        the device name in front, so a `Local` prefix gives a distinct id on
        either. It only decides the id a new entity registers with; an entity
        already in the registry keeps the one it has.
        """
        return f"Local {self._definition.name}"

    @property
    def available(self) -> bool:
        """Return True while the device answers its polls."""
        return self.coordinator.device_available and super().available

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def native_value(self) -> float | None:
        """Return what the device holds, or None while the poll has not shown it."""
        data = self.coordinator.data
        if data is None:
            return None
        value = data.get(self._definition.state_key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Write the setting; the coordinator confirms it by reading it back."""
        if not float(value).is_integer():
            raise_set_rejected(self.entity_id, "whole numbers only")
        try:
            await self.coordinator.async_write_register(
                self._definition.state_key, int(value)
            )
        except ValueError as err:
            raise_set_rejected(self.entity_id, str(err))

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle a poll or a confirmed write."""
        self._write_state_if_changed(self.native_value)


class EcoFlowStreamTaskPowerNumber(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowDeviceCoordinator],
    NumberEntity,
):
    """The power of one Stream Ultra discharge task (#738, Discussion #864).

    Follows the task's switch: created on the unit that reports `main`,
    unavailable on any other role or while the list is unknown, and removed
    once the task leaves the list (`watch_stream_tasks`). The value is the
    task's entry in `scheduled_tasks`, also one outside the steps offered here.
    """

    _attr_has_entity_name = True
    _attr_icon = "mdi:battery-arrow-down"
    _attr_translation_key = "scheduled_discharge_task_power"
    _attr_native_unit_of_measurement = "W"
    _attr_native_min_value = float(STREAM_TASK_POWER_MIN_W)
    _attr_native_step = float(STREAM_TASK_POWER_STEP_W)
    # A slider snaps to the steps and could not reach a maximum between two.
    _attr_mode = NumberMode.BOX

    def __init__(
        self, coordinator: EcoFlowDeviceCoordinator, slot: int, kind: str
    ) -> None:
        """Initialize the power of discharge task `slot`."""
        super().__init__(coordinator)
        self._slot = slot
        self._kind = kind
        self._attr_unique_id = stream_task_unique_id(
            coordinator.device_sn, slot, kind, "power"
        )
        self._attr_translation_placeholders = {"slot": str(slot)}
        self._optimistic_value: float | None = None
        self._optimistic_lock_until: float = 0.0

    @property
    def available(self) -> bool:
        """Return True while the main unit is reachable and lists this task."""
        return (
            self.coordinator.device_available
            and super().available
            and stream_is_main(self.coordinator)
            and stream_task(self.coordinator, self._slot, self._kind) is not None
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @property
    def native_max_value(self) -> float:
        """Return the ceiling the unit reports, 800 W until it has."""
        data = self.coordinator.data or {}
        return float(
            stream_task_power_upper_w(
                as_known_int(data.get("feed_grid_power_max_w")),
                as_known_int(data.get("feed_grid_safety_power_max_w")),
            )
        )

    @property
    def native_value(self) -> float | None:
        """Return the task's power, the sent one during the lock."""
        if time.monotonic() < self._optimistic_lock_until:
            return self._optimistic_value
        task = stream_task(self.coordinator, self._slot, self._kind)
        power = as_known_int(task.get("power_w")) if task is not None else None
        return None if power is None else float(power)

    async def async_set_native_value(self, value: float) -> None:
        """Send the task back with the new power."""
        if not float(value).is_integer():
            raise_set_rejected(self.entity_id, "whole numbers only")
        try:
            ok = await self.coordinator.async_set_stream_task_power(
                self._slot, int(value)
            )
        except StreamNotMainUnit:
            raise_set_not_main_unit(self.entity_id)
        except DeviceValueNotReported:
            if stream_task(
                self.coordinator, self._slot, self._kind
            ) is not None or not isinstance(
                (self.coordinator.data or {}).get("scheduled_tasks"), list
            ):
                raise_set_not_ready(self.entity_id)
            # The list is known and this task is not in it any more.
            raise_set_gone(self.entity_id)
        except ValueError as err:
            raise_set_rejected(self.entity_id, str(err))
        if not ok:
            raise_set_failed(self.entity_id)
        self._optimistic_value = float(value)
        self._optimistic_lock_until = time.monotonic() + 5.0
        self._write_state_always(self._gate_value())

    def _gate_value(self) -> tuple[float | None, float]:
        """The value plus its upper end, so a new maximum reaches the state."""
        return self.native_value, self.native_max_value

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._write_state_if_changed(self._gate_value())


def _get_number_defs(
    device_type: str, device_sn: str = "", *, enhanced_mode: bool = True
) -> list[EcoFlowNumberDef]:
    """Return number definitions based on device type.

    ``device_sn`` gates the STREAM AC 5000, Stream and Ocean 2 controls, each
    confirmed on the variants of its family that have produced a write frame of
    their own. See STREAM_AC5000_CONTROL_PREFIXES, STREAM_NUMBER_CONTROLS (per
    model and per number; ``enhanced_mode`` matters only there, for the LED
    rows on record from Enhanced Mode alone) and OCEAN2_CONTROLS (the Backup
    Reserve is gated on the row's ``reserve_floor``). All three gates are
    closed on an empty serial: a write entity that cannot be tied to a
    confirmed model is not created.
    """
    if device_type == DEVICE_TYPE_DELTA:
        return DELTA2MAX_NUMBERS
    if device_type == DEVICE_TYPE_POWEROCEAN:
        if supports_powerocean_led_write(device_sn):
            return POWEROCEAN_NUMBERS
        return [d for d in POWEROCEAN_NUMBERS if d.key != "ems_led_brightness"]
    if device_type == DEVICE_TYPE_SMARTPLUG:
        return SMARTPLUG_NUMBERS
    if device_type == DEVICE_TYPE_STREAM:
        # An allowlist, not a denylist: every Stream number, the Backup
        # Reserve included, reaches only the models whose row admits it.
        # The Backup Reserve number used to stay on the others so existing
        # registrations were not orphaned; it wrote a bare level to the unit
        # itself, never confirmed there, so it is gone and the registry
        # cleanup in `__init__` removes the old entries (#561). The value
        # stays on the Backup Reserve sensor.
        return [
            defn
            for defn in STREAM_NUMBERS
            if stream_number_allowed(device_sn, defn.key, enhanced_mode=enhanced_mode)
        ]
    if device_type == DEVICE_TYPE_DELTA3:
        return DELTA3_NUMBERS
    if device_type == DEVICE_TYPE_STREAM_AC5000:
        if not supports_stream_ac5000_controls(device_sn):
            return []
        return STREAMAC5000_NUMBERS
    if device_type == DEVICE_TYPE_OCEAN2:
        if not supports_ocean2_reserve(device_sn):
            return []
        return OCEAN2_NUMBERS
    if device_type == DEVICE_TYPE_WAVE3:
        return WAVE3_NUMBERS
    if device_type == DEVICE_TYPE_POWERPULSE2:
        return POWERPULSE2_NUMBERS
    return []


class EcoFlowLocalBatterySetpointNumber(EcoFlowLocalNumber):
    """Battery power setpoint of a local entry, shown as the device holds it.

    Unlike the two settings it needs the control switch on. The coordinator
    checks the value and the switch and runs the battery sequence; its errors
    reach the caller unchanged. The range is the coordinator's power cap in
    both directions.
    """

    def __init__(
        self,
        coordinator: EcoFlowLocalModbusCoordinator,
        definition: EcoFlowNumberDef,
    ) -> None:
        """Initialize the number entity with the coordinator's range."""
        super().__init__(coordinator, definition)
        self._attr_native_min_value = -BATTERY_SETPOINT_CAP_W
        self._attr_native_max_value = BATTERY_SETPOINT_CAP_W

    async def async_set_native_value(self, value: float) -> None:
        """Hand the setpoint to the coordinator in whole watts.

        Home Assistant checks the range but not the step, so a whole value off
        the 50 W grid is taken as it is.
        """
        if not float(value).is_integer():
            raise_set_rejected(self.entity_id, "whole numbers only")
        await self.coordinator.async_set_battery_setpoint(int(value))
