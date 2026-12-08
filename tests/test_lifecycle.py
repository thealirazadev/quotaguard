"""Rollups, restore after Redis loss, webhook reconciliation, and usage reports."""

import json

import pytest
from sqlalchemy import event, select

from app.db import engine
from app.models import Rollup, WebhookOutbox
from app.redis_client import get_pool
from app.schemas.plans import PlanCreateRequest
from app.services import keys as keys_service
from app.services import plans as plans_service
from app.services import rollup
from app.services.usage import get_current_month

ADMIN = {"X-Admin-Token": "test-admin-token"}


@pytest.fixture
def pool():
    connection = get_pool()
    connection.flushdb()
    yield connection
    connection.flushdb()


@pytest.fixture
def key(db):
    plans_service.create_plan(
        db,
        PlanCreateRequest(
            slug="trial",
            name="Trial",
            burst_capacity=100,
            burst_refill_per_sec=50,
            sustained_limit=1000,
            sustained_window_seconds=60,
            monthly_quota=10,
            quota_soft_pct=80,
            webhook_url="http://127.0.0.1:9/hook",
        ),
    )
    api_key, _secret = keys_service.issue_key(db, "trial", "acme")
    return api_key


def counter(key_id: str, month: str | None = None) -> str:
    return f"qg:q:{key_id}:{month or get_current_month()}"


def rollups(db) -> list[tuple[str, int]]:
    db.expire_all()
    return [(r.month, r.used) for r in db.scalars(select(Rollup).order_by(Rollup.month))]


def test_rollup_is_idempotent_and_never_lowers_a_persisted_value(db, pool, key):
    pool.set(counter(key.key_id), 7)
    rollup.run()
    rollup.run()
    assert rollups(db) == [(get_current_month(), 7)]
    assert int(pool.get(counter(key.key_id))) == 7  # repeated runs restore nothing

    pool.incrby(counter(key.key_id), 2)
    rollup.run()
    assert rollups(db) == [(get_current_month(), 9)]


def test_restore_keeps_traffic_that_arrived_after_the_loss(db, pool, key):
    pool.set(counter(key.key_id), 9)
    rollup.run()
    pool.flushdb()
    pool.incrby(counter(key.key_id), 1)  # live traffic after the loss

    stats = rollup.run()

    assert stats["restored"] == 1
    assert int(pool.get(counter(key.key_id))) == 10
    assert pool.ttl(counter(key.key_id)) > 0
    assert rollups(db) == [(get_current_month(), 10)]
    assert rollup.run()["restored"] == 0
    assert int(pool.get(counter(key.key_id))) == 10


def test_restore_still_happens_when_post_loss_traffic_passed_the_floor(db, pool, key):
    # The old rule only raised a counter below its floor, so a busy key that outran the
    # floor before the next rollup silently lost its whole pre-loss usage.
    pool.set(counter(key.key_id), 9)
    rollup.run()
    pool.flushdb()
    pool.incrby(counter(key.key_id), 12)

    assert rollup.run()["restored"] == 1
    assert int(pool.get(counter(key.key_id))) == 21
    assert rollups(db) == [(get_current_month(), 21)]


def test_a_counter_lost_without_new_traffic_is_restored_from_sqlite(db, pool, key):
    pool.set(counter(key.key_id), 6)
    rollup.run()
    pool.flushdb()

    stats = rollup.run()

    assert (stats["scanned"], stats["restored"]) == (0, 1)
    assert int(pool.get(counter(key.key_id))) == 6


def test_a_counter_reset_on_its_own_is_counted_on_top_of_the_floor(db, pool, key):
    pool.set(counter(key.key_id), 7)
    rollup.run()
    pool.set(counter(key.key_id), 3)  # the counter restarted, its marker survived

    rollup.run()

    assert int(pool.get(counter(key.key_id))) == 10
    assert rollups(db) == [(get_current_month(), 10)]


def test_a_counter_at_or_above_its_rollup_is_left_alone(db, pool, key):
    pool.set(counter(key.key_id), 5)
    rollup.run()
    pool.incrby(counter(key.key_id), 2)
    assert rollup.run()["restored"] == 0
    assert int(pool.get(counter(key.key_id))) == 7


def test_rows_from_before_markers_are_not_double_counted(db, pool, key):
    month = get_current_month()
    db.add(Rollup(api_key_id=key.id, month=month, used=5, quota_limit=10))
    db.commit()
    pool.set(counter(key.key_id), 6)  # live counter, no marker yet

    assert rollup.run()["restored"] == 0
    assert int(pool.get(counter(key.key_id))) == 6
    assert rollups(db) == [(month, 6)]
    assert db.scalar(select(Rollup.marker_written)) is True


def test_a_legacy_row_still_raises_a_lost_counter_to_its_floor(db, pool, key):
    month = get_current_month()
    db.add(Rollup(api_key_id=key.id, month=month, used=5, quota_limit=10))
    db.commit()
    pool.set(counter(key.key_id), 2)

    assert rollup.run()["restored"] == 1
    assert int(pool.get(counter(key.key_id))) == 5


def test_only_the_current_month_is_written_back(db, pool, key):
    db.add(Rollup(api_key_id=key.id, month="2025-01", used=4, quota_limit=10))
    db.commit()

    assert rollup.run()["restored"] == 0
    assert pool.exists(counter(key.key_id, "2025-01")) == 0


