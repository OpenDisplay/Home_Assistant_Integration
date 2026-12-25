"""Wake-triggered delivery of queued work to deep-sleeping OpenDisplay devices.

A sleeping ESP32 tag is dark most of the time and reachable only during a short
advertising window after each timer wake. The `DeliveryManager` owns the work
that could not be delivered immediately (a prepared image, a config resync) and
drains it over a single BLE connection the moment the device is seen advertising
again.

Design (see docs/DEEP_SLEEP_IMPLEMENTATION_PLAN_2026-07-06.md, D4):

* Latest-wins per work type — only the newest image survives, matching the
  existing live-upload semantics.
* One connection per wake — the device stays awake while connected, so all
  pending work drains over a single session in priority order (upload first).
* Transport-agnostic trigger — `notify_device_seen(source)` is the entry point;
  today the BLE coordinator calls it, a future WiFi presence tracker could too.
* Memory-only in v1 — a HA restart drops a pending upload (documented).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import itertools
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from opendisplay import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    BLETimeoutError,
    Device,
    DriveModeImage,
    OpenDisplayError,
    PartialState,
    RefreshMode,
    Sec2KeyRequiredError,
)

from .ble_lock import ble_connection
from .const import (
    CONF_ENCRYPTION_KEY,
    EVENT_CONTENT_DELIVERED,
    EVENT_CONTENT_EXPIRED,
    SIGNAL_IMAGE_UPDATED,
    SIGNAL_PENDING_STATE,
)
from .transport import async_run_with_fallback

if TYPE_CHECKING:
    from . import OpenDisplayConfigEntry, OpenDisplayRuntimeData

_LOGGER = logging.getLogger(__name__)

# Upper bound on a single wake's delivery attempt: connection establishment plus
# the queued work. Bounds one bad wake so it cannot overlap the next. The device
# stays awake while the BLE link is held, so this is sized to let a full image
# stream over a slow link within one wake rather than to cap a healthy transfer.
# Exceeding it is therefore treated as a genuine failure (payload too large / link
# too slow) and surfaced loudly by ``_deliver`` instead of silently retried.
DELIVERY_DEADLINE_S = 600.0

# Give up a queued upload after this many failed wake attempts. Without this cap a
# frame that can never be delivered (unsupported payload, link too slow) would
# retry on every wake until ``queue_timeout`` hours later; instead it is dropped
# with a ``content_expired`` event so the failure surfaces promptly.
MAX_DELIVERY_ATTEMPTS = 5

# A frame ready to send: prepare_image()'s (uncompressed_data, compressed_data or
# None, processed_image), or prepare_drive_mode()'s DriveModeImage for a drive mode.
type PreparedFrame = tuple[bytes, bytes | None, Any] | DriveModeImage

# Service calls are numbered when they are accepted, so that the newest request for
# a display wins, however long each takes to prepare, connect or wait for a wake.
_UPLOAD_ORDER = itertools.count(1)
# Address -> number of the newest upload on the panel. Process-global like the BLE
# lock, because a call can outlive a reload of the entry. One number per display
# ever used, so it is never cleaned up.
_DELIVERED_ORDER: dict[str, int] = {}


def next_upload_order() -> int:
    """Return the number of a service call; a newer call has a higher one."""
    return next(_UPLOAD_ORDER)


async def async_send_prepared(
    device: Device,
    prepared: PreparedFrame,
    *,
    refresh_mode: RefreshMode,
    runtime: OpenDisplayRuntimeData,
) -> None:
    """Send a prepared frame on the ordinary upload path, or in its drive mode.

    Must be called while holding the BLE lock: ``runtime.partial_state`` describes
    the frame on the panel, so only the upload being sent may touch it.

    Partial refreshes diff against that tracked frame; full/fast refreshes
    re-baseline the panel, so they start a fresh state that this upload seeds
    (etag + frame) for the next partial. The library handles all fallbacks
    (unsupported panel, etag mismatch, firmware NACK) and expands the region to the
    full frame on panels that require it (partial_update_support=2, see
    OpenDisplay/Firmware#80).

    Raises:
        ValueError: A drive-mode frame for a mode the device no longer declares, or
            declares differently; nothing was sent.
        DriveModeSubstitutedError: The device runs another mode at its temperature.

    """
    if isinstance(prepared, DriveModeImage):
        # A drive mode keeps the state: one that draws on a rectangle or holds
        # unchanged pixels diffs against the frame it records (py-opendisplay
        # show_prepared), and the library tells the two kinds of frame apart.
        await device.display.show_prepared(
            prepared, refresh_mode=refresh_mode, state=runtime.partial_state
        )
    else:
        if refresh_mode is not RefreshMode.PARTIAL:
            runtime.partial_state = PartialState()
        await device.legacy.upload_prepared_image(
            prepared, refresh_mode=refresh_mode, state=runtime.partial_state
        )


# Sentinel distinguishing "no key" (None) from "malformed key" during resolve.
_KEY_INVALID = object()


@dataclass
class PendingUpload:
    """A prepared image queued for delivery at the next wake."""

    # The heavy CPU work (dither, encode) is done once, at queue time.
    prepared: PreparedFrame
    refresh_mode: RefreshMode
    preview_jpeg: bytes
    device_id: str | None
    order: int  # see ``next_upload_order``
    queued_at: float
    expires_at: float
    attempts: int = 0
    cancel_deadline: CALLBACK_TYPE | None = None


@dataclass(frozen=True)
class DeliveryReceipt:
    """Result of submitting content: whether it was delivered or queued."""

    status: str  # "delivered" | "queued" | "superseded" | "dry_run"
    expires_at: float | None


@dataclass(frozen=True)
class DeliverySnapshot:
    """Public delivery state consumed by entities (image, binary sensor)."""

    pending: bool
    queued_at: float | None
    expires_at: float | None
    attempts: int
    last_error: str | None
    # Authoritative "delivery is blocked on authentication" signal. ``last_error``
    # is only best-effort for this: a paused slot's expiry timer still fires and
    # overwrites it with "expired".
    auth_paused: bool = False


class DeliveryManager:
    """Owns queued work for one config entry and delivers it at the next wake."""

    def __init__(self, hass: HomeAssistant, entry: OpenDisplayConfigEntry) -> None:
        """Initialize the delivery manager."""
        self._hass = hass
        self._entry = entry
        runtime = entry.runtime_data
        self._coordinator = runtime.coordinator
        self._profile = runtime.sleep_profile
        self._address: str = entry.unique_id or ""

        self._pending_upload: PendingUpload | None = None
        self._pending_config_resync: bool = False
        self._last_error: str | None = None
        # Terminal state for authentication failures. The device rejects every
        # further attempt identically, and delivery is advertisement-driven with
        # no throttle, so without this a pending config resync would reconnect
        # once per advertisement forever (issue #91). Covers *both* work types
        # and is cleared only by an entry reload, which rebuilds this manager.
        self._auth_paused: bool = False

        # The upload the current drain works on. ``_pending_upload`` can be a newer
        # one by the time the drain ends.
        self._draining_upload: PendingUpload | None = None
        self._delivering: bool = False
        self._delivery_task: asyncio.Task[None] | None = None
        self._unsub_device_seen: CALLBACK_TYPE | None = None
        self._shut_down: bool = False

    # -- lifecycle ----------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Subscribe to wake advertisements."""
        self._unsub_device_seen = self._coordinator.async_subscribe_device_seen(
            self._on_device_seen
        )

    async def async_shutdown(self) -> None:
        """Cancel timers and any in-flight delivery, and unsubscribe."""
        self._shut_down = True
        if self._unsub_device_seen is not None:
            self._unsub_device_seen()
            self._unsub_device_seen = None
        if self._pending_upload is not None and self._pending_upload.cancel_deadline:
            self._pending_upload.cancel_deadline()
            self._pending_upload.cancel_deadline = None
        if self._delivery_task is not None and not self._delivery_task.done():
            self._delivery_task.cancel()
            try:
                await self._delivery_task
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOGGER.debug("Delivery task raised during shutdown", exc_info=True)
        self._delivery_task = None
        self._delivering = False

    # -- public state -------------------------------------------------------

    @property
    def state(self) -> DeliverySnapshot:
        """Return the current pending-delivery state for entities."""
        upload = self._pending_upload
        return DeliverySnapshot(
            pending=upload is not None,
            queued_at=upload.queued_at if upload else None,
            expires_at=upload.expires_at if upload else None,
            attempts=upload.attempts if upload else 0,
            last_error=self._last_error,
            auth_paused=self._auth_paused,
        )

    # -- submission ---------------------------------------------------------

    @property
    def delivered_order(self) -> int:
        """Return the number of the newest upload on the panel, 0 if none."""
        return _DELIVERED_ORDER.get(self._address, 0)

    def is_obsolete(self, order: int) -> bool:
        """Return True if a newer upload than ``order`` is on the panel or queued."""
        upload = self._pending_upload
        return self.delivered_order > order or (
            upload is not None and upload.order > order
        )

    @callback
    def upload_delivered(self, order: int, preview_jpeg: bytes) -> None:
        """Record that upload ``order``, live or queued, is on the panel.

        Must be called right after the frame was sent, still holding the BLE lock,
        so that neither a failed disconnect nor the next upload gets in between.
        """
        _DELIVERED_ORDER[self._address] = order
        upload = self._pending_upload
        if upload is not None and upload.order <= order:
            self._clear_upload(upload)
        self._last_error = "auth" if self._auth_paused else None
        # Bump the image entity's timestamp to when the frame actually landed,
        # unless the entity already shows a newer frame that is still queued.
        if self._pending_upload is None:
            async_dispatcher_send(
                self._hass, f"{SIGNAL_IMAGE_UPDATED}_{self._address}", preview_jpeg
            )
        self._notify_state()

    @callback
    def submit_upload(
        self,
        *,
        prepared: PreparedFrame,
        refresh_mode: RefreshMode,
        preview_jpeg: bytes,
        device_id: str | None,
        order: int,
    ) -> DeliveryReceipt:
        """Queue a prepared image for delivery at the next wake (latest-wins)."""
        if self.is_obsolete(order):
            return DeliveryReceipt(status="superseded", expires_at=None)
        now = time.time()
        # Latest-wins: drop any previously queued image and its deadline timer.
        if self._pending_upload is not None and self._pending_upload.cancel_deadline:
            self._pending_upload.cancel_deadline()
        expires_at = now + self._profile.queue_timeout_s
        slot = PendingUpload(
            prepared=prepared,
            refresh_mode=refresh_mode,
            preview_jpeg=preview_jpeg,
            device_id=device_id,
            order=order,
            queued_at=now,
            expires_at=expires_at,
        )
        self._schedule_expiry(slot)
        self._pending_upload = slot
        # Queuing new content must not make a paused manager look healthy, and
        # must not resume connection attempts: the pause is automation-proof by
        # design (a frame-changing automation would otherwise re-arm the storm
        # before every advertisement). Restore "auth" rather than merely keeping
        # the current value -- the previous slot's expiry timer may have already
        # overwritten it with "expired", which would otherwise be reported
        # against this brand-new upload.
        self._last_error = "auth" if self._auth_paused else None
        # Show the intended frame immediately (the image entity now reflects
        # what will be delivered, not what is on the panel).
        async_dispatcher_send(
            self._hass, f"{SIGNAL_IMAGE_UPDATED}_{self._address}", preview_jpeg
        )
        self._notify_state()
        return DeliveryReceipt(status="queued", expires_at=expires_at)

    @callback
    def request_config_resync(self) -> None:
        """Request a firmware/config re-read at the next wake.

        Deliberately does *not* clear ``_auth_paused``: this is called
        automatically on every advertised reboot edge for sleepy devices, so
        clearing here would reopen the per-advertisement loop of issue #91.
        """
        self._pending_config_resync = True
        self._entry.runtime_data.config_resync_pending = True

    # -- wake handling ------------------------------------------------------

    @callback
    def _on_device_seen(self) -> None:
        """Coordinator callback: the device advertised (it is awake now)."""
        self.notify_device_seen("ble")

    @callback
    def notify_device_seen(self, source: str = "ble") -> None:
        """Start a delivery drain if there is pending work and none in flight."""
        if self._delivering or not self._has_pending_work():
            return
        _LOGGER.debug("%s: device seen (%s); starting delivery", self._address, source)
        self._delivering = True
        self._delivery_task = self._entry.async_create_background_task(
            self._hass, self._deliver(), f"opendisplay_delivery_{self._address}"
        )

    def _has_pending_work(self) -> bool:
        """Return True if there is deliverable work queued."""
        if self._auth_paused or self._shut_down:
            return False
        return self._pending_upload is not None or self._pending_config_resync

    # -- delivery drain -----------------------------------------------------

    async def _deliver(self) -> None:
        """Open one connection and drain all pending slots in priority order."""
        drained = False
        try:
            await self._drain_once()
            drained = True
        except asyncio.CancelledError:
            raise
        except TimeoutError as err:
            # The whole drain exceeded DELIVERY_DEADLINE_S. Because the device
            # stays awake while connected, hitting this ceiling is not a missed
            # wake but a genuine failure: the payload is too large or the link too
            # slow to complete in one wake. Record it, log loudly, and raise so it
            # is not swallowed as a routine retry. (py-opendisplay wraps its own
            # read/connect timeouts as BLETimeoutError, so a bare TimeoutError here
            # can only be the asyncio.timeout(DELIVERY_DEADLINE_S) firing.)
            self._register_attempt_failure(
                f"delivery deadline exceeded ({DELIVERY_DEADLINE_S:.0f}s)"
            )
            _LOGGER.error(
                "%s: delivery aborted after exceeding the %.0f s deadline; the "
                "image is likely too large to stream within a single wake",
                self._address,
                DELIVERY_DEADLINE_S,
            )
            raise HomeAssistantError(
                f"OpenDisplay {self._address}: delivery timed out after "
                f"{DELIVERY_DEADLINE_S:.0f}s (image too large or BLE link too slow "
                "to finish in one wake)"
            ) from err
        except (BLEConnectionError, BLETimeoutError) as err:
            # Device slept mid-connect or the wake window was missed; keep the
            # work queued and try again on the next wake.
            self._register_attempt_failure(str(err))
        except (
            AuthenticationFailedError,
            AuthenticationRequiredError,
            Sec2KeyRequiredError,
        ):
            # Bad/rotated/absent key. Pausing only the upload would leave a
            # pending config resync deliverable, and the next advertisement would
            # start another identical, doomed session (issue #91), so the pause is
            # manager-wide.
            _LOGGER.warning("%s: delivery auth failed; starting reauth", self._address)
            self._pause_for_auth(start_reauth=True)
        except OpenDisplayError as err:
            _LOGGER.warning("%s: delivery failed: %s", self._address, err)
            self._register_attempt_failure(str(err))
        finally:
            self._delivering = False
            self._delivery_task = None
            self._draining_upload = None
        # An upload queued during the drain found it running and started nothing.
        # The device is still awake, so do not leave it for the next wake.
        if drained and self._pending_upload is not None:
            self.notify_device_seen("post-drain")

    async def _drain_once(self) -> None:
        """Run the connection + drain body (see `_deliver` for error handling)."""
        key = self._resolve_key()
        if not isinstance(key, bytes | None):  # _KEY_INVALID
            # Malformed stored key; ``_resolve_key`` already started reauth. This
            # returns normally rather than raising, so without pausing here the
            # work stays deliverable and every advertisement retries it — the
            # same loop as the auth handler above, by a second route.
            self._pause_for_auth(start_reauth=False)
            return

        async def _run(device: Device) -> None:
            # Re-read pending state each invocation: if a WiFi attempt uploaded
            # then failed on resync, the BLE fallback re-runs this and must not
            # re-upload an already-delivered frame (``_drain_upload`` clears it).
            pending = self._draining_upload = self._pending_upload
            if pending is not None:
                await self._drain_upload(device, pending)
            if self._pending_config_resync:
                await self._drain_resync(device)

        # Prefer WiFi when the entry has a fresh mDNS host; fall back to BLE on any
        # WiFi failure. All inside the per-MAC lock (MAC-keyed, transport-neutral).
        # A missing connectable BLE device raises BLEConnectionError, which
        # ``_deliver`` turns into a retry-next-wake attempt failure — the same
        # outcome as the previous inline "device not connectable" check.
        async with (
            ble_connection(self._address, "queued content delivery"),
            asyncio.timeout(DELIVERY_DEADLINE_S),
        ):
            # A live upload that held the lock may have superseded the work.
            if not self._has_pending_work():
                return
            self._draining_upload = self._pending_upload
            await async_run_with_fallback(
                self._hass,
                self._entry,
                _run,
                encryption_key=key,
                ble_unavailable=lambda: BLEConnectionError("device not connectable"),
            )

    async def _drain_upload(self, device: Device, upload: PendingUpload) -> None:
        """Send the queued prepared image and fire the delivered event."""
        try:
            await async_send_prepared(
                device,
                upload.prepared,
                refresh_mode=upload.refresh_mode,
                runtime=self._entry.runtime_data,
            )
        except ValueError as err:
            # A drive-mode frame whose mode the tag's config no longer declares, or
            # declares differently: it can never be sent, so retrying is pointless.
            self._give_up_upload(upload, f"drive mode changed on the device: {err}")
            return
        self.upload_delivered(upload.order, upload.preview_jpeg)
        self._fire_content_event(EVENT_CONTENT_DELIVERED, upload)
        _LOGGER.info("%s: queued content delivered", self._address)

    async def _drain_resync(self, device: Device) -> None:
        """Re-read firmware/config over the open link and refresh the cache."""
        # Local import avoids an import cycle (__init__ imports this module).
        from . import _write_cache

        legacy = device.legacy
        fw = await legacy.read_firmware_version()
        is_flex = legacy.is_flex
        landing_url = legacy.landing_url()
        device_config = legacy.config
        if device_config is None:
            return
        runtime = self._entry.runtime_data
        config_changed = device_config != runtime.device_config
        runtime.firmware = fw
        runtime.device_config = device_config
        runtime.is_flex = is_flex
        runtime.config_resync_pending = False
        self._pending_config_resync = False
        # The legacy link does not read the board or the identity, so the ones
        # from setup stay.
        _write_cache(
            self._hass,
            self._entry,
            device_config,
            fw,
            is_flex,
            landing_url,
            runtime.board,
            runtime.firmware_update_offered,
        )
        _LOGGER.debug("%s: config resync complete", self._address)
        if config_changed:  # the entities were built from the old config
            self._hass.config_entries.async_schedule_reload(self._entry.entry_id)

    @callback
    def _clear_upload(self, slot: PendingUpload) -> None:
        """Empty the queue and cancel the expiry timer, if ``slot`` is still queued.

        A newer upload may have replaced it (and cancelled its timer) while it was
        being sent; that one stays queued.
        """
        if self._pending_upload is not slot:
            return
        if slot.cancel_deadline:
            slot.cancel_deadline()
            slot.cancel_deadline = None
        self._pending_upload = None

    # -- expiry -------------------------------------------------------------

    @callback
    def _schedule_expiry(self, slot: PendingUpload) -> None:
        """Arm the deadline timer that expires this queued upload."""

        @callback
        def _expired(_now: Any) -> None:
            # Guard against a stale timer firing after latest-wins replaced it.
            if self._pending_upload is slot:
                self._expire_upload(slot)

        slot.cancel_deadline = async_call_later(
            self._hass, self._profile.queue_timeout_s, _expired
        )

    @callback
    def _expire_upload(self, slot: PendingUpload) -> None:
        """Drop an expired queued upload and fire the expired event."""
        self._pending_upload = None
        self._last_error = "expired"
        _LOGGER.warning(
            "%s: queued content expired after %s h without a wake",
            self._address,
            self._profile.queue_timeout_hours,
        )
        self._fire_content_event(EVENT_CONTENT_EXPIRED, slot)
        self._notify_state()

    @callback
    def _give_up_upload(self, slot: PendingUpload, reason: str) -> None:
        """Drop an upload that has exhausted ``MAX_DELIVERY_ATTEMPTS``.

        Cancels the pending expiry timer, clears the slot, and fires the same
        ``content_expired`` event as time-based expiry — the payload's
        ``attempts == MAX_DELIVERY_ATTEMPTS`` distinguishes this cause, and the
        entity's ``last_error`` reads ``"failed"`` rather than ``"expired"``,
        unless a newer upload is queued: the error is not about that one.
        """
        self._clear_upload(slot)
        if self._pending_upload is None:
            self._last_error = "failed"
        _LOGGER.error(
            "%s: giving up queued content after %s failed delivery attempts (%s)",
            self._address,
            slot.attempts,
            reason,
        )
        self._fire_content_event(EVENT_CONTENT_EXPIRED, slot)
        self._notify_state()

    # -- helpers ------------------------------------------------------------

    @callback
    def _pause_for_auth(self, *, start_reauth: bool) -> None:
        """Enter the manager-wide terminal state for an authentication failure.

        Both entry points (the ``_deliver`` handler and the malformed-key path in
        ``_drain_once``) must set the flag, record the error and notify entities,
        so they share this helper rather than repeating it. ``start_reauth`` is
        False where the caller has already started the flow.
        """
        self._auth_paused = True
        self._last_error = "auth"
        if start_reauth:
            self._entry.async_start_reauth(self._hass)
        self._notify_state()

    def _register_attempt_failure(self, reason: str) -> None:
        """Record a failed wake attempt and keep the work queued.

        After ``MAX_DELIVERY_ATTEMPTS`` failures the upload is given up and
        dropped (``_give_up_upload``) so a frame that can never be delivered does
        not retry on every wake until ``queue_timeout``. An upload queued while
        an older one was being sent was not tried, so nothing is held against it.
        """
        upload = self._pending_upload
        if upload is not None:
            if upload is not self._draining_upload:
                _LOGGER.debug(
                    "%s: delivery of replaced content failed (%s)",
                    self._address,
                    reason,
                )
                return
            upload.attempts += 1
            if upload.attempts >= MAX_DELIVERY_ATTEMPTS:
                self._give_up_upload(upload, reason)
                return
        self._last_error = reason
        _LOGGER.debug(
            "%s: delivery attempt %s/%s failed (%s); will retry next wake",
            self._address,
            upload.attempts if upload is not None else 0,
            MAX_DELIVERY_ATTEMPTS,
            reason,
        )
        self._notify_state()

    def _resolve_key(self) -> bytes | None | object:
        """Return the encryption key bytes, None, or a sentinel on bad format."""
        raw = self._entry.data.get(CONF_ENCRYPTION_KEY)
        if raw is None:
            return None
        if len(raw) != 32:
            _LOGGER.error(
                "%s: stored encryption key is malformed (bad length); reauthentication required",
                self._address,
            )
            self._entry.async_start_reauth(self._hass)
            return _KEY_INVALID
        try:
            return bytes.fromhex(raw)
        except ValueError:
            _LOGGER.error(
                "%s: stored encryption key is malformed (not hex); reauthentication required",
                self._address,
            )
            self._entry.async_start_reauth(self._hass)
            return _KEY_INVALID

    @callback
    def _notify_state(self) -> None:
        """Push the current pending state to entities."""
        async_dispatcher_send(
            self._hass, f"{SIGNAL_PENDING_STATE}_{self._address}", self.state
        )

    def _fire_content_event(self, event: str, slot: PendingUpload) -> None:
        """Fire a content delivered/expired bus event for automations."""
        device_id = slot.device_id or self._device_id()
        self._hass.bus.async_fire(
            event,
            {
                "device_id": device_id,
                "queued_at": slot.queued_at,
                "attempts": slot.attempts,
            },
        )

    def _device_id(self) -> str | None:
        """Resolve this entry's device registry id, if any."""
        device = dr.async_get(self._hass).async_get_device(
            connections={(CONNECTION_BLUETOOTH, self._address)}
        )
        return device.id if device else None
