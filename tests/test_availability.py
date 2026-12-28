"""Account-level availability recovery regressions."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientResponseError, RequestInfo
from libdeye.cloud_api import DeyeCloudApiCannotConnectError
from multidict import CIMultiDict, CIMultiDictProxy
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from yarl import URL

from custom_components.deye_dehumidifier.const import DOMAIN
from custom_components.deye_dehumidifier.data_coordinator import (
    DeyeDataUpdateCoordinator,
    DeyeDeviceListCoordinator,
    _retry_after_from_exception,
)
from custom_components.deye_dehumidifier.humidifier import DeyeDehumidifier
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from tests.helpers import MOCK_CONFIG, MOCK_DEVICE_INFO, FakeDeyeDevice


@pytest.fixture
async def account(hass: HomeAssistant):
    """Create two configured offline devices sharing one account."""
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, version=2)
    entry.add_to_hass(hass)
    client = MagicMock()
    coordinator_map = {}
    devices = []
    for device_id in ("device-1", "device-2"):
        info = dict(MOCK_DEVICE_INFO, device_id=device_id, online=False)
        device = FakeDeyeDevice(info)
        coordinator = DeyeDataUpdateCoordinator(hass, entry, device)
        await coordinator._async_setup()
        coordinator_map[device_id] = coordinator
        devices.append(FakeDeyeDevice(dict(info, online=True)))
    client.list_devices = AsyncMock(return_value=devices)
    account_coordinator = DeyeDeviceListCoordinator(
        hass, entry, client, coordinator_map, []
    )
    # Discovery/removal behavior is separately exercised by lifecycle tests.
    # Keep these pre-existing coordinators installed while testing real refresh.
    with patch.object(
        account_coordinator, "_async_sync_devices", new_callable=AsyncMock
    ):
        yield account_coordinator
    await account_coordinator.async_shutdown()
    for coordinator in coordinator_map.values():
        await coordinator.async_shutdown()


async def test_two_offline_devices_share_one_cloud_request(account) -> None:
    """One account response repairs both devices, not one request per device."""
    await account._async_update_data()

    account._client.list_devices.assert_awaited_once()
    for coordinator in account.coordinator_map.values():
        assert coordinator.data.available is True
        assert coordinator.device.available is True
        coordinator.device.request_refresh.assert_awaited_once()


async def test_failed_recovery_does_not_notify_available(account) -> None:
    """A second failed refresh never publishes false available to listeners."""
    coordinator = account.coordinator_map["device-1"]
    entity = DeyeDehumidifier(coordinator, MOCK_DEVICE_INFO)
    coordinator.last_update_success = False
    seen = []
    unsubscribe = coordinator.async_add_listener(lambda: seen.append(entity.available))
    try:
        coordinator.device.request_refresh.side_effect = OSError("refresh failed")
        await account._async_update_data()
        assert coordinator.last_update_success is False
        assert entity.available is False
        assert seen == []

        coordinator.device.request_refresh.side_effect = None
        # Use an ordinary explicit refresh (not the debounced one in the timer).
        await account._async_update_data()
        await coordinator.async_refresh()
        assert entity.available is True
        assert seen == [True]
    finally:
        unsubscribe()


async def test_cloud_response_cannot_override_new_mqtt_offline_event(account) -> None:
    """An offline message after the account request started wins."""
    coordinator = account.coordinator_map["device-1"]
    started = asyncio.Event()
    release = asyncio.Event()
    devices = account._client.list_devices.return_value

    async def fetch():
        started.set()
        await release.wait()
        return devices

    account._client.list_devices.side_effect = fetch
    task = asyncio.create_task(account._async_update_data())
    await started.wait()
    coordinator.update_device_availability(False)
    release.set()
    await task
    assert coordinator.data.available is False
    coordinator.device.request_refresh.assert_not_awaited()
    assert account.coordinator_map["device-2"].data.available is True


async def test_new_mqtt_offline_event_wins_during_state_refresh(account) -> None:
    """Cloud evidence is invalidated if MQTT changes during state refresh."""
    coordinator = account.coordinator_map["device-1"]

    async def refresh():
        coordinator.update_device_availability(False)

    coordinator.device.request_refresh.side_effect = refresh
    await account._async_update_data()
    assert coordinator.data.available is False


@pytest.mark.parametrize("online", [False, "true", 1, None])
async def test_cloud_status_must_be_explicit_true(account, online) -> None:
    """Missing/malformed/false status is not online evidence."""
    device = account._client.list_devices.return_value[0]
    device.info["online"] = online
    await account._async_update_data()
    assert account.coordinator_map["device-1"].data.available is False


async def test_offline_timer_respects_account_rate_limit(account) -> None:
    """A real rate-limit exception backs off the shared account timer."""
    err = DeyeCloudApiCannotConnectError()
    url = URL("https://example.invalid/deviceList/")
    err.__cause__ = ClientResponseError(
        RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url),
        (),
        status=429,
        headers=CIMultiDictProxy(CIMultiDict({"Retry-After": "300"})),
    )
    account._client.list_devices.side_effect = err
    with (
        patch(
            "custom_components.deye_dehumidifier.data_coordinator.monotonic",
            return_value=100.0,
        ),
        pytest.raises(UpdateFailed) as exc,
    ):
        await account._async_update_data()
    assert exc.value.retry_after == 300.0

    with (
        patch(
            "custom_components.deye_dehumidifier.data_coordinator.monotonic",
            return_value=200.0,
        ),
        patch.object(
            account, "async_request_refresh", new_callable=AsyncMock
        ) as refresh,
    ):
        await account._async_check_offline_devices(datetime.now(UTC))
        refresh.assert_not_awaited()
        with pytest.raises(UpdateFailed):
            await account._async_update_data()
        account._client.list_devices.assert_awaited_once()

    with (
        patch(
            "custom_components.deye_dehumidifier.data_coordinator.monotonic",
            return_value=401.0,
        ),
        patch.object(
            account, "async_request_refresh", new_callable=AsyncMock
        ) as refresh,
    ):
        await account._async_check_offline_devices(datetime.now(UTC))
        refresh.assert_awaited_once()


async def test_stopped_account_ignores_late_response(account) -> None:
    """A late account response cannot repair an unloaded device."""
    started = asyncio.Event()
    release = asyncio.Event()
    devices = account._client.list_devices.return_value

    async def fetch():
        started.set()
        await release.wait()
        return devices

    account._client.list_devices.side_effect = fetch
    task = asyncio.create_task(account._async_update_data())
    await started.wait()
    await account.async_shutdown()
    release.set()
    await task
    for coordinator in account.coordinator_map.values():
        assert coordinator.data.available is False
        coordinator.device.request_refresh.assert_not_awaited()


def test_retry_after_http_date() -> None:
    """Honor Retry-After dates in addition to delay-seconds."""
    from email.utils import format_datetime

    err = MagicMock(
        status=429,
        headers={
            "Retry-After": format_datetime(
                datetime.now(UTC) + timedelta(minutes=5), usegmt=True
            )
        },
    )
    retry = _retry_after_from_exception(err)
    assert retry is not None
    assert 298 < retry <= 300


async def test_mute_does_not_preserve_stale_cloud_evidence(account) -> None:
    """A muted refresh must not use old cloud evidence after a command."""
    coordinator = account.coordinator_map["device-1"]
    coordinator.state_update_muted = MagicMock()
    await account._async_update_data()
    assert coordinator.data.available is False
    coordinator.device.request_refresh.assert_not_awaited()
    coordinator.state_update_muted = None
    await coordinator.async_refresh()
    assert coordinator.data.available is False


async def test_account_timer_starts_once_and_is_removed_on_shutdown(account) -> None:
    """Only an account-level timer is installed and cleanup is idempotent."""
    with patch(
        "custom_components.deye_dehumidifier.data_coordinator.async_track_time_interval"
    ) as track:
        await account._async_setup()
        track.assert_called_once()
        assert track.call_args.args[1] == account._async_check_offline_devices
        assert track.call_args.args[2] == timedelta(minutes=1)
        await account.async_shutdown()
        await account.async_shutdown()
        track.return_value.assert_called_once()


async def test_account_timer_runs_despite_continuous_state_pushes(
    hass: HomeAssistant, account, freezer
) -> None:
    """Refresh once per account even when MQTT state keeps postponing polls."""
    await account._async_setup()
    for _ in range(3):
        for coordinator in account.coordinator_map.values():
            coordinator.update_device_state(coordinator.data.reported_state)
        freezer.tick(timedelta(seconds=21))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    account._client.list_devices.assert_awaited_once()
    assert all(c.data.available for c in account.coordinator_map.values())
