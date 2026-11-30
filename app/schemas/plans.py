"""Plan request and response models. The numeric bounds are load-bearing.

They keep every intermediate in the Lua admission arithmetic well below 2^53
(see docs/architecture.md), so they are enforced on every write.
"""

from datetime import datetime
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models import to_iso_utc

SLUG_PATTERN = r"^[a-z0-9-]{1,64}$"

BurstCapacity = Annotated[int, Field(ge=1, le=1_000_000)]
BurstRefillPerSec = Annotated[int, Field(ge=1, le=100_000)]
SustainedLimit = Annotated[int, Field(ge=1, le=1_000_000)]
SustainedWindowSeconds = Annotated[int, Field(ge=1, le=86_400)]
MonthlyQuota = Annotated[int, Field(ge=1, le=1_000_000_000_000)]
QuotaSoftPct = Annotated[int, Field(ge=0, le=100)]
WebhookUrl = Annotated[str, Field(min_length=1, max_length=2048)]
RedisDownPolicy = Literal["fail_open", "fail_closed"]


def _validate_webhook_url(value: str | None) -> str | None:
    """Parse the URL the way the delivery client will, so a bad one fails at write time.

    A prefix check let through values such as ``http://[::1`` that only failed when the
    first webhook was sent, long after the admin call that stored them succeeded.
    """
    if value is None:
        return None
    if value != value.strip() or any(ord(char) < 0x21 or ord(char) == 0x7F for char in value):
        raise ValueError("must be an http or https URL without spaces or control characters")
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError, TypeError) as exc:
        raise ValueError("must be a valid http or https URL") from exc
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError("must be an http or https URL with a host")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("must use a port between 1 and 65535")
    return value


class PlanCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(pattern=SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=128)
    burst_capacity: BurstCapacity
    burst_refill_per_sec: BurstRefillPerSec
    sustained_limit: SustainedLimit
    sustained_window_seconds: SustainedWindowSeconds
    monthly_quota: MonthlyQuota
    quota_soft_pct: QuotaSoftPct = 0
    webhook_url: WebhookUrl | None = None
    redis_down_policy: RedisDownPolicy = "fail_open"

    _check_webhook_url = field_validator("webhook_url")(_validate_webhook_url)


class PlanUpdateRequest(BaseModel):
    """Any subset of the mutable fields; slug is immutable."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    burst_capacity: BurstCapacity | None = None
    burst_refill_per_sec: BurstRefillPerSec | None = None
    sustained_limit: SustainedLimit | None = None
    sustained_window_seconds: SustainedWindowSeconds | None = None
    monthly_quota: MonthlyQuota | None = None
    quota_soft_pct: QuotaSoftPct | None = None
    webhook_url: WebhookUrl | None = None
    redis_down_policy: RedisDownPolicy | None = None

    _check_webhook_url = field_validator("webhook_url")(_validate_webhook_url)


class PlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    slug: str
    name: str
    burst_capacity: int
    burst_refill_per_sec: int
    sustained_limit: int
    sustained_window_seconds: int
    monthly_quota: int
    quota_soft_pct: int
    webhook_url: str | None
    redis_down_policy: str
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _serialize_timestamps(self, value: datetime) -> str:
        return to_iso_utc(value)


class PlanDetailOut(PlanOut):
    keys_count: int


class PlanListOut(BaseModel):
    plans: list[PlanOut]
    total: int
