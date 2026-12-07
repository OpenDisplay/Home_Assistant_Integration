"""Firmware update entity for OpenDisplay devices."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
import hashlib
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Final

import aiohttp
from awesomeversion import AwesomeVersion
from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
import homeassistant.util.dt as dt_util
from homeassistant.util.hass_dict import HassKey

from opendisplay import GlobalConfig, Sec2KeyRequiredError, connect
from opendisplay.device import OpenDisplayDevice
from opendisplay.exceptions import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    OpenDisplayError,
    OTAError,
)
from opendisplay.firmware import (
    ReleaseManifest,
    UpdateOutcome,
    update as firmware_update,
)
from opendisplay.firmware.download import DownloadError, ReleaseDownloader
from opendisplay.models.enums import ICType
from opendisplay.models.firmware import (
    FirmwareVersion,
    firmware_ota_asset,
    firmware_release_repo,
)
from opendisplay.ota import perform_silabs_ota
from opendisplay.panels import PanelDatabase, plan_move

from . import OpenDisplayConfigEntry, _get_encryption_key
from .ble_lock import ble_connection
from .const import CONF_GITHUB_TOKEN, DOMAIN
from .entity import OpenDisplayEntity
from .keystore import EntryKeyStore

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
# GitHub unauthenticated API allows 60 requests/hour per public IP (5,000 with a
# token); 6h interval = 4 req/day per firmware repo, as responses are shared.
SCAN_INTERVAL = timedelta(hours=6)

# Wall-clock ceiling on the BLE portion of an OTA (DFU trigger + AppLoader flash).
# perform_silabs_ota retries the connection internally, so a device that keeps
# half-connecting could otherwise hold the per-MAC BLE lock indefinitely. Sized
# for a full flash over a slow link; a breach is a genuine failure, not a healthy
# transfer. The firmware download runs outside this (its own aiohttp timeout).
OTA_INSTALL_DEADLINE_S = 600.0

_GITHUB_LATEST = "https://api.github.com/repos/{repo}/releases/latest"
_GITHUB_RELEASE = "https://api.github.com/repos/{repo}/releases/tags/{tag}"
_GITHUB_HEADERS = {"Accept": "application/vnd.github+json"}

# Every device on the same firmware repo asks GitHub the same question, so one
# response serves them all for this long (well under SCAN_INTERVAL). Without
# it, N devices cost N requests per scan and at startup.
_GITHUB_CACHE_TTL_S = 3600.0


@dataclass
class _GitHubCache:
    """GitHub API responses shared by all OpenDisplay entries, keyed by URL."""

    responses: dict[str, tuple[float, dict[str, Any]]] = field(default_factory=dict)
    locks: defaultdict[str, asyncio.Lock] = field(
        default_factory=lambda: defaultdict(asyncio.Lock)
    )


_GITHUB_CACHE: HassKey[_GitHubCache] = HassKey(f"{DOMAIN}_github_cache")


class GitHubRateLimitedError(HomeAssistantError):
    """GitHub refused a request because the API rate limit is used up."""


def _github_token(hass: HomeAssistant, entry: OpenDisplayConfigEntry) -> str | None:
    """Return the GitHub token: this entry's, else any other OpenDisplay entry's.

    The rate limit is per network, not per device, so a household with many
    displays should not have to paste the same token into every entry.
    """
    for candidate in (entry, *hass.config_entries.async_entries(DOMAIN)):
        if token := candidate.options.get(CONF_GITHUB_TOKEN):
            return token
    return None


def _rate_limited_error(headers: Mapping[str, str]) -> GitHubRateLimitedError:
    """Build the rate-limit error from GitHub's x-ratelimit-* headers."""
    reset = headers.get("x-ratelimit-reset", "")
    reset_at = (
        dt_util.as_local(dt_util.utc_from_timestamp(int(reset))).strftime("%H:%M")
        if reset.isdigit()
        else "unknown"
    )
    return GitHubRateLimitedError(
        translation_domain=DOMAIN,
        translation_key="github_rate_limited",
        translation_placeholders={
            "limit": headers.get("x-ratelimit-limit", "?"),
            "reset": reset_at,
        },
    )


