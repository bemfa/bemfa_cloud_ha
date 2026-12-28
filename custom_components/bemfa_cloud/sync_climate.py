"""Support for bemfa service."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_FAN_MODES,
    ATTR_HVAC_MODES,
    ATTR_PRESET_MODE,
    ATTR_SWING_MODE,
    ATTR_SWING_MODES,
    DOMAIN,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import TopicSuffix
from .sync import (
    CLIMATE_FAN_CONFIG_KEYS,
    CLIMATE_SWING_CONFIG_KEYS,
    CLIMATE_SWING_VALUES,
    SYNC_TYPES,
    UNPUBLISHABLE_STATES,
    ControllableSync,
    _climate_current_swing_axes,
    _climate_fan_mode,
    _climate_supported_modes,
    _climate_swing_mode,
    temperature_celsius,
)

SUPPORTED_HVAC_MODES = _climate_supported_modes()


def _fan_value(attributes: Mapping[str, Any], config: dict[str, str]) -> int | None:
    """Only report a speed that round-trips through the device's mapping."""
    current = attributes.get(ATTR_FAN_MODE)
    if not current:
        return None
    for value, key in CLIMATE_FAN_CONFIG_KEYS.items():
        if config.get(key) == current:
            return value
    modes = attributes.get(ATTR_FAN_MODES) or []
    # Without a list of manual speeds only an explicit auto mode is unambiguous.
    if not modes:
        return 0 if _climate_fan_mode(0, config, [current]) == current else None
    for speed in CLIMATE_FAN_CONFIG_KEYS:
        if _climate_fan_mode(speed, config, modes) == current:
            return speed
    return None


def _bemfa_climate_mode(state: str, attributes: Mapping[str, Any]) -> int | None:
    preset_mode = str(attributes.get(ATTR_PRESET_MODE, "")).lower()
    if preset_mode in ("sleep", "sleep_mode", "睡眠"):
        return 6
    if preset_mode in ("eco", "energy_saving", "节能"):
        return 7
    if state in SUPPORTED_HVAC_MODES:
        return SUPPORTED_HVAC_MODES.index(state) + 1
    return None


@SYNC_TYPES.register("climate")
class Climate(ControllableSync):
    """Sync a hass climate entity to bemfa climate device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_climate"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.CLIMATE

    @staticmethod
    def _supported_domain() -> str:
        return DOMAIN

    @classmethod
    def collect_supported_syncs(cls, hass):
        syncs = []
        for state in hass.states.async_all(cls._supported_domain()):
            hvac_modes = state.attributes.get(ATTR_HVAC_MODES) or []
            if HVACMode.COOL not in hvac_modes:
                continue
            syncs.append(cls(hass, state.entity_id, state.name))
        return syncs

    def generate_details_schema(self) -> dict[str, Any]:
        schema = super().generate_details_schema()
        state = self._hass.states.get(self._entity_id)
        if state is None:
            return schema
        fan_modes = state.attributes.get(ATTR_FAN_MODES) or []
        swing_modes = state.attributes.get(ATTR_SWING_MODES) or []
        # Do not silently assign the first option to unmapped speeds or axes.
        for options, suggestions in (
            (
                fan_modes,
                {
                    key: _climate_fan_mode(speed, self._config, fan_modes)
                    for speed, key in CLIMATE_FAN_CONFIG_KEYS.items()
                },
            ),
            (
                swing_modes,
                {
                    key: _climate_swing_mode(self._config, axes)
                    for key, axes in zip(
                        CLIMATE_SWING_CONFIG_KEYS, CLIMATE_SWING_VALUES
                    )
                },
            ),
        ):
            if not options:
                continue
            selector = SelectSelector(
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
            )
            for key, value in suggestions.items():
                description = {"suggested_value": value} if value in options else {}
                schema[vol.Optional(key, description=description)] = selector
        return schema

    def _generate_msg_payload(self) -> dict[str, Any]:
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in UNPUBLISHABLE_STATES:
            return {}

        attributes = state.attributes
        on = state.state != HVACMode.OFF
        payload: dict[str, Any] = {"on": on}

        if on:
            mode = _bemfa_climate_mode(state.state, attributes)
            if mode is not None:
                payload["mode"] = mode

        temperature = temperature_celsius(
            attributes.get(ATTR_TEMPERATURE), self._hass.config.units.temperature_unit
        )
        if temperature is not None:
            payload["t"] = temperature
        if self._get_topic_suffix() == TopicSuffix.THERMOSTAT:
            return payload

        fan_value = _fan_value(attributes, self._config)
        if fan_value is not None:
            payload["fan"] = fan_value

        swing_value = _climate_current_swing_axes(
            self._config, attributes.get(ATTR_SWING_MODE)
        )
        if swing_value is not None:
            l2r, u2d = swing_value
            payload["l2r"] = 360 if l2r else 0
            payload["u2d"] = 360 if u2d else 0

        return payload


@SYNC_TYPES.register("thermostat")
class Thermostat(Climate):
    """Sync a Home Assistant thermostat-like climate to Bemfa thermostat device."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_thermostat"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.THERMOSTAT

    @classmethod
    def collect_supported_syncs(cls, hass):
        return [
            cls(hass, state.entity_id, state.name)
            for state in hass.states.async_all(cls._supported_domain())
            if HVACMode.COOL not in (state.attributes.get(ATTR_HVAC_MODES) or [])
        ]
