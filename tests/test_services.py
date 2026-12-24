"""Test the OpenDisplay upload_image service."""

import asyncio
from collections.abc import Generator
from datetime import timedelta
import io
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from homeassistant import config_entries
from homeassistant.components.image import async_get_image
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from odl_renderer import IconPath, IconSet, IconSetLoadError, build_icon_font
from opendisplay import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    DriveModeImage,
    DriveModeSubstitutedError,
    NfcNotSupportedError,
    NfcWriteError,
    OpenDisplayError,
    RefreshMode,
    Sec2KeyRequiredError,
)
from PIL import Image as PILImage
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant.components.bluetooth import inject_bluetooth_service_info
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
import voluptuous as vol

from custom_components.opendisplay import services
from custom_components.opendisplay.const import (
    CONF_ENCRYPTION_KEY,
    DOMAIN,
    EVENT_CONTENT_DELIVERED,
    EVENT_CONTENT_EXPIRED,
    SIGNAL_IMAGE_UPDATED,
)
from custom_components.opendisplay.repairs import (
    needs_migration_issue_id,
    settings_lost_issue_id,
)
from custom_components.opendisplay.services import HA_TAG_URL_PREFIX, NFC_MAX_PAYLOAD

from . import (
    ENCRYPTION_KEY,
    FIRMWARE_V3,
    FIRMWARE_VERSION,
    TEST_ADDRESS,
    make_drive_mode_device_config,
    make_nfc_device_config,
    make_notifier_device_config,
    make_sleepy_device_config,
    make_v1_service_info,
)


@pytest.fixture(autouse=True)
async def setup_entry(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> None:
    """Set up the config entry for service tests."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def mock_upload_device(mock_opendisplay_device: MagicMock) -> MagicMock:
    """Return the mock OpenDisplayDevice for upload service tests."""
    return mock_opendisplay_device


@pytest.fixture
def mock_resolve_media(tmp_path: Path) -> Generator[MagicMock]:
    """Mock async_resolve_media to return a local test image."""
    image_path = tmp_path / "test.png"
    PILImage.new("RGB", (10, 10)).save(image_path)
    mock_media = MagicMock()
    mock_media.path = image_path
    with patch(
        "custom_components.opendisplay.services.async_resolve_media",
        return_value=mock_media,
    ):
        yield mock_media


def _device_id(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> str:
    """Return the device registry ID for the config entry."""
    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    assert devices
    return devices[0].id


async def test_upload_image_local_file(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """Test successful upload from a local file with tone compression."""
    device_id = _device_id(hass, mock_config_entry)

    await hass.services.async_call(
        DOMAIN,
        "upload_image",
        {
            "device_id": device_id,
            "image": {
                "media_content_id": "media-source://local/test.png",
                "media_content_type": "image/png",
            },
            "tone_compression": 50,
        },
        blocking=True,
    )

    mock_upload_device.upload_prepared_image.assert_called_once()


async def test_upload_image_refused_while_the_display_lost_its_settings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """A display without a config draws nothing, so nothing is sent or queued."""
    device_id = _device_id(hass, mock_config_entry)
    ir.async_create_issue(
        hass,
        DOMAIN,
        settings_lost_issue_id(mock_config_entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="settings_lost",
    )

    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
            return_response=True,
        )

    assert exc_info.value.translation_key == "settings_lost"
    mock_upload_device.upload_prepared_image.assert_not_called()


async def test_upload_image_refused_while_the_display_needs_migration(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """A display without drive data would draw nothing, so nothing is sent or queued."""
    device_id = _device_id(hass, mock_config_entry)
    ir.async_create_issue(
        hass,
        DOMAIN,
        needs_migration_issue_id(mock_config_entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="needs_migration",
    )

    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
            return_response=True,
        )

    assert exc_info.value.translation_key == "needs_migration"
    mock_upload_device.upload_prepared_image.assert_not_called()


async def test_upload_image_remote_url(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test successful upload from a remote URL."""
    device_id = _device_id(hass, mock_config_entry)

    image = PILImage.new("RGB", (10, 10))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    aioclient_mock.get("http://example.com/image.png", content=buf.getvalue())

    mock_media = MagicMock()
    mock_media.path = None
    mock_media.url = "http://example.com/image.png"

    with patch(
        "custom_components.opendisplay.services.async_resolve_media",
        return_value=mock_media,
    ):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )

    mock_upload_device.upload_prepared_image.assert_called_once()


async def test_upload_image_invalid_device_id(
    hass: HomeAssistant,
) -> None:
    """Test that an invalid device_id raises ServiceValidationError."""
    with pytest.raises(ServiceValidationError, match="not a valid OpenDisplay device"):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": "not-a-real-device-id",
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )


