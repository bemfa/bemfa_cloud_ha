"""Translate Bemfa TV properties and ordered media actions to HA services."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from homeassistant.components.media_player import DOMAIN
from homeassistant.components.media_player import MediaPlayerEntityFeature as Feature
from homeassistant.core import State

from .const import TopicSuffix
from .sync import SYNC_TYPES, ControllableSync

_INPUTS = {"tv", "hdmi_1", "hdmi_2"}
_APPS = {"home", "youtube", "netflix"}
_PLAY = {"playing": "media_play", "paused": "media_pause", "stopped": "media_stop"}
_CHANNEL = re.compile(r"[0-9](?:[0-9.\-]{0,30}[0-9])?")
_ACTIONS = {"next": "media_next_track", "prev": "media_previous_track"}
_LEGACY_ACTIONS = {
    **_ACTIONS,
    "chup": "media_next_track",
    "chdown": "media_previous_track",
    "previous": "media_previous_track",
    "volup": "volume_up",
    "volume_up": "volume_up",
    "voldown": "volume_down",
    "volume_down": "volume_down",
}
_REQUIRED = {
    "turn_on": Feature.TURN_ON,
    "turn_off": Feature.TURN_OFF,
    "volume_up": Feature.VOLUME_STEP | Feature.VOLUME_SET,
    "volume_down": Feature.VOLUME_STEP | Feature.VOLUME_SET,
    "volume_set": Feature.VOLUME_SET,
    "volume_mute": Feature.VOLUME_MUTE,
    "media_next_track": Feature.NEXT_TRACK,
    "media_previous_track": Feature.PREVIOUS_TRACK,
    "media_play": Feature.PLAY,
    "media_pause": Feature.PAUSE,
    "media_stop": Feature.STOP,
    "select_source": Feature.SELECT_SOURCE,
    "play_media": Feature.PLAY_MEDIA,
}
_Call = tuple[str, str, dict[str, Any]]


def _source_key(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    key = name.strip().lower()
    return re.sub(r"^hdmi[ _-]?([12])$", r"hdmi_\1", key)


def _snapshot(state: State) -> dict[str, Any]:
    if state.state not in (
        "playing",
        "paused",
        "idle",
        "buffering",
        "on",
        "off",
        "standby",
    ):
        return {}
    attrs = state.attributes
    on = state.state not in ("off", "standby")
    result: dict[str, Any] = {
        "on": on,
        "activity": "active"
        if on
        else ("standby" if state.state == "standby" else "inactive"),
    }
    if state.state in ("playing", "paused"):
        result["play"] = state.state
    elif state.state == "idle":
        result["play"] = "stopped"
    volume = attrs.get("volume_level")
    if type(volume) in (float, int) and 0 <= volume <= 1:
        result["vol"] = round(volume * 100)
    if isinstance(attrs.get("is_volume_muted"), bool):
        result["mute"] = attrs["is_volume_muted"]
    channel = attrs.get("media_channel")
    if isinstance(channel, str) and _CHANNEL.fullmatch(channel):
        result["ch"] = channel
    source = _source_key(attrs.get("source"))
    if source in _INPUTS:
        result["input"] = source
    app = _source_key(attrs.get("app_name")) or source
    if app in _APPS:
        result["app"] = app
    return result


def _extract_actions(payload: dict[str, Any]) -> list[str] | None:
    """Remove a single action format, retaining repetitions in the original order."""
    if "action" in payload:
        name = payload.pop("action")
        if payload or not isinstance(name, str) or name.lower() not in _LEGACY_ACTIONS:
            return None
        return [_LEGACY_ACTIONS[name.lower()]]
    if "actions" in payload:
        items = payload.pop("actions")
        if not isinstance(items, list) or not items:
            return None
    elif keys := payload.keys() & _ACTIONS.keys():
        if len(keys) != 1:
            return None
        key = keys.pop()
        items = [{key: payload.pop(key)}]
    else:
        return []
    actions = []
    for item in items:
        if not isinstance(item, dict) or len(item) != 1:
            return None
        key, enabled = next(iter(item.items()))
        # HA has no generic install/search service. Reject the entire command.
        if key not in _ACTIONS or enabled is not True:
            return None
        actions.append(_ACTIONS[key])
    return actions


def _settings(
    payload: dict[str, Any], current: dict[str, Any], attrs: Mapping[str, Any]
) -> list[_Call] | None:
    if not payload.keys() <= {"on", "input", "app", "ch", "vol", "mute", "play"}:
        return None
    calls: list[_Call] = []
    if "on" in payload:
        if not isinstance(payload["on"], bool):
            return None
        if payload["on"] != current["on"]:
            calls.append((DOMAIN, "turn_on" if payload["on"] else "turn_off", {}))
            current = {}
    for field, choices in (("input", _INPUTS), ("app", _APPS)):
        if field not in payload:
            continue
        target = payload[field]
        if not isinstance(target, str) or target not in choices:
            return None
        if target == current.get(field):
            continue
        # HA maps apps and inputs to the same selector. Two different source
        # changes cannot be applied as independent targets.
        sources = [
            name
            for name in attrs.get("source_list") or []
            if _source_key(name) == target
        ]
        if len(sources) != 1 or any(call[1] == "select_source" for call in calls):
            return None
        calls.append((DOMAIN, "select_source", {"source": sources[0]}))
    if "ch" in payload:
        channel = payload["ch"]
        if not isinstance(channel, str) or not _CHANNEL.fullmatch(channel):
            return None
        if channel != current.get("ch"):
            calls.append(
                (
                    DOMAIN,
                    "play_media",
                    {"media_content_type": "channel", "media_content_id": channel},
                )
            )
    if "vol" in payload:
        volume = payload["vol"]
        if type(volume) is not int or not 0 <= volume <= 100:
            return None
        if volume != current.get("vol"):
            calls.append((DOMAIN, "volume_set", {"volume_level": volume / 100}))
    if "mute" in payload:
        if not isinstance(payload["mute"], bool):
            return None
        if payload["mute"] != current.get("mute"):
            calls.append((DOMAIN, "volume_mute", {"is_volume_muted": payload["mute"]}))
    if "play" in payload:
        play = payload["play"]
        if not isinstance(play, str) or (
            play not in _PLAY and play not in ("PLAYING", "PAUSED", "STOPPED")
        ):
            return None
        if play.lower() != current.get("play"):
            calls.append((DOMAIN, _PLAY[play.lower()], {}))
    return calls


@SYNC_TYPES.register("tv")
class TV(ControllableSync):
    """Sync a Home Assistant media player with a Bemfa TV topic."""

    @staticmethod
    def get_config_step_id() -> str:
        return "sync_config_tv"

    @staticmethod
    def _get_topic_suffix() -> TopicSuffix:
        return TopicSuffix.TV

    @staticmethod
    def _supported_domain() -> str:
        return DOMAIN

    def _generate_msg_payload(self) -> dict[str, Any]:
        state = self._hass.states.get(self._entity_id)
        return _snapshot(state) if state else {}

    def resolve_msg(self, msg: Any, channel: str | None = None) -> bool:
        state = self._hass.states.get(self._entity_id)
        if self._stopped or not state or not (current := _snapshot(state)):
            return False
        raw = self._parse_json_payload(msg)
        if raw is None and isinstance(msg, str):
            raw = {"action": msg}
        if not raw or (raw.get("on") is False and len(raw) != 1):
            return False
        payload = raw.copy()
        actions = _extract_actions(payload)
        if actions is None or (
            channel is not None and bool(actions) != (channel == "action")
        ):
            return False
        calls = _settings(payload, current, state.attributes)
        if calls is None:
            return False
        calls.extend((DOMAIN, service, {}) for service in actions)
        features = state.attributes.get("supported_features")
        if features is not None and any(
            not features & _REQUIRED[service] for _, service, _ in calls
        ):
            return False
        if calls:
            self._async_call_services_sequential(calls)
        return True
