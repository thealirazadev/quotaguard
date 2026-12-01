"""Timestamped webhook signatures: what delivery sends and what the receiver check accepts."""

import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import WebhookOutbox, utcnow
from app.schemas.plans import PlanCreateRequest
from app.services import keys as keys_service
from app.services import plans as plans_service
from app.services import signing, webhooks

SECRET = "whsec_test"
BODY = json.dumps({"event": "quota.soft_threshold", "used": 8, "note": "café"}).encode()
NOW = 1_764_540_000


@pytest.fixture
def due_row(db):
    plans_service.create_plan(
        db,
        PlanCreateRequest(
            slug="trial",
            name="Trial",
            burst_capacity=10,
            burst_refill_per_sec=5,
            sustained_limit=100,
            sustained_window_seconds=60,
            monthly_quota=10,
            quota_soft_pct=80,
            webhook_url="http://hooks.test/quota",
        ),
    )
    key, _ = keys_service.issue_key(db, "trial", "acme")
    db.add(
        WebhookOutbox(
            api_key_id=key.id,
            month="2026-11",
            kind="quota_soft",
            payload=json.dumps({"event": "quota.soft_threshold", "key_name": "été"}),
            next_attempt_at=utcnow() - timedelta(seconds=1),
        )
    )
    db.commit()


@pytest.fixture
def received(monkeypatch):
    """Answer every webhook POST with the next scripted status; collect the requests."""
    requests: list[httpx.Request] = []
    statuses: list[int] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(statuses.pop(0) if statuses else 204)

    monkeypatch.setattr(
        webhooks.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler))
    )
    return requests, statuses


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv("QG_WEBHOOK_SECRET", SECRET)
    get_settings.cache_clear()
    yield SECRET
    monkeypatch.delenv("QG_WEBHOOK_SECRET")
    get_settings.cache_clear()


def _signed(timestamp: int = NOW, body: bytes = BODY) -> tuple[str, str]:
    headers = signing.signature_headers(SECRET, body, timestamp)
    return headers[signing.TIMESTAMP_HEADER], headers[signing.SIGNATURE_V2_HEADER]


def test_a_delivery_carries_a_timestamp_bound_into_its_signature(db, due_row, received, secret):
    requests, _ = received

    webhooks.deliver_webhooks()

    request = requests[0]
    timestamp = request.headers[signing.TIMESTAMP_HEADER]
    assert abs(int(timestamp) - utcnow().timestamp()) < 60
    message = timestamp.encode() + b"." + request.content
    expected = "sha256=" + hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()
    assert request.headers[signing.SIGNATURE_V2_HEADER] == expected
    assert signing.verify(
        SECRET, request.content, timestamp, request.headers[signing.SIGNATURE_V2_HEADER]
    )


def test_the_body_only_signature_is_still_sent_unchanged(db, due_row, received, secret):
    requests, _ = received

    webhooks.deliver_webhooks()

    request = requests[0]
    legacy = "sha256=" + hmac.new(SECRET.encode(), request.content, hashlib.sha256).hexdigest()
    assert request.headers[signing.SIGNATURE_HEADER] == legacy
    assert webhooks.sign_payload(request.content.decode()) == legacy


def test_each_retry_is_signed_with_its_own_timestamp(db, due_row, received, secret, monkeypatch):
    requests, statuses = received
    statuses.append(500)
    clock = iter([NOW, NOW + 45])
    real = signing.signature_headers
    monkeypatch.setattr(
        signing, "signature_headers", lambda secret, body: real(secret, body, next(clock))
    )

    webhooks.deliver_webhooks()
    row = db.scalar(select(WebhookOutbox))
    row.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    webhooks.deliver_webhooks()

    stamps = [r.headers[signing.TIMESTAMP_HEADER] for r in requests]
    assert stamps == [str(NOW), str(NOW + 45)]
    for request in requests:
        assert signing.verify(
            SECRET,
            request.content,
            request.headers[signing.TIMESTAMP_HEADER],
            request.headers[signing.SIGNATURE_V2_HEADER],
            now=NOW + 45,
        )


def test_no_secret_means_no_signing_headers(db, due_row, received):
    requests, _ = received

    webhooks.deliver_webhooks()

    headers = requests[0].headers
    for name in (signing.SIGNATURE_HEADER, signing.TIMESTAMP_HEADER, signing.SIGNATURE_V2_HEADER):
        assert name not in headers


def test_verify_accepts_a_fresh_signature_at_the_window_edges():
    timestamp, signature = _signed()
    assert signing.verify(SECRET, BODY, timestamp, signature, now=NOW)
    assert signing.verify(SECRET, BODY, timestamp, signature, now=NOW + 300)
    assert signing.verify(SECRET, BODY, timestamp, signature, now=NOW - 300)


def test_verify_rejects_a_replay_outside_the_window():
    timestamp, signature = _signed()
    assert not signing.verify(SECRET, BODY, timestamp, signature, now=NOW + 301)
    assert not signing.verify(SECRET, BODY, timestamp, signature, now=NOW + 86_400)
    # A timestamp from the future is as suspect as an old one.
    assert not signing.verify(SECRET, BODY, timestamp, signature, now=NOW - 301)
    assert signing.verify(SECRET, BODY, timestamp, signature, now=NOW + 600, tolerance_seconds=600)


def test_verify_rejects_a_replay_with_a_rewritten_timestamp():
    # An attacker holding one delivery can change the timestamp header but cannot re-sign.
    _, signature = _signed()
    assert not signing.verify(SECRET, BODY, str(NOW + 3600), signature, now=NOW + 3600)
    # Nor does the old body-only signature pass as a V2 signature.
    legacy = signing.body_signature(SECRET, BODY)
    assert not signing.verify(SECRET, BODY, str(NOW), legacy, now=NOW)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t, s, b: (t, s, b + b" "),
        lambda t, s, b: (t, s.replace("sha256=", "sha1="), b),
        lambda t, s, b: (t, s[:-1] + ("0" if s[-1] != "0" else "1"), b),
        lambda t, s, b: (t, s.upper(), b),
        lambda t, s, b: (t, "", b),
        lambda t, s, b: (t, s + "é", b),
        lambda t, s, b: (None, s, b),
        lambda t, s, b: (t, None, b),
        lambda t, s, b: ("", s, b),
        lambda t, s, b: ("-" + t, s, b),
        lambda t, s, b: (t + ".0", s, b),
        lambda t, s, b: (" " + t, s, b),
        lambda t, s, b: ("١" * 10, s, b),
        lambda t, s, b: ("9" * 400, s, b),
    ],
)
def test_verify_rejects_tampered_or_malformed_input(mutate):
    timestamp, signature = _signed()
    timestamp, signature, body = mutate(timestamp, signature, BODY)
    assert not signing.verify(SECRET, body, timestamp, signature, now=NOW)


def test_verify_rejects_the_wrong_secret_and_an_empty_one():
    timestamp, signature = _signed()
    assert not signing.verify("other", BODY, timestamp, signature, now=NOW)
    assert not signing.verify("", BODY, timestamp, signature, now=NOW)
