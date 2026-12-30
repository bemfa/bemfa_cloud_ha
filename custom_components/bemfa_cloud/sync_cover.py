"""Support for bemfa service."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import ATTR_CURRENT_POSITION, DOMAIN
from homeassistant.const import STATE_CLOSED

from .const import TopicSuffix
from .sync import SYNC_TYPES, UNPUBLISHABLE_STATES, ControllableSync


@SYNC_TYPES.register("cover")
class Cover(ControllableSync):
    """Sync a hass cover entity to bemfa cover device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_cover"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.COVER

    @staticmethod
    def _supported_domain() -> str:
        return DOMAIN

    def _generate_msg_payload(self) -> dict[str, Any]:
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        position = state.attributes.get(ATTR_CURRENT_POSITION)
        closed = state.state == STATE_CLOSED
        payload: dict[str, Any] = {"on": not closed}
        if type(position) in (int, float) and 0 <= position <= 100:
            # A closed cover can retain the previous open position.
            payload["v"] = 0 if closed else round(position)
            payload["on"] = payload["v"] != 0
        return payload
