import os
import re
import uuid
import json
import hashlib
from datetime import datetime, timezone, timedelta
from typing import Optional
from fastapi import HTTPException, Request
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError

client = AsyncIOMotorClient(os.environ["MONGO_URL"])
db = client[os.environ["DB_NAME"]]

SUPPORT_EMAIL = "RCEVA911@GMAIL.COM"
IDLE_LIMIT = timedelta(minutes=6)
IMP_MINUTES = 30
PERMISSIONS = ["loads", "crm", "onboarding", "accounting", "tracking", "reports", "users", "settings", "support"]
P = {"_id": 0}


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).isoformat()


def nid(prefix=""):
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def parse_dt(v):
    if not v:
        return None
    if isinstance(v, str):
        v = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v


def norm_mc(v):
    return re.sub(r"[^0-9]", "", str(v or ""))


def rx(q):
    return {"$regex": re.escape(q.strip()), "$options": "i"}


def super_emails():
    return [e.strip().lower() for e in os.environ.get("SUPER_ADMIN_EMAILS", "").split(",") if e.strip()]


class Ctx:
    def __init__(self, user, company, session, real_user=None, imp=None):
        self.user = user
        self.company = company
        self.session = session
        self.real_user = real_user or user
        self.imp = imp

    @property
    def cid(self):
        return self.company["id"] if self.company else None

    @property
    def uid(self):
        return self.user["user_id"]

    @property
    def is_admin(self):
        return bool(self.user.get("is_admin"))

    @property
    def is_super(self):
        return self.real_user.get("role") == "super_admin"

    def has(self, perm):
        return self.is_admin or perm in (self.user.get("permissions") or [])

    @property
    def actor(self):
        name = self.user.get("name") or self.user.get("email")
        return name  # support sessions stay invisible to the company; the super_admin field in audit logs records who really acted


async def get_ctx(request: Request) -> Ctx:
    token = request.cookies.get("session_token")
    auth = request.headers.get("Authorization", "")
    if not token and auth.startswith("Bearer "):
        token = auth[7:]
    if not token:
        raise HTTPException(401, "Not authenticated")
    session = await db.user_sessions.find_one({"session_token": token}, P)
    if not session:
        raise HTTPException(401, "Session not found")
    if parse_dt(session["expires_at"]) < now():
        raise HTTPException(401, "Session expired")
    last = parse_dt(session.get("last_activity")) or now()
    if now() - last > IDLE_LIMIT:
        await db.user_sessions.delete_one({"session_token": token})
        raise HTTPException(401, "Session ended due to inactivity")
    if request.headers.get("X-Background") != "1" and (now() - last).total_seconds() > 15:
        await db.user_sessions.update_one({"session_token": token}, {"$set": {"last_activity": iso()}})
    user = await db.users.find_one({"user_id": session["user_id"]}, P)
    if not user:
        raise HTTPException(401, "User not found")
    imp = session.get("imp")
    if user.get("role") == "super_admin" and imp and parse_dt(imp["expires_at"]) > now():
        target = await db.users.find_one({"user_id": imp["user_id"]}, P) if imp.get("user_id") else None
        company = await db.companies.find_one({"id": imp["company_id"]}, P)
        if not target:
            target = {"user_id": user["user_id"], "name": user.get("name"), "email": user["email"],
                      "is_admin": True, "company_id": company["id"], "status": "active"}
        path = request.url.path
        if not path.startswith("/api/admin") and not path.startswith("/api/auth"):
            if imp["mode"] == "view" and request.method not in ("GET", "HEAD", "OPTIONS"):
                raise HTTPException(403, "View-only support session. Switch to Edit Mode to make changes.")
            upd = {"$addToSet": {"modules": path.split("/")[2] if len(path.split("/")) > 2 else path}}
            if request.method != "GET":
                upd["$push"] = {"actions": {"method": request.method, "path": path, "at": iso()}}
            await db.impersonation_sessions.update_one({"id": imp["id"]}, upd)
        return Ctx(target, company, session, real_user=user, imp=imp)
    company = await db.companies.find_one({"id": user["company_id"]}, P) if user.get("company_id") else None
    return Ctx(user, company, session)


