"""Support for bemfa service."""

import math
from typing import Any

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant

from .const import (
    TopicSuffix,
)
from .sync import SYNC_TYPES, UNPUBLISHABLE_STATES, Sync, temperature_celsius
from .utils import has_key

SENSOR_PAYLOAD_BY_DEVICE_CLASS = {
    SensorDeviceClass.TEMPERATURE: "t",
    SensorDeviceClass.HUMIDITY: "h",
    SensorDeviceClass.ILLUMINANCE: "illuminance",
    SensorDeviceClass.PM25: "pm25",
    SensorDeviceClass.CO2: "co2",
}


@SYNC_TYPES.register("sensor")
class Sensor(Sync):
    """Sync a hass sensor entity to bemfa sensor device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_sensor"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.SENSOR

    @classmethod
    def collect_supported_syncs(cls, hass: HomeAssistant):
        """Collect supported hass sensor entities."""
        return [
            cls(hass, state.entity_id, state.name)
            for state in hass.states.async_all(SENSOR_DOMAIN)
            if cls._payload_name(state.attributes) is not None
        ]

    def get_watched_entity_ids(self) -> list[str]:
        return [self._entity_id]

    def _generate_msg_payload(self) -> dict[str, Any]:
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        payload_name = self._payload_name(state.attributes)
        if payload_name is None:
            return {}

        try:
            value = float(state.state)
        except ValueError:
            return {}
        if not math.isfinite(value):
            return {}
        if payload_name == "t":
            unit = state.attributes.get(
                ATTR_UNIT_OF_MEASUREMENT, self._hass.config.units.temperature_unit
            )
            temperature = temperature_celsius(value, unit)
            return {"t": temperature} if temperature is not None else {}
        if payload_name == "h" and not 0 <= value <= 100:
            return {}
        return {payload_name: int(value) if value.is_integer() else value}

    @staticmethod
    def _payload_name(attributes: dict[str, Any]) -> str | None:
        if not has_key(attributes, ATTR_DEVICE_CLASS):
            return None
        return SENSOR_PAYLOAD_BY_DEVICE_CLASS.get(attributes[ATTR_DEVICE_CLASS])
