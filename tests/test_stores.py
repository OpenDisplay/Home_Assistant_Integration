"""Test the Home Assistant actions for qualified stores and playback sources."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum, IntFlag
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
import opendisplay
from opendisplay import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    BLETimeoutError,
    IntegrityCheckError,
    InvalidResponseError,
    ProtocolError,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry
import voluptuous as vol

from custom_components.opendisplay.const import CONF_HOST, DOMAIN
from custom_components.opendisplay.transport import note_mdns_seen

DEVICE_HOST = "192.0.2.10"


class _StoreValue(IntEnum):
    SD = 2
    REMOVABLE = 4
    ABSENT = 0


class _StoreRefusedError(ProtocolError):
    """Simulate a qualified store refusal against the legacy library pin."""


class _Capability(IntFlag):
    SLIDESHOW = 0x0008


class _Mode(IntEnum):
    LEGACY = 0
    ORDERED = 1


@dataclass(frozen=True)
class _Preference:
    mode: _Mode
    ids: tuple[int, ...] = ()


@pytest.fixture
async def device_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    setup_entry: Callable[[], Awaitable[None]],
) -> str:
    """Return the registry ID of the loaded integration device."""
    await setup_entry()
    (device,) = dr.async_entries_for_config_entry(
        dr.async_get(hass), mock_config_entry.entry_id
    )
    return device.id


@pytest.fixture
def store_models(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Use A2 models when installed and supply the public shapes on the old pin."""
    models = {
        "StoreCapability": _Capability,
        "SlideshowMode": _Mode,
        "SlideshowPreference": _Preference,
    }
    if hasattr(opendisplay.Device, "stores"):
        return SimpleNamespace(**{name: getattr(opendisplay, name) for name in models})
    for name, fallback in models.items():
        monkeypatch.setattr(opendisplay, name, fallback, raising=False)
    return SimpleNamespace(**models)


@pytest.mark.parametrize(
    "qualified_api", [False, True], ids=["old-library", "old-firmware"]
)
async def test_unsupported_qualified_store_inventory(
    hass: HomeAssistant,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    qualified_api: bool,
) -> None:
    """A legacy-only facade or firmware refuses qualified inventory."""
    device = MagicMock(spec_set=["legacy", "stores"] if qualified_api else ["legacy"])
    if qualified_api:
        device.stores.discover = AsyncMock(return_value=None)
    connection = mock_opendisplay_connect.return_value
    connection.__aenter__.return_value = device
    connection.__aenter__.side_effect = None

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "list_stores",
            {"device_id": device_id},
            blocking=True,
            return_response=True,
        )

    assert err.value.translation_key == "qualified_stores_not_supported"
    assert not device.legacy.mock_calls


@pytest.mark.parametrize("config_entry_data", [{CONF_HOST: DEVICE_HOST}])
async def test_list_stores_reports_unavailable_location(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    store_models: SimpleNamespace,
) -> None:
    """Inventory reads the requested device over LAN and includes absent media."""
    stores = mock_opendisplay_connect.return_value.stores
    stores.discover = AsyncMock(
        return_value=SimpleNamespace(
            ids=(7,), capabilities=store_models.StoreCapability.SLIDESHOW
        )
    )
    stores.info = AsyncMock(
        return_value=SimpleNamespace(
            id=7,
            backend=_StoreValue.SD,
            location=_StoreValue.REMOVABLE,
            state=_StoreValue.ABSENT,
            slot_count=0,
            ref=None,
        )
    )
    note_mdns_seen(hass, mock_config_entry)
    mock_opendisplay_connect.reset_mock()

    response = await hass.services.async_call(
        DOMAIN,
        "list_stores",
        {"device_id": device_id},
        blocking=True,
        return_response=True,
    )

    assert response == {
        "stores": [
            {
                "store_id": 7,
                "backend": "sd",
                "location": "removable",
                "state": "absent",
                "slot_count": 0,
            }
        ],
        "slideshow_supported": True,
    }
    stores.discover.assert_awaited_once_with()
    stores.info.assert_awaited_once_with(7)
    mock_opendisplay_connect.assert_called_once()
    assert mock_opendisplay_connect.call_args.kwargs["host"] == DEVICE_HOST


