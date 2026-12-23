"""Repair flows for OpenDisplay.

A firmware 3.0 display updated from 2.x keeps its config, which has no drive data for its panel,
so it draws nothing (READ_IDENT NEEDS_MIGRATION). py-opendisplay plans the change from its
bundled panel database and keeps every other packet; the fix flow saves a backup and writes it.

A 2.x ESP32 display moves to firmware 3 over USB only, and which release board it is cannot be
read from it: the fix flow asks for the board and the USB port, and the update entity moves it.

A display on firmware 3.5 or later takes updates only once it is claimed: while it is unclaimed,
an issue offers the claim, and its fix flow runs it (``claim.ClaimSteps``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
import contextlib
from functools import partial
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.components.usb import (
    USBDevice,
    async_get_serial_port_consumers,
    async_scan_serial_ports,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import slugify
import homeassistant.util.dt as dt_util
import voluptuous as vol

from opendisplay import OpenDisplayError, connect
from opendisplay.models.config import GlobalConfig
from opendisplay.models.config_json import config_to_json
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.models.firmware_form import config_for_firmware
from opendisplay.panels import (
    MigrationPlan,
    PanelDatabase,
    PanelEntry,
    apply_migration,
    plan_move,
)
from opendisplay.setup.configure import (
    ConfigMismatchError,
    strip_secrets,
    write_and_verify,
)

from .ble_lock import ble_connection
from .claim import ClaimSteps, claim_offered
from .const import CONF_ENCRYPTION_KEY, DOMAIN, SETUP_DEADLINE_S
from .keystore import EntryKeyStore

if TYPE_CHECKING:
    from opendisplay.device.api import Device
    from opendisplay.sec2.wire import SecStatus

    from . import OpenDisplayConfigEntry

_LOGGER = logging.getLogger(__name__)

BACKUP_DIR = ("opendisplay", "backups")


class MigrationUnavailableError(HomeAssistantError):
    """The display did not answer; it may be asleep."""


class MigrationFailedError(HomeAssistantError):
    """The config could not be migrated; the display keeps what it had."""


@contextlib.asynccontextmanager
async def _async_connected(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> AsyncIterator[Device]:
    """Connect over BLE; a display that does not answer raises ``MigrationUnavailableError``."""
    # Imported here: __init__ imports this module.
    from . import _get_encryption_key

    address = entry.unique_id
    assert address is not None
    ble_device = async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise MigrationUnavailableError
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(ble_connection(address, "config migration"))
        try:
            async with asyncio.timeout(SETUP_DEADLINE_S):
                device = await stack.enter_async_context(
                    connect(
                        address=address,
                        ble_device=ble_device,
                        encryption_key=_get_encryption_key(entry),
                        key_store=EntryKeyStore(hass, entry),
                    )
                )
        except (OpenDisplayError, TimeoutError) as err:
            raise MigrationUnavailableError from err
        yield device


async def _async_plan(hass: HomeAssistant, device: Device) -> MigrationPlan:
    database = await hass.async_add_executor_job(PanelDatabase.load)
    return device.config.plan_migration(database)


async def async_plan_migration(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> MigrationPlan:
    """Return what the display's config needs, from the config it holds now."""
    async with _async_connected(hass, entry) as device:
        return await _async_plan(hass, device)


def _write_backup(directory: Path, stem: str, config: GlobalConfig) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    document = json.dumps(config_to_json(strip_secrets(config)), indent=2)
    for attempt in range(1, 100):
        path = directory / (
            f"{stem}.json" if attempt == 1 else f"{stem}-{attempt}.json"
        )
        # Owner-readable only and never overwritten, as `opendisplay backup-config` writes it.
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(document)
        return path
    raise FileExistsError(directory / f"{stem}.json")


