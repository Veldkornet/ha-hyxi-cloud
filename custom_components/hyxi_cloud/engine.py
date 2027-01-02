# pylint: disable=too-many-lines
"""Energy Manager — decision engine for automated battery control.

Manages battery charging and operating mode based on:
  - Real-time P1 meter and solar production
  - Battery SOC limits (read from existing protection numbers)
  - Solar forecast predictions (sunset urgency)
  - High-load detection with battery assist

Modes used:
  - self_consume: default — inverter discharges to offset house load
  - charge: actively charge battery from solar excess
  - discharge: only used when SOC exceeds maximum
  - idle: stop all battery activity (night reserve depleted, unsafe high load)
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    UnitOfPower,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    HassJob,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter
from hyxi_cloud_api import HyxiApiClient

from . import control_verify
from .const import (
    AVG_NIGHT_CONSUMPTION_MAX,
    AVG_NIGHT_CONSUMPTION_MIN,
    AVG_NIGHT_CONSUMPTION_STEP,
    CONF_EM_LOOP_INTERVAL,
    DOMAIN,
    EM_DEFAULTS,
    EM_LOOP_INTERVAL,
    MAX_POWER_METRICS,
    REGULATION_METER_TIMEOUT,
    detect_phase_type,
    device_unique_id,
    get_raw_device_code,
    is_modbus_entry,
    mask_sn,
    normalize_device_type,
    parallel_units,
    per_unit_power,
)
from .control import (
    NOT_FORWARDED_PAUSE,
    NOT_FORWARDED_REASON,
    RUN_TIMEOUT,
    CoalescingRunner,
    NotForwardedPause,
    is_asleep,
)

if TYPE_CHECKING:
    from .coordinator import HyxiDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# How long the battery stays idle, with "Sleep when idle" on, before the EM puts
# it to sleep.
SLEEP_AFTER_IDLE_SECONDS = 600

# The EM stops acting on the coordinator's data once its last good poll is
# this many poll intervals old, and at least STALE_MIN_AGE.
STALE_POLLS = 4
STALE_MIN_AGE = timedelta(minutes=2)

# How long a raise that didn't move the meter stops the next one.
RAISE_RETRY = timedelta(minutes=5)

# Longest one decision may take, leaving the rest of its run's time limit for
# the self_consume fallback; a control write still pending by then is
# abandoned.
DECISION_TIMEOUT = RUN_TIMEOUT / 2

# The sun integration's fixed entity ID, read from in a few places below.
_SUN_ENTITY_ID = "sun.sun"

# Default rolling average window for P1 readings (overridable via p1_smoothing_period param)
_P1_SMOOTHING_DEFAULT = 60


def _state_float(state: State | None) -> float | None:
    """A state's numeric reading, or None without a usable (finite) one."""
    if state is None:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _power_w(state: State | None) -> float | None:
    """A power sensor's reading in W, whatever its unit, or None without a
    usable reading."""
    if state is None or (power := _state_float(state)) is None:
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit in PowerConverter.VALID_UNITS:
        power = PowerConverter.convert(power, unit, UnitOfPower.WATT)
    return power


def _direction(power: float) -> str:
    """The mode for a battery power, positive discharging."""
    return "discharge" if power > 0 else "charge"


@dataclass
class EMEntityConfig:
    """Entity configuration for the Energy Manager engine."""

    sn: str
    p1_entity: str
    extra_pv_entities: tuple[str, ...] = ()
    forecast_entity: str | None = None
    # Set when the meter reports export separately; p1_entity is then import.
    p1_export_entity: str | None = None


@dataclass
class DecisionState:
    """Snapshot of current system state for the decision engine."""

    soc: float
    solar: float
    p1: float
    home_load: float
    soc_min: float
    soc_max: float
    max_charge: float
    max_discharge: float
    is_night: bool
    solar_producing: bool
    night_soc_target: float


@dataclass
class SolarConfig:
    """Computed solar charge parameters for a single decision tick."""

    min_solar_for_charge: float
    charge_margin: float
    charge_entry_threshold: float
    readings_needed: int
    sunset_urgent: bool


