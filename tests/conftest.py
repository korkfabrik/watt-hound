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


@pytest.fixture
async def background_done(hass):
    """Let WattHound finish reading before the recorder's database is removed.

    The watchdog reads past nights in a background task, which plain
    async_block_till_done() does not wait for.
    """
    yield
    await hass.async_block_till_done(wait_background_tasks=True)
