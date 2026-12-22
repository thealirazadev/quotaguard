"""The soft-threshold webhook outbox.

The check path enqueues a row when the script reports the crossing; the unique
constraint on (api_key_id, month, kind) is what makes the warning at-most-once
per key per month, so an enqueue that loses the race is a no-op, not an error.
An enqueue failure is logged and swallowed: a warning is never worth failing an
admission decision for. The check path does not wait for the insert either: it
starts it in the background and answers; a warning lost there is re-queued by
the rollup's reconcile from the Redis threshold flag.
"""

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta

import httpx
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.db import SessionLocal
from app.models import ApiKey, Plan, WebhookOutbox, to_iso_utc, utcnow
from app.services import signing
from app.services.keycache import ResolvedKey

logger = logging.getLogger("quotaguard.webhooks")

EVENT = "quota.soft_threshold"
KIND = "quota_soft"
USER_AGENT = "quotaguard/1.0"
SIGNATURE_HEADER = "X-QuotaGuard-Signature"
DELIVERY_HEADER = "X-QuotaGuard-Delivery"
ATTEMPT_HEADER = "X-QuotaGuard-Attempt"

BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 3600
# Doubling stops here; WEBHOOK_MAX_ATTEMPTS caps at 50 and 2^17 already exceeds the cap.
MAX_DOUBLINGS = 17
# Rows handled per delivery pass, so one pass cannot run unbounded.
BATCH_SIZE = 50
# Only the status of a reply matters. Up to this much of its body is read so the connection can
# be reused; past it, or past the attempt's timeout, the rest is dropped unread.
MAX_REPLY_BYTES = 64 * 1024


def build_payload(
    key_id: str,
    key_name: str,
    plan_slug: str,
    month: str,
    used: int,
    quota: int,
    threshold_pct: int,
) -> str:
    """The exact JSON body that will be POSTed, frozen at enqueue time."""
    return json.dumps(
        {
            "event": EVENT,
            "key_id": key_id,
            "key_name": key_name,
            "plan": plan_slug,
            "month": month,
            "used": used,
            "quota": quota,
            "threshold_pct": threshold_pct,
            "sent_at": to_iso_utc(utcnow()),
        }
    )


