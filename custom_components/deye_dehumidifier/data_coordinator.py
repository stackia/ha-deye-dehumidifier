"""Data update coordinator for Deye dehumidifier devices."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import NamedTuple, override

from aiohttp import ClientError
from aiohttp.helpers import parse_http_date
from libdeye.client import DeyeClient, DeyeDevice
from libdeye.cloud_api import (
    DeyeApiResponseDeviceInfo,
    DeyeCloudApiCannotConnectError,
    DeyeCloudApiInvalidAuthError,
)
from libdeye.device_state import DeyeDeviceState

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .account import device_identifier
from .const import DEVICE_LIST_UPDATE_INTERVAL, DOMAIN, is_dehumidifier_product_type
from .subentries import configured_device_ids

_LOGGER = logging.getLogger(__name__)

_HTTP_TOO_MANY_REQUESTS = 429
_DEFAULT_RATE_LIMIT_RETRY_AFTER = 60.0
_MAX_RATE_LIMIT_RETRY_AFTER = timedelta(days=1).total_seconds()
_REQUEST_TIMEOUT = 10
_STATE_UPDATE_INTERVAL = timedelta(seconds=30)


def _retry_after_from_exception(
    err: BaseException, interval: timedelta
) -> float | None:
    """Return a backoff in seconds when a rate-limit (HTTP 429) is detected."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = getattr(current, "status", None)
        if status is None:
            status = getattr(current, "status_code", None)
        if status == _HTTP_TOO_MANY_REQUESTS:
            headers = getattr(current, "headers", None)
            retry_after = None
            if headers is not None:
                retry_after = headers.get("Retry-After") or headers.get("retry-after")
            delay = _DEFAULT_RATE_LIMIT_RETRY_AFTER
            if isinstance(retry_after, str):
                if retry_after.isdecimal():
                    delay = float(retry_after)
                elif retry_at := parse_http_date(retry_after):
                    delay = (retry_at - dt_util.utcnow()).total_seconds()
            # HA replaces the normal interval with retry_after, even if shorter.
            return min(
                max(delay, interval.total_seconds()), _MAX_RATE_LIMIT_RETRY_AFTER
            )
        current = current.__cause__ or current.__context__
    return None


class DeyeDeviceData(NamedTuple):
    """Coordinator data for a single Deye device."""

    reported_state: DeyeDeviceState
    state: DeyeDeviceState
    available: bool


@dataclass
class _AvailabilityCheck:
    """One account poll's evidence, invalidated by any MQTT availability event."""

    mac: str
    online: bool = False
    refresh_succeeded: bool = False
    state_received: bool = False