async def test_upload_image_device_not_in_range(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test that HomeAssistantError is raised if device is out of BLE range."""
    device_id = _device_id(hass, mock_config_entry)

    with (
        patch(
            "custom_components.opendisplay.transport.async_ble_device_from_address",
            return_value=None,
        ),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )


async def test_upload_image_ble_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_opendisplay_device: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """Test that HomeAssistantError is raised on BLE upload failure."""
    device_id = _device_id(hass, mock_config_entry)

    mock_opendisplay_device.__aenter__.side_effect = BLEConnectionError(
        "connection lost"
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientError("connection refused"),
        TimeoutError(),
    ],
)
async def test_upload_image_download_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    exc: Exception,
) -> None:
    """Test that HomeAssistantError is raised on media download failure."""
    device_id = _device_id(hass, mock_config_entry)

    aioclient_mock.get("http://example.com/image.png", exc=exc)

    mock_media = MagicMock()
    mock_media.path = None
    mock_media.url = "http://example.com/image.png"

    with (
        patch(
            "custom_components.opendisplay.services.async_resolve_media",
            return_value=mock_media,
        ),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )


def _png_bytes() -> bytes:
    """Return a small PNG as raw bytes."""
    buf = io.BytesIO()
    PILImage.new("RGB", (10, 10)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize(
    ("domain", "entity_id"),
    [("camera", "camera.front_door"), ("image", "image.tag_content")],
)
async def test_upload_image_entity_snapshot(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    domain: str,
    entity_id: str,
) -> None:
    """Camera/image entities upload a single snapshot taken from the entity.

    media_source would resolve them to an endless MJPEG stream, so it must not
    be consulted at all. The component is stubbed in sys.modules because camera
    imports PyTurboJPEG at import time, which the test environment lacks.
    """
    device_id = _device_id(hass, mock_config_entry)
    component = MagicMock()
    component.async_get_image = AsyncMock(return_value=MagicMock(content=_png_bytes()))

    with (
        patch.dict(sys.modules, {f"homeassistant.components.{domain}": component}),
        patch(
            "custom_components.opendisplay.services.async_resolve_media",
        ) as mock_resolve,
    ):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": f"media-source://{domain}/{entity_id}",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )

    component.async_get_image.assert_awaited_once_with(hass, entity_id)
    mock_resolve.assert_not_called()
    mock_upload_device.upload_prepared_image.assert_called_once()


@pytest.mark.parametrize(
    "field",
    ["dither_mode", "fit_mode", "refresh_mode"],
)
async def test_upload_image_invalid_mode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    field: str,
) -> None:
    """Test that invalid mode strings are rejected by the schema."""
    device_id = _device_id(hass, mock_config_entry)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
                field: "not_a_valid_value",
            },
            blocking=True,
        )


async def test_upload_image_cancels_previous_task(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """Test that starting a new upload cancels an in-progress upload task."""
    device_id = _device_id(hass, mock_config_entry)

    prev_task = hass.async_create_task(asyncio.sleep(3600))
    mock_config_entry.runtime_data.upload_task = prev_task

    await hass.services.async_call(
        DOMAIN,
        "upload_image",
        {
            "device_id": device_id,
            "image": {
                "media_content_id": "media-source://local/test.png",
                "media_content_type": "image/png",
            },
        },
        blocking=True,
    )
    await hass.async_block_till_done()

    assert prev_task.cancelled()


async def test_upload_image_with_encryption_key(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_opendisplay_connect: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """Test that upload_image passes the encryption key to connect()."""
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, CONF_ENCRYPTION_KEY: ENCRYPTION_KEY},
    )

    device_id = _device_id(hass, mock_config_entry)

    await hass.services.async_call(
        DOMAIN,
        "upload_image",
        {
            "device_id": device_id,
            "image": {
                "media_content_id": "media-source://local/test.png",
                "media_content_type": "image/png",
            },
        },
        blocking=True,
    )

    assert mock_opendisplay_connect.call_args.kwargs["encryption_key"] == bytes.fromhex(
        ENCRYPTION_KEY
    )


@pytest.mark.parametrize(
    "exception",
    [
        AuthenticationFailedError("wrong key"),
        AuthenticationRequiredError("auth required"),
        Sec2KeyRequiredError(1),
    ],
)
async def test_upload_image_auth_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_opendisplay_device: MagicMock,
    mock_resolve_media: MagicMock,
    exception: Exception,
) -> None:
    """Test that auth errors during upload trigger a reauth flow."""
    device_id = _device_id(hass, mock_config_entry)

    mock_opendisplay_device.__aenter__.side_effect = exception

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == config_entries.SOURCE_REAUTH for f in flows)


async def test_upload_image_invalid_encryption_key_format(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_resolve_media: MagicMock,
) -> None:
    """Test malformed encryption key triggers reauth and error."""
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, CONF_ENCRYPTION_KEY: "not-valid-hex!"},
    )
    device_id = _device_id(hass, mock_config_entry)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": device_id,
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == config_entries.SOURCE_REAUTH for f in flows)


# --- write_nfc -------------------------------------------------------------


@pytest.fixture
def mock_nfc_write(
    mock_opendisplay_device: MagicMock, mock_opendisplay_connect: MagicMock
) -> Generator[MagicMock]:
    """Run the service's BLE body against the mocked device, without connecting.

    The body gets the connected Device; this yields its legacy device mock.
    """

    async def _run(hass, entry, action):
        return await action(mock_opendisplay_connect.return_value)

    with patch("custom_components.opendisplay.services._async_connect_and_run", _run):
        yield mock_opendisplay_device


async def _write_nfc(hass: HomeAssistant, device_id: str, **data) -> None:
    """Call write_nfc through the service registry."""
    await hass.services.async_call(
        DOMAIN, "write_nfc", {"device_id": device_id, **data}, blocking=True
    )


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_url_is_the_default_record_type(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """Omitting record_type writes a URL record."""
    await _write_nfc(
        hass, _device_id(hass, mock_config_entry), content="http://a.test/"
    )

    mock_nfc_write.write_nfc_url.assert_awaited_once_with("http://a.test/")


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_text_record(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """A text record goes to write_nfc_text."""
    await _write_nfc(
        hass, _device_id(hass, mock_config_entry), content="hello", record_type="text"
    )

    mock_nfc_write.write_nfc_text.assert_awaited_once_with("hello")


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_ha_tag_composes_and_quotes_the_url(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """A ha_tag id becomes a home-assistant.io/tag URL with the id percent-encoded."""
    await _write_nfc(
        hass,
        _device_id(hass, mock_config_entry),
        content="tag/with spaces&stuff",
        record_type="ha_tag",
    )

    mock_nfc_write.write_nfc_url.assert_awaited_once_with(
        HA_TAG_URL_PREFIX + "tag%2Fwith%20spaces%26stuff"
    )


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_mime_defaults_to_vcard(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """A mime record with no mime_type defaults to text/vcard."""
    await _write_nfc(
        hass,
        _device_id(hass, mock_config_entry),
        content="BEGIN:VCARD",
        record_type="mime",
    )

    assert mock_nfc_write.write_nfc_mime.await_args.args[0] == "text/vcard"


@pytest.mark.parametrize(
    "device_config", [make_nfc_device_config(enabled=False)], ids=["nfc-disabled"]
)
async def test_write_nfc_rejected_when_the_tag_has_no_enabled_nfc(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """A device whose NFC is present but not enabled cannot be written to."""
    with pytest.raises(ServiceValidationError) as err:
        await _write_nfc(
            hass, _device_id(hass, mock_config_entry), content="http://a.test/"
        )

    assert err.value.translation_key == "no_nfc"
    mock_nfc_write.write_nfc_url.assert_not_awaited()


async def test_write_nfc_rejected_when_the_tag_has_no_nfc_at_all(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """The default device config has no NFC hardware."""
    with pytest.raises(ServiceValidationError) as err:
        await _write_nfc(
            hass, _device_id(hass, mock_config_entry), content="http://a.test/"
        )

    assert err.value.translation_key == "no_nfc"


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_measures_the_payload_in_bytes_not_characters(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """A multibyte string over the limit is rejected even though it is fewer chars."""
    device_id = _device_id(hass, mock_config_entry)
    # 3 bytes per character in UTF-8, so this is over NFC_MAX_PAYLOAD bytes
    # while being only a third as many characters.
    oversized = "中" * (NFC_MAX_PAYLOAD // 3 + 1)

    with pytest.raises(ServiceValidationError) as err:
        await _write_nfc(hass, device_id, content=oversized, record_type="text")

    assert err.value.translation_key == "nfc_content_too_long"


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_accepts_content_at_exactly_the_limit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """The limit is inclusive."""
    await _write_nfc(
        hass,
        _device_id(hass, mock_config_entry),
        content="a" * NFC_MAX_PAYLOAD,
        record_type="text",
    )

    mock_nfc_write.write_nfc_text.assert_awaited_once()


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        (NfcNotSupportedError("nope"), "nfc_not_supported"),
        (NfcWriteError("bad"), "nfc_write_failed"),
    ],
)
async def test_write_nfc_translates_library_errors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
    error: Exception,
    translation_key: str,
) -> None:
    """Library failures surface as HomeAssistantError with a translated message."""
    mock_nfc_write.write_nfc_url.side_effect = error

    with pytest.raises(HomeAssistantError) as err:
        await _write_nfc(
            hass, _device_id(hass, mock_config_entry), content="http://a.test/"
        )

    assert err.value.translation_key == translation_key


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_rejects_an_unknown_record_type(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """The service schema constrains record_type."""
    with pytest.raises(vol.Invalid):
        await _write_nfc(
            hass,
            _device_id(hass, mock_config_entry),
            content="x",
            record_type="not-a-type",
        )


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_mime_honours_an_explicit_mime_type(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """An explicit mime_type overrides the vcard default."""
    await _write_nfc(
        hass,
        _device_id(hass, mock_config_entry),
        content="a,b",
        record_type="mime",
        mime_type="text/csv",
    )

    assert mock_nfc_write.write_nfc_mime.await_args.args[0] == "text/csv"


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_ha_tag_leaves_a_plain_id_alone(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """An id with nothing to escape is appended unchanged."""
    await _write_nfc(
        hass,
        _device_id(hass, mock_config_entry),
        content="abc123",
        record_type="ha_tag",
    )

    mock_nfc_write.write_nfc_url.assert_awaited_once_with(HA_TAG_URL_PREFIX + "abc123")


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_rejects_a_mime_type_on_a_url_record(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """mime_type only means something for a mime record."""
    with pytest.raises(ServiceValidationError) as err:
        await _write_nfc(
            hass,
            _device_id(hass, mock_config_entry),
            content="http://a.test/",
            mime_type="text/csv",
        )

    assert err.value.translation_key == "mime_type_not_applicable"


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
@pytest.mark.parametrize("record_type", ["text", "ha_tag"])
async def test_write_nfc_rejects_empty_content(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
    record_type: str,
) -> None:
    """There is nothing to write, for a plain record or a tag id."""
    with pytest.raises(ServiceValidationError) as err:
        await _write_nfc(
            hass,
            _device_id(hass, mock_config_entry),
            content="",
            record_type=record_type,
        )

    assert err.value.translation_key == "nfc_content_empty"


@pytest.mark.parametrize("device_config", [make_nfc_device_config()])
async def test_write_nfc_counts_the_mime_header_against_the_limit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """A body that fits alone can still overflow once the mime type is prepended."""
    mime_type = "application/vnd.test"
    body = "a" * (NFC_MAX_PAYLOAD - len(mime_type) + 1)

    with pytest.raises(ServiceValidationError) as err:
        await _write_nfc(
            hass,
            _device_id(hass, mock_config_entry),
            content=body,
            record_type="mime",
            mime_type=mime_type,
        )

    assert err.value.translation_key == "nfc_content_too_long"


@pytest.mark.parametrize("device_config", [make_nfc_device_config(sleepy=True)])
async def test_write_nfc_rejected_while_the_device_sleeps(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_nfc_write: MagicMock,
) -> None:
    """NFC needs a live connection, so it cannot be queued for the next wake.

    Unlike an image, there is nothing useful to do with a deferred NFC write.
    """
    with pytest.raises(HomeAssistantError) as err:
        await _write_nfc(
            hass, _device_id(hass, mock_config_entry), content="http://a.test/"
        )

    assert err.value.translation_key == "device_sleeping"


# --- activate_led / activate_buzzer / play_melody ---------------------------


@pytest.fixture
def mock_connect(
    mock_opendisplay_device: MagicMock, mock_opendisplay_connect: MagicMock
) -> Generator[MagicMock]:
    """Run a service's BLE body against the mocked device, without connecting.

    The body gets the connected Device; this yields its legacy device mock.
    """

    async def _run(hass, entry, action):
        return await action(mock_opendisplay_connect.return_value)

    with patch("custom_components.opendisplay.services._async_connect_and_run", _run):
        yield mock_opendisplay_device


async def _call(hass: HomeAssistant, service: str, device_id: str, **data) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"device_id": device_id, **data}, blocking=True
    )


@pytest.mark.parametrize("device_config", [make_notifier_device_config()])
async def test_activate_led(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connect: MagicMock,
) -> None:
    """The LED flash configuration reaches the device."""
    await _call(hass, "activate_led", _device_id(hass, mock_config_entry), brightness=5)

    instance, flash_config = mock_connect.activate_led.await_args.args
    assert instance == 0
    assert flash_config.brightness == 5


@pytest.mark.parametrize("device_config", [make_notifier_device_config()])
async def test_activate_buzzer(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connect: MagicMock,
) -> None:
    """A single tone reaches the device with its frequency and duration."""
    await _call(
        hass,
        "activate_buzzer",
        _device_id(hass, mock_config_entry),
        frequency_hz=440,
        duration_ms=250,
    )

    mock_connect.activate_buzzer.assert_awaited_once()


@pytest.mark.parametrize("device_config", [make_notifier_device_config()])
async def test_play_melody(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connect: MagicMock,
) -> None:
    """A melody string is compiled and sent to the buzzer."""
    await _call(
        hass, "play_melody", _device_id(hass, mock_config_entry), notes="C4 D4 E4 F4"
    )

    mock_connect.activate_buzzer.assert_awaited_once()


@pytest.mark.parametrize("device_config", [make_notifier_device_config()])
async def test_play_melody_rejects_an_unplayable_melody(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connect: MagicMock,
) -> None:
    """A note too long for the firmware at the chosen tempo is a user error.

    The schema validates note syntax at the default tempo, so tempo-dependent
    overflow can only be caught by the handler: a quarter note is 500 ms at
    tempo 120 but 1500 ms at tempo 40, past the firmware's 1275 ms ceiling.
    """
    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            "play_melody",
            _device_id(hass, mock_config_entry),
            notes="C4",
            tempo=40,
            default_length=4,
        )

    assert err.value.translation_key == "invalid_melody"


@pytest.mark.parametrize(
    ("service", "device_config", "translation_key", "extra"),
    [
        (
            "activate_led",
            make_notifier_device_config(leds=False),
            "no_leds",
            {},
        ),
        (
            "activate_buzzer",
            make_notifier_device_config(buzzers=False),
            "no_buzzers",
            {},
        ),
        (
            "play_melody",
            make_notifier_device_config(buzzers=False),
            "no_buzzers",
            {"notes": "C4"},
        ),
    ],
    ids=["led", "buzzer", "melody"],
)
async def test_notifier_services_need_the_hardware(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connect: MagicMock,
    service: str,
    translation_key: str,
    extra: dict,
) -> None:
    """A device without the hardware rejects the call instead of connecting."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, service, _device_id(hass, mock_config_entry), **extra)

    assert err.value.translation_key == translation_key
    mock_connect.activate_led.assert_not_awaited()
    mock_connect.activate_buzzer.assert_not_awaited()


@pytest.mark.parametrize("device_config", [make_notifier_device_config(sleepy=True)])
async def test_notifications_are_refused_while_the_device_sleeps(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connect: MagicMock,
) -> None:
    """An LED flash that fires hours late is worse than an error.

    Unlike an image, a notification cannot usefully be queued for the next
    wake, so a sleeping tag rejects it outright.
    """
    with pytest.raises(HomeAssistantError):
        await _call(hass, "activate_led", _device_id(hass, mock_config_entry))

    mock_connect.activate_led.assert_not_awaited()


# --- drawcustom -------------------------------------------------------------


@pytest.fixture
def mock_render() -> Generator[MagicMock]:
    """Render a real 1x1 image without invoking the drawing engine."""
    with patch(
        "custom_components.opendisplay.services.generate_image",
        AsyncMock(return_value=PILImage.new("RGB", (10, 10))),
    ) as render:
        yield render


async def test_drawcustom_renders_and_uploads(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
) -> None:
    """A payload is rendered at the panel's size and sent to the device."""
    response = await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {
            "device_id": [_device_id(hass, mock_config_entry)],
            "payload": [{"type": "text", "value": "hi"}],
        },
        blocking=True,
        return_response=True,
    )

    assert mock_render.await_args.kwargs["width"] == 296
    assert mock_render.await_args.kwargs["height"] == 128
    mock_upload_device.upload_prepared_image.assert_awaited_once()
    assert response["status"] == "delivered"


