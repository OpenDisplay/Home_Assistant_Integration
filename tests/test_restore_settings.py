"""Test restoring a display's settings after a move over USB lost them."""

from collections.abc import AsyncIterator
import contextlib
import dataclasses
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from opendisplay import OpenDisplayError
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.panels import MigrationPlan, TargetClass
from opendisplay.setup.configure import strip_secrets
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.opendisplay.const import (
    CONF_CACHED_STATE,
    CONF_ENCRYPTION_KEY,
    CONF_RESTORE_SETTINGS,
    DOMAIN,
)
from custom_components.opendisplay.repairs import (
    MigrationFailedError,
    MigrationUnavailableError,
    async_restore_settings,
    settings_lost_issue_id,
)

from . import DEVICE_CONFIG, ENCRYPTION_KEY, make_cached_state

_REPAIRS = "custom_components.opendisplay.repairs"
_INIT = "custom_components.opendisplay"
V3 = FirmwareVersion(major=3, minor=4, patch=0, sha="")


@pytest.fixture
def firmware_version() -> FirmwareVersion:
    """Report firmware 3.4.0, as after the move."""
    return V3


@pytest.fixture
def config_entry_data() -> dict[str, Any]:
    """Return entry data with the config cached before the move, and no key."""
    return {CONF_CACHED_STATE: make_cached_state()}


@pytest.fixture(autouse=True)
def lost_settings(mock_opendisplay_device: MagicMock) -> None:
    """Let the display answer without a config, as after a move over USB."""
    mock_opendisplay_device.config = None
    mock_opendisplay_device.landing_url.side_effect = RuntimeError(
        "Device config unknown - interrogate first or provide config"
    )


def _plan(**changes: Any) -> MigrationPlan:
    plan = MigrationPlan(
        needed=True,
        blocked=False,
        reason="adds drive data",
        panel_ic_type=0x0023,
        target_class=TargetClass.DEFAULT,
    )
    return dataclasses.replace(plan, **changes)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})


# --- the repair ---------------------------------------------------------------


