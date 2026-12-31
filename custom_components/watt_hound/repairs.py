"""The dialog that starts a calibration (Settings → Repairs).

Pressing *Calibrate* puts the plan there. Home Assistant lets only
administrators open and confirm it, and neither a button press nor an
automation can. Nothing else in WattHound creates a repair.
"""
from __future__ import annotations

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN


class ConfirmCalibrationFlow(RepairsFlow):
    """Shows the plan; confirming starts exactly this plan."""

    def __init__(self, data: dict[str, str | int | float | None], placeholders: dict | None) -> None:
        self._entry_id = data["entry_id"]
        self._plan_id = data["plan_id"]
        self._placeholders = placeholders

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=self._placeholders,
            )
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._entry_id)
        error = "expired" if coordinator is None else coordinator.calibration.confirm(self._plan_id)
        if error is not None:
            return self.async_abort(reason=error)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    return ConfirmCalibrationFlow(data or {}, issue.translation_placeholders if issue else None)
