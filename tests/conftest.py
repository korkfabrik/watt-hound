"""Shared fixtures for WattHound tests."""
import pytest


@pytest.fixture
def recorder_first():
    """Overridden by modules that need the recorder: it must start before hass."""
    return None


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_first, enable_custom_integrations):
    """Allow loading custom_components/ in every test."""
    yield
