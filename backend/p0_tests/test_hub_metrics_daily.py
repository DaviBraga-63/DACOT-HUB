import asyncio
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import AutoReconnect

import hub_metrics_daily as daily
from hub_population import adoption_percent
from test_support_center import _owner, _staff


def run_isolated(services, scenario):
    async def run():
        client = AsyncIOMotorClient(services.env["MONGO_URL"])
        try:
            await scenario(client["history_" + uuid4().hex])
        finally:
            client.close()
    asyncio.run(run())


def test_collect_concurrently_restart_and_record_only_observed_days(services):
    async def scenario(db):
        await db.tenant_modules.create_index([("tenant_id", 1), ("module_key", 1)], unique=True)
        await db.modules.insert_many([{"key": "orders", "status": "available"}, {"key": "inventory", "status": "in_development"}])
        active, trial = ObjectId(), ObjectId()
        await db.tenants.insert_many([
            {"_id": active, "name": "Ativo", "status": "active", "email": "not-stored@example.com"},
            {"_id": trial, "name": "Teste", "status": "trial"},
            {"status": "active", "deleted_at": "removed"},
            {"status": "suspended"},
            {"status": "inactive"},
        ])
        await db.tenant_modules.insert_many([
            {"tenant_id": str(active), "module_key": "orders", "active": True},
            {"tenant_id": str(trial), "module_key": "inventory", "active": True},
        ])
        before_midnight = datetime(2026, 11, 29, 2, 59, tzinfo=timezone.utc)
        writes = await asyncio.gather(*(daily.collect_daily_metrics(db, lambda: before_midnight) for _ in range(4)))
        assert writes.count(True) == 1
        first = await db.hub_metrics_daily.find_one({"_id": "2026-11-28"})
        assert first["collected_at"].replace(tzinfo=timezone.utc) == before_midnight
        assert first["schema_version"] == 1
        assert first["restaurants"] == {"total": 4, "active": 1, "trial": 1, "suspended": 1, "inactive": 1}
        assert first["modules"]["orders"] == {"activations": 1, "status": "available"}
        assert first["modules"]["inventory"]["activations"] == 0
        assert "analytics" not in first["modules"] and first["total_activations"] is None
        assert "not-stored@example.com" not in str(first)

        await db.tenants.update_one({"_id": trial}, {"$set": {"status": "active"}})
        await db.tenant_modules.update_one({"tenant_id": str(active)}, {"$set": {"active": False}})
        assert await daily.collect_daily_metrics(db, lambda: before_midnight) is False
        midnight = before_midnight + timedelta(minutes=1)
        assert await daily.collect_daily_metrics(db, lambda: midnight) is True
        second = await db.hub_metrics_daily.find_one({"_id": "2026-11-29"})
        assert second["restaurants"]["active"] == 2
        assert second["modules"]["orders"]["activations"] == 0
        assert second["modules"]["inventory"]["activations"] == 1
        assert await daily.collect_daily_metrics(db, lambda: midnight + timedelta(days=3))
        assert await db.hub_metrics_daily.count_documents({}) == 3
        assert await db.hub_metrics_daily.find_one({"_id": "2026-11-28"}) == first
        series = (await daily.read_history(db, "7d", date(2026, 12, 2)))["series"]
        assert [point["date"] for point in series if point["collected"]] == ["2026-11-28", "2026-11-29", "2026-12-02"]
        assert next(point for point in series if point["date"] == "2026-11-30")["orders"] is None
    run_isolated(services, scenario)


