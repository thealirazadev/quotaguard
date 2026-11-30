"""SQLAlchemy models for configuration and history."""

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

REDIS_DOWN_POLICIES = ("fail_open", "fail_closed")
WEBHOOK_KINDS = ("quota_soft",)

OVERRIDE_TO_PLAN_FIELD = {
    "override_burst_capacity": "burst_capacity",
    "override_burst_refill_per_sec": "burst_refill_per_sec",
    "override_sustained_limit": "sustained_limit",
    "override_sustained_window_seconds": "sustained_window_seconds",
    "override_monthly_quota": "monthly_quota",
}


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_iso_utc(value: datetime) -> str:
    """Render a stored timestamp as ISO-8601 UTC with a Z suffix.

    SQLite returns naive datetimes for DateTime(timezone=True) columns, so a
    missing tzinfo is treated as UTC rather than as local time.
    """
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Base(DeclarativeBase):
    """Common surrogate key and audit columns for every table."""

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )


class Plan(Base):
    __tablename__ = "plans"
    __table_args__ = (
        CheckConstraint(
            "redis_down_policy IN ('fail_open', 'fail_closed')", name="ck_plans_redis_down_policy"
        ),
    )

    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    burst_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    burst_refill_per_sec: Mapped[int] = mapped_column(Integer, nullable=False)
    sustained_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    sustained_window_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    monthly_quota: Mapped[int] = mapped_column(Integer, nullable=False)
    quota_soft_pct: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    webhook_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    redis_down_policy: Mapped[str] = mapped_column(
        String(16), nullable=False, default="fail_open", server_default="fail_open"
    )

    keys: Mapped[list["ApiKey"]] = relationship(back_populates="plan")


class ApiKey(Base):
    __tablename__ = "api_keys"

    key_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("plans.id", name="fk_api_keys_plan_id"), nullable=False, index=True
    )
    override_burst_capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_burst_refill_per_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_sustained_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_sustained_window_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    override_monthly_quota: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    plan: Mapped[Plan] = relationship(back_populates="keys")

    def effective_limits(self) -> dict[str, int]:
        """Override when set, else the plan value; resolved for reports and the key cache."""
        return {
            plan_field: getattr(self, override_field) or getattr(self.plan, plan_field)
            for override_field, plan_field in OVERRIDE_TO_PLAN_FIELD.items()
        }

    def overrides(self) -> dict[str, int]:
        return {
            override_field: getattr(self, override_field)
            for override_field in OVERRIDE_TO_PLAN_FIELD
            if getattr(self, override_field) is not None
        }


class Rollup(Base):
    """One persisted month counter per key. `used` is only ever raised."""

    __tablename__ = "rollups"
    __table_args__ = (UniqueConstraint("api_key_id", "month", name="uq_rollups_api_key_month"),)

    api_key_id: Mapped[int] = mapped_column(
        ForeignKey("api_keys.id", name="fk_rollups_api_key_id"), nullable=False, index=True
    )
    month: Mapped[str] = mapped_column(String(7), nullable=False)
    used: Mapped[int] = mapped_column(Integer, nullable=False)
    quota_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    # True once a rollup has written the Redis marker for this counter (restore.lua). Rows
    # from before markers existed stay False, and their restore falls back to raising the
    # counter to `used`, because a missing marker on them does not prove data loss.
    marker_written: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class WebhookOutbox(Base):
    """The webhook queue. The unique constraint is the at-most-once guarantee."""

    __tablename__ = "webhook_outbox"
    __table_args__ = (
        UniqueConstraint(
            "api_key_id", "month", "kind", name="uq_webhook_outbox_api_key_month_kind"
        ),
        CheckConstraint("kind IN ('quota_soft')", name="ck_webhook_outbox_kind"),
    )

    api_key_id: Mapped[int] = mapped_column(
        ForeignKey("api_keys.id", name="fk_webhook_outbox_api_key_id"), nullable=False, index=True
    )
    month: Mapped[str] = mapped_column(String(7), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
