"""The example dashboard's templates render against a real WattHound setup."""
from pathlib import Path

import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from tests.test_integration import METER, W, _setup, _setup_learned, _setup_phases

DASHBOARD = Path(__file__).parent.parent / "docs" / "dashboard.yaml"


def _cards(node):
    if isinstance(node, dict):
        if node.get("type") == "markdown":
            yield node
        for value in node.values():
            yield from _cards(value)
    elif isinstance(node, list):
        for value in node:
            yield from _cards(value)


def _render_all(hass: HomeAssistant) -> list[str]:
    config = yaml.safe_load(DASHBOARD.read_text())
    cards = list(_cards(config))
    assert len(cards) == 4
    return [Template(card["content"], hass).async_render(parse_result=False) for card in cards]


async def test_dashboard_templates(hass: HomeAssistant, hass_storage) -> None:
    await _setup_learned(hass, hass_storage)
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})
    hass.states.async_set(METER, "275", W)
    await hass.async_block_till_done()

    house, on_now, learning, devices = _render_all(hass)
    assert "| House power | 275 W |" in house
    assert "| Explained by WattHound | 60 W |" in house
    assert "| Devices on | 1 of 1 |" in house
    assert "| Kitchen | 60.0 W |" in on_now
    assert "| Kitchen | 🟡 | 60.0 W |" in devices
    assert "Phase" not in devices
    # Every table row on its own line
    assert all(line.startswith("|") for line in devices.splitlines()[:3])


async def test_dashboard_while_learning(hass: HomeAssistant) -> None:
    await _setup(hass)
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})
    await hass.async_block_till_done()

    house, on_now, learning, devices = _render_all(hass)
    assert "| Kitchen | learning… |" in on_now
    assert "| Kitchen | 0 % | 0 | 0 |" in learning
    assert "| Kitchen | 🟡 | – | 0 % |" in devices


async def test_dashboard_shows_phase_column(hass: HomeAssistant) -> None:
    await _setup_phases(hass)
    *_, devices = _render_all(hass)
    lines = devices.splitlines()
    assert "| Phase |" in lines[0]
    assert "| Hall | ⚫ | – | 0 % | – | 0.0 kWh | 0.0 h |" in lines


async def test_dashboard_without_devices(hass: HomeAssistant) -> None:
    house, on_now, learning, devices = _render_all(hass)
    assert "| House power | – |" in house
    assert on_now == "Nothing tracked is on."
    assert devices == "No WattHound devices yet."


async def test_dashboard_on_now_uses_brightness(hass: HomeAssistant, freezer) -> None:
    from tests.test_dimmer import _learn, _light

    await _learn(hass, freezer)  # 60 W at full, 15 W at 25 % brightness
    _light(hass, "on", 64)
    await hass.async_block_till_done()
    _, on_now, _, devices = _render_all(hass)
    assert "| Kitchen | 15.0 W |" in on_now
    assert "| Kitchen | 🟡 | 37.5 W |" in devices  # Learned Power: the average


def test_view_file_matches_dashboard() -> None:
    """docs/dashboard_view.yaml is the same view, for adding to a dashboard."""
    view = yaml.safe_load((DASHBOARD.parent / "dashboard_view.yaml").read_text())
    assert view == yaml.safe_load(DASHBOARD.read_text())["views"][0]
