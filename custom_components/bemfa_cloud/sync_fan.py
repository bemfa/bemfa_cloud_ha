"""Support for bemfa service."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from homeassistant.components.fan import (
    ATTR_OSCILLATING,
    ATTR_PERCENTAGE,
    ATTR_PERCENTAGE_STEP,
    DOMAIN,
)
from homeassistant.const import ATTR_DEVICE_CLASS, STATE_ON

from .const import TopicSuffix
from .sync import SYNC_TYPES, UNPUBLISHABLE_STATES, ControllableSync, fan_levels


@SYNC_TYPES.register("fan")
class Fan(ControllableSync):
    """Sync a hass fan entity to bemfa fan device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_fan"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.FAN

    @staticmethod
    def _supported_domain() -> str:
        return DOMAIN

    @classmethod
    def collect_supported_syncs(cls, hass):
        return [
            cls(hass, state.entity_id, state.name)
            for state in hass.states.async_all(cls._supported_domain())
            if state.attributes.get(ATTR_DEVICE_CLASS) != "air_purifier"
        ]

    def _generate_msg_payload(self) -> dict[str, Any]:
        """Generate a Bemfa fan JSON message, keeping speed when turned off."""
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        payload: dict[str, Any] = {"on": state.state == STATE_ON}
        if speed := self._fan_speed_value(state.attributes):
            payload["v"] = speed
        oscillating = state.attributes.get(ATTR_OSCILLATING)
        if isinstance(oscillating, bool):
            payload["l2r"] = 360 if oscillating else 0
        return payload

    @staticmethod
    def _fan_speed_value(attributes: Mapping[str, Any]) -> int | None:
        """Return Bemfa fan speed value in the supported 1-5 range."""
        percentage = attributes.get(ATTR_PERCENTAGE)
        levels = fan_levels(attributes.get(ATTR_PERCENTAGE_STEP))
        if (
            not levels
            or type(percentage) not in (int, float)
            or not 0 < percentage <= 100
        ):
            return None
        return max(1, round(percentage * levels / 100))


@SYNC_TYPES.register("air_purifier")
class AirPurifier(Fan):
    """Sync a fan-mode air purifier to Bemfa air purifier device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_air_purifier"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.AIR_PURIFIER

    @classmethod
    def collect_supported_syncs(cls, hass):
        return [
            cls(hass, state.entity_id, state.name)
            for state in hass.states.async_all(cls._supported_domain())
            if state.attributes.get(ATTR_DEVICE_CLASS) == "air_purifier"
        ]

    def _generate_msg_payload(self) -> dict[str, Any]:
        """Generate a Bemfa air purifier JSON message."""
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        payload: dict[str, Any] = {"on": state.state == STATE_ON}
        attrs = state.attributes
        percentage = attrs.get(ATTR_PERCENTAGE)
        if type(percentage) in (int, float) and 0 <= percentage <= 100:
            payload["p"] = round(percentage, 1)
            payload["v"] = math.ceil(payload["p"] / 20)
        for key, allowed in (
            ("aq", ("good", "fair", "poor", "very_poor", "severe", "unknown")),
            ("filter", ("clean", "dirty", "needs_replacement", "unknown")),
            ("life_state", ("new", "good", "replace_soon", "replace_now", "unknown")),
        ):
            if attrs.get(key) in allowed:
                payload[key] = attrs[key]
        life = attrs.get("life")
        if type(life) is int and 0 <= life <= 100:
            payload["life"] = life
        return payload
