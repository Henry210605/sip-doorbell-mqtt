"""SDP handling, G.711 encoding and an RTP sender that can play DTMF."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import struct
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

PT_PCMU = 0
PT_PCMA = 8
DEFAULT_DTMF_PT = 101
FRAME_SAMPLES = 160  # 20 ms at 8 kHz
FRAME_SECONDS = 0.02

DTMF_EVENTS = {**{str(i): i for i in range(10)}, "*": 10, "#": 11, "A": 12, "B": 13, "C": 14, "D": 15}
_DTMF_FREQ = {
    "1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "A": (697, 1633),
    "4": (770, 1209), "5": (770, 1336), "6": (770, 1477), "B": (770, 1633),
    "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "C": (852, 1633),
    "*": (941, 1209), "0": (941, 1336), "#": (941, 1477), "D": (941, 1633),
}


# --------------------------------------------------------------------------- SDP


@dataclass
class SdpInfo:
    ip: str
    port: int
    payloads: list[int] = field(default_factory=list)
    rtpmap: dict[int, str] = field(default_factory=dict)

    @property
    def dtmf_pt(self) -> int | None:
        for pt, name in self.rtpmap.items():
            if name.lower().startswith("telephone-event/8000"):
                return pt
        return None

    def audio_pt(self) -> int | None:
        """First G.711 codec in the peer's preference order."""
        for pt in self.payloads:
            name = self.rtpmap.get(pt, "").upper()
            if pt in (PT_PCMA, PT_PCMU) or name.startswith(("PCMA/", "PCMU/")):
                if pt in (PT_PCMA, PT_PCMU):
                    return pt
                return PT_PCMA if name.startswith("PCMA") else PT_PCMU
        return None


def parse_sdp(body: bytes | str) -> SdpInfo | None:
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    session_ip = media_ip = None
    port = None
    payloads: list[int] = []
    rtpmap: dict[int, str] = {}
    in_audio = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("m="):
            parts = line[2:].split()
            in_audio = parts[0] == "audio" and port is None
            if in_audio:
                port = int(parts[1])
                payloads = [int(p) for p in parts[3:] if p.isdigit()]
        elif line.startswith("c="):
            ip = line.split()[-1]
            if port is None:
                session_ip = ip
            elif in_audio:
                media_ip = ip
        elif line.startswith("a=rtpmap:") and in_audio:
            pt_str, _, name = line[len("a=rtpmap:") :].partition(" ")
            if pt_str.isdigit():
                rtpmap[int(pt_str)] = name.strip()
    ip = media_ip or session_ip
    if ip is None or port is None:
        return None
    return SdpInfo(ip=ip, port=port, payloads=payloads, rtpmap=rtpmap)


def build_sdp(local_ip: str, rtp_port: int, audio_pts: list[int], dtmf_pt: int | None, session_id: int | None = None) -> bytes:
    sid = session_id or random.randint(1, 2**31)
    fmt = [str(pt) for pt in audio_pts] + ([str(dtmf_pt)] if dtmf_pt is not None else [])
    lines = [
        "v=0",
        f"o=- {sid} {sid} IN IP4 {local_ip}",
        "s=sip-doorbell-mqtt",
        f"c=IN IP4 {local_ip}",
        "t=0 0",
        f"m=audio {rtp_port} RTP/AVP {' '.join(fmt)}",
    ]
    for pt in audio_pts:
        lines.append(f"a=rtpmap:{pt} {'PCMA' if pt == PT_PCMA else 'PCMU'}/8000")
    if dtmf_pt is not None:
        lines += [f"a=rtpmap:{dtmf_pt} telephone-event/8000", f"a=fmtp:{dtmf_pt} 0-16"]
    lines += ["a=ptime:20", "a=sendrecv"]
    return ("\r\n".join(lines) + "\r\n").encode()


# --------------------------------------------------------------------------- G.711

_SEG_AEND = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)
_SEG_UEND = (0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF)
_ULAW_BIAS = 0x84
_ULAW_CLIP = 8159


def _segment(value: int, table: tuple[int, ...]) -> int:
    for i, end in enumerate(table):
        if value <= end:
            return i
    return len(table)


def linear_to_alaw(sample: int) -> int:
    pcm = sample >> 3
    if pcm >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        pcm = -pcm - 1
    seg = _segment(pcm, _SEG_AEND)
    if seg >= 8:
        return 0x7F ^ mask
    aval = seg << 4
    aval |= (pcm >> 1) & 0x0F if seg < 2 else (pcm >> seg) & 0x0F
    return aval ^ mask


def linear_to_ulaw(sample: int) -> int:
    pcm = sample >> 2
    if pcm < 0:
        pcm = -pcm
        mask = 0x7F
    else:
        mask = 0xFF
    pcm = min(pcm, _ULAW_CLIP) + (_ULAW_BIAS >> 2)
    seg = _segment(pcm, _SEG_UEND)
    if seg >= 8:
        return 0x7F ^ mask
    return ((seg << 4) | ((pcm >> (seg + 1)) & 0x0F)) ^ mask


