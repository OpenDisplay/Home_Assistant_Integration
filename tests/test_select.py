"""Test the OpenDisplay drive mode select."""

from collections.abc import Awaitable, Callable

from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from custom_components.opendisplay.const import DOMAIN

from . import (
    DRIVE_FIXTURE_CONFIG,
    FIRMWARE_V3,
    TEST_ADDRESS,
    make_drive_mode_device_config,
)

ENTITY = "select.opendisplay_1234_display_mode"
COLOUR16_PALETTE = next(
    c for c in DRIVE_FIXTURE_CONFIG.display_calibrations if c.mode_index == 1
)


@pytest.fixture
def platforms() -> list[Platform]:
    """Only set up the select platform."""
    return [Platform.SELECT]


async def test_no_select_without_drive_modes(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """A display whose config declares no mode besides the default gets no select."""
    await setup_entry()

    assert (
        entity_registry.async_get_entity_id(
            SELECT_DOMAIN, DOMAIN, f"{TEST_ADDRESS}-drive_mode"
        )
        is None
    )


@pytest.mark.parametrize("device_config", [make_drive_mode_device_config()])
async def test_no_select_before_firmware_3(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """Drive packets in a 2.x device's config are not modes it can draw in."""
    await setup_entry()

    assert (
        entity_registry.async_get_entity_id(
            SELECT_DOMAIN, DOMAIN, f"{TEST_ADDRESS}-drive_mode"
        )
        is None
    )


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
async def test_select_lists_the_declared_modes(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """Options are default plus every declared mode but mode 0; attributes describe them."""
    await setup_entry()

    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.state == "default"
    assert state.attributes["options"] == ["default", "colour16"]
    assert state.attributes["modes"] == {
        "colour16": {
            "passes": 3,
            "colors": len(COLOUR16_PALETTE.entries),
            "experimental": False,
            "min_temperature": 18,
            "max_temperature": 32,
        }
    }


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
async def test_selecting_a_mode_sets_it_for_uploads(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """The choice lands on the entry's runtime data; default clears it."""
    await setup_entry()

    for option, expected in (("colour16", "colour16"), ("default", None)):
        await hass.services.async_call(
            SELECT_DOMAIN,
            SERVICE_SELECT_OPTION,
            {ATTR_ENTITY_ID: ENTITY, ATTR_OPTION: option},
            blocking=True,
        )
        assert hass.states.get(ENTITY).state == option
        assert mock_config_entry.runtime_data.drive_mode == expected


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
@pytest.mark.parametrize(
    ("restored", "state", "drive_mode"),
    [("colour16", "colour16", "colour16"), ("sepia", "default", None)],
    ids=["declared", "no-longer-declared"],
)
async def test_the_choice_is_restored(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_entry: Callable[[], Awaitable[None]],
    restored: str,
    state: str,
    drive_mode: str | None,
) -> None:
    """A restart keeps the choice, unless the display no longer declares that mode."""
    mock_restore_cache(hass, [State(ENTITY, restored)])

    await setup_entry()

    assert hass.states.get(ENTITY).state == state
    assert mock_config_entry.runtime_data.drive_mode == drive_mode
