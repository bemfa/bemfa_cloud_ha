"""TCP JSON long connection for Bemfa Cloud."""

from __future__ import annotations

import asyncio
import random
import ssl
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, HomeAssistant

from .const import (
    LOGGER,
    TCP_CONNECT_TIMEOUT,
    TCP_HOST,
    TCP_PING_INTERVAL,
    TCP_PORT,
    TCP_RECONNECT_DELAY,
    TCP_RESUBSCRIBE_INTERVAL,
    TCP_TLS_SHUTDOWN_TIMEOUT,
)
from .protocol import (
    MAX_BATCH_ITEMS,
    MAX_LINE_BYTES,
    MAX_MSG_BYTES,
    MAX_TOPIC_BYTES,
    control_target,
    decode_json,
    encode_json,
)
from .sync import ControllableSync, Sync

STATE_PUBLISH_DELAY = 0.2
CONTROL_FEEDBACK_DELAY = 1.0
MAX_PUBLISH_DELAY = 2.0
MAX_IN_FLIGHT = 4
ACK_TIMEOUT = 5.0
RETRY_DELAYS = (1.0, 3.0)


@dataclass
class _Snapshot:
    sync: Sync
    msg: dict[str, Any]
    content: bytes


@dataclass
class _StateBatch:
    """A single publication awaiting platform acceptance on this connection."""

    states: dict[str, _Snapshot]
    timeout: asyncio.TimerHandle


