"""Integration for OpenDisplay e-paper displays."""

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.components.bluetooth import (
    BluetoothReachabilityIntent,
    async_address_reachability_diagnostics,
    async_ble_device_from_address,
    async_set_fallback_availability_interval,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.typing import ConfigType

from opendisplay import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    BLETimeoutError,
    ColorScheme,
    GlobalConfig,
    OpenDisplayError,
    PartialState,
    Sec2KeyRequiredError,
    connect,
)
from opendisplay.models.config_json import config_from_json
from opendisplay.protocol import parse_config_response, serialize_config

from .ble_lock import async_get_ble_lock, ble_connection
from .const import (
    CONF_CACHED_STATE,
    CONF_ENCRYPTION_KEY,
    CONF_LAN_ONLY,
    CONF_RESTORE_SETTINGS,
    DOMAIN,
    SETUP_DEADLINE_S,
)
from .coordinator import OpenDisplayCoordinator
from .delivery import DeliveryManager
from .keystore import EntryKeyStore
from .repairs import (
    MigrationFailedError,
    MigrationUnavailableError,
    async_restore_settings,
    async_update_needs_migration_issue,
    async_update_settings_lost_issue,
)
from .services import async_setup_services
from .sleep import SleepProfile
from .transport import last_mdns_sighting, resolve_transport

if TYPE_CHECKING:
    from opendisplay.models import FirmwareVersion

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

BASE_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.IMAGE,
    Platform.SELECT,
    Platform.SENSOR,
]
FLEX_PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.UPDATE,
]


@dataclass
class OpenDisplayRuntimeData:
    """Runtime data for an OpenDisplay config entry."""

    coordinator: OpenDisplayCoordinator
    firmware: FirmwareVersion
    device_config: GlobalConfig
    is_flex: bool
    # Resolved deep-sleep behavior (options + device power config).
    sleep_profile: SleepProfile
    # Serializes every BLE connection to this tag. Process-global per-MAC
    # (ble_lock.py), so the same lock object is shared across every connect site
    # and survives entry reloads. The device exposes a single BLE link with no
    # per-address lock in the library, so drawcustom/upload_image, LED, buzzer
    # and OTA must not open overlapping connections or they race and surface a
    # confusing upload_error. Required (no default) so a future construction
    # can't silently mint a private, non-shared lock and recreate this bug.
    ble_lock: asyncio.Lock
    upload_task: asyncio.Task | None = None
    # Tracks the last uploaded frame + etag for differential partial updates
    # (0x76). Replaced with a fresh instance on every full/fast refresh so the
    # next partial diffs against the frame actually on the panel.
    partial_state: PartialState = field(default_factory=PartialState)
    # Set when the entry was set up from cache without connecting; the delivery
    # manager re-reads firmware/config at the next wake and refreshes the cache.
    config_resync_pending: bool = False
    # Owns queued work delivered at the next wake (set in async_setup_entry).
    delivery: DeliveryManager | None = None
    # Monotonic timestamp of the last mDNS sighting (fed by the zeroconf config
    # step). Drives the WiFi-vs-BLE transport choice (see transport.py); None
    # until the device is first seen via mDNS.
    mdns_last_seen: float | None = None
    # Label of the transport the most recent delivery completed over
    # ("wifi"/"ble"); surfaced in diagnostics. None until a delivery runs.
    last_transport: str | None = None
    # The Firmware_Unified release board READ_IDENT reports (3.1.0 on), which names
    # the file a 3.x update takes. None on older firmware or a non-release build.
    board: str | None = None
    # Whether OpenDisplay firmware updates may be offered (py-opendisplay
    # profile.permissions, OpenDisplay standard § 11.7): False for a display that
    # runs third-party firmware (READ_IDENT fw_target 0x80).
    firmware_update_offered: bool = True
    # None outside a 3.x firmware install. During one, whether the device advertised
    # a reboot: the install reloads the entry once when it ends, so the reboot it
    # causes does not reload it a second time.
    install_rebooted: bool | None = None
    # The drive mode the "Display mode" select picked for uploads (select.py); None
    # is the default, the ordinary upload path. A service call can override it.
    drive_mode: str | None = None
    # Starts the move of a 2.x ESP32 display to firmware 3 over USB with the board and
    # port the repair flow asked for; returns whether it started. Set by the update
    # entity while it offers that move (update.py), else None.
    start_esp_usb_move: Callable[[str, str], bool] | None = None


