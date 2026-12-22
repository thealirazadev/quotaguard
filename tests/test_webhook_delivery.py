"""Webhook delivery: signing, backoff, and exhaustion logged exactly once."""

import hashlib
import hmac
import logging
import time
from datetime import UTC, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.config import get_settings
from app.models import ApiKey, Plan, WebhookOutbox, utcnow
from app.schemas.plans import PlanCreateRequest, PlanUpdateRequest
from app.services import keys as keys_service
from app.services import plans as plans_service
from app.services import webhooks


@pytest.fixture
def outbox_row(db):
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
            payload='{"event": "quota.soft_threshold"}',
            next_attempt_at=utcnow() - timedelta(seconds=1),
        )
    )
    db.commit()


@pytest.fixture
def endpoint(monkeypatch):
    """Route webhook POSTs to a scripted handler; returns the list of received requests."""
    received: list[httpx.Request] = []
    replies: list[int] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(replies.pop(0) if replies else 204)

    monkeypatch.setattr(
        webhooks.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler))
    )
    return received, replies


def stored(db) -> WebhookOutbox:
    db.expire_all()
    return db.scalar(select(WebhookOutbox))


def test_a_2xx_marks_the_row_delivered_with_a_valid_signature(
    db, outbox_row, endpoint, monkeypatch
):
    monkeypatch.setenv("QG_WEBHOOK_SECRET", "whsec")
    get_settings.cache_clear()
    received, _ = endpoint

    assert webhooks.deliver_webhooks() == 1
    assert webhooks.deliver_webhooks() == 0  # delivered rows are never sent again
    get_settings.cache_clear()

    request = received[0]
    expected = "sha256=" + hmac.new(b"whsec", request.content, hashlib.sha256).hexdigest()
    assert request.headers["X-QuotaGuard-Signature"] == expected
    assert request.headers["X-QuotaGuard-Event"] == "quota.soft_threshold"
    assert request.headers["X-QuotaGuard-Attempt"] == "1"
    assert stored(db).delivered_at is not None


def test_retries_carry_the_same_delivery_id_and_count_attempts(db, outbox_row, endpoint):
    received, replies = endpoint
    replies.append(500)

    webhooks.deliver_webhooks()
    row = stored(db)
    row.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    webhooks.deliver_webhooks()

    key_id = db.scalar(select(ApiKey.key_id))
    ids = {request.headers["X-QuotaGuard-Delivery"] for request in received}
    assert ids == {f"quota_soft:{key_id}:2026-11"}
    assert [request.headers["X-QuotaGuard-Attempt"] for request in received] == ["1", "2"]
    assert stored(db).delivered_at is not None


def _store_unvalidated_url(db, slug: str, url: str) -> None:
    """Plans written before URL parsing was validated can still hold a broken URL."""
    db.execute(update(Plan).where(Plan.slug == slug).values(webhook_url=url))
    db.commit()


def test_a_url_the_client_cannot_parse_does_not_stall_the_queue(db, endpoint, monkeypatch):
    # Due first, so it heads every batch: an exception escaping delivery used to abort the
    # pass before any other row was tried, on every pass, forever.
    _plan_with_due_row(db, "broken", "http://hooks.test/broken", timedelta(hours=1))
    _store_unvalidated_url(db, "broken", "http://[::1")
    _plan_with_due_row(db, "healthy", "http://hooks.test/healthy", timedelta(seconds=1))
    received, _ = endpoint

    assert webhooks.deliver_webhooks() == 2

    assert [str(request.url) for request in received] == ["http://hooks.test/healthy"]
    db.expire_all()
    rows = {row.api_key_id: row for row in db.scalars(select(WebhookOutbox))}
    broken = next(row for row in rows.values() if row.delivered_at is None)
    assert (broken.attempts, broken.last_error) == (1, "InvalidURL")
    assert broken.next_attempt_at.replace(tzinfo=UTC) > utcnow()


def test_an_unexpected_error_costs_one_attempt_and_is_logged(db, outbox_row, monkeypatch, caplog):
    webhook_logger = logging.getLogger("quotaguard.webhooks")
    monkeypatch.setattr(webhook_logger, "disabled", False)

    def explode(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("receiver library bug")

    real_client = httpx.Client
    monkeypatch.setattr(
        webhooks.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(explode))
    )

    with caplog.at_level(logging.ERROR):
        assert webhooks.deliver_webhooks() == 1

    assert (stored(db).attempts, stored(db).last_error) == (1, "RuntimeError")
    assert any("webhook delivery raised" in r.getMessage() for r in caplog.records)


def test_redirects_are_not_followed(db, outbox_row, monkeypatch):
    seen: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(307, headers={"Location": "http://elsewhere.test/steal"})

    real_client = httpx.Client
    monkeypatch.setattr(
        webhooks.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(redirect))
    )

    webhooks.deliver_webhooks()

    assert seen == ["http://hooks.test/quota"]
    assert stored(db).last_error == "HTTP 307"


