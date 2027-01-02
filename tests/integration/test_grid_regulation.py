"""Grid regulation: the Energy Manager driving a HALO from the grid meter."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from hyxi_cloud_api import HyxiApiClient
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hyxi_cloud.const import (
    CONF_EM_BATTERY_CAPACITY,
    CONF_EM_BATTERY_OVERRIDE,
    CONF_EM_DRY_RUN,
    CONF_EM_ENABLED,
    CONF_EM_INVERTER_SN,
    CONF_EM_P1_ENTITY,
    CONF_MODBUS_FAMILY,
    CONF_PARALLEL_UNITS,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_MODBUS,
    device_unique_id,
    supports_grid_regulation,
)
from custom_components.hyxi_cloud.engine import EMEntityConfig, EnergyManagerEngine
from tests.integration.entries import lookup_entity_id
from tests.integration.test_modbus import _modbus_entry, _seeded_connection

METER = "sensor.p1_meter"


def _protection(rig, *, holds=False, block_charge=False, block_discharge=False):
    protection = MagicMock()
    protection.holds_low_soc = holds
    protection.superseded.return_value = False
    protection.should_block_manual_charge.return_value = block_charge
    protection.should_block_manual_discharge.return_value = block_discharge
    rig.coordinator.protection_controllers["SN123"] = protection


async def _cut_off_write(rig):
    """A discharge command cut off while it was being sent."""
    rig.coordinator.client.set_mode_discharge.side_effect = asyncio.CancelledError
    rig.load = 800
    with pytest.raises(asyncio.CancelledError):
        await rig.step()


class Rig:
    """An engine, a battery that does what it is told, and a meter showing the
    house load less what the battery delivers."""

    def __init__(self, hass: HomeAssistant, freezer):
        self.hass = hass
        self.freezer = freezer
        self.load = 0.0
        self.battery = 0.0  # positive discharging
        self.limit = None  # the most the battery really delivers
        self.read_limit = None  # the same, for only the unit that is read
        self.units = 1  # all following a command sent to the one
        self.writes: list[tuple[str, int]] = []
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_TRANSPORT: TRANSPORT_MODBUS, CONF_MODBUS_FAMILY: "halo"},
            options={
                CONF_EM_ENABLED: True,
                CONF_EM_INVERTER_SN: "SN123",
                CONF_EM_P1_ENTITY: METER,
            },
        )
        entry.add_to_hass(hass)
        coordinator = MagicMock()
        coordinator.entry = entry
        coordinator.protection_controllers = {}
        coordinator.update_interval = timedelta(seconds=15)
        coordinator.hyxi_metadata = {"last_success": dt_util.utcnow()}
        coordinator.data = {
            "SN123": {
                "model": "HYX-MS3000AC",
                "device_type_code": "MICRO_STORAGE_ALL_IN_ONE",
                "metrics": {"batSoc": "50"},
            }
        }
        client = AsyncMock()
        client.asleep = False
        client.set_mode_charge.side_effect = lambda _sn, w: self._command("charge", w)
        client.set_mode_discharge.side_effect = lambda _sn, w: self._command(
            "discharge", w
        )
        client.set_mode_idle.side_effect = lambda _sn: self._command("idle", 0)
        client.set_mode_self_consume.side_effect = lambda _sn: self._command(
            "self_consume", 0
        )
        coordinator.client = client
        self.coordinator = coordinator
        self.metrics = coordinator.data["SN123"]["metrics"]
        self.engine = EnergyManagerEngine(
            hass, coordinator, EMEntityConfig(sn="SN123", p1_entity=METER)
        )
        self.set("switch", "em_active_grid_regulation", "on")
        self.set("number", "soc_min", "20")
        self.set("number", "soc_max", "90")

    def _command(self, mode: str, watts: int) -> dict:
        self.writes.append((mode, watts))
        sign = {"charge": -1, "discharge": 1}.get(mode, 0)
        power = watts if self.limit is None else min(watts, self.limit)
        read = power if self.read_limit is None else min(power, self.read_limit)
        self.battery = sign * (read + power * (self.units - 1))
        if self.units > 1:
            self.metrics["batP"] = read
        return {}

    def set(self, domain: str, key: str, value: str) -> None:
        """Set one of the device's entities, registering it first."""
        entry = er.async_get(self.hass).async_get_or_create(
            domain,
            DOMAIN,
            device_unique_id(self.coordinator.entry, "SN123", key),
        )
        self.hass.states.async_set(entry.entity_id, value)

    def read_meter(self) -> None:
        self.hass.states.async_set(
            METER, str(self.load - self.battery), force_update=True
        )

    async def step(self, seconds: float = 16, *, battery_read: bool = True) -> None:
        """Let time pass, take a meter reading and make a decision."""
        self.freezer.tick(timedelta(seconds=seconds))
        self.coordinator.hyxi_metadata["last_success"] = dt_util.utcnow()
        if battery_read:
            self.metrics["_battery_read_at"] = dt_util.utcnow().timestamp()
        self.read_meter()
        await self.engine._make_decision()


