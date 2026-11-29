from dotenv import load_dotenv
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = ROOT_DIR.parent
FRONTEND_BUILD_DIR = PROJECT_DIR / "frontend" / "build"
load_dotenv(ROOT_DIR / ".env")

import os
import asyncio
import logging
import re
import secrets
import hashlib
import hmac
import ipaddress
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Annotated, Any, Literal
from urllib.parse import urlparse

from handoff_policy import validate_handoff_configuration, validate_launch_url, orders_module_key
from orders_launch_urls import ORDERS_LAUNCH_URL_TEMPLATE, migrate_legacy_orders_launch_urls
from orders_user_grants import ORDERS_MODULE_KEY, bootstrap_orders_user_grants
from phone_numbers import normalize_brazilian_mobile, normalize_brazilian_phone
from whatsapp_delivery import (
    DeliveryResult, WhatsAppDeliveryProvider, WhatsAppPairingProvider, WhatsAppStatusProvider,
    WhatsAppAccountSwitchProvider, whatsapp_invitation_origin,
)
from email_delivery import (
    send_orders_first_access_email as _send_orders_first_access_email,
    send_owner_email_confirmation as _send_owner_email_confirmation,
    send_password_reset_email as _send_password_reset_email,
)
from auth_sessions import (
    BROWSER_COOKIE_NAME, TAB_SESSION_HEADER, create_session, ensure_indexes,
    find_session, new_browser_binding, refresh_session, revoke_session,
    revoke_user_sessions, valid_tab_session_id,
)
from support import ensure_support_indexes, support_router
from admin_overview import admin_overview_router
from hub_metrics_daily import run_daily_metrics
from auth_index_contract import identifier_index_errors

import bcrypt
import jwt
import httpx
from bson import ObjectId
from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, Response, BackgroundTasks
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
from pydantic import BaseModel, Field, EmailStr, BeforeValidator, ConfigDict, field_validator, model_validator

# ─── Setup ─────────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("dacot-hub")


class _ContactTokenAccessLogFilter(logging.Filter):
    def filter(self, record):
        # Uvicorn access records carry the request target as the third argument.
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            args = list(record.args)
            target = args[2]
            if isinstance(target, str):
                path = target.split("?", 1)[0]
                if (path in {"/reset-password", "/confirm-owner-whatsapp", "/confirm-owner-email"}
                        or path.startswith(("/api/portal/support/", "/api/hub/support/"))):
                    args[2] = path
                    record.args = tuple(args)
        return True


logging.getLogger("uvicorn.access").addFilter(_ContactTokenAccessLogFilter())

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]
# The application cannot operate without MongoDB.  Bound initial server
# selection so an unreachable database fails deployment promptly instead of
# keeping Uvicorn in its startup phase until the platform port scan expires.
MONGO_STARTUP_TIMEOUT_SECONDS = 15
client = AsyncIOMotorClient(
    MONGO_URL,
    serverSelectionTimeoutMS=MONGO_STARTUP_TIMEOUT_SECONDS * 1000,
    connectTimeoutMS=MONGO_STARTUP_TIMEOUT_SECONDS * 1000,
)
db = client[DB_NAME]

JWT_ALGORITHM = "HS256"
JWT_SECRET = os.environ["JWT_SECRET"]

LOCAL_FRONTEND_ORIGIN = "http://localhost:3000"


def _normalize_frontend_origin(value: str, *, allow_localhost: bool) -> str:
    """Return one unambiguous browser origin or fail closed at startup."""
    if not isinstance(value, str) or not value or value != value.strip() or any(char.isspace() for char in value):
        raise RuntimeError("Configuração de origem do frontend inválida")
    if "*" in value or "\\" in value:
        raise RuntimeError("Configuração de origem do frontend inválida")
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("Configuração de origem do frontend inválida") from exc
    if (not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.params or parsed.query or parsed.fragment):
        raise RuntimeError("Configuração de origem do frontend inválida")
    is_localhost = parsed.scheme == "http" and parsed.hostname == "localhost" and port == 3000
    if parsed.scheme != "https" and not (allow_localhost and is_localhost):
        raise RuntimeError("Configuração de origem do frontend inválida")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    default_port = 443 if parsed.scheme == "https" else 80
    return f"{parsed.scheme}://{host}" + (f":{port}" if port and port != default_port else "")


def _frontend_allowed_origins(frontend_url: str, configured_origins: str) -> tuple[str, ...]:
    origins = [_normalize_frontend_origin(frontend_url, allow_localhost=True)]
    if configured_origins:
        for candidate in configured_origins.split(","):
            origins.append(_normalize_frontend_origin(candidate, allow_localhost=False))
    return tuple(dict.fromkeys(origins))


def _cors_allowed_origins(frontend_origins: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*frontend_origins, LOCAL_FRONTEND_ORIGIN)))


FRONTEND_URL = _normalize_frontend_origin(
    os.environ.get("FRONTEND_URL", LOCAL_FRONTEND_ORIGIN), allow_localhost=True
)
WHATSAPP_INVITATION_ORIGIN = whatsapp_invitation_origin(FRONTEND_URL)
FRONTEND_ALLOWED_ORIGINS = _frontend_allowed_origins(
    FRONTEND_URL, os.environ.get("FRONTEND_ALLOWED_ORIGINS", "")
)
CORS_ALLOWED_ORIGINS = _cors_allowed_origins(FRONTEND_ALLOWED_ORIGINS)
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
EMAIL_FROM_ADDRESS = os.environ.get("EMAIL_FROM_ADDRESS", "")
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME") or "DACOT"
ORDERS_FRONTEND_URL = os.environ.get("ORDERS_FRONTEND_URL", "")

# ─── Module handoff (integration with external modules) ────────────────────────
HANDOFF_JWT_SECRET = os.environ.get("HANDOFF_JWT_SECRET", "")
HANDOFF_ISSUER = os.environ.get("HANDOFF_ISSUER", "dacot-hub")
HANDOFF_VERSION = 1
HANDOFF_MAX_TTL_SECONDS = 60
HANDOFF_AUDIENCE = {
    "orders": "dacot-orders",
    "kitchen": "dacot-kitchen",
    "inventory": "dacot-estoque",
}
ORDERS_ANALYTICS_AUDIENCE = "dacot-orders-analytics"
ORDERS_ANALYTICS_SCOPE = "analytics.revenue"
ORDERS_ANALYTICS_SUMMARY_SCOPE = "analytics.summary"
MODULE_ACCESS_KEYS = {
    "orders": orders_module_key(),
    "kitchen": os.environ.get("KITCHEN_MODULE_KEY", ""),
    # Independent from Pedidos; optional until inventory is explicitly enabled.
    "inventory": os.environ.get("INVENTORY_MODULE_KEY", ""),
}
VALID_HANDOFF_ROLES = {"admin", "manager", "waiter", "kitchen"}
MODULE_HANDOFF_ROLES = {
    "orders": VALID_HANDOFF_ROLES,
    "inventory": {"admin", "manager"},
}
INVENTORY_MODULE_KEY = "inventory"
INVENTORY_MODULE_ENABLED = os.environ.get("INVENTORY_MODULE_ENABLED", "false").strip().lower() in {
    "1", "true", "yes", "on",
}
HUB_ADMIN_ROLES = {"super_admin", "admin"}
ORDERS_DIRECT_LOGIN_VERSION = 1
ORDERS_DIRECT_LOGIN_WINDOW = timedelta(minutes=15)
ORDERS_DIRECT_LOGIN_ACCOUNT_LIMIT = 5
ORDERS_DIRECT_LOGIN_ORIGIN_LIMIT = 50

app = FastAPI(title="DACOT Hub API")
api_router = APIRouter(prefix="/api")

@app.middleware("http")
async def protect_reset_response(request: Request, call_next):
    response = await call_next(request)
    if (request.url.path in {"/reset-password", "/confirm-owner-email", "/confirm-owner-whatsapp",
                             "/api/auth/reset-password", "/api/auth/reset-password/context", "/api/auth/confirm-owner-email",
                             "/api/auth/confirm-owner-whatsapp", "/api/hub/whatsapp/pairing-code"}
            or request.url.path.startswith("/api/hub/whatsapp/account-switch")):
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
    return response

# ─── Types & Base Model ────────────────────────────────────────────────────────
def _validate_object_id(v: Any) -> str:
    if isinstance(v, ObjectId):
        return str(v)
    if isinstance(v, str) and ObjectId.is_valid(v):
        return v
    raise ValueError("Invalid ObjectId")

PyObjectId = Annotated[str, BeforeValidator(_validate_object_id)]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _orders_backend_url() -> str:
    """Return the exact service origin used only for Hub → Pedidos calls."""
    value = os.environ.get("ORDERS_BACKEND_URL", "").strip().rstrip("/")
    parsed = urlparse(value)
    is_local_development = (
        os.environ.get("APP_ENV", "").strip().lower() == "development"
        and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    )
    if (not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or "\\" in value
            or (parsed.scheme != "https" and not is_local_development)):
        raise HTTPException(503, "Integração com Pedidos indisponível")
    return value


def _orders_frontend_url() -> str:
    value = ORDERS_FRONTEND_URL.strip().rstrip("/")
    parsed = urlparse(value)
    is_local_development = (
        os.environ.get("APP_ENV", "").strip().lower() == "development"
        and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    )
    if (not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or "\\" in value
            or (parsed.scheme != "https" and not is_local_development)):
        raise HTTPException(503, "URL do frontend Pedidos não configurada")
    return value


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


# ─── Password / JWT ────────────────────────────────────────────────────────────
def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


async def _email_in_use(email: str, *, exclude_collection: Optional[str] = None,
                        exclude_id: Optional[ObjectId] = None) -> bool:
    """Cross-collection uniqueness: hub_users and tenant_users each already
    enforce their own unique email index, but nothing stopped the same email
    existing in both. Login resolves hub_users first, so such a collision
    would silently shadow the tenant_user, making it permanently unreachable.
    Called from every create/edit path in both collections."""
    if not email:
        return False
    hub_query: dict = {"email": email}
    tenant_query: dict = {"email": email}
    if exclude_collection == "hub_users" and exclude_id is not None:
        hub_query["_id"] = {"$ne": exclude_id}
    if exclude_collection == "tenant_users" and exclude_id is not None:
        tenant_query["_id"] = {"$ne": exclude_id}
    if await db.hub_users.find_one(hub_query):
        return True
    if await db.tenant_users.find_one(tenant_query):
        return True
    return False


def _set_browser_binding_cookie(response: Response, binding: str) -> None:
    """Cookie HttpOnly shared by browser tabs; it is not auth on its own."""
    response.set_cookie(BROWSER_COOKIE_NAME, binding, httponly=True, secure=True,
                        samesite="none", path="/")


def _expire_legacy_auth_cookies(response: Response) -> None:
    """JWT cookies are migration cleanup only and are never consulted for auth."""
    response.delete_cookie("access_token", path="/", secure=True, httponly=True, samesite="none")
    response.delete_cookie("refresh_token", path="/", secure=True, httponly=True, samesite="none")


