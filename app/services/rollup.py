"""Monthly quota rollup: persist Redis counters to SQLite and restore what Redis lost.

One run, under the advisory lock:

1. Name the current month from Redis TIME, the clock the check script uses.
2. Collect the counters to sync: every ``qg:q:*`` key Redis still has, plus the
   current-month rollups whose counter may have been lost with it.
3. Load their keys and rollups from SQLite in bulk (no per-counter queries).
4. Run ``restore.lua`` once per counter, pipelined per batch: it reads the counter,
   adds back any persisted usage Redis lost, and moves the counter's marker.
5. Upsert the values read (only ever raising ``rollups.used``), then reconcile soft
   threshold flags that have no outbox row.

Only the current month is restored. Earlier months are still persisted, but the check
script never reads them again, so writing them back into Redis would buy nothing.
"""

import logging
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TypeVar

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from app.db import SessionLocal
from app.models import ApiKey, Rollup, WebhookOutbox
from app.redis_client import get_pool, redis_month
from app.services import lease, webhooks

logger = logging.getLogger("quotaguard.rollup")

LOCK_KEY = "qg:lock:rollup"
LUA_DIR = Path(__file__).resolve().parent.parent / "lua"

LOCK_TIMEOUT_MS = 120_000  # 120 seconds
QUOTA_PATTERN = "qg:q:*"
FLAG_PATTERN = "qg:f:*"
SCAN_COUNT = 500
# Counters synced per pipeline round trip, and ids per SQL IN clause (SQLite caps bound
# parameters at 999 on older builds).
BATCH_SIZE = 500
# Month keys outlive their month by 45 days so late rollups still read live data.
MONTH_KEY_GRACE_SECONDS = 45 * 86400

T = TypeVar("T")


@cache
def _lua(name: str) -> str:
    return (LUA_DIR / f"{name}.lua").read_text(encoding="utf-8")


class LockNotAcquired(Exception):
    """Raised when the advisory lock cannot be acquired."""


@dataclass(frozen=True)
class CounterSync:
    """One month counter to read, persist, and possibly restore."""

    api_key: ApiKey
    month: str
    rollup: Rollup | None
    restore: bool

    def quota_limit(self) -> int:
        return self.api_key.effective_limits()["monthly_quota"]

    def soft_threshold(self) -> int:
        pct = self.api_key.plan.quota_soft_pct
        return self.quota_limit() * pct // 100 if pct > 0 else 0

    def script_args(self) -> tuple[list[str], list[int | str]]:
        key_id = self.api_key.key_id
        floor = self.rollup.used if (self.restore and self.rollup is not None) else 0
        legacy = self.rollup is not None and not self.rollup.marker_written
        keys = [quota_key(key_id, self.month), marker_key(key_id, self.month)]
        keys.append(flag_key(key_id, self.month))
        year, month_number = int(self.month[:4]), int(self.month[5:7])
        expire_at = month_end_seconds(year, month_number) + MONTH_KEY_GRACE_SECONDS
        return keys, [floor, expire_at, self.soft_threshold(), 1 if legacy else 0]


def quota_key(key_id: str, month: str) -> str:
    return f"qg:q:{key_id}:{month}"


def marker_key(key_id: str, month: str) -> str:
    return f"qg:r:{key_id}:{month}"


def flag_key(key_id: str, month: str) -> str:
    return f"qg:f:{key_id}:{month}"


def _chunks(items: Iterable[T], size: int) -> Iterator[list[T]]:
    chunk: list[T] = []
    for item in items:
        chunk.append(item)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def acquire_lock(pool: Redis) -> str:
    """Acquire the advisory lock, returning the token. Raises LockNotAcquired on failure."""
    token = str(uuid.uuid4())
    try:
        result = pool.execute_command("SET", LOCK_KEY, token, "NX", "PX", LOCK_TIMEOUT_MS)
        if result:
            # Renewed until release, so a run longer than the TTL keeps the lock.
            lease.keep_alive(pool, LOCK_KEY, token, LOCK_TIMEOUT_MS)
            return token
        raise LockNotAcquired("Another rollup holds the lock")
    except RedisError as exc:
        raise LockNotAcquired(f"Redis error: {exc.__class__.__name__}") from exc


def release_lock(pool: Redis, token: str) -> None:
    """Release the lock only if this run still holds it (compare-and-delete in unlock.lua)."""
    lease.stop_keeping_alive(LOCK_KEY, token)
    try:
        pool.eval(_lua("unlock"), 1, LOCK_KEY, token)
    except RedisError as exc:
        logger.warning("failed to release rollup lock: %s", exc.__class__.__name__)


