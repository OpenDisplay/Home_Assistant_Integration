"""Claiming a display: offered when it is added, and as a repair while nobody owns it."""

import asyncio
from collections.abc import Callable
import json
import logging
from pathlib import Path
import re
from string import Formatter
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from homeassistant import config_entries
from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    FlowResultType,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from opendisplay import BLEConnectionError, BLETimeoutError, Sec2KeyRequiredError
from opendisplay.models import FirmwareVersion
from opendisplay.sec2.claim import ClaimFlow, InvalidClaimCode, OwnershipUnconfirmed
from opendisplay.sec2.errors import Sec2Error, Sec2StorageError
from opendisplay.sec2.keystore import PendingClaim, owner_slot
from opendisplay.sec2.wire import Eligibility, SecState, SecStatus
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_capture_events
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.opendisplay.ble_lock import async_ble_holder, ble_connection
from custom_components.opendisplay.claim import claim_offered
from custom_components.opendisplay.const import (
    CONF_CACHED_STATE,
    CONF_DEVICE_UID,
    CONF_ENCRYPTION_KEY,
    CONF_HOST,
    CONF_KEY_CANDIDATES,
    CONF_PORT,
    CONF_TLS,
    DOMAIN,
)
from custom_components.opendisplay.diagnostics import async_get_config_entry_diagnostics
from custom_components.opendisplay.keystore import ClaimKeyStore, async_claim_keys
from custom_components.opendisplay.repairs import unclaimed_issue_id

from . import (
    TEST_ADDRESS,
    TEST_NAME,
    VALID_SERVICE_INFO,
    ZEROCONF_INFO,
    make_cached_state,
    make_sleepy_device_config,
)

KEY = bytes.fromhex("5a" * 16)
OTHER_KEY = bytes.fromhex("a5" * 16)
UID = bytes.fromhex("0102030405060708")
CODE = "123456"
WRONG = "000000"
ENTRY_DATA = {CONF_ENCRYPTION_KEY: KEY.hex(), CONF_DEVICE_UID: UID.hex()}

type Result = dict[str, Any]


class _World:
    """The display behind the mocked connect: who owns it, and the fake of its claim."""

    def __init__(self, connect: MagicMock) -> None:
        self.connect = connect
        self.key: bytes | None = None  # the display's key, once somebody owns it
        self.eligibility: Eligibility | None = Eligibility.ELIGIBLE
        self.wait_s = 0
        self.drawn = asyncio.Event()  # the display has drawn its code
        self.drawn.set()
        self.start_error: Exception | None = None
        self.link_error: Exception | None = None  # the link or the time is gone
        self.code_error: Exception | None = None  # what the next code ends in
        # The display takes the key, but the link is lost before ("answer") or right after
        # ("end") the library has confirmed it in the file.
        self.lose: str | None = None
        self.remaining = 170.4
        self.flows: list[Any] = []
        self.links = 0
        self.closing = False
        self.may_close = asyncio.Event()  # closing the link takes this long
        self.may_close.set()
        self.close_error: Exception | None = None

        device = connect.return_value
        self._open = device.__aenter__.side_effect
        device.__aenter__.side_effect = self._enter
        device.__aexit__.side_effect = self._exit
        type(device.security).status = PropertyMock(side_effect=self.status)
        device.security.refresh_status = AsyncMock(side_effect=self.status)
        device.security.claim = AsyncMock(side_effect=self._claim)

    def status(self) -> SecStatus:
        eligibility = Eligibility.CLAIMED if self.key else self.eligibility
        return SecStatus(
            sec_ver=2,
            state=SecState.CLAIMED if self.key else SecState.UNCLAIMED,
            flags=0 if eligibility is None else 0x80,
            window_s=self.wait_s,
            uid=UID,
            timeout_s=3600,
            dflags=0x01,
            renders_left=eligibility or 0,
        )

    async def _enter(self, *_args: Any) -> MagicMock:
        """Open the link, and a session if the library finds the display's key."""
        device = await self._open()
        given = self.connect.call_args.kwargs
        device.security.sec2_session_open = False
        if self.key is not None:
            self._login(given["key_store"], given.get("encryption_key"))
            device.security.sec2_session_open = True
        self.links += 1
        return device

    def _login(self, store: Any, given: bytes | None) -> None:
        """Try at most three keys, chosen as the library does (``SecurityView._login``)."""
        slot = owner_slot(UID)
        claims = store.pending_claims(UID) if isinstance(store, ClaimKeyStore) else []
        if claims and given is None:
            # It goes through all of them once, over several connections, and then stops.
            for _ in range(3):
                if (step := store.recovery_step(UID)) is None:
                    break
                if step.key == self.key:
                    store.confirm_recovery(step)
                    return
                store.advance_recovery(step)
            raise OwnershipUnconfirmed("Ownership unconfirmed")
        keys = [given] if given else []
        keys += store.keys_to_try(slot) if store else []
        keys = list(dict.fromkeys(keys + [claim.key for claim in claims]))[:3]
        if self.key not in keys:
            raise Sec2KeyRequiredError(len(keys))
        if ours := [claim for claim in claims if claim.key == self.key]:
            store.promote_claim(ours[0])
        elif store:
            store.promote(slot, self.key, uid=UID)

    async def _exit(self, *_args: Any) -> None:
        self.closing = True
        await self.may_close.wait()
        self.links -= 1
        if self.close_error is not None:
            raise self.close_error

    async def _claim(self, *, selected_at: float) -> Any:
        world, store = self, self.connect.call_args.kwargs["key_store"]

        class _Flow:
            attempts = 0

            @property
            def remaining(self) -> float:
                return world.remaining

            async def start(self) -> None:
                await world.drawn.wait()
                if world.start_error is not None:
                    raise world.start_error

            def check_active(self) -> None:
                if world.link_error is not None:
                    raise world.link_error

            async def submit(self, code: str) -> bool:
                if not re.fullmatch(r"[0-9]{3} ?[0-9]{3}", code):
                    raise InvalidClaimCode("Enter six digits")
                self.attempts += 1
                if world.code_error is not None:
                    raise world.code_error
                if code.replace(" ", "") != CODE:
                    if self.attempts == 3:
                        ClaimFlow._mismatch(self, bytes(3))  # the library's own error
                    return False
                claim = store.stage_claim(PendingClaim(UID, b"\xff" * 28, KEY))
                world.key = KEY
                if world.lose != "answer":
                    store.promote_claim(claim)
                if world.lose is not None:
                    raise OwnershipUnconfirmed("Ownership unconfirmed")
                return True

        self.flows.append(_Flow())
        return self.flows[-1]