@pytest.fixture
def rig(hass: HomeAssistant, freezer) -> Rig:
    hass.states.async_set("sun.sun", "below_horizon", {"elevation": -10.0})
    return Rig(hass, freezer)


async def test_covers_the_load_and_settles(rig: Rig):
    """The battery takes up the load, then writes nothing while the meter is
    at the setpoint."""
    rig.load = 800
    await rig.step()
    assert rig.writes == [("discharge", 750)]  # 50 W setpoint
    await rig.step()
    await rig.step()
    assert rig.writes == [("discharge", 750)]
    assert rig.engine.decision == "grid_regulation_discharge"


async def test_load_steps_are_added_to_what_already_flows(rig: Rig):
    """Each correction is an adjustment, and a gone load ends the discharge at
    once instead of exporting through the usual cooldowns."""
    rig.load = 800
    await rig.step()
    rig.load = 2000
    await rig.step()
    assert rig.writes[-1] == ("discharge", 1950)
    rig.load = 0
    await rig.step()
    assert rig.writes[-1] == ("idle", 0)
    rig.load = 500
    await rig.step()
    assert rig.writes[-1] == ("discharge", 450)


async def test_one_error_is_not_corrected_twice(rig: Rig):
    """A reading taken before the settle time passed changes nothing."""
    rig.load = 800
    await rig.step()
    rig.battery = 0  # the battery hasn't reacted yet
    await rig.step(seconds=3)
    assert rig.writes == [("discharge", 750)]


async def test_surplus_charges_without_importing_up_to_the_setpoint(rig: Rig):
    """With grid charging off, export is absorbed but nothing is bought."""
    rig.load = -1000
    await rig.step()
    assert rig.writes == [("charge", 1000)]
    await rig.step()
    assert rig.writes == [("charge", 1000)]


async def test_grid_charging_allowed_holds_the_setpoint(rig: Rig):
    rig.set("switch", "em_grid_charge_allowed", "on")
    rig.load = -1000
    await rig.step()
    assert rig.writes == [("charge", 1050)]


async def test_missing_or_old_meter_reading_holds_the_battery(rig: Rig):
    """Without a reading the battery goes idle rather than keep its power."""
    rig.load = 800
    await rig.step()
    rig.hass.states.async_set(METER, "unavailable")
    await rig.engine._make_decision()
    assert rig.writes[-1] == ("idle", 0)
    assert rig.engine.decision == "grid_regulation_no_meter"

    await rig.step()
    rig.freezer.tick(timedelta(seconds=61))
    await rig.engine._make_decision()
    assert rig.writes[-1] == ("idle", 0)
    assert rig.engine.decision == "grid_regulation_no_meter"
    count = len(rig.writes)
    await rig.engine._make_decision()
    assert len(rig.writes) == count


