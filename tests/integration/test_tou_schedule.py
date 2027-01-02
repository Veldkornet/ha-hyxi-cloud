"""The hyxi_cloud.get_tou_schedule action, against a mock Modbus unit."""

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from modbus_connection.pytest_plugin import MockModbusConnection

from custom_components.hyxi_cloud.const import DOMAIN
from tests.integration.test_modbus import (
    HOLDING_REGISTERS,
    INPUT_REGISTERS,
    _fill,
    _modbus_entry,
    _words,
)
from tests.integration.test_modbus_hybrid import (
    HOLDING_REGISTERS as HYBRID_HOLDING,
)
from tests.integration.test_modbus_hybrid import (
    INPUT_REGISTERS as HYBRID_INPUT,
)

SERIAL = "10201234567810"
# 7 schedules of 82 registers, after the count at 4178.
SCHEDULE_AREA = range(4178, 4179 + 7 * 82)
UNSET = _words(-1)


def _block(start: int, end: int, mode: int, power: list[int]) -> list[int]:
    return [start, end, mode, *power, 65535, 0, 65535]


def _registers(*schedules: list[int], count: int | None = None) -> dict[int, int]:
    """The holding registers with these schedules stored."""
    registers = _fill(HOLDING_REGISTERS) | dict.fromkeys(SCHEDULE_AREA, 0)
    registers[4178] = len(schedules) if count is None else count
    for index, words in enumerate(schedules):
        start = 4179 + index * 82
        registers |= dict(enumerate(words, start))
    return registers


async def _set_up_entry(hass: HomeAssistant, family: str, registers: dict):
    """Set up a Modbus entry on a mock unit holding these registers."""
    connection = MockModbusConnection()
    unit = connection.for_unit(1)
    unit.load_raw(registers)
    entry = _modbus_entry(hass, modbus_family=family)
    with patch("homeassistant.components.modbus.async_get_unit", return_value=unit):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return unit, entry


async def _setup(hass: HomeAssistant, holding: dict[int, int]):
    unit, entry = await _set_up_entry(
        hass, "halo", {"input": _fill(INPUT_REGISTERS), "holding": holding}
    )
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, SERIAL), entry.entry_id
    )
    return unit, device.id


async def _get(hass: HomeAssistant, **target) -> dict:
    return await hass.services.async_call(
        DOMAIN, "get_tou_schedule", target, blocking=True, return_response=True
    )


async def test_it_returns_the_schedules_in_use(hass: HomeAssistant):
    weekdays = [31, 2]
    weekdays += _block(120, 240, 3, UNSET)
    weekdays += _block(360, 1020, 21, _words(200))
    # Bit 15 is not a day: it only shows in the raw mask.
    weekend = [96 | 0x8000, 1, *_block(0, 1440, 21, _words(-1500))]
    # Beyond the block count: old data.
    weekend += _block(1, 2, 1, UNSET)
    _, device_id = await _setup(hass, _registers(weekdays, weekend))

    response = await _get(hass, device_id=device_id)

    first, second = response["schedules"]
    assert first["days"] == ["monday", "tuesday", "wednesday", "thursday", "friday"]
    assert [
        {key: value for key, value in block.items() if key != "registers"}
        for block in first["blocks"]
    ] == [
        {"start": "02:00", "end": "04:00", "mode": "grid_backup", "power": None},
        {"start": "06:00", "end": "17:00", "mode": "custom", "power": 200},
    ]
    assert first["blocks"][1]["registers"] == _block(360, 1020, 21, _words(200))
    assert first["day_mask"] == 31
    assert second["days"] == ["saturday", "sunday"]
    assert second["day_mask"] == 96 | 0x8000
    (block,) = second["blocks"]
    assert (block["end"], block["power"]) == ("24:00", -1500)


async def test_no_schedules_gives_an_empty_list(hass: HomeAssistant):
    _, device_id = await _setup(hass, _registers())

    assert await _get(hass, device_id=device_id) == {"schedules": []}


@pytest.mark.parametrize(
    "registers",
    [_registers(count=8), _registers([1, 11])],
    ids=["too many schedules", "too many blocks"],
)
async def test_counts_out_of_range_are_an_error(hass: HomeAssistant, registers):
    _, device_id = await _setup(hass, registers)

    with pytest.raises(HomeAssistantError) as err:
        await _get(hass, device_id=device_id)
    assert err.value.translation_key == "tou_read_failed"


async def test_a_refused_read_is_an_error(hass: HomeAssistant):
    unit, device_id = await _setup(hass, _registers())

    with (
        patch.object(unit, "read_holding_registers", side_effect=OSError("link down")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _get(hass, device_id=device_id)
    assert err.value.translation_key == "tou_read_failed"


async def test_a_time_past_the_end_of_the_day_is_left_out(hass: HomeAssistant):
    schedule = [127, 1, *_block(1441, 65535, 1, UNSET)]
    _, device_id = await _setup(hass, _registers(schedule))

    ((block,),) = [
        s["blocks"] for s in (await _get(hass, device_id=device_id))["schedules"]
    ]

    assert (block["start"], block["end"]) == (None, None)
    assert block["registers"][:2] == [1441, 65535]


async def test_a_hybrid_is_refused(hass: HomeAssistant):
    _, entry = await _set_up_entry(
        hass,
        "hybrid",
        {"input": _fill(HYBRID_INPUT), "holding": _fill(HYBRID_HOLDING)},
    )
    (serial,) = entry.runtime_data.data
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, serial), entry.entry_id
    )

    with pytest.raises(ServiceValidationError) as err:
        await _get(hass, device_id=device.id)
    assert err.value.translation_key == "tou_needs_one_halo"


async def test_an_unknown_target_is_refused(hass: HomeAssistant):
    await _setup(hass, _registers())

    with pytest.raises(ServiceValidationError) as err:
        await _get(hass, device_id="unknown")
    assert err.value.translation_key == "tou_needs_one_halo"