async def _async_github_json(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry, url: str
) -> dict[str, Any]:
    """GET a GitHub API URL, authenticated when a token is set, cached briefly."""
    cache = hass.data.setdefault(_GITHUB_CACHE, _GitHubCache())
    async with cache.locks[url]:
        if (hit := cache.responses.get(url)) and hit[0] > time.monotonic():
            return hit[1]
        headers = dict(_GITHUB_HEADERS)
        if token := _github_token(hass, entry):
            headers["Authorization"] = f"Bearer {token}"
        session = async_get_clientsession(hass)
        async with session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)
        ) as resp:
            if (
                resp.status in (403, 429)
                and resp.headers.get("x-ratelimit-remaining") == "0"
            ):
                raise _rate_limited_error(resp.headers)
            resp.raise_for_status()
            data: dict[str, Any] = await resp.json()
        cache.responses[url] = (time.monotonic() + _GITHUB_CACHE_TTL_S, data)
        return data


# BLE OTA install is only offered for ICs where it completes reliably over an
# ESPHome Bluetooth proxy — the usual HA OS path. EFR32BG22 (Silabs AppLoader)
# does. nRF Legacy DFU does NOT: verified end-to-end, the device receives the
# full, CRC-valid image but the final activate/commit write is unreliable over a
# proxy and strands the device in the bootloader (it works over a *direct*
# connection). So nRF firmware must be flashed directly / via USB-UF2, and OTA
# install is not offered for it here — only release-note visibility.
_OTA_INSTALL_IC_TYPES = {ICType.EFR32BG22}

# Firmware 3.x comes from one repo for every chip, and its manifest names each board's files.
_UNIFIED_REPO = "OpenDisplay/Firmware_Unified"
# A 3.x display is updated only once it reports its release board (3.1.0 on,
# Firmware_Unified#107): several boards share a chip, so the board names the file.
# 3.0.x reports none, and on ESP32 it reported 3.0.0 whatever it ran
# (Firmware_Unified#103); such a display is moved to 3.1 outside Home Assistant once.
# SMP over a proxy, the reboot and a panel redraw (the library allows 180 s for the
# reboot alone), then a second SMP link to read the running slot.
V3_INSTALL_DEADLINE_S = 900.0


class _ReleaseUnusableError(HomeAssistantError):
    """The release has no file this display takes, or the file did not check out."""

    def __init__(self, version: str, reason: str) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key="firmware_release_unusable",
            translation_placeholders={"version": version, "reason": reason},
        )


def _same_major(version: str, other: str) -> bool:
    """Whether two firmware versions share a major version (``v`` prefix allowed)."""
    return AwesomeVersion(version).major == AwesomeVersion(other).major


# A 2.x display moves to firmware 3 with the release file its manifest names
# (ReleaseManifest.move_from_2x; today a BG22, over the AppLoader). The stored config
# survives but has no drive data for its panel, which the repair in repairs.py then
# adds; so the move is offered only where that repair can work.
_MOVE_MAJOR: Final = 3
_MOVE_SUMMARY = (
    "This moves the display to firmware 3. Afterwards it stays blank until you confirm "
    'the repair "cannot draw its panel" under Settings → Repairs, which adds the drive '
    "data for its panel ({panel_name})."
)


def _move_candidate(firmware: FirmwareVersion) -> bool:
    """Whether a display may be offered a move to firmware 3: it runs 2.x.

    Whether its chip can move over Bluetooth is the release manifest's answer.
    """
    return firmware["major"] == 2


def _move_panel_name(config: GlobalConfig, firmware: FirmwareVersion) -> str | None:
    """Return the panel the repair will add drive data for after the move to ``firmware``.

    None when it could not. Loads the panel database from disk: run it in the executor.
    """
    plan = plan_move(config, PanelDatabase.load(), firmware=firmware)
    if not plan.needed or plan.blocked or plan.entry is None:
        return None
    return plan.entry.name


