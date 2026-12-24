"""Test DeliveryManager: the queue that holds work for a sleeping tag.

Only the connection touchpoints are patched, in the transport module namespace
that owns the connect/fallback flow. The config entry, its runtime_data, the
event bus and the expiry timers are all real, so a deadline is fired by moving
Home Assistant's clock rather than by hand-calling a captured callback.
"""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from opendisplay import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    DriveModeImage,
    PartialState,
    RefreshMode,
    Sec2KeyRequiredError,
)
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant.components.bluetooth import inject_bluetooth_service_info

from custom_components.opendisplay import delivery as delivery_mod
from custom_components.opendisplay.binary_sensor import OpenDisplayUpdatePendingSensor
from custom_components.opendisplay.ble_lock import async_get_ble_lock, ble_connection
from custom_components.opendisplay.const import (
    CONF_ENCRYPTION_KEY,
    EVENT_CONTENT_DELIVERED,
    EVENT_CONTENT_EXPIRED,
    SIGNAL_IMAGE_UPDATED,
)
from custom_components.opendisplay.delivery import DeliveryManager, next_upload_order

from . import (
    TEST_ADDRESS as ADDRESS,
    connection_fails,
    connects_to,
    connects_via,
    make_drive_mode_device_config,
    make_sleepy_device_config,
    make_v1_service_info,
)

# Every test here is about a tag that sleeps: a device that is always awake
# delivers immediately and never queues anything.
pytestmark = pytest.mark.parametrize(
    "device_config", [make_sleepy_device_config()], ids=[""]
)


@pytest.fixture
def platforms() -> list[Platform]:
    """No platforms; these tests drive the manager directly."""
    return []


@pytest.fixture
async def entry(mock_config_entry: MockConfigEntry, setup_entry) -> MockConfigEntry:
    """Return a loaded config entry for a deep-sleeping device."""
    await setup_entry()
    return mock_config_entry


@pytest.fixture
async def manager(
    hass: HomeAssistant, entry: MockConfigEntry
) -> AsyncGenerator[DeliveryManager]:
    """Return a manager bound to the real entry, as async_setup_entry builds one."""
    mgr = DeliveryManager(hass, entry)
    yield mgr
    # Unloading the entry shuts down the entry's own manager, not this one, so
    # its expiry timer would otherwise outlive the test.
    await mgr.async_shutdown()


def _submit(mgr: DeliveryManager, device_id: str = "dev1", **overrides):
    """Queue an image the way the upload service does."""
    kwargs = {
        "prepared": (b"img", None, object()),
        "refresh_mode": RefreshMode.FULL,
        "preview_jpeg": b"jpeg",
        "device_id": device_id,
        "order": next_upload_order(),
    }
    kwargs.update(overrides)
    return mgr.submit_upload(**kwargs)


def _reauth_flows(hass: HomeAssistant) -> list:
    """Return the reauth flows currently in progress for this integration."""
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler("opendisplay")
        if flow["context"]["source"] == "reauth"
    ]


def _uploading_device() -> MagicMock:
    """Return a device mock that accepts a prepared image."""
    device = MagicMock()
    device.upload_prepared_image = AsyncMock()
    return device


# --- queueing --------------------------------------------------------------


async def test_submit_upload_queues_and_reports(manager: DeliveryManager) -> None:
    """A submitted frame is held with a queued-at stamp and an expiry."""
    receipt = _submit(manager)

    assert receipt.status == "queued"
    assert manager.state.pending is True
    assert manager.state.queued_at is not None
    assert manager.state.expires_at is not None


async def test_latest_wins_replaces_the_queued_frame(manager: DeliveryManager) -> None:
    """A newer frame supersedes an older one instead of queueing behind it."""
    _submit(manager, device_id="first")
    first_queued_at = manager.state.queued_at

    _submit(manager, device_id="second")

    assert manager._pending_upload.device_id == "second"
    assert manager.state.queued_at >= first_queued_at


