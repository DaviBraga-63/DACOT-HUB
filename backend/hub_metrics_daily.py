"""Collect and serve the administrative metrics observed on each local day."""
import asyncio
import logging
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from pymongo.errors import DuplicateKeyError

from hub_population import MODULES, adoption_percent, read_population

Period = Literal["7d", "30d", "90d", "6m", "1y"]
SAO_PAULO = ZoneInfo("America/Sao_Paulo")
SCHEMA_VERSION = 1
RETRY_SECONDS = 300
logger = logging.getLogger(__name__)


async def collect_daily_metrics(db, now=lambda: datetime.now(timezone.utc)):
    day = now().astimezone(SAO_PAULO).date().isoformat()
    collection = db.hub_metrics_daily
    if await collection.find_one({"_id": day}, {"_id": 1}):
        return False

    metrics = await read_population(db)
    collected_at = now().astimezone(timezone.utc)
    if collected_at.astimezone(SAO_PAULO).date().isoformat() != day:
        # A query spanning midnight cannot stand in for either day's observation.
        return False

    modules = metrics["modules"]
    snapshot = {
        "collected_at": collected_at,
        "schema_version": SCHEMA_VERSION,
        "restaurants": {
            "total": metrics["total_restaurants"],
            **{status: metrics["status_counts"].get(status, 0)
               for status in ("active", "trial", "suspended", "inactive")},
        },
        "modules": modules,
        "total_activations": (sum(module["activations"] for module in modules.values())
                              if all(key in modules for key in MODULES) else None),
    }
    try:
        result = await collection.update_one({"_id": day}, {"$setOnInsert": snapshot}, upsert=True)
    except DuplicateKeyError:
        # Another worker committed the same _id between the read and upsert.
        return False
    return result.upserted_id is not None


async def run_daily_metrics(db):
    while True:
        start_day = datetime.now(SAO_PAULO).date()
        try:
            await collect_daily_metrics(db)
        except Exception:
            # The next attempt uses the then-current local date and only writes
            # once all of the underlying queries have completed.
            logger.exception("Falha na coleta diária dos indicadores do HUB")
            await asyncio.sleep(RETRY_SECONDS)
            continue
        next_midnight = datetime.combine(start_day + timedelta(days=1), time.min, SAO_PAULO)
        delay = (next_midnight.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(0, delay))


def period_start(end: date, period: Period):
    days = {"7d": 7, "30d": 30, "90d": 90}
    if period in days:
        return end - timedelta(days=days[period] - 1)
    months = 6 if period == "6m" else 12
    year, month = divmod(end.year * 12 + end.month - 1 - months, 12)
    month += 1
    before_start = date(year, month, min(end.day, monthrange(year, month)[1]))
    return before_start + timedelta(days=1)


def growth(initial, final, key):
    if initial is None or final is None:
        return None
    start = initial["restaurants"][key]
    change = final["restaurants"][key] - start
    return {"absolute": change, "percent": round(100 * change / start, 2) if start else None}


async def read_history(db, period: Period, today=None):
    end = today or datetime.now(SAO_PAULO).date()
    start = period_start(end, period)
    number_of_days = (end - start).days + 1
    previous_start = start - timedelta(days=number_of_days)
    previous_end = start - timedelta(days=1)
    rows = await db.hub_metrics_daily.find({
        "_id": {"$gte": previous_start.isoformat(), "$lte": end.isoformat()},
        "schema_version": SCHEMA_VERSION,
    }).sort("_id", 1).limit(number_of_days * 2).to_list(number_of_days * 2)
    snapshots = {row["_id"]: row for row in rows}
    series = []
    observed_days = 0
    for offset in range(number_of_days):
        day = (start + timedelta(days=offset)).isoformat()
        snapshot = snapshots.get(day)
        point = {"date": day, "collected": snapshot is not None, "active": None, "total": None}
        if snapshot:
            observed_days += 1
            point.update(active=snapshot["restaurants"]["active"], total=snapshot["restaurants"]["total"])
        for key in MODULES:
            count = snapshot["modules"].get(key, {}).get("activations") if snapshot else None
            point[key] = adoption_percent(count, point["active"]) if snapshot else None
        series.append(point)

    initial, final = series[0], series[-1]
    previous_growth = {key: growth(snapshots.get(previous_start.isoformat()),
                                   snapshots.get(previous_end.isoformat()), key)
                       for key in ("active", "total")}
    return {
        "period": period, "start": start.isoformat(), "end": end.isoformat(),
        "observed_days": observed_days, "total_days": number_of_days, "series": series,
        "adoption_change": {
            key: (round(final[key] - initial[key], 2)
                  if initial[key] is not None and final[key] is not None else None)
            for key in MODULES
        },
        "restaurant_growth": {key: growth(snapshots.get(initial["date"]), snapshots.get(final["date"]), key)
                              for key in ("active", "total")},
        "previous": {"start": previous_start.isoformat(), "end": previous_end.isoformat(),
                     "restaurant_growth": previous_growth},
    }
