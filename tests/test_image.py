"""Test the OpenDisplay image platform."""

from collections.abc import Awaitable, Callable
import threading
from unittest.mock import MagicMock, patch

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from opendisplay import display_palettes
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.opendisplay.const import (
    SIGNAL_IMAGE_UPDATED,
    SIGNAL_PENDING_STATE,
)
from custom_components.opendisplay.delivery import DeliverySnapshot

from . import TEST_ADDRESS

ENTITY = "image.opendisplay_1234_display_content"
JPEG = b"\xff\xd8\xff\xe0 not really a jpeg"


@pytest.fixture
def platforms() -> list[Platform]:
    """Only set up the image platform."""
    return [Platform.IMAGE]


def _send_image(hass: HomeAssistant, image: bytes = JPEG) -> None:
    """Emit the signal a completed or queued upload sends."""
    async_dispatcher_send(hass, f"{SIGNAL_IMAGE_UPDATED}_{TEST_ADDRESS}", image)


async def test_entity_is_created(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """The image entity exists before anything has been sent."""
    await setup_entry()

    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.attributes["pending"] is False
    assert state.attributes["queued_at"] is None
    assert state.attributes["auth_paused"] is False


async def test_entity_publishes_designer_capabilities(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """The image entity's attributes carry the designer's HostDisplaySpec shape.

    Snake_case on purpose: these are HA entity attributes, and HA's own
    convention governs them. The panel wrapper's displaySpecFromAttrs() is
    the single place that translates them into `HostDisplaySpec`'s camelCase
    keys for a pushed `HostTarget.display` (designer 3.0.0). pixel_width is
    also the gate buildTargets() uses to decide the attrs have actually been
    published (see the panel JS's own comment on that check).
    """
    await setup_entry()

    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.attributes["pixel_width"] > 0
    assert state.attributes["pixel_height"] > 0
    assert state.attributes["render_width"] > 0
    assert state.attributes["render_height"] > 0
    assert isinstance(state.attributes["color_map"], dict)
    assert state.attributes["color_map"]
    assert isinstance(state.attributes["available_colors"], list)
    assert state.attributes["available_colors"]


async def test_designer_capabilities_load_the_palette_off_the_event_loop(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """The panel's palette file is read in an executor, never on the loop.

    py-opendisplay 8 loads palettes from package files on first use. Read on
    the loop, Home Assistant's blocking-call detector turned it into an
    exception on a real 2026.12 instance (dev/ha run), and the entity
    published no designer capabilities at all.
    """
    loop_thread = threading.current_thread()
    reads_on_loop: list[str] = []
    real_files = display_palettes.files

    def _files(package: str):
        root = real_files(package)

        class _Root:
            def joinpath(self, *parts: str):
                target = root.joinpath(*parts)

                class _File:
                    def read_text(self, *args, **kwargs) -> str:
                        if threading.current_thread() is loop_thread:
                            reads_on_loop.append("/".join(parts))
                        return target.read_text(*args, **kwargs)

                return _File()

        return _Root()

    display_palettes.load_palette_file.cache_clear()
    with patch.object(display_palettes, "files", _files):
        await setup_entry()

    assert reads_on_loop == []
    assert hass.states.get(ENTITY).attributes["color_map"]


async def test_fresh_entity_serves_a_placeholder_not_an_empty_image(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """A never-rendered entity's image fetch must return real bytes, not empty.

    Tier-1 round 2, finding 5: the maintainer's more-info card threw a
    frontend TypeError (reading 'startTime') opening a fresh entity's image
    before anything had ever been sent -- `ImageEntity`'s own image-fetch
    view has nothing to serve when `async_image()` returns `None`, which is
    what happens before `image_last_updated`/the underlying bytes are ever
    set. The v1 integration served a white placeholder JPEG from the start
    (verified in an earlier investigation of PR#100); this exercises the
    HTTP-visible half of that same restore -- the frontend more-info card
    itself is out of pytest's reach, but "does entity_picture actually
    resolve to a real image, immediately, with no send" is exactly the
    condition that TypeError needs to not happen.
    """
    await setup_entry()

    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.attributes.get("entity_picture"), (
        "a fresh entity must publish entity_picture immediately -- no "
        "entity_picture at all is the empty-card half of the bug"
    )

    client = await hass_client()
    resp = await client.get(state.attributes["entity_picture"])

    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/jpeg"
    body = await resp.read()
    assert body, "placeholder response body must not be empty"
    assert body.startswith(b"\xff\xd8\xff"), "must be a real JPEG (SOI marker)"


async def test_uploaded_image_is_served(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """The bytes from an upload are served over the image endpoint."""
    await setup_entry()

    _send_image(hass)
    await hass.async_block_till_done()

    client = await hass_client()
    resp = await client.get(hass.states.get(ENTITY).attributes["entity_picture"])

    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/jpeg"
    assert await resp.read() == JPEG


async def test_image_last_updated_advances_on_a_new_frame(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """A second upload is not served from the first one's cached URL."""
    await setup_entry()

    _send_image(hass)
    await hass.async_block_till_done()
    first = hass.states.get(ENTITY).state

    _send_image(hass, b"\xff\xd8 second frame")
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY).state != first


async def test_queued_frame_is_marked_pending(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """A frame queued for a sleeping tag shows as not yet on the panel.

    The entity deliberately shows the intended frame straight away, so the
    pending flag is what distinguishes it from what the panel is displaying.
    """
    await setup_entry()

    mock_config_entry.runtime_data.delivery.submit_upload(
        prepared=(b"frame", None, MagicMock()),
        refresh_mode=MagicMock(),
        partial_state=MagicMock(),
        preview_jpeg=JPEG,
        device_id=None,
    )
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY)
    assert state.attributes["pending"] is True
    assert state.attributes["queued_at"] is not None


async def test_delivery_failure_is_surfaced(
    hass: HomeAssistant,
    setup_entry: Callable[[], Awaitable[None]],
) -> None:
    """The last delivery error reaches the entity attributes."""
    await setup_entry()

    async_dispatcher_send(
        hass,
        f"{SIGNAL_PENDING_STATE}_{TEST_ADDRESS}",
        DeliverySnapshot(
            pending=True,
            queued_at=1_700_000_000.0,
            expires_at=None,
            attempts=2,
            last_error="BLE connection failed",
            auth_paused=False,
        ),
    )
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY).attributes["last_error"] == "BLE connection failed"
