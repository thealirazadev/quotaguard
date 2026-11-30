"""Webhook signatures: what the sender attaches and how a receiver checks it.

When ``QG_WEBHOOK_SECRET`` is set every delivery attempt carries:

- ``X-QuotaGuard-Timestamp``: unix seconds at which this attempt was sent. Each retry
  gets a fresh value.
- ``X-QuotaGuard-Signature-V2``: ``sha256=`` + hex HMAC-SHA256 over
  ``"<timestamp>." + body``. Binding the timestamp into the MAC is what lets a receiver
  reject a captured request that is played back later.
- ``X-QuotaGuard-Signature``: ``sha256=`` + hex HMAC-SHA256 over the body alone. Kept
  unchanged for receivers written against the first contract. It proves who sent the
  body but not when, so anyone who sees one delivery can resend it forever; receivers
  should move to the V2 header.

``verify`` is the reference receiver check. It is pure and standard-library only, so it
can be copied into a receiver as is.
"""

import hashlib
import hmac
import time

SIGNATURE_HEADER = "X-QuotaGuard-Signature"
TIMESTAMP_HEADER = "X-QuotaGuard-Timestamp"
SIGNATURE_V2_HEADER = "X-QuotaGuard-Signature-V2"

SCHEME = "sha256="
# How far a receiver lets the timestamp drift from its own clock, in either direction.
DEFAULT_TOLERANCE_SECONDS = 300
# Unix seconds stay at 10 digits until the year 2286; anything longer is not a timestamp.
_MAX_TIMESTAMP_DIGITS = 12


def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def body_signature(secret: str, body: bytes) -> str:
    """The original body-only signature, without replay protection."""
    return SCHEME + _hmac_hex(secret, body)


def timestamped_signature(secret: str, timestamp: int | str, body: bytes) -> str:
    """Signature over ``"<timestamp>." + body``, the timestamp exactly as sent."""
    return SCHEME + _hmac_hex(secret, str(timestamp).encode("ascii") + b"." + body)


def signature_headers(
    secret: str | None, body: bytes, timestamp: int | None = None
) -> dict[str, str]:
    """Every signing header for one attempt; empty when no secret is configured."""
    if not secret:
        return {}
    sent_at = int(time.time()) if timestamp is None else timestamp
    return {
        SIGNATURE_HEADER: body_signature(secret, body),
        TIMESTAMP_HEADER: str(sent_at),
        SIGNATURE_V2_HEADER: timestamped_signature(secret, sent_at, body),
    }


def verify(
    secret: str,
    body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> bool:
    """True when the V2 signature matches and the timestamp is within the tolerance.

    ``body`` must be the raw request bytes as received, before any JSON parsing. A
    missing or malformed header, a timestamp further than ``tolerance_seconds`` from
    ``now`` in either direction, or a signature mismatch all return False. The compare
    is constant-time.

    The window bounds replay to a few minutes; a receiver that must never act twice
    should also remember which events it has processed.
    """
    if not secret or timestamp_header is None or signature_header is None:
        return False
    if not (
        timestamp_header.isascii()
        and timestamp_header.isdigit()
        and len(timestamp_header) <= _MAX_TIMESTAMP_DIGITS
    ):
        return False
    current = time.time() if now is None else now
    if abs(current - int(timestamp_header)) > tolerance_seconds:
        return False
    # Sign the header text as received, the same bytes the sender signed.
    expected = timestamped_signature(secret, timestamp_header, body)
    return hmac.compare_digest(expected.encode("ascii"), signature_header.encode("utf-8"))