async def async_migrate(hass: HomeAssistant, entry: OpenDisplayConfigEntry) -> Path:
    """Back up the display's config, write it with drive data, and return the backup's path.

    Raises:
        MigrationUnavailableError: The display did not answer.
        MigrationFailedError: The plan is blocked, the write did not read back, or the
            display still cannot draw afterwards.

    """
    async with _async_connected(hass, entry) as device:
        plan = await _async_plan(hass, device)
        config = device.config.cached
        if not plan.needed or plan.blocked or config is None:
            raise MigrationFailedError(plan.reason)
        stem = f"{slugify(entry.title)}-{dt_util.now().strftime('%Y%m%d-%H%M%S')}"
        try:
            backup = await hass.async_add_executor_job(
                _write_backup, Path(hass.config.path(*BACKUP_DIR)), stem, config
            )
        except OSError as err:
            raise MigrationFailedError(f"the backup could not be saved: {err}") from err
        try:
            await write_and_verify(device, apply_migration(config, plan))
        except (ConfigMismatchError, OpenDisplayError, TimeoutError) as err:
            raise MigrationFailedError(str(err)) from err
        if device.profile.needs_migration:
            raise MigrationFailedError(
                "the display still reports that it needs migration"
            )
    return backup


def settings_for_firmware(
    config: GlobalConfig, firmware: FirmwareVersion, *, accept_untested: bool = False
) -> GlobalConfig | None:
    """Return a 2.x display's ``config`` as firmware 3 takes it, or None when it needs the user.

    Planned for ``firmware`` (drive data for its panel) and without secrets, which an
    unclaimed display refuses as a whole. Blocked drive data, and untested drive data
    unless ``accept_untested``, is left to the user. Loads the panel database: run it in
    the executor.
    """
    plan = plan_move(config, PanelDatabase.load(), firmware=firmware)
    if plan.blocked or (plan.needs_confirmation and not accept_untested):
        return None
    clean = strip_secrets(config)
    return config_for_firmware(
        apply_migration(clean, plan) if plan.needed else clean, firmware
    )


async def async_plan_restore(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry
) -> MigrationPlan:
    """Return what the cached config needs for the firmware the display runs."""
    runtime = entry.runtime_data
    database = await hass.async_add_executor_job(PanelDatabase.load)
    return plan_move(runtime.device_config, database, firmware=runtime.firmware)


async def async_restore_settings(
    hass: HomeAssistant, entry: OpenDisplayConfigEntry, *, accept_untested: bool = False
) -> bool:
    """Write the cached config to a display that has none; return whether it was written.

    The display came back from a move over USB without its settings, unclaimed, so it
    takes a config without a key (SECURITY_V2 § 10.4). A display that has a config is
    left alone. Its first boot after the move put it in claim mode, where it refuses
    images for up to 10 minutes: once the settings are in, claim mode is ended (the
    display reboots into normal mode), as the entry has no key to claim it with.

    Raises:
        MigrationUnavailableError: The display did not answer.
        MigrationFailedError: The config needs the user, or did not read back.

    """
    async with _async_connected(hass, entry) as device:
        if device.config.cached is not None:
            return False
        config = await hass.async_add_executor_job(
            partial(
                settings_for_firmware,
                entry.runtime_data.device_config,
                device.profile.firmware,
                accept_untested=accept_untested,
            )
        )
        if config is None:
            raise MigrationFailedError(
                "the drive data for its panel needs your confirmation"
            )
        try:
            await write_and_verify(device, config)
        except (ConfigMismatchError, OpenDisplayError, TimeoutError) as err:
            raise MigrationFailedError(str(err)) from err
        try:
            if (await device.security.refresh_status()).claim_mode:
                await device.security.use_without_key()
        except (OpenDisplayError, TimeoutError) as err:
            # The settings are in; claim mode then times out by itself.
            _LOGGER.debug("%s: claim mode not ended: %s", entry.unique_id, err)
    return True


_NEEDS_MIGRATION_PREFIX = "needs_migration_"


def needs_migration_issue_id(entry: ConfigEntry) -> str:
    """Return the repair issue id for a display that has no drive data for its panel."""
    return f"{_NEEDS_MIGRATION_PREFIX}{entry.entry_id}"


