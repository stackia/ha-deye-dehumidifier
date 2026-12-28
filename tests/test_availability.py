"""Availability reconciliation using HA's real coordinators and entity listeners."""

import asyncio
from datetime import timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientResponseError, ContentTypeError
from libdeye.client import DeyeClient
from libdeye.cloud_api import (
    DeyeCloudApi,
    DeyeCloudApiCannotConnectError,
    DeyeCloudApiInvalidAuthError,
)
from libdeye.const import DEYE_API_END_USER_ENDPOINT
from libdeye.device_state import DeyeDeviceState
from libdeye.mqtt_client import DeyeClassicMqttClient
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.deye_dehumidifier.const import (
    DEVICE_LIST_UPDATE_INTERVAL,
    DOMAIN,
)
from custom_components.deye_dehumidifier.data_coordinator import (
    DeyeDeviceListCoordinator,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from tests.helpers import (
    DEFAULT_STATE_HEX,
    MOCK_CONFIG,
    MOCK_DEVICE_INFO,
    FakeDeyeDevice,
)


async def _setup(
    hass: HomeAssistant, *, disable_polling: bool = False
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=MOCK_CONFIG,
        version=2,
        pref_disable_polling=disable_polling,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _available(hass: HomeAssistant) -> bool:
    (entity_id,) = hass.states.async_entity_ids("humidifier")
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state != STATE_UNAVAILABLE


async def test_one_account_poll_recovers_subscribed_devices(
    hass: HomeAssistant,
) -> None:
    """Real libdeye creates fresh wrappers. Only the original ones have MQTT."""
    other = {**MOCK_DEVICE_INFO, "device_id": "device-2", "mac": "112233445566"}
    mqtt = MagicMock(spec=DeyeClassicMqttClient)
    with (
        patch("custom_components.deye_dehumidifier.account.DeyeCloudApi") as cloud,
        patch.object(DeyeClient, "mqtt_for", return_value=mqtt),
    ):
        get_list = cloud.return_value.get_device_list = AsyncMock(
            return_value=[MOCK_DEVICE_INFO, other]
        )
        entry = await _setup(hass)
        data = entry.runtime_data
        first, second = data.coordinator_map.values()
        originals = first.device, second.device
        availability = [
            c.args[2] for c in mqtt.subscribe_availability_change.call_args_list
        ]
        states = [c.args[2] for c in mqtt.subscribe_state_change.call_args_list]
        for offline in availability:
            offline(False)
        get_list.reset_mock()
        await data.device_list_coordinator.async_refresh()
        for coordinator, device, push in zip(
            (first, second), originals, states, strict=True
        ):
            assert coordinator.device is device
            await coordinator.async_refresh()
            assert not coordinator.data.available
            assert not device.available
            push(DeyeDeviceState(DEFAULT_STATE_HEX))
            assert coordinator.data.available
            assert device.available

        get_list.assert_awaited_once()
        assert mqtt.subscribe_availability_change.call_count == 2
        availability[0](False)
        assert not first.data.available
        availability[0](True)
        assert first.data.available
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
async def offline(hass, mock_libdeye):
    """Set up one subscribed device, then simulate its MQTT offline event."""
    client, device = mock_libdeye
    data = (await _setup(hass)).runtime_data
    device._on_availability(False)
    return (
        client,
        device,
        data.device_list_coordinator,
        data.coordinator_map[device.device_id],
    )


@pytest.mark.parametrize("online", [False, None, 1, "true", "false"])
async def test_only_explicit_online_recovers(hass, offline, online):
    """A cached payload, truthy invalid value or successful query is insufficient."""
    client, device, account, coordinator = offline
    info = MOCK_DEVICE_INFO.copy()
    if online is None:
        del info["online"]
    else:
        info["online"] = online
    client.list_devices.return_value = [FakeDeyeDevice(info)]
    await account.async_refresh()
    await coordinator.async_refresh()
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert not coordinator.data.available
    assert not _available(hass)


async def test_missing_device_is_not_recovered_from_another_row(offline):
    """A valid list with the original device gone retains normal stale cleanup."""
    client, _, account, coordinator = offline
    client.list_devices.return_value = [
        FakeDeyeDevice(
            {**MOCK_DEVICE_INFO, "device_id": "other", "mac": "123456789ABC"}
        )
    ]
    await account.async_refresh()
    assert not coordinator.data.available
    assert not account.coordinator_map


async def test_stale_cloud_confirmation_expires(hass, offline):
    """Do not use an old online result after a different MAC or a failed poll."""
    client, device, account, coordinator = offline
    for response in (
        [FakeDeyeDevice({**MOCK_DEVICE_INFO, "mac": "112233445566"})],
        DeyeCloudApiCannotConnectError(),
    ):
        client.list_devices.side_effect = [[device], response]
        await account.async_refresh()
        await coordinator.async_refresh()
        await account.async_refresh()
        device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
        await coordinator.async_refresh()
        device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
        assert not _available(hass)


async def test_failed_recovery_keeps_ha_unavailable(hass, offline):
    """No intermediate success even for a push during a second failed refresh."""
    _, device, account, coordinator = offline
    seen = []
    account.config_entry.async_on_unload(
        coordinator.async_add_listener(lambda: seen.append(_available(hass)))
    )
    await account.async_refresh()
    assert not seen

    async def fail_after_push():
        device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
        raise DeyeCloudApiCannotConnectError

    device.request_refresh.side_effect = fail_after_push
    for _ in range(2):
        seen.clear()
        await coordinator.async_refresh()
        assert seen == [False, False]
        assert not coordinator.last_update_success
        assert not coordinator.data.available
        assert not _available(hass)

    device.request_refresh.side_effect = None
    device.request_refresh.return_value = DeyeDeviceState(DEFAULT_STATE_HEX)
    await coordinator.async_refresh()
    assert seen[-1] is True
    assert _available(hass)


async def test_failure_overrides_online_even_on_repeat(hass, mock_libdeye):
    """Coordinator failure hides previously available state across HA platforms."""
    _, device = mock_libdeye
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator_map[device.device_id]
    assert _available(hass)
    device.request_refresh.side_effect = OSError
    await coordinator.async_refresh()
    assert coordinator.data.available
    assert not _available(hass)
    device._on_availability(True)
    assert not _available(hass)

    seen = []
    entry.async_on_unload(
        coordinator.async_add_listener(lambda: seen.append(_available(hass)))
    )
    await coordinator.async_refresh()
    assert seen == [False]
    device.request_refresh.side_effect = None
    await coordinator.async_refresh()
    assert seen == [False, True]


@pytest.mark.parametrize("stage", ["list", "state", "after"])
async def test_repeated_mqtt_offline_wins(hass, offline, stage):
    """Even another identical offline push invalidates earlier online evidence."""
    client, device, account, coordinator = offline

    async def list_devices():
        if stage == "list":
            device._on_availability(False)
        return [FakeDeyeDevice(MOCK_DEVICE_INFO)]

    async def refresh():
        if stage == "state":
            device._on_availability(False)

    client.list_devices.side_effect = list_devices
    device.request_refresh.side_effect = refresh
    await account.async_refresh()
    await coordinator.async_refresh()
    if stage == "after":
        device._on_availability(False)
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert not _available(hass)


async def test_newer_mqtt_state_survives_refresh(hass, offline):
    """A state push during a request is retained without early availability."""
    _, device, account, coordinator = offline
    await account.async_refresh()
    fresh = DeyeDeviceState(DEFAULT_STATE_HEX)
    fresh.environment_humidity = 73

    async def refresh():
        device._on_state(fresh)
        assert not _available(hass)
        return DeyeDeviceState(DEFAULT_STATE_HEX)

    device.request_refresh.side_effect = refresh
    await coordinator.async_refresh()
    assert coordinator.data.reported_state is fresh
    assert coordinator.data.state.environment_humidity == 73
    assert _available(hass)


async def test_mute_defers_recovery(hass, offline):
    """Do not overwrite a pending command or assume that publishing recovered it."""
    _, device, account, coordinator = offline
    coordinator.mute_state_update_for_a_while()
    coordinator.data.state.target_humidity = 45
    coordinator.sync_reported_state_after_publish()
    await account.async_refresh()
    device.request_refresh.reset_mock()
    await coordinator.async_refresh()
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    device.request_refresh.assert_not_awaited()
    assert coordinator.data.state.target_humidity == 45
    assert not _available(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await coordinator.async_refresh()
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert _available(hass)


async def test_late_command_completion_is_not_a_state_reply(hass, offline):
    """A publish that completes after the mute window only updates cached data."""
    _, device, account, coordinator = offline
    await account.async_refresh()
    device.request_refresh.side_effect = coordinator.sync_reported_state_after_publish
    await coordinator.async_refresh()
    assert not _available(hass)
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert _available(hass)


@pytest.mark.parametrize("disabled", [True, False])
async def test_mqtt_cannot_starve_recovery(hass, mock_libdeye, freezer, disabled):
    """Advance HA's actual scheduled callbacks under a steady stream of pushes."""
    client, device = mock_libdeye
    await _setup(hass, disable_polling=disabled)
    device._on_availability(False)
    client.list_devices.reset_mock()
    device.request_refresh.reset_mock()
    for _ in range(35):
        freezer.tick(timedelta(seconds=10))
        device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.list_devices.await_count == (0 if disabled else 1)
    assert bool(device.request_refresh.await_count) is not disabled
    assert _available(hass) is not disabled


@pytest.mark.parametrize("stage", ["list", "state"])
async def test_unload_discards_in_flight_results(hass, offline, stage):
    """An old refresh cannot resurrect a device, subscriptions or timers."""
    client, device, account, coordinator = offline
    started = asyncio.Event()
    release = asyncio.Event()

    async def suspended():
        started.set()
        await release.wait()
        return (
            [FakeDeyeDevice(MOCK_DEVICE_INFO)]
            if stage == "list"
            else DeyeDeviceState(DEFAULT_STATE_HEX)
        )

    if stage == "list":
        client.list_devices.side_effect = suspended
        target = account
    else:
        await account.async_refresh()
        device.request_refresh.side_effect = suspended
        target = coordinator
    refresh = hass.async_create_task(target.async_refresh())
    await started.wait()
    assert await hass.config_entries.async_unload(account.config_entry.entry_id)
    release.set()
    await refresh
    device._on_availability(True)
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert not coordinator.data.available
    client.list_devices.reset_mock()
    device.request_refresh.reset_mock()
    async_fire_time_changed(hass, dt_util.utcnow() + 2 * DEVICE_LIST_UPDATE_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    client.list_devices.assert_not_awaited()
    device.request_refresh.assert_not_awaited()


@pytest.mark.parametrize("malformed", [None, "invalid", "duplicate", "no_id"])
async def test_invalid_list_keeps_devices(hass, offline, malformed):
    """An unusable list is a failed update, not a stale-device removal."""
    client, device, account, coordinator = offline
    if malformed == "no_id":
        item = FakeDeyeDevice(MOCK_DEVICE_INFO.copy())
        del item.info["device_id"]
        client.list_devices.return_value = [item]
    elif malformed == "duplicate":
        client.list_devices.return_value = [device, FakeDeyeDevice(MOCK_DEVICE_INFO)]
    else:
        client.list_devices.return_value = malformed
    await account.async_refresh()
    assert isinstance(account.last_exception, UpdateFailed)
    assert not account.last_update_success
    assert account.device_list == [MOCK_DEVICE_INFO]
    await coordinator.async_refresh()
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert not _available(hass)


@pytest.mark.parametrize("stage", ["list", "state"])
async def test_timeout_is_transient(hass, offline, stage):
    """Hung cloud requests are bounded and do not erase the account."""
    client, device, account, coordinator = offline
    target, request = (
        (account, client.list_devices)
        if stage == "list"
        else (coordinator, device.request_refresh)
    )
    request.side_effect = asyncio.Event().wait
    with patch(
        "custom_components.deye_dehumidifier.data_coordinator._REQUEST_TIMEOUT", 0
    ):
        await target.async_refresh()
    assert not target.last_update_success
    assert isinstance(target.last_exception, UpdateFailed)
    assert isinstance(target.last_exception.__cause__, TimeoutError)
    assert not _available(hass)
    request.side_effect = None
    await account.async_refresh()
    await coordinator.async_refresh()
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert _available(hass)


async def test_account_auth_error_requests_reauth(hass, offline):
    """Authentication failures follow HA reauthentication instead of retries."""
    client, _, account, _ = offline
    client.list_devices.side_effect = DeyeCloudApiInvalidAuthError
    with patch.object(MockConfigEntry, "async_start_reauth_if_available") as reauth:
        await account.async_refresh()
    reauth.assert_called_once_with(hass)
    assert isinstance(account.last_exception, ConfigEntryAuthFailed)
    assert not _available(hass)


def _http_error(status, retry_after):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    error = DeyeCloudApiCannotConnectError()
    error.__cause__ = ClientResponseError(
        MagicMock(), (), status=status, headers=headers
    )
    return error


async def test_libdeye_http_backoff(hass, aioclient_mock):
    """Exercise list_devices through the installed library with a mocked HTTP error."""
    response = aioclient_mock.request(
        "get",
        f"{DEYE_API_END_USER_ENDPOINT}/deviceList/",
        status=429,
        headers={"retry-after": "900", "Content-Type": "text/plain"},
    )
    # HA's HTTP mock skips aiohttp's MIME check. Reproduce the exception
    # libdeye 3.0.4 gets if it tries to decode this response as JSON.
    response.json = AsyncMock(
        side_effect=ContentTypeError(
            MagicMock(), (), status=response.status, headers=response.headers
        )
    )
    api = DeyeCloudApi(async_get_clientsession(hass), "", "")
    api.refresh_token_if_near_expiry = AsyncMock()
    account = DeyeDeviceListCoordinator(
        hass, MockConfigEntry(), DeyeClient(api), {}, []
    )
    await account.async_refresh()
    assert isinstance(account.last_exception, UpdateFailed)
    assert account.last_exception.retry_after == 900
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(
    ("status", "header", "expected"),
    [
        (429, "600", 600),
        (429, "0", 300),
        (429, None, 300),
        (429, "nan", 300),
        (429, "9999999", 86400),
        (500, "600", None),
    ],
)
async def test_account_backoff(hass, offline, status, header, expected):
    """Only real HTTP response metadata may extend the account interval."""
    client, _, account, _ = offline
    client.list_devices.side_effect = _http_error(status, header)
    await account.async_refresh()
    assert isinstance(account.last_exception, UpdateFailed)
    assert account.last_exception.retry_after == expected
    assert not _available(hass)

    client.list_devices.reset_mock(side_effect=True)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=(expected or 300) - 3)
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    client.list_devices.assert_not_awaited()
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=(expected or 300) + 2)
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    client.list_devices.assert_awaited_once()
    assert account.last_update_success


async def test_state_backoff_survives_pushes(hass, mock_libdeye):
    """A Retry-After date also applies when the device is receiving state."""
    _, device = mock_libdeye
    entry = await _setup(hass)
    coordinator = entry.runtime_data.coordinator_map[device.device_id]
    retry_at = format_datetime(dt_util.utcnow() + timedelta(minutes=2), usegmt=True)
    device.request_refresh.side_effect = _http_error(429, retry_at)
    await coordinator.async_refresh()
    assert coordinator.last_exception.retry_after == pytest.approx(120, abs=2)
    device.request_refresh.reset_mock(side_effect=True)
    device._on_state(DeyeDeviceState(DEFAULT_STATE_HEX))
    assert not _available(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=60))
    await hass.async_block_till_done(wait_background_tasks=True)
    device.request_refresh.assert_not_awaited()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done(wait_background_tasks=True)
    device.request_refresh.assert_awaited_once()
    assert _available(hass)
