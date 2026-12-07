"""Test the move of a 2.x EFR32BG22 display to firmware 3 (Firmware_Unified)."""

from dataclasses import replace
import json
from pathlib import Path

from opendisplay import GlobalConfig
from opendisplay.models.config_json import config_from_json
from opendisplay.models.enums import ICType
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.panels import PanelDatabase
import pytest

from custom_components.opendisplay.update import (
    _move_candidate,
    _move_panel_name,
    _move_plan,
    _move_summary,
)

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


def test_a_2x_bg22_without_a_key_is_a_candidate() -> None:
    """A BG22 on firmware 2.x with no key may be offered the move."""
    assert _move_candidate(ICType.EFR32BG22, V2, encrypted=False) is True


@pytest.mark.parametrize(
    ("ic_type", "firmware", "encrypted"),
    [
        (ICType.NRF52840, V2, False),
        (ICType.EFR32BG22, V3, False),
        (ICType.EFR32BG22, V2, True),
    ],
)
def test_other_chips_majors_and_encrypted_displays_are_not(
    ic_type: int, firmware: FirmwareVersion, encrypted: bool
) -> None:
    """Other chips, displays already on 3.x and displays with a key get no offer."""
    assert _move_candidate(ic_type, firmware, encrypted=encrypted) is False


def test_the_fixture_panel_has_a_preset() -> None:
    """The 2.x config plans as a 3.x one: drive data is needed and available."""
    plan = _move_plan(BG22_2X_CONFIG, PanelDatabase.load())

    assert plan.needed is True
    assert plan.blocked is False
    assert plan.entry is not None
    assert _move_panel_name(BG22_2X_CONFIG) == plan.entry.name


def test_an_unknown_panel_gets_no_offer() -> None:
    """A panel with no drive data in the database is not offered the move."""
    assert _move_panel_name(_with_panel(BG22_2X_CONFIG, 0)) is None


def test_the_summary_fits() -> None:
    """The warning names the panel and fits HA's 255-character summary."""
    assert len(_move_summary("x" * 40)) <= 255
    assert "GDEM0154F51H" in _move_summary("GDEM0154F51H")
