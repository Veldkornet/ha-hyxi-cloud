"""Integration tests for when a config entry reloads.

Options changes reload through the options flow itself and keys re-entered in
a reauth through the flow's own reload, so each reloads the entry exactly
once and the entry has no update listener (Home Assistant deprecates the two
together).
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

import custom_components.hyxi_cloud as integration
from custom_components.hyxi_cloud.const import CONF_ACCESS_KEY, CONF_SECRET_KEY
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


async def _set_up_entry(hass: HomeAssistant, client):
    entry = cloud_entry(hass)
    serve_devices(client, {"SN_HYB": HYBRID})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.asyncio
async def test_the_entry_has_no_update_listener(hass: HomeAssistant, client):
    """A listener next to the flows' own reloads can reload twice."""
    entry = await _set_up_entry(hass, client)

    assert entry.update_listeners == []


@pytest.mark.asyncio
async def test_changed_options_reload_the_entry_once(
    hass: HomeAssistant, client, unloads
):
    """Saving different options in the options flow applies them by
    reloading the entry, once."""
    entry = await _set_up_entry(hass, client)
    form = await hass.config_entries.options.async_init(entry.entry_id)

    await hass.config_entries.options.async_configure(
        form["flow_id"], form["data_schema"]({"update_interval": 15})
    )
    await hass.async_block_till_done()

    assert entry.options["update_interval"] == 15
    assert unloads.call_count == 1


@pytest.mark.asyncio
async def test_unchanged_options_do_not_reload_the_entry(
    hass: HomeAssistant, client, unloads
):
    """Saving the options form as it was leaves the entry running."""
    entry = await _set_up_entry(hass, client)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        form["flow_id"], form["data_schema"]({"update_interval": 15})
    )
    await hass.async_block_till_done()
    unloads.reset_mock()

    form = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        form["flow_id"], form["data_schema"]({"update_interval": 15})
    )
    await hass.async_block_till_done()

    assert unloads.call_count == 0


@pytest.mark.asyncio
async def test_reauth_reloads_the_entry_once(hass: HomeAssistant, client, unloads):
    """New keys from a reauth are applied by one reload, not two."""
    entry = await _set_up_entry(hass, client)
    result = await entry.start_reauth_flow(hass)

    with patch(
        "custom_components.hyxi_cloud.config_flow.HyxiConfigFlow._validate_input",
        return_value=None,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_KEY: "ak", CONF_SECRET_KEY: "new-sk"}
        )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_SECRET_KEY] == "new-sk"
    assert unloads.call_count == 1