@callback
def async_update_needs_migration_issue(
    hass: HomeAssistant, entry: ConfigEntry, needs_migration: bool
) -> None:
    """Raise the issue while the display cannot draw its panel, and remove it after."""
    issue_id = needs_migration_issue_id(entry)
    if not needs_migration:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="needs_migration",
        translation_placeholders={"name": entry.title},
        data={"entry_id": entry.entry_id},
    )


_SETTINGS_LOST_PREFIX = "settings_lost_"


def settings_lost_issue_id(entry: ConfigEntry) -> str:
    """Return the repair issue id for a display that has lost its config."""
    return f"{_SETTINGS_LOST_PREFIX}{entry.entry_id}"


@callback
def async_update_settings_lost_issue(
    hass: HomeAssistant, entry: ConfigEntry, settings_lost: bool
) -> None:
    """Raise the issue while the display has no config, and remove it after.

    A display moved to firmware 3 over USB can lose its config. The entry keeps running
    on the config Home Assistant cached, which the fix flow writes back. Not for an
    entry with a key: the display came back unclaimed, and the key has to be set up
    again first, so the issue only explains.
    """
    issue_id = settings_lost_issue_id(entry)
    if not settings_lost:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    restorable = not entry.data.get(CONF_ENCRYPTION_KEY)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=restorable,
        severity=ir.IssueSeverity.ERROR,
        translation_key="settings_lost_restore" if restorable else "settings_lost",
        translation_placeholders={"name": entry.title},
        data={"entry_id": entry.entry_id},
    )


@callback
def async_display_lost_settings(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether the last setup found the display without a config."""
    issue_id = settings_lost_issue_id(entry)
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


@callback
def async_display_needs_migration(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether the last setup found the display without drive data."""
    issue_id = needs_migration_issue_id(entry)
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


class KeyRotatedRepairFlow(RepairsFlow):
    """Show the display's new key, for the other apps that used the old one."""

    def __init__(self, entry_id: str) -> None:
        """Remember which entry's key to show."""
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Start at the confirmation step."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Show the key until the user confirms they have it."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if user_input is not None or entry is None:
            return self.async_create_entry(data={})
        # Read from the entry when the flow opens, so the issue never stores the key.
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={
                "name": entry.title,
                "key": entry.data.get(CONF_ENCRYPTION_KEY, ""),
            },
        )


class RestoreSettingsRepairFlow(RepairsFlow):
    """Write the cached settings back to a display that lost them in a move."""

    def __init__(self, entry_id: str) -> None:
        """Remember which entry's display to restore."""
        self._entry_id = entry_id
        self._placeholders: dict[str, str] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Plan the cached settings for the display's firmware and show the step."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_create_entry(data={})
        plan = await async_plan_restore(self.hass, entry)
        if plan.blocked:
            return self.async_abort(
                reason="restore_blocked",
                description_placeholders={"reason": plan.reason},
            )
        self._placeholders = {"name": entry.title, "panel": _panel_name(plan)}
        if plan.needs_confirmation:
            return await self.async_step_confirm_untested()
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Write the settings once the user confirms."""
        return await self._async_write("confirm", user_input, accept_untested=False)

    async def async_step_confirm_untested(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Write settings with drive data nobody has watched draw on this panel yet."""
        return await self._async_write(
            "confirm_untested", user_input, accept_untested=True
        )

    async def _async_write(
        self, step_id: str, user_input: dict[str, Any] | None, *, accept_untested: bool
    ) -> RepairsFlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if user_input is not None and entry is not None:
            try:
                await async_restore_settings(
                    self.hass, entry, accept_untested=accept_untested
                )
            except MigrationUnavailableError:
                errors["base"] = "cannot_connect"
            except MigrationFailedError:
                errors["base"] = "write_failed"
            else:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id=step_id, description_placeholders=self._placeholders, errors=errors
        )


_ESP_USB_MOVE_PREFIX = "esp_usb_move_"


