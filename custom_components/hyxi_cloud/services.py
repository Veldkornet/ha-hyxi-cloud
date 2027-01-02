"""The integration's hyxi_cloud.* services."""

import logging

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID, ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    DOMAIN,
    ENERGY_STORAGE_DEVICE_TYPES,
    device_type_of,
    is_battery_control_enabled,
    is_control_capable_device_type,
    is_modbus_entry,
    mask_sn,
    mask_subscription_code,
)
from .control import energy_manager_manages
from .coordinator import HyxiDataUpdateCoordinator
from .subscriptions import (
    SubscriptionError,
    _hyxi_holds,
    async_cancel_subscription,
    async_refresh_subscriptions,
)

_LOGGER = logging.getLogger(__name__)


def setup_services(hass: HomeAssistant) -> None:
    """Set up custom services for HYXI Cloud."""

    async def async_handle_cancel_subscription(call) -> None:
        """Handle the cancel_subscription service call."""
        subscribe_code = call.data["subscribe_code"]
        coordinator = _cancel_subscription_coordinator(
            hass, subscribe_code, call.data.get("config_entry_id")
        )
        _LOGGER.info(
            "Manually cancelling HYXI subscription: %s",
            mask_subscription_code(subscribe_code),
        )
        try:
            await async_cancel_subscription(coordinator.client, subscribe_code)
        except Exception as err:
            # HYXI's rejection needs no traceback; anything else does.
            _LOGGER.error(
                "Error manual cancelling HYXI subscription %s: %s",
                mask_subscription_code(subscribe_code),
                err,
                exc_info=not isinstance(err, SubscriptionError),
            )
            raise HomeAssistantError(f"Failed to cancel subscription: {err}") from err
        await _async_refresh_subscriptions_for(hass, coordinator)

    async_register_admin_service(
        hass,
        DOMAIN,
        "cancel_subscription",
        async_handle_cancel_subscription,
        schema=vol.Schema(
            {
                vol.Required("subscribe_code"): vol.All(
                    cv.string, str.strip, vol.Length(min=1)
                ),
                vol.Optional("config_entry_id"): cv.string,
            }
        ),
    )

    _register_set_battery_mode_service(hass)
    _register_get_tou_schedule_service(hass)


def _cancel_subscription_coordinator(
    hass: HomeAssistant, subscribe_code: str, entry_id: str | None
) -> HyxiDataUpdateCoordinator:
    """The cloud entry to cancel a subscription with: the one named, else
    the one whose HYXI subscription list holds the code, else the only one."""
    loaded = _loaded_coordinators(hass)
    cloud = {
        loaded_id: coord
        for loaded_id, coord in loaded.items()
        if not is_modbus_entry(coord.entry)
    }
    if entry_id:
        if entry_id in cloud:
            return cloud[entry_id]
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_is_modbus"
            if entry_id in loaded
            else "entry_not_loaded",
        )
    if not cloud:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_cloud_entry"
        )
    if holding := next(
        (coord for coord in cloud.values() if _hyxi_holds(coord, subscribe_code)),
        None,
    ):
        return holding
    if len(cloud) == 1:
        return next(iter(cloud.values()))
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="entry_unknown_for_code"
    )


_BATTERY_MODES = ("idle", "charge", "discharge", "self_consume")

# The devices and entities an action is pointed at.
_TARGET_FIELDS = {
    vol.Optional(ATTR_DEVICE_ID, default=list): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional(ATTR_ENTITY_ID, default=list): vol.All(cv.ensure_list, [cv.string]),
}


def _register_set_battery_mode_service(hass: HomeAssistant) -> None:
    """Register hyxi_cloud.set_battery_mode."""
    hass.services.async_register(
        DOMAIN,
        "set_battery_mode",
        _async_handle_set_battery_mode,
        schema=vol.Schema(
            {
                **_TARGET_FIELDS,
                vol.Required("mode"): vol.In(_BATTERY_MODES),
                vol.Optional("power"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=20000)
                ),
                vol.Optional("force", default=False): cv.boolean,
            }
        ),
    )


async def _async_handle_set_battery_mode(call) -> None:
    """Send a battery mode command to every inverter the call targets."""
    from .control import async_send_battery_mode, preflight_battery_mode

    hass = call.hass
    mode = call.data["mode"]
    power = call.data.get("power")
    force = call.data["force"]

    targets = _resolve_inverter_targets(
        hass,
        set(call.data[ATTR_DEVICE_ID]),
        set(call.data[ATTR_ENTITY_ID]),
    )
    if not targets:
        raise ServiceValidationError(
            "No HYXI inverter matched the target -- point the action at the "
            "inverter device (or one of its entities)."
        )

    # Validate every matched inverter before touching any, so a rejected
    # second one doesn't leave the first already switched.
    for entry, coordinator, sn in targets:
        device_type = device_type_of(coordinator.data[sn])
        if not is_control_capable_device_type(entry, device_type):
            raise ServiceValidationError(
                f"{mask_sn(sn)} on {entry.title} can't be switched between "
                "battery modes over the HYXI Cloud; use a local Modbus entry."
                if device_type in ENERGY_STORAGE_DEVICE_TYPES
                and not is_modbus_entry(entry)
                else f"{mask_sn(sn)} on {entry.title} has no battery to switch "
                "between modes."
            )
        if not is_battery_control_enabled(entry):
            raise ServiceValidationError(
                f"Device Control is not enabled for {entry.title}. Turn on "
                "'Device Control & Protection' in the integration options first."
            )
        if not force and energy_manager_manages(coordinator, sn):
            raise ServiceValidationError(
                f"The Energy Manager is managing {mask_sn(sn)}. Turn it off, or "
                "pass force: true to override it for this one command."
            )
        preflight_battery_mode(coordinator, sn, mode)

    for _entry, coordinator, sn in targets:
        await async_send_battery_mode(hass, coordinator, sn, mode, power=power)