def _security_version(doc: dict, field: str) -> Optional[int]:
    # A missing counter is the documented legacy version. An explicit null or
    # malformed counter is not evidence that version zero was never revoked.
    value = doc.get(field, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _version_increment_update(field: str, values: dict) -> list:
    """Atomically increment valid/missing counters; preserve invalid counters fail-closed."""
    ref = f"${field}"
    increment = {"$switch": {"branches": [
        {"case": {"$eq": [{"$type": ref}, "missing"]}, "then": 1},
        {"case": {"$in": [{"$type": ref}, ["int", "long"]]},
         "then": {"$cond": [{"$gte": [ref, 0]}, {"$add": [ref, 1]}, ref]}},
    ], "default": ref}}
    return [{"$set": {**{key: {"$literal": value} for key, value in values.items()},
                       field: increment}}]


async def _user_for_session(session: dict) -> dict:
    """Re-resolve authority from Mongo; session fields never grant a role."""
    ut = session.get("user_type")
    if ut not in {"staff", "restaurant"} or not ObjectId.is_valid(session.get("user_id", "")):
        raise HTTPException(401, "Sessão inválida")
    coll = db.hub_users if ut == "staff" else db.tenant_users
    user = await coll.find_one({"_id": ObjectId(session["user_id"])})
    if not user:
        raise HTTPException(401, "Usuário não encontrado")
    if ut == "staff" and (not user.get("active", True) or user.get("deleted_at")):
        raise HTTPException(401, "Usuário não encontrado")
    if ut == "restaurant" and (user.get("deleted_at") or user.get("status", "active") != "active" or user.get("password_reset_required")):
        raise HTTPException(401, "Usuário não encontrado")
    if ut == "restaurant":
        tenant = await db.tenants.find_one({"_id": ObjectId(user["tenant_id"])})
        if not tenant or tenant.get("deleted_at"):
            raise HTTPException(401, "Usuário não encontrado")
    user_version = _security_version(user, "token_version")
    session_version = _security_version(session, "user_token_version")
    if user_version is None or session_version is None or session_version != user_version:
        raise HTTPException(401, "Sessão expirada")
    user["_id"] = str(user["_id"])
    user.pop("password_hash", None)
    user["user_type"] = ut
    return user


async def _session_from_request(request: Request, *, require_access: bool) -> Optional[dict]:
    return await find_session(
        db,
        browser_binding=request.cookies.get(BROWSER_COOKIE_NAME),
        tab_session_id=request.headers.get(TAB_SESSION_HEADER),
        require_access=require_access,
    )


async def get_current_user(request: Request) -> dict:
    # Deliberately no JWT-cookie or Authorization bearer fallback: browser
    # authentication is fail-closed on the binding + per-tab session record.
    session = await _session_from_request(request, require_access=True)
    if not session:
        raise HTTPException(401, "Não autenticado")
    return await _user_for_session(session)


# ─── Authorization dependencies (two role scopes, never collapsed) ─────────────
async def get_staff_user(user: dict = Depends(get_current_user)) -> dict:
    """DACOT team only (super_admin/admin/viewer) — read access to the admin area."""
    if user.get("user_type") != "staff":
        raise HTTPException(403, "Acesso restrito à equipe DACOT")
    return user


async def get_staff_write(user: dict = Depends(get_staff_user)) -> dict:
    """DACOT team write access — viewer cannot modify anything."""
    if user.get("role") not in HUB_ADMIN_ROLES:
        raise HTTPException(403, "Permissão insuficiente para alterar dados")
    return user


async def get_super_admin(user: dict = Depends(get_staff_user)) -> dict:
    """Operations reserved for DACOT super-administrators."""
    if user.get("role") != "super_admin":
        raise HTTPException(403, "Permissão restrita a super administradores")
    return user


async def get_restaurant_user(user: dict = Depends(get_current_user)) -> dict:
    """Restaurant client — tenant_id always comes from the authenticated identity.
    Also gates on the tenant being operational: a suspended/inactive tenant loses
    all portal and handoff access immediately, even mid-session (this is checked
    on every request here, not just at login). The resolved tenant is attached
    so callers (portal_context, portal_launch_token) don't re-query it."""
    if user.get("user_type") != "restaurant" or not user.get("tenant_id"):
        raise HTTPException(403, "Acesso restrito a usuários de restaurante")
    tenant = await db.tenants.find_one({"_id": ObjectId(user["tenant_id"])})
    if not tenant or not _tenant_operational(tenant):
        raise HTTPException(403, "Restaurante suspenso ou inativo")
    if str(tenant.get("portal_owner_user_id") or "") != str(user["_id"]):
        raise HTTPException(403, "Acesso restrito ao proprietário do restaurante")
    user["tenant"] = tenant
    return user


async def get_restaurant_admin(user: dict = Depends(get_restaurant_user)) -> dict:
    """Tenant-scoped administration for the explicit portal owner only."""
    return user


# ─── Brute-force helpers ───────────────────────────────────────────────────────
LOGIN_RATE_WINDOW = timedelta(minutes=15)
LOGIN_ORIGIN_LIMIT = 50


async def _check_lockout(ip: str, email: str) -> None:
    since = (now_utc() - LOGIN_RATE_WINDOW).isoformat()
    cnt = await db.login_attempts.count_documents({
        "ip": ip, "created_at": {"$gt": since}, "success": False
    })
    if cnt >= LOGIN_ORIGIN_LIMIT:
        raise HTTPException(429, "Muitas tentativas desta origem. Tente novamente em 15 minutos.")


async def _record_attempt(ip: str, email: str, success: bool) -> None:
    await db.login_attempts.insert_one({
        "identifier": f"{ip}:{email}", "email": email, "success": success,
        "ip": ip,
        "created_at": now_utc().isoformat(),
    })


# ─── Activity log helper ───────────────────────────────────────────────────────
async def log_activity(*, actor_id: str, actor_name: str, action: str,
                       target_type: str, target_id: Optional[str] = None,
                       tenant_id: Optional[str] = None, metadata: Optional[dict] = None):
    """Persist an audit event without copying credentials or reset material."""
    await db.activity_log.insert_one({
        "actor_id": actor_id, "actor_name": actor_name, "action": action,
        "target_type": target_type, "target_id": target_id,
        "tenant_id": tenant_id, "metadata": metadata or {},
        "created_at": now_utc().isoformat(),
    })


# ─── Email (reset) ─────────────────────────────────────────────────────────────
async def send_password_reset_email(to_email: str, token: str, validity_hours: int = 24) -> bool:
    # Isolated integration tests generate a one-time credential but must never
    # call an external mail provider. This flag is only accepted in the local
    # development configuration created by the P0 harness.
    if os.environ.get("APP_ENV") == "development" and os.environ.get("DACOT_LOCAL_INTEGRATION") == "1":
        return True
    return await _send_password_reset_email(
        to_email,
        token,
        frontend_url=FRONTEND_URL,
        resend_api_key=RESEND_API_KEY,
        email_from_address=EMAIL_FROM_ADDRESS,
        email_from_name=EMAIL_FROM_NAME, validity_hours=validity_hours,
    )


async def send_orders_first_access_email(to_email: str, token: str) -> bool:
    if os.environ.get("APP_ENV") == "development" and os.environ.get("DACOT_LOCAL_INTEGRATION") == "1":
        return True
    return await _send_orders_first_access_email(
        to_email, token, orders_frontend_url=_orders_frontend_url(),
        resend_api_key=RESEND_API_KEY, email_from_address=EMAIL_FROM_ADDRESS,
        email_from_name=EMAIL_FROM_NAME,
    )


async def send_owner_email_confirmation(to_email: str, token: str) -> bool:
    if os.environ.get("APP_ENV") == "development" and os.environ.get("DACOT_LOCAL_INTEGRATION") == "1":
        return True
    return await _send_owner_email_confirmation(
        to_email, token, frontend_url=FRONTEND_URL, resend_api_key=RESEND_API_KEY,
        email_from_address=EMAIL_FROM_ADDRESS, email_from_name=EMAIL_FROM_NAME,
    )


# ─── Auth Models ───────────────────────────────────────────────────────────────
def _canonical_contact_identifier(value: str) -> tuple[str, str]:
    """Normalize a login/recovery contact without accepting an unconfirmed phone.

    E-mail remains the only identifier for DACOT staff.  Restaurant owners may
    also use a Brazilian mobile number, but authorization below still requires
    its confirmed binding to that same owner.
    """
    candidate = (value or "").strip()
    if "@" in candidate:
        return "email", candidate.lower()
    try:
        return "phone", normalize_brazilian_mobile(candidate)
    except ValueError:
        return "invalid", ""


class LoginIn(BaseModel):
    # `email` remains accepted for existing clients. New clients use the
    # neutral identifier field, which can also be a confirmed WhatsApp mobile.
    email: Optional[EmailStr] = None
    identifier: Optional[str] = Field(default=None, min_length=3, max_length=320)
    password: str

    @model_validator(mode="after")
    def require_exactly_one_identifier(self):
        if bool(self.email) == bool(self.identifier):
            raise ValueError("Informe um e-mail ou WhatsApp")
        return self


class OrdersDirectLoginIn(BaseModel):
    """The private Pedidos-to-HUB credential contract accepts no other fields."""
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class ForgotIn(BaseModel):
    email: Optional[EmailStr] = None
    identifier: Optional[str] = Field(default=None, min_length=3, max_length=320)
    channel: str = "email"

    @model_validator(mode="after")
    def require_exactly_one_identifier(self):
        if bool(self.email) == bool(self.identifier):
            raise ValueError("Informe um e-mail ou WhatsApp")
        return self


class WhatsAppPairingCodeIn(BaseModel):
    phone: str = Field(min_length=10, max_length=32)
    password: str = Field(min_length=1, max_length=256)


class WhatsAppAccountSwitchStartIn(BaseModel):
    phone: str = Field(min_length=10, max_length=32)
    password: str = Field(min_length=1, max_length=256)
    confirm: bool = False


class WhatsAppAccountSwitchPromoteIn(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    confirm: bool = False

class ResetIn(BaseModel):
    token: str
    password: str = Field(min_length=6)


class ResetPasswordContextIn(BaseModel):
    token: str


async def _issue_password_reset(user_id: str, email: Optional[str], user_type: str, *, first_access: bool = False,
                                phone_binding_version: Optional[str] = None,
                                expires_in: Optional[timedelta] = None,
                                owner_transfer_id: Optional[str] = None) -> str:
    """Create the existing one-time reset credential without exposing it."""
    raw = secrets.token_urlsafe(32)
    generation = secrets.token_urlsafe(32)
    coll = db.tenant_users if user_type == "restaurant" else db.hub_users
    query = {"_id": ObjectId(user_id), "deleted_at": None}
    if phone_binding_version is not None:
        query["$or"] = [
            {"phone_binding_version": phone_binding_version},
            {"whatsapp_binding_version": phone_binding_version},  # legacy data only
        ]
        query["status"] = "active"
    changed = await coll.update_one(
        query,
        {"$set": {"password_reset_generation": generation}},
    )
    if changed.matched_count != 1:
        raise HTTPException(400, "Não foi possível preparar a redefinição")
    await db.password_reset_tokens.insert_one({
        "token_hash": hashlib.sha256(raw.encode()).hexdigest(),
        # Kept as the legacy field name for existing tokens. It is blank only
        # for a WhatsApp-only owner, whose token is bound to the confirmed
        # mobile version below rather than to an invented e-mail address.
        "user_id": user_id, "email": email or "", "user_type": user_type,
        "generation": generation,
        "phone_binding_version": phone_binding_version,
        # A continuation after proof of WhatsApp possession is deliberately
        # shorter than a normal first-access invite.  It is still consumed only
        # when the password is changed, so reopening its URL is safe until then.
        "owner_transfer_id": owner_transfer_id,
        "first_access": first_access,
        "used": False, "expires_at": now_utc() + (expires_in or timedelta(days=30 if first_access else 1)),
        "created_at": now_utc(),
    })
    return raw


async def _complete_pending_owner_transfer(*, transfer_id: str, new_owner: dict) -> None:
    """Atomically move the portal pointer only after the new owner is activated.

    The conditional update is the authority boundary: a stale/cancelled transfer
    cannot overwrite a newer portal owner even if a first-access token survives.
    """
    if not ObjectId.is_valid(transfer_id):
        raise HTTPException(400, "Transferência inválida ou expirada")
    transfer = await db.owner_transfers.find_one({
        "_id": ObjectId(transfer_id), "new_owner_user_id": str(new_owner["_id"]),
        "state": "pending", "whatsapp_confirmed_at": {"$exists": True},
    })
    if not transfer:
        raise HTTPException(400, "Transferência inválida ou expirada")
    phone = new_owner.get("phone_number")
    if not phone:
        raise HTTPException(400, "Transferência inválida ou expirada")
    now = now_utc().isoformat()
    moved = await db.tenants.update_one(
        {"_id": ObjectId(transfer["tenant_id"]), "deleted_at": None,
         "portal_owner_user_id": transfer["previous_owner_user_id"]},
        {"$set": {"portal_owner_user_id": str(new_owner["_id"]),
                  "owner_name": new_owner["name"], "mobile_phone": phone,
                  "phone_user_id": str(new_owner["_id"]),
                  "portal_owner_assigned_at": now, "portal_owner_assigned_by": "owner-transfer",
                  "updated_at": now}},
    )
    if moved.matched_count != 1:
        raise HTTPException(409, "A transferência não pode mais ser concluída")
    await db.owner_transfers.update_one(
        {"_id": transfer["_id"], "state": "pending"},
        {"$set": {"state": "completed", "completed_at": now_utc()}},
    )
    await db.tenant_users.update_one(
        {"_id": ObjectId(transfer["previous_owner_user_id"]), "tenant_id": transfer["tenant_id"]},
        _version_increment_update("token_version", {"portal_owner_revoked_at": now}),
    )
    await revoke_user_sessions(db, user_id=transfer["previous_owner_user_id"], user_type="restaurant",
                               reason="portal_owner_transferred")
    await log_activity(actor_id=str(new_owner["_id"]), actor_name=new_owner.get("name", "Proprietário"),
                       action="tenant.portal_owner_transfer_completed", target_type="tenant",
                       target_id=transfer["tenant_id"], tenant_id=transfer["tenant_id"], metadata={})


async def _send_whatsapp_reset(number: str, token: str, purpose: str, *, tenant_id: Optional[str] = None):
    request_id = hashlib.sha256(token.encode()).hexdigest()
    provider = WhatsAppDeliveryProvider(
        service_url=os.environ.get("WHATSAPP_SERVICE_URL", ""),
        service_key=os.environ.get("WHATSAPP_SERVICE_SECRET", ""),
        frontend_url=WHATSAPP_INVITATION_ORIGIN,
        ca_file=os.environ.get("WHATSAPP_SERVICE_CA_FILE") or None,
        service_transport=os.environ.get("WHATSAPP_SERVICE_TRANSPORT", "https"),
    )
    try:
        result = await provider.send(number=number, token=token, purpose=purpose, request_id=request_id)
    except Exception:
        # Delivery errors must not roll back a tenant or expose provider details.
        logger.warning("whatsapp_delivery_result tenant_id=%s purpose=%s request_id=%s provider=whatsapp-service state=network_error",
                       tenant_id or "none", purpose, request_id)
        return DeliveryResult.NETWORK_ERROR
    logger.info(
        "whatsapp_delivery_result tenant_id=%s purpose=%s request_id=%s provider=whatsapp-service state=%s",
        tenant_id or "none", purpose, request_id, result.value,
    )
    return result


def _pairing_self_service_enabled() -> bool:
    return os.environ.get("WHATSAPP_PAIRING_SELF_SERVICE_ENABLED", "false").strip().lower() == "true"


async def _allow_pairing_code_request(actor_id: str) -> bool:
    now = now_utc()
    bucket = int(now.timestamp()) // 900
    try:
        for scope, identity, limit in (("global", "all", 6), ("actor", actor_id, 2)):
            key = hashlib.sha256(f"whatsapp-pairing:{scope}:{identity}:{bucket}".encode()).hexdigest()
            doc = await db.whatsapp_pairing_requests.find_one_and_update(
                {"_id": key}, {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            if doc["count"] > limit:
                return False
        return True
    except PyMongoError:
        logger.warning("whatsapp_pairing_rate_limiter_unavailable")
        return False


async def _request_gateway_pairing_code(number: str, request_id: str) -> Optional[str]:
    provider = WhatsAppPairingProvider(
        service_url=os.environ.get("WHATSAPP_SERVICE_URL", ""),
        service_key=os.environ.get("WHATSAPP_PAIRING_SERVICE_SECRET", ""),
        ca_file=os.environ.get("WHATSAPP_SERVICE_CA_FILE") or None,
        service_transport=os.environ.get("WHATSAPP_SERVICE_TRANSPORT", "https"),
    )
    return (await provider.request_code(number=number, request_id=request_id)).code


async def _get_whatsapp_integration_status():
    provider = WhatsAppStatusProvider(
        service_url=os.environ.get("WHATSAPP_SERVICE_URL", ""),
        service_key=os.environ.get("WHATSAPP_SERVICE_SECRET", ""),
        ca_file=os.environ.get("WHATSAPP_SERVICE_CA_FILE") or None,
        service_transport=os.environ.get("WHATSAPP_SERVICE_TRANSPORT", "https"),
    )
    return await provider.get_status(request_id=secrets.token_urlsafe(24))


def _account_switch_provider() -> WhatsAppAccountSwitchProvider:
    return WhatsAppAccountSwitchProvider(
        service_url=os.environ.get("WHATSAPP_SERVICE_URL", ""),
        service_key=os.environ.get("WHATSAPP_ACCOUNT_SWITCH_SERVICE_SECRET", ""),
        ca_file=os.environ.get("WHATSAPP_SERVICE_CA_FILE") or None,
        service_transport=os.environ.get("WHATSAPP_SERVICE_TRANSPORT", "https"),
    )


def _account_switch_enabled() -> bool:
    return len(os.environ.get("WHATSAPP_ACCOUNT_SWITCH_SERVICE_SECRET", "")) >= 32


def _require_frontend_origin(request: Request) -> None:
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin or origin not in FRONTEND_ALLOWED_ORIGINS:
        raise HTTPException(403, "Origem não autorizada")


async def _allow_account_switch_request(actor_id: str, action: str = "start") -> bool:
    if action not in {"start", "code"}:
        return False
    now = now_utc()
    bucket = int(now.timestamp()) // 900
    try:
        for scope, identity, limit in (("global", "all", 8), ("actor", actor_id, 3)):
            key = hashlib.sha256(f"whatsapp-account-switch:{action}:{scope}:{identity}:{bucket}".encode()).hexdigest()
            doc = await db.whatsapp_account_switch_rate.find_one_and_update(
                {"_id": key}, {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            if doc["count"] > limit:
                return False
        return True
    except PyMongoError:
        logger.warning("whatsapp_account_switch_rate_limiter_unavailable")
        return False


async def _owned_account_switch(actor_id: str) -> Optional[dict]:
    operation = await db.whatsapp_account_switches.find_one({"_id": "global"})
    if not operation or operation.get("actor_id") != actor_id or operation.get("expires_at", now_utc()) <= now_utc():
        return None
    return operation


@api_router.get("/hub/whatsapp/status")
async def whatsapp_integration_status(response: Response, _user: dict = Depends(get_super_admin)):
    status = await _get_whatsapp_integration_status()
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {
        "connection_state": status.connection_state if status.gateway_reachable else "unavailable",
        "gateway_reachable": status.gateway_reachable,
        "pairing_enabled": bool(status.gateway_reachable and status.pairing_enabled
                                 and _pairing_self_service_enabled()),
        "pairing_self_service_enabled": bool(status.gateway_reachable and status.pairing_enabled
                                              and _pairing_self_service_enabled()),
        "connected_account_phone": status.connected_account_phone if status.gateway_reachable else None,
        "account_switch_available": bool(status.gateway_reachable and _account_switch_enabled()
                                          and status.account_switch_available),
    }


@api_router.get("/hub/whatsapp/outbound-diagnostics")
async def whatsapp_outbound_diagnostics(response: Response, trace: Optional[str] = None,
                                        _user: dict = Depends(get_super_admin)):
    if trace is not None and not re.fullmatch(r"[a-f0-9]{16}", trace):
        raise HTTPException(400, "Identificador de diagnóstico inválido")
    provider = WhatsAppStatusProvider(
        service_url=os.environ.get("WHATSAPP_SERVICE_URL", ""),
        service_key=os.environ.get("WHATSAPP_SERVICE_SECRET", ""),
        ca_file=os.environ.get("WHATSAPP_SERVICE_CA_FILE") or None,
        service_transport=os.environ.get("WHATSAPP_SERVICE_TRANSPORT", "https"),
    )
    result = await provider.get_diagnostics(request_id=secrets.token_urlsafe(24), trace=trace)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if result is None:
        raise HTTPException(503, "Diagnóstico indisponível")
    return result


@api_router.get("/hub/whatsapp/own-device-sync-diagnostics")
async def whatsapp_own_device_sync_diagnostics(response: Response, _user: dict = Depends(get_super_admin)):
    provider = WhatsAppStatusProvider(
        service_url=os.environ.get("WHATSAPP_SERVICE_URL", ""),
        service_key=os.environ.get("WHATSAPP_SERVICE_SECRET", ""),
        ca_file=os.environ.get("WHATSAPP_SERVICE_CA_FILE") or None,
        service_transport=os.environ.get("WHATSAPP_SERVICE_TRANSPORT", "https"),
    )
    result = await provider.get_own_device_sync_diagnostics(request_id=secrets.token_urlsafe(24))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if result is None:
        raise HTTPException(503, "Diagnóstico indisponível")
    return result


@api_router.post("/hub/whatsapp/pairing-code")
async def request_whatsapp_pairing_code(payload: WhatsAppPairingCodeIn, response: Response,
                                        user: dict = Depends(get_super_admin)):
    if not _pairing_self_service_enabled():
        raise HTTPException(404, "Indisponível")
    current = await db.hub_users.find_one(
        {"_id": ObjectId(user["_id"]), "active": True, "deleted_at": None},
        {"password_hash": 1, "name": 1},
    )
    if not current or not verify_password(payload.password, current.get("password_hash", "")):
        raise HTTPException(401, "Não foi possível confirmar a identidade")
    try:
        phone = normalize_brazilian_mobile(payload.phone)
    except ValueError:
        raise HTTPException(400, "Número móvel brasileiro inválido") from None
    if not await _allow_pairing_code_request(user["_id"]):
        raise HTTPException(429, "Tente novamente mais tarde")
    code = await _request_gateway_pairing_code(phone, secrets.token_urlsafe(24))
    if not code:
        raise HTTPException(503, "Pareamento temporariamente indisponível")
    await log_activity(
        actor_id=user["_id"], actor_name=current.get("name", ""),
        action="whatsapp_gateway.pairing_code_requested", target_type="whatsapp_gateway",
        metadata={"channel": "pairing_code"},
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"code": code}


@api_router.post("/hub/whatsapp/account-switch")
async def start_whatsapp_account_switch(payload: WhatsAppAccountSwitchStartIn, request: Request, response: Response,
                                         user: dict = Depends(get_super_admin)):
    _require_frontend_origin(request)
    if not _account_switch_enabled() or not payload.confirm:
        raise HTTPException(404, "Indisponível")
    if not await _allow_account_switch_request(user["_id"]):
        raise HTTPException(429, "Tente novamente mais tarde")
    current = await db.hub_users.find_one({"_id": ObjectId(user["_id"]), "active": True, "deleted_at": None},
                                          {"password_hash": 1, "name": 1})
    if not current or not verify_password(payload.password, current.get("password_hash", "")):
        raise HTTPException(401, "Não foi possível confirmar a identidade")
    try:
        number = normalize_brazilian_mobile(payload.phone)
    except ValueError:
        raise HTTPException(400, "Número móvel brasileiro inválido") from None
    operation_id = secrets.token_hex(24)
    now = now_utc()
    record = {"_id": "global", "operation_id": operation_id, "actor_id": user["_id"], "state": "preparing",
              "created_at": now, "updated_at": now, "expires_at": now + timedelta(minutes=10)}
    try:
        existing = await db.whatsapp_account_switches.find_one_and_update(
            {"_id": "global", "$or": [{"expires_at": {"$lte": now}},
                                           {"state": {"$in": ["failed", "cancelled", "expired", "promoted"]}}]},
            {"$set": record}, upsert=True, return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        raise HTTPException(409, "Já existe uma troca de conta em andamento") from None
    if existing.get("operation_id") != operation_id:
        raise HTTPException(409, "Já existe uma troca de conta em andamento")
    result = await _account_switch_provider().prepare(operation_id=operation_id, number=number,
                                                       request_id=secrets.token_urlsafe(24))
    if not result.available:
        await db.whatsapp_account_switches.update_one({"_id": "global", "operation_id": operation_id},
                                                      {"$set": {"state": "failed", "updated_at": now_utc()}})
        raise HTTPException(503, "Troca de conta temporariamente indisponível")
    await db.whatsapp_account_switches.update_one({"_id": "global", "operation_id": operation_id},
                                                  {"$set": {"state": result.state, "updated_at": now_utc()}})
    await log_activity(actor_id=user["_id"], actor_name=current.get("name", ""),
                       action="whatsapp_account_switch_started", target_type="whatsapp_gateway",
                       metadata={"operation": "account_switch"})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"operation_id": operation_id, "state": result.state, "expires_at": result.expires_at}


@api_router.get("/hub/whatsapp/account-switch/{operation_id}")
async def whatsapp_account_switch_status(operation_id: str, response: Response,
                                         user: dict = Depends(get_super_admin)):
    operation = await _owned_account_switch(user["_id"])
    if not operation or operation.get("operation_id") != operation_id:
        raise HTTPException(404, "Operação não encontrada")
    result = await _account_switch_provider().status(operation_id=operation_id, request_id=secrets.token_urlsafe(24))
    if result.available:
        await db.whatsapp_account_switches.update_one({"_id": "global", "operation_id": operation_id},
                                                      {"$set": {"state": result.state, "updated_at": now_utc()}})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"state": result.state if result.available else "unavailable",
            "expires_at": operation["expires_at"].isoformat()}


@api_router.post("/hub/whatsapp/account-switch/{operation_id}/code")
async def whatsapp_account_switch_code(operation_id: str, request: Request, response: Response,
                                       user: dict = Depends(get_super_admin)):
    _require_frontend_origin(request)
    operation = await _owned_account_switch(user["_id"])
    if not operation or operation.get("operation_id") != operation_id:
        raise HTTPException(404, "Operação não encontrada")
    if not await _allow_account_switch_request(user["_id"], "code"):
        raise HTTPException(429, "Tente novamente mais tarde")
    result = await _account_switch_provider().code(operation_id=operation_id, request_id=secrets.token_urlsafe(24))
    if not result.available or not result.code:
        raise HTTPException(409, "Código indisponível")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"code": result.code, "state": result.state}


@api_router.post("/hub/whatsapp/account-switch/{operation_id}/cancel")
async def cancel_whatsapp_account_switch(operation_id: str, request: Request, response: Response,
                                         user: dict = Depends(get_super_admin)):
    _require_frontend_origin(request)
    operation = await _owned_account_switch(user["_id"])
    if not operation or operation.get("operation_id") != operation_id:
        raise HTTPException(404, "Operação não encontrada")
    result = await _account_switch_provider().cancel(operation_id=operation_id, request_id=secrets.token_urlsafe(24))
    if not result.available:
        raise HTTPException(409, "Cancelamento indisponível")
    await db.whatsapp_account_switches.update_one({"_id": "global", "operation_id": operation_id},
                                                  {"$set": {"state": "cancelled", "updated_at": now_utc()}})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"state": "cancelled"}


@api_router.post("/hub/whatsapp/account-switch/{operation_id}/promote")
async def promote_whatsapp_account_switch(operation_id: str, payload: WhatsAppAccountSwitchPromoteIn,
                                          request: Request, response: Response,
                                          user: dict = Depends(get_super_admin)):
    _require_frontend_origin(request)
    operation = await _owned_account_switch(user["_id"])
    if not operation or operation.get("operation_id") != operation_id or not payload.confirm:
        raise HTTPException(404, "Operação não encontrada")
    current = await db.hub_users.find_one({"_id": ObjectId(user["_id"]), "active": True, "deleted_at": None},
                                          {"password_hash": 1, "name": 1})
    if not current or not verify_password(payload.password, current.get("password_hash", "")):
        raise HTTPException(401, "Não foi possível confirmar a identidade")
    result = await _account_switch_provider().promote(operation_id=operation_id, request_id=secrets.token_urlsafe(24))
    if result.state != "promoted":
        raise HTTPException(409, "A conta ainda não está pronta para substituição")
    await db.whatsapp_account_switches.update_one({"_id": "global", "operation_id": operation_id},
                                                  {"$set": {"state": "promoted", "updated_at": now_utc()}})
    await log_activity(actor_id=user["_id"], actor_name=current.get("name", ""),
                       action="whatsapp_account_switch_promoted", target_type="whatsapp_gateway",
                       metadata={"operation": "account_switch"})
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {"state": "promoted"}


def _recovery_client_ip(request: Request) -> str:
    """Trust forwarded client addresses only from explicitly trusted proxies."""
    try:
        peer = ipaddress.ip_address(request.client.host)
        networks = [ipaddress.ip_network(value.strip()) for value in
                    os.environ.get("RECOVERY_TRUSTED_PROXY_CIDRS", "").split(",") if value.strip()]
        if not any(peer in network for network in networks):
            return peer.compressed
        hops = [ipaddress.ip_address(value.strip()) for value in request.headers.get("x-forwarded-for", "").split(",") if value.strip()]
        if len(hops) > 20:
            return "unknown"
        for hop in reversed(hops):
            if not any(hop in network for network in networks):
                return hop.compressed
        return peer.compressed
    except (ValueError, AttributeError):
        return "unknown"


def _client_ip(request: Request) -> str:
    # Login and recovery must apply the same explicit proxy trust policy.
    return _recovery_client_ip(request)


@api_router.post("/auth/login")
async def login(payload: LoginIn, request: Request, response: Response):
    supplied_identifier = payload.identifier or str(payload.email)
    identifier_kind, identifier = _canonical_contact_identifier(supplied_identifier)
    ip = _client_ip(request)
    # Staff keep their e-mail-only login. Restaurant portal owners can use an
    # e-mail or a confirmed WhatsApp mobile bound to their identity.
    user = await db.hub_users.find_one({"email": identifier}) if identifier_kind == "email" else None
    ut = "staff" if user else "restaurant"
    if not user:
        restaurant_query = {"email": identifier} if identifier_kind == "email" else {
            "$or": [{"phone_number": identifier}, {"whatsapp_number": identifier}]
        }
        user = await db.tenant_users.find_one(restaurant_query) if identifier_kind != "invalid" else None
    valid = bool(user) and bool(user.get("password_hash")) and verify_password(payload.password, user["password_hash"])
    if valid and _security_version(user, "token_version") is None:
        valid = False
    if valid and ut == "staff" and (not user.get("active", True) or user.get("deleted_at")):
        valid = False
    if valid and ut == "restaurant" and (user.get("deleted_at") or user.get("status", "active") != "active" or user.get("password_reset_required")):
        valid = False
    if valid and ut == "restaurant":
        tenant = await db.tenants.find_one({"_id": ObjectId(user["tenant_id"])})
        if not tenant or tenant.get("deleted_at"):
            valid = False
    tenant = None
    if valid and ut == "restaurant":
        tenant = await db.tenants.find_one({"_id": ObjectId(user["tenant_id"])}) if user.get("tenant_id") else None
        # A restaurant account tied to a suspended/inactive tenant is treated
        # the same as an inactive user — no session is issued.
        if not tenant or not _tenant_operational(tenant):
            valid = False
        elif str(tenant.get("portal_owner_user_id") or "") != str(user["_id"]):
            valid = False
        elif identifier_kind == "phone" and (str(tenant.get("phone_user_id") or tenant.get("whatsapp_user_id") or "")
                                               != str(user["_id"])):
            # A value typed in the registration form is never a login factor.
            # It becomes one only after the holder completes confirmation.
            valid = False
    if not valid:
        await _check_lockout(ip, identifier or supplied_identifier)
        await _record_attempt(ip, identifier or supplied_identifier, False)
        raise HTTPException(401, "Contato ou senha inválidos")
    coll = db.hub_users if ut == "staff" else db.tenant_users
    await coll.update_one({"_id": user["_id"]}, {"$set": {"last_login_at": now_utc().isoformat()}})
    uid = str(user["_id"])
    ver = _security_version(user, "token_version")
    tab_session_id = request.headers.get(TAB_SESSION_HEADER)
    if not tab_session_id:
        raise HTTPException(400, "Identificador da aba ausente")
    if not valid_tab_session_id(tab_session_id):
        raise HTTPException(400, "Identificador da aba inválido")
    browser_binding = request.cookies.get(BROWSER_COOKIE_NAME)
    if not browser_binding:
        browser_binding = new_browser_binding()
        _set_browser_binding_cookie(response, browser_binding)
    await create_session(
        db, browser_binding=browser_binding, tab_session_id=tab_session_id,
        user_id=uid, user_type=ut, user_token_version=ver,
    )
    # Existing browser JWTs are deliberately not a fallback after migration.
    _expire_legacy_auth_cookies(response)
    await log_activity(actor_id=uid, actor_name=user.get("name", identifier),
                       action="hub_user.login" if ut == "staff" else "restaurant_user.login",
                       target_type=ut, target_id=uid,
                       tenant_id=user.get("tenant_id") if ut == "restaurant" else None)
    out = {"id": uid, "email": user.get("email") or user.get("phone_number") or "", "name": user.get("name"),
           "role": user.get("role", "admin" if ut == "staff" else "waiter"),
           "user_type": ut}
    if ut == "restaurant":
        out["tenant_id"] = user.get("tenant_id")
        out["tenant_name"] = tenant["name"] if tenant else None
    return out


@api_router.post("/auth/logout")
async def logout(request: Request, response: Response):
    await revoke_session(
        db,
        browser_binding=request.cookies.get(BROWSER_COOKIE_NAME),
        tab_session_id=request.headers.get(TAB_SESSION_HEADER),
        reason="logout",
    )
    # Keep the browser binding: other tabs rely on it together with their own
    # opaque identifiers. Only obsolete, non-authoritative JWT cookies go away.
    _expire_legacy_auth_cookies(response)
    return {"ok": True}


@api_router.get("/auth/me")
async def me(user: dict = Depends(get_current_user)):
    out = {"id": user["_id"], "email": user["email"], "name": user.get("name"),
           "role": user.get("role", "admin" if user["user_type"] == "staff" else "waiter"),
           "user_type": user["user_type"]}
    if user["user_type"] == "restaurant":
        out["tenant_id"] = user.get("tenant_id")
        tenant = await db.tenants.find_one({"_id": ObjectId(user["tenant_id"])}) if user.get("tenant_id") else None
        out["tenant_name"] = tenant["name"] if tenant else None
    return out


@api_router.post("/auth/refresh")
async def refresh(request: Request, response: Response):
    session = await refresh_session(
        db,
        browser_binding=request.cookies.get(BROWSER_COOKIE_NAME),
        tab_session_id=request.headers.get(TAB_SESSION_HEADER),
    )
    if not session:
        raise HTTPException(401, "Sessão expirada")
    await _user_for_session(session)
    return {"ok": True}


GENERIC_RESET_RESPONSE = {"message": "Se a conta estiver cadastrada, um link de redefinição foi enviado."}


def _recovery_client_ip(request: Request) -> str:
    """Only trust forwarding data received directly from explicitly trusted proxies.

    Run Uvicorn with --no-proxy-headers so request.client remains the direct peer.
    """
    try:
        peer = ipaddress.ip_address(request.client.host)
        networks = [ipaddress.ip_network(value.strip()) for value in
                    os.environ.get("RECOVERY_TRUSTED_PROXY_CIDRS", "").split(",") if value.strip()]
        if not any(peer in network for network in networks):
            return peer.compressed
        hops = [ipaddress.ip_address(value.strip()) for value in request.headers.get("x-forwarded-for", "").split(",") if value.strip()]
        if len(hops) > 20:
            return "unknown"
        for hop in reversed(hops):
            if not any(hop in network for network in networks):
                return hop.compressed
        return peer.compressed
    except (ValueError, AttributeError):
        return "unknown"


async def _allow_recovery_request(identifier: str, ip: str) -> bool:
    """Shared, atomic counters and a sliding account cooldown; fail closed."""
    now = now_utc()
    bucket = int(now.timestamp()) // 900
    try:
        for scope, identity, limit in (("global", "all", 500), ("origin", ip, 20)):
            key = hashlib.sha256(f"{scope}:{identity}:{bucket}".encode()).hexdigest()
            doc = await db.password_reset_requests.find_one_and_update(
                {"_id": key}, {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            if doc["count"] > limit:
                return False
        key = hashlib.sha256(f"account:{identifier}".encode()).hexdigest()
        try:
            await db.password_reset_cooldowns.update_one(
                {"_id": key, "$or": [{"last_allowed": {"$lte": now - timedelta(minutes=15)}},
                                       {"last_allowed": {"$exists": False}}]},
                {"$set": {"last_allowed": now}}, upsert=True,
            )
        except DuplicateKeyError:
            return False
        return True
    except PyMongoError:
        logger.warning("password_recovery_rate_limiter_unavailable")
        return False


@api_router.post("/auth/forgot-password")
async def forgot(payload: ForgotIn, background_tasks: BackgroundTasks, request: Request):
    if payload.channel not in {"email", "whatsapp"}:
        raise HTTPException(400, "Canal inválido")
    supplied_identifier = payload.identifier or str(payload.email)
    identifier_kind, identifier = _canonical_contact_identifier(supplied_identifier)
    if not identifier or not await _allow_recovery_request(identifier or supplied_identifier, _recovery_client_ip(request)):
        return GENERIC_RESET_RESPONSE
    user = await db.hub_users.find_one({"email": identifier}) if identifier_kind == "email" else None
    ut = "staff" if user else "restaurant"
    tenant = None
    if not user:
        query = {"email": identifier} if identifier_kind == "email" else {
            "$or": [{"phone_number": identifier}, {"whatsapp_number": identifier}]
        }
        user = await db.tenant_users.find_one(query)
    if not user or user.get("deleted_at"):
        return GENERIC_RESET_RESPONSE
    if ut == "restaurant":
        tenant = await db.tenants.find_one({"_id": ObjectId(user["tenant_id"])})
        if not tenant or tenant.get("deleted_at"):
            return GENERIC_RESET_RESPONSE
    if payload.channel == "whatsapp":
        if ut != "restaurant":
            return GENERIC_RESET_RESPONSE
        phone_user_id = tenant.get("phone_user_id") or tenant.get("whatsapp_user_id")
        phone_number = user.get("phone_number") or user.get("whatsapp_number")
        phone_binding_version = user.get("phone_binding_version") or user.get("whatsapp_binding_version")
        if (ut != "restaurant" or user.get("status", "active") != "active"
                or phone_user_id != str(user["_id"])
                or not phone_number or not phone_binding_version
                or (identifier_kind == "phone" and phone_number != identifier)):
            return GENERIC_RESET_RESPONSE
        try:
            raw = await _issue_password_reset(str(user["_id"]), user.get("email"), ut,
                                              phone_binding_version=phone_binding_version)
        except HTTPException:
            return GENERIC_RESET_RESPONSE
        background_tasks.add_task(_send_whatsapp_reset, phone_number, raw, "recovery", tenant_id=user["tenant_id"])
    else:
        if not user.get("email"):
            return GENERIC_RESET_RESPONSE
        raw = await _issue_password_reset(str(user["_id"]), user["email"], ut)
        background_tasks.add_task(send_password_reset_email, user["email"], raw)
    return GENERIC_RESET_RESPONSE


@api_router.post("/auth/reset-password/context")
async def reset_password_context(payload: ResetPasswordContextIn):
    """Return only the presentation state for a valid, unconsumed reset credential."""
    h = hashlib.sha256(payload.token.encode()).hexdigest()
    doc = await db.password_reset_tokens.find_one(
        {"token_hash": h, "used": False, "expires_at": {"$gt": now_utc()}},
        {"first_access": 1},
    )
    if not doc:
        raise HTTPException(400, "Token inválido ou expirado")
    return {"first_access": bool(doc.get("first_access", False))}


@api_router.post("/auth/reset-password")
async def reset(payload: ResetIn):
    h = hashlib.sha256(payload.token.encode()).hexdigest()
    doc = await db.password_reset_tokens.find_one_and_update(
        {"token_hash": h, "used": False, "expires_at": {"$gt": now_utc()}},
        {"$set": {"used": True}},
    )
    if not doc:
        raise HTTPException(400, "Token inválido ou expirado")
    email = doc.get("email", "")
    user_type = doc.get("user_type")
    coll = db.tenant_users if user_type == "restaurant" else db.hub_users
    if user_type == "restaurant":
        restaurant_user = await db.tenant_users.find_one({"_id": ObjectId(doc["user_id"])})
        tenant = await db.tenants.find_one({"_id": ObjectId(restaurant_user["tenant_id"])}) if restaurant_user else None
        if not restaurant_user or restaurant_user.get("deleted_at") or not tenant or tenant.get("deleted_at"):
            raise HTTPException(400, "Token inválido ou expirado")
    user_query = {"_id": ObjectId(doc["user_id"]), "deleted_at": None}
    # Legacy credentials predate generations. They remain valid only until a
    # newer credential has been issued for that account.
    user_query["password_reset_generation"] = doc.get("generation")
    phone_binding_version = doc.get("phone_binding_version", doc.get("whatsapp_binding_version"))
    if phone_binding_version is not None:
        user_query["$or"] = [
            {"phone_binding_version": phone_binding_version},
            {"whatsapp_binding_version": phone_binding_version},  # legacy data only
        ]
        user_query["status"] = "active"
    changed = await coll.update_one(
        user_query,
        _version_increment_update("token_version", {
            "password_hash": hash_password(payload.password), "password_reset_required": False,
            "password_reset_generation": secrets.token_urlsafe(32),
        }),
    )
    if changed.matched_count != 1:
        raise HTTPException(400, "Token inválido ou expirado")
    if user_type == "restaurant" and doc.get("owner_transfer_id"):
        activated_owner = await db.tenant_users.find_one({"_id": ObjectId(doc["user_id"]),
                                                           "deleted_at": None, "status": "active"})
        if not activated_owner:
            raise HTTPException(400, "Token inválido ou expirado")
        await _complete_pending_owner_transfer(
            transfer_id=doc["owner_transfer_id"], new_owner=activated_owner,
        )
    await revoke_user_sessions(
        db, user_id=doc["user_id"], user_type=doc.get("user_type", "staff"), reason="password_reset"
    )
    if email:
        await db.login_attempts.delete_many({"email": email})
    return {"ok": True}


# ─── Tenant / Module models ────────────────────────────────────────────────────
class TenantIn(BaseModel):
    name: str
    owner_name: str
    email: Optional[EmailStr] = None
    phone: Optional[str] = ""
    mobile_phone: Optional[str] = ""
    whatsapp_phone: Optional[str] = None  # legacy request compatibility; never written
    status: str = "trial"
    address: Optional[str] = ""
    notes: Optional[str] = ""

    @field_validator("email", mode="before")
    @classmethod
    def empty_email_is_absent(cls, value):
        return None if isinstance(value, str) and not value.strip() else value


class TenantOnboardingIn(TenantIn):
    # Every newly created tenant must have one explicitly linked portal owner.
    # Retaining this field as Literal[True] gives legacy administrative callers
    # a clear validation error instead of silently recreating ownerless tenants.
    create_hub_access: Literal[True] = True
    access_channel: str = "email"

class TenantPatch(BaseModel):
    name: Optional[str] = None
    owner_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    mobile_phone: Optional[str] = None
    whatsapp_phone: Optional[str] = None  # legacy request compatibility; never written
    status: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None


class PortalOwnerIn(BaseModel):
    user_id: str


class PhoneBindingIn(BaseModel):
    user_id: str
    phone: str


class OwnerEmailChangeIn(BaseModel):
    email: EmailStr


class OwnerWhatsAppChangeIn(BaseModel):
    phone: str


class OwnerNameChangeIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class OwnerTransferIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    phone: str = Field(min_length=10, max_length=32)


class OwnerContactConfirmationIn(BaseModel):
    token: str = Field(min_length=32, max_length=256)


VALID_STATUS = {"active", "trial", "suspended", "inactive"}
# A tenant is operational (can log in, use the portal, or receive a handoff
# into an external module) only in "active"/"trial". "suspended"/"inactive"
# keep all Hub administration working (staff can still view/edit/toggle
# modules), but block anything that opens the tenant's own operational side.
TENANT_OPERATIONAL_STATUSES = {"active", "trial"}


def _tenant_operational(tenant: dict) -> bool:
    return not tenant.get("deleted_at") and tenant.get("status", "trial") in TENANT_OPERATIONAL_STATUSES


def _slug(name: str) -> str:
    import re, unicodedata
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    n = re.sub(r"[^a-zA-Z0-9]+", "-", n).strip("-").lower()
    return n or "tenant"


def _tenant_out(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "slug": doc.get("slug", ""),
        "owner_name": doc.get("owner_name", ""),
        "email": doc.get("email", ""),
        "phone": doc.get("phone", ""),
        "portal_owner_configured": bool(doc.get("portal_owner_user_id")),
        "mobile_phone": doc.get("mobile_phone", doc.get("whatsapp_phone", "")),
        "phone_user_id": doc.get("phone_user_id", doc.get("whatsapp_user_id")),
        "status": doc.get("status", "trial"),
        "address": doc.get("address", ""),
        "notes": doc.get("notes", ""),
        "created_at": doc.get("created_at"),
    }


def _new_tenant_doc(payload: TenantIn) -> dict:
    if payload.status not in VALID_STATUS:
        raise HTTPException(400, "Status inválido")
    try:
        raw_mobile = payload.mobile_phone or payload.whatsapp_phone or ""
        mobile_phone = normalize_brazilian_mobile(raw_mobile) if raw_mobile else ""
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "name": payload.name.strip(),
        "slug": _slug(payload.name),
        "owner_name": payload.owner_name.strip(),
        "email": str(payload.email).lower() if payload.email else "",
        "phone": payload.phone or "",
        "mobile_phone": mobile_phone,
        "status": payload.status,
        "address": payload.address or "",
        "notes": payload.notes or "",
        "created_at": now_utc().isoformat(),
        "updated_at": now_utc().isoformat(),
    }


# ─── Tenants ───────────────────────────────────────────────────────────────────
@api_router.get("/hub/tenants")
async def list_tenants(status: Optional[str] = None, q: Optional[str] = None,
                       _u: dict = Depends(get_staff_user)):
    query: dict = {"deleted_at": None}
    if status and status != "all":
        query["status"] = status
    if q:
        query["$or"] = [{"name": {"$regex": q, "$options": "i"}},
                        {"owner_name": {"$regex": q, "$options": "i"}},
                        {"email": {"$regex": q, "$options": "i"}}]
    docs = await db.tenants.find(query).sort("created_at", -1).to_list(500)
    out = []
    for d in docs:
        base = _tenant_out(d)
        tid = str(d["_id"])
        active_mods = await db.tenant_modules.count_documents({"tenant_id": tid, "active": True})
        users = await db.tenant_users.count_documents({"tenant_id": tid, "deleted_at": None})
        base["active_modules"] = active_mods
        base["users_count"] = users
        out.append(base)
    return out


async def _create_tenant_with_owner(payload: TenantOnboardingIn, background_tasks: BackgroundTasks,
                                    user: dict) -> dict:
    """Create a tenant and its one explicitly linked portal owner safely.

    Mongo deployments are not assumed to support transactions. All validation
    that does not require persistence happens first; if the new user cannot be
    created, only the tenant inserted by this request is compensated.
    """
    doc = _new_tenant_doc(payload)
    if payload.access_channel not in {"email", "whatsapp"}:
        raise HTTPException(400, "Canal inválido")
    if payload.access_channel == "whatsapp" and not doc["mobile_phone"]:
        raise HTTPException(400, "Telefone móvel do responsável é obrigatório para envio por WhatsApp")
    if doc["mobile_phone"]:
        doc["phone_audit"] = [{"action": "set", "actor_id": user["_id"], "at": now_utc().isoformat()}]
    # The commercial responsible and e-mail are the one authoritative portal
    # owner identity at onboarding.  Do not accept alternate access details:
    # that would create two competing identities for one new restaurant.
    access_name = payload.owner_name.strip()
    access_email = str(payload.email).lower() if payload.email else None
    if not access_name:
        raise HTTPException(400, "Nome do responsável é obrigatório")
    if payload.access_channel == "email" and not access_email:
        raise HTTPException(400, "E-mail do responsável é obrigatório para envio por e-mail")
    if access_email and await _email_in_use(access_email):
        raise HTTPException(409, "Já existe um usuário com este e-mail")

    inserted = await db.tenants.insert_one(doc)
    tid = str(inserted.inserted_id)
    doc["_id"] = inserted.inserted_id
    created_user_id: Optional[str] = None
    raw_reset: Optional[str] = None
    raw_whatsapp_confirmation: Optional[str] = None
    try:
        created_user_id = await _create_initial_tenant_manager(tid, access_name, access_email)
        owner_update = await db.tenants.update_one(
            {"_id": inserted.inserted_id, "portal_owner_user_id": {"$exists": False}},
            {"$set": {"portal_owner_user_id": created_user_id,
                      "portal_owner_assigned_at": now_utc().isoformat(),
                      "portal_owner_assigned_by": user["_id"]}},
        )
        if owner_update.matched_count != 1:
            raise HTTPException(409, "Proprietário do portal já está configurado")
        doc["portal_owner_user_id"] = created_user_id
        owner = await db.tenant_users.find_one({"_id": ObjectId(created_user_id), "tenant_id": tid, "deleted_at": None})
        if not owner:
            raise HTTPException(409, "Responsável não está disponível")
        if payload.access_channel == "whatsapp":
            # The mobile number remains only a tenant contact until its holder
            # follows a one-time confirmation link.  It cannot receive account
            # recovery merely because an administrator typed it in a form.
            raw_whatsapp_confirmation = await _create_owner_contact_confirmation(
                tid=tid, owner=owner, kind="whatsapp", proposed_value=doc["mobile_phone"],
                actor=user, first_access=True,
            )
        else:
            raw_reset = await _issue_password_reset(created_user_id, access_email, "restaurant", first_access=True)
        await log_activity(
            actor_id=user["_id"], actor_name=user.get("name", user["email"]),
            action="tenant.onboarded", target_type="tenant", target_id=tid, tenant_id=tid,
            metadata={"name": doc["name"], "initial_access_created": True,
                      "initial_access_user_id": created_user_id, "initial_access_role": "manager"},
        )
    except Exception:
        # This ID was created in this request and has no other dependencies yet.
        if created_user_id:
            await db.password_reset_tokens.delete_many({"user_id": created_user_id, "used": False})
            await db.tenant_users.delete_one({"_id": ObjectId(created_user_id), "tenant_id": tid})
        await db.tenants.delete_one({"_id": inserted.inserted_id})
        raise
    invitation = None
    if raw_whatsapp_confirmation:
        invitation = (await _send_whatsapp_reset(doc["mobile_phone"], raw_whatsapp_confirmation,
                                                  "contact_confirmation", tenant_id=tid)).value
    elif raw_reset:
        # E-mail has no later delivery callback. Do
        # the provider request before replying so the administrative UI can
        # distinguish a completed registration from a failed first-access
        # delivery. The identity and one-time token remain valid, allowing a
        # safe recovery request after the provider configuration is corrected.
        try:
            email_sent = await send_password_reset_email(access_email, raw_reset, 30 * 24)
        except Exception:
            logger.error("first_access_email_delivery_failed")
            email_sent = False
        invitation = "email_sent" if email_sent else "email_delivery_failed"
    return {**_tenant_out(doc), "active_modules": 0, "users_count": 1,
            "initial_access_created": True,
            "invitation": invitation}


@api_router.post("/hub/tenants")
async def create_tenant(payload: TenantIn, background_tasks: BackgroundTasks,
                        user: dict = Depends(get_super_admin)):
    """Compatibility route: every creation now follows the secure owner flow."""
    return await _create_tenant_with_owner(TenantOnboardingIn(**payload.model_dump()), background_tasks, user)


@api_router.post("/hub/tenants/onboard")
async def onboard_tenant(payload: TenantOnboardingIn, background_tasks: BackgroundTasks,
                         user: dict = Depends(get_super_admin)):
    return await _create_tenant_with_owner(payload, background_tasks, user)


@api_router.get("/hub/tenants/{tid}")
async def get_tenant(tid: str, _u: dict = Depends(get_staff_user)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    d = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not d:
        raise HTTPException(404, "Cliente não encontrado")
    phone_user_id = d.get("phone_user_id", d.get("whatsapp_user_id"))
    if phone_user_id and ObjectId.is_valid(phone_user_id):
        owner = await db.tenant_users.find_one({"_id": ObjectId(phone_user_id), "tenant_id": tid, "deleted_at": None})
        d["mobile_phone"] = (owner.get("phone_number") or owner.get("whatsapp_number", "")) if owner else ""
    base = _tenant_out(d)
    owner_id = d.get("portal_owner_user_id")
    if owner_id and ObjectId.is_valid(owner_id):
        portal_owner = await db.tenant_users.find_one({"_id": ObjectId(owner_id), "tenant_id": tid, "deleted_at": None})
        base["portal_owner_email"] = portal_owner.get("email") if portal_owner else None
        base["portal_owner_first_access_pending"] = bool(portal_owner and portal_owner.get("password_reset_required"))
    else:
        base["portal_owner_email"] = None
        base["portal_owner_first_access_pending"] = False
    base["active_modules"] = await db.tenant_modules.count_documents({"tenant_id": tid, "active": True})
    base["users_count"] = await db.tenant_users.count_documents({"tenant_id": tid, "deleted_at": None})
    return base


@api_router.put("/hub/tenants/{tid}/portal-owner")
async def assign_portal_owner(tid: str, payload: PortalOwnerIn, user: dict = Depends(get_super_admin)):
    """Assign the one explicitly-authorized restaurant portal owner."""
    if not ObjectId.is_valid(tid) or not ObjectId.is_valid(payload.user_id):
        raise HTTPException(404, "Cliente ou usuário não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    owner = await db.tenant_users.find_one({
        "_id": ObjectId(payload.user_id), "tenant_id": tid,
        "deleted_at": None, "status": "active",
    })
    if not owner:
        raise HTTPException(404, "Usuário ativo não encontrado neste restaurante")
    previous_owner_id = tenant.get("portal_owner_user_id")
    result = await db.tenants.update_one(
        {"_id": ObjectId(tid), "deleted_at": None},
        {"$set": {"portal_owner_user_id": payload.user_id,
                  "portal_owner_assigned_at": now_utc().isoformat(),
                  "portal_owner_assigned_by": user["_id"]}},
    )
    if result.matched_count != 1:
        raise HTTPException(404, "Cliente não encontrado")
    await log_activity(
        actor_id=user["_id"], actor_name=user.get("name", user["email"]),
        action="tenant.portal_owner_assigned", target_type="tenant", target_id=tid,
        tenant_id=tid, metadata={"previous_owner_configured": bool(previous_owner_id),
                                 "owner_user_id": payload.user_id},
    )
    return {"portal_owner_configured": True}


@api_router.patch("/hub/tenants/{tid}/owner-name")
async def update_portal_owner_name(tid: str, payload: OwnerNameChangeIn,
                                   user: dict = Depends(get_super_admin)):
    """Change only the display name of the current, explicitly linked owner."""
    tenant, owner = await _portal_owner_for_contact_change(tid)
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Nome do responsável é obrigatório")
    changed = await db.tenant_users.update_one(
        {"_id": owner["_id"], "tenant_id": tid, "deleted_at": None,
         "status": "active"},
        {"$set": {"name": name, "updated_at": now_utc().isoformat()}},
    )
    if changed.matched_count != 1:
        raise HTTPException(409, "Responsável não está disponível")
    await db.tenants.update_one(
        {"_id": tenant["_id"], "portal_owner_user_id": str(owner["_id"])},
        {"$set": {"owner_name": name, "updated_at": now_utc().isoformat()}},
    )
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.portal_owner_name_updated", target_type="tenant",
                       target_id=tid, tenant_id=tid, metadata={})
    return {"owner_name": name}


@api_router.post("/hub/tenants/{tid}/owner-first-access-invite")
async def resend_portal_owner_first_access(tid: str, user: dict = Depends(get_super_admin)):
    """Explicitly renew an expired first-access link without re-confirming WhatsApp."""
    tenant, owner = await _portal_owner_for_contact_change(tid)
    phone = owner.get("phone_number") or owner.get("whatsapp_number")
    version = owner.get("phone_binding_version") or owner.get("whatsapp_binding_version")
    if (not owner.get("password_reset_required") or tenant.get("phone_user_id") != str(owner["_id"])
            or not phone or not version):
        raise HTTPException(409, "O convite de primeiro acesso não está disponível para esta conta")
    if not await _owner_contact_confirmation_allowed(tid, "first_access"):
        raise HTTPException(429, "Muitas solicitações. Tente novamente mais tarde.")
    raw = await _issue_password_reset(str(owner["_id"]), owner.get("email"), "restaurant", first_access=True,
                                      phone_binding_version=version, expires_in=timedelta(hours=24))
    delivered = await _send_whatsapp_reset(phone, raw, "first_access", tenant_id=tid)
    if delivered is not DeliveryResult.ACCEPTED:
        raise HTTPException(503, "Não foi possível solicitar o convite de primeiro acesso")
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.portal_owner_first_access_renewed", target_type="tenant",
                       target_id=tid, tenant_id=tid, metadata={})
    return {"state": "first_access_sent"}


@api_router.post("/hub/tenants/{tid}/owner-transfer")
async def start_portal_owner_transfer(tid: str, payload: OwnerTransferIn,
                                      user: dict = Depends(get_super_admin)):
    """Create a pending, non-authoritative owner identity and invite it safely.

    The tenant continues to point to its current owner until the new person has
    proven control of the supplied WhatsApp number and completed first access.
    Existing accounts are intentionally not guessed or reused here.
    """
    tenant, previous = await _portal_owner_for_contact_change(tid)
    name, email = payload.name.strip(), str(payload.email).lower()
    if not name:
        raise HTTPException(400, "Nome do novo responsável é obrigatório")
    try:
        phone = normalize_brazilian_mobile(payload.phone)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if await _email_in_use(email):
        raise HTTPException(409, "Já existe uma conta com este e-mail")
    if await db.tenant_users.find_one({"$or": [{"phone_number": phone}, {"whatsapp_number": phone}],
                                       "deleted_at": None}):
        raise HTTPException(409, "Este WhatsApp já está vinculado a outra conta")
    now = now_utc()
    active_transfer = await db.owner_transfers.find_one({"tenant_id": tid, "state": "pending"})
    if active_transfer:
        raise HTTPException(409, "Já existe uma transferência de proprietário pendente")
    pending = {
        "tenant_id": tid, "name": name, "email": email, "role": "manager",
        "status": "active", "user_type": "restaurant",
        # A random unusable credential preserves the existing first-access
        # model; this account cannot log in while it is not the tenant owner.
        "password_hash": hash_password(secrets.token_urlsafe(32)),
        "password_reset_required": True, "token_version": 0,
        "created_at": now.isoformat(), "pending_owner_transfer": True,
    }
    try:
        inserted = await db.tenant_users.insert_one(pending)
    except DuplicateKeyError:
        raise HTTPException(409, "Já existe uma conta com este e-mail")
    transfer = {
        "tenant_id": tid, "previous_owner_user_id": str(previous["_id"]),
        "new_owner_user_id": str(inserted.inserted_id), "state": "pending",
        "requested_by": user["_id"], "created_at": now, "phone": phone,
    }
    confirmation_hash = None
    try:
        try:
            transfer_result = await db.owner_transfers.insert_one(transfer)
        except DuplicateKeyError:
            raise HTTPException(409, "Já existe uma transferência de proprietário pendente") from None
        transfer_id = str(transfer_result.inserted_id)
        raw = await _create_owner_contact_confirmation(
            tid=tid, owner={**pending, "_id": inserted.inserted_id}, kind="whatsapp",
            proposed_value=phone, actor=user, first_access=True, owner_transfer_id=transfer_id,
        )
        confirmation_hash = hashlib.sha256(raw.encode()).hexdigest()
        delivered = await _send_whatsapp_reset(phone, raw, "contact_confirmation", tenant_id=tid)
        if delivered is not DeliveryResult.ACCEPTED:
            raise HTTPException(503, "Não foi possível solicitar a confirmação pelo WhatsApp")
    except Exception:
        # The previous owner remains untouched. Compensate only records created
        # by this request so a retry cannot create ambiguous identities.
        await db.owner_transfers.delete_many({"tenant_id": tid, "new_owner_user_id": str(inserted.inserted_id),
                                              "state": "pending"})
        if confirmation_hash:
            await db.owner_contact_confirmations.delete_one({"token_hash": confirmation_hash, "used": False})
        await db.tenant_users.delete_one({"_id": inserted.inserted_id, "tenant_id": tid,
                                          "pending_owner_transfer": True})
        raise
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.portal_owner_transfer_requested", target_type="tenant",
                       target_id=tid, tenant_id=tid, metadata={})
    return {"state": "confirmation_requested", "transfer_id": transfer_id}


@api_router.delete("/hub/tenants/{tid}/owner-transfer/{transfer_id}")
async def cancel_portal_owner_transfer(tid: str, transfer_id: str,
                                       user: dict = Depends(get_super_admin)):
    """Cancel a pending transfer without touching the current owner or tenant."""
    if not ObjectId.is_valid(tid) or not ObjectId.is_valid(transfer_id):
        raise HTTPException(404, "Transferência não encontrada")
    transfer = await db.owner_transfers.find_one_and_update(
        {"_id": ObjectId(transfer_id), "tenant_id": tid, "state": "pending"},
        {"$set": {"state": "cancelled", "cancelled_at": now_utc(), "cancelled_by": user["_id"]}},
        return_document=ReturnDocument.BEFORE,
    )
    if not transfer:
        raise HTTPException(404, "Transferência pendente não encontrada")
    await db.owner_contact_confirmations.update_many(
        {"tenant_id": tid, "owner_user_id": transfer["new_owner_user_id"], "used": False},
        {"$set": {"superseded_at": now_utc()}},
    )
    await db.tenant_users.update_one(
        {"_id": ObjectId(transfer["new_owner_user_id"]), "tenant_id": tid,
         "pending_owner_transfer": True},
        _version_increment_update("token_version", {
            "status": "inactive", "password_reset_required": True,
            "password_reset_generation": secrets.token_urlsafe(32),
        }),
    )
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.portal_owner_transfer_cancelled", target_type="tenant",
                       target_id=tid, tenant_id=tid, metadata={})
    return {"state": "cancelled"}