def esp_usb_move_issue_id(entry: ConfigEntry) -> str:
    """Return the repair issue id for a 2.x ESP32 display that can move to firmware 3 over USB."""
    return f"{_ESP_USB_MOVE_PREFIX}{entry.entry_id}"


@callback
def async_update_esp_usb_move_issue(
    hass: HomeAssistant,
    entry: ConfigEntry,
    boards: Sequence[tuple[str, str]] | None,
    error: str | None = None,
) -> None:
    """Offer the move over USB with the chip's ``(board, label)`` pairs; None removes it.

    ``error`` says why the last move did not complete.
    """
    issue_id = esp_usb_move_issue_id(entry)
    if boards is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    placeholders = {"name": entry.title}
    if error is not None:
        placeholders["error"] = error
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="esp_usb_move" if error is None else "esp_usb_move_failed",
        translation_placeholders=placeholders,
        data={"entry_id": entry.entry_id, "boards": json.dumps(list(boards))},
    )


@callback
def async_esp_usb_move_error(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Return why the last move over USB failed, as the issue says, or None."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, esp_usb_move_issue_id(entry))
    if issue is None or issue.translation_placeholders is None:
        return None
    return issue.translation_placeholders.get("error")


class EspUsbMoveRepairFlow(RepairsFlow):
    """Ask for a 2.x ESP32 display's release board and USB port, then start its move."""

    def __init__(self, entry_id: str, boards: Sequence[tuple[str, str]]) -> None:
        """Remember the entry and the ``(board, label)`` pairs its chip can take."""
        self._entry_id = entry_id
        self._boards = boards

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Show the boards and the serial ports; start the move with the chosen pair.

        A USB-UART bridge has no serial number to tell the display by, so every USB port
        (on the host or an ESPHome proxy) is listed that no integration or app uses: the move resets the chip on the port
        through DTR and RTS, which would also reset a Zigbee or Z-Wave stick. Before
        writing, py-opendisplay checks the chip id in the loader.
        """
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        scanned = await async_scan_serial_ports(self.hass)
        consumers = await async_get_serial_port_consumers(self.hass, scanned)
        ports = {
            port.device: f"{port.description or port.device} ({port.device})"
            for port in scanned
            if isinstance(port, USBDevice) and not consumers.get(port.device)
        }
        errors: dict[str, str] = {}
        if user_input is not None and user_input.get("port") in ports:
            start = (
                entry.runtime_data.start_esp_usb_move
                if entry.state is ConfigEntryState.LOADED
                else None
            )
            if start is None or not start(user_input["board"], user_input["port"]):
                return self.async_abort(
                    reason="not_ready", description_placeholders={"name": entry.title}
                )
            # The issue stays until the display runs firmware 3, and says why if the
            # move fails: finishing the flow would delete it, maybe after a quick failure.
            return self.async_abort(
                reason="move_started", description_placeholders={"name": entry.title}
            )
        if not ports:
            errors["base"] = "no_usb_port"
        fields: dict[Any, Any] = {
            vol.Required(
                "board",
                **({"default": self._boards[0][0]} if len(self._boards) == 1 else {}),
            ): _select([(board, label) for board, label in self._boards])
        }
        if ports:
            fields[
                vol.Required(
                    "port",
                    **({"default": next(iter(ports))} if len(ports) == 1 else {}),
                )
            ] = _select(list(ports.items()))
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"name": entry.title},
        )


def _select(options: Sequence[tuple[str, str]]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=value, label=label) for value, label in options
            ],
            mode=SelectSelectorMode.LIST,
        )
    )


def _panel_name(plan: MigrationPlan) -> str:
    if isinstance(plan.entry, PanelEntry):
        return f"{plan.entry.name} (0x{plan.entry.panel_ic_type:04X})"
    return f"0x{plan.panel_ic_type:04X}" if plan.panel_ic_type is not None else "?"


class NeedsMigrationRepairFlow(RepairsFlow):
    """Add the panel's drive data to the display's config, after a backup."""

    def __init__(self, entry_id: str) -> None:
        """Remember which entry's display to migrate."""
        self._entry_id = entry_id
        self._placeholders: dict[str, str] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Read the display's config and show what would be written."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        try:
            plan = await async_plan_migration(self.hass, entry)
        except MigrationUnavailableError:
            return self.async_abort(
                reason="cannot_connect", description_placeholders={"name": entry.title}
            )
        if not plan.needed:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data={})
        if plan.blocked:
            return self.async_abort(
                reason="migration_blocked",
                description_placeholders={"reason": plan.reason},
            )
        self._placeholders = {"name": entry.title, "panel": _panel_name(plan)}
        if plan.needs_confirmation:
            return await self.async_step_confirm_untested()
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Write the drive data once the user confirms."""
        return await self._async_write("confirm", user_input)

    async def async_step_confirm_untested(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Write drive data that nobody has watched draw on this panel yet."""
        return await self._async_write("confirm_untested", user_input)

    async def _async_write(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> RepairsFlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if user_input is not None and entry is not None:
            try:
                await async_migrate(self.hass, entry)
            except MigrationUnavailableError:
                errors["base"] = "cannot_connect"
            except MigrationFailedError:
                errors["base"] = "write_failed"
            else:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id=step_id, description_placeholders=self._placeholders, errors=errors
        )


