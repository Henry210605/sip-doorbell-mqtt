"""MQTT side: state topics, the open command and Home Assistant discovery."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

import paho.mqtt.client as mqtt

from . import __version__
from .config import Config

log = logging.getLogger(__name__)

OPEN_PAYLOADS = {"OPEN", "PRESS", "ON", "1"}


class MqttBridge:
    def __init__(self, cfg: Config, on_open: Callable[[], None]):
        self.cfg = cfg
        self.on_open = on_open
        p = cfg.mqtt_topic_prefix
        self.topics = {
            "availability": f"{p}/availability",
            "ring": f"{p}/ring",
            "ringing": f"{p}/ringing",
            "call": f"{p}/call",
            "open_cmd": f"{p}/open/set",
            "open_result": f"{p}/open/result",
            "registered": f"{p}/sip/registered",
        }
        self._state = {"ringing": "OFF", "registered": "OFF"}
        self._loop: asyncio.AbstractEventLoop | None = None

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cfg.mqtt_client_id)
        if cfg.mqtt_user:
            self.client.username_pw_set(cfg.mqtt_user, cfg.mqtt_password)
        if cfg.mqtt_tls:
            self.client.tls_set()
        self.client.will_set(self.topics["availability"], "offline", qos=1, retain=True)
        self.client.reconnect_delay_set(1, 60)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    # ----------------------------------------------------------- lifecycle

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        log.info("Connecting to MQTT broker %s:%s", self.cfg.mqtt_host, self.cfg.mqtt_port)
        self.client.connect_async(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=60)
        self.client.loop_start()

    def stop(self) -> None:
        try:
            info = self.client.publish(self.topics["availability"], "offline", qos=1, retain=True)
            info.wait_for_publish(timeout=2)
        except Exception:  # noqa: BLE001 - best effort on shutdown
            pass
        self.client.disconnect()
        self.client.loop_stop()

    # ----------------------------------------------------------- callbacks

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        log.info("MQTT connected")
        client.subscribe(self.topics["open_cmd"], qos=1)
        if self.cfg.ha_discovery:
            self._publish_discovery()
        client.publish(self.topics["availability"], "online", qos=1, retain=True)
        client.publish(self.topics["ringing"], self._state["ringing"], qos=1, retain=True)
        client.publish(self.topics["registered"], self._state["registered"], qos=1, retain=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code != 0:
            log.warning("MQTT disconnected (%s), reconnecting", reason_code)

    def _on_message(self, client, userdata, msg) -> None:
        if msg.topic != self.topics["open_cmd"]:
            return
        if msg.retain:
            # A retained command would open the door again on every reconnect.
            log.warning("Ignoring retained open command on %s", msg.topic)
            return
        payload = msg.payload.decode("utf-8", "ignore").strip().upper()
        if payload not in OPEN_PAYLOADS:
            log.warning("Ignoring unknown open command payload %r", payload)
            return
        log.info("Open command received via MQTT")
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.on_open)

    # ----------------------------------------------------------- publishing

    def _publish(self, key: str, payload: Any, retain: bool = False) -> None:
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False)
        self.client.publish(self.topics[key], payload, qos=1, retain=retain)

    def set_registered(self, registered: bool) -> None:
        self._state["registered"] = "ON" if registered else "OFF"
        self._publish("registered", self._state["registered"], retain=True)

    def set_ringing(self, ringing: bool) -> None:
        self._state["ringing"] = "ON" if ringing else "OFF"
        self._publish("ringing", self._state["ringing"], retain=True)

    def publish_ring(self, caller: str, caller_name: str, timestamp: str) -> None:
        self._publish("ring", {"event_type": "ring", "caller": caller, "caller_name": caller_name, "timestamp": timestamp})

    def publish_call(self, caller: str, caller_name: str, is_door: bool, timestamp: str) -> None:
        self._publish("call", {"caller": caller, "caller_name": caller_name, "is_door": is_door, "timestamp": timestamp})

    def publish_open_result(self, result: dict[str, Any]) -> None:
        self._publish("open_result", result, retain=True)

    # ----------------------------------------------------------- discovery

    def discovery_messages(self) -> list[tuple[str, dict[str, Any]]]:
        cfg = self.cfg
        node = cfg.device_id
        device = {
            "identifiers": [node],
            "name": cfg.device_name,
            "manufacturer": "sip-doorbell-mqtt",
            "model": "SIP door intercom bridge",
            "sw_version": __version__,
        }
        common = {"availability_topic": self.topics["availability"], "device": device}
        d = cfg.ha_discovery_prefix
        return [
            (f"{d}/button/{node}/open/config", {
                **common, "name": "Open door", "unique_id": f"{node}_open", "icon": "mdi:door-open",
                "command_topic": self.topics["open_cmd"], "payload_press": "OPEN",
            }),
            (f"{d}/event/{node}/ring/config", {
                **common, "name": "Doorbell", "unique_id": f"{node}_ring", "device_class": "doorbell",
                "state_topic": self.topics["ring"], "event_types": ["ring"],
            }),
            (f"{d}/binary_sensor/{node}/ringing/config", {
                **common, "name": "Ringing", "unique_id": f"{node}_ringing", "icon": "mdi:bell-ring",
                "state_topic": self.topics["ringing"], "payload_on": "ON", "payload_off": "OFF",
            }),
            (f"{d}/sensor/{node}/open_result/config", {
                **common, "name": "Last open result", "unique_id": f"{node}_open_result", "icon": "mdi:door",
                "state_topic": self.topics["open_result"], "value_template": "{{ value_json.result }}",
                "json_attributes_topic": self.topics["open_result"],
            }),
            (f"{d}/binary_sensor/{node}/registered/config", {
                **common, "name": "SIP registered", "unique_id": f"{node}_registered",
                "device_class": "connectivity", "entity_category": "diagnostic",
                "state_topic": self.topics["registered"], "payload_on": "ON", "payload_off": "OFF",
            }),
        ]

    def _publish_discovery(self) -> None:
        for topic, payload in self.discovery_messages():
            self.client.publish(topic, json.dumps(payload), qos=1, retain=True)