@pytest.mark.parametrize(
    ("soc", "load", "allowed"),
    [("10", 800, False), ("95", -1000, False), ("95", 800, True)],
)
async def test_stays_inside_the_soc_limits(rig: Rig, soc, load, allowed):
    """No discharge at the minimum, no charge above the maximum, and above the
    maximum the load is still covered without a forced discharge."""
    rig.metrics["batSoc"] = soc
    rig.load = load
    await rig.step()
    if allowed:
        assert rig.writes == [("discharge", 750)]
    else:
        assert [mode for mode, _ in rig.writes] == ["idle"]


async def test_protection_blocks_without_waiting_for_the_settle_time(rig: Rig):
    rig.load = 800
    await rig.step()
    _protection(rig, block_discharge=True)
    await rig.step(seconds=1)
    assert rig.writes[-1] == ("idle", 0)


async def test_power_limits_and_a_battery_delivering_less(rig: Rig):
    """The command is capped at the battery's own limit, and corrections start
    from what it really delivers when that is much less."""
    rig.metrics["maxDischargePower"] = 3000
    rig.load = 8000
    await rig.step()
    assert rig.writes == [("discharge", 3000)]

    rig.limit = 1000
    rig.battery = 1000
    rig.metrics["batP"] = -1000  # either sign
    rig.load = 1500
    await rig.step()
    assert rig.writes[-1] == ("discharge", 1450)


@pytest.mark.parametrize(("load", "mode"), [(2050, "discharge"), (-2000, "charge")])
async def test_a_lowered_power_limit_applies_to_a_balanced_grid(rig: Rig, load, mode):
    rig.set("switch", "em_grid_charge_allowed", "on")
    rig.load = load
    await rig.step()
    power = rig.writes[-1][1]
    await rig.step()
    assert rig.writes == [(mode, power)]

    # Less than the deadband under the command, so only the limit moves it.
    rig.set("number", f"em_max_{mode}_power", str(power - 20))
    await rig.step()
    assert rig.writes[-1] == (mode, power - 20)
    await rig.step()
    assert len(rig.writes) == 2


async def test_a_blocked_command_is_dropped_though_nothing_flows(rig: Rig):
    """A discharge the battery isn't delivering is still on it, so it goes once
    discharging isn't allowed, even with the grid at its setpoint."""
    rig.load = 1050
    await rig.step()
    rig.limit = 0
    rig.battery = 0
    rig.metrics["batP"] = 0
    rig.load = 50
    _protection(rig, block_discharge=True)
    await rig.step()
    assert rig.writes[-1] == ("idle", 0)


async def test_a_battery_reading_from_before_the_command_is_not_used(rig: Rig):
    """A poll can succeed without the battery block, so its old 0 W mustn't
    replace the commanded power."""
    rig.load = 1050
    await rig.step()
    rig.metrics["batP"] = 0
    rig.load = 2050
    await rig.step(battery_read=False)
    assert rig.writes[-1] == ("discharge", 2000)


async def test_switching_off_returns_to_self_consume(rig: Rig):
    rig.load = 800
    await rig.step()
    rig.set("switch", "em_active_grid_regulation", "off")
    await rig.engine._make_decision()
    assert rig.writes[-1][0] == "self_consume"
    assert rig.engine._regulating is False


async def test_night_reserve_is_kept_while_surplus_still_charges(rig: Rig):
    """Below the night's need by day, the battery isn't discharged."""
    rig.set("switch", "em_night_mode", "on")
    rig.hass.states.async_set("sun.sun", "above_horizon", {"elevation": 10.0})
    rig.metrics["batSoc"] = "25"
    rig.load = 800
    await rig.step()
    assert [mode for mode, _ in rig.writes] == ["idle"]
    rig.load = -600
    await rig.step()
    assert rig.writes[-1] == ("charge", 600)


