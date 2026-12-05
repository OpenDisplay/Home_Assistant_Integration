"""Build designer-facing device capability payloads from runtime config."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH

from opendisplay import ColorScheme, Rotation
from opendisplay.display_palettes import get_palette_for_display

if TYPE_CHECKING:
    from custom_components.opendisplay import OpenDisplayConfigEntry


def resolve_device_id_for_entry(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> str | None:
    """Resolve HA device registry id for a config entry."""
    device_registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    if devices:
        return devices[0].id

    mac = entry.unique_id
    if not mac:
        return None
    for variant in {mac, mac.upper(), mac.lower()}:
        device = device_registry.async_get_device(
            connections={(CONNECTION_BLUETOOTH, variant)}
        )
        if device is not None:
            return device.id
    return None


async def async_preload_display_palette(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> None:
    """Load the display's palette file in an executor.

    get_palette_for_display reads a package file on first use and caches the
    result, so build_capabilities (synchronous, on the loop) must only ever
    see an already-loaded palette.
    """
    display = entry.runtime_data.device_config.displays[0]
    await hass.async_add_executor_job(
        get_palette_for_display, display.panel_ic_type, display.color_scheme
    )


def build_capabilities(
    entry: OpenDisplayConfigEntry,
    device_id: str,
    *,
    user_rotate_deg: int = 0,
) -> dict[str, Any]:
    """Serialize display capabilities for the designer mount API."""
    display = entry.runtime_data.device_config.displays[0]
    cs = display.color_scheme_enum
    scheme = cs if isinstance(cs, ColorScheme) else ColorScheme.from_value(int(cs))
    # py-opendisplay owns the palettes since epaper-dithering 7: the measured
    # one for a measured panel, else the scheme's ideal inks. preview_rgb() is
    # how each ink looks on the glass, which is what the canvas should show.
    palette = get_palette_for_display(display.panel_ic_type, scheme)
    color_map = {
        ink.name: f"#{r:02x}{g:02x}{b:02x}"
        for ink, (r, g, b) in zip(palette.entries, palette.preview_rgb(), strict=True)
        if ink.name
    }

    rotation = display.rotation_enum
    base = int(rotation.value if isinstance(rotation, Rotation) else rotation) % 360
    effective = (base + user_rotate_deg) % 360
    pw, ph = int(display.pixel_width), int(display.pixel_height)
    render_w, render_h = (ph, pw) if effective in (90, 270) else (pw, ph)
    return {
        "device_id": device_id,
        "pixel_width": pw,
        "pixel_height": ph,
        "rotation_degrees": base,
        "render_width": render_w,
        "render_height": render_h,
        "color_scheme": int(scheme.value),
        "accent_color": scheme.accent_color,
        "available_colors": list(color_map),
        "color_map": color_map,
        "palette_measured": palette.measured,
    }
