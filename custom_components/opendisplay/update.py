"""Firmware update entity for OpenDisplay devices."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Final

import aiohttp
from awesomeversion import AwesomeVersion
from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_last_service_info,
)
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.components.usb import USBDevice, async_register_port_event_callback
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
import homeassistant.util.dt as dt_util
from homeassistant.util.hass_dict import HassKey

from opendisplay import GlobalConfig, Sec2KeyRequiredError, connect
from opendisplay.exceptions import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    OpenDisplayError,
)
from opendisplay.firmware import (
    CHIP_BY_IC_TYPE,
    BoardRelease,
    ReleaseManifest,
    UpdateOutcome,
    UpdateResult,
    UsbInstallError,
    flash_apploader,
    install_over_usb,
    update as firmware_update,
)
from opendisplay.firmware.download import DownloadError, ReleaseDownloader
from opendisplay.firmware.install_config import (
    factory_config_record,
    nrf_package_with_record,
)
from opendisplay.firmware.releases import FactoryConfigArea
from opendisplay.firmware.usb_install import install_esp_over_usb
from opendisplay.models.enums import ICType
from opendisplay.models.firmware import (
    FirmwareVersion,
    firmware_ota_asset,
    firmware_release_repo,
)
from opendisplay.panels import PanelDatabase, plan_move

from . import OpenDisplayConfigEntry, _get_encryption_key
from .ble_lock import ble_connection
from .const import CONF_GITHUB_TOKEN, CONF_RESTORE_SETTINGS, DOMAIN
from .entity import OpenDisplayEntity
from .keystore import EntryKeyStore
from .repairs import (
    async_esp_usb_move_error,
    async_update_esp_usb_move_issue,
    settings_for_firmware as _install_config,
)
from .usb_move import HomeAssistantUsbPorts, async_find_usb_port, chip_id, owns_port

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
# GitHub unauthenticated API allows 60 requests/hour per public IP (5,000 with a
# token); 6h interval = 4 req/day per firmware repo, as responses are shared.
GITHUB_INTERVAL = timedelta(hours=6)


_GITHUB_LATEST = "https://api.github.com/repos/{repo}/releases/latest"
# Release files come from github.com's CDN, not the API: no token, no rate limit.
_GITHUB_DOWNLOAD = "https://github.com/{repo}/releases/download/{tag}/{file}"
_GITHUB_HEADERS = {"Accept": "application/vnd.github+json"}

# Every device on the same firmware repo asks GitHub the same question, so one
# response serves them all for this long (well under GITHUB_INTERVAL). Without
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


async def _async_get_bytes(hass: HomeAssistant, url: str) -> bytes:
    """GET a release file."""
    session = async_get_clientsession(hass)
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
        resp.raise_for_status()
        return await resp.read()


# 2.x installs over Bluetooth only where they work through an ESPHome proxy: the
# BG22's AppLoader does; nRF Legacy DFU strands the device in its bootloader.
_OTA_INSTALL_IC_TYPES = {ICType.EFR32BG22}

# Firmware 3.x for every chip; a 3.x display is updated once it reports its release
# board (3.1.0 on, Firmware_Unified#107), which names the file to take.
_UNIFIED_REPO = "OpenDisplay/Firmware_Unified"
# Ceiling on an install's Bluetooth part (transfer over a proxy, reboot, redraw,
# confirming link), so a half-connecting display cannot hold the BLE lock forever.
INSTALL_DEADLINE_S = 900.0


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


# A 2.x display moves to firmware 3 with the release files its manifest names: over
# Bluetooth where the chip has a ble-ota-from-2x flow (ReleaseManifest.move_from_2x;
# today a BG22, over the AppLoader), else over USB where its usb-install flow is a
# serial DFU (a 2.x nRF52840, through the Adafruit bootloader; usb_move.py finds the
# port). Over Bluetooth the stored config survives but has no drive data for its panel,
# which the repair in repairs.py then adds; so the move is offered only where that
# repair can work.
_MOVE_MAJOR: Final = 3
_MOVE_SUMMARY = (
    "This moves the display to firmware 3. Afterwards it stays blank until you confirm "
    'the repair "cannot draw its panel" under Settings → Repairs, which adds the drive '
    "data for its panel ({panel_name})."
)
_MOVE_SUMMARY_USB = (
    "This moves the display to firmware 3 over USB: plug it into Home Assistant or an "
    "ESPHome USB serial proxy first. Its settings go along where they can, else a "
    "repair under Settings → Repairs covers them ({panel_name})."
)
_ESP_MOVE_SUMMARY = (
    "This moves the display to firmware 3 over USB. Plug it into Home Assistant or an "
    "ESPHome USB serial proxy, then start it from the repair under Settings → Repairs, "
    "which asks for its board ({panel_name})."
)
_USB_SERIAL_DFU: Final = "adafruit-serial-dfu"
_ESP_MERGED: Final = "merged"  # a whole-flash ESP32 image, written at its offset (0)
_ESP_ROM_LIMIT: Final = 16 * 1024 * 1024  # the ROM loader's 24-bit flash addresses


@dataclass(frozen=True)
class _MoveOffer:
    """The firmware 3 release offered to move a 2.x display."""

    tag: str
    panel: str  # the panel the repair adds drive data for
    files: tuple[
        str, ...
    ]  # the release files the manifest names for this chip, in order
    over_usb: bool = (
        False  # the files are a USB serial DFU install, not a Bluetooth update
    )
    config_area: FactoryConfigArea | None = (
        None  # where the install may carry the config
    )
    esp_boards: tuple[
        tuple[str, str], ...
    ] = ()  # a 2.x ESP32's boards and their labels: the repair asks which it is


def _usb_move_board(manifest: ReleaseManifest, ic_type: int) -> BoardRelease | None:
    """Return the board whose USB install moves a 2.x display of ``ic_type``, or None.

    Only a serial DFU through the bootloader (``adafruit-serial-dfu``), which
    ``install_over_usb`` drives; another USB method needs the website flasher.
    """
    chip = CHIP_BY_IC_TYPE.get(ic_type)
    if chip is None:
        return None
    return next(
        (
            board
            for board in manifest.boards_for_chip(chip)
            if board.usb_install_protocol == _USB_SERIAL_DFU and board.usb_install_files
        ),
        None,
    )


def _esp_move_boards(
    manifest: ReleaseManifest, ic_type: int
) -> tuple[tuple[str, str], ...]:
    """Return the ``(board, label)`` pairs a 2.x ESP32 of ``ic_type`` can move to over USB.

    Each board whose usb-install is one merged image, which the website flasher writes
    (no protocol) and ``install_esp_over_usb`` writes as well. The label names the 2.x
    build the board replaces, which the user may know their display by.
    """
    chip = CHIP_BY_IC_TYPE.get(ic_type)
    if chip is None or not chip.startswith("esp32"):
        return ()
    boards = []
    for board in manifest.boards_for_chip(chip):
        files = board.usb_install_files
        artefact = manifest.artefact(files[0]) if len(files) == 1 else None
        if (
            board.usb_install_protocol is None
            and artefact is not None
            and artefact.kind == _ESP_MERGED
        ):
            label = board.board
            if board.legacy_names:
                label = f"{label} (2.x: {', '.join(board.legacy_names)})"
            boards.append((board.board, label))
    return tuple(boards)


def _move_candidate(firmware: FirmwareVersion) -> bool:
    """Whether a display may be offered a move to firmware 3: it runs 2.x.

    Whether its chip can move over Bluetooth is the release manifest's answer.
    """
    return firmware["major"] == 2


def _move_panel_name(
    config: GlobalConfig, firmware: FirmwareVersion, *, drive_data_kept: bool = False
) -> str | None:
    """Return the display's panel for the move to ``firmware``, or None to not offer it.

    Normally the panel the repair adds drive data for after the move. With
    ``drive_data_kept`` (over USB, where the config goes along or is set up again) a
    config that already has drive data moves as well. Loads the panel database from
    disk: run it in the executor.
    """
    database = PanelDatabase.load()
    plan = plan_move(config, database, firmware=firmware)
    if plan.blocked:
        return None
    if plan.needed:
        return plan.entry.name if plan.entry is not None else None
    if not drive_data_kept or plan.panel_ic_type is None:
        return None
    entry = database.entry_for(plan.panel_ic_type, plan.target_class)
    return entry.name if entry is not None else f"0x{plan.panel_ic_type:04X}"


def _package_with_config(
    package: bytes, area: FactoryConfigArea, config: GlobalConfig
) -> bytes | None:
    """Return the step-2 package carrying ``config`` at ``area``, or None if it cannot."""
    try:
        return nrf_package_with_record(
            package, area, factory_config_record(config, area.size)
        )
    except ValueError as err:
        _LOGGER.warning("The config cannot go along with the firmware: %s", err)
        return None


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


def _esp_move_summary(panel_name: str) -> str:
    """Return the note shown for an ESP32's move, started from the repair (at most 255)."""
    return _ESP_MOVE_SUMMARY.format(panel_name=panel_name)


