"""Test the move of a 2.x nRF52840 display to firmware 3 over USB (Firmware_Unified usb-install)."""

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
import hashlib
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.update import (
    ATTR_INSTALLED_VERSION,
    ATTR_LATEST_VERSION,
    ATTR_RELEASE_SUMMARY,
    UpdateEntityFeature,
)
from homeassistant.components.usb import USBDevice
from homeassistant.const import ATTR_SUPPORTED_FEATURES, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from opendisplay import GlobalConfig
from opendisplay.firmware import UsbInstallError
from opendisplay.models.enums import ICType
from opendisplay.models.firmware import FirmwareVersion, firmware_release_repo
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.bluetooth import inject_bluetooth_service_info
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.opendisplay.update import _move_summary_usb

from . import DEVICE_CONFIG, UPDATE_ENTITY, install_update, make_service_info

V2 = FirmwareVersion(major=2, minor=27, patch=1, sha="b21bd1f")
NRF52840_CONFIG: GlobalConfig = replace(
    DEVICE_CONFIG, system=replace(DEVICE_CONFIG.system, ic_type=ICType.NRF52840)
)
NAME = "OD216205"
SERIAL = "EE2162053AAD4FCE"
PORT = "/dev/ttyACM0"
UNIFIED = "OpenDisplay/Firmware_Unified"
UNIFIED_LATEST = f"https://api.github.com/repos/{UNIFIED}/releases/latest"
LEGACY_LATEST = (
    f"https://api.github.com/repos/{firmware_release_repo(ICType.NRF52840)}"
    "/releases/latest"
)
TAG = "3.4.0"
DOWNLOAD = f"https://github.com/{UNIFIED}/releases/download/{TAG}/"
PACKAGES = {
    "opendisplay-xiao_nrf52840-usb-1-sd-erase.zip": b"sd-erase package",
    "opendisplay-xiao_nrf52840-usb-2-install.zip": b"install package" * 4,
}
PANEL = "EP73_SPECTRA_800x480"


