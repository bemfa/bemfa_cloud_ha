"""TCP JSON framing and routing shared by the Bemfa HA client."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .const import LOGGER

MAX_BATCH_ITEMS = 17
MAX_TOPIC_BYTES = 48
MAX_MSG_BYTES = 1024
MAX_LINE_BYTES = 64 * 1024


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def decode_json(value: str) -> Any:
    """Reject ambiguous commands, including inside legacy string messages."""
    return json.loads(
        value, object_pairs_hook=_unique_fields, parse_constant=_reject_constant
    )


def encode_json(value: Any) -> bytes:
    """Use identical UTF-8 encoding for size checks, comparison and sending."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def control_target(
    payload: dict[str, Any], uid: str, bindings: Mapping[str, Any]
) -> tuple[str, str | None] | None:
    """Return a unique local target and its channel (None for legacy controls)."""
    if (
        payload.get("uid") != uid
        or "msg" not in payload
        or any(key in payload for key in ("kind", "res", "get", "items"))
    ):
        return None
    flow, channel = payload.get("flow"), payload.get("channel")
    if flow in (None, "") and channel in (None, ""):
        channel = None
    elif flow != "down" or channel not in ("property", "action"):
        return None

    if "opid" in payload:
        opid = payload["opid"]
        if not isinstance(opid, str) or not opid or any(c.isspace() for c in opid):
            return None
        try:
            if len(opid.encode("utf-8")) > 64:
                return None
        except UnicodeEncodeError:
            return None

    topics = payload.get("topics", [])
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        return None
    if not topics:
        legacy = payload.get("topic")
        if not isinstance(legacy, str):
            return None
        topics = legacy.split(",")
    # Ordinary multi-topic publishes repeat the full frame per subscription.
    # Count matches before filtering read-only devices or deduplicating names.
    names = [t.strip() for t in topics if t.strip()]
    local = [t for t in names if t in bindings]
    if not local:
        return None
    if len(local) != 1 or len(names) != len(set(names)):
        LOGGER.debug("Ignoring ambiguous Bemfa control with %d targets", len(names))
        return None
    return local[0], channel
