"""Shared account routing and Home Assistant identifiers."""

from collections.abc import Mapping
from typing import Any

import libdeye
from libdeye.cloud_api import DeyeCloudApi

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_AUTH_TOKEN, CONF_PASSWORD, CONF_REGION, CONF_USERNAME

# Keep the currently pinned, China-only libdeye usable until the regional release.
_REGION_TYPE = getattr(libdeye, "DeyeRegion", None)
CHINA = "china"
REGIONS = (
    [region.value for region in _REGION_TYPE] if _REGION_TYPE is not None else [CHINA]
)


def account_region(data: Mapping[str, Any]) -> str:
    """Entries created before region selection always belong to China."""
    region = data.get(CONF_REGION, CHINA)
    if region not in REGIONS:
        raise ConfigEntryError("Unsupported Deye account region")
    return str(region)


def regional_id(region: str, identifier: str) -> str:
    """Keep existing China IDs and namespace other global HA identifiers."""
    return identifier if region == CHINA else f"{region}:{identifier}"


def device_identifier(entry: ConfigEntry | None, mac: str) -> str:
    """Return the shared registry and entity ID prefix for a physical device."""
    return regional_id(account_region(entry.data) if entry else CHINA, mac)


def account_api(
    hass: HomeAssistant, data: Mapping[str, Any], *, auth_token: str | None = None
) -> DeyeCloudApi:
    """Route login and token-based calls through the same validated region."""
    region = account_region(data)
    options = {"region": _REGION_TYPE(region)} if _REGION_TYPE is not None else {}
    return DeyeCloudApi(
        async_get_clientsession(hass),
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        auth_token,
        **options,
    )


def entry_api(hass: HomeAssistant, entry: ConfigEntry) -> DeyeCloudApi:
    """Restore the regional session for setup, migration or device discovery."""
    api = account_api(hass, entry.data, auth_token=entry.data.get(CONF_AUTH_TOKEN))

    def on_auth_token_refreshed(auth_token: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data=entry.data | {CONF_AUTH_TOKEN: auth_token}
        )

    api.on_auth_token_refreshed = on_auth_token_refreshed
    return api
