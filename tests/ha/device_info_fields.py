"""Read one field of a ``DeviceInfo`` on either shape Home Assistant has used.

Older Home Assistant versions define ``DeviceInfo`` as a ``TypedDict`` (a plain
dict at runtime) where an omitted field is simply a missing key. Newer versions
define it as a dataclass whose omitted fields hold a marker value. The helper
returns ``ABSENT`` for an omitted field on both, so a test states what the
device registry would see without caring which shape it runs on.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.helpers import typing as ha_typing

ABSENT: Any = object()

# The marker newer Home Assistant versions leave in a field that was not given.
# Which names exist depends on the version, so each is looked up and falls back
# to a private object no field can hold. The fallback must never be None, which
# a field can legitimately carry.
_PRIVATE_MARKER: Any = object()
_OMITTED_MARKERS: tuple[Any, ...] = tuple(
    getattr(ha_typing, name, _PRIVATE_MARKER) for name in ("UNDEFINED", "Undefined")
)


def device_info_field(info: Any, key: str) -> Any:
    """Return the field ``key`` of ``info``, or ``ABSENT`` if it was omitted."""
    if isinstance(info, Mapping):
        return info.get(key, ABSENT)
    value = getattr(info, key, ABSENT)
    if any(value is marker for marker in _OMITTED_MARKERS):
        return ABSENT
    return value