def _scan(pool: Redis, pattern: str) -> list[str]:
    keys: list[str] = []
    for key in pool.scan_iter(match=pattern, count=SCAN_COUNT):
        keys.append(key.decode() if isinstance(key, bytes) else key)
    return keys


def scan_quota_keys(pool: Redis) -> list[str]:
    """Names of every month counter Redis currently holds."""
    return _scan(pool, QUOTA_PATTERN)


def scan_flag_keys(pool: Redis) -> list[str]:
    """Names of every soft threshold flag Redis currently holds."""
    return _scan(pool, FLAG_PATTERN)


def _parse(key: str, kind: str) -> tuple[str, str] | None:
    parts = key.split(":")
    if len(parts) == 4 and parts[0] == "qg" and parts[1] == kind:
        return (parts[2], parts[3])
    return None


def parse_quota_key(key: str) -> tuple[str, str] | None:
    """Parse qg:q:k_abc123:2026-07 -> (key_id, month). Returns None on parse failure."""
    return _parse(key, "q")


def parse_flag_key(key: str) -> tuple[str, str] | None:
    """Parse qg:f:k_abc123:2026-07 -> (key_id, month). Returns None on parse failure."""
    return _parse(key, "f")


def month_end_seconds(year: int, month: int) -> int:
    """Epoch seconds of the first instant of the next month (month-end in UTC)."""
    if month == 12:
        next_month_date = datetime(year + 1, 1, 1, tzinfo=UTC)
    else:
        next_month_date = datetime(year, month + 1, 1, tzinfo=UTC)
    return int(next_month_date.timestamp())


def collect(db: Session, counter_names: Iterable[str], current_month: str) -> list[CounterSync]:
    """Join Redis counters with current-month rollups, loading SQLite state in bulk."""
    wanted: set[tuple[str, str]] = set()
    for name in counter_names:
        parsed = parse_quota_key(name)
        if parsed is not None:
            wanted.add(parsed)

    # A current-month counter Redis lost entirely has no key left to scan; its rollup row
    # is the only trace of it.
    lost_candidates = db.execute(
        select(ApiKey.key_id)
        .join(Rollup, Rollup.api_key_id == ApiKey.id)
        .where(Rollup.month == current_month)
    ).scalars()
    wanted.update((key_id, current_month) for key_id in lost_candidates)

    keys_by_id: dict[str, ApiKey] = {}
    for chunk in _chunks(sorted({key_id for key_id, _ in wanted}), BATCH_SIZE):
        statement = select(ApiKey).options(joinedload(ApiKey.plan)).where(ApiKey.key_id.in_(chunk))
        for api_key in db.scalars(statement):
            keys_by_id[api_key.key_id] = api_key

    # Only the months being synced: a key's older rollups are history no run reads, and
    # loading them made every tick cost more with each month the service ran.
    months = sorted({month for _, month in wanted})
    rollups: dict[tuple[int, str], Rollup] = {}
    for chunk in _chunks(sorted(key.id for key in keys_by_id.values()), BATCH_SIZE):
        statement = select(Rollup).where(Rollup.api_key_id.in_(chunk), Rollup.month.in_(months))
        for row in db.scalars(statement):
            rollups[(row.api_key_id, row.month)] = row

    syncs = []
    for key_id, month in sorted(wanted):
        api_key = keys_by_id.get(key_id)
        if api_key is None:
            continue  # a counter for a key SQLite no longer knows
        syncs.append(
            CounterSync(
                api_key=api_key,
                month=month,
                rollup=rollups.get((api_key.id, month)),
                restore=month == current_month,
            )
        )
    return syncs


def sync_batch(pool: Redis, syncs: list[CounterSync]) -> list[tuple[int, int]]:
    """Run restore.lua for every counter in one pipelined round trip."""
    script = pool.register_script(_lua("restore"))
    pipe = pool.pipeline(transaction=False)
    for sync in syncs:
        keys, args = sync.script_args()
        script(keys=keys, args=args, client=pipe)
    return [(int(current), int(restored)) for current, restored in pipe.execute()]


def apply_sync(db: Session, sync: CounterSync, used: int) -> bool:
    """Monotonic upsert of one counter. Returns True when a row was written or raised."""
    quota_limit = sync.quota_limit()
    row = sync.rollup
    if row is None:
        if used <= 0:
            return False
        db.add(
            Rollup(
                api_key_id=sync.api_key.id,
                month=sync.month,
                used=used,
                quota_limit=quota_limit,
                marker_written=True,
            )
        )
        return True
    row.marker_written = True
    if used > row.used:
        row.used = used
        row.quota_limit = quota_limit
        return True
    return False


