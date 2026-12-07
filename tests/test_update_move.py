"""Test the move of a 2.x EFR32BG22 display to firmware 3 (Firmware_Unified)."""

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.update import (
    ATTR_INSTALLED_VERSION,
    ATTR_LATEST_VERSION,
    ATTR_RELEASE_SUMMARY,
    ATTR_RELEASE_URL,
    DOMAIN as UPDATE_DOMAIN,
    SERVICE_INSTALL,
    UpdateEntityFeature,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_component import async_update_entity
from opendisplay import BLEConnectionError, GlobalConfig
from opendisplay.firmware import UpdateOutcome, UpdateResult
from opendisplay.models.config_json import config_from_json
from opendisplay.models.firmware import FirmwareVersion
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.bluetooth import inject_bluetooth_service_info
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.opendisplay.const import CONF_ENCRYPTION_KEY
from custom_components.opendisplay.update import (
    _move_candidate,
    _move_panel_name,
    _move_summary,
)

from . import ENCRYPTION_KEY, GITHUB_LATEST, VALID_SERVICE_INFO

V2 = FirmwareVersion(major=2, minor=3, patch=0, sha="fd3bae8")
V3 = FirmwareVersion(major=3, minor=3, patch=2, sha="8cf27e2")
# OD1F9BE2's config on Firmware_Silabs 2.3.0 (panel GDEM0154F51H, 0x0038), secrets zeroed.
BG22_2X_CONFIG: GlobalConfig = config_from_json(
    json.loads((Path(__file__).parent / "fixtures" / "bg22_2x_config.json").read_text())
)


def _with_panel(config: GlobalConfig, panel_ic_type: int) -> GlobalConfig:
    display = replace(config.displays[0], panel_ic_type=panel_ic_type)
    return replace(config, displays=[display, *config.displays[1:]])


# --- deciding the offer ----------------------------------------------------


def test_a_display_on_2x_is_a_candidate_with_or_without_a_key() -> None:
    """The chip is the release manifest's question; firmware 2.x is the candidate's."""
    assert _move_candidate(V2) is True


def test_a_display_on_3x_is_not_a_candidate() -> None:
    """A 3.x display gets ordinary 3.x updates."""
    assert _move_candidate(V3) is False


def test_the_fixture_panel_has_drive_data_on_the_release() -> None:
    """The 2.x config, planned for 3.3.2, needs drive data the database has."""
    assert _move_panel_name(BG22_2X_CONFIG, V3) == "EP154YR_200x200"


def test_a_panel_without_drive_data_gets_no_offer() -> None:
    """0x0001 has no 3.x drive data: the repair could not fix the move."""
    assert _move_panel_name(_with_panel(BG22_2X_CONFIG, 0x0001), V3) is None


def test_the_summary_fits() -> None:
    """The warning names the panel and fits HA's 255-character summary."""
    assert len(_move_summary("x" * 40)) <= 255
    assert "GDEM0154F51H" in _move_summary("GDEM0154F51H")


# --- the offer in the update entity -------------------------------------------

ENTITY = "update.opendisplay_1234_firmware"
UNIFIED = "OpenDisplay/Firmware_Unified"
UNIFIED_LATEST = f"https://api.github.com/repos/{UNIFIED}/releases/latest"
TAG = "3.3.2"
DOWNLOAD = f"https://github.com/{UNIFIED}/releases/download/{TAG}/"
GBL = "opendisplay-bg22-ota.gbl"
IMAGE = bytes.fromhex("eb17a603") + bytes(60)
PANEL = "EP154YR_200x200"


def _manifest(*, move: bool = True, image: bytes = IMAGE) -> dict[str, Any]:
    """Return a Firmware_Unified manifest with a bg22 board; ``move`` adds a ble-ota-from-2x flow."""
    flows: dict[str, Any] = {
        "ble-ota": {"files": [GBL], "protocol": "silabs-apploader"}
    }
    if move:
        flows["ble-ota-from-2x"] = {"files": [GBL], "protocol": "silabs-apploader"}
    return {
        "schema": "opendisplay-release/1",
        "version": TAG,
        "commit": "0" * 40,
        "boards": [
            {
                "board": "bg22",
                "target": "efr32bg22-slc",
                "chip": "efr32bg22",
                "flows": flows,
            }
        ],
        "artefacts": [
            {
                "file": GBL,
                "board": "bg22",
                "type": "ota",
                "size": len(image),
                "sha256": hashlib.sha256(image).hexdigest(),
            }
        ],
    }


@pytest.fixture
def platforms() -> list[Platform]:
    """Only set up the update platform."""
    return [Platform.UPDATE]


@pytest.fixture
def firmware_version() -> FirmwareVersion:
    """Report Firmware_Silabs 2.3.0."""
    return V2


@pytest.fixture
def device_config() -> GlobalConfig:
    """OD1F9BE2's 2.3.0 config: a BG22 whose panel has drive data."""
    return BG22_2X_CONFIG


@pytest.fixture
def panel_name() -> str | None:
    """Return the panel the repair would add drive data for; None when it could not."""
    return PANEL


@pytest.fixture
def manifest() -> dict[str, Any]:
    """Return the latest release's manifest."""
    return _manifest()


@pytest.fixture(autouse=True)
def mock_panel_name(panel_name: str | None) -> Iterator[MagicMock]:
    """Plan the move without loading the panel database."""
    with patch(
        "custom_components.opendisplay.update._move_panel_name",
        return_value=panel_name,
    ) as mock:
        yield mock


@pytest.fixture
def unified_tag() -> str:
    """Return the latest Firmware_Unified tag."""
    return TAG


@pytest.fixture(autouse=True)
def mock_github(
    aioclient_mock: AiohttpClientMocker, manifest: dict[str, Any], unified_tag: str
) -> AiohttpClientMocker:
    """Serve the latest Firmware_Unified and Firmware_Silabs releases and the manifest."""
    aioclient_mock.get(
        UNIFIED_LATEST, json={"tag_name": unified_tag, "body": "3.x notes"}
    )
    aioclient_mock.get(GITHUB_LATEST, json={"tag_name": "v2.3.0", "body": "2.x notes"})
    aioclient_mock.get(DOWNLOAD + "manifest.json", text=json.dumps(manifest))
    aioclient_mock.get(DOWNLOAD + GBL, content=IMAGE)
    return aioclient_mock


@pytest.fixture
def setup_seen(
    hass: HomeAssistant, setup_entry: Callable[[], Awaitable[None]]
) -> Callable[[], Awaitable[None]]:
    """Set up the entry and let one advertisement through."""

    async def _setup() -> None:
        await setup_entry()
        inject_bluetooth_service_info(hass, VALID_SERVICE_INFO)
        await hass.async_block_till_done()

    return _setup


def _requests(aioclient_mock: AiohttpClientMocker, url: str) -> int:
    return sum(str(call[1]) == url for call in aioclient_mock.mock_calls)


async def test_a_2x_display_is_offered_the_release_that_moves_it(
    hass: HomeAssistant, setup_seen: Callable[[], Awaitable[None]]
) -> None:
    """The latest Firmware_Unified release is offered, with the warning above Install."""
    await setup_seen()

    state = hass.states.get(ENTITY)
    assert state.state == "on"
    assert state.attributes[ATTR_INSTALLED_VERSION] == "2.3.0"
    assert state.attributes[ATTR_LATEST_VERSION] == TAG
    assert state.attributes[ATTR_RELEASE_URL].endswith(f"{UNIFIED}/releases/tag/{TAG}")
    assert state.attributes[ATTR_RELEASE_SUMMARY] == _move_summary(PANEL)
    assert state.attributes[ATTR_SUPPORTED_FEATURES] & UpdateEntityFeature.INSTALL


async def test_the_release_notes_start_with_the_warning(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """The release notes repeat the warning before the release's own notes."""
    await setup_seen()
    client = await hass_ws_client(hass)

    await client.send_json(
        {"id": 1, "type": "update/release_notes", "entity_id": ENTITY}
    )
    result: dict[str, Any] = await client.receive_json()

    # From HA 2026.12 the notes come wrapped with messages; before, as a plain string.
    notes = result["result"]
    if isinstance(notes, dict):
        notes = notes["release_notes"]
    assert notes.startswith(_move_summary(PANEL))
    assert notes.endswith("3.x notes")


@pytest.mark.parametrize("panel_name", [None])
async def test_no_offer_without_drive_data_for_the_panel(
    hass: HomeAssistant, setup_seen: Callable[[], Awaitable[None]]
) -> None:
    """A display the repair could not fix keeps following Firmware_Silabs."""
    await setup_seen()

    state = hass.states.get(ENTITY)
    assert state.state == "off"
    assert state.attributes[ATTR_LATEST_VERSION] == "v2.3.0"
    assert state.attributes[ATTR_RELEASE_SUMMARY] is None


@pytest.mark.parametrize("manifest", [_manifest(move=False)])
async def test_no_offer_when_the_release_cannot_move_the_chip(
    hass: HomeAssistant,
    mock_panel_name: MagicMock,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """Without a ble-ota-from-2x flow for the chip there is nothing to install over Bluetooth."""
    await setup_seen()

    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == "v2.3.0"
    mock_panel_name.assert_not_called()


@pytest.mark.parametrize("config_entry_data", [{CONF_ENCRYPTION_KEY: ENCRYPTION_KEY}])
async def test_a_display_with_a_key_is_offered_too(
    hass: HomeAssistant, setup_seen: Callable[[], Awaitable[None]]
) -> None:
    """Firmware 3 takes the 2.x key along; the move reconnects with it (HA then replaces it)."""
    await setup_seen()

    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == TAG


async def test_the_manifest_and_plan_are_loaded_once_per_release(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_panel_name: MagicMock,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """Polling again for the same release reads neither the manifest nor the database again."""
    await setup_seen()
    await async_update_entity(hass, ENTITY)
    await async_update_entity(hass, ENTITY)

    assert _requests(aioclient_mock, DOWNLOAD + "manifest.json") == 1
    assert mock_panel_name.call_count == 1


# --- installing the move ---------------------------------------------------


@pytest.fixture
def mock_update() -> Iterator[AsyncMock]:
    """Patch the library's update(); it reports the move."""
    result = UpdateResult(
        UpdateOutcome.UPDATED,
        "2.3.0",
        TAG,
        f"The display runs {TAG}. It needs drive data for its panel before it draws.",
    )
    with patch(
        "custom_components.opendisplay.update.firmware_update",
        AsyncMock(return_value=result),
    ) as update:
        yield update


async def _install(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        UPDATE_DOMAIN, SERVICE_INSTALL, {ATTR_ENTITY_ID: ENTITY}, blocking=True
    )


async def test_the_move_installs_through_update_and_reloads(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_seen: Callable[[], Awaitable[None]],
    mock_update: AsyncMock,
) -> None:
    """The manifest's move file goes through update(); the reload brings up the repair."""
    await setup_seen()

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _install(hass)

    mock_update.assert_awaited_once()
    assert mock_update.await_args.args[1] == IMAGE
    reload.assert_called_once_with(mock_config_entry.entry_id)
    assert hass.states.get(ENTITY).attributes[ATTR_INSTALLED_VERSION] == TAG


@pytest.mark.parametrize("manifest", [_manifest(image=b"what the release says")])
async def test_a_move_file_that_fails_the_checksum_is_not_sent(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_update: AsyncMock,
) -> None:
    """The downloaded file does not match the manifest: refused, nothing flashed."""
    await setup_seen()

    with pytest.raises(HomeAssistantError) as err:
        await _install(hass)

    assert err.value.translation_key == "firmware_release_unusable"
    mock_update.assert_not_awaited()


async def test_a_move_that_did_not_take_reports_the_librarys_detail(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_update: AsyncMock,
) -> None:
    """A display left in its AppLoader is an error saying what to do; no reload."""
    detail = "The display waits in its AppLoader (advertising as 'OTA'): send the .gbl again."
    mock_update.return_value = UpdateResult(
        UpdateOutcome.WAITING_IN_BOOTLOADER, "2.3.0", None, detail
    )
    await setup_seen()

    with (
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
        pytest.raises(HomeAssistantError) as err,
    ):
        await _install(hass)

    assert err.value.translation_key == "firmware_update_failed"
    assert err.value.translation_placeholders["detail"] == detail
    reload.assert_not_called()
    assert hass.states.get(ENTITY).attributes[ATTR_INSTALLED_VERSION] == "2.3.0"


@pytest.mark.parametrize("unified_tag", ["4.0.0"])
async def test_another_major_is_not_offered_as_a_move(
    hass: HomeAssistant,
    mock_panel_name: MagicMock,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """Only a 3.x release moves a 2.x display; a 4.x one leaves it on its 2.x repo."""
    await setup_seen()

    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == "v2.3.0"
    mock_panel_name.assert_not_called()


async def test_an_interrupted_move_is_finished_in_the_apploader(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_opendisplay_device: MagicMock,
    mock_update: AsyncMock,
) -> None:
    """Pressing Install again after a cut-off move sends the .gbl to the waiting AppLoader."""
    await setup_seen()
    mock_opendisplay_device.__aenter__.side_effect = BLEConnectionError("no app here")

    with (
        patch(
            "custom_components.opendisplay.update.flash_apploader", AsyncMock()
        ) as flash,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await _install(hass)

    mock_update.assert_not_awaited()
    flash.assert_awaited_once()
    assert flash.await_args.args[1] == IMAGE
    reload.assert_called_once()


async def test_a_manifest_that_times_out_is_asked_for_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """A slow release download keeps the entity and its 2.x offer; the next poll tries again."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(UNIFIED_LATEST, json={"tag_name": TAG, "body": "3.x notes"})
    aioclient_mock.get(GITHUB_LATEST, json={"tag_name": "v2.3.0", "body": "2.x notes"})
    aioclient_mock.get(DOWNLOAD + "manifest.json", exc=TimeoutError())
    await setup_seen()

    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == "v2.3.0"

    aioclient_mock.clear_requests()
    aioclient_mock.get(UNIFIED_LATEST, json={"tag_name": TAG, "body": "3.x notes"})
    aioclient_mock.get(DOWNLOAD + "manifest.json", text=json.dumps(_manifest()))
    await async_update_entity(hass, ENTITY)

    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == TAG