def test_a_restore_that_crosses_the_soft_threshold_enqueues_the_warning(db, pool, key):
    pool.set(counter(key.key_id), 5)  # soft threshold is 8 (80% of 10)
    rollup.run()
    pool.flushdb()
    pool.incrby(counter(key.key_id), 4)

    stats = rollup.run()

    assert int(pool.get(counter(key.key_id))) == 9
    assert stats["reconciled"] == 1
    rows = db.scalars(select(WebhookOutbox)).all()
    assert len(rows) == 1
    assert json.loads(rows[0].payload)["used"] == 9


def test_sql_statements_do_not_grow_with_the_number_of_counters(db, pool, key):
    def statements_for_one_run() -> int:
        seen: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):
            seen.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            rollup.run()
        finally:
            event.remove(engine, "before_cursor_execute", record)
        return len(seen)

    pool.set(counter(key.key_id), 1)
    rollup.run()
    pool.incrby(counter(key.key_id), 1)
    one = statements_for_one_run()

    for index in range(20):
        extra, _ = keys_service.issue_key(db, "trial", f"bulk {index}")
        pool.set(counter(extra.key_id), 1)
    rollup.run()
    for extra_key in pool.scan_iter(match="qg:q:*"):
        pool.incrby(extra_key, 1)
    many = statements_for_one_run()

    # Inserts and updates are batched per flush; selects must not be issued per counter.
    assert many - one < 5


def test_rows_read_per_run_do_not_grow_with_months_of_history(db, pool, key):
    # A run only syncs the months Redis still holds (the current one and recent ones), but it
    # used to load every rollup and outbox row a key ever had: years of history were read
    # and turned into objects on every tick, then thrown away.
    month = get_current_month()
    for year in range(2019, 2025):
        for number in range(1, 13):
            old = f"{year}-{number:02d}"
            db.add(Rollup(api_key_id=key.id, month=old, used=4, quota_limit=10))
            db.add(WebhookOutbox(api_key_id=key.id, month=old, kind="quota_soft", payload="{}"))
    db.commit()
    pool.set(counter(key.key_id), 9)
    pool.set(f"qg:f:{key.key_id}:{month}", 1)

    history_reads: list[tuple[str, tuple]] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and (
            "FROM rollups" in statement or "FROM webhook_outbox" in statement
        ):
            history_reads.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        stats = rollup.run()
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert stats["upserted"] == 1 and stats["reconciled"] == 1
    with engine.connect() as conn:
        rows_read = sum(
            len(conn.exec_driver_sql(statement, parameters).fetchall())
            for statement, parameters in history_reads
        )
    assert rows_read < 10, rows_read


def test_a_held_lock_skips_the_run_and_is_not_released_by_it(db, pool, key):
    pool.set(rollup.LOCK_KEY, "someone-else", px=60_000)
    with pytest.raises(rollup.LockNotAcquired):
        rollup.run()
    assert pool.get(rollup.LOCK_KEY) == "someone-else"
    pool.delete(rollup.LOCK_KEY)

    token = rollup.acquire_lock(pool)
    rollup.release_lock(pool, "not-the-token")
    assert pool.get(rollup.LOCK_KEY) == token
    rollup.release_lock(pool, token)
    assert pool.get(rollup.LOCK_KEY) is None


def test_reconciliation_enqueues_a_missed_warning_exactly_once(db, pool, key):
    month = get_current_month()
    pool.set(counter(key.key_id), 9)
    pool.set(f"qg:f:{key.key_id}:{month}", 1)

    assert rollup.run()["reconciled"] == 1
    assert rollup.run()["reconciled"] == 0

    rows = db.scalars(select(WebhookOutbox)).all()
    assert len(rows) == 1
    payload = json.loads(rows[0].payload)
    assert (payload["key_id"], payload["used"], payload["quota"]) == (key.key_id, 9, 10)


async def test_usage_reports_live_month_then_rollup_history_without_duplicates(
    client, db, pool, key
):
    month = get_current_month()
    db.add(Rollup(api_key_id=key.id, month="2026-01", used=4, quota_limit=10))
    db.add(Rollup(api_key_id=key.id, month="2025-12", used=10, quota_limit=10))
    db.add(WebhookOutbox(api_key_id=key.id, month="2025-12", kind="quota_soft", payload="{}"))
    db.commit()
    pool.set(counter(key.key_id), 6)
    rollup.run()  # writes a current-month rollup row too

    response = await client.get(f"/v1/usage/{key.key_id}", params={"months": 3}, headers=ADMIN)

    months = response.json()["data"]["months"]
    assert [(m["month"], m["used"], m["source"]) for m in months] == [
        (month, 6, "live"),
        ("2026-01", 4, "rollup"),
        ("2025-12", 10, "rollup"),
    ]
    assert months[0]["remaining"] == 4
    assert [m["soft_threshold_crossed"] for m in months] == [False, False, True]


async def test_usage_falls_back_to_the_rollup_when_redis_lost_the_month(client, db, pool, key):
    pool.set(counter(key.key_id), 8)
    rollup.run()
    pool.flushdb()

    response = await client.get(f"/v1/usage/{key.key_id}", headers=ADMIN)

    assert response.json()["data"]["months"][0] == {
        "month": get_current_month(),
        "used": 8,
        "quota": 10,
        "remaining": 2,
        "over_quota": 0,
        "soft_threshold_crossed": False,
        "source": "rollup",
    }


async def test_usage_rejects_unknown_keys_bad_months_and_missing_tokens(client, key):
    assert (await client.get("/v1/usage/k_missing", headers=ADMIN)).status_code == 404
    bad = await client.get(f"/v1/usage/{key.key_id}", params={"months": 25}, headers=ADMIN)
    assert bad.status_code == 422
    assert (await client.get(f"/v1/usage/{key.key_id}")).status_code == 401
