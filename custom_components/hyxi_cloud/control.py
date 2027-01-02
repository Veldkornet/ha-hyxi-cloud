"""Shared battery-control primitives.

The mode-command surface (idle / charge / discharge / self-consume), the
SOC-protection guards around it, and the paired power-number lookup live
here rather than in button.py so both the mode buttons and the
hyxi_cloud.set_battery_mode service can use them without a platform module
(and its entity classes) being pulled into the import graph.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from hyxi_cloud_api import HyxiApiClient

from . import control_verify
from .const import (
    DOMAIN,
    device_unique_id,
    is_modbus_entry,
    mask_sn,
    per_unit_power,
)

# Why HYXI does not forward a battery mode command (ControlNotForwardedError).
NOT_FORWARDED_REASON = (
    "HYXI's cloud only forwards battery mode commands for API credentials "
    "with HYXI VPP authorization, so it cannot control this battery; a local "
    "Modbus connection can"
)
# How long automatic control pauses a kind of command after HYXI did not
# forward one.
NOT_FORWARDED_PAUSE = 3600


class NotForwardedPause:
    """Pauses automatic commands of a kind (such as "mode") after HYXI did
    not forward one, since it won't with the same credentials."""

    def __init__(self) -> None:
        """Start with nothing paused."""
        self._until: dict[str, float] = {}

    def paused(self, kind: str) -> bool:
        """Whether commands of this kind are paused."""
        return time.monotonic() < self._until.get(kind, 0)

    def refused(self, kind: str) -> bool:
        """Pause commands of this kind, returning whether this is the first
        refusal since one was forwarded."""
        first = kind not in self._until
        self._until[kind] = time.monotonic() + NOT_FORWARDED_PAUSE
        return first

    def forwarded(self, kind: str) -> None:
        """Note that a command of this kind got through."""
        self._until.pop(kind, None)


_LOGGER = logging.getLogger(__name__)

# Longest one run of a CoalescingRunner may take by default before it gives
# way to newer data; a control write still pending by then is abandoned.
RUN_TIMEOUT = 120


class CoalescingRunner:
    """Runs an automatic-control routine as one task at a time. A request
    while it runs is neither dropped nor allowed to cancel it, since it may be
    in the middle of a control write: the routine runs once more when it
    finishes. Each run is abandoned after `timeout` seconds."""

    def __init__(
        self,
        hass: HomeAssistant,
        routine: Callable[[], Awaitable[None]],
        name: str,
        timeout: float = RUN_TIMEOUT,
    ) -> None:
        """Run `routine`, naming it `name` in the log."""
        self._hass = hass
        self._routine = routine
        self._name = name
        self._timeout = timeout
        self._task: asyncio.Task | None = None
        self._again = False

    @callback
    def request(self) -> asyncio.Task:
        """Run the routine, or run it again once the running one finishes.
        Returns the task running it."""
        if self._task is not None and not self._task.done():
            self._again = True
            return self._task
        # Not started eagerly, so a request the routine's first steps make
        # already finds it running.
        self._task = self._hass.async_create_task(
            self._run_until_settled(), eager_start=False
        )
        return self._task

    def cancel(self) -> None:
        """Cancel the running routine, if any."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _run_until_settled(self) -> None:
        """Run, and again while a run was requested meanwhile."""
        while True:
            self._again = False
            try:
                async with asyncio.timeout(self._timeout):
                    await self._routine()
            except TimeoutError:
                _LOGGER.warning(
                    "%s took over %ss; abandoned it", self._name, self._timeout
                )
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.exception("%s failed", self._name)
            if not self._again:
                return


def _get_power_value(hass: HomeAssistant, coordinator, sn: str, direction: str) -> int:
    """Read the wattage from the paired number entity.

    Looks up the entity by unique_id via the entity registry, since HA-assigned
    entity_ids don't follow a predictable pattern.
    Falls back to 100W if the number entity has not been set yet.
    """
    unique_id = device_unique_id(coordinator.entry, sn, f"{direction}_power")
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("number", DOMAIN, unique_id)
    if entity_id is None:
        _LOGGER.warning(
            "%s power number entity of %s not found in registry, using 100W default",
            direction,
            mask_sn(sn),
        )
        return 100
    state = hass.states.get(entity_id)
    if state is not None and state.state not in ("unknown", "unavailable"):
        try:
            return int(float(state.state))
        except ValueError, TypeError, OverflowError:
            _LOGGER.debug(
                "Power entity %s has non-numeric state %r, using 100W default",
                entity_id,
                state.state,
            )
    _LOGGER.warning(
        "Power number entity %s not available, using 100W default", entity_id
    )
    return 100


def is_asleep(client) -> bool:
    """Whether the client's battery is asleep, or didn't report awake when it
    was last woken. A mode other than idle isn't running on it."""
    return getattr(client, "asleep", False) is True


