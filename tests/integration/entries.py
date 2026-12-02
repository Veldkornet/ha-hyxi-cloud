"""Config entries shared by the integration tests."""

import logging
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from hyxi_cloud_api import DiscoveryResult, SubscribeResult
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hyxi_cloud.const import (
    CONF_ACCESS_KEY,
    CONF_SECRET_KEY,
    DOMAIN,
    device_unique_id,
)
from custom_components.hyxi_cloud.coordinator import device_store_key


def cloud_entry(hass: HomeAssistant, access_key: str = "ak") -> MockConfigEntry:
    """A cloud config entry with placeholder keys, added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ACCESS_KEY: access_key, CONF_SECRET_KEY: "sk"},
        options={},
        unique_id=access_key,
    )
    entry.add_to_hass(hass)
    return entry


def serve_devices(client: AsyncMock, devices: dict) -> None:
    """Make a mocked HyxiApiClient discover devices and poll them as
    devices."""
    client.discover_devices.return_value = DiscoveryResult(
        devices={sn: {} for sn in devices}, complete=True
    )
    client.poll_devices.return_value = devices


def lookup_entity_id(
    hass: HomeAssistant, entry, platform: str, sn: str, key: str
) -> str | None:
    """Look up an entity by its unique_id, the same way _get_power_value
    does in production -- entity_id is slugified from the device name, not
    derived from the serial number, so guessing the string directly is
    fragile."""
    return er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, device_unique_id(entry, sn, key)
    )


def accept_subscriptions(
    client: AsyncMock, push_code: str = "code-push", alarm_code: str = "code-alarm"
) -> None:
    """Make a mocked HyxiApiClient accept push and alarm subscriptions with
    the given codes."""
    client.subscribe_real_time_data.side_effect = None
    client.subscribe_alarm.side_effect = None
    client.subscribe_real_time_data.return_value = SubscribeResult(
        subscribe_code=push_code
    )
    client.subscribe_alarm.return_value = SubscribeResult(subscribe_code=alarm_code)


def seed_cache(hass_storage: dict, entry, devices: dict) -> None:
    """Store a fresh device cache for the entry, as a previous run left it."""
    key = device_store_key(entry.entry_id)
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"cached_at": dt_util.utcnow().isoformat(), "devices": devices},
    }


HYBRID_INVERTER = {
    "device_name": "Inverter",
    "model": "HYX-H10K-HT",
    "device_type_code": "HYBRID_INVERTER",
    "metrics": {"batSoc": "50"},
}


async def set_up_cloud_entry(hass: HomeAssistant, client: AsyncMock) -> MockConfigEntry:
    """Add a cloud entry serving one hybrid inverter and set it up."""
    entry = cloud_entry(hass)
    serve_devices(client, {"SN_HYB": HYBRID_INVERTER})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def home_assistant_warnings_about_us(records: list[logging.LogRecord]) -> list[str]:
    """The deprecation warnings Home Assistant itself logged about this
    integration.

    Home Assistant reports a deprecated use by a custom integration (a field
    set the old way, a deprecated alias) as a warning from one of its own
    loggers that names the integration and calls the use deprecated. Our own
    loggers, and Home Assistant's other warnings that name us (a failed
    setup, say), are not counted.
    """
    messages = (
        record.getMessage()
        for record in records
        if record.levelno >= logging.WARNING
        and record.name.startswith("homeassistant.")
    )
    return [
        message
        for message in messages
        if DOMAIN in message and ("deprecated" in message or "stop working" in message)
    ]
