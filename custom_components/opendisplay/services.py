"""Service registration for the OpenDisplay integration."""

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from datetime import UTC, datetime, timedelta
from enum import Enum
import functools
import importlib
import io
import logging
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiohttp
from homeassistant.components.bluetooth import (
    BluetoothReachabilityIntent,
    async_address_reachability_diagnostics,
)
from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.media_source import async_resolve_media
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.network import get_url
from homeassistant.helpers.selector import MediaSelector, MediaSelectorConfig
from odl_renderer import IconSet, IconSetLoadError, generate_image, load_iconify_set
from PIL import Image as PILImage, ImageOps
import voluptuous as vol

import opendisplay
from opendisplay import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    BLETimeoutError,
    BuzzerActivateConfig,
    ClaimModeError,
    ColorScheme,
    Device,
    DitherMode,
    DriveModeImage,
    DriveModeSubstitutedError,
    FitMode,
    FrameTooLongError,
    GlobalConfig,
    ImageEncodingError,
    LedFlashConfig,
    LedFlashStep,
    NfcNotSupportedError,
    NfcRecordType,
    NfcWriteError,
    OpenDisplayConnectionError,
    OpenDisplayError,
    OpenDisplayTimeoutError,
    PartialState,
    RefreshMode,
    Rotation,
    Sec2KeyRequiredError,
    prepare_drive_mode,
    prepare_image,
    preview_image,
)

if TYPE_CHECKING:
    from . import OpenDisplayConfigEntry

from .ble_lock import ble_connection
from .const import CONF_ENCRYPTION_KEY, DOMAIN, SIGNAL_IMAGE_UPDATED
from .delivery import (
    DELIVERY_DEADLINE_S,
    DeliveryReceipt,
    PreparedFrame,
    async_send_prepared,
)
from .drive import resolve_drive_mode
from .repairs import async_display_lost_settings, async_display_needs_migration
from .transport import async_run_with_fallback

ATTR_IMAGE = "image"
ATTR_ROTATION = "rotation"
ATTR_DITHER_MODE = "dither_mode"
ATTR_REFRESH_MODE = "refresh_mode"
ATTR_FIT_MODE = "fit_mode"
ATTR_TONE_COMPRESSION = "tone_compression"
ATTR_REFINE_DITHERING = "refine_dithering"
ATTR_USE_MEASURED_PALETTES = "measured_palette"
ATTR_DRIVE_MODE = "drive_mode"
ATTR_RECORD_TYPE = "record_type"
ATTR_CONTENT = "content"
ATTR_MIME_TYPE = "mime_type"

# Icon sets that Home Assistant users know under a different prefix than the
# one Iconify publishes them under. "phu" is what the Custom Brand Icons
# frontend plugin registers, so "phu:eggs" works here as it does on a dashboard.
ICON_SET_ALIASES = {"phu": "cbi"}
# Built into the renderer; never downloaded.
BUILTIN_ICON_SET = "mdi"

# Maximum NDEF record body the firmware accepts (matches the library's
# client-side ValueError threshold); enforced here too so an oversized
# payload is rejected before spending a BLE connection on it.
NFC_MAX_PAYLOAD = 512
HA_TAG_URL_PREFIX = "https://www.home-assistant.io/tag/"

# HA-facing record_type strings mapped to the library's NDEF record enum,
# used only for debug logging; the write_nfc_* device methods already pick
# the right NfcRecordType internally.
_NFC_RECORD_TYPE_ENUM: dict[str, NfcRecordType] = {
    "url": NfcRecordType.URI,
    "text": NfcRecordType.TEXT,
    "mime": NfcRecordType.MIME,
}


def _str_to_enum(enum_class: type[Enum]) -> Callable[[str], Any]:
    """Convert a lowercase enum name string to an enum member."""
    members = {m.name.lower(): m for m in enum_class}

    def validate(value: str) -> Enum:
        if (result := members.get(value)) is None:
            raise vol.Invalid(f"Invalid value: {value}")
        return result

    return validate


def _valid_melody(value: str) -> str:
    """Validate a compact melody string via the py-opendisplay parser.

    Parses ``value`` with default tempo/duration settings purely to check token
    syntax, converting the parser's ``ValueError`` into ``vol.Invalid`` (carrying
    the offending token's position and text). Tempo-dependent duration overflow
    cannot be caught here because ``tempo`` is a sibling field; the handler
    re-parses with the real values and re-raises as ``invalid_melody``.
    """
    try:
        BuzzerActivateConfig.melody(value)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err
    return value


def _refresh_type_value(value: Any) -> RefreshMode:
    """Accept names ("full"/"fast"/"partial") and legacy numeric values.

    Legacy value 3 ("partial2"/full-frame partial) maps to PARTIAL: the library
    reads the panel's partial_update_support config and expands the region to
    the full frame automatically where required, so the distinction is obsolete.
    """
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and value.lstrip("-").isdigit()
    ):
        n = int(value)
        if n == 3:  # legacy partial2 / full-frame partial
            return RefreshMode.PARTIAL
        try:
            mode = RefreshMode(n)
        except ValueError as err:
            raise vol.Invalid(f"Invalid refresh_type: {value}") from err
        return mode
    return _str_to_enum(RefreshMode)(value)


SCHEMA_UPLOAD_IMAGE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_IMAGE): vol.Any(
            cv.url, MediaSelector(MediaSelectorConfig(accept=["image/*"]))
        ),
        vol.Optional(ATTR_ROTATION, default=Rotation.ROTATE_0): vol.All(
            vol.Coerce(int), vol.Coerce(Rotation)
        ),
        vol.Optional(ATTR_DITHER_MODE, default="burkes"): _str_to_enum(DitherMode),
        vol.Optional(ATTR_REFRESH_MODE, default="full"): _refresh_type_value,
        vol.Optional(ATTR_FIT_MODE, default="contain"): _str_to_enum(FitMode),
        vol.Optional(ATTR_TONE_COMPRESSION): vol.All(
            vol.Coerce(float), vol.Range(min=0.0, max=100.0)
        ),
        vol.Optional(ATTR_REFINE_DITHERING, default=False): cv.boolean,
        vol.Optional(ATTR_USE_MEASURED_PALETTES, default=True): cv.boolean,
        vol.Optional(ATTR_DRIVE_MODE): cv.string,
    }
)


SCHEMA_DRAWCUSTOM = vol.Schema(
    {
        vol.Optional("device_id", default=[]): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("label_id", default=[]): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("area_id", default=[]): vol.All(cv.ensure_list, [cv.string]),
        vol.Required("payload"): list,
        vol.Optional("background", default="white"): cv.string,
        vol.Optional("rotate", default=0): vol.All(
            vol.Coerce(int), vol.In([0, 90, 180, 270])
        ),
        vol.Optional("dither", default="burkes"): _str_to_enum(DitherMode),
        vol.Optional("refresh_type", default="full"): _refresh_type_value,
        vol.Optional(ATTR_TONE_COMPRESSION): vol.All(
            vol.Coerce(float), vol.Range(min=0.0, max=100.0)
        ),
        vol.Optional(ATTR_REFINE_DITHERING, default=False): cv.boolean,
        vol.Optional(ATTR_USE_MEASURED_PALETTES, default=True): cv.boolean,
        vol.Optional(ATTR_DRIVE_MODE): cv.string,
        vol.Optional("dry-run", default=False): cv.boolean,
    },
    extra=vol.REMOVE_EXTRA,  # silently drop legacy keys (ttl, preload_type, preload_lut, ...)
)


