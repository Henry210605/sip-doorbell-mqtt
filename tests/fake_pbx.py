"""A tiny fake PBX (FRITZ!Box-like) for tests: registrar, door UAS and door UAC."""

from __future__ import annotations

import asyncio
import hashlib
import math
import struct

from sip_doorbell.media import alaw_to_linear, ulaw_to_linear
from sip_doorbell.sipmsg import SipMessage, build_message, header_param, parse_auth_header

USER = "doorbridge"
PASSWORD = "s3cret"
REALM = "fritz.box"


def md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


def check_digest(header: str, method: str) -> bool:
    p = parse_auth_header(header)
    ha1 = md5(f"{USER}:{REALM}:{PASSWORD}")
    ha2 = md5(f"{method}:{p['uri']}")
    if p.get("qop") == "auth":
        expected = md5(f"{ha1}:{p['nonce']}:{p['nc']}:{p['cnonce']}:auth:{ha2}")
    else:
        expected = md5(f"{ha1}:{p['nonce']}:{ha2}")
    return p.get("response") == expected and p.get("username") == USER


class _Rtp(asyncio.DatagramProtocol):
    def __init__(self):
        self.packets: list[tuple[int, bool, int, int, bytes]] = []

    def datagram_received(self, data, addr):
        b1, seq, ts = data[1], *struct.unpack("!HI", data[2:8])
        self.packets.append((b1 & 0x7F, bool(b1 & 0x80), seq, ts, data[12:]))


