"""Shared entity helpers for EcoFlow Energy platforms."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, NoReturn

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DEVICES,
    DEVICE_TYPE_POWEROCEAN,
    DEVICE_TYPE_STREAM_AC5000,
    DEVICE_TYPE_UNKNOWN,
    DOMAIN,
    POWERPULSE1_CONTROL_KEYS,
    POWERPULSE1_SN_PREFIX,
    get_device_type,
)

if TYPE_CHECKING:
    from .coordinator import EcoFlowDeviceCoordinator

_LOGGER = logging.getLogger(__name__)


def wallbox_control_withheld(coordinator: Any, key: str) -> bool:
    """Return whether a PowerOcean's wallbox control may not be created (yet).

    A PowerOcean coupled to a PowerPulse 2 reports the same 209/8 settings
    as one coupled to a PowerPulse 1 (#553 recording: plug-and-play, mode,
    battery discharge, switch bits), and the PowerPulse 2 has its own
    controls for them. So the reporting wallbox decides: the same report
    carries its serial (`ev_charger_sn`), and only a PowerPulse 1 serial
    lets the control exist. Until a serial is reported the control waits;
    another wallbox, or a serial that is not a string, keeps it withheld.
    Whatever else the entry holds does not matter (#731).
    """
    if getattr(coordinator, "device_type", None) != DEVICE_TYPE_POWEROCEAN:
        return False
    if key not in POWERPULSE1_CONTROL_KEYS:
        return False
    serial = coordinator.device_data.get("ev_charger_sn")
    return not (isinstance(serial, str) and serial.startswith(POWERPULSE1_SN_PREFIX))


def stream_is_main(coordinator: Any) -> bool:
    """Return whether this Stream unit reports itself as the main unit.

    The one predicate for every system setting of a linked Stream system
    (#753): the unit that reports `main` offers the control and writes to
    itself. Any other role, an unknown value or no report yet is not main.
    """
    return (coordinator.data or {}).get("linked_system_role") == "main"


def stream_reserve_bk_main(coordinator: Any) -> bool:
    """Return whether this Stream unit may offer and write its Backup Reserve.

    For a model whose row says `reserve_bk_main_only` (Stream Ultra X). Two
    things must hold together. The unit reports `main` on this connection
    (`stream_is_main`): in a linked BK-only system the app writes the reserve
    to the main unit only and the linked units follow (#865). And no config
    entry of this Home Assistant holds a STREAM 5000 or STREAM AC 5000
    (`DEVICE_TYPE_STREAM_AC5000`): there the app writes the reserve to the
    5000 with another command, and the flat write on the Ultra X fell back
    to 3 % with the reserve off (#561). Other BK units, a Stream Micro and a
    Smart Meter are allowed. A table that is gone (teardown) is not allowed.

    Both the loaded coordinator tables and the persisted config entries are
    read: an entry that is still in its first refresh, reloading or waiting
    for a setup retry has published no table yet, yet its 5000 is just as
    configured.

    Known gap: a STREAM 5000 that sits in another EcoFlow account and is not
    configured in this Home Assistant is invisible here.
    """
    if not stream_is_main(coordinator):
        return False
    entry = getattr(coordinator, "config_entry", None)
    hass = getattr(coordinator, "hass", None)
    if entry is None or hass is None:
        return False
    domain_data = hass.data.get(DOMAIN, {})
    if not isinstance(domain_data.get(entry.entry_id), dict):
        return False
    if any(
        getattr(other, "device_type", None) == DEVICE_TYPE_STREAM_AC5000
        for table in domain_data.values()
        if isinstance(table, dict)
        for other in table.values()
    ):
        return False
    return not _stream5000_configured(hass)


def _stream5000_configured(hass: Any) -> bool:
    """Return whether any config entry of this domain lists a 5000.

    Classified the way setup classifies a device (`__init__.py`): product
    name and serial first, the stored type when that yields nothing.
    """
    async_entries = getattr(
        getattr(hass, "config_entries", None), "async_entries", None
    )
    if not callable(async_entries):
        return False
    entries = async_entries(DOMAIN)
    if not isinstance(entries, (list, tuple)):
        return False
    for cfg_entry in entries:
        data = getattr(cfg_entry, "data", None) or {}
        devices = data.get(CONF_DEVICES, ()) if isinstance(data, Mapping) else ()
        if not isinstance(devices, (list, tuple)):
            continue
        for device_info in devices:
            if not isinstance(device_info, dict):
                continue
            device_type = get_device_type(
                str(device_info.get("product_name") or ""),
                str(device_info.get("sn") or ""),
            )
            if device_type == DEVICE_TYPE_UNKNOWN:
                device_type = device_info.get("device_type", "")
            if device_type == DEVICE_TYPE_STREAM_AC5000:
                return True
    return False


def raise_set_failed(entity_id: str) -> NoReturn:
    """Report a SET command that never reached the device.

    A control whose command was not delivered must say so. Returning
    quietly leaves Home Assistant showing the requested value while the
    device keeps the old one, and the only trace is a log line the user
    has no reason to look for (issue #185).
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_failed",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_unsupported(entity_id: str) -> NoReturn:
    """Report a control that has no command template for this device."""
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_unsupported",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_not_ready(entity_id: str) -> NoReturn:
    """Report a write that needs a device value the device has not sent yet.

    Some settings travel as one wire value with two halves, so writing one
    half means resending the other. Until the device has reported that other
    half there is nothing to resend, and guessing it would change a setting
    the user never touched. This is a temporary state that clears with the
    next status frame - saying "not supported" instead would send the user
    looking for a device limitation that does not exist.
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_not_ready",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_not_main_unit(entity_id: str) -> NoReturn:
    """Report a system setting written on a Stream unit that is not the main.

    Nothing was sent. The unit reported another role, or none, by the time
    the write ran, and a system setting belongs to the main unit of the
    linked system (#753).
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_not_main_unit",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_reserve_blocked_by_stream5000(entity_id: str) -> NoReturn:
    """Report a Stream Ultra X Backup Reserve write refused beside a STREAM 5000.

    Nothing was sent. A STREAM 5000 or STREAM AC 5000 is configured in this
    Home Assistant (or the entry is being torn down), and in such a system
    the reserve is not the Ultra X's to write (#561).
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_reserve_blocked_by_stream5000",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_once_task_date_passed(entity_id: str, task_date: str) -> NoReturn:
    """Report a once task switched on although its date is days in the past.

    Nothing was sent: such a switch-on has ended the task on the device
    instead of running it (#738). ``task_date`` is the task's `YYYY-MM-DD`.
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_once_task_date_passed",
        translation_placeholders={"entity": entity_id, "date": task_date},
    )


def raise_set_partner_unreported(entity_id: str, translation_key: str) -> NoReturn:
    """Report a paired write whose other half the device has not reported.

    Same situation as `raise_set_not_ready`, but not promised to clear with
    the next frame: a unit that sends the surplus half in no message we read
    (a PowerOcean Plus R372 before field 352 was read, issue #631) would
    never clear it, so "try again in a moment" could send the user waiting
    for something that does not come. Nothing was
    sent, so "did not reach the device" would be wrong too. The key names
    which half is missing, so each message can say which setting the device
    has not reported and point to the EcoFlow app meanwhile.
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders={"entity": entity_id},
    )


def raise_set_gone(entity_id: str) -> NoReturn:
    """Report a write against a reading the device has stopped sending.

    Not the same case as `raise_set_not_ready`, which promises the state
    clears with the next status frame. A schedule the owner deleted in the
    app is dropped from the device's task list for good, so the next frame
    changes nothing and telling the user to try again in a moment would send
    them waiting on something that is never coming.
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_gone",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_schedule_conflict(entity_id: str) -> NoReturn:
    """Report a STREAM AC 5000 power write with no single task to change.

    Nothing was sent. The owner's schedule holds several tasks this power
    could belong to, or one a whole-day task would overlap, and picking one
    would change a task the owner did not mean (#653).
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_command_schedule_conflict",
        translation_placeholders={"entity": entity_id},
    )


def raise_set_rejected(entity_id: str, reason: str) -> NoReturn:
    """Report a value this device will not accept, before anything is sent.

    Some settings constrain each other: a discharge limit has to stay below
    the charge limit, for instance. A builder that refuses such a pair raises
    ``ValueError``, which Home Assistant renders as "Unknown error" with a
    traceback. The user asked for something the device cannot do, which is
    worth saying plainly.
    """
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="set_value_rejected",
        translation_placeholders={"entity": entity_id, "reason": reason},
    )


@callback
def accessory_ready(
    coordinator: EcoFlowDeviceCoordinator,
    key: str,
    label_key: str | None,
    needs_nonzero: bool = False,
) -> bool:
    """Return whether an accessory entity can be created now.

    The reading has to be reported, and for an entity named from a device
    label (`label_key`) the label as well: the name is read once at creation
    and the entity_id is generated from it, so an entity created from a push
    that carried the reading but not the label would keep a name without it.
    """
    if not reading_reported(coordinator, key, needs_nonzero):
        return False
    return label_key is None or reading_reported(coordinator, label_key)


def label_placeholders(
    coordinator: EcoFlowDeviceCoordinator, label: str | None, label_key: str | None
) -> dict[str, str] | None:
    """Return the `{label}` placeholder for a definition that carries one.

    The fixed part (a slot number) always leads, so the entity keeps a
    readable name on a device that has not reported the owner's text yet; the
    owner's own text follows when the device has sent it. Read once, when the
    entity is created: a name the owner changes later in the app shows after
    the next reload, the same as any renamed device.

    A panel reports an unnamed circuit under its default name, "Circuit 1"
    for slot 1 on the Smart Home Panel 2 (#464). That text repeats what the
    slot number already says, so it is left out rather than rendered as
    "Circuit 1 Circuit 1 Power".
    """
    if label is None:
        return None
    text = ""
    if label_key:
        for store in (coordinator.device_data, coordinator.data or {}):
            value = store.get(label_key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
    if text.casefold() == f"circuit {label}".casefold():
        text = ""
    return {"label": f"{label} {text}" if text else label}


@callback
def reading_reported(
    coordinator: EcoFlowDeviceCoordinator, key: str, needs_nonzero: bool = False
) -> bool:
    """Return whether the device has this reading in its current state.

    Both stores are checked because they are filled at different points:
    the persistent device data by the parsers, the coordinator payload by
    the update that follows.

    With ``needs_nonzero`` the key has to carry a value other than zero. A
    reading that must be published as an explicit zero to stop it latching
    would otherwise announce itself on the first frame of every device.

    A key that is present and None counts as reported: several messages use
    None to retract a reading, and an accessory that vanished from its device
    keeps its entity rather than having it removed underneath the user. A
    control that cannot be sent against a retracted reading therefore has to
    check the value itself before it builds a write - existence here is not a
    promise that there is something to send.

    Used by the sensor and binary sensor platforms to decide whether an
    accessory entity exists yet, which is why it lives here rather than on
    one of them.
    """
    for store in (coordinator.device_data, coordinator.data or {}):
        if key not in store:
            continue
        if not needs_nonzero:
            return True
        value = store[key]
        if isinstance(value, (int, float)) and value:
            return True
    return False


def as_known_int(value: Any) -> int | None:
    """Return an integral setting as an int, or None if it is not known.

    Settings that constrain each other have to be read back out of the
    coordinator before they can be written together, and the value found
    there may be a float: Home Assistant hands ``number.set_value`` a float,
    and the optimistic write stores exactly that for the lock window and
    until the device echoes the change. A strict ``isinstance(v, int)`` on
    the counterpart therefore fails for several seconds after any number
    write, turning a value that is merely in flight into a refused write.

    A None here means "not reported yet", so it pairs with
    ``raise_set_not_ready`` rather than ``raise_set_unsupported``.

    ``bool`` is excluded because it is an ``int`` in Python and never a
    percentage.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if float(value).is_integer() else None


# The two kinds a Stream task list entry carries (#681).
STREAM_TASK_KINDS: frozenset[str] = frozenset({"charge", "discharge"})


def stream_task(
    coordinator: EcoFlowDeviceCoordinator, slot: int, kind: str
) -> dict[str, Any] | None:
    """Return the task's entry from the decoded list, None when absent."""
    tasks = (coordinator.data or {}).get("scheduled_tasks")
    if not isinstance(tasks, list):
        return None
    return next(
        (
            task
            for task in tasks
            if isinstance(task, dict)
            and task.get("slot") == slot
            and task.get("kind") == kind
        ),
        None,
    )


def stream_task_unique_id(device_sn: str, slot: int, kind: str, suffix: str) -> str:
    """Return the unique id of a task's entity."""
    return f"{device_sn}_scheduled_task_{slot}_{kind}_{suffix}"


def stream_task_list_known(coordinator: EcoFlowDeviceCoordinator) -> bool:
    """Whether the coordinator holds a decoded task list.

    An empty list counts: the unit sent it and has no task. A list the parser
    withdrew (None) or that never arrived does not, because then nothing is
    known about which tasks stand.
    """
    return isinstance((coordinator.data or {}).get("scheduled_tasks"), list)


def stream_task_ids(
    coordinator: EcoFlowDeviceCoordinator, kinds: frozenset[str]
) -> list[tuple[int, str]]:
    """Return (number, kind) of every task of `kinds` in the decoded list."""
    tasks = (coordinator.data or {}).get("scheduled_tasks")
    if not isinstance(tasks, list):
        return []
    found: list[tuple[int, str]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        slot = task.get("slot")
        kind = task.get("kind")
        if type(slot) is not int or kind not in kinds:
            continue
        if (slot, kind) not in found:
            found.append((slot, kind))
    return found


@callback
def watch_stream_tasks[EntityT: Entity](
    config_entry: ConfigEntry,
    coordinator: EcoFlowDeviceCoordinator,
    async_add_entities: AddEntitiesCallback,
    *,
    domain: str,
    suffix: str,
    factory: Callable[[EcoFlowDeviceCoordinator, int, str], EntityT],
    kinds: frozenset[str] = STREAM_TASK_KINDS,
    main_only: bool = False,
) -> list[EntityT]:
    """Keep one platform's task entities equal to the decoded task list.

    Returns the entities for the tasks listed now and keeps watching the list.
    A (number, kind) it has not seen gets an entity, also one added in the app
    later, the same way `_watch_for_accessory` waits for a reading. A task
    that leaves a decoded list loses its entity together with the registry
    entry: the unit takes a new number whenever the charge and the discharge
    power swap, so a kept entity per number would pile up without limit (#804).
    A list that is unknown (never arrived, or withdrawn because it did not
    decode) changes nothing.

    With `main_only` (Stream Ultra, #738) a task gets its entity only while
    the unit reports `main`, or when its entity is already registered from an
    earlier load. The role never removes an entity: on another role it reads
    unavailable, and only a task that leaves the list takes it away.
    """
    created: set[tuple[int, str]] = set()
    listed_before: set[tuple[int, str]] | None = None
    # What follows the serial in the unique id of these entities.
    task_id = re.compile(rf"scheduled_task_(\d+)_({'|'.join(sorted(kinds))})_{suffix}")

    @callback
    def _remove_gone(listed: set[tuple[int, str]]) -> None:
        """Remove this serial's entities whose task the list no longer has.

        The scan reads the registry, not `created`, so the entities an earlier
        version left behind go too, on the first list after a load.
        """
        registry = er.async_get(coordinator.hass)
        prefix = f"{coordinator.device_sn}_"
        for existing in er.async_entries_for_config_entry(
            registry, config_entry.entry_id
        ):
            if existing.platform != DOMAIN or existing.domain != domain:
                continue
            if not existing.unique_id.startswith(prefix):
                continue
            match = task_id.fullmatch(existing.unique_id[len(prefix) :])
            if match is None or (int(match[1]), match[2]) in listed:
                continue
            _LOGGER.debug(
                "Removing the %s of a task that is gone: %s",
                domain,
                existing.entity_id,
            )
            registry.async_remove(existing.entity_id)
        created.intersection_update(listed)

    def _sync() -> list[EntityT]:
        """Remove what left the list, then return the entities still to add."""
        nonlocal listed_before
        ids = stream_task_ids(coordinator, kinds)
        if stream_task_list_known(coordinator):
            listed = set(ids)
            if listed != listed_before:
                listed_before = listed
                _remove_gone(listed)
        fresh = [key for key in ids if key not in created]
        if main_only and not stream_is_main(coordinator):
            registry = er.async_get(coordinator.hass)
            fresh = [
                (slot, kind)
                for slot, kind in fresh
                if registry.async_get_entity_id(
                    domain,
                    DOMAIN,
                    stream_task_unique_id(coordinator.device_sn, slot, kind, suffix),
                )
                is not None
            ]
        created.update(fresh)
        return [factory(coordinator, slot, kind) for slot, kind in fresh]

    @callback
    def _check_for_tasks() -> None:
        new = _sync()
        if new:
            async_add_entities(new)

    config_entry.async_on_unload(coordinator.async_add_listener(_check_for_tasks))
    return _sync()


class EcoFlowWriteGateMixin:
    """State-write gate shared by all EcoFlow entity platforms.

    Coordinator ticks arrive every few seconds, but the HA recorder writes
    on every state update. The gate skips ``async_write_ha_state()`` when
    nothing observable changed. Both the entity VALUE and its AVAILABILITY
    are part of the comparison: an availability flip with an unchanged
    value must still reach the state machine, otherwise entities appear
    available long after the connection degraded (and vice versa).
    """

    _last_written_value: Any = None
    _last_written_available: bool | None = None

    async def async_added_to_hass(self) -> None:
        """Seed the availability sentinel with the state HA writes on add.

        The sentinel must capture what actually reached the state machine,
        not what the first gate pass observes. If the device is silent while
        Home Assistant starts, HA writes ``unavailable`` on add; once data
        resumes with unchanged values, the availability flip is the only
        difference. A lazily seeded sentinel would classify that flip as
        "unchanged" and the entity would stay unavailable until its value
        happens to change.
        """
        await super().async_added_to_hass()  # type: ignore[misc]
        self._last_written_available = self.available  # type: ignore[attr-defined]

    def _write_state_if_changed(self, new_value: Any) -> None:
        """Write HA state when the value or the availability changed.

        The `write_on_report` bypass (#700) lives in
        `EcoFlowSensor._handle_coordinator_update` in `sensor.py`, not here.
        """
        new_available = self.available  # type: ignore[attr-defined]
        if (
            # Unseeded sentinel (entity not fully added yet): write, never
            # skip - a spurious write is harmless, a swallowed availability
            # flip strands the entity.
            self._last_written_available is not None
            and new_value == self._last_written_value
            and new_available == self._last_written_available
        ):
            return
        self._last_written_value = new_value
        self._last_written_available = new_available
        self.async_write_ha_state()  # type: ignore[attr-defined]

    def _write_state_always(self, new_value: Any) -> None:
        """Write HA state unconditionally (optimistic SET feedback path)."""
        self._last_written_value = new_value
        self._last_written_available = self.available  # type: ignore[attr-defined]
        self.async_write_ha_state()  # type: ignore[attr-defined]
