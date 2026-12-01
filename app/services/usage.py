"""Usage report: current month from Redis, history from rollups.

The current month is named by Redis ``TIME``, the clock the check script uses to pick the
counter it charges, so around midnight UTC on the first of a month the report and the
check script agree on which counter is current, whatever the app host's clock says.

When Redis cannot be reached the report is still served from SQLite, but it says so
(``degraded: true``) instead of passing a stale or missing current month off as the full
picture. Database errors are not caught here: they surface as a 500, like every other
admin route.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

import redis
from redis.exceptions import RedisError
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models import ApiKey, Rollup, WebhookOutbox, utcnow
from app.redis_client import get_pool, redis_month

logger = logging.getLogger("quotaguard.usage")

SOFT_KIND = "quota_soft"


@dataclass(frozen=True)
class LiveUsage:
    """What Redis holds for a key right now."""

    month: str
    used: int | None  # None when Redis has no counter for the month
    soft_flag: bool


def month_from_timestamp(ts: datetime) -> str:
    """Convert a datetime to YYYY-MM format."""
    return ts.strftime("%Y-%m")


def get_current_month() -> str:
    """The current UTC month by this host's clock; the fallback when Redis is unreachable."""
    return month_from_timestamp(utcnow())


def read_live_usage(pool: redis.Redis, key_id: str) -> LiveUsage:
    """Read the month by Redis TIME, then that month's counter and soft flag.

    Raises RedisError; the caller decides what an unreachable Redis means for the report.
    """
    month = redis_month(pool)
    pipe = pool.pipeline(transaction=False)
    pipe.get(f"qg:q:{key_id}:{month}")
    pipe.exists(f"qg:f:{key_id}:{month}")
    used, flagged = pipe.execute()
    return LiveUsage(month=month, used=None if used is None else int(used), soft_flag=bool(flagged))


def _warned_months(db: Session, api_key_id: int) -> set[str]:
    """Months with a soft-warning outbox row: the durable record of a crossed threshold."""
    return set(
        db.scalars(
            select(WebhookOutbox.month).where(
                WebhookOutbox.api_key_id == api_key_id, WebhookOutbox.kind == SOFT_KIND
            )
        )
    )


def _rollup_month(rollup: Rollup, warned: set[str]) -> dict:
    return {
        "month": rollup.month,
        "used": rollup.used,
        "quota": rollup.quota_limit,
        "remaining": rollup.quota_limit - rollup.used,
        "soft_threshold_crossed": rollup.month in warned,
        "source": "rollup",
    }


def get_rollup_history(
    db: Session,
    api_key_id: int,
    months: int = 3,
    before: str | None = None,
    warned: set[str] | None = None,
) -> list[dict]:
    """Rollup history for a key, most recent first, for months earlier than ``before``.

    soft_threshold_crossed comes from the webhook outbox: a row exists exactly when the soft
    threshold was crossed that month (the unique constraint makes it one per key per month).
    """
    query = select(Rollup).where(Rollup.api_key_id == api_key_id)
    if before is not None:
        query = query.where(Rollup.month < before)
    rollups = db.scalars(query.order_by(desc(Rollup.month)).limit(months)).all()
    if warned is None:
        warned = _warned_months(db, api_key_id)
    return [_rollup_month(rollup, warned) for rollup in rollups]


def get_usage_report(db: Session, key_id: str, months: int = 3) -> dict | None:
    """Build the full usage report for a key, or None when the key does not exist.

    ``months`` (1-24) counts the current month, whether it comes from Redis or, when Redis
    lost or cannot serve it, from its rollup row, followed by earlier rollups.
    """
    api_key = db.scalar(select(ApiKey).where(ApiKey.key_id == key_id))
    if api_key is None:
        return None

    report: dict = {
        "key_id": api_key.key_id,
        "name": api_key.name,
        "plan": api_key.plan.slug,
        "degraded": False,
        "months": [],
    }

    try:
        live = read_live_usage(get_pool(), key_id)
    except RedisError as exc:
        logger.warning(
            "usage report served without live data: %s",
            exc.__class__.__name__,
            extra={"key_id": key_id},
        )
        report["degraded"] = True
        live = LiveUsage(month=get_current_month(), used=None, soft_flag=False)

    warned = _warned_months(db, api_key.id)
    if live.used is not None:
        quota = api_key.effective_limits()["monthly_quota"]
        report["months"].append(
            {
                "month": live.month,
                "used": live.used,
                "quota": quota,
                "remaining": quota - live.used,
                # The Redis flag is lost with Redis data; the outbox row is the durable record.
                "soft_threshold_crossed": live.soft_flag or live.month in warned,
                "source": "live",
            }
        )
    else:
        # No live counter (Redis lost it, or cannot be reached): report the persisted value
        # rather than hide the month.
        current = db.scalar(
            select(Rollup).where(Rollup.api_key_id == api_key.id, Rollup.month == live.month)
        )
        if current is not None:
            report["months"].append(_rollup_month(current, warned))

    slots = months - len(report["months"])
    if slots > 0:
        report["months"].extend(get_rollup_history(db, api_key.id, slots, live.month, warned))
    return report