def _rgb_to_led_color(value: list[int]) -> int:
    """Convert [R, G, B] (0-255 each) to packed 8-bit LED color byte (3R 3G 2B)."""
    r, g, b = value
    return (
        ((round(r * 7 / 255)) << 5) | ((round(g * 7 / 255)) << 2) | (round(b * 3 / 255))
    )


def _ms_to_loop_delay(value: int) -> int:
    """Convert milliseconds to 4-bit loop delay units (100 ms each, 0-1500 ms)."""
    return max(0, min(15, round(value / 100)))


def _ms_to_inter_delay(value: int) -> int:
    """Convert milliseconds to 8-bit inter-delay units (100 ms each, 0-25500 ms)."""
    return max(0, min(255, round(value / 100)))


def _led_step_fields(
    n: int, *, color_default: list[int], flash_count_default: int
) -> dict:
    """Return the voluptuous field definitions for one LED step."""
    return {
        vol.Optional(f"color{n}", default=color_default): _rgb_to_led_color,
        vol.Optional(f"flash_count{n}", default=flash_count_default): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=15)
        ),
        vol.Optional(f"loop_delay{n}", default=0): vol.All(
            vol.Coerce(int), _ms_to_loop_delay
        ),
        vol.Optional(f"inter_delay{n}", default=0): vol.All(
            vol.Coerce(int), _ms_to_inter_delay
        ),
    }


SCHEMA_ACTIVATE_LED = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional("instance", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=255)
        ),
        vol.Optional("brightness", default=8): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=16)
        ),
        vol.Optional("repeats", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=255)
        ),
        **_led_step_fields(1, color_default=[255, 0, 0], flash_count_default=1),
        **_led_step_fields(2, color_default=[0, 255, 0], flash_count_default=0),
        **_led_step_fields(3, color_default=[0, 0, 255], flash_count_default=0),
    }
)

SCHEMA_ACTIVATE_BUZZER = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional("instance", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=3)
        ),
        vol.Optional("frequency_hz", default=1000): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=12000)
        ),
        vol.Optional("duration_ms", default=100): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1275)
        ),
        vol.Optional("repeats", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=255)
        ),
    }
)

SCHEMA_WRITE_NFC = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_RECORD_TYPE, default="url"): vol.In(
            ["url", "text", "mime", "ha_tag"]
        ),
        vol.Required(ATTR_CONTENT): cv.string,
        vol.Optional(ATTR_MIME_TYPE): cv.string,
    }
)

SCHEMA_PLAY_MELODY = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional("instance", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=3)
        ),
        vol.Required("notes"): vol.All(cv.string, _valid_melody),
        vol.Optional("tempo", default=120): vol.All(
            vol.Coerce(int), vol.Range(min=40, max=400)
        ),
        vol.Optional("repeats", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=255)
        ),
        vol.Optional("default_note_ms", default=200): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1275)
        ),
        vol.Optional("default_length"): vol.All(
            vol.Coerce(int), vol.In([1, 2, 4, 8, 16, 32])
        ),
    }
)


def _require_whole_number(value: Any) -> int | float | str:
    """Reject booleans and fractional numbers before integer coercion."""
    if type(value) not in (int, float, str) or (
        isinstance(value, float) and not value.is_integer()
    ):
        raise vol.Invalid("Expected a whole number")
    return value


_STORE_ID = vol.All(_require_whole_number, vol.Coerce(int), vol.Range(min=0, max=254))
_SLOT = vol.All(_require_whole_number, vol.Coerce(int), vol.Range(min=0, max=239))
_STORE_DEVICE_FIELDS = {vol.Required(ATTR_DEVICE_ID): cv.string}
SCHEMA_STORE_DEVICE = vol.Schema(_STORE_DEVICE_FIELDS)
SCHEMA_DISPLAY_STORE_SLOT = vol.Schema(
    {
        **_STORE_DEVICE_FIELDS,
        vol.Required("store_id"): _STORE_ID,
        vol.Required("slot"): _SLOT,
    }
)


def _validate_slideshow_sources(data: dict[str, Any]) -> dict[str, Any]:
    """Require source IDs exactly when the ordered mode is selected."""
    if (data["mode"] == "ordered") != bool(data["store_ids"]):
        raise vol.Invalid("Provide store IDs for ordered mode only", path=["store_ids"])
    return data


SCHEMA_CONFIGURE_SLIDESHOW = vol.Schema(
    vol.All(
        {
            **_STORE_DEVICE_FIELDS,
            vol.Required("mode"): vol.In(("legacy", "ordered")),
            vol.Optional("store_ids", default=list): vol.All(
                [_STORE_ID], vol.Length(max=8), vol.Unique()
            ),
        },
        _validate_slideshow_sources,
    )
)


def _get_entry_for_device(call: ServiceCall) -> OpenDisplayConfigEntry:
    """Return the config entry for the device targeted by a service call."""
    device_id: str = call.data[ATTR_DEVICE_ID]
    device_registry = dr.async_get(call.hass)

    if (device := device_registry.async_get(device_id)) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_device_id",
            translation_placeholders={"device_id": device_id},
        )

    mac_address = next(
        (conn[1] for conn in device.connections if conn[0] == CONNECTION_BLUETOOTH),
        None,
    )
    if mac_address is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_device_id",
            translation_placeholders={"device_id": device_id},
        )

    entry = call.hass.config_entries.async_entry_for_domain_unique_id(
        DOMAIN, mac_address
    )
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_found",
            translation_placeholders={"address": mac_address},
        )

    return entry


def _pil_to_jpeg(img: PILImage.Image) -> bytes:
    """Encode a PIL image as JPEG bytes."""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _load_image(path: str) -> PILImage.Image:
    """Load an image from disk and apply EXIF orientation."""
    image = PILImage.open(path)
    image.load()
    return ImageOps.exif_transpose(image)


def _load_image_from_bytes(data: bytes) -> PILImage.Image:
    """Load an image from bytes and apply EXIF orientation."""
    image = PILImage.open(io.BytesIO(data))
    image.load()
    return ImageOps.exif_transpose(image)


async def _async_download_image(hass: HomeAssistant, url: str) -> PILImage.Image:
    """Download an image from a URL and return a PIL Image."""
    if not url.startswith(("http://", "https://")):
        url = get_url(hass) + async_sign_path(
            hass, url, timedelta(minutes=5), use_content_user=True
        )
    session = async_get_clientsession(hass)
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            resp.raise_for_status()
            data = await resp.read()
    except (aiohttp.ClientError, TimeoutError) as err:
        # TimeoutError is not a ClientError: aiohttp raises it bare when the
        # total timeout expires, so it needs naming here to be translated.
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="media_download_error",
            translation_placeholders={"error": str(err)},
        ) from err

    return await hass.async_add_executor_job(_load_image_from_bytes, data)