def _register_get_tou_schedule_service(hass: HomeAssistant) -> None:
    """Register hyxi_cloud.get_tou_schedule."""
    hass.services.async_register(
        DOMAIN,
        "get_tou_schedule",
        _async_handle_get_tou_schedule,
        schema=vol.Schema(_TARGET_FIELDS),
        supports_response=SupportsResponse.ONLY,
    )


async def _async_handle_get_tou_schedule(call) -> dict:
    """Read the time-of-use schedules stored on one HALO."""
    # Imported here so that a cloud-only setup never loads the Modbus stack.
    from modbus_connection import ModbusError

    from .modbus.client import HyxiModbusClient

    targets = _resolve_inverter_targets(
        call.hass,
        set(call.data[ATTR_DEVICE_ID]),
        set(call.data[ATTR_ENTITY_ID]),
    )
    if len(targets) != 1 or not isinstance(
        client := targets[0][1].client, HyxiModbusClient
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="tou_needs_one_halo"
        )
    try:
        schedules = await client.read_tou_schedules()
    except (ModbusError, OSError, ValueError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="tou_read_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    return {"schedules": schedules}


def _resolve_inverter_targets(
    hass: HomeAssistant, device_ids: set[str], entity_ids: set[str]
) -> list[tuple[ConfigEntry, HyxiDataUpdateCoordinator, str]]:
    """Resolve an action's target to (entry, coordinator, serial) rows.

    Accepts device ids and entity ids (each entity contributes its device);
    a device maps to a HYXI inverter through its ``(DOMAIN, serial)``
    identifier and the coordinator that is currently polling that serial.
    """
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    all_device_ids = set(device_ids)
    for entity_id in entity_ids:
        if (entity := ent_reg.async_get(entity_id)) is not None and entity.device_id:
            all_device_ids.add(entity.device_id)

    coordinators = _loaded_coordinators(hass)
    rows = []
    for device_id in all_device_ids:
        device = dev_reg.async_get(device_id, include_composite_devices=False)
        composite = device is None
        if composite:
            device = dev_reg.async_get(device_id)
        if row := _inverter_row(device, coordinators, composite):
            rows.append(row)
    return rows


def _inverter_row(
    device, coordinators: dict, composite: bool = False
) -> tuple[ConfigEntry, HyxiDataUpdateCoordinator, str] | None:
    """Map one device to (entry, coordinator, serial), or None if it is not
    a HYXI inverter this integration is currently polling.

    A device belongs to one config entry. The exception is the composite
    device Home Assistant restores for a device ID saved before devices were
    split per entry; it spans the former entries, and the one that can
    control the battery is preferred.
    """
    if device is None:
        return None
    serial = next(
        (ident[1] for ident in device.identifiers if ident[0] == DOMAIN), None
    )
    if serial is None:
        return None
    entry_ids = device.config_entries if composite else (device.config_entry_id,)
    rows = [
        (coordinator.entry, coordinator, serial)
        for entry_id in entry_ids
        if (coordinator := coordinators.get(entry_id)) is not None
        and serial in (coordinator.data or {})
    ]
    return next(
        (
            row
            for row in rows
            if is_control_capable_device_type(
                row[0], device_type_of(row[1].data[serial])
            )
        ),
        rows[0] if rows else None,
    )


def _loaded_coordinators(
    hass: HomeAssistant,
) -> dict[str, HyxiDataUpdateCoordinator]:
    """The coordinators of the loaded HYXI entries, by entry ID."""
    return {
        entry.entry_id: entry.runtime_data
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    }


async def _async_refresh_subscriptions_for(
    hass: HomeAssistant, coordinator: HyxiDataUpdateCoordinator
) -> None:
    """Refresh HYXI's subscription list once, for every loaded cloud entry
    with the same credentials as coordinator."""
    await async_refresh_subscriptions(coordinator)
    access_key = getattr(coordinator.client, "access_key", None)
    for other in _loaded_coordinators(hass).values():
        if (
            other is not coordinator
            and not is_modbus_entry(other.entry)
            and getattr(other.client, "access_key", None) == access_key
        ):
            other.subscriptions = coordinator.subscriptions
            other.async_update_listeners()
