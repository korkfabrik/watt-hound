"""Entity names: translated for display, entity IDs the same in every language."""
from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.translation import async_get_cached_translations

from .const import DOMAIN


class StableObjectId:
    """Mixin, in front of the entity class: entity IDs without translation.

    Home Assistant builds the ID of a new entity from its translated name in
    some languages, German among them. Dashboards, automations and the README
    rely on sensor.<name>_learned_power, so the translation key is used, which
    is the English name as a slug.
    """

    _attr_has_entity_name = True
    _attr_translation_key: str

    @property
    def suggested_object_id(self) -> str:
        return self._attr_translation_key


@callback
def button_name(hass: HomeAssistant, key: str) -> str:
    """Name of a WattHound button as Home Assistant shows it, for messages."""
    names = async_get_cached_translations(hass, hass.config.language, "entity", DOMAIN)
    return names.get(
        f"component.{DOMAIN}.entity.button.{key}.name", key.replace("_", " ").capitalize()
    )
