"""Config flows reload an entry exactly once, and never on top of its listener.

Home Assistant 2026.9 reports ``async_update_reload_and_abort`` on an entry
that has an update listener (the listener already reloads it), and 2026.12
stops allowing it. These tests enforce that rule on any Home Assistant version
by failing the call, and count the reloads that actually happen.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
    ConfigFlow,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ecoflow_energy.config_flow_setup import update_and_reload
from custom_components.ecoflow_energy.const import (
    AUTH_METHOD_APP,
    CONF_ACCESS_KEY,
    CONF_AUTH_METHOD,
    CONF_DEVICES,
    CONF_EMAIL,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_SECRET_KEY,
    CONF_UNIT_ID,
    CONF_USER_ID,
    DOMAIN,
    MODE_ENHANCED,
    MODE_STANDARD,
)

from .conftest import MOCK_MQTT_CREDENTIALS
from .test_local_modbus_coordinator import StubClient
from .test_local_modbus_entities import _poll_frame
from .test_local_reconfigure_loaded import (
    LINK,
    NEW_HOST,
    PROBE,
    _loaded_local_entry,
    _one_client_device,
    _reconfigure,
)

_REAL = ConfigFlow.async_update_reload_and_abort


def _strict(self: ConfigFlow, entry: Any, **kwargs: Any) -> Any:
    """What Home Assistant 2026.12 does: refuse a flow reload on a listening entry."""
    if entry.update_listeners:
        raise AssertionError("flow reload on an entry with an update listener")
    return _REAL(self, entry, **kwargs)


@pytest.fixture(autouse=True)
def _ha_2026_12(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ConfigFlow, "async_update_reload_and_abort", _strict)


@pytest.fixture
def links() -> list[StubClient]:
    """Every link the Local coordinator builds, one per setup."""
    return []


def _counting_link(links: list[StubClient]) -> Any:
    def build(*_args: Any, **_kwargs: Any) -> StubClient:
        stub = StubClient([_poll_frame()] * 50)
        links.append(stub)
        return stub

    return patch(LINK, side_effect=build)


async def test_unchanged_address_reloads_once_without_a_flow_reload(
    hass: HomeAssistant, links: list[StubClient]
) -> None:
    """Nothing changes: the listener stays quiet, the flow schedules one reload."""
    with _counting_link(links):
        entry = await _loaded_local_entry(hass)
        with patch(PROBE, side_effect=_one_client_device(hass, entry)):
            result = await _reconfigure(hass, entry, entry.data["host"])

    assert result["reason"] == "local_updated"
    assert len(links) == 2  # setup + exactly one reload
    assert entry.state is ConfigEntryState.LOADED


async def test_a_changed_unit_id_is_reloaded_by_the_listener_alone(
    hass: HomeAssistant, links: list[StubClient]
) -> None:
    """Same address, other unit id: the entry stays loaded and the update reloads it."""
    from homeassistant.config_entries import SOURCE_RECONFIGURE
    from homeassistant.const import CONF_HOST, CONF_PORT

    with _counting_link(links):
        entry = await _loaded_local_entry(hass)
        with patch(PROBE, side_effect=_one_client_device(hass, entry)):
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
            )
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"next_step_id": "reconfigure_local"}
            )
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {CONF_HOST: entry.data[CONF_HOST], CONF_PORT: 502, CONF_UNIT_ID: 7},
            )
            await hass.async_block_till_done()

    assert result["reason"] == "local_updated"
    assert entry.data[CONF_UNIT_ID] == 7
    assert len(links) == 2
    assert entry.state is ConfigEntryState.LOADED


async def test_a_released_entry_gets_the_flow_reload(
    hass: HomeAssistant, links: list[StubClient]
) -> None:
    """A new address unloads the entry, which drops the listener; the flow reloads."""
    with _counting_link(links):
        entry = await _loaded_local_entry(hass)
        with patch(PROBE, side_effect=_one_client_device(hass, entry)):
            result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "local_updated"
    assert entry.data["host"] == NEW_HOST
    assert len(links) == 2
    assert entry.state is ConfigEntryState.LOADED


class _Flow:
    """The two flow calls the helper uses, recorded."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.flow_reloads = 0

    def async_update_reload_and_abort(self, entry: Any, **kwargs: Any) -> Any:
        if entry.update_listeners:
            raise AssertionError("flow reload on an entry with an update listener")
        self.flow_reloads += 1
        self.hass.config_entries.async_update_entry(
            entry, **{k: v for k, v in kwargs.items() if k != "reason"}
        )
        return {"type": FlowResultType.ABORT, "reason": kwargs["reason"]}

    def async_abort(self, *, reason: str) -> Any:
        return {"type": FlowResultType.ABORT, "reason": reason}