def _manifest() -> dict[str, Any]:
    """Return a Firmware_Unified manifest whose nRF52840 board moves only over USB."""
    return {
        "schema": "opendisplay-release/1",
        "version": TAG,
        "commit": "0" * 40,
        "boards": [
            {
                "board": "xiao_nrf52840",
                "target": "nordic-zephyr",
                "chip": "nrf52840",
                "flows": {
                    "ble-ota": {
                        "files": ["opendisplay-xiao_nrf52840-ota.bin"],
                        "protocol": "mcumgr-smp",
                    },
                    "usb-install": {
                        "files": list(PACKAGES),
                        "protocol": "adafruit-serial-dfu",
                        "erases_config": True,
                    },
                },
            }
        ],
        "artefacts": [
            {
                "file": name,
                "board": "xiao_nrf52840",
                "type": "nrfutil-dfu-zip",
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            for name, data in PACKAGES.items()
        ],
    }


def _port(serial: str = SERIAL, device: str = PORT) -> USBDevice:
    return USBDevice(
        device=device,
        vid="2886",
        pid="8045",
        serial_number=serial,
        manufacturer="Seeed",
        description="XIAO nRF52840 Sense",
    )


@pytest.fixture
def platforms() -> list[Platform]:
    """Only set up the update platform."""
    return [Platform.UPDATE]


@pytest.fixture
def firmware_version() -> FirmwareVersion:
    """Report OpenDisplay 2.27.1."""
    return V2


@pytest.fixture
def device_config() -> GlobalConfig:
    """Return a 2.x nRF52840 display's config."""
    return NRF52840_CONFIG


@pytest.fixture
def advertised_name() -> str:
    """Return the name the display advertises (2.x: OD + its chip id)."""
    return NAME


@pytest.fixture(autouse=True)
def mock_panel_name() -> Iterator[MagicMock]:
    """Plan the move without loading the panel database."""
    with patch(
        "custom_components.opendisplay.update._move_panel_name", return_value=PANEL
    ) as mock:
        yield mock


@pytest.fixture
def ports() -> list[USBDevice]:
    """Return the serial ports Home Assistant sees at setup."""
    return []


@pytest.fixture(autouse=True)
def mock_scan(ports: list[USBDevice]) -> Iterator[AsyncMock]:
    """Serve Home Assistant's serial port scan."""
    with patch(
        "custom_components.opendisplay.usb_move.async_scan_serial_ports",
        AsyncMock(return_value=ports),
    ) as scan:
        yield scan


@pytest.fixture(autouse=True)
def port_events() -> Iterator[list[Callable[[set[USBDevice], set[USBDevice]], None]]]:
    """Capture the port event callback the update entity registers."""
    callbacks: list[Callable[[set[USBDevice], set[USBDevice]], None]] = []

    def register(hass: HomeAssistant, callback: Any) -> Callable[[], None]:
        callbacks.append(callback)
        return lambda: callbacks.remove(callback)

    with patch(
        "custom_components.opendisplay.update.async_register_port_event_callback",
        side_effect=register,
    ):
        yield callbacks


@pytest.fixture(autouse=True)
def mock_github(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Serve the latest Firmware_Unified and 2.x releases, the manifest and the packages."""
    aioclient_mock.get(UNIFIED_LATEST, json={"tag_name": TAG, "body": "3.x notes"})
    aioclient_mock.get(LEGACY_LATEST, json={"tag_name": "2.27.1", "body": "2.x notes"})
    aioclient_mock.get(DOWNLOAD + "manifest.json", text=json.dumps(_manifest()))
    for name, data in PACKAGES.items():
        aioclient_mock.get(DOWNLOAD + name, content=data)
    return aioclient_mock


@pytest.fixture
def setup_named(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
    advertised_name: str,
) -> Callable[[], Awaitable[None]]:
    """Set up the entry; the display is seen advertising under ``advertised_name``."""

    async def _setup() -> None:
        inject_bluetooth_service_info(hass, make_service_info(name=advertised_name))
        await setup_entry()
        inject_bluetooth_service_info(hass, make_service_info(name=advertised_name))
        await hass.async_block_till_done()

    return _setup


@pytest.fixture
def mock_install() -> Iterator[AsyncMock]:
    """Patch py-opendisplay's install_over_usb; it reports progress and returns the new port."""

    async def install(
        ports: Any, *, port: str, packages: list[bytes], **kw: Any
    ) -> str:
        kw["on_progress"](42.0)
        return port

    with patch(
        "custom_components.opendisplay.update.install_over_usb",
        AsyncMock(side_effect=install),
    ) as mock:
        yield mock


def _features(hass: HomeAssistant) -> int:
    return hass.states.get(UPDATE_ENTITY).attributes[ATTR_SUPPORTED_FEATURES]


async def test_unplugged_the_move_is_shown_without_install(
    hass: HomeAssistant, setup_named: Callable[[], Awaitable[None]]
) -> None:
    """The 3.x release is offered with the USB summary; Install waits for the cable."""
    await setup_named()

    state = hass.states.get(UPDATE_ENTITY)
    assert state.attributes[ATTR_LATEST_VERSION] == TAG
    assert state.attributes[ATTR_RELEASE_SUMMARY] == _move_summary_usb(PANEL)
    assert not _features(hass) & UpdateEntityFeature.INSTALL


@pytest.mark.parametrize("ports", [[_port()]])
async def test_plugged_in_at_setup_the_move_can_be_installed(
    hass: HomeAssistant, setup_named: Callable[[], Awaitable[None]]
) -> None:
    """The display's port is already there: Install is offered."""
    await setup_named()

    assert _features(hass) & UpdateEntityFeature.INSTALL


async def test_plugging_in_offers_install_and_unplugging_takes_it_back(
    hass: HomeAssistant,
    setup_named: Callable[[], Awaitable[None]],
    port_events: list[Callable[[set[USBDevice], set[USBDevice]], None]],
) -> None:
    """A port event for the display's port switches Install on and off."""
    await setup_named()
    other = _port(serial="0011223344556677", device="/dev/ttyUSB0")

    for callback in port_events:
        callback({other, _port()}, set())
    assert _features(hass) & UpdateEntityFeature.INSTALL

    for callback in port_events:
        callback(set(), {_port()})
    assert not _features(hass) & UpdateEntityFeature.INSTALL


@pytest.mark.parametrize("advertised_name", ["OpenDisplay"])
async def test_without_a_chip_id_there_is_no_usb_move(
    hass: HomeAssistant, setup_named: Callable[[], Awaitable[None]]
) -> None:
    """A name without the chip id gives no way to find the port: the 2.x releases stay."""
    await setup_named()

    assert hass.states.get(UPDATE_ENTITY).attributes[ATTR_LATEST_VERSION] == "2.27.1"


@pytest.mark.parametrize("ports", [[_port()]])
async def test_the_move_installs_over_usb_and_reloads(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_named: Callable[[], Awaitable[None]],
    mock_install: AsyncMock,
) -> None:
    """Both packages go to install_over_usb on the display's port; the entry reloads."""
    await setup_named()

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await install_update(hass)

    mock_install.assert_awaited_once()
    assert mock_install.await_args.kwargs["port"] == PORT
    assert mock_install.await_args.kwargs["packages"] == list(PACKAGES.values())
    reload.assert_called_once_with(mock_config_entry.entry_id)
    assert hass.states.get(UPDATE_ENTITY).attributes[ATTR_INSTALLED_VERSION] == TAG


@pytest.mark.parametrize("ports", [[_port()]])
async def test_the_move_needs_the_cable_still_in(
    hass: HomeAssistant,
    setup_named: Callable[[], Awaitable[None]],
    mock_scan: AsyncMock,
    mock_install: AsyncMock,
) -> None:
    """Unplugged after the offer: the install looks again and refuses, naming the cable."""
    await setup_named()
    mock_scan.return_value = []

    with pytest.raises(HomeAssistantError) as err:
        await install_update(hass)

    assert err.value.translation_key == "usb_not_connected"
    mock_install.assert_not_awaited()


@pytest.mark.parametrize("ports", [[_port()]])
async def test_a_failed_move_reports_the_librarys_detail(
    hass: HomeAssistant,
    setup_named: Callable[[], Awaitable[None]],
    mock_install: AsyncMock,
) -> None:
    """install_over_usb's error becomes firmware_update_failed with its message."""
    await setup_named()
    mock_install.side_effect = UsbInstallError(
        "Timed out after 90 s waiting for the bootloader"
    )

    with (
        patch.object(hass.config_entries, "async_schedule_reload"),
        pytest.raises(HomeAssistantError) as err,
    ):
        await install_update(hass)

    assert err.value.translation_key == "firmware_update_failed"
    assert "bootloader" in err.value.translation_placeholders["detail"]


def test_the_usb_summary_fits() -> None:
    """The summary names the panel and fits HA's 255-character limit."""
    assert len(_move_summary_usb("x" * 40)) <= 255
    assert "EP73" in _move_summary_usb("EP73")