# Entity domains that media_source resolves to an endless MJPEG stream.
_SNAPSHOT_DOMAINS = ("camera", "image")


async def _async_get_media_image(
    hass: HomeAssistant, media_content_id: str
) -> PILImage.Image:
    """Return a PIL Image for a media-source item.

    media_source resolves camera and image entities to their never-ending
    MJPEG proxy stream, because it resolves for media players. A panel wants
    the frame that is current now, so take a single snapshot from the entity.
    """
    domain, _, entity_id = media_content_id.removeprefix("media-source://").partition(
        "/"
    )
    if domain in _SNAPSHOT_DOMAINS:
        # Imported here, not at module level: camera imports its own
        # requirements (PyTurboJPEG) at import time, and Home Assistant only
        # installs those once camera is set up. It always is when one of its
        # entities can be picked as media, but not necessarily otherwise.
        integration = await hass.async_add_import_executor_job(
            importlib.import_module, f"homeassistant.components.{domain}"
        )
        snapshot = await integration.async_get_image(hass, entity_id)
        return await hass.async_add_executor_job(
            _load_image_from_bytes, snapshot.content
        )

    media = await async_resolve_media(hass, media_content_id, None)
    if media.path is not None:
        return await hass.async_add_executor_job(_load_image, str(media.path))
    return await _async_download_image(hass, media.url)


class _DeviceUnavailable(Exception):
    """Signals the tag was dark or dropped the link during a live send.

    Raised only when ``reraise_ble=True`` so the caller can queue the content
    for the next wake instead of surfacing an ``upload_error``.
    """


# Probe budget for a probably-asleep tag: a deadline on the whole connect (link,
# firmware version, identity, security, config). The link takes 1-3 s inside a
# wake window and the reads about as long again (plus proxy slack), so an awake
# tag connects comfortably, while a dark ESP32 (radio fully off in timer deep
# sleep) costs at most ~8 s before queuing — vs the ~40 s default budget
# (4 attempts x 10 s). Deliberately below both the 10 s wake window and the 15 s
# freshness horizon (wake_window_s + FRESHNESS_SLACK_S), so a probe triggered by
# a just-missed advert still lands inside the window it is betting on.
PROBE_CONNECT_DEADLINE_S = 8.0


async def _async_connect_and_run(
    hass: HomeAssistant,
    entry: OpenDisplayConfigEntry,
    action: Callable[[Device], Awaitable[None]],
    reraise_ble: bool = False,
    *,
    connect_deadline: float | None = None,
    ble_only: bool = False,
    error_key: str = "upload_error",
    action_error_key: Callable[[Exception], str | None] | None = None,
) -> None:
    """Open the resolved connection, run an action, and translate errors.

    When ``reraise_ble`` is set, a missing connectable device or a BLE
    connect/timeout failure raises ``_DeviceUnavailable`` instead of a
    translated ``device_not_found``/``upload_error``, so the caller can defer
    the work to the delivery queue. ``connect_deadline`` bounds the connect —
    used by the probe path to give up quickly on a likely-doomed attempt;
    ``None`` keeps the library's own budget (10 s x 4 attempts).
    ``ble_only`` requests the owner transport required for qualified writes.
    ``action_error_key`` can override the translation once an action begins.
    """
    address = entry.unique_id
    assert address is not None

    def _error_override(error: Exception) -> str | None:
        return action_error_key(error) if action_error_key is not None else None

    def _ble_unavailable() -> BaseException:
        """Build the error to raise when no connectable BLE device exists.

        Called by the transport helper only when BLE is the selected (or
        fallen-back-to) transport and the device is not connectable — a WiFi
        delivery that succeeds never reaches this.
        """
        if reraise_ble:
            return _DeviceUnavailable()
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_not_found",
            translation_placeholders={
                "address": address,
                "reason": async_address_reachability_diagnostics(
                    hass,
                    address.upper(),
                    BluetoothReachabilityIntent.CONNECTION,
                ),
            },
        )

    raw_key = entry.data.get(CONF_ENCRYPTION_KEY)
    if raw_key is not None and len(raw_key) != 32:
        _LOGGER.error(
            "%s: stored encryption key is malformed (bad length); reauthentication required",
            address,
        )
        entry.async_start_reauth(hass)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="authentication_error"
        )
    try:
        encryption_key = bytes.fromhex(raw_key) if raw_key is not None else None
    except ValueError as err:
        _LOGGER.error(
            "%s: stored encryption key is malformed (not hex); reauthentication required",
            address,
        )
        entry.async_start_reauth(hass)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="authentication_error"
        ) from err

    try:
        # Serialize all access to this tag: the device has a single link (BLE or
        # the one-client WiFi/LAN endpoint) and the library has no per-address
        # lock, so overlapping connections (two automations, or a drawcustom
        # racing an LED/buzzer/upload on the same MAC) fail with a confusing
        # upload_error. The lock is MAC-keyed — hence transport-neutral — held for
        # the full connection lifetime and released on error, so different tags
        # are not serialized against each other.
        # Same wall-clock ceiling as the queued-delivery drain: without it a
        # wedged transfer would hold the lock forever and block every later
        # operation on this MAC (the library's per-read timeouts bound normal
        # failures, but not adversarial/buggy-firmware frame streams).
        async with (
            asyncio.timeout(DELIVERY_DEADLINE_S),
            ble_connection(address, "service call"),
        ):
            await async_run_with_fallback(
                hass,
                entry,
                action,
                encryption_key=encryption_key,
                ble_unavailable=_ble_unavailable,
                connect_deadline=connect_deadline,
                ble_only=ble_only,
            )
    except (TimeoutError, OpenDisplayConnectionError, OpenDisplayTimeoutError) as err:
        if reraise_ble and isinstance(err, (BLEConnectionError, BLETimeoutError)):
            raise _DeviceUnavailable from err
        error = (
            f"operation exceeded {DELIVERY_DEADLINE_S:.0f}s deadline"
            if isinstance(err, TimeoutError)
            else str(err)
        )
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=_error_override(err) or error_key,
            translation_placeholders={"error": error},
        ) from err
    except (
        AuthenticationFailedError,
        AuthenticationRequiredError,
        Sec2KeyRequiredError,
    ) as err:
        if (translation_key := _error_override(err)) is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=translation_key,
                translation_placeholders={"error": str(err)},
            ) from err
        _LOGGER.warning(
            "%s: device rejected the encryption key (%s); reauthentication required",
            address,
            err,
        )
        entry.async_start_reauth(hass)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="authentication_error"
        ) from err
    except DriveModeSubstitutedError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="drive_mode_substituted",
            translation_placeholders={
                "drive_mode": err.requested,
                "temperature": "unknown" if err.temp_c is None else f"{err.temp_c} °C",
            },
        ) from err
    except OpenDisplayError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=_error_override(err) or error_key,
            translation_placeholders={"error": str(err)},
        ) from err