OWNER_CONTACT_CONFIRMATION_TTL = timedelta(hours=24)


async def _owner_contact_confirmation_allowed(tid: str, kind: str) -> bool:
    """Small Mongo-backed rate limit for privileged channel-change requests."""
    now = now_utc()
    bucket = int(now.timestamp()) // 900
    key = hashlib.sha256(f"owner-contact:{tid}:{kind}:{bucket}".encode()).hexdigest()
    try:
        doc = await db.owner_contact_confirmation_requests.find_one_and_update(
            {"_id": key}, {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        return bool(doc and doc.get("count", 0) <= 5)
    except PyMongoError:
        logger.warning("owner_contact_confirmation_rate_limiter_unavailable")
        return False


async def _portal_owner_for_contact_change(tid: str) -> tuple[dict, dict]:
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    owner_id = tenant.get("portal_owner_user_id") if tenant else None
    if not tenant or not ObjectId.is_valid(owner_id or ""):
        raise HTTPException(409, "Proprietário do portal não está configurado")
    owner = await db.tenant_users.find_one({
        "_id": ObjectId(owner_id), "tenant_id": tid, "deleted_at": None, "status": "active",
    })
    if not owner:
        raise HTTPException(409, "Proprietário do portal não está disponível")
    return tenant, owner


async def _create_owner_contact_confirmation(*, tid: str, owner: dict, kind: str,
                                             proposed_value: str, actor: dict,
                                             first_access: bool = False,
                                             owner_transfer_id: Optional[str] = None) -> str:
    """Persist only a hash of a high-entropy confirmation credential.

    Existing channels stay authoritative until this credential is redeemed.
    Superseding an old pending request makes retries idempotent without
    granting a new channel early.
    """
    raw = secrets.token_urlsafe(32)
    now = now_utc()
    await db.owner_contact_confirmations.update_many(
        {"tenant_id": tid, "owner_user_id": str(owner["_id"]), "kind": kind,
         "used": False, "expires_at": {"$gt": now}},
        {"$set": {"superseded_at": now}},
    )
    await db.owner_contact_confirmations.insert_one({
        "token_hash": hashlib.sha256(raw.encode()).hexdigest(), "tenant_id": tid,
        "owner_user_id": str(owner["_id"]), "kind": kind,
        "proposed_value": proposed_value, "used": False,
        "expires_at": now + OWNER_CONTACT_CONFIRMATION_TTL, "created_at": now,
        "requested_by": actor["_id"], "first_access": first_access,
        "owner_transfer_id": owner_transfer_id,
    })
    return raw


@api_router.put("/hub/tenants/{tid}/owner-email")
async def request_owner_email_change(tid: str, payload: OwnerEmailChangeIn,
                                     user: dict = Depends(get_super_admin)):
    tenant, owner = await _portal_owner_for_contact_change(tid)
    email = str(payload.email).lower()
    if email == owner.get("email"):
        return {"state": "already_confirmed"}
    if await _email_in_use(email, exclude_collection="tenant_users", exclude_id=owner["_id"]):
        raise HTTPException(409, "Já existe um usuário com este e-mail")
    if not await _owner_contact_confirmation_allowed(tid, "email"):
        raise HTTPException(429, "Muitas solicitações. Tente novamente mais tarde.")
    raw = await _create_owner_contact_confirmation(
        tid=tid, owner=owner, kind="email", proposed_value=email, actor=user,
    )
    if not await send_owner_email_confirmation(email, raw):
        await db.owner_contact_confirmations.delete_one({"token_hash": hashlib.sha256(raw.encode()).hexdigest(), "used": False})
        raise HTTPException(503, "Não foi possível enviar a confirmação por e-mail")
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.owner_email_confirmation_requested", target_type="tenant",
                       target_id=tid, tenant_id=tid, metadata={})
    return {"state": "confirmation_sent"}


@api_router.put("/hub/tenants/{tid}/owner-whatsapp")
async def request_owner_whatsapp_change(tid: str, payload: OwnerWhatsAppChangeIn,
                                        user: dict = Depends(get_super_admin)):
    tenant, owner = await _portal_owner_for_contact_change(tid)
    try:
        phone = normalize_brazilian_mobile(payload.phone)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    current_phone = owner.get("phone_number") or owner.get("whatsapp_number")
    if tenant.get("phone_user_id") == str(owner["_id"]) and phone == current_phone:
        return {"state": "already_confirmed"}
    duplicate = await db.tenant_users.find_one({
        "$or": [{"phone_number": phone}, {"whatsapp_number": phone}],
        "_id": {"$ne": owner["_id"]}, "deleted_at": None,
    })
    if duplicate:
        raise HTTPException(409, "Este WhatsApp já está vinculado a outra conta")
    if not await _owner_contact_confirmation_allowed(tid, "whatsapp"):
        raise HTTPException(429, "Muitas solicitações. Tente novamente mais tarde.")
    raw = await _create_owner_contact_confirmation(
        tid=tid, owner=owner, kind="whatsapp", proposed_value=phone, actor=user,
    )
    delivered = await _send_whatsapp_reset(phone, raw, "contact_confirmation", tenant_id=tid)
    if delivered is not DeliveryResult.ACCEPTED:
        await db.owner_contact_confirmations.delete_one({"token_hash": hashlib.sha256(raw.encode()).hexdigest(), "used": False})
        raise HTTPException(503, "Não foi possível solicitar a confirmação pelo WhatsApp")
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.owner_whatsapp_confirmation_requested", target_type="tenant",
                       target_id=tid, tenant_id=tid, metadata={})
    return {"state": "confirmation_requested"}


