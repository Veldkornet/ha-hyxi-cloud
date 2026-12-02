"""Tests for HYXI Cloud custom services."""

from unittest.mock import AsyncMock, MagicMock, patch

import probatio as vol
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.hyxi_cloud.const import DOMAIN
from custom_components.hyxi_cloud.services import (
    _battery_mode_row,
    _resolve_battery_mode_targets,
    setup_services,
)
from custom_components.hyxi_cloud.subscriptions import SubscriptionError


@pytest.fixture(autouse=True)
def loaded():
    """The loaded entries' coordinators by entry ID, filled in by each test
    without setting real entries up."""
    coordinators: dict = {}
    with patch(
        "custom_components.hyxi_cloud.services._loaded_coordinators",
        return_value=coordinators,
    ):
        yield coordinators


@pytest.fixture
def mock_entry():
    entry = MagicMock()
    entry.entry_id = "entry_123"
    entry.data = {}
    entry.options = {}
    return entry


@pytest.fixture
def mock_coordinator(mock_entry):
    coordinator = MagicMock()
    coordinator.entry = mock_entry
    coordinator.client = MagicMock()
    coordinator.client.cancel_subscription = AsyncMock(return_value={"success": True})
    coordinator.protection_controllers = {}
    coordinator.engine = None
    return coordinator


@pytest.mark.asyncio
async def test_service_call_success(hass, mock_coordinator, loaded):
    """Test that the cancel_subscription service calls SDK method successfully."""
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)

    await hass.services.async_call(
        DOMAIN,
        "cancel_subscription",
        {"subscribe_code": " test-code-abc "},
        blocking=True,
    )

    mock_coordinator.client.cancel_subscription.assert_awaited_once_with(
        "test-code-abc"
    )


@pytest.mark.asyncio
async def test_service_call_empty_code(hass, mock_coordinator, loaded):
    """A blank subscription code is rejected by the service schema."""
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "cancel_subscription",
            {"subscribe_code": "   "},
            blocking=True,
        )


@pytest.mark.asyncio
async def test_service_call_no_coordinators(hass):
    """Test service raises error if no integration coordinators are loaded."""
    # Ensure service is registered
    setup_services(hass)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "cancel_subscription",
            {"subscribe_code": "some-code"},
            blocking=True,
        )
    assert err.value.translation_key == "no_cloud_entry"


def _cancel_log_record(caplog):
    """The one log record of a failed manual cancel."""
    [record] = [r for r in caplog.records if "Error manual cancelling" in r.message]
    return record


@pytest.mark.asyncio
async def test_service_call_api_failure(hass, mock_coordinator, caplog, loaded):
    """Test service raises error if HYXI refuses the cancel, and logs the
    refusal without a traceback."""
    mock_coordinator.client.cancel_subscription.side_effect = SubscriptionError(
        "Invalid subscribe code"
    )
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)

    with pytest.raises(
        HomeAssistantError,
        match="Failed to cancel subscription: Invalid subscribe code",
    ):
        await hass.services.async_call(
            DOMAIN,
            "cancel_subscription",
            {"subscribe_code": "bad-code"},
            blocking=True,
        )

    record = _cancel_log_record(caplog)
    assert "Invalid subscribe code" in record.message
    assert not record.exc_info


@pytest.mark.asyncio
async def test_service_call_unexpected_error_keeps_traceback(
    hass, mock_coordinator, caplog, loaded
):
    """An error other than HYXI's rejection is logged with its traceback."""
    mock_coordinator.client.cancel_subscription.side_effect = AttributeError("bug")
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)

    with pytest.raises(HomeAssistantError, match="Failed to cancel subscription: bug"):
        await hass.services.async_call(
            DOMAIN,
            "cancel_subscription",
            {"subscribe_code": "bad-code"},
            blocking=True,
        )

    record = _cancel_log_record(caplog)
    assert record.exc_info is not None


@pytest.mark.asyncio
async def test_service_call_api_exception(hass, mock_coordinator, loaded):
    """Test service raises error if client cancel API raises exception."""
    mock_coordinator.client.cancel_subscription.side_effect = RuntimeError(
        "network timeout"
    )
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)

    with pytest.raises(
        HomeAssistantError, match="Failed to cancel subscription: network timeout"
    ):
        await hass.services.async_call(
            DOMAIN,
            "cancel_subscription",
            {"subscribe_code": "bad-code"},
            blocking=True,
        )


