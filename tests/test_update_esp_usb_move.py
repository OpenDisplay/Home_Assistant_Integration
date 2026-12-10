"""Test the move of a 2.x ESP32 display to firmware 3 over USB, started from a repair."""

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
import hashlib
import json
import struct
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
from homeassistant.components.update import (
    ATTR_IN_PROGRESS,
    ATTR_INSTALLED_VERSION,
    ATTR_LATEST_VERSION,
    ATTR_RELEASE_SUMMARY,
    UpdateEntityFeature,
)
from homeassistant.components.usb import SerialDevice, SerialPortConsumer, USBDevice
from homeassistant.const import ATTR_SUPPORTED_FEATURES, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from opendisplay import GlobalConfig
from opendisplay.firmware import UsbInstallError
from opendisplay.firmware.install_config import FACTORY_CONFIG_MAGIC
from opendisplay.models.enums import ICType
from opendisplay.models.firmware import FirmwareVersion, firmware_release_repo
from opendisplay.setup.configure import strip_secrets
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.bluetooth import inject_bluetooth_service_info
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.opendisplay.const import (
    CONF_ENCRYPTION_KEY,
    CONF_RESTORE_SETTINGS,
    DOMAIN,
)
from custom_components.opendisplay.update import _esp_move_summary, _move_panel_name

from . import DEVICE_CONFIG, ENCRYPTION_KEY, UPDATE_ENTITY, make_service_info

V2 = FirmwareVersion(major=2, minor=27, patch=1, sha="b21bd1f")
S3_CONFIG: GlobalConfig = replace(
    DEVICE_CONFIG, system=replace(DEVICE_CONFIG.system, ic_type=ICType.ESP32_S3)
)
NAME = "OD4064C9"
CHIP = "4064C9"
PANEL = "EP73_SPECTRA_800x480"
UNIFIED = "OpenDisplay/Firmware_Unified"
UNIFIED_LATEST = f"https://api.github.com/repos/{UNIFIED}/releases/latest"
LEGACY_LATEST = (
    f"https://api.github.com/repos/{firmware_release_repo(ICType.ESP32_S3)}"
    "/releases/latest"
)
TAG = "3.4.0"
DOWNLOAD = f"https://github.com/{UNIFIED}/releases/download/{TAG}/"

# (board, chip, legacy name, merged image, install-time config area)
BOARDS = [
    ("s3-n16r8", "esp32s3", "esp32-s3-N16R8", b"n16 image", 0xFEE000),
    ("s3-n32r8-extuart", "esp32s3", "esp32-s3-N32R8-extuart", b"n32 image", 0x1FEE000),
    ("c3-n4", "esp32c3", "esp32-c3-N4", b"c3 image", 0x3EE000),
]
N16 = "s3-n16r8"
N32 = "s3-n32r8-extuart"
AREA_SIZE = 8192
BRIDGE = "/dev/ttyUSB0"


def _merged(board: str) -> str:
    return f"opendisplay-{board}-merged.bin"


def _manifest() -> dict[str, Any]:
    """Return a Firmware_Unified manifest with ESP32 boards installed by the website flasher."""
    return {
        "schema": "opendisplay-release/1",
        "version": TAG,
        "commit": "0" * 40,
        "boards": [
            {
                "board": board,
                "target": "esp32-idf",
                "chip": chip,
                "legacy_names": [legacy],
                "flows": {
                    "usb-install": {
                        "files": [_merged(board)],
                        "protocol": None,
                        "erases_config": True,
                        "factory_config": {"offset": area, "size": AREA_SIZE},
                    }
                },
            }
            for board, chip, legacy, _, area in BOARDS
        ],
        "artefacts": [
            {
                "file": _merged(board),
                "board": board,
                "type": "merged",
                "offset": 0,
                "size": len(image),
                "sha256": hashlib.sha256(image).hexdigest(),
            }
            for board, _, _, image, _ in BOARDS
        ],
    }