async def _consume_owner_contact_confirmation(token: str, kind: str) -> dict:
    digest = hashlib.sha256(token.encode()).hexdigest()
    doc = await db.owner_contact_confirmations.find_one_and_update(
        {"token_hash": digest, "kind": kind, "used": False, "superseded_at": {"$exists": False},
         "expires_at": {"$gt": now_utc()}},
        {"$set": {"used": True, "used_at": now_utc()}},
        return_document=ReturnDocument.BEFORE,
    )
    if not doc:
        raise HTTPException(400, "Confirmação inválida ou expirada")
    return doc


@api_router.post("/auth/confirm-owner-email")
async def confirm_owner_email(payload: OwnerContactConfirmationIn):
    doc = await _consume_owner_contact_confirmation(payload.token, "email")
    tid, owner_id, new_email = doc["tenant_id"], doc["owner_user_id"], doc["proposed_value"]
    if await _email_in_use(new_email, exclude_collection="tenant_users", exclude_id=ObjectId(owner_id)):
        raise HTTPException(409, "Este e-mail não está mais disponível")
    owner = await db.tenant_users.find_one({"_id": ObjectId(owner_id), "tenant_id": tid,
                                             "deleted_at": None, "status": "active"})
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "portal_owner_user_id": owner_id,
                                        "deleted_at": None})
    if not owner or not tenant:
        raise HTTPException(400, "Confirmação inválida ou expirada")
    old_email = owner.get("email")
    email_match = old_email if "email" in owner else {"$exists": False}
    updated = await db.tenant_users.update_one(
        {"_id": owner["_id"], "tenant_id": tid, "email": email_match},
        _version_increment_update("token_version", {"email": new_email}),
    )
    if updated.matched_count != 1:
        raise HTTPException(400, "Confirmação inválida ou expirada")
    # Keep a separate commercial address intact.  Legacy tenants where both
    # addresses were the same stay consistent without changing another party.
    if old_email is not None:
        await db.tenants.update_one({"_id": tenant["_id"], "email": old_email},
                                    {"$set": {"email": new_email, "updated_at": now_utc().isoformat()}})
    await revoke_user_sessions(db, user_id=owner_id, user_type="restaurant", reason="owner_email_changed")
    await log_activity(actor_id=owner_id, actor_name=owner.get("name", "Proprietário"),
                       action="tenant.owner_email_confirmed", target_type="tenant", target_id=tid,
                       tenant_id=tid, metadata={})
    return {"ok": True}