LOCK_MSG_ADMIN = f"Your administrator account has been locked. Please contact Super Admin at {SUPPORT_EMAIL}."
BLOCK_MSG = f"Your company account has been blocked by RC.EVA911 Super Administration. Please contact {SUPPORT_EMAIL} for assistance."


def require_company(ctx: Ctx, perm: Optional[str] = None, types=None, op=True, admin=False):
    if not ctx.company:
        raise HTTPException(403, "No company account is associated with this user")
    if not ctx.imp:
        if ctx.user.get("locked"):
            raise HTTPException(423, LOCK_MSG_ADMIN if ctx.is_admin else "Your account has been locked. Please contact your company administrator.")
        if ctx.user.get("status") in ("inactive", "deleted"):
            raise HTTPException(403, "Your user account is inactive. Please contact your company administrator.")
    if types and ctx.company["type"] not in types:
        raise HTTPException(403, "This module is not available for your company type")
    if op:
        st = ctx.company["status"]
        if st == "blocked":
            raise HTTPException(403, BLOCK_MSG)
        if st != "approved":
            raise HTTPException(403, f"Company status is '{st}'. Operational access is restricted.")
        sub = ctx.company.get("subscription") or {}
        if sub.get("status") in ("suspended", "cancelled"):
            raise HTTPException(402, "Operational access is suspended because the subscription is overdue or has ended. Billing and support remain available.")
    if admin and not ctx.is_admin:
        raise HTTPException(403, "Company administrator access required")
    if perm and not ctx.has(perm):
        raise HTTPException(403, f"You do not have the '{perm}' permission")
    return ctx


def require_super(ctx: Ctx):
    if not ctx.is_super:
        raise HTTPException(403, "Super Admin access required")
    return ctx


def diff(old: dict, new: dict):
    out = {}
    for k, v in new.items():
        if old.get(k) != v:
            out[k] = {"old": old.get(k), "new": v}
    return out


async def audit(ctx: Optional[Ctx], action, entity, entity_id=None, changes=None, reason=None, company_id=None):
    for _ in range(5):
        try:
            return await _audit_insert(ctx, action, entity, entity_id, changes, reason, company_id)
        except DuplicateKeyError:
            continue
    raise HTTPException(503, "Audit log busy, please retry")


async def _audit_insert(ctx, action, entity, entity_id, changes, reason, company_id):
    last = await db.audit_logs.find_one({}, {"_id": 0, "seq": 1, "hash": 1}, sort=[("seq", -1)])
    seq = (last["seq"] + 1) if last else 1
    entry = {
        "id": nid("aud_"), "seq": seq, "at": iso(), "action": action, "entity": entity, "entity_id": entity_id,
        "company_id": company_id or (ctx.cid if ctx else None),
        "user_id": ctx.uid if ctx else None, "user_name": ctx.actor if ctx else "System",
        "super_admin": ctx.real_user.get("email") if ctx and ctx.imp else None,
        "changes": changes, "reason": reason, "prev_hash": last["hash"] if last else "GENESIS",
    }
    entry["hash"] = hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()
    await db.audit_logs.insert_one(entry.copy())
    return entry


async def notify(company_id, title, body, category="general", link=None, user_id=None, dedupe=None):
    if dedupe and await db.notifications.find_one({"dedupe": dedupe}, {"_id": 1}):
        return
    await db.notifications.insert_one({
        "id": nid("ntf_"), "company_id": company_id, "user_id": user_id, "title": title, "body": body,
        "category": category, "link": link, "read_by": [], "channel": "in_app", "delivery": "delivered",
        "dedupe": dedupe, "created_at": iso()})


async def alert(kind, message, severity="medium", company_id=None, meta=None):
    await db.security_alerts.insert_one({"id": nid("alr_"), "kind": kind, "message": message, "severity": severity,
                                         "company_id": company_id, "meta": meta or {}, "status": "open", "created_at": iso()})
    await notify("platform", f"Security alert: {kind.replace('_', ' ').title()}", message, "security")


async def next_seq(name):
    doc = await db.counters.find_one_and_update({"id": name}, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
    return doc["seq"]


def clean(doc, allowed):
    return {k: v for k, v in (doc or {}).items() if k in allowed}
