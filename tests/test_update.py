"""Test the OpenDisplay firmware update entity."""

from collections.abc import Awaitable, Callable, Iterator
import time
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.update import (
    ATTR_IN_PROGRESS,
    ATTR_INSTALLED_VERSION,
    ATTR_LATEST_VERSION,
    ATTR_UPDATE_PERCENTAGE,
    DOMAIN as UPDATE_DOMAIN,
    SERVICE_INSTALL,
    UpdateEntityFeature,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_component import async_update_entity
from opendisplay import AuthenticationFailedError, BLEConnectionError
from opendisplay.firmware import UpdateOutcome, UpdateResult
from opendisplay.ota import OTAError
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.bluetooth import inject_bluetooth_service_info
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.opendisplay.const import CONF_GITHUB_TOKEN
from custom_components.opendisplay.update import (
    GITHUB_INTERVAL,
    _format_firmware_version,
)

from . import (
    DEVICE_CONFIG,
    GITHUB_LATEST,
    OTA_REPO,
    VALID_SERVICE_INFO,
    make_ota_device_config,
)

ENTITY = "update.opendisplay_1234_firmware"
LATEST = "v1.9.9"


@pytest.fixture
def platforms() -> list[Platform]:
    """Only set up the update platform."""
    return [Platform.UPDATE]


@pytest.fixture
def device_config():
    """Default to the IC that supports BLE OTA."""
    return make_ota_device_config()


@pytest.fixture(autouse=True)
def mock_github(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Serve a GitHub release so the entity has a latest version."""
    aioclient_mock.get(
        GITHUB_LATEST, json={"tag_name": LATEST, "body": "release notes here"}
    )
    return aioclient_mock


@pytest.fixture
def setup_seen(
    hass: HomeAssistant, setup_entry: Callable[[], Awaitable[None]]
) -> Callable[[], Awaitable[None]]:
    """Set up the entry and let one advertisement through.

    The entity is unavailable, with no attributes, until the tag is seen once.
    """

    async def _setup() -> None:
        await setup_entry()
        inject_bluetooth_service_info(hass, VALID_SERVICE_INFO)
        await hass.async_block_till_done()

    return _setup


# --- version formatting ----------------------------------------------------
#
# Kept as unit tests: this is pure string handling, and the regression it
# guards (issue #62) was a formatting bug, not a wiring one.


@pytest.mark.parametrize(
    ("major", "minor", "expected"),
    [
        (2, 20, "2.20"),
        (2, 2, "2.2"),
        (1, 0, "1.0"),
        (10, 5, "10.5"),
    ],
)
def test_pre_semver_firmware_reports_two_parts(
    major: int, minor: int, expected: str
) -> None:
    """Firmware older than the SemVer switch reports major.minor only.

    The minor byte holds the literal digits from the tag, so a trailing zero is
    significant: 2.20 is a different release from 2.2, and collapsing them made
    a device on 2.20 show a permanent pending update (issue #62).
    """
    assert _format_firmware_version(major, minor) == expected


@pytest.mark.parametrize(
    ("major", "minor", "patch", "expected"),
    [
        (1, 2, 3, "1.2.3"),
        (2, 25, 1, "2.25.1"),
        (1, 2, 0, "1.2.0"),
    ],
)
def test_semver_firmware_reports_three_parts(
    major: int, minor: int, patch: int, expected: str
) -> None:
    """Newer firmware reports SemVer, including an explicit .0 patch.

    Without the patch component a device on a patch release such as 2.25.1
    would never match its tag and would report a pending update forever.
    """
    assert _format_firmware_version(major, minor, patch) == expected


def test_a_missing_patch_falls_back_to_the_two_part_form() -> None:
    """py-opendisplay, or a cached firmware dict, may predate the patch byte."""
    assert _format_firmware_version(1, 2, None) == "1.2"


# --- entity state ----------------------------------------------------------


async def test_installed_and_latest_version(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """The entity reports the device's firmware and the newest GitHub release."""
    await setup_seen()

    state = hass.states.get(ENTITY)
    assert state.attributes[ATTR_INSTALLED_VERSION] == "1.2.3"
    assert state.attributes[ATTR_LATEST_VERSION] == LATEST
    assert state.attributes["release_url"] == (
        f"https://github.com/{OTA_REPO}/releases/tag/{LATEST}"
    )


async def test_install_is_offered_for_an_ota_capable_ic(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """An EFR32BG22 supports being flashed over BLE."""
    await setup_seen()

    features = hass.states.get(ENTITY).attributes[ATTR_SUPPORTED_FEATURES]
    assert features & UpdateEntityFeature.INSTALL
    assert features & UpdateEntityFeature.PROGRESS


@pytest.mark.parametrize("device_config", [DEVICE_CONFIG])
async def test_install_is_not_offered_for_other_ics(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """An IC with no OTA support still shows release notes, but cannot install."""
    await setup_seen()

    features = hass.states.get(ENTITY).attributes[ATTR_SUPPORTED_FEATURES]
    assert not features & UpdateEntityFeature.INSTALL
    assert features & UpdateEntityFeature.RELEASE_NOTES


async def test_a_rate_limited_github_leaves_the_version_unchanged(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """GitHub rate limits are routine and must not break the entity."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(GITHUB_LATEST, status=403)

    await setup_seen()

    state = hass.states.get(ENTITY)
    assert state.attributes[ATTR_INSTALLED_VERSION] == "1.2.3"
    assert state.attributes[ATTR_LATEST_VERSION] is None


async def test_github_requests_are_anonymous_without_a_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """Without a token configured, nothing changes: no Authorization header."""
    await setup_seen()

    _, url, _, headers = aioclient_mock.mock_calls[-1]
    assert str(url) == GITHUB_LATEST
    assert "Authorization" not in headers


@pytest.mark.parametrize("config_entry_options", [{CONF_GITHUB_TOKEN: "ghp_test"}])
async def test_github_requests_use_the_configured_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """A token in the options authenticates the API call (5,000/h, not 60/h)."""
    await setup_seen()

    _, url, _, headers = aioclient_mock.mock_calls[-1]
    assert str(url) == GITHUB_LATEST
    assert headers["Authorization"] == "Bearer ghp_test"
    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == LATEST


async def test_github_responses_are_shared_between_scans(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_seen: Callable[[], Awaitable[None]],
) -> None:
    """Devices on the same firmware repo share one request per cache window."""
    await setup_seen()
    calls = aioclient_mock.call_count

    await async_update_entity(hass, ENTITY)

    assert aioclient_mock.call_count == calls


async def test_the_latest_release_is_fetched_again_every_interval(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    setup_seen: Callable[[], Awaitable[None]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A release published after setup shows up within GITHUB_INTERVAL."""
    await setup_seen()
    aioclient_mock.clear_requests()
    aioclient_mock.get(GITHUB_LATEST, json={"tag_name": "v2.0.0", "body": "newer"})

    freezer.tick(GITHUB_INTERVAL)
    async_fire_time_changed(hass)
    inject_bluetooth_service_info(hass, VALID_SERVICE_INFO)  # still around
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY).attributes[ATTR_LATEST_VERSION] == "v2.0.0"


# --- install ---------------------------------------------------------------


@pytest.fixture
def mock_ota() -> Iterator[MagicMock]:
    """Patch the library's update() and flash_apploader(), and the asset download.

    ``update`` reports the new version; ``flash`` stands for a display already in
    its AppLoader.
    """
    result = UpdateResult(UpdateOutcome.UPDATED, "1.2.3", LATEST, "updated")
    with (
        patch(
            "custom_components.opendisplay.update.firmware_update",
            AsyncMock(return_value=result),
        ) as update,
        patch(
            "custom_components.opendisplay.update.flash_apploader", AsyncMock()
        ) as flash,
        patch(
            "custom_components.opendisplay.update.OpenDisplayFirmwareUpdateEntity._download_asset",
            AsyncMock(return_value=b"firmware"),
        ),
    ):
        yield MagicMock(update=update, flash=flash)


async def _install(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        UPDATE_DOMAIN, SERVICE_INSTALL, {ATTR_ENTITY_ID: ENTITY}, blocking=True
    )


async def test_install_flashes_and_records_the_new_version(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_ota: MagicMock,
) -> None:
    """The image goes through the library's update(); the entry reloads to read it back."""
    await setup_seen()

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _install(hass)

    reload.assert_called_once()
    mock_ota.update.assert_awaited_once()
    assert mock_ota.update.await_args.args[1] == b"firmware"
    mock_ota.flash.assert_not_awaited()
    state = hass.states.get(ENTITY)
    assert state.attributes[ATTR_INSTALLED_VERSION] == LATEST
    assert state.attributes[ATTR_IN_PROGRESS] is False


async def test_the_poll_after_an_install_survives_the_reload(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_opendisplay_device: MagicMock,
    mock_ota: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HA refreshes the entity after the install, while the reload it scheduled runs.

    Between the unload and the end of the new setup the entry has no runtime_data. On
    hardware the refresh lands in that window even when the setup succeeds; a setup that
    cannot reach the booting display holds the window open, so the test does not race.
    """
    await setup_seen()
    mock_opendisplay_device.__aenter__.side_effect = BLEConnectionError("booting")

    await _install(hass)
    await hass.async_block_till_done()

    assert f"Update for {ENTITY} fails" not in caplog.text


async def test_install_reports_progress(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_ota: MagicMock,
) -> None:
    """A progress callback mid-flash is visible in the entity state."""
    mid_flash = {}

    async def _update(device, image, *, on_progress, find_device):
        on_progress(42, 100)
        await hass.async_block_till_done()
        mid_flash.update(hass.states.get(ENTITY).attributes)
        return UpdateResult(UpdateOutcome.UPDATED, "1.2.3", LATEST, "updated")

    mock_ota.update.side_effect = _update
    await setup_seen()

    await _install(hass)

    assert mid_flash[ATTR_IN_PROGRESS] is True
    assert mid_flash[ATTR_UPDATE_PERCENTAGE] == 42


async def test_an_update_that_did_not_take_reports_the_librarys_detail(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_ota: MagicMock,
) -> None:
    """A display left in its AppLoader is an error saying what to do next."""
    detail = "The display waits in its AppLoader (advertising as 'OTA'): send the .gbl again."
    mock_ota.update.return_value = UpdateResult(
        UpdateOutcome.WAITING_IN_BOOTLOADER, "1.2.3", None, detail
    )
    await setup_seen()

    with pytest.raises(HomeAssistantError) as err:
        await _install(hass)

    assert err.value.translation_key == "firmware_update_failed"
    assert err.value.translation_placeholders["detail"] == detail
    assert hass.states.get(ENTITY).attributes[ATTR_IN_PROGRESS] is False


@pytest.mark.parametrize(
    "error", [OTAError("flash failed"), BLEConnectionError("link dropped")]
)
async def test_install_failures_surface_as_errors(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_ota: MagicMock,
    error: Exception,
) -> None:
    """A failed flash is reported rather than silently leaving progress stuck."""
    mock_ota.update.side_effect = error
    await setup_seen()

    with pytest.raises(HomeAssistantError) as err:
        await _install(hass)

    assert err.value.translation_key == "firmware_update_failed"
    assert err.value.translation_placeholders["detail"] == str(error)
    # Progress is always cleared, so a retry is possible.
    assert hass.states.get(ENTITY).attributes[ATTR_IN_PROGRESS] is False


async def test_a_display_already_in_its_apploader_is_flashed_directly(
    hass: HomeAssistant,
    setup_seen: Callable[[], Awaitable[None]],
    mock_opendisplay_device: MagicMock,
    mock_ota: MagicMock,
) -> None:
    """No app to connect to (an interrupted OTA): the .gbl goes straight to the AppLoader."""
    await setup_seen()
    mock_opendisplay_device.__aenter__.side_effect = BLEConnectionError("no app here")

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _install(hass)

    mock_ota.update.assert_not_awaited()
    mock_ota.flash.assert_awaited_once()
    assert mock_ota.flash.await_args.args[1] == b"firmware"
    reload.assert_called_once()
    assert hass.states.get(ENTITY).attributes[ATTR_INSTALLED_VERSION] == LATEST


async def test_install_auth_failure_starts_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_seen: Callable[[], Awaitable[None]],
    mock_opendisplay_device: MagicMock,
    mock_ota: MagicMock,
) -> None:
    """A key rejected when connecting for the update starts reauth."""
    await setup_seen()
    mock_opendisplay_device.__aenter__.side_effect = AuthenticationFailedError(
        "bad key"
    )

    with pytest.raises(HomeAssistantError) as err:
        await _install(hass)

    assert err.value.translation_key == "authentication_error"
    flows = hass.config_entries.flow.async_progress_by_handler("opendisplay")
    assert [f for f in flows if f["context"]["source"] == "reauth"]


@pytest.mark.parametrize("device_config", [make_ota_device_config(sleepy=True)])
async def test_install_refused_while_the_device_sleeps(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_seen: Callable[[], Awaitable[None]],
    mock_ota: MagicMock,
) -> None:
    """A deep-sleeping tag is refused rather than stranded mid-flash.

    A sleepy tag stays available far longer than it stays awake, so the gate is
    reached with an advertisement that has merely gone stale.
    """
    await setup_seen()
    runtime = mock_config_entry.runtime_data
    # Seen well over a wake window ago: still available, but back asleep.
    runtime.coordinator.data.last_seen = time.monotonic() - 3600

    with pytest.raises(HomeAssistantError) as err:
        await _install(hass)

    assert err.value.translation_key == "device_sleeping_ota"
    mock_ota.update.assert_not_awaited()