@api_router.post("/auth/confirm-owner-whatsapp")
async def confirm_owner_whatsapp(payload: OwnerContactConfirmationIn):
    doc = await _consume_owner_contact_confirmation(payload.token, "whatsapp")
    tid, owner_id, phone = doc["tenant_id"], doc["owner_user_id"], doc["proposed_value"]
    transfer_id = doc.get("owner_transfer_id")
    owner = await db.tenant_users.find_one({"_id": ObjectId(owner_id), "tenant_id": tid,
                                             "deleted_at": None, "status": "active"})
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    transfer = None
    if transfer_id:
        if not ObjectId.is_valid(transfer_id):
            raise HTTPException(400, "Confirmação inválida ou expirada")
        transfer = await db.owner_transfers.find_one({
            "_id": ObjectId(transfer_id), "tenant_id": tid, "new_owner_user_id": owner_id,
            "state": "pending",
        })
        valid_owner = bool(transfer and tenant and
                           str(tenant.get("portal_owner_user_id") or "") == transfer.get("previous_owner_user_id"))
    else:
        valid_owner = bool(tenant and str(tenant.get("portal_owner_user_id") or "") == owner_id)
    if not owner or not valid_owner:
        raise HTTPException(400, "Confirmação inválida ou expirada")
    duplicate = await db.tenant_users.find_one({
        "$or": [{"phone_number": phone}, {"whatsapp_number": phone}],
        "_id": {"$ne": owner["_id"]}, "deleted_at": None,
    })
    if duplicate:
        raise HTTPException(409, "Este WhatsApp não está mais disponível")
    version = secrets.token_urlsafe(32)
    try:
        changed = await db.tenant_users.update_one(
            {"_id": owner["_id"], "tenant_id": tid, "status": "active", "deleted_at": None},
            _version_increment_update("token_version", {"phone_number": phone, "phone_binding_version": version}),
        )
    except DuplicateKeyError:
        # The preflight above provides a clear error; this catches the only
        # remaining race without binding one mobile to two identities.
        raise HTTPException(409, "Este WhatsApp não está mais disponível") from None
    if changed.matched_count != 1:
        raise HTTPException(400, "Confirmação inválida ou expirada")
    if transfer:
        await db.owner_transfers.update_one(
            {"_id": transfer["_id"], "state": "pending"},
            {"$set": {"whatsapp_confirmed_at": now_utc(), "updated_at": now_utc()}},
        )
    else:
        await db.tenants.update_one({"_id": tenant["_id"], "portal_owner_user_id": owner_id},
                                    {"$set": {"mobile_phone": phone, "phone_user_id": owner_id,
                                              "updated_at": now_utc().isoformat()}})
        await revoke_user_sessions(db, user_id=owner_id, user_type="restaurant", reason="owner_whatsapp_changed")
    await log_activity(actor_id=owner_id, actor_name=owner.get("name", "Proprietário"),
                       action="tenant.owner_transfer_whatsapp_confirmed" if transfer else "tenant.owner_whatsapp_confirmed",
                       target_type="tenant", target_id=tid, tenant_id=tid, metadata={})

    # Do not infer password completion from account status. A continuation is
    # issued only for an account still marked as requiring its first password.
    continuation = None
    if owner.get("password_reset_required"):
        continuation = await _issue_password_reset(
            owner_id, owner.get("email"), "restaurant", first_access=True,
            phone_binding_version=version, expires_in=timedelta(hours=24),
            owner_transfer_id=transfer_id,
        )
    return {"ok": True, "first_access_required": bool(continuation),
            "continuation_token": continuation}


@api_router.put("/hub/tenants/{tid}/phone")
async def bind_phone(tid: str, payload: PhoneBindingIn, user: dict = Depends(get_super_admin)):
    # Compatibility endpoint for existing administrative clients.  It no
    # longer activates a recovery channel directly and may address only the
    # explicit portal owner; use the same proof-of-possession flow as the UI.
    _tenant, owner = await _portal_owner_for_contact_change(tid)
    if str(owner["_id"]) != payload.user_id:
        raise HTTPException(404, "Proprietário ativo não encontrado neste restaurante")
    return await request_owner_whatsapp_change(tid, OwnerWhatsAppChangeIn(phone=payload.phone), user)


async def _phone_transaction(callback):
    """Fail closed if the MongoDB deployment cannot provide transactions."""
    try:
        async with await client.start_session() as session:
            return await session.with_transaction(callback)
    except PyMongoError:
        logger.warning("phone_binding_transaction_unavailable")
        raise HTTPException(503, "Alteração do telefone temporariamente indisponível") from None


@api_router.patch("/hub/tenants/{tid}")
async def patch_tenant(tid: str, payload: TenantPatch, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    update = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "whatsapp_phone" in update:
        if "mobile_phone" in update and update["mobile_phone"] != update["whatsapp_phone"]:
            raise HTTPException(400, "Informe apenas um telefone móvel")
        update["mobile_phone"] = update.pop("whatsapp_phone")
    if "email" in update:
        update["email"] = update["email"].lower()
    if "status" in update and update["status"] not in VALID_STATUS:
        raise HTTPException(400, "Status inválido")
    if "name" in update:
        update["slug"] = _slug(update["name"])
    if "mobile_phone" in update:
        # A recovery channel cannot be changed through a generic tenant patch:
        # it must be confirmed by the current portal owner first.
        raise HTTPException(400, "Use a confirmação do WhatsApp do proprietário")

    update["updated_at"] = now_utc().isoformat()
    mutation = {"$set": update}
    if "status" in update:
        mutation = _version_increment_update("access_version", update)
    async def update_documents(session=None):
        options = {"session": session} if session is not None else {}
        result = await db.tenants.update_one(
            {"_id": ObjectId(tid), "deleted_at": None}, mutation, **options,
        )
        if result.matched_count != 1:
            raise HTTPException(404, "Cliente não encontrado")

    await update_documents()
    if "status" in update:
        await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                           action="tenant.status_changed", target_type="tenant",
                           target_id=tid, tenant_id=tid, metadata={"status": update["status"]})
    d = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    return _tenant_out(d)


