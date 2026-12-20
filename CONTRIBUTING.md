# Contributing to WattHound

## Development

WattHound supports Home Assistant 2026.12 and newer. The tests need Python 3.14. The test plugin is not yet built for HA 2026.12, so install HA on top and run the tests through the start script:

```bash
pip install "pytest-homeassistant-custom-component==0.13.375"
pip install "homeassistant==2026.12.2"
python scripts/pytest_ha_next.py
```

Once a plugin release for HA 2026.12 exists, plain `pytest` works and the start script can go.

## Releasing

Raise `version` in `custom_components/watt_hound/manifest.json`, add a short `## X.Y.Z` section to `CHANGELOG.md` (Validate fails without it) and push to `main`. When the *Validate* workflow has passed, the *Release* workflow creates the GitHub release `vX.Y.Z` with that section as release notes, which the Marketplace shows. If the release already exists, its notes are updated from `CHANGELOG.md`.
