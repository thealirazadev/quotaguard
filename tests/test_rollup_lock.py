"""The rollup lock is renewed while a run works and released, never stolen, at the end."""

import threading
import time

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.redis_client import get_pool
from app.services import lease, rollup

TTL_MS = 300


@pytest.fixture
def pool():
    connection = get_pool()
    connection.flushdb()
    yield connection
    connection.flushdb()


@pytest.fixture
def short_lock(monkeypatch):
    """A lock TTL short enough to outlive in a test, renewed every 100 ms."""
    monkeypatch.setattr(rollup, "LOCK_TIMEOUT_MS", TTL_MS)
    real = lease.Heartbeat.__init__

    def fast(self, pool, key, token, ttl_ms, interval_s=None):
        real(self, pool, key, token, ttl_ms, interval_s=0.1)

    monkeypatch.setattr(lease.Heartbeat, "__init__", fast)
    yield
    assert not lease._active, "a heartbeat outlived its lock"


def test_a_held_lock_outlives_its_ttl_until_released(pool, short_lock):
    token = rollup.acquire_lock(pool)

    time.sleep(TTL_MS * 3 / 1000)

    assert pool.get(rollup.LOCK_KEY) == token
    assert 0 < pool.pttl(rollup.LOCK_KEY) <= TTL_MS
    with pytest.raises(rollup.LockNotAcquired):
        rollup.acquire_lock(pool)

    rollup.release_lock(pool, token)
    assert pool.get(rollup.LOCK_KEY) is None
    assert rollup.acquire_lock(pool)
    rollup.release_lock(pool, pool.get(rollup.LOCK_KEY))


def test_a_long_run_keeps_the_lock_against_a_second_run(pool, short_lock, monkeypatch):
    entered = threading.Event()
    slow_scan = rollup.scan_quota_keys

    def scan_slowly(*args, **kwargs):
        entered.set()
        time.sleep(TTL_MS * 3 / 1000)
        return slow_scan(*args, **kwargs)

    monkeypatch.setattr(rollup, "scan_quota_keys", scan_slowly)
    first = threading.Thread(target=rollup.run)
    first.start()
    try:
        assert entered.wait(5)
        time.sleep(TTL_MS * 2 / 1000)  # past the TTL the first run started with
        with pytest.raises(rollup.LockNotAcquired):
            rollup.run()
    finally:
        first.join(10)
    assert pool.get(rollup.LOCK_KEY) is None


def test_renewal_never_extends_a_lock_someone_else_took(pool, short_lock):
    token = rollup.acquire_lock(pool)
    heartbeat = lease._active[(rollup.LOCK_KEY, token)]
    # Simulate the key expiring and another holder taking it, with no TTL of its own.
    pool.set(rollup.LOCK_KEY, "someone-else")

    assert heartbeat.lost.wait(2)
    assert pool.get(rollup.LOCK_KEY) == "someone-else"
    assert pool.pttl(rollup.LOCK_KEY) == -1  # not given our TTL

    rollup.release_lock(pool, token)  # compare-and-delete leaves the other holder alone
    assert pool.get(rollup.LOCK_KEY) == "someone-else"


def test_a_failed_renewal_is_retried_on_the_next_tick(pool, short_lock, monkeypatch):
    token = rollup.acquire_lock(pool)
    calls = {"n": 0}
    real_renew = lease.renew

    def flaky(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RedisConnectionError("blip")
        return real_renew(*args)

    monkeypatch.setattr(lease, "renew", flaky)
    time.sleep(TTL_MS * 3 / 1000)

    assert calls["n"] >= 3
    assert pool.get(rollup.LOCK_KEY) == token
    assert not lease._active[(rollup.LOCK_KEY, token)].lost.is_set()
    rollup.release_lock(pool, token)


def test_the_renew_script_only_extends_the_matching_token(pool):
    pool.set("qg:lock:test", "mine", px=1000)

    assert lease.renew(pool, "qg:lock:test", "mine", 60_000)
    assert pool.pttl("qg:lock:test") > 1000
    assert not lease.renew(pool, "qg:lock:test", "theirs", 600_000)
    assert pool.pttl("qg:lock:test") <= 60_000
    assert not lease.renew(pool, "qg:lock:missing", "mine", 60_000)
    assert pool.exists("qg:lock:missing") == 0
