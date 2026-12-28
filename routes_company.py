import io
import csv
import json
import uuid
import zipfile
from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, File
from pydantic import BaseModel
from typing import Optional, List
from core import db, get_ctx, Ctx, require_company, iso, nid, audit, notify, alert, diff, PERMISSIONS, norm_mc
from billing import run_company, pay_instructions, PLAN_AMOUNT
from auth_core import check_policy, hash_pw
from storage import put_object, ext_of, MAX_BYTES, APP_NAME

router = APIRouter(prefix="/api/company")
PROFILE_FIELDS = ["legal_name", "dba", "phone", "email", "address", "city", "state", "zip", "country", "mc", "dot", "tax_id",
                  "freight_terms", "payment_terms", "billing_email", "billing_address", "business_type", "website",
                  "rc_instructions", "rc_footer", "setup_contract_text", "setup_contract_title", "after_hours_phone", "accounting_email", "accounting_phone", "quick_pay_terms"]


def any_company(ctx: Ctx = Depends(get_ctx)):
    return require_company(ctx, op=False)


@router.get("/profile")
async def profile(ctx: Ctx = Depends(any_company)):
    return ctx.company


@router.put("/profile")
async def update_profile(body: dict, ctx: Ctx = Depends(any_company)):
    require_company(ctx, "settings", op=False)
    upd = {k: v for k, v in body.items() if k in PROFILE_FIELDS}
    if "settings" in body and isinstance(body["settings"], dict):
        s = ctx.company.get("settings") or {}
        for k in ("commission_rate", "commission_cap", "block_severe_reported", "check_call_hours"):
            if k in body["settings"]:
                s[k] = body["settings"][k]
        upd["settings"] = s
    if "mc" in upd:
        upd["mc_norm"] = norm_mc(upd["mc"])
    if "dot" in upd:
        upd["dot_norm"] = norm_mc(upd["dot"])
    ch = diff(ctx.company, upd)
    await db.companies.update_one({"id": ctx.cid}, {"$set": upd})
    await audit(ctx, "company.settings_updated", "company", ctx.cid, ch)
    return await db.companies.find_one({"id": ctx.cid}, {"_id": 0})


@router.post("/setup-contract")
async def upload_contract(file: UploadFile = File(...), ctx: Ctx = Depends(any_company)):
    """Carrier setup contract (PDF). Carriers read it on the setup link and accept it with their name."""
    require_company(ctx, "settings", op=False)
    data = await file.read()
    if ext_of(file.filename) != "pdf" or not data.startswith(b"%PDF") or len(data) > 8 * 1024 * 1024:
        raise HTTPException(422, "Contract must be a PDF under 8 MB")
    res = await put_object(f"{APP_NAME}/contracts/{ctx.cid}/{uuid.uuid4()}.pdf", data, "application/pdf")
    await db.companies.update_one({"id": ctx.cid}, {"$set": {"setup_contract_path": res["path"], "setup_contract_filename": file.filename[:120], "setup_contract_updated_at": iso()}})
    await audit(ctx, "company.setup_contract_uploaded", "company", ctx.cid)
    return {"ok": True}


@router.post("/setup-contract/remove")
async def remove_contract(ctx: Ctx = Depends(any_company)):
    require_company(ctx, "settings", op=False)
    await db.companies.update_one({"id": ctx.cid}, {"$set": {"setup_contract_path": None, "setup_contract_filename": None}})
    await audit(ctx, "company.setup_contract_removed", "company", ctx.cid)
    return {"ok": True}


