# Contributing to WattHound

## Development

```bash
pip install pytest-homeassistant-custom-component
pytest
```

To test against a Home Assistant release that is newer than the test plugin (currently 2026.12), install it on top and use the start script:

```bash
pip install pytest-homeassistant-custom-component homeassistant==2026.12.2
python scripts/pytest_ha_next.py
```

## Releasing

Raise `version` in `custom_components/watt_hound/manifest.json` and push to `main`. When the *Validate* workflow has passed, the *Release* workflow creates the GitHub release `vX.Y.Z` with generated notes. The Marketplace offers it as an update.
