"""Support for bemfa service."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    DOMAIN,
)
from homeassistant.const import STATE_ON

from .const import TopicSuffix
from .sync import SYNC_TYPES, UNPUBLISHABLE_STATES, ControllableSync


@SYNC_TYPES.register("light")
class Light(ControllableSync):
    """Sync a hass light entity to bemfa light device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_light"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.LIGHT

    @staticmethod
    def _supported_domain() -> str:
        return DOMAIN

    def _generate_msg_payload(self) -> dict[str, Any]:
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        attributes = state.attributes
        payload: dict[str, Any] = {"on": state.state == STATE_ON}
        brightness = attributes.get(ATTR_BRIGHTNESS)
        if type(brightness) in (float, int) and 0 <= brightness <= 255:
            payload["bri"] = round(brightness * 100 / 255)
        # HA may expose both converted RGB and a previous color temperature.
        mode = attributes.get("color_mode")
        kelvin = attributes.get(ATTR_COLOR_TEMP_KELVIN)
        rgb = attributes.get(ATTR_RGB_COLOR)
        if (
            mode in (None, "color_temp")
            and type(kelvin) is int
            and 2000 <= kelvin <= 9000
        ):
            payload["tv"] = kelvin
        elif (
            mode in (None, "rgb", "rgbw", "rgbww", "hs", "xy")
            and isinstance(rgb, (tuple, list))
            and len(rgb) == 3
            and all(
                type(component) is int and 0 <= component <= 255 for component in rgb
            )
        ):
            payload.update(tv=0, r=rgb[0], g=rgb[1], b=rgb[2])
        return payload