async def test_meter_changes_drive_it(rig: Rig):
    """A meter reading starts a step without waiting for the loop."""
    rig.engine.start()
    rig.load = 800
    rig.read_meter()
    await rig.hass.async_block_till_done()
    assert rig.writes == [("discharge", 750)]
    assert rig.engine.status == "running"

    # Neither a reading inside the settle time nor one on target asks for a
    # step.
    assert rig.engine._meter_needs_step(800) is False
    rig.freezer.tick(timedelta(seconds=16))
    assert rig.engine._meter_needs_step(50) is False
    assert rig.engine._meter_needs_step(800) is True
    rig.engine.stop()


@pytest.mark.parametrize("tracked", ["discharge", "idle"])
async def test_shutdown_holds_the_battery_before_the_bus_closes(rig: Rig, tracked):
    """Idle is sent before the stop event, on which the Modbus connection
    closes, and whatever mode is tracked."""
    bus_open = [True]

    def close(_event) -> None:
        bus_open[0] = False

    rig.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, close)
    rig.engine.start()
    rig.load = 800
    await rig.step()
    rig.engine._current_mode = tracked
    sent_open = []
    rig.coordinator.client.set_mode_idle.side_effect = lambda _sn: (
        sent_open.append(bus_open[0]) or {}
    )

    await rig.hass.async_stop(force=True)

    assert sent_open == [True]


async def test_protection_blocks_charging(rig: Rig):
    _protection(rig, block_charge=True)
    rig.load = -1000
    await rig.step()
    assert [mode for mode, _ in rig.writes] == ["idle"]


async def test_a_deficit_beyond_the_limit_writes_once(rig: Rig):
    """Already at the limit, there is nothing new to send."""
    rig.metrics["maxDischargePower"] = 1000
    rig.load = 5000
    await rig.step()
    await rig.step()
    assert rig.writes == [("discharge", 1000)]


async def test_switching_off_retries_a_failed_write(rig: Rig):
    rig.load = 800
    await rig.step()
    rig.set("switch", "em_active_grid_regulation", "off")
    client = rig.coordinator.client
    client.set_mode_self_consume.side_effect = HyxiApiClient.ControlError("bus")
    await rig.engine._make_decision()
    assert rig.engine._regulating is True


async def test_night_mode_regulates_and_learns_the_house_load(rig: Rig):
    """Night self-consumption is regulated, and the night estimate counts what
    the battery covers as house load."""
    rig.set("switch", "em_night_mode", "on")
    rig.set("number", "em_avg_night_consumption", "400")
    rig.engine._enabled = True
    rig.load = 1400
    await rig.step()
    assert rig.writes == [("discharge", 1350)]
    rig.read_meter()  # 50 W left on the meter

    rig.freezer.move_to(dt_util.now().replace(hour=23) + timedelta(days=1))
    with patch.object(rig.engine, "_set_param") as set_param:
        rig.engine._update_night_estimate(None)
    # 400 * 0.9 + (50 + 1350) * 0.1
    set_param.assert_called_once_with("avg_night_consumption", 500)


async def test_only_a_modbus_halo_gets_the_regulation_entities(
    hass: HomeAssistant,
):
    halo = MockConfigEntry(domain=DOMAIN, data={CONF_TRANSPORT: TRANSPORT_MODBUS})
    cloud = MockConfigEntry(domain=DOMAIN, data={})
    assert supports_grid_regulation(halo, "micro_ess")
    assert not supports_grid_regulation(halo, "hybrid_inverter")
    assert not supports_grid_regulation(cloud, "micro_ess")