def _tag_firmware(tag: str) -> FirmwareVersion | None:
    """Return the firmware version a release tag names (``3.3.2`` or ``v3.3.2``), or None."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?", tag)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return FirmwareVersion(
        major=int(major), minor=int(minor), patch=int(patch or 0), sha=""
    )


def _move_summary(panel_name: str) -> str:
    """Return the warning shown above Install for the move (at most 255 characters)."""
    return _MOVE_SUMMARY.format(panel_name=panel_name)


def _unified_board(entry: OpenDisplayConfigEntry) -> str | None:
    """Return the release board a 3.x display reports, or None."""
    runtime = entry.runtime_data
    return runtime.board if runtime.firmware["major"] >= 3 else None


def _has_entity(entry: OpenDisplayConfigEntry) -> bool:
    """Whether the display gets an update entity.

    Never for third-party firmware, which takes no OpenDisplay firmware (OpenDisplay
    standard § 11.7). On 3.x only where it can install: elsewhere it would offer an
    update forever.
    """
    if not entry.runtime_data.firmware_update_offered:
        return False
    return entry.runtime_data.firmware["major"] < 3 or _unified_board(entry) is not None


def _format_firmware_version(major: int, minor: int, patch: int | None = None) -> str:
    """Format firmware version to match GitHub tag convention.

    Firmware parses its own BUILD_VERSION string with a plain int conversion
    (e.g. `atoi` on the substring after the dot), so the minor byte already
    equals the literal digits in the tag_name (1.6 → 6, 1.71 → 71, 2.20 → 20).
    No scaling is needed.

    ``patch`` is None when py-opendisplay (or a cached firmware dict)
    predates the trailing patch byte of the version response; the two-part
    form keeps the old behavior. With patch available, the three-part form
    lets a device on a patch release (e.g. 2.25.1) match its tag instead of
    reporting a phantom pending update forever.
    """
    if patch is None:
        return f"{major}.{minor}"
    return f"{major}.{minor}.{patch}"


_FIRMWARE_DESCRIPTION = UpdateEntityDescription(
    key="firmware",
    translation_key="firmware",
    device_class=UpdateDeviceClass.FIRMWARE,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpenDisplayConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up OpenDisplay firmware update entity."""
    coordinator = entry.runtime_data.coordinator
    if _has_entity(entry):
        async_add_entities([OpenDisplayFirmwareUpdateEntity(coordinator, entry)])
        return
    entity_registry = er.async_get(hass)
    unique_id = f"{coordinator.address}-{_FIRMWARE_DESCRIPTION.key}"
    if entity_id := entity_registry.async_get_entity_id("update", DOMAIN, unique_id):
        entity_registry.async_remove(entity_id)


