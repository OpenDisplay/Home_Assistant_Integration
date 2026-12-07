"""Test the move of a 2.x EFR32BG22 display to firmware 3 (Firmware_Unified)."""

from dataclasses import replace
import json
from pathlib import Path

from opendisplay import GlobalConfig
from opendisplay.models.config_json import config_from_json
from opendisplay.models.firmware import FirmwareVersion

from custom_components.opendisplay.update import (
    _move_candidate,
    _move_panel_name,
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