@pytest.mark.parametrize("changed", [True, False])
async def test_the_helper_on_a_listening_entry_never_reloads_from_the_flow(
    hass: HomeAssistant, changed: bool
) -> None:
    """Also the Local -> cloud switch path: any listening entry, any change."""
    entry = MockConfigEntry(domain=DOMAIN, title="old", data={"a": 1})
    entry.add_to_hass(hass)
    fired: list[Any] = []

    async def listener(_hass: HomeAssistant, _entry: Any) -> None:
        fired.append(_entry)

    entry.add_update_listener(listener)
    flow = _Flow(hass)
    with patch.object(hass.config_entries, "async_schedule_reload") as scheduled:
        result = update_and_reload(
            flow,  # type: ignore[arg-type]
            entry,
            title="new" if changed else "old",
            data={"a": 2} if changed else {"a": 1},
            reason="mode_switched",
        )
        await hass.async_block_till_done()

    assert result["reason"] == "mode_switched"
    assert flow.flow_reloads == 0
    # One reload either way: the listener for a change, the helper otherwise.
    assert len(fired) == (1 if changed else 0)
    assert scheduled.call_count == (0 if changed else 1)
    assert entry.title == ("new" if changed else "old")


async def test_the_helper_on_an_entry_without_listener_uses_the_flow_reload(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="old", data={"a": 1})
    entry.add_to_hass(hass)
    flow = _Flow(hass)

    update_and_reload(flow, entry, data={"a": 2}, reason="local_updated")  # type: ignore[arg-type]

    assert flow.flow_reloads == 1
    assert entry.data == {"a": 2}


async def test_a_running_local_entry_switched_to_the_cloud_reloads_cleanly(
    hass: HomeAssistant, links: list[StubClient], caplog: pytest.LogCaptureFixture
) -> None:
    """The switch replaces the data before the reload unloads the entry.

    Unload must take the platforms the entry set up (the Local list), not the
    cloud list the new data names: with select, climate and button loaded by
    another integration, the cloud list made Home Assistant fail the unload,
    the entry stuck in FAILED_UNLOAD and the Modbus connection stayed held.
    """
    from unittest.mock import AsyncMock

    from homeassistant.setup import async_setup_component

    from custom_components.ecoflow_energy.const import (
        CONF_DEVICES,
        CONF_MODE,
        MODE_STANDARD,
    )

    with _counting_link(links):
        entry = await _loaded_local_entry(hass)
        for domain in ("button", "select", "climate"):
            assert await async_setup_component(hass, domain, {})
        await hass.async_block_till_done()
        coordinator = next(iter(hass.data[DOMAIN][entry.entry_id].values()))
        cloud_setup = AsyncMock(return_value=True)
        with (
            patch.object(
                coordinator, "async_shutdown", wraps=coordinator.async_shutdown
            ) as shutdown,
            patch("custom_components.ecoflow_energy.async_setup_entry", cloud_setup),
        ):
            hass.config_entries.async_update_entry(
                entry,
                unique_id=None,
                data={
                    CONF_MODE: MODE_STANDARD,
                    "auth_method": "developer",
                    "access_key": "test_ak",
                    "secret_key": "test_sk",
                    CONF_DEVICES: entry.data[CONF_DEVICES],
                },
            )
            await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert cloud_setup.call_count == 1
    assert shutdown.call_count == 1  # the Modbus coordinator was stopped
    assert "never loaded" not in caplog.text


# ---------------------------------------------------------------------------
# Sign-in flows: reauth and reconfigure reload the entry once, whatever changed
# ---------------------------------------------------------------------------

_KEYS = {CONF_ACCESS_KEY: "test_ak", CONF_SECRET_KEY: "test_sk"}
_ACCOUNT = {CONF_EMAIL: "test@example.com", CONF_PASSWORD: "test_password"}
_CHANGED_ACCOUNT = {CONF_EMAIL: "test@example.com", CONF_PASSWORD: "test_other"}
_CHANGED_KEYS = {CONF_ACCESS_KEY: "test_ak", CONF_SECRET_KEY: "test_other"}
_SIGN_IN_DEVICE = {"sn": "SN001", "name": "Delta", "device_type": "delta", "online": 1}


def _sign_in_entry(hass: HomeAssistant, kind: str) -> MockConfigEntry:
    data: dict[str, Any] = {CONF_DEVICES: [_SIGN_IN_DEVICE], CONF_USER_ID: "uid"}
    if kind == "standard":
        data |= {CONF_MODE: MODE_STANDARD, **_KEYS}
    elif kind == "enhanced":
        data |= {CONF_MODE: MODE_ENHANCED, **_KEYS, **_ACCOUNT}
    else:
        data |= {CONF_MODE: MODE_ENHANCED, CONF_AUTH_METHOD: AUTH_METHOD_APP}
        data |= _ACCOUNT
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id="uid")
    entry.add_to_hass(hass)
    return entry


