"""How loudly an unreachable device or cloud is logged, through a real Home
Assistant."""

import logging
from unittest.mock import patch

import pytest
from aiohttp import ClientConnectionError, ClientError
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)
from hyxi_cloud_api import HyxiApiClient
from modbus_connection import IllegalDataAddressError, ModbusTimeoutError

from custom_components.hyxi_cloud.const import BASE_URL_DEFAULT
from custom_components.hyxi_cloud.coordinator import _cloud_failure
from tests.integration.entries import HYBRID_INVERTER, set_up_cloud_entry
from tests.integration.test_modbus import (
    _modbus_entry,
    _seeded_connection,
    _seeded_hybrid_connection,
)

OURS = "custom_components.hyxi_cloud"
CONNECTIONS = {"halo": _seeded_connection, "hybrid": _seeded_hybrid_connection}


def _logged(caplog, level: int) -> list[str]:
    """This integration's messages at exactly this level."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(OURS) and record.levelno == level
    ]


@pytest.mark.parametrize("family", sorted(CONNECTIONS))
@pytest.mark.parametrize(
    ("failure", "level"),
    [
        (ModbusTimeoutError("no answer"), logging.INFO),
        (OSError("unplugged"), logging.INFO),
        (IllegalDataAddressError(2, "rejected"), logging.ERROR),
    ],
    ids=["timeout", "link-down", "rejected"],
)
async def test_modbus_poll_failure_level(
    hass: HomeAssistant, caplog, family, failure, level
):
    """A device that can't be reached is information; one that answers with
    a rejection is an error."""
    connection = CONNECTIONS[family]()
    entry = _modbus_entry(hass, modbus_family=family)
    with patch(
        "homeassistant.components.modbus.connection.ModbusConnection",
        return_value=connection,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        connection.for_unit(1).fail_requests(failure)
        caplog.clear()
        caplog.set_level(logging.INFO)

        await coordinator.async_refresh()

    assert not coordinator.last_update_success
    failed = [text for text in _logged(caplog, level) if "Modbus read failed" in text]
    assert len(failed) == 1
    if level == logging.INFO:
        assert not _logged(caplog, logging.ERROR)


@patch("custom_components.hyxi_cloud.coordinator.POLL_RETRY_DELAY", 0)
async def test_cloud_outage_warns_once_and_reports_recovery(
    hass: HomeAssistant, client, caplog
):
    """An outage served from the cache warns once, says so when live data is
    back, and warns again for the next one."""
    entry = await set_up_cloud_entry(hass, client)
    coordinator = entry.runtime_data
    devices = client.poll_devices.return_value
    caplog.set_level(logging.DEBUG)

    for _outage in range(2):
        caplog.clear()
        client.poll_devices.side_effect = TimeoutError("cloud down")
        for _poll in range(3):
            await coordinator.async_refresh()
        assert coordinator.hyxi_metadata["api_status"] == "Offline"
        assert len(_logged(caplog, logging.WARNING)) == 1
        assert not _logged(caplog, logging.ERROR)

        client.poll_devices.side_effect = None
        client.poll_devices.return_value = devices
        for _poll in range(2):
            await coordinator.async_refresh()
        assert coordinator.hyxi_metadata["api_status"] == "Online"
        back = [t for t in _logged(caplog, logging.INFO) if "live data is back" in t]
        assert len(back) == 1


@pytest.mark.parametrize(
    ("failure", "level"),
    [
        (TimeoutError("cloud down"), logging.INFO),
        (ClientConnectionError("no route"), logging.INFO),
        (ClientError("HTTP 500"), logging.ERROR),
    ],
    ids=["timeout", "no-connection", "answered-with-error"],
)
@patch("custom_components.hyxi_cloud.coordinator.POLL_RETRY_DELAY", 0)
async def test_cloud_failure_level_without_a_cache(
    hass: HomeAssistant, client, caplog, failure, level
):
    """With nothing cached to serve, an unreachable cloud is information and
    one that answers with an error is an error."""
    entry = await set_up_cloud_entry(hass, client)
    coordinator = entry.runtime_data
    client.poll_devices.side_effect = failure
    caplog.clear()
    caplog.set_level(logging.INFO)

    with patch.object(coordinator.device_store, "async_load", return_value=None):
        await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert any("unreachable" in text for text in _logged(caplog, level))
    if level == logging.INFO:
        assert not _logged(caplog, logging.ERROR)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"exc": TimeoutError()}, UpdateFailedUnreachable),
        ({"exc": ClientConnectionError()}, UpdateFailedUnreachable),
        ({"text": "<html>oops</html>"}, UpdateFailed),
    ],
    ids=["timeout", "no-connection", "garbled-answer"],
)
async def test_token_request_failure_kind(
    hass: HomeAssistant, aioclient_mock, answer, expected
):
    """The API client wraps what stopped a token request, which still tells an
    unreachable cloud from one answering with an error."""
    aioclient_mock.post(f"{BASE_URL_DEFAULT}/api/authorization/v1/token", **answer)
    api = HyxiApiClient("ak", "sk", BASE_URL_DEFAULT, async_get_clientsession(hass))

    with pytest.raises(ClientError) as raised:
        await api.ensure_token()

    failure = _cloud_failure("down", raised.value)
    assert failure.__class__ is expected


@pytest.mark.parametrize(
    "answer",
    [{}, {"SN_HYB": {**HYBRID_INVERTER, "metrics": {}}}],
    ids=["no-devices", "no-readings"],
)
@patch("custom_components.hyxi_cloud.coordinator.POLL_RETRY_DELAY", 0)
async def test_recovery_waits_for_readings(hass: HomeAssistant, client, caplog, answer):
    """A poll that answers without readings is not reported as live data."""
    entry = await set_up_cloud_entry(hass, client)
    coordinator = entry.runtime_data
    devices = client.poll_devices.return_value
    client.poll_devices.side_effect = TimeoutError("cloud down")
    await coordinator.async_refresh()
    caplog.clear()
    caplog.set_level(logging.INFO)

    client.poll_devices.side_effect = None
    client.poll_devices.return_value = answer
    await coordinator.async_refresh()
    assert not [t for t in _logged(caplog, logging.INFO) if "live data" in t]

    client.poll_devices.return_value = devices
    await coordinator.async_refresh()
    assert len([t for t in _logged(caplog, logging.INFO) if "live data" in t]) == 1
