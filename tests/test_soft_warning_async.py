"""The soft-quota warning is queued in the background: the check answers without waiting
for the SQLite outbox insert, and the rollup reconcile re-queues a warning that was lost."""

import asyncio
import logging
import threading

import pytest
from sqlalchemy import select

from app.models import WebhookOutbox
from app.services import webhooks

SOFT_PLAN = {
    "slug": "soft",
    "burst_capacity": 50,
    "burst_refill_per_sec": 10,
    "sustained_limit": 100,
    "sustained_window_seconds": 60,
    "monthly_quota": 10,
    "quota_soft_pct": 50,
    "webhook_url": "https://ops.example.com/hooks/quota",
}


@pytest.fixture
async def soft_key(make_plan, make_key):
    await make_plan(**SOFT_PLAN)
    return await make_key(plan="soft")


async def test_the_crossing_check_answers_before_the_outbox_write(
    script, do_check, soft_key, monkeypatch
):
    release = threading.Event()
    started = threading.Event()
    real = webhooks.enqueue_soft_warning

    def slow_enqueue(*args, **kwargs):
        started.set()
        release.wait(timeout=10)
        return real(*args, **kwargs)

    monkeypatch.setattr(webhooks, "enqueue_soft_warning", slow_enqueue)
    for _ in range(4):
        assert (await do_check(soft_key["api_key"]))["allowed"] is True

    try:
        # The fifth unit reaches 50% of 10; the insert is still blocked when the answer comes.
        decision = await asyncio.wait_for(do_check(soft_key["api_key"]), timeout=5)
        assert decision["layers"]["quota"]["soft_threshold_crossed"] is True
        assert await asyncio.to_thread(started.wait, 5)
    finally:
        release.set()
    await webhooks.wait_for_pending(timeout=5)


async def test_the_background_insert_still_writes_one_outbox_row(script, do_check, soft_key, db):
    for _ in range(6):
        await do_check(soft_key["api_key"])
    await webhooks.wait_for_pending(timeout=5)

    rows = db.scalars(select(WebhookOutbox)).all()
    assert [(row.kind, row.month) for row in rows] == [("quota_soft", rows[0].month)]


async def test_an_unexpected_failure_in_the_background_is_logged(
    script, do_check, soft_key, monkeypatch, caplog
):
    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(webhooks, "enqueue_soft_warning", broken)
    monkeypatch.setattr(logging.getLogger("quotaguard.webhooks"), "disabled", False)
    caplog.set_level("ERROR", logger="quotaguard.webhooks")
    for _ in range(5):
        assert (await do_check(soft_key["api_key"]))["allowed"] is True
    await webhooks.wait_for_pending(timeout=5)

    assert any("soft threshold warning" in r.getMessage() for r in caplog.records)


async def test_waiting_for_pending_gives_up_at_the_timeout(monkeypatch):
    release = threading.Event()

    def stuck(*_args, **_kwargs):
        release.wait(timeout=10)

    monkeypatch.setattr(webhooks, "enqueue_soft_warning", stuck)
    webhooks.enqueue_soft_warning_later(None, "2026-12", 1)  # type: ignore[arg-type]
    try:
        assert await webhooks.wait_for_pending(timeout=0.1) is False
    finally:
        release.set()
    assert await webhooks.wait_for_pending(timeout=5) is True