class OpenDisplayFirmwareUpdateEntity(
    OpenDisplayEntity[UpdateEntityDescription], UpdateEntity
):
    """Firmware update entity for an OpenDisplay device."""

    _attr_latest_version: str | None = None
    _attr_release_notes: str | None = None
    should_poll = (
        True  # override coordinator's should_poll=False; GitHub needs regular polling
    )

    def __init__(self, coordinator, entry: OpenDisplayConfigEntry) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, _FIRMWARE_DESCRIPTION)
        fw = entry.runtime_data.firmware
        self._attr_installed_version = _format_firmware_version(
            fw["major"], fw["minor"], fw.get("patch")
        )
        ic_type = entry.runtime_data.device_config.system.ic_type
        self._ic_type = ic_type
        v3 = fw["major"] >= 3
        self._unified_board = _unified_board(entry)
        self._firmware_repo = _UNIFIED_REPO if v3 else firmware_release_repo(ic_type)
        self._ble_address: str = entry.unique_id or ""
        self._entry = entry
        self._installing = False
        # A display on 2.x may be offered the release that moves it to firmware 3.
        self._two_x_repo = self._firmware_repo
        self._move_possible = not v3 and _move_candidate(fw)
        self._move_tag: str | None = None  # the release the move was decided for
        self._move_panel: str | None = None  # set while the move is offered
        self._move_file: str | None = None
        self._release: ReleaseDownloader | None = None

        if self._unified_board is not None or (
            not v3 and ic_type in _OTA_INSTALL_IC_TYPES
        ):
            self._attr_supported_features = (
                UpdateEntityFeature.INSTALL
                | UpdateEntityFeature.PROGRESS
                | UpdateEntityFeature.RELEASE_NOTES
            )
        else:
            self._attr_supported_features = UpdateEntityFeature.RELEASE_NOTES

    @property
    def available(self) -> bool:
        """Stay available while a firmware update is installing.

        During an update the device leaves app mode for the AppLoader, so the
        passive-BLE availability tracker would otherwise mark this entity
        unavailable mid-install and hide the progress, making a working update
        look like a silent failure. The install runs on its own BLE connection
        and is unaffected by the app-mode advertisement stopping, so keep the
        entity available until it finishes.
        """
        return self._installing or super().available

    @property
    def release_url(self) -> str | None:
        """Return URL to the GitHub release page."""
        if self._firmware_repo and self._attr_latest_version:
            return f"https://github.com/{self._firmware_repo}/releases/tag/{self._attr_latest_version}"
        return None

    @property
    def supported_features(self) -> UpdateEntityFeature:
        """Offer Install while the move to firmware 3 is offered, whatever the chip's 2.x path."""
        features = super().supported_features
        if self._move_panel is not None:
            features |= UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
        return features

    def _is_move(self, version: str) -> bool:
        """Whether ``version`` is the firmware 3 release offered to move this display."""
        return self._move_panel is not None and version == self._move_tag

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Offer another major only as the move to 3.x, which the repair then finishes."""
        return (
            _same_major(latest_version, installed_version)
            or self._is_move(latest_version)
        ) and super().version_is_newer(latest_version, installed_version)

    async def async_release_notes(self) -> str | None:
        """Return the GitHub release body for the latest version."""
        return self._attr_release_notes

    async def async_added_to_hass(self) -> None:
        """Fetch the latest version immediately on entity load."""
        await super().async_added_to_hass()
        await self.async_update()
        self.async_write_ha_state()

    async def _async_latest(self, repo: str) -> dict[str, Any] | None:
        """Return ``repo``'s latest GitHub release, or None when it could not be read."""
        try:
            return await _async_github_json(
                self.hass, self._entry, _GITHUB_LATEST.format(repo=repo)
            )
        except GitHubRateLimitedError as err:
            _LOGGER.warning(
                "GitHub API rate limit reached (resets at %s); latest firmware "
                "version unchanged. A GitHub token in the OpenDisplay options "
                "raises the limit",
                (err.translation_placeholders or {}).get("reset"),
            )
        except aiohttp.ClientResponseError as err:
            if err.status in (403, 429):
                _LOGGER.warning(
                    "GitHub API rate limited; latest firmware version unchanged"
                )
            else:
                _LOGGER.debug("Failed to fetch latest firmware version: %s", err)
        except aiohttp.ClientError as err:
            _LOGGER.debug("Failed to fetch latest firmware version: %s", err)
        return None

    def _release_for(self, tag: str) -> ReleaseDownloader:
        """Return the Firmware_Unified release ``tag``: its manifest and files, kept in memory."""
        if self._release is None or self._release.tag != tag:
            session = async_get_clientsession(self.hass)

            async def fetch(url: str) -> bytes:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=120)
                ) as resp:
                    resp.raise_for_status()
                    return await resp.read()

            self._release = ReleaseDownloader(tag, fetch=fetch, store=False)
        return self._release

    async def _async_decide_move(self, tag: str) -> None:
        """Decide, once per release, whether ``tag`` moves this display to firmware 3."""
        if tag == self._move_tag:
            return
        firmware = _tag_firmware(tag)
        if firmware is None or firmware["major"] != _MOVE_MAJOR:
            self._move_tag, self._move_panel, self._move_file = tag, None, None
            return
        try:
            manifest = await self._release_for(tag).manifest()
        except (
            DownloadError,
            aiohttp.ClientError,
            ValueError,
            KeyError,
            TypeError,
        ) as err:
            _LOGGER.debug(
                "Release %s: manifest not read (%s); asking again later", tag, err
            )
            return
        board = manifest.move_from_2x(self._ic_type)
        panel = None
        if board is not None:
            panel = await self.hass.async_add_executor_job(
                _move_panel_name, self._entry.runtime_data.device_config, firmware
            )
        self._move_tag, self._move_panel = tag, panel
        self._move_file = (
            board.from_2x_files[0] if board is not None and panel else None
        )

    async def async_update(self) -> None:
        """Fetch latest firmware version from GitHub."""
        if self._move_possible:
            data = await self._async_latest(_UNIFIED_REPO)
            if data is not None and (tag := data.get("tag_name")):
                await self._async_decide_move(tag)
                if self._move_panel is not None and self._move_tag == tag:
                    summary = _move_summary(self._move_panel)
                    self._firmware_repo = _UNIFIED_REPO
                    self._attr_latest_version = tag
                    self._attr_release_summary = summary
                    self._attr_release_notes = "\n\n".join(
                        filter(None, (summary, data.get("body") or None))
                    )
                    return
            self._firmware_repo = self._two_x_repo
        if self._firmware_repo is None:
            return
        data = await self._async_latest(self._firmware_repo)
        if data is not None:
            self._attr_release_summary = None
            self._attr_latest_version = data.get("tag_name")
            self._attr_release_notes = data.get("body") or None

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Download and install a firmware update over BLE."""
        tag = version or self._attr_latest_version
        if not tag:
            raise HomeAssistantError("No firmware version available to install")
        # HA's install action only refuses a latest version equal to the installed one.
        moving = self._is_move(tag)
        if self._attr_installed_version is None or not (
            moving or _same_major(tag, self._attr_installed_version)
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_other_major",
                translation_placeholders={"version": tag},
            )

        # A deep-sleeping tag is dark most of the time and the multi-connection
        # AppLoader flash (DFU trigger -> reconnect -> OTA) cannot be driven
        # reliably inside a ~10 s wake window. Rather than start an install that
        # will strand mid-flash, fail fast with clear guidance to wake it first.
        runtime = self._entry.runtime_data
        profile = runtime.sleep_profile
        if profile.is_sleepy:
            last_seen = (
                runtime.coordinator.data.last_seen if runtime.coordinator.data else None
            )
            if profile.probably_asleep(last_seen):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_sleeping_ota",
                )

        if moving:
            await self._async_install_move(tag)
            return
        if self._unified_board is not None:
            await self._async_install_unified(tag, self._unified_board)
            return

        asset_name = firmware_ota_asset(self._ic_type, tag)
        if asset_name is None:
            raise HomeAssistantError(
                f"No BLE OTA asset available for IC type {self._ic_type}"
            )

        self._installing = True
        self._attr_in_progress = True
        self.async_write_ha_state()

        last_pct: list[int] = [-1]

        def _on_progress(pct: float) -> None:
            new_pct = int(pct)
            if new_pct != last_pct[0]:
                last_pct[0] = new_pct
                self._attr_in_progress = new_pct
                self.async_write_ha_state()

        def _on_log(msg: str) -> None:
            _LOGGER.debug("OTA: %s", msg)

        # Bound to the OTA deadline block so its .expired() distinguishes a
        # deadline breach from an unrelated TimeoutError (e.g. an aiohttp download
        # total-timeout, which is a bare TimeoutError, not an aiohttp.ClientError).
        ota_deadline: asyncio.Timeout | None = None
        try:
            firmware_bytes = await self._download_asset(tag, asset_name)

            ble_device = async_ble_device_from_address(
                self.hass, self._ble_address, connectable=True
            )
            if ble_device is None:
                raise HomeAssistantError(
                    "Device not reachable over Bluetooth; bring it within range and retry"
                )

            # Hold the per-MAC BLE lock across the whole OTA (DFU trigger +
            # AppLoader flash) so a drawcustom/upload/LED/buzzer service call on
            # this tag can't open an overlapping connection mid-flash. This op
            # only takes the lock here — it never calls back into a locked
            # service op — so there is no re-entrant deadlock. The download above
            # runs outside the lock so it doesn't block other BLE ops needlessly.
            # Bound the BLE work with a wall-clock deadline so a device that keeps
            # half-connecting can't hold the lock forever (OTA_INSTALL_DEADLINE_S).
            async with (
                asyncio.timeout(OTA_INSTALL_DEADLINE_S) as ota_deadline,
                ble_connection(self._ble_address, "firmware update (OTA)"),
            ):
                # Only EFR32BG22 (Silabs AppLoader) is flashed over BLE here — see
                # _OTA_INSTALL_IC_TYPES. The device is either in app mode (and needs
                # the DFU trigger) or already in the AppLoader at the same address (a
                # previous OTA was interrupted, or it browned out before committing).
                # Try to trigger from app mode, but tolerate the connect failing —
                # then the device is already in the AppLoader and we flash it
                # directly, so HA can recover a stuck device instead of failing hard.
                # A stale proxy GATT cache from a prior interrupted OTA is handled at
                # the connection layer: BLEConnection.connect() clears it and retries.
                try:
                    _on_log("Connecting to trigger DFU bootloader…")
                    async with OpenDisplayDevice(
                        mac_address=self._ble_address,
                        ble_device=ble_device,
                        encryption_key=_get_encryption_key(self._entry),
                    ) as device:
                        # Clear the (now fresh) app-mode GATT from the proxy cache so
                        # the post-reboot AppLoader connection re-discovers the OTA
                        # service instead of these app-firmware handles.
                        cleared = await device.clear_gatt_cache()
                        _on_log(f"Proxy GATT cache clear requested: {cleared}")
                        await device.trigger_dfu_bootloader()
                except BLEConnectionError as err:
                    _on_log(
                        f"App-mode connect failed ({err}); device is likely already "
                        "in the AppLoader — attempting OTA directly."
                    )

                # AppLoader advertises at the same address; perform_silabs_ota
                # retries the connection internally until it is ready.
                ota_device = async_ble_device_from_address(
                    self.hass, self._ble_address, connectable=True
                )
                if ota_device is None:
                    raise HomeAssistantError(
                        "Device not reachable in OTA mode; bring it within range and retry"
                    )
                await perform_silabs_ota(
                    firmware_bytes,
                    ota_device,
                    on_progress=_on_progress,
                    on_log=_on_log,
                )

                self._attr_installed_version = tag
                _LOGGER.info("Firmware updated to %s", tag)

        except TimeoutError as err:
            # Only relabel when our OTA deadline actually fired; re-raise any other
            # TimeoutError (e.g. a download total-timeout) with its true cause.
            if ota_deadline is not None and ota_deadline.expired():
                raise HomeAssistantError(
                    f"Firmware update timed out after {OTA_INSTALL_DEADLINE_S:.0f}s"
                ) from err
            raise
        except (AuthenticationFailedError, AuthenticationRequiredError) as err:
            # The app-mode connect for the DFU trigger authenticates with the
            # stored key. An auth failure here is a subclass of OpenDisplayError,
            # not OTAError/BLEConnectionError, so without this it would leak as a
            # raw exception with no reauth. Start reauth and surface the standard
            # auth message.
            _LOGGER.warning(
                "%s: device rejected the encryption key during OTA (%s); "
                "reauthentication required",
                self._ble_address,
                err,
            )
            self._entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authentication_error",
            ) from err
        except ConfigEntryAuthFailed as err:
            # Malformed stored key — already logged at ERROR in _get_encryption_key.
            # Convert to reauth + the standard auth message (a raw ConfigEntryAuthFailed
            # from an entity method does not auto-trigger reauth).
            self._entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authentication_error",
            ) from err
        except (OTAError, BLEConnectionError) as err:
            raise HomeAssistantError(f"Firmware update failed: {err}") from err
        finally:
            self._installing = False
            self._attr_in_progress = False
            self.async_write_ha_state()

    async def _async_install_unified(self, tag: str, board: str) -> None:
        """Install a Firmware_Unified release with the library's ``update()``."""
        data = await self._download_asset(tag, "manifest.json")
        try:
            manifest = ReleaseManifest.parse(data)
        except (KeyError, TypeError, ValueError) as err:
            raise _ReleaseUnusableError(
                tag, f"its manifest is invalid ({err!r})"
            ) from err
        if (name := manifest.ble_ota_file(board)) is None:
            raise _ReleaseUnusableError(
                tag, f"it has no Bluetooth update for board {board}"
            )
        if (artefact := manifest.artefact(name)) is None:
            raise _ReleaseUnusableError(tag, f"its manifest does not list {name}")
        image = await self._download_asset(tag, artefact.file)
        if hashlib.sha256(image).hexdigest() != artefact.sha256:
            raise _ReleaseUnusableError(
                tag, f"{artefact.file} does not match the manifest's SHA-256"
            )
        await self._async_update_with(tag, image)

    async def _async_install_move(self, tag: str) -> None:
        """Move a 2.x display to firmware 3 with the release file its manifest names."""
        assert self._move_file is not None  # set whenever the move is offered
        try:
            image = await self._release_for(tag).fetch(self._move_file)
        except DownloadError as err:
            raise _ReleaseUnusableError(tag, str(err)) from err
        except aiohttp.ClientError as err:
            raise HomeAssistantError(f"Firmware download failed: {err}") from err
        await self._async_update_with(tag, image)

    async def _async_update_with(self, tag: str, image: bytes) -> None:
        """Send ``image`` with the library's update(), then reload the entry."""
        runtime = self._entry.runtime_data
        runtime.install_rebooted = False
        self._installing = True
        self._attr_in_progress = True
        self.async_write_ha_state()

        def _on_progress(sent: int, total: int) -> None:
            pct = sent * 100 // total if total else 0
            if pct != self._attr_update_percentage:
                self._attr_update_percentage = pct
                self.async_write_ha_state()

        async def _find(address: str) -> BLEDevice | None:
            return async_ble_device_from_address(self.hass, address, connectable=True)

        deadline: asyncio.Timeout | None = None
        detail: str | None = None
        try:
            ble_device = await _find(self._ble_address)
            if ble_device is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_not_found",
                    translation_placeholders={
                        "address": self._ble_address,
                        "reason": "not seen over Bluetooth",
                    },
                )
            async with (
                asyncio.timeout(V3_INSTALL_DEADLINE_S) as deadline,
                ble_connection(self._ble_address, "firmware update"),
                connect(
                    address=self._ble_address,
                    ble_device=ble_device,
                    encryption_key=_get_encryption_key(self._entry),
                    key_store=EntryKeyStore(self.hass, self._entry),
                ) as device,
            ):
                result = await firmware_update(
                    device, image, on_progress=_on_progress, find_device=_find
                )
            if result.outcome is not UpdateOutcome.UPDATED:
                detail = result.detail
        except TimeoutError:
            if deadline is None or not deadline.expired():
                raise
            detail = f"it took longer than {V3_INSTALL_DEADLINE_S:.0f} s"
        except (
            AuthenticationFailedError,
            AuthenticationRequiredError,
            Sec2KeyRequiredError,
            ConfigEntryAuthFailed,
        ) as err:
            _LOGGER.warning(
                "%s: device rejected the encryption key during the update (%s); "
                "reauthentication required",
                self._ble_address,
                err,
            )
            self._entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="authentication_error",
            ) from err
        except OpenDisplayError as err:
            detail = str(err)
        finally:
            rebooted = runtime.install_rebooted
            runtime.install_rebooted = None
            self._installing = False
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.async_write_ha_state()
            # Setup reads the firmware version and config again. A device that
            # rebooted, also into its old image, needs that whatever the outcome.
            if rebooted:
                self.hass.config_entries.async_schedule_reload(self._entry.entry_id)

        if detail is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_update_failed",
                translation_placeholders={"detail": detail},
            )
        _LOGGER.info("%s: %s", self._ble_address, result.detail)
        self._attr_installed_version = result.version_after or tag
        self.async_write_ha_state()
        if not rebooted:
            # The reboot went unseen: the reconnect clears the advertised flag.
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)

    async def _download_asset(self, tag: str, asset_name: str) -> bytes:
        """Fetch the named asset from a GitHub release."""
        try:
            # A rate-limited request raises GitHubRateLimitedError, which is
            # already a HomeAssistantError with a translated, actionable message.
            release = await _async_github_json(
                self.hass,
                self._entry,
                _GITHUB_RELEASE.format(repo=self._firmware_repo, tag=tag),
            )
        except aiohttp.ClientError as err:
            raise HomeAssistantError(
                f"Could not fetch release metadata: {err}"
            ) from err

        for asset in release.get("assets", []):
            if asset["name"] == asset_name:
                download_url = asset["browser_download_url"]
                break
        else:
            raise HomeAssistantError(
                f"Asset '{asset_name}' not found in release {tag}; "
                f"available: {[a['name'] for a in release.get('assets', [])]}"
            )

        # browser_download_url is served from github.com/CDN, not the API, so it
        # does not count against the API rate limit and needs no token.
        _LOGGER.debug("Downloading %s from %s", asset_name, download_url)
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                download_url, timeout=aiohttp.ClientTimeout(total=120)
            ) as resp:
                resp.raise_for_status()
                return await resp.read()
        except aiohttp.ClientError as err:
            raise HomeAssistantError(f"Firmware download failed: {err}") from err