def _prepare_frame(
    img: PILImage.Image,
    config: GlobalConfig | None,
    *,
    compress: bool,
    dither_mode: DitherMode,
    fit: FitMode,
    tone: float,
    rotate: Rotation,
    use_measured_palettes: bool,
    refine_dithering: bool,
) -> tuple[tuple[bytes, bytes | None, PILImage.Image], bytes]:
    """Dither and encode a frame, plus a JPEG preview of it as the panel shows it."""
    prepared = prepare_image(
        img,
        config=config,
        dither_mode=dither_mode,
        compress=compress,
        tone=tone,
        fit=fit,
        rotate=rotate,
        use_measured_palettes=use_measured_palettes,
        dbs=refine_dithering,
    )
    preview = preview_image(prepared[2], config=config, rotate=rotate)
    return prepared, _pil_to_jpeg(preview)


def _prepare_drive_frame(
    img: PILImage.Image,
    config: GlobalConfig,
    drive_mode: str,
    *,
    dither_mode: DitherMode,
    fit: FitMode,
    rotate: Rotation,
    use_measured_palettes: bool,
) -> tuple[DriveModeImage, bytes]:
    """Encode a frame for a drive mode, plus a JPEG preview of it as the panel shows it."""
    prepared = prepare_drive_mode(
        img,
        config,
        drive_mode,
        use_measured_palettes=use_measured_palettes,
        dither_mode=dither_mode,
        fit=fit,
        rotate=rotate,
    )
    preview = preview_image(prepared.processed, config=config, rotate=rotate)
    return prepared, _pil_to_jpeg(preview)


def _check_drive_mode_options(
    drive_mode: str | None, *, tone_compression: float | None, refine_dithering: bool
) -> None:
    """Refuse options the drive-mode path cannot apply, before any work.

    Raises:
        ServiceValidationError: Tone compression or refined dithering with a drive mode.

    """
    if drive_mode is None:
        return
    for option, used in (
        (ATTR_TONE_COMPRESSION, tone_compression is not None),
        (ATTR_REFINE_DITHERING, refine_dithering),
    ):
        if used:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="drive_mode_unsupported_option",
                translation_placeholders={"option": option, "drive_mode": drive_mode},
            )


async def _async_send_image(
    hass: HomeAssistant,
    entry: OpenDisplayConfigEntry,
    img: PILImage.Image,
    *,
    device_id: str | None = None,
    dither_mode: DitherMode,
    refresh_mode: RefreshMode,
    fit: FitMode = FitMode.CONTAIN,
    tone: float = 0.0,
    rotate: Rotation = Rotation.ROTATE_0,
    use_measured_palettes: bool = True,
    refine_dithering: bool = False,
    dry_run: bool = False,
    drive_mode: str | None = None,
) -> DeliveryReceipt:
    """Upload a PIL image, delivering live or queuing it for the next wake.

    Returns a receipt describing whether the frame was delivered immediately or
    queued (for a sleeping device). Non-sleepy devices always deliver live and
    keep the original strict-failure behavior. A dry run only updates the
    preview with the dithered frame. With ``drive_mode`` the frame is encoded
    for and sent in that mode of the device's config; ``tone`` and
    ``refine_dithering`` do not apply to it (see _check_drive_mode_options).
    """
    # Split the upload into its heavy CPU half and its BLE-I/O half. The CPU
    # work (rotate + fit + dither + encode + zlib on a full frame) is offloaded
    # to an executor thread so it never blocks the event loop; only the BLE
    # transfer runs on the loop. This mirrors what device.upload_image() does
    # internally, but that call ran _prepare_image synchronously on the loop.
    config = entry.runtime_data.device_config
    display_cfg = config.displays[0] if config and config.displays else None
    # Match upload_image(): only ask prepare_image() to build compressed data
    # when the panel accepts compressed uploads (plain ZIP bit or the
    # streaming-decompression bit). upload_prepared_image() then falls back to
    # the uncompressed protocol when compressed_data is None.
    supports_compression = (
        (display_cfg.supports_zip or display_cfg.supports_streaming_decompression)
        if display_cfg
        else True
    )
    prepared: PreparedFrame
    if drive_mode is not None:
        try:
            prepared, jpeg = await hass.async_add_executor_job(
                functools.partial(
                    _prepare_drive_frame,
                    img,
                    config,
                    drive_mode,
                    dither_mode=dither_mode,
                    fit=fit,
                    rotate=rotate,
                    use_measured_palettes=use_measured_palettes,
                )
            )
        except ImageEncodingError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="drive_mode_unencodable",
                translation_placeholders={"drive_mode": drive_mode, "error": str(err)},
            ) from err
    else:
        prepared, jpeg = await hass.async_add_executor_job(
            functools.partial(
                _prepare_frame,
                img,
                config,
                compress=supports_compression,
                dither_mode=dither_mode,
                fit=fit,
                tone=tone,
                rotate=rotate,
                use_measured_palettes=use_measured_palettes,
                refine_dithering=refine_dithering,
            )
        )
    if dry_run:
        async_dispatcher_send(hass, f"{SIGNAL_IMAGE_UPDATED}_{entry.unique_id}", jpeg)
        return DeliveryReceipt(status="dry_run", expires_at=None)
    if async_display_needs_migration(hass, entry):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="needs_migration",
            translation_placeholders={"name": entry.title},
        )
    if async_display_lost_settings(hass, entry):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="settings_lost",
            translation_placeholders={"name": entry.title},
        )

    # Partial refreshes diff against the entry's tracked frame; full/fast
    # refreshes re-baseline the panel, so start a fresh state that this upload
    # seeds (etag + frame) for the next partial. The library handles all
    # fallbacks (unsupported panel, etag mismatch, firmware NACK) and expands
    # the region to the full frame on panels that require it
    # (partial_update_support=2, see OpenDisplay/Firmware#80).
    runtime = entry.runtime_data
    # A drive mode keeps the state: one that draws on a rectangle or holds
    # unchanged pixels diffs against the frame it records (py-opendisplay
    # show_prepared), and the library tells the two kinds of frame apart.
    if drive_mode is None and refresh_mode is not RefreshMode.PARTIAL:
        runtime.partial_state = PartialState()
    state = runtime.partial_state

    # The preview JPEG (built with the frame above) lets a queued frame show on
    # the image entity immediately (D6), not only after a successful delivery.

    profile = runtime.sleep_profile
    manager = runtime.delivery
    sleepy = manager is not None and profile.is_sleepy

    def _queue() -> DeliveryReceipt:
        assert manager is not None
        return manager.submit_upload(
            prepared=prepared,
            refresh_mode=refresh_mode,
            partial_state=state,
            preview_jpeg=jpeg,
            device_id=device_id,
        )

    async def _upload(device: Device) -> None:
        try:
            await async_send_prepared(
                device, prepared, refresh_mode=refresh_mode, state=state
            )
        except (
            ValueError
        ) as err:  # the device's config changed since this frame was encoded
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="drive_mode_changed",
                translation_placeholders={"drive_mode": str(drive_mode)},
            ) from err

    # Freshness gate: a probably-asleep tag will not usually answer a live
    # connect. Instead of queuing blind, spend one short connect attempt (the
    # "probe") in case the tag is actually awake: its wake adverts may have
    # been missed by the scanner, and Silabs tags advertise continuously even
    # when their power config looks sleepy. A dark ESP32 costs at most
    # ~PROBE_CONNECT_DEADLINE_S before falling back to the queue. HA drops the
    # connectable BLEDevice ~3-5 min after the last advert, so a long-dark or
    # never-seen tag short-circuits to the queue at near-zero cost (no
    # BLEDevice -> _DeviceUnavailable without any radio traffic).
    probing = False
    connect_deadline: float | None = None
    if sleepy:
        last_seen = (
            runtime.coordinator.data.last_seen if runtime.coordinator.data else None
        )
        if profile.probably_asleep(last_seen):
            if not profile.probe_before_queue:
                return _queue()
            probing = True
            connect_deadline = PROBE_CONNECT_DEADLINE_S

    try:
        await _async_connect_and_run(
            hass,
            entry,
            _upload,
            reraise_ble=sleepy,
            connect_deadline=connect_deadline,
        )
    except _DeviceUnavailable:
        # The device was dark, dropped, or refused the link; defer.
        receipt = _queue()
        if probing:
            # Race: a wake advert arriving DURING the failed probe found no
            # pending work (nothing queued yet), so no drain started. If the
            # tag now looks fresh, kick a drain instead of waiting out a full
            # sleep cycle. notify_device_seen is a no-op while one is running.
            last_seen = (
                runtime.coordinator.data.last_seen if runtime.coordinator.data else None
            )
            if not profile.probably_asleep(last_seen):
                assert manager is not None
                manager.notify_device_seen("post-probe")
        return receipt

    async_dispatcher_send(hass, f"{SIGNAL_IMAGE_UPDATED}_{entry.unique_id}", jpeg)
    return DeliveryReceipt(status="delivered", expires_at=None)