@pytest.mark.parametrize("config_entry_data", [{CONF_HOST: DEVICE_HOST}])
async def test_display_store_slot_uses_current_binding(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
) -> None:
    """The same slot on the same store is resolved separately on each connection."""
    first, second = object(), object()
    stores = [
        SimpleNamespace(
            discover=AsyncMock(return_value=SimpleNamespace(ids=(0, 7))),
            info=AsyncMock(return_value=SimpleNamespace(id=7, ref=binding)),
            display=AsyncMock(),
        )
        for binding in (first, second)
    ]
    mock_opendisplay_connect.return_value.__aenter__.side_effect = [
        SimpleNamespace(stores=store) for store in stores
    ]
    note_mdns_seen(hass, mock_config_entry)
    mock_opendisplay_connect.reset_mock()

    for store, binding in zip(stores, (first, second), strict=True):
        await hass.services.async_call(
            DOMAIN,
            "display_store_slot",
            {"device_id": device_id, "store_id": 7, "slot": 5},
            blocking=True,
        )
        store.discover.assert_awaited_once_with()
        store.info.assert_awaited_once_with(7)
        store.display.assert_awaited_once_with(binding, 5)

    calls = mock_opendisplay_connect.call_args_list
    assert len(calls) == 2
    assert all("host" not in call.kwargs for call in calls)
    assert all(call.kwargs["address"] == mock_config_entry.unique_id for call in calls)


@pytest.mark.parametrize(
    "present", [False, True], ids=["unknown-store", "absent-media"]
)
async def test_display_store_slot_does_not_redirect(
    hass: HomeAssistant,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    present: bool,
) -> None:
    """An unknown or unavailable explicit target never draws a legacy image."""
    device = mock_opendisplay_connect.return_value
    device.stores.discover = AsyncMock(
        return_value=SimpleNamespace(ids=(0, 7) if present else (0,))
    )
    device.stores.info = AsyncMock(return_value=SimpleNamespace(id=7, ref=None))
    device.stores.display = AsyncMock()
    device.legacy.reset_mock()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "display_store_slot",
            {"device_id": device_id, "store_id": 7, "slot": 5},
            blocking=True,
        )

    expected_key = "store_unavailable" if present else "store_not_found"
    assert err.value.translation_key == expected_key
    assert device.stores.info.await_count == int(present)
    device.stores.display.assert_not_awaited()
    assert device.legacy.mock_calls == [call.__aenter__()]


@pytest.mark.parametrize("config_entry_data", [{CONF_HOST: DEVICE_HOST}])
async def test_slideshow_order_survives_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    store_models: SimpleNamespace,
) -> None:
    """Write over BLE, read over LAN and preserve cursor and glass independently."""
    directory = SimpleNamespace(
        ids=(0, 7), capabilities=store_models.StoreCapability.SLIDESHOW
    )
    saved = store_models.SlideshowPreference(store_models.SlideshowMode.LEGACY)

    async def configure(preference):
        nonlocal saved
        saved = preference
        return preference

    async def status():
        return SimpleNamespace(
            preference=saved,
            cursor=SimpleNamespace(ref=SimpleNamespace(id=7), slot=5),
            glass=SimpleNamespace(
                ref=SimpleNamespace(id=0), slot=9, digest=123, fingerprint=456
            ),
        )

    writer = SimpleNamespace(
        discover=AsyncMock(return_value=directory),
        configure_slideshow=AsyncMock(side_effect=configure),
    )
    reader = SimpleNamespace(
        discover=AsyncMock(return_value=directory),
        slideshow_info=AsyncMock(side_effect=status),
    )
    mock_opendisplay_connect.return_value.__aenter__.side_effect = [
        SimpleNamespace(stores=writer),
        SimpleNamespace(stores=reader),
    ]
    note_mdns_seen(hass, mock_config_entry)
    mock_opendisplay_connect.reset_mock()

    await hass.services.async_call(
        DOMAIN,
        "configure_slideshow",
        {"device_id": device_id, "mode": "ordered", "store_ids": [7, 0]},
        blocking=True,
    )
    response = await hass.services.async_call(
        DOMAIN,
        "get_slideshow",
        {"device_id": device_id},
        blocking=True,
        return_response=True,
    )

    writer.discover.assert_awaited_once_with()
    writer.configure_slideshow.assert_awaited_once_with(
        store_models.SlideshowPreference(store_models.SlideshowMode.ORDERED, (7, 0))
    )
    reader.discover.assert_awaited_once_with()
    reader.slideshow_info.assert_awaited_once_with()
    assert response == {
        "mode": "ordered",
        "store_ids": [7, 0],
        "cursor": {"store_id": 7, "slot": 5},
        "glass": {"store_id": 0, "slot": 9, "digest": 123, "fingerprint": 456},
    }
    write, read = mock_opendisplay_connect.call_args_list
    assert write.kwargs["address"] == mock_config_entry.unique_id
    assert "host" not in write.kwargs
    assert read.kwargs["host"] == DEVICE_HOST