async def test_without_a_key_the_repair_can_restore(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The user confirms; the cached settings are written and the display reloaded."""
    await _setup(hass, mock_config_entry)
    issue_id = settings_lost_issue_id(mock_config_entry)
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue.is_fixable
    assert issue.translation_key == "settings_lost_restore"

    with (
        patch(f"{_REPAIRS}.async_plan_restore", return_value=_plan()),
        patch(f"{_REPAIRS}.async_restore_settings", return_value=True) as restore,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        client = await hass_client()
        flow = await start_repair_fix_flow(client, DOMAIN, issue_id)
        assert flow["step_id"] == "confirm"
        flow = await process_repair_fix_flow(client, flow["flow_id"])

    assert flow["type"] == "create_entry"
    restore.assert_awaited_once()
    assert restore.await_args.kwargs == {"accept_untested": False}
    reload.assert_called_once_with(mock_config_entry.entry_id)


async def test_untested_drive_data_gets_its_own_warning(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Drive data nobody watched on this panel is written only after a warning."""
    await _setup(hass, mock_config_entry)

    with (
        patch(
            f"{_REPAIRS}.async_plan_restore",
            return_value=_plan(needs_confirmation=True),
        ),
        patch(f"{_REPAIRS}.async_restore_settings", return_value=True) as restore,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        client = await hass_client()
        flow = await start_repair_fix_flow(
            client, DOMAIN, settings_lost_issue_id(mock_config_entry)
        )
        assert flow["step_id"] == "confirm_untested"
        await process_repair_fix_flow(client, flow["flow_id"])

    assert restore.await_args.kwargs == {"accept_untested": True}


async def test_blocked_drive_data_says_why(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Settings that cannot be planned for firmware 3 are not offered."""
    await _setup(hass, mock_config_entry)

    with patch(
        f"{_REPAIRS}.async_plan_restore",
        return_value=_plan(blocked=True, reason="no drive data for this panel"),
    ):
        client = await hass_client()
        flow = await start_repair_fix_flow(
            client, DOMAIN, settings_lost_issue_id(mock_config_entry)
        )

    assert flow["type"] == "abort"
    assert flow["reason"] == "restore_blocked"


async def test_an_unreachable_display_can_be_tried_again(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The form stays, with the reason, and nothing is reloaded."""
    await _setup(hass, mock_config_entry)

    with (
        patch(f"{_REPAIRS}.async_plan_restore", return_value=_plan()),
        patch(
            f"{_REPAIRS}.async_restore_settings",
            side_effect=MigrationUnavailableError,
        ),
    ):
        client = await hass_client()
        flow = await start_repair_fix_flow(
            client, DOMAIN, settings_lost_issue_id(mock_config_entry)
        )
        flow = await process_repair_fix_flow(client, flow["flow_id"])

    assert flow["type"] == "form"
    assert flow["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    "config_entry_data",
    [{CONF_CACHED_STATE: make_cached_state(), CONF_ENCRYPTION_KEY: ENCRYPTION_KEY}],
)
async def test_with_a_key_the_repair_only_explains(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The display came back unclaimed, with a key Home Assistant still holds."""
    await _setup(hass, mock_config_entry)

    issue = issue_registry.async_get_issue(
        DOMAIN, settings_lost_issue_id(mock_config_entry)
    )
    assert not issue.is_fixable
    assert issue.translation_key == "settings_lost"


# --- the write ----------------------------------------------------------------


def _connected(device: MagicMock) -> Any:
    @contextlib.asynccontextmanager
    async def connected(hass: HomeAssistant, entry: Any) -> AsyncIterator[MagicMock]:
        yield device

    return connected


def _device(cached: Any = None, *, claim_mode: bool = False) -> MagicMock:
    device = MagicMock()
    device.config.cached = cached
    device.profile.firmware = V3
    device.security.refresh_status = AsyncMock(
        return_value=MagicMock(claim_mode=claim_mode)
    )
    device.security.use_without_key = AsyncMock()
    return device


async def test_the_restore_writes_the_planned_settings(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """The cached settings, planned for the display's firmware, are written and read back."""
    await _setup(hass, mock_config_entry)
    planned = strip_secrets(DEVICE_CONFIG)

    with (
        patch(f"{_REPAIRS}._async_connected", _connected(_device())),
        patch(
            f"{_REPAIRS}.settings_for_firmware", return_value=planned
        ) as settings_for,
        patch(f"{_REPAIRS}.write_and_verify", AsyncMock()) as write,
    ):
        assert await async_restore_settings(hass, mock_config_entry) is True

    assert settings_for.call_args.args[1] == V3
    assert write.await_args.args[1] is planned


async def test_after_the_restore_claim_mode_ends(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """A display back from a move is in claim mode, where it refuses images for 10 minutes.

    Once its settings are written and checked, claim mode is ended: the display reboots
    into normal mode and draws at once.
    """
    await _setup(hass, mock_config_entry)
    device = _device(claim_mode=True)
    order = MagicMock()
    device.security.use_without_key.side_effect = lambda: order("exit")

    with (
        patch(f"{_REPAIRS}._async_connected", _connected(device)),
        patch(
            f"{_REPAIRS}.settings_for_firmware",
            return_value=strip_secrets(DEVICE_CONFIG),
        ),
        patch(
            f"{_REPAIRS}.write_and_verify",
            AsyncMock(side_effect=lambda *a: order("write")),
        ),
    ):
        assert await async_restore_settings(hass, mock_config_entry) is True

    assert [c.args[0] for c in order.call_args_list] == ["write", "exit"]


async def test_outside_claim_mode_nothing_more_is_sent(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """A restore from the repair, after claim mode timed out, only writes."""
    await _setup(hass, mock_config_entry)
    device = _device(claim_mode=False)

    with (
        patch(f"{_REPAIRS}._async_connected", _connected(device)),
        patch(
            f"{_REPAIRS}.settings_for_firmware",
            return_value=strip_secrets(DEVICE_CONFIG),
        ),
        patch(f"{_REPAIRS}.write_and_verify", AsyncMock()),
    ):
        assert await async_restore_settings(hass, mock_config_entry) is True

    device.security.use_without_key.assert_not_awaited()


async def test_claim_mode_that_does_not_end_still_counts_as_restored(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """The settings are in; claim mode then times out by itself."""
    await _setup(hass, mock_config_entry)
    device = _device(claim_mode=True)
    device.security.use_without_key.side_effect = OpenDisplayError("no answer")

    with (
        patch(f"{_REPAIRS}._async_connected", _connected(device)),
        patch(
            f"{_REPAIRS}.settings_for_firmware",
            return_value=strip_secrets(DEVICE_CONFIG),
        ),
        patch(f"{_REPAIRS}.write_and_verify", AsyncMock()),
    ):
        assert await async_restore_settings(hass, mock_config_entry) is True


async def test_a_display_with_settings_is_left_alone(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Settings that came back some other way are never overwritten."""
    await _setup(hass, mock_config_entry)

    with (
        patch(f"{_REPAIRS}._async_connected", _connected(_device(DEVICE_CONFIG))),
        patch(f"{_REPAIRS}.write_and_verify", AsyncMock()) as write,
    ):
        assert await async_restore_settings(hass, mock_config_entry) is False

    write.assert_not_awaited()


async def test_settings_that_need_the_user_are_not_written(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """Untested or blocked drive data: the restore stops, the repair asks."""
    await _setup(hass, mock_config_entry)

    with (
        patch(f"{_REPAIRS}._async_connected", _connected(_device())),
        patch(f"{_REPAIRS}.settings_for_firmware", return_value=None),
        patch(f"{_REPAIRS}.write_and_verify", AsyncMock()) as write,
        pytest.raises(MigrationFailedError),
    ):
        await async_restore_settings(hass, mock_config_entry)

    write.assert_not_awaited()


# --- after a move -------------------------------------------------------------


@pytest.fixture
def restore_after_move() -> Any:
    """Patch the restore setup starts after a move; no waits between attempts."""
    with (
        patch(f"{_INIT}.async_restore_settings", AsyncMock(return_value=True)) as mock,
        patch(f"{_INIT}.RESTORE_RETRY_S", 0),
    ):
        yield mock


@pytest.mark.parametrize(
    "config_entry_data",
    [{CONF_CACHED_STATE: make_cached_state(), CONF_RESTORE_SETTINGS: True}],
)
async def test_after_a_move_the_settings_come_back_by_themselves(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    restore_after_move: AsyncMock,
) -> None:
    """The move left a mark: setup restores the settings and reloads, once."""
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _setup(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    restore_after_move.assert_awaited_once()
    reload.assert_called_once_with(mock_config_entry.entry_id)
    assert CONF_RESTORE_SETTINGS not in mock_config_entry.data


async def test_without_a_move_nothing_is_written(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    restore_after_move: AsyncMock,
) -> None:
    """A display whose config was cleared on purpose keeps it cleared."""
    await _setup(hass, mock_config_entry)

    restore_after_move.assert_not_awaited()


@pytest.mark.parametrize(
    "config_entry_data",
    [{CONF_CACHED_STATE: make_cached_state(), CONF_RESTORE_SETTINGS: True}],
)
async def test_an_unreachable_display_is_tried_again_then_left_to_the_repair(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    restore_after_move: AsyncMock,
) -> None:
    """After a move the display may refuse writes for a while: a few tries, then the repair."""
    restore_after_move.side_effect = MigrationUnavailableError

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _setup(hass, mock_config_entry)

    assert restore_after_move.await_count == 3
    reload.assert_not_called()
    assert CONF_RESTORE_SETTINGS not in mock_config_entry.data


@pytest.mark.parametrize(
    "config_entry_data",
    [{CONF_CACHED_STATE: make_cached_state(), CONF_RESTORE_SETTINGS: True}],
)
async def test_settings_that_went_along_clear_the_mark(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_opendisplay_device: MagicMock,
    restore_after_move: AsyncMock,
) -> None:
    """The install carried the settings: nothing to restore."""
    mock_opendisplay_device.config = DEVICE_CONFIG
    mock_opendisplay_device.landing_url.side_effect = None

    await _setup(hass, mock_config_entry)

    restore_after_move.assert_not_awaited()
    assert CONF_RESTORE_SETTINGS not in mock_config_entry.data