@pytest.mark.parametrize(
    ("service_data", "expected_dbs"),
    [({}, False), ({"refine_dithering": True}, True)],
    ids=["default_off", "enabled"],
)
async def test_upload_image_refine_dithering(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    service_data: dict[str, bool],
    expected_dbs: bool,
) -> None:
    """refine_dithering reaches prepare_image as dbs, and defaults to off."""
    with patch(
        "custom_components.opendisplay.services.prepare_image",
        wraps=services.prepare_image,
    ) as prepare:
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": _device_id(hass, mock_config_entry),
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
                **service_data,
            },
            blocking=True,
        )

    assert prepare.call_args.kwargs["dbs"] is expected_dbs
    mock_upload_device.upload_prepared_image.assert_called_once()


@pytest.mark.parametrize(
    ("service_data", "expected_dbs"),
    [({}, False), ({"refine_dithering": True}, True)],
    ids=["default_off", "enabled"],
)
async def test_drawcustom_refine_dithering(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    service_data: dict[str, bool],
    expected_dbs: bool,
) -> None:
    """The drawcustom action passes refine_dithering to prepare_image as dbs."""
    with patch(
        "custom_components.opendisplay.services.prepare_image",
        wraps=services.prepare_image,
    ) as prepare:
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [_device_id(hass, mock_config_entry)],
                "payload": [{"type": "text", "value": "hi"}],
                **service_data,
            },
            blocking=True,
            return_response=True,
        )

    assert prepare.call_args.kwargs["dbs"] is expected_dbs
    mock_upload_device.upload_prepared_image.assert_awaited_once()


