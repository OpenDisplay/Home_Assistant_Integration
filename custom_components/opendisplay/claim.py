"""Claiming a display: the steps the config flow and the repair flow share.

Firmware 3.5 takes firmware updates only from the display's owner, so an unclaimed display is
offered a claim: once when it is added, and as a repair issue while it stays unclaimed. Claiming
gives the display a key only Home Assistant holds (SECURITY_V2 § 13.3, § 13.3a):

- a display with a button: the user holds it for about 5 seconds while Home Assistant is
  connected, and the display restarts into claim mode; after the code check, a second hold
  accepts the claim;
- any other display: two quick power cycles put it in claim mode.

The display then draws a six-digit code, the user types it, and the claim is confirmed on the
link that asked for the code. The new key is staged in the key store before CONFIRM and never
deleted on the display's word (§ 8.8).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowHandler, FlowResult
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
import voluptuous as vol

from opendisplay import (
    ClaimNotAcceptedError,
    OpenDisplayError,
    Sec2KeyRequiredError,
    connect,
)
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.sec2.errors import Sec2Error
from opendisplay.sec2.wire import SecState, SecStatus

from .ble_lock import ble_connection
from .const import (
    CONF_DEVICE_UID,
    CONF_ENCRYPTION_KEY,
    CONNECT_PROBE_DEADLINE_S,
    DOMAIN,
)

if TYPE_CHECKING:
    from opendisplay.device.api import Device
    from opendisplay.sec2.claim import ClaimFlow
    from opendisplay.sec2.keystore import KeyStore

_LOGGER = logging.getLogger(__name__)

# The first firmware that refuses updates on an unclaimed display ([FF][51][FC]).
CLAIM_FIRMWARE = (3, 5)
# How long to wait for the entry hold to reset the display once the user says it is done.
_HOLD_RESET_S = 20.0
# The display restarts after the entry hold or a power cycle: try to reconnect for this long.
_RECONNECT_S = 45.0
_RECONNECT_PAUSE_S = 3.0
# After the user says the accept hold is done, the next repeated CONFIRM returns the reply.
_ACCEPT_SETTLE_S = 15.0
# The held link and the display's BLE lock are let go after claim mode's own 10 minutes.
_CLAIM_HOLD_LINK_S = 600.0
_PENDING = f"{DOMAIN}_pending_claims"
CONF_CODE = "code"


def claim_offered(firmware: FirmwareVersion, status: SecStatus | None) -> bool:
    """Return whether to offer a claim: unclaimed, not in claim mode, on firmware 3.5 or later."""
    if status is None or status.state != SecState.UNCLAIMED or status.claim_mode:
        return False
    return (firmware["major"], firmware["minor"]) >= CLAIM_FIRMWARE


class _PendingClaims:
    """Keys from claims made while displays are added, by address, in one storage file."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, dict[str, Any]]] = Store(hass, 1, _PENDING)
        self.data: dict[str, dict[str, Any]] = {}

    async def async_load(self) -> None:
        self.data = await self._store.async_load() or {}

    def save(self) -> None:
        self._store.async_delay_save(lambda: self.data, 0)


async def _async_pending(hass: HomeAssistant) -> _PendingClaims:
    """Return the one pending-claims store, loaded on first use."""
    if (pending := hass.data.get(_PENDING)) is None:
        pending = _PendingClaims(hass)
        await pending.async_load()
        pending = hass.data.setdefault(_PENDING, pending)
    return pending


async def async_pending_key_store(
    hass: HomeAssistant, address: str
) -> PendingClaimKeyStore:
    """Return the key store for a display that is being added."""
    return PendingClaimKeyStore(await _async_pending(hass), address)


async def async_drop_pending_claim(hass: HomeAssistant, address: str, key: str) -> None:
    """Forget the pending keys of ``address`` once its entry holds ``key``."""
    pending = await _async_pending(hass)
    record = pending.data.get(address)
    if record is not None and key in [record["confirmed"], *record["candidates"]]:
        del pending.data[address]
        pending.save()