@router.post("/logo")
async def upload_logo(file: UploadFile = File(...), ctx: Ctx = Depends(any_company)):
    require_company(ctx, "settings", op=False)
    data = await file.read()
    ext = ext_of(file.filename)
    if ext not in ("png", "jpg", "jpeg", "webp") or len(data) > 3 * 1024 * 1024:
        raise HTTPException(422, "Logo must be a PNG, JPG or WEBP image under 3 MB")
    try:
        from PIL import Image
        Image.open(io.BytesIO(data)).verify()
    except Exception:
        raise HTTPException(422, "The logo file is not a readable image")
    res = await put_object(f"{APP_NAME}/logos/{ctx.cid}/{uuid.uuid4()}.{ext}", data, file.content_type or "image/png")
    await db.companies.update_one({"id": ctx.cid}, {"$set": {"logo_path": res["path"], "logo_type": file.content_type}})
    await audit(ctx, "company.logo_updated", "company", ctx.cid)
    return {"logo_path": res["path"]}


@router.put("/onboarding-requirements")
async def onboarding_reqs(body: dict, ctx: Ctx = Depends(any_company)):
    require_company(ctx, "settings")
    req = {"extra_fields": [{"key": f"x_{i}", "label": str(f.get("label", ""))[:80]} for i, f in enumerate(body.get("extra_fields") or []) if f.get("label")],
           "required_docs": [d for d in body.get("required_docs") or [] if isinstance(d, str)][:20]}
    await db.companies.update_one({"id": ctx.cid}, {"$set": {"onboarding_requirements": req}})
    await audit(ctx, "company.onboarding_requirements_updated", "company", ctx.cid, diff(ctx.company, {"onboarding_requirements": req}))
    return req


@router.post("/resubmit")
async def resubmit(ctx: Ctx = Depends(any_company)):
    if ctx.company["status"] not in ("info_requested", "rejected"):
        raise HTTPException(400, "Only registrations awaiting information or rejected can be resubmitted")
    await db.companies.update_one({"id": ctx.cid}, {"$set": {"status": "pending"}, "$push": {"status_history": {"status": "pending", "at": iso(), "by": ctx.user["email"], "reason": "Registration resubmitted"}}})
    await notify("platform", "Registration resubmitted", ctx.company["legal_name"], "registration", "/super/companies")
    return {"ok": True}


class AppealIn(BaseModel):
    message: str


@router.post("/appeal")
async def appeal(body: AppealIn, ctx: Ctx = Depends(any_company)):
    if ctx.company["status"] != "blocked":
        raise HTTPException(400, "Reinstatement requests are only available for blocked companies")
    if await db.appeals.find_one({"company_id": ctx.cid, "status": "pending"}, {"_id": 1}):
        raise HTTPException(409, "A reinstatement request is already pending review")
    a = {"id": nid("apl_"), "company_id": ctx.cid, "company_name": ctx.company["legal_name"], "message": body.message[:4000],
         "submitted_by": ctx.user["email"], "status": "pending", "created_at": iso()}
    await db.appeals.insert_one(a.copy())
    await notify("platform", "Reinstatement request", f"{ctx.company['legal_name']} submitted a reinstatement request.", "registration", "/super/blocked")
    return a


@router.get("/appeals")
async def my_appeals(ctx: Ctx = Depends(any_company)):
    return await db.appeals.find({"company_id": ctx.cid}, {"_id": 0}).to_list(50)


# ---------- users ----------
def users_admin(ctx: Ctx = Depends(get_ctx)):
    return require_company(ctx, "users")


@router.get("/users")
async def list_users(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx)
    rows = await db.users.find({"company_id": ctx.cid}, {"_id": 0, "password_hash": 0, "security_answer_hash": 0}).sort("created_at", 1).to_list(5000)
    counts = {r["_id"]: r["n"] async for r in db.loads.aggregate([{"$match": {"company_id": ctx.cid, "status": {"$nin": ["completed", "cancelled"]}}}, {"$group": {"_id": "$assigned_user_id", "n": {"$sum": 1}}}])}
    for r in rows:
        r["open_loads"] = counts.get(r["user_id"], 0)
    return rows


class UserIn(BaseModel):
    email: str
    name: str
    password: str
    designation: Optional[str] = "Employee"
    permissions: List[str] = []
    phone: Optional[str] = None


