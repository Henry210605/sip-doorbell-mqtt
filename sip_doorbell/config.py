"""Configuration, read exclusively from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


class ConfigError(ValueError):
    """Raised when a required variable is missing or a value is invalid."""


def _get(env: Mapping[str, str], name: str, default: str | None = None, *, required: bool = False) -> str | None:
    value = env.get(name)
    if value is not None:
        value = value.strip()
    if not value:
        if required:
            raise ConfigError(f"Environment variable {name} is required")
        return default
    return value


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _get(env, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _get(env, name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _get(env, name)
    if raw is None:
        return default
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _choice(env: Mapping[str, str], name: str, default: str, choices: tuple[str, ...]) -> str:
    raw = (_get(env, name) or default).lower()
    if raw not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, got {raw!r}")
    return raw


@dataclass(frozen=True)
class Config:
    # SIP / PBX
    sip_server: str
    sip_port: int
    sip_domain: str
    sip_user: str
    sip_password: str
    sip_local_ip: str | None
    sip_local_port: int
    sip_register_expires: int
    rtp_port: int

    # Door
    door_number: str
    door_open_code: str
    door_caller_ids: tuple[str, ...]
    answer_timeout: float
    dtmf_mode: str
    dtmf_delay: float
    dtmf_tone_ms: int
    dtmf_gap_ms: int
    hangup_delay: float
    open_while_ringing: str
    ring_cooldown: float
    ring_max_duration: float

    # MQTT
    mqtt_host: str
    mqtt_port: int
    mqtt_user: str | None
    mqtt_password: str | None
    mqtt_tls: bool
    mqtt_client_id: str
    mqtt_topic_prefix: str
    ha_discovery: bool
    ha_discovery_prefix: str
    device_name: str
    device_id: str

    log_level: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env

        sip_server = _get(env, "SIP_SERVER", required=True)
        door_number = _get(env, "DOOR_NUMBER", required=True)
        caller_raw = _get(env, "DOOR_CALLER_IDS", door_number)
        caller_ids = tuple(c.strip() for c in caller_raw.split(",") if c.strip())

        open_code = _get(env, "DOOR_OPEN_CODE", "#0")
        allowed = set("0123456789*#ABCDabcd")
        if not set(open_code) <= allowed:
            raise ConfigError("DOOR_OPEN_CODE may only contain 0-9, *, # and A-D")

        prefix = (_get(env, "MQTT_TOPIC_PREFIX", "sip-doorbell")).strip("/")

        return cls(
            sip_server=sip_server,
            sip_port=_int(env, "SIP_PORT", 5060),
            sip_domain=_get(env, "SIP_DOMAIN", sip_server),
            sip_user=_get(env, "SIP_USER", required=True),
            sip_password=_get(env, "SIP_PASSWORD", required=True),
            sip_local_ip=_get(env, "SIP_LOCAL_IP"),
            sip_local_port=_int(env, "SIP_LOCAL_PORT", 5062),
            sip_register_expires=_int(env, "SIP_REGISTER_EXPIRES", 300),
            rtp_port=_int(env, "RTP_PORT", 40000),
            door_number=door_number,
            door_open_code=open_code.upper(),
            door_caller_ids=caller_ids,
            answer_timeout=_float(env, "ANSWER_TIMEOUT", 20.0),
            dtmf_mode=_choice(env, "DTMF_MODE", "auto", ("auto", "rfc2833", "inband")),
            dtmf_delay=_float(env, "DTMF_DELAY", 1.0),
            dtmf_tone_ms=_int(env, "DTMF_TONE_MS", 160),
            dtmf_gap_ms=_int(env, "DTMF_GAP_MS", 100),
            hangup_delay=_float(env, "HANGUP_DELAY", 2.0),
            open_while_ringing=_choice(env, "OPEN_WHILE_RINGING", "answer", ("answer", "dial")),
            ring_cooldown=_float(env, "RING_COOLDOWN", 10.0),
            ring_max_duration=_float(env, "RING_MAX_DURATION", 120.0),
            mqtt_host=_get(env, "MQTT_HOST", required=True),
            mqtt_port=_int(env, "MQTT_PORT", 1883),
            mqtt_user=_get(env, "MQTT_USER"),
            mqtt_password=_get(env, "MQTT_PASSWORD"),
            mqtt_tls=_bool(env, "MQTT_TLS", False),
            mqtt_client_id=_get(env, "MQTT_CLIENT_ID", "sip-doorbell"),
            mqtt_topic_prefix=prefix,
            ha_discovery=_bool(env, "HA_DISCOVERY", True),
            ha_discovery_prefix=_get(env, "HA_DISCOVERY_PREFIX", "homeassistant").strip("/"),
            device_name=_get(env, "DEVICE_NAME", "Doorbell"),
            device_id=_get(env, "DEVICE_ID", "sip_doorbell"),
            log_level=_get(env, "LOG_LEVEL", "INFO").upper(),
        )