class PendingClaimKeyStore:
    """Keys from a claim made while a display is added, before it has a config entry.

    Kept in Home Assistant's storage by address, written as config entry data is (scheduled
    at once), so a key the display took is still there after a restart between CONFIRM and the
    entry's creation; the next attempt to add the display opens it with that key. The record
    goes once the entry holds the key (``async_drop_pending_claim``).
    """

    def __init__(self, pending: _PendingClaims, address: str) -> None:
        """Hold the keys of ``address``."""
        self._pending = pending
        self._address = address

    def _record(self) -> dict[str, Any]:
        return self._pending.data.setdefault(
            self._address, {"confirmed": None, "candidates": [], "uid": None}
        )

    def keys_to_try(self, name: str) -> list[bytes]:
        """Return the confirmed key, then the candidates newest first; at most three."""
        record = self._pending.data.get(self._address)
        if record is None:
            return []
        hexes = ([record["confirmed"]] if record["confirmed"] else []) + record[
            "candidates"
        ][::-1]
        return [bytes.fromhex(k) for k in list(dict.fromkeys(hexes))[:3]]

    def uid(self, name: str) -> bytes | None:
        """Return the uid the confirmed key is bound to."""
        record = self._pending.data.get(self._address)
        return bytes.fromhex(record["uid"]) if record and record["uid"] else None

    def add_candidate(self, name: str, key: bytes, source: str) -> None:
        """Remember a key that might work."""
        record = self._record()
        if key.hex() not in record["candidates"]:
            record["candidates"].append(key.hex())
            self._pending.save()

    def stage(self, name: str, key: bytes, kind: str) -> None:
        """Store a key the display may now hold."""
        record = self._record()
        record["candidates"] = [k for k in record["candidates"] if k != key.hex()]
        record["candidates"].append(key.hex())
        self._pending.save()

    def promote(self, name: str, key: bytes, *, uid: bytes | None = None) -> None:
        """``key`` opened a session: it is the display's key now, every other key goes."""
        record = self._record()
        record["confirmed"], record["candidates"] = key.hex(), []
        if uid is not None:
            record["uid"] = uid.hex()
        self._pending.save()

    def forget(self, name: str) -> None:
        """Remove every key of the display."""
        if self._pending.data.pop(self._address, None) is not None:
            self._pending.save()

    def entry_data(self) -> dict[str, str]:
        """Return the confirmed key and uid as config entry data; empty when there is none."""
        record = self._pending.data.get(self._address) or {}
        if not record.get("confirmed"):
            return {}
        return {
            CONF_ENCRYPTION_KEY: record["confirmed"],
            CONF_DEVICE_UID: record["uid"] or "",
        }