def reconcile_soft_webhooks(db: Session, pool: Redis) -> int:
    """Reconcile missed soft threshold webhooks.

    Scan qg:f:* flags. For each flag that exists but has no corresponding outbox row,
    read the quota counter and insert a missed webhook row. Returns count of rows inserted.
    """
    reconciled = 0
    try:
        flagged = [parsed for name in scan_flag_keys(pool) if (parsed := parse_flag_key(name))]
        if not flagged:
            return 0
        key_ids = sorted({key_id for key_id, _ in flagged})
        keys_by_id: dict[str, ApiKey] = {}
        for chunk in _chunks(key_ids, BATCH_SIZE):
            statement = (
                select(ApiKey).options(joinedload(ApiKey.plan)).where(ApiKey.key_id.in_(chunk))
            )
            for api_key in db.scalars(statement):
                keys_by_id[api_key.key_id] = api_key

        flagged_months = sorted({month for _, month in flagged})
        enqueued: set[tuple[int, str]] = set()
        for chunk in _chunks(sorted(key.id for key in keys_by_id.values()), BATCH_SIZE):
            rows = db.execute(
                select(WebhookOutbox.api_key_id, WebhookOutbox.month).where(
                    WebhookOutbox.api_key_id.in_(chunk),
                    WebhookOutbox.kind == webhooks.KIND,
                    WebhookOutbox.month.in_(flagged_months),
                )
            )
            enqueued.update((api_key_id, month) for api_key_id, month in rows)

        for key_id, month in flagged:
            api_key = keys_by_id.get(key_id)
            if api_key is None or (api_key.id, month) in enqueued:
                continue

            try:
                raw_used = pool.get(quota_key(key_id, month))
                used = int(raw_used) if raw_used else 0
            except RedisError as exc:
                logger.warning(
                    "failed to read quota for reconciliation: %s", exc.__class__.__name__
                )
                continue

            payload = webhooks.build_payload(
                key_id=api_key.key_id,
                key_name=api_key.name,
                plan_slug=api_key.plan.slug,
                month=month,
                used=used,
                quota=api_key.effective_limits()["monthly_quota"],
                threshold_pct=api_key.plan.quota_soft_pct,
            )
            # The unique constraint settles a race with the check path's own enqueue.
            if webhooks.enqueue(db, api_key.id, month, payload):
                reconciled += 1

    except (RedisError, SQLAlchemyError) as exc:
        db.rollback()
        logger.exception("reconcile soft webhooks error: %s", exc.__class__.__name__)

    return reconciled


def run() -> dict[str, int]:
    """Run the rollup job under the advisory lock. Returns stats.

    Raises LockNotAcquired when another run holds the lock, and lets Redis and database
    errors through (after rolling back and releasing the lock) so a failed run is never
    reported as a completed one.
    """
    pool = get_pool()
    db = SessionLocal()
    lock_token = None
    stats = {"scanned": 0, "upserted": 0, "restored": 0, "reconciled": 0}

    try:
        lock_token = acquire_lock(pool)
        current_month = redis_month(pool)
        counter_names = scan_quota_keys(pool)
        stats["scanned"] = len(counter_names)

        for batch in _chunks(collect(db, counter_names, current_month), BATCH_SIZE):
            results = sync_batch(pool, batch)
            for sync, (used, restored) in zip(batch, results, strict=True):
                if restored:
                    stats["restored"] += 1
                    logger.warning(
                        "quota counter restored",
                        extra={
                            "event": "rollup.restored",
                            "key_id": sync.api_key.key_id,
                            "month": sync.month,
                            "restored": restored,
                        },
                    )
                if apply_sync(db, sync, used):
                    stats["upserted"] += 1
            # Committed per batch: the markers for this batch are already in Redis, and
            # a row left unmarked only falls back to the pre-marker restore rule.
            db.commit()

        stats["reconciled"] = reconcile_soft_webhooks(db, pool)

    except SQLAlchemyError as exc:
        db.rollback()
        logger.exception("rollup upsert error: %s", exc.__class__.__name__)
        # Re-raised so the caller sees a failed run: returning the partial stats made
        # `quotaguard rollup run` print "rollup complete" and exit 0 after a failed write.
        raise
    finally:
        if lock_token:
            release_lock(pool, lock_token)
        db.close()

    return stats
