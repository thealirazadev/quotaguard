"""Keep an advisory lock alive for as long as its holder is still working.

The rollup lock is a ``SET NX PX`` key with a fixed TTL so that a crashed holder cannot
block every later run. Without renewal the TTL is also a hard limit on how long a healthy
run may take: once it passes, the key expires mid-run, the next scheduler tick or a CLI
invocation takes the lock, and two runs overlap.

A ``Heartbeat`` renews the key from a daemon thread every third of its TTL with a
compare-and-extend script (``renew.lua``), so a run keeps the lock however long it needs,
while a process that dies stops renewing and the lock still expires one TTL later. A
renewal that finds the key gone or owned by someone else stops the heartbeat and logs it;
it never touches another holder's key. A Redis error on one renewal is logged and retried
on the next tick, since the key usually outlives a short blip.
"""

import logging
import threading
from functools import cache
from pathlib import Path

from redis import Redis
from redis.exceptions import RedisError

logger = logging.getLogger("quotaguard.lease")

LUA_DIR = Path(__file__).resolve().parent.parent / "lua"
# Renew this many times per TTL, so two consecutive renewals can fail before the key expires.
RENEWALS_PER_TTL = 3


@cache
def _renew_script() -> str:
    return (LUA_DIR / "renew.lua").read_text(encoding="utf-8")


def renew(pool: Redis, key: str, token: str, ttl_ms: int) -> bool:
    """Reset the key's TTL if ``token`` still holds it. Raises RedisError."""
    return bool(pool.eval(_renew_script(), 1, key, token, ttl_ms))


class Heartbeat:
    """Renews one held lock in the background until stopped or the lock is lost."""

    def __init__(
        self, pool: Redis, key: str, token: str, ttl_ms: int, interval_s: float | None = None
    ) -> None:
        self.pool = pool
        self.key = key
        self.token = token
        self.ttl_ms = ttl_ms
        self.interval_s = ttl_ms / 1000 / RENEWALS_PER_TTL if interval_s is None else interval_s
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"lease:{key}", daemon=True)

    def start(self) -> "Heartbeat":
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop renewing; returns once the thread has finished any renewal in flight."""
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                held = renew(self.pool, self.key, self.token, self.ttl_ms)
            except RedisError as exc:
                logger.warning(
                    "lock renewal failed, retrying: %s",
                    exc.__class__.__name__,
                    extra={"lock": self.key},
                )
                continue
            if not held:
                self.lost.set()
                logger.error(
                    "lock lost before its holder finished",
                    extra={"event": "lock.lost", "lock": self.key},
                )
                return


# Heartbeats of the locks this process holds, by (key, token). A token is a fresh uuid4 per
# acquisition, so entries never collide across runs or threads.
_active: dict[tuple[str, str], Heartbeat] = {}


def keep_alive(pool: Redis, key: str, token: str, ttl_ms: int) -> Heartbeat:
    """Start renewing a lock that was just acquired with ``token``."""
    heartbeat = Heartbeat(pool, key, token, ttl_ms).start()
    _active[(key, token)] = heartbeat
    return heartbeat


def stop_keeping_alive(key: str, token: str) -> Heartbeat | None:
    """Stop renewing before the lock is released; returns the heartbeat, if there was one."""
    heartbeat = _active.pop((key, token), None)
    if heartbeat is not None:
        heartbeat.stop()
    return heartbeat
