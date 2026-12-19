"""Webhook signatures: ``S360-Signature: t=<unix>,v1=<hex>[,v1=<hex>]``.

The expected value is HMAC-SHA256(secret, ``"<t>." + raw body``) in hex. A
message verifies when **any** ``v1`` matches (two are sent while a secret is
being rotated) and its timestamp is within the tolerance of now.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import List, Optional, Tuple, Union

from .errors import SignatureError

HEADER = "S360-Signature"
DEFAULT_TOLERANCE = 300


def compute_signature(secret: str, timestamp: int, body: Union[bytes, str]) -> str:
    """Return the hex HMAC-SHA256 of ``"<timestamp>." + body`` with ``secret``."""
    raw = body.encode("utf-8") if isinstance(body, str) else body
    signed = str(int(timestamp)).encode("ascii") + b"." + raw
    return hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()


def parse_header(header: str) -> Tuple[int, List[str]]:
    """Split a signature header into its timestamp and **all** ``v1`` values.

    Raises:
        SignatureError: when the header has no valid ``t`` or no ``v1``.
    """
    timestamp: Optional[int] = None
    signatures: List[str] = []
    for part in (header or "").split(","):
        name, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if name == "t":
            try:
                timestamp = int(value.strip())
            except ValueError as exc:
                raise SignatureError("invalid signature timestamp") from exc
        elif name == "v1" and value.strip():
            signatures.append(value.strip().lower())
    if timestamp is None:
        raise SignatureError("signature header has no timestamp")
    if not signatures:
        raise SignatureError("signature header has no v1 signature")
    return timestamp, signatures


def verify_signature(
    raw_body: Union[bytes, str],
    header: str,
    secret: str,
    tolerance: int = DEFAULT_TOLERANCE,
    now: Optional[float] = None,
) -> int:
    """Verify a webhook's signature and return its timestamp.

    Args:
        raw_body: The request body exactly as received (bytes; never re-encoded JSON).
        header: The ``S360-Signature`` header value.
        secret: The webhook secret from the site panel.
        tolerance: Allowed distance in seconds between ``t`` and now (default 300).
        now: The current unix time (for tests); default ``time.time()``.

    Raises:
        SignatureError: when no ``v1`` matches or the timestamp is too old/new.
    """
    if not secret:
        raise SignatureError("webhook secret is empty")
    timestamp, signatures = parse_header(header)
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance:
        raise SignatureError("signature timestamp outside the tolerance")
    expected = compute_signature(secret, timestamp, raw_body)
    matched = False
    for candidate in signatures:  # compare every value; no early exit
        if hmac.compare_digest(expected, candidate):
            matched = True
    if not matched:
        raise SignatureError("signature does not match")
    return timestamp
