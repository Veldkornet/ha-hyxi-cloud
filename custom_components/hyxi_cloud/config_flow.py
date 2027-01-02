"""Config flow for HYXI Cloud integration."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

import probatio as vol
from aiohttp import ClientError
from homeassistant import config_entries
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.unit_conversion import PowerConverter
from hyxi_cloud_api import HyxiApiClient, HyxiAuthError

from .const import (
    BASE_URL_DEFAULT,
    CONF_ACCESS_KEY,
    CONF_BACK_DISCOVERY,
    CONF_EM_BATTERY_CAPACITY,
    CONF_EM_BATTERY_OVERRIDE,
    CONF_EM_DRY_RUN,
    CONF_EM_ENABLED,
    CONF_EM_EXTRA_PV_ENTITIES,
    CONF_EM_FORECAST_ENTITY,
    CONF_EM_INVERTER_SN,
    CONF_EM_LOOP_INTERVAL,
    CONF_EM_P1_ENTITY,
    CONF_EM_P1_EXPORT_ENTITY,
    CONF_ENABLE_PUSH,
    CONF_MODBUS_BAUDRATE,
    CONF_MODBUS_DEVICE,
    CONF_MODBUS_FAMILY,
    CONF_MODBUS_FRAMER,
    CONF_MODBUS_HOST,
    CONF_MODBUS_PORT,
    CONF_MODBUS_TYPE,
    CONF_MODBUS_UNIT,
    CONF_PARALLEL_UNITS,
    CONF_PUSH_RATE,
    CONF_PUSH_URL,
    CONF_REGION,
    CONF_SECRET_KEY,
    CONF_TRANSPORT,
    CONFIG_MINOR_VERSION,
    CONFIG_VERSION,
    DATA_HALO_SLEEP_KEYS,
    DEFAULT_CLOUD_INTERVAL,
    DEFAULT_MODBUS_BAUDRATE,
    DEFAULT_MODBUS_FAMILY,
    DEFAULT_MODBUS_FRAMER,
    DEFAULT_MODBUS_INTERVAL,
    DEFAULT_MODBUS_PORT,
    DEFAULT_MODBUS_UNIT,
    DEFAULT_PUSH_RATE,
    DEFAULT_REGION,
    DEFAULT_TRANSPORT,
    DETECTION_CONNECT_TIMEOUT,
    DETECTION_MESSAGE_SPACING,
    DETECTION_TIMEOUT,
    DOMAIN,
    EM_OPTION_KEYS,
    HALO_SWITCH_SIGNATURE_MAX_RAW,
    HYBRID_PROTOCOL_SIGNATURE_MIN_RAW,
    MODBUS_FAMILY_HALO,
    MODBUS_FAMILY_HYBRID,
    MODBUS_FAMILY_SIGNATURES,
    MODBUS_TCP_FRAMERS,
    MODBUS_TYPE_SERIAL,
    MODBUS_TYPE_TCP,
    TRANSPORT_CLOUD,
    TRANSPORT_MODBUS,
    default_entry_options,
    default_region_for_country,
    device_type_of,
    is_control_capable_device_type,
    is_modbus_entry,
    modbus_params,
    offers_device_control,
    region_for_base_url,
    resolve_base_url,
    wrong_key_error,
)
from .push_url import is_https_url, public_url_available

TRANSPORT_OPTIONS: list[selector.SelectOptionDict] = [
    {"value": TRANSPORT_CLOUD, "label": "HYXI Cloud (online account)"},
    {"value": TRANSPORT_MODBUS, "label": "Local Modbus (RS485, no account)"},
]

MODBUS_TYPE_OPTIONS: list[selector.SelectOptionDict] = [
    {"value": MODBUS_TYPE_TCP, "label": "Modbus TCP gateway (RS485-to-Ethernet)"},
    {"value": MODBUS_TYPE_SERIAL, "label": "Serial port (USB RS485 adapter)"},
]

REGION_OPTIONS: list[selector.SelectOptionDict] = [
    {"value": "eu", "label": "Europe"},
    {"value": "na", "label": "North America"},
    {"value": "cn", "label": "China"},
]

# Values are seconds (stored as int, displayed as-is); SDK call converts to ms
PUSH_RATE_OPTIONS: list[selector.SelectOptionDict] = [
    {"value": "5", "label": "5 seconds"},
    {"value": "10", "label": "10 seconds"},
    {"value": "30", "label": "30 seconds"},
    {"value": "60", "label": "1 minute"},
    {"value": "300", "label": "5 minutes"},
]

_LOGGER = logging.getLogger(__name__)


def _build_user_schema(
    default_region: str = DEFAULT_REGION, include_push: bool = False
) -> vol.Schema:
    """Build the credentials schema, optionally with the push toggle."""
    schema: dict[vol.Marker, object] = {
        vol.Required(CONF_ACCESS_KEY): str,
        vol.Required(CONF_SECRET_KEY): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Required(CONF_REGION, default=default_region): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=REGION_OPTIONS,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        ),
    }
    if include_push:
        schema[vol.Optional(CONF_ENABLE_PUSH, default=False)] = (
            selector.BooleanSelector()
        )
    return vol.Schema(schema)


def _push_callback_reachable(hass, push_url: str) -> bool:
    """Whether HYXI's cloud could reach the push callback: the custom URL
    when one is given (it must be HTTPS), otherwise Home Assistant Cloud or
    Home Assistant's external HTTPS URL."""
    if push_url:
        return is_https_url(push_url)
    return public_url_available(hass)


def _build_transport_schema() -> vol.Schema:
    """Build the transport chooser shown before anything else.

    A select rather than a menu, because the cloud path is what almost every
    existing user wants and a menu cannot express a default.
    """
    return vol.Schema(
        {
            vol.Required(
                CONF_TRANSPORT, default=DEFAULT_TRANSPORT
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=TRANSPORT_OPTIONS,
                    mode=selector.SelectSelectorMode.LIST,
                )
            )
        }
    )


def _build_modbus_type_schema(*, default: str = MODBUS_TYPE_TCP) -> vol.Schema:
    """Build the Modbus connection-type chooser.

    `default` is the current entry's type on reconfigure, so switching from
    a USB adapter to a network gateway (or back) is offered as an edit
    rather than forcing a remove-and-re-add for that kind of change.
    """
    return vol.Schema(
        {
            vol.Required(CONF_MODBUS_TYPE, default=default): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=MODBUS_TYPE_OPTIONS,
                    mode=selector.SelectSelectorMode.LIST,
                )
            )
        }
    )


