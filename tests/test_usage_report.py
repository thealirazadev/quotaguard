"""Usage report: the month comes from Redis TIME, and a Redis outage is reported, not hidden."""

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
import redis
from sqlalchemy.exc import OperationalError

from app.cli import main
from app.models import Rollup, WebhookOutbox
from app.redis_client import get_pool, redis_month
from app.schemas.plans import PlanCreateRequest
from app.services import keys as keys_service
from app.services import plans as plans_service
from app.services import usage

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


@pytest.fixture
def redis_down(monkeypatch):
    """Point the report at a port nothing listens on: a real connection refusal."""
    dead = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5, socket_timeout=0.5)
    monkeypatch.setattr(usage, "get_pool", lambda: dead)
    yield
    dead.close()


def previous_month(month: str) -> str:
    first = datetime.strptime(month + "-01", "%Y-%m-%d")
    return (first - timedelta(days=1)).strftime("%Y-%m")


def host_clock_in(monkeypatch, month: str) -> None:
    """Make the app host's clock read the middle of ``month``."""
    fake_now = datetime.strptime(month + "-15", "%Y-%m-%d").replace(tzinfo=UTC)
    monkeypatch.setattr(usage, "utcnow", lambda: fake_now)


def add_rollup(db, key, month: str, used: int) -> None:
    db.add(Rollup(api_key_id=key.id, month=month, used=used, quota_limit=10))
    db.commit()


def shape(report: dict) -> list[tuple[str, int, str]]:
    return [(m["month"], m["used"], m["source"]) for m in report["months"]]


def test_redis_month_follows_redis_time(pool):
    seconds, _ = pool.time()
    assert redis_month(pool) == datetime.fromtimestamp(seconds, tz=UTC).strftime("%Y-%m")


async def test_the_current_month_comes_from_redis_not_the_host_clock(
    client, db, pool, key, monkeypatch
):
    # The host clock lags into last month, as around midnight on the 1st with clock skew.
    month = redis_month(pool)
    last = previous_month(month)
    host_clock_in(monkeypatch, last)
    pool.set(f"qg:q:{key.key_id}:{month}", 6)
    add_rollup(db, key, month, 5)
    add_rollup(db, key, last, 4)

    response = await client.get(f"/v1/usage/{key.key_id}", headers=ADMIN)

    data = response.json()["data"]
    assert data["degraded"] is False
    # The check script charges the Redis-TIME month; that is the month the report must show
    # live, with no duplicate rollup row for it among the history.
    assert shape(data) == [(month, 6, "live"), (last, 4, "rollup")]


async def test_the_live_soft_flag_is_read_for_the_redis_month(client, db, pool, key, monkeypatch):
    month = redis_month(pool)
    host_clock_in(monkeypatch, previous_month(month))
    pool.set(f"qg:q:{key.key_id}:{month}", 9)
    pool.set(f"qg:f:{key.key_id}:{month}", 1)

    response = await client.get(f"/v1/usage/{key.key_id}", headers=ADMIN)

    assert response.json()["data"]["months"][0]["soft_threshold_crossed"] is True


async def test_a_redis_outage_is_reported_and_persisted_months_are_still_served(
    client, db, key, redis_down, caplog, monkeypatch
):
    monkeypatch.setattr(logging.getLogger("quotaguard.usage"), "disabled", False)
    month = usage.get_current_month()
    last = previous_month(month)
    add_rollup(db, key, month, 7)
    add_rollup(db, key, last, 3)
    db.add(WebhookOutbox(api_key_id=key.id, month=month, kind="quota_soft", payload="{}"))
    db.commit()

    with caplog.at_level(logging.WARNING, logger="quotaguard.usage"):
        response = await client.get(f"/v1/usage/{key.key_id}", headers=ADMIN)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["degraded"] is True
    assert shape(data) == [(month, 7, "rollup"), (last, 3, "rollup")]
    assert data["months"][0]["soft_threshold_crossed"] is True
    assert any("without live data" in r.getMessage() for r in caplog.records)


async def test_a_redis_outage_with_no_current_rollup_still_says_degraded(
    client, db, key, redis_down
):
    last = previous_month(usage.get_current_month())
    add_rollup(db, key, last, 3)

    response = await client.get(f"/v1/usage/{key.key_id}", params={"months": 2}, headers=ADMIN)

    data = response.json()["data"]
    assert data["degraded"] is True
    assert shape(data) == [(last, 3, "rollup")]


def test_a_database_error_is_raised_not_reported_as_empty_history(db, pool, key, monkeypatch):
    add_rollup(db, key, "2026-01", 4)

    def broken(*args, **kwargs):
        raise OperationalError("SELECT", {}, Exception("disk I/O error"))

    monkeypatch.setattr(usage, "_warned_months", broken)

    with pytest.raises(OperationalError):
        usage.get_rollup_history(db, key.id)
    with pytest.raises(OperationalError):
        usage.get_usage_report(db, key.key_id)


def test_cli_warns_on_stderr_when_redis_is_down(db, key, redis_down, capsys):
    add_rollup(db, key, usage.get_current_month(), 7)

    assert main(["usage", key.key_id]) == 0
    captured = capsys.readouterr()
    assert captured.err.startswith("warning: Redis is unreachable")
    assert "rollup" in captured.out

    assert main(["usage", key.key_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["degraded"] is True


def test_cli_prints_no_warning_when_redis_is_up(db, pool, key, capsys):
    pool.set(f"qg:q:{key.key_id}:{redis_month(pool)}", 2)

    assert main(["usage", key.key_id]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "live" in captured.out
