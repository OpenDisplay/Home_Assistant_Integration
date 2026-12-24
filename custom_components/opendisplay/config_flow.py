"""Config flow for OpenDisplay integration."""

import asyncio
from collections.abc import Mapping
import contextlib
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import voluptuous as vol

from opendisplay import (
    MANUFACTURER_ID,
    AuthenticationFailedError,
    AuthenticationRequiredError,
    BLEConnectionError,
    OpenDisplayError,
    Sec2KeyRequiredError,
    connect,
    parse_advertisement,
)
from opendisplay.sec2.errors import Sec2StorageError
from opendisplay.sec2.keystore import owner_slot

from .ble_lock import ble_connection
from .claim import ClaimSteps, claim_offered, claim_running
from .const import (
    CONF_DEVICE_UID,
    CONF_ENCRYPTION_KEY,
    CONF_GITHUB_TOKEN,
    CONF_HOST,
    CONF_MISSED_CYCLES,
    CONF_PORT,
    CONF_PROBE_BEFORE_QUEUE,
    CONF_QUEUE_TIMEOUT_HOURS,
    CONF_SLEEP_MODE,
    CONF_TLS,
    CONNECT_PROBE_DEADLINE_S,
    DEFAULT_LAN_PORT,
    DEFAULT_MISSED_CYCLES,
    DEFAULT_PROBE_BEFORE_QUEUE,
    DEFAULT_QUEUE_TIMEOUT_HOURS,
    DEFAULT_SLEEP_MODE,
    DEFAULT_TLS_PORT,
    DOMAIN,
    SLEEP_MODE_AUTO,
    SLEEP_MODE_OFF,
    SLEEP_MODE_ON,
    TCP_CONNECT_TIMEOUT_S,
)
from .keystore import async_claim_keys
from .transport import note_mdns_seen

_LOGGER = logging.getLogger(__name__)

CONF_CLAIM = "claim"


class ClaimRunningError(OpenDisplayError):
    """Another dialog is claiming the display, so its link is taken."""


# Firmware advertises as "OD" followed by the device id in hex.
NAME_PREFIX = "OD"


def _is_opendisplay(discovery_info: BluetoothServiceInfoBleak) -> bool:
    """Return if the advertisement looks like an OpenDisplay device."""
    if not discovery_info.name.startswith(NAME_PREFIX):
        return False
    if (data := discovery_info.manufacturer_data.get(MANUFACTURER_ID)) is None:
        return False
    try:
        parse_advertisement(data)
    except ValueError:
        return False
    return True


def _txt_str(properties: Mapping[str, Any], key: str) -> str | None:
    """Read a zeroconf TXT value as a stripped str (bytes tolerated), or None."""
    value = properties.get(key)
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    text = str(value).strip()
    return text or None


def _txt_bool(properties: Mapping[str, Any], key: str) -> bool:
    """Interpret a zeroconf TXT flag as boolean (``1``/``true``/``yes`` → True)."""
    value = _txt_str(properties, key)
    return value is not None and value.lower() in ("1", "true", "yes")