@pytest.mark.parametrize(
    ("service_data", "expected_tone"),
    [({}, 0.0), ({"tone_compression": 50}, 0.5)],
    ids=["empty_is_off", "percent"],
)
async def test_upload_image_tone(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    service_data: dict[str, float],
    expected_tone: float,
) -> None:
    """An empty tone_compression means off; a percentage becomes a 0-1 strength."""
    with patch(
        "custom_components.opendisplay.services.prepare_image",
        wraps=services.prepare_image,
    ) as prepare:
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": _device_id(hass, mock_config_entry),
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
                **service_data,
            },
            blocking=True,
        )

    assert prepare.call_args.kwargs["tone"] == expected_tone


@pytest.mark.parametrize(
    ("service_data", "expected_tone"),
    [({}, 0.0), ({"tone_compression": 25}, 0.25)],
    ids=["empty_is_off", "percent"],
)
async def test_drawcustom_tone(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    service_data: dict[str, float],
    expected_tone: float,
) -> None:
    """The drawcustom action treats an empty tone_compression as off too."""
    with patch(
        "custom_components.opendisplay.services.prepare_image",
        wraps=services.prepare_image,
    ) as prepare:
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [_device_id(hass, mock_config_entry)],
                "payload": [{"type": "text", "value": "hi"}],
                **service_data,
            },
            blocking=True,
            return_response=True,
        )

    assert prepare.call_args.kwargs["tone"] == expected_tone


