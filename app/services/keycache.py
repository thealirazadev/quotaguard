"""TTL cache mapping sha256(api_key) to the resolved key, limits, and plan policy.

The check path must not touch SQLite per request, so a hit answers from process
memory and a miss resolves in a threadpool (the check route is async), with
concurrent misses on the same secret sharing one lookup. Admin mutations
invalidate the whole cache in-process; anything else is bounded by
KEY_CACHE_TTL_SECONDS.
"""

import asyncio
import functools
import logging
from dataclasses import dataclass
from time import monotonic

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.db import SessionLocal
from app.errors import InternalError
from app.models import ApiKey
from app.services import keys as keys_service

logger = logging.getLogger("quotaguard.keycache")

# The check route hashes whatever secret it is handed, so cached misses are sized by an
# unauthenticated caller. They live in their own map, and past this many entries only
# that map is dropped: a flood of bogus secrets can no longer evict the real keys and
# push every live caller back onto SQLite. Real keys are bounded by the keys an admin
# issued; the same cap applies to them as a backstop.
MAX_CACHE_ENTRIES = 10_000


@dataclass(frozen=True)
class ResolvedKey:
    """Everything the check path needs about a key, with overrides already applied."""

    key_id: str
    name: str
    plan_slug: str
    revoked: bool
    burst_capacity: int
    burst_refill_per_sec: int
    sustained_limit: int
    sustained_window_seconds: int
    monthly_quota: int
    quota_soft_pct: int
    redis_down_policy: str


# digest -> (expires_at monotonic, resolved key)
_cache: dict[str, tuple[float, ResolvedKey]] = {}
# digest -> expires_at monotonic, for secrets that match no key
_misses: dict[str, float] = {}
# (digest, generation) -> the lookup in flight for that digest. Concurrent misses on one
# secret share it, so a hot key whose entry just expired costs one SQLite query rather
# than one threadpool slot per waiting request.
_inflight: dict[tuple[str, int], asyncio.Task[ResolvedKey | None]] = {}
# Bumped by every invalidation. A lookup that was already in flight read the row
# before the mutation committed, so it must not write that snapshot back into the
# cleared cache: it would resurrect the pre-mutation key for a whole TTL. For the same
# reason a request arriving after an invalidation never joins a lookup started before it.
_generation = 0


def invalidate() -> None:
    """Called by every plan and key mutation; the cache is small enough to drop whole."""
    global _generation
    _generation += 1
    _cache.clear()
    _misses.clear()


def _load(digest: str) -> ResolvedKey | None:
    session = SessionLocal()
    try:
        key = session.scalar(
            select(ApiKey).options(joinedload(ApiKey.plan)).where(ApiKey.key_hash == digest)
        )
        if key is None:
            return None
        limits = key.effective_limits()
        return ResolvedKey(
            key_id=key.key_id,
            name=key.name,
            plan_slug=key.plan.slug,
            revoked=key.revoked_at is not None,
            quota_soft_pct=key.plan.quota_soft_pct,
            redis_down_policy=key.plan.redis_down_policy,
            **limits,
        )
    except SQLAlchemyError as exc:
        logger.exception("key lookup failed: %s", exc.__class__.__name__)
        raise InternalError("The key could not be looked up.") from exc
    finally:
        session.close()


def _store(digest: str, resolved: ResolvedKey | None, expires_at: float) -> None:
    if resolved is None:
        if len(_misses) >= MAX_CACHE_ENTRIES:
            logger.warning("key cache miss entries reached %s, dropped", MAX_CACHE_ENTRIES)
            _misses.clear()
        _misses[digest] = expires_at
        return
    if len(_cache) >= MAX_CACHE_ENTRIES:
        logger.warning("key cache reached %s entries, dropped", MAX_CACHE_ENTRIES)
        _cache.clear()
    _cache[digest] = (expires_at, resolved)


async def _lookup(digest: str, generation: int) -> ResolvedKey | None:
    started = monotonic()
    resolved = await run_in_threadpool(_load, digest)
    ttl = get_settings().key_cache_ttl_seconds
    if ttl > 0 and generation == _generation:
        # Misses are cached too, so a flood of bogus keys cannot turn into a SQLite
        # query per request; a real secret is random enough never to collide with one.
        _store(digest, resolved, started + ttl)
    return resolved


def _finished(flight: tuple[str, int], task: asyncio.Task[ResolvedKey | None]) -> None:
    _inflight.pop(flight, None)
    if not task.cancelled():
        # Every waiter may have been cancelled; mark the error as seen so it is not
        # reported again as an unretrieved task exception.
        task.exception()


async def resolve(api_key: str) -> ResolvedKey | None:
    """Resolve a plaintext secret. None means no key with that hash exists."""
    # Imported as a module, not a symbol: keys.py invalidates this cache, and the
    # attribute lookup happens at call time so the two modules can import each other.
    digest = keys_service.hash_secret(api_key)
    now = monotonic()
    entry = _cache.get(digest)
    if entry is not None and entry[0] > now:
        return entry[1]
    missed_until = _misses.get(digest)
    if missed_until is not None and missed_until > now:
        return None

    flight = (digest, _generation)
    task = _inflight.get(flight)
    if task is None:
        task = asyncio.ensure_future(_lookup(*flight))
        _inflight[flight] = task
        task.add_done_callback(functools.partial(_finished, flight))
    # Shielded: a waiter whose request is cancelled must not cancel the lookup the
    # other waiters are sharing.
    return await asyncio.shield(task)