def _move_summary_usb(panel_name: str) -> str:
    """Return the warning shown above Install for the move over USB (at most 255 characters)."""
    return _MOVE_SUMMARY_USB.format(panel_name=panel_name)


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
    """Format a firmware version as its GitHub tag (the minor byte is the tag's digits).

    ``patch`` is None in firmware data cached before the version carried it.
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
    if entry.runtime_data.firmware["major"] >= _MOVE_MAJOR:
        async_update_esp_usb_move_issue(hass, entry, None)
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

    def __init__(self, coordinator, entry: OpenDisplayConfigEntry) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, _FIRMWARE_DESCRIPTION)
        fw = entry.runtime_data.firmware
        self._attr_installed_version = _format_firmware_version(
            fw["major"], fw["minor"], fw.get("patch")
        )
        self._ic_type = entry.runtime_data.device_config.system.ic_type
        self._v3 = fw["major"] >= 3
        self._unified_board = _unified_board(entry)
        self._ble_address: str = entry.unique_id or ""
        self._entry = entry
        self._installing = False
        self._move_decided_tag: str | None = None
        self._move_offer: _MoveOffer | None = None
        self._release: ReleaseDownloader | None = None
        self._usb_port: str | None = (
            None  # the display's USB port while it is plugged in
        )
        self._esp_move_error: str | None = None  # why the last ESP32 move failed

    @property
    def _firmware_repo(self) -> str | None:
        """The repo the entity follows: Firmware_Unified on 3.x or while moving to it."""
        if self._v3 or self._move_offer is not None:
            return _UNIFIED_REPO
        return firmware_release_repo(self._ic_type)

    @property
    def available(self) -> bool:
        """Stay available once the installed version is known.

        installed_version is captured once at setup from stored device config,
        so it never goes stale between BLE adverts the way a live reading
        would. Gating availability on the passive-BLE tracker would otherwise
        flash this entity unavailable on every brief Bluetooth gap -- and,
        during an update, hide install progress entirely, since the device
        leaves app mode for the AppLoader and stops advertising in a form the
        tracker recognizes. The install itself runs on its own BLE connection
        and is unaffected by that gap regardless of transient BLE state.
        """
        return (
            self._installing
            or self._attr_installed_version is not None
            or super().available
        )

    @property
    def release_url(self) -> str | None:
        """Return URL to the GitHub release page."""
        if self._firmware_repo and self._attr_latest_version:
            return f"https://github.com/{self._firmware_repo}/releases/tag/{self._attr_latest_version}"
        return None

    @property
    def supported_features(self) -> UpdateEntityFeature:
        """Install where this display can be updated over Bluetooth, else notes only."""
        features = UpdateEntityFeature.RELEASE_NOTES
        if (
            self._unified_board is not None
            or (not self._v3 and self._ic_type in _OTA_INSTALL_IC_TYPES)
            or self._move_installable
        ):
            features |= UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
        return features

    @property
    def _move_installable(self) -> bool:
        """Whether the move can start: over USB only while the display is plugged in."""
        offer = self._move_offer
        if offer is not None and offer.esp_boards:
            return self._installing  # started from the repair, which asks for the board
        return offer is not None and (
            not offer.over_usb or self._usb_port is not None or self._installing
        )

    @property
    def _chip_id(self) -> str | None:
        """The chip id a 2.x name carries: from the advertisement, else the entry title."""
        info = async_last_service_info(self.hass, self._ble_address, connectable=False)
        return chip_id(info.name if info is not None else None) or chip_id(
            self._entry.title
        )

    @callback
    def _async_usb_ports_changed(
        self, added: set[USBDevice], removed: set[USBDevice]
    ) -> None:
        """Follow the display's USB port as Home Assistant sees ports come and go."""
        if (chip := self._chip_id) is None:
            return
        port = self._usb_port
        if port is not None and any(p.device == port for p in removed):
            port = None
        port = next((p.device for p in added if owns_port(p.serial_number, chip)), port)
        if port != self._usb_port:
            self._usb_port = port
            self.async_write_ha_state()

    def _is_move(self, version: str) -> bool:
        """Whether ``version`` is the firmware 3 release offered to move this display."""
        return self._move_offer is not None and version == self._move_offer.tag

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
        """Fetch the latest version now and every GITHUB_INTERVAL while the entity exists.

        A timer rather than polling: HA refreshes a polled entity after each of its
        service calls, and after an install that refresh can reach this entity once
        the reload it scheduled has unloaded its entry.
        """
        await super().async_added_to_hass()
        self.async_on_remove(
            async_register_port_event_callback(self.hass, self._async_usb_ports_changed)
        )
        runtime = self._entry.runtime_data
        runtime.start_esp_usb_move = self._async_start_esp_move
        # A failed move reloads the entry: the reason lives on in the issue.
        self._esp_move_error = async_esp_usb_move_error(self.hass, self._entry)

        @callback
        def _forget_start() -> None:
            if runtime.start_esp_usb_move == self._async_start_esp_move:
                runtime.start_esp_usb_move = None

        self.async_on_remove(_forget_start)
        await self._async_refresh()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_refresh, GITHUB_INTERVAL, name="firmware release"
            )
        )

    async def _async_refresh(self, _now: datetime | None = None) -> None:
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
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Failed to fetch latest firmware version: %r", err)
        return None

    def _release_for(self, tag: str) -> ReleaseDownloader:
        """Return the Firmware_Unified release ``tag``: its manifest and files, kept in memory."""
        if self._release is None or self._release.tag != tag:
            self._release = ReleaseDownloader(
                tag, fetch=partial(_async_get_bytes, self.hass), store=False
            )
        return self._release

    async def _async_decide_move(self, tag: str) -> None:
        """Decide, once per release, whether ``tag`` moves this display to firmware 3."""
        if tag == self._move_decided_tag:
            return
        self._move_offer = None
        firmware = _tag_firmware(tag)
        if firmware is None or firmware["major"] != _MOVE_MAJOR:
            self._move_decided_tag = tag
            return
        try:
            manifest = await self._release_for(tag).manifest()
        except (
            DownloadError,
            aiohttp.ClientError,
            TimeoutError,  # aiohttp's total timeout; not a ClientError
            ValueError,
            KeyError,
            TypeError,
        ) as err:
            _LOGGER.debug(
                "Release %s: manifest not read (%s); asking again later", tag, err
            )
            return
        self._move_decided_tag = tag
        esp_boards: tuple[tuple[str, str], ...] = ()
        area: FactoryConfigArea | None = None
        if (board := manifest.move_from_2x(self._ic_type)) is not None:
            files, over_usb = board.from_2x_files, False
        elif self._chip_id is None:
            return  # over USB the display is found, or checked, by its chip id
        elif board := _usb_move_board(manifest, self._ic_type):
            files, over_usb = board.usb_install_files, True
            area = board.usb_install_factory_config
        elif esp_boards := _esp_move_boards(manifest, self._ic_type):
            files, over_usb = (), True
        else:
            return
        panel = await self.hass.async_add_executor_job(
            partial(
                _move_panel_name,
                self._entry.runtime_data.device_config,
                firmware,
                drive_data_kept=over_usb,
            )
        )
        if panel is not None:
            self._move_offer = _MoveOffer(tag, panel, files, over_usb, area, esp_boards)

    async def _async_apply_move(self, release: dict[str, Any]) -> bool:
        """Offer ``release`` as the move to firmware 3; return whether it is offered."""
        if not (tag := release.get("tag_name")):
            return False
        await self._async_decide_move(tag)
        offer = self._move_offer
        if offer is None or not offer.esp_boards:
            async_update_esp_usb_move_issue(self.hass, self._entry, None)
        if offer is None:
            return False
        if offer.esp_boards:
            summary = _esp_move_summary(offer.panel)
            if not self._installing:
                async_update_esp_usb_move_issue(
                    self.hass, self._entry, offer.esp_boards, self._esp_move_error
                )
        elif offer.over_usb:
            summary = _move_summary_usb(offer.panel)
            if (chip := self._chip_id) is not None:
                self._usb_port = await async_find_usb_port(self.hass, chip)
        else:
            summary = _move_summary(offer.panel)
        self._attr_latest_version = tag
        self._attr_release_summary = summary
        # HA's Markdown draws a GitHub-style alert as a warning box.
        self._attr_release_notes = "\n\n".join(
            filter(None, (f"> [!WARNING]\n> {summary}", release.get("body")))
        )
        return True

    async def async_update(self) -> None:
        """Fetch latest firmware version from GitHub."""
        if _move_candidate(self._entry.runtime_data.firmware):
            release = await self._async_latest(_UNIFIED_REPO)
            if release is None and self._move_offer is not None:
                return  # keep the offer until GitHub answers again
            if release is not None and await self._async_apply_move(release):
                return
        if (repo := self._firmware_repo) is None:
            return
        if (release := await self._async_latest(repo)) is not None:
            self._attr_release_summary = None
            self._attr_latest_version = release.get("tag_name")
            self._attr_release_notes = release.get("body") or None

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

        if moving and self._move_offer is not None and self._move_offer.esp_boards:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="esp_move_from_repair"
            )
        if moving and self._move_offer is not None and self._move_offer.over_usb:
            await self._async_move_over_usb(tag, self._move_offer)
            return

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
            assert self._move_offer is not None  # _is_move(tag) says it is set
            await self._async_update_with(
                tag, await self._fetch_image(tag, self._move_offer.files[0])
            )
            return
        if self._unified_board is not None:
            await self._async_install_unified(tag, self._unified_board)
            return

        asset_name = firmware_ota_asset(self._ic_type, tag)
        if asset_name is None:
            raise HomeAssistantError(
                f"No BLE OTA asset available for IC type {self._ic_type}"
            )

        await self._async_update_with(tag, await self._download_asset(tag, asset_name))

    async def _async_move_over_usb(self, tag: str, offer: _MoveOffer) -> None:
        """Move the display to firmware 3 through its bootloader, over its USB port.

        py-opendisplay's install_over_usb resets the 2.x app into the bootloader (a
        1200-baud touch) and sends the packages in order, following the board by its USB
        serial number. No Bluetooth link to the display is opened meanwhile: the entry's
        lock is held. The new firmware is set up by the reload.
        """
        chip = self._chip_id
        port = await async_find_usb_port(self.hass, chip) if chip is not None else None
        if port is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="usb_not_connected"
            )
        packages = [await self._fetch_image(tag, name) for name in offer.files]
        packages = await self._async_with_install_config(tag, offer, packages)
        self._installing = True
        self._attr_in_progress = True
        self.async_write_ha_state()

        def _on_progress(percent: float) -> None:
            pct = int(percent)
            if pct != self._attr_update_percentage:
                self._attr_update_percentage = pct
                self.async_write_ha_state()

        detail: str | None = None
        try:
            async with (
                asyncio.timeout(INSTALL_DEADLINE_S),
                ble_connection(self._ble_address, "firmware move over USB"),
            ):
                await install_over_usb(
                    HomeAssistantUsbPorts(self.hass),
                    port=port,
                    packages=packages,
                    on_progress=_on_progress,
                )
            self._async_mark_restore()
        except UsbInstallError as err:
            detail = str(err)
        except TimeoutError:
            detail = f"it took longer than {INSTALL_DEADLINE_S:.0f} s"
        finally:
            self._installing = False
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.async_write_ha_state()
            # The display may run anything now; setup reads it again.
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
        if detail is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_update_failed",
                translation_placeholders={"detail": detail},
            )
        _LOGGER.info("%s: moved to firmware %s over USB", self._ble_address, tag)
        self._attr_installed_version = tag
        self.async_write_ha_state()

    async def _async_with_install_config(
        self, tag: str, offer: _MoveOffer, packages: list[bytes]
    ) -> list[bytes]:
        """Return the packages with the display's config in the last one, where it can go.

        Firmware 3's first boot stores a config the USB install carries and skips claim
        mode (Firmware_Unified 3.4, ``factory_config``), so the display comes back set up.
        Not for a display with a key: it would come back unclaimed, with a stale key
        here. Not either when the release has no area or the config needs the user (see
        ``_install_config``): then the settings are lost and the repair says so.
        """
        area = offer.config_area
        if area is None or area.image_base is None:
            return packages
        if (config := await self._async_config_to_install(tag)) is None:
            return packages
        last = await self.hass.async_add_executor_job(
            _package_with_config, packages[-1], area, config
        )
        if last is None:
            return packages
        _LOGGER.info(
            "%s: the display's config goes along with firmware %s",
            self._ble_address,
            tag,
        )
        return [*packages[:-1], last]

    @callback
    def _async_mark_restore(self) -> None:
        """Have the next setup write the cached settings back if the move lost them.

        Not for a display with a key: it comes back unclaimed, and the key has to be
        set up again first (the settings_lost repair explains).
        """
        if _get_encryption_key(self._entry) is None:
            self.hass.config_entries.async_update_entry(
                self._entry, data={**self._entry.data, CONF_RESTORE_SETTINGS: True}
            )

    async def _async_config_to_install(self, tag: str) -> GlobalConfig | None:
        """Return the config a USB install of ``tag`` may carry, or None.

        Not for a display with a key: it would come back unclaimed, with a stale key
        here. Not either when the config needs the user (see ``_install_config``).
        """
        firmware = _tag_firmware(tag)
        if firmware is None or _get_encryption_key(self._entry) is not None:
            return None
        return await self.hass.async_add_executor_job(
            _install_config, self._entry.runtime_data.device_config, firmware
        )

    @callback
    def _async_start_esp_move(self, board: str, port: str) -> bool:
        """Start moving the ESP32 to ``board`` over ``port``; return whether it started.

        Called by the repair flow, which has asked for both.
        """
        offer = self._move_offer
        if (
            offer is None
            or self._installing
            or board not in {name for name, _ in offer.esp_boards}
        ):
            return False
        self._esp_move_error = None
        async_update_esp_usb_move_issue(self.hass, self._entry, offer.esp_boards)
        self._installing = True
        self._attr_in_progress = True
        self.async_write_ha_state()
        self._entry.async_create_background_task(
            self.hass,
            self._async_move_esp_over_usb(offer, board, port),
            f"{DOMAIN} firmware move over USB",
        )
        return True

    async def _async_move_esp_over_usb(
        self, offer: _MoveOffer, board_name: str, port: str
    ) -> None:
        """Write ``board_name``'s merged image, and the config where it can go, over ``port``.

        py-opendisplay's install_esp_over_usb resets the chip into its ROM loader with
        DTR and RTS, checks that its MAC gives this display's chip id, writes and checks
        each image, then resets it into firmware 3. The entry's Bluetooth lock is held
        meanwhile; the reload sets up the new firmware. A failure brings the repair back
        with the reason.
        """
        tag = offer.tag

        def _on_progress(percent: float) -> None:
            pct = int(percent)
            if pct != self._attr_update_percentage:
                self._attr_update_percentage = pct
                self.async_write_ha_state()

        detail: str | None = None
        try:
            writes = await self._async_esp_writes(tag, board_name)
            async with (
                asyncio.timeout(INSTALL_DEADLINE_S),
                ble_connection(self._ble_address, "firmware move over USB"),
            ):
                await install_esp_over_usb(
                    HomeAssistantUsbPorts(self.hass),
                    port=port,
                    writes=writes,
                    chip_id=self._chip_id,
                    on_progress=_on_progress,
                )
            self._async_mark_restore()
        except UsbInstallError as err:
            detail = str(err)
        except TimeoutError:
            detail = f"it took longer than {INSTALL_DEADLINE_S:.0f} s"
        except (
            HomeAssistantError,
            DownloadError,
            aiohttp.ClientError,
            ValueError,
            KeyError,
            TypeError,
        ) as err:
            detail = str(err)
        finally:
            self._installing = False
            self._attr_in_progress = False
            self._attr_update_percentage = None
            # The display may run anything now; setup reads it again.
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
        if detail is not None:
            _LOGGER.warning(
                "%s: the move to firmware %s over USB failed: %s",
                self._ble_address,
                tag,
                detail,
            )
            self._esp_move_error = detail
            async_update_esp_usb_move_issue(
                self.hass, self._entry, offer.esp_boards, detail
            )
        else:
            _LOGGER.info(
                "%s: moved to firmware %s (%s) over USB",
                self._ble_address,
                tag,
                board_name,
            )
            self._attr_installed_version = tag
        self.async_write_ha_state()

    async def _async_esp_writes(
        self, tag: str, board_name: str
    ) -> list[tuple[int, bytes]]:
        """Return the ``(offset, image)`` writes that move the display to ``board_name``.

        The board's merged image at 0, then the config record where it can go.
        """
        board = (await self._release_for(tag).manifest()).board(board_name)
        if board is None:
            raise HomeAssistantError(f"the release has no board {board_name}")
        writes = [(0, await self._fetch_image(tag, board.usb_install_files[0]))]
        writes += await self._async_esp_config_writes(
            tag, board.usb_install_factory_config
        )
        return writes

    async def _async_esp_config_writes(
        self, tag: str, area: FactoryConfigArea | None
    ) -> list[tuple[int, bytes]]:
        """Return the config record to write into ``area``, where it can go, else nothing.

        The ROM loader reaches 16 MB: a 32 MB board's area is above it, and the
        settings are lost there as before.
        """
        if area is None or area.offset + area.size > _ESP_ROM_LIMIT:
            return []
        if (config := await self._async_config_to_install(tag)) is None:
            return []
        try:
            record = factory_config_record(config, area.size)
        except ValueError as err:
            _LOGGER.warning("The config cannot go along with the firmware: %s", err)
            return []
        _LOGGER.info(
            "%s: the display's config goes along with firmware %s",
            self._ble_address,
            tag,
        )
        return [(area.offset, record)]

    async def _async_install_unified(self, tag: str, board: str) -> None:
        """Install a Firmware_Unified release with the library's ``update()``."""
        release = self._release_for(tag)
        try:
            manifest = await release.manifest()
        except (KeyError, TypeError, ValueError) as err:
            raise _ReleaseUnusableError(
                tag, f"its manifest is invalid ({err!r})"
            ) from err
        except (DownloadError, aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(
                f"Could not fetch the release manifest: {err!r}"
            ) from err
        if (name := manifest.ble_ota_file(board)) is None:
            raise _ReleaseUnusableError(
                tag, f"it has no Bluetooth update for board {board}"
            )
        if manifest.artefact(name) is None:
            raise _ReleaseUnusableError(tag, f"its manifest does not list {name}")
        await self._async_update_with(tag, await self._fetch_image(tag, name))

    async def _fetch_image(self, tag: str, file: str) -> bytes:
        """Return a Firmware_Unified release file, checked against its manifest."""
        try:
            return await self._release_for(tag).fetch(file)
        except DownloadError as err:
            raise _ReleaseUnusableError(tag, str(err)) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Firmware download failed: {err!r}") from err

    async def _async_send(
        self,
        ble_device: BLEDevice,
        image: bytes,
        on_progress: Callable[[int, int], None],
        find: Callable[[str], Awaitable[BLEDevice | None]],
    ) -> UpdateResult | None:
        """Send ``image`` with update(); None when a BG22 took it in its AppLoader.

        A BG22 that cannot be reached in app mode may already wait in its AppLoader
        (an interrupted update, or a brown-out before it committed): it gets the image
        there, so Home Assistant recovers it instead of failing.
        """
        connected = False
        try:
            async with connect(
                address=self._ble_address,
                ble_device=ble_device,
                encryption_key=_get_encryption_key(self._entry),
                key_store=EntryKeyStore(self.hass, self._entry),
            ) as device:
                connected = True
                return await firmware_update(
                    device, image, on_progress=on_progress, find_device=find
                )
        except BLEConnectionError as err:
            if connected or self._ic_type != ICType.EFR32BG22:
                raise
            _LOGGER.debug(
                "%s: not reachable in app mode (%s); sending the image to the AppLoader",
                self._ble_address,
                err,
            )
        await flash_apploader(
            self._ble_address, image, find_device=find, on_progress=on_progress
        )
        return None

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
                asyncio.timeout(INSTALL_DEADLINE_S) as deadline,
                ble_connection(self._ble_address, "firmware update"),
            ):
                result = await self._async_send(ble_device, image, _on_progress, _find)
            if result is not None and result.outcome is not UpdateOutcome.UPDATED:
                detail = result.detail
        except TimeoutError:
            if deadline is None or not deadline.expired():
                raise
            detail = f"it took longer than {INSTALL_DEADLINE_S:.0f} s"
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
        _LOGGER.info("%s: firmware %s installed", self._ble_address, tag)
        self._attr_installed_version = (result and result.version_after) or tag
        self.async_write_ha_state()
        if not rebooted:
            # The reboot went unseen: the reconnect clears the advertised flag.
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)

    async def _download_asset(self, tag: str, asset_name: str) -> bytes:
        """Return a 2.x release file (its name from ``firmware_ota_asset``)."""
        url = _GITHUB_DOWNLOAD.format(
            repo=self._firmware_repo, tag=tag, file=asset_name
        )
        try:
            return await _async_get_bytes(self.hass, url)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Firmware download failed: {err!r}") from err
