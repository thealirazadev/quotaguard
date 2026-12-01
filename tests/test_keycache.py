"""Key cache: resolution, effective limits, TTL, and invalidation on admin writes."""

import asyncio
import time

import pytest

from app.db import SessionLocal
from app.errors import InternalError
from app.services import keycache
from app.services import keys as keys_service


@pytest.fixture(autouse=True)
def _empty_cache():
    keycache.invalidate()
    yield
    keycache.invalidate()


@pytest.fixture
def counted_loads(monkeypatch):
    """Count real SQLite lookups so cache hits are observable."""
    calls = []
    original = keycache._load

    def _counting(digest):
        calls.append(digest)
        return original(digest)

    monkeypatch.setattr(keycache, "_load", _counting)
    return calls


async def test_unknown_key_resolves_to_none(client):
    assert await keycache.resolve("qk_nothing") is None


async def test_resolve_returns_plan_limits_and_policy(client, make_plan, make_key):
    await make_plan(redis_down_policy="fail_closed")
    issued = await make_key()

    key = await keycache.resolve(issued["api_key"])

    assert key is not None
    assert key.key_id == issued["key_id"]
    assert key.plan_slug == "pro"
    assert key.revoked is False
    assert key.burst_capacity == 100
    assert key.burst_refill_per_sec == 50
    assert key.sustained_limit == 5000
    assert key.sustained_window_seconds == 3600
    assert key.monthly_quota == 500000
    assert key.quota_soft_pct == 80
    assert key.redis_down_policy == "fail_closed"