def _receipt_response(receipt: DeliveryReceipt) -> ServiceResponse:
    """Build the service response payload from a delivery receipt."""
    expires_at = (
        datetime.fromtimestamp(receipt.expires_at, tz=UTC).isoformat()
        if receipt.expires_at is not None
        else None
    )
    return {"status": receipt.status, "expires_at": expires_at}


async def _async_upload_image(call: ServiceCall) -> ServiceResponse:
    """Handle the upload_image service call."""
    entry = _get_entry_for_device(call)

    device_id: str = call.data[ATTR_DEVICE_ID]
    image_data: dict[str, Any] | str = call.data[ATTR_IMAGE]
    rotation: Rotation = call.data[ATTR_ROTATION]
    dither_mode: DitherMode = call.data[ATTR_DITHER_MODE]
    refresh_mode: RefreshMode = call.data[ATTR_REFRESH_MODE]
    fit_mode: FitMode = call.data[ATTR_FIT_MODE]
    tone_compression_pct: float | None = call.data.get(ATTR_TONE_COMPRESSION)
    # Empty means off: epaper-dithering 7 has no automatic tone mapping.
    tone_compression = (
        tone_compression_pct / 100.0 if tone_compression_pct is not None else 0.0
    )
    use_measured_palettes: bool = call.data[ATTR_USE_MEASURED_PALETTES]
    drive_mode = resolve_drive_mode(entry.runtime_data, call.data.get(ATTR_DRIVE_MODE))
    _check_drive_mode_options(
        drive_mode,
        tone_compression=tone_compression_pct,
        refine_dithering=call.data[ATTR_REFINE_DITHERING],
    )

    # A plain URL (e.g. an automation pushing a rendered snapshot) must be
    # explicitly allowlisted; media-source items are already trusted.
    if isinstance(image_data, str) and not call.hass.config.is_allowed_external_url(
        image_data
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="url_not_allowed",
            translation_placeholders={"url": image_data},
        )

    # Latest-wins for upload_image specifically: a newer upload cancels an
    # older still-running one instead of queuing behind it (an automation
    # pushing a fresh snapshot supersedes the stale one). This composes with the
    # per-MAC ble_lock without deadlocking: the cancel + await below happens
    # before _async_send_image acquires the lock, so the cancelled task releases
    # the lock (its `async with ble_lock` unwinds) before this one takes it.
    current = asyncio.current_task()
    if (prev := entry.runtime_data.upload_task) is not None and not prev.done():
        prev.cancel()
        # pylint: disable-next=home-assistant-action-swallowed-exception
        with contextlib.suppress(asyncio.CancelledError):
            await prev
    entry.runtime_data.upload_task = current

    try:
        if isinstance(image_data, str):
            pil_image = await _async_download_image(call.hass, image_data)
        else:
            pil_image = await _async_get_media_image(
                call.hass, image_data["media_content_id"]
            )

        receipt = await _async_send_image(
            call.hass,
            entry,
            pil_image,
            device_id=device_id,
            dither_mode=dither_mode,
            refresh_mode=refresh_mode,
            fit=fit_mode,
            tone=tone_compression,
            rotate=rotation,
            use_measured_palettes=use_measured_palettes,
            refine_dithering=call.data[ATTR_REFINE_DITHERING],
            drive_mode=drive_mode,
        )
        return _receipt_response(receipt)
    except asyncio.CancelledError:
        # Superseded by a newer upload (latest-wins); report it honestly rather
        # than surfacing the cancellation.
        return {"status": "superseded", "expires_at": None}
    finally:
        if entry.runtime_data.upload_task is current:
            entry.runtime_data.upload_task = None


_LOGGER = logging.getLogger(__name__)


class HADataProvider:
    """Provides HA recorder history data to odl_renderer plot elements."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the provider."""
        self._hass = hass

    async def get_history(  # noqa: D102 - shape is fixed by odl_renderer
        self,
        entity_ids: list[str],
        start: Any,
        end: Any,
    ) -> dict[str, list[dict]]:
        from functools import partial

        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states

        raw = await get_instance(self._hass).async_add_executor_job(
            partial(
                get_significant_states,
                self._hass,
                start,
                end,
                entity_ids,
                significant_changes_only=False,
                minimal_response=True,
                no_attributes=False,
            )
        )
        result: dict[str, list[dict]] = {}
        for entity_id, states in raw.items():
            if not states:
                result[entity_id] = []
                continue
            first = states[0]
            result[entity_id] = [
                {"state": first.state, "last_changed": str(first.last_changed)},
                *states[1:],
            ]
        return result


def _get_entry_for_device_id(
    hass: HomeAssistant, device_id: str
) -> OpenDisplayConfigEntry:
    """Return the config entry for a raw device_id string."""
    device_registry = dr.async_get(hass)
    if (device := device_registry.async_get(device_id)) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_device_id",
            translation_placeholders={"device_id": device_id},
        )
    mac_address = next(
        (conn[1] for conn in device.connections if conn[0] == CONNECTION_BLUETOOTH),
        None,
    )
    if mac_address is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_device_id",
            translation_placeholders={"device_id": device_id},
        )
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, mac_address)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_found",
            translation_placeholders={"address": mac_address},
        )
    return entry