def alaw_to_linear(value: int) -> int:
    value ^= 0x55
    t = (value & 0x0F) << 4
    seg = (value & 0x70) >> 4
    if seg == 0:
        t += 8
    elif seg == 1:
        t += 0x108
    else:
        t = (t + 0x108) << (seg - 1)
    return t if value & 0x80 else -t


def ulaw_to_linear(value: int) -> int:
    value = ~value & 0xFF
    t = ((value & 0x0F) << 3) + _ULAW_BIAS
    t <<= (value & 0x70) >> 4
    return (_ULAW_BIAS - t) if value & 0x80 else (t - _ULAW_BIAS)


def dtmf_samples(digit: str, duration_ms: int, amplitude: float = 0.3) -> list[int]:
    low, high = _DTMF_FREQ[digit]
    count = int(8000 * duration_ms / 1000)
    peak = amplitude * 32767
    return [
        int(peak * (math.sin(2 * math.pi * low * n / 8000) + math.sin(2 * math.pi * high * n / 8000)))
        for n in range(count)
    ]


# --------------------------------------------------------------------------- RTP


class RtpStream:
    """Sends a paced 20 ms RTP stream (silence, DTMF events, or DTMF tones)."""

    def __init__(self, transport: asyncio.DatagramTransport, remote: tuple[str, int], audio_pt: int, dtmf_pt: int | None):
        self.transport = transport
        self.remote = remote
        self.audio_pt = audio_pt
        self.dtmf_pt = dtmf_pt
        self.seq = random.randint(0, 0xFFFF)
        self.ts = random.randint(0, 0xFFFFFFFF)
        self.ssrc = random.randint(1, 0xFFFFFFFF)
        self._silence_byte = 0xD5 if audio_pt == PT_PCMA else 0xFF
        self._encode = linear_to_alaw if audio_pt == PT_PCMA else linear_to_ulaw
        self._next: float | None = None

    def _packet(self, pt: int, payload: bytes, *, marker: bool = False, ts: int | None = None) -> bytes:
        header = struct.pack(
            "!BBHII", 0x80, (0x80 if marker else 0) | pt, self.seq, (self.ts if ts is None else ts) & 0xFFFFFFFF, self.ssrc
        )
        self.seq = (self.seq + 1) & 0xFFFF
        return header + payload

    async def _tick(self) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._next is None or self._next < now - 0.2:
            self._next = now
        delay = self._next - now
        if delay > 0:
            await asyncio.sleep(delay)
        self._next += FRAME_SECONDS

    def _send(self, packet: bytes) -> None:
        try:
            self.transport.sendto(packet, self.remote)
        except OSError as exc:  # pragma: no cover - network dependent
            log.warning("RTP send failed: %s", exc)

    async def play_silence(self, seconds: float, stop: asyncio.Event | None = None) -> None:
        frame = bytes([self._silence_byte]) * FRAME_SAMPLES
        for _ in range(max(0, round(seconds / FRAME_SECONDS))):
            if stop is not None and stop.is_set():
                return
            await self._tick()
            self._send(self._packet(self.audio_pt, frame))
            self.ts += FRAME_SAMPLES

    async def send_digits(self, digits: str, mode: str, tone_ms: int = 160, gap_ms: int = 100) -> None:
        for digit in digits.upper():
            if mode == "rfc2833" and self.dtmf_pt is not None:
                await self._send_event(digit, tone_ms)
            else:
                await self._send_tone(digit, tone_ms)
            await self.play_silence(gap_ms / 1000)

    async def _send_event(self, digit: str, tone_ms: int) -> None:
        assert self.dtmf_pt is not None
        code = DTMF_EVENTS[digit]
        start_ts = self.ts
        frames = max(1, tone_ms // 20)
        duration = 0
        for i in range(frames):
            await self._tick()
            duration += FRAME_SAMPLES
            self._send(self._packet(self.dtmf_pt, struct.pack("!BBH", code, 10, duration), marker=i == 0, ts=start_ts))
        for _ in range(3):  # end packet, sent three times (RFC 4733 2.5.1.4)
            await self._tick()
            self._send(self._packet(self.dtmf_pt, struct.pack("!BBH", code, 0x80 | 10, duration), ts=start_ts))
        self.ts = start_ts + (frames + 3) * FRAME_SAMPLES

    async def _send_tone(self, digit: str, tone_ms: int) -> None:
        data = bytes(self._encode(s) for s in dtmf_samples(digit, tone_ms))
        for offset in range(0, len(data), FRAME_SAMPLES):
            chunk = data[offset : offset + FRAME_SAMPLES].ljust(FRAME_SAMPLES, bytes([self._silence_byte]))
            await self._tick()
            self._send(self._packet(self.audio_pt, chunk))
            self.ts += FRAME_SAMPLES


class DiscardProtocol(asyncio.DatagramProtocol):
    """Receives (and ignores) incoming RTP so the port stays open."""

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: D401
        pass
