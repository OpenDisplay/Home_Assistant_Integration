"""Claiming a firmware 3.5 display: offered when it is added, and as a repair while unclaimed."""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock

from homeassistant import config_entries
from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from opendisplay import ClaimNotAcceptedError, OpenDisplayError, Sec2KeyRequiredError
from opendisplay.models import FirmwareVersion
from opendisplay.sec2.wire import SecState, SecStatus
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.repairs import (
    process_repair_fix_flow,
    start_repair_fix_flow,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.opendisplay import claim as claim_mod
from custom_components.opendisplay.claim import async_pending_key_store, claim_offered
from custom_components.opendisplay.const import (
    CONF_DEVICE_UID,
    CONF_ENCRYPTION_KEY,
    DOMAIN,
)
from custom_components.opendisplay.repairs import unclaimed_issue_id

from . import TEST_ADDRESS, TEST_NAME, VALID_SERVICE_INFO

KEY = bytes.fromhex("5a" * 16)
UID = bytes.fromhex("0102030405060708")
CODE = "123456"


def _status(
    state: SecState = SecState.UNCLAIMED,
    *,
    claim_mode: bool = False,
    hold: bool = False,
) -> SecStatus:
    return SecStatus(
        sec_ver=2,
        state=state,
        flags=0x01 if claim_mode else 0,
        window_s=300 if claim_mode else 0,
        uid=UID,
        timeout_s=3600,
        dflags=0x01 | (0x10 if hold else 0),
        renders_left=3 if claim_mode else 0,
    )


class _World:
    """The display behind the mocked connect: its claim state and the claim flow's fake."""

    def __init__(self, connect: MagicMock, *, hold: bool) -> None:
        self.connect = connect
        self.hold = hold
        self.state = SecState.UNCLAIMED
        self.claim_mode = False
        self.accepted = asyncio.Event()
        self.calls: list[str] = []
        self.has_panel = True
        self.resets = True  # the entry hold resets the display
        self.confirm_error: Exception | None = None
        security = connect.return_value.security
        type(security).status = PropertyMock(side_effect=self.status)
        security.refresh_status = AsyncMock(side_effect=self.status)
        security.wait_for_button_hold = AsyncMock(side_effect=self._held)
        security.claim = AsyncMock(side_effect=self._claim)

    def status(self) -> SecStatus:
        return _status(self.state, claim_mode=self.claim_mode, hold=self.hold)

    async def _held(self, _wait_s: float) -> bool:
        self.calls.append("hold")
        self.claim_mode = self.resets  # the display resets into claim mode, kind HOLD
        return self.resets

    async def _claim(self) -> Any:
        world = self
        store = self.connect.call_args.kwargs["key_store"]

        class _Flow:
            accept_hold = world.hold

            async def begin(self) -> None:
                world.calls.append("begin")

            async def exchange_nonces(self) -> Any:
                return MagicMock(has_panel=world.has_panel, accept_hold=world.hold)

            def code_matches(self, typed: str) -> bool:
                return "".join(typed.split()) == CODE

            async def abort(self) -> None:
                world.calls.append("abort")

            async def confirm(self, typed: str, on_accept_pending: Any = None) -> None:
                store.stage(TEST_NAME, KEY, "claim")
                if world.confirm_error is not None:
                    raise world.confirm_error
                if world.hold:
                    on_accept_pending()
                    await world.accepted.wait()
                store.promote(TEST_NAME, KEY, uid=UID)
                world.calls.append("confirm")
                world.state, world.claim_mode = SecState.CLAIMED, False

        return _Flow()


@pytest.fixture
def firmware_version() -> FirmwareVersion:
    """Return the first firmware that takes updates only from a claimed display."""
    return {"major": 3, "minor": 5, "patch": 0, "sha": ""}


@pytest.fixture
def hold() -> bool:
    """Whether the display has a claim button."""
    return False


@pytest.fixture
def world(mock_opendisplay_connect: MagicMock, hold: bool) -> _World:
    """Return the mocked display's claim state."""
    return _World(mock_opendisplay_connect, hold=hold)


@pytest.fixture(autouse=True)
def _no_setup(request: pytest.FixtureRequest) -> Any:
    """Keep the config flow tests from setting the entry up."""
    if any(word in request.node.name for word in ("repair", "issue", "setup")):
        yield
        return
    from unittest.mock import patch

    with patch("custom_components.opendisplay.async_setup_entry", return_value=True):
        yield


def test_a_claim_is_offered_from_3_5_or_a_hold_button() -> None:
    """Unclaimed, not in claim mode, and on firmware 3.5 or later."""
    v35 = {"major": 3, "minor": 5, "patch": 0, "sha": ""}
    v34 = {"major": 3, "minor": 4, "patch": 0, "sha": ""}
    assert claim_offered(v35, _status())
    assert claim_offered(v35, _status(hold=True))
    assert not claim_offered(v34, _status(hold=True))
    assert not claim_offered(v35, _status(SecState.CLAIMED))
    assert not claim_offered(v35, _status(claim_mode=True))
    assert not claim_offered(v35, None)


async def _offer(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=VALID_SERVICE_INFO,
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "claim_offer"
    return result


async def test_an_unclaimed_display_can_be_added_without_a_claim(
    hass: HomeAssistant, world: _World
) -> None:
    """The claim is offered, not required."""
    result = await _offer(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim_skip"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {}
    assert world.calls == []


async def test_a_display_without_a_button_is_claimed_after_two_power_cycles(
    hass: HomeAssistant, world: _World
) -> None:
    """Power cycles, then the code; the entry is created with the new key."""
    result = await _offer(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    assert result["step_id"] == "claim_gesture"
    world.claim_mode = True  # the user power-cycles twice

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "claim_code"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": "123 456"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_ENCRYPTION_KEY: KEY.hex(),
        CONF_DEVICE_UID: UID.hex(),
    }
    assert world.calls == ["begin", "confirm"]


@pytest.mark.parametrize("hold", [True])
async def test_a_display_with_a_button_is_claimed_by_two_holds(
    hass: HomeAssistant, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry hold on an open link, the code, then the accept hold."""
    monkeypatch.setattr(claim_mod, "_ACCEPT_SETTLE_S", 0.05)
    result = await _offer(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    assert result["step_id"] == "claim_hold"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "claim_code_hold"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["step_id"] == "claim_accept"  # CONFIRM answered ACCEPT_PENDING

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "claim_accept"
    assert result["errors"] == {"base": "hold_not_seen"}

    world.accepted.set()  # the user holds the button again
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ENCRYPTION_KEY] == KEY.hex()
    assert world.calls == ["hold", "begin", "confirm"]


async def test_a_wrong_code_draws_a_new_one(hass: HomeAssistant, world: _World) -> None:
    """A code that does not match is never confirmed: ABORT, and BEGIN again."""
    result = await _offer(hass)
    world.claim_mode = True  # put in claim mode before the claim starts
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": "000000"}
    )
    assert result["step_id"] == "claim_code"
    assert result["errors"] == {"base": "code_mismatch"}
    assert world.calls == ["begin", "abort", "begin"]
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


@pytest.mark.parametrize("hold", [True])
async def test_an_unclaimed_display_raises_an_issue_whose_fix_claims_it(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
    world: _World,
) -> None:
    """The repair runs the same claim; the key lands in the entry and the issue goes."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    issue_id = unclaimed_issue_id(mock_config_entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

    client = await hass_client()
    flow = await start_repair_fix_flow(client, DOMAIN, issue_id)
    assert flow["step_id"] == "claim_hold"
    flow = await process_repair_fix_flow(client, flow["flow_id"])
    assert flow["step_id"] == "claim_code_hold"
    flow = await process_repair_fix_flow(client, flow["flow_id"], {"code": CODE})
    assert flow["step_id"] == "claim_accept"
    world.accepted.set()
    flow = await process_repair_fix_flow(client, flow["flow_id"])

    assert flow["type"] == "create_entry"
    assert mock_config_entry.data[CONF_ENCRYPTION_KEY] == KEY.hex()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_claimed_display_raises_no_issue(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    issue_registry: ir.IssueRegistry,
    world: _World,
) -> None:
    """Only an unclaimed display is told to claim."""
    world.state = SecState.CLAIMED
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert (
        issue_registry.async_get_issue(DOMAIN, unclaimed_issue_id(mock_config_entry))
        is None
    )


async def test_a_key_kept_by_an_unfinished_claim_opens_the_display_next_time(
    hass: HomeAssistant, world: _World
) -> None:
    """The display took the key, but the add did not finish: the next add uses that key."""
    store = await async_pending_key_store(hass, TEST_ADDRESS)
    store.stage(TEST_NAME, KEY, "claim")
    store.promote(TEST_NAME, KEY, uid=UID)
    world.state = SecState.CLAIMED
    world.connect.return_value.security.sec2_session_open = True

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=VALID_SERVICE_INFO,
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_ENCRYPTION_KEY: KEY.hex(),
        CONF_DEVICE_UID: UID.hex(),
    }
    assert world.connect.call_args.kwargs["key_store"].keys_to_try(TEST_NAME) == [KEY]


async def test_leaving_the_claim_closes_the_link(
    hass: HomeAssistant, world: _World
) -> None:
    """A dialog closed mid-claim lets go of the display's link."""
    result = await _offer(hass)
    world.claim_mode = True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    assert result["step_id"] == "claim_code"
    closes = world.connect.return_value.__aexit__.await_count

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()

    assert world.connect.return_value.__aexit__.await_count == closes + 1


async def test_setup_drops_the_pending_key_once_the_entry_holds_it(
    hass: HomeAssistant, world: _World
) -> None:
    """The pending copy goes only after the entry, with that key, has set up."""
    store = await async_pending_key_store(hass, TEST_ADDRESS)
    store.promote(TEST_NAME, KEY, uid=UID)
    world.state = SecState.CLAIMED
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=TEST_ADDRESS,
        title=TEST_NAME,
        data={CONF_ENCRYPTION_KEY: KEY.hex(), CONF_DEVICE_UID: UID.hex()},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (await async_pending_key_store(hass, TEST_ADDRESS)).keys_to_try(
        TEST_NAME
    ) == []


async def _claim(hass: HomeAssistant, world: _World) -> dict[str, Any]:
    """Offer, then start the claim on a display already in claim mode: the code form."""
    result = await _offer(hass)
    world.claim_mode = True
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )


async def test_a_display_that_does_not_answer_ends_the_claim(
    hass: HomeAssistant, world: _World
) -> None:
    """No link: the claim ends with cannot_connect."""
    result = await _offer(hass)
    world.connect.side_effect = OpenDisplayError("gone")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    assert result["reason"] == "cannot_connect"


async def test_a_display_someone_else_claimed_meanwhile_says_so(
    hass: HomeAssistant, world: _World
) -> None:
    """A display that wants a key it was not given is claimed already."""
    result = await _offer(hass)
    world.connect.return_value.security.refresh_status.side_effect = (
        Sec2KeyRequiredError("claimed")
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    assert result["reason"] == "already_claimed"


async def test_a_claimed_display_without_our_key_is_not_claimed_again(
    hass: HomeAssistant, world: _World
) -> None:
    """Claimed, and no session with our keys: someone else owns it."""
    result = await _offer(hass)
    world.state = SecState.CLAIMED
    world.connect.return_value.security.sec2_session_open = False
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    assert result["reason"] == "already_claimed"


async def test_a_display_without_a_screen_cannot_show_the_code(
    hass: HomeAssistant, world: _World
) -> None:
    """No panel to draw the code: ABORT, and say why."""
    world.has_panel = False
    result = await _claim(hass, world)
    assert result["reason"] == "claim_no_screen"
    assert world.calls == ["begin", "abort"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ClaimNotAcceptedError(), "claim_not_accepted"),
        (OpenDisplayError("link lost"), "claim_failed"),
    ],
)
async def test_a_claim_that_does_not_complete_keeps_the_staged_key(
    hass: HomeAssistant, world: _World, error: Exception, reason: str
) -> None:
    """The key the display may have taken stays a candidate for the next attempt (§ 8.8)."""
    world.confirm_error = error
    result = await _claim(hass, world)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["reason"] == reason
    store = await async_pending_key_store(hass, TEST_ADDRESS)
    assert store.keys_to_try(TEST_NAME) == [KEY]


async def test_power_cycles_that_did_not_start_claim_mode_are_asked_again(
    hass: HomeAssistant, world: _World
) -> None:
    """The display came back in normal mode: ask for the power cycles again."""
    result = await _offer(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "claim_gesture"
    assert result["errors"] == {"base": "not_in_claim_mode"}


@pytest.mark.parametrize("hold", [True])
async def test_a_hold_that_did_not_reset_the_display_is_asked_again(
    hass: HomeAssistant, world: _World
) -> None:
    """The link did not drop after the hold: ask for it again."""
    world.resets = False
    result = await _offer(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "claim"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "claim_hold"
    assert result["errors"] == {"base": "hold_not_seen"}
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def test_a_claim_left_open_lets_go_of_the_display(
    hass: HomeAssistant, world: _World
) -> None:
    """Claim mode ends after 10 minutes; the link and the BLE lock go with it."""
    result = await _claim(hass, world)
    assert result["step_id"] == "claim_code"
    closes = world.connect.return_value.__aexit__.await_count
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    assert world.connect.return_value.__aexit__.await_count == closes + 1
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def test_the_pending_store_keeps_candidates_and_forgets(
    hass: HomeAssistant,
) -> None:
    """Candidates newest first, the confirmed key with its uid, then gone on forget."""
    store = await async_pending_key_store(hass, TEST_ADDRESS)
    other = bytes.fromhex("a5" * 16)
    assert store.keys_to_try(TEST_NAME) == []
    assert store.uid(TEST_NAME) is None
    store.add_candidate(TEST_NAME, KEY, "claim")
    store.add_candidate(TEST_NAME, KEY, "claim")
    store.stage(TEST_NAME, other, "claim")
    assert store.keys_to_try(TEST_NAME) == [other, KEY]
    assert store.entry_data() == {}
    store.promote(TEST_NAME, other, uid=UID)
    assert store.uid(TEST_NAME) == UID
    store.forget(TEST_NAME)
    assert store.keys_to_try(TEST_NAME) == []


@pytest.mark.parametrize("hold", [True])
async def test_a_repair_whose_claim_was_lost_reloads_the_entry(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    world: _World,
) -> None:
    """The display may hold the staged key: the reload tries it."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    world.confirm_error = OpenDisplayError("link lost")

    client = await hass_client()
    flow = await start_repair_fix_flow(
        client, DOMAIN, unclaimed_issue_id(mock_config_entry)
    )
    flow = await process_repair_fix_flow(client, flow["flow_id"])
    reload = MagicMock()
    hass.config_entries.async_schedule_reload = reload
    flow = await process_repair_fix_flow(client, flow["flow_id"], {"code": CODE})

    assert flow["reason"] == "claim_failed"
    reload.assert_called_once_with(mock_config_entry.entry_id)
