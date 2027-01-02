"""Units in parallel: power set by the user is the total of them all."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.hyxi_cloud.const import (
    CONF_MODBUS_FAMILY,
    CONF_PARALLEL_UNITS,
    DOMAIN,
    parallel_units,
    per_unit_power,
)
from tests.integration.entries import lookup_entity_id
from tests.integration.test_modbus import (
    _modbus_entry,
    _seeded_device,
    _seeded_hybrid_connection,
)


async def _setup(hass: HomeAssistant, units: int | None = None):
    options = {"enable_battery_control": True}
    if units:
        options[CONF_PARALLEL_UNITS] = units
    entry = _modbus_entry(hass, modbus_family="halo", options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, next(iter(entry.runtime_data.data))


def _number(hass: HomeAssistant, entry, sn: str, key: str):
    return hass.states.get(lookup_entity_id(hass, entry, "number", sn, key))


async def _set_power(hass: HomeAssistant, entry, sn: str, key: str, value: int):
    await hass.services.async_call(
        "number",
        "set_value",
        {
            "entity_id": lookup_entity_id(hass, entry, "number", sn, key),
            "value": value,
        },
        blocking=True,
    )


async def test_power_controls_go_up_to_the_units_together(hass: HomeAssistant):
    """The highest power that can be set is one unit's times their number."""
    with _seeded_device():
        entry, sn = await _setup(hass)
        single = _number(hass, entry, sn, "charge_power").attributes["max"]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_PARALLEL_UNITS: 2}
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        assert _number(hass, entry, sn, "charge_power").attributes["max"] == 2 * single
        entry.runtime_data.async_update_listeners()
        await hass.async_block_till_done()
        assert _number(hass, entry, sn, "charge_power").attributes["max"] == 2 * single


@pytest.mark.parametrize("direction", ["charge", "discharge"])
async def test_buttons_and_service_command_each_unit_its_share(
    hass: HomeAssistant, direction: str
):
    """The mode button and set_battery_mode send the unit half of the total."""
    with _seeded_device():
        entry, sn = await _setup(hass, units=2)
        client = entry.runtime_data.client
        await _set_power(hass, entry, sn, f"{direction}_power", 2000)

        with patch.object(client, f"set_mode_{direction}", AsyncMock()) as command:
            command.return_value = {}
            await hass.services.async_call(
                "button",
                "press",
                {
                    "entity_id": lookup_entity_id(
                        hass, entry, "button", sn, f"mode_{direction}"
                    )
                },
                blocking=True,
            )
            command.assert_awaited_with(sn, 1000)

            await hass.services.async_call(
                DOMAIN,
                "set_battery_mode",
                {
                    "entity_id": lookup_entity_id(
                        hass, entry, "button", sn, f"mode_{direction}"
                    ),
                    "mode": direction,
                    "power": 1200,
                    "force": True,
                },
                blocking=True,
            )
            command.assert_awaited_with(sn, 600)


@pytest.mark.parametrize("direction", ["charge", "discharge"])
async def test_battery_protection_commands_each_unit_its_share(
    hass: HomeAssistant, direction: str
):
    """A forced charge or discharge is split like any other command."""
    with _seeded_device():
        entry, sn = await _setup(hass, units=2)
        coordinator = entry.runtime_data
        await _set_power(hass, entry, sn, f"{direction}_power", 2000)
        controller = coordinator.protection_controllers[sn]

        with patch.object(
            coordinator.client, f"set_mode_{direction}", AsyncMock()
        ) as command:
            await controller._send_control(direction)
        command.assert_awaited_once_with(sn, 1000)


async def test_the_number_of_units_is_set_in_the_options(hass: HomeAssistant):
    """Stored as a whole number, and only while there is more than one."""
    with _seeded_device():
        entry, _sn = await _setup(hass)

        async def submit(units):
            form = await hass.config_entries.options.async_init(entry.entry_id)
            result = await hass.config_entries.options.async_configure(
                form["flow_id"], form["data_schema"]({CONF_PARALLEL_UNITS: units})
            )
            await hass.async_block_till_done()
            assert result["type"] == "create_entry"

        await submit(2.0)
        assert entry.options[CONF_PARALLEL_UNITS] == 2
        assert isinstance(entry.options[CONF_PARALLEL_UNITS], int)
        await submit(1)
        assert CONF_PARALLEL_UNITS not in entry.options


async def test_a_hybrid_inverter_has_no_units_option(hass: HomeAssistant):
    """Only HALOs have a parallel mode."""
    entry = _modbus_entry(
        hass, modbus_family="hybrid", options={"enable_battery_control": True}
    )
    with patch(
        "homeassistant.components.modbus.connection.ModbusConnection",
        side_effect=lambda *args, **kwargs: _seeded_hybrid_connection(),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        form = await hass.config_entries.options.async_init(entry.entry_id)

    assert CONF_PARALLEL_UNITS not in form["data_schema"].schema


def test_a_count_left_over_from_a_halo_does_not_divide_for_a_hybrid():
    """Reconfiguring keeps the options, and only HALOs run in parallel."""
    entry = SimpleNamespace(
        data={CONF_MODBUS_FAMILY: "hybrid"}, options={CONF_PARALLEL_UNITS: 2}
    )
    assert parallel_units(entry) == 1
    assert per_unit_power(entry, 3000) == 3000


def test_a_small_power_is_not_rounded_away():
    """Each unit is asked for at least 1 W of a power that isn't zero."""
    entry = SimpleNamespace(
        data={CONF_MODBUS_FAMILY: "halo"}, options={CONF_PARALLEL_UNITS: 8}
    )
    assert per_unit_power(entry, 1) == 1
    assert per_unit_power(entry, 0) == 0
    assert per_unit_power(entry, 8000) == 1000