async def test_a_modbus_halo_gets_the_switch_and_its_settings(hass: HomeAssistant):
    """Setting up a HALO with the Energy Manager on adds the regulation switch,
    off, and its three settings."""
    sn = "10201234567810"  # what the seeded connection identifies as
    entry = _modbus_entry(hass, modbus_family="halo")
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_EM_ENABLED: True,
            CONF_EM_INVERTER_SN: sn,
            CONF_EM_P1_ENTITY: METER,
        },
    )
    with patch(
        "homeassistant.components.modbus.connection.ModbusConnection",
        return_value=_seeded_connection(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    switch = lookup_entity_id(hass, entry, "switch", sn, "em_active_grid_regulation")
    assert hass.states.get(switch).state == "off"
    for key, value in (
        ("grid_setpoint", 50),
        ("regulation_deadband", 50),
        ("regulation_settle_time", 15),
    ):
        number = lookup_entity_id(hass, entry, "number", sn, f"em_{key}")
        assert float(hass.states.get(number).state) == value
    await hass.config_entries.async_unload(entry.entry_id)


async def test_no_discharge_during_the_low_soc_hold(rig: Rig):
    """The hold lasts past the minimum, until SOC reaches the resume level."""
    _protection(rig, holds=True)
    rig.metrics["batSoc"] = "21"
    rig.load = 800
    await rig.step()
    assert [mode for mode, _ in rig.writes] == ["idle"]


async def test_a_negative_setpoint_keeps_exporting_from_a_surplus(rig: Rig):
    rig.set("number", "em_grid_setpoint", "-500")
    rig.load = -1000
    await rig.step()
    assert rig.writes == [("charge", 500)]


async def test_charging_never_settles_on_an_import(rig: Rig):
    """With grid charging off, a setpoint above zero doesn't hold while
    charging."""
    rig.set("number", "em_grid_setpoint", "500")
    rig.load = -1000
    await rig.step()
    rig.load = -500
    await rig.step()
    assert rig.writes == [("charge", 1000), ("charge", 500)]


async def test_another_branch_takes_over_without_a_cooldown(rig: Rig):
    rig.load = 800
    await rig.step()
    assert await rig.engine._set_mode("self_consume") is True
    assert rig.engine._regulating is False


async def test_a_dry_run_commands_nothing_to_build_on(rig: Rig):
    hass, entry = rig.hass, rig.coordinator.entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_EM_DRY_RUN: True}
    )
    rig.load = 800
    await rig.step()
    await rig.step()
    assert rig.writes == []
    assert rig.engine._commanded_power() == 0.0


async def test_waits_for_both_sensors_of_a_split_meter(rig: Rig):
    """One sensor's old value isn't corrected on, unless it stays silent for
    another settle time."""
    rig.engine._p1_export_entity = "sensor.p1_export"

    async def decide(seconds: float, imported: str) -> None:
        rig.freezer.tick(timedelta(seconds=seconds))
        rig.hass.states.async_set(METER, imported, force_update=True)
        await rig.engine._make_decision()

    rig.hass.states.async_set("sensor.p1_export", "0")
    await decide(0, "800")
    await decide(16, "400")
    assert rig.writes == [("discharge", 750)]
    await decide(15, "400")
    assert rig.writes[-1] == ("discharge", 1100)


@pytest.mark.parametrize(("exported", "usable"), [("0", True), ("300", False)])
async def test_a_quiet_sensor_of_a_split_meter(rig: Rig, exported, usable):
    """A sensor quiet at zero is fine, while one stuck on a power isn't."""
    rig.engine._p1_export_entity = "sensor.p1_export"
    rig.hass.states.async_set("sensor.p1_export", exported)
    rig.freezer.tick(timedelta(seconds=61))
    rig.hass.states.async_set(METER, "800", force_update=True)
    assert (rig.engine._fresh_meter() is not None) is usable


@pytest.mark.parametrize(
    ("tracked", "expected"), [(None, ["idle"]), ("self_consume", [])]
)
async def test_without_a_meter_an_unknown_mode_is_idled(rig: Rig, tracked, expected):
    rig.engine._current_mode = tracked
    await rig.engine._make_decision()
    assert [mode for mode, _ in rig.writes] == expected


async def test_the_night_reserve_still_takes_up_a_surplus(rig: Rig):
    rig.set("switch", "em_night_mode", "on")
    rig.metrics["batSoc"] = "20"
    rig.load = -600
    await rig.step()
    assert rig.writes == [("charge", 600)]


