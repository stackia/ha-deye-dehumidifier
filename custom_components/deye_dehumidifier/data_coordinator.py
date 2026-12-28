"""Data update coordinator for Deye dehumidifier devices."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import logging
from math import isfinite
from time import monotonic
from typing import NamedTuple, override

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
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEVICE_LIST_UPDATE_INTERVAL, DOMAIN, is_dehumidifier_product_type
from .subentries import configured_device_ids

_LOGGER = logging.getLogger(__name__)

_HTTP_TOO_MANY_REQUESTS = 429
_DEFAULT_RATE_LIMIT_RETRY_AFTER = 60.0
_OFFLINE_DEVICE_LIST_INTERVAL = timedelta(minutes=1)
_DEVICE_LIST_TIMEOUT = 10.0


def _retry_after_from_exception(err: BaseException) -> float | None:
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
            if retry_after is not None:
                try:
                    delay = float(retry_after)
                    if isfinite(delay):
                        return max(delay, 0.0)
                except TypeError, ValueError:
                    try:
                        retry_at = parsedate_to_datetime(retry_after)
                        if retry_at.tzinfo is not None:
                            return max(
                                (retry_at - datetime.now(UTC)).total_seconds(), 0.0
                            )
                    except TypeError, ValueError, OverflowError:
                        pass
            return _DEFAULT_RATE_LIMIT_RETRY_AFTER
        current = current.__cause__ or current.__context__
    return None


class DeyeDeviceData(NamedTuple):
    """Coordinator data for a single Deye device."""

    reported_state: DeyeDeviceState
    state: DeyeDeviceState
    available: bool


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
            update_interval=timedelta(seconds=30),
            always_update=False,
        )
        self.device = device
        self.state_update_muted: CALLBACK_TYPE | None = None
        self._unsubscribers: list[CALLBACK_TYPE] = []
        self._unavailable_logged = False
        self._availability_revision = 0
        self._pending_online_revision: int | None = None
        self._stopped = False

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
        self._stopped = True
        self._availability_revision += 1
        self._pending_online_revision = None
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
        if self._stopped or self.state_update_muted:
            return
        self.async_set_updated_data(
            DeyeDeviceData(
                reported_state=state,
                state=state.copy(),
                available=self.data.available,
            )
        )

    def update_device_availability(self, available: bool) -> None:
        """Will be called when received device availability change."""
        if self._stopped:
            return
        self._availability_revision += 1
        self._pending_online_revision = None
        self.device.available = available
        self._log_availability(available)
        self.async_set_updated_data(
            DeyeDeviceData(
                reported_state=self.data.reported_state,
                state=self.data.state,
                available=available,
            )
        )

    def _is_stopped(self) -> bool:
        return self._stopped

    @property
    def offline_revision(self) -> int | None:
        """Snapshot the offline MQTT revision before an account list request."""
        if self._stopped or self.data.available:
            return None
        return self._availability_revision

    def confirm_cloud_online(self, revision: int) -> bool:
        """Stage cloud evidence for publication only after a successful refresh."""
        if self.offline_revision != revision:
            return False
        self._pending_online_revision = revision
        return True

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
    async def _async_update_data(self) -> DeyeDeviceData:
        """Poll device state. Some Deye devices have a long heartbeat period.

        Fog uses HTTP ``RealData`` poll; Classic/Combo publish the MQTT query
        command. Both keep mute-window behavior and wait for MQTT for the
        next payload when ``request_refresh`` returns ``None``.
        """
        pending_revision = self._pending_online_revision
        self._pending_online_revision = None
        if self._is_stopped() or self.state_update_muted:
            return self.data

        try:
            reported_state = await self.device.request_refresh()
        except DeyeCloudApiInvalidAuthError as err:
            raise ConfigEntryAuthFailed from err
        except (DeyeCloudApiCannotConnectError, OSError) as err:
            raise UpdateFailed(
                f"Error communicating with {self.name}: {err}",
                retry_after=_retry_after_from_exception(err),
            ) from err

        if self._stopped:
            return self.data
        available = self.data.available
        if (
            pending_revision is not None
            and pending_revision == self._availability_revision
        ):
            self.device.available = True
            available = True
            self._log_availability(True)

        # Let HA publish data and last_update_success together. Publishing here
        # via async_set_updated_data can expose stale state during a failed refresh.
        if reported_state is None:
            return self.data._replace(available=available)
        return DeyeDeviceData(
            reported_state=reported_state,
            state=reported_state.copy(),
            available=available,
        )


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
        self._offline_timer: CALLBACK_TYPE | None = None
        self._stopped = False
        self._fetching_devices = False
        self._next_list_check = 0.0
        self._rate_limit_until = 0.0

    def _is_stopped(self) -> bool:
        return self._stopped

    @override
    async def _async_setup(self) -> None:
        """Start one independent offline-device check per account."""
        self._offline_timer = async_track_time_interval(
            self.hass, self._async_check_offline_devices, _OFFLINE_DEVICE_LIST_INTERVAL
        )

    @override
    async def async_shutdown(self) -> None:
        """Stop the account timer and ignore late HTTP responses."""
        self._stopped = True
        if self._offline_timer is not None:
            self._offline_timer()
            self._offline_timer = None
        await super().async_shutdown()

    async def _async_check_offline_devices(self, _now: datetime) -> None:
        """Request a shared refresh without bypassing the account's backoff."""
        if (
            self._stopped
            or self._fetching_devices
            or (
                self.config_entry is not None and self.config_entry.pref_disable_polling
            )
            or monotonic() < self._next_list_check
        ):
            return
        if any(c.offline_revision is not None for c in self.coordinator_map.values()):
            await self.async_request_refresh()

    @override
    async def _async_update_data(self) -> list[DeyeApiResponseDeviceInfo]:
        """Fetch the cloud device list and add or remove local devices."""
        now = monotonic()
        if self._is_stopped():
            return list(self.device_list)
        if now < self._rate_limit_until:
            raise UpdateFailed(
                "Deye Cloud rate limit is active",
                retry_after=self._rate_limit_until - now,
            )
        revisions = {
            device_id: (coordinator, revision)
            for device_id, coordinator in self.coordinator_map.items()
            if (revision := coordinator.offline_revision) is not None
        }
        self._fetching_devices = True
        self._next_list_check = now + _OFFLINE_DEVICE_LIST_INTERVAL.total_seconds()
        try:
            async with asyncio.timeout(_DEVICE_LIST_TIMEOUT):
                devices = [
                    device
                    for device in await self._client.list_devices()
                    if is_dehumidifier_product_type(device.info["product_type"])
                ]
        except DeyeCloudApiInvalidAuthError as err:
            # Let HA handle reauthentication; don't retry it every minute.
            self._next_list_check = (
                monotonic() + DEVICE_LIST_UPDATE_INTERVAL.total_seconds()
            )
            raise ConfigEntryAuthFailed from err
        except (DeyeCloudApiCannotConnectError, OSError) as err:
            retry_after = _retry_after_from_exception(err)
            if retry_after is not None:
                retry_after = max(
                    retry_after, _OFFLINE_DEVICE_LIST_INTERVAL.total_seconds()
                )
                self._rate_limit_until = monotonic() + retry_after
                self._next_list_check = max(
                    self._next_list_check, self._rate_limit_until
                )
            raise UpdateFailed(
                "Cannot connect to Deye Cloud", retry_after=retry_after
            ) from err
        finally:
            self._fetching_devices = False

        if self._is_stopped():
            return list(self.device_list)
        self._last_devices = devices
        await self._async_sync_devices(devices)
        if self._is_stopped():
            return list(self.device_list)

        # Apply only explicit online status for existing devices whose MQTT
        # availability has not changed while the account request was in flight.
        recoveries: list[DeyeDataUpdateCoordinator] = []
        for device in devices:
            coordinator = self.coordinator_map.get(device.device_id)
            previous = revisions.get(device.device_id)
            if (
                coordinator is not None
                and previous is not None
                and previous[0] is coordinator
                and device.info.get("online") is True
                and coordinator.confirm_cloud_online(previous[1])
            ):
                recoveries.append(coordinator)
        if recoveries:
            await asyncio.gather(*(c.async_request_refresh() for c in recoveries))

        return list(self.device_list)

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

        device_registry = dr.async_get(self.hass)
        get_by_identifier = getattr(
            device_registry, "async_get_device_by_identifier", None
        )
        if callable(get_by_identifier):
            device_entry = get_by_identifier((DOMAIN, mac), self.config_entry.entry_id)
        else:
            device_entry = device_registry.async_get_device(identifiers={(DOMAIN, mac)})
        if device_entry is not None:
            device_registry.async_remove_device(device_entry.id)
            _LOGGER.info("Removed stale dehumidifier %s (%s)", mac, device_id)
