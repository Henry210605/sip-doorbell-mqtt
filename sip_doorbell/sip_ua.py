"""A small SIP user agent tailored to a door intercom.

It registers as an IP phone, reports incoming calls *without ever answering them
on its own*, and can open the door by calling (or answering) the intercom and
sending a DTMF code.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
from dataclasses import dataclass, field
from typing import Any, Callable

from . import __version__
from .config import Config
from .digest import build_authorization
from .media import DiscardProtocol, PT_PCMA, PT_PCMU, DEFAULT_DTMF_PT, RtpStream, build_sdp, parse_sdp
from .sipmsg import (
    SipMessage,
    build_message,
    display_name,
    extract_uri,
    header_param,
    new_branch,
    parse_auth_header,
    random_token,
    uri_user,
)

log = logging.getLogger(__name__)

T1 = 0.5
T2 = 4.0
USER_AGENT = f"sip-doorbell-mqtt/{__version__}"
ALLOW = "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO, NOTIFY"

EventCallback = Callable[..., None]


class SipError(Exception):
    pass


class DialError(SipError):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass
class IncomingCall:
    invite: SipMessage
    addr: tuple[str, int]
    local_tag: str
    caller: str
    caller_name: str
    state: str = "ringing"  # ringing -> answering -> confirmed -> ended
    final_response: bytes | None = None
    ack_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def call_id(self) -> str:
        return self.invite.call_id


@dataclass
class Dialog:
    call_id: str
    local_header: str
    remote_header: str
    remote_target: str
    remote_rtp: tuple[str, int]
    audio_pt: int
    dtmf_pt: int | None
    cseq: int
    remote_bye: asyncio.Event = field(default_factory=asyncio.Event)


def normalize_number(value: str) -> str:
    return re.sub(r"[^0-9*#+]", "", value)


def detect_local_ip(server: str, port: int) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((server, port))
        return sock.getsockname()[0]
    finally:
        sock.close()


class _SipProtocol(asyncio.DatagramProtocol):
    def __init__(self, ua: "SipUserAgent"):
        self.ua = ua

    def datagram_received(self, data: bytes, addr) -> None:
        self.ua._datagram_received(data, addr)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - network dependent
        log.debug("SIP socket error: %s", exc)


class SipUserAgent:
    def __init__(self, cfg: Config, on_event: EventCallback):
        self.cfg = cfg
        self.on_event = on_event
        self.server_addr: tuple[str, int] | None = None
        self.local_ip = ""
        self.local_port = cfg.sip_local_port
        self.rtp_port = cfg.rtp_port
        self.registered = False

        self._transport: asyncio.DatagramTransport | None = None
        self._rtp_transport: asyncio.DatagramTransport | None = None
        self._tx: dict[str, asyncio.Queue] = {}
        self._acks_for_2xx: dict[str, bytes] = {}
        self._incoming: dict[str, IncomingCall] = {}
        self._dialogs: dict[str, Dialog] = {}
        self._register_task: asyncio.Task | None = None
        self._reg_call_id = f"{random_token(12)}@sip-doorbell"
        self._reg_tag = random_token(6)
        self._reg_cseq = 0

    # ------------------------------------------------------------------ setup

    @property
    def aor(self) -> str:
        return f"sip:{self.cfg.sip_user}@{self.cfg.sip_domain}"

    @property
    def contact_uri(self) -> str:
        return f"sip:{self.cfg.sip_user}@{self.local_ip}:{self.local_port}"

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(self.cfg.sip_server, self.cfg.sip_port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
        self.server_addr = infos[0][4][:2]
        self.local_ip = self.cfg.sip_local_ip or detect_local_ip(self.server_addr[0], self.server_addr[1])
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _SipProtocol(self), local_addr=("0.0.0.0", self.cfg.sip_local_port)
        )
        self.local_port = self._transport.get_extra_info("sockname")[1]
        self._rtp_transport, _ = await loop.create_datagram_endpoint(
            DiscardProtocol, local_addr=("0.0.0.0", self.cfg.rtp_port)
        )
        self.rtp_port = self._rtp_transport.get_extra_info("sockname")[1]
        log.info(
            "SIP listening on %s:%s (RTP %s), PBX %s:%s",
            self.local_ip, self.local_port, self.rtp_port, *self.server_addr,
        )
        self._register_task = asyncio.create_task(self._register_loop())

    async def stop(self) -> None:
        if self._register_task:
            self._register_task.cancel()
            try:
                await self._register_task
            except asyncio.CancelledError:
                pass
        if self.registered:
            try:
                await asyncio.wait_for(self._register(0), 3)
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass
            self._set_registered(False)
        for transport in (self._transport, self._rtp_transport):
            if transport:
                transport.close()

    # ------------------------------------------------------------- transport

    def _send(self, data: bytes, addr: tuple[str, int] | None = None) -> None:
        if self._transport is None:
            return
        target = addr or self.server_addr
        if log.isEnabledFor(logging.DEBUG):
            log.debug("SIP >> %s:%s\n%s", target[0], target[1], data.decode("utf-8", "replace"))
        self._transport.sendto(data, target)

    def _datagram_received(self, data: bytes, addr) -> None:
        if not data.strip():
            return  # keep-alive (CRLF)
        try:
            msg = SipMessage.parse(data)
        except (ValueError, IndexError) as exc:
            log.debug("Ignoring unparsable datagram from %s: %s", addr, exc)
            return
        if log.isEnabledFor(logging.DEBUG):
            log.debug("SIP << %s:%s\n%s", addr[0], addr[1], data.decode("utf-8", "replace"))
        if msg.is_request:
            try:
                self._on_request(msg, (addr[0], addr[1]))
            except Exception:  # noqa: BLE001
                log.exception("Error handling %s", msg.method)
            return
        branch = msg.top_via_branch
        if branch and branch in self._tx:
            self._tx[branch].put_nowait(msg)
        elif branch and branch in self._acks_for_2xx and msg.status and 200 <= msg.status < 300:
            self._send(self._acks_for_2xx[branch])  # 200 OK retransmission: re-ACK

    def _forget_later(self, store: dict, key: str, delay: float = 32.0) -> None:
        asyncio.get_running_loop().call_later(delay, store.pop, key, None)

    # --------------------------------------------------------------- building

    def _build_request(
        self,
        method: str,
        ruri: str,
        *,
        from_hdr: str,
        to_hdr: str,
        call_id: str,
        cseq: int,
        extra: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        branch: str | None = None,
        cseq_method: str | None = None,
    ) -> tuple[bytes, str]:
        branch = branch or new_branch()
        headers = [
            ("Via", f"SIP/2.0/UDP {self.local_ip}:{self.local_port};branch={branch};rport"),
            ("Max-Forwards", "70"),
            ("From", from_hdr),
            ("To", to_hdr),
            ("Call-ID", call_id),
            ("CSeq", f"{cseq} {cseq_method or method}"),
        ]
        headers += extra or []
        headers.append(("User-Agent", USER_AGENT))
        if body:
            headers.append(("Content-Type", "application/sdp"))
        return build_message(f"{method} {ruri} SIP/2.0", headers, body), branch

    def _respond(
        self,
        req: SipMessage,
        status: int,
        reason: str,
        addr: tuple[str, int],
        *,
        to_tag: str | None = None,
        extra: list[tuple[str, str]] | None = None,
        body: bytes = b"",
    ) -> bytes:
        to = req.get("To", "") or ""
        if to_tag and not header_param(to, "tag"):
            to = f"{to};tag={to_tag}"
        headers = [("Via", via) for via in req.get_all("Via")]
        headers += [("From", req.get("From", "")), ("To", to), ("Call-ID", req.call_id), ("CSeq", req.get("CSeq", ""))]
        headers += extra or []
        headers.append(("User-Agent", USER_AGENT))
        if body:
            headers.append(("Content-Type", "application/sdp"))
        data = build_message(f"SIP/2.0 {status} {reason}", headers, body)
        self._send(data, addr)
        return data

    def _auth_header(self, resp: SipMessage, method: str, uri: str) -> tuple[str, str]:
        if resp.status == 407:
            name, challenge = "Proxy-Authorization", resp.get("Proxy-Authenticate")
        else:
            name, challenge = "Authorization", resp.get("WWW-Authenticate")
        if not challenge:
            raise SipError(f"{resp.status} without authentication challenge")
        value = build_authorization(parse_auth_header(challenge), method, uri, self.cfg.sip_user, self.cfg.sip_password)
        return name, value

    # ---------------------------------------------------- client transactions

    async def _non_invite(self, data: bytes, branch: str, timeout: float = 32.0) -> SipMessage | None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        self._tx[branch] = queue
        try:
            deadline = loop.time() + timeout
            interval = T1
            self._send(data)
            next_tx = loop.time() + interval
            while True:
                now = loop.time()
                if now >= deadline:
                    return None
                try:
                    msg: SipMessage = await asyncio.wait_for(queue.get(), min(deadline, next_tx) - now)
                except asyncio.TimeoutError:
                    if loop.time() >= next_tx:
                        self._send(data)
                        interval = min(interval * 2, T2)
                        next_tx = loop.time() + interval
                    continue
                if msg.status is not None and msg.status < 200:
                    interval = T2
                    next_tx = loop.time() + interval
                    continue
                return msg
        finally:
            self._tx.pop(branch, None)

    # ----------------------------------------------------------- registration

    def _set_registered(self, value: bool) -> None:
        if value != self.registered:
            self.registered = value
            log.info("SIP registration %s", "active" if value else "lost")
            self.on_event("registration", registered=value)

    async def _register_loop(self) -> None:
        retry = 10.0
        while True:
            try:
                granted = await self._register(self.cfg.sip_register_expires)
                self._set_registered(True)
                retry = 10.0
                await asyncio.sleep(max(20.0, granted * 0.8))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("SIP registration failed: %s (retry in %.0fs)", exc, retry)
                self._set_registered(False)
                await asyncio.sleep(retry)
                retry = min(retry * 2, 120.0)

    async def _register(self, expires: int) -> int:
        ruri = f"sip:{self.cfg.sip_domain}"
        auth: tuple[str, str] | None = None
        for attempt in range(3):
            self._reg_cseq += 1
            extra = [("Contact", f"<{self.contact_uri}>;expires={expires}"), ("Expires", str(expires)), ("Allow", ALLOW)]
            if auth:
                extra.append(auth)
            data, branch = self._build_request(
                "REGISTER", ruri,
                from_hdr=f"<{self.aor}>;tag={self._reg_tag}", to_hdr=f"<{self.aor}>",
                call_id=self._reg_call_id, cseq=self._reg_cseq, extra=extra,
            )
            resp = await self._non_invite(data, branch)
            if resp is None:
                raise SipError("REGISTER timed out (PBX unreachable?)")
            if resp.status in (401, 407) and attempt < 2:
                auth = self._auth_header(resp, "REGISTER", ruri)
                continue
            if resp.status is not None and 200 <= resp.status < 300:
                granted = expires
                for contact in resp.get_all("Contact"):
                    value = header_param(contact, "expires")
                    if value and value.isdigit():
                        granted = int(value)
                        break
                else:
                    header = resp.get("Expires")
                    if header and header.isdigit():
                        granted = int(header)
                return granted or expires
            raise SipError(f"REGISTER rejected: {resp.status} {resp.reason}")
        raise SipError("REGISTER authentication failed (check SIP_USER / SIP_PASSWORD)")

    # ------------------------------------------------------- incoming requests

    def _on_request(self, req: SipMessage, addr: tuple[str, int]) -> None:
        method = req.method
        if method == "INVITE":
            self._on_invite(req, addr)
        elif method == "ACK":
            call = self._incoming.get(req.call_id)
            if call:
                call.ack_event.set()
        elif method == "CANCEL":
            self._on_cancel(req, addr)
        elif method == "BYE":
            self._respond(req, 200, "OK", addr)
            dialog = self._dialogs.get(req.call_id)
            if dialog:
                dialog.remote_bye.set()
            call = self._incoming.get(req.call_id)
            if call:
                call.state = "ended"
        elif method in ("OPTIONS", "NOTIFY", "INFO", "MESSAGE", "UPDATE"):
            self._respond(req, 200, "OK", addr, extra=[("Allow", ALLOW)])
        else:
            self._respond(req, 501, "Not Implemented", addr)

    def _on_invite(self, req: SipMessage, addr: tuple[str, int]) -> None:
        if header_param(req.get("To"), "tag"):
            # re-INVITE inside a dialog: we don't renegotiate, just keep the call alive.
            dialog = self._dialogs.get(req.call_id)
            if dialog is None:
                self._respond(req, 481, "Call/Transaction Does Not Exist", addr)
                return
            body = build_sdp(self.local_ip, self.rtp_port, [dialog.audio_pt], dialog.dtmf_pt)
            self._respond(req, 200, "OK", addr, extra=[("Contact", f"<{self.contact_uri}>")], body=body)
            return

        call = self._incoming.get(req.call_id)
        if call is not None:  # retransmission
            if call.state == "ringing":
                self._respond(req, 180, "Ringing", addr, to_tag=call.local_tag)
            elif call.final_response:
                self._send(call.final_response, addr)
            return

        from_hdr = req.get("From")
        call = IncomingCall(
            invite=req,
            addr=addr,
            local_tag=random_token(6),
            caller=uri_user(extract_uri(from_hdr)),
            caller_name=display_name(from_hdr),
        )
        self._incoming[req.call_id] = call
        self._respond(req, 100, "Trying", addr)
        self._respond(req, 180, "Ringing", addr, to_tag=call.local_tag, extra=[("Contact", f"<{self.contact_uri}>")])
        log.info("Incoming call from %r (%s)", call.caller, call.caller_name or "no name")
        self.on_event("incoming_call", call=call)

    def _on_cancel(self, req: SipMessage, addr: tuple[str, int]) -> None:
        self._respond(req, 200, "OK", addr)
        call = self._incoming.get(req.call_id)
        if call is None or call.state != "ringing":
            return
        call.state = "ended"
        call.final_response = self._respond(call.invite, 487, "Request Terminated", call.addr, to_tag=call.local_tag)
        reason_hdr = req.get("Reason", "") or ""
        reason = "answered_elsewhere" if "cause=200" in reason_hdr.replace(" ", "") else "cancelled"
        log.info("Incoming call from %r ended (%s)", call.caller, reason)
        self.on_event("incoming_call_ended", call=call, reason=reason)
        self._forget_later(self._incoming, req.call_id)

    # --------------------------------------------------------- door handling

    def is_door_caller(self, caller: str) -> bool:
        ids = self.cfg.door_caller_ids
        if "*" in ids and len(ids) == 1:
            return True
        normalized = normalize_number(caller)
        return any(normalized == normalize_number(c) for c in ids if c != "*")

    def ringing_door_call(self) -> IncomingCall | None:
        calls = [c for c in self._incoming.values() if c.state == "ringing" and self.is_door_caller(c.caller)]
        return calls[-1] if calls else None

    async def open_door(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        ringing = self.ringing_door_call()
        method = "answer_ring" if ringing and self.cfg.open_while_ringing == "answer" else "dial"
        try:
            if method == "answer_ring":
                assert ringing is not None
                log.info("Door is ringing: answering its call to send the open code")
                dialog = await self._answer(ringing)
                self.on_event("incoming_call_ended", call=ringing, reason="answered_by_bridge")
            else:
                log.info("Calling door %s", self.cfg.door_number)
                dialog = await self._dial(self.cfg.door_number, self.cfg.answer_timeout)
        except DialError as exc:
            log.warning("Opening failed: %s", exc)
            return {"result": exc.reason, "method": method, "detail": exc.detail}
        except SipError as exc:
            log.warning("Opening failed: %s", exc)
            return {"result": "error", "method": method, "detail": str(exc)}

        self._dialogs[dialog.call_id] = dialog
        result = "code_sent"
        try:
            assert self._rtp_transport is not None
            rtp = RtpStream(self._rtp_transport, dialog.remote_rtp, dialog.audio_pt, dialog.dtmf_pt)
            await rtp.play_silence(self.cfg.dtmf_delay, dialog.remote_bye)
            if dialog.remote_bye.is_set():
                result = "hung_up_early"
            else:
                mode = self.cfg.dtmf_mode
                if mode == "auto":
                    mode = "rfc2833" if dialog.dtmf_pt is not None else "inband"
                log.info("Sending open code via %s", mode)
                await rtp.send_digits(self.cfg.door_open_code, mode, self.cfg.dtmf_tone_ms, self.cfg.dtmf_gap_ms)
                await rtp.play_silence(self.cfg.hangup_delay, dialog.remote_bye)
        finally:
            await self._bye(dialog)
            self._dialogs.pop(dialog.call_id, None)
        log.info("Open sequence finished: %s", result)
        return {"result": result, "method": method, "duration": round(loop.time() - started, 1)}

    async def _answer(self, call: IncomingCall) -> Dialog:
        offer = parse_sdp(call.invite.body)
        if offer is None:
            raise SipError("incoming call has no SDP offer")
        audio_pt = offer.audio_pt()
        if audio_pt is None:
            raise SipError("door offers no G.711 codec")
        dtmf_pt = offer.dtmf_pt
        body = build_sdp(self.local_ip, self.rtp_port, [audio_pt], dtmf_pt)
        call.state = "answering"
        data = self._respond(
            call.invite, 200, "OK", call.addr, to_tag=call.local_tag,
            extra=[("Contact", f"<{self.contact_uri}>"), ("Allow", ALLOW)], body=body,
        )
        call.final_response = data
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 32
        interval = T1
        while not call.ack_event.is_set():
            try:
                await asyncio.wait_for(call.ack_event.wait(), interval)
            except asyncio.TimeoutError:
                if loop.time() > deadline:
                    raise SipError("no ACK for answered call")
                self._send(data, call.addr)
                interval = min(interval * 2, T2)
        call.state = "confirmed"
        self._forget_later(self._incoming, call.call_id, 120)
        to_hdr = call.invite.get("To", "") or ""
        return Dialog(
            call_id=call.call_id,
            local_header=f"{to_hdr};tag={call.local_tag}",
            remote_header=call.invite.get("From", "") or "",
            remote_target=extract_uri(call.invite.get("Contact")) or extract_uri(call.invite.get("From")) or "",
            remote_rtp=(offer.ip, offer.port),
            audio_pt=audio_pt,
            dtmf_pt=dtmf_pt,
            cseq=1,
        )

    async def _dial(self, number: str, answer_timeout: float) -> Dialog:
        loop = asyncio.get_running_loop()
        call_id = f"{random_token(12)}@{self.local_ip}"
        from_hdr = f"<{self.aor}>;tag={random_token(6)}"
        ruri = f"sip:{number}@{self.cfg.sip_domain}"
        to_hdr = f"<{ruri}>"
        offer = build_sdp(self.local_ip, self.rtp_port, [PT_PCMA, PT_PCMU], DEFAULT_DTMF_PT)
        deadline = loop.time() + answer_timeout
        cseq = 1
        auth: tuple[str, str] | None = None

        for _ in range(3):
            extra = [("Contact", f"<{self.contact_uri}>"), ("Allow", ALLOW)]
            if auth:
                extra.append(auth)
            data, branch = self._build_request(
                "INVITE", ruri, from_hdr=from_hdr, to_hdr=to_hdr, call_id=call_id, cseq=cseq, extra=extra, body=offer
            )
            kind, resp = await self._invite_transaction(data, branch, ruri, from_hdr, to_hdr, call_id, cseq, deadline)
            if kind == "challenge":
                assert resp is not None
                if auth is not None:
                    raise DialError("auth_failed", "PBX rejected credentials for INVITE")
                auth = self._auth_header(resp, "INVITE", ruri)
                cseq += 1
                continue
            if kind == "answered":
                assert resp is not None
                return self._confirm_answer(resp, branch, ruri, from_hdr, call_id, cseq)
            if kind == "rejected":
                assert resp is not None
                status = resp.status or 0
                reason = "busy" if status in (486, 600) else "rejected"
                raise DialError(reason, f"{status} {resp.reason}")
            if kind == "no_answer":
                raise DialError("no_answer", f"door did not answer within {answer_timeout:.0f}s")
            raise DialError("timeout", "PBX did not respond to INVITE")
        raise DialError("auth_failed", "too many authentication challenges")

    async def _invite_transaction(
        self, data: bytes, branch: str, ruri: str, from_hdr: str, to_hdr: str, call_id: str, cseq: int, deadline: float
    ) -> tuple[str, SipMessage | None]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        self._tx[branch] = queue
        provisional = False
        cancel_data: bytes | None = None
        cancel_deadline = 0.0
        interval = T1
        self._send(data)
        next_tx = loop.time() + interval
        try:
            while True:
                now = loop.time()
                if cancel_data is None and now >= deadline:
                    if not provisional:
                        return "timeout", None
                    cancel_data, _ = self._build_request(
                        "CANCEL", ruri, from_hdr=from_hdr, to_hdr=to_hdr, call_id=call_id, cseq=cseq, branch=branch
                    )
                    self._send(cancel_data)
                    cancel_deadline = now + 8
                    interval = T1
                    next_tx = now + interval
                if cancel_data is not None and now >= cancel_deadline:
                    return "no_answer", None
                limit = cancel_deadline if cancel_data is not None else deadline
                wait = min(limit, next_tx) - now if (not provisional or cancel_data) else limit - now
                try:
                    msg: SipMessage = await asyncio.wait_for(queue.get(), max(wait, 0.01))
                except asyncio.TimeoutError:
                    if loop.time() >= next_tx:
                        if cancel_data is not None:
                            self._send(cancel_data)
                        elif not provisional:
                            self._send(data)
                        interval = min(interval * 2, T2)
                        next_tx = loop.time() + interval
                    continue
                if msg.cseq[1] == "CANCEL":
                    continue
                status = msg.status or 0
                if status < 200:
                    provisional = True
                    continue
                if status >= 300:
                    ack, _ = self._build_request(
                        "ACK", ruri, from_hdr=from_hdr, to_hdr=msg.get("To", to_hdr) or to_hdr,
                        call_id=call_id, cseq=cseq, branch=branch,
                    )
                    self._send(ack)
                    if status in (401, 407) and cancel_data is None:
                        return "challenge", msg
                    if status == 487 and cancel_data is not None:
                        return "no_answer", msg
                    return "rejected", msg
                return "answered", msg  # 2xx (even if it raced with our CANCEL)
        finally:
            self._tx.pop(branch, None)

    def _confirm_answer(self, resp: SipMessage, invite_branch: str, ruri: str, from_hdr: str, call_id: str, cseq: int) -> Dialog:
        remote_target = extract_uri(resp.get("Contact")) or ruri
        to_hdr = resp.get("To", "") or ""
        ack, _ = self._build_request("ACK", remote_target, from_hdr=from_hdr, to_hdr=to_hdr, call_id=call_id, cseq=cseq)
        self._send(ack)
        self._acks_for_2xx[invite_branch] = ack
        self._forget_later(self._acks_for_2xx, invite_branch)
        answer = parse_sdp(resp.body)
        if answer is None:
            raise SipError("door answered without SDP")
        audio_pt = answer.audio_pt()
        if audio_pt is None:
            audio_pt = PT_PCMA
        log.info("Door answered (RTP %s:%s, codec %s)", answer.ip, answer.port, "PCMA" if audio_pt == PT_PCMA else "PCMU")
        return Dialog(
            call_id=call_id,
            local_header=from_hdr,
            remote_header=to_hdr,
            remote_target=remote_target,
            remote_rtp=(answer.ip, answer.port),
            audio_pt=audio_pt,
            dtmf_pt=answer.dtmf_pt,
            cseq=cseq,
        )

    async def _bye(self, dialog: Dialog) -> None:
        if dialog.remote_bye.is_set():
            return
        auth: tuple[str, str] | None = None
        for attempt in range(2):
            dialog.cseq += 1
            data, branch = self._build_request(
                "BYE", dialog.remote_target, from_hdr=dialog.local_header, to_hdr=dialog.remote_header,
                call_id=dialog.call_id, cseq=dialog.cseq, extra=[auth] if auth else [],
            )
            resp = await self._non_invite(data, branch, timeout=8)
            if resp is not None and resp.status in (401, 407) and attempt == 0:
                auth = self._auth_header(resp, "BYE", dialog.remote_target)
                continue
            return