@pytest.fixture
def firmware_version() -> FirmwareVersion:
    """Return the first firmware that takes updates only from the display's owner."""
    return {"major": 3, "minor": 5, "patch": 0, "sha": ""}


@pytest.fixture
def world(
    hass: HomeAssistant, mock_opendisplay_connect: MagicMock, tmp_path: Path
) -> _World:
    """Return the mocked display; the claim's key file goes to a directory of its own."""
    hass.config.config_dir = str(tmp_path)
    return _World(mock_opendisplay_connect)


async def _discover(hass: HomeAssistant) -> Result:
    """Discover the display and confirm it."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=VALID_SERVICE_INFO,
    )
    return await hass.config_entries.flow.async_configure(result["flow_id"], {})


async def _step(hass: HomeAssistant, result: Result, data: Any = None) -> Result:
    """Answer a step; go through the progress step until the claim wants something."""
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


async def _claim(hass: HomeAssistant, result: Result | None = None) -> Result:
    """Start a claim."""
    result = result or await _discover(hass)
    assert result["step_id"] == "claim_start"
    return await _step(hass, result, {"claim": True})


async def _keep(hass: HomeAssistant, *kept: int) -> ClaimKeyStore:
    """Leave the keys of earlier claims in the display's file, the oldest first."""
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    for n in kept:
        keys.stage_claim(PendingClaim(UID, bytes([n]) * 28, bytes([n]) * 16))
    return keys


async def _until(condition: Callable[[], bool]) -> None:
    """Let a cancelled or timed-out claim finish."""
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("still waiting")


def _let_go(world: _World) -> bool:
    """Return whether the display's link and lock are free."""
    return world.links == 0 and async_ble_holder(TEST_ADDRESS) is None


@pytest.mark.parametrize(
    ("eligibility", "offered"),
    [
        (Eligibility.ELIGIBLE, True),
        (Eligibility.BUSY, True),
        (Eligibility.RATE_LIMITED, True),
        (Eligibility.LOCKED, False),
        (Eligibility.UNUSABLE, False),
        (None, False),
    ],
)
async def test_a_claim_is_offered_only_if_the_display_can_do_it(
    hass: HomeAssistant,
    world: _World,
    eligibility: Eligibility | None,
    offered: bool,
) -> None:
    """Any other display, also one with firmware before 3.5 (None), is added as before."""
    world.eligibility = eligibility
    assert claim_offered(world.status()) is offered

    result = await _discover(hass)

    if offered:
        assert result["step_id"] == "claim_start"
    else:
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"] == {}