async def _get_device_ids_from_label(hass: HomeAssistant, label_id: str) -> list[str]:
    device_registry = dr.async_get(hass)
    entry_ids = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}
    return [
        d.id
        for d in dr.async_entries_for_label(device_registry, label_id)
        if d.config_entries & entry_ids
    ]


async def _get_device_ids_from_area(hass: HomeAssistant, area_id: str) -> list[str]:
    device_registry = dr.async_get(hass)
    entry_ids = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}
    return [
        d.id
        for d in dr.async_entries_for_area(device_registry, area_id)
        if d.config_entries & entry_ids
    ]


async def _async_drawcustom(call: ServiceCall) -> ServiceResponse:
    """Handle the drawcustom service call."""
    hass = call.hass

    device_ids: list[str] = list(call.data["device_id"])
    for label_id in call.data["label_id"]:
        device_ids.extend(await _get_device_ids_from_label(hass, label_id))
    for area_id in call.data["area_id"]:
        device_ids.extend(await _get_device_ids_from_area(hass, area_id))

    seen: set[str] = set()
    unique_ids = [d for d in device_ids if not (d in seen or seen.add(d))]  # type: ignore[func-returns-value]
    if not unique_ids:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_targets_specified",
        )

    # The same for every target, so loaded once. A set that cannot be loaded
    # fails the whole call rather than drawing a frame with icons missing.
    icon_sets = await _async_load_icon_sets(hass, call.data["payload"])

    errors: list[str] = []
    receipts: list[DeliveryReceipt] = []
    results: dict[str, Any] = {}
    for device_id in unique_ids:
        try:
            receipt = await _drawcustom_for_device(hass, device_id, call, icon_sets)
        except (HomeAssistantError, ServiceValidationError) as err:
            errors.append(f"{device_id}: {err}")
        else:
            receipts.append(receipt)
            results[device_id] = _receipt_response(receipt)
    if errors:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="multiple_errors",
            translation_placeholders={"errors": "\n".join(errors)},
        )

    # Summarize across all targets: any queued device makes the batch "queued"
    # (with the soonest expiry); otherwise delivered (or dry_run).
    queued = [r for r in receipts if r.status == "queued" and r.expires_at is not None]
    if queued:
        status = "queued"
        expires_epoch: float | None = min(r.expires_at for r in queued)  # type: ignore[type-var]
    elif receipts and all(r.status == "dry_run" for r in receipts):
        status = "dry_run"
        expires_epoch = None
    else:
        status = "delivered"
        expires_epoch = None
    expires_at = (
        datetime.fromtimestamp(expires_epoch, tz=UTC).isoformat()
        if expires_epoch is not None
        else None
    )
    return {"status": status, "expires_at": expires_at, "results": results}


def _font_search_dirs(hass: HomeAssistant) -> list[str]:
    """Return font search directories in priority order."""
    candidates = [
        hass.config.path("www/fonts"),
        hass.config.path("media/fonts"),
        "/media/fonts",
    ]
    return [p for p in candidates if os.path.isdir(p)]


def _icon_set_prefixes(payload: list[Any]) -> list[str]:
    """Return the icon set prefixes a payload uses, other than the built-in one.

    `phu:eggs` names the set `phu`. A value without a prefix is a Material
    Design Icon and needs nothing loaded.
    """
    values: list[Any] = []
    for element in payload:
        if not isinstance(element, dict):
            continue
        if element.get("type") == "icon":
            values.append(element.get("value"))
        elif element.get("type") == "icon_sequence":
            icons = element.get("icons")
            values.extend(icons if isinstance(icons, list) else [])
    prefixes = {
        value.partition(":")[0]
        for value in values
        if isinstance(value, str) and ":" in value
    }
    return sorted(prefixes - {"", BUILTIN_ICON_SET})


async def _async_load_icon_sets(
    hass: HomeAssistant, payload: list[Any]
) -> dict[str, IconSet]:
    """Load the icon sets a payload names, keyed by the prefix it uses for them.

    The first use of a set downloads it from Iconify and converts it, which
    takes a few seconds. After that it comes from memory, and after a restart
    from Home Assistant's cache directory, which is shared with every other
    integration that renders with odl-renderer and is left out of backups.
    """
    icon_sets: dict[str, IconSet] = {}
    for prefix in _icon_set_prefixes(payload):
        try:
            icon_sets[prefix] = await load_iconify_set(
                ICON_SET_ALIASES.get(prefix, prefix),
                hass.config.cache_path("odl_renderer", "icon_sets"),
                async_get_clientsession(hass),
            )
        except ValueError:
            # Not a name an icon set can have. Left to the renderer, which
            # reports the icon as unknown like any other bad value.
            continue
        except (IconSetLoadError, ImportError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="icon_set_unavailable",
                translation_placeholders={"icon_set": prefix, "reason": str(err)},
            ) from err
    return icon_sets


async def _drawcustom_for_device(
    hass: HomeAssistant,
    device_id: str,
    call: ServiceCall,
    icon_sets: dict[str, IconSet],
) -> DeliveryReceipt:
    entry = _get_entry_for_device_id(hass, device_id)
    drive_mode = resolve_drive_mode(entry.runtime_data, call.data.get(ATTR_DRIVE_MODE))
    _check_drive_mode_options(
        drive_mode,
        tone_compression=call.data.get(ATTR_TONE_COMPRESSION),
        refine_dithering=call.data[ATTR_REFINE_DITHERING],
    )
    display = entry.runtime_data.device_config.displays[0]
    cs = display.color_scheme_enum
    color_scheme = cs if isinstance(cs, ColorScheme) else ColorScheme.from_value(cs)

    rotate: int = call.data["rotate"]
    # The payload is authored against the final on-screen orientation. The device
    # applies (base + rotate) and fits the result to its native pixel grid, so when
    # the effective rotation transposes the axes (90/270) we render the canvas
    # transposed too. That keeps the device-side fit a 1:1 no-op instead of
    # scaling/centering a mismatched-aspect image. Rotation itself is left to the
    # device (consistent with the upload_image path) rather than rotating here.
    base = display.rotation_enum
    base_deg = base.value if isinstance(base, Rotation) else 0
    if (base_deg + rotate) % 360 in (90, 270):
        gen_width, gen_height = display.pixel_height, display.pixel_width
    else:
        gen_width, gen_height = display.pixel_width, display.pixel_height

    img = await generate_image(
        width=gen_width,
        height=gen_height,
        elements=call.data["payload"],
        background=call.data["background"],
        accent_color=color_scheme.accent_color,
        session=async_get_clientsession(hass),
        data_provider=HADataProvider(hass),
        font_dirs=await hass.async_add_executor_job(_font_search_dirs, hass),
        icon_sets=icon_sets,
    )

    if call.data["dry-run"]:
        _LOGGER.info("Drawcustom dry run for device %s", device_id)

    dither_mode: DitherMode = call.data["dither"]
    refresh_mode: RefreshMode = call.data["refresh_type"]
    tone_compression_pct: float | None = call.data.get(ATTR_TONE_COMPRESSION)
    # Empty means off: epaper-dithering 7 has no automatic tone mapping.
    tone_compression = (
        tone_compression_pct / 100.0 if tone_compression_pct is not None else 0.0
    )
    use_measured_palettes: bool = call.data[ATTR_USE_MEASURED_PALETTES]

    return await _async_send_image(
        hass,
        entry,
        img,
        device_id=device_id,
        dither_mode=dither_mode,
        refresh_mode=refresh_mode,
        tone=tone_compression,
        rotate=Rotation(rotate),
        use_measured_palettes=use_measured_palettes,
        refine_dithering=call.data[ATTR_REFINE_DITHERING],
        dry_run=call.data["dry-run"],
        drive_mode=drive_mode,
    )


