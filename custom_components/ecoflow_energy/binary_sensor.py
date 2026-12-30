"""Binary sensor platform for EcoFlow Energy."""

from __future__ import annotations

from typing import cast

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DELTA2MAX_BINARY_SENSORS,
    DELTA3_BINARY_SENSORS,
    DELTA3_SWITCHES,
    DELTAPRO_BINARY_SENSORS,
    DEVICE_TYPE_DELTA,
    DEVICE_TYPE_DELTA3,
    DEVICE_TYPE_DELTA_PRO,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_POWERPULSE2,
    DEVICE_TYPE_SMART_HOME_PANEL_2,
    DEVICE_TYPE_SMART_METER,
    DEVICE_TYPE_SMART_PANEL_40,
    DEVICE_TYPE_SMARTPLUG,
    DEVICE_TYPE_STREAM,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_WAVE3,
    DOMAIN,
    POWEROCEAN_BINARY_SENSORS,
    POWEROCEANLOCALONLY_BINARY_SENSORS,
    POWERPULSE2_BINARY_SENSORS,
    SMARTHOMEPANEL2_BINARY_SENSORS,
    SMARTMETER_BINARY_SENSORS,
    SMARTPANEL40_BINARY_SENSORS,
    SMARTPLUG_BINARY_SENSORS,
    STREAM_BINARY_SENSORS,
    STREAMAC5000_BINARY_SENSORS,
    WAVE3_BINARY_SENSORS,
    EcoFlowBinarySensorDef,
    filter_defs_for_serial,
    readback_binary_defs_for_serial,
)
from .coordinator import EcoFlowDeviceCoordinator
from .coordinator.local_modbus import EcoFlowLocalModbusCoordinator
from .entity import EcoFlowWriteGateMixin, accessory_ready, label_placeholders

PARALLEL_UPDATES = 0

_ENTITY_CATEGORY_MAP = {
    "diagnostic": EntityCategory.DIAGNOSTIC,
    "config": EntityCategory.CONFIG,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up EcoFlow binary sensors from a config entry."""
    coordinators: dict[
        str, EcoFlowDeviceCoordinator | EcoFlowLocalModbusCoordinator
    ] = hass.data[DOMAIN][entry.entry_id]
    entities: list[EcoFlowBinarySensor] = []

    for source in coordinators.values():
        if isinstance(source, EcoFlowLocalModbusCoordinator):
            # The local coordinator offers what the entity reads from the cloud
            # one (device_sn, data, device_available, device_info); a local
            # entry gets only the control diagnostic.
            entities.extend(
                EcoFlowBinarySensor(cast(EcoFlowDeviceCoordinator, source), defn)
                for defn in POWEROCEANLOCALONLY_BINARY_SENSORS
            )
            continue
        coordinator = source
        defs = filter_defs_for_serial(
            _get_binary_sensor_defs(coordinator.device_type), coordinator.device_sn
        )
        if coordinator.device_type == DEVICE_TYPE_DELTA3:
            defs += readback_binary_defs_for_serial(
                DELTA3_SWITCHES, coordinator.device_sn
            )
        pending: list[EcoFlowBinarySensorDef] = []
        for defn in defs:
            if defn.enhanced_only and not coordinator.enhanced_mode:
                continue
            if defn.accessory and not accessory_ready(
                coordinator, defn.key, defn.label_key
            ):
                pending.append(defn)
                continue
            entities.append(EcoFlowBinarySensor(coordinator, defn))

        if pending:
            _watch_for_accessory(entry, coordinator, pending, async_add_entities)

    async_add_entities(entities)


@callback
def _watch_for_accessory(
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    pending: list[EcoFlowBinarySensorDef],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add accessory binary sensors as soon as the device first reports them.

    The sensor platform does the same for its own accessory readings. It also
    cleans up registry entries an earlier release created on every device;
    there is nothing to clean up here, because no accessory binary sensor has
    ever been created unconditionally.
    """

    @callback
    def _check_for_accessory() -> None:
        ready = [
            definition
            for definition in pending
            if accessory_ready(coordinator, definition.key, definition.label_key)
        ]
        for definition in ready:
            pending.remove(definition)
        if ready:
            async_add_entities(
                [EcoFlowBinarySensor(coordinator, definition) for definition in ready]
            )

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_accessory))


