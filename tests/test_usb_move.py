"""Test finding a 2.x nRF52840 display's USB port, and the ports handed to py-opendisplay."""

from unittest.mock import AsyncMock, patch

from homeassistant.components.usb import SerialDevice, USBDevice
from homeassistant.core import HomeAssistant
from opendisplay.firmware import UsbPort
import pytest

from custom_components.opendisplay.usb_move import (
    HomeAssistantUsbPorts,
    async_find_usb_port,
    chip_id,
    owns_port,
)

SERIAL = "EE2162053AAD4FCE"  # OD216205's USB serial number (FICR DEVICEID)
APP_2X = USBDevice(
    device="/dev/ttyACM0",
    vid="2886",
    pid="8045",
    serial_number=SERIAL,
    manufacturer="Seeed",
    description="XIAO nRF52840 Sense",
)
PROXY_PORT = USBDevice(
    device="esphome-hass://esphome/0123?port_udev_id=usb-Seeed_XIAO",
    vid="2886",
    pid="8045",
    serial_number=SERIAL,
    manufacturer="Seeed",
    description="XIAO nRF52840 Sense",
)
OTHER = USBDevice(
    device="/dev/ttyUSB0",
    vid="10C4",
    pid="EA60",
    serial_number="0001",
    manufacturer="Silicon Labs",
    description="CP2102N",
)
PLAIN = SerialDevice(
    device="/dev/ttyAMA0", serial_number=None, manufacturer=None, description=None
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("OD216205", "216205"),
        ("od2162ab", "2162AB"),
        ("OpenDisplay", None),  # a 3.x display: its name carries no chip id
        ("OD21620", None),
        (None, None),
    ],
)
def test_chip_id_comes_from_the_2x_name(name: str | None, expected: str | None) -> None:
    """2.x names a display "OD" + the low 3 bytes of FICR DEVICEID[1]."""
    assert chip_id(name) == expected


@pytest.mark.parametrize(
    ("serial", "expected"),
    [
        (SERIAL, True),
        (SERIAL.lower(), True),
        ("EE21620", False),
        ("EE1111113AAD4FCE", False),
        (None, False),
    ],
)
def test_a_port_belongs_to_the_display_whose_chip_id_it_carries(
    serial: str | None, expected: bool
) -> None:
    """The USB serial number is DEVICEID[1] then DEVICEID[0]: characters 3 to 8 are the chip id."""
    assert owns_port(serial, "216205") is expected


async def test_ports_are_listed_from_home_assistants_scan(hass: HomeAssistant) -> None:
    """USB ports, local or on an ESPHome proxy, carry their ids; other ports have none."""
    with patch(
        "custom_components.opendisplay.usb_move.async_scan_serial_ports",
        AsyncMock(return_value=[APP_2X, PROXY_PORT, PLAIN]),
    ):
        ports = await HomeAssistantUsbPorts(hass).list_ports()

    assert ports == [
        UsbPort(device="/dev/ttyACM0", vid=0x2886, pid=0x8045, serial_number=SERIAL),
        UsbPort(device=PROXY_PORT.device, vid=0x2886, pid=0x8045, serial_number=SERIAL),
        UsbPort(device="/dev/ttyAMA0", vid=None, pid=None, serial_number=None),
    ]


async def test_a_port_is_opened_through_serialx(hass: HomeAssistant) -> None:
    """A port opens through serialx: a path, or an esphome-hass:// URL with its handler."""
    opened = AsyncMock(return_value=("reader", "writer"))
    with patch("serialx.open_serial_connection", opened):
        assert await HomeAssistantUsbPorts(hass).open(PROXY_PORT.device, 1200) == (
            "reader",
            "writer",
        )

    opened.assert_awaited_once_with(PROXY_PORT.device, baudrate=1200)


@pytest.mark.parametrize(
    ("ports", "expected"),
    [
        ([OTHER, APP_2X], "/dev/ttyACM0"),
        ([OTHER, PROXY_PORT], PROXY_PORT.device),
        ([OTHER, PLAIN], None),
    ],
)
async def test_the_displays_port_is_found_by_its_chip_id(
    hass: HomeAssistant, ports: list[USBDevice | SerialDevice], expected: str | None
) -> None:
    """Only a port whose serial number carries the chip id is the display's."""
    with patch(
        "custom_components.opendisplay.usb_move.async_scan_serial_ports",
        AsyncMock(return_value=ports),
    ):
        assert await async_find_usb_port(hass, "216205") == expected