type OpenDisplayConfigEntry = ConfigEntry[OpenDisplayRuntimeData]


@dataclass
class _CachedState:
    """Device state restored from ``entry.data`` for setup-without-connect."""

    firmware: FirmwareVersion
    is_flex: bool
    device_config: GlobalConfig
    landing_url: str | None
    board: str | None = None
    firmware_update_offered: bool = True


def _load_cache(entry: OpenDisplayConfigEntry) -> _CachedState | None:
    """Rebuild cached device state from the config entry, or None if absent."""
    raw = entry.data.get(CONF_CACHED_STATE)
    if not raw:
        return None
    try:
        device_config = parse_config_response(
            bytes.fromhex(raw["config_tlv"]), require_display=False
        )
        return _CachedState(
            firmware=raw["firmware"],
            is_flex=raw["is_flex"],
            device_config=device_config,
            landing_url=raw.get("landing_url"),
            board=raw.get("board"),
            # Absent in caches written before 8.8.0: OpenDisplay firmware then.
            firmware_update_offered=raw.get("firmware_update_offered", True),
        )
    except KeyError, ValueError, TypeError, OpenDisplayError:
        return None


def _write_cache(
    hass: HomeAssistant,
    entry: OpenDisplayConfigEntry,
    device_config: GlobalConfig,
    firmware: FirmwareVersion,
    is_flex: bool,
    landing_url: str | None,
    board: str | None,
    firmware_update_offered: bool = True,
) -> None:
    """Persist the device state needed to set up the entry without connecting.

    Called after every successful interrogation (setup and, later, wake-time
    resync). Writes only when the meaningful contents changed so we don't churn
    the config-entry store on every reload.
    """
    payload: dict[str, Any] = {
        # The config as the device sends it, read back by the same parser as a
        # live read. Not the config JSON, an exchange format whose names change.
        "config_tlv": serialize_config(device_config).hex(),
        "firmware": dict(firmware),
        "is_flex": is_flex,
        "landing_url": landing_url,
        "board": board,
        "firmware_update_offered": firmware_update_offered,
    }
    existing = entry.data.get(CONF_CACHED_STATE)
    if existing is not None and all(
        existing.get(key) == value for key, value in payload.items()
    ):
        return
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_CACHED_STATE: {**payload, "cached_at": time.time()}},
    )


def _cache_setup_if_sleepy(
    entry: OpenDisplayConfigEntry,
) -> _CachedState | None:
    """Return cached state iff it exists and resolves to a sleepy device."""
    cached = _load_cache(entry)
    if cached is None:
        return None
    profile = SleepProfile.from_entry(entry, cached.device_config)
    if not profile.is_sleepy:
        return None
    return cached


