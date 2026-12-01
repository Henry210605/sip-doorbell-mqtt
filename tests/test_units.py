import json
from types import SimpleNamespace

import pytest

from sip_doorbell.config import Config, ConfigError
from sip_doorbell.digest import build_authorization
from sip_doorbell.media import (
    alaw_to_linear, build_sdp, linear_to_alaw, linear_to_ulaw, parse_sdp, ulaw_to_linear,
)
from sip_doorbell.mqtt_bridge import MqttBridge
from sip_doorbell.sip_ua import normalize_number
from sip_doorbell.sipmsg import SipMessage, extract_uri, header_param, parse_auth_header, uri_user

BASE_ENV = {
    "SIP_SERVER": "192.0.2.1",
    "SIP_USER": "doorbridge",
    "SIP_PASSWORD": "pw",
    "DOOR_NUMBER": "**2",
    "MQTT_HOST": "192.0.2.10",
}


def test_digest_rfc2617_example():
    challenge = {"realm": "testrealm@host.com", "nonce": "dcd98b7102dd2f0e8b11d0f600bfb0c093", "qop": "auth,auth-int"}
    header = build_authorization(challenge, "GET", "/dir/index.html", "Mufasa", "Circle Of Life", cnonce="0a4f113b")
    assert 'response="6629fae49393a05397450978507c4ef1"' in header
    assert "nc=00000001" in header


def test_parse_message_and_helpers():
    raw = (
        b"INVITE sip:user@10.0.0.2 SIP/2.0\r\n"
        b"v: SIP/2.0/UDP 10.0.0.1:5060;branch=z9hG4bKabc;rport\r\n"
        b'f: "T\xc3\xbcr" <sip:**2@fritz.box;user=phone>;tag=xyz\r\n'
        b"t: <sip:user@fritz.box>\r\n"
        b"i: call-1\r\nCSeq: 7 INVITE\r\nl: 3\r\n\r\nabcEXTRA"
    )
    msg = SipMessage.parse(raw)
    assert msg.method == "INVITE" and msg.call_id == "call-1"
    assert msg.cseq == (7, "INVITE")
    assert msg.top_via_branch == "z9hG4bKabc"
    assert msg.body == b"abc"
    assert header_param(msg.get("From"), "tag") == "xyz"
    assert uri_user(extract_uri(msg.get("From"))) == "**2"
    assert parse_auth_header('Digest realm="fritz.box", nonce="ab,c", qop="auth"')["nonce"] == "ab,c"


def test_sdp_roundtrip():
    sdp = parse_sdp(build_sdp("10.0.0.5", 40000, [8, 0], 101))
    assert (sdp.ip, sdp.port) == ("10.0.0.5", 40000)
    assert sdp.audio_pt() == 8
    assert sdp.dtmf_pt == 101
    assert parse_sdp(build_sdp("10.0.0.5", 40000, [0], None)).dtmf_pt is None


@pytest.mark.parametrize("enc,dec", [(linear_to_alaw, alaw_to_linear), (linear_to_ulaw, ulaw_to_linear)])
def test_g711_roundtrip(enc, dec):
    for value in (-32768, -12000, -500, -1, 0, 1, 500, 12000, 32767):
        assert abs(dec(enc(value)) - value) <= max(64, abs(value) * 0.07)


def test_number_normalisation():
    assert normalize_number("**2") == "**2"
    assert normalize_number(" **2 ") == normalize_number("**2")


def test_config_requires_values():
    with pytest.raises(ConfigError):
        Config.from_env({k: v for k, v in BASE_ENV.items() if k != "SIP_PASSWORD"})
    with pytest.raises(ConfigError):
        Config.from_env({**BASE_ENV, "DOOR_OPEN_CODE": "#0x"})
    cfg = Config.from_env(BASE_ENV)
    assert cfg.sip_domain == "192.0.2.1"
    assert cfg.door_caller_ids == ("**2",)
    assert cfg.door_open_code == "#0"


def test_discovery_and_retained_command_guard():
    cfg = Config.from_env(BASE_ENV)
    opened = []
    bridge = MqttBridge(cfg, lambda: opened.append(1))
    msgs = dict(bridge.discovery_messages())
    button = msgs["homeassistant/button/sip_doorbell/open/config"]
    assert button["command_topic"] == "sip-doorbell/open/set"
    assert msgs["homeassistant/event/sip_doorbell/ring/config"]["event_types"] == ["ring"]
    assert all(json.dumps(p) for p in msgs.values())

    calls = []
    bridge._loop = SimpleNamespace(call_soon_threadsafe=lambda fn: calls.append(fn))
    bridge._on_message(None, None, SimpleNamespace(topic="sip-doorbell/open/set", payload=b"OPEN", retain=True))
    assert calls == []
    bridge._on_message(None, None, SimpleNamespace(topic="sip-doorbell/open/set", payload=b"OPEN", retain=False))
    assert len(calls) == 1