_UNCLAIMED_PREFIX = "unclaimed_"


def unclaimed_issue_id(entry: ConfigEntry) -> str:
    """Return the repair issue id for a display that nobody has claimed."""
    return f"{_UNCLAIMED_PREFIX}{entry.entry_id}"


@callback
def async_update_unclaimed_issue(
    hass: HomeAssistant, entry: ConfigEntry, status: SecStatus | None
) -> None:
    """Raise the issue while nobody owns a display that can be claimed, and remove it after."""
    issue_id = unclaimed_issue_id(entry)
    if status is None or not claim_offered(status):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="unclaimed",
        translation_placeholders={"name": entry.title},
        data={"entry_id": entry.entry_id, "uid": status.uid.hex()},
    )


class ClaimRepairFlow(ClaimSteps, RepairsFlow):
    """Claim an unclaimed display; its key goes into the entry, which then reloads."""

    def __init__(self, entry_id: str, uid: str) -> None:
        """Remember which entry's display to claim."""
        self._entry_id = entry_id
        self._claim_uid = bytes.fromhex(uid)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Offer the claim of the entry's display."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.unique_id is None:
            return self.async_create_entry(data={})
        self._entry = entry
        self._claim_address, self._claim_name = entry.unique_id, entry.title
        return await self.async_step_claim_start()

    @callback
    def _claim_take_key(self, key: bytes, *, proven: bool) -> None:
        """Give the key to the entry; every connection to the display uses it from now on."""
        store = EntryKeyStore(self.hass, self._entry)
        if proven:
            store.promote(self._claim_name, key, uid=self._claim_uid)
        else:
            store.add_candidate(self._claim_name, key, "claim")

    async def _async_claim_finished(self) -> RepairsFlowResult:
        """Reload the entry, which now connects with the new key; the issue goes."""
        self.hass.config_entries.async_schedule_reload(self._entry_id)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for an OpenDisplay issue."""
    assert data is not None
    entry_id = str(data["entry_id"])
    if issue_id.startswith(_NEEDS_MIGRATION_PREFIX):
        return NeedsMigrationRepairFlow(entry_id)
    if issue_id.startswith(_SETTINGS_LOST_PREFIX):
        return RestoreSettingsRepairFlow(entry_id)
    if issue_id.startswith(_UNCLAIMED_PREFIX):
        return ClaimRepairFlow(entry_id, str(data["uid"]))
    if issue_id.startswith(_ESP_USB_MOVE_PREFIX):
        boards = [
            (str(board), str(label)) for board, label in json.loads(str(data["boards"]))
        ]
        return EspUsbMoveRepairFlow(entry_id, boards)
    return KeyRotatedRepairFlow(entry_id)
