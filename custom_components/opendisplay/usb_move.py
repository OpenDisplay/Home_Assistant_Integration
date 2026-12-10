"""Find a 2.x nRF52840 display's USB port, and hand Home Assistant's ports to py-opendisplay.

A 2.x nRF52840 moves to firmware 3 over USB (the release's ``usb-install`` flow, protocol
``adafruit-serial-dfu``): py-opendisplay's ``install_over_usb`` touches its port at 1200 baud,
then flashes the packages through the Adafruit bootloader. Home Assistant knows the display by
Bluetooth, so it finds the port by the chip id the two share. 2.x names the display "OD" plus
the low 3 bytes of ``FICR->DEVICEID[1]`` (Firmware ``getChipIdHex``), and the USB serial
number is ``DEVICEID[1]`` then ``DEVICEID[0]`` in hex: OD216205 enumerates as
``EE2162053AAD4FCE``, in its 2.x app, its bootloader and its 3.x app alike.

The ports are Home Assistant's own scan, so a display plugged into an ESPHome USB serial proxy
is found as well as one on the Home Assistant host; serialx opens both (the proxy through the
``esphome-hass://`` handler the ESPHome integration registers).
"""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Any

from homeassistant.components.usb import USBDevice, async_scan_serial_ports
from homeassistant.core import HomeAssistant
import serialx

from opendisplay.firmware import UsbPort

_CHIP_ID = re.compile(r"OD([0-9A-F]{6})", re.IGNORECASE)


def chip_id(name: str | None) -> str | None:
    """Return the chip id a 2.x display's name carries (``OD216205`` -> ``216205``), or None."""
    if name is None or (match := _CHIP_ID.fullmatch(name)) is None:
        return None
    return match.group(1).upper()


def owns_port(serial_number: str | None, chip: str) -> bool:
    """Whether a USB serial number is that of the display with chip id ``chip``."""
    return serial_number is not None and serial_number[2:8].upper() == chip


def _hex(value: str | None) -> int | None:
    return int(value, 16) if value else None


class HomeAssistantUsbPorts:
    """py-opendisplay's ``UsbPorts``: Home Assistant's serial ports, opened through serialx."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize with the Home Assistant instance whose ports are listed."""
        self._hass = hass

    async def list_ports(self) -> Sequence[UsbPort]:
        """Return every serial port Home Assistant sees, local or on an ESPHome proxy."""
        return [
            UsbPort(
                device=port.device,
                vid=_hex(port.vid) if isinstance(port, USBDevice) else None,
                pid=_hex(port.pid) if isinstance(port, USBDevice) else None,
                serial_number=port.serial_number,
            )
            for port in await async_scan_serial_ports(self._hass)
        ]

    async def open(self, device: str, baudrate: int) -> tuple[Any, Any]:
        """Open ``device`` (a path or an ``esphome-hass://`` URL) at ``baudrate``."""
        return await serialx.open_serial_connection(device, baudrate=baudrate)


async def async_find_usb_port(hass: HomeAssistant, chip: str) -> str | None:
    """Return the port of the display with chip id ``chip``, or None while it is not plugged in."""
    for port in await async_scan_serial_ports(hass):
        if isinstance(port, USBDevice) and owns_port(port.serial_number, chip):
            return port.device
    return None
