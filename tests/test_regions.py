"""Exercise Home Assistant account flows through libdeye with mock HTTP only."""

from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import libdeye
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.deye_dehumidifier import (
    async_migrate_entry,
    async_remove_config_entry_device,
    async_setup_entry,
)
from custom_components.deye_dehumidifier.account import account_api
from custom_components.deye_dehumidifier.const import (
    CONF_AUTH_TOKEN,
    CONF_DEVICE_ID,
    CONF_PASSWORD,
    CONF_REGION,
    CONF_USERNAME,
    DOMAIN,
    SUBENTRY_TYPE_DEVICE,
)
from custom_components.deye_dehumidifier.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from tests.helpers import MOCK_CONFIG, MOCK_DEVICE_INFO, MOCK_USER_ID, FakeDeyeDevice

HOME = "https://api-da-us.deyecloud.com/v3/enduser"
CHINA = "https://api.deye.com.cn/v3/enduser"
EMAIL = "user@example.invalid"
HOME_ID = f"international:{MOCK_USER_ID}"
HOME_CONFIG = MOCK_CONFIG | {CONF_USERNAME: EMAIL, CONF_REGION: "international"}

regional = pytest.mark.skipif(
    not hasattr(libdeye, "DeyeRegion"),
    reason="Requires regional libdeye (see CONTRIBUTING.md)",
)


def _token(user: str = MOCK_USER_ID, exp: int = 4100000000) -> str:
    return jwt.encode(
        {"enduserid": user, "exp": exp}, "offline-test-signing-key-0123456789"
    )


def _response(data: object, code: int = 0) -> MagicMock:
    return MagicMock(
        json=AsyncMock(return_value={"meta": {"code": code}, "data": data})
    )


@pytest.fixture
def session() -> Generator[MagicMock]:
    """Replace the HTTP session for every account and device request."""
    with patch(
        "custom_components.deye_dehumidifier.account.async_get_clientsession"
    ) as get_session:
        http = get_session.return_value
        http.post = AsyncMock(return_value=_response({"token": _token()}))
        http.get = AsyncMock(return_value=_response([]))
        yield http


def test_unknown_region_fails_closed(hass: HomeAssistant, session: MagicMock) -> None:
    """Never send saved credentials to China for an unsupported region."""
    with pytest.raises(ConfigEntryError):
        account_api(hass, MOCK_CONFIG | {CONF_REGION: "unknown"})
    session.post.assert_not_called()


async def test_legacy_migration(hass: HomeAssistant, session: MagicMock) -> None:
    """Account and device IDs survive v1 migration without a region field."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_USER_ID,
        data=MOCK_CONFIG | {CONF_AUTH_TOKEN: _token()},
        version=1,
    )
    entry.add_to_hass(hass)
    session.get.return_value = _response([MOCK_DEVICE_INFO])
    assert await async_migrate_entry(hass, entry)
    assert entry.version == 2
    assert entry.unique_id == MOCK_USER_ID
    assert (
        next(iter(entry.subentries.values())).unique_id == MOCK_DEVICE_INFO["device_id"]
    )
    assert session.get.call_args.args[0] == f"{CHINA}/deviceList/?app=new"


@regional
async def test_international_flow(hass: HomeAssistant, session: MagicMock) -> None:
    """Two regions may share an enduserid, even with zero devices."""
    china = MockConfigEntry(
        domain=DOMAIN, unique_id=MOCK_USER_ID, data=MOCK_CONFIG, version=2
    )
    china.add_to_hass(hass)
    flow = hass.config_entries.flow
    credentials = {
        CONF_USERNAME: EMAIL,
        CONF_PASSWORD: "test",
        CONF_REGION: "international",
    }
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(form["flow_id"], credentials)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.subentries
    assert entry.unique_id == HOME_ID
    assert entry.data == credentials | {CONF_AUTH_TOKEN: _token()}
    assert session.post.call_args.args[0] == f"{HOME}/login/email"
    assert session.post.call_args.kwargs["json"]["email"] == EMAIL
    assert session.get.call_args.args[0] == f"{HOME}/deviceList/?app=new"
    assert session.get.call_args.kwargs["headers"]["Authorization"] == f"JWT {_token()}"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert EMAIL not in str(diagnostics)
    assert _token() not in str(diagnostics)
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    duplicate = await flow.async_configure(form["flow_id"], credentials)
    assert duplicate["reason"] == "already_configured"
    assert await hass.config_entries.async_unload(entry.entry_id)


@regional
@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
@pytest.mark.parametrize("mismatch", [False, True])
async def test_update_credentials(
    hass: HomeAssistant, session: MagicMock, source: str, mismatch: bool
) -> None:
    """Retries keep the saved region and reject a different account."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=HOME_ID, data=HOME_CONFIG, version=2
    )
    entry.add_to_hass(hass)
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={
            "source": source,
            "entry_id": entry.entry_id,
            "unique_id": entry.unique_id,
        },
        data=entry.data if source == SOURCE_REAUTH else None,
    )
    assert form["description_placeholders"] is not None
    assert form["description_placeholders"]["app"] == "Deye Home"
    session.post.return_value = _response(None, 1)
    retry = await flow.async_configure(form["flow_id"], {CONF_PASSWORD: "wrong"})
    assert retry["errors"] == {"base": "invalid_auth"}
    assert session.post.call_args.args[0] == f"{HOME}/login/email"
    token = _token("someone-else" if mismatch else MOCK_USER_ID)
    session.post.return_value = _response({"token": token})
    with patch(
        "custom_components.deye_dehumidifier.async_setup_entry", return_value=True
    ):
        result = await flow.async_configure(form["flow_id"], {CONF_PASSWORD: "new"})
        await hass.async_block_till_done()
    assert session.post.call_args.args[0] == f"{HOME}/login/email"
    assert session.post.call_args.kwargs["json"]["email"] == EMAIL
    assert entry.unique_id == HOME_ID
    if mismatch:
        assert result["reason"] == "unique_id_mismatch"
        assert entry.data == HOME_CONFIG
    else:
        assert result["reason"] == f"{source}_successful"
        assert entry.data == HOME_CONFIG | {
            CONF_AUTH_TOKEN: token,
            CONF_PASSWORD: "new",
        }