def test_failed_interrupted_and_straddled_collection_can_retry(services, monkeypatch):
    real_read = daily.read_population
    now = datetime(2026, 11, 29, 2, 59, tzinfo=timezone.utc)

    async def scenario(db):
        async def failing(_db):
            raise AutoReconnect("synthetic failure")
        monkeypatch.setattr(daily, "read_population", failing)
        with pytest.raises(AutoReconnect):
            await daily.collect_daily_metrics(db, lambda: now)
        assert await db.hub_metrics_daily.count_documents({}) == 0

        entered = asyncio.Event()
        async def stalled(_db):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(daily, "read_population", stalled)
        task = asyncio.create_task(daily.collect_daily_metrics(db, lambda: now))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await db.hub_metrics_daily.count_documents({}) == 0

        monkeypatch.setattr(daily, "read_population", real_read)
        dates = iter([now, now + timedelta(minutes=1)])
        assert not await daily.collect_daily_metrics(db, lambda: next(dates))
        assert await daily.collect_daily_metrics(db, lambda: now + timedelta(minutes=2))
        assert await db.hub_metrics_daily.count_documents({}) == 1
    run_isolated(services, scenario)


@pytest.mark.parametrize(("period", "expected"), [
    ("7d", "2026-11-23"), ("30d", "2026-10-31"), ("90d", "2026-09-01"),
    ("6m", "2026-05-30"), ("1y", "2025-11-30"),
])
def test_periods_use_calendar_dates(period, expected):
    assert daily.period_start(date(2026, 11, 29), period).isoformat() == expected


def test_history_growth_adoption_and_exact_boundaries(services):
    async def scenario(db):
        def snapshot(day, active, total, orders, inventory):
            return {"_id": day, "restaurants": {"active": active, "total": total},
                    "modules": {"orders": {"activations": orders}, "inventory": {"activations": inventory}},
                    "schema_version": 1}

        end = date(2026, 11, 29)
        empty = await daily.read_history(db, "7d", end)
        assert empty["observed_days"] == 0 and empty["restaurant_growth"]["active"] is None
        await db.hub_metrics_daily.insert_many([
            snapshot("2026-11-29", 10, 20, 6, 0),
            snapshot("2026-11-23", 5, 21, 2, 1),
            snapshot("2026-11-26", 0, 10, 0, 0),
            snapshot("2026-11-16", 2, 10, 1, 0),
            snapshot("2026-11-22", 2, 10, 0, 0),
        ])
        result = await daily.read_history(db, "7d", end)
        assert result["observed_days"] == 3 and result["total_days"] == 7
        assert result["adoption_change"] == {"orders": 20, "inventory": -20, "analytics": None}
        assert result["series"][3]["orders"] is None and result["series"][3]["collected"]
        assert result["series"][-1]["inventory"] == 0
        assert result["restaurant_growth"]["active"] == {"absolute": 5, "percent": 100}
        assert result["restaurant_growth"]["total"] == {"absolute": -1, "percent": -4.76}
        assert result["previous"]["restaurant_growth"]["active"] == {"absolute": 0, "percent": 0}
        assert result["series"][0]["date"] == "2026-11-23"
        assert all(a["date"] < b["date"] for a, b in zip(result["series"], result["series"][1:]))
        partial = await daily.read_history(db, "30d", end)
        assert all(value is None for value in partial["adoption_change"].values())
        assert partial["restaurant_growth"]["active"] is None
    run_isolated(services, scenario)
    assert adoption_percent(0, 0) is None
    assert adoption_percent(None, 10) is None
    assert adoption_percent(8, 12) == pytest.approx(66.6667, abs=.0001)


def test_history_endpoint_permissions_and_backend_restart(services):
    path = "/hub/overview/history"
    owner = _owner(services)
    assert services.call("GET", path, headers={}).status_code == 401
    assert services.call("GET", path, headers=owner["headers"]).status_code == 403
    for role in ("viewer", "admin"):
        _, headers = _staff(services, role)
        assert services.call("GET", path, headers=headers, params={"period": "90d"}).json()["total_days"] == 90
    assert services.call("GET", path, params={"period": "100y"}).status_code == 422
    today = datetime.now(daily.SAO_PAULO).date().isoformat()
    original = services.db.hub_metrics_daily.find_one({"_id": today})
    assert original is not None
    services.restart_hub()
    assert services.call("GET", path).status_code == 200
    assert services.db.hub_metrics_daily.find_one({"_id": today}) == original
