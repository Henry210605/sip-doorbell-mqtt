"""Minimal SIP message parsing and building helpers (RFC 3261 subset)."""

from __future__ import annotations

import re
import secrets

_COMPACT = {
    "v": "Via",
    "f": "From",
    "t": "To",
    "i": "Call-ID",
    "m": "Contact",
    "l": "Content-Length",
    "c": "Content-Type",
    "k": "Supported",
}

_AUTH_PARAM = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')


class SipMessage:
    """A parsed SIP request or response."""

    def __init__(self, first_line: str, headers: list[tuple[str, str]], body: bytes = b""):
        self.first_line = first_line
        self.headers = headers
        self.body = body
        parts = first_line.split(" ", 2)
        if parts[0].upper().startswith("SIP/"):
            self.is_request = False
            self.method: str | None = None
            self.uri: str | None = None
            self.status: int | None = int(parts[1])
            self.reason = parts[2] if len(parts) > 2 else ""
        else:
            self.is_request = True
            self.method = parts[0].upper()
            self.uri = parts[1] if len(parts) > 1 else ""
            self.status = None
            self.reason = ""

    @classmethod
    def parse(cls, data: bytes) -> "SipMessage":
        head, sep, body = data.partition(b"\r\n\r\n")
        if not sep:
            head, sep, body = data.partition(b"\n\n")
        lines = head.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
        first = lines[0].strip()
        if not first:
            raise ValueError("empty SIP message")
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if not line:
                continue
            if line[0] in " \t" and headers:
                name, value = headers[-1]
                headers[-1] = (name, value + " " + line.strip())
                continue
            name, _, value = line.partition(":")
            name = name.strip()
            if len(name) == 1:
                name = _COMPACT.get(name.lower(), name)
            headers.append((name, value.strip()))
        msg = cls(first, headers)
        length = msg.get("Content-Length")
        if length is not None:
            try:
                body = body[: int(length)]
            except ValueError:
                pass
        msg.body = body
        return msg

    def get(self, name: str, default: str | None = None) -> str | None:
        lname = name.lower()
        for key, value in self.headers:
            if key.lower() == lname:
                return value
        return default

    def get_all(self, name: str) -> list[str]:
        lname = name.lower()
        return [value for key, value in self.headers if key.lower() == lname]

    @property
    def call_id(self) -> str:
        return self.get("Call-ID", "") or ""

    @property
    def cseq(self) -> tuple[int, str]:
        raw = (self.get("CSeq", "") or "").split()
        if len(raw) != 2:
            return 0, ""
        try:
            return int(raw[0]), raw[1].upper()
        except ValueError:
            return 0, raw[1].upper()

    @property
    def top_via_branch(self) -> str | None:
        vias = self.get_all("Via")
        if not vias:
            return None
        first = vias[0].split(",")[0]
        return header_param(first, "branch")


def build_message(first_line: str, headers: list[tuple[str, str]], body: bytes = b"") -> bytes:
    lines = [first_line]
    lines += [f"{name}: {value}" for name, value in headers]
    lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body


def header_param(value: str | None, name: str) -> str | None:
    """Return a header parameter (e.g. ``tag``), ignoring parameters inside ``<uri>``."""
    if not value:
        return None
    if ">" in value:
        value = value[value.rindex(">") + 1 :]
    match = re.search(r";\s*" + re.escape(name) + r'\s*=\s*"?([^;,"\s]+)"?', value, re.IGNORECASE)
    return match.group(1) if match else None


def extract_uri(value: str | None) -> str | None:
    """Extract the URI from a name-addr (``"Name" <sip:x@y>;tag=1``) or addr-spec."""
    if not value:
        return None
    if "<" in value and ">" in value:
        return value[value.index("<") + 1 : value.index(">")].strip()
    return value.split(";")[0].strip()


def display_name(value: str | None) -> str:
    if not value or "<" not in value:
        return ""
    return value[: value.index("<")].strip().strip('"')


def uri_user(uri: str | None) -> str:
    """Return the user part of a SIP URI (``sip:**2@fritz.box`` -> ``**2``)."""
    if not uri:
        return ""
    uri = uri.strip()
    for scheme in ("sips:", "sip:", "tel:"):
        if uri.lower().startswith(scheme):
            uri = uri[len(scheme) :]
            break
    user = uri.split("@", 1)[0] if "@" in uri else uri
    return user.split(";", 1)[0]


def parse_auth_header(value: str) -> dict[str, str]:
    value = value.strip()
    if value.lower().startswith("digest"):
        value = value[6:]
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3)) for m in _AUTH_PARAM.finditer(value)}


def random_token(nbytes: int = 8) -> str:
    return secrets.token_hex(nbytes)


def new_branch() -> str:
    return "z9hG4bK" + random_token(8)
