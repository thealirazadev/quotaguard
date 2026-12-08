"""The hot path. Async and Redis-only: a cache miss resolves the key in a threadpool.

Unknown and revoked keys are answered in-band with allowed=false, because the
gateway needs a decision on every call rather than an error branch.
"""

import logging

from fastapi import APIRouter, Depends
from redis.exceptions import RedisError

from app.deps import require_service_token
from app.schemas.check import CheckOut, CheckRequest
from app.services import checker, keycache, webhooks

logger = logging.getLogger("quotaguard.check")

COST_EXCEEDS_LIMIT = "cost_exceeds_limit"

router = APIRouter(prefix="/v1", tags=["check"], dependencies=[Depends(require_service_token)])


def _refused(reason: str) -> CheckOut:
    """Unknown key, revoked key, or impossible cost: no Redis is touched, no layers."""
    return CheckOut(allowed=False, reason=reason)


@router.post("/check")
async def check(payload: CheckRequest) -> dict:
    key = await keycache.resolve(payload.api_key)
    if key is None:
        logger.info(
            "check refused",
            extra={"event": "check.unknown_key", "resource": payload.resource},
        )
        return {"data": _refused("unknown_key")}
    if key.revoked:
        logger.info(
            "check refused",
            extra={
                "event": "check.denied",
                "key_id": key.key_id,
                "resource": payload.resource,
                "deny_layer": "revoked_key",
            },
        )
        return {"data": _refused("revoked_key")}
    if checker.cost_never_fits(key, payload.cost):
        # Permanent for this key's limits, so there is no Retry-After to give.
        logger.info(
            "check refused",
            extra={
                "event": "check.denied",
                "key_id": key.key_id,
                "resource": payload.resource,
                "deny_layer": COST_EXCEEDS_LIMIT,
            },
        )
        return {"data": _refused(COST_EXCEEDS_LIMIT)}

    try:
        result = await checker.run_check(key, payload.resource, payload.cost)
    except RedisError as exc:
        # Connect, timeout, script error, or a NOSCRIPT reload that failed: answer per the
        # plan's policy instead of a 500 (docs/api-contracts.md, Redis down).
        fail_open = key.redis_down_policy == "fail_open"
        logger.warning(
            "redis unavailable on the check path",
            extra={
                "event": "check.redis_down",
                "key_id": key.key_id,
                "policy": key.redis_down_policy,
                "error_class": exc.__class__.__name__,
            },
        )
        return {
            "data": CheckOut(
                allowed=fail_open,
                reason=None if fail_open else "redis_unavailable",
                degraded=True,
            )
        }
    if result.soft_crossed:
        logger.info(
            "quota soft threshold crossed",
            extra={
                "event": "quota.soft_crossed",
                "key_id": key.key_id,
                "month": result.month,
            },
        )
        # Fire and forget: the SQLite insert runs in the threadpool while the decision goes out.
        # A lost insert is re-queued by the rollup's reconcile from the Redis flag.
        webhooks.enqueue_soft_warning_later(key, result.month, result.quota_used)
    if not result.allowed:
        logger.info(
            "check denied",
            extra={
                "event": "check.denied",
                "key_id": key.key_id,
                "resource": payload.resource,
                "deny_layer": result.deny_layer,
            },
        )
    else:
        logger.debug(
            "check allowed",
            extra={"key_id": key.key_id, "resource": payload.resource},
        )
    return {"data": checker.to_out(key, result)}