@pytest.mark.parametrize(
    "data",
    [
        {"mode": "ordered", "store_ids": [7, 7]},
        {"mode": "ordered", "store_ids": []},
        {"mode": "legacy", "store_ids": [7]},
    ],
)
async def test_invalid_slideshow_sources_do_not_connect(
    hass: HomeAssistant,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    data: dict[str, object],
) -> None:
    """Reject invalid source membership before connecting to the physical device."""
    mock_opendisplay_connect.reset_mock()

    with pytest.raises((vol.Invalid, HomeAssistantError)):
        await hass.services.async_call(
            DOMAIN,
            "configure_slideshow",
            {"device_id": device_id, **data},
            blocking=True,
        )

    mock_opendisplay_connect.assert_not_called()


async def test_get_slideshow_without_capability(
    hass: HomeAssistant,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    store_models: SimpleNamespace,
) -> None:
    """Without the advertised capability, the status action makes no request."""
    stores = mock_opendisplay_connect.return_value.stores
    stores.discover = AsyncMock(
        return_value=SimpleNamespace(
            ids=(0,), capabilities=store_models.StoreCapability(0)
        )
    )
    stores.slideshow_info = AsyncMock()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "get_slideshow",
            {"device_id": device_id},
            blocking=True,
            return_response=True,
        )

    assert err.value.translation_key == "slideshow_not_supported"
    stores.slideshow_info.assert_not_awaited()