def test_failures_back_off_and_exhaustion_is_logged_once(
    db, outbox_row, endpoint, monkeypatch, caplog
):
    monkeypatch.setenv("WEBHOOK_MAX_ATTEMPTS", "2")
    get_settings.cache_clear()
    # Alembic's fileConfig (run by the session fixture) disables loggers that already exist.
    webhook_logger = logging.getLogger("quotaguard.webhooks")
    monkeypatch.setattr(webhook_logger, "disabled", False)
    _, replies = endpoint
    replies.extend([500, 503])

    with caplog.at_level(logging.WARNING):
        webhooks.deliver_webhooks()
        row = stored(db)
        delay = (row.next_attempt_at.replace(tzinfo=UTC) - utcnow()).total_seconds()
        assert (row.attempts, row.last_error) == (1, "HTTP 500")
        assert 30 * 0.8 - 2 <= delay <= 30 * 1.2

        row.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        webhooks.deliver_webhooks()
        webhooks.deliver_webhooks()  # exhausted rows are not retried or re-logged
    get_settings.cache_clear()

    assert stored(db).attempts == 2
    assert stored(db).delivered_at is None
    exhausted = [r for r in caplog.records if "webhook.exhausted" in r.getMessage()]
    assert [r.levelno for r in exhausted] == [logging.ERROR]


def _plan_with_due_row(db, slug: str, url: str, due_ago: timedelta) -> None:
    plans_service.create_plan(
        db,
        PlanCreateRequest(
            slug=slug,
            name=slug.title(),
            burst_capacity=10,
            burst_refill_per_sec=5,
            sustained_limit=100,
            sustained_window_seconds=60,
            monthly_quota=10,
            quota_soft_pct=80,
            webhook_url=url,
        ),
    )
    key, _ = keys_service.issue_key(db, slug, f"{slug} key")
    db.add(
        WebhookOutbox(
            api_key_id=key.id,
            month="2026-11",
            kind="quota_soft",
            payload='{"event": "quota.soft_threshold"}',
            next_attempt_at=utcnow() - due_ago,
        )
    )
    db.commit()


def test_rows_without_a_webhook_url_do_not_starve_deliverable_rows(db, endpoint, monkeypatch):
    # Enqueued first and due longest, then the operator turned the warning and receiver off.
    _plan_with_due_row(db, "quiet", "http://hooks.test/quiet", timedelta(hours=1))
    plans_service.update_plan(db, "quiet", PlanUpdateRequest(quota_soft_pct=0, webhook_url=None))
    _plan_with_due_row(db, "loud", "http://hooks.test/loud", timedelta(seconds=1))
    monkeypatch.setattr(webhooks, "BATCH_SIZE", 1)
    received, _ = endpoint

    assert webhooks.deliver_webhooks() == 1

    assert [str(request.url) for request in received] == ["http://hooks.test/loud"]


def test_backoff_doubles_and_caps_at_an_hour(monkeypatch):
    monkeypatch.setattr(webhooks.random, "uniform", lambda a, b: 1.0)
    now = utcnow()
    delays = [
        round((webhooks.compute_next_attempt(n) - now).total_seconds()) for n in (1, 2, 3, 8, 20)
    ]
    assert delays == [30, 60, 120, 3600, 3600]


def _reply_endpoint(monkeypatch, status: int, body):
    """Answer every POST with ``status`` and a streamed ``body``; returns the pulled chunks."""
    pulled: list[int] = []
    real_client = httpx.Client

    def chunks():
        for chunk in body:
            pulled.append(len(chunk))
            yield chunk

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=chunks())

    monkeypatch.setattr(
        webhooks.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler))
    )
    return pulled


def test_a_huge_reply_body_is_not_read_to_the_end(db, outbox_row, monkeypatch):
    # 64 MB in 64 KB chunks: only the status matters, so at most a couple of chunks are read.
    pulled = _reply_endpoint(monkeypatch, 200, (b"x" * 65536 for _ in range(1024)))

    assert webhooks.deliver_webhooks() == 1

    assert stored(db).delivered_at is not None
    assert sum(pulled) <= 2 * 65536


def test_a_slow_reply_body_cannot_hold_an_attempt_past_its_timeout(db, outbox_row, monkeypatch):
    monkeypatch.setenv("WEBHOOK_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()

    def dribble():
        while True:  # one byte every 0.2 s: no single read ever times out
            time.sleep(0.2)
            yield b"."

    pulled = _reply_endpoint(monkeypatch, 503, dribble())
    started = time.monotonic()

    assert webhooks.deliver_webhooks() == 1

    assert time.monotonic() - started < 3
    assert stored(db).last_error == "HTTP 503"
    assert len(pulled) < 15
    get_settings.cache_clear()
