"""Fixtures shared by the integration tests."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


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
    import custom_components.hyxi_cloud as integration

    with patch(
        "custom_components.hyxi_cloud.async_unload_entry",
        wraps=integration.async_unload_entry,
    ) as unload:
        yield unload