@router.post("/users")
async def create_user(body: UserIn, ctx: Ctx = Depends(users_admin)):
    """Company admin creates the login directly (email + password). No email is sent; share the login yourself."""
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(422, "Enter a valid email address")
    check_policy(body.password)
    if await db.users.find_one({"email": email, "status": {"$ne": "deleted"}}, {"_id": 1}):
        raise HTTPException(409, "A user with this email already exists on RC.EVA911")
    old = await db.users.find_one({"email": email, "status": "deleted"}, {"_id": 0, "user_id": 1, "email": 1})
    if old:
        await db.users.update_one({"user_id": old["user_id"]}, {"$set": {"email": f"deleted+{old['user_id']}+{email}", "original_email": email}})
    u = {"user_id": f"user_{nid()}", "email": email, "name": body.name.strip()[:120], "designation": body.designation, "phone": body.phone,
         "permissions": [p for p in body.permissions if p in PERMISSIONS and (p != "users" or ctx.is_admin)],
         "company_id": ctx.cid, "is_admin": False, "role": "user", "status": "active", "locked": False, "email_verified": True,
         "password_hash": hash_pw(body.password), "password_changed_at": iso(), "failed_attempts": 0, "created_at": iso(), "created_by": ctx.uid}
    await db.users.insert_one(u.copy())
    await audit(ctx, "user.created", "user", u["user_id"], {"email": {"old": None, "new": email}, "permissions": {"old": None, "new": u["permissions"]}})
    await notify("platform", "Company added a user", f"{ctx.company['legal_name']} added {email}.", "users")
    from matching import lookup
    if await lookup(email, exclude_company=ctx.cid):
        await alert("identity_match", f"{ctx.company['legal_name']} added user {email}, which also appears in another company.", "low", ctx.cid)
    for k in ("password_hash", "_id"):
        u.pop(k, None)
    return u


class PwIn(BaseModel):
    password: str


@router.post("/users/{uid}/set-password")
async def set_user_password(uid: str, body: PwIn, ctx: Ctx = Depends(users_admin)):
    u = await _target(ctx, uid)
    if u.get("is_admin") and uid != ctx.uid:
        raise HTTPException(403, "Company administrator passwords can only be reset by Super Admin")
    check_policy(body.password)
    await db.users.update_one({"user_id": uid}, {"$set": {"password_hash": hash_pw(body.password), "password_changed_at": iso(), "failed_attempts": 0, "failed_answers": 0,
                                                       **({"locked": False, "lock_reason": None} if u.get("lock_reason") in ("failed_password", "failed_answer") else {})}})
    await db.user_sessions.delete_many({"user_id": uid})
    await audit(ctx, "user.password_set_by_admin", "user", uid)
    return {"ok": True}


async def _target(ctx, uid):
    u = await db.users.find_one({"user_id": uid, "company_id": ctx.cid}, {"_id": 0})
    if not u:
        raise HTTPException(404, "User not found")
    return u


@router.put("/users/{uid}")
async def update_user(uid: str, body: dict, ctx: Ctx = Depends(users_admin)):
    u = await _target(ctx, uid)
    if u.get("is_admin") and uid != ctx.uid and not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can modify an administrator")
    upd = {k: body[k] for k in ("name", "designation", "phone") if k in body}
    if "permissions" in body:
        perms = [p for p in body["permissions"] if p in PERMISSIONS]
        if "users" in perms and not ctx.is_admin:
            raise HTTPException(403, "Only the company administrator can grant user management")
        upd["permissions"] = perms
        if "users" in perms or len(perms) >= len(PERMISSIONS) - 1:
            await alert("permission_change", f"{ctx.actor} granted broad permissions to {u['email']} in {ctx.company['legal_name']}.", "low", ctx.cid)
    ch = diff(u, upd)
    await db.users.update_one({"user_id": uid}, {"$set": upd})
    await audit(ctx, "user.updated", "user", uid, ch)
    return {"ok": True}