async def _walk_sign_in(
    hass: HomeAssistant, entry: MockConfigEntry, source: str, kind: str, *, same: bool
) -> Any:
    """Run one sign-in flow to its end with the given credentials."""
    module = "reauth" if source == SOURCE_REAUTH else "reconfigure"
    base = f"custom_components.ecoflow_energy.config_flow_{module}"
    keys = _KEYS if same else _CHANGED_KEYS
    account = _ACCOUNT if same else _CHANGED_ACCOUNT
    flow = hass.config_entries.flow
    result = await flow.async_init(
        DOMAIN,
        context={"source": source, "entry_id": entry.entry_id},
        data=entry.data if source == SOURCE_REAUTH else None,
    )
    if result["type"] is FlowResultType.MENU:
        result = await flow.async_configure(
            result["flow_id"], {"next_step_id": "reconfigure_credentials"}
        )
    login = AsyncMock(return_value={"token": "test_jwt", "user_id": "uid"})
    with (
        patch(f"{base}.IoTApiClient") as api,
        patch(f"{base}.enhanced_login", login),
    ):
        api.return_value.get_mqtt_credentials = AsyncMock(
            return_value=MOCK_MQTT_CREDENTIALS
        )
        if kind != "app":
            result = await flow.async_configure(result["flow_id"], keys)
        if kind != "standard":
            result = await flow.async_configure(result["flow_id"], account)
    await hass.async_block_till_done()
    return result


_SIGN_IN_PATHS = [
    pytest.param(source, kind, id=f"{source}-{kind}")
    for source in (SOURCE_REAUTH, SOURCE_RECONFIGURE)
    for kind in ("standard", "enhanced", "app")
]


async def _reloads_of(
    hass: HomeAssistant, entry: MockConfigEntry, source: str, kind: str, same: bool
) -> tuple[Any, int]:
    """Walk one flow on a listening entry and count the reloads it caused."""
    fired: list[Any] = []

    async def listener(_hass: HomeAssistant, _entry: Any) -> None:
        fired.append(_entry)

    entry.add_update_listener(listener)
    with patch.object(hass.config_entries, "async_schedule_reload") as scheduled:
        result = await _walk_sign_in(hass, entry, source, kind, same=same)
    return result, len(fired) + scheduled.call_count


@pytest.mark.parametrize(("source", "kind"), _SIGN_IN_PATHS)
async def test_the_same_credentials_still_reload_the_entry_once(
    hass: HomeAssistant, source: str, kind: str
) -> None:
    """Nothing changes, so the listener stays quiet: the flow must reload."""
    entry = _sign_in_entry(hass, kind)
    before = dict(entry.data)

    result, reloads = await _reloads_of(hass, entry, source, kind, True)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"].endswith("_successful")
    assert dict(entry.data) == before
    assert reloads == 1


@pytest.mark.parametrize(("source", "kind"), _SIGN_IN_PATHS)
async def test_changed_credentials_reload_the_entry_once(
    hass: HomeAssistant, source: str, kind: str
) -> None:
    """Control: a changed secret reloads through the listener, not twice."""
    entry = _sign_in_entry(hass, kind)

    result, reloads = await _reloads_of(hass, entry, source, kind, False)

    assert result["reason"].endswith("_successful")
    secret = CONF_PASSWORD if kind == "app" else CONF_SECRET_KEY
    if kind == "enhanced":
        assert entry.data[CONF_PASSWORD] == "test_other"
    assert entry.data[secret] == "test_other"
    assert reloads == 1


async def test_the_same_password_brings_a_dead_app_entry_back(
    hass: HomeAssistant, mock_mqtt_client: Any
) -> None:
    """The certificate is refused at start; the right password is typed again.

    Setup returns without an MQTT client and starts a prompt. Answering it
    with the unchanged password must load a new coordinator that has one.
    """
    entry = _sign_in_entry(hass, "app")
    api = AsyncMock()
    api.login = AsyncMock(return_value=True)
    api.user_id = "uid"
    api.unreachable = False
    api.get_mqtt_credentials = AsyncMock(side_effect=[None, MOCK_MQTT_CREDENTIALS])
    app_api = "custom_components.ecoflow_energy.ecoflow.app_api.AppApiClient"
    with patch(app_api, return_value=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        dead = next(iter(hass.data[DOMAIN][entry.entry_id].values()))
        assert dead._mqtt_client is None
        assert mock_mqtt_client.connect.call_count == 0

        result = await _walk_sign_in(hass, entry, SOURCE_REAUTH, "app", same=True)
        await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    revived = next(iter(hass.data[DOMAIN][entry.entry_id].values()))
    assert revived is not dead
    assert revived._mqtt_client is mock_mqtt_client
    assert mock_mqtt_client.connect.call_count == 1
    assert not hass.config_entries.flow.async_progress()
