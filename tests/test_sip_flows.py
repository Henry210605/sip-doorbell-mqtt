"""End-to-end SIP flows against the fake PBX on localhost."""

import asyncio

import pytest

from sip_doorbell.app import DoorbellApp
from sip_doorbell.config import Config
from sip_doorbell.sip_ua import SipUserAgent

from .fake_pbx import PASSWORD, USER, FakePbx


def make_cfg(pbx: FakePbx, **overrides) -> Config:
    env = {
        "SIP_SERVER": "127.0.0.1",
        "SIP_PORT": str(pbx.port),
        "SIP_DOMAIN": "fritz.box",
        "SIP_USER": USER,
        "SIP_PASSWORD": PASSWORD,
        "SIP_LOCAL_IP": "127.0.0.1",
        "SIP_LOCAL_PORT": "0",
        "RTP_PORT": "0",
        "DOOR_NUMBER": "**2",
        "DTMF_DELAY": "0.1",
        "HANGUP_DELAY": "0.1",
        "MQTT_HOST": "unused",
    }
    env.update({k.upper(): str(v) for k, v in overrides.items()})
    return Config.from_env(env)


async def started(pbx_kwargs=None, **cfg_overrides):
    pbx = FakePbx(**(pbx_kwargs or {}))
    await pbx.start()
    events = []
    ua = SipUserAgent(make_cfg(pbx, **cfg_overrides), lambda name, **kw: events.append((name, kw)))
    await ua.start()
    await asyncio.wait_for(pbx.registered.wait(), 5)
    return pbx, ua, events


async def until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


async def drain(queue):
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def run(coro):
    return asyncio.run(coro)


def test_register_and_ring_is_never_answered():
    async def scenario():
        pbx, ua, events = await started()
        try:
            await until(lambda: ("registration", {"registered": True}) in events)
            pbx.ring()
            await until(lambda: any(n == "incoming_call" for n, _ in events))
            await asyncio.sleep(0.5)
            statuses = [r.status for r in await drain(pbx.responses) if r.cseq[1] == "INVITE"]
            assert 180 in statuses and 200 not in statuses
            call = next(kw["call"] for n, kw in events if n == "incoming_call")
            assert call.caller == "**2" and ua.is_door_caller(call.caller)

            pbx.cancel_ring("SIP;cause=200;text=\"Call completed elsewhere\"")
            await until(lambda: any(n == "incoming_call_ended" for n, _ in events))
            ended = next(kw for n, kw in events if n == "incoming_call_ended")
            assert ended["reason"] == "answered_elsewhere"
            statuses = [r.status for r in await drain(pbx.responses)]
            assert 487 in statuses
        finally:
            await ua.stop()
            pbx.close()

    run(scenario())


def test_open_by_dialing_sends_rfc2833_code():
    async def scenario():
        pbx, ua, _ = await started()
        try:
            result = await ua.open_door()
            assert result["result"] == "code_sent" and result["method"] == "dial"
            assert pbx.invite_auth_ok
            assert pbx.rfc2833_digits() == "#0"
            assert pbx.bye_received.is_set()
        finally:
            await ua.stop()
            pbx.close()

    run(scenario())


def test_open_inband_with_pcmu_when_no_telephone_event():
    async def scenario():
        pbx, ua, _ = await started({"door_codec": 0, "door_dtmf": False})
        try:
            result = await ua.open_door()
            assert result["result"] == "code_sent"
            assert pbx.inband_digits() == "#0"
        finally:
            await ua.stop()
            pbx.close()

    run(scenario())


def test_open_busy():
    async def scenario():
        pbx, ua, _ = await started({"mode": "busy"})
        try:
            result = await ua.open_door()
            assert result["result"] == "busy"
        finally:
            await ua.stop()
            pbx.close()

    run(scenario())


def test_open_no_answer_cancels_call():
    async def scenario():
        pbx, ua, _ = await started({"mode": "noanswer"}, answer_timeout=1)
        try:
            result = await ua.open_door()
            assert result["result"] == "no_answer"
            assert pbx.cancel_received.is_set()
        finally:
            await ua.stop()
            pbx.close()

    run(scenario())


def test_open_while_ringing_answers_the_door_call():
    async def scenario():
        pbx, ua, events = await started()
        try:
            pbx.ring()
            await until(lambda: any(n == "incoming_call" for n, _ in events))
            result = await ua.open_door()
            assert result["result"] == "code_sent" and result["method"] == "answer_ring"
            assert pbx.rfc2833_digits() == "#0"
            assert pbx.bye_received.is_set()
            assert not any(r.method == "INVITE" for r in pbx.requests)  # no outgoing call needed
        finally:
            await ua.stop()
            pbx.close()

    run(scenario())


class FakeBridge:
    def __init__(self):
        self.log = []

    def start(self, loop):
        pass

    def stop(self):
        pass

    def __getattr__(self, name):
        return lambda *a, **kw: self.log.append((name, a))


def test_app_publishes_ring_and_ringing_state():
    async def scenario():
        pbx = FakePbx()
        await pbx.start()
        bridge = FakeBridge()
        app = DoorbellApp(make_cfg(pbx), mqtt_bridge=bridge)
        await app.ua.start()
        try:
            await asyncio.wait_for(pbx.registered.wait(), 5)
            pbx.ring()
            await until(lambda: any(n == "publish_ring" for n, _ in bridge.log))
            assert ("set_ringing", (True,)) in bridge.log
            pbx.cancel_ring()
            await until(lambda: ("set_ringing", (False,)) in bridge.log)
            assert ("set_registered", (True,)) in bridge.log
        finally:
            await app.ua.stop()
            pbx.close()

    run(scenario())


def test_other_callers_do_not_ring():
    async def scenario():
        pbx = FakePbx()
        await pbx.start()
        bridge = FakeBridge()
        app = DoorbellApp(make_cfg(pbx), mqtt_bridge=bridge)
        await app.ua.start()
        try:
            await asyncio.wait_for(pbx.registered.wait(), 5)
            pbx.ring(caller="**610")
            await until(lambda: any(n == "publish_call" for n, _ in bridge.log))
            await asyncio.sleep(0.2)
            assert not any(n in ("publish_ring", "set_ringing") for n, _ in bridge.log)
        finally:
            await app.ua.stop()
            pbx.close()

    run(scenario())