class ClaimSteps(FlowHandler):
    """The claim steps; the flow sets ``_claim_address``, ``_claim_name`` and ``_claim_store``.

    The link is held from the first step to the confirmed claim, across the forms: the entry
    hold counts only while a link is open, and the code is confirmed on the link that asked
    for it. It is closed when the flow ends, and after claim mode's 10 minutes at the latest,
    so a dialog left open does not keep the display's BLE lock.
    """

    _claim_address: str
    _claim_name: str
    _claim_store: KeyStore
    _claim_stack: contextlib.AsyncExitStack | None = None
    _claim_device: Device | None = None
    _claim_flow: ClaimFlow | None = None
    _claim_confirm: asyncio.Task[Any] | None = None
    _claim_release: Callable[[], None] | None = None

    async def _async_claim_finished(self) -> FlowResult:
        """Return the result once the display is claimed (its key is in the store)."""
        raise NotImplementedError

    async def _async_claim_unsure(self) -> None:
        """Run after a CONFIRM whose outcome is unknown: the display may hold the staged key."""

    async def _async_claim_open(self) -> Device:
        """Connect and hold the link; raise ``OpenDisplayError`` when the display does not answer."""
        await self._async_claim_close()
        ble_device = async_ble_device_from_address(
            self.hass, self._claim_address, connectable=True
        )
        if ble_device is None:
            raise OpenDisplayError(f"{self._claim_address} is not in range")
        stack = contextlib.AsyncExitStack()
        try:
            async with asyncio.timeout(CONNECT_PROBE_DEADLINE_S):
                await stack.enter_async_context(
                    ble_connection(self._claim_address, "claim")
                )
                device = await stack.enter_async_context(
                    connect(
                        address=self._claim_address,
                        ble_device=ble_device,
                        key_store=self._claim_store,
                        rotate_legacy_key=False,
                    )
                )
        except BaseException:
            await stack.aclose()
            raise
        self._claim_stack, self._claim_device = stack, device
        self._claim_release = async_call_later(
            self.hass, _CLAIM_HOLD_LINK_S, self._claim_timed_out
        )
        return device

    @callback
    def _claim_timed_out(self, _now: Any) -> None:
        self._claim_release = None
        self.hass.async_create_task(self._async_claim_close())

    async def _async_claim_reopen(self) -> Device:
        """Reconnect to a display that is restarting; it advertises again after a few seconds."""
        deadline = asyncio.get_running_loop().time() + _RECONNECT_S
        while True:
            try:
                return await self._async_claim_open()
            except OpenDisplayError, TimeoutError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise
            await asyncio.sleep(_RECONNECT_PAUSE_S)

    async def _async_claim_close(self) -> None:
        if self._claim_release is not None:
            self._claim_release()
            self._claim_release = None
        if self._claim_confirm is not None and not self._claim_confirm.done():
            self._claim_confirm.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._claim_confirm
        self._claim_confirm = self._claim_flow = None
        stack, self._claim_stack, self._claim_device = self._claim_stack, None, None
        if stack is not None:
            with contextlib.suppress(Exception):
                await stack.aclose()

    async def _async_claim_abort(self, flow: ClaimFlow) -> None:
        """ABORT the pending claim; a link that is gone has ended it already."""
        with contextlib.suppress(OpenDisplayError, Sec2Error, TimeoutError):
            await flow.abort()

    def async_remove(self) -> None:
        """Close the held link when the flow ends or the user leaves it."""
        super().async_remove()
        if self._claim_stack is not None or self._claim_confirm is not None:
            self.hass.async_create_task(self._async_claim_close())

    def _claim_form(
        self,
        step_id: str,
        errors: dict[str, str] | None = None,
        schema: vol.Schema | None = None,
    ) -> FlowResult:
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors or {},
            description_placeholders={"name": self._claim_name},
        )

    def _claim_abort(self, reason: str, error: str = "") -> FlowResult:
        return self.async_abort(
            reason=reason,
            description_placeholders={"name": self._claim_name, "error": error},
        )

    async def async_step_claim(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Connect, and ask for the hold or the power cycles that start claim mode."""
        try:
            device = await self._async_claim_open()
            status = await device.security.refresh_status()
        except Sec2KeyRequiredError:
            await self._async_claim_close()
            return self._claim_abort("already_claimed")
        except OpenDisplayError, TimeoutError:
            await self._async_claim_close()
            return self._claim_abort("cannot_connect")
        if status.state == SecState.CLAIMED:
            # A session opened with a staged key: an earlier claim went through.
            opened = device.security.sec2_session_open
            await self._async_claim_close()
            if opened:
                return await self._async_claim_finished()
            return self._claim_abort("already_claimed")
        if status.claim_mode:
            return await self._async_claim_begin()
        if status.button_claim:
            return self._claim_form("claim_hold")  # the link stays open for the hold
        await self._async_claim_close()
        return self._claim_form("claim_gesture")

    async def async_step_claim_hold(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Wait for the reset the entry hold makes, then reconnect in claim mode."""
        if user_input is None or self._claim_device is None:
            return await self.async_step_claim()
        restarted = await self._claim_device.security.wait_for_button_hold(
            _HOLD_RESET_S
        )
        await self._async_claim_close()
        if not restarted:
            try:
                await self._async_claim_open()
            except OpenDisplayError, TimeoutError:
                return self._claim_abort("cannot_connect")
            return self._claim_form("claim_hold", {"base": "hold_not_seen"})
        return await self._async_claim_enter()

    async def async_step_claim_gesture(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Reconnect after the two power cycles and find claim mode."""
        if user_input is None:
            return self._claim_form("claim_gesture")
        return await self._async_claim_enter()

    async def _async_claim_enter(self) -> FlowResult:
        try:
            device = await self._async_claim_reopen()
            status = await device.security.refresh_status()
        except OpenDisplayError, TimeoutError:
            await self._async_claim_close()
            return self._claim_form("claim_gesture", {"base": "cannot_connect"})
        if not status.claim_mode:
            if status.button_claim:
                return self._claim_form("claim_hold", {"base": "not_in_claim_mode"})
            await self._async_claim_close()
            return self._claim_form("claim_gesture", {"base": "not_in_claim_mode"})
        return await self._async_claim_begin()

    async def _async_claim_begin(self, error: str | None = None) -> FlowResult:
        """BEGIN and NONCE on the held link: the display draws the code."""
        assert self._claim_device is not None
        try:
            flow = await self._claim_device.security.claim()
            await flow.begin()
            code = await flow.exchange_nonces()
        except (OpenDisplayError, TimeoutError) as err:
            _LOGGER.debug("%s: claim not started: %s", self._claim_address, err)
            await self._async_claim_close()
            return self._claim_abort("claim_failed", str(err))
        if not code.has_panel:
            await self._async_claim_abort(flow)
            await self._async_claim_close()
            return self._claim_abort("claim_no_screen")
        self._claim_flow = flow
        return self._claim_form(
            "claim_code_hold" if flow.accept_hold else "claim_code",
            {"base": error} if error else None,
            vol.Schema({vol.Required(CONF_CODE): str}),
        )

    async def async_step_claim_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Check the typed code and confirm the claim."""
        return await self._async_claim_code(user_input)

    async def async_step_claim_code_hold(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Check the typed code; the display then waits for the accept hold."""
        return await self._async_claim_code(user_input)

    async def _async_claim_code(self, user_input: dict[str, Any] | None) -> FlowResult:
        flow = self._claim_flow
        if user_input is None or flow is None:
            return await self.async_step_claim()
        typed = str(user_input[CONF_CODE])
        if not flow.code_matches(typed):
            await self._async_claim_abort(flow)  # a new BEGIN draws a new code
            return await self._async_claim_begin("code_mismatch")
        accept = asyncio.Event()
        self._claim_confirm = self.hass.async_create_task(
            flow.confirm(typed, on_accept_pending=accept.set)
        )
        waiter = self.hass.async_create_task(accept.wait())
        await asyncio.wait(
            [self._claim_confirm, waiter], return_when=asyncio.FIRST_COMPLETED
        )
        waiter.cancel()
        if not self._claim_confirm.done():
            return self._claim_form("claim_accept")  # CONFIRM is repeated meanwhile
        return await self._async_claim_result()

    async def async_step_claim_accept(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect the reply to the repeated CONFIRM once the user held the button again."""
        task = self._claim_confirm
        if task is None:
            return await self.async_step_claim()
        if user_input is None:
            return self._claim_form("claim_accept")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), _ACCEPT_SETTLE_S)
        if not task.done():
            return self._claim_form("claim_accept", {"base": "hold_not_seen"})
        return await self._async_claim_result()

    async def _async_claim_result(self) -> FlowResult:
        task, self._claim_confirm = self._claim_confirm, None
        assert task is not None
        try:
            task.result()
        except ClaimNotAcceptedError:
            await self._async_claim_close()
            return self._claim_abort("claim_not_accepted")
        except (OpenDisplayError, Sec2Error, TimeoutError) as err:
            # The staged key stays a candidate: if the display took it, the next connect opens it.
            _LOGGER.warning("%s: claim not confirmed: %s", self._claim_address, err)
            await self._async_claim_close()
            await self._async_claim_unsure()
            return self._claim_abort("claim_failed", str(err))
        await (
            self._async_claim_close()
        )  # claim mode ends; the display restarts as claimed
        _LOGGER.info("%s: claimed", self._claim_address)
        return await self._async_claim_finished()