async def test_drawcustom_dry_run_previews_without_uploading(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
) -> None:
    """A dry run shows what would be sent but never touches the panel."""
    response = await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {
            "device_id": [_device_id(hass, mock_config_entry)],
            "payload": [{"type": "text", "value": "hi"}],
            "dry-run": True,
        },
        blocking=True,
        return_response=True,
    )

    assert response["status"] == "dry_run"
    mock_upload_device.upload_prepared_image.assert_not_awaited()


async def test_drawcustom_dry_run_still_previews_while_the_display_needs_migration(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
) -> None:
    """A dry run sends nothing, so a display without drive data can still be previewed."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        needs_migration_issue_id(mock_config_entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="needs_migration",
    )

    response = await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {
            "device_id": [_device_id(hass, mock_config_entry)],
            "payload": [{"type": "text", "value": "hi"}],
            "dry-run": True,
        },
        blocking=True,
        return_response=True,
    )

    assert response["status"] == "dry_run"


def _capture_previews(hass: HomeAssistant) -> list[bytes]:
    """Collect the JPEGs sent to the display-content image entity.

    The target is a @callback so the dispatcher runs it on the event loop as the
    signal is sent. A bare ``previews.append`` is neither a callback nor a
    coroutine, so Home Assistant runs it as an executor job, which can land after
    the test's assertions.
    """
    previews: list[bytes] = []

    @callback
    def _capture(jpeg: bytes) -> None:
        previews.append(jpeg)

    async_dispatcher_connect(hass, f"{SIGNAL_IMAGE_UPDATED}_{TEST_ADDRESS}", _capture)
    return previews


def _is_dithered(jpeg: bytes) -> bool:
    """Mid-grey only survives undithered; dithered to BWR it is black and white dots."""
    lum = PILImage.open(io.BytesIO(jpeg)).convert("L")
    width, height = lum.size
    centre = lum.crop((width // 4, height // 4, 3 * width // 4, 3 * height // 4))
    low, high = centre.getextrema()
    return low < 64 and high > 192


async def test_upload_image_preview_is_the_dithered_frame(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
) -> None:
    """The image entity shows what the panel shows, not the source photo."""
    PILImage.new("RGB", (296, 128), (128, 128, 128)).save(mock_resolve_media.path)
    previews = _capture_previews(hass)

    await hass.services.async_call(
        DOMAIN,
        "upload_image",
        {
            "device_id": _device_id(hass, mock_config_entry),
            "image": {
                "media_content_id": "media-source://local/test.png",
                "media_content_type": "image/png",
            },
        },
        blocking=True,
    )

    assert len(previews) == 1
    assert _is_dithered(previews[0])


async def test_drawcustom_dry_run_previews_the_dithered_frame(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
) -> None:
    """A dry run previews the frame as it would be dithered for the panel."""
    previews = _capture_previews(hass)
    with patch(
        "custom_components.opendisplay.services.generate_image",
        AsyncMock(return_value=PILImage.new("RGB", (296, 128), (128, 128, 128))),
    ):
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [_device_id(hass, mock_config_entry)],
                "payload": [{"type": "text", "value": "hi"}],
                "dry-run": True,
            },
            blocking=True,
            return_response=True,
        )

    assert len(previews) == 1
    assert _is_dithered(previews[0])
    mock_upload_device.upload_prepared_image.assert_not_awaited()


async def test_drawcustom_needs_a_target(
    hass: HomeAssistant, mock_render: MagicMock
) -> None:
    """A call naming no device, area or label has nothing to draw on."""
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {"payload": [{"type": "text", "value": "hi"}]},
            blocking=True,
            return_response=True,
        )

    assert err.value.translation_key == "no_targets_specified"


async def test_drawcustom_reports_every_failed_target(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_render: MagicMock,
) -> None:
    """One bad device id does not silently disappear from a multi-target call.

    Failures are collected across targets and raised together, so a batch
    reports each device that could not be drawn rather than the first only.
    """
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "drawcustom",
            {
                "device_id": [_device_id(hass, mock_config_entry), "not-a-device"],
                "payload": [{"type": "text", "value": "hi"}],
            },
            blocking=True,
            return_response=True,
        )

    assert err.value.translation_key == "multiple_errors"
    assert "not-a-device" in err.value.translation_placeholders["errors"]


async def test_drawcustom_transposes_the_canvas_for_a_rotated_panel(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
) -> None:
    """A 90-degree rotation renders transposed so the device fit stays 1:1.

    The payload is authored against the final on-screen orientation, and the
    device applies the rotation itself; rendering portrait-shaped content onto
    a landscape canvas would make the device scale and centre a mismatched
    image instead.
    """
    await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {
            "device_id": [_device_id(hass, mock_config_entry)],
            "payload": [{"type": "text", "value": "hi"}],
            "rotate": 90,
        },
        blocking=True,
        return_response=True,
    )

    assert mock_render.await_args.kwargs["width"] == 128
    assert mock_render.await_args.kwargs["height"] == 296


@pytest.mark.parametrize("device_config", [make_sleepy_device_config()])
async def test_upload_to_a_probably_asleep_tag_probes_with_a_connect_deadline(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_resolve_media: MagicMock,
) -> None:
    """A tag not seen within its wake window gets one bounded connect, not 40 s."""
    with patch.object(
        services, "_async_connect_and_run", new_callable=AsyncMock
    ) as connect_and_run:
        await hass.services.async_call(
            DOMAIN,
            "upload_image",
            {
                "device_id": _device_id(hass, mock_config_entry),
                "image": {
                    "media_content_id": "media-source://local/test.png",
                    "media_content_type": "image/png",
                },
            },
            blocking=True,
        )

    assert (
        connect_and_run.await_args.kwargs["connect_deadline"]
        == services.PROBE_CONNECT_DEADLINE_S
    )


# --- a live delivery and the queue of a sleeping tag ---------------------------

NEWER_FRAME = (b"newer", None, object())
NEWER_JPEG = b"newer jpeg"

sleepy_tag = pytest.mark.parametrize("device_config", [make_sleepy_device_config()])


async def _draw(hass: HomeAssistant, entry: MockConfigEntry, background: str) -> str:
    """Fill the display with one colour through drawcustom; return the status."""
    response = await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {
            "device_id": [_device_id(hass, entry)],
            "payload": [{"type": "line", "x_start": 0, "x_end": 1, "y_start": 0}],
            "background": background,
        },
        blocking=True,
        return_response=True,
    )
    return response["status"]


async def _draw_while_dark(
    hass: HomeAssistant, entry: MockConfigEntry, device: MagicMock, background: str
) -> None:
    """Draw while the tag does not answer, so that the picture is queued."""
    device.__aenter__.side_effect = BLEConnectionError("asleep")
    assert await _draw(hass, entry, background) == "queued"
    device.__aenter__.side_effect = None
    assert _update_pending(hass) == STATE_ON


def _queue_newer(entry: MockConfigEntry) -> None:
    """Queue content the way a call that finds the tag asleep does."""
    entry.runtime_data.delivery.submit_upload(
        prepared=NEWER_FRAME,
        refresh_mode=RefreshMode.FULL,
        partial_state=MagicMock(),
        preview_jpeg=NEWER_JPEG,
        device_id=None,
    )


def _update_pending(hass: HomeAssistant) -> str:
    return hass.states.get("binary_sensor.opendisplay_1234_update_pending").state


async def _shown(hass: HomeAssistant) -> bytes:
    """Return the picture on the display-content image entity."""
    image = await async_get_image(hass, "image.opendisplay_1234_display_content")
    return image.content


def _brightness(jpeg: bytes) -> int:
    return PILImage.open(io.BytesIO(jpeg)).convert("L").resize((1, 1)).getpixel((0, 0))


async def _wake(hass: HomeAssistant) -> None:
    """Let the tag advertise, which starts the delivery of queued content."""
    inject_bluetooth_service_info(hass, make_v1_service_info())
    await hass.async_block_till_done(wait_background_tasks=True)


@sleepy_tag
@pytest.mark.parametrize("service", ["upload_image", "drawcustom"])
async def test_a_live_delivery_supersedes_the_queued_picture(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    service: str,
) -> None:
    """The older picture is not sent over the newer one at the next wake."""
    delivered = async_capture_events(hass, EVENT_CONTENT_DELIVERED)
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    await _draw_while_dark(hass, mock_config_entry, mock_upload_device, "black")

    if service == "drawcustom":
        assert await _draw(hass, mock_config_entry, "white") == "delivered"
    else:
        PILImage.new("RGB", (296, 128), "white").save(mock_resolve_media.path)
        await _upload(hass, mock_config_entry)
    await hass.async_block_till_done()

    assert _update_pending(hass) == STATE_OFF
    await _wake(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done()

    mock_upload_device.upload_prepared_image.assert_awaited_once()
    assert _brightness(await _shown(hass)) > 200
    assert not delivered
    assert not expired


@sleepy_tag
async def test_a_live_delivery_supersedes_a_drain_that_waits_for_it(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_opendisplay_connect: MagicMock,
) -> None:
    """A wake seen during the live upload starts a drain that has nothing to send."""
    await _draw_while_dark(hass, mock_config_entry, mock_upload_device, "black")
    connections = mock_opendisplay_connect.call_count

    async def _send(*_args, **_kwargs) -> None:
        mock_config_entry.runtime_data.delivery.notify_device_seen()
        await asyncio.sleep(0)

    mock_upload_device.upload_prepared_image.side_effect = _send
    assert await _draw(hass, mock_config_entry, "white") == "delivered"
    await hass.async_block_till_done(wait_background_tasks=True)

    mock_upload_device.upload_prepared_image.assert_awaited_once()
    assert mock_opendisplay_connect.call_count == connections + 1
    assert _update_pending(hass) == STATE_OFF
    assert _brightness(await _shown(hass)) > 200


@sleepy_tag
async def test_a_failed_live_upload_keeps_the_queued_picture(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
) -> None:
    """A picture the tag refuses does not cost the one that waits."""
    await _draw_while_dark(hass, mock_config_entry, mock_upload_device, "black")

    mock_upload_device.upload_prepared_image.side_effect = OpenDisplayError("refused")
    with pytest.raises(ServiceValidationError):
        await _draw(hass, mock_config_entry, "white")
    await hass.async_block_till_done()

    assert _update_pending(hass) == STATE_ON
    assert _brightness(await _shown(hass)) < 50


@sleepy_tag
async def test_content_queued_during_a_live_upload_is_delivered_after_it(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
) -> None:
    """Content queued while an older picture is sent is newer, so it stays."""
    previews = _capture_previews(hass)
    upload = mock_upload_device.upload_prepared_image

    async def _send(*_args, **_kwargs) -> None:
        if upload.await_count == 1:
            _queue_newer(mock_config_entry)

    upload.side_effect = _send
    assert await _draw(hass, mock_config_entry, "white") == "delivered"
    await hass.async_block_till_done(wait_background_tasks=True)

    assert upload.await_count == 2
    assert upload.await_args.args[0] is NEWER_FRAME
    assert _update_pending(hass) == STATE_OFF
    # The older picture never replaces the newer one on the image entity.
    assert set(previews) == {NEWER_JPEG}


@sleepy_tag
async def test_a_failed_live_upload_does_not_replace_newer_queued_content(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
) -> None:
    """A picture that has to be queued after all does not overtake a newer one."""
    upload = mock_upload_device.upload_prepared_image

    async def _send(*_args, **_kwargs) -> None:
        _queue_newer(mock_config_entry)
        raise BLEConnectionError("dropped")

    upload.side_effect = _send
    status = await _draw(hass, mock_config_entry, "white")
    await hass.async_block_till_done()
    assert _update_pending(hass) == STATE_ON
    assert await _shown(hass) == NEWER_JPEG
    assert status == "superseded"

    upload.side_effect = None
    await _wake(hass)
    assert upload.await_args.args[0] is NEWER_FRAME


@sleepy_tag
async def test_a_live_delivery_supersedes_an_older_call_queued_while_it_waited(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
) -> None:
    """Of two overlapping calls the first drops out and is queued; the second wins."""
    upload = mock_upload_device.upload_prepared_image
    sending = asyncio.Event()
    drop = asyncio.Event()
    second_connects = asyncio.Event()
    ble_connection = services.ble_connection

    def _connection(*args):
        if sending.is_set():
            second_connects.set()
        return ble_connection(*args)

    async def _send(*_args, **_kwargs) -> None:
        if upload.await_count == 1:
            sending.set()
            await drop.wait()
            raise BLEConnectionError("dropped")

    upload.side_effect = _send
    first = hass.async_create_task(_draw(hass, mock_config_entry, "black"))
    await sending.wait()
    with patch.object(services, "ble_connection", _connection):
        second = hass.async_create_task(_draw(hass, mock_config_entry, "white"))
        await second_connects.wait()
        drop.set()
        assert await first == "queued"
        assert await second == "delivered"
    await _wake(hass)

    assert upload.await_count == 2
    assert _update_pending(hass) == STATE_OFF
    assert _brightness(await _shown(hass)) > 200


# --- drive modes --------------------------------------------------------------

IMAGE = {
    "media_content_id": "media-source://local/test.png",
    "media_content_type": "image/png",
}


@pytest.fixture
def mock_show_prepared(mock_opendisplay_connect: MagicMock) -> AsyncMock:
    """Return the connected Device's display.show_prepared (the drive-mode send)."""
    show = AsyncMock(return_value=25)
    mock_opendisplay_connect.return_value.display.show_prepared = show
    return show