def _bridge(device: str = BRIDGE) -> USBDevice:
    return USBDevice(
        device=device,
        vid="1A86",
        pid="7523",
        serial_number=None,
        manufacturer="QinHeng",
        description="USB Serial",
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
    """Return a 2.x ESP32-S3 display's config."""
    return S3_CONFIG


@pytest.fixture(autouse=True)
def mock_panel_name() -> Iterator[MagicMock]:
    """Plan the move without loading the panel database."""
    with patch(
        "custom_components.opendisplay.update._move_panel_name", return_value=PANEL
    ) as mock:
        yield mock


@pytest.fixture
def ports() -> list[USBDevice]:
    """Return the serial ports Home Assistant sees."""
    return [_bridge()]


@pytest.fixture
def consumers() -> dict[str, list[SerialPortConsumer]]:
    """Return the integrations and apps that use each port."""
    return {}


@pytest.fixture(autouse=True)
def mock_scan(
    ports: list[USBDevice], consumers: dict[str, list[SerialPortConsumer]]
) -> Iterator[None]:
    """Serve Home Assistant's serial port scan, to the update entity and the repair flow."""
    scan = AsyncMock(return_value=ports)
    with (
        patch("custom_components.opendisplay.usb_move.async_scan_serial_ports", scan),
        patch("custom_components.opendisplay.repairs.async_scan_serial_ports", scan),
        patch(
            "custom_components.opendisplay.repairs.async_get_serial_port_consumers",
            AsyncMock(return_value=consumers),
        ),
        patch(
            "custom_components.opendisplay.update.async_register_port_event_callback",
            return_value=lambda: None,
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def mock_github(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Serve the latest Firmware_Unified and 2.x releases, the manifest and the images."""
    aioclient_mock.get(UNIFIED_LATEST, json={"tag_name": TAG, "body": "3.x notes"})
    aioclient_mock.get(LEGACY_LATEST, json={"tag_name": "2.27.1", "body": "2.x notes"})
    aioclient_mock.get(DOWNLOAD + "manifest.json", text=json.dumps(_manifest()))
    for board, _, _, image, _ in BOARDS:
        aioclient_mock.get(DOWNLOAD + _merged(board), content=image)
    return aioclient_mock


@pytest.fixture
def install_config() -> GlobalConfig | None:
    """Return what _install_config plans to install; None when it needs the user."""
    return strip_secrets(S3_CONFIG)


@pytest.fixture(autouse=True)
def mock_install_config(install_config: GlobalConfig | None) -> Iterator[MagicMock]:
    """Plan the installed config without loading the panel database."""
    with patch(
        "custom_components.opendisplay.update._install_config",
        return_value=install_config,
    ) as mock:
        yield mock


@pytest.fixture
def mock_install() -> Iterator[AsyncMock]:
    """Patch py-opendisplay's install_esp_over_usb; it reports progress."""

    async def install(ports: Any, **kw: Any) -> None:
        kw["on_progress"](42.0)

    with patch(
        "custom_components.opendisplay.update.install_esp_over_usb",
        AsyncMock(side_effect=install),
    ) as mock:
        yield mock


@pytest.fixture
async def setup_esp(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """Set up the entry for a display seen advertising as OD4064C9, and repairs."""
    inject_bluetooth_service_info(hass, make_service_info(name=NAME))
    await setup_entry()
    inject_bluetooth_service_info(hass, make_service_info(name=NAME))
    await hass.async_block_till_done()
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})


def _issue_id(entry: MockConfigEntry) -> str:
    return f"esp_usb_move_{entry.entry_id}"


async def _move(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    entry: MockConfigEntry,
    board: str = N16,
    port: str = BRIDGE,
) -> dict[str, Any]:
    """Run the repair flow with ``board`` and ``port``; return its last result."""
    client = await hass_client()
    flow = await start_repair_fix_flow(client, DOMAIN, _issue_id(entry))
    assert flow["step_id"] == "init"
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await process_repair_fix_flow(
            client, flow["flow_id"], json={"board": board, "port": port}
        )
        await hass.async_block_till_done()
    return result


async def test_the_move_is_offered_as_a_repair(
    hass: HomeAssistant,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
    mock_panel_name: MagicMock,
) -> None:
    """The update shows firmware 3 without Install; the repair starts the move."""
    state = hass.states.get(UPDATE_ENTITY)
    assert state.attributes[ATTR_INSTALLED_VERSION] == "2.27.1"
    assert state.attributes[ATTR_LATEST_VERSION] == TAG
    assert state.attributes[ATTR_RELEASE_SUMMARY] == _esp_move_summary(PANEL)
    assert not state.attributes[ATTR_SUPPORTED_FEATURES] & UpdateEntityFeature.INSTALL

    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(mock_config_entry))
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "esp_usb_move"
    assert mock_panel_name.call_args.kwargs == {"drive_data_kept": True}


def test_the_esp_summary_fits() -> None:
    """HA caps the release summary at 255 characters."""
    assert len(_esp_move_summary("x" * 40)) <= 255


async def test_the_flow_offers_only_the_chips_boards(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An ESP32-S3 is offered the S3 boards, each named with its 2.x build too."""
    client = await hass_client()
    flow = await start_repair_fix_flow(client, DOMAIN, _issue_id(mock_config_entry))

    schema = {field["name"]: field for field in flow["data_schema"]}
    boards = schema["board"]["selector"]["select"]["options"]
    assert [option["value"] for option in boards] == [N16, N32]
    assert "esp32-s3-N16R8" in boards[0]["label"]
    port_options = schema["port"]["selector"]["select"]["options"]
    assert [option["value"] for option in port_options] == [BRIDGE]


async def test_the_move_writes_the_chosen_board(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    mock_install: AsyncMock,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The board's merged image goes to the chosen port, checked against the chip id."""
    result = await _move(hass, hass_client, mock_config_entry, N16)

    assert result["type"] == "abort"
    assert result["reason"] == "move_started"
    kwargs = mock_install.await_args.kwargs
    assert kwargs["port"] == BRIDGE
    assert kwargs["chip_id"] == CHIP
    assert kwargs["writes"][0] == (0, b"n16 image")
    assert hass.states.get(UPDATE_ENTITY).attributes[ATTR_INSTALLED_VERSION] == TAG
    # If the settings did not go along, the next setup writes them back.
    assert mock_config_entry.data[CONF_RESTORE_SETTINGS] is True
    # Until the reload finds firmware 3, which removes it.
    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(mock_config_entry))
    assert issue.translation_key == "esp_usb_move"


async def test_the_entity_shows_the_move_in_progress(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
) -> None:
    """While the image is written the update entity is in progress."""
    seen: list[Any] = []

    async def install(ports: Any, **kw: Any) -> None:
        kw["on_progress"](42.0)
        seen.append(hass.states.get(UPDATE_ENTITY).attributes[ATTR_IN_PROGRESS])

    with patch(
        "custom_components.opendisplay.update.install_esp_over_usb",
        AsyncMock(side_effect=install),
    ):
        await _move(hass, hass_client, mock_config_entry)

    assert seen == [True]
    assert hass.states.get(UPDATE_ENTITY).attributes[ATTR_IN_PROGRESS] is False


def _record(writes: list[tuple[int, bytes]]) -> tuple[int, bytes] | None:
    return next(
        (
            (offset, data)
            for offset, data in writes[1:]
            if struct.unpack("<I", data[:4])[0] == FACTORY_CONFIG_MAGIC
        ),
        None,
    )


async def test_the_config_goes_along(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    mock_install: AsyncMock,
) -> None:
    """Below 16 MB the install-time config record is written into its area."""
    await _move(hass, hass_client, mock_config_entry, N16)

    record = _record(mock_install.await_args.kwargs["writes"])
    assert record is not None
    assert record[0] == 0xFEE000


async def test_above_16_mb_the_config_stays_out(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    mock_install: AsyncMock,
) -> None:
    """The ROM loader cannot write above 16 MB: the firmware goes alone."""
    await _move(hass, hass_client, mock_config_entry, N32)

    assert mock_install.await_args.kwargs["writes"] == [(0, b"n32 image")]


@pytest.mark.parametrize("config_entry_data", [{CONF_ENCRYPTION_KEY: ENCRYPTION_KEY}])
async def test_a_display_with_a_key_moves_without_its_config(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    mock_install: AsyncMock,
) -> None:
    """It would come back unclaimed, with a key Home Assistant still holds."""
    await _move(hass, hass_client, mock_config_entry, N16)

    assert mock_install.await_args.kwargs["writes"] == [(0, b"n16 image")]
    # Nor written back after it: the key has to be set up again first.
    assert CONF_RESTORE_SETTINGS not in mock_config_entry.data


@pytest.mark.parametrize("install_config", [None])
async def test_a_config_that_needs_the_user_stays_out(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    mock_install: AsyncMock,
) -> None:
    """Blocked or untested drive data: the firmware goes alone."""
    await _move(hass, hass_client, mock_config_entry, N16)

    assert mock_install.await_args.kwargs["writes"] == [(0, b"n16 image")]


async def test_a_failed_move_brings_the_repair_back(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The repair returns with the reason, so the move can be tried again."""
    with patch(
        "custom_components.opendisplay.update.install_esp_over_usb",
        AsyncMock(
            side_effect=UsbInstallError("the chip is OD000001's, not OD4064C9's")
        ),
    ):
        await _move(hass, hass_client, mock_config_entry)

    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(mock_config_entry))
    assert issue is not None
    assert issue.translation_key == "esp_usb_move_failed"
    assert "OD000001" in issue.translation_placeholders["error"]
    state = hass.states.get(UPDATE_ENTITY)
    assert state.attributes[ATTR_INSTALLED_VERSION] == "2.27.1"
    assert state.attributes[ATTR_IN_PROGRESS] is False
    assert CONF_RESTORE_SETTINGS not in mock_config_entry.data

    # The failed move reloads the entry; the reason stays.
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    issue = issue_registry.async_get_issue(DOMAIN, _issue_id(mock_config_entry))
    assert issue.translation_key == "esp_usb_move_failed"


@pytest.mark.parametrize(
    "ports",
    [
        [
            SerialDevice(
                device="/dev/ttyS0",
                serial_number=None,
                manufacturer=None,
                description="ttyS0",
            ),
            _bridge(),
        ]
    ],
)
async def test_only_usb_ports_are_offered(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A display is plugged in by USB, on the host or a proxy: no built-in UART."""
    client = await hass_client()
    flow = await start_repair_fix_flow(client, DOMAIN, _issue_id(mock_config_entry))

    schema = {field["name"]: field for field in flow["data_schema"]}
    port_options = schema["port"]["selector"]["select"]["options"]
    assert [option["value"] for option in port_options] == [BRIDGE]


ZIGBEE = "/dev/ttyUSB1"


@pytest.mark.parametrize("ports", [[_bridge(), _bridge(ZIGBEE)]])
@pytest.mark.parametrize(
    "consumers",
    [
        {
            ZIGBEE: [
                SerialPortConsumer(
                    kind="config_entry",
                    title="Zigbee",
                    active=True,
                    domain="zha",
                    config_entry_id="zha-entry",
                )
            ]
        }
    ],
)
async def test_a_port_in_use_is_not_offered(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The move resets the chip on the port: never a stick ZHA or Z-Wave uses."""
    client = await hass_client()
    flow = await start_repair_fix_flow(client, DOMAIN, _issue_id(mock_config_entry))

    schema = {field["name"]: field for field in flow["data_schema"]}
    port_options = schema["port"]["selector"]["select"]["options"]
    assert [option["value"] for option in port_options] == [BRIDGE]


@pytest.mark.parametrize("ports", [[]])
async def test_without_a_port_the_flow_waits_for_one(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_esp: None,
    mock_config_entry: MockConfigEntry,
    mock_install: AsyncMock,
) -> None:
    """No serial port: the form says to plug the display in, and nothing is written."""
    client = await hass_client()
    flow = await start_repair_fix_flow(client, DOMAIN, _issue_id(mock_config_entry))
    assert flow["errors"] == {"base": "no_usb_port"}

    flow = await process_repair_fix_flow(client, flow["flow_id"], json={"board": N16})

    assert flow["type"] == "form"
    assert flow["errors"] == {"base": "no_usb_port"}
    mock_install.assert_not_called()


@pytest.mark.parametrize(
    "firmware_version", [FirmwareVersion(major=3, minor=4, patch=0, sha="")]
)
@pytest.mark.parametrize("release_board", [N16])
async def test_on_firmware_3_the_repair_is_gone(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """After the move the display runs firmware 3: the repair has nothing left to do."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(mock_config_entry),
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="esp_usb_move",
        translation_placeholders={"name": NAME},
        data={"entry_id": mock_config_entry.entry_id},
    )

    await setup_entry()

    assert issue_registry.async_get_issue(DOMAIN, _issue_id(mock_config_entry)) is None


def _plan(**fields: Any) -> MagicMock:
    plan = MagicMock(
        needed=False, blocked=False, entry=None, panel_ic_type=0x0023, target_class=1
    )
    for name, value in fields.items():
        setattr(plan, name, value)
    return plan


def _database(name: str = "Spectra 800x480") -> MagicMock:
    entry = MagicMock()
    entry.name = name
    database = MagicMock()
    database.entry_for.return_value = entry
    return database


@pytest.mark.parametrize(
    ("plan", "drive_data_kept", "expected"),
    [
        (_plan(), True, "Spectra 800x480"),
        (_plan(), False, None),
        (_plan(blocked=True), True, None),
    ],
    ids=["has-drive-data-usb", "has-drive-data-bluetooth", "blocked"],
)
def test_a_config_with_drive_data_moves_over_usb(
    plan: MagicMock, drive_data_kept: bool, expected: str | None
) -> None:
    """Over USB a 2.x config that already has drive data moves as it is.

    Over Bluetooth the move is offered only where the repair after it adds drive data.
    """
    with (
        patch("custom_components.opendisplay.update.plan_move", return_value=plan),
        patch(
            "custom_components.opendisplay.update.PanelDatabase.load",
            return_value=_database(),
        ),
    ):
        assert (
            _move_panel_name(S3_CONFIG, V2, drive_data_kept=drive_data_kept) == expected
        )