def engine_for(coordinator, serial: str):
    """The Energy Manager engine for `serial`, or None when there is no
    engine or it manages a different inverter."""
    engine = getattr(coordinator, "engine", None)
    return engine if engine is not None and engine.sn == serial else None


def energy_manager_manages(coordinator, serial: str) -> bool:
    """True when the Energy Manager engine is actively driving `serial`.

    False when there is no engine, its loop is stopped, its ``em_enabled``
    switch is off, it is paused on stale data, or it manages a different
    inverter.
    """
    engine = engine_for(coordinator, serial)
    return engine is not None and engine.is_managing


def _get_protection_controller(coordinator, sn: str):
    """Return the battery protection controller for a device."""
    return getattr(coordinator, "protection_controllers", {}).get(sn)


def _note_manual_mode(
    coordinator,
    sn: str,
    mode: str,
    trace_id: str | None = None,
    seq: int | None = None,
) -> None:
    """Track the last user-sent inverter mode for battery protection telemetry.

    `trace_id`, once extracted, is passed through too, so a later
    confirmed rejection (_on_verify_result) can correct it precisely via
    note_manual_mode_rejected instead of guessing from the mode alone.

    `seq`, reserved via the controller's begin_send() before this send's
    write was issued (see async_send_battery_mode), guards against this
    send racing with protection's own automatic one or another manual/EM
    send -- see HyxiBatteryProtectionController.begin_send().
    """
    if controller := _get_protection_controller(coordinator, sn):
        controller.note_manual_mode(mode, trace_id, seq)


def _maybe_verify_control_result(
    hass: HomeAssistant, coordinator, sn: str, mode: str, trace_id: str | None
) -> None:
    """Schedule a background check that the device actually applied
    `mode`, for a Cloud write with a traceId to look up.

    Unlike protection.py/engine.py, this is a bare function with no
    persistent controller instance of its own to hold a tracked-tasks set
    on -- so instead of hand-rolling one, this ties the task to the
    config entry itself via ConfigEntry.async_create_background_task,
    which HA already cancels automatically on unload/reload.
    """
    if is_modbus_entry(coordinator.entry) or trace_id is None:
        return
    coordinator.entry.async_create_background_task(
        hass,
        control_verify.verify_control_result(
            coordinator.client,
            sn,
            "Control",
            mode,
            trace_id,
            lambda result: _on_verify_result(coordinator, sn, mode, trace_id, result),
        ),
        "hyxi_control_verify",
    )


def _on_verify_result(
    coordinator, sn: str, mode: str, trace_id: str, result: str | None
) -> None:
    """Handle the outcome control_verify.verify_control_result reports for
    one manually-issued Cloud write; it already logged the confirm/
    timeout cases, so this only reacts to a confirmed device-level
    rejection.

    When a protection controller exists, note_manual_mode_rejected's own
    _handle_device_rejected already logs the rejection (throttled), so
    this doesn't log its own -- doing both would print two WARNING lines
    for the same event. The controller is only absent in practice for an
    sn protection wasn't set up for at all, which is when this function's
    own log is the only one that will ever fire.
    """
    if result != control_verify.RESULT_FAILURE:
        return
    if controller := _get_protection_controller(coordinator, sn):
        controller.note_manual_mode_rejected(mode, trace_id)
        return
    _LOGGER.warning(
        "Mode '%s' for %s was accepted by HYXI's cloud but rejected by the device.",
        mode,
        mask_sn(sn),
    )


def _block_manual_discharge_if_needed(coordinator, sn: str) -> None:
    """Reject manual discharge when SOC protection says discharge is unsafe."""
    if (
        controller := _get_protection_controller(coordinator, sn)
    ) is not None and controller.should_block_manual_discharge():
        raise HomeAssistantError(
            "Discharge blocked because battery SOC is at or below SOC Minimum"
        )