@pytest.mark.asyncio
async def test_cancel_uses_the_entry_whose_credentials_hold_the_code(
    hass, mock_entry, loaded
):
    """The service cancels through the cloud entry whose HYXI list holds
    the code, skipping Modbus entries and other credentials, then refreshes
    the list for the entries on those credentials."""
    from types import SimpleNamespace

    def coordinator(transport, codes):
        coord = MagicMock()
        coord.entry = MagicMock(data={"transport": transport})
        coord.subscriptions = [SimpleNamespace(subscribe_code=c) for c in codes]
        coord.client.cancel_subscription = AsyncMock(return_value={"success": True})
        coord.client.list_subscriptions = AsyncMock(return_value=[])
        return coord

    modbus = coordinator("modbus", [])
    other = coordinator("cloud", ["other-code"])
    holder = coordinator("cloud", ["the-code"])
    twin = coordinator("cloud", ["the-code"])
    holder.client.access_key = twin.client.access_key = "same-key"
    loaded |= {
        "modbus": modbus,
        "other": other,
        "holder": holder,
        "twin": twin,
    }
    setup_services(hass)

    await hass.services.async_call(
        DOMAIN, "cancel_subscription", {"subscribe_code": "the-code"}, blocking=True
    )

    holder.client.cancel_subscription.assert_awaited_once_with("the-code")
    other.client.cancel_subscription.assert_not_called()
    modbus.client.cancel_subscription.assert_not_called()
    # The list is fetched once and shared with the entry on the same keys.
    holder.client.list_subscriptions.assert_awaited_once()
    twin.client.list_subscriptions.assert_not_called()
    assert twin.subscriptions == []
    assert other.subscriptions != []


# ── set_battery_mode ───────────────────────────────────────────────────


def _fake_device(serial="SN1", entry_id="entry_123", entry_ids=None):
    return MagicMock(
        identifiers={(DOMAIN, serial)},
        config_entry_id=entry_id,
        config_entries=list(entry_ids or [entry_id]),
    )


@pytest.fixture
def battery_mode_env(hass, mock_coordinator, mock_entry, loaded):
    """A registered set_battery_mode service, a control-capable coordinator
    holding one serial, and patched device/entity registries."""
    mock_entry.title = "HYXI"
    mock_entry.options = {"enable_battery_control": True}
    mock_coordinator.data = {
        "SN1": {"device_name": "Inverter", "device_type_code": "HYBRID_INVERTER"}
    }
    mock_coordinator.engine = None
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)

    dev_reg = MagicMock()
    dev_reg.async_get.return_value = _fake_device()
    ent_reg = MagicMock()
    with (
        patch(
            "custom_components.hyxi_cloud.services.dr.async_get", return_value=dev_reg
        ),
        patch(
            "custom_components.hyxi_cloud.services.er.async_get", return_value=ent_reg
        ),
        patch(
            "custom_components.hyxi_cloud.control.async_send_battery_mode",
            new_callable=AsyncMock,
        ) as send,
    ):
        yield hass, mock_coordinator, mock_entry, send


@pytest.mark.asyncio
async def test_set_battery_mode_registered(hass, mock_coordinator, loaded):
    loaded |= {"entry_123": mock_coordinator}
    setup_services(hass)
    assert hass.services.has_service(DOMAIN, "set_battery_mode")


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_set_battery_mode_success_forwards_to_the_helper(battery_mode_env):
    hass, coordinator, _entry, send = battery_mode_env

    await hass.services.async_call(
        DOMAIN,
        "set_battery_mode",
        {"device_id": "dev1", "mode": "charge", "power": 2500},
        blocking=True,
    )

    send.assert_awaited_once_with(hass, coordinator, "SN1", "charge", power=2500)


