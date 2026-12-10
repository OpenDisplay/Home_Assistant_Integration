"""Select entity for OpenDisplay devices: the drive mode uploads use."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import OpenDisplayConfigEntry
from .drive import DEFAULT_DRIVE_MODE, DriveModeInfo, selectable_drive_modes

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpenDisplayConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the drive mode select when the display declares a mode besides the default."""
    runtime = entry.runtime_data
    modes = selectable_drive_modes(runtime.firmware, runtime.device_config)
    if modes:
        async_add_entities([OpenDisplayDriveModeSelect(entry, modes)])


class OpenDisplayDriveModeSelect(SelectEntity, RestoreEntity):
    """Which of the display's drive modes ``upload_image`` and ``drawcustom`` use.

    A setting, not a reading: it stays available while the tag sleeps, so it does not
    follow the coordinator.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "drive_mode"
    _attr_entity_category = EntityCategory.CONFIG
    # Fixed by the device config; the state already records the choice.
    _unrecorded_attributes = frozenset({"modes"})

    def __init__(
        self, entry: OpenDisplayConfigEntry, modes: list[DriveModeInfo]
    ) -> None:
        """Initialize the select."""
        address = entry.runtime_data.coordinator.address
        self._entry = entry
        self._attr_unique_id = f"{address}-drive_mode"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, address)}
        )
        self._attr_options = [DEFAULT_DRIVE_MODE, *(m.name for m in modes)]
        self._attr_current_option = DEFAULT_DRIVE_MODE
        self._modes = modes

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Describe each mode: colours, passes, whether experimental, temperature window."""
        return {
            "modes": {
                m.name: {k: v for k, v in asdict(m).items() if k != "name"}
                for m in self._modes
            }
        }

    async def async_added_to_hass(self) -> None:
        """Restore the last choice, if the display still declares it."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in self.options:
            self._apply(last.state)

    async def async_select_option(self, option: str) -> None:
        """Use ``option`` for the next uploads."""
        self._apply(option)
        self.async_write_ha_state()

    def _apply(self, option: str) -> None:
        self._attr_current_option = option
        self._entry.runtime_data.drive_mode = (
            None if option == DEFAULT_DRIVE_MODE else option
        )
