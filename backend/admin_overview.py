"""Aggregated, current-state metrics for the DACOT administrative dashboard."""
import asyncio
from datetime import datetime, timezone
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import PyMongoError

from hub_population import MODULES, adoption_percent, read_population
from hub_metrics_daily import Period, read_history
ACTIVITIES = {
    "tenant.onboarded": "Restaurante cadastrado",
    "tenant.status_changed": "Situação do restaurante alterada",
    "module.activated": "Módulo ativado",
    "module.deactivated": "Módulo desativado",
}


def activity_timestamp(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return value or ""


def admin_overview_router(db, get_staff_user):
    router = APIRouter(prefix="/hub/overview", tags=["dashboard"])

    @router.get("")
    async def overview(user=Depends(get_staff_user)):
        tasks = [
            read_population(db),
            db.activity_log.find({"action": {"$in": list(ACTIVITIES)}},
                                 {"action": 1, "tenant_id": 1, "created_at": 1})
                .sort("created_at", -1).limit(5).to_list(5),
        ]
        can_support = user.get("role") in {"admin", "super_admin"}
        if can_support:
            tasks.extend([
                db.support_tickets.count_documents({"status": {"$in": ["awaiting_support", "awaiting_customer"]}}),
                db.support_tickets.count_documents({"status": "awaiting_support"}),
                db.support_tickets.find({"status": "awaiting_support"}, {"restaurant_name": 1})
                    .sort("updated_at", -1).limit(3).to_list(3),
                db.support_tickets.find({}, {"restaurant_name": 1, "created_at": 1})
                    .sort("created_at", -1).limit(5).to_list(5),
                db.support_tickets.find({"resolved_at": {"$ne": None}}, {"restaurant_name": 1, "resolved_at": 1})
                    .sort("resolved_at", -1).limit(5).to_list(5),
            ])
        values = await asyncio.gather(*tasks)
        population = values[0]
        modules = population["modules"]
        tenant_ids = [ObjectId(item["tenant_id"]) for item in values[1]
                      if ObjectId.is_valid(item.get("tenant_id"))]
        names = await db.tenants.find({"_id": {"$in": tenant_ids}}, {"name": 1}).to_list(5)
        tenant_names = {str(item["_id"]): item.get("name", "") for item in names}
        activity = [{"label": ACTIVITIES[item["action"]], "restaurant_name": tenant_names.get(item.get("tenant_id")),
                     "created_at": item.get("created_at")} for item in values[1]]
        if can_support:
            activity.extend({"label": label, "restaurant_name": item.get("restaurant_name"),
                             "created_at": item.get(field)}
                            for rows, label, field in (
                                (values[5], "Chamado aberto", "created_at"),
                                (values[6], "Chamado resolvido", "resolved_at"),
                            ) for item in rows)
        for item in activity:
            item["created_at"] = activity_timestamp(item.get("created_at"))
        activity.sort(key=lambda item: item["created_at"], reverse=True)
        return {
            "active": population["active"],
            "status_counts": population["status_counts"],
            "modules": [
                {"key": key, "activations": modules.get(key, {}).get("activations"),
                 "status": modules.get(key, {}).get("status"),
                 "adoption": adoption_percent(modules.get(key, {}).get("activations"), population["active"])}
                for key in MODULES
            ],
            "no_modules": population["no_modules"],
            "no_modules_preview": population["no_modules_preview"],
            "opportunities": population["opportunities"],
            "support": ({"open": values[2], "awaiting": values[3],
                         "preview": [row.get("restaurant_name", "") for row in values[4]]}
                        if can_support else None),
            "activity": activity[:5],
        }

    @router.get("/history")
    async def history(period: Period = "30d", user=Depends(get_staff_user)):
        try:
            return await read_history(db, period)
        except PyMongoError:
            raise HTTPException(503, "Histórico de indicadores indisponível.") from None

    @router.get("/restaurants")
    async def restaurants(
        kind: Literal["no_modules", "inventory", "analytics"],
        page: int = 1,
        user=Depends(get_staff_user),
    ):
        page = max(1, min(page, 1000))
        conditions = {
            "no_modules": {"$eq": [{"$size": "$active_keys"}, 0]},
            "inventory": {"$and": [{"$in": ["orders", "$active_keys"]},
                                    {"$not": [{"$in": ["inventory", "$active_keys"]}]}]},
            "analytics": {"$not": [{"$in": ["analytics", "$active_keys"]}]},
        }
        rows = await db.tenants.aggregate([
            {"$match": {"deleted_at": None, "status": "active"}},
            {"$addFields": {"tenant_key": {"$toString": "$_id"}}},
            {"$lookup": {"from": "tenant_modules", "localField": "tenant_key",
                         "foreignField": "tenant_id", "as": "activations"}},
            {"$project": {"name": 1, "active_keys": {"$map": {
                "input": {"$filter": {"input": "$activations", "as": "activation",
                                      "cond": {"$eq": ["$$activation.active", True]}}},
                "as": "activation", "in": "$$activation.module_key"}}}},
            {"$match": {"$expr": conditions[kind]}},
            {"$sort": {"name": 1, "_id": 1}},
            {"$skip": (page - 1) * 25}, {"$limit": 26},
        ]).to_list(26)
        return {"items": [{"id": str(row["_id"]), "name": row["name"]} for row in rows[:25]],
                "page": page, "has_next": len(rows) > 25}

    return router