def _raise_if_sleeping(entry: OpenDisplayConfigEntry, device_id: str) -> None:
    """Fail fast for an immediate-only action when the tag is provably asleep.

    LED/buzzer notifications that fire hours late are worse than an error, so a
    sleeping device rejects them immediately rather than queuing.
    """
    runtime = entry.runtime_data
    profile = runtime.sleep_profile
    if not profile.is_sleepy:
        return
    last_seen = runtime.coordinator.data.last_seen if runtime.coordinator.data else None
    if profile.probably_asleep(last_seen):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_sleeping",
            translation_placeholders={"device_id": device_id},
        )


async def _async_activate_led(call: ServiceCall) -> None:
    """Handle the activate_led service call."""
    entry = _get_entry_for_device(call)
    if not entry.runtime_data.device_config.leds:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_leds",
            translation_placeholders={"device_id": call.data[ATTR_DEVICE_ID]},
        )
    _raise_if_sleeping(entry, call.data[ATTR_DEVICE_ID])
    repeats: int = call.data["repeats"]
    flash_config = LedFlashConfig(
        mode=1,
        brightness=call.data["brightness"],
        step1=LedFlashStep(
            color=call.data["color1"],
            flash_count=call.data["flash_count1"],
            loop_delay_units=call.data["loop_delay1"],
            inter_delay_units=call.data["inter_delay1"],
        ),
        step2=LedFlashStep(
            color=call.data["color2"],
            flash_count=call.data["flash_count2"],
            loop_delay_units=call.data["loop_delay2"],
            inter_delay_units=call.data["inter_delay2"],
        ),
        step3=LedFlashStep(
            color=call.data["color3"],
            flash_count=call.data["flash_count3"],
            loop_delay_units=call.data["loop_delay3"],
            inter_delay_units=call.data["inter_delay3"],
        ),
        group_repeats=None if repeats == 0 else repeats,
    )
    instance: int = call.data["instance"]

    async def _led(device: Device) -> None:
        await device.legacy.activate_led(instance, flash_config)

    await _async_connect_and_run(call.hass, entry, _led)


async def _async_activate_buzzer(call: ServiceCall) -> None:
    """Handle the activate_buzzer service call."""
    entry = _get_entry_for_device(call)
    if not entry.runtime_data.device_config.buzzers:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_buzzers",
            translation_placeholders={"device_id": call.data[ATTR_DEVICE_ID]},
        )
    _raise_if_sleeping(entry, call.data[ATTR_DEVICE_ID])
    buzz_config = BuzzerActivateConfig.single_tone(
        frequency_hz=call.data["frequency_hz"],
        duration_ms=call.data["duration_ms"],
        repeats=call.data["repeats"],
    )
    instance: int = call.data["instance"]

    async def _buzz(device: Device) -> None:
        await device.legacy.activate_buzzer(instance, buzz_config)

    await _async_connect_and_run(call.hass, entry, _buzz)


async def _async_write_nfc(call: ServiceCall) -> None:
    """Handle the write_nfc service call.

    Writes an NDEF record (URL, text, or MIME) to the device's NFC tag.
    ``ha_tag`` is a convenience record_type: the content is treated as an
    Home Assistant tag id and composed into a home-assistant.io tag URL
    before being written as a url record.
    """
    device_id: str = call.data[ATTR_DEVICE_ID]
    entry = _get_entry_for_device(call)
    device_config = entry.runtime_data.device_config
    if device_config is None or not any(
        cfg.enabled for cfg in device_config.nfc_configs
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_nfc",
            translation_placeholders={"device_id": device_id},
        )
    _raise_if_sleeping(entry, device_id)

    record_type: str = call.data[ATTR_RECORD_TYPE]
    content: str = call.data[ATTR_CONTENT]
    mime_type: str | None = call.data.get(ATTR_MIME_TYPE)

    if mime_type is not None and record_type != "mime":
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="mime_type_not_applicable",
        )

    if not content.strip():
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="nfc_content_empty",
        )

    if record_type == "ha_tag":
        tag_id = content.strip()
        content = HA_TAG_URL_PREFIX + quote(tag_id, safe="")
        record_type = "url"

    effective_mime_type: str | None = None
    if record_type == "mime":
        effective_mime_type = mime_type or "text/vcard"
        mime_bytes = effective_mime_type.encode("utf-8")
        if not 1 <= len(mime_bytes) <= 255:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="nfc_mime_type_invalid",
                translation_placeholders={"mime_type": effective_mime_type},
            )
        size = 1 + len(mime_bytes) + len(content.encode("utf-8"))
    else:
        size = len(content.encode("utf-8"))

    if size > NFC_MAX_PAYLOAD:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="nfc_content_too_long",
            translation_placeholders={
                "size": str(size),
                "max": str(NFC_MAX_PAYLOAD),
            },
        )

    async def _nfc(device: Device) -> None:
        _LOGGER.debug(
            "%s: writing NFC %s record",
            device_id,
            _NFC_RECORD_TYPE_ENUM[record_type].name,
        )
        try:
            if record_type == "url":
                await device.legacy.write_nfc_url(content)
            elif record_type == "text":
                await device.legacy.write_nfc_text(content)
            else:  # mime
                assert effective_mime_type is not None
                await device.legacy.write_nfc_mime(effective_mime_type, content)
        except NfcNotSupportedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="nfc_not_supported",
                translation_placeholders={"device_id": device_id},
            ) from err
        except NfcWriteError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="nfc_write_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    await _async_connect_and_run(call.hass, entry, _nfc)


async def _async_play_melody(call: ServiceCall) -> None:
    """Handle the play_melody service call."""
    entry = _get_entry_for_device(call)
    if not entry.runtime_data.device_config.buzzers:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_buzzers",
            translation_placeholders={"device_id": call.data[ATTR_DEVICE_ID]},
        )
    _raise_if_sleeping(entry, call.data[ATTR_DEVICE_ID])
    try:
        buzz_config = BuzzerActivateConfig.melody(
            call.data["notes"],
            tempo=call.data["tempo"],
            repeats=call.data["repeats"],
            default_ms=call.data["default_note_ms"],
            default_length=call.data.get("default_length"),
        )
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_melody",
            translation_placeholders={"error": str(err)},
        ) from err
    instance: int = call.data["instance"]

    async def _buzz(device: Device) -> None:
        await device.legacy.activate_buzzer(instance, buzz_config)

    await _async_connect_and_run(call.hass, entry, _buzz)