class OpIn(BaseModel):
    reassign_to: Optional[str] = None


@router.post("/users/{uid}/{op}")
async def user_op(uid: str, op: str, body: Optional[OpIn] = None, ctx: Ctx = Depends(users_admin)):
    u = await _target(ctx, uid)
    if uid == ctx.uid:
        raise HTTPException(400, "You cannot perform this action on your own account")
    if u.get("is_admin"):
        raise HTTPException(403, "Company administrator accounts can only be managed by Super Admin")
    ops = {"deactivate": {"status": "inactive"}, "reactivate": {"status": "active"}, "lock": {"locked": True},
           "unlock": {"locked": False, "failed_attempts": 0, "lock_reason": None}, "delete": {"status": "deleted", "deleted_at": iso()}}
    if op not in ops:
        raise HTTPException(400, "Unknown operation")
    await db.users.update_one({"user_id": uid}, {"$set": ops[op]})
    moved = 0
    if op in ("deactivate", "delete", "lock"):
        await db.user_sessions.delete_many({"user_id": uid})
    if op in ("deactivate", "delete"):
        open_f = {"company_id": ctx.cid, "assigned_user_id": uid, "status": {"$nin": ["completed", "cancelled"]}}
        to = body.reassign_to if body else None
        if to:
            nu = await _target(ctx, to)
            if nu.get("status") not in ("active", "invited"):
                raise HTTPException(400, "Reassign to an active user")
            r = await db.loads.update_many(open_f, {"$set": {"assigned_user_id": to, "assigned_user_name": nu.get("name") or nu["email"], "orphaned": False},
                                                     "$push": {"updates": {"status": "reassigned", "at": iso(), "by": ctx.actor, "source": "broker", "note": f"Reassigned from removed user {u.get('name') or u['email']}"}}})
            moved = r.modified_count
        else:
            await db.loads.update_many(open_f, {"$set": {"orphaned": True}})
    if op == "reactivate":
        await db.loads.update_many({"company_id": ctx.cid, "assigned_user_id": uid}, {"$set": {"orphaned": False}})
    await audit(ctx, f"user.{op}", "user", uid, diff(u, ops[op]))
    if op == "delete":
        await notify("platform", "Company removed a user", f"{ctx.company['legal_name']} deleted {u['email']}. Their data is kept.", "users")
    return {"ok": True, "loads_reassigned": moved}


@router.get("/inactive-work")
async def inactive_work(ctx: Ctx = Depends(users_admin)):
    gone = await db.users.find({"company_id": ctx.cid, "status": {"$in": ["inactive", "deleted"]}}, {"_id": 0}).to_list(1000)
    ids = [u["user_id"] for u in gone]
    loads = await db.loads.find({"company_id": ctx.cid, "status": {"$nin": ["completed", "cancelled"]},
                                 "$or": [{"assigned_user_id": {"$in": ids}}, {"created_by": {"$in": ids}}]}, {"_id": 0}).to_list(2000)
    tickets = await db.tickets.find({"company_id": ctx.cid, "created_by": {"$in": ids}, "status": {"$ne": "closed"}}, {"_id": 0, "messages": 0}).to_list(500)
    apps = await db.onboarding.find({"company_id": ctx.cid, "created_by": {"$in": ids}, "status": {"$in": ["sent", "in_progress", "submitted", "corrections_requested"]}}, {"_id": 0, "versions": 0}).to_list(500)
    return {"users": gone, "loads": loads, "tickets": tickets, "onboarding": apps}


# ---------- subscription ----------
@router.get("/subscription")
async def subscription(ctx: Ctx = Depends(any_company)):
    if ctx.company["type"] != "brokerage":
        raise HTTPException(400, "Subscriptions apply to brokerage companies")
    sub = await run_company(ctx.company)
    invs = await db.sub_invoices.find({"company_id": ctx.cid}, {"_id": 0}).sort("issued_at", -1).to_list(500)
    users = await db.users.count_documents({"company_id": ctx.cid, "status": {"$in": ["active", "invited"]}})
    return {"subscription": sub, "invoices": invs, "payment_instructions": await pay_instructions(), "active_users": users,
            "terms": f"Standard Plan: ${PLAN_AMOUNT:.0f} USD per month per brokerage company. Unlimited users. Month-to-month, cancel any time; no long-term lock-in. Payments are recorded manually by Super Admin."}