@pytest.mark.asyncio
async def test_set_battery_mode_no_target_raises(battery_mode_env):
    hass, _coordinator, _entry, send = battery_mode_env

    with pytest.raises(ServiceValidationError, match="No HYXI inverter matched"):
        await hass.services.async_call(
            DOMAIN, "set_battery_mode", {"mode": "idle"}, blocking=True
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_set_battery_mode_requires_device_control(battery_mode_env):
    hass, _coordinator, entry, send = battery_mode_env
    entry.options = {"enable_battery_control": False}

    with pytest.raises(ServiceValidationError, match="Device Control is not enabled"):
        await hass.services.async_call(
            DOMAIN,
            "set_battery_mode",
            {"device_id": "dev1", "mode": "idle"},
            blocking=True,
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_set_battery_mode_blocked_while_energy_manager_runs(battery_mode_env):
    hass, coordinator, _entry, send = battery_mode_env
    coordinator.engine = MagicMock(enabled=True, sn="SN1", status="running")

    with pytest.raises(ServiceValidationError, match="Energy Manager is managing"):
        await hass.services.async_call(
            DOMAIN,
            "set_battery_mode",
            {"device_id": "dev1", "mode": "discharge"},
            blocking=True,
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_set_battery_mode_preflights_soc_protection(battery_mode_env):
    """A charge command to a battery at SOC-max is rejected before any
    command goes out -- the same guard the mode buttons apply."""
    hass, coordinator, _entry, send = battery_mode_env
    controller = MagicMock()
    controller.should_block_manual_charge.return_value = True
    coordinator.protection_controllers = {"SN1": controller}

    with pytest.raises(HomeAssistantError, match="SOC Maximum"):
        await hass.services.async_call(
            DOMAIN,
            "set_battery_mode",
            {"device_id": "dev1", "mode": "charge"},
            blocking=True,
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_set_battery_mode_force_overrides_the_energy_manager(battery_mode_env):
    hass, coordinator, _entry, send = battery_mode_env
    coordinator.engine = MagicMock(enabled=True, sn="SN1", status="running")

    await hass.services.async_call(
        DOMAIN,
        "set_battery_mode",
        {"device_id": "dev1", "mode": "discharge", "force": True},
        blocking=True,
    )
    send.assert_awaited_once_with(hass, coordinator, "SN1", "discharge", power=None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("cloud_battery_control")
async def test_set_battery_mode_resolves_an_entity_target(battery_mode_env):
    hass, coordinator, _entry, send = battery_mode_env
    with patch("custom_components.hyxi_cloud.services.er.async_get") as ent_reg_get:
        ent_reg_get.return_value.async_get.return_value = MagicMock(device_id="dev1")
        await hass.services.async_call(
            DOMAIN,
            "set_battery_mode",
            {"entity_id": "sensor.hyxi_sn1_batsoc", "mode": "idle"},
            blocking=True,
        )
    send.assert_awaited_once_with(hass, coordinator, "SN1", "idle", power=None)


def test_resolve_battery_mode_targets_skips_unknown_and_foreign_devices(
    hass, mock_coordinator, loaded
):
    loaded |= {"entry_123": mock_coordinator}
    mock_coordinator.data = {"SN1": {}}

    unknown = MagicMock(
        identifiers={("other_domain", "x")}, config_entry_id="entry_123"
    )
    not_polled = _fake_device("SN_GONE")

    dev_reg = MagicMock()
    devices = {"a": None, "b": unknown, "c": not_polled}
    dev_reg.async_get.side_effect = lambda device_id, **_: devices[device_id]
    with (
        patch(
            "custom_components.hyxi_cloud.services.dr.async_get", return_value=dev_reg
        ),
        patch(
            "custom_components.hyxi_cloud.services.er.async_get",
            return_value=MagicMock(),
        ),
    ):
        rows = _resolve_battery_mode_targets(hass, {"a", "b", "c"}, set())
    assert not rows


def _coordinator_for(entry_id: str, transport: str | None, device_code: str):
    coordinator = MagicMock()
    coordinator.entry.entry_id = entry_id
    coordinator.entry.data = {"transport": transport} if transport else {}
    coordinator.data = {"SN1": {"device_type_code": device_code}}
    return coordinator


@pytest.mark.parametrize("order", [("cloud", "modbus"), ("modbus", "cloud")])
def test_a_composite_device_on_cloud_and_modbus_resolves_to_modbus(order):
    """The device Home Assistant restores for a pre-split device ID spans the
    cloud and Modbus entries and is switched through the Modbus entry,
    whichever comes first."""
    coordinators = {
        "cloud": _coordinator_for("cloud", None, "HYBRID_INVERTER"),
        "modbus": _coordinator_for("modbus", "modbus", "HYBRID_INVERTER"),
    }
    device = _fake_device("SN1", "cloud", entry_ids=order)

    row = _battery_mode_row(device, coordinators, composite=True)

    assert row[1] is coordinators["modbus"]


def test_a_regular_device_resolves_to_its_own_entry():
    """A per-entry device is not spread over the entries its serial is also
    polled by."""
    coordinators = {
        "cloud": _coordinator_for("cloud", None, "HYBRID_INVERTER"),
        "modbus": _coordinator_for("modbus", "modbus", "HYBRID_INVERTER"),
    }
    device = _fake_device("SN1", "cloud", entry_ids=("cloud", "modbus"))

    row = _battery_mode_row(device, coordinators)

    assert row[1] is coordinators["cloud"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["modbus", None], ids=["modbus", "cloud"])
async def test_set_battery_mode_names_a_device_without_a_battery(
    battery_mode_env, transport
):
    """A non-battery device is refused as having no battery on either
    transport, not pointed at Modbus."""
    hass, coordinator, entry, send = battery_mode_env
    entry.data = {"transport": transport} if transport else {}
    coordinator.data["SN1"]["device_type_code"] = "MICRO_INVERTER"

    with pytest.raises(ServiceValidationError, match="has no battery"):
        await hass.services.async_call(
            DOMAIN,
            "set_battery_mode",
            {"device_id": "dev1", "mode": "idle"},
            blocking=True,
        )
    send.assert_not_awaited()
