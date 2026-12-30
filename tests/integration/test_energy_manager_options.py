"""Integration tests for the Energy Manager's options."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant

from custom_components.hyxi_cloud.const import (
    CONF_EM_DRY_RUN,
    CONF_EM_EXTRA_PV_ENTITIES,
    CONF_EM_FORECAST_POWER_ENTITY,
    CONF_EM_INVERTER_SN,
    CONF_EM_P1_ENTITY,
    CONF_EM_P1_EXPORT_ENTITY,
    default_entry_options,
)
from tests.integration.entries import cloud_entry, serve_devices

HYBRID = {
    "device_name": "Inverter",
    "model": "HYX-H10K-HT",
    "device_type_code": "HYBRID_INVERTER",
    "metrics": {"batSoc": "50"},
}


@pytest.fixture
def client():
    """The mocked HyxiApiClient the entry gets."""
    with patch("custom_components.hyxi_cloud.HyxiApiClient") as client_class:
        mock_client = AsyncMock()
        mock_client.compute_derived_metrics = MagicMock(return_value={})
        mock_client.list_subscriptions.return_value = []
        client_class.return_value = mock_client
        yield mock_client


async def _open_energy_manager(hass: HomeAssistant, entry) -> dict:
    """Open the options and turn the Energy Manager on, returning its form."""
    form = await hass.config_entries.options.async_init(entry.entry_id)
    form = await hass.config_entries.options.async_configure(
        form["flow_id"], form["data_schema"]({"enable_energy_manager": True})
    )
    assert form["step_id"] == "energy_manager"
    return form


def _suggested(form: dict, field: str):
    return next(
        (key.description or {}).get("suggested_value")
        for key in form["data_schema"].schema
        if key == field
    )


async def _submit_energy_manager(hass: HomeAssistant, form: dict, fields: dict):
    """Submit the Energy Manager's settings with `fields` over the usual ones,
    leaving the forecast empty."""
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            CONF_EM_P1_ENTITY: "sensor.p1_meter",
            CONF_EM_INVERTER_SN: "SN_HYB",
            CONF_EM_DRY_RUN: True,
            **fields,
        },
    )
    await hass.async_block_till_done()
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_other_pv_inverters_are_saved_and_reach_the_engine(
    hass: HomeAssistant, client
):
    """Other PV inverters chosen in the Energy Manager's options reach its
    engine, the form suggests them again, and clearing them removes them;
    the form saves with the optional forecast left empty."""
    entry = cloud_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={"enable_battery_control": True}
    )
    serve_devices(client, {"SN_HYB": HYBRID})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    form = await _open_energy_manager(hass, entry)
    assert _suggested(form, CONF_EM_EXTRA_PV_ENTITIES) is None
    await _submit_energy_manager(
        hass, form, {CONF_EM_EXTRA_PV_ENTITIES: ["sensor.solaredge_power"]}
    )

    assert entry.options[CONF_EM_EXTRA_PV_ENTITIES] == ["sensor.solaredge_power"]
    assert entry.runtime_data.engine._extra_pv_entities == ("sensor.solaredge_power",)

    form = await _open_energy_manager(hass, entry)
    assert _suggested(form, CONF_EM_EXTRA_PV_ENTITIES) == ["sensor.solaredge_power"]
    await _submit_energy_manager(hass, form, {CONF_EM_EXTRA_PV_ENTITIES: []})

    assert CONF_EM_EXTRA_PV_ENTITIES not in entry.options
    assert entry.runtime_data.engine._extra_pv_entities == ()


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_separate_export_sensor_is_subtracted_from_import(
    hass: HomeAssistant, client
):
    """With an export sensor chosen, the engine reads import minus export,
    in W whatever the units, and has no reading while either is unavailable.
    Clearing the field goes back to the single sensor."""
    entry = cloud_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={"enable_battery_control": True}
    )
    serve_devices(client, {"SN_HYB": HYBRID})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def submit(fields):
        form = await _open_energy_manager(hass, entry)
        await _submit_energy_manager(
            hass, form, {CONF_EM_P1_ENTITY: "sensor.p1_import", **fields}
        )
        return entry.runtime_data.engine

    def meter(name, value, unit="W"):
        hass.states.async_set(f"sensor.p1_{name}", value, {"unit_of_measurement": unit})

    engine = await submit({CONF_EM_P1_EXPORT_ENTITY: "sensor.p1_export"})
    assert entry.options[CONF_EM_P1_EXPORT_ENTITY] == "sensor.p1_export"

    meter("import", "0.2", "kW")
    meter("export", "0", "kW")
    await hass.async_block_till_done()
    assert engine._get_p1() == 200.0
    meter("import", "0", "kW")
    meter("export", "1.5", "kW")
    await hass.async_block_till_done()
    assert engine._get_p1() == -1500.0
    # The export sensor's own changes reach the rolling average too.
    assert engine._p1_buffer[-1][1] == -1500.0
    meter("export", "-300")
    assert engine._get_p1() == -300.0

    meter("export", "unavailable")
    assert engine._read_p1() is None
    assert engine._get_p1() == 0.0

    engine = await submit({CONF_EM_P1_EXPORT_ENTITY: "sensor.p1_import"})
    meter("import", "800")
    assert engine._get_p1() == 800.0

    engine = await submit({})
    assert CONF_EM_P1_EXPORT_ENTITY not in entry.options
    meter("import", "400")
    meter("export", "900")
    assert engine._get_p1() == 400.0


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_a_sensor_in_another_unit_is_refused(hass: HomeAssistant, client):
    """An energy total can't be saved as either meter sensor; a sensor
    without a unit can."""
    entry = cloud_entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={"enable_battery_control": True}
    )
    serve_devices(client, {"SN_HYB": HYBRID})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.total", "1200", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.template", "300")
    base = {CONF_EM_INVERTER_SN: "SN_HYB", CONF_EM_DRY_RUN: True}

    form = await _open_energy_manager(hass, entry)
    form = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            **base,
            CONF_EM_P1_ENTITY: "sensor.total",
            CONF_EM_P1_EXPORT_ENTITY: "sensor.total",
        },
    )
    assert form["errors"] == {
        CONF_EM_P1_ENTITY: "not_a_power_sensor",
        CONF_EM_P1_EXPORT_ENTITY: "not_a_power_sensor",
    }
    assert _suggested(form, CONF_EM_P1_EXPORT_ENTITY) == "sensor.total"
    assert CONF_EM_P1_ENTITY not in entry.options

    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {**base, CONF_EM_P1_ENTITY: "sensor.template"}
    )
    await hass.async_block_till_done()
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
async def test_migration_removes_the_former_forecast_power_option(
    hass: HomeAssistant, client
):
    """Migrating an entry from 2.1 removes the former "Solar Forecast Current
    Power" option, keeping its other options, before the coordinator reads
    them."""
    entry = cloud_entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_EM_FORECAST_POWER_ENTITY: "sensor.power_production_now",
            "update_interval": 5,
        },
        version=2,
        minor_version=1,
    )
    serve_devices(client, {"SN_HYB": HYBRID})

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (entry.version, entry.minor_version) == (2, 3)
    assert entry.options == {
        **default_entry_options(modbus=False),
        "update_interval": 5,
    }