class EnergyManagerEngine:
    """Decision engine for automated battery management."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: HyxiDataUpdateCoordinator,
        config: EMEntityConfig,
    ) -> None:
        """Initialize the energy manager engine."""
        self._hass = hass
        self._coordinator = coordinator
        self._sn = config.sn
        self._p1_entity = config.p1_entity
        # The import sensor chosen twice is one combined sensor.
        self._p1_export_entity = (
            config.p1_export_entity
            if config.p1_export_entity != config.p1_entity
            else None
        )
        self._extra_pv_entities = config.extra_pv_entities
        self._forecast_entity = config.forecast_entity

        # State tracking
        self._last_mode_switch: float = -999999.0
        self._last_decision: str = ""
        self._last_action: str = ""
        self._not_forwarded = NotForwardedPause()
        # Set while the coordinator's data is too old to act on.
        self._stale: bool = False
        # When the engine started, standing in for a last good poll until
        # there is one.
        self._started_at = dt_util.utcnow()
        # Set while decisions keep failing, so the traceback is logged once.
        self._decision_failing: bool = False
        self._decisions = CoalescingRunner(
            hass, self._async_step, f"EM {mask_sn(config.sn)}: decision"
        )
        self._last_fast_path_trigger: float = 0
        self._last_power_adjust: float = -999999.0
        self._last_charge_exit: float = 0
        self._last_bottomout_exit: float = -999999.0
        self._charge_entry_export_count: int = 0
        self._charge_bottomout_count: int = 0
        self._current_mode: str | None = None
        # Which in-flight Cloud write's result _current_mode currently
        # reflects, if any -- see _handle_device_rejected.
        self._current_mode_trace_id: str | None = None
        self._pv_curtail_trace_id: str | None = None
        # Independent WARNING/DEBUG throttle flags: mode and peak-shaving
        # writes are two unrelated rejection streams, so a success in one
        # must not silently reset the other's "already warned" state.
        self._mode_rejected_logged = False
        self._peak_shaving_rejected_logged = False
        self._verify_tasks: set[asyncio.Task] = set()
        self._last_sent_power: dict[str, int] = {"charge": 0, "discharge": 0}

        # When the battery was last commanded, when regulation last tried to,
        # and whether a regulated power may be running.
        self._written_at: datetime | None = None
        self._tried_at: datetime | None = None
        self._regulating: bool = False
        # Regulation's last raise of its command: the grid power before it,
        # the watts added, and when.
        self._last_raise: tuple[float, float, datetime] | None = None
        self._unsub_shutdown: CALLBACK_TYPE | None = None

        # PV curtailment state (peak shaving stop/hold cycling)
        self._pv_curtailed: bool = False
        self._last_pv_curtail_toggle: float = -999999.0

        # P1 rolling average
        self._p1_buffer: deque[tuple[float, float]] = deque()

        # Lifecycle
        self._enabled: bool = False
        self._unsub_listeners: list[CALLBACK_TYPE] = []

        # Sensor update callbacks
        self._update_callbacks: list[Callable[[], None]] = []

    # ── Properties for sensor entities ──────────────────────────────────

    @property
    def status(self) -> str:
        """Engine status: running, stopped, disabled, stale, cooldown, error."""
        if not self._enabled:
            return "stopped"
        if self._switched_off():
            return "disabled"
        if self._stale:
            return "stale"
        if self._last_decision == "error":
            return "error"
        # Grid regulation doesn't wait out the mode-switch cooldown.
        cooldown = self._get_param("mode_switch_cooldown")
        if (
            not self.regulation_on
            and (time.monotonic() - self._last_mode_switch) < cooldown
        ):
            return "cooldown"
        if self.dry_run:
            return "dry_run"
        return "running"

    @property
    def is_managing(self) -> bool:
        """Whether the engine is driving its inverter: started, switched on
        and not paused on stale data."""
        return self._enabled and not self._switched_off() and not self._stale

    @property
    def decision(self) -> str:
        """Current decision label."""
        return self._last_decision

    @property
    def last_action(self) -> str:
        """Last action taken."""
        return self._last_action

    @property
    def current_mode(self) -> str | None:
        """The battery's mode as last sent by the engine or by battery
        protection."""
        return self._current_mode

    @property
    def enabled(self) -> bool:
        """Whether the engine loop is running."""
        return self._enabled

    @property
    def sn(self) -> str:
        """Serial number of the inverter this engine manages."""
        return self._sn

    @property
    def p1_avg(self) -> float:
        """Rolling 1-minute average of P1 readings."""
        if not self._p1_buffer:
            return 0.0
        return sum(v for _, v in self._p1_buffer) / len(self._p1_buffer)

    # ── Lifecycle ───────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the engine loop and state listeners."""
        if self._enabled:
            return

        self._enabled = True
        self._started_at = dt_util.utcnow()
        # Earlier versions raised this notification when they reloaded on
        # stale data; the repair issue replaces it.
        persistent_notification.async_dismiss(self._hass, "hyxi_stale_data")
        _LOGGER.info("Energy Manager started for %s", mask_sn(self._sn))

        # Decision loop — interval from options or default
        interval = int(
            self._coordinator.entry.options.get(CONF_EM_LOOP_INTERVAL, EM_LOOP_INTERVAL)
        )
        self._unsub_listeners.append(
            async_track_time_interval(
                self._hass,
                self._loop_tick,
                timedelta(seconds=interval),
            )
        )

        # P1 state change listener for rolling average + high-load fast-path
        p1_entities = [e for e in (self._p1_entity, self._p1_export_entity) if e]
        if p1_entities:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self._hass,
                    p1_entities,
                    self._on_p1_change,
                )
            )

        # Low-SOC fast-path: listen for battery SOC changes
        soc_entity = self._find_entity_id("sensor", "batSoc")
        if soc_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self._hass,
                    [soc_entity],
                    self._on_soc_change,
                )
            )

        # A shutdown keeps the battery's mode, and nothing would correct a
        # regulated power until Home Assistant is back. A shutdown job runs
        # before the stop event, which closes the Modbus connection.
        self._unsub_shutdown = self._hass.async_add_shutdown_job(
            HassJob(self._async_on_ha_stop)
        )

        # Hourly night consumption estimate
        self._unsub_listeners.append(
            async_track_time_interval(
                self._hass,
                self._update_night_estimate,
                timedelta(hours=1),
            )
        )

        self._notify_sensors()

    def stop(self) -> None:
        """Stop the engine loop and all listeners."""
        if not self._enabled:
            return

        self._enabled = False
        if self._unsub_shutdown:
            self._unsub_shutdown()
            self._unsub_shutdown = None
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()
        control_verify.cancel_pending(self._verify_tasks)
        self._decisions.cancel()
        self._clear_stale()
        _LOGGER.info("Energy Manager stopped for %s", mask_sn(self._sn))
        self._notify_sensors()

    def register_update_callback(self, cb: Callable[[], None]) -> None:
        """Register a callback for sensor updates after each decision."""
        self._update_callbacks.append(cb)

    def unregister_update_callback(self, cb: Callable[[], None]) -> None:
        """Remove a sensor update callback."""
        if cb in self._update_callbacks:
            self._update_callbacks.remove(cb)

    def _notify_sensors(self) -> None:
        """Notify all registered sensor entities to update."""
        for cb in self._update_callbacks:
            cb()

    # ── State reading helpers ───────────────────────────────────────────

    def _find_entity_id(self, domain: str, key: str) -> str | None:
        """Look up this inverter's `key` entity via the entity registry."""
        unique_id = device_unique_id(self._coordinator.entry, self._sn, key)
        registry = er.async_get(self._hass)
        return registry.async_get_entity_id(domain, DOMAIN, unique_id)

    def _get_coordinator_metric(self, key: str, default: float = 0.0) -> float:
        """Get a metric value from the coordinator data."""
        if not self._coordinator.data:
            return default
        dev_data = self._coordinator.data.get(self._sn)
        if not dev_data:
            return default
        metrics = dev_data.get("metrics") or {}
        val = metrics.get(key)
        if val is None:
            return default
        try:
            return float(val)
        except ValueError, TypeError:
            return default

    def _get_ha_state_float(self, entity_id: str | None, default: float = 0.0) -> float:
        """Get a float value from an HA entity state."""
        if not entity_id:
            return default
        value = _state_float(self._hass.states.get(entity_id))
        return default if value is None else value

    def _get_ha_power_w(self, entity_id: str | None) -> float:
        """Get a power sensor's reading in W, or 0 without a reading."""
        if not entity_id:
            return 0.0
        return _power_w(self._hass.states.get(entity_id)) or 0.0

    def _get_ha_state_bool(self, entity_id: str | None, default: bool = False) -> bool:
        """Get a boolean from an HA switch entity state."""
        if not entity_id:
            return default
        state = self._hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return default
        return state.state == "on"

    @property
    def _units(self) -> int:
        """Units in parallel: powers and capacity here are the total of them
        all, and readings of the one unit are converted where they enter."""
        return parallel_units(self._coordinator.entry)

    def _get_battery_capacity(self) -> float:
        """Get battery capacity in Wh.

        Priority: options override → batCap API metric → 2000 Wh fallback.
        """
        options = self._coordinator.entry.options
        if options.get("em_battery_capacity_override"):
            cap = options.get("em_battery_capacity_wh", 2000)
            try:
                return float(cap)
            except ValueError, TypeError:
                # Ignore invalid battery capacity override value
                pass
        api_cap = self._get_coordinator_metric("batCap", 0)
        if api_cap > 0:
            return api_cap * 1000 * self._units  # kWh -> Wh
        return 2000.0 * self._units

    def _get_param(self, key: str) -> float:
        """Read a parameter value from its EM number/switch entity."""
        if key == "battery_capacity_wh":
            return self._get_battery_capacity()

        default = EM_DEFAULTS.get(key, 0)
        entity_id = self._find_entity_id("number", f"em_{key}")
        if not entity_id:
            # Try switch domain for boolean params
            entity_id = self._find_entity_id("switch", f"em_{key}")
            if entity_id:
                return 1.0 if self._get_ha_state_bool(entity_id) else 0.0
            return float(default)
        return self._get_ha_state_float(entity_id, float(default))

    def _set_param(self, key: str, value: float) -> None:
        """Persist an engine-computed value back to its EM number entity.

        Used for adaptive parameters the engine updates itself (e.g. the
        hourly night-consumption EMA in _update_night_estimate) rather than
        the user via the UI. Prefers the live entity object's own
        set_computed_value() when it's already added to hass, which keeps
        its _attr_native_value in sync with the write -- should_poll=False
        stops *automatic* polling from reverting a raw state-machine write,
        but a manually forced update (e.g. the homeassistant.update_entity
        service) bypasses should_poll and would still republish the
        entity's stale in-memory value otherwise. Falls back to a direct
        state-machine write, mirroring how _get_param/_get_ha_state_float
        read it, if the entity object can't be found (e.g. not yet added).
        """
        entity_id = self._find_entity_id("number", f"em_{key}")
        if not entity_id:
            return

        for platform in entity_platform.async_get_platforms(self._hass, DOMAIN):
            entity = platform.entities.get(entity_id)
            set_computed_value = getattr(entity, "set_computed_value", None)
            if callable(set_computed_value):
                set_computed_value(value)
                return

        current = self._hass.states.get(entity_id)
        attributes = dict(current.attributes) if current else {}
        self._hass.states.async_set(entity_id, str(value), attributes)

    def _has_peak_shaving(self) -> bool:
        """Check if device supports peak shaving (controlId 1021).

        Peak shaving is single-phase only. Devices with this control can
        use 'stop' to curtail PV production when export limit is reached
        and the battery is full.
        """
        if not self._coordinator.data:
            return False
        dev_data = self._coordinator.data.get(self._sn)
        if not dev_data:
            return False
        device_type = normalize_device_type(get_raw_device_code(dev_data))
        phase = detect_phase_type(dev_data)
        return phase == "single_phase" and device_type in (
            "hybrid_inverter",
            "all_in_one",
        )

    def _get_protection_param(self, key: str, default: float) -> float:
        """Read a value from the existing protection number entities."""
        entity_id = self._find_entity_id("number", key)
        if not entity_id:
            return default
        return self._get_ha_state_float(entity_id, default)

    def _get_soc(self) -> float:
        """Get battery state of charge."""
        return self._get_coordinator_metric("batSoc", 50)

    def _get_solar(self) -> float:
        """Get current solar power: the inverter's own PV plus any other PV
        inverters' power sensors."""
        return self._get_coordinator_metric("ppv", 0) + sum(
            self._get_pv_sensor_power(entity_id)
            for entity_id in self._extra_pv_entities
        )

    def _get_pv_sensor_power(self, entity_id: str) -> float:
        """Get a PV power sensor's output in W, or 0 without a reading.

        The reading's size is used, since meters on a PV feed may count
        production as negative.
        """
        return abs(self._get_ha_power_w(entity_id))

    def _get_home_load(self) -> float:
        """Get current home load."""
        return self._get_coordinator_metric("home_load", 0)

    def _get_p1(self) -> float:
        """Get current P1 meter reading in W (positive=import, negative=export),
        or 0 without a reading."""
        return self._read_p1() or 0.0

    def _read_p1(self) -> float | None:
        """The net grid power in W, or None unless every configured meter
        sensor has a reading."""
        states = self._hass.states
        power = _power_w(states.get(self._p1_entity))
        if power is None or not self._p1_export_entity:
            return power
        export = _power_w(states.get(self._p1_export_entity))
        # The reading's size is used, since some meters count export as negative.
        return None if export is None else power - abs(export)

    def _is_night(self) -> bool:
        """Check if it's nighttime (no solar and sun below horizon)."""
        solar = self._get_solar()
        if solar > 50:
            return False
        sun_state = self._hass.states.get(_SUN_ENTITY_ID)
        if sun_state is None:
            return solar < 50
        elevation = sun_state.attributes.get("elevation", 0)
        return elevation < 0

    def _hours_until_sunrise(self) -> float:
        """Calculate hours until next sunrise from sun.sun attributes."""
        sun_state = self._hass.states.get(_SUN_ENTITY_ID)
        if sun_state is None:
            return 12.0
        next_rising = sun_state.attributes.get("next_rising")
        if next_rising is None:
            return 12.0

        now = dt_util.utcnow()
        if isinstance(next_rising, str):
            next_rising = dt_util.parse_datetime(next_rising)
        if next_rising is None:
            return 12.0
        diff = (next_rising - now).total_seconds() / 3600
        return max(0.0, diff)

    def _hours_until_sunset(self) -> float:
        """Calculate hours until next sunset from sun.sun attributes."""
        sun_state = self._hass.states.get(_SUN_ENTITY_ID)
        if sun_state is None:
            return 12.0
        next_setting = sun_state.attributes.get("next_setting")
        if next_setting is None:
            return 12.0

        now = dt_util.utcnow()
        if isinstance(next_setting, str):
            next_setting = dt_util.parse_datetime(next_setting)
        if next_setting is None:
            return 12.0
        diff = (next_setting - now).total_seconds() / 3600
        return max(0.0, diff)

    # ── Protection integration ─────────────────────────────────────────

    def _get_protection_controller(self):
        """Get the existing battery protection controller for this SN."""
        return self._coordinator.protection_controllers.get(self._sn)

    def _notify_protection(self, mode: str, seq: int | None = None) -> None:
        """Notify the protection controller about a mode change.

        `seq`, reserved via the controller's begin_send() before this
        write was issued (see _set_mode/_adjust_power), guards against
        this write racing with protection's own automatic send or
        another manual/EM one -- see
        HyxiBatteryProtectionController.begin_send().
        """
        if controller := self._get_protection_controller():
            controller.note_manual_mode(mode, seq=seq)

    def note_slept(self) -> None:
        """The device was put to sleep: unless it was idling, the tracked mode
        no longer runs, so the next decision has to send one again."""
        self._drop_tracked_mode()
        self._regulating = False

    def _drop_tracked_mode(self) -> None:
        """Forget a mode that isn't running. Idle is what a sleeping battery
        does, so that stays."""
        if self._current_mode != "idle":
            self._current_mode = None
            self._current_mode_trace_id = None

    def _forget_if_asleep(self) -> None:
        """Stop tracking a mode just sent to a battery that didn't wake, so it
        is sent again."""
        if is_asleep(self._coordinator.client):
            self._drop_tracked_mode()

    def note_protection_mode(self, mode: str) -> None:
        """Battery protection sent `mode` itself: track it as the current
        mode, so decisions start from what the battery is actually doing."""
        if mode == self._current_mode:
            return
        self._written_at = dt_util.utcnow()
        self._current_mode = mode
        self._current_mode_trace_id = None
        self._forget_if_asleep()
        self._notify_sensors()

    def _should_return_to_self_consume(self) -> bool:
        """Whether the current mode goes back to self_consume, the
        battery's normal mode, when no decision applies or the EM is
        switched off. Idle does only once battery protection's low-SOC hold
        no longer needs it."""
        # An unknown mode left by regulation is a cut-off write, which may
        # still have reached the battery.
        if self._current_mode == "idle" or (
            self._current_mode is None and self._regulating
        ):
            return not self._protection_holds_low_soc()
        return self._current_mode in ("charge", "discharge")

    def _release_mode(self) -> str | None:
        """The mode that takes the battery off its current one, or None to
        leave it."""
        if self._should_return_to_self_consume():
            return "self_consume"
        if self._current_mode is None and self._regulating:
            # Unknown during the low-SOC hold: it mustn't be discharging.
            return "idle"
        return None

    def _protection_holds_low_soc(self) -> bool:
        """Whether battery protection's low-SOC hold is active: SOC reached
        the minimum and hasn't recovered past its resume threshold yet."""
        protection = self._get_protection_controller()
        return protection is not None and protection.holds_low_soc

    # ── Control-result verification ──────────────────────────────────────
    #
    # set_mode_*/set_peak_shaving over Cloud are fire-and-forget: a
    # success response only confirms HYXI's cloud accepted the write, not
    # that the device applied it. See control_verify and protection.py's
    # own equivalent for the shared polling logic this wraps.

    def _maybe_verify_control_result(self, mode: str, trace_id: str | None) -> None:
        """Schedule a background check that the device actually applied
        `mode`, for a Cloud write with a traceId to look up."""
        if is_modbus_entry(self._coordinator.entry) or trace_id is None:
            return
        task = self._hass.async_create_task(
            control_verify.verify_control_result(
                self._coordinator.client,
                self._sn,
                "EM",
                mode,
                trace_id,
                lambda result: self._on_verify_result(mode, trace_id, result),
            )
        )
        self._verify_tasks.add(task)
        task.add_done_callback(self._verify_tasks.discard)

    def _on_verify_result(self, mode: str, trace_id: str, result: str | None) -> None:
        """Handle the outcome control_verify.verify_control_result reports
        for one Cloud write; it already logged the confirm/timeout cases,
        so this only reacts to a confirmed outcome.

        A success only clears the throttle when it's still for the
        currently-tracked send -- a stale, superseded trace resolving
        successfully after a newer one has already been rejected must not
        reset the "already warned" flag for that newer, still-relevant
        rejection.
        """
        if result == control_verify.RESULT_SUCCESS:
            if self._current_mode_trace_id == trace_id:
                self._mode_rejected_logged = False
        elif result == control_verify.RESULT_FAILURE:
            self._handle_device_rejected(mode, trace_id)

    def _handle_device_rejected(self, mode: str, trace_id: str) -> None:
        """HYXI's cloud accepted the write but the device itself rejected
        it. `trace_id` identifies which send this is confirming: if a
        newer command has since replaced it, this rejection is stale news
        about a mode nothing relies on anymore, so _current_mode is left
        alone. Otherwise, undo the optimistic record -- EM's own cooldown
        already rate-limits how often it re-decides a mode, so the next
        decision tick naturally retries once _current_mode no longer looks
        like the (never actually applied) target.

        Throttled the same way as protection.py's equivalent: WARNING the
        first time, then quietly at DEBUG while the same condition
        persists, so a device that keeps rejecting the same retried mode
        doesn't spam the log once per cooldown interval indefinitely.
        """
        if self._current_mode_trace_id != trace_id:
            _LOGGER.debug(
                "EM %s: mode '%s' was rejected by the device, but a newer "
                "command has since been sent -- no action needed.",
                mask_sn(self._sn),
                mode,
            )
            return

        _LOGGER.log(
            logging.DEBUG if self._mode_rejected_logged else logging.WARNING,
            "EM %s: mode '%s' was accepted by HYXI's cloud but rejected by the device.",
            mask_sn(self._sn),
            mode,
        )
        self._mode_rejected_logged = True
        self._current_mode = None
        self._current_mode_trace_id = None

    # ── Control methods: direct API calls matching stateless button controls ──

    @property
    def dry_run(self) -> bool:
        """Check if dry-run mode is enabled in options."""
        return bool(self._coordinator.entry.options.get("em_dry_run", False))

    async def _send_mode_control(self, mode: str, power_w: int | None) -> dict | None:
        """Dispatch to the client method for `mode`, or None if `mode`
        isn't one of the four EM writes -- split out of _set_mode to keep
        the mode-command dispatch separate from that method's own
        cooldown/tracking/notification logic (mirroring protection.py's
        own _send_control)."""
        client: HyxiApiClient = self._coordinator.client
        if mode == "idle":
            return await client.set_mode_idle(self._sn)
        if mode == "charge":
            return await client.set_mode_charge(
                self._sn, per_unit_power(self._coordinator.entry, power_w or 0)
            )
        if mode == "discharge":
            return await client.set_mode_discharge(
                self._sn, per_unit_power(self._coordinator.entry, power_w or 0)
            )
        if mode == "self_consume":
            return await client.set_mode_self_consume(self._sn)
        return None

    def _note_switched(self, immediate: bool) -> None:
        """Note a mode write. It starts the mode-switch cooldown, unless
        regulation made it: the other branches must be able to take over from
        it at once."""
        self._written_at = dt_util.utcnow()
        # Set again after a regulation write: a sleep while it waited to be
        # sent will have cleared it.
        self._regulating = immediate
        if not immediate:
            self._last_mode_switch = time.monotonic()

    def _record_dry_run_mode(
        self, mode: str, power_w: int | None, *, immediate: bool
    ) -> None:
        """Log and track the mode a dry run would have sent, and fire the
        mode-changed event for it."""
        action = f"{mode} @ {power_w}W" if power_w else mode
        _LOGGER.info(
            "EM DRY-RUN: Would set mode -> %s for %s", action, mask_sn(self._sn)
        )
        self._note_switched(immediate)
        prev_mode = self._current_mode
        self._current_mode = mode
        # A dry run sends nothing, so any trace_id from an earlier
        # real send no longer describes what _current_mode reflects.
        self._current_mode_trace_id = None
        self._last_action = f"[dry-run] {action}"
        self._hass.bus.async_fire(
            "hyxi_em_mode_changed",
            {
                "sn": self._sn,
                "mode": mode,
                "power": power_w,
                "previous_mode": prev_mode,
                "decision": self._last_decision,
                "dry_run": True,
            },
        )
        self._notify_sensors()

    async def _set_mode(
        self, mode: str, power_w: int | None = None, *, immediate: bool = False
    ) -> bool:
        """Set operating mode via direct API call, after the mode-switch
        cooldown unless `immediate`."""
        cooldown = self._get_param("mode_switch_cooldown")
        if not immediate and (time.monotonic() - self._last_mode_switch) < cooldown:
            _LOGGER.debug("EM: Mode switch to %s blocked by cooldown", mode)
            return False
        if self._not_forwarded_paused("mode"):
            return False
        if immediate:
            self._tried_at = dt_util.utcnow()

        if mode in ("charge", "discharge"):
            power_w = int(max(1, min(power_w or 100, 10000 * self._units)))

        if self.dry_run:
            self._record_dry_run_mode(mode, power_w, immediate=immediate)
            return True

        protection = self._get_protection_controller()
        # Reserved before the write below, not after -- see
        # HyxiBatteryProtectionController.begin_send() for why completion
        # order isn't a safe stand-in for issue order.
        seq = protection.begin_send() if protection else None
        try:
            response = await self._send_mode_control(mode, power_w)
            if response is None:
                _LOGGER.error("EM: Unknown mode: %s", mode)
                return False

            self._note_switched(immediate)
            self._not_forwarded.forwarded("mode")
            if protection is not None and protection.superseded(seq):
                # A newer protection send landed first and has already
                # told the engine its mode.
                return False
            self._record_mode(mode, power_w, response, seq)
            return True

        except asyncio.CancelledError:
            # Cut off by a time limit or a stop, the write may still have
            # reached the inverter.
            self._current_mode = None
            self._current_mode_trace_id = None
            raise
        except HyxiApiClient.ControlNotForwardedError as err:
            self._control_not_forwarded("mode", mode, err)
            return False
        except HyxiApiClient.ControlError as err:
            _LOGGER.exception("EM: Failed to set mode %s: %s", mode, err)
            return False

    def _record_mode(
        self, mode: str, power_w: int | None, response, seq: int | None
    ) -> None:
        """Track, log and announce a mode that was sent."""
        prev_mode = self._current_mode
        self._current_mode = mode
        self._current_mode_trace_id = control_verify.extract_trace_id(
            response, self._sn, "EM"
        )
        self._maybe_verify_control_result(mode, self._current_mode_trace_id)
        if power_w and mode in ("charge", "discharge"):
            self._last_sent_power[mode] = power_w
        action = f"{mode} @ {power_w}W" if power_w else mode
        self._last_action = action
        _LOGGER.info("EM: Mode -> %s", action)

        # Fire HA event for automations / logging
        self._hass.bus.async_fire(
            "hyxi_em_mode_changed",
            {
                "sn": self._sn,
                "mode": mode,
                "power": power_w,
                "previous_mode": prev_mode,
                "decision": self._last_decision,
            },
        )

        # Notify protection controller about the mode change
        self._notify_protection(mode, seq)
        self._forget_if_asleep()

    def _not_forwarded_paused(self, kind: str) -> bool:
        """Whether commands of this kind are paused after HYXI did not
        forward the last one."""
        if self._not_forwarded.paused(kind):
            _LOGGER.debug("EM: %s commands paused, HYXI does not forward them", kind)
            return True
        return False

    def _control_not_forwarded(self, kind: str, action: str, err: Exception) -> None:
        """Record a command HYXI accepted but did not forward to the device.

        Commands of this kind then pause; the first refusal of a kind is
        logged as a WARNING and repeats at DEBUG, until one gets through.
        """
        _LOGGER.log(
            logging.WARNING if self._not_forwarded.refused(kind) else logging.DEBUG,
            "EM: %s for %s was not sent to the device: %s. %s; retrying in %d minutes",
            action,
            mask_sn(self._sn),
            err,
            NOT_FORWARDED_REASON,
            NOT_FORWARDED_PAUSE // 60,
        )
        self._last_action = f"{action} not forwarded by HYXI"
        self._notify_sensors()

    async def _adjust_power(
        self, direction: str, target_w: int, *, immediate: bool = False
    ) -> bool:
        """Adjust charge/discharge power and resend command to inverter.
        `immediate` skips the adjust cooldown and the change threshold."""
        adjust_cooldown = self._get_param("power_adjust_cooldown")
        if (
            not immediate
            and (time.monotonic() - self._last_power_adjust) < adjust_cooldown
        ):
            return False
        if self._not_forwarded_paused("mode"):
            return False
        if immediate:
            self._tried_at = dt_util.utcnow()

        target_w = int(max(1, min(target_w, 10000 * self._units)))
        threshold = self._get_param("power_change_threshold")

        # Check if power actually changed enough
        current_power = self._get_current_power_setting(direction)
        if (
            not immediate
            and abs(target_w - current_power) <= threshold
            and target_w > 100
        ):
            return False

        if self.dry_run:
            _LOGGER.info(
                "EM DRY-RUN: Would adjust %s power -> %dW for %s",
                direction,
                target_w,
                mask_sn(self._sn),
            )
            self._last_power_adjust = time.monotonic()
            self._written_at = dt_util.utcnow()
            self._current_mode = direction
            # A dry run sends nothing, so any trace_id from an earlier
            # real send no longer describes what _current_mode reflects.
            self._current_mode_trace_id = None
            return True

        protection = self._get_protection_controller()
        # Reserved before the write below, not after -- see
        # HyxiBatteryProtectionController.begin_send() for why completion
        # order isn't a safe stand-in for issue order.
        seq = protection.begin_send() if protection else None
        try:
            response = await self._send_mode_control(direction, target_w) or {}

            self._written_at = dt_util.utcnow()
            self._regulating = immediate
            if not immediate:
                self._last_power_adjust = time.monotonic()
            self._not_forwarded.forwarded("mode")
            if protection is not None and protection.superseded(seq):
                return False
            self._current_mode = direction
            self._current_mode_trace_id = control_verify.extract_trace_id(
                response, self._sn, "EM"
            )
            self._maybe_verify_control_result(direction, self._current_mode_trace_id)
            self._last_sent_power[direction] = target_w
            self._last_action = f"{direction} @ {target_w}W"
            _LOGGER.debug("EM: %s power -> %dW", direction, target_w)

            # Notify protection controller about the mode change
            self._notify_protection(direction, seq)
            self._forget_if_asleep()
            self._notify_sensors()
            return True

        except HyxiApiClient.ControlNotForwardedError as err:
            self._control_not_forwarded("mode", f"{direction} @ {target_w}W", err)
            return False
        except HyxiApiClient.ControlError as err:
            _LOGGER.exception("EM: Failed to adjust %s power: %s", direction, err)
            return False

    async def _set_peak_shaving(self, option: str) -> bool:
        """Send a peak shaving command (stop/hold) with cooldown.

        Used for PV curtailment on single-phase devices when battery is full
        and export exceeds limit. Minimum 30s between toggles to prevent
        oscillation.
        """
        pv_curtail_cooldown = 30
        if (time.monotonic() - self._last_pv_curtail_toggle) < pv_curtail_cooldown:
            _LOGGER.debug("EM: Peak shaving '%s' blocked by curtail cooldown", option)
            return False
        if self._not_forwarded_paused("peak_shaving"):
            return False

        if self.dry_run:
            _LOGGER.info(
                "EM DRY-RUN: Would set peak shaving -> %s for %s",
                option,
                mask_sn(self._sn),
            )
            self._last_pv_curtail_toggle = time.monotonic()
            self._pv_curtailed = option == "stop"
            # A dry run sends nothing, so any trace_id from an earlier
            # real send no longer describes what _pv_curtailed reflects.
            self._pv_curtail_trace_id = None
            self._last_action = f"[dry-run] peak_shaving_{option}"
            self._notify_sensors()
            return True

        client: HyxiApiClient = self._coordinator.client
        try:
            response = await client.set_peak_shaving(self._sn, option)
            self._last_pv_curtail_toggle = time.monotonic()
            self._not_forwarded.forwarded("peak_shaving")
            self._pv_curtailed = option == "stop"
            self._pv_curtail_trace_id = control_verify.extract_trace_id(
                response, self._sn, "EM"
            )
            self._maybe_verify_peak_shaving_result(option, self._pv_curtail_trace_id)
            self._last_action = f"peak_shaving_{option}"
            _LOGGER.info("EM: Peak shaving -> %s for %s", option, mask_sn(self._sn))
            self._notify_sensors()
            return True
        except HyxiApiClient.ControlNotForwardedError as err:
            self._control_not_forwarded("peak_shaving", f"peak_shaving_{option}", err)
            return False
        except HyxiApiClient.ControlError as err:
            _LOGGER.exception("EM: Failed to set peak shaving '%s': %s", option, err)
            return False

    def _maybe_verify_peak_shaving_result(
        self, option: str, trace_id: str | None
    ) -> None:
        """Schedule a background check that the device actually applied
        peak-shaving `option`, for a Cloud write with a traceId to look up."""
        if is_modbus_entry(self._coordinator.entry) or trace_id is None:
            return
        task = self._hass.async_create_task(
            control_verify.verify_control_result(
                self._coordinator.client,
                self._sn,
                "EM",
                f"peak_shaving_{option}",
                trace_id,
                lambda result: self._on_peak_shaving_verify_result(
                    option, trace_id, result
                ),
            )
        )
        self._verify_tasks.add(task)
        task.add_done_callback(self._verify_tasks.discard)

    def _on_peak_shaving_verify_result(
        self, option: str, trace_id: str, result: str | None
    ) -> None:
        """Handle the outcome control_verify.verify_control_result reports
        for one peak-shaving Cloud write.

        A success only clears the throttle when it's still for the
        currently-tracked send -- see _on_verify_result's equivalent
        guard for the mode stream.
        """
        if result == control_verify.RESULT_SUCCESS:
            if self._pv_curtail_trace_id == trace_id:
                self._peak_shaving_rejected_logged = False
        elif result == control_verify.RESULT_FAILURE:
            self._handle_peak_shaving_rejected(option, trace_id)

    def _handle_peak_shaving_rejected(self, option: str, trace_id: str) -> None:
        """HYXI's cloud accepted the peak-shaving write but the device
        itself rejected it -- same trace_id-staleness and WARNING/DEBUG
        throttling as _handle_device_rejected, but correcting
        _pv_curtailed (a plain bool, so "undo the optimistic flip" rather
        than "clear to unknown") instead of _current_mode.
        """
        if self._pv_curtail_trace_id != trace_id:
            _LOGGER.debug(
                "EM %s: peak shaving '%s' was rejected by the device, but a "
                "newer command has since been sent -- no action needed.",
                mask_sn(self._sn),
                option,
            )
            return

        _LOGGER.log(
            logging.DEBUG if self._peak_shaving_rejected_logged else logging.WARNING,
            "EM %s: peak shaving '%s' was accepted by HYXI's cloud but "
            "rejected by the device.",
            mask_sn(self._sn),
            option,
        )
        self._peak_shaving_rejected_logged = True
        self._pv_curtailed = not self._pv_curtailed
        self._pv_curtail_trace_id = None

    async def _release_pv_curtailment(self) -> None:
        """Resume PV production after curtailment by sending peak shaving 'hold'."""
        if not self._pv_curtailed:
            return
        _LOGGER.info("EM: Releasing PV curtailment — resuming production")
        # _set_peak_shaving already sets _pv_curtailed (and its trace_id)
        # on an actual send -- don't also set it here unconditionally.
        # This call can return False without sending anything (blocked by
        # its own cooldown, or a raised ControlError), and previously this
        # still forced _pv_curtailed False in that case: state claimed
        # "released" with nothing sent and _pv_curtail_trace_id still
        # pointing at the earlier "stop", so that stop's rejection could
        # later flip _pv_curtailed back on top of the wrong baseline.
        await self._set_peak_shaving("hold")

    def _get_current_power_setting(self, direction: str) -> float:
        """Get the last-sent power for the given direction.

        Uses internal tracking (set by _set_mode/_adjust_power). Falls back
        to the number entity if it exists (e.g. three-phase power numbers).
        """
        tracked = self._last_sent_power.get(direction, 0)
        if tracked > 0:
            return tracked
        entity_id = self._find_entity_id("number", f"{direction}_power")
        if entity_id:
            return self._get_ha_state_float(entity_id, 0)
        return 0

    # ── Grid regulation ─────────────────────────────────────────────────

    @property
    def regulation_on(self) -> bool:
        """Whether the "Active grid regulation" switch is on."""
        entity_id = self._find_entity_id("switch", "em_active_grid_regulation")
        return self._get_ha_state_bool(entity_id, False)

    def _fresh_meter(self) -> tuple[float, datetime, datetime] | None:
        """The grid power in W and when its sensors reported, oldest and
        newest, or None without a recent reading."""
        power = self._read_p1()
        if power is None:
            return None
        states = [
            self._hass.states.get(entity_id)
            for entity_id in (self._p1_entity, self._p1_export_entity)
            if entity_id
        ]
        readings = [state for state in states if state]
        now = dt_util.utcnow()
        quiet = [
            state
            for state in readings
            if now - state.last_reported > REGULATION_METER_TIMEOUT
        ]
        # One sensor of a split meter may go quiet at zero, while power flows
        # the other way. A quiet reading of anything else is stale.
        if len(quiet) == len(readings) or any(_power_w(state) for state in quiet):
            return None
        reports = [state.last_reported for state in readings]
        return power, min(reports), max(reports)

    def _commanded_power(self) -> float:
        """The power last commanded: positive discharging, negative charging.
        A dry run commands none."""
        if self.dry_run:
            return 0.0
        if self._current_mode == "discharge":
            return self._get_current_power_setting("discharge")
        if self._current_mode == "charge":
            return -self._get_current_power_setting("charge")
        return 0.0

    def _delivered_power(self, settled_at: datetime | None) -> float:
        """_commanded_power, or what the battery shows it delivers when a
        reading taken after the command settled falls short of it.

        Units in parallel are read through one of them, which says nothing
        about the others, so their command stands; see _raise_had_no_effect.
        """
        commanded = self._commanded_power()
        if self._units > 1 or not commanded or not settled_at:
            return commanded
        if self._get_coordinator_metric("_battery_read_at") < settled_at.timestamp():
            return commanded
        # Only the size is used: the register's sign isn't documented.
        measured = abs(self._get_coordinator_metric("batP", abs(commanded)))
        if measured + max(200.0, abs(commanded) * 0.2) >= abs(commanded):
            return commanded
        return measured if commanded > 0 else -measured

    def _raise_had_no_effect(self, p1: float) -> bool:
        """Whether the meter reads much as it did before the last raise.

        With units in parallel this is what stops the command climbing while
        none of them can deliver more. Any one of them answering a raise moves
        the meter by its share of it, so less than half a share is taken to be
        the household load changing.

        This only holds for a while: a unit may have been slow to answer, or
        the load may have risen by what it added, so the raise is tried again.
        """
        if self._units == 1 or self._last_raise is None:
            return False
        before, added, raised_at = self._last_raise
        if dt_util.utcnow() >= raised_at + RAISE_RETRY:
            return False
        floor = self._get_param("regulation_deadband")
        return abs(p1 - before) <= max(floor, added / 2) / self._units

    def _direction_allowed(
        self, direction: str, soc: float, allow_discharge: bool
    ) -> bool:
        """Whether SOC limits and battery protection allow this direction."""
        protection = self._get_protection_controller()
        if direction == "charge":
            if protection and protection.should_block_manual_charge():
                return False
            return soc < self._get_protection_param("soc_max", 90)
        if not allow_discharge:
            return False
        if protection and protection.should_block_manual_discharge():
            return False
        if self._protection_holds_low_soc():
            return False
        return soc > self._get_protection_param("soc_min", 20)

    def _grid_charge_allowed(self) -> bool:
        """Whether the user permits charging from the grid."""
        entity_id = self._find_entity_id("switch", "em_grid_charge_allowed")
        return self._get_ha_state_bool(entity_id)

    def _max_power(self, direction: str) -> float:
        """The lower of the EM's power limit and the battery's own."""
        limit = self._get_param(f"max_{direction}_power")
        own = (
            self._get_coordinator_metric(MAX_POWER_METRICS[direction], 0) * self._units
        )
        return min(limit, own) if own > 0 else limit

    def _grid_setpoint(self, current: float) -> float:
        """The grid power to steer to, with the battery at `current`."""
        setpoint = self._get_param("grid_setpoint")
        if current < 0 and not self._grid_charge_allowed():
            # Charging toward an import would buy it.
            return min(setpoint, 0.0)
        return setpoint

    def _meter_needs_step(self, p1: float) -> bool:
        """Whether a meter reading is worth a step ahead of the loop: the
        last write has settled and the grid is off its setpoint. A write that
        failed isn't retried sooner than that either."""
        now = dt_util.utcnow()
        settled_at = self._settled_at()
        if settled_at and now < settled_at:
            return False
        if self._tried_at and now < self._tried_at + self._settle_time():
            return False
        return self._off_setpoint(p1, self._commanded_power())

    def _off_setpoint(self, p1: float, current: float) -> bool:
        """Whether the grid is further from its setpoint than the deadband,
        with the battery at `current`."""
        error = abs(p1 - self._grid_setpoint(current))
        return error > self._get_param("regulation_deadband")

    async def _regulate_idle(self, decision: str) -> None:
        """Hold the battery, unless it already is."""
        self._set_decision(decision)
        if self._current_mode != "idle":
            await self._set_mode("idle", immediate=True)

    async def _hold_while_stale(self) -> None:
        """Idle a regulated power: nothing steers it while the data is stale."""
        if self._regulating and self._current_mode != "self_consume":
            await self._regulate_idle("stale")

    async def _regulate(self, soc: float, *, allow_discharge: bool = True) -> None:
        """Steer the battery so the grid meter settles on the grid setpoint.

        The meter already includes what the battery is doing, so its error
        from the setpoint is added to the power already flowing. After a
        write, nothing more changes until the meter has reported a settle
        time later, so one error isn't corrected twice. A command that is no
        longer allowed or is over its limit doesn't count as balanced.
        """
        self._regulating = True
        meter = self._fresh_meter()
        if meter is None:
            await self._regulate_without_meter()
            return
        p1, oldest, newest = meter

        settled_at = self._settled_at()
        commanded = self._commanded_power()
        # The command, not what is delivered: it stays on the battery while
        # nothing flows.
        held = _direction(commanded)
        blocked = bool(commanded) and not self._direction_allowed(
            held, soc, allow_discharge
        )
        if settled_at and not blocked and self._meter_lags(settled_at, oldest, newest):
            return

        current = self._delivered_power(settled_at)
        over_limit = abs(commanded) > self._max_power(held)
        if not blocked and not over_limit and self._is_balanced(p1, current):
            self._set_decision(
                f"grid_regulation_{_direction(current)}"
                if current
                else "grid_regulation_idle"
            )
            return

        target = self._target_power(p1, current)
        direction = _direction(target)
        power = 0
        if self._direction_allowed(direction, soc, allow_discharge):
            power = int(min(abs(target), self._max_power(direction)))
        if power <= self._get_param("regulation_deadband"):
            await self._regulate_idle("grid_regulation_idle")
            return
        if (
            direction == held
            and power > abs(commanded)
            and self._raise_had_no_effect(p1)
        ):
            self._set_decision(f"grid_regulation_{direction}")
            return
        await self._command_power(direction, power)
        after = self._commanded_power()
        if after != commanded:
            added = abs(after) - abs(commanded)
            self._last_raise = (p1, added, dt_util.utcnow()) if added > 0 else None

    async def _regulate_without_meter(self) -> None:
        """Hold the battery while the meter has no recent reading."""
        # An unknown mode may be a power left over from before.
        if self._current_mode not in ("idle", "self_consume"):
            await self._regulate_idle("grid_regulation_no_meter")
        else:
            self._set_decision("grid_regulation_no_meter")

    def _settle_time(self) -> timedelta:
        """How long a write takes to show on the meter."""
        return timedelta(seconds=self._get_param("regulation_settle_time"))

    def _settled_at(self) -> datetime | None:
        """When the last write has had its settle time."""
        if not self._written_at:
            return None
        return self._written_at + self._settle_time()

    def _meter_lags(
        self, settled_at: datetime, oldest: datetime, newest: datetime
    ) -> bool:
        """Whether the meter has yet to show the last write's effect."""
        if newest < settled_at:
            return True
        # Both sensors of a split meter have to show it. One that only
        # reports changes gets a second settle time.
        return oldest < settled_at and dt_util.utcnow() < (
            settled_at + self._settle_time()
        )

    def _is_balanced(self, p1: float, current: float) -> bool:
        """Whether the grid is close enough to its setpoint under a mode that
        regulation knows."""
        if self._current_mode not in ("charge", "discharge", "idle"):
            return False
        return not self._off_setpoint(p1, current)

    def _target_power(self, p1: float, current: float) -> float:
        """The battery power that would put the grid on its setpoint."""
        target = current + (p1 - self._grid_setpoint(current))
        if target < 0 and not self._grid_charge_allowed():
            # Charge from no more than the surplus.
            target = max(target, min(0.0, current + p1))
        return target

    async def _command_power(self, direction: str, power: int) -> None:
        """Command `power`, unless the running command is close enough to it
        and within its limit."""
        self._set_decision(f"grid_regulation_{direction}")
        commanded = abs(self._commanded_power())
        if self._current_mode != direction:
            await self._set_mode(direction, power, immediate=True)
        elif commanded > self._max_power(direction) or abs(
            power - commanded
        ) > self._get_param("regulation_deadband"):
            await self._adjust_power(direction, power, immediate=True)

    async def _end_regulation(self) -> None:
        """Once regulation is switched off, drop the power it left commanded."""
        if not self._regulating or self.regulation_on:
            return
        mode = self._release_mode()
        if mode and not await self._set_mode(mode, immediate=True):
            return
        self._regulating = False

    async def _follow_load(self, soc: float, decision: str) -> None:
        """Cover the house load: by regulating against the meter, or else with
        the battery's own self-consumption, labelled `decision`."""
        if self.regulation_on:
            await self._regulate(soc)
            return
        self._set_decision(decision)
        if self._current_mode != "self_consume":
            await self._set_mode("self_consume")

    async def _async_on_ha_stop(self) -> None:
        """Hold the battery rather than leave a regulated power running."""
        # A running shutdown job isn't removed.
        self._unsub_shutdown = None
        self.stop()
        # Whatever mode is tracked: stopping may have cut off a write that
        # had already reached the battery.
        if self._regulating:
            await self._set_mode("idle", immediate=True)

    # ── Night consumption estimation ────────────────────────────────────

    def _estimate_night_consumption_wh(self) -> float:
        """Estimate energy needed to survive the night (Wh)."""
        avg_load = self._get_param("avg_night_consumption")
        hours_until_solar = self._hours_until_sunrise() + 1.0
        night_hours = 11
        hours_remaining = min(hours_until_solar, night_hours)
        wh_needed = avg_load * hours_remaining
        buffer_pct = self._get_param("night_buffer_pct") / 100
        wh_needed *= 1 + buffer_pct
        return wh_needed

    def _soc_needed_for_night(self) -> float:
        """Calculate the SOC percentage needed to survive the night."""
        wh_needed = self._estimate_night_consumption_wh()
        capacity = self._get_param("battery_capacity_wh")
        # Read soc_min from EXISTING protection number entity
        soc_min = self._get_protection_param("soc_min", 20)
        if capacity <= 0:
            capacity = 10000
        soc_pct_needed = (wh_needed / capacity) * 100
        return soc_min + soc_pct_needed

    # ── Solar forecast helpers ──────────────────────────────────────────

    def _get_forecast_remaining_wh(self) -> float:
        """Get remaining solar forecast for today in Wh."""
        remaining_kwh = self._get_ha_state_float(self._forecast_entity, 0)
        return remaining_kwh * 1000

    def _solar_will_cover_charge(self, target_soc: float) -> bool:
        """Check if forecasted solar can charge battery to target SOC."""
        current_soc = self._get_soc()
        capacity = self._get_param("battery_capacity_wh")
        wh_needed = capacity * (target_soc - current_soc) / 100
        if wh_needed <= 0:
            return True

        forecast_wh = self._get_forecast_remaining_wh()
        if forecast_wh > 0:
            usable_forecast = forecast_wh * 0.6
            return usable_forecast >= wh_needed

        # No forecast — estimate from current solar and time to sunset
        solar_now = self._get_solar()
        hours_to_sunset = self._hours_until_sunset()
        if hours_to_sunset <= 0 or solar_now <= 100:
            return False

        avg_night_load = self._get_param("avg_night_consumption")
        estimated_solar_wh = (solar_now / 2) * hours_to_sunset
        usable_wh = (estimated_solar_wh - avg_night_load * hours_to_sunset) * 0.8
        return usable_wh >= wh_needed

    # ── Battery energy calculation ──────────────────────────────────────

    def battery_energy_available_wh(self) -> float:
        """Calculate available battery energy above soc_min in Wh."""
        soc = self._get_soc()
        # Read soc_min from EXISTING protection number entity
        soc_min = self._get_protection_param("soc_min", 20)
        capacity = self._get_param("battery_capacity_wh")
        usable_pct = max(0, soc - soc_min)
        return capacity * usable_pct / 100

    # ── Main decision engine ────────────────────────────────────────────

    async def _make_decision(self) -> None:
        """Core decision logic, run by the loop every EM_LOOP_INTERVAL seconds
        and by the fast paths.

        Priority order:
          1. Safety: SOC below minimum -> emergency charge
          2. Safety: SOC above maximum -> forced discharge
          3. Sustained high load -> battery assist or idle
          4. Night -> self_consume until soc_min, then idle
          4b. Night preservation -> idle if SOC <= night target
          5. Solar optimization -> self_consume first, charge on sustained export
        """
        # Read soc_min/soc_max from EXISTING protection number entities
        solar = self._get_solar()
        s = DecisionState(
            soc=self._get_soc(),
            solar=solar,
            p1=self._get_p1(),
            home_load=self._get_home_load(),
            soc_min=self._get_protection_param("soc_min", 20),
            soc_max=self._get_protection_param("soc_max", 90),
            max_charge=self._get_param("max_charge_power"),
            max_discharge=self._get_param("max_discharge_power"),
            is_night=self._is_night(),
            solar_producing=solar > 50,
            night_soc_target=self._soc_needed_for_night(),
        )

        _LOGGER.debug(
            "EM TICK: SOC=%.0f%% P1=%.0fW solar=%.0fW load=%.0fW "
            "night=%s night_target=%.0f%%",
            s.soc,
            s.p1,
            s.solar,
            s.home_load,
            s.is_night,
            s.night_soc_target,
        )

        await self._end_regulation()

        # PRIORITY 1 & 2: SOC safety limits
        if await self._check_soc_limits(s):
            return

        # PRIORITY 2b: Export limiting
        if await self._check_export_limit(s):
            return

        # PRIORITY 3: Sustained high load
        if await self._check_high_load(s):
            return

        # PRIORITY 4 & 4b: Night mode
        if await self._check_night(s):
            return

        # Grid regulation covers solar too, sizing the battery against the
        # same meter.
        if self.regulation_on:
            await self._regulate(s.soc)
            return

        # PRIORITY 5: Solar optimization
        if await self._check_solar(s):
            return

        # ── DEFAULT: self_consume as safe fallback ─────────────────────
        self._set_decision("idle_default")
        if self._should_return_to_self_consume():
            await self._set_mode("self_consume")

    async def _handle_low_soc(self, s: DecisionState) -> None:
        """SOC at/below minimum: emergency solar charge, grid-charge
        fallback, or idle.
        """
        if s.solar_producing:
            charge_target = min(s.solar - 50, s.max_charge)
            charge_target = max(charge_target, 300)
            # Absorb grid export: if P1 negative, increase charge to
            # capture excess solar instead of wasting it to grid
            if s.p1 < 0:
                charge_target = min(charge_target + abs(int(s.p1)), int(s.max_charge))
            self._set_decision("emergency_solar_charge")
            if self._current_mode != "charge":
                await self._set_mode("charge", int(charge_target))
            else:
                await self._adjust_power("charge", int(charge_target))
            return

        if self._grid_charge_allowed():
            grid_charge_w = min(2000, int(s.max_charge))
            self._set_decision("grid_charge_emergency")
            if self._current_mode != "charge":
                await self._set_mode("charge", grid_charge_w)
            else:
                await self._adjust_power("charge", grid_charge_w)
            return

        self._set_decision("low_soc_idle")
        if self._current_mode != "idle":
            await self._set_mode("idle")

    async def _check_soc_limits(self, s: DecisionState) -> bool:
        """PRIORITY 1 & 2: SOC safety limits. Returns True if handled.

        SOC counts as low until battery protection's low-SOC hold ends, so
        both recover at the same threshold.
        """
        regulating = self.regulation_on
        if s.soc <= s.soc_min or self._protection_holds_low_soc():
            # Regulation still takes up a surplus, and won't discharge.
            if regulating and not self._grid_charge_allowed():
                return False
            await self._handle_low_soc(s)
            return True

        # Regulation only stops charging above the maximum.
        if s.soc > s.soc_max and not regulating:
            discharge_w = max(s.p1, 1000)
            discharge_w = min(discharge_w, s.max_discharge)
            self._set_decision("forced_discharge_over_max")
            if self._current_mode != "discharge":
                await self._set_mode("discharge", int(discharge_w))
            else:
                await self._adjust_power("discharge", int(discharge_w))
            return True

        return False

    async def _handle_export_exceeded(
        self, s: DecisionState, max_export: float
    ) -> None:
        """Export exceeds the configured limit: charge to absorb excess if
        the battery has room, else curtail PV via peak shaving stop.
        """
        if s.soc < s.soc_max:
            # Battery has room — charge to absorb excess
            if self._pv_curtailed:
                await self._release_pv_curtailment()
            excess = abs(s.p1) - max_export
            charge_target = min(excess, s.max_charge)
            charge_target = max(charge_target, 300)
            self._set_decision("export_limit_charge")
            if self._current_mode != "charge":
                await self._set_mode("charge", int(charge_target))
            else:
                await self._adjust_power("charge", int(charge_target))
            return

        # Battery full — curtail PV via peak shaving stop
        self._set_decision("export_limit_pv_curtail")
        if not self._pv_curtailed:
            await self._set_peak_shaving("stop")

    async def _check_export_limit(self, s: DecisionState) -> bool:
        """PRIORITY 2b: Export limiting (single-phase only). Returns True if handled.

        Only applies to single-phase devices with peak shaving support
        (controlId 1021). Uses battery charge to absorb excess when SOC
        allows, and PV curtailment (stop/hold) when battery is full.
        Three-phase devices rely on existing mode controls instead.
        """
        if not self._has_peak_shaving():
            return False

        export_limit_entity = self._find_entity_id("switch", "em_export_limiting")
        if not self._get_ha_state_bool(export_limit_entity, False):
            if self._pv_curtailed:
                await self._release_pv_curtailment()
            return False

        max_export = self._get_param("max_grid_export")
        if max_export <= 0:
            if self._pv_curtailed:
                await self._release_pv_curtailment()
            return False

        # Without a meter reading there is no knowing that export is back
        # within the limit, so any curtailment stays.
        if self._read_p1() is None:
            return False

        # P1 negative = exporting; check if export exceeds limit
        if s.p1 < -max_export:
            await self._handle_export_exceeded(s, max_export)
            return True

        # Export within limit — release curtailment if active
        if self._pv_curtailed:
            self._set_decision("export_limit_pv_resume")
            await self._release_pv_curtailment()
            return True

        # Were charging due to export limit but export is now within limit.
        # (Reaching this point already proves s.p1 >= -max_export — the
        # `s.p1 < -max_export` branch above always returns.)
        if (
            self._current_mode == "charge"
            and self._last_decision == "export_limit_charge"
        ):
            self._set_decision("export_limit_ok")
            await self._set_mode("self_consume")
            return True

        return False

    async def _check_high_load(self, s: DecisionState) -> bool:
        """PRIORITY 3: Sustained high load. Returns True if handled."""
        # Check if high load feature is enabled by the user
        high_load_entity = self._find_entity_id("switch", "em_high_load_battery_assist")
        high_load_assist = self._get_ha_state_bool(high_load_entity, False)
        if not high_load_assist:
            return False

        high_load_threshold = self._get_param("high_load_threshold")

        if s.home_load > high_load_threshold:
            high_load_wh = s.max_discharge * 0.5
            capacity = self._get_param("battery_capacity_wh")
            soc_cost = (high_load_wh / capacity) * 100 if capacity > 0 else 100

            if (s.soc - soc_cost) > s.night_soc_target:
                await self._follow_load(s.soc, "high_load_battery_assist")
            else:
                self._set_decision("high_load_grid_only")
                if self._current_mode != "idle":
                    await self._set_mode("idle")
            return True

        return False

    async def _check_night(self, s: DecisionState) -> bool:
        """PRIORITY 4 & 4b: Night mode. Returns True if handled."""
        # Check if night mode feature is enabled by the user
        night_mode_entity = self._find_entity_id("switch", "em_night_mode")
        if not self._get_ha_state_bool(night_mode_entity, False):
            return False

        if not s.solar_producing and s.is_night:
            if s.soc > s.soc_min:
                await self._follow_load(s.soc, "night_self_consume")
            elif self.regulation_on:
                await self._regulate(s.soc, allow_discharge=False)
            else:
                self._set_decision("night_reserve_hold")
                if self._current_mode != "idle":
                    await self._set_mode("idle")
            return True

        # Night battery preservation during daytime
        if self._should_preserve_night_battery(s):
            if self.regulation_on:
                await self._regulate(s.soc, allow_discharge=False)
                return True
            self._set_decision("night_preserve_idle")
            if self._current_mode != "idle":
                await self._set_mode("idle")
            return True

        return False

    def _should_preserve_night_battery(self, s: DecisionState) -> bool:
        """Whether daytime SOC should be preserved for the coming night."""
        # Regulation holds the meter near its setpoint, so the grid power
        # says nothing about whether the battery is needed.
        importing = self.regulation_on or (s.p1 > 0 and self.p1_avg > 0)
        return (
            not s.is_night
            and s.soc <= s.night_soc_target
            and importing
            and not self._solar_will_cover_charge(s.night_soc_target)
        )

    async def _check_solar(self, s: DecisionState) -> bool:
        """PRIORITY 5: Solar optimization. Returns True if handled."""
        if s.solar_producing and s.soc < s.soc_max:
            await self._solar_charge_logic(s)
            return True

        if s.solar_producing and s.soc >= s.soc_max:
            self._set_decision("solar_battery_full")
            if self._current_mode != "self_consume":
                await self._set_mode("self_consume")
            return True

        return False

    async def _solar_charge_logic(self, s: DecisionState) -> None:
        """Solar charge entry/exit and power tuning logic."""
        min_solar_for_charge = self._get_param("min_solar_for_charge")
        charge_margin = self._get_param("charge_margin")
        charge_entry_threshold = self._get_param("charge_entry_threshold")
        charge_reentry_delay = self._get_param("charge_reentry_delay")
        readings_needed = max(int(charge_reentry_delay / 15 / 3), 2)

        # After a bottomout exit, double the readings needed
        bottomout_cooldown = self._get_param("bottomout_cooldown")
        if (time.monotonic() - self._last_bottomout_exit) < bottomout_cooldown:
            readings_needed = readings_needed * 2

        # Sunset urgency
        hours_to_sunset = self._hours_until_sunset()
        sunset_urgent = False
        if hours_to_sunset < 4 and s.soc < s.night_soc_target:
            if not self._solar_will_cover_charge(s.night_soc_target):
                sunset_urgent = True
                charge_entry_threshold = max(charge_entry_threshold // 2, 100)
                readings_needed = max(readings_needed // 2, 1)
                min_solar_for_charge = max(min_solar_for_charge - 300, 200)

        sc = SolarConfig(
            min_solar_for_charge=min_solar_for_charge,
            charge_margin=charge_margin,
            charge_entry_threshold=charge_entry_threshold,
            readings_needed=readings_needed,
            sunset_urgent=sunset_urgent,
        )

        if self._current_mode != "charge":
            await self._solar_entry_logic(s, sc)
        else:
            await self._solar_tune_logic(s, sc)

    async def _solar_entry_logic(
        self,
        s: DecisionState,
        sc: SolarConfig,
    ) -> None:
        """Handle charge entry decision when not currently charging."""
        if s.solar < sc.min_solar_for_charge:
            self._set_decision("solar_self_consume")
            if self._current_mode != "self_consume":
                await self._set_mode("self_consume")
            self._charge_entry_export_count = 0

        elif s.p1 < -sc.charge_entry_threshold:
            await self._handle_solar_export_threshold(s, sc)
        else:
            self._charge_entry_export_count = 0
            self._set_decision("solar_self_consume")
            if self._current_mode != "self_consume":
                await self._set_mode("self_consume")

    async def _handle_solar_export_threshold(
        self, s: DecisionState, sc: SolarConfig
    ) -> None:
        """Export has exceeded the charge-entry threshold: charge once
        enough consecutive readings confirm it, else wait.
        """
        self._charge_entry_export_count += 1
        if (
            self._charge_entry_export_count >= sc.readings_needed
            and s.solar >= sc.min_solar_for_charge
        ):
            charge_target = min(abs(s.p1) - sc.charge_margin - 100, s.solar - 500)
            charge_target = min(charge_target, s.max_charge)
            charge_target = max(charge_target, 300)
            decision = "pre_night_charge" if sc.sunset_urgent else "solar_charge"
            self._set_decision(decision)
            if await self._set_mode("charge", int(charge_target)):
                self._charge_entry_export_count = 0
        else:
            self._set_decision("solar_export_waiting")
            if self._current_mode != "self_consume":
                await self._set_mode("self_consume")

    async def _solar_tune_logic(
        self,
        s: DecisionState,
        sc: SolarConfig,
    ) -> None:
        """Fine-tune charge power when already in charge mode."""
        current_charge = self._get_current_power_setting("charge")
        solar_cap = max(s.solar - sc.charge_margin, 100)

        if s.solar < sc.min_solar_for_charge - 150:
            self._set_decision("solar_self_consume")
            self._last_charge_exit = time.monotonic()
            self._charge_entry_export_count = 0
            self._charge_bottomout_count = 0
            await self._set_mode("self_consume")

        elif s.p1 > sc.charge_margin:
            await self._solar_reduce_charge(
                s.p1, current_charge, solar_cap, sc.charge_margin
            )

        elif s.p1 < -(sc.charge_margin + 100):
            # Exporting too much — increase charge
            # Decrement bottomout counter (don't fully reset — volatile P1
            # can briefly dip negative between import spikes)
            self._charge_bottomout_count = max(0, self._charge_bottomout_count - 1)
            excess_export = abs(s.p1) - sc.charge_margin
            charge_target = current_charge + excess_export
            charge_target = min(charge_target, s.max_charge)
            charge_target = min(charge_target, solar_cap)
            self._set_decision("solar_charge")
            await self._adjust_power("charge", int(charge_target))
        else:
            # P1 within target range — balanced
            self._charge_bottomout_count = max(0, self._charge_bottomout_count - 1)
            self._set_decision("solar_charge")

    async def _solar_reduce_charge(
        self,
        p1,
        current_charge,
        solar_cap,
        charge_margin,
    ) -> None:
        """Reduce charge power when importing from grid.

        Uses dampened reduction: max 50% cut per tick to avoid volatile P1
        spikes crashing charge power from high values to 100W in one step.
        """
        desired_reduction = p1 + charge_margin
        max_step = max(current_charge * 0.5, 200)
        actual_reduction = min(desired_reduction, max_step)
        charge_target = current_charge - actual_reduction
        charge_target = min(charge_target, solar_cap)
        charge_target = max(charge_target, 100)

        if charge_target <= 100:
            self._charge_bottomout_count += 1
            if self._charge_bottomout_count >= 5:
                self._set_decision("solar_self_consume")
                self._last_charge_exit = time.monotonic()
                self._last_bottomout_exit = time.monotonic()
                self._charge_entry_export_count = 0
                self._charge_bottomout_count = 0
                await self._set_mode("self_consume")
            else:
                self._set_decision("solar_charge_reduced")
                await self._adjust_power("charge", 100)
        else:
            self._charge_bottomout_count = 0
            self._set_decision("solar_charge")
            await self._adjust_power("charge", int(charge_target))

    def _set_decision(self, decision: str) -> None:
        """Update the current decision label."""
        if decision != self._last_decision:
            _LOGGER.debug(
                "EM %s: Decision %s -> %s",
                mask_sn(self._sn),
                self._last_decision,
                decision,
            )
        self._last_decision = decision
        self._notify_sensors()

    # ── Callbacks ───────────────────────────────────────────────────────

    @property
    def _stale_issue_id(self) -> str:
        return f"em_stale_data_{self._coordinator.entry.entry_id}"

    def _stale_after(self) -> timedelta:
        """How old the last good poll may be before the EM stops acting on it:
        STALE_POLLS poll intervals, and at least STALE_MIN_AGE."""
        interval = self._coordinator.update_interval or STALE_MIN_AGE
        return max(interval * STALE_POLLS, STALE_MIN_AGE)

    def _data_age(self) -> timedelta:
        """How old the last good poll is; since the engine started, until
        there is one."""
        last_success = (
            self._coordinator.hyxi_metadata.get("last_success") or self._started_at
        )
        return dt_util.utcnow() - last_success

    def _clear_stale(self) -> None:
        """Leave the stale state and remove its repair issue."""
        self._stale = False
        ir.async_delete_issue(self._hass, DOMAIN, self._stale_issue_id)

    def _check_stale(self) -> bool:
        """Whether the coordinator's data is too old to act on. Raises a repair
        issue when it becomes stale and removes it once data is fresh again."""
        age = self._data_age()
        stale = age > self._stale_after()
        if stale and not self._stale:
            _LOGGER.warning(
                "EM %s: no fresh data for %.0f min; pausing until it returns",
                mask_sn(self._sn),
                age.total_seconds() / 60,
            )
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._stale_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="em_stale_data",
                translation_placeholders={"entry": self._coordinator.entry.title},
            )
            self._set_decision("stale")
        elif not stale and self._stale:
            _LOGGER.info("EM %s: fresh data again; resuming", mask_sn(self._sn))
            self._clear_stale()
        self._stale = stale
        return stale

    def _switched_off(self) -> bool:
        """Whether the EM's own em_enabled switch is off."""
        em_entity = self._find_entity_id("switch", "em_enabled")
        return bool(em_entity) and not self._get_ha_state_bool(em_entity, True)

    @callback
    def _loop_tick(self, now) -> None:
        """Decision loop timer callback: take a step, or another once the
        running one finishes."""
        if self._enabled:
            self._decisions.request()

    async def _async_step(self) -> None:
        """Force self_consume if switched off, pause on stale data, or
        decide."""
        # Switched off: force self_consume, whether or not data is fresh.
        if self._switched_off():
            if self._stale:
                self._clear_stale()
            self._set_decision("disabled")
            if mode := self._release_mode():
                _LOGGER.info(
                    "EM: Disabled — forcing %s from %s for %s",
                    mode,
                    self._current_mode,
                    mask_sn(self._sn),
                )
                try:
                    await self._set_mode(mode)
                except Exception:  # pylint: disable=broad-exception-caught
                    _LOGGER.debug("EM: Failed to force %s on disable", mode)
            return

        if self._check_stale():
            await self._hold_while_stale()
            return
        await self._async_decide_or_fall_back()
        await self._sleep_if_idle()

    async def _sleep_if_idle(self) -> None:
        """Put a battery that has been idle long enough to sleep, if "Sleep
        when idle" is on. The client wakes it for the next mode that needs
        it."""
        if self.dry_run or self._current_mode != "idle":
            return
        entity_id = self._find_entity_id("switch", "em_sleep_when_idle")
        if not entity_id or not self._get_ha_state_bool(entity_id, False):
            return
        client: Any = self._coordinator.client
        # The client's idle time also covers commands sent past the EM.
        if (
            client.asleep
            or client.idle_since is None
            or time.monotonic() - client.idle_since < SLEEP_AFTER_IDLE_SECONDS
        ):
            return
        try:
            await client.sleep(self._sn)
        except HyxiApiClient.ControlError as err:
            _LOGGER.warning("EM: Failed to put %s to sleep: %s", mask_sn(self._sn), err)
            return
        self._last_action = "sleep"
        _LOGGER.info("EM: %s idle, put to sleep", mask_sn(self._sn))
        self._notify_sensors()

    async def _async_decide_or_fall_back(self) -> None:
        """Make a decision; on any failure, fall back to self_consume."""
        try:
            async with asyncio.timeout(DECISION_TIMEOUT):
                await self._make_decision()
        except Exception:  # pylint: disable=broad-exception-caught
            if self._decision_failing:
                _LOGGER.debug("EM: Decision loop error", exc_info=True)
            else:
                _LOGGER.exception("EM: Decision loop error")
            self._decision_failing = True
            self._set_decision("error")
            if self._current_mode == "self_consume":
                return
            # Safe fallback
            try:
                await self._set_mode("self_consume")
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.debug("EM: Fallback self_consume also failed")
        else:
            self._decision_failing = False

    @callback
    def _on_p1_change(self, _event) -> None:
        """Handle P1 state changes — update rolling average and high-load fast-path."""
        value = self._read_p1()
        if value is None:
            return

        if self._enabled and self.regulation_on and self._meter_needs_step(value):
            self._decisions.request()

        now = time.monotonic()
        self._p1_buffer.append((now, value))

        # Trim buffer to configurable window
        window = self._get_param("p1_smoothing_period") or _P1_SMOOTHING_DEFAULT
        cutoff = now - window
        while self._p1_buffer and self._p1_buffer[0][0] < cutoff:
            self._p1_buffer.popleft()

        # High-load fast-path: if home_load exceeds threshold, run decision immediately
        if not self._enabled:
            return

        home_load = self._get_home_load()
        threshold = self._get_param("high_load_threshold")
        if home_load > threshold:
            now = time.monotonic()
            if now - self._last_fast_path_trigger >= 15:
                self._last_fast_path_trigger = now
                self._decisions.request()

    @callback
    def _on_soc_change(self, event) -> None:
        """Handle SOC changes — low-SOC fast-path."""
        if not self._enabled:
            return

        soc = _state_float(event.data.get("new_state"))
        if soc is None:
            return

        soc_min = self._get_protection_param("soc_min", 20)
        if soc < soc_min:
            now = time.monotonic()
            if now - self._last_fast_path_trigger >= 15:
                self._last_fast_path_trigger = now
                self._decisions.request()

    @callback
    def _update_night_estimate(self, now) -> None:
        """Hourly night consumption update — EMA from P1 readings at night."""
        if not self._enabled:
            return

        hour = dt_util.now().hour
        if 21 <= hour or hour < 6:
            current_p1 = self._get_p1()
            if self._regulating:
                # The meter no longer shows what the battery covers.
                current_p1 += self._commanded_power()
            if current_p1 > 0:
                prev = self._get_param("avg_night_consumption")
                new_avg = prev * 0.9 + current_p1 * 0.1
                # Clamp to and quantize onto the entity's own declared
                # range/step -- an unbounded P1 spike (e.g. a large
                # appliance) shouldn't push the stored estimate outside
                # what the number entity's slider (and a human editing it)
                # could ever produce.
                new_avg = round(new_avg / AVG_NIGHT_CONSUMPTION_STEP)
                new_avg *= AVG_NIGHT_CONSUMPTION_STEP
                new_avg = max(
                    AVG_NIGHT_CONSUMPTION_MIN, min(new_avg, AVG_NIGHT_CONSUMPTION_MAX)
                )
                self._set_param("avg_night_consumption", new_avg)
                _LOGGER.info(
                    "EM: Night consumption estimate: %.0fW (sample: %.0fW)",
                    new_avg,
                    current_p1,
                )
