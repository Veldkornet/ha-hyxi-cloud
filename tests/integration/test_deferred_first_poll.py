"""Setup of a Modbus entry with cached devices, which leaves the first poll
to the background."""

import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.hyxi_cloud.coordinator import device_store_key
from custom_components.hyxi_cloud.modbus.client import HyxiModbusClient
from tests.integration.entries import lookup_entity_id, seed_cache
from tests.integration.test_modbus import _modbus_entry, _seeded_device

# The serial the seeded HALO connection identifies as.
SN = "10201234567810"


@contextmanager
def _held_reads():
    """Hold every read until the yielded event is set."""
    release = asyncio.Event()
    read_all = HyxiModbusClient.async_read_all

    async def _held(client):
        await release.wait()
        return await read_all(client)

    with patch.object(HyxiModbusClient, "async_read_all", _held):
        yield release


def _state(hass: HomeAssistant, entry, key: str) -> str:
    entity_id = lookup_entity_id(hass, entry, "sensor", SN, key)
    assert entity_id is not None
    return hass.states.get(entity_id).state


def _seed(hass_storage, entry, metrics: dict) -> None:
    seed_cache(
        hass_storage,
        entry,
        {
            SN: {
                "device_type_code": "MICRO_STORAGE_ALL_IN_ONE",
                "metrics": metrics,
            }
        },
    )


@pytest.mark.asyncio
async def test_setup_shows_cached_values_without_waiting_for_the_device(
    hass: HomeAssistant,
):
    """After a first setup has filled the cache, setup finishes while the
    device is still to answer, and the live values follow."""
    entry = _modbus_entry(hass, modbus_family="halo")
    with _seeded_device():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

        with _held_reads() as release:
            assert await hass.config_entries.async_reload(entry.entry_id)
            coordinator = entry.runtime_data
            assert entry.state is ConfigEntryState.LOADED
            assert coordinator.hyxi_metadata.get("last_success") is None
            assert _state(hass, entry, "batSoc") == "78"

            release.set()
            await hass.async_block_till_done(wait_background_tasks=True)

        # Everything was cached, so the entry was not reloaded.
        assert entry.runtime_data is coordinator
        assert coordinator.hyxi_metadata["last_success"] is not None


@pytest.mark.asyncio
async def test_a_poll_reporting_more_than_the_cache_reloads_once(
    hass: HomeAssistant, hass_storage, unloads
):
    """Sensors for metrics the cache lacked are created by a reload."""
    entry = _modbus_entry(hass, modbus_family="halo")
    _seed(hass_storage, entry, {"batSoc": 50})
    with _seeded_device():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert unloads.call_count == 1
    assert entry.state is ConfigEntryState.LOADED
    assert _state(hass, entry, "batSoc") == "78"
    assert lookup_entity_id(hass, entry, "sensor", SN, "tinv") is not None


@pytest.mark.asyncio
async def test_new_metrics_get_sensors_when_the_cache_cannot_be_saved(
    hass: HomeAssistant, hass_storage, unloads
):
    """The reload reads the device before creating entities, so it doesn't
    rely on the first poll having saved what it read."""
    entry = _modbus_entry(hass, modbus_family="halo")
    _seed(hass_storage, entry, {"batSoc": 50})
    save = Store.async_save

    async def _fail_the_cache(store, data):
        if store.key == device_store_key(entry.entry_id):
            raise OSError("full")
        await save(store, data)

    with _seeded_device(), patch.object(Store, "async_save", _fail_the_cache):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert unloads.call_count == 1
    assert lookup_entity_id(hass, entry, "sensor", SN, "tinv") is not None


@pytest.mark.asyncio
async def test_an_unanswered_first_poll_keeps_the_entry_loaded(
    hass: HomeAssistant, hass_storage
):
    """With cached devices, a device that doesn't answer leaves the entities
    unavailable until a later poll."""
    entry = _modbus_entry(hass, modbus_family="halo")
    _seed(hass_storage, entry, {"batSoc": 50})
    with (
        _seeded_device(),
        patch.object(
            HyxiModbusClient,
            "async_read_all",
            AsyncMock(side_effect=TimeoutError("no answer")),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert _state(hass, entry, "batSoc") == "unavailable"


@pytest.mark.asyncio
async def test_with_device_control_the_device_is_read_during_setup(
    hass: HomeAssistant, hass_storage
):
    """Where the battery can be controlled, cached readings don't stand in:
    setup isn't done until the device has answered."""
    entry = _modbus_entry(
        hass, modbus_family="halo", options={"enable_battery_control": True}
    )
    _seed(hass_storage, entry, {"batSoc": 1})
    with _seeded_device(), _held_reads() as release:
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        done, _ = await asyncio.wait({setup}, timeout=0.5)
        assert not done

        release.set()
        assert await setup
        await hass.async_block_till_done(wait_background_tasks=True)

    assert _state(hass, entry, "batSoc") == "78"