async def test_stale_inverter_data_idles_a_regulated_power(rig: Rig):
    """With the polls gone nothing steers the command, so it isn't left on."""
    rig.load = 800
    await rig.step()
    rig.freezer.tick(timedelta(hours=1))
    await rig.engine._async_step()
    assert rig.writes[-1] == ("idle", 0)
    assert rig.engine.decision == "stale"
    count = len(rig.writes)
    await rig.engine._async_step()
    assert len(rig.writes) == count


@pytest.mark.parametrize("by_protection", [False, True])
async def test_readings_from_before_another_command_are_not_used(
    rig: Rig, by_protection
):
    rig.load = 800
    await rig.step()
    rig.freezer.tick(timedelta(seconds=16))
    rig.load = 2000
    rig.read_meter()
    if by_protection:
        rig.engine.note_protection_mode("charge")
    else:
        await rig.engine._set_mode("charge", 500)
    count = len(rig.writes)
    await rig.engine._make_decision()
    assert len(rig.writes) == count


async def test_a_failed_write_does_not_start_the_settle_time(rig: Rig):
    """The next decision tries again, while meter changes don't hurry it."""
    client = rig.coordinator.client
    send = client.set_mode_discharge.side_effect
    client.set_mode_discharge.side_effect = HyxiApiClient.ControlError("no answer")
    rig.load = 800
    await rig.step()
    assert rig.writes == []
    assert not rig.engine._meter_needs_step(800)

    client.set_mode_discharge.side_effect = send
    await rig.step(seconds=1)
    assert rig.writes == [("discharge", 750)]


@pytest.mark.parametrize(
    ("holds", "expected"), [(False, "self_consume"), (True, "idle")]
)
async def test_switching_off_cleans_up_a_cut_off_write(rig: Rig, holds, expected):
    """A write cut off midway may have reached the battery."""
    await _cut_off_write(rig)
    _protection(rig, holds=holds)
    rig.set("switch", "em_active_grid_regulation", "off")
    await rig.engine._end_regulation()
    assert rig.writes[-1][0] == expected
    assert rig.engine._regulating is False


async def test_a_slept_battery_is_not_woken_by_switching_off(rig: Rig):
    rig.load = 800
    await rig.step()
    rig.engine.note_slept()
    rig.set("switch", "em_active_grid_regulation", "off")
    await rig.engine._end_regulation()
    assert [mode for mode, _ in rig.writes] == ["discharge"]


async def test_a_command_to_a_battery_not_confirmed_awake_stays_guarded(rig: Rig):
    """It may still act on it, so stale data must idle it."""
    rig.coordinator.client.asleep = True
    rig.load = 800
    await rig.step()
    rig.freezer.tick(timedelta(hours=1))
    await rig.engine._async_step()
    assert rig.writes[-1] == ("idle", 0)


async def test_disabling_the_em_idles_a_cut_off_write_in_the_low_soc_hold(rig: Rig):
    await _cut_off_write(rig)
    _protection(rig, holds=True)
    rig.set("switch", "em_enabled", "off")
    await rig.engine._async_step()
    assert rig.writes[-1] == ("idle", 0)


@pytest.mark.parametrize("adjusting", [False, True])
async def test_a_sleep_while_a_command_waits_does_not_unguard_it(rig: Rig, adjusting):
    """A sleep noted before a queued command goes out leaves the command
    running, so it still has to be idled on stale data."""
    rig.load = 800
    if adjusting:
        await rig.step()
        rig.load = 2000
    client = rig.coordinator.client

    def slept_first(_sn, watts):
        rig.engine.note_slept()
        return rig._command("discharge", watts)

    client.set_mode_discharge.side_effect = slept_first
    await rig.step()
    assert rig.writes[-1][0] == "discharge"
    rig.freezer.tick(timedelta(hours=1))
    await rig.engine._async_step()
    assert rig.writes[-1] == ("idle", 0)