async def _upload(hass: HomeAssistant, entry: MockConfigEntry, **data) -> None:
    await hass.services.async_call(
        DOMAIN,
        "upload_image",
        {"device_id": _device_id(hass, entry), "image": IMAGE, **data},
        blocking=True,
    )


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
async def test_upload_image_uses_the_selected_drive_mode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
) -> None:
    """With the select on colour16 the frame is encoded and sent in that mode."""
    mock_config_entry.runtime_data.drive_mode = "colour16"
    previews = _capture_previews(hass)

    await _upload(hass, mock_config_entry)

    prepared = mock_show_prepared.await_args.args[0]
    assert isinstance(prepared, DriveModeImage)
    assert prepared.mode.name == "colour16"
    assert prepared.mode.passes == 3
    assert (
        mock_show_prepared.await_args.kwargs["state"]
        is mock_config_entry.runtime_data.partial_state
    )
    mock_upload_device.upload_prepared_image.assert_not_called()
    assert previews  # the preview of the drive-mode frame reached the image entity


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
@pytest.mark.parametrize(
    ("selected", "override", "drive_path"),
    [
        ("colour16", "default", False),  # default forces the ordinary path
        (None, "Colour16", True),  # names match case-insensitively
        ("colour16", "", True),  # empty is "not given": the select decides
    ],
)
async def test_the_drive_mode_override(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
    selected: str | None,
    override: str,
    drive_path: bool,
) -> None:
    """The service's drive_mode overrides the select for one call."""
    mock_config_entry.runtime_data.drive_mode = selected

    await _upload(hass, mock_config_entry, drive_mode=override)

    assert mock_show_prepared.await_count == (1 if drive_path else 0)
    assert mock_upload_device.upload_prepared_image.await_count == (
        0 if drive_path else 1
    )


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
async def test_an_unknown_drive_mode_lists_the_available_ones(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
) -> None:
    """A name the config does not declare is refused before any work."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await _upload(hass, mock_config_entry, drive_mode="sepia")

    assert exc_info.value.translation_key == "unknown_drive_mode"
    assert exc_info.value.translation_placeholders == {
        "drive_mode": "sepia",
        "available": "default, colour16",
    }
    mock_show_prepared.assert_not_awaited()
    mock_upload_device.upload_prepared_image.assert_not_called()


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
@pytest.mark.parametrize(
    ("option", "data"),
    [
        ("tone_compression", {"tone_compression": 40}),
        ("refine_dithering", {"refine_dithering": True}),
    ],
)
async def test_options_the_drive_path_cannot_apply_are_refused(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
    option: str,
    data: dict,
) -> None:
    """Tone compression and refined dithering do not apply to a drive mode."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await _upload(hass, mock_config_entry, drive_mode="colour16", **data)

    assert exc_info.value.translation_key == "drive_mode_unsupported_option"
    assert exc_info.value.translation_placeholders == {
        "option": option,
        "drive_mode": "colour16",
    }
    mock_show_prepared.assert_not_awaited()


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
@pytest.mark.parametrize(("temp_c", "shown"), [(24, "24 °C"), (None, "unknown")])
async def test_a_substituted_drive_mode_is_reported(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
    temp_c: int | None,
    shown: str,
) -> None:
    """Outside the mode's temperature window the device runs mode 0: nothing is drawn."""
    mock_show_prepared.side_effect = DriveModeSubstitutedError("colour16", 0, temp_c)

    with pytest.raises(HomeAssistantError) as exc_info:
        await _upload(hass, mock_config_entry, drive_mode="colour16")

    assert exc_info.value.translation_key == "drive_mode_substituted"
    assert exc_info.value.translation_placeholders == {
        "drive_mode": "colour16",
        "temperature": shown,
    }


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
async def test_a_frame_for_a_mode_the_device_redefined_is_reported(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
) -> None:
    """show_prepared refuses frames for a mode the connected device defines differently."""
    mock_show_prepared.side_effect = ValueError("prepare them again")

    with pytest.raises(HomeAssistantError) as exc_info:
        await _upload(hass, mock_config_entry, drive_mode="colour16")

    assert exc_info.value.translation_key == "drive_mode_changed"