@router.post("/subscription/{op}")
async def sub_op(op: str, ctx: Ctx = Depends(any_company)):
    require_company(ctx, op=False, admin=True)
    sub = ctx.company.get("subscription")
    if not sub:
        raise HTTPException(400, "No subscription yet. It starts when your company is approved.")
    if op == "cancel":
        if sub["status"] not in ("trialing", "active", "past_due"):
            raise HTTPException(400, "Subscription cannot be cancelled in its current state")
        sub["cancel_at_period_end"] = True
        sub["cancel_requested_at"] = iso()
        msg = "Cancellation confirmed. No future charges will be made. Access remains until " + sub["next_billing_date"][:10] + "."
    elif op == "resume":
        if sub["status"] == "cancelled":
            raise HTTPException(400, "Subscription has ended. Please contact support to reactivate.")
        sub["cancel_at_period_end"] = False
        msg = "Your subscription will continue."
    else:
        raise HTTPException(400, "Unknown operation")
    await db.companies.update_one({"id": ctx.cid}, {"$set": {"subscription": sub}})
    await audit(ctx, f"subscription.{op}", "subscription", ctx.cid)
    await notify(ctx.cid, "Subscription updated", msg, "billing")
    await notify("platform", f"Subscription {op}", f"{ctx.company['legal_name']}: {msg}", "billing")
    return {"subscription": sub, "message": msg}


@router.get("/subscription/invoices/{iid}/pdf")
async def my_inv_pdf(iid: str, ctx: Ctx = Depends(any_company)):
    from routes_admin import _sub_pdf
    inv = await db.sub_invoices.find_one({"id": iid, "company_id": ctx.cid}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    return Response(await _sub_pdf(inv), media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename={inv['number']}.pdf"})


# ---------- data export ----------
EXPORT = {"loads": "loads", "customers": "crm_customers", "carriers": "crm_carriers", "facilities": "crm_facilities", "drivers": "crm_drivers",
          "invoices": "invoices", "transactions": "transactions", "files": "files", "onboarding": "onboarding", "reviews": "carrier_reviews",
          "carrier_reports": "carrier_reports", "activity_history": "audit_logs", "tickets": "tickets"}


@router.get("/export")
async def export(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, op=False, admin=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, coll in EXPORT.items():
            rows = await db[coll].find({"company_id": ctx.cid}, {"_id": 0}).to_list(100000)
            z.writestr(f"json/{name}.json", json.dumps(rows, default=str, indent=1))
            if rows:
                keys = sorted({k for r in rows for k in r.keys()})
                s = io.StringIO()
                w = csv.DictWriter(s, fieldnames=keys)
                w.writeheader()
                for r in rows:
                    w.writerow({k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v) for k, v in r.items()})
                z.writestr(f"csv/{name}.csv", s.getvalue())
        z.writestr("company.json", json.dumps(ctx.company, default=str, indent=1))
    await audit(ctx, "company.data_export", "company", ctx.cid)
    await alert("data_export", f"{ctx.actor} exported all company data for {ctx.company['legal_name']}.", "low", ctx.cid)
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": "attachment; filename=rceva911_export.zip"})


@router.get("/audit")
async def company_audit(entity_id: Optional[str] = None, ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, admin=True, op=False)
    f = {"company_id": ctx.cid, "action": {"$not": {"$regex": "^superadmin\\."}}}
    if entity_id:
        f["entity_id"] = entity_id
    return await db.audit_logs.find(f, {"_id": 0, "super_admin": 0}).sort("seq", -1).to_list(500)
