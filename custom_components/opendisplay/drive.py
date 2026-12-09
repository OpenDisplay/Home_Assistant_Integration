"""Drive modes: the modes a display's config declares, and which one an upload uses.

A firmware 3 config can declare drive modes besides the stock refresh (mode 0), for example
``colour16`` (16 colours in three passes) or ``faster_cool``. py-opendisplay encodes and sends
them (``prepare_drive_mode`` / ``Device.display.show_prepared``); this module only decides
which one, from the per-device select and the service's override. No I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from homeassistant.exceptions import ServiceValidationError

from opendisplay import DriveModeFlags, GlobalConfig
from opendisplay.models.panel_drive import COLOR_SCHEME_INHERIT
from opendisplay.models.profile import Generation, build_profile, find_drive_mode

from .const import DOMAIN

if TYPE_CHECKING:
    from opendisplay.models import FirmwareVersion

    from . import OpenDisplayRuntimeData

# The select's option, and the override's value, for the stock refresh (mode 0) on the
# ordinary upload path, which also takes tone compression and partial refreshes.
DEFAULT_DRIVE_MODE: Final = "default"

# How many colours a frame of each colour scheme can show (10 = BWRY16).
_SCHEME_COLORS: Final = {0: 2, 1: 3, 2: 3, 3: 4, 4: 6, 5: 4, 6: 16, 7: 7, 8: 6, 10: 16}


@dataclass(frozen=True, kw_only=True)
class DriveModeInfo:
    """One drive mode a display offers, as the select describes it."""

    name: str
    passes: int
    colors: int | None  # None: a scheme this integration does not know
    experimental: bool
    min_temperature: int | None  # None with max_temperature: no window
    max_temperature: int | None


def selectable_drive_modes(
    firmware: FirmwareVersion, config: GlobalConfig
) -> list[DriveModeInfo]:
    """Display 0's drive modes other than the stock refresh, in mode order.

    Mode 0 is ``default``. "fast" and "partial" are reached through the refresh mode, so the
    library refuses them as drive modes and they are left out too. Only firmware 3 draws in a
    drive mode (CMD_DRIVE_WRITE_START), so a 2.x device has none, whatever its config holds.
    """
    profile = build_profile(firmware, config, None)
    if profile.generation is not Generation.V3:
        return []
    modes: list[DriveModeInfo] = []
    for declared in profile.drive_modes:
        if declared.mode_index == 0 or declared.name.lower() == DEFAULT_DRIVE_MODE:
            continue
        try:
            mode = find_drive_mode(config, declared.name)
        except ValueError:
            continue
        display_scheme = config.displays[0].color_scheme
        scheme = (
            display_scheme
            if mode.color_scheme == COLOR_SCHEME_INHERIT
            else mode.color_scheme
        )
        calibration = next(
            (
                c
                for c in config.display_calibrations
                if c.mode_index == mode.mode_index
                and c.instance_number == mode.instance_number
            ),
            None,
        )
        colors = (
            len(calibration.entries)
            if mode.passes > 1 and calibration is not None
            else _SCHEME_COLORS.get(scheme)
        )
        windowed = mode.temp_min_c != mode.temp_max_c
        modes.append(
            DriveModeInfo(
                name=mode.name,
                passes=mode.passes,
                colors=colors,
                experimental=mode.ext is not None
                and bool(mode.ext.flags & DriveModeFlags.EXPERIMENTAL),
                min_temperature=mode.temp_min_c if windowed else None,
                max_temperature=mode.temp_max_c if windowed else None,
            )
        )
    return modes


def resolve_drive_mode(
    runtime: OpenDisplayRuntimeData, requested: str | None
) -> str | None:
    """Return the drive mode an upload uses: the override, else the select; None = default.

    An empty override means "not given", so the select decides. ``default`` forces the
    ordinary upload path.

    Raises:
        ServiceValidationError: Not one of the modes the select offers (see
            ``selectable_drive_modes``): undeclared, mode 0, or the device runs 2.x.

    """
    name = requested.strip() if requested else ""
    if not name:
        return runtime.drive_mode
    if name.lower() == DEFAULT_DRIVE_MODE:
        return None
    modes = [
        m.name for m in selectable_drive_modes(runtime.firmware, runtime.device_config)
    ]
    match = next((m for m in modes if m.lower() == name.lower()), None)
    if match is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_drive_mode",
            translation_placeholders={
                "drive_mode": name,
                "available": ", ".join([DEFAULT_DRIVE_MODE, *modes]),
            },
        )
    return match