class EcoFlowBinarySensor(
    EcoFlowWriteGateMixin,
    CoordinatorEntity[EcoFlowDeviceCoordinator],
    BinarySensorEntity,
):
    """An EcoFlow binary sensor entity."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EcoFlowDeviceCoordinator,
        definition: EcoFlowBinarySensorDef,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator)
        self._definition = definition
        self._attr_unique_id = f"{coordinator.device_sn}_{definition.key}"
        self._attr_translation_key = definition.translation_key or definition.key
        self._attr_icon = definition.icon
        placeholders = label_placeholders(
            coordinator, definition.label, definition.label_key
        )
        if placeholders:
            self._attr_translation_placeholders = placeholders

        if definition.device_class:
            self._attr_device_class = BinarySensorDeviceClass(definition.device_class)
        if definition.entity_category:
            self._attr_entity_category = _ENTITY_CATEGORY_MAP.get(
                definition.entity_category
            )
        if definition.disabled_by_default:
            self._attr_entity_registry_enabled_default = False

        self._last_written_value: bool | None = None

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        return self.coordinator.device_available and super().available

    async def async_added_to_hass(self) -> None:
        """Seed the value sentinel with the state HA writes on add.

        Without it, a sensor that is on when added and then turns unknown
        compares equal to the unseeded None and keeps showing on.
        """
        await super().async_added_to_hass()
        self._last_written_value = self.is_on

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info from coordinator."""
        return self.coordinator.device_info

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._write_state_if_changed(self.is_on)

    @property
    def is_on(self) -> bool | None:
        """Return true if the binary sensor is on."""
        if self.coordinator.data is None:
            return None
        value = self.coordinator.data.get(self._definition.key)
        if value is None:
            return None
        # Numeric 1/1.0 → True, 0/0.0 → False; string "ON"/"OFF"
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.upper() == "ON"
        return bool(value)


def _get_binary_sensor_defs(
    device_type: str,
) -> list[EcoFlowBinarySensorDef]:
    """Return binary sensor definitions based on device type."""
    if device_type == DEVICE_TYPE_DELTA:
        return DELTA2MAX_BINARY_SENSORS
    if device_type == DEVICE_TYPE_DELTA3:
        return DELTA3_BINARY_SENSORS
    if device_type == DEVICE_TYPE_POWEROCEAN:
        return POWEROCEAN_BINARY_SENSORS
    if device_type == DEVICE_TYPE_SMARTPLUG:
        return SMARTPLUG_BINARY_SENSORS
    if device_type == DEVICE_TYPE_STREAM:
        return STREAM_BINARY_SENSORS
    if device_type == DEVICE_TYPE_STREAM_AC5000:
        return STREAMAC5000_BINARY_SENSORS
    if device_type == DEVICE_TYPE_SMART_METER:
        return SMARTMETER_BINARY_SENSORS
    if device_type == DEVICE_TYPE_WAVE3:
        return WAVE3_BINARY_SENSORS
    if device_type == DEVICE_TYPE_POWERPULSE2:
        return POWERPULSE2_BINARY_SENSORS
    if device_type == DEVICE_TYPE_SMART_PANEL_40:
        return SMARTPANEL40_BINARY_SENSORS
    if device_type == DEVICE_TYPE_SMART_HOME_PANEL_2:
        return SMARTHOMEPANEL2_BINARY_SENSORS
    if device_type == DEVICE_TYPE_DELTA_PRO:
        return DELTAPRO_BINARY_SENSORS
    return []