def _parallel(rig: Rig, units: int) -> None:
    """Put `units` in parallel: they all follow a command sent to the one."""
    rig.hass.config_entries.async_update_entry(
        rig.coordinator.entry,
        options={**rig.coordinator.entry.options, CONF_PARALLEL_UNITS: units},
    )
    rig.units = units


async def test_parallel_units_share_the_power_and_settle(rig: Rig):
    """Two units cover the load between them, each commanded half, and the
    one unit's measured power counts for both."""
    _parallel(rig, 2)
    rig.load = 2050
    await rig.step()
    assert rig.writes == [("discharge", 1000)]
    rig.metrics["batP"] = 1000
    await rig.step()
    await rig.step()
    assert rig.writes == [("discharge", 1000)]

    rig.load = 2450
    await rig.step()
    assert rig.writes[-1] == ("discharge", 1200)


async def test_parallel_units_charge_half_each(rig: Rig):
    """A surplus is split between the units too."""
    _parallel(rig, 2)
    rig.load = -950
    await rig.step()
    assert rig.writes == [("charge", 475)]  # 950 W between them


async def test_parallel_units_scale_the_limits_and_capacity(rig: Rig):
    """The battery's own limit and capacity are those of one unit, and the
    Energy Manager's limit covers them all."""
    _parallel(rig, 2)
    rig.metrics.update({"maxDischargePower": 2500, "batCap": 6.0})
    rig.set("number", "em_max_discharge_power", "10000")
    rig.load = 9000
    await rig.step()
    assert rig.writes == [("discharge", 2500)]
    assert rig.engine._get_battery_capacity() == 12000.0


async def test_a_capacity_override_is_the_total(rig: Rig):
    """An entered capacity isn't multiplied by the units."""
    _parallel(rig, 2)
    rig.hass.config_entries.async_update_entry(
        rig.coordinator.entry,
        options={
            **rig.coordinator.entry.options,
            CONF_EM_BATTERY_OVERRIDE: True,
            CONF_EM_BATTERY_CAPACITY: 12000,
        },
    )
    assert rig.engine._get_battery_capacity() == 12000.0


async def test_the_other_unit_makes_up_for_one_that_delivers_less(rig: Rig):
    """The command keeps rising while the meter answers, until the load is
    covered."""
    _parallel(rig, 2)
    rig.load = 2500
    rig.read_limit = 300
    for _ in range(12):
        await rig.step()

    assert abs(rig.load - rig.battery - 50) <= 50
    assert rig.writes[-1][1] == pytest.approx(2150, abs=50)


async def test_units_that_can_deliver_no_more_are_not_asked_for_ever_more(rig: Rig):
    """A raise that leaves the meter as it was is not followed by another, and
    the command comes back once they deliver again."""
    _parallel(rig, 2)
    rig.load = 1500
    rig.limit = 300
    for _ in range(12):
        await rig.step()
    assert [watts for _, watts in rig.writes] == [725, 1150]

    rig.limit = None
    rig.battery = 2300.0
    await rig.step()
    await rig.step()
    assert rig.writes[-1] == ("discharge", 725)


async def test_a_jittering_load_does_not_release_the_command(rig: Rig):
    """Movements far smaller than a unit's share of the raise are the
    household, not the units answering."""
    _parallel(rig, 2)
    rig.limit = 300
    for load in (1500, 1500, 1580, 1440, 1560, 1470):
        rig.load = load
        await rig.step()

    assert [watts for _, watts in rig.writes] == [725, 1150]


async def test_a_raise_that_had_no_effect_is_tried_again_later(rig: Rig):
    """A unit that was slow to answer isn't left short for good."""
    _parallel(rig, 2)
    rig.load = 1500
    rig.limit = 300
    for _ in range(4):
        await rig.step()
    assert [watts for _, watts in rig.writes] == [725, 1150]

    await rig.step(seconds=300)

    assert len(rig.writes) == 3
    assert rig.writes[-1][1] > 1150
