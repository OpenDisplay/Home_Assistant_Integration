"""Event platform for OpenDisplay devices — button press/release and touch events."""

from dataclasses import dataclass
from datetime import UTC, datetime

from homeassistant.components.event import (
    ButtonEventType,
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from opendisplay.models.advertisement import TouchTracker

from . import OpenDisplayConfigEntry
from .const import WAKE_CAUSES
from .entity import OpenDisplayEntity

PARALLEL_UPDATES = 0

# Library button transitions mapped to the standard button event types.
_EVENT_TYPE_MAP = {
    "button_down": ButtonEventType.PRESS_START,
    "button_up": ButtonEventType.PRESS_END,
}


@dataclass(frozen=True, kw_only=True)
class OpenDisplayEventEntityDescription(EventEntityDescription):
    """Describes an OpenDisplay button event entity."""

    byte_index: int
    button_id: int


@dataclass(frozen=True, kw_only=True)
class OpenDisplayTouchEntityDescription(EventEntityDescription):
    """Describes an OpenDisplay touch event entity."""

    instance: int


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpenDisplayConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up OpenDisplay event entities from binary_inputs and touch_controllers config."""
    coordinator = entry.runtime_data.coordinator
    entity_registry = er.async_get(hass)

    def _remove_stale(prefix: str, active_ids: set[str]) -> None:
        for entity_entry in er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        ):
            if (
                entity_entry.domain == "event"
                and entity_entry.unique_id.startswith(prefix)
                and entity_entry.unique_id not in active_ids
            ):
                entity_registry.async_remove(entity_entry.entity_id)

    # --- Button entities ---
    button_descriptions: list[OpenDisplayEventEntityDescription] = []
    button_number = 0
    for bi in entry.runtime_data.device_config.binary_inputs:
        for button_id in range(8):  # input_flags is a bitmask over 8 pin slots
            if bi.input_flags & (1 << button_id):
                button_number += 1
                button_descriptions.append(
                    OpenDisplayEventEntityDescription(
                        key=f"button_{bi.instance_number}_{button_id}",
                        translation_key="button",
                        translation_placeholders={"number": str(button_number)},
                        device_class=EventDeviceClass.BUTTON,
                        event_types=list(_EVENT_TYPE_MAP.values()),
                        byte_index=bi.button_data_byte_index,
                        button_id=button_id,
                    )
                )

    _remove_stale(
        f"{coordinator.address}-button_",
        {f"{coordinator.address}-{d.key}" for d in button_descriptions},
    )

    # --- Touch entities ---
    touch_descriptions: list[OpenDisplayTouchEntityDescription] = []
    touch_trackers: list[TouchTracker] = []
    for number, tc in enumerate(entry.runtime_data.device_config.touch_controllers, 1):
        touch_descriptions.append(
            OpenDisplayTouchEntityDescription(
                key=f"touch_{tc.instance_number}",
                translation_key="touch",
                translation_placeholders={"number": str(number)},
                event_types=["touch_down", "touch_move", "touch_up"],
                instance=tc.instance_number,
                icon="mdi:gesture-tap",
            )
        )
        touch_trackers.append(
            TouchTracker(tc.instance_number, tc.touch_data_start_byte)
        )

    coordinator.touch_trackers = touch_trackers

    _remove_stale(
        f"{coordinator.address}-touch_",
        {f"{coordinator.address}-{d.key}" for d in touch_descriptions},
    )

    # --- Wake / sleep entities (when the coordinator tracks wakes) ---
    if coordinator.wake_tracking is not None:
        async_add_entities(
            [
                OpenDisplayWakeEventEntity(
                    coordinator,
                    EventEntityDescription(
                        key="wake",
                        translation_key="wake",
                        event_types=WAKE_CAUSES,
                        icon="mdi:power-on",
                    ),
                ),
                OpenDisplaySleepEventEntity(
                    coordinator,
                    EventEntityDescription(
                        key="sleep",
                        translation_key="sleep",
                        event_types=["asleep"],
                        icon="mdi:power-sleep",
                    ),
                ),
            ]
        )
    else:
        _remove_stale(f"{coordinator.address}-wake", set())
        _remove_stale(f"{coordinator.address}-sleep", set())

    async_add_entities(
        OpenDisplayEventEntity(coordinator, description)
        for description in button_descriptions
    )
    async_add_entities(
        OpenDisplayTouchEventEntity(coordinator, description)
        for description in touch_descriptions
    )


class OpenDisplayEventEntity(
    OpenDisplayEntity[OpenDisplayEventEntityDescription], EventEntity
):
    """A button event entity for an OpenDisplay device."""

    _last_processed_data: object | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Fire events for button transitions reported by this coordinator update."""
        data = self.coordinator.data
        if data is not None and data is not self._last_processed_data:
            for event in data.button_events:
                if (
                    event.byte_index == self.entity_description.byte_index
                    and event.button_id == self.entity_description.button_id
                    and (event_type := _EVENT_TYPE_MAP.get(event.event_type))
                ):
                    self._trigger_event(event_type)
                    self.async_write_ha_state()
            self._last_processed_data = data
            self.async_write_ha_state()


class OpenDisplayTouchEventEntity(
    OpenDisplayEntity[OpenDisplayTouchEntityDescription], EventEntity
):
    """A touch event entity for an OpenDisplay device."""

    _last_processed_data: object | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Fire events for touch transitions reported by this coordinator update."""
        data = self.coordinator.data
        if data is not None and data is not self._last_processed_data:
            for event in data.touch_events:
                if event.instance == self.entity_description.instance:
                    self._trigger_event(
                        event.event_type,
                        {"x": event.x, "y": event.y},
                    )
            self._last_processed_data = data
            self.async_write_ha_state()


class OpenDisplayWakeEventEntity(
    OpenDisplayEntity[EventEntityDescription], EventEntity
):
    """Fires once per observed device wake, with the wake cause as event type."""

    _last_processed_data: object | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Fire when this coordinator update revealed a new wake."""
        data = self.coordinator.data
        if data is not None and data is not self._last_processed_data:
            wake = data.wake_event
            if wake is not None:
                info = wake.info
                self._trigger_event(
                    wake.cause,
                    {
                        "previous_cause": wake.previous_cause,
                        "detected_by": wake.reason,
                        "seconds_until_sleep": None
                        if info is None
                        else info.seconds_until_sleep,
                        "sleep_seconds": None if info is None else info.sleep_seconds,
                    },
                )
            self._last_processed_data = data
            self.async_write_ha_state()


class OpenDisplaySleepEventEntity(
    OpenDisplayEntity[EventEntityDescription], EventEntity
):
    """Fires "asleep" once the device's announced sleep time has passed.

    Level 2 uses the advertised seconds-until-sleep; level 1 fires after a
    stretch of silence. Never relies on a last-moment advertisement, which
    passive scanners routinely miss.
    """

    _last_processed_data: object | None = None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Fire when the coordinator pushed its asleep update."""
        data = self.coordinator.data
        if data is not None and data is not self._last_processed_data:
            asleep = data.asleep_event
            if asleep is not None:
                self._trigger_event(
                    "asleep",
                    {
                        "next_wake": None
                        if asleep.next_wake is None
                        else datetime.fromtimestamp(
                            asleep.next_wake, tz=UTC
                        ).isoformat(),
                        "sleep_seconds": asleep.sleep_seconds,
                    },
                )
            self._last_processed_data = data
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Stay available while the device sleeps, which is its whole point."""
        return True