@api_router.delete("/hub/tenants/{tid}")
async def delete_tenant(tid: str, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    oid = ObjectId(tid)
    tenant = await db.tenants.find_one({"_id": oid, "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    now = now_utc().isoformat()
    result = await db.tenants.update_one(
        {"_id": oid, "deleted_at": None},
        _version_increment_update("access_version", {"deleted_at": now, "deleted_by": user["_id"], "updated_at": now}),
    )
    if result.matched_count != 1:
        raise HTTPException(404, "Cliente não encontrado")
    # Preserve every related record while immediately invalidating existing
    # restaurant sessions through their security-version binding.
    await db.tenant_users.update_many({"tenant_id": tid}, _version_increment_update("token_version", {}))
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="tenant.deleted", target_type="tenant", target_id=tid,
                       tenant_id=tid, metadata={"name": tenant.get("name", ""), "soft_delete": True})
    return {"ok": True}


# ─── Modules catalog ───────────────────────────────────────────────────────────
def _module_out(m: dict) -> dict:
    return {
        "id": str(m["_id"]), "key": m["key"], "name": m["name"],
        "description": m.get("description", ""),
        "status": m.get("status", "available"),
        "icon": m.get("icon", "package"),
        "category": m.get("category", ""),
        "launch_url_template": m.get("launch_url_template", ""),
    }


@api_router.get("/hub/modules")
async def list_modules(_u: dict = Depends(get_staff_user)):
    docs = await db.modules.find({}).to_list(200)
    return [_module_out(m) for m in docs]


class LaunchUrlTemplateIn(BaseModel):
    launch_url_template: str = Field(min_length=1, max_length=500)


def _validate_orders_launch_url_template(value: str) -> str:
    template = value.strip()
    if template.count("{slug}") != 1:
        raise HTTPException(400, "A URL do módulo Pedidos deve conter exatamente um placeholder {slug}")
    destination = template.replace("{slug}", "startup-check")
    if "{" in destination or "}" in destination:
        raise HTTPException(400, "A URL do módulo contém placeholders inválidos")
    validate_launch_url(destination, ORDERS_MODULE_KEY)
    return template


@api_router.patch("/hub/modules/orders/launch-url-template")
async def set_orders_launch_url_template(payload: LaunchUrlTemplateIn, user: dict = Depends(get_staff_write)):
    module = await db.modules.find_one({"key": ORDERS_MODULE_KEY})
    if not module:
        raise HTTPException(404, "Módulo Pedidos não encontrado")
    template = _validate_orders_launch_url_template(payload.launch_url_template)
    previous = module.get("launch_url_template", "")
    await db.modules.update_one({"_id": module["_id"]}, {"$set": {"launch_url_template": template}})
    await log_activity(
        actor_id=user["_id"], actor_name=user.get("name", user["email"]),
        action="module.launch_url_template_updated", target_type="module", target_id=ORDERS_MODULE_KEY,
        metadata={"previous_template": previous, "new_template": template},
    )
    module["launch_url_template"] = template
    return _module_out(module)


# ─── Tenant modules (activation) ───────────────────────────────────────────────
class LaunchUrlIn(BaseModel):
    launch_url: str


class ModuleUserGrantIn(BaseModel):
    active: bool


async def _orders_responsible_user(tid: str) -> Optional[dict]:
    return await db.tenant_users.find_one(
        {"tenant_id": tid, "status": "active", "role": {"$in": ["admin", "manager"]},
         "deleted_at": None},
        sort=[("role", 1), ("created_at", 1)],
    )


async def _provision_orders_tenant(tid: str, tenant: dict, activation: dict) -> None:
    owner_id = str(tenant.get("portal_owner_user_id") or "")
    owner = None
    if ObjectId.is_valid(owner_id):
        owner = await db.tenant_users.find_one({
            "_id": ObjectId(owner_id), "tenant_id": tid,
            "status": "active", "deleted_at": None,
        })
    # Only an explicitly assigned portal owner is migrated to the
    # passwordless Hub-managed provisioning contract. Tenants without that
    # authoritative link retain the legacy invitation path unchanged.
    responsible = owner or await _orders_responsible_user(tid)
    use_direct_provision = owner is not None
    now = now_utc().isoformat()
    if not responsible:
        await db.tenant_modules.update_one(
            {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY},
            {"$set": {"provisioning_status": "failed", "provisioning_updated_at": now,
                      "provisioning_error": "responsible_user_missing"}, "$inc": {"provisioning_attempts": 1}},
        )
        raise HTTPException(409, "Crie um administrador ou gerente ativo antes de ativar Pedidos")

    uid = str(responsible["_id"])
    await db.module_user_grants.update_one(
        {"tenant_id": tid, "user_id": uid, "module_key": ORDERS_MODULE_KEY},
        {"$set": {"active": True, "source": "provisioning", "updated_at": now},
         "$setOnInsert": {"created_at": now}}, upsert=True,
    )
    await db.tenant_modules.update_one(
        {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY},
        {"$set": {"provisioning_status": "pending", "provisioning_updated_at": now},
         "$unset": {"provisioning_error": ""}},
    )
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            endpoint = (
                "/api/internal/hub/provision/direct/v1"
                if use_direct_provision else "/api/internal/hub/provision"
            )
            payload = {
                "tenant_id": tid, "tenant_name": tenant["name"],
                "hub_user_id": uid, "name": responsible["name"],
                "email": responsible["email"], "role": responsible["role"],
            }
            result = await client.post(
                f"{_orders_backend_url()}{endpoint}",
                headers={"X-Module-Key": MODULE_ACCESS_KEYS[ORDERS_MODULE_KEY]},
                json=payload,
            )
        if result.status_code != 200:
            raise ValueError(f"orders_status_{result.status_code}")
        provisioned = result.json()
        invite_token = None if use_direct_provision else provisioned.get("invite_token")
        if invite_token and not await send_orders_first_access_email(responsible["email"], invite_token):
            await db.tenant_modules.update_one(
                {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY},
                {"$set": {"provisioning_status": "failed", "provisioning_updated_at": now,
                          "provisioning_error": "email_delivery_failed"},
                 "$inc": {"provisioning_attempts": 1}},
            )
            raise HTTPException(503, "Usuário provisionado, mas o convite não foi enviado; tente novamente")
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        await db.tenant_modules.update_one(
            {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY},
            {"$set": {"provisioning_status": "failed", "provisioning_updated_at": now,
                      "provisioning_error": type(exc).__name__}, "$inc": {"provisioning_attempts": 1}},
        )
        raise HTTPException(503, "Pedidos foi ativado, mas o provisionamento falhou; tente ativar novamente")
    await db.tenant_modules.update_one(
        {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY},
        {"$set": {"provisioning_status": "succeeded", "provisioning_updated_at": now,
                  "provisioned_user_id": uid}, "$unset": {"provisioning_error": ""},
         "$inc": {"provisioning_attempts": 1}},
    )


@api_router.get("/hub/tenants/{tid}/modules")
async def tenant_modules(tid: str, _u: dict = Depends(get_staff_user)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    modules = await db.modules.find({}).to_list(200)
    activations = {a["module_key"]: a for a in await db.tenant_modules.find({"tenant_id": tid}).to_list(200)}
    out = []
    for m in modules:
        act = activations.get(m["key"])
        active = bool(act and act.get("active"))
        launch_url = ""
        if active:
            launch_url = (act.get("launch_url") or "").strip()
            if not launch_url and m.get("launch_url_template"):
                launch_url = m["launch_url_template"].replace("{slug}", tenant.get("slug", ""))
        out.append({
            **_module_out(m), "active": active,
            "activated_at": act.get("activated_at") if act else None,
            "launch_url": launch_url,
            "can_activate": m.get("status") == "available",
        })
    return out


@api_router.post("/hub/tenants/{tid}/modules/{mkey}/activate")
async def activate_module(tid: str, mkey: str, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    m = await db.modules.find_one({"key": mkey})
    if not m:
        raise HTTPException(404, "Módulo não encontrado")
    if mkey == INVENTORY_MODULE_KEY and not INVENTORY_MODULE_ENABLED:
        raise HTTPException(400, "Estoque & Compras ainda não está liberado para ativação")
    if m.get("status") != "available":
        raise HTTPException(400, "Módulo não está disponível para ativação")
    await db.tenant_modules.update_one(
        {"tenant_id": tid, "module_key": mkey},
        {"$set": {"active": True, "activated_at": now_utc().isoformat(),
                  "activated_by": user["_id"], "module_id": str(m["_id"])}},
        upsert=True,
    )
    if mkey == ORDERS_MODULE_KEY:
        activation = await db.tenant_modules.find_one({"tenant_id": tid, "module_key": mkey})
        await _provision_orders_tenant(tid, tenant, activation)
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="module.activated", target_type="module", target_id=mkey,
                       tenant_id=tid, metadata={"tenant_name": tenant["name"], "module": m["name"]})
    return {"ok": True}


@api_router.post("/hub/tenants/{tid}/modules/{mkey}/deactivate")
async def deactivate_module(tid: str, mkey: str, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    m = await db.modules.find_one({"key": mkey})
    if not m:
        raise HTTPException(404, "Módulo não encontrado")
    await db.tenant_modules.update_one(
        {"tenant_id": tid, "module_key": mkey},
        _version_increment_update("access_version", {"active": False, "deactivated_at": now_utc().isoformat()}),
    )
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="module.deactivated", target_type="module", target_id=mkey,
                       tenant_id=tid, metadata={"tenant_name": tenant["name"], "module": m["name"]})
    return {"ok": True}


@api_router.patch("/hub/tenants/{tid}/modules/{mkey}")
async def set_launch_url(tid: str, mkey: str, payload: LaunchUrlIn, _u: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    if not await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None}) or not await db.modules.find_one({"key": mkey}):
        raise HTTPException(404, "Recurso não encontrado")
    destination = validate_launch_url(payload.launch_url, mkey)
    await db.tenant_modules.update_one(
        {"tenant_id": tid, "module_key": mkey},
        {"$set": {"launch_url": destination}},
        upsert=True,
    )
    return {"ok": True}


async def _orders_tenant_module(tid: str) -> tuple[dict, dict]:
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Restaurante não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    module = await db.modules.find_one({"key": ORDERS_MODULE_KEY})
    if not tenant or not module:
        raise HTTPException(404, "Recurso não encontrado")
    return tenant, module


@api_router.get("/hub/tenants/{tid}/modules/orders/access-grants")
async def list_orders_access_grants(tid: str, _u: dict = Depends(get_staff_user)):
    await _orders_tenant_module(tid)
    docs = await db.module_user_grants.find({"tenant_id": tid, "module_key": ORDERS_MODULE_KEY}).to_list(500)
    return [{"user_id": d["user_id"], "active": bool(d.get("active")), "updated_at": d.get("updated_at")} for d in docs]


@api_router.put("/hub/tenants/{tid}/modules/orders/users/{uid}/access")
async def set_orders_user_access(tid: str, uid: str, payload: ModuleUserGrantIn,
                                 user: dict = Depends(get_staff_write)):
    tenant, module = await _orders_tenant_module(tid)
    if not ObjectId.is_valid(uid):
        raise HTTPException(404, "Usuário não encontrado")
    tenant_user = await db.tenant_users.find_one(
        {"_id": ObjectId(uid), "tenant_id": tid, "deleted_at": None}
    )
    if not tenant_user:
        raise HTTPException(404, "Usuário não pertence ao restaurante selecionado")
    if not _tenant_operational(tenant):
        raise HTTPException(400, "Restaurante não está operacional")
    if module.get("status") != "available":
        raise HTTPException(400, "Módulo Pedidos não está disponível")
    activation = await db.tenant_modules.find_one({"tenant_id": tid, "module_key": ORDERS_MODULE_KEY, "active": True})
    if not activation:
        raise HTTPException(400, "Pedidos não está ativo para este restaurante")
    now = now_utc().isoformat()
    await db.module_user_grants.update_one(
        {"tenant_id": tid, "user_id": uid, "module_key": ORDERS_MODULE_KEY},
        {"$set": {"active": payload.active, "updated_at": now, "updated_by": user["_id"], "source": "admin"},
         "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    await log_activity(
        actor_id=user["_id"], actor_name=user.get("name", user["email"]),
        action="module.user_access_granted" if payload.active else "module.user_access_revoked",
        target_type="module_user_grant", target_id=uid, tenant_id=tid,
        metadata={"module": ORDERS_MODULE_KEY, "tenant_name": tenant["name"]},
    )
    return {"user_id": uid, "active": payload.active}


# ─── Tenant users ──────────────────────────────────────────────────────────────
VALID_TENANT_USER_STATUS = {"active", "inactive"}


def _tenant_user_out(d: dict) -> dict:
    return {
        "id": str(d["_id"]), "name": d.get("name", ""), "email": d.get("email", ""),
        "role": d.get("role", ""), "status": d.get("status", "active"),
        "created_at": d.get("created_at"),
    }


class TenantUserIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    role: str
    password: Optional[str] = Field(default=None, min_length=6)
    custom_role_id: Optional[str] = Field(default=None, min_length=1, max_length=64)


class TenantUserPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    email: Optional[EmailStr] = None
    role: Optional[str] = None
    status: Optional[str] = None
    custom_role_id: Optional[str] = Field(default=None, min_length=1, max_length=64)


async def _orders_team_snapshot(tenant_id: str) -> list[dict]:
    """Read a strictly validated, tenant-scoped team snapshot from Pedidos."""
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            response = await client.get(
                f"{_orders_backend_url()}/api/internal/hub/team/v1",
                params={"tenant_id": tenant_id},
                headers={"X-Module-Key": MODULE_ACCESS_KEYS[ORDERS_MODULE_KEY]},
            )
        data = response.json() if response.status_code == 200 else None
        expected = {"module", "team"}
        member_fields = {"hub_user_id", "name", "role", "custom_role_name", "status"}
        if (not isinstance(data, dict) or set(data) != expected or data.get("module") != "orders"
                or not isinstance(data.get("team"), list)
                or any(not isinstance(member, dict) or set(member) != member_fields
                       or not isinstance(member["name"], str)
                       or member["role"] not in VALID_HANDOFF_ROLES
                       or member["status"] not in VALID_TENANT_USER_STATUS
                       or member["hub_user_id"] is not None and not isinstance(member["hub_user_id"], str)
                       or member["custom_role_name"] is not None and not isinstance(member["custom_role_name"], str)
                       for member in data["team"])):
            raise ValueError("orders")
        return data["team"]
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, "Integração com Pedidos indisponível")


@api_router.get("/hub/tenants/{tid}/users")
async def tenant_users(tid: str, _u: dict = Depends(get_staff_user)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    if not await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None}):
        raise HTTPException(404, "Cliente não encontrado")
    docs = await db.tenant_users.find(
        {"tenant_id": tid, "deleted_at": None}
    ).sort("created_at", -1).to_list(500)
    return [_tenant_user_out(d) for d in docs]


async def _create_tenant_user(tid: str, payload: TenantUserIn, actor: dict) -> dict:
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    if payload.role not in VALID_HANDOFF_ROLES:
        raise HTTPException(400, "Papel inválido")
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Nome é obrigatório")
    email = payload.email.lower()
    if await _email_in_use(email):
        raise HTTPException(409, "Já existe um usuário com este e-mail")
    generated_password = None if payload.password else secrets.token_urlsafe(9)
    doc = {
        "tenant_id": tid, "name": name, "email": email,
        "role": payload.role, "status": "active",
        "password_hash": hash_password(payload.password or generated_password),
        "user_type": "restaurant", "token_version": 0,
        "created_at": now_utc().isoformat(),
    }
    try:
        res = await db.tenant_users.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(409, "Já existe um usuário com este e-mail")
    doc["_id"] = res.inserted_id
    await log_activity(actor_id=actor["_id"], actor_name=actor.get("name", actor["email"]),
                       action="tenant_user.created", target_type="tenant_user",
                       target_id=str(res.inserted_id), tenant_id=tid,
                       metadata={"email": email, "role": payload.role})
    out = _tenant_user_out(doc)
    out["temp_password"] = generated_password
    return out


async def _create_initial_tenant_manager(tid: str, name: str, email: Optional[str]) -> str:
    """Persist the invite-only first manager without ever exposing a password.

    This is intentionally separate from the legacy user-creation helper: its
    audit write happens after the complete onboarding succeeds, so a failure
    can compensate every document created by this request.
    """
    if email and await _email_in_use(email):
        raise HTTPException(409, "Já existe um usuário com este e-mail")
    doc = {
        "tenant_id": tid, "name": name,
        "role": "manager", "status": "active", "user_type": "restaurant",
        # A random unusable credential satisfies the legacy schema only; the
        # reset-required flag blocks login until the invite link sets a password.
        "password_hash": hash_password(secrets.token_urlsafe(32)), "password_reset_required": True,
        "token_version": 0, "created_at": now_utc().isoformat(),
    }
    if email:
        doc["email"] = email
    try:
        result = await db.tenant_users.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(409, "Já existe um usuário com este e-mail")
    return str(result.inserted_id)


@api_router.post("/hub/tenants/{tid}/users")
async def create_tenant_user(tid: str, payload: TenantUserIn, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Cliente não encontrado")
    return await _create_tenant_user(tid, payload, user)


async def _acquire_tenant_admin_lock(tid: str) -> str:
    """Short Mongo-backed lease serializes last-admin checks across app workers."""
    owner = secrets.token_urlsafe(16)
    for _ in range(50):
        now = now_utc()
        tenant = await db.tenants.find_one_and_update(
            {"_id": ObjectId(tid), "deleted_at": None, "$or": [
                {"tenant_user_lock_expires_at": {"$lte": now}},
                {"tenant_user_lock_expires_at": {"$exists": False}},
            ]},
            {"$set": {"tenant_user_lock_owner": owner,
                      "tenant_user_lock_expires_at": now + timedelta(seconds=10)}},
            return_document=ReturnDocument.AFTER,
        )
        if tenant:
            return owner
        await asyncio.sleep(0.1)
    raise HTTPException(409, "Outra alteração de administradores está em andamento. Tente novamente.")


async def _release_tenant_admin_lock(tid: str, owner: str) -> None:
    await db.tenants.update_one(
        {"_id": ObjectId(tid), "tenant_user_lock_owner": owner},
        {"$unset": {"tenant_user_lock_owner": "", "tenant_user_lock_expires_at": ""}},
    )


async def _apply_tenant_user_patch(tid: str, uid: str, payload: TenantUserPatch,
                                   actor: dict) -> dict:
    if not ObjectId.is_valid(tid) or not ObjectId.is_valid(uid):
        raise HTTPException(404, "Usuário não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    oid = ObjectId(uid)
    existing = await db.tenant_users.find_one(
        {"_id": oid, "tenant_id": tid, "deleted_at": None}
    )
    if not existing:
        raise HTTPException(404, "Usuário não encontrado")
    update = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "name" in update:
        update["name"] = update["name"].strip()
        if not update["name"]:
            raise HTTPException(400, "Nome é obrigatório")
    if "email" in update:
        email = update["email"].lower()
        if await _email_in_use(email, exclude_collection="tenant_users", exclude_id=oid):
            raise HTTPException(409, "Já existe um usuário com este e-mail")
        update["email"] = email
    if "role" in update and update["role"] not in VALID_HANDOFF_ROLES:
        raise HTTPException(400, "Papel inválido")
    if "status" in update and update["status"] not in VALID_TENANT_USER_STATUS:
        raise HTTPException(400, "Status inválido")
    if (str(tenant.get("portal_owner_user_id") or "") == uid
            and update.get("status") == "inactive"):
        raise HTTPException(409, "Atribua outro proprietário do portal antes de desativar esta conta")
    if (actor.get("user_type") == "restaurant" and actor["_id"] == uid
            and ("role" in update or update.get("status") == "inactive")):
        raise HTTPException(400, "Você não pode alterar seu próprio papel nem desativar sua própria conta")

    lock_owner = None
    try:
        removes_admin = (existing.get("status", "active") == "active"
                         and existing.get("role") == "admin"
                         and (update.get("status", existing.get("status", "active")) != "active"
                              or update.get("role", existing.get("role")) != "admin"))
        if removes_admin:
            lock_owner = await _acquire_tenant_admin_lock(tid)
            existing = await db.tenant_users.find_one(
                {"_id": oid, "tenant_id": tid, "deleted_at": None}
            )
            still_removes_admin = (existing and existing.get("status", "active") == "active"
                                   and existing.get("role") == "admin"
                                   and (update.get("status", existing.get("status", "active")) != "active"
                                        or update.get("role", existing.get("role")) != "admin"))
            if still_removes_admin:
                active_admins = await db.tenant_users.count_documents(
                    {"tenant_id": tid, "status": "active", "role": "admin",
                     "deleted_at": None})
                if active_admins <= 1:
                    raise HTTPException(400, "O restaurante precisa manter pelo menos um administrador ativo")

        if update:
            mutation = {"$set": update}
            if "status" in update or "role" in update:
                mutation = _version_increment_update("token_version", update)
            try:
                await db.tenant_users.update_one(
                    {"_id": oid, "tenant_id": tid, "deleted_at": None}, mutation
                )
            except DuplicateKeyError:
                raise HTTPException(409, "Já existe um usuário com este e-mail")
            if "status" in update or "role" in update:
                await revoke_user_sessions(
                    db, user_id=uid, user_type="restaurant", reason="account_security_changed"
                )
    finally:
        if lock_owner:
            await _release_tenant_admin_lock(tid, lock_owner)

    if update:
        await log_activity(actor_id=actor["_id"], actor_name=actor.get("name", actor["email"]),
                           action="tenant_user.updated", target_type="tenant_user",
                           target_id=uid, tenant_id=tid,
                           metadata={k: update[k] for k in ("name", "email", "role", "status") if k in update})
    return _tenant_user_out(await db.tenant_users.find_one(
        {"_id": oid, "tenant_id": tid, "deleted_at": None}
    ))


async def _reset_tenant_user_password(tid: str, uid: str, actor: dict) -> dict:
    if not ObjectId.is_valid(tid) or not ObjectId.is_valid(uid):
        raise HTTPException(404, "Usuário não encontrado")
    if not await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None}):
        raise HTTPException(404, "Cliente não encontrado")
    if actor.get("user_type") == "restaurant" and actor["_id"] == uid:
        raise HTTPException(400, "Use a recuperação de senha para alterar sua própria senha")
    generated_password = secrets.token_urlsafe(12)
    result = await db.tenant_users.update_one(
        {"_id": ObjectId(uid), "tenant_id": tid, "deleted_at": None},
        _version_increment_update("token_version", {"password_hash": hash_password(generated_password),
                                                     "password_reset_required": False}),
    )
    if result.matched_count != 1:
        raise HTTPException(404, "Usuário não encontrado")
    await revoke_user_sessions(db, user_id=uid, user_type="restaurant", reason="password_reset")
    await log_activity(actor_id=actor["_id"], actor_name=actor.get("name", actor["email"]),
                       action="tenant_user.password_reset", target_type="tenant_user",
                       target_id=uid, tenant_id=tid)
    return {"temp_password": generated_password}


@api_router.patch("/hub/tenants/{tid}/users/{uid}")
async def patch_tenant_user(tid: str, uid: str, payload: TenantUserPatch,
                            user: dict = Depends(get_staff_write)):
    return await _apply_tenant_user_patch(tid, uid, payload, user)


@api_router.post("/hub/tenants/{tid}/users/{uid}/reset-password")
async def reset_tenant_user_password(tid: str, uid: str, user: dict = Depends(get_staff_write)):
    return await _reset_tenant_user_password(tid, uid, user)


@api_router.delete("/hub/tenants/{tid}/users/{uid}")
async def delete_tenant_user(tid: str, uid: str, user: dict = Depends(get_staff_write)):
    """Logically remove one restaurant identity without erasing its history."""
    if not ObjectId.is_valid(tid) or not ObjectId.is_valid(uid):
        raise HTTPException(404, "Usuário não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid), "deleted_at": None})
    if not tenant:
        raise HTTPException(404, "Cliente não encontrado")
    oid = ObjectId(uid)
    existing = await db.tenant_users.find_one(
        {"_id": oid, "tenant_id": tid, "deleted_at": None}
    )
    if not existing:
        raise HTTPException(404, "Usuário não encontrado")
    if str(tenant.get("portal_owner_user_id") or "") == uid:
        raise HTTPException(409, "Atribua outro proprietário do portal antes de remover esta conta")

    lock_owner = None
    try:
        if existing.get("status", "active") == "active" and existing.get("role") == "admin":
            lock_owner = await _acquire_tenant_admin_lock(tid)
            existing = await db.tenant_users.find_one(
                {"_id": oid, "tenant_id": tid, "deleted_at": None}
            )
            active_admins = await db.tenant_users.count_documents(
                {"tenant_id": tid, "status": "active", "role": "admin",
                 "deleted_at": None}
            )
            if existing and active_admins <= 1:
                raise HTTPException(400, "O restaurante precisa manter pelo menos um administrador ativo")

        now = now_utc().isoformat()
        result = await db.tenant_users.update_one(
            {"_id": oid, "tenant_id": tid, "deleted_at": None},
            _version_increment_update("token_version", {"deleted_at": now, "deleted_by": user["_id"]}),
        )
        if result.matched_count != 1:
            raise HTTPException(404, "Usuário não encontrado")
    finally:
        if lock_owner:
            await _release_tenant_admin_lock(tid, lock_owner)

    await revoke_user_sessions(db, user_id=uid, user_type="restaurant", reason="account_deleted")
    await log_activity(
        actor_id=user["_id"], actor_name=user.get("name", user["email"]),
        action="tenant_user.deleted", target_type="tenant_user", target_id=uid, tenant_id=tid,
        metadata={"name": existing.get("name", ""), "email": existing.get("email", ""), "soft_delete": True},
    )
    return {"ok": True}


# ─── Hub users (DACOT internal staff) ──────────────────────────────────────────
VALID_HUB_ROLES = HUB_ADMIN_ROLES | {"viewer"}


def _hub_user_out(d: dict) -> dict:
    return {
        "id": str(d["_id"]), "name": d.get("name", ""), "email": d.get("email", ""),
        "role": d.get("role", "viewer"), "active": d.get("active", True),
        "created_at": d.get("created_at"),
    }


class HubUserIn(BaseModel):
    name: str
    email: EmailStr
    role: str
    password: Optional[str] = Field(default=None, min_length=6)


class HubUserPatch(BaseModel):
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    role: Optional[str] = None
    active: Optional[bool] = None


async def _active_admin_count(exclude_id: Optional[ObjectId] = None) -> int:
    query: dict = {"active": True, "role": {"$in": list(HUB_ADMIN_ROLES)}, "deleted_at": None}
    if exclude_id is not None:
        query["_id"] = {"$ne": exclude_id}
    return await db.hub_users.count_documents(query)


async def _active_super_admin_count(exclude_id: Optional[ObjectId] = None) -> int:
    query: dict = {"active": True, "role": "super_admin", "deleted_at": None}
    if exclude_id is not None:
        query["_id"] = {"$ne": exclude_id}
    return await db.hub_users.count_documents(query)


@api_router.get("/hub/users")
async def list_hub_users(_u: dict = Depends(get_staff_user)):
    docs = await db.hub_users.find({"deleted_at": None}).sort("created_at", -1).to_list(500)
    return [_hub_user_out(d) for d in docs]


@api_router.post("/hub/users")
async def create_hub_user(payload: HubUserIn, user: dict = Depends(get_staff_write)):
    if payload.role not in VALID_HUB_ROLES:
        raise HTTPException(400, "Papel inválido")
    if payload.role == "super_admin" and user.get("role") != "super_admin":
        raise HTTPException(403, "Apenas super administradores podem criar outro super administrador")
    email = payload.email.lower()
    if await _email_in_use(email):
        raise HTTPException(409, "Já existe um usuário com este e-mail")
    generated_password = None if payload.password else secrets.token_urlsafe(9)
    doc = {
        "email": email, "name": payload.name.strip(), "role": payload.role,
        "password_hash": hash_password(payload.password or generated_password),
        "user_type": "staff", "active": True, "token_version": 0,
        "created_at": now_utc().isoformat(),
    }
    res = await db.hub_users.insert_one(doc)
    doc["_id"] = res.inserted_id
    await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                       action="hub_user.created", target_type="hub_user",
                       target_id=str(res.inserted_id), metadata={"email": email, "role": payload.role})
    out = _hub_user_out(doc)
    out["temp_password"] = generated_password
    return out


@api_router.patch("/hub/users/{uid}")
async def patch_hub_user(uid: str, payload: HubUserPatch, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(uid):
        raise HTTPException(404, "Usuário não encontrado")
    existing = await db.hub_users.find_one({"_id": ObjectId(uid), "deleted_at": None})
    if not existing:
        raise HTTPException(404, "Usuário não encontrado")
    update = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    is_self = uid == user["_id"]

    if "email" in update:
        email = update["email"].lower()
        if await _email_in_use(email, exclude_collection="hub_users", exclude_id=ObjectId(uid)):
            raise HTTPException(409, "Já existe um usuário com este e-mail")
        update["email"] = email
    if "role" in update and update["role"] not in VALID_HUB_ROLES:
        raise HTTPException(400, "Papel inválido")
    if existing.get("role") == "super_admin" and user.get("role") != "super_admin":
        raise HTTPException(403, "Apenas super administradores podem alterar outro super administrador")
    if update.get("role") == "super_admin" and user.get("role") != "super_admin":
        raise HTTPException(403, "Apenas super administradores podem promover outro super administrador")

    # Self-lockout / "last admin standing" guard: never let a change strip
    # admin capability from a currently-active admin/super_admin when it
    # would either be done to one's own account (always blocked — use
    # another admin account) or would leave zero active admins anywhere.
    was_admin = existing.get("active", True) and existing.get("role") in HUB_ADMIN_ROLES
    will_deactivate = update.get("active") is False
    will_demote = "role" in update and update["role"] not in HUB_ADMIN_ROLES
    if was_admin and (will_deactivate or will_demote):
        if is_self:
            raise HTTPException(400, "Você não pode desativar sua própria conta nem remover sua própria permissão administrativa.")
        if await _active_admin_count(exclude_id=ObjectId(uid)) == 0:
            raise HTTPException(400, "Essa alteração deixaria o sistema sem nenhum administrador ativo.")

    if update:
        await db.hub_users.update_one({"_id": ObjectId(uid), "deleted_at": None}, {"$set": update})
    if "active" in update or "role" in update:
        await revoke_user_sessions(db, user_id=uid, user_type="staff", reason="account_security_changed")
    if "active" in update or "role" in update:
        await log_activity(actor_id=user["_id"], actor_name=user.get("name", user["email"]),
                           action="hub_user.updated", target_type="hub_user", target_id=uid,
                           metadata={k: update[k] for k in ("active", "role") if k in update})
    d = await db.hub_users.find_one({"_id": ObjectId(uid), "deleted_at": None})
    return _hub_user_out(d)


@api_router.delete("/hub/users/{uid}")
async def delete_hub_user(uid: str, user: dict = Depends(get_staff_write)):
    if not ObjectId.is_valid(uid):
        raise HTTPException(404, "Usuário não encontrado")
    if uid == user["_id"]:
        raise HTTPException(400, "Você não pode excluir sua própria conta")
    oid = ObjectId(uid)
    existing = await db.hub_users.find_one({"_id": oid, "deleted_at": None})
    if not existing:
        raise HTTPException(404, "Usuário não encontrado")
    if existing.get("role") == "super_admin":
        if user.get("role") != "super_admin":
            raise HTTPException(403, "Apenas super administradores podem excluir outro super administrador")
        if await _active_super_admin_count(exclude_id=oid) == 0:
            raise HTTPException(400, "O sistema precisa manter pelo menos um super administrador ativo")
    now = now_utc().isoformat()
    result = await db.hub_users.update_one(
        {"_id": oid, "deleted_at": None},
        _version_increment_update("token_version", {"active": False, "deleted_at": now, "deleted_by": user["_id"]}),
    )
    if result.matched_count != 1:
        raise HTTPException(404, "Usuário não encontrado")
    await revoke_user_sessions(db, user_id=uid, user_type="staff", reason="account_deleted")
    await log_activity(
        actor_id=user["_id"], actor_name=user.get("name", user["email"]),
        action="hub_user.deleted", target_type="hub_user", target_id=uid,
        metadata={"email": existing.get("email", ""), "role": existing.get("role", ""), "soft_delete": True},
    )
    return {"ok": True}


# ─── Dashboard ─────────────────────────────────────────────────────────────────
@api_router.get("/hub/dashboard/stats")
async def dashboard_stats(_u: dict = Depends(get_staff_user)):
    visible_tenants = {"deleted_at": None}
    active = await db.tenants.count_documents({**visible_tenants, "status": "active"})
    trial = await db.tenants.count_documents({**visible_tenants, "status": "trial"})
    suspended = await db.tenants.count_documents({**visible_tenants, "status": "suspended"})
    inactive = await db.tenants.count_documents({**visible_tenants, "status": "inactive"})
    total = await db.tenants.count_documents(visible_tenants)
    active_mods = await db.tenant_modules.count_documents({"active": True})
    total_users = await db.tenant_users.count_documents({"deleted_at": None})
    # per-module activation counts
    modules = await db.modules.find({}).to_list(200)
    per_module = []
    for m in modules:
        cnt = await db.tenant_modules.count_documents({"module_key": m["key"], "active": True})
        per_module.append({"key": m["key"], "name": m["name"],
                           "status": m.get("status"), "activations": cnt})
    return {
        "active": active, "trial": trial, "suspended": suspended, "inactive": inactive,
        "total_tenants": total, "active_modules": active_mods, "total_users": total_users,
        "per_module": per_module,
    }


@api_router.get("/hub/dashboard/activity")
async def dashboard_activity(limit: int = 15, _u: dict = Depends(get_staff_user)):
    docs = await db.activity_log.find({}).sort("created_at", -1).limit(limit).to_list(limit)
    return [{
        "id": str(d["_id"]), "actor_name": d.get("actor_name", ""),
        "action": d.get("action", ""), "target_type": d.get("target_type", ""),
        "target_id": d.get("target_id"), "tenant_id": d.get("tenant_id"),
        "metadata": d.get("metadata", {}), "created_at": d.get("created_at"),
    } for d in docs]


# ─── Module handoff (Launch Token) ─────────────────────────────────────────────
@api_router.post("/hub/tenants/{tid}/modules/{mkey}/launch-token")
async def launch_token(tid: str, mkey: str,
                       user: dict = Depends(get_staff_write)):
    raise HTTPException(403, "Acesso operacional exige usuário do próprio restaurante; suporte DACOT não faz parte do V1.")


# ─── Public module status (module-to-module) ───────────────────────────────────
def require_module_key(mkey: str, request: Request):
    provided = request.headers.get("X-Module-Key", "")
    expected = MODULE_ACCESS_KEYS.get(mkey, "")
    if not expected or not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(401, "Chave de módulo inválida")


def _orders_direct_login_enabled() -> bool:
    """Default-off migration gate for direct Pedidos authentication."""
    return os.environ.get("ORDERS_DIRECT_LOGIN_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _orders_direct_login_rate_key(scope: str, value: str) -> str:
    """Derive an opaque, stable key without retaining email or origin values."""
    return hmac.new(
        JWT_SECRET.encode("utf-8"),
        f"orders-direct-login:v1:{scope}:{value}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


async def _reserve_orders_direct_login_limit(scope: str, value: str, limit: int) -> bool:
    """Atomically admit one credential attempt into a fixed 15-minute window."""
    now = now_utc()
    window_start = now - ORDERS_DIRECT_LOGIN_WINDOW
    expires_at = now + ORDERS_DIRECT_LOGIN_WINDOW
    key = _orders_direct_login_rate_key(scope, value)
    can_reset_window = {
        "$or": [
            {"$eq": [{"$type": "$window_started_at"}, "missing"]},
            {"$lte": ["$window_started_at", window_start]},
        ],
    }
    query = {
        "_id": key,
        "$or": [
            {"window_started_at": {"$exists": False}},
            {"window_started_at": {"$lte": window_start}},
            {"$and": [{"count": {"$gte": 0}}, {"count": {"$lt": limit}}]},
        ],
    }
    update = [{"$set": {
        "window_started_at": {"$cond": [can_reset_window, now, "$window_started_at"]},
        "count": {"$cond": [can_reset_window, 1, {"$add": ["$count", 1]}]},
        "expires_at": {"$cond": [can_reset_window, expires_at, "$expires_at"]},
    }}]
    for _ in range(3):
        try:
            result = await db.orders_direct_login_rate_limits.find_one_and_update(
                query, update, upsert=True, return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            continue
        if not result:
            return False
        return type(result.get("count")) is int and result["count"] <= limit
    return False


async def _allow_orders_direct_login_attempt(email: str, origin: str) -> bool:
    """Reserve both independent rate-limit dimensions; failure is fail-closed."""
    try:
        for scope, value, limit in (
            ("account", email, ORDERS_DIRECT_LOGIN_ACCOUNT_LIMIT),
            ("origin", origin, ORDERS_DIRECT_LOGIN_ORIGIN_LIMIT),
        ):
            if not await _reserve_orders_direct_login_limit(scope, value, limit):
                return False
        return True
    except PyMongoError:
        logger.warning("orders_direct_login_rate_limiter_unavailable")
        return False


async def _orders_direct_login_access(user: dict) -> Optional[dict]:
    """Resolve Pedidos authority solely from authoritative HUB records."""
    user_id = str(user["_id"])
    tenant_id = user.get("tenant_id", "")
    role = user.get("role", "")
    return await _current_module_access(
        tenant_id, ORDERS_MODULE_KEY, f"tenant_user:{user_id}", role,
    )


@api_router.post("/internal/modules/orders/direct-login/v1")
async def orders_direct_login(payload: OrdersDirectLoginIn, request: Request, response: Response):
    """Authenticate one restaurant user for Pedidos without issuing HUB sessions."""
    if not _orders_direct_login_enabled():
        raise HTTPException(404, "Recurso não encontrado")
    require_module_key(ORDERS_MODULE_KEY, request)

    email = payload.email.lower()
    if not await _allow_orders_direct_login_attempt(email, _client_ip(request)):
        raise HTTPException(429, "Muitas tentativas de login. Tente novamente em 15 minutos.")

    user = await db.tenant_users.find_one({"email": email})
    valid = bool(user) and bool(user.get("password_hash")) and verify_password(
        payload.password, user.get("password_hash", ""),
    )
    access = await _orders_direct_login_access(user) if valid else None
    if not access:
        raise HTTPException(401, "Credenciais inválidas")

    response.headers["Cache-Control"] = "no-store"
    return {
        "contract_version": ORDERS_DIRECT_LOGIN_VERSION,
        "user_id": str(user["_id"]),
        "restaurant_id": user["tenant_id"],
        "name": user.get("name", ""),
        "email": email,
        "module": ORDERS_MODULE_KEY,
        "role": user["role"],
        "access_versions": access,
    }


@api_router.get("/public/tenants/{tid}/modules/{mkey}/status")
async def public_module_status(tid: str, mkey: str, request: Request):
    require_module_key(mkey, request)
    if mkey == INVENTORY_MODULE_KEY and not INVENTORY_MODULE_ENABLED:
        return {"active": False, "module": mkey}
    if not ObjectId.is_valid(tid):
        raise HTTPException(404, "Recurso não encontrado")
    tenant = await db.tenants.find_one({"_id": ObjectId(tid)})
    if not tenant:
        raise HTTPException(404, "Recurso não encontrado")
    module = await db.modules.find_one({"key": mkey})
    if not module:
        raise HTTPException(404, "Recurso não encontrado")
    act = await db.tenant_modules.find_one(
        {"tenant_id": tid, "module_key": mkey, "active": True}
    )
    if not act or not _tenant_operational(tenant) or module.get("status") != "available":
        return {"active": False, "module": mkey}
    return {
        "active": True,
        "module": mkey,
        "activated_at": act.get("activated_at"),
    }


class AccessVersions(BaseModel):
    user: int = Field(ge=0, strict=True)
    tenant: int = Field(ge=0, strict=True)
    module: int = Field(ge=0, strict=True)


class ModuleAccessIn(BaseModel):
    subject: str
    role: str
    hub_access: AccessVersions


class ModuleAccessContextIn(BaseModel):
    subject: str
    role: str


async def _current_module_access(tid: str, mkey: str, subject: str, role: str) -> Optional[dict]:
    if (mkey not in MODULE_HANDOFF_ROLES or
            (mkey == INVENTORY_MODULE_KEY and not INVENTORY_MODULE_ENABLED) or
            not ObjectId.is_valid(tid) or not subject.startswith("tenant_user:")):
        return None
    uid = subject.removeprefix("tenant_user:")
    if not ObjectId.is_valid(uid):
        return None
    tenant = await db.tenants.find_one({"_id": ObjectId(tid)})
    module = await db.modules.find_one({"key": mkey})
    activation = await db.tenant_modules.find_one({"tenant_id": tid, "module_key": mkey, "active": True})
    user = await db.tenant_users.find_one(
        {"_id": ObjectId(uid), "tenant_id": tid, "deleted_at": None}
    )
    if (not tenant or not _tenant_operational(tenant) or not module or module.get("status") != "available"
            or not activation or not user or user.get("status") != "active"
            or user.get("password_reset_required") or not user.get("password_hash")
            or user.get("role") not in MODULE_HANDOFF_ROLES[mkey] or user.get("role") != role):
        return None
    if mkey == ORDERS_MODULE_KEY:
        grant = await db.module_user_grants.find_one(
            {"tenant_id": tid, "user_id": uid, "module_key": mkey, "active": True}
        )
        if not grant:
            return None
    versions = {"user": _security_version(user, "token_version"),
                "tenant": _security_version(tenant, "access_version"),
                "module": _security_version(activation, "access_version")}
    return None if any(value is None for value in versions.values()) else versions


@api_router.post("/public/tenants/{tid}/modules/{mkey}/access-context")
async def module_access_context(tid: str, mkey: str, payload: ModuleAccessContextIn,
                                request: Request, response: Response):
    require_module_key(mkey, request)
    response.headers["Cache-Control"] = "no-store"
    current = await _current_module_access(tid, mkey, payload.subject, payload.role)
    return {"active": bool(current), "hub_access": current} if current else {"active": False}


@api_router.post("/public/tenants/{tid}/modules/{mkey}/access")
async def module_access(tid: str, mkey: str, payload: ModuleAccessIn, request: Request, response: Response):
    """Authoritative, uncached check. Caller caches only a bounded positive lease."""
    require_module_key(mkey, request)
    response.headers["Cache-Control"] = "no-store"
    denied = {"active": False}
    current = await _current_module_access(tid, mkey, payload.subject, payload.role)
    if current is None:
        return denied
    return {"active": current == payload.hub_access.model_dump()}


# ─── Portal do Cliente (restaurant users) ─────────────────────────────────────
# Tenant isolation: tenant_id comes ONLY from the authenticated identity (DB),
# never from path/query/body. Restaurant users cannot reach /api/hub/* at all.
@api_router.get("/portal/context")
async def portal_context(user: dict = Depends(get_restaurant_user)):
    tid = user["tenant_id"]
    tenant = user["tenant"]  # resolved + operational check already done by get_restaurant_user
    modules = await db.modules.find({}).to_list(200)
    activations = {a["module_key"]: a for a in await db.tenant_modules.find(
        {"tenant_id": tid, "active": True}).to_list(200)}
    out = []
    for m in modules:
        act = activations.get(m["key"])
        active = bool(act)
        # Portal consumers receive only products released, available and
        # activated for their own tenant. Administrative catalog details and
        # launch URLs remain server-side until a handoff is requested.
        if (m["key"] not in MODULE_HANDOFF_ROLES or not active or
                m.get("status") != "available" or
                user.get("role") not in MODULE_HANDOFF_ROLES[m["key"]] or
                (m["key"] == INVENTORY_MODULE_KEY and not INVENTORY_MODULE_ENABLED)):
            continue
        out.append({**_module_out(m), "active": True})
    return {
        "user": {"id": user["_id"], "name": user.get("name"), "email": user["email"],
                 "role": user.get("role", "waiter")},
        "tenant": {"id": tid, "name": tenant["name"], "slug": tenant.get("slug", ""),
                   "status": tenant.get("status", "trial")},
        "modules": out,
    }


@api_router.get("/portal/analytics/revenue")
async def portal_revenue(response: Response, user: dict = Depends(get_restaurant_user)):
    """Return only Pedidos aggregates for the authenticated restaurant."""
    if not HANDOFF_JWT_SECRET or len(HANDOFF_JWT_SECRET) < 32:
        raise HTTPException(503, "Faturamento indisponível no momento")
    tid = user["tenant_id"]
    module = await db.modules.find_one({"key": ORDERS_MODULE_KEY})
    activation = await db.tenant_modules.find_one(
        {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY, "active": True}
    )
    grant = await db.module_user_grants.find_one(
        {"tenant_id": tid, "user_id": user["_id"], "module_key": ORDERS_MODULE_KEY, "active": True}
    )
    if not module or module.get("status") != "available" or not activation or not grant:
        raise HTTPException(403, "Módulo Pedidos não está disponível para este usuário")

    now = now_utc()
    assertion = jwt.encode({
        "iss": HANDOFF_ISSUER, "aud": ORDERS_ANALYTICS_AUDIENCE,
        "restaurant_id": tid, "module": ORDERS_MODULE_KEY, "scope": ORDERS_ANALYTICS_SCOPE,
        "jti": secrets.token_urlsafe(16),
        "iat": int(now.timestamp()), "nbf": int(now.timestamp()) - 5,
        "exp": int((now + timedelta(seconds=HANDOFF_MAX_TTL_SECONDS)).timestamp()),
    }, HANDOFF_JWT_SECRET, algorithm="HS256")
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            result = await client.get(
                f"{_orders_backend_url()}/api/internal/analytics/revenue",
                headers={"Authorization": f"Bearer {assertion}"},
            )
        if result.status_code != 200:
            raise ValueError("Pedidos rejected analytics assertion")
        payload = result.json()
        required = {"today_cents", "current_month_cents", "currency", "timezone"}
        if (set(payload) != required or payload["currency"] != "BRL"
                or payload["timezone"] != "America/Sao_Paulo"
                or any(type(payload[field]) is not int or payload[field] < 0
                       for field in ("today_cents", "current_month_cents"))):
            raise ValueError("Invalid Pedidos analytics response")
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise HTTPException(503, "Faturamento indisponível no momento")
    response.headers["Cache-Control"] = "no-store"
    return payload


@api_router.get("/portal/analytics/summary")
async def portal_analytics_summary(response: Response, user: dict = Depends(get_restaurant_user)):
    """Return Pedidos aggregates for the authenticated owner portal only.

    The restaurant selector is derived from the live HUB session.  Pedidos
    receives a separate, short-lived and scope-limited assertion; operational
    order documents never cross this boundary.
    """
    if not HANDOFF_JWT_SECRET or len(HANDOFF_JWT_SECRET) < 32:
        raise HTTPException(503, "Resumo de Pedidos indisponível no momento")
    tid = user["tenant_id"]
    module = await db.modules.find_one({"key": ORDERS_MODULE_KEY})
    activation = await db.tenant_modules.find_one(
        {"tenant_id": tid, "module_key": ORDERS_MODULE_KEY, "active": True}
    )
    grant = await db.module_user_grants.find_one(
        {"tenant_id": tid, "user_id": user["_id"], "module_key": ORDERS_MODULE_KEY, "active": True}
    )
    if not module or module.get("status") != "available" or not activation or not grant:
        raise HTTPException(403, "Módulo Pedidos não está disponível para este usuário")

    now = now_utc()
    assertion = jwt.encode({
        "iss": HANDOFF_ISSUER, "aud": ORDERS_ANALYTICS_AUDIENCE,
        "restaurant_id": tid, "module": ORDERS_MODULE_KEY, "scope": ORDERS_ANALYTICS_SUMMARY_SCOPE,
        "jti": secrets.token_urlsafe(16),
        "iat": int(now.timestamp()), "nbf": int(now.timestamp()) - 5,
        "exp": int((now + timedelta(seconds=HANDOFF_MAX_TTL_SECONDS)).timestamp()),
    }, HANDOFF_JWT_SECRET, algorithm="HS256")
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            result = await client.get(
                f"{_orders_backend_url()}/api/internal/analytics/summary",
                headers={"Authorization": f"Bearer {assertion}"},
            )
        if result.status_code != 200:
            raise ValueError("Pedidos rejected analytics assertion")
        payload = result.json()
        required = {"today", "month", "comparison", "series", "operations", "currency", "timezone"}
        metric_fields = {"revenue_cents", "orders_count"}
        if (not isinstance(payload, dict) or set(payload) != required or payload["currency"] != "BRL"
                or payload["timezone"] != "America/Sao_Paulo"
                or not isinstance(payload["today"], dict)
                or set(payload["today"]) != {"revenue_cents", "orders_count", "average_ticket_cents"}
                or not isinstance(payload["month"], dict) or set(payload["month"]) != metric_fields
                or not isinstance(payload["comparison"], dict)
                or set(payload["comparison"]) != {"period", "revenue_change_percent"}
                or payload["comparison"]["period"] != "previous_day"
                or payload["comparison"]["revenue_change_percent"] is not None
                and type(payload["comparison"]["revenue_change_percent"]) not in {int, float}
                or not isinstance(payload["operations"], dict) or set(payload["operations"]) != {"open_orders"}
                or type(payload["operations"]["open_orders"]) is not int or payload["operations"]["open_orders"] < 0
                or not isinstance(payload["series"], list) or len(payload["series"]) != 7):
            raise ValueError("Invalid Pedidos analytics response")
        for metrics in (payload["today"], payload["month"]):
            if any(type(metrics[field]) is not int or metrics[field] < 0 for field in metric_fields):
                raise ValueError("Invalid Pedidos analytics metrics")
        average = payload["today"]["average_ticket_cents"]
        if average is not None and (type(average) is not int or average < 0):
            raise ValueError("Invalid Pedidos ticket")
        for point in payload["series"]:
            if (not isinstance(point, dict) or set(point) != {"date", "revenue_cents", "orders_count"}
                    or not isinstance(point["date"], str) or len(point["date"]) != 10
                    or any(type(point[field]) is not int or point[field] < 0 for field in metric_fields)):
                raise ValueError("Invalid Pedidos analytics series")
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise HTTPException(503, "Resumo de Pedidos indisponível no momento")
    response.headers["Cache-Control"] = "no-store"
    return payload


@api_router.get("/portal/team")
async def portal_team(response: Response, user: dict = Depends(get_restaurant_admin)):
    """Expose an owner-scoped, read-only view of Pedidos operational staff."""
    tenant_id = user["tenant_id"]
    snapshot = await _orders_team_snapshot(tenant_id)
    grants = {
        grant["user_id"]: bool(grant.get("active"))
        for grant in await db.module_user_grants.find(
            {"tenant_id": tenant_id, "module_key": ORDERS_MODULE_KEY},
            {"_id": 0, "user_id": 1, "active": 1},
        ).to_list(500)
    }
    module_active = bool(await db.tenant_modules.find_one(
        {"tenant_id": tenant_id, "module_key": ORDERS_MODULE_KEY, "active": True}
    ))
    team = []
    for member in snapshot:
        is_hub_managed = member["hub_user_id"] is not None
        has_access = module_active and member["status"] == "active" and (
            not is_hub_managed or grants.get(member["hub_user_id"], False)
        )
        team.append({
            "name": member["name"],
            "role": member["custom_role_name"] or member["role"],
            "module": "Pedidos & Operação",
            "status": member["status"],
            "access": "granted" if has_access else "blocked",
        })
    response.headers["Cache-Control"] = "no-store"
    return {"team": team}


@api_router.post("/portal/modules/{mkey}/launch-token")
async def portal_launch_token(mkey: str, user: dict = Depends(get_restaurant_user)):
    # Handoff represents the RESTAURANT user: restaurant_id and role are derived
    # exclusively from the authenticated identity — the request carries no authority.
    if not HANDOFF_JWT_SECRET or len(HANDOFF_JWT_SECRET) < 32:
        raise HTTPException(500, "Segredo de handoff não configurado no servidor")
    tid = user["tenant_id"]
    tenant = user["tenant"]  # resolved + operational check already done by get_restaurant_user
    module = await db.modules.find_one({"key": mkey})
    if not module:
        raise HTTPException(404, "Módulo não encontrado")
    activation = await db.tenant_modules.find_one(
        {"tenant_id": tid, "module_key": mkey, "active": True}
    )
    if not activation or module.get("status") != "available":
        raise HTTPException(400, "Módulo não está ativo para o seu restaurante")
    versions = {"user": _security_version(user, "token_version"),
                "tenant": _security_version(tenant, "access_version"),
                "module": _security_version(activation, "access_version")}
    if any(value is None for value in versions.values()):
        raise HTTPException(403, "Versão de acesso inválida")
    allowed_roles = MODULE_HANDOFF_ROLES.get(mkey)
    if (not allowed_roles or (mkey == INVENTORY_MODULE_KEY and not INVENTORY_MODULE_ENABLED) or
            user.get("role") not in allowed_roles):
        raise HTTPException(403, "Usuário não possui papel autorizado para este módulo")
    if mkey == ORDERS_MODULE_KEY:
        grant = await db.module_user_grants.find_one(
            {"tenant_id": tid, "user_id": user["_id"], "module_key": mkey, "active": True}
        )
        if not grant:
            raise HTTPException(403, "Usuário não possui acesso a este módulo")
    role = user["role"]
    launch_url = (activation.get("launch_url") or "").strip()
    if not launch_url and module.get("launch_url_template"):
        launch_url = module["launch_url_template"].replace("{slug}", tenant.get("slug", ""))
    launch_url = validate_launch_url(launch_url, mkey)

    aud = HANDOFF_AUDIENCE.get(mkey, f"dacot-{mkey}")
    now = now_utc()
    exp = now + timedelta(seconds=HANDOFF_MAX_TTL_SECONDS)
    jti = secrets.token_urlsafe(16)
    claims = {
        "iss": HANDOFF_ISSUER,
        "aud": aud,
        "sub": f"tenant_user:{user['_id']}",
        "hub_access": versions,
        "restaurant_id": tid,                        # own tenant, server-signed
        "restaurant_slug": tenant.get("slug", ""),
        "role": role,                                # operational role from DB
        "module": mkey,
        "jti": jti,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()) - 5,
        "exp": int(exp.timestamp()),
        "handoff_version": HANDOFF_VERSION,
    }
    token = jwt.encode(claims, HANDOFF_JWT_SECRET, algorithm="HS256")
    await log_activity(
        actor_id=user["_id"], actor_name=user.get("name", user["email"]),
        action="module.launch_token_issued", target_type="module",
        target_id=mkey, tenant_id=tid,
        metadata={"module": module["name"], "jti": jti, "aud": aud,
                  "role": role, "via": "portal"},
    )
    return {
        "handoff": token,
        "launch_url": launch_url,
        "expires_in": HANDOFF_MAX_TTL_SECONDS,
        "expires_at": exp.isoformat(),
        "jti": jti,
    }


# ─── Health ────────────────────────────────────────────────────────────────────
@api_router.get("/")
async def root():
    return {"service": "DACOT Hub API", "ok": True}


# ─── Startup: indexes + seed ───────────────────────────────────────────────────
DEFAULT_MODULES = [
    {"key": "orders", "name": "Pedidos", "status": "available", "icon": "clipboard-list",
     "category": "Operacional",
     "description": "Sistema para criação, acompanhamento e gerenciamento de pedidos do restaurante.",
     "launch_url_template": ORDERS_LAUNCH_URL_TEMPLATE},
    {"key": "kitchen", "name": "Cozinha", "status": "available", "icon": "chef-hat",
     "category": "Operacional",
     "description": "Área operacional para acompanhamento e atualização dos pedidos pela cozinha.",
     "launch_url_template": "https://cozinha.dacot.app/{slug}"},
    {"key": "customers", "name": "Clientes", "status": "in_development", "icon": "users",
     "category": "CRM",
     "description": "Cadastro e histórico de clientes, com preferências e programa de fidelidade.",
     "launch_url_template": ""},
    {"key": "inventory", "name": "Estoque & Compras", "status": "in_development", "icon": "boxes",
     "category": "Operacional",
     "description": "Estoque, compras, recebimentos e controle de perdas do restaurante.",
     "launch_url_template": "https://estoque.dacot.com.br"},
    {"key": "finance", "name": "Financeiro", "status": "in_development", "icon": "landmark",
     "category": "Gestão",
     "description": "Fluxo de caixa, contas a pagar/receber e conciliação de vendas.",
     "launch_url_template": ""},
    {"key": "delivery", "name": "Delivery", "status": "planned", "icon": "bike",
     "category": "Operacional",
     "description": "Gestão de entregas, rotas e integração com plataformas de delivery.",
     "launch_url_template": ""},
]

@app.on_event("startup")
async def startup():
    validate_handoff_configuration(
        HANDOFF_JWT_SECRET, HANDOFF_ISSUER, HANDOFF_AUDIENCE,
        HANDOFF_VERSION, MODULE_ACCESS_KEYS,
    )
    if os.environ.get("APP_ENV", "production").strip().lower() == "production":
        _orders_frontend_url()
        orders_template = next(m["launch_url_template"] for m in DEFAULT_MODULES if m["key"] == "orders")
        validate_launch_url(orders_template.replace("{slug}", "startup-check"), "orders")
    logger.info("Verificando conexão com MongoDB durante a inicialização")
    try:
        await asyncio.wait_for(db.command("ping"), timeout=MONGO_STARTUP_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, PyMongoError) as exc:
        raise RuntimeError("MongoDB não ficou disponível durante a inicialização") from exc
    logger.info("MongoDB disponível; criando índices de aplicação")
    await db.hub_users.create_index("email", unique=True)
    await db.tenants.create_index("email")
    await db.tenants.create_index("slug", unique=True)
    await db.modules.create_index("key", unique=True)
    await db.tenant_modules.create_index([("tenant_id", 1), ("module_key", 1)], unique=True)
    await db.tenant_users.create_index("tenant_id")
    # Identifier indexes are schema, not startup migrations.  In particular,
    # never drop a live unique index from an application process.  The explicit
    # backend/migrate_auth_indexes.py utility performs the guarded transition.
    try:
        tenant_user_indexes = await db.tenant_users.list_indexes().to_list(None)
    except PyMongoError as exc:
        raise RuntimeError("Não foi possível verificar os índices de autenticação") from exc
    index_errors = identifier_index_errors(tenant_user_indexes)
    if index_errors:
        logger.error("auth_identifier_index_contract_invalid: %s", ",".join(index_errors))
        raise RuntimeError(
            "Índices de autenticação incompatíveis; execute a migração administrativa antes de iniciar o HUB"
        )
    await db.activity_log.create_index([("created_at", -1)])
    await db.login_attempts.create_index("email")
    await db.login_attempts.create_index("identifier")
    await db.orders_direct_login_rate_limits.create_index("expires_at", expireAfterSeconds=0)
    await db.password_reset_tokens.create_index("token_hash", unique=True)
    await db.password_reset_tokens.create_index("expires_at", expireAfterSeconds=0)
    await db.owner_transfers.create_index([("tenant_id", 1), ("state", 1)], unique=True,
                                          partialFilterExpression={"state": "pending"},
                                          name="owner_transfer_one_pending")
    await db.password_reset_requests.create_index("email")
    await db.password_reset_requests.create_index("created_at", expireAfterSeconds=900)
    await db.password_reset_cooldowns.create_index("last_allowed", expireAfterSeconds=3600)
    await db.whatsapp_pairing_requests.create_index("created_at", expireAfterSeconds=900)
    await db.whatsapp_account_switch_rate.create_index("created_at", expireAfterSeconds=900)
    await ensure_indexes(db)
    await ensure_support_indexes(db)

    # Seed admin
    admin_email = os.environ["ADMIN_EMAIL"].lower()
    existing = await db.hub_users.find_one({"email": admin_email})
    if not existing:
        admin_pw = os.environ["ADMIN_PASSWORD"]
        if await _email_in_use(admin_email):
            raise RuntimeError("Bootstrap admin e-mail already in use")
        await db.hub_users.insert_one({
            "email": admin_email, "password_hash": hash_password(admin_pw),
            "name": "Davi Braga", "role": "super_admin",
            "active": True, "token_version": 0,
            "created_at": now_utc().isoformat(),
        })
        logger.info("Seeded admin %s", admin_email)
    # Backfill user_type on existing staff users (non-destructive migration)
    await db.hub_users.update_many({"user_type": {"$exists": False}},
                                   {"$set": {"user_type": "staff"}})

    # Optional extra staff accounts (e.g. a dedicated "admin" or "viewer" role
    # account for RBAC testing/ops) — seeded ONLY when both email and password
    # are explicitly provided via environment. No hardcoded email, no hardcoded
    # or default password: if the pair of variables is absent, the account is
    # simply not created. This mirrors the ADMIN_EMAIL/ADMIN_PASSWORD bootstrap
    # above rather than baking any credential into source.
    OPTIONAL_STAFF_SEEDS = [
        {"role": "admin", "email_var": "STAFF_ADMIN_EMAIL", "password_var": "STAFF_ADMIN_PASSWORD",
         "name_var": "STAFF_ADMIN_NAME", "default_name": "Admin DACOT"},
        {"role": "viewer", "email_var": "STAFF_VIEWER_EMAIL", "password_var": "STAFF_VIEWER_PASSWORD",
         "name_var": "STAFF_VIEWER_NAME", "default_name": "Viewer DACOT"},
    ]
    for seed in OPTIONAL_STAFF_SEEDS:
        seed_email = os.environ.get(seed["email_var"], "").strip().lower()
        seed_pw = os.environ.get(seed["password_var"], "")
        if not seed_email or not seed_pw:
            continue
        seed_name = os.environ.get(seed["name_var"]) or seed["default_name"]
        ex = await db.hub_users.find_one({"email": seed_email})
        if not ex:
            if await _email_in_use(seed_email):
                raise RuntimeError("Bootstrap staff e-mail already in use")
            await db.hub_users.insert_one({
                "email": seed_email, "password_hash": hash_password(seed_pw),
                "name": seed_name, "role": seed["role"], "user_type": "staff",
                "active": True, "token_version": 0, "created_at": now_utc().isoformat(),
            })
            logger.info("Seeded staff %s (%s)", seed_email, seed["role"])
    # Seed/update the canonical inventory catalogue entry. Its global release
    # gate stays closed unless explicitly enabled; tenant activation remains a
    # separate, manual admin action and is never bulk-applied.
    for m in DEFAULT_MODULES:
        if m["key"] == INVENTORY_MODULE_KEY:
            inventory_catalog = {
                **m,
                "status": "available" if INVENTORY_MODULE_ENABLED else "in_development",
            }
            await db.modules.update_one(
                {"key": m["key"]},
                {"$setOnInsert": {"icon": inventory_catalog["icon"],
                                  "category": inventory_catalog["category"]},
                 "$set": {key: inventory_catalog[key] for key in
                           ("name", "description", "launch_url_template", "status")}},
                upsert=True,
            )
        else:
            await db.modules.update_one({"key": m["key"]}, {"$setOnInsert": m}, upsert=True)
    await migrate_legacy_orders_launch_urls(db)

    # Non-destructive migration: tenant_users become login-capable restaurant users.
    # Maps legacy roles/metadata only. Never invent or overwrite credentials.
    ROLE_MAP = {"Proprietário": "admin", "Proprietária": "admin",
                "Gerente": "manager", "Caixa": "waiter", "Chef": "kitchen"}
    for legacy_role, role in ROLE_MAP.items():
        await db.tenant_users.update_many(
            {"role": legacy_role}, {"$set": {"role": role}},
        )
    await db.tenant_users.update_many(
        {"user_type": {"$exists": False}}, {"$set": {"user_type": "restaurant"}},
    )
    await db.tenant_users.update_many(
        {"token_version": {"$exists": False}}, {"$set": {"token_version": 0}},
    )
    await bootstrap_orders_user_grants(db, VALID_HANDOFF_ROLES, TENANT_OPERATIONAL_STATUSES)
    logger.info("Índices e migrações de startup concluídos")
    app.state.daily_metrics_task = asyncio.create_task(run_daily_metrics(db))


api_router.include_router(support_router(db, get_restaurant_user, get_staff_write))
api_router.include_router(admin_overview_router(db, get_staff_user))
app.include_router(api_router)


# API routes are registered before these frontend routes. This keeps the API
# authoritative for every /api request, including unknown paths, and prevents
# the React SPA fallback from ever masking an API error as index.html.
@app.api_route("/api", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], include_in_schema=False)
@app.api_route("/api/{api_path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], include_in_schema=False)
async def api_not_found(api_path: str = ""):
    raise HTTPException(status_code=404, detail="Not Found")


# CRA writes hashed JavaScript and CSS under /static. Mounting that directory
# before the SPA fallback lets real files retain their normal content type and
# cache headers. HTML and unhashed files must be revalidated so a browser never
# keeps an old document that points to an earlier frontend release.
FRONTEND_REVALIDATE_CACHE_CONTROL = "no-cache, max-age=0, must-revalidate"
FRONTEND_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
_FRONTEND_HASHED_ASSET = re.compile(r".+\.[0-9a-f]{8,}\.[^./]+$", re.IGNORECASE)


def frontend_asset_cache_control(asset_path: str) -> str:
    """Cache CRA content-addressed assets long; revalidate every other file."""
    filename = Path(asset_path).name
    if _FRONTEND_HASHED_ASSET.fullmatch(filename):
        return FRONTEND_IMMUTABLE_CACHE_CONTROL
    return FRONTEND_REVALIDATE_CACHE_CONTROL


class FrontendStaticFiles(StaticFiles):
    """Give cache semantics to the generated React assets mounted at /static."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = frontend_asset_cache_control(path)
        return response


if (FRONTEND_BUILD_DIR / "static").is_dir():
    app.mount("/static", FrontendStaticFiles(directory=FRONTEND_BUILD_DIR / "static"), name="frontend-static")


def frontend_file_or_index(requested_path: str) -> FileResponse:
    """Serve a build artifact when it exists, otherwise hand navigation to React.

    This only runs for GET/HEAD frontend routes. It deliberately rejects API
    paths so API failures remain JSON 404 responses.
    """
    if requested_path == "api" or requested_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not Found")

    index_file = FRONTEND_BUILD_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=404, detail="Frontend build not found")

    candidate = (FRONTEND_BUILD_DIR / requested_path).resolve()
    try:
        candidate.relative_to(FRONTEND_BUILD_DIR.resolve())
    except ValueError:
        # A traversal attempt must never escape the generated frontend build.
        pass
    else:
        if candidate.is_file():
            return FileResponse(candidate, headers={
                "Cache-Control": frontend_asset_cache_control(candidate.name),
            })
    return FileResponse(index_file, headers={"Cache-Control": FRONTEND_REVALIDATE_CACHE_CONTROL})


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_frontend_root():
    return frontend_file_or_index("")


@app.api_route("/{frontend_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_frontend(frontend_path: str):
    return frontend_file_or_index(frontend_path)


app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Module-Key", TAB_SESSION_HEADER],
)


@app.on_event("shutdown")
async def shutdown():
    task = getattr(app.state, "daily_metrics_task", None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    client.close()