def enqueue(db: Session, api_key_id: int, month: str, payload: str) -> bool:
    """Insert one outbox row. False means the row already existed."""
    db.add(
        WebhookOutbox(
            api_key_id=api_key_id,
            month=month,
            kind=KIND,
            payload=payload,
            next_attempt_at=utcnow(),
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return True


def enqueue_soft_warning(key: ResolvedKey, month: str, used: int) -> bool:
    """Called off the check path; every failure here is logged, never raised."""
    session = SessionLocal()
    try:
        api_key_id = session.scalar(select(ApiKey.id).where(ApiKey.key_id == key.key_id))
        if api_key_id is None:
            return False
        payload = build_payload(
            key_id=key.key_id,
            key_name=key.name,
            plan_slug=key.plan_slug,
            month=month,
            used=used,
            quota=key.monthly_quota,
            threshold_pct=key.quota_soft_pct,
        )
        return enqueue(session, api_key_id, month, payload)
    except SQLAlchemyError as exc:
        session.rollback()
        logger.exception(
            "soft threshold warning could not be enqueued: %s",
            exc.__class__.__name__,
            extra={"key_id": key.key_id, "month": month},
        )
        return False
    finally:
        session.close()


# Soft-warning inserts running in the background: held so a task is not garbage collected
# mid-flight, and so shutdown can give them a moment to finish.
_pending: set[asyncio.Task[bool]] = set()


def enqueue_soft_warning_later(key: ResolvedKey, month: str, used: int) -> None:
    """Start the soft-warning insert in the threadpool and return without waiting for it."""
    task = asyncio.get_running_loop().create_task(
        run_in_threadpool(enqueue_soft_warning, key, month, used)
    )
    _pending.add(task)
    task.add_done_callback(_background_done)


def _background_done(task: asyncio.Task[bool]) -> None:
    _pending.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # enqueue_soft_warning logs database errors itself; anything else lands here instead of
        # an unretrieved-exception warning. The reconcile re-queues the warning.
        logger.error(
            "soft threshold warning could not be enqueued: %s",
            exc.__class__.__name__,
            exc_info=exc,
        )


async def wait_for_pending(timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for background inserts; True when none is left running."""
    if not _pending:
        return True
    _, running = await asyncio.wait(set(_pending), timeout=timeout)
    return not running


def compute_next_attempt(attempt_num: int) -> datetime:
    """Backoff schedule: min(30 * 2^(n-1), 3600) seconds with 0.8-1.2 jitter."""
    exponent = min(attempt_num - 1, MAX_DOUBLINGS)
    base_seconds = min(BASE_BACKOFF_SECONDS * (2**exponent), MAX_BACKOFF_SECONDS)
    jitter = random.uniform(0.8, 1.2)
    delay_seconds = base_seconds * jitter
    return utcnow() + timedelta(seconds=delay_seconds)


def sign_payload(payload: str) -> str:
    """The body-only signature when a secret is set; kept for the original contract."""
    secret = get_settings().qg_webhook_secret
    return signing.body_signature(secret, payload.encode()) if secret else ""


def delivery_id(key_id: str, month: str) -> str:
    """Stable across retries and reconciliation: one soft warning per key per month."""
    return f"{KIND}:{key_id}:{month}"


def deliver_one(
    db: Session,
    row: WebhookOutbox,
    url: str,
    key_id: str,
    client: httpx.Client | None = None,
) -> bool:
    """POST the webhook and update the row. Returns True on success (2xx), False on failure.

    Delivery is at least once: a crash after the receiver answered 2xx but before the row
    is marked sends the same body again, so every attempt carries a delivery id that stays
    the same across retries for the receiver to deduplicate on.
    """
    settings = get_settings()
    headers = {
        "User-Agent": USER_AGENT,
        "X-QuotaGuard-Event": EVENT,
        DELIVERY_HEADER: delivery_id(key_id, row.month),
        ATTEMPT_HEADER: str(row.attempts + 1),
    }
    # Signed per attempt, so every retry carries its own fresh timestamp.
    headers.update(signing.signature_headers(settings.qg_webhook_secret, row.payload.encode()))

    try:
        if client is None:
            with httpx.Client() as own_client:
                status = _post(
                    own_client, url, row.payload, headers, settings.webhook_timeout_seconds
                )
        else:
            status = _post(client, url, row.payload, headers, settings.webhook_timeout_seconds)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        _record_failure(db, row, key_id, exc.__class__.__name__)
        return False
    except Exception as exc:
        # A bug or an unexpected library error must cost this row an attempt, not stall
        # the queue: an exception escaping here used to leave the row due and first in
        # line, so every later pass died on it and no other webhook was ever sent.
        logger.exception(
            "webhook delivery raised: %s",
            exc.__class__.__name__,
            extra={"key_id": key_id, "month": row.month},
        )
        _record_failure(db, row, key_id, exc.__class__.__name__)
        return False

    if 200 <= status < 300:
        row.delivered_at = utcnow()
        row.last_error = None
        db.commit()
        logger.info(
            "webhook delivered",
            extra={"key_id": key_id, "month": row.month, "status": status},
        )
        return True
    _record_failure(db, row, key_id, f"HTTP {status}")
    return False


def _post(
    client: httpx.Client, url: str, payload: str, headers: dict[str, str], timeout: float
) -> int:
    """POST one attempt and return the reply's status code.

    The reply body is never needed, and reading it whole let one receiver stall every
    delivery behind it (the timeout applies per read, so a body sent a byte at a time never
    trips it) or fill memory with an endless body. At most MAX_REPLY_BYTES are read, within
    the attempt's timeout.
    """
    deadline = time.monotonic() + timeout
    # Redirects are never followed: a 3xx counts as a failed attempt, so the signed body
    # only ever reaches the URL the operator configured.
    with client.stream(
        "POST", url, content=payload, headers=headers, timeout=timeout, follow_redirects=False
    ) as resp:
        read = 0
        # Raw bytes, so a compressed reply is never inflated; a body the transport already
        # holds in memory (an in-process transport) has nothing left to read.
        for chunk in () if resp.is_stream_consumed else resp.iter_raw():
            read += len(chunk)
            if read > MAX_REPLY_BYTES or time.monotonic() > deadline:
                break
        return resp.status_code


def _record_failure(db: Session, row: WebhookOutbox, key_id: str, error: str) -> None:
    """Schedule the next attempt, or park the row and log webhook.exhausted exactly once."""
    row.attempts += 1
    row.last_error = error[:512]
    row.next_attempt_at = compute_next_attempt(row.attempts)
    db.commit()
    if row.attempts >= get_settings().webhook_max_attempts:
        logger.error(
            "webhook.exhausted",
            extra={
                "key_id": key_id,
                "month": row.month,
                "attempts": row.attempts,
                "last_error": row.last_error,
            },
        )


def deliver_webhooks() -> int:
    """Process due outbox rows and deliver them. Returns count of rows processed."""
    settings = get_settings()
    session = SessionLocal()
    processed = 0

    try:
        now = utcnow()
        # Rows whose plan has no webhook_url stay in the outbox (the usage report reads the
        # soft flag from them) but can never be sent and never move their next attempt, so
        # they are filtered out here; left in, they would fill every batch and starve the
        # deliverable rows behind them.
        due = session.execute(
            select(WebhookOutbox, ApiKey.key_id, Plan.webhook_url)
            .join(ApiKey, ApiKey.id == WebhookOutbox.api_key_id)
            .join(Plan, Plan.id == ApiKey.plan_id)
            .where(
                and_(
                    WebhookOutbox.delivered_at.is_(None),
                    WebhookOutbox.next_attempt_at <= now,
                    WebhookOutbox.attempts < settings.webhook_max_attempts,
                    Plan.webhook_url.is_not(None),
                )
            )
            .order_by(WebhookOutbox.next_attempt_at, WebhookOutbox.id)
            .limit(BATCH_SIZE)
        ).all()
        if not due:
            return 0

        # One client per pass, so rows bound for the same receiver reuse its connection.
        with httpx.Client() as client:
            for row, key_id, url in due:
                deliver_one(session, row, url, key_id, client)
                processed += 1

    except SQLAlchemyError as exc:
        session.rollback()
        logger.exception("webhook delivery loop error: %s", exc.__class__.__name__)
    finally:
        session.close()

    return processed