def _build_unit_field(current: Mapping[str, Any] | None = None) -> dict:
    """Build the slave-address field shared by both Modbus connection types."""
    current = current or {}
    return {
        vol.Required(
            CONF_MODBUS_UNIT, default=current.get(CONF_MODBUS_UNIT, DEFAULT_MODBUS_UNIT)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=247, step=1, mode=selector.NumberSelectorMode.BOX
            )
        )
    }


def _build_modbus_tcp_schema(current: Mapping[str, Any] | None = None) -> vol.Schema:
    """Build the schema for an RS485-to-Ethernet gateway.

    `current` pre-fills from an existing entry's data on reconfigure;
    omitted (or a key missing from it) falls back to the same defaults
    used for a brand new entry.
    """
    current = current or {}
    host_field = (
        vol.Required(CONF_MODBUS_HOST, default=current[CONF_MODBUS_HOST])
        if CONF_MODBUS_HOST in current
        else vol.Required(CONF_MODBUS_HOST)
    )
    return vol.Schema(
        {
            host_field: str,
            vol.Required(
                CONF_MODBUS_PORT,
                default=current.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=65535, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            **_build_unit_field(current),
        }
    )


def _build_modbus_serial_schema(current: Mapping[str, Any] | None = None) -> vol.Schema:
    """Build the schema for a directly attached USB RS485 adapter.

    See _build_modbus_tcp_schema for what `current` is for.
    """
    current = current or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_MODBUS_DEVICE,
                default=current.get(CONF_MODBUS_DEVICE, "/dev/ttyUSB0"),
            ): str,
            vol.Required(
                CONF_MODBUS_BAUDRATE,
                # SelectSelector option values are strings; the entry stores
                # an int, so it must be coerced back for the default to match.
                default=str(current.get(CONF_MODBUS_BAUDRATE, DEFAULT_MODBUS_BAUDRATE)),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["9600", "19200", "38400", "57600", "115200"],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            **_build_unit_field(current),
        }
    )


def _build_em_schema(
    options: Mapping[str, Any], sn_options: list[str], current_sn: str
) -> vol.Schema:
    """Build the Energy Manager schema."""
    return vol.Schema(
        {
            vol.Required(
                CONF_EM_P1_ENTITY,
                default=options.get(CONF_EM_P1_ENTITY, ""),
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            # No defaults for the optional entities: a default is validated
            # when the field is left empty, and "" isn't an entity. The
            # options flow suggests their saved values instead.
            vol.Optional(CONF_EM_P1_EXPORT_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Optional(CONF_EM_EXTRA_PV_ENTITIES): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor", device_class="power", multiple=True
                )
            ),
            vol.Optional(CONF_EM_FORECAST_ENTITY): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Required(
                CONF_EM_INVERTER_SN, default=current_sn
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=sn_options,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_EM_BATTERY_OVERRIDE,
                default=options.get(CONF_EM_BATTERY_OVERRIDE, False),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_EM_BATTERY_CAPACITY,
                default=options.get(CONF_EM_BATTERY_CAPACITY, 2000),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1000,
                    max=50000,
                    step=100,
                    unit_of_measurement="Wh",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_EM_LOOP_INTERVAL,
                default=options.get(CONF_EM_LOOP_INTERVAL, 15),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=5,
                    max=60,
                    step=1,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_EM_DRY_RUN,
                default=options.get(CONF_EM_DRY_RUN, False),
            ): selector.BooleanSelector(),
        }
    )


class HyxiConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for HYXI Cloud."""

    VERSION = CONFIG_VERSION
    MINOR_VERSION = CONFIG_MINOR_VERSION

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return HyxiOptionsFlowHandler(config_entry)

    def __init__(self):
        """Initialize the flow."""
        self.reauth_entry = None
        self._modbus_type = MODBUS_TYPE_TCP
        # A new cloud entry's data, kept while the push step asks for its URL.
        self._cloud_data: dict = {}

    async def _validate_input(self, data, base_url: str = BASE_URL_DEFAULT):
        """Validate the user input allows us to connect."""
        session = async_get_clientsession(self.hass)

        client = HyxiApiClient(
            data[CONF_ACCESS_KEY],
            data[CONF_SECRET_KEY],
            base_url,
            session,
        )

        _LOGGER.debug("Validating HYXI credentials against %s", base_url)
        try:
            # Verify AK/SK before fetching devices.
            await client.ensure_token()
            if error := wrong_key_error(client.authorization_type):
                return error

            # Check if there are any devices/plants
            device_data = await client.get_all_device_data()
            if device_data is None:
                return "cannot_connect"

            if not device_data.get("data"):
                return "no_devices"
        except HyxiAuthError:
            return "invalid_auth"
        except (TimeoutError, ClientError) as e:
            _LOGGER.exception("Connection error during validation: %s", e)
            return "cannot_connect"
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception("Unexpected error during HYXI credential validation")
            return "unknown"

        return None

    async def _read_modbus_signature(
        self, unit, family: str, space: str, address: int, unit_id: int
    ) -> tuple[bool, int | None]:
        """Read one family signature, returning reachability and its value."""
        from modbus_connection import (
            GatewayPathUnavailableError,
            GatewayTargetError,
            ModbusExceptionError,
            ModbusProtocolError,
            ModbusTimeoutError,
        )

        read = (
            unit.read_input_registers
            if space == "input"
            else unit.read_holding_registers
        )
        try:
            result = await read(address, 1)
        except GatewayPathUnavailableError, GatewayTargetError:
            _LOGGER.debug(
                "Modbus probe: gateway for unit %s could not reach its target "
                "for %s register %s (family %s) -- treated as no answer, not "
                "proof a device is present",
                unit_id,
                space,
                address,
                family,
            )
            return False, None
        except ModbusExceptionError as err:
            _LOGGER.debug(
                "Modbus probe: unit %s rejected %s register %s (%s) for family "
                "%s -- device present, not this family",
                unit_id,
                space,
                address,
                type(err).__name__,
                family,
            )
            return True, None
        except ModbusProtocolError as err:
            # A reply that doesn't fit the request -- most often a zero-length
            # read result. Some inverters answer a register outside their map
            # this way instead of with an IllegalDataAddress exception (a HYX-H
            # hybrid does, for the HALO signature). It still means a device
            # replied, just not with this family's register.
            _LOGGER.debug(
                "Modbus probe: unit %s gave a malformed reply at %s register %s "
                "(%s) for family %s -- device present, not this family",
                unit_id,
                space,
                address,
                type(err).__name__,
                family,
            )
            return True, None
        except ModbusTimeoutError:
            _LOGGER.debug(
                "Modbus probe: no answer from unit %s at %s register %s (family %s)",
                unit_id,
                space,
                address,
                family,
            )
            return False, None

        return True, result[0]

    async def _detect_family_on_unit(
        self, unit, unit_id: int
    ) -> tuple[str | None, str]:
        """Confirm a device answers on `unit`, and guess its register map.

        Takes a ready unit -- from the probe's own short-lived connection
        (_probe_and_detect_modbus) or from Home Assistant's shared one
        (_probe_on_shared_bus) -- and does only the signature reads and the
        checks on what comes back.

        Returns (error, family). error is None on success; family is
        meaningless when error is set -- every error path still returns
        DEFAULT_MODBUS_FAMILY alongside it purely to keep the return type
        consistent, not because it's used for anything.

        A Modbus exception response still counts as the device being
        present -- it means something replied and simply does not carry
        that register. So does a malformed reply such as a zero-length
        read result (a HYX-H hybrid answers the HALO signature that way).
        The exception being a *gateway* target-failure
        (GatewayPathUnavailableError, GatewayTargetError) is the one case
        that doesn't count: that's the gateway saying it couldn't reach
        anything past itself, not a device rejecting this specific
        register, so it's treated the same as no answer at all. A real
        *value* at one of MODBUS_FAMILY_SIGNATURES is stronger evidence
        still: those two addresses were chosen because the HALO and
        hybrid documents' confirmed ranges don't overlap (hybrid tops out
        at 3121, HALO starts at 4000), so a value at either is direct
        evidence for that family, not just for "a device is here" --
        *if* the value itself is plausible. HALO's signature is a
        documented on/off flag, so a raw value outside 0-1 can't really
        be that field; it's some other device having *something* at that
        address, not HALO answering oddly, so it doesn't count as
        identifying evidence either (see HALO_SWITCH_SIGNATURE_MAX_RAW).
        The hybrid signature is a positive protocol version. Zero is treated
        as an unmapped/blank register rather than evidence of a hybrid
        inverter; this matters because HALO gateways commonly return zero at
        the hybrid-only address.

        HALO is checked first, and on switch_status rather than a BMS
        register: a HALO whose BMS is offline answers nothing in the BMS
        range while still answering the hybrid protocol-version register, so
        keying off the BMS -- or checking the hybrid signature first --
        mis-identifies it as a hybrid.

        Every signature is tried before giving up, rather than returning on
        the first exception, so a device that happens to reject its own
        family's earlier-tried signature but answer a later one is still
        identified correctly instead of falling through to a guess.

        A device that answers but confirms neither family is refused
        rather than defaulted to one of them -- these two signatures are
        the only thing standing between "definitely a HALO or hybrid
        inverter" and "some other Modbus device that happens to be on
        this bus", and guessing wrong here doesn't fail loudly: it
        creates an entry that reads (and writes) another device's
        registers under the wrong map, with nothing louder than a log
        line to say so.
        """
        reachable = False
        try:
            for family, space, address in MODBUS_FAMILY_SIGNATURES:
                signature_reachable, value = await self._read_modbus_signature(
                    unit, family, space, address, unit_id
                )
                reachable |= signature_reachable
                if value is None:
                    continue
                if (
                    family == MODBUS_FAMILY_HALO
                    and isinstance(value, int)
                    and not (0 <= value <= HALO_SWITCH_SIGNATURE_MAX_RAW)
                ):
                    # A value came back, but it can't be a real switch_status
                    # reading -- that field is a documented 0/1 on-off flag,
                    # so anything outside 0-1 isn't evidence of HALO, just
                    # evidence *something* answered (an unrelated device with
                    # something at this address, for instance). Unlike an
                    # exception response, this can't be trusted as identifying
                    # evidence, but it's still not nothing -- treated the same.
                    _LOGGER.debug(
                        "Modbus probe: unit %s returned an implausible "
                        "value %s for %s register %s (family %s, expected "
                        "0-%s as a switch_status reading) -- not treated as "
                        "identifying evidence",
                        unit_id,
                        value,
                        space,
                        address,
                        family,
                        HALO_SWITCH_SIGNATURE_MAX_RAW,
                    )
                    continue
                if (
                    family == MODBUS_FAMILY_HYBRID
                    and isinstance(value, int)
                    and (value < HYBRID_PROTOCOL_SIGNATURE_MIN_RAW)
                ):
                    _LOGGER.debug(
                        "Modbus probe: unit %s returned an implausible "
                        "value %s for %s register %s (family %s, expected "
                        "a positive protocol version) -- not treated as "
                        "identifying evidence",
                        unit_id,
                        value,
                        space,
                        address,
                        family,
                    )
                    continue
                _LOGGER.debug(
                    "Modbus probe: unit %s returned a value for %s register %s "
                    "-- detected as %s",
                    unit_id,
                    space,
                    address,
                    family,
                )
                return None, family

            if reachable:
                _LOGGER.warning(
                    "Modbus device on unit %s is reachable but answered no "
                    "known signature register with a value -- refusing to "
                    "guess which family it is",
                    unit_id,
                )
                return "unidentified_family", DEFAULT_MODBUS_FAMILY

            _LOGGER.debug(
                "Modbus probe: unit %s answered none of %d signature registers",
                unit_id,
                len(MODBUS_FAMILY_SIGNATURES),
            )
            return "no_device", DEFAULT_MODBUS_FAMILY
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception("Could not reach the Modbus device")
            return "cannot_connect", DEFAULT_MODBUS_FAMILY

    async def _probe_and_detect_modbus(
        self, params, unit_id: int
    ) -> tuple[str | None, str]:
        """Detect the family on a short-lived connection of the probe's own.

        Used for a fresh setup, and for a reconfigure that moves to a
        different bus. It needs DETECTION_TIMEOUT's shorter read wait and
        DETECTION_MESSAGE_SPACING's conservative pacing (see const.py),
        neither of which Home Assistant's shared connection exposes. A
        reconfigure that keeps a bus a coordinator is polling never reaches
        here while that connection is up -- _validate_modbus routes it
        through _probe_on_shared_bus instead, so no second master lands on
        a wire the coordinator is already driving.
        """
        try:
            from modbus_connection.tmodbus import ModbusConnection
        except ImportError:
            _LOGGER.error("modbus-connection is not installed")
            return "modbus_unavailable", DEFAULT_MODBUS_FAMILY

        connection = ModbusConnection(
            params, timeout=DETECTION_TIMEOUT, message_spacing=DETECTION_MESSAGE_SPACING
        )
        try:
            return await self._detect_family_on_unit(
                connection.for_unit(unit_id), unit_id
            )
        finally:
            await connection.close()

    async def _probe_on_shared_bus(
        self, params, unit_id: int, reconfigure_entry
    ) -> tuple[str | None, str] | None:
        """Detect the family on Home Assistant's shared connection to this bus.

        Returns (error, family) when detection ran on the shared connection,
        so no second master was put on a wire a coordinator is already
        driving. Returns None to defer to the standalone probe -- when this
        is not a reconfigure that keeps a bus a loaded entry is polling, or
        when the shared connection can't confirm a device is there at all
        (swapped device, changed gateway framer, silent link): there is then
        no healthy poll to protect, and the standalone probe's own
        connection and TCP framer sweep are the better tools.
        """
        if reconfigure_entry is None:
            return None

        from homeassistant.config_entries import ConfigEntryState

        if reconfigure_entry.state is not ConfigEntryState.LOADED:
            # No coordinator is actively polling anything -- whatever address
            # this reconfigure targets, the standalone probe is on its own
            # wire. A LOADED Modbus entry also means `modbus` is imported and
            # set up, so the import below cannot block the loop.
            return None

        from homeassistant.components.modbus import async_get_temporary_unit
        from homeassistant.exceptions import HomeAssistantError

        if modbus_params(reconfigure_entry.data).endpoint != params.endpoint:
            return None  # a different bus -- nothing to overlap with

        # Pacing is left exactly as it is: the connection already carries the
        # coordinator's per-slave gap (and any co-tenant's for its own
        # slave), and set_message_spacing has no read-back to restore from
        # afterwards. A probe that comes back too fast for the device -- a
        # HALO gap against a swapped-in hybrid, or an unpaced slave the
        # reconfigure just picked -- reads as no_device/cannot_connect and
        # falls through to the standalone probe, which paces itself.
        try:
            async with async_get_temporary_unit(self.hass, params, unit_id) as unit:
                if not unit.connected:
                    return None  # link down -- defer, see the docstring
                _LOGGER.debug(
                    "Modbus probe: detecting on the shared connection to "
                    "%s, unit %s (reconfigure keeps the bus)",
                    params.endpoint,
                    unit_id,
                )
                # Bound the reads: the shared connection's own timeout is
                # longer than DETECTION_TIMEOUT, so a device that goes silent
                # mid-reconfigure would otherwise hang the form.
                error, family = await asyncio.wait_for(
                    self._detect_family_on_unit(unit, unit_id),
                    timeout=len(MODBUS_FAMILY_SIGNATURES) * DETECTION_TIMEOUT,
                )
        except TimeoutError:
            error, family = "cannot_connect", DEFAULT_MODBUS_FAMILY
        except HomeAssistantError:
            # The bus is held under link settings that cannot share one
            # connection (a baud or framer change in this reconfigure). The
            # standalone probe opens its own at the new settings.
            return None

        if error in ("cannot_connect", "no_device"):
            return None  # device not answering here -- defer, see the docstring
        return error, family

    async def _tcp_reachable(self, host: str, port: int) -> bool:
        """A bare TCP connect, no Modbus involved -- just "is anything there".

        Exists to fail fast on a host that's simply unreachable (wrong IP,
        gateway powered off, wrong VLAN) before paying for a full framer
        probe. See DETECTION_CONNECT_TIMEOUT's definition for why this
        can't be folded into _probe_and_detect_modbus_tcp's own timeout.
        """
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=DETECTION_CONNECT_TIMEOUT
            )
        # TimeoutError (asyncio.wait_for's own) is already an OSError subclass.
        except OSError as err:
            _LOGGER.debug(
                "Modbus TCP reachability check failed for %s:%s: %s", host, port, err
            )
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass  # already gone; nothing left to clean up
        return True

    async def _probe_and_detect_modbus_tcp(
        self, host: str, port: int, unit_id: int
    ) -> tuple[str | None, str, str]:
        """Probe a TCP gateway, trying every wire framing it might speak.

        Returns (error, family, framer). error is None on success; framer
        is meaningless when error is set.

        Nothing in the setup form distinguishes a gateway that tunnels raw
        RTU frames over a plain TCP socket from one that speaks native
        Modbus-TCP/MBAP framing and translates to RTU on the wire itself
        (see MODBUS_TCP_FRAMERS's definition for concrete examples). A
        wrong framer is a hard framing mismatch, not a real exchange with
        the device -- every read behaves as if it weren't there at all (a
        timeout) or as a transport-level failure, exactly the signals
        _probe_and_detect_modbus already reports as "no_device" or
        "cannot_connect", so retrying under the next framer on either one
        is what actually distinguishes "wrong framer" from "no device at
        this address". "unidentified_family" is deliberately excluded
        from that retry: it requires a well-formed Modbus exception
        response, which only a *correctly* framed exchange can produce --
        retrying it under the other framer would not change the outcome.

        The dependency is checked before the bare TCP reachability check,
        not after -- a missing install must be reported as
        "modbus_unavailable" even when the configured host also happens to
        be unreachable, not masked behind "cannot_connect" (and the real
        socket attempt that implies) for a problem that has nothing to do
        with the network.
        """
        try:
            import modbus_connection.tmodbus  # noqa: F401  # pylint: disable=unused-import
        except ImportError:
            return "modbus_unavailable", DEFAULT_MODBUS_FAMILY, MODBUS_TCP_FRAMERS[-1]

        if not await self._tcp_reachable(host, port):
            # A dedicated key, not "cannot_connect" -- that string is
            # worded for the cloud path ("Failed to connect to HYXI
            # servers"), shared across every locale, and wrong for a local
            # gateway. See PR #675 review discussion.
            return "gateway_unreachable", DEFAULT_MODBUS_FAMILY, MODBUS_TCP_FRAMERS[-1]

        error, family = None, DEFAULT_MODBUS_FAMILY
        for framer in MODBUS_TCP_FRAMERS:
            params = modbus_params(
                {CONF_MODBUS_HOST: host, CONF_MODBUS_PORT: port}, framer=framer
            )
            error, family = await self._probe_and_detect_modbus(params, unit_id)
            if error not in ("cannot_connect", "no_device"):
                return error, family, framer
        return error, family, MODBUS_TCP_FRAMERS[-1]

    async def _validate_modbus(
        self, user_input, *, reconfigure_entry=None
    ) -> tuple[str | None, dict]:
        """Validate a Modbus connection and return (error, entry data).

        `reconfigure_entry` is the entry a reconfigure flow is editing (None
        for a fresh setup). The unique ID is connection-address-derived here
        (unlike the cloud path's account-key one), so editing an entry back
        to its own current address must not read as "already configured"
        against itself -- only a collision with a genuinely different entry
        should abort.
        """
        unit_id = int(user_input[CONF_MODBUS_UNIT])
        _LOGGER.debug(
            "Config flow: validating %s Modbus connection, unit %s",
            self._modbus_type,
            unit_id,
        )
        # A plain local, not a repeated self._modbus_type comparison --
        # both branches below are separated by an await, and narrowing an
        # attribute read across one isn't something mypy can be relied on
        # to carry over.
        is_serial = self._modbus_type == MODBUS_TYPE_SERIAL
        if is_serial:
            device = user_input[CONF_MODBUS_DEVICE]
            baudrate = int(user_input[CONF_MODBUS_BAUDRATE])
            params = modbus_params({**user_input, CONF_MODBUS_TYPE: MODBUS_TYPE_SERIAL})
            unique_id = f"{device}:{unit_id}"
            title = f"HYXI Modbus ({device})"
            data = {
                CONF_MODBUS_DEVICE: device,
                CONF_MODBUS_BAUDRATE: baudrate,
            }
        else:
            host = user_input[CONF_MODBUS_HOST]
            port = int(user_input[CONF_MODBUS_PORT])
            unique_id = f"{host}:{port}:{unit_id}"
            title = f"HYXI Modbus ({host})"
            # The framer is detected, never asked. Carry the coordinator's
            # proven one forward for a reconfigure -- the shared-bus probe
            # binds `params` to its existing connection, and it is the value
            # kept when that probe is used. The standalone probe sweeps
            # framers and overwrites data[CONF_MODBUS_FRAMER] below.
            framer = (
                reconfigure_entry.data.get(CONF_MODBUS_FRAMER, DEFAULT_MODBUS_FRAMER)
                if reconfigure_entry
                else DEFAULT_MODBUS_FRAMER
            )
            data = {
                CONF_MODBUS_HOST: host,
                CONF_MODBUS_PORT: port,
                CONF_MODBUS_FRAMER: framer,
            }
            params = modbus_params(
                {
                    **user_input,
                    CONF_MODBUS_TYPE: MODBUS_TYPE_TCP,
                    CONF_MODBUS_FRAMER: framer,
                }
            )

        reconfiguring_entry_id = (
            reconfigure_entry.entry_id if reconfigure_entry else None
        )
        await self.async_set_unique_id(unique_id, raise_on_progress=False)
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(
            self.handler, unique_id
        )
        if existing and existing.entry_id != reconfiguring_entry_id:
            # Definitely a different entry at this address -- raises AbortFlow,
            # same as the plain _abort_if_unique_id_configured() call this
            # replaces. Only reached when it will actually raise, so a
            # reconfigure that leaves the address unchanged never aborts
            # against its own entry.
            self._abort_if_unique_id_configured()

        shared = await self._probe_on_shared_bus(params, unit_id, reconfigure_entry)
        if shared is not None:
            # data[CONF_MODBUS_FRAMER] is already the carried-forward framer.
            error, family = shared
        elif is_serial:
            error, family = await self._probe_and_detect_modbus(params, unit_id)
        else:
            error, family, framer = await self._probe_and_detect_modbus_tcp(
                host, port, unit_id
            )
            data[CONF_MODBUS_FRAMER] = framer

        return error, {
            **data,
            CONF_TRANSPORT: TRANSPORT_MODBUS,
            CONF_MODBUS_TYPE: self._modbus_type,
            CONF_MODBUS_UNIT: unit_id,
            CONF_MODBUS_FAMILY: family,
            "_title": title,
        }

    async def async_step_user(self, user_input=None):
        """Choose between the cloud API and a local Modbus link."""
        _LOGGER.debug(
            "Config flow: entering step_user (input provided=%s)",
            user_input is not None,
        )
        if user_input is not None:
            if user_input[CONF_TRANSPORT] == TRANSPORT_MODBUS:
                return await self.async_step_modbus()
            return await self.async_step_cloud()

        return self.async_show_form(
            step_id="user", data_schema=_build_transport_schema()
        )

    async def async_step_modbus(self, user_input=None):
        """Choose how the RS485 bus is attached."""
        _LOGGER.debug(
            "Config flow: entering step_modbus (input provided=%s)",
            user_input is not None,
        )
        if user_input is not None:
            self._modbus_type = user_input[CONF_MODBUS_TYPE]
            if self._modbus_type == MODBUS_TYPE_SERIAL:
                return await self.async_step_modbus_serial()
            return await self.async_step_modbus_tcp()

        return self.async_show_form(
            step_id="modbus", data_schema=_build_modbus_type_schema()
        )

    async def _async_modbus_connection_step(self, step_id, schema, user_input):
        """Validate a Modbus connection type step.

        Shared by both fresh setup and reconfigure -- the two differ only in
        what happens on success, so that is the only thing branched here.
        Reconfigure is detected from the flow's own source rather than a
        separate parameter, since HA already tracks that distinction and a
        second signal saying the same thing would just be a way for the two
        to quietly disagree later.
        """
        # self.context.get("source") rather than the real ConfigFlow's
        # .source property they are equivalent (that property is exactly
        # this) -- direct access matches how this file already reads
        # self.context["entry_id"] in async_step_reauth.
        reconfiguring = self.context.get("source") == config_entries.SOURCE_RECONFIGURE
        reconfigure_entry = self._get_reconfigure_entry() if reconfiguring else None

        errors = {}
        if user_input is not None:
            error, data = await self._validate_modbus(
                user_input, reconfigure_entry=reconfigure_entry
            )
            if not error:
                title = data.pop("_title")
                if reconfigure_entry is not None:
                    # _validate_modbus already set self.unique_id (via
                    # async_set_unique_id) to whatever the new address
                    # computes to -- passed through explicitly here, or
                    # the entry keeps its pre-edit unique_id forever: the
                    # old address stays reserved, and the new one was
                    # only ever checked for collisions, never actually
                    # persisted as this entry's identity.
                    kept = {
                        key: reconfigure_entry.data[key]
                        for key in DATA_HALO_SLEEP_KEYS
                        if key in reconfigure_entry.data
                    }
                    return self.async_update_reload_and_abort(
                        reconfigure_entry,
                        title=title,
                        data={**kept, **data},
                        unique_id=self.unique_id,
                    )
                return self.async_create_entry(
                    title=title, data=data, options=default_entry_options(modbus=True)
                )
            errors["base"] = error

        return self.async_show_form(step_id=step_id, data_schema=schema, errors=errors)

    async def async_step_modbus_tcp(self, user_input=None):
        """Configure an RS485-to-Ethernet gateway."""
        return await self._async_modbus_connection_step(
            "modbus_tcp", _build_modbus_tcp_schema(), user_input
        )

    async def async_step_modbus_serial(self, user_input=None):
        """Configure a directly attached USB RS485 adapter."""
        return await self._async_modbus_connection_step(
            "modbus_serial", _build_modbus_serial_schema(), user_input
        )

    async def async_step_reconfigure(self, user_input=None):
        """Change an existing Modbus entry's connection details.

        Scoped to connection details only -- host/port, device/baud, and the
        slave address -- not the transport itself. A cloud entry's unique ID
        is an account key; a Modbus entry's is a connection address. Those
        are different enough kinds of identity that "reconfigure into a
        different transport" would really be a different entry, not an edit
        of this one, so this step only ever runs for entries that were
        already Modbus.

        Re-runs the same probe-and-detect used at setup, on purpose: if the
        device at the new address is a different family than the one
        stored, that gets caught and corrected here rather than left wrong
        until someone notices the sensors look off.
        """
        entry = self._get_reconfigure_entry()
        self._modbus_type = entry.data.get(CONF_MODBUS_TYPE, MODBUS_TYPE_TCP)

        if user_input is not None:
            self._modbus_type = user_input[CONF_MODBUS_TYPE]
            if self._modbus_type == MODBUS_TYPE_SERIAL:
                return await self.async_step_reconfigure_serial()
            return await self.async_step_reconfigure_tcp()

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_build_modbus_type_schema(default=self._modbus_type),
        )

    async def async_step_reconfigure_tcp(self, user_input=None):
        """Edit an RS485-to-Ethernet gateway's connection details."""
        entry = self._get_reconfigure_entry()
        return await self._async_modbus_connection_step(
            "reconfigure_tcp", _build_modbus_tcp_schema(entry.data), user_input
        )

    async def async_step_reconfigure_serial(self, user_input=None):
        """Edit a USB RS485 adapter's connection details."""
        entry = self._get_reconfigure_entry()
        return await self._async_modbus_connection_step(
            "reconfigure_serial", _build_modbus_serial_schema(entry.data), user_input
        )

    async def async_step_cloud(self, user_input=None):
        """Handle credentials for the HYXI Cloud API."""
        _LOGGER.debug(
            "Config flow: entering step_cloud (input provided=%s)",
            user_input is not None,
        )
        errors = {}
        default_region = default_region_for_country(self.hass.config.country)

        if user_input is not None:
            # Prevent duplicate entries by using the Access Key as a Unique ID
            await self.async_set_unique_id(user_input[CONF_ACCESS_KEY])
            self._abort_if_unique_id_configured()

            credentials = dict(user_input)
            enable_push = credentials.pop(CONF_ENABLE_PUSH, False)
            base_url = resolve_base_url(credentials.get(CONF_REGION))
            error = await self._validate_input(credentials, base_url)
            if not error:
                data = {
                    **credentials,
                    "base_url": base_url,
                    CONF_TRANSPORT: TRANSPORT_CLOUD,
                }
                if enable_push:
                    self._cloud_data = data
                    return await self.async_step_cloud_push()
                return self.async_create_entry(
                    title="HYXI Cloud",
                    data=data,
                    options=default_entry_options(modbus=False),
                )

            errors["base"] = error

        return self.async_show_form(
            step_id="cloud",
            data_schema=_build_user_schema(default_region, include_push=True),
            errors=errors,
            description_placeholders={"link": BASE_URL_DEFAULT},
        )

    async def async_step_cloud_push(self, user_input=None):
        """Ask where HYXI's cloud should send push data, for a new entry
        with push turned on: Home Assistant Cloud or Home Assistant's
        external HTTPS URL when left empty, otherwise a custom HTTPS URL."""
        errors = {}
        if user_input is not None:
            push_url = (user_input.get(CONF_PUSH_URL) or "").strip()
            if _push_callback_reachable(self.hass, push_url):
                # Another flow for these keys may have finished meanwhile.
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="HYXI Cloud",
                    data=self._cloud_data,
                    options={
                        **default_entry_options(modbus=False),
                        CONF_ENABLE_PUSH: True,
                        **({CONF_PUSH_URL: push_url} if push_url else {}),
                    },
                )
            errors["base"] = "no_public_url"

        return self.async_show_form(
            step_id="cloud_push",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Optional(CONF_PUSH_URL): selector.TextSelector()}),
                user_input or {},
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data):
        """Trigger reauth flow when authentication fails."""
        _LOGGER.debug(
            "Config flow: entering step_reauth for entry %s",
            self.context.get("entry_id"),
        )
        self.reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Handle reauth confirmation.

        Also lets the user correct the server region -- useful if it was
        picked wrong at install time, or the account was migrated to a
        different HYXI regional server. Defaults to the entry's current
        region so most users can just re-enter credentials unchanged.
        """
        _LOGGER.debug(
            "Config flow: entering step_reauth_confirm (input provided=%s)",
            user_input is not None,
        )
        errors = {}
        entry = self.reauth_entry
        default_region = (
            (
                entry.data.get(CONF_REGION)
                or region_for_base_url(entry.data.get("base_url"))
            )
            if entry is not None
            else DEFAULT_REGION
        )

        if user_input is not None:
            if entry is None:
                raise ValueError("reauth_entry is not set")
            base_url = resolve_base_url(user_input.get(CONF_REGION))
            error = await self._validate_input(user_input, base_url)
            if not error:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, **user_input, "base_url": base_url}
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_build_user_schema(default_region),
            errors=errors,
            description_placeholders={"link": BASE_URL_DEFAULT},
        )


class HyxiOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Handle HYXI optional settings (The Slider)."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry
        self._options: dict = {}

    async def async_step_init(self, user_input=None):
        """Manage the options form."""
        if user_input is not None:
            return await self._process_options_input(user_input)

        return self._show_options_form()

    async def _process_options_input(self, user_input: dict):
        """Apply the submitted options form to self._options.

        Reloads this step to reveal newly-relevant fields when the user just
        turned on battery control or push, hands off to the Energy Manager
        step when EM is enabled, or otherwise persists the finished options.
        """
        # Preserve all existing options, update with new values
        self._options = (
            dict(self._options) if self._options else dict(self._config_entry.options)
        )
        self._options["update_interval"] = user_input.get(
            "update_interval", user_input.get("update_interval_modbus")
        )
        self._options[CONF_BACK_DISCOVERY] = user_input.get(CONF_BACK_DISCOVERY, False)

        was_battery_control_enabled = self._options.get("enable_battery_control", False)
        was_push_enabled = self._options.get(CONF_ENABLE_PUSH, False)

        if "enable_battery_control" in user_input:
            self._options["enable_battery_control"] = user_input[
                "enable_battery_control"
            ]

        self._apply_parallel_units_input(user_input)
        self._apply_push_input(user_input)

        enable_em = self._options.get(CONF_EM_ENABLED, False)
        if "enable_energy_manager" in user_input:
            enable_em = user_input["enable_energy_manager"]

        # EM requires battery control — auto-enable if user turned on EM
        if enable_em and not self._options.get("enable_battery_control"):
            self._options["enable_battery_control"] = True

        # If user just enabled battery_control, but enable_energy_manager wasn't in user_input,
        # reload the step to reveal it (only if a control-capable device exists).
        if (
            self._has_control_capable_device()
            and self._options.get("enable_battery_control", False)
            and not was_battery_control_enabled
            and "enable_energy_manager" not in user_input
        ):
            return await self.async_step_init()

        # If user just enabled push, reload step to reveal rate/url input fields
        if (
            self._options.get(CONF_ENABLE_PUSH, False)
            and not was_push_enabled
            and CONF_PUSH_RATE not in user_input
        ):
            return await self.async_step_init()

        if (
            self._options.get(CONF_ENABLE_PUSH, False)
            and CONF_PUSH_RATE in user_input
            and not _push_callback_reachable(
                self.hass, self._options.get(CONF_PUSH_URL) or ""
            )
        ):
            return self._show_options_form(errors={"base": "no_public_url"})

        if enable_em:
            self._options[CONF_EM_ENABLED] = True
            return await self.async_step_energy_manager()

        self._drop_stale_em_and_push_keys()
        return self.async_create_entry(title="", data=self._options)

    def _apply_parallel_units_input(self, user_input: dict) -> None:
        """Keep the number of units only when there is more than one."""
        if CONF_PARALLEL_UNITS not in user_input:
            return
        if (units := round(user_input[CONF_PARALLEL_UNITS])) > 1:
            self._options[CONF_PARALLEL_UNITS] = units
        else:
            self._options.pop(CONF_PARALLEL_UNITS, None)

    def _apply_push_input(self, user_input: dict) -> None:
        """Copy the submitted push settings into self._options."""
        if CONF_ENABLE_PUSH in user_input:
            self._options[CONF_ENABLE_PUSH] = user_input[CONF_ENABLE_PUSH]
        if CONF_PUSH_RATE in user_input:
            # SelectSelector always returns strings; coerce back to int for SDK
            self._options[CONF_PUSH_RATE] = int(user_input[CONF_PUSH_RATE])
        if CONF_PUSH_URL in user_input:
            self._options[CONF_PUSH_URL] = (user_input[CONF_PUSH_URL] or "").strip()

    def _drop_stale_em_and_push_keys(self) -> None:
        """Remove EM keys (EM is disabled), and push keys too if push ended
        up disabled by this submission.
        """
        for key in EM_OPTION_KEYS:
            self._options.pop(key, None)

        # Push disabled — remove push keys if they were previously set
        if not self._options.get(CONF_ENABLE_PUSH, False):
            self._options.pop(CONF_PUSH_RATE, None)
            self._options.pop(CONF_PUSH_URL, None)

    def _show_options_form(self, errors: dict[str, str] | None = None):
        """Build and show the options form, pre-filled with current values."""
        # Pull current values or defaults
        options = self._options if self._options else self._config_entry.options
        is_modbus = is_modbus_entry(self._config_entry)
        # Modbus and cloud both store this as "update_interval", but a
        # rate-limited cloud API and a wire mean very different numbers
        # (minutes vs seconds -- see modbus_coordinator.py), so each
        # transport gets its own schema key with a label that says which,
        # rather than one field whose unit silently depends on transport.
        interval_key = "update_interval_modbus" if is_modbus else "update_interval"
        current_interval = options.get(
            "update_interval",
            DEFAULT_MODBUS_INTERVAL if is_modbus else DEFAULT_CLOUD_INTERVAL,
        )
        em_enabled = options.get(CONF_EM_ENABLED, False)
        has_control_capable = self._has_control_capable_device()
        device_control_offered = bool(
            self._get_sns_where(
                lambda device_type: offers_device_control(
                    self._config_entry, device_type
                )
            )
        )

        # Annotated explicitly -- without it, mypy narrows both the key and
        # value types to this first entry (Required, All) and rejects the
        # Optional keys and selector values added conditionally below.
        schema_dict: dict[vol.Marker, Any] = {
            # Slider for Interval
            vol.Required(interval_key, default=current_interval): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=60)
            ),
        }

        # Alarm-based discovery and real-time push are both cloud services:
        # discovery walks the account's alarm records, and push is a webhook
        # subscription registered with HYXI's servers. A point-to-point RS485
        # link has neither, so a Modbus entry never shows them.
        if not is_modbus_entry(self._config_entry):
            schema_dict[
                vol.Optional(
                    CONF_BACK_DISCOVERY,
                    default=options.get(CONF_BACK_DISCOVERY, False),
                )
            ] = selector.BooleanSelector()
            schema_dict[
                vol.Optional(
                    CONF_ENABLE_PUSH,
                    default=options.get(CONF_ENABLE_PUSH, False),
                )
            ] = selector.BooleanSelector()

        # If push is enabled, show the rate and url inputs
        if options.get(CONF_ENABLE_PUSH, False):
            schema_dict[
                vol.Required(
                    CONF_PUSH_RATE,
                    # default must be str to match SelectSelector string option values
                    default=str(options.get(CONF_PUSH_RATE, DEFAULT_PUSH_RATE)),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=PUSH_RATE_OPTIONS,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            schema_dict[
                vol.Optional(
                    CONF_PUSH_URL,
                    default=options.get(CONF_PUSH_URL, ""),
                )
            ] = selector.TextSelector()

        # Only HALOs have a parallel mode.
        is_halo = (
            self._config_entry.data.get(CONF_MODBUS_FAMILY, DEFAULT_MODBUS_FAMILY)
            == MODBUS_FAMILY_HALO
        )
        if is_modbus and is_halo and device_control_offered:
            schema_dict[
                vol.Optional(
                    CONF_PARALLEL_UNITS,
                    default=options.get(CONF_PARALLEL_UNITS, 1),
                )
            ] = selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=8, step=1, mode=selector.NumberSelectorMode.BOX
                )
            )

        if device_control_offered:
            battery_control_on = options.get("enable_battery_control", False)
            schema_dict[
                vol.Optional(
                    "enable_battery_control",
                    default=battery_control_on,
                )
            ] = selector.BooleanSelector()
            # EM drives a controllable battery, so its toggle shows only
            # with one.
            if battery_control_on and has_control_capable:
                schema_dict[
                    vol.Optional("enable_energy_manager", default=em_enabled)
                ] = selector.BooleanSelector()

        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(schema_dict), errors=errors
        )

    def _save_energy_manager_input(self, user_input: dict) -> None:
        """Save the energy manager user input."""
        self._options[CONF_EM_P1_ENTITY] = user_input[CONF_EM_P1_ENTITY]
        self._options[CONF_EM_INVERTER_SN] = user_input[CONF_EM_INVERTER_SN]
        # A cleared optional entity field is left out of user_input.
        for key in (
            CONF_EM_P1_EXPORT_ENTITY,
            CONF_EM_EXTRA_PV_ENTITIES,
            CONF_EM_FORECAST_ENTITY,
        ):
            if user_input.get(key):
                self._options[key] = user_input[key]
            else:
                self._options.pop(key, None)
        self._options[CONF_EM_BATTERY_OVERRIDE] = user_input.get(
            CONF_EM_BATTERY_OVERRIDE, False
        )
        if user_input.get(CONF_EM_BATTERY_OVERRIDE):
            self._options[CONF_EM_BATTERY_CAPACITY] = user_input.get(
                CONF_EM_BATTERY_CAPACITY, 2000
            )
        else:
            self._options.pop(CONF_EM_BATTERY_CAPACITY, None)
        self._options[CONF_EM_LOOP_INTERVAL] = user_input.get(CONF_EM_LOOP_INTERVAL, 15)
        self._options[CONF_EM_DRY_RUN] = user_input.get(CONF_EM_DRY_RUN, False)

    async def async_step_energy_manager(self, user_input=None):
        """Configure the Energy Manager -- P1 entity, forecast, inverter SN."""
        _LOGGER.debug(
            "Config flow: entering step_energy_manager (input provided=%s)",
            user_input is not None,
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._meter_sensor_errors(user_input)
            if not errors:
                self._save_energy_manager_input(user_input)
                return self.async_create_entry(title="", data=self._options)

        # Build inverter SN options from coordinator data. EM drives the
        # battery through the same set_mode_* surface the manual mode buttons
        # use, so every control-capable device (including a HALO over local
        # Modbus) can run it.
        sn_options = self._get_control_capable_sns()
        current_sn = self._config_entry.options.get(CONF_EM_INVERTER_SN, "")
        if not current_sn and len(sn_options) == 1:
            current_sn = sn_options[0]

        schema = self.add_suggested_values_to_schema(
            _build_em_schema(self._config_entry.options, sn_options, current_sn),
            # A refused form keeps what was entered.
            self._config_entry.options if user_input is None else user_input,
        )

        return self.async_show_form(
            step_id="energy_manager", data_schema=schema, errors=errors
        )

    def _meter_sensor_errors(self, user_input: dict) -> dict[str, str]:
        """An error for each meter sensor that reports something other than
        power, whose readings would be taken as W. A sensor without a unit is
        accepted."""
        errors = {}
        for key in (CONF_EM_P1_ENTITY, CONF_EM_P1_EXPORT_ENTITY):
            state = self.hass.states.get(user_input.get(key) or "")
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else None
            if unit and unit not in PowerConverter.VALID_UNITS:
                errors[key] = "not_a_power_sensor"
        return errors

    def _get_sns_where(self, matches: Callable[[str], bool]) -> list[str]:
        """Get serial numbers of coordinator devices whose normalized type
        `matches`."""
        if self._config_entry.state is not config_entries.ConfigEntryState.LOADED:
            return []
        coordinator = self._config_entry.runtime_data
        if not coordinator.data:
            return []
        return [
            sn
            for sn, dev_data in coordinator.data.items()
            if matches(device_type_of(dev_data))
        ]

    def _get_control_capable_sns(self) -> list[str]:
        """Serial numbers of devices whose battery this entry can control
        (see is_control_capable_device_type in const.py).

        This is also the set the Energy Manager can drive -- EM writes go
        through the same ``set_mode_*`` surface as the manual mode buttons.
        """
        return self._get_sns_where(
            lambda device_type: is_control_capable_device_type(
                self._config_entry, device_type
            )
        )

    def _has_control_capable_device(self) -> bool:
        """Check if any control-capable device exists (see _get_control_capable_sns)."""
        return len(self._get_control_capable_sns()) > 0
