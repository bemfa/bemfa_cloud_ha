"""Support for syncing Home Assistant water heaters to Bemfa Cloud."""

from __future__ import annotations

from typing import Any

from homeassistant.components.water_heater import (
    ATTR_CURRENT_TEMPERATURE,
    DOMAIN,
)
from homeassistant.const import ATTR_TEMPERATURE, STATE_OFF

from .const import TopicSuffix
from .sync import (
    SYNC_TYPES,
    UNPUBLISHABLE_STATES,
    ControllableSync,
    temperature_celsius,
)


@SYNC_TYPES.register("water_heater")
class WaterHeater(ControllableSync):
    """Sync a Home Assistant water heater to Bemfa water heater device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_water_heater"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.WATER_HEATER

    @staticmethod
    def _supported_domain() -> str:
        return DOMAIN

    def _generate_msg_payload(self) -> dict[str, Any]:
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        attributes = state.attributes
        payload: dict[str, Any] = {"on": state.state != STATE_OFF}
        for field, attr in (("t", ATTR_TEMPERATURE), ("ct", ATTR_CURRENT_TEMPERATURE)):
            value = temperature_celsius(
                attributes.get(attr), self._hass.config.units.temperature_unit
            )
            if value is not None and 0 <= value <= 100:
                payload[field] = round(value, 1)
        if isinstance(attributes.get("heating"), bool):
            payload["heating"] = attributes["heating"]
        return payload