async def test_a_display_can_be_added_without_a_claim(
    hass: HomeAssistant, world: _World
) -> None:
    """The claim is offered, not required."""
    result = await _step(hass, await _discover(hass), {"claim": False})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {}
    assert not world.flows


async def test_a_display_is_claimed_while_it_is_added(
    hass: HomeAssistant, world: _World
) -> None:
    """Offer with the full id, progress while the panel draws, the code, and the entry."""
    result = await _discover(hass)
    assert result["description_placeholders"]["name"] == TEST_NAME
    assert result["description_placeholders"]["id"] == "0102030405060708"

    world.drawn.clear()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"claim": True}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "claim"
    world.drawn.set()
    result = await _step(hass, result)

    assert result["step_id"] == "claim_code"
    assert result["errors"] == {}
    assert result["description_placeholders"] == {
        "name": TEST_NAME,
        "tries": "3",
        "seconds": "170",
    }
    result = await _step(hass, result, {"code": " 123 456 "})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == ENTRY_DATA
    assert _let_go(world)


@pytest.mark.parametrize("claim", [True, False])
@pytest.mark.parametrize("in_range", [True, False])
async def test_a_display_found_over_wifi_is_offered_a_claim_too(
    hass: HomeAssistant, world: _World, in_range: bool, claim: bool
) -> None:
    """The claim itself needs Bluetooth: out of its range, the display is added as before."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=ZEROCONF_INFO
    )
    with (
        patch(
            "custom_components.opendisplay.config_flow.OpenDisplayConfigFlow"
            "._async_test_connection_tcp"
        ),
        patch(
            "custom_components.opendisplay.config_flow.async_ble_device_from_address",
            return_value=MagicMock() if in_range else None,
        ),
    ):
        result = await _step(hass, result, {})
    key = {}
    if in_range:
        assert result["step_id"] == "claim_start"
        result = await _step(hass, result, {"claim": claim})
        if claim:
            result = await _step(hass, result, {"code": CODE})
            key = ENTRY_DATA

    assert result["type"] is FlowResultType.CREATE_ENTRY
    lan = {CONF_HOST: "192.168.1.50", CONF_PORT: 1234, CONF_TLS: False}
    assert result["data"] == {**lan, **key}


async def test_the_claim_works_through_a_bluetooth_proxy(
    hass: HomeAssistant, world: _World
) -> None:
    """The library gets the device Home Assistant found, on whichever adapter or proxy."""
    result = await _discover(hass)
    proxied = MagicMock()
    with patch(
        "custom_components.opendisplay.claim.async_ble_device_from_address",
        return_value=proxied,
    ) as lookup:
        await _claim(hass, result)

    lookup.assert_called_once_with(hass, TEST_ADDRESS, connectable=True)
    assert world.connect.call_args.kwargs["ble_device"] is proxied
    (selected, uid), _ = world.connect.return_value.select_claim.call_args
    claim = world.connect.return_value.security.claim
    claim.assert_awaited_once_with(selected_at=selected)  # one countdown for both
    assert uid == UID


async def test_a_wrong_code_can_be_corrected(
    hass: HomeAssistant, world: _World
) -> None:
    """A wrong code costs a try, a malformed one does not; the display keeps its code."""
    result = await _claim(hass)
    for code, error, tries in (
        (WRONG, "wrong_code", "2"),
        ("12345", "invalid_code", "2"),
        (WRONG, "wrong_code", "1"),
    ):
        result = await _step(hass, result, {"code": code})
        assert result["step_id"] == "claim_code"
        assert result["errors"] == {"base": error}
        assert result["description_placeholders"]["tries"] == tries

    result = await _step(hass, result, {"code": CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(world.flows) == 1


async def test_three_wrong_codes_end_the_claim(
    hass: HomeAssistant, world: _World
) -> None:
    """The dialog says so and can start a new claim."""
    result = await _claim(hass)
    for _ in range(3):
        result = await _step(hass, result, {"code": WRONG})
    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": "claim_no_tries"}
    assert _let_go(world)

    result = await _claim(hass, result)
    assert result["errors"] == {}
    result = await _step(hass, result, {"code": CODE})
    assert result["data"] == ENTRY_DATA


async def test_another_error_at_the_third_code_is_not_a_wrong_code(
    hass: HomeAssistant, world: _World
) -> None:
    """The user sees the real reason, for example that the key cannot be saved."""
    result = await _claim(hass)
    for _ in range(2):
        result = await _step(hass, result, {"code": WRONG})
    world.code_error = Sec2StorageError("disk full")

    result = await _step(hass, result, {"code": CODE})

    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": "claim_failed"}
    assert result["description_placeholders"]["detail"] == "disk full"


@pytest.mark.parametrize(
    ("error", "remaining", "shown"),
    [
        (BLEConnectionError("gone"), 100, "claim_lost"),
        (BLETimeoutError("no answer"), 100, "claim_lost"),
        (BLETimeoutError("too late"), 0, "claim_timeout"),
        (Sec2Error("bad reply"), 100, "claim_failed"),
        (ValueError("a bug"), 100, "unknown"),
    ],
)
@pytest.mark.parametrize("when", ["start_error", "code_error"])
async def test_a_claim_that_ends_early_says_why_and_can_be_repeated(
    hass: HomeAssistant,
    world: _World,
    when: str,
    error: Exception,
    remaining: float,
    shown: str,
) -> None:
    """While the display draws or at the code: back to the start, with the link free."""
    setattr(world, when, error)
    result = await _discover(hass)
    if when == "code_error":
        result = await _claim(hass, result)
        world.remaining = remaining
        result = await _step(hass, result, {"code": CODE})
    else:
        world.remaining = remaining
        result = await _claim(hass, result)

    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": shown}
    if shown == "claim_failed":
        assert result["description_placeholders"]["detail"] == "bad reply"
    assert _let_go(world)

    setattr(world, when, None)
    world.remaining = 170
    assert (await _claim(hass, result))["step_id"] == "claim_code"


LOST = (BLEConnectionError("gone"), 100, "claim_lost")
OVER = (BLETimeoutError("Claim deadline expired"), 0, "claim_timeout")


@pytest.mark.parametrize(("error", "remaining", "shown"), [LOST, OVER])
async def test_a_claim_ends_at_once_while_it_waits_for_the_code(
    hass: HomeAssistant,
    world: _World,
    error: Exception,
    remaining: float,
    shown: str,
) -> None:
    """The display is free again, and the open dialog fetches the reason by itself."""
    result = await _claim(hass)
    assert result["step_id"] == "claim_code"
    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)

    world.link_error, world.remaining = error, remaining
    await _until(lambda: _let_go(world))
    await _until(lambda: bool(changes))

    assert [event.data["flow_id"] for event in changes] == [result["flow_id"]]
    result = await _step(hass, result)
    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": shown}
    assert world.key is None


@pytest.mark.parametrize(("error", "remaining", "shown"), [LOST, OVER])
async def test_a_code_typed_just_after_the_end_does_not_count(
    hass: HomeAssistant,
    world: _World,
    error: Exception,
    remaining: float,
    shown: str,
) -> None:
    """The link is still being closed: the dialog waits for the end and says it is over."""
    result = await _claim(hass)
    world.closing = False
    world.may_close.clear()
    world.link_error, world.remaining = error, remaining
    await _until(lambda: world.closing)

    late = hass.async_create_task(_step(hass, result, {"code": CODE}))
    await asyncio.sleep(0.01)
    world.may_close.set()
    result = await late

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": shown}


@pytest.mark.parametrize("in_range", [True, False])
async def test_a_display_out_of_reach_is_not_claimed(
    hass: HomeAssistant, world: _World, in_range: bool
) -> None:
    """No adapter sees the display, or it does not answer."""
    result = await _discover(hass)
    world.connect.return_value.__aenter__.side_effect = BLEConnectionError("no answer")
    with patch(
        "custom_components.opendisplay.claim.async_ble_device_from_address",
        return_value=MagicMock() if in_range else None,
    ):
        result = await _claim(hass, result)

    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("eligibility", "reason"),
    [
        (None, "claim_update_first"),
        (Eligibility.LOCKED, "claim_impossible"),
        (Eligibility.CONFIGURE, "claim_impossible"),
        (Eligibility.UNUSABLE, "claim_impossible"),
    ],
)
async def test_a_display_that_cannot_be_claimed_says_why(
    hass: HomeAssistant,
    world: _World,
    eligibility: Eligibility | None,
    reason: str,
) -> None:
    """Old firmware (None) and the like: no claim is started, and the dialog ends."""
    result = await _discover(hass)
    world.eligibility = eligibility

    result = await _claim(hass, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert result["description_placeholders"] == {"name": TEST_NAME}
    assert not world.flows


@pytest.mark.parametrize(
    ("eligibility", "error"),
    [(Eligibility.BUSY, "claim_busy"), (Eligibility.RATE_LIMITED, "claim_wait")],
)
async def test_a_display_that_wants_to_wait_says_how_long(
    hass: HomeAssistant, world: _World, eligibility: Eligibility, error: str
) -> None:
    """The display draws, or had too many claims: the user can try again later."""
    world.eligibility, world.wait_s = eligibility, 541
    result = await _claim(hass)
    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": error}
    assert result["description_placeholders"]["detail"] == "10"
    assert not world.flows

    world.eligibility = Eligibility.ELIGIBLE
    assert (await _claim(hass, result))["step_id"] == "claim_code"


@pytest.mark.parametrize("kept", [False, True])
async def test_a_display_that_somebody_else_claimed_says_so(
    hass: HomeAssistant, world: _World, kept: bool
) -> None:
    """Also if an earlier claim left a key that does not open it."""
    result = await _discover(hass)
    if kept:
        keys = await async_claim_keys(hass, TEST_ADDRESS)
        keys.stage_claim(PendingClaim(UID, b"\x01" * 28, KEY))
    world.key = OTHER_KEY

    result = await _claim(hass, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_claimed"

    result = await _discover(hass)
    assert result["step_id"] == "encryption_key"
    result = await _step(hass, result, {"encryption_key": OTHER_KEY.hex()})
    assert result["data"] == {CONF_ENCRYPTION_KEY: OTHER_KEY.hex()}


@pytest.mark.parametrize("fits", ["confirmed", "newest", "none"])
@pytest.mark.parametrize("offered", [True, False])
async def test_many_kept_keys_do_not_hide_the_right_one(
    hass: HomeAssistant, world: _World, fits: str, offered: bool
) -> None:
    """Only the confirmed and the newest key can fit; both are tried on every connection.

    Also after all were refused once, because the display had another owner for a while.
    """
    keys = await _keep(hass, 1)
    keys.promote_claim(keys.pending_claims(UID)[0])
    await _keep(hass, 2, 3, 4)
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    while step := keys.recovery_step(UID):
        keys.advance_recovery(step)
    await _keep(hass, 5)
    key = {"confirmed": b"\x01" * 16, "newest": b"\x05" * 16, "none": OTHER_KEY}[fits]

    if offered:  # it got its owner after the offer
        result = await _discover(hass)
        world.key = key
        result = await _claim(hass, result)
    else:
        world.key = key
        result = await _discover(hass)

    if fits != "none":
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_ENCRYPTION_KEY] == key.hex()
    elif offered:
        assert result["reason"] == "already_claimed"
    else:
        assert result["step_id"] == "encryption_key"
    assert not world.flows


async def test_a_display_claimed_right_before_the_start_says_so(
    hass: HomeAssistant, world: _World
) -> None:
    """Somebody else was faster: the status shows it, and no claim is started."""
    result = await _discover(hass)
    status = SecStatus(2, SecState.CLAIMED, 0x80, 0, UID, 3600, 1, 3)
    world.connect.return_value.security.refresh_status.side_effect = lambda: status

    result = await _claim(hass, result)

    assert result["reason"] == "already_claimed"
    assert not world.flows


@pytest.mark.parametrize("drawing", [True, False])
async def test_closing_the_dialog_ends_the_claim(
    hass: HomeAssistant, world: _World, drawing: bool
) -> None:
    """While the display draws or waits for the code: the link is closed at once."""
    result = await _discover(hass)
    if drawing:
        world.drawn.clear()
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"claim": True}
        )
        await _until(lambda: bool(world.flows))
    else:
        await _claim(hass, result)
    assert async_ble_holder(TEST_ADDRESS) == "claim"

    hass.config_entries.flow.async_abort(result["flow_id"])

    await _until(lambda: _let_go(world))
    assert world.key is None


async def test_stopping_home_assistant_ends_the_claim(
    hass: HomeAssistant, world: _World
) -> None:
    """A stop does not wait for the user, and leaves no link behind."""
    await _claim(hass)

    async with asyncio.timeout(5):
        await hass.async_stop(force=True)

    assert _let_go(world)


async def test_a_reopened_dialog_shows_the_claim_as_it_is(
    hass: HomeAssistant, world: _World
) -> None:
    """The dialog of a discovered display stays alive when it is closed."""
    result = await _step(hass, await _claim(hass), {"code": WRONG})
    world.remaining = 60

    result = await _step(hass, result)

    assert result["step_id"] == "claim_code"
    assert result["description_placeholders"]["tries"] == "2"
    assert result["description_placeholders"]["seconds"] == "60"
    assert len(world.flows) == 1


@pytest.mark.parametrize("claim", [True, False])
async def test_two_dialogs_do_not_claim_the_same_display(
    hass: HomeAssistant, world: _World, claim: bool
) -> None:
    """The second one is told about the first, which goes on undisturbed.

    Also if it wants no claim: adding the display would end the claim of the first.
    """
    first = await _discover(hass)
    with patch(
        "custom_components.opendisplay.config_flow.async_discovered_service_info",
        return_value=[VALID_SERVICE_INFO],
    ):
        user = {"source": config_entries.SOURCE_USER}
        second = await hass.config_entries.flow.async_init(DOMAIN, context=user)
        third = await hass.config_entries.flow.async_init(DOMAIN, context=user)
    second = await _step(hass, second, {CONF_ADDRESS: TEST_ADDRESS})
    first = await _claim(hass, first)

    second = await _step(hass, second, {"claim": claim})
    assert second["step_id"] == "claim_start"
    assert second["errors"] == {"base": "claim_running"}
    third = await _step(hass, third, {CONF_ADDRESS: TEST_ADDRESS})
    assert third["step_id"] == "user"
    assert third["errors"] == {"base": "claim_running"}

    first = await _step(hass, first, {"code": CODE})
    assert first["data"] == ENTRY_DATA
    assert len(world.flows) == 1


@pytest.mark.parametrize("meanwhile", [False, True])
async def test_a_display_found_over_wifi_is_not_added_during_its_claim(
    hass: HomeAssistant, world: _World, meanwhile: bool
) -> None:
    """Adding it would end the claim in the other dialog.

    Also if that claim starts while this dialog is still looking for the display.
    """
    wifi = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=ZEROCONF_INFO
    )
    with patch(
        "custom_components.opendisplay.config_flow.async_discovered_service_info",
        return_value=[VALID_SERVICE_INFO],
    ):
        first = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    first = await _step(hass, first, {CONF_ADDRESS: TEST_ADDRESS})

    async def claim(*_args: Any) -> None:
        nonlocal first
        first = await _claim(hass, first)

    if not meanwhile:
        await claim()
    with patch(
        "custom_components.opendisplay.config_flow.OpenDisplayConfigFlow"
        "._async_test_connection_tcp",
        side_effect=claim if meanwhile else None,
    ):
        wifi = await _step(hass, wifi, {})
    assert wifi["step_id"] == "zeroconf_confirm"
    assert wifi["errors"] == {"base": "claim_running"}

    first = await _step(hass, first, {"code": CODE})
    assert first["data"] == ENTRY_DATA


async def test_a_claim_does_not_wait_for_a_busy_link(
    hass: HomeAssistant, world: _World
) -> None:
    """Waiting for another connection would use up the countdown."""
    result = await _discover(hass)
    async with ble_connection(TEST_ADDRESS, "upload"):
        result = await _claim(hass, result)
    assert result["errors"] == {"base": "claim_busy"}


@pytest.mark.parametrize("lose", ["answer", "end"])
@pytest.mark.parametrize("then", ["submit", "add again", "add without a claim"])
async def test_an_unconfirmed_claim_keeps_the_key(
    hass: HomeAssistant, world: _World, then: str, lose: str
) -> None:
    """The display took the key but its answer was lost: every way on finds the key."""
    world.lose = lose
    result = await _step(hass, await _claim(hass), {"code": CODE})
    assert result["step_id"] == "claim_start"
    assert result["errors"] == {"base": "claim_unsure"}
    assert _let_go(world)

    if then == "submit":
        result = await _step(hass, result, {"claim": True})
        assert result["data"] == ENTRY_DATA
    elif then == "add again":
        hass.config_entries.flow.async_abort(result["flow_id"])
        result = await _discover(hass)
        assert result["data"] == ENTRY_DATA
    else:
        result = await _step(hass, result, {"claim": False})
    await hass.async_block_till_done()

    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_ENCRYPTION_KEY] == KEY.hex()
    assert entry.data[CONF_DEVICE_UID] == UID.hex()
    assert len(world.flows) == 1  # the display was not asked for a second claim


async def test_a_deleted_display_is_added_again_with_its_key(
    hass: HomeAssistant, world: _World
) -> None:
    """Nobody ever saw the key, so Home Assistant has to keep it."""
    result = await _step(hass, await _claim(hass), {"code": CODE})
    await hass.async_block_till_done()
    await hass.config_entries.async_remove(result["result"].entry_id)

    result = await _discover(hass)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == ENTRY_DATA


@pytest.mark.parametrize("owned", [False, True])
async def test_a_display_is_added_although_its_key_file_is_unreadable(
    hass: HomeAssistant, world: _World, owned: bool
) -> None:
    """An open display needs no key, and the user may know the key of another one."""
    keys = await _keep(hass, 1)
    keys.path.write_text("{")
    world.key = OTHER_KEY if owned else None

    result = await _discover(hass)

    if owned:
        assert result["step_id"] == "encryption_key"
        result = await _step(hass, result, {"encryption_key": OTHER_KEY.hex()})
    else:
        assert result["step_id"] == "claim_start"
        result = await _step(hass, result, {"claim": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert keys.path.read_text() == "{"  # maybe somebody can still repair it


async def test_a_failed_attempt_leaves_no_key_behind(
    hass: HomeAssistant, world: _World
) -> None:
    """The next attempt in the same dialog may be for another display."""
    keys = await _keep(hass, 1)
    keys.promote_claim(keys.pending_claims(UID)[0])
    world.key, world.close_error = b"\x01" * 16, BLEConnectionError("gone")
    result = await _discover(hass)
    assert result["errors"] == {"base": "cannot_connect"}

    world.key = world.close_error = None
    result = await _step(hass, result, {})

    assert result["step_id"] == "claim_start"


async def test_the_key_and_the_code_stay_private(
    hass: HomeAssistant,
    world: _World,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """They are in no log, no dialog text and no diagnostics; the key file is private."""
    caplog.set_level(logging.DEBUG)
    results = [await _discover(hass)]
    world.lose = "answer"
    results.append(await _claim(hass, results[-1]))
    results.append(await _step(hass, results[-1], {"code": WRONG}))
    results.append(await _step(hass, results[-1], {"code": CODE}))
    shown = repr([{**r, "flow_id": "", "data_schema": None} for r in results])
    entry = (await _step(hass, results[-1], {"claim": True}))["result"]
    await hass.async_block_till_done()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert entry.data[CONF_ENCRYPTION_KEY] == KEY.hex()
    for text in (caplog.text, shown, json.dumps(diagnostics, default=str)):
        assert KEY.hex() not in text.lower()
        assert repr(KEY) not in text
        assert CODE not in text
    folder = tmp_path / ".storage" / f"{DOMAIN}.claim_aabbccddeeff"
    (file,) = folder.iterdir()
    assert folder.stat().st_mode & 0o777 == 0o700
    assert file.stat().st_mode & 0o777 == 0o600
    assert CODE not in file.read_text()


@pytest.mark.parametrize(
    ("category", "prefix"), [("config", ""), ("issues", "unclaimed.fix_flow.")]
)
async def test_every_text_of_a_claim_exists(
    hass: HomeAssistant, category: str, prefix: str
) -> None:
    """The dialog and the repair have each text and fill in each of its placeholders."""
    start = {"name", "id", "detail"}
    code = {"name", "tries", "seconds"}
    ends = ("cannot_connect", "unknown", "claim_timeout", "claim_lost", "claim_failed")
    ends += ("claim_no_tries", "claim_busy", "claim_wait", "claim_unsure")
    given = {
        "step.claim_start.title": start,
        "step.claim_start.description": start,
        "step.claim_code.title": code,
        "step.claim_code.description": code,
        "step.claim_code.data.code": set(),
        "progress.claim": {"name"},
        "error.wrong_code": code,
        "error.invalid_code": code,
        "error.claim_running": set(),  # also shown before the claim
        **{f"error.{end}": start for end in ends},
        "abort.already_claimed": {"name"},
        "abort.claim_update_first": {"name"},
        "abort.claim_impossible": {"name"},
    }
    texts = await async_get_translations(hass, "en", category, {DOMAIN})
    for key, placeholders in given.items():
        text = texts[f"component.{DOMAIN}.{category}.{prefix}{key}"]
        assert {field for _, field, _, _ in Formatter().parse(text) if field} <= (
            placeholders
        ), key


async def _start_repair(
    hass: HomeAssistant, client: Any, entry: MockConfigEntry
) -> Result:
    """Set the entry up and start a claim from its repair."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    flow = await start_repair_fix_flow(client, DOMAIN, unclaimed_issue_id(entry))
    assert flow["step_id"] == "claim_start"
    assert flow["data_schema"] == []
    assert flow["description_placeholders"]["id"] == "0102030405060708"
    return await _repair_claim(hass, client, flow)