type _StoreWrite = Callable[[Awaitable[object]], Awaitable[None]]


async def _async_run_store_action[T](
    call: ServiceCall,
    action: Callable[[Any, Any, _StoreWrite], Awaitable[T]],
    *,
    ble_only: bool = False,
) -> T:
    """Discover qualified stores and perform an action on the same connection."""
    entry = _get_entry_for_device(call)
    _raise_if_sleeping(entry, call.data[ATTR_DEVICE_ID])
    result: T
    awaiting_ack = False

    async def _write(operation: Awaitable[object]) -> None:
        nonlocal awaiting_ack
        # The SDK does not expose when the request reaches the device.
        awaiting_ack = True
        await operation
        awaiting_ack = False

    def _action_error_key(error: Exception) -> str | None:
        if not awaiting_ack:
            return None
        # The SDK can report a protocol or session error after sending the
        # request. Typed command refusals and preconditions prove failure.
        definite_errors = (
            ClaimModeError,
            FrameTooLongError,
            getattr(opendisplay, "StoreDiscoveryRequiredError", ()),
            getattr(opendisplay, "StoreNotSupportedError", ()),
            getattr(opendisplay, "StoreRefusedError", ()),
        )
        if isinstance(error, definite_errors):
            return None
        return "store_outcome_unknown"

    async def _run(device: Device) -> None:
        nonlocal result
        # Qualified stores were added after the minimum py-opendisplay release.
        stores = getattr(device, "stores", None)
        if stores is None or (directory := await stores.discover()) is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="qualified_stores_not_supported",
            )
        try:
            result = await action(stores, directory, _write)
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="store_operation_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    await _async_connect_and_run(
        call.hass,
        entry,
        _run,
        ble_only=ble_only,
        error_key="store_operation_failed",
        action_error_key=_action_error_key,
    )
    return result


def _slideshow_supported(directory: Any) -> bool:
    """Check whether qualified slideshow support was discovered."""
    capability = getattr(getattr(opendisplay, "StoreCapability", None), "SLIDESHOW", 0)
    return bool(directory.capabilities & capability)


def _require_slideshow(directory: Any, *features: Any) -> None:
    """Require the device capability and the relevant library feature."""
    if not _slideshow_supported(directory) or any(
        feature is None for feature in features
    ):
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="slideshow_not_supported"
        )


def _require_store_id(directory: Any, store_id: int) -> None:
    """Validate a configured location ID before using it."""
    if store_id not in directory.ids:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="store_not_found",
            translation_placeholders={"store_id": str(store_id)},
        )


def _store_enum_value(value: Enum | int) -> str | int:
    """Name known wire values and preserve unknown wire codes."""
    return value.name.lower() if isinstance(value, Enum) else value


async def _async_list_stores(call: ServiceCall) -> ServiceResponse:
    """List configured store locations and their current availability."""

    async def _list(
        stores: Any, directory: Any, _write: _StoreWrite
    ) -> ServiceResponse:
        info = [await stores.info(store_id) for store_id in directory.ids]
        return {
            "stores": [
                {
                    "store_id": store.id,
                    "backend": _store_enum_value(store.backend),
                    "location": _store_enum_value(store.location),
                    "state": _store_enum_value(store.state),
                    "slot_count": store.slot_count,
                }
                for store in info
            ],
            "slideshow_supported": _slideshow_supported(directory),
        }

    return await _async_run_store_action(call, _list)


async def _async_display_store_slot(call: ServiceCall) -> None:
    """Queue a display operation on an explicitly selected store and slot."""
    store_id: int = call.data["store_id"]
    slot: int = call.data["slot"]

    async def _display(stores: Any, directory: Any, write: _StoreWrite) -> None:
        _require_store_id(directory, store_id)
        info = await stores.info(store_id)
        if (ref := info.ref) is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="store_unavailable",
                translation_placeholders={"store_id": str(store_id)},
            )
        await write(stores.display(ref, slot))

    await _async_run_store_action(call, _display, ble_only=True)


async def _async_get_slideshow(call: ServiceCall) -> ServiceResponse:
    """Read source order, cursor, and completed draw from the device."""

    async def _get(stores: Any, directory: Any, _write: _StoreWrite) -> ServiceResponse:
        operation = getattr(stores, "slideshow_info", None)
        _require_slideshow(directory, operation)
        status = await operation()
        cursor = status.cursor
        glass = status.glass
        return {
            "mode": status.preference.mode.name.lower(),
            "store_ids": list(status.preference.ids),
            "cursor": {"store_id": cursor.ref.id, "slot": cursor.slot}
            if cursor
            else None,
            "glass": {
                "store_id": glass.ref.id,
                "slot": glass.slot,
                "digest": glass.digest,
                "fingerprint": glass.fingerprint,
            }
            if glass
            else None,
        }

    return await _async_run_store_action(call, _get)


async def _async_configure_slideshow(call: ServiceCall) -> None:
    """Persist explicitly chosen slideshow sources on the device."""
    store_ids = tuple(call.data["store_ids"])

    async def _configure(stores: Any, directory: Any, write: _StoreWrite) -> None:
        operation = getattr(stores, "configure_slideshow", None)
        mode_type = getattr(opendisplay, "SlideshowMode", None)
        preference_type = getattr(opendisplay, "SlideshowPreference", None)
        _require_slideshow(directory, operation, mode_type, preference_type)
        for store_id in store_ids:
            _require_store_id(directory, store_id)
        mode = mode_type[call.data["mode"].upper()]
        await write(operation(preference_type(mode, store_ids)))

    await _async_run_store_action(call, _configure, ble_only=True)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register OpenDisplay services."""
    hass.services.async_register(
        DOMAIN,
        "upload_image",
        _async_upload_image,
        schema=SCHEMA_UPLOAD_IMAGE,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "drawcustom",
        _async_drawcustom,
        schema=SCHEMA_DRAWCUSTOM,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, "activate_led", _async_activate_led, schema=SCHEMA_ACTIVATE_LED
    )
    hass.services.async_register(
        DOMAIN, "activate_buzzer", _async_activate_buzzer, schema=SCHEMA_ACTIVATE_BUZZER
    )
    hass.services.async_register(
        DOMAIN, "write_nfc", _async_write_nfc, schema=SCHEMA_WRITE_NFC
    )
    hass.services.async_register(
        DOMAIN, "play_melody", _async_play_melody, schema=SCHEMA_PLAY_MELODY
    )
    hass.services.async_register(
        DOMAIN,
        "list_stores",
        _async_list_stores,
        schema=SCHEMA_STORE_DEVICE,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "display_store_slot",
        _async_display_store_slot,
        schema=SCHEMA_DISPLAY_STORE_SLOT,
    )
    hass.services.async_register(
        DOMAIN,
        "get_slideshow",
        _async_get_slideshow,
        schema=SCHEMA_STORE_DEVICE,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "configure_slideshow",
        _async_configure_slideshow,
        schema=SCHEMA_CONFIGURE_SLIDESHOW,
    )
