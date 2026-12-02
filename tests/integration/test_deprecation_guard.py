"""Tests for the guard that fails a test on Home Assistant's deprecation
warnings about this integration."""

import logging

import pytest

from tests.integration.entries import home_assistant_warnings_about_us


def _record(name: str, level: int, message: str) -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, message, None, None)


@pytest.mark.parametrize(
    "message",
    [
        "Detected that custom integration 'hyxi_cloud' sets "
        + "`DeviceInfo['via_device_id']`; set the attribute instead, which is "
        + "deprecated",
        "The deprecated alias UNDEFINED was used from hyxi_cloud. It will be "
        + "removed in HA Core 2027.12.",
        "Detected that custom integration 'hyxi_cloud' calls x. This will stop "
        + "working in Home Assistant 2027.1.0",
    ],
)
def test_a_deprecation_warning_from_home_assistant_is_found(message):
    records = [_record("homeassistant.helpers.frame", logging.WARNING, message)]

    assert home_assistant_warnings_about_us(records) == [message]


@pytest.mark.parametrize(
    "record",
    [
        _record(
            "homeassistant.config_entries",
            logging.WARNING,
            "Config entry 'x' for hyxi_cloud integration not ready yet",
        ),
        _record(
            "homeassistant.helpers.frame",
            logging.INFO,
            "custom integration 'hyxi_cloud' is deprecated",
        ),
        _record(
            "custom_components.hyxi_cloud",
            logging.WARNING,
            "hyxi_cloud: a deprecated field was seen",
        ),
        _record(
            "homeassistant.helpers.frame",
            logging.WARNING,
            "Detected that custom integration 'other' sets it, deprecated",
        ),
    ],
    ids=["failed-setup", "below-warning", "our-own-logger", "another-integration"],
)
def test_other_log_records_are_not_found(record):
    assert not home_assistant_warnings_about_us([record])