def _block_manual_charge_if_needed(coordinator, sn: str) -> None:
    """Reject manual charge when SOC protection says charging is unsafe."""
    if (
        controller := _get_protection_controller(coordinator, sn)
    ) is not None and controller.should_block_manual_charge():
        raise HomeAssistantError(
            "Charge blocked because battery SOC is at or above SOC Maximum"
        )


def _block_manual_peak_shaving_if_needed(coordinator, sn: str, option: str) -> None:
    """Reject unsafe peak-shaving actions when SOC protection is active."""
    controller = _get_protection_controller(coordinator, sn)
    if controller is None:
        return

    if option == "discharge" and controller.should_block_manual_discharge():
        raise HomeAssistantError(
            "Peak shaving discharge blocked because battery SOC is at or below SOC Minimum"
        )
    if option == "charge" and controller.should_block_manual_charge():
        raise HomeAssistantError(
            "Peak shaving charge blocked because battery SOC is at or above SOC Maximum"
        )


def preflight_battery_mode(coordinator, sn: str, mode: str) -> None:
    """Raise if `mode` would be rejected for `sn`, without sending anything.

    Lets a multi-target caller check every inverter before it switches the
    first one. Only charge / discharge have a guard (SOC protection); idle
    and self-consume always pass.
    """
    if mode == "charge":
        _block_manual_charge_if_needed(coordinator, sn)
    elif mode == "discharge":
        _block_manual_discharge_if_needed(coordinator, sn)


async def async_send_battery_mode(
    hass: HomeAssistant,
    coordinator,
    sn: str,
    mode: str,
    *,
    power: int | None = None,
) -> None:
    """Send one battery operating-mode command for `sn`.

    Applies the same SOC-protection guards and protection-controller
    bookkeeping as the mode buttons, then requests a refresh. Shared by
    HyxiModeButton and the hyxi_cloud.set_battery_mode service (which layers
    its own Energy-Manager check on top).

    `power` (watts) applies to charge / discharge only; when omitted it
    falls back to the paired power number entity, then 100 W.
    """
    client = coordinator.client
    controller = _get_protection_controller(coordinator, sn)
    # Reserved before the write below, not after -- see
    # HyxiBatteryProtectionController.begin_send() for why completion
    # order isn't a safe stand-in for issue order.
    seq = controller.begin_send() if controller else None
    try:
        response: dict = {}
        if mode == "idle":
            response = await client.set_mode_idle(sn)
        elif mode == "charge":
            _block_manual_charge_if_needed(coordinator, sn)
            watts = (
                power
                if power is not None
                else _get_power_value(hass, coordinator, sn, "charge")
            )
            _LOGGER.debug("Setting %s to CHARGE at %dW", mask_sn(sn), watts)
            response = await client.set_mode_charge(
                sn, per_unit_power(coordinator.entry, watts)
            )
        elif mode == "discharge":
            _block_manual_discharge_if_needed(coordinator, sn)
            watts = (
                power
                if power is not None
                else _get_power_value(hass, coordinator, sn, "discharge")
            )
            _LOGGER.debug("Setting %s to DISCHARGE at %dW", mask_sn(sn), watts)
            response = await client.set_mode_discharge(
                sn, per_unit_power(coordinator.entry, watts)
            )
        elif mode == "self_consume":
            response = await client.set_mode_self_consume(sn)
        trace_id = control_verify.extract_trace_id(response, sn, "Control")
        _note_manual_mode(coordinator, sn, mode, trace_id, seq)
        _maybe_verify_control_result(hass, coordinator, sn, mode, trace_id)
        _LOGGER.info("Mode '%s' command sent to %s", mode, mask_sn(sn))
        await coordinator.async_request_refresh()
    except HyxiApiClient.ControlNotForwardedError as err:
        _LOGGER.warning(
            "Mode '%s' for %s was not sent to the device: %s. %s.",
            mode,
            mask_sn(sn),
            err,
            NOT_FORWARDED_REASON,
        )
        raise HomeAssistantError(
            f"Failed to set mode '{mode}': {NOT_FORWARDED_REASON}."
        ) from err
    except HyxiApiClient.ControlError as err:
        _LOGGER.exception("Failed to set mode '%s' for %s: %s", mode, mask_sn(sn), err)
        raise HomeAssistantError(f"Failed to set mode '{mode}': {err}") from err