class FakePbx(asyncio.DatagramProtocol):
    def __init__(self, mode: str = "answer", door_codec: int = 8, door_dtmf: bool = True):
        self.mode = mode
        self.door_codec = door_codec
        self.door_dtmf = door_dtmf
        self.requests: list[SipMessage] = []
        self.responses: asyncio.Queue = asyncio.Queue()
        self.registered = asyncio.Event()
        self.bye_received = asyncio.Event()
        self.cancel_received = asyncio.Event()
        self.invite_auth_ok = False
        self.ua_addr: tuple[str, int] | None = None
        self._pending_invite: tuple[SipMessage, tuple] | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=("127.0.0.1", 0))
        self.port = self.transport.get_extra_info("sockname")[1]
        self.rtp_transport, self.rtp = await loop.create_datagram_endpoint(_Rtp, local_addr=("127.0.0.1", 0))
        self.rtp_port = self.rtp_transport.get_extra_info("sockname")[1]

    def close(self) -> None:
        self.transport.close()
        self.rtp_transport.close()

    # -------------------------------------------------------------- helpers

    def _sdp(self) -> bytes:
        fmts = f"{self.door_codec}" + (" 101" if self.door_dtmf else "")
        lines = ["v=0", "o=- 1 1 IN IP4 127.0.0.1", "s=-", "c=IN IP4 127.0.0.1", "t=0 0",
                 f"m=audio {self.rtp_port} RTP/AVP {fmts}",
                 f"a=rtpmap:{self.door_codec} {'PCMA' if self.door_codec == 8 else 'PCMU'}/8000"]
        if self.door_dtmf:
            lines += ["a=rtpmap:101 telephone-event/8000", "a=fmtp:101 0-16"]
        return ("\r\n".join(lines) + "\r\n").encode()

    def respond(self, req, status, reason, addr, extra=None, body=b"", tag="pbxtag"):
        to = req.get("To")
        if status > 100 and not header_param(to, "tag"):
            to += f";tag={tag}"
        headers = [("Via", v) for v in req.get_all("Via")]
        headers += [("From", req.get("From")), ("To", to), ("Call-ID", req.call_id), ("CSeq", req.get("CSeq"))]
        headers += extra or []
        if body:
            headers.append(("Content-Type", "application/sdp"))
        self.transport.sendto(build_message(f"SIP/2.0 {status} {reason}", headers, body), addr)

    # -------------------------------------------------------------- protocol

    def datagram_received(self, data, addr):
        msg = SipMessage.parse(data)
        if not msg.is_request:
            self.responses.put_nowait(msg)
            if msg.cseq[1] == "INVITE" and msg.status == 200:
                self._ack_door_call(msg)
            return
        self.requests.append(msg)
        m = msg.method
        if m == "REGISTER":
            auth = msg.get("Authorization")
            if not auth:
                self.respond(msg, 401, "Unauthorized", addr,
                             [("WWW-Authenticate", f'Digest realm="{REALM}", nonce="n1", qop="auth"')])
            elif check_digest(auth, "REGISTER"):
                self.ua_addr = addr
                self.respond(msg, 200, "OK", addr, [("Contact", f"{msg.get('Contact').split(';')[0]};expires=60")])
                self.registered.set()
            else:
                self.respond(msg, 403, "Forbidden", addr)
        elif m == "INVITE":
            auth = msg.get("Proxy-Authorization")
            if not auth:
                self.respond(msg, 407, "Proxy Authentication Required", addr,
                             [("Proxy-Authenticate", f'Digest realm="{REALM}", nonce="n2"')])
                return
            self.invite_auth_ok = check_digest(auth, "INVITE")
            self.respond(msg, 100, "Trying", addr)
            if self.mode == "busy":
                self.respond(msg, 486, "Busy Here", addr)
                return
            self.respond(msg, 180, "Ringing", addr)
            if self.mode == "answer":
                asyncio.get_running_loop().call_later(
                    0.2, lambda: self.respond(msg, 200, "OK", addr,
                                              [("Contact", f"<sip:**2@127.0.0.1:{self.port}>")], self._sdp()))
            else:
                self._pending_invite = (msg, addr)
        elif m == "CANCEL":
            self.cancel_received.set()
            self.respond(msg, 200, "OK", addr)
            if self._pending_invite:
                inv, iaddr = self._pending_invite
                self.respond(inv, 487, "Request Terminated", iaddr)
        elif m == "BYE":
            self.respond(msg, 200, "OK", addr)
            self.bye_received.set()
        elif m == "ACK":
            pass

    # -------------------------------------------------------- door rings UA

    def ring(self, caller: str = "**2") -> None:
        self._ring_branch = "z9hG4bKring1"
        self._ring_callid = "ring-call-1"
        self._ring_from = f'"Door" <sip:{caller}@fritz.box>;tag=doortag'
        self._ring_to = f"<sip:{USER}@fritz.box>"
        headers = [
            ("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch={self._ring_branch}"),
            ("From", self._ring_from), ("To", self._ring_to), ("Call-ID", self._ring_callid),
            ("CSeq", "1 INVITE"), ("Contact", f"<sip:{caller}@127.0.0.1:{self.port}>"),
        ]
        self.transport.sendto(build_message(f"INVITE sip:{USER}@127.0.0.1 SIP/2.0", headers, self._sdp()), self.ua_addr)

    def cancel_ring(self, reason: str | None = None) -> None:
        headers = [
            ("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch={self._ring_branch}"),
            ("From", self._ring_from), ("To", self._ring_to), ("Call-ID", self._ring_callid), ("CSeq", "1 CANCEL"),
        ]
        if reason:
            headers.append(("Reason", reason))
        self.transport.sendto(build_message(f"CANCEL sip:{USER}@127.0.0.1 SIP/2.0", headers), self.ua_addr)

    def _ack_door_call(self, resp: SipMessage) -> None:
        if resp.call_id != getattr(self, "_ring_callid", None):
            return
        headers = [
            ("Via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch=z9hG4bKack1"),
            ("From", self._ring_from), ("To", resp.get("To")), ("Call-ID", resp.call_id), ("CSeq", "1 ACK"),
        ]
        self.transport.sendto(build_message(f"ACK sip:{USER}@127.0.0.1 SIP/2.0", headers), self.ua_addr)

    # ------------------------------------------------------------ analysis

    def rfc2833_digits(self) -> str:
        events = {"10": "*", "11": "#"}
        digits, seen = [], set()
        for pt, _marker, _seq, ts, payload in self.rtp.packets:
            if pt == 101 and payload[1] & 0x80 and ts not in seen:
                seen.add(ts)
                digits.append(events.get(str(payload[0]), str(payload[0])))
        return "".join(digits)

    def inband_digits(self) -> str:
        decode = alaw_to_linear if self.door_codec == 8 else ulaw_to_linear
        samples = [decode(b) for pt, *_rest, payload in self.rtp.packets if pt == self.door_codec for b in payload]
        lows, highs = (697, 770, 852, 941), (1209, 1336, 1477, 1633)
        keypad = ["123A", "456B", "789C", "*0#D"]
        digits, active = [], False
        for start in range(0, len(samples) - 160, 160):
            block = samples[start:start + 160]
            energy = sum(s * s for s in block) / 160
            if energy < 1e5:
                active = False
                continue
            if active:
                continue
            active = True
            lo = max(range(4), key=lambda i: _goertzel(block, lows[i]))
            hi = max(range(4), key=lambda i: _goertzel(block, highs[i]))
            digits.append(keypad[lo][hi])
        return "".join(digits)


def _goertzel(block, freq):
    k = 2 * math.cos(2 * math.pi * freq / 8000)
    s1 = s2 = 0.0
    for x in block:
        s1, s2 = x + k * s1 - s2, s1
    return s1 * s1 + s2 * s2 - k * s1 * s2
