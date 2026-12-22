"""Regressions for a missed MQTT online notification."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from libdeye.cloud_api import (
    DeyeCloudApiCannotConnectError,
    DeyeCloudApiInvalidAuthError,
)
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.deye_dehumidifier.const import DOMAIN
from custom_components.deye_dehumidifier.data_coordinator import (
    DeyeDataUpdateCoordinator,
)
from custom_components.deye_dehumidifier.humidifier import DeyeDehumidifier
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from tests.helpers import (
    MOCK_CONFIG,
    MOCK_DEVICE_INFO,
    FakeDeyeDevice,
    make_coordinator,
)


@pytest.fixture
async def offline_coordinator(hass: HomeAssistant):
    """Set up a real coordinator with an offline device and no network calls."""
    entry = MockConfigEntry(domain=DOMAIN, data=MOCK_CONFIG, version=2)
    entry.add_to_hass(hass)
    device = FakeDeyeDevice(dict(MOCK_DEVICE_INFO))
    api = SimpleNamespace(
        get_device_list=AsyncMock(return_value=[dict(MOCK_DEVICE_INFO)])
    )
    device.client.cloud_api = api
    coordinator = DeyeDataUpdateCoordinator(hass, entry, device)
    await coordinator._async_setup()
    coordinator.update_device_availability(False)
    yield coordinator
    await coordinator.async_shutdown()


async def test_missed_online_notification_recovers_without_reload(
    offline_coordinator,
) -> None:
    """A current cloud-online response repairs a stuck MQTT offline flag."""
    coordinator = offline_coordinator
    initial_state = coordinator.data.reported_state

    data = await coordinator._async_update_data()

    assert data.available is True
    assert coordinator.device.available is True
    assert data.reported_state is initial_state
    coordinator.device.ensure_connected.assert_awaited_once()
    coordinator.device.request_refresh.assert_awaited_once()


@pytest.mark.parametrize("online", [False, None, "true", 1])
async def test_does_not_invent_online_status(
    offline_coordinator, online: object
) -> None:
    """Offline, missing, and malformed status must not turn the device online."""
    coordinator = offline_coordinator
    info = dict(MOCK_DEVICE_INFO)
    if online is None:
        info.pop("online")
    else:
        info["online"] = online
    coordinator.device.client.cloud_api.get_device_list.return_value = [info]

    data = await coordinator._async_update_data()

    assert data.available is False


async def test_missing_device_does_not_recover(offline_coordinator) -> None:
    """An empty account response is not evidence the missing device is online."""
    coordinator = offline_coordinator
    coordinator.device.client.cloud_api.get_device_list.return_value = []

    assert (await coordinator._async_update_data()).available is False


async def test_other_device_online_does_not_recover(offline_coordinator) -> None:
    """Online status from another device must not repair this device."""
    coordinator = offline_coordinator
    coordinator.device.client.cloud_api.get_device_list.return_value = [
        dict(MOCK_DEVICE_INFO, device_id="another-device")
    ]

    assert (await coordinator._async_update_data()).available is False


@pytest.mark.parametrize(
    "error", [DeyeCloudApiCannotConnectError(), TimeoutError(), OSError("offline")]
)
async def test_failed_recheck_keeps_offline_and_still_polls(
    offline_coordinator, error: Exception
) -> None:
    """Cloud verification failure never fabricates a recovery."""
    coordinator = offline_coordinator
    coordinator.device.client.cloud_api.get_device_list.side_effect = error

    assert (await coordinator._async_update_data()).available is False
    coordinator.device.request_refresh.assert_awaited_once()


async def test_auth_failure_still_requests_reauthentication(
    offline_coordinator,
) -> None:
    """An invalid account must use HA's normal reauthentication path."""
    coordinator = offline_coordinator
    coordinator.device.client.cloud_api.get_device_list.side_effect = (
        DeyeCloudApiInvalidAuthError()
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_online_device_does_not_make_extra_cloud_requests(
    offline_coordinator,
) -> None:
    """Healthy operation keeps the original polling frequency."""
    coordinator = offline_coordinator
    coordinator.update_device_availability(True)

    await coordinator._async_update_data()

    coordinator.device.client.cloud_api.get_device_list.assert_not_awaited()


async def test_offline_rechecks_are_rate_limited(offline_coordinator) -> None:
    """Repeated polls while offline make at most one extra request per minute."""
    coordinator = offline_coordinator
    api = coordinator.device.client.cloud_api
    api.get_device_list.return_value = [dict(MOCK_DEVICE_INFO, online=False)]

    with patch(
        "custom_components.deye_dehumidifier.data_coordinator.monotonic",
        side_effect=[100.0, 130.0, 161.0],
        create=True,
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert api.get_device_list.await_count == 2


async def test_rate_limit_retry_after_is_respected(offline_coordinator) -> None:
    """Cloud throttling postpones further verification for Retry-After."""
    coordinator = offline_coordinator
    api = coordinator.device.client.cloud_api
    error = DeyeCloudApiCannotConnectError()
    error.__cause__ = SimpleCloudRateLimit()
    api.get_device_list.side_effect = error

    with patch(
        "custom_components.deye_dehumidifier.data_coordinator.monotonic",
        side_effect=[100.0, 100.0, 161.0, 401.0, 401.0],
    ):
        await coordinator._async_update_data()
        await coordinator._async_update_data()
        await coordinator._async_update_data()

    assert api.get_device_list.await_count == 2
    assert coordinator.data.available is False


class SimpleCloudRateLimit(Exception):
    """HTTP 429 metadata, without a network connection."""

    status = 429
    headers = {"Retry-After": "300"}


async def test_failed_state_poll_still_marks_entities_unavailable(
    offline_coordinator,
) -> None:
    """A cloud-online repair does not mask a broken state-refresh transport."""
    coordinator = offline_coordinator
    coordinator.device.request_refresh.side_effect = OSError("transport failed")
    entity = DeyeDehumidifier(coordinator, MOCK_DEVICE_INFO)

    await coordinator.async_refresh()

    assert coordinator.data.available is True
    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert entity.available is False


async def test_late_cloud_response_does_not_overwrite_new_mqtt_event(
    offline_coordinator,
) -> None:
    """A newer explicit offline event wins over an older HTTP request."""
    coordinator = offline_coordinator

    async def get_device_list():
        coordinator.update_device_availability(False)
        return [dict(MOCK_DEVICE_INFO)]

    coordinator.device.client.cloud_api.get_device_list.side_effect = get_device_list

    assert (await coordinator._async_update_data()).available is False


async def test_state_payload_alone_does_not_prove_online(
    offline_coordinator,
) -> None:
    """Cached/retained state data alone cannot override an offline notification."""
    coordinator = offline_coordinator

    coordinator.update_device_state(coordinator.data.reported_state.copy())

    assert coordinator.data.available is False


async def test_recovery_keeps_desired_state_during_command_mute(
    offline_coordinator,
) -> None:
    """Verifying availability must not bounce state during a pending command."""
    coordinator = offline_coordinator
    coordinator.data.state.target_humidity = 45
    cancel_mute = MagicMock()
    coordinator.state_update_muted = cancel_mute

    data = await coordinator._async_update_data()

    assert data.available is True
    assert data.state.target_humidity == 45
    coordinator.device.request_refresh.assert_not_awaited()
    cancel_mute.assert_not_called()


async def test_state_pushes_cannot_starve_availability_recovery(
    offline_coordinator, hass: HomeAssistant, freezer
) -> None:
    """An independent timer still runs while MQTT keeps resetting normal polls."""
    coordinator = offline_coordinator
    for _ in range(3):
        coordinator.update_device_state(coordinator.data.reported_state.copy())
        freezer.tick(timedelta(seconds=21))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    assert coordinator.data.available is True
    coordinator.device.client.cloud_api.get_device_list.assert_awaited_once()


async def test_shutdown_removes_availability_timer(
    offline_coordinator, hass: HomeAssistant, freezer
) -> None:
    """Unloading removes the independent timer as well as the MQTT listeners."""
    coordinator = offline_coordinator
    await coordinator.async_shutdown()

    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    coordinator.device.client.cloud_api.get_device_list.assert_not_awaited()


async def test_inflight_recheck_cannot_recover_after_shutdown(
    offline_coordinator,
) -> None:
    """A cloud response arriving after unload must not update removed entities."""
    coordinator = offline_coordinator
    started = asyncio.Event()
    release = asyncio.Event()

    async def get_device_list():
        started.set()
        await release.wait()
        return [dict(MOCK_DEVICE_INFO)]

    coordinator.device.client.cloud_api.get_device_list.side_effect = get_device_list
    task = asyncio.create_task(coordinator._async_recheck_availability())
    await started.wait()
    await coordinator.async_shutdown()
    release.set()
    await task

    assert coordinator.data.available is False


def test_failed_coordinator_never_exposes_cached_state_as_available(
    hass: HomeAssistant, fake_device_state
) -> None:
    """Cloud-online status must not hide a failed state update."""
    coordinator = make_coordinator(hass, fake_device_state, available=True)
    coordinator.last_update_success = False
    entity = DeyeDehumidifier(coordinator, MOCK_DEVICE_INFO)

    assert entity.available is False
