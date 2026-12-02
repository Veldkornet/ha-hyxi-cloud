"""Integration tests for the options an entry starts with.

The options form saves its defaults for a user who changes nothing; an entry
that already holds them doesn't reload on that first save.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

import custom_components.hyxi_cloud as integration
from custom_components.hyxi_cloud.const import (
    CONF_BACK_DISCOVERY,
    CONF_ENABLE_PUSH,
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


@pytest.fixture
def unloads():
    """Counts the entry's unloads, which is once per reload."""
    with patch(
        "custom_components.hyxi_cloud.async_unload_entry",
        wraps=integration.async_unload_entry,
    ) as unload:
        yield unload


@pytest.mark.asyncio
async def test_migration_adds_the_missing_default_options(hass: HomeAssistant, client):
    """An entry from before the defaults keeps the options it has and gains
    the rest."""
    entry = cloud_entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_ENABLE_PUSH: True, "update_interval": 10},
        version=2,
        minor_version=2,
    )
    serve_devices(client, {"SN_HYB": HYBRID})

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert (entry.version, entry.minor_version) == (2, 3)
    assert entry.options == {
        **default_entry_options(modbus=False),
        CONF_ENABLE_PUSH: True,
        "update_interval": 10,
    }


@pytest.mark.asyncio
async def test_first_save_of_the_options_with_no_edits_does_not_reload(
    hass: HomeAssistant, client, unloads
):
    """Saving the options form as it first shows leaves the entry running."""
    entry = cloud_entry(hass)
    serve_devices(client, {"SN_HYB": HYBRID})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    form = await hass.config_entries.options.async_init(entry.entry_id)

    await hass.config_entries.options.async_configure(
        form["flow_id"], form["data_schema"]({})
    )
    await hass.async_block_till_done()

    assert entry.options[CONF_BACK_DISCOVERY] is False
    assert unloads.call_count == 0
