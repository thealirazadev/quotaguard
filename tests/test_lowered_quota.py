"""A monthly quota lowered below usage the month has already counted.

An override or plan change can put a key past its soft line, or past its hard limit, without
any check crossing either. Enforcement must still deny, the soft warning must still go out
once, and the usage report must not show a negative budget.
"""

import json
from datetime import UTC, datetime

from sqlalchemy import select

from app.cli import main
from app.models import ApiKey, Rollup, WebhookOutbox
from app.services import checker, webhooks
from tests.conftest import ADMIN_HEADERS

LOOSE = {"burst_capacity": 1_000_000, "burst_refill_per_sec": 100_000}


def month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def counters(key_id: str) -> tuple[str, str]:
    _, _, quota_prefix, flag_prefix = checker.script_keys(key_id, "search")
    return quota_prefix + month(), flag_prefix + month()


async def test_lowering_the_quota_past_the_soft_line_still_warns_once(
    script, redis_client, resolved
):
    quota_key, flag_key = counters("k_lower000001")
    await redis_client.set(quota_key, 60)
    # 100 -> 70 moves the 80% line from 80 to 56: usage is past it, nothing crossed it.
    key = resolved(key_id="k_lower000001", monthly_quota=70, quota_soft_pct=80, **LOOSE)

    first = await checker.run_check(key, "search", 1)
    second = await checker.run_check(key, "search", 1)

    assert first.allowed and first.soft_crossed
    assert second.allowed and not second.soft_crossed
    assert await redis_client.get(flag_key) == "1"
    assert await redis_client.ttl(flag_key) > 3_888_000


async def test_lowering_the_quota_below_usage_denies_and_warns_on_the_deny(
    script, redis_client, resolved
):
    quota_key, flag_key = counters("k_lower000002")
    await redis_client.set(quota_key, 8)
    key = resolved(key_id="k_lower000002", monthly_quota=5, quota_soft_pct=80, **LOOSE)

    first = await checker.run_check(key, "search", 1)
    second = await checker.run_check(key, "search", 1)

    for denied in (first, second):
        assert not denied.allowed
        assert denied.deny_layer == "quota"
        assert denied.quota_used == 8
        assert denied.quota_remaining == 0
        assert denied.retry_after == denied.quota_reset
    assert [first.soft_crossed, second.soft_crossed] == [True, False]
    # Nothing was consumed: the counter is where the lower quota found it.
    assert await redis_client.get(quota_key) == "8"
    assert await redis_client.get(flag_key) == "1"


async def test_a_deny_past_an_already_raised_flag_writes_nothing(script, redis_client, resolved):
    quota_key, flag_key = counters("k_lower000003")
    await redis_client.set(quota_key, 8)
    await redis_client.set(flag_key, 1)
    key = resolved(key_id="k_lower000003", monthly_quota=5, quota_soft_pct=80, **LOOSE)
    before = await redis_client.dump(flag_key), await redis_client.ttl(flag_key)

    denied = await checker.run_check(key, "search", 1)

    assert not denied.allowed and not denied.soft_crossed
    assert (await redis_client.dump(flag_key), await redis_client.ttl(flag_key)) == before
    assert await redis_client.get(quota_key) == "8"


async def test_a_denied_check_below_the_soft_line_raises_no_warning(script, redis_client, resolved):
    _, flag_key = counters("k_lower000004")
    key = resolved(key_id="k_lower000004", monthly_quota=10, quota_soft_pct=80, burst_capacity=1)

    assert (await checker.run_check(key, "search", 1)).allowed
    denied = await checker.run_check(key, "search", 1)

    assert not denied.allowed and denied.deny_layer == "burst"
    assert not denied.soft_crossed
    assert await redis_client.get(flag_key) is None


async def test_end_to_end_override_below_usage(
    client, script, redis_client, db, make_plan, make_key, do_check
):
    await make_plan(monthly_quota=10, quota_soft_pct=80, burst_capacity=1000)
    key = await make_key()
    quota_key, _ = counters(key["key_id"])
    for _ in range(7):
        assert (await do_check(key["api_key"]))["allowed"]

    response = await client.patch(
        f"/admin/keys/{key['key_id']}", json={"override_monthly_quota": 5}, headers=ADMIN_HEADERS
    )
    assert response.status_code == 200

    decision = await do_check(key["api_key"])
    assert decision["allowed"] is False
    assert decision["reason"] == "quota"
    assert decision["layers"]["quota"]["remaining"] == 0
    assert decision["layers"]["quota"]["soft_threshold_crossed"] is True
    assert await redis_client.get(quota_key) == "7"

    # The check answers before its outbox insert lands; wait for it rather than race it.
    assert await webhooks.wait_for_pending(timeout=5)
    api_key_id = db.scalar(select(ApiKey.id).where(ApiKey.key_id == key["key_id"]))
    outbox = db.scalars(select(WebhookOutbox).where(WebhookOutbox.api_key_id == api_key_id)).all()
    assert len(outbox) == 1
    assert json.loads(outbox[0].payload)["used"] == 7
    assert json.loads(outbox[0].payload)["quota"] == 5

    report = await client.get(f"/v1/usage/{key['key_id']}", headers=ADMIN_HEADERS)
    current = report.json()["data"]["months"][0]
    assert current["source"] == "live"
    assert (current["used"], current["quota"]) == (7, 5)
    assert current["remaining"] == 0
    assert current["over_quota"] == 2
    assert current["soft_threshold_crossed"] is True


async def test_rollup_months_never_report_a_negative_remaining(client, db, make_plan, make_key):
    await make_plan(monthly_quota=10)
    key = await make_key()
    api_key_id = db.scalar(select(ApiKey.id).where(ApiKey.key_id == key["key_id"]))
    db.add_all(
        [
            Rollup(api_key_id=api_key_id, month="2000-02", used=12, quota_limit=10),
            Rollup(api_key_id=api_key_id, month="2000-01", used=4, quota_limit=10),
        ]
    )
    db.commit()

    report = await client.get(f"/v1/usage/{key['key_id']}", headers=ADMIN_HEADERS)

    months = report.json()["data"]["months"]
    assert [(m["month"], m["remaining"], m["over_quota"]) for m in months] == [
        ("2000-02", 0, 2),
        ("2000-01", 6, 0),
    ]


async def test_cli_usage_matches_the_http_report(redis_client, make_plan, make_key, capsys):
    await make_plan(monthly_quota=1000)
    key_id = (await make_key())["key_id"]
    quota_key, _ = counters(key_id)
    await redis_client.set(quota_key, 1200)
    assert main(["key", "override", key_id, "--monthly-quota", "1000"]) == 0
    capsys.readouterr()

    assert main(["usage", key_id]) == 0
    table = capsys.readouterr().out
    assert "-200" not in table
    assert f"{month()}: 200 over a quota lowered below usage" in table

    assert main(["usage", key_id, "--json"]) == 0
    current = json.loads(capsys.readouterr().out)["data"]["months"][0]
    assert (current["used"], current["quota"]) == (1200, 1000)
    assert (current["remaining"], current["over_quota"]) == (0, 200)