@pytest.mark.parametrize("config_entry_data", [{CONF_HOST: DEVICE_HOST}])
@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("display_store_slot", {"store_id": 7, "slot": 5}),
        ("configure_slideshow", {"mode": "legacy"}),
    ],
)
async def test_store_owner_action_requires_reachable_bluetooth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    service: str,
    data: dict[str, object],
) -> None:
    """A fresh LAN endpoint cannot substitute for the owner connection."""
    note_mdns_seen(hass, mock_config_entry)
    mock_opendisplay_connect.reset_mock()

    with (
        patch(
            "custom_components.opendisplay.transport.async_ble_device_from_address",
            return_value=None,
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await hass.services.async_call(
            DOMAIN, service, {"device_id": device_id, **data}, blocking=True
        )

    assert err.value.translation_key == "device_not_found"
    mock_opendisplay_connect.assert_not_called()


async def test_display_store_slot_outside_store_capacity(
    hass: HomeAssistant, device_id: str, mock_opendisplay_connect: MagicMock
) -> None:
    """A library rejection of a slot index is reported as invalid action data."""
    stores = mock_opendisplay_connect.return_value.stores
    stores.discover = AsyncMock(return_value=SimpleNamespace(ids=(7,)))
    binding = object()
    stores.info = AsyncMock(return_value=SimpleNamespace(id=7, ref=binding))
    invalid_slot = "Slot 5 is outside store 7's range of 4 slots"
    stores.display = AsyncMock(side_effect=ValueError(invalid_slot))

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "display_store_slot",
            {"device_id": device_id, "store_id": 7, "slot": 5},
            blocking=True,
        )

    assert err.value.translation_key == "store_operation_failed"
    assert err.value.translation_placeholders == {"error": invalid_slot}
    stores.display.assert_awaited_once_with(binding, 5)


@pytest.mark.parametrize(
    ("reply", "error_key"),
    [
        ("lost", "store_outcome_unknown"),
        ("protocol-error", "store_outcome_unknown"),
        ("invalid-response", "store_outcome_unknown"),
        ("auth-failed", "store_outcome_unknown"),
        ("auth-required", "store_outcome_unknown"),
        ("integrity-error", "store_outcome_unknown"),
        ("refused", "store_operation_failed"),
    ],
)
async def test_slideshow_reply_error_does_not_retry(
    hass: HomeAssistant,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    store_models: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
    error_key: str,
) -> None:
    """Distinguish uncertain writes from explicit refusals without retrying."""
    if reply == "refused":
        if hasattr(opendisplay.Device, "stores"):
            from opendisplay.models.stores import StoreCommand

            error = opendisplay.StoreRefusedError(
                StoreCommand.SLIDESHOW_CONFIG, opendisplay.StoreErrorCode.FORBIDDEN
            )
        else:
            monkeypatch.setattr(
                opendisplay, "StoreRefusedError", _StoreRefusedError, raising=False
            )
            error = _StoreRefusedError("slideshow config forbidden")
    elif reply == "integrity-error":
        if hasattr(opendisplay.Device, "stores"):
            from opendisplay.protocol.stores import parse_store_slideshow_config

            with pytest.raises(IntegrityCheckError) as rejected:
                parse_store_slideshow_config(
                    b"\x00\x58\xff",
                    store_models.SlideshowPreference(store_models.SlideshowMode.LEGACY),
                )
            error = rejected.value
        else:
            error = IntegrityCheckError("The device rejected STORE during decryption")
    elif reply == "auth-failed":
        error = AuthenticationFailedError("authentication failed during write")
    elif reply == "auth-required":
        error = AuthenticationRequiredError("session became unavailable during write")
    elif reply == "protocol-error":
        error = ProtocolError("unusable slideshow config reply")
    elif reply == "invalid-response":
        error = InvalidResponseError("slideshow config echo mismatch")
    else:
        error = BLETimeoutError("lost reply")
    stores = mock_opendisplay_connect.return_value.stores
    stores.discover = AsyncMock(
        return_value=SimpleNamespace(
            ids=(0, 7), capabilities=store_models.StoreCapability.SLIDESHOW
        )
    )
    stores.configure_slideshow = AsyncMock(side_effect=error)
    mock_opendisplay_connect.reset_mock()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "configure_slideshow",
            {"device_id": device_id, "mode": "legacy"},
            blocking=True,
        )

    assert err.value.translation_key == error_key
    stores.configure_slideshow.assert_awaited_once_with(
        store_models.SlideshowPreference(store_models.SlideshowMode.LEGACY)
    )
    mock_opendisplay_connect.assert_called_once()
    await hass.async_block_till_done()
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_authentication_failure_before_slideshow_write_starts_reauth(
    hass: HomeAssistant, device_id: str, mock_opendisplay_connect: MagicMock
) -> None:
    """Authentication failure during discovery preserves the existing reauth flow."""
    stores = mock_opendisplay_connect.return_value.stores
    stores.discover = AsyncMock(side_effect=AuthenticationFailedError("wrong key"))
    stores.configure_slideshow = AsyncMock()
    mock_opendisplay_connect.reset_mock()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "configure_slideshow",
            {"device_id": device_id, "mode": "legacy"},
            blocking=True,
        )

    assert err.value.translation_key == "authentication_error"
    mock_opendisplay_connect.assert_called_once()
    stores.configure_slideshow.assert_not_awaited()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(
        flow["context"]["source"] == config_entries.SOURCE_REAUTH for flow in flows
    )


@pytest.mark.parametrize("lost_during", ["discovery", "display"])
async def test_display_disconnect_reports_uncertainty_only_after_request(
    hass: HomeAssistant,
    device_id: str,
    mock_opendisplay_connect: MagicMock,
    lost_during: str,
) -> None:
    """Disconnecting during discovery cannot have queued a display operation."""
    stores = mock_opendisplay_connect.return_value.stores
    stores.discover = AsyncMock(return_value=SimpleNamespace(ids=(7,)))
    stores.info = AsyncMock(return_value=SimpleNamespace(id=7, ref=object()))
    stores.display = AsyncMock()
    operation = stores.discover if lost_during == "discovery" else stores.display
    operation.side_effect = BLEConnectionError("link lost")
    mock_opendisplay_connect.reset_mock()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "display_store_slot",
            {"device_id": device_id, "store_id": 7, "slot": 5},
            blocking=True,
        )

    if lost_during == "discovery":
        assert err.value.translation_key == "store_operation_failed"
        stores.display.assert_not_awaited()
    else:
        assert err.value.translation_key == "store_outcome_unknown"
        stores.display.assert_awaited_once()
    stores.discover.assert_awaited_once()
    mock_opendisplay_connect.assert_called_once()
