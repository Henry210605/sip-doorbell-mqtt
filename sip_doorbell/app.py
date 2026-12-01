"""Glue between the SIP user agent and MQTT."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from .config import Config
from .mqtt_bridge import MqttBridge
from .sip_ua import IncomingCall, SipUserAgent

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DoorbellApp:
    def __init__(self, cfg: Config, mqtt_bridge: MqttBridge | None = None):
        self.cfg = cfg
        self.ua = SipUserAgent(cfg, self._on_sip_event)
        self.mqtt = mqtt_bridge or MqttBridge(cfg, self.request_open)
        self._open_lock = asyncio.Lock()
        self._open_task: asyncio.Task | None = None
        self._ringing: dict[str, asyncio.TimerHandle] = {}
        self._last_ring = float("-inf")

    async def run(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        self.mqtt.start(loop)
        await self.ua.start()
        try:
            await stop.wait()
        finally:
            log.info("Shutting down")
            await self.ua.stop()
            self.mqtt.stop()

    # ------------------------------------------------------------ open door

    def request_open(self) -> None:
        if self._open_lock.locked():
            log.info("Open already in progress, ignoring request")
            return
        self._open_task = asyncio.get_running_loop().create_task(self._open())

    async def _open(self) -> None:
        async with self._open_lock:
            self.mqtt.publish_open_result({"result": "in_progress", "timestamp": _now()})
            try:
                result = await self.ua.open_door()
            except Exception as exc:  # noqa: BLE001
                log.exception("Unexpected error while opening")
                result = {"result": "error", "detail": str(exc)}
            result["timestamp"] = _now()
            self.mqtt.publish_open_result(result)

    # ------------------------------------------------------------ SIP events

    def _on_sip_event(self, name: str, **kw) -> None:
        if name == "registration":
            self.mqtt.set_registered(kw["registered"])
        elif name == "incoming_call":
            self._on_incoming(kw["call"])
        elif name == "incoming_call_ended":
            self._ring_stopped(kw["call"].call_id)

    def _on_incoming(self, call: IncomingCall) -> None:
        is_door = self.ua.is_door_caller(call.caller)
        self.mqtt.publish_call(call.caller, call.caller_name, is_door, _now())
        if not is_door:
            log.info("Call from %r is not the door (DOOR_CALLER_IDS=%s)", call.caller, ",".join(self.cfg.door_caller_ids))
            return
        loop = asyncio.get_running_loop()
        self._ringing[call.call_id] = loop.call_later(self.cfg.ring_max_duration, self._ring_stopped, call.call_id)
        self.mqtt.set_ringing(True)
        if loop.time() - self._last_ring >= self.cfg.ring_cooldown:
            self._last_ring = loop.time()
            log.info("Doorbell rang")
            self.mqtt.publish_ring(call.caller, call.caller_name, _now())

    def _ring_stopped(self, call_id: str) -> None:
        handle = self._ringing.pop(call_id, None)
        if handle is None:
            return
        handle.cancel()
        if not self._ringing:
            self.mqtt.set_ringing(False)
