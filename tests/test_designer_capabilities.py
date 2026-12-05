"""Tests for the display capabilities the designer panel is given."""

from dataclasses import replace
from types import SimpleNamespace

from opendisplay import ColorScheme
import pytest

from custom_components.opendisplay.designer.capabilities import build_capabilities

from . import DEVICE_CONFIG


def _entry(panel_ic_type: int, color_scheme: ColorScheme) -> SimpleNamespace:
    display = replace(
        DEVICE_CONFIG.displays[0],
        panel_ic_type=panel_ic_type,
        color_scheme=color_scheme.value,
    )
    config = replace(DEVICE_CONFIG, displays=[display])
    return SimpleNamespace(runtime_data=SimpleNamespace(device_config=config))


def test_an_unmeasured_panel_gets_the_schemes_ideal_inks() -> None:
    """A panel with no measured palette is described by its scheme's pure inks."""
    caps = build_capabilities(_entry(0, ColorScheme.BWR), "device-1")

    assert caps["color_map"] == {
        "black": "#000000",
        "white": "#ffffff",
        "red": "#ff0000",
    }
    assert caps["available_colors"] == ["black", "white", "red"]
    assert caps["palette_measured"] is False
    assert caps["accent_color"] == "red"
    assert caps["color_scheme"] == ColorScheme.BWR.value


@pytest.mark.parametrize(
    ("panel_ic_type", "color_scheme", "inks"),
    [
        (55, ColorScheme.BWRY, ["black", "white", "yellow", "red"]),
        (35, ColorScheme.BWGBRY, ["black", "white", "yellow", "red", "blue", "green"]),
    ],
)
def test_a_measured_panel_shows_its_inks_as_they_appear(
    panel_ic_type: int, color_scheme: ColorScheme, inks: list[str]
) -> None:
    """A measured panel's colours are how its inks look, not the pure nominals."""
    caps = build_capabilities(_entry(panel_ic_type, color_scheme), "device-1")

    assert caps["palette_measured"] is True
    assert caps["available_colors"] == inks
    assert caps["color_map"]["white"] == "#ffffff"
    assert caps["color_map"]["black"] != "#000000"
    assert caps["color_map"]["red"] != "#ff0000"