@regional
async def test_subentry_discovery_and_refresh(
    hass: HomeAssistant, session: MagicMock
) -> None:
    """Subentries retain raw device IDs under their regional parent."""
    expired = _token(exp=1)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=HOME_ID,
        data=HOME_CONFIG | {CONF_AUTH_TOKEN: expired},
        version=2,
    )
    entry.add_to_hass(hass)
    flow = hass.config_entries.subentries
    handler = (entry.entry_id, SUBENTRY_TYPE_DEVICE)
    empty = await flow.async_init(handler, context={"source": SOURCE_USER})
    assert empty["reason"] == "no_devices"
    assert session.post.call_args.args[0] == f"{HOME}/refreshToken/"
    assert session.post.call_args.kwargs["data"] == {"token": expired}
    assert entry.data[CONF_AUTH_TOKEN] == _token()
    assert entry.data[CONF_REGION] == "international"
    session.get.return_value = _response([MOCK_DEVICE_INFO])
    form = await flow.async_init(handler, context={"source": SOURCE_USER})
    result = await flow.async_configure(
        form["flow_id"], {CONF_DEVICE_ID: MOCK_DEVICE_INFO["device_id"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    subentry = next(iter(entry.subentries.values()))
    assert subentry.unique_id == MOCK_DEVICE_INFO["device_id"]
    form = await flow.async_init(
        handler,
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    session.get.return_value = _response(
        [MOCK_DEVICE_INFO | {"device_name": "Renamed"}]
    )
    await flow.async_configure(form["flow_id"], {})
    assert entry.subentries[subentry.subentry_id].title == "Renamed"
    assert session.get.await_count == 4
    for call in session.get.await_args_list:
        assert call.args[0] == f"{HOME}/deviceList/?app=new"
        assert call.kwargs["headers"]["Authorization"] == f"JWT {_token()}"


@regional
async def test_registry_isolation(
    hass: HomeAssistant, mock_libdeye: tuple[MagicMock, FakeDeyeDevice]
) -> None:
    """Identical MACs in two regions get independent registry and entity IDs."""
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    mac = MOCK_DEVICE_INFO["mac"]
    china = MockConfigEntry(
        domain=DOMAIN, unique_id=MOCK_USER_ID, data=MOCK_CONFIG, version=2
    )
    home = MockConfigEntry(
        domain=DOMAIN, unique_id=HOME_ID, data=HOME_CONFIG, version=2
    )
    for entry in (china, home):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    for entry, identifier in ((china, mac), (home, f"international:{mac}")):
        device = devices.async_get_device(identifiers={(DOMAIN, identifier)})
        assert device is not None
        assert device.config_entries == {entry.entry_id}
        assert not await async_remove_config_entry_device(hass, entry, device)
        assert entities.async_get_entity_id("sensor", DOMAIN, f"{identifier}-humidity")
    assert await hass.config_entries.async_unload(home.entry_id)
    assert await hass.config_entries.async_unload(china.entry_id)


async def test_invalid_saved_token(hass: HomeAssistant, session: MagicMock) -> None:
    """Malformed saved JWTs should request reauthentication before any HTTP."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=MOCK_USER_ID, data=MOCK_CONFIG, version=2
    )
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await async_setup_entry(hass, entry)
    session.get.assert_not_called()
    session.post.assert_not_called()


@regional
async def test_setup_refresh(hass: HomeAssistant, session: MagicMock) -> None:
    """Restore an expired international token and persist its replacement."""
    expired = _token(exp=1)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=HOME_ID,
        data=HOME_CONFIG | {CONF_AUTH_TOKEN: expired},
        version=2,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    session.post.assert_awaited_once()
    assert session.post.call_args.args[0] == f"{HOME}/refreshToken/"
    assert session.post.call_args.kwargs["data"] == {"token": expired}
    assert entry.data == HOME_CONFIG | {CONF_AUTH_TOKEN: _token()}
    assert session.get.call_args.args[0] == f"{HOME}/deviceList/?app=new"
    assert session.get.call_args.kwargs["headers"]["Authorization"] == f"JWT {_token()}"
    assert await hass.config_entries.async_unload(entry.entry_id)