class BemfaCloudTcp:
    """Maintain Bemfa TCP JSON subscriptions and state publishing."""

    def __init__(self, hass: HomeAssistant, uid: str) -> None:
        """Initialize the TCP client."""

        self._hass = hass
        self._uid = uid
        self._topic_to_sync: dict[str, Sync] = {}
        self._writer: asyncio.StreamWriter | None = None
        self._runner: asyncio.Task[None] | None = None
        self._ssl_context: ssl.SSLContext | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._remove_listener: CALLBACK_TYPE | None = None
        self._publish_tasks: dict[str, asyncio.Task[None]] = {}
        self._publish_deadlines: dict[str, float] = {}
        self._publish_max_deadlines: dict[str, float] = {}
        self._last_published: dict[str, bytes] = {}
        self._queued: dict[str, Sync] = {}
        self._pending: dict[str, _StateBatch] = {}
        self._inflight: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._exhausted: dict[str, bytes] = {}
        self._retry_timers: dict[str, asyncio.TimerHandle] = {}
        self._flush_task: asyncio.Task[None] | None = None
        self._subscription_task: asyncio.Task[bool] | None = None
        self._publish_lock = asyncio.Lock()
        self._stopped = asyncio.Event()
        self._stopped.set()

    async def async_start(self) -> None:
        """Start connection management."""

        async with self._lifecycle_lock:
            if self._runner is not None:
                return

            # Loading the system CA certificates can block; keep it off HA's loop.
            self._ssl_context = await self._hass.async_add_executor_job(
                ssl.create_default_context
            )
            self._ssl_context.minimum_version = ssl.TLSVersion.TLSv1_3
            self._stopped.clear()
            self._remove_listener = self._hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._state_listener
            )
            self._runner = self._hass.async_create_background_task(
                self._run(), "bemfa_cloud_tcp"
            )

    async def async_stop(self) -> None:
        """Stop the connection."""

        async with self._lifecycle_lock:
            self._stopped.set()
            if self._remove_listener is not None:
                self._remove_listener()
                self._remove_listener = None
            tasks = list(self._publish_tasks.values())
            if self._flush_task is not None:
                tasks.append(self._flush_task)
            if self._runner is not None:
                tasks.append(self._runner)
            for task in tasks:
                task.cancel()
            await asyncio.gather(
                *tasks,
                *(sync.async_stop() for sync in self._topic_to_sync.values()),
                return_exceptions=True,
            )
            self._runner = None
            self._publish_tasks.clear()
            self._publish_deadlines.clear()
            self._publish_max_deadlines.clear()
            self._topic_to_sync.clear()
            await self._close_writer()

    async def async_add_sync(self, sync: Sync) -> None:
        """Add a sync and publish its current state."""

        await self.async_add_syncs([sync])

    async def async_add_syncs(self, syncs: list[Sync]) -> None:
        """Add syncs, subscribe their topics in one TCP command, and publish state."""

        if self._stopped.is_set():
            return
        topics: list[str] = []
        for sync in syncs:
            old_sync = self._topic_to_sync.get(sync.topic)
            if old_sync is not None and old_sync is not sync:
                self._topic_to_sync.pop(sync.topic)
                self._forget_topic(sync.topic)
                await old_sync.async_stop()
            if self._stopped.is_set():
                return
            self._topic_to_sync[sync.topic] = sync
            topics.append(sync.topic)

        await self._subscribe(topics)
        await self._async_publish_syncs(syncs)

    async def async_subscribe_all(self) -> bool:
        """Subscribe all known topics on the current TCP connection."""

        return await self._subscribe(list(self._topic_to_sync))

    async def async_update_sync(self, sync: Sync) -> None:
        """Update a sync."""

        if self._stopped.is_set():
            return
        await self.async_add_sync(sync)

    async def async_remove_sync(self, topic: str) -> None:
        """Remove a sync locally."""

        sync = self._topic_to_sync.pop(topic, None)
        task = self._publish_tasks.pop(topic, None)
        self._publish_deadlines.pop(topic, None)
        self._publish_max_deadlines.pop(topic, None)
        self._forget_topic(topic)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if sync is not None:
            await sync.async_stop()
        await self._close_writer()

    async def async_publish_sync(self, sync: Sync) -> None:
        """Publish the current Home Assistant state for a sync."""

        if self._topic_to_sync.get(sync.topic) is sync:
            self._exhausted.pop(sync.topic, None)
        await self._async_publish_syncs([sync])

    async def _async_publish_syncs(self, syncs: list[Sync]) -> None:
        """Coalesce updates by binding, reading live state only when ready to send."""
        if self._stopped.is_set() or self._writer is None:
            return
        for sync in syncs:
            if self._topic_to_sync.get(sync.topic) is sync:
                self._queued[sync.topic] = sync
        await self._flush_states()

    def _next_batch(self) -> dict[str, _Snapshot]:
        batch: dict[str, _Snapshot] = {}
        consumed = []
        for topic, sync in self._queued.items():
            if topic in self._inflight or topic in self._retry_timers:
                continue
            # Isolate retries so one invalid topic cannot reject its peers again.
            if topic in self._attempts and batch:
                break
            consumed.append(topic)
            if self._topic_to_sync.get(topic) is not sync:
                continue
            try:
                if not topic or len(topic.encode("utf-8")) > MAX_TOPIC_BYTES:
                    LOGGER.warning("Skip Bemfa state with invalid topic length")
                    continue
                msg = sync.generate_msg()
                if not msg:
                    continue
                content = encode_json(msg)
            except (
                TypeError,
                ValueError,
                OverflowError,
                LookupError,
                AttributeError,
                RecursionError,
            ):
                LOGGER.warning("Skip invalid Bemfa state for %s", topic)
                continue
            if len(content) > MAX_MSG_BYTES:
                LOGGER.warning(
                    "Skip Bemfa state for %s: message exceeds %s bytes (%s)",
                    topic,
                    MAX_MSG_BYTES,
                    len(content),
                )
                continue
            if self._exhausted.get(topic) == content:
                continue
            self._exhausted.pop(topic, None)
            if self._last_published.get(topic) == content:
                continue
            batch[topic] = _Snapshot(sync, msg, content)
            if len(batch) == MAX_BATCH_ITEMS or topic in self._attempts:
                break
        for topic in consumed:
            self._queued.pop(topic)
            if topic not in batch:
                self._attempts.pop(topic, None)
        return batch

    async def _flush_states(self) -> None:
        """Write a bounded window without blocking the reader on acknowledgements."""
        async with self._publish_lock:
            writer = self._writer
            while (
                writer is not None
                and self._writer is writer
                and not self._stopped.is_set()
                and len(self._pending) < MAX_IN_FLIGHT
            ):
                batch = self._next_batch()
                if not batch:
                    return
                opid = uuid4().hex
                payload: dict[str, Any] = {
                    "cmd": 2,
                    "uid": self._uid,
                    "mode": 3,
                    "flow": "up",
                    "channel": "property",
                    "kind": "state",
                    "opid": opid,
                }
                if len(batch) == 1:
                    topic, state = next(iter(batch.items()))
                    payload.update(topics=[topic], msg=state.msg)
                else:
                    payload["items"] = [
                        {"topic": topic, "msg": state.msg}
                        for topic, state in batch.items()
                    ]

                # The reader may receive the ack before writer.drain() returns.
                self._inflight.update(batch)
                self._pending[opid] = _StateBatch(
                    batch,
                    self._hass.loop.call_later(
                        ACK_TIMEOUT, self._finish_publish, opid, False
                    ),
                )
                if not await self._send(payload):
                    if self._writer is writer:
                        await self._close_writer()
                    return

    def _resume_publishing(self) -> None:
        """Resume queued work when a batch slot or a retry becomes available."""
        if (
            self._queued
            and not self._stopped.is_set()
            and not self._publish_lock.locked()
            and (self._flush_task is None or self._flush_task.done())
        ):
            self._flush_task = self._hass.async_create_background_task(
                self._flush_states(), "bemfa_cloud_flush_states"
            )

    def _finish_publish(
        self, opid: str, accepted: bool, retry_after: float = 0
    ) -> None:
        batch = self._pending.pop(opid, None)
        if batch is None:
            return
        batch.timeout.cancel()
        for topic, state in batch.states.items():
            self._inflight.discard(topic)
            if (
                self._stopped.is_set()
                or self._topic_to_sync.get(topic) is not state.sync
            ):
                continue
            if accepted:
                self._last_published[topic] = state.content
                self._attempts.pop(topic, None)
                continue

            # The platform may have saved a timed-out update. Even a return to
            # the previous accepted value needs a fresh synchronization.
            self._last_published.pop(topic, None)
            attempt = self._attempts.get(topic, 0)
            if attempt >= len(RETRY_DELAYS):
                # A noisy HA attribute must not renew the retry budget for the
                # same snapshot. A queued, genuinely newer value can still pass.
                self._exhausted[topic] = state.content
                self._attempts.pop(topic, None)
                LOGGER.warning("Bemfa state unconfirmed after retries for %s", topic)
                if retry_after:
                    self._retry_timers[topic] = self._hass.loop.call_later(
                        retry_after, self._retry_state, state.sync
                    )
                continue
            self._queued.pop(topic, None)
            self._attempts[topic] = attempt + 1
            delay = max(retry_after, RETRY_DELAYS[attempt] * random.uniform(1, 1.1))
            self._retry_timers[topic] = self._hass.loop.call_later(
                delay, self._retry_state, state.sync
            )
        self._resume_publishing()

    def _retry_state(self, sync: Sync) -> None:
        self._retry_timers.pop(sync.topic, None)
        if self._topic_to_sync.get(sync.topic) is sync:
            self._queued[sync.topic] = sync
            self._resume_publishing()

    def _forget_topic(self, topic: str) -> None:
        self._last_published.pop(topic, None)
        self._queued.pop(topic, None)
        self._attempts.pop(topic, None)
        self._exhausted.pop(topic, None)
        if timer := self._retry_timers.pop(topic, None):
            timer.cancel()
        self._inflight.discard(topic)
        for opid, batch in list(self._pending.items()):
            batch.states.pop(topic, None)
            if not batch.states:
                batch.timeout.cancel()
                self._pending.pop(opid)

    async def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        TCP_HOST,
                        TCP_PORT,
                        ssl=self._ssl_context,
                        server_hostname=TCP_HOST,
                        ssl_handshake_timeout=TCP_CONNECT_TIMEOUT,
                        ssl_shutdown_timeout=TCP_TLS_SHUTDOWN_TIMEOUT,
                    ),
                    timeout=TCP_CONNECT_TIMEOUT,
                )
                self._writer = writer
                if not await self.async_subscribe_all():
                    raise ConnectionError("Bemfa TCP subscribe failed")
                # Start independently of the reader, even if a previous
                # connection's drain is still releasing the publish lock.
                self._flush_task = self._hass.async_create_background_task(
                    self._publish_all(), "bemfa_cloud_initial_states"
                )
                await self._read_loop(reader)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                LOGGER.warning("Bemfa TCP connection failed: %s", err)
            finally:
                await self._close_writer()

            try:
                await asyncio.wait_for(
                    self._stopped.wait(), timeout=TCP_RECONNECT_DELAY
                )
            except TimeoutError:
                continue

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        next_ping = self._hass.loop.time() + TCP_PING_INTERVAL
        next_resubscribe = self._hass.loop.time() + TCP_RESUBSCRIBE_INTERVAL
        awaiting_heartbeat = False
        while not self._stopped.is_set():
            now = self._hass.loop.time()
            # Downstream traffic does not refresh the server's inbound idle
            # deadline. Schedule writes independently of read timeouts.
            if now >= next_ping:
                if awaiting_heartbeat:
                    raise ConnectionError("Bemfa TCP heartbeat timed out")
                if not await self._send({"cmd": 7, "uid": self._uid}):
                    raise ConnectionError("Bemfa TCP heartbeat failed")
                awaiting_heartbeat = True
                next_ping = self._hass.loop.time() + TCP_PING_INTERVAL
            if now >= next_resubscribe:
                if not await self.async_subscribe_all():
                    raise ConnectionError("Bemfa TCP resubscribe failed")
                next_resubscribe = self._hass.loop.time() + TCP_RESUBSCRIBE_INTERVAL

            try:
                async with asyncio.timeout_at(min(next_ping, next_resubscribe)):
                    raw = await reader.readline()
            except TimeoutError:
                continue
            if not raw:
                raise ConnectionError("Bemfa TCP connection closed")

            try:
                payload = decode_json(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                LOGGER.debug("Ignore malformed Bemfa TCP frame")
                continue

            awaiting_heartbeat = False
            self._handle_payload(payload)

    def _handle_payload(self, payload: Any) -> None:
        if (
            self._stopped.is_set()
            or not isinstance(payload, dict)
            or type(payload.get("cmd")) is not int
        ):
            return
        if payload["cmd"] == 1:
            # The server can stop at the first invalid topic and send more
            # than one uncorrelated failure. Recover once per connection.
            if (
                type(payload.get("res")) is int
                and payload["res"] == 0
                and payload.get("uid", self._uid) == self._uid
                and payload.keys() <= {"cmd", "uid", "res"}
                and self._writer is not None
                and self._subscription_task is None
            ):
                LOGGER.warning("Bemfa subscription rejected, check topic permissions")
                if len(self._topic_to_sync) > 1:
                    self._subscription_task = self._hass.async_create_background_task(
                        self._subscribe(list(self._topic_to_sync), individual=True),
                        "bemfa_cloud_resubscribe",
                    )
            return
        if payload["cmd"] != 2:
            return
        if "res" in payload:
            opid, res = payload.get("opid"), payload["res"]
            if (
                not isinstance(opid, str)
                or type(res) is not int
                or res not in (0, 1)
                or payload.get("uid", self._uid) != self._uid
                or payload.keys()
                - {"cmd", "res", "opid", "uid", "error", "retry_after_ms"}
            ):
                return
            retry_ms = payload.get("retry_after_ms", 0)
            if type(retry_ms) is int and 0 <= retry_ms <= 2**63 - 1:
                self._finish_publish(opid, res == 1, retry_ms / 1000)
            return

        target = control_target(payload, self._uid, self._topic_to_sync)
        if target is None:
            return
        topic, channel = target
        sync = self._topic_to_sync[topic]
        if not isinstance(sync, ControllableSync):
            return
        try:
            handled = sync.resolve_msg(payload["msg"], channel)
        except (ValueError, TypeError, OverflowError, KeyError):
            LOGGER.warning(
                "Ignoring invalid Bemfa control or entity attributes for %s", topic
            )
            return
        if handled:
            self._schedule_publish(sync, CONTROL_FEEDBACK_DELAY)

    def _schedule_publish(self, sync: Sync, delay: float) -> None:
        """Merge state events and control feedback, with a bounded wait."""

        if self._stopped.is_set() or self._topic_to_sync.get(sync.topic) is not sync:
            return
        topic = sync.topic
        now = self._hass.loop.time()
        max_deadline = self._publish_max_deadlines.setdefault(
            topic, now + MAX_PUBLISH_DELAY
        )
        self._publish_deadlines[topic] = min(
            max(self._publish_deadlines.get(topic, 0), now + delay), max_deadline
        )
        if topic not in self._publish_tasks:
            self._publish_tasks[topic] = self._hass.async_create_background_task(
                self._async_publish_pending(topic), "bemfa_cloud_state_publish"
            )

    async def _async_publish_pending(self, topic: str) -> None:
        """Publish the latest HA state, including changes arriving during a send."""

        try:
            while not self._stopped.is_set() and topic in self._topic_to_sync:
                deadline = self._publish_deadlines.get(topic)
                if deadline is None:
                    return
                remaining = deadline - self._hass.loop.time()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                    continue
                self._publish_deadlines.pop(topic, None)
                self._publish_max_deadlines.pop(topic, None)
                now = self._hass.loop.time()
                due_topics = [
                    due_topic
                    for due_topic, due_deadline in self._publish_deadlines.items()
                    if due_deadline <= now
                ]
                due_syncs = [
                    self._topic_to_sync[due_topic]
                    for due_topic in due_topics
                    if due_topic in self._topic_to_sync
                ]
                for due_topic in due_topics:
                    self._publish_deadlines.pop(due_topic, None)
                    self._publish_max_deadlines.pop(due_topic, None)
                await self._async_publish_syncs(
                    [self._topic_to_sync[topic], *due_syncs]
                )
        finally:
            if self._publish_tasks.get(topic) is asyncio.current_task():
                self._publish_tasks.pop(topic, None)
                self._publish_deadlines.pop(topic, None)
                self._publish_max_deadlines.pop(topic, None)

    async def _state_listener(self, event) -> None:
        if self._stopped.is_set():
            return
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        entity_id = new_state.entity_id
        for sync in list(self._topic_to_sync.values()):
            if entity_id in sync.get_watched_entity_ids():
                self._schedule_publish(sync, STATE_PUBLISH_DELAY)

    async def _subscribe(self, topics: list[str], *, individual: bool = False) -> bool:
        if not topics:
            return True
        writer = self._writer
        # Keep periodic refreshes isolated until a new connection can try
        # batching again. Yield between writes so the reader can drain acks.
        isolated = individual or self._subscription_task is not None
        groups = ([topic] for topic in topics) if isolated else (topics,)
        for group in groups:
            if isolated:
                await asyncio.sleep(0)
            if self._writer is not writer:
                return False
            if not await self._send(
                {"cmd": 1, "uid": self._uid, "topics": group, "mode": 0}
            ):
                if writer is not None and self._writer is writer:
                    await self._close_writer()
                return False
        return True

    async def _publish_all(self) -> None:
        await self._async_publish_syncs(list(self._topic_to_sync.values()))

    async def _send(self, payload: dict[str, Any]) -> bool:
        writer = self._writer
        if self._stopped.is_set() or writer is None or writer.is_closing():
            return False
        try:
            line = encode_json(payload) + b"\n"
            if len(line) > MAX_LINE_BYTES:
                LOGGER.warning("Skip oversized Bemfa TCP frame")
                return False
            writer.write(line)
            async with asyncio.timeout(TCP_CONNECT_TIMEOUT):
                await writer.drain()
        except Exception as err:  # noqa: BLE001
            LOGGER.warning("Bemfa TCP send failed: %s", err)
            if self._writer is writer:
                await self._close_writer()
            return False
        return (
            not self._stopped.is_set()
            and self._writer is writer
            and not writer.is_closing()
        )

    async def _close_writer(self) -> None:
        writer = self._writer
        self._writer = None
        for batch in self._pending.values():
            batch.timeout.cancel()
        for timer in self._retry_timers.values():
            timer.cancel()
        self._pending.clear()
        self._retry_timers.clear()
        self._queued.clear()
        self._inflight.clear()
        self._attempts.clear()
        self._exhausted.clear()
        self._last_published.clear()
        tasks = [
            task
            for task in (self._flush_task, self._subscription_task)
            if task is not None
            and task is not asyncio.current_task()
            and not task.done()
        ]
        self._flush_task = None
        self._subscription_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if writer is None:
            return
        writer.close()
        try:
            await writer.wait_closed()
        except Exception as err:  # noqa: BLE001
            LOGGER.debug("Bemfa TCP close failed: %s", err)
