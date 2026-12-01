"""HTTP digest authentication for SIP (RFC 2617 / RFC 3261)."""

from __future__ import annotations

import hashlib
import secrets


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def build_authorization(
    challenge: dict[str, str],
    method: str,
    uri: str,
    username: str,
    password: str,
    *,
    nc: int = 1,
    cnonce: str | None = None,
) -> str:
    """Build the value of an ``Authorization``/``Proxy-Authorization`` header."""
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    algorithm = challenge.get("algorithm", "MD5")
    if algorithm.upper() not in ("MD5", "MD5-SESS"):
        raise ValueError(f"unsupported digest algorithm {algorithm}")
    cnonce = cnonce or secrets.token_hex(8)

    ha1 = _md5(f"{username}:{realm}:{password}")
    if algorithm.upper() == "MD5-SESS":
        ha1 = _md5(f"{ha1}:{nonce}:{cnonce}")
    ha2 = _md5(f"{method}:{uri}")

    qops = [q.strip().lower() for q in challenge.get("qop", "").split(",") if q.strip()]
    nc_str = f"{nc:08x}"
    if "auth" in qops:
        response = _md5(f"{ha1}:{nonce}:{nc_str}:{cnonce}:auth:{ha2}")
    else:
        response = _md5(f"{ha1}:{nonce}:{ha2}")

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
        f"algorithm={algorithm}",
    ]
    if "opaque" in challenge:
        parts.append(f'opaque="{challenge["opaque"]}"')
    if "auth" in qops:
        parts += ["qop=auth", f"nc={nc_str}", f'cnonce="{cnonce}"']
    return "Digest " + ", ".join(parts)