@pytest.mark.parametrize(
    ("device_config", "firmware_version"),
    [(make_drive_mode_device_config(), FIRMWARE_V3)],
)
async def test_drawcustom_in_a_drive_mode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    mock_show_prepared: AsyncMock,
) -> None:
    """Drawcustom takes the same override, and a dry run only previews it."""
    previews = _capture_previews(hass)
    call = {
        "device_id": [_device_id(hass, mock_config_entry)],
        "payload": [{"type": "text", "value": "hi"}],
        "drive_mode": "colour16",
    }

    dry = await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {**call, "dry-run": True},
        blocking=True,
        return_response=True,
    )
    assert dry["status"] == "dry_run"
    assert len(previews) == 1
    mock_show_prepared.assert_not_awaited()

    sent = await hass.services.async_call(
        DOMAIN, "drawcustom", call, blocking=True, return_response=True
    )
    assert sent["status"] == "delivered"
    assert mock_show_prepared.await_args.args[0].mode.name == "colour16"
    mock_upload_device.upload_prepared_image.assert_not_called()


@pytest.mark.parametrize("device_config", [make_drive_mode_device_config()])
@pytest.mark.parametrize(
    ("firmware_version", "override", "available"),
    [
        (FIRMWARE_VERSION, "colour16", "default"),  # 1.2.3 cannot draw in a drive mode
        (FIRMWARE_V3, "full", "default, colour16"),  # mode 0 is "default"
    ],
    ids=["before-firmware-3", "mode-0"],
)
async def test_no_drive_mode_before_firmware_3_or_for_mode_0(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_resolve_media: MagicMock,
    mock_show_prepared: AsyncMock,
    override: str,
    available: str,
) -> None:
    """The override accepts only what the select offers: none before 3.0, and never mode 0."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await _upload(hass, mock_config_entry, drive_mode=override)

    assert exc_info.value.translation_key == "unknown_drive_mode"
    assert exc_info.value.translation_placeholders["available"] == available
    mock_show_prepared.assert_not_awaited()


# --- drawcustom icon sets ---------------------------------------------------


@pytest.fixture
def mock_load_icon_set() -> Generator[AsyncMock]:
    """Stand in for downloading and building an icon set."""
    with patch(
        "custom_components.opendisplay.services.load_iconify_set",
        AsyncMock(side_effect=lambda prefix, *args, **kwargs: f"set:{prefix}"),
    ) as load:
        yield load


async def _drawcustom(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, payload: list[dict]
) -> dict:
    return await hass.services.async_call(
        DOMAIN,
        "drawcustom",
        {"device_id": [_device_id(hass, mock_config_entry)], "payload": payload},
        blocking=True,
        return_response=True,
    )


async def test_drawcustom_loads_the_icon_sets_a_payload_names(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    mock_load_icon_set: AsyncMock,
) -> None:
    """Every icon prefix other than mdi is loaded and handed to the renderer.

    `phu` is the prefix the Custom Brand Icons frontend plugin uses in Home
    Assistant; Iconify publishes the same set as `cbi`.
    """
    await _drawcustom(
        hass,
        mock_config_entry,
        [
            {"type": "icon", "value": "phu:eggs", "x": 0, "y": 0, "size": 24},
            {
                "type": "icon",
                "value": "simple-icons:homeassistant",
                "x": 0,
                "y": 0,
                "size": 24,
            },
            {"type": "icon", "value": "home", "x": 0, "y": 0, "size": 24},
            {
                "type": "icon_sequence",
                "icons": ["mdi:home", "maki:cafe", "phu:chicken"],
                "x": 0,
                "y": 0,
                "size": 24,
            },
            {"type": "text", "value": "not:an-icon", "x": 0, "y": 0},
        ],
    )

    loaded = {call.args[0]: call.args[1] for call in mock_load_icon_set.await_args_list}
    assert set(loaded) == {"cbi", "simple-icons", "maki"}
    assert set(loaded.values()) == {hass.config.cache_path("odl_renderer", "icon_sets")}
    assert mock_load_icon_set.await_count == 3
    assert mock_render.await_args.kwargs["icon_sets"] == {
        "phu": "set:cbi",
        "simple-icons": "set:simple-icons",
        "maki": "set:maki",
    }


async def test_drawcustom_with_only_mdi_icons_loads_nothing(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    mock_load_icon_set: AsyncMock,
) -> None:
    """A payload without custom icon sets never touches the network for them."""
    await _drawcustom(
        hass,
        mock_config_entry,
        [
            {"type": "icon", "value": "mdi:home", "x": 0, "y": 0, "size": 24},
            {"type": "icon", "value": "home", "x": 0, "y": 0, "size": 24},
            {"type": "text", "value": "hi"},
        ],
    )

    mock_load_icon_set.assert_not_awaited()
    assert mock_render.await_args.kwargs["icon_sets"] == {}


async def test_drawcustom_reports_an_icon_set_that_cannot_be_loaded(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    mock_load_icon_set: AsyncMock,
) -> None:
    """A set that is missing or cannot be downloaded fails the call by name."""
    mock_load_icon_set.side_effect = IconSetLoadError(
        "Icon set 'nope' not found on Iconify"
    )

    with pytest.raises(HomeAssistantError) as err:
        await _drawcustom(
            hass,
            mock_config_entry,
            [{"type": "icon", "value": "nope:thing", "x": 0, "y": 0, "size": 24}],
        )

    assert err.value.translation_key == "icon_set_unavailable"
    assert err.value.translation_placeholders == {
        "icon_set": "nope",
        "reason": "Icon set 'nope' not found on Iconify",
    }
    mock_render.assert_not_awaited()
    mock_upload_device.upload_prepared_image.assert_not_awaited()


@pytest.mark.parametrize("value", ["Not A Prefix:x", ":x", 123, None, ["a:b"]])
async def test_drawcustom_leaves_malformed_icon_values_to_the_renderer(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
    mock_render: MagicMock,
    value: object,
) -> None:
    """A value that cannot name an icon set is not an icon set error.

    The renderer reports it as an unknown icon, like any other bad value.
    """
    with patch(
        "custom_components.opendisplay.services.load_iconify_set",
        AsyncMock(side_effect=ValueError("Invalid Iconify prefix")),
    ):
        await _drawcustom(
            hass,
            mock_config_entry,
            [{"type": "icon", "value": value, "x": 0, "y": 0, "size": 24}],
        )

    assert mock_render.await_args.kwargs["icon_sets"] == {}


async def test_drawcustom_draws_an_icon_from_a_loaded_set(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_upload_device: MagicMock,
) -> None:
    """End to end with the real renderer: a custom icon reaches the display."""
    font, index = build_icon_font({"square": IconPath(0, 0, 24, 24, "M2 2h20v20H2z")})
    with patch(
        "custom_components.opendisplay.services.load_iconify_set",
        AsyncMock(return_value=IconSet(font, index)),
    ):
        response = await _drawcustom(
            hass,
            mock_config_entry,
            [{"type": "icon", "value": "shapes:square", "x": 10, "y": 10, "size": 64}],
        )
        # An icon the set does not have is the renderer's error, as for MDI.
        with pytest.raises(
            ValueError, match="'missing' not found in icon set 'shapes'"
        ):
            await _drawcustom(
                hass,
                mock_config_entry,
                [
                    {
                        "type": "icon",
                        "value": "shapes:missing",
                        "x": 10,
                        "y": 10,
                        "size": 64,
                    }
                ],
            )

    assert response["status"] == "delivered"
    mock_upload_device.upload_prepared_image.assert_awaited_once()
