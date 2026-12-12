"""Run the test suite against a Home Assistant release newer than the one
pytest-homeassistant-custom-component was built for (e.g. HA 2026.12).

Bridges two gaps until the test plugin catches up:
* HA 2026.12 aliases ``httpx`` to ``httpx2`` on import, which must happen
  before pytest plugins (respx) import ``httpx``.
* ``_clear_logger_overwrites`` moved to ``homeassistant.components.logger.helpers``.

Usage: python scripts/pytest_ha_next.py [pytest args]
"""
import sys

import homeassistant  # noqa: F401  (sets up the httpx -> httpx2 alias)
import homeassistant.components.logger as ha_logger

if not hasattr(ha_logger, "_clear_logger_overwrites"):
    from homeassistant.components.logger.helpers import _clear_logger_overwrites

    ha_logger._clear_logger_overwrites = _clear_logger_overwrites

import pytest  # noqa: E402

sys.exit(pytest.main(sys.argv[1:]))