async def _repair_claim(hass: HomeAssistant, client: Any, flow: Result) -> Result:
    flow = await process_repair_fix_flow(client, flow["flow_id"])
    assert flow["type"] == "progress"
    await hass.async_block_till_done()
    response = await client.get(f"/api/repairs/issues/fix/{flow['flow_id']}")
    return await response.json()


async def test_the_repair_claims_the_display(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
    world: _World,
) -> None:
    """The same claim; the key lands in the entry, and the issue goes."""
    client = await hass_client()
    flow = await _start_repair(hass, client, mock_config_entry)
    assert flow["step_id"] == "claim_code"
    flow = await process_repair_fix_flow(client, flow["flow_id"], {"code": WRONG})
    assert flow["errors"] == {"base": "wrong_code"}
    flow = await process_repair_fix_flow(client, flow["flow_id"], {"code": CODE})
    assert flow["type"] == "create_entry"
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_ENCRYPTION_KEY] == KEY.hex()
    assert mock_config_entry.data[CONF_DEVICE_UID] == UID.hex()
    issue_id = unclaimed_issue_id(mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("lose", ["answer", "end"])
@pytest.mark.parametrize("then", ["submit", "reload", "crash"])
@pytest.mark.parametrize(
    "config_entry_data", [{}, {CONF_ENCRYPTION_KEY: OTHER_KEY.hex()}]
)
async def test_an_unconfirmed_repair_keeps_the_key(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    config_entry_data: dict[str, Any],
    issue_registry: ir.IssueRegistry,
    world: _World,
    then: str,
    lose: str,
) -> None:
    """The entry tries the key from now on, even if a crash kept it from being saved.

    Also if it still has the key from before a reset, and with a leftover of an old claim.
    """
    await _keep(hass, 1)
    client = await hass_client()
    world.lose = lose
    flow = await _start_repair(hass, client, mock_config_entry)
    flow = await process_repair_fix_flow(client, flow["flow_id"], {"code": CODE})
    assert flow["errors"] == {"base": "claim_unsure"}
    assert mock_config_entry.data[CONF_KEY_CANDIDATES][-1] == KEY.hex()

    if then == "submit":
        flow = await _repair_claim(hass, client, flow)
        assert flow["type"] == "create_entry"
    else:
        if then == "crash":
            hass.config_entries.async_update_entry(
                mock_config_entry, data=config_entry_data
            )
        assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert mock_config_entry.data[CONF_ENCRYPTION_KEY] == KEY.hex()
    issue_id = unclaimed_issue_id(mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    assert len(world.flows) == 1


@pytest.mark.parametrize("device_config", [make_sleepy_device_config()])
@pytest.mark.parametrize(
    "config_entry_data",
    [{CONF_CACHED_STATE: make_cached_state(make_sleepy_device_config())}],
)
async def test_a_sleeping_display_gets_its_repair_when_it_wakes(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_opendisplay_device: MagicMock,
    issue_registry: ir.IssueRegistry,
    world: _World,
) -> None:
    """It was set up from the cache, and the wake finds no new config to reload for.

    Its next connection also tries the key of a claim that a restart ended.
    """
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    keys.stage_claim(PendingClaim(UID, b"\xff" * 28, KEY))
    mock_config_entry.add_to_hass(hass)
    with patch(
        "custom_components.opendisplay.async_ble_device_from_address",
        return_value=None,
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    issue_id = unclaimed_issue_id(mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    runtime = mock_config_entry.runtime_data
    mock_opendisplay_device.config = runtime.device_config
    for key, repair in ((None, True), (KEY, False)):
        world.key = key
        runtime.delivery.request_config_resync()
        runtime.delivery.notify_device_seen()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert not runtime.config_resync_pending
        assert mock_config_entry.runtime_data is runtime  # it was not reloaded
        issue = issue_registry.async_get_issue(DOMAIN, issue_id)
        assert (issue is not None) is repair
    assert mock_config_entry.data[CONF_ENCRYPTION_KEY] == KEY.hex()


@pytest.mark.parametrize("owned", [False, True])
async def test_no_repair_for_a_display_that_needs_no_claim(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
    world: _World,
    owned: bool,
) -> None:
    """A display that is ours, and one whose firmware is too old for a claim."""
    world.eligibility = None
    mock_config_entry.add_to_hass(hass)
    if owned:
        world.key = KEY
        hass.config_entries.async_update_entry(mock_config_entry, data=ENTRY_DATA)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    issue_id = unclaimed_issue_id(mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_the_repair_of_a_deleted_display_just_goes(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    world: _World,
) -> None:
    """Its entry was removed while the repair was still shown."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    client = await hass_client()
    with patch.object(hass.config_entries, "async_get_entry", return_value=None):
        flow = await start_repair_fix_flow(
            client, DOMAIN, unclaimed_issue_id(mock_config_entry)
        )
    assert flow["type"] == "create_entry"