def _get_encryption_key(entry: OpenDisplayConfigEntry) -> bytes | None:
    """Return the encryption key bytes from entry data, or None."""
    raw = entry.data.get(CONF_ENCRYPTION_KEY)
    if raw is None:
        return None
    if len(raw) != 32:
        _LOGGER.error(
            "%s: stored encryption key is malformed (bad length); reauthentication required",
            entry.unique_id,
        )
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="authentication_error",
        )
    try:
        return bytes.fromhex(raw)
    except ValueError as err:
        _LOGGER.error(
            "%s: stored encryption key is malformed (not hex); reauthentication required",
            entry.unique_id,
        )
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="authentication_error",
        ) from err


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the OpenDisplay integration."""
    async_setup_services(hass)
    return True


# After a move the display may refuse writes for a while (redrawing its panel).
RESTORE_RETRY_S = 30.0
RESTORE_ATTEMPTS = 3


@callback
def _clear_restore_mark(hass: HomeAssistant, entry: OpenDisplayConfigEntry) -> None:
    data = {k: v for k, v in entry.data.items() if k != CONF_RESTORE_SETTINGS}
    hass.config_entries.async_update_entry(entry, data=data)


async def _async_restore_after_move(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> None:
    """Write the cached settings back after a move over USB lost them, then reload.

    The user asked for the move, so the settings they had come back without another
    question; settings that need the user (untested or blocked drive data) are left
    to the repair, as is a display that does not answer after a few tries.
    """
    for attempt in range(RESTORE_ATTEMPTS):
        if attempt:
            await asyncio.sleep(RESTORE_RETRY_S)
        try:
            restored = await async_restore_settings(hass, entry)
        except MigrationUnavailableError:
            continue
        except MigrationFailedError as err:
            _LOGGER.info(
                "%s: settings not restored after the move (%s); the repair asks",
                entry.unique_id,
                err,
            )
            break
        _clear_restore_mark(hass, entry)
        if restored:
            _LOGGER.info("%s: settings restored after the move", entry.unique_id)
            hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    _clear_restore_mark(hass, entry)


async def async_setup_entry(hass: HomeAssistant, entry: OpenDisplayConfigEntry) -> bool:
    """Set up OpenDisplay from a config entry.

    A reachable device is interrogated live (firmware + config) and the result
    cached. When the device is dark and the cache says it is a deep-sleeping
    tag, the entry is set up entirely from cache without connecting; the
    delivery manager re-reads it at the next wake. Any other unreachable case
    preserves the original ConfigEntryNotReady/ConfigEntryAuthFailed behavior.
    """
    address = entry.unique_id
    if TYPE_CHECKING:
        assert address is not None

    addressing: dict[str, Any]
    lan_only = bool(entry.data.get(CONF_LAN_ONLY))
    if lan_only:
        transport = resolve_transport(entry)
        if transport.host is None:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="setup_connection_error",
                translation_placeholders={
                    "error": "LAN-only entry has no configured host"
                },
            )
        ble_device = None
        addressing = {
            "host": transport.host,
            "port": transport.port,
            "tls": transport.tls,
        }
    else:
        ble_device = async_ble_device_from_address(hass, address, connectable=True)
        addressing = {"address": address, "ble_device": ble_device}
    from_cache = False
    settings_lost = False

    if ble_device is None and not lan_only:
        cached = _cache_setup_if_sleepy(entry)
        if cached is None:
            raise ConfigEntryNotReady(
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
        fw = cached.firmware
        is_flex = cached.is_flex
        device_config = cached.device_config
        landing_url = cached.landing_url
        board = cached.board
        firmware_update_offered = cached.firmware_update_offered
        from_cache = True
    else:
        encryption_key = _get_encryption_key(entry)
        try:
            # Bound the active connect (connect + interrogate + firmware read) so a
            # wedged BLE link can't stall setup forever; a breach is treated like
            # any other connect failure below (sleepy-cache fallback / retry).
            async with asyncio.timeout(SETUP_DEADLINE_S):
                async with (
                    ble_connection(address, "setup interrogation"),
                    connect(
                        **addressing,
                        encryption_key=encryption_key,
                        # Lets the library replace a key migrated from 2.x (§ 10.5).
                        key_store=EntryKeyStore(hass, entry),
                    ) as device,
                ):
                    fw = device.profile.firmware
                    is_flex = device.legacy.is_flex
                    stored_config = device.config.cached
                    # Capture while connected: landing_url() reads the advertised name,
                    # and the config, so a display without one has none.
                    landing_url = (
                        device.legacy.landing_url()
                        if stored_config is not None and not lan_only
                        else None
                    )
                    needs_migration = device.profile.needs_migration
                    ident = device.profile.ident
                    board = ident.board if ident is not None else None
                    firmware_update_offered = (
                        not lan_only and device.profile.permissions.firmware_update
                    )
        except (
            AuthenticationFailedError,
            AuthenticationRequiredError,
            Sec2KeyRequiredError,
        ) as err:
            _LOGGER.warning(
                "%s: device rejected the encryption key during setup (%s); "
                "reauthentication required",
                address,
                err,
            )
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="authentication_error",
            ) from err
        except (
            BLEConnectionError,
            BLETimeoutError,
            OpenDisplayError,
            OSError,
        ) as err:
            cached = _cache_setup_if_sleepy(entry)
            if cached is None:
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN,
                    translation_key="setup_connection_error",
                    translation_placeholders={"error": str(err)},
                ) from err
            fw = cached.firmware
            is_flex = cached.is_flex
            device_config = cached.device_config
            landing_url = cached.landing_url
            board = cached.board
            firmware_update_offered = cached.firmware_update_offered
            from_cache = True
        else:
            settings_lost = stored_config is None
            if stored_config is not None:
                device_config = stored_config
            elif (lost := _load_cache(entry)) is not None:
                # It had a config before: a 2.x nRF52840 moved to firmware 3 over USB
                # loses it. Run on the cached one and say so; never configured is an error.
                device_config = lost.device_config
                landing_url = lost.landing_url
            else:
                raise ConfigEntryError(
                    translation_domain=DOMAIN,
                    translation_key="device_not_configured",
                )
            async_update_needs_migration_issue(hass, entry, needs_migration)
            async_update_settings_lost_issue(hass, entry, settings_lost)

    # Imported here rather than at module scope because update.py imports from
    # this module — a top-level import would be circular. Sharing the formatter
    # keeps the device registry and the update entity from disagreeing about the
    # version, which is what makes an update appear permanently pending.
    from .update import _format_firmware_version

    profile = SleepProfile.from_entry(entry, device_config)
    coordinator = OpenDisplayCoordinator(hass, address, device_config.binary_inputs)

    manufacturer = device_config.manufacturer
    display = device_config.displays[0]
    color_scheme_enum = display.color_scheme_enum
    color_scheme = (
        color_scheme_enum.name
        if isinstance(color_scheme_enum, ColorScheme)
        else str(color_scheme_enum)
    )
    size = (
        f'{display.screen_diagonal_inches:.1f}"'
        if display.screen_diagonal_inches is not None
        else f"{display.pixel_width}x{display.pixel_height}"
    )
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, address)} if lan_only else set(),
        connections={(CONNECTION_BLUETOOTH, address)},
        manufacturer=manufacturer.manufacturer_name,
        model=f"{size} {color_scheme}",
        sw_version=_format_firmware_version(fw["major"], fw["minor"], fw.get("patch")),
        hw_version=f"{manufacturer.board_type_name or manufacturer.board_type}"
        if is_flex
        else None,
        configuration_url=landing_url,
    )

    entry.runtime_data = OpenDisplayRuntimeData(
        coordinator=coordinator,
        firmware=fw,
        device_config=device_config,
        is_flex=is_flex,
        sleep_profile=profile,
        ble_lock=async_get_ble_lock(address),
        config_resync_pending=from_cache,
        mdns_last_seen=last_mdns_sighting(hass, address),
        board=board,
        firmware_update_offered=firmware_update_offered,
    )

    if not from_cache and entry.data.get(CONF_RESTORE_SETTINGS):
        if settings_lost and _get_encryption_key(entry) is None:
            entry.async_create_background_task(
                hass,
                _async_restore_after_move(hass, entry),
                f"{DOMAIN} restore settings after the move",
            )
        else:
            _clear_restore_mark(hass, entry)

    # Persist a fresh interrogation so the next dark startup can set up from
    # cache; skip when we just loaded from cache (nothing new to store).
    if not from_cache:
        _write_cache(
            hass,
            entry,
            device_config,
            fw,
            is_flex,
            landing_url,
            board,
            firmware_update_offered,
        )

    # Keep entities available across sleep cycles: without this, any sleep
    # interval longer than the ~5 min staleness horizon flaps everything
    # unavailable once per cycle.
    if profile.is_sleepy:
        async_set_fallback_availability_interval(
            hass, address, profile.availability_interval
        )

    manager = DeliveryManager(hass, entry)
    entry.runtime_data.delivery = manager

    await hass.config_entries.async_forward_entry_setups(
        entry, _get_platforms(entry.runtime_data)
    )
    entry.async_on_unload(coordinator.async_start())
    manager.async_start()

    if from_cache:
        # Re-read firmware/config on the next wake and refresh the cache.
        manager.request_config_resync()

    @callback
    def _schedule_reboot_reload() -> None:
        """React to the device's advertised reboot edge.

        For sleepy devices the firmware's unpersisted reboot flag makes every
        wake look like a reboot, and a reconnecting reload races the wake
        window; route to an opportunistic config resync instead. Non-sleepy
        devices keep the reload behavior. A firmware install reloads by itself.
        """
        runtime = entry.runtime_data
        if runtime.install_rebooted is not None:
            runtime.install_rebooted = True
        elif profile.is_sleepy:
            manager.request_config_resync()
        else:
            hass.async_create_task(_async_reload_after_reboot(hass, entry))

    entry.async_on_unload(coordinator.async_subscribe_reboot(_schedule_reboot_reload))

    return True


def _get_platforms(runtime_data: OpenDisplayRuntimeData) -> list[Platform]:
    """Return the platforms to set up for this device."""
    return list(FLEX_PLATFORMS if runtime_data.is_flex else BASE_PLATFORMS)


async def _async_reload_after_reboot(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> None:
    """Re-read firmware/config after a device reboot by reloading the entry.

    Triggered by the coordinator when the advertised reboot flag goes
    False -> True. Reloading re-runs async_setup_entry, which reconnects (clearing
    the device's reboot flag), re-reads firmware + config, and rebuilds device
    info and platforms. Defers until any in-flight BLE operation on this tag
    (upload, drawcustom, LED, buzzer, OTA) finishes so an unrelated reboot
    detection does not tear the connection out from under it.
    """
    runtime = entry.runtime_data
    if runtime is not None:
        # Wait for any in-flight BLE op to release the link, then reload. We only
        # drain (acquire/release) rather than hold the lock across the reload:
        # async_reload unloads the entry, and async_unload_entry acquires the
        # same lock, so holding it here would deadlock the reload.
        async with runtime.ble_lock:
            pass
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> bool:
    """Migrate an entry to the current version.

    1.2: the setup cache holds the config bytes instead of config JSON (#199).
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        data = dict(entry.data)
        cached = data.get(CONF_CACHED_STATE)
        if cached and "config" in cached:
            cached = dict(cached)
            try:
                # py-opendisplay reads the JSON of any version, field names included.
                config = config_from_json(cached.pop("config"))
                cached["config_tlv"] = serialize_config(config).hex()
            except AttributeError, KeyError, TypeError, ValueError, OpenDisplayError:
                del data[CONF_CACHED_STATE]  # the next live setup writes a new one
            else:
                data[CONF_CACHED_STATE] = cached
        hass.config_entries.async_update_entry(entry, data=data, minor_version=2)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> bool:
    """Unload a config entry."""
    runtime = entry.runtime_data
    # Cancel pending deadline timers and any in-flight delivery task, then abort
    # an in-flight image upload quickly so unload is not blocked on a long BLE
    # transfer, then wait for any other in-flight BLE op (LED, buzzer, OTA,
    # drawcustom) to release the link before tearing the entry down.
    if runtime.delivery is not None:
        await runtime.delivery.async_shutdown()
    if (task := runtime.upload_task) and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    async with runtime.ble_lock:
        pass

    return await hass.config_entries.async_unload_platforms(
        entry, _get_platforms(runtime)
    )