def _options_schema() -> vol.Schema:
    """Return the options-flow schema."""
    return vol.Schema(
        {
            vol.Required(CONF_SLEEP_MODE, default=DEFAULT_SLEEP_MODE): SelectSelector(
                SelectSelectorConfig(
                    options=[SLEEP_MODE_AUTO, SLEEP_MODE_ON, SLEEP_MODE_OFF],
                    translation_key="sleep_mode",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(CONF_MISSED_CYCLES, default=DEFAULT_MISSED_CYCLES): vol.All(
                NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=100, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Coerce(int),
            ),
            vol.Required(
                CONF_QUEUE_TIMEOUT_HOURS, default=DEFAULT_QUEUE_TIMEOUT_HOURS
            ): vol.All(
                NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=168,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="h",
                    )
                ),
                vol.Coerce(int),
            ),
            vol.Required(
                CONF_PROBE_BEFORE_QUEUE, default=DEFAULT_PROBE_BEFORE_QUEUE
            ): BooleanSelector(),
            vol.Optional(CONF_GITHUB_TOKEN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
    )


_ENCRYPTION_KEY_VALIDATOR = vol.All(str.strip, str.lower, vol.Match(r"^[0-9a-f]{32}$"))


class OpenDisplayConfigFlow(ClaimSteps, ConfigFlow, domain=DOMAIN):
    """Handle a config flow for OpenDisplay.

    A display that nobody owns and that can be claimed is offered a claim before it is added
    (``claim_start``); the user can also add it as it is.
    """

    MINOR_VERSION = 2

    _claim_schema = vol.Schema({vol.Required(CONF_CLAIM, default=True): bool})

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}
        # Zeroconf (WiFi/LAN) discovery of a not-yet-configured device.
        self._zeroconf_host: str | None = None
        self._zeroconf_port: int = DEFAULT_LAN_PORT
        self._zeroconf_tls: bool = False
        self._zeroconf_name: str = ""
        self._offer_claim = False
        # The key of a display that is ours, and the endpoint of one found over WiFi.
        self._entry_data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return OpenDisplayOptionsFlow()

    async def _async_test_connection(
        self, address: str, encryption_key: bytes | None = None
    ) -> None:
        """Connect to the device and verify it responds.

        Notes whether to offer a claim (``_offer_claim``). Without a typed key, a display
        that Home Assistant claimed before opens with the key it kept (``_entry_data``).
        """
        self._offer_claim, self._entry_data = False, {}
        ble_device = async_ble_device_from_address(self.hass, address, connectable=True)
        if ble_device is None:
            raise BLEConnectionError(f"Could not find connectable device for {address}")
        if claim_running(address):
            raise ClaimRunningError(f"Another dialog is claiming {address}")

        # Bound the whole probe (link, firmware version, identity, security, config) so a
        # wedged BLE link can't freeze the config dialog. A breach is surfaced as
        # BLEConnectionError, which the callers' existing OpenDisplayError handling
        # maps to "cannot_connect"; AuthenticationRequiredError still propagates.
        try:
            async with (
                asyncio.timeout(CONNECT_PROBE_DEADLINE_S),
                ble_connection(address, "connection probe (config flow)"),
            ):
                keys = None
                if encryption_key is None:
                    try:
                        keys = await async_claim_keys(self.hass, address)
                        encryption_key = keys.login_key()
                    except Sec2StorageError as err:  # it may open without them
                        _LOGGER.warning("%s: %s", address, err)
                async with connect(
                    address=address,
                    ble_device=ble_device,
                    encryption_key=encryption_key,
                    key_store=keys,
                    rotate_legacy_key=False,
                ) as device:
                    if (status := device.security.status) is None:
                        return
                    self._claim_uid = status.uid
                    self._offer_claim = claim_offered(status)
                    if keys and device.security.sec2_session_open:
                        key = keys.confirmed(owner_slot(status.uid))
                        assert key is not None
                        self._claim_take_key(key, proven=True)
        except TimeoutError as err:
            raise BLEConnectionError(
                f"Connection probe exceeded {CONNECT_PROBE_DEADLINE_S:.0f}s"
            ) from err

    async def _async_test_connection_tcp(self, host: str, port: int) -> None:
        """Probe a TCP/LAN endpoint for reachability (zeroconf confirm step).

        A lightweight reachability check: open a TCP connection with a short
        timeout, then close it immediately. It does not speak the protocol (no
        interrogation) — full interrogation happens at entry setup, over WiFi or a
        BLE fallback. Deliberately separate from the BLE-only
        ``_async_test_connection`` so the two transports' probes stay independent.

        Raises:
            OSError / TimeoutError: if the endpoint is unreachable.

        """
        async with asyncio.timeout(TCP_CONNECT_TIMEOUT_S):
            _reader, writer = await asyncio.open_connection(host, port)
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a WiFi (mDNS) discovery of an OpenDisplay device.

        The device is identified by its BLE MAC (the ``mac`` TXT key), so a
        WiFi-discovered tag dedups onto its existing BLE entry (and vice versa):
        the unique_id is the uppercase-colon MAC, matching the raw BlueZ form the
        bluetooth step stores. An already-configured entry just gains
        host/port/tls (and an mDNS-presence timestamp so the resolver can prefer
        WiFi); a brand-new device goes through a confirm step.
        """
        properties = discovery_info.properties
        mac = _txt_str(properties, "mac")
        if not mac:
            # Identity is anchored on the BLE MAC (SECTION 9); without it the
            # device can't be correlated with a BLE entry — ignore the record.
            return self.async_abort(reason="no_mac")

        unique_id = mac.upper()
        await self.async_set_unique_id(unique_id)

        tls = _txt_bool(properties, "tls")
        host = discovery_info.host
        port = discovery_info.port or (DEFAULT_TLS_PORT if tls else DEFAULT_LAN_PORT)

        # Feed mDNS presence to an already-loaded entry before the abort below
        # short-circuits: this doubles as a "device seen" wake trigger (union of
        # BLE advert + mDNS) and refreshes the WiFi-preference freshness window.
        self._async_note_mdns_for_configured(unique_id)

        # Existing entry (BLE or WiFi): merge in the live host/port/tls and abort.
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: host, CONF_PORT: port, CONF_TLS: tls}
        )

        # New device discovered over WiFi first — confirm, then create the entry.
        self._zeroconf_host = host
        self._zeroconf_port = port
        self._zeroconf_tls = tls
        self._zeroconf_name = (
            discovery_info.name.removesuffix("._opendisplay._tcp.local.") or host
        )
        self.context["title_placeholders"] = {"name": self._zeroconf_name}
        return await self.async_step_zeroconf_confirm()

    @callback
    def _async_note_mdns_for_configured(self, unique_id: str) -> None:
        """Record the mDNS sighting on a matching loaded entry, if any."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.unique_id == unique_id:
                note_mdns_seen(self.hass, entry)
                return

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a WiFi-discovered device and create its entry."""
        assert self._zeroconf_host is not None
        assert self.unique_id is not None
        errors: dict[str, str] = {}
        name = self.context["title_placeholders"]["name"]

        if user_input is not None and claim_running(self.unique_id):
            errors["base"] = "claim_running"  # to add it now would end that claim
        elif user_input is not None:
            try:
                await self._async_test_connection_tcp(
                    self._zeroconf_host, self._zeroconf_port
                )
                # A claim needs Bluetooth. Without it the display is added as it is.
                with contextlib.suppress(OpenDisplayError):
                    await self._async_test_connection(self.unique_id)
            except OSError, TimeoutError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error probing WiFi device")
                errors["base"] = "unknown"
            else:
                if claim_running(self.unique_id):  # it has started meanwhile
                    return await self.async_step_zeroconf_confirm(user_input)
                self._entry_data |= {
                    CONF_HOST: self._zeroconf_host,
                    CONF_PORT: self._zeroconf_port,
                    CONF_TLS: self._zeroconf_tls,
                }
                return await self._async_add(name)

        self._set_confirm_only()
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={"name": name},
            errors=errors,
        )

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle the Bluetooth discovery step."""
        if not _is_opendisplay(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._discovery_info = discovery_info
        self.context["title_placeholders"] = {"name": discovery_info.name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm discovery and connect to the device."""
        assert self._discovery_info is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                await self._async_test_connection(self._discovery_info.address)
            except AuthenticationRequiredError, Sec2KeyRequiredError:
                _LOGGER.debug(
                    "%s: device requires an encryption key; prompting for one",
                    self._discovery_info.address,
                )
                return await self.async_step_encryption_key()
            except ClaimRunningError:
                errors["base"] = "claim_running"
            except OpenDisplayError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown"
            else:
                return await self._async_add(self._discovery_info.name)

        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders=self.context["title_placeholders"],
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the user step to pick discovered device."""
        errors: dict[str, str] = {}

        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()

            try:
                await self._async_test_connection(address)
            except AuthenticationRequiredError, Sec2KeyRequiredError:
                _LOGGER.debug(
                    "%s: device requires an encryption key; prompting for one", address
                )
                self.context["title_placeholders"] = {
                    "name": self._discovered_devices[address].name
                }
                return await self.async_step_encryption_key()
            except ClaimRunningError:
                errors["base"] = "claim_running"
            except OpenDisplayError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown"
            else:
                return await self._async_add(self._discovered_devices[address].name)
        else:
            current_addresses = self._async_current_ids(include_ignore=False)
            for discovery_info in async_discovered_service_info(self.hass):
                address = discovery_info.address
                if address in current_addresses or address in self._discovered_devices:
                    continue
                if _is_opendisplay(discovery_info):
                    self._discovered_devices[address] = discovery_info

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {
                            addr: f"{info.name} ({addr})"
                            for addr, info in self._discovered_devices.items()
                        }
                    )
                }
            ),
            errors=errors,
        )

    async def _async_add(self, name: str) -> ConfigFlowResult:
        """Create the entry, or first offer to claim a display that nobody owns."""
        if CONF_ENCRYPTION_KEY in self._entry_data or not self._offer_claim:
            return self.async_create_entry(title=name, data=self._entry_data)
        assert self.unique_id is not None
        self._claim_address, self._claim_name = self.unique_id, name
        return await self.async_step_claim_start()

    async def async_step_claim_start(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Claim the display before adding it, or add it as it is; a repair then offers the claim."""
        if user_input is not None and not user_input[CONF_CLAIM]:
            if claim_running(self._claim_address):
                self._claim_error = "claim_running"  # adding it would end that claim
                return await super().async_step_claim_start()
            return self.async_create_entry(
                title=self._claim_name, data=self._entry_data
            )
        return await super().async_step_claim_start(user_input)

    @callback
    def _claim_take_key(self, key: bytes, *, proven: bool) -> None:
        """Keep a proven key for the entry; the key file holds one that is not."""
        if proven:
            self._entry_data |= {
                CONF_ENCRYPTION_KEY: key.hex(),
                CONF_DEVICE_UID: self._claim_uid.hex(),
            }

    async def _async_claim_finished(self) -> ConfigFlowResult:
        """Add the claimed display with its key."""
        return self.async_create_entry(title=self._claim_name, data=self._entry_data)

    async def _async_try_connection(
        self,
        address: str,
        encryption_key: bytes | None,
        errors: dict[str, str],
    ) -> bool:
        """Test connection, populate errors, and return True on success."""
        try:
            await self._async_test_connection(address, encryption_key)
        except (
            AuthenticationFailedError,
            AuthenticationRequiredError,
            Sec2KeyRequiredError,
        ) as err:
            _LOGGER.debug("%s: encryption key rejected (%s)", address, err)
            errors[CONF_ENCRYPTION_KEY] = "invalid_auth"
        except OpenDisplayError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error")
            errors["base"] = "unknown"
        else:
            return True
        return False

    async def async_step_encryption_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the encryption key step."""
        errors: dict[str, str] = {}
        name: str = self.context["title_placeholders"]["name"]

        if user_input is not None:
            try:
                key: str = _ENCRYPTION_KEY_VALIDATOR(user_input[CONF_ENCRYPTION_KEY])
            except vol.Invalid:
                errors[CONF_ENCRYPTION_KEY] = "invalid_key_format"
            else:
                if TYPE_CHECKING:
                    assert self.unique_id is not None
                if await self._async_try_connection(
                    self.unique_id, bytes.fromhex(key), errors
                ):
                    return self.async_create_entry(
                        title=name,
                        data={CONF_ENCRYPTION_KEY: key},
                    )

        return self.async_show_form(
            step_id="encryption_key",
            data_schema=vol.Schema({vol.Required(CONF_ENCRYPTION_KEY): str}),
            description_placeholders={"name": name},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation."""
        reauth_entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            key: str | None = None
            if user_input[CONF_ENCRYPTION_KEY].strip():
                try:
                    key = _ENCRYPTION_KEY_VALIDATOR(user_input[CONF_ENCRYPTION_KEY])
                except vol.Invalid:
                    errors[CONF_ENCRYPTION_KEY] = "invalid_key_format"

            if not errors:
                address = reauth_entry.unique_id
                if TYPE_CHECKING:
                    assert address is not None
                if await self._async_try_connection(
                    address, bytes.fromhex(key) if key is not None else None, errors
                ):
                    new_data = dict(reauth_entry.data)
                    if key is not None:
                        new_data[CONF_ENCRYPTION_KEY] = key
                    else:
                        new_data.pop(CONF_ENCRYPTION_KEY, None)
                    return self.async_update_reload_and_abort(
                        reauth_entry,
                        data=new_data,
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {vol.Optional(CONF_ENCRYPTION_KEY, default=""): str}
            ),
            description_placeholders={"name": reauth_entry.title},
            errors=errors,
        )


class OpenDisplayOptionsFlow(OptionsFlowWithReload):
    """Handle deep-sleep options for an OpenDisplay device.

    Extends ``OptionsFlowWithReload`` so saving changed options automatically
    reloads the entry, re-resolving the sleep profile and re-applying the
    availability interval. No manual update listener is registered (mixing the
    two is disallowed).
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the deep-sleep options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _options_schema(), self.config_entry.options
            ),
        )