async def test_overrides_win_over_plan_values(client, make_plan, make_key):
    await make_plan()
    issued = await make_key()
    await client.patch(
        f"/admin/keys/{issued['key_id']}",
        json={"override_sustained_limit": 10000},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    key = await keycache.resolve(issued["api_key"])

    assert key.sustained_limit == 10000
    assert key.monthly_quota == 500000


async def test_a_second_resolve_is_served_from_memory(client, make_plan, make_key, counted_loads):
    await make_plan()
    issued = await make_key()

    first = await keycache.resolve(issued["api_key"])
    second = await keycache.resolve(issued["api_key"])

    assert first == second
    assert len(counted_loads) == 1


async def test_unknown_keys_are_cached_too(client, counted_loads):
    assert await keycache.resolve("qk_bogus") is None
    assert await keycache.resolve("qk_bogus") is None
    assert len(counted_loads) == 1


async def test_the_cache_is_bounded_against_a_flood_of_unknown_keys(client, monkeypatch):
    """POST /v1/check takes unvalidated secrets, so cached misses are attacker-sized.

    Without a bound, one entry per distinct secret is retained until an admin
    mutation happens to clear the cache, which is unbounded process memory
    driven by an unauthenticated route.
    """
    monkeypatch.setattr(keycache, "_load", lambda digest: None)

    flood = 20_000
    for index in range(flood):
        assert await keycache.resolve(f"qk_bogus{index}") is None

    assert len(keycache._misses) < flood, "cached misses grew once per distinct secret"


async def test_a_flood_of_unknown_keys_does_not_evict_real_keys(
    client, make_plan, make_key, counted_loads, monkeypatch
):
    monkeypatch.setattr(keycache, "MAX_CACHE_ENTRIES", 50)
    await make_plan()
    issued = await make_key()
    assert await keycache.resolve(issued["api_key"]) is not None

    for index in range(keycache.MAX_CACHE_ENTRIES + 10):
        await keycache.resolve(f"qk_bogus{index}")
    loads_before = len(counted_loads)

    assert (await keycache.resolve(issued["api_key"])).key_id == issued["key_id"]
    assert len(counted_loads) == loads_before, "the real key was pushed back onto SQLite"


def _slow_load(monkeypatch, calls: list[str], delay: float = 0.05):
    original = keycache._load

    def _load(digest):
        calls.append(digest)
        resolved = original(digest)  # read first, then hold the lookup open
        time.sleep(delay)
        return resolved

    monkeypatch.setattr(keycache, "_load", _load)


async def test_concurrent_misses_on_one_key_share_a_single_lookup(
    client, make_plan, make_key, monkeypatch
):
    await make_plan()
    issued = await make_key()
    calls: list[str] = []
    _slow_load(monkeypatch, calls)

    results = await asyncio.gather(*(keycache.resolve(issued["api_key"]) for _ in range(25)))

    assert {result.key_id for result in results} == {issued["key_id"]}
    assert len(calls) == 1
    assert keycache._inflight == {}


async def test_a_request_after_an_invalidation_does_not_join_an_older_lookup(
    client, make_plan, make_key, monkeypatch
):
    await make_plan()
    issued = await make_key()
    calls: list[str] = []
    _slow_load(monkeypatch, calls)

    first = asyncio.ensure_future(keycache.resolve(issued["api_key"]))
    await asyncio.sleep(0.01)  # the first lookup is now in flight
    session = SessionLocal()
    try:
        keys_service.revoke_key(session, issued["key_id"])
    finally:
        session.close()
    second = await keycache.resolve(issued["api_key"])

    assert (await first).revoked is False
    assert second.revoked is True
    assert len(calls) == 2


async def test_a_cancelled_waiter_does_not_cancel_the_shared_lookup(
    client, make_plan, make_key, monkeypatch
):
    await make_plan()
    issued = await make_key()
    calls: list[str] = []
    _slow_load(monkeypatch, calls)

    leader = asyncio.ensure_future(keycache.resolve(issued["api_key"]))
    await asyncio.sleep(0.01)
    follower = asyncio.ensure_future(keycache.resolve(issued["api_key"]))
    await asyncio.sleep(0)
    leader.cancel()

    assert (await follower).key_id == issued["key_id"]
    assert len(calls) == 1


async def test_a_failed_lookup_reaches_every_waiter_and_is_not_cached(client, monkeypatch):
    calls: list[str] = []

    def _broken(digest):
        calls.append(digest)
        time.sleep(0.02)
        raise InternalError("The key could not be looked up.")

    monkeypatch.setattr(keycache, "_load", _broken)

    results = await asyncio.gather(
        *(keycache.resolve("qk_any") for _ in range(5)), return_exceptions=True
    )

    assert all(isinstance(result, InternalError) for result in results)
    assert len(calls) == 1
    with pytest.raises(InternalError):
        await keycache.resolve("qk_any")
    assert len(calls) == 2


async def test_revoking_a_key_invalidates_the_cache(client, make_plan, make_key, counted_loads):
    await make_plan()
    issued = await make_key()
    assert (await keycache.resolve(issued["api_key"])).revoked is False

    await client.post(
        f"/admin/keys/{issued['key_id']}/revoke", headers={"X-Admin-Token": "test-admin-token"}
    )

    key = await keycache.resolve(issued["api_key"])
    assert key.revoked is True
    assert len(counted_loads) == 2, "the revoke dropped the cached entry"


async def test_a_revoke_during_a_lookup_is_not_masked_by_the_cache(
    client, make_plan, make_key, monkeypatch
):
    """An admin mutation that lands while a cache miss is in flight has to win.

    The lookup read the row before the revoke committed, so writing its result
    back after the invalidation would resurrect the pre-revoke key for a whole
    TTL and keep admitting a revoked caller.
    """
    await make_plan()
    issued = await make_key()
    original = keycache._load
    fired = []

    def _load_then_revoke(digest):
        resolved = original(digest)
        if not fired:
            fired.append(digest)
            session = SessionLocal()
            try:
                keys_service.revoke_key(session, issued["key_id"])
            finally:
                session.close()
        return resolved

    monkeypatch.setattr(keycache, "_load", _load_then_revoke)

    first = await keycache.resolve(issued["api_key"])
    assert first.revoked is False, "the in-flight lookup predates the revoke"

    second = await keycache.resolve(issued["api_key"])
    assert second.revoked is True, "the revoke raced the lookup and was overwritten"


async def test_updating_a_plan_invalidates_the_cache(client, make_plan, make_key):
    await make_plan()
    issued = await make_key()
    assert (await keycache.resolve(issued["api_key"])).monthly_quota == 500000

    await client.patch(
        "/admin/plans/pro",
        json={"monthly_quota": 42},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert (await keycache.resolve(issued["api_key"])).monthly_quota == 42
