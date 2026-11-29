"""Population and catalog metrics shared by the overview and daily history."""
import asyncio

MODULES = ("orders", "inventory", "analytics")


async def read_population(db):
    # Join the active-tenant population to activations once, on the indexed
    # tenant_id field. Counts represent restaurants, never catalogue entries.
    active_population = [
        {"$match": {"status": "active"}},
        {"$addFields": {"tenant_key": {"$toString": "$_id"}}},
        {"$lookup": {"from": "tenant_modules", "localField": "tenant_key",
                     "foreignField": "tenant_id", "as": "activations"}},
        {"$project": {"name": 1, "active_keys": {"$map": {
            "input": {"$filter": {"input": "$activations", "as": "activation",
                                  "cond": {"$eq": ["$$activation.active", True]}}},
            "as": "activation", "in": "$$activation.module_key"}}}},
        {"$facet": {
            "totals": [{"$group": {
                "_id": None, "active": {"$sum": 1},
                **{key: {"$sum": {"$cond": [{"$in": [key, "$active_keys"]}, 1, 0]}}
                   for key in MODULES},
                "no_modules": {"$sum": {"$cond": [{"$eq": [{"$size": "$active_keys"}, 0]}, 1, 0]}},
                "orders_without_inventory": {"$sum": {"$cond": [{"$and": [
                    {"$in": ["orders", "$active_keys"]},
                    {"$not": [{"$in": ["inventory", "$active_keys"]}]}]}, 1, 0]}},
                "without_analytics": {"$sum": {"$cond": [
                    {"$not": [{"$in": ["analytics", "$active_keys"]}]}, 1, 0]}},
            }}],
            "no_modules_preview": [{"$match": {"active_keys": {"$size": 0}}},
                                   {"$sort": {"name": 1}}, {"$limit": 3},
                                   {"$project": {"_id": 0, "name": 1}}],
        }},
    ]
    rows, status_rows, catalog = await asyncio.gather(
        db.tenants.aggregate([{"$match": {"deleted_at": None}}, *active_population]).to_list(1),
        db.tenants.aggregate([{"$match": {"deleted_at": None}},
                              {"$group": {"_id": "$status", "count": {"$sum": 1}}}]).to_list(None),
        db.modules.find({"key": {"$in": list(MODULES)}}, {"key": 1, "status": 1}).to_list(3),
    )
    active = rows[0]
    metrics = (active.get("totals") or [{}])[0]
    status_counts = {item["_id"]: item["count"] for item in status_rows if item["_id"]}
    status_counts["active"] = metrics.get("active", 0)
    catalog_status = {item["key"]: item.get("status") for item in catalog}
    modules = {
        key: {"activations": metrics.get(key, 0), "status": catalog_status[key]}
        for key in MODULES if key in catalog_status
    }
    return {
        "total_restaurants": sum(item["count"] for item in status_rows if item["_id"] != "active") + metrics.get("active", 0),
        "active": metrics.get("active", 0),
        "status_counts": status_counts,
        "modules": modules,
        "no_modules": metrics.get("no_modules", 0),
        "no_modules_preview": [item["name"] for item in active.get("no_modules_preview", [])],
        "opportunities": {
            "inventory": metrics.get("orders_without_inventory", 0) if "inventory" in modules else None,
            "analytics": metrics.get("without_analytics", 0) if "analytics" in modules else None,
        },
    }


def adoption_percent(activations, active):
    if activations is None or active == 0:
        return None
    return 100 * activations / active