async def test_expiry_clears_the_slot_and_fires_an_event(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """Content that is never delivered is dropped once its deadline passes.

    The deadline is a real timer, so this advances Home Assistant's clock past
    the queue timeout rather than invoking the callback directly.
    """
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    _submit(manager, device_id="dev1")

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done()

    assert manager.state.pending is False
    assert manager.state.last_error == "expired"
    assert len(expired) == 1
    assert expired[0].data["device_id"] == "dev1"
    assert "queued_at" in expired[0].data


async def test_request_config_resync_sets_flags(
    entry: MockConfigEntry, manager: DeliveryManager
) -> None:
    """A resync request counts as pending work even with no image queued."""
    assert manager._has_pending_work() is False

    manager.request_config_resync()

    assert entry.runtime_data.config_resync_pending is True
    assert manager._has_pending_work() is True


async def test_notify_device_seen_starts_one_delivery(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """A wake starts a drain only when there is work, and only one at a time."""
    device = _uploading_device()
    with connects_to(device):
        manager.notify_device_seen()
        await hass.async_block_till_done()
        device.upload_prepared_image.assert_not_awaited()

        _submit(manager)
        manager.notify_device_seen()
        manager.notify_device_seen()  # already delivering
        await hass.async_block_till_done()

    device.upload_prepared_image.assert_awaited_once()


# --- draining --------------------------------------------------------------


async def test_drain_delivers_the_queued_upload(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """A successful drain uploads the frame and announces it."""
    delivered = async_capture_events(hass, EVENT_CONTENT_DELIVERED)
    device = _uploading_device()
    with connects_to(device):
        _submit(manager, device_id="dev1")
        await manager._deliver()
    await hass.async_block_till_done()

    device.upload_prepared_image.assert_awaited_once()
    assert manager.state.pending is False
    assert len(delivered) == 1


async def test_drain_ble_failure_keeps_the_slot_and_counts_an_attempt(
    manager: DeliveryManager,
) -> None:
    """A failed drain leaves the content queued for the next wake."""
    with connection_fails(BLEConnectionError("boom")):
        _submit(manager)
        await manager._deliver()

    assert manager.state.pending is True
    assert manager.state.attempts == 1


async def test_drain_deadline_raises_but_keeps_the_slot(
    manager: DeliveryManager,
) -> None:
    """Exceeding the delivery deadline raises loudly but does not lose content."""
    with connection_fails(TimeoutError()):
        _submit(manager)
        with pytest.raises(HomeAssistantError):
            await manager._deliver()

    assert manager.state.pending is True
    assert manager.state.attempts == 1
    assert "deadline exceeded" in (manager.state.last_error or "")
    # Background-task bookkeeping is cleaned up despite the raise.
    assert manager._delivering is False
    assert manager._delivery_task is None


async def test_drain_gives_up_after_max_attempts(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """The slot is dropped once the retry cap is hit, rather than retrying forever."""
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    with connection_fails(BLEConnectionError("boom")):
        _submit(manager)
        for attempt in range(1, delivery_mod.MAX_DELIVERY_ATTEMPTS + 1):
            await manager._deliver()
            if attempt < delivery_mod.MAX_DELIVERY_ATTEMPTS:
                assert manager.state.pending is True
                assert manager.state.attempts == attempt
    await hass.async_block_till_done()

    assert manager.state.pending is False
    assert manager.state.last_error == "failed"
    assert len(expired) == 1
    assert expired[0].data["attempts"] == delivery_mod.MAX_DELIVERY_ATTEMPTS


@pytest.mark.parametrize(
    "auth_error",
    [
        AuthenticationFailedError("wrong key"),
        # Issue #91's real case: firmware status 0x03 (encryption not
        # configured) surfaces as AuthenticationRequiredError.
        AuthenticationRequiredError("device has no encryption configured"),
        # A claimed firmware 3.0 device that none of the keys opens.
        Sec2KeyRequiredError(1),
    ],
    ids=["failed", "required", "sec2"],
)
async def test_drain_auth_failure_pauses_and_starts_reauth(
    hass: HomeAssistant, manager: DeliveryManager, auth_error: Exception
) -> None:
    """A rejected key pauses the manager rather than burning the retry budget."""
    with connection_fails(auth_error):
        _submit(manager)
        await manager._deliver()
    await hass.async_block_till_done()

    # The slot survives (only a reload drops it); what stops the retry is the
    # manager-wide pause, not a per-slot flag.
    assert manager._pending_upload is not None
    assert manager._auth_paused is True
    assert manager.state.auth_paused is True
    assert manager.state.last_error == "auth"
    assert manager._has_pending_work() is False
    assert _reauth_flows(hass)


@pytest.mark.parametrize(
    "auth_error",
    [
        AuthenticationFailedError("wrong key"),
        AuthenticationRequiredError("device has no encryption configured"),
        Sec2KeyRequiredError(1),
    ],
    ids=["failed", "required", "sec2"],
)
async def test_auth_failure_stops_a_resync_only_retry_loop(
    hass: HomeAssistant, manager: DeliveryManager, auth_error: Exception
) -> None:
    """Regression for issue #91.

    With only a config resync queued, the pause used to be applied to the
    upload slot alone, which was empty. _has_pending_work() stayed true and the
    next advertisement started another identical, doomed session: roughly 20 a
    minute, indefinitely, draining the tag's battery.
    """
    device = _uploading_device()
    with connection_fails(auth_error):
        manager.request_config_resync()
        assert manager._has_pending_work() is True
        await manager._deliver()

    # The work is still queued, but it is no longer deliverable.
    assert manager._pending_config_resync is True
    assert manager._has_pending_work() is False

    # So the next advertisement starts no second session.
    with connects_to(device):
        manager.notify_device_seen()
        await hass.async_block_till_done()
    device.upload_prepared_image.assert_not_awaited()
    assert manager._delivering is False


async def test_new_content_does_not_bypass_the_auth_pause(
    manager: DeliveryManager,
) -> None:
    """Queuing new content must not re-arm the storm while the pause stands.

    submit_upload is routinely automation-driven, so clearing the pause there
    would let a frame-changing automation restart delivery on every wake.
    """
    with connection_fails(AuthenticationFailedError("bad key")):
        manager.request_config_resync()
        await manager._deliver()

        _submit(manager, device_id="dev2")

    assert manager._pending_upload is not None
    assert manager._has_pending_work() is False
    # auth_paused is authoritative; last_error is best effort, because an
    # expiring slot can overwrite it with "expired".
    assert manager.state.auth_paused is True
    assert manager.state.last_error == "auth"


async def test_a_resync_request_does_not_unblock_the_auth_pause(
    manager: DeliveryManager,
) -> None:
    """The reboot edge fires on roughly every wake for a sleepy device.

    Clearing the pause in request_config_resync would therefore reopen exactly
    the loop this guards.
    """
    with connection_fails(AuthenticationFailedError("bad key")):
        manager.request_config_resync()
        await manager._deliver()

        manager.request_config_resync()

    assert manager._auth_paused is True
    assert manager._has_pending_work() is False


async def test_every_wake_source_shares_the_auth_gate(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """BLE, mDNS and the post-probe wake all pass through the same gate."""
    device = _uploading_device()
    with connection_fails(AuthenticationFailedError("bad key")):
        manager.request_config_resync()
        await manager._deliver()

    with connects_to(device):
        for source in ("ble", "mdns", "post-probe"):
            manager.notify_device_seen(source)
        await hass.async_block_till_done()

    device.upload_prepared_image.assert_not_awaited()


async def test_a_malformed_stored_key_pauses_without_looping(
    hass: HomeAssistant, entry: MockConfigEntry, manager: DeliveryManager
) -> None:
    """A malformed key returns normally from the drain, so it needs the pause too.

    _drain_once bails out on the _KEY_INVALID sentinel without raising, so no
    except clause ran and the work stayed deliverable, retried on every wake.

    The key is corrupted after setup on purpose: a key that is already
    malformed fails async_setup_entry outright, so the drain-time sentinel is
    only reachable once the entry is loaded.
    """
    device = _uploading_device()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ENCRYPTION_KEY: "not-32-chars"}
    )
    manager.request_config_resync()
    await manager._deliver()

    assert manager.state.auth_paused is True
    assert manager.state.last_error == "auth"
    assert manager._has_pending_work() is False

    with connects_to(device):
        manager.notify_device_seen()
        await hass.async_block_till_done()
    device.upload_prepared_image.assert_not_awaited()


async def test_submitting_after_an_expiry_reports_auth_not_the_stale_expiry(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """Auth failure, then expiry, then new content: the error must read "auth".

    _expire_upload overwrites last_error with "expired", so merely declining to
    clear it on submit would report a stale expiry against brand-new content.
    """
    with connection_fails(AuthenticationFailedError("bad key")):
        _submit(manager)
        await manager._deliver()

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
        await hass.async_block_till_done()
        assert manager.state.last_error == "expired"

        _submit(manager, device_id="dev2")

    assert manager.state.pending is True
    assert manager.state.auth_paused is True
    assert manager.state.last_error == "auth"
    assert manager._has_pending_work() is False


async def test_auth_paused_reaches_the_entities(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """The flag has to reach a reader, not just sit on the dataclass.

    last_error cannot carry this alone: a paused slot's expiry timer still
    fires and clobbers it with "expired".
    """
    with connection_fails(AuthenticationFailedError("bad key")):
        _submit(manager)
        await manager._deliver()
        # Expiry lands after the pause and overwrites last_error.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
        await hass.async_block_till_done()

    assert manager.state.last_error == "expired"
    assert manager.state.auth_paused is True

    sensor = OpenDisplayUpdatePendingSensor(ADDRESS, manager)
    assert sensor.extra_state_attributes["auth_paused"] is True
    assert sensor.extra_state_attributes["last_error"] == "expired"


async def test_drain_config_resync_updates_runtime_and_cache(
    entry: MockConfigEntry, manager: DeliveryManager
) -> None:
    """A resync re-reads firmware and config, and refreshes the dark-start cache."""
    device = _uploading_device()
    device.read_firmware_version = AsyncMock(
        return_value={"major": 1, "minor": 2, "sha": "abc"}
    )
    device.is_flex = False
    device.landing_url = MagicMock(return_value="http://landing")
    device.config = MagicMock()

    with (
        connects_to(device),
        patch("custom_components.opendisplay._write_cache") as cache,
    ):
        manager.request_config_resync()
        await manager._deliver()

    assert entry.runtime_data.config_resync_pending is False
    assert manager._pending_config_resync is False
    assert entry.runtime_data.firmware == {"major": 1, "minor": 2, "sha": "abc"}
    cache.assert_called_once()


@pytest.mark.parametrize("changed", [True, False])
async def test_a_resync_that_finds_another_config_reloads_the_entry(
    hass: HomeAssistant, entry: MockConfigEntry, manager: DeliveryManager, changed: bool
) -> None:
    """The entities were built from the config at setup: another one rebuilds them."""
    device = _uploading_device()
    device.read_firmware_version = AsyncMock(
        return_value={"major": 1, "minor": 2, "sha": "abc"}
    )
    device.is_flex = False
    device.landing_url = MagicMock(return_value="http://landing")
    device.config = MagicMock() if changed else entry.runtime_data.device_config

    with (
        connects_to(device),
        patch("custom_components.opendisplay._write_cache"),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        manager.request_config_resync()
        await manager._deliver()
        await hass.async_block_till_done()

    assert reload.call_count == (1 if changed else 0)


async def test_shutdown_detaches_from_wakes_and_cancels_the_expiry(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """After shutdown the manager stops reacting to the device entirely.

    Both halves matter on unload: an advertisement must no longer start a
    drain, and the queue-timeout timer must not outlive the entry.
    """
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    manager.async_start()
    _submit(manager)

    await manager.async_shutdown()

    device = _uploading_device()
    with connects_to(device):
        inject_bluetooth_service_info(hass, make_v1_service_info())
        await hass.async_block_till_done()
    device.upload_prepared_image.assert_not_awaited()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done()
    assert not expired


# --- content queued while older content is being sent -----------------------

OLD_FRAME = (b"old", None, object())
NEW_FRAME = (b"new", None, object())


def _device_overtaken_by_new_content(
    manager: DeliveryManager, error: Exception | None = None
) -> MagicMock:
    """Return a device that gets a newer frame queued while it takes the first one.

    The first send then ends with ``error``, if any; later ones succeed.
    """
    device = _uploading_device()

    async def _send(*_args, **_kwargs) -> None:
        if device.upload_prepared_image.await_count == 1:
            _submit(manager, "new", prepared=NEW_FRAME, preview_jpeg=b"new jpeg")
            if error is not None:
                raise error

    device.upload_prepared_image.side_effect = _send
    return device


def _sent_frames(device: MagicMock) -> list:
    """Return the prepared frames the device was sent, oldest first."""
    return [call.args[0] for call in device.upload_prepared_image.await_args_list]


async def test_content_queued_during_a_drain_is_delivered_after_it(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """Finishing the older frame neither drops nor hides the newer one."""
    delivered = async_capture_events(hass, EVENT_CONTENT_DELIVERED)
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    previews: list[bytes] = []

    @callback
    def _capture(jpeg: bytes) -> None:
        previews.append(jpeg)

    async_dispatcher_connect(hass, f"{SIGNAL_IMAGE_UPDATED}_{ADDRESS}", _capture)
    device = _device_overtaken_by_new_content(manager)

    with connects_to(device):
        _submit(manager, "old", prepared=OLD_FRAME, preview_jpeg=b"old jpeg")
        manager.notify_device_seen()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert _sent_frames(device) == [OLD_FRAME, NEW_FRAME]
    assert [event.data["device_id"] for event in delivered] == ["old", "new"]
    assert manager.state.pending is False
    assert manager.state.last_error is None
    # Once the newer frame is on show, the older one never comes back.
    assert previews == [b"old jpeg", b"new jpeg", b"new jpeg"]

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done()
    assert not expired


async def test_a_failed_drain_is_not_counted_against_newer_content(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """The newer frame was never tried, so it keeps its full retry budget."""
    device = _device_overtaken_by_new_content(manager, BLEConnectionError("dropped"))

    with connects_to(device):
        _submit(manager, "old", prepared=OLD_FRAME)
        manager.notify_device_seen()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert manager.state.pending is True
        assert manager.state.attempts == 0
        assert manager.state.last_error is None

        manager.notify_device_seen()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert _sent_frames(device) == [OLD_FRAME, NEW_FRAME]
    assert manager.state.pending is False


async def test_giving_up_older_content_keeps_the_newer(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """An older frame the tag can no longer take does not cost the newer one."""
    delivered = async_capture_events(hass, EVENT_CONTENT_DELIVERED)
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    device = _device_overtaken_by_new_content(manager, ValueError("mode is gone"))

    with connects_to(device):
        _submit(manager, "old", prepared=OLD_FRAME)
        manager.notify_device_seen()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert _sent_frames(device) == [OLD_FRAME, NEW_FRAME]
    assert [event.data["device_id"] for event in expired] == ["old"]
    assert [event.data["device_id"] for event in delivered] == ["new"]
    assert manager.state.pending is False
    assert manager.state.last_error is None


async def test_nothing_starts_a_delivery_after_shutdown(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """A service call that outlives the entry cannot reopen the link through it."""
    device = _uploading_device()
    _submit(manager)
    await manager.async_shutdown()

    with connects_to(device):
        manager.notify_device_seen("post-upload")
        await hass.async_block_till_done(wait_background_tasks=True)

    device.upload_prepared_image.assert_not_awaited()


# --- what reaches the library ----------------------------------------------


async def test_drain_passes_state_and_refresh_mode(
    entry: MockConfigEntry, manager: DeliveryManager
) -> None:
    """The queued refresh mode and the tag's partial state reach upload_prepared_image.

    py-opendisplay keeps the upload_prepared_image(prepared, refresh_mode=,
    state=) contract for pipe-partial, so this guards that the wake path keeps
    threading both through.
    """
    device = _uploading_device()
    state = PartialState()
    with connects_to(device):
        _submit(manager, refresh_mode=RefreshMode.PARTIAL)
        # Another upload changed what is on the panel since this one was queued.
        entry.runtime_data.partial_state = state
        await manager._deliver()

    call = device.upload_prepared_image.await_args
    assert call.kwargs["state"] is state
    assert call.kwargs["refresh_mode"] is RefreshMode.PARTIAL


# --- the per-MAC BLE lock --------------------------------------------------


async def test_drain_holds_the_registry_lock_while_connected(
    manager: DeliveryManager,
) -> None:
    """The drain body runs while the process-global per-MAC lock is held."""
    device = _uploading_device()
    held: dict[str, bool] = {}

    def _factory(**kwargs):
        class _Ctx:
            async def __aenter__(self):
                held["locked"] = async_get_ble_lock(ADDRESS).locked()
                return device

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    with connects_via(_factory):
        _submit(manager)
        await manager._deliver()

    assert held["locked"] is True


async def test_drain_waits_for_a_preheld_registry_lock(
    manager: DeliveryManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A drain queued behind an in-flight BLE operation waits its turn."""
    caplog.set_level(logging.WARNING, logger="custom_components.opendisplay.ble_lock")
    device = _uploading_device()
    order: list[str] = []
    holding = asyncio.Event()
    release = asyncio.Event()

    async def _hold() -> None:
        async with ble_connection(ADDRESS, "external holder"):
            order.append("holder-enter")
            holding.set()
            await release.wait()
            order.append("holder-exit")

    def _factory(**kwargs):
        class _Ctx:
            async def __aenter__(self):
                order.append("drain-connect")
                return device

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    with connects_via(_factory):
        _submit(manager)
        holder = asyncio.create_task(_hold())
        await holding.wait()

        drain = asyncio.create_task(manager._deliver())
        for _ in range(5):
            await asyncio.sleep(0)
        assert "drain-connect" not in order, "the drain connected while blocked"

        release.set()
        await asyncio.gather(holder, drain)

    assert order == ["holder-enter", "holder-exit", "drain-connect"]
    device.upload_prepared_image.assert_awaited_once()
    contention = [
        record
        for record in caplog.records
        if record.name == "custom_components.opendisplay.ble_lock"
        and record.levelno == logging.WARNING
    ]
    assert len(contention) == 1


# --- drive modes -------------------------------------------------------------


def _drive_frame(mode_name: str = "colour16") -> DriveModeImage:
    """Return a frame encoded for one of make_drive_mode_device_config()'s modes."""
    config = make_drive_mode_device_config()
    mode = next(m for m in config.display_modes if m.name == mode_name)
    return DriveModeImage(mode=mode, frames=b"\x00" * 8, processed=MagicMock())


async def test_a_queued_drive_mode_frame_is_sent_in_its_mode(
    hass: HomeAssistant, entry: MockConfigEntry, manager: DeliveryManager
) -> None:
    """On the wake, a drive-mode frame goes through display.show_prepared."""
    delivered = async_capture_events(hass, EVENT_CONTENT_DELIVERED)
    device = _uploading_device()
    device.display.show_prepared = AsyncMock(return_value=25)
    state = PartialState()
    frame = _drive_frame()
    with connects_to(device):
        _submit(manager, prepared=frame)
        # Another upload changed what is on the panel since this one was queued.
        entry.runtime_data.partial_state = state
        await manager._deliver()
    await hass.async_block_till_done()

    device.display.show_prepared.assert_awaited_once()
    assert device.display.show_prepared.await_args.args[0] is frame
    assert device.display.show_prepared.await_args.kwargs["state"] is state
    device.upload_prepared_image.assert_not_awaited()
    assert manager.state.pending is False
    assert len(delivered) == 1


async def test_a_queued_frame_for_a_redefined_mode_is_dropped(
    hass: HomeAssistant, manager: DeliveryManager
) -> None:
    """A frame the tag's config can no longer take is given up, not retried every wake."""
    expired = async_capture_events(hass, EVENT_CONTENT_EXPIRED)
    device = _uploading_device()
    device.display.show_prepared = AsyncMock(
        side_effect=ValueError("prepare them again")
    )
    with connects_to(device):
        _submit(manager, prepared=_drive_frame())
        await manager._deliver()
    await hass.async_block_till_done()

    assert manager.state.pending is False
    assert manager.state.last_error == "failed"
    assert len(expired) == 1