class DeyeDataUpdateCoordinator(DataUpdateCoordinator[DeyeDeviceData]):
    """Coordinator that keeps a Deye device's state in sync."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        device: DeyeDevice,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{device.name} ({device.device_id})",
            update_interval=_STATE_UPDATE_INTERVAL,
            always_update=False,
        )
        self.device = device
        self.state_update_muted: CALLBACK_TYPE | None = None
        self._unsubscribers: list[CALLBACK_TYPE] = []
        self._unavailable_logged = False
        self._check: _AvailabilityCheck | None = None
        self._retrying = False

    @override
    async def _async_setup(self) -> None:
        """Set up the coordinator and subscribe to MQTT state changes."""
        await self.device.ensure_connected()
        reported_state = self.device.reported_state
        available = self.device.available
        self.data = DeyeDeviceData(
            reported_state=reported_state,
            state=reported_state.copy(),
            available=available,
        )
        self._log_availability(available)
        self._unsubscribers.append(
            self.device.subscribe(
                on_state=self.update_device_state,
                on_availability=self.update_device_availability,
            )
        )
        if self.config_entry is not None:
            self.config_entry.async_on_unload(self.unsubscribe)

    @callback
    def unsubscribe(self) -> None:
        """Remove MQTT subscriptions so callbacks do not leak after unload."""
        while self._unsubscribers:
            self._unsubscribers.pop()()
        if self.state_update_muted:
            self.state_update_muted()
            self.state_update_muted = None

    @override
    async def async_shutdown(self) -> None:
        """Unsubscribe MQTT callbacks and shut down the coordinator."""
        self.unsubscribe()
        await super().async_shutdown()

    def mute_state_update_for_a_while(self) -> None:
        """Mute subscription for a while to avoid state bouncing."""
        if self.state_update_muted:
            self.state_update_muted()

        @callback
        def unmute(now: datetime) -> None:
            self.state_update_muted = None

        self.state_update_muted = async_call_later(self.hass, 10, unmute)

    def update_device_state(self, state: DeyeDeviceState) -> None:
        """Will be called when received new DeyeDeviceState."""
        if self.state_update_muted or self._shutdown_requested:
            return
        data = DeyeDeviceData(
            reported_state=state,
            state=state.copy(),
            available=self.data.available,
        )
        if check := self._check:
            check.state_received = True
            if check.refresh_succeeded:
                data = self._recovered(data)
        if data.available and self.last_update_success:
            self.async_set_updated_data(data)
            return
        # A push must not postpone a recovery poll or clear its failure/backoff.
        self.data = data
        self.async_update_listeners()

    def update_device_availability(self, available: bool) -> None:
        """Will be called when received device availability change."""
        if self._shutdown_requested:
            return
        # Even a repeated offline event supersedes an in-flight list request.
        self._check = None
        self._log_availability(available)
        self.data = self.data._replace(available=available)
        self.async_update_listeners()

    def begin_availability_check(self) -> _AvailabilityCheck:
        """Discard stale evidence before fetching the next device list."""
        self._check = _AvailabilityCheck(self.device.info["mac"])
        return self._check

    def _recovered(self, data: DeyeDeviceData) -> DeyeDeviceData:
        """Keep the subscribed wrapper and HA in sync without an interim push."""
        self._check = None
        self.device.available = True
        self._log_availability(True)
        return data._replace(available=True)

    def _log_availability(self, available: bool) -> None:
        """Log once when a device becomes unavailable, and once when it recovers."""
        if available:
            if self._unavailable_logged:
                _LOGGER.info("%s is available again", self.name)
                self._unavailable_logged = False
            return
        if not self._unavailable_logged:
            _LOGGER.info("%s is unavailable", self.name)
            self._unavailable_logged = True

    def sync_reported_state_after_publish(self) -> None:
        """Align reported state with the desired state after a successful publish."""
        self.data = DeyeDeviceData(
            reported_state=self.data.state.copy(),
            state=self.data.state,
            available=self.data.available,
        )

    @override
    @callback
    def _async_refresh_finished(self) -> None:
        """Notify listeners of a failed retry, which HA otherwise suppresses."""
        if self._retrying and not self.last_update_success:
            self.async_update_listeners()

    @override
    async def _async_update_data(self) -> DeyeDeviceData:
        """Poll device state. Some Deye devices have a long heartbeat period.

        Fog uses HTTP ``RealData`` poll; Classic/Combo publish the MQTT query
        command. Both keep mute-window behavior and wait for MQTT for the
        next payload when ``request_refresh`` returns ``None``.
        """
        self._retrying = not self.last_update_success
        if self.state_update_muted:
            if self._retrying:
                raise UpdateFailed("State refresh deferred while a command is pending")
            return self.data

        previous = self.data
        check = self._check if self._check and self._check.online else None
        if check:
            check.refresh_succeeded = check.state_received = False
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                reported_state = await self.device.request_refresh()
        except DeyeCloudApiInvalidAuthError as err:
            raise ConfigEntryAuthFailed from err
        except (DeyeCloudApiCannotConnectError, ClientError, OSError) as err:
            raise UpdateFailed(
                f"Error communicating with {self.name}: {err}",
                retry_after=_retry_after_from_exception(err, _STATE_UPDATE_INTERVAL),
            ) from err

        if self._shutdown_requested or self.state_update_muted:
            return self.data
        data = self.data
        if data is not previous:
            # Keep a newer MQTT report or a command completed during the poll.
            reported_state = None
        if reported_state is not None:
            data = data._replace(
                reported_state=reported_state, state=reported_state.copy()
            )
        if check and check is self._check:
            # request_refresh can just queue a query. Its MQTT reply may
            # arrive before the request finishes, or on a later loop turn.
            if reported_state is not None or check.state_received:
                return self._recovered(data)
            check.refresh_succeeded = True
        return data


class DeyeDeviceListCoordinator(DataUpdateCoordinator[list[DeyeApiResponseDeviceInfo]]):
    """Periodically refresh the cloud device list and sync local devices."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: DeyeClient,
        coordinator_map: dict[str, DeyeDataUpdateCoordinator],
        device_list: list[DeyeApiResponseDeviceInfo],
    ) -> None:
        """Initialize the device-list coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} device list",
            update_interval=DEVICE_LIST_UPDATE_INTERVAL,
        )
        self._client = client
        self.coordinator_map = coordinator_map
        self.device_list = device_list
        self._initial_sync = True
        self._last_devices: list[DeyeDevice] = []

    @override
    async def _async_update_data(self) -> list[DeyeApiResponseDeviceInfo]:
        """Fetch the cloud device list and add or remove local devices."""
        checks = {
            device_id: coordinator.begin_availability_check()
            for device_id, coordinator in self.coordinator_map.items()
            if not coordinator.data.available
        }
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                account_devices = await self._client.list_devices()
            devices = self._dehumidifiers(account_devices)
        except DeyeCloudApiInvalidAuthError as err:
            raise ConfigEntryAuthFailed from err
        except (DeyeCloudApiCannotConnectError, ClientError, OSError) as err:
            raise UpdateFailed(
                "Cannot connect to Deye Cloud",
                retry_after=_retry_after_from_exception(
                    err, DEVICE_LIST_UPDATE_INTERVAL
                ),
            ) from err
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as err:
            raise UpdateFailed("Invalid Deye device list") from err

        if self._shutdown_requested:
            return self.data
        for device in devices:
            if check := checks.get(device.device_id):
                check.online = (
                    device.info.get("online") is True
                    and device.info.get("mac") == check.mac
                )
        self._last_devices = devices
        await self._async_sync_devices(devices)
        return list(self.device_list)

    @staticmethod
    def _dehumidifiers(devices: list[DeyeDevice]) -> list[DeyeDevice]:
        """Reject ambiguous identities before changing any existing devices."""
        if not isinstance(devices, list):
            raise UpdateFailed("Invalid Deye device list")
        by_id: dict[str, DeyeDevice] = {}
        for device in devices:
            if not is_dehumidifier_product_type(device.info["product_type"]):
                continue
            device_id = device.info["device_id"]
            if (
                not isinstance(device_id, str)
                or not device_id
                or device_id != device.device_id
                or device_id in by_id
                or not device.info.get("mac")
            ):
                raise UpdateFailed("Invalid or duplicate Deye device identity")
            by_id[device_id] = device
        return list(by_id.values())

    async def async_sync_configured_devices(self) -> None:
        """Create coordinators for subentries using the last successful list."""
        if not self._last_devices:
            return
        await self._async_sync_devices(self._last_devices)

    def mark_initial_sync_done(self) -> None:
        """Treat later device-list polls as incremental discovery."""
        self._initial_sync = False

    async def _async_sync_devices(self, devices: list[DeyeDevice]) -> None:
        """Create coordinators for configured devices and drop stale ones."""
        configured = (
            configured_device_ids(self.config_entry)
            if self.config_entry is not None
            else set()
        )
        current_ids = {device.device_id for device in devices}

        for device_id in list(self.coordinator_map):
            if device_id not in current_ids:
                await self._async_remove_stale_device(device_id)
            elif device_id not in configured:
                coordinator = self.coordinator_map.pop(device_id, None)
                if coordinator is not None:
                    await coordinator.async_shutdown()

        for device in devices:
            if (
                device.device_id in configured
                and device.device_id not in self.coordinator_map
            ):
                await self._async_add_device(device)

        missing = configured - current_ids
        if missing and self._initial_sync:
            for device_id in sorted(missing):
                _LOGGER.warning(
                    "Dehumidifier %s is configured but not on the Deye account",
                    device_id,
                )

        self.device_list.clear()
        self.device_list.extend(device.info for device in devices)

    async def _async_add_device(self, device: DeyeDevice) -> None:
        """Create a coordinator for a configured dehumidifier."""
        if self.config_entry is None:
            raise UpdateFailed("Config entry is missing")
        coordinator = DeyeDataUpdateCoordinator(self.hass, self.config_entry, device)
        try:
            await coordinator.async_config_entry_first_refresh()
        except ConfigEntryAuthFailed:
            await coordinator.async_shutdown()
            raise
        except ConfigEntryNotReady:
            await coordinator.async_shutdown()
            if self._initial_sync:
                raise
            _LOGGER.exception(
                "Failed to set up newly discovered dehumidifier %s (%s)",
                device.name,
                device.device_id,
            )
            return
        self.coordinator_map[device.device_id] = coordinator
        if not self._initial_sync:
            _LOGGER.info(
                "Discovered dehumidifier %s (%s)", device.name, device.device_id
            )

    async def _async_remove_stale_device(self, device_id: str) -> None:
        """Remove a dehumidifier that is no longer on the Deye account."""
        coordinator = self.coordinator_map.pop(device_id, None)
        mac: str | None = None
        if coordinator is not None:
            mac = coordinator.device.info["mac"]
            await coordinator.async_shutdown()
        else:
            for info in self.device_list:
                if info["device_id"] == device_id:
                    mac = info["mac"]
                    break
        if mac is None or self.config_entry is None:
            return

        identifier = device_identifier(self.config_entry, mac)
        device_registry = dr.async_get(self.hass)
        get_by_identifier = getattr(
            device_registry, "async_get_device_by_identifier", None
        )
        if callable(get_by_identifier):
            device_entry = get_by_identifier(
                (DOMAIN, identifier), self.config_entry.entry_id
            )
        else:
            device_entry = device_registry.async_get_device(
                identifiers={(DOMAIN, identifier)}
            )
        if device_entry is not None:
            device_registry.async_remove_device(device_entry.id)
            _LOGGER.info("Removed stale dehumidifier %s (%s)", mac, device_id)
