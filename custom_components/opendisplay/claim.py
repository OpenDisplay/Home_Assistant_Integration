"""Claiming a display: the steps the config flow and the repair flow share.

From firmware 3.5 a display takes firmware updates only from its owner, so a display that
nobody owns is offered a claim: when it is added, and as a repair while it stays unclaimed.
The display draws a six-digit code, the user types it (three tries), and the display then
belongs to this Home Assistant. py-opendisplay runs the claim and its countdown of 180
seconds, which starts with the click.

One task holds the display's Bluetooth link for the whole claim (``_async_claim_run``); the
dialog only hands it the code. A lost link or the end of the countdown ends the claim at
once, and an open dialog shows that by itself. Closing the dialog or stopping Home
Assistant cancels the task, which closes the link. The dialog of a discovered display stays
alive when it is closed, so there the countdown ends the claim.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowHandler, FlowResult
import voluptuous as vol

from opendisplay import (
    OpenDisplayConnectionError,
    OpenDisplayError,
    OpenDisplayTimeoutError,
    Sec2KeyRequiredError,
    connect,
)
from opendisplay.sec2.claim import InvalidClaimCode, OwnershipUnconfirmed, claim_time
from opendisplay.sec2.keystore import owner_slot
from opendisplay.sec2.wire import Eligibility, SecState

from .ble_lock import async_ble_holder, ble_connection
from .const import DOMAIN
from .keystore import async_claim_keys

if TYPE_CHECKING:
    from opendisplay.sec2.claim import ClaimFlow
    from opendisplay.sec2.wire import SecStatus

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
_PURPOSE = "claim"
_TRIES = 3
_CHECK_S = 0.5  # how often to look at the link while the user types
# These end the dialog. After any other end of a claim the user can start again.
_FINAL = ("already_claimed", "claim_update_first", "claim_impossible")


def claim_offered(status: SecStatus | None) -> bool:
    """Return whether nobody owns the display and it can be claimed with a code.

    Firmware before 3.5 does not say that it can (``eligibility`` is None).
    """
    return status is not None and status.eligibility in (
        Eligibility.ELIGIBLE,
        Eligibility.BUSY,
        Eligibility.RATE_LIMITED,
    )


def claim_running(address: str) -> bool:
    """Return whether a dialog is claiming the display now, so that its link is taken."""
    return async_ble_holder(address) == _PURPOSE


def _refusal(status: SecStatus) -> str | None:
    """Return the text that says why the display cannot be claimed now, or None."""
    if status.state == SecState.CLAIMED:
        return "already_claimed"
    if status.state == SecState.UNCLAIMED and status.eligibility is None:
        return "claim_update_first"
    return {
        Eligibility.ELIGIBLE: None,
        Eligibility.BUSY: "claim_busy",
        Eligibility.RATE_LIMITED: "claim_wait",
    }.get(status.eligibility, "claim_impossible")


class ClaimSteps(FlowHandler):
    """The steps ``claim_start`` (form), ``claim`` (progress) and ``claim_code`` (form).

    The flow sets ``_claim_address``, ``_claim_name`` and ``_claim_uid`` first.
    """

    _claim_address: str
    _claim_name: str
    _claim_uid: bytes
    # The fields of the start form.
    _claim_schema: vol.Schema | None = None

    _claim_task: asyncio.Task[None] | None = None
    _claim_flow: ClaimFlow | None = None
    # Set while the user has the turn: the claim waits for a code or has ended.
    _claim_turn: asyncio.Event
    _claim_turn_task: asyncio.Task[Any]
    _claim_code: asyncio.Future[str] | None = None
    # What to tell the user; None after the end of a claim means the display is ours.
    _claim_error: str | None = None
    _claim_detail = ""

    @callback
    def _claim_take_key(self, key: bytes, *, proven: bool) -> None:
        """Take the new key: the display has it (``proven``) or may have it.

        Called while the claim still holds the display's lock, so that the next connection
        knows the key.
        """
        raise NotImplementedError

    async def _async_claim_finished(self) -> FlowResult:
        """Return the result once the display is ours."""
        raise NotImplementedError

    @callback
    def async_remove(self) -> None:
        """End the claim with the dialog; the task closes the link."""
        super().async_remove()
        if self._claim_task is not None:
            self._claim_task.cancel()

    async def async_step_claim_start(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Explain the claim, or say why the last one ended; Submit starts one."""
        if user_input is None:
            return self.async_show_form(
                step_id="claim_start",
                data_schema=self._claim_schema,
                errors={"base": self._claim_error} if self._claim_error else {},
                description_placeholders={
                    "name": self._claim_name,
                    "id": self._claim_uid.hex().upper(),
                    "detail": self._claim_detail,
                },
            )
        self._claim_flow = self._claim_code = self._claim_error = None
        self._claim_turn = asyncio.Event()
        self._claim_task = self.hass.async_create_background_task(
            self._async_claim_run(claim_time()), f"{DOMAIN} claim {self._claim_address}"
        )
        self._claim_turn_task = self.hass.async_create_task(self._claim_turn.wait())
        return self._claim_progress()

    async def async_step_claim(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show progress until the display has drawn its code or the claim has ended."""
        if self._claim_turn_task.done():
            return self.async_show_progress_done(next_step_id="claim_code")
        return self._claim_progress()

    def _claim_progress(self) -> FlowResult:
        return self.async_show_progress(
            step_id="claim",
            progress_action="claim",
            description_placeholders={"name": self._claim_name},
            progress_task=self._claim_turn_task,
        )

    async def async_step_claim_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Hand the typed code to the claim, and show what comes of it."""
        if user_input is not None and self._claim_code is not None:
            code, self._claim_code = self._claim_code, None
            self._claim_turn.clear()
            code.set_result(user_input[CONF_CODE].strip())
        await self._claim_turn.wait()

        if self._claim_code is not None:
            assert self._claim_flow is not None
            return self.async_show_form(
                step_id="claim_code",
                data_schema=vol.Schema({vol.Required(CONF_CODE): str}),
                errors={"base": self._claim_error} if self._claim_error else {},
                description_placeholders={
                    "name": self._claim_name,
                    "tries": str(_TRIES - self._claim_flow.attempts),
                    "seconds": str(round(self._claim_flow.remaining)),
                },
            )
        if self._claim_error is None:
            return await self._async_claim_finished()
        if self._claim_error in _FINAL:
            return self.async_abort(
                reason=self._claim_error,
                description_placeholders={"name": self._claim_name},
            )
        return await self.async_step_claim_start()

    async def _async_claim_run(self, selected: float) -> None:
        """Run one claim to its end, and note what to tell the user."""
        error: str | None = "unknown"
        try:
            error = await self._async_claim_connect(selected)
        except Sec2KeyRequiredError:
            error = "already_claimed"
        except (
            OpenDisplayConnectionError,
            OpenDisplayTimeoutError,
            TimeoutError,
        ) as err:
            _LOGGER.debug("%s: claim ended: %s", self._claim_address, err)
            if self._claim_flow is None:
                error = "cannot_connect"
            else:
                time_up = self._claim_flow.remaining < 1
                error = "claim_timeout" if time_up else "claim_lost"
        except OpenDisplayError as err:
            _LOGGER.warning("%s: claim ended: %s", self._claim_address, err)
            self._claim_detail = str(err)
            # The library has no error class for the third wrong code, and a right third
            # code can fail too, for example when the key cannot be saved.
            used_up = self._claim_detail.startswith("No attempts left")
            error = "claim_no_tries" if used_up else "claim_failed"
        except Exception:
            _LOGGER.exception("%s: unexpected error in a claim", self._claim_address)
        finally:
            asked = self._claim_code is not None
            self._claim_code, self._claim_error = None, error
            self._claim_turn.set()
            if asked:  # the form for the code is open: let the dialog show the end
                self.async_notify_flow_changed()

    async def _async_claim_connect(self, selected: float) -> str | None:
        """Claim the display on one link; return None once it is ours, else why not."""
        address, uid = self._claim_address, self._claim_uid
        if (holder := async_ble_holder(address)) is not None:
            # Waiting for the link would use up the countdown.
            return "claim_running" if holder == _PURPOSE else "claim_busy"
        async with ble_connection(address, _PURPOSE):
            ble_device = async_ble_device_from_address(
                self.hass, address, connectable=True
            )
            if ble_device is None:
                return "cannot_connect"
            keys = await async_claim_keys(self.hass, address)
            connection = connect(
                address=address,
                ble_device=ble_device,
                encryption_key=keys.login_key(),
                key_store=keys,
            )
            connection.select_claim(selected, uid)
            try:
                async with connection as device:
                    # A session is open if an earlier claim did give the display our key.
                    if not device.security.sec2_session_open:
                        status = await device.security.refresh_status()
                        if (refusal := _refusal(status)) is not None:
                            self._claim_detail = str(-(-status.window_s // 60))
                            return refusal
                        flow = await device.security.claim(selected_at=selected)
                        self._claim_flow = flow
                        await flow.start()
                        await self._async_claim_codes(flow)
                    key = keys.confirmed(owner_slot(uid))
                    assert key is not None
                    self._claim_take_key(key, proven=True)
            except OwnershipUnconfirmed:
                # The file has the new key, maybe confirmed already.
                for key in keys.every_key():
                    self._claim_take_key(key, proven=False)
                return "claim_unsure"
        _LOGGER.info("%s: claimed", address)
        return None

    async def _async_claim_codes(self, flow: ClaimFlow) -> None:
        """Hand the user's codes to the claim until one fits; the third wrong one raises."""
        while True:
            code = self._claim_code = self.hass.loop.create_future()
            self._claim_turn.set()
            while not code.done():
                flow.check_active()  # raises when the link is lost or the time is up
                await asyncio.wait((code,), timeout=_CHECK_S)
            try:
                if await flow.submit(code.result()):
                    return
                self._claim_error = "wrong_code"
            except InvalidClaimCode:
                self._claim_error = "invalid_code"
