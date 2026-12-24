"""Test the config-entry key store that keeps a display's SEC2 keys."""

from pathlib import Path
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from opendisplay.sec2.errors import Sec2StorageError
from opendisplay.sec2.keystore import MemoryKeyStore, PendingClaim, owner_slot
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.opendisplay.const import (
    CONF_DEVICE_UID,
    CONF_ENCRYPTION_KEY,
    CONF_KEY_CANDIDATES,
    DOMAIN,
)
from custom_components.opendisplay.keystore import (
    EntryKeyStore,
    async_adopt_claim_keys,
    async_claim_keys,
    key_rotated_issue_id,
)

from . import TEST_ADDRESS, TEST_TITLE

OLD = bytes.fromhex("11" * 16)
NEW = bytes.fromhex("22" * 16)
OTHER = bytes.fromhex("33" * 16)
UID = bytes.fromhex("0000441bf6c96440")
NAME = "OD4064C9"


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry that holds a migrated 2.x key."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=TEST_ADDRESS,
        title=TEST_TITLE,
        data={CONF_ENCRYPTION_KEY: OLD.hex()},
    )
    entry.add_to_hass(hass)
    return entry


def test_the_stored_key_is_tried(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The entry's key is the confirmed one."""
    assert EntryKeyStore(hass, entry).keys_to_try(NAME) == [OLD]


def test_an_entry_without_a_key_has_none_to_try(hass: HomeAssistant) -> None:
    """A keyless entry offers nothing and knows no uid."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=TEST_ADDRESS, data={})
    entry.add_to_hass(hass)

    store = EntryKeyStore(hass, entry)

    assert store.keys_to_try(NAME) == []
    assert store.uid(NAME) is None


def test_a_staged_key_is_stored_before_it_is_confirmed(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Staging keeps both keys, so a rotation cut short can still connect."""
    store = EntryKeyStore(hass, entry)

    store.stage(NAME, NEW, "rotation")

    assert entry.data[CONF_ENCRYPTION_KEY] == OLD.hex()
    assert entry.data[CONF_KEY_CANDIDATES] == [NEW.hex()]
    assert store.keys_to_try(NAME) == [OLD, NEW]


def test_promotion_confirms_the_key_and_drops_the_others(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The key that opened a session replaces everything else; the uid is bound."""
    store = EntryKeyStore(hass, entry)
    store.stage(NAME, NEW, "rotation")

    store.promote(NAME, NEW, uid=UID)

    assert entry.data[CONF_ENCRYPTION_KEY] == NEW.hex()
    assert entry.data[CONF_KEY_CANDIDATES] == []
    assert entry.data[CONF_DEVICE_UID] == UID.hex()
    assert store.keys_to_try(NAME) == [NEW]
    assert store.uid(NAME) == UID


def test_candidates_are_tried_newest_first_and_at_most_three(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Up to three keys: the confirmed one, then the newest candidates."""
    store = EntryKeyStore(hass, entry)
    store.add_candidate(NAME, NEW, "user")
    store.add_candidate(NAME, OTHER, "user")
    store.add_candidate(NAME, bytes.fromhex("44" * 16), "user")

    assert store.keys_to_try(NAME) == [OLD, bytes.fromhex("44" * 16), OTHER]


def test_a_known_key_is_not_added_twice(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Adding the confirmed key or a known candidate changes nothing."""
    store = EntryKeyStore(hass, entry)
    store.add_candidate(NAME, OLD, "user")
    store.add_candidate(NAME, NEW, "user")
    store.add_candidate(NAME, NEW, "user")

    assert entry.data[CONF_KEY_CANDIDATES] == [NEW.hex()]


def test_forget_removes_every_key(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """After an unclaim the entry holds no key, candidate or uid."""
    store = EntryKeyStore(hass, entry)
    store.stage(NAME, NEW, "rotation")
    store.promote(NAME, NEW, uid=UID)

    store.forget(NAME)

    assert CONF_ENCRYPTION_KEY not in entry.data
    assert CONF_KEY_CANDIDATES not in entry.data
    assert CONF_DEVICE_UID not in entry.data


def test_a_stage_that_does_not_read_back_raises(
    hass: HomeAssistant, entry: MockConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The library sends ROTATE_CONFIRM only after the new key is proven stored."""
    monkeypatch.setattr(hass.config_entries, "async_update_entry", lambda *a, **k: True)

    with pytest.raises(Sec2StorageError):
        EntryKeyStore(hass, entry).stage(NAME, NEW, "rotation")


def test_a_rotation_raises_a_repair_issue(
    hass: HomeAssistant, entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    """Other apps that held the old key need the new one: tell the user once."""
    store = EntryKeyStore(hass, entry)
    store.stage(NAME, NEW, "rotation")
    store.promote(NAME, NEW, uid=UID)

    issue = issue_registry.async_get_issue(DOMAIN, key_rotated_issue_id(entry))
    assert issue is not None
    assert issue.is_fixable
    assert issue.data == {"entry_id": entry.entry_id}  # never the key itself


def test_confirming_the_same_key_raises_no_issue(
    hass: HomeAssistant, entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    """An ordinary session with the stored key is not a rotation."""
    EntryKeyStore(hass, entry).promote(NAME, OLD, uid=UID)

    assert issue_registry.async_get_issue(DOMAIN, key_rotated_issue_id(entry)) is None


def test_the_store_follows_the_library_rules(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The same sequence gives the same keys as the library's reference store."""
    reference = MemoryKeyStore()
    reference.promote(NAME, OLD)
    store = EntryKeyStore(hass, entry)
    for target in (reference, store):
        target.add_candidate(NAME, OTHER, "user")
        target.stage(NAME, NEW, "rotation")

    assert store.keys_to_try(NAME) == reference.keys_to_try(NAME)

    for target in (reference, store):
        target.promote(NAME, NEW, uid=UID)

    assert store.keys_to_try(NAME) == reference.keys_to_try(NAME)
    assert store.uid(NAME) == reference.uid(NAME)


def test_forget_on_a_keyless_entry_is_harmless(hass: HomeAssistant) -> None:
    """Forgetting what was never stored does not raise."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=TEST_ADDRESS, data={})
    entry.add_to_hass(hass)

    EntryKeyStore(hass, entry).forget(NAME)

    assert entry.data == {}


async def test_claim_keys_are_read_once_and_outside_the_event_loop(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The library asks for them in the event loop, where no file may be read."""
    hass.config.config_dir = str(tmp_path)
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    keys.promote_claim(keys.stage_claim(PendingClaim(UID, b"\x01" * 28, NEW)))
    keys.stage_claim(PendingClaim(UID, b"\x02" * 28, OTHER))

    keys = await async_claim_keys(hass, TEST_ADDRESS.lower())

    with patch.object(Path, "read_text", side_effect=AssertionError):
        assert keys.has_credentials()
        assert keys.confirmed(owner_slot(UID)) == NEW
        assert [claim.key for claim in keys.pending_claims(UID)] == [OTHER]
        assert keys.every_key() == [OTHER, NEW]  # the confirmed key is tried first
        assert keys.login_key() == NEW


async def test_a_claim_key_that_was_not_written_is_not_remembered(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The memory copy never holds more than the file."""
    hass.config.config_dir = str(tmp_path)
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    claim = PendingClaim(UID, b"\x01" * 28, NEW)

    with (
        patch("os.replace", side_effect=OSError("disk full")),
        pytest.raises(Sec2StorageError),
    ):
        keys.stage_claim(claim)
    assert keys.every_key() == []

    keys.stage_claim(claim)
    assert keys.every_key() == [NEW]


async def test_a_claim_key_stays_known_if_its_confirmation_is_not_written(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The display has the key by now. The file is not read again in the event loop."""
    hass.config.config_dir = str(tmp_path)
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    claim = keys.stage_claim(PendingClaim(UID, b"\x01" * 28, NEW))

    with (
        patch("os.replace", side_effect=OSError("disk full")),
        pytest.raises(Sec2StorageError),
    ):
        keys.promote_claim(claim)

    with patch.object(Path, "read_text", side_effect=AssertionError):
        assert keys.every_key() == [NEW]


async def test_two_displays_can_be_claimed_at_the_same_time(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The library locks the folder of the file it writes, and does not wait for it."""
    hass.config.config_dir = str(tmp_path)
    one = await async_claim_keys(hass, TEST_ADDRESS)
    other = await async_claim_keys(hass, "11:22:33:44:55:66")

    with one._locked():  # as while it writes
        other.stage_claim(PendingClaim(UID, b"\x01" * 28, NEW))

    assert one.every_key() == []
    assert other.every_key() == [NEW]


@pytest.mark.parametrize("data", [{}, {CONF_ENCRYPTION_KEY: OLD.hex()}])
async def test_an_entry_adopts_the_keys_of_its_claims(
    hass: HomeAssistant, tmp_path: Path, data: dict[str, str]
) -> None:
    """The entry tries them, also with a key of its own; a second time changes nothing."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=TEST_ADDRESS, data=data)
    entry.add_to_hass(hass)
    await async_adopt_claim_keys(hass, entry)
    assert entry.data == data

    keys = await async_claim_keys(hass, TEST_ADDRESS)
    keys.stage_claim(PendingClaim(UID, b"\x01" * 28, NEW))
    for _ in range(2):
        await async_adopt_claim_keys(hass, entry)
        assert entry.data == {**data, CONF_KEY_CANDIDATES: [NEW.hex()]}


@pytest.mark.parametrize("data", [{}, {CONF_ENCRYPTION_KEY: OLD.hex()}])
async def test_an_entry_always_tries_the_keys_that_can_fit(
    hass: HomeAssistant, tmp_path: Path, data: dict[str, str]
) -> None:
    """The confirmed key of the claims and the newest one: leftovers do not displace them."""
    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=TEST_ADDRESS, data=data)
    entry.add_to_hass(hass)
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    keys.promote_claim(keys.stage_claim(PendingClaim(UID, b"\x01" * 28, NEW)))
    for n in range(2, 6):
        keys.stage_claim(PendingClaim(UID, bytes([n]) * 28, bytes([n]) * 16))

    await async_adopt_claim_keys(hass, entry)

    tried = EntryKeyStore(hass, entry).keys_to_try(NAME)
    assert NEW in tried
    assert b"\x05" * 16 in tried


async def test_an_unreadable_claim_file_does_not_stop_the_setup(
    hass: HomeAssistant, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The entry's own key may still open the display."""
    hass.config.config_dir = str(tmp_path)
    keys = await async_claim_keys(hass, TEST_ADDRESS)
    keys.stage_claim(PendingClaim(UID, b"\x01" * 28, NEW))
    keys.path.write_text("{")
    data = {CONF_ENCRYPTION_KEY: OLD.hex()}
    entry = MockConfigEntry(domain=DOMAIN, unique_id=TEST_ADDRESS, data=data)
    entry.add_to_hass(hass)

    await async_adopt_claim_keys(hass, entry)

    assert entry.data == data
    assert str(keys.path) in caplog.text
