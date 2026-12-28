import io
import csv
import zipfile
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from typing import Optional, List
from core import db, get_ctx, Ctx, require_super, now, iso, nid, audit, notify, parse_dt, rx, IMP_MINUTES, P
from billing import new_subscription, run_all, record_payment, PLAN_AMOUNT
from pdfs import invoice_pdf

router = APIRouter(prefix="/api/admin")


def sup(ctx: Ctx = Depends(get_ctx)):
    return require_super(ctx)


@router.get("/dashboard")
async def dashboard(ctx: Ctx = Depends(sup)):
    by = {}
    async for r in db.companies.aggregate([{"$group": {"_id": {"t": "$type", "s": "$status"}, "n": {"$sum": 1}}}]):
        by.setdefault(r["_id"]["t"], {})[r["_id"]["s"]] = r["n"]
    def tot(t):
        return sum(by.get(t, {}).values())
    def st(s):
        return sum(v.get(s, 0) for v in by.values())
    subs = {}
    async for r in db.companies.aggregate([{"$match": {"subscription": {"$ne": None}}}, {"$group": {"_id": "$subscription.status", "n": {"$sum": 1}}}]):
        subs[r["_id"]] = r["n"]
    n = now()
    m0 = n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    y0 = m0.replace(month=1)
    async def rev(since):
        r = await db.sub_invoices.aggregate([{"$match": {"status": "paid", "paid_at": {"$gte": iso(since)}}}, {"$group": {"_id": None, "s": {"$sum": "$amount"}}}]).to_list(1)
        return r[0]["s"] if r else 0
    week = iso(n + timedelta(days=7))
    active_cut = iso(n - timedelta(days=30))
    return {
        "brokerages": tot("brokerage"), "carriers": tot("carrier"), "shippers": tot("shipper"),
        "pending": st("pending") + st("info_requested"), "approved": st("approved"), "rejected": st("rejected"),
        "paused": st("paused"), "blocked": st("blocked"), "suspended": st("suspended"), "cancelled": subs.get("cancelled", 0),
        "active_subscriptions": subs.get("active", 0), "trialing": subs.get("trialing", 0), "past_due": subs.get("past_due", 0),
        "sub_suspended": subs.get("suspended", 0),
        "paid_companies": len(await db.sub_invoices.distinct("company_id", {"status": "paid"})),
        "users": await db.users.count_documents({"role": {"$ne": "super_admin"}}),
        "active_users": await db.users.count_documents({"last_login": {"$gte": active_cut}, "status": "active"}),
        "inactive_users": await db.users.count_documents({"status": {"$in": ["inactive", "deleted"]}}),
        "monthly_revenue": await rev(m0), "annual_revenue": await rev(y0),
        "failed_payments": await db.sub_invoices.count_documents({"status": "failed"}),
        "pending_payments": await db.sub_invoices.count_documents({"status": "pending"}),
        "upcoming_renewals": await db.companies.count_documents({"subscription.next_billing_date": {"$lte": week, "$gte": iso(n)}}),
        "cancellation_requests": await db.companies.count_documents({"subscription.cancel_at_period_end": True, "subscription.status": {"$in": ["trialing", "active"]}}),
        "open_tickets": await db.tickets.count_documents({"status": {"$in": ["open", "in_progress", "awaiting_customer"]}}),
        "security_alerts": await db.security_alerts.count_documents({"status": "open"}),
        "pending_appeals": await db.appeals.count_documents({"status": "pending"}),
        "pending_reports": await db.carrier_reports.count_documents({"status": "pending_review"}),
        "loads_total": await db.loads.count_documents({}),
        "conversion": {"trialing": subs.get("trialing", 0), "converted": len(await db.sub_invoices.distinct("company_id", {"status": "paid"}))},
    }


@router.get("/companies")
async def companies(type: Optional[str] = None, status: Optional[str] = None, q: Optional[str] = None, ctx: Ctx = Depends(sup)):
    f = {}
    if type:
        f["type"] = type
    if status:
        f["status"] = status
    if q:
        f["$or"] = [{"legal_name": rx(q)}, {"mc": rx(q)}, {"dot": rx(q)}, {"email": rx(q)}]
    rows = await db.companies.find(f, {"_id": 0}).sort("created_at", -1).to_list(500)
    for r in rows:
        r["user_count"] = await db.users.count_documents({"company_id": r["id"], "status": {"$in": ["active", "invited"]}})
        r["removed_users"] = await db.users.count_documents({"company_id": r["id"], "status": {"$in": ["inactive", "deleted"]}})
        sub = r.get("subscription") or {}
        r["monthly_cost"] = sub.get("amount") if r.get("type") == "brokerage" and sub.get("status") not in (None, "cancelled") else 0
    return rows


@router.get("/companies/{cid}")
async def company_detail(cid: str, ctx: Ctx = Depends(sup)):
    c = await db.companies.find_one({"id": cid}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Company not found")
    from matching import scan_company
    users = await db.users.find({"company_id": cid}, {"_id": 0, "password_hash": 0, "security_answer_hash": 0}).to_list(1000)
    counts = {r["_id"]: r["n"] async for r in db.loads.aggregate([{"$match": {"company_id": cid, "status": {"$nin": ["completed", "cancelled"]}}}, {"$group": {"_id": "$assigned_user_id", "n": {"$sum": 1}}}])}
    for u in users:
        u["open_loads"] = counts.get(u["user_id"], 0)
    gone = [u["user_id"] for u in users if u.get("status") in ("inactive", "deleted")]
    orphan = await db.loads.find({"company_id": cid, "status": {"$nin": ["completed", "cancelled"]}, "$or": [{"assigned_user_id": {"$in": gone}}, {"orphaned": True}]},
                                 {"_id": 0, "id": 1, "load_number": 1, "status": 1, "assigned_user_name": 1, "assigned_user_id": 1, "pickup_at": 1}).to_list(500)
    sub = c.get("subscription") or {}
    active = sum(1 for u in users if u.get("status") in ("active", "invited"))
    return {"company": c, "matches": await scan_company(cid), "orphaned_loads": orphan,
            "cost": {"monthly": sub.get("amount", 0) if c["type"] == "brokerage" else 0, "active_users": active, "removed_users": len(gone),
                     "per_user": round(sub.get("amount", 0) / active, 2) if c["type"] == "brokerage" and active else 0,
                     "paid_total": sum(i["amount"] for i in await db.sub_invoices.find({"company_id": cid, "status": "paid"}, {"_id": 0, "amount": 1}).to_list(1000))},
            "users": users,
            "invoices": await db.sub_invoices.find({"company_id": cid}, {"_id": 0}).sort("issued_at", -1).to_list(200),
            "appeals": await db.appeals.find({"company_id": cid}, {"_id": 0}).to_list(50),
            "access_log": await db.impersonation_sessions.find({"company_id": cid}, {"_id": 0}).sort("started_at", -1).to_list(50),
            "stats": {"loads": await db.loads.count_documents({"company_id": cid}), "customers": await db.crm_customers.count_documents({"company_id": cid}),
                      "carriers": await db.crm_carriers.count_documents({"company_id": cid})}}


class ActionIn(BaseModel):
    action: str
    reason: Optional[str] = None


TRANSITIONS = {"approve": "approved", "reject": "rejected", "request_info": "info_requested", "pause": "paused", "unpause": "approved",
               "block": "blocked", "unblock": "approved", "suspend": "suspended", "reactivate": "approved"}
NEEDS_REASON = {"reject", "request_info", "pause", "block", "suspend"}


@router.post("/companies/{cid}/action")
async def company_action(cid: str, body: ActionIn, ctx: Ctx = Depends(sup)):
    if body.action not in TRANSITIONS:
        raise HTTPException(400, "Unknown action")
    if body.action in NEEDS_REASON and not (body.reason or "").strip():
        raise HTTPException(422, "A reason is required for this action")
    c = await db.companies.find_one({"id": cid}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Company not found")
    new = TRANSITIONS[body.action]
    upd = {"status": new}
    if body.action == "approve" and c["type"] == "brokerage" and not c.get("subscription"):
        upd["subscription"] = new_subscription()
    if body.action == "block":
        for kind in ("mc", "dot", "tax_id"):
            from core import norm_mc
            v = norm_mc(c.get(kind))
            if v:
                await db.blocked_identifiers.update_one({"kind": kind, "value": v}, {"$set": {"active": True, "company_id": cid, "at": iso(), "by": ctx.real_user["email"], "reason": body.reason}}, upsert=True)
        uids = await db.users.distinct("user_id", {"company_id": cid})
        await db.user_sessions.delete_many({"user_id": {"$in": uids}})
    if body.action == "unblock":
        await db.blocked_identifiers.update_many({"company_id": cid}, {"$set": {"active": False}})
    hist = {"status": new, "at": iso(), "by": ctx.real_user["email"], "reason": body.reason, "action": body.action}
    await db.companies.update_one({"id": cid}, {"$set": upd, "$push": {"status_history": hist}})
    await audit(ctx, f"company.{body.action}", "company", cid, {"status": {"old": c["status"], "new": new}}, body.reason, company_id=cid)
    msgs = {"approved": "Your company account has been approved. Welcome to RC.EVA911.", "rejected": f"Your registration was not approved. Reason: {body.reason}",
            "info_requested": f"Additional information is required: {body.reason}", "paused": f"Your company account has been paused. Reason: {body.reason}",
            "blocked": "Your company account has been blocked by RC.EVA911 Super Administration.", "suspended": f"Your company account has been suspended. Reason: {body.reason}"}
    await notify(cid, "Account status updated", msgs.get(new, f"Status changed to {new}."), "registration")
    return {"status": new}


class CreateCoIn(BaseModel):
    type: str
    legal_name: str
    dba: Optional[str] = None
    mc: Optional[str] = None
    dot: Optional[str] = None
    tax_id: Optional[str] = None
    phone: str
    email: str
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    zip: Optional[str] = None
    country: Optional[str] = "United States"
    business_type: Optional[str] = None
    admin_name: str
    admin_email: str
    password: str
    approve: bool = True


@router.post("/companies")
async def create_company(body: CreateCoIn, ctx: Ctx = Depends(sup)):
    """Super Admin registers a company on someone's behalf (e.g. they had trouble registering)."""
    from routes_auth import create_company_account, CompanyAccountIn
    data = CompanyAccountIn(**body.model_dump(exclude={"approve"}))
    company, user = await create_company_account(data, ctx.real_user["email"], status="approved" if body.approve else "pending", created_by_super=True)
    await audit(ctx, "superadmin.company_created", "company", company["id"], {"admin_email": {"old": None, "new": user["email"]}}, company_id=company["id"])
    return {"company": company, "login_email": user["email"]}


class PwIn(BaseModel):
    password: str


@router.post("/users/{uid}/set-password")
async def set_password(uid: str, body: PwIn, ctx: Ctx = Depends(sup)):
    from auth_core import check_policy, hash_pw
    u = await db.users.find_one({"user_id": uid}, {"_id": 0})
    if not u:
        raise HTTPException(404, "User not found")
    check_policy(body.password)
    await db.users.update_one({"user_id": uid}, {"$set": {"password_hash": hash_pw(body.password), "password_changed_at": iso(), "failed_attempts": 0, "failed_answers": 0, "locked": False, "lock_reason": None}})
    await db.user_sessions.delete_many({"user_id": uid})
    await audit(ctx, "superadmin.password_set", "user", uid, company_id=u.get("company_id"))
    return {"ok": True}


@router.get("/identity-matches")
async def identity_matches(ctx: Ctx = Depends(sup)):
    from matching import scan_company
    out = []
    async for c in db.companies.find({"identity_match_count": {"$gt": 0}}, {"_id": 0, "id": 1, "legal_name": 1, "type": 1, "status": 1}):
        m = await scan_company(c["id"])
        if m:
            out.append({**c, "matches": m})
    return out


@router.post("/identity-matches/rescan")
async def rescan(ctx: Ctx = Depends(sup)):
    from matching import scan_all
    return {"matches": await scan_all()}


class SettingIn(BaseModel):
    value: str


@router.get("/settings/payment-instructions")
async def get_pay_instr(ctx: Ctx = Depends(sup)):
    from billing import pay_instructions
    return {"value": await pay_instructions()}


@router.put("/settings/payment-instructions")
async def set_pay_instr(body: SettingIn, ctx: Ctx = Depends(sup)):
    await db.settings.update_one({"id": "payment_instructions"}, {"$set": {"value": body.value[:3000], "at": iso()}}, upsert=True)
    await audit(ctx, "superadmin.payment_instructions_updated", "platform")
    return {"ok": True}


@router.post("/users/{uid}/{op}")
async def user_lock(uid: str, op: str, ctx: Ctx = Depends(sup)):
    if op not in ("lock", "unlock"):
        raise HTTPException(400, "Unknown operation")
    u = await db.users.find_one({"user_id": uid}, {"_id": 0})
    if not u:
        raise HTTPException(404, "User not found")
    await db.users.update_one({"user_id": uid}, {"$set": {"locked": op == "lock", "failed_attempts": 0, "failed_answers": 0, "lock_reason": "admin_lock" if op == "lock" else None}})
    await audit(ctx, f"user.{op}", "user", uid, company_id=u.get("company_id"))
    return {"ok": True}


class ImpIn(BaseModel):
    company_id: str
    user_id: Optional[str] = None
    reason: Optional[str] = None


@router.post("/impersonate")
async def impersonate(body: ImpIn, ctx: Ctx = Depends(sup)):
    c = await db.companies.find_one({"id": body.company_id}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Company not found")
    target = None
    if body.user_id:
        target = await db.users.find_one({"user_id": body.user_id, "company_id": c["id"]}, {"_id": 0})
        if not target:
            raise HTTPException(404, "User not found in this company")
    else:
        target = await db.users.find_one({"company_id": c["id"], "is_admin": True}, {"_id": 0})
    imp = {"id": nid("imp_"), "company_id": c["id"], "user_id": target["user_id"] if target else None, "mode": "view",
           "started_at": iso(), "expires_at": iso(now() + timedelta(minutes=IMP_MINUTES)), "company_name": c["legal_name"],
           "user_name": (target or {}).get("name") or (target or {}).get("email") or "Company Administrator", "company_type": c["type"]}
    await db.user_sessions.update_one({"session_token": ctx.session["session_token"]}, {"$set": {"imp": imp}})
    await db.impersonation_sessions.insert_one({**imp, "admin_email": ctx.real_user["email"], "reason": body.reason, "modules": [], "actions": [], "ended_at": None})
    await audit(ctx, "superadmin.access_start", "company", c["id"], {"user": imp["user_name"], "mode": "view"}, body.reason, company_id=c["id"])
    return imp


class EditIn(BaseModel):
    reason: str


@router.post("/impersonate/edit")
async def imp_edit(body: EditIn, ctx: Ctx = Depends(sup)):
    imp = ctx.session.get("imp")
    if not imp:
        raise HTTPException(400, "No active support session")
    if len(body.reason.strip()) < 5:
        raise HTTPException(422, "Please provide a clear reason for enabling Edit Mode")
    imp["mode"] = "edit"
    await db.user_sessions.update_one({"session_token": ctx.session["session_token"]}, {"$set": {"imp.mode": "edit"}})
    await db.impersonation_sessions.update_one({"id": imp["id"]}, {"$set": {"mode": "edit", "edit_reason": body.reason, "edit_at": iso()}})
    await audit(ctx, "superadmin.edit_mode_enabled", "company", imp["company_id"], None, body.reason, company_id=imp["company_id"])
    return imp


@router.post("/impersonate/stop")
async def imp_stop(ctx: Ctx = Depends(sup)):
    imp = ctx.session.get("imp")
    if imp:
        await db.user_sessions.update_one({"session_token": ctx.session["session_token"]}, {"$unset": {"imp": ""}})
        await db.impersonation_sessions.update_one({"id": imp["id"]}, {"$set": {"ended_at": iso()}})
        await audit(ctx, "superadmin.access_end", "company", imp["company_id"], company_id=imp["company_id"])
    return {"ok": True}


@router.get("/access-log")
async def access_log(ctx: Ctx = Depends(sup)):
    return await db.impersonation_sessions.find({}, {"_id": 0}).sort("started_at", -1).to_list(300)


@router.get("/billing")
async def billing(ctx: Ctx = Depends(sup)):
    await run_all()
    comps = await db.companies.find({"type": "brokerage"}, {"_id": 0, "id": 1, "legal_name": 1, "status": 1, "subscription": 1}).to_list(2000)
    for c in comps:
        agg = await db.sub_invoices.aggregate([{"$match": {"company_id": c["id"]}}, {"$group": {"_id": "$status", "n": {"$sum": 1}, "s": {"$sum": "$amount"}}}]).to_list(10)
        c["invoice_stats"] = {a["_id"]: {"count": a["n"], "amount": a["s"]} for a in agg}
        c["outstanding"] = sum(v["amount"] for k, v in c["invoice_stats"].items() if k in ("pending", "failed"))
    return {"companies": comps, "plan_amount": PLAN_AMOUNT}


@router.get("/invoices")
async def invoices(status: Optional[str] = None, company_id: Optional[str] = None, ctx: Ctx = Depends(sup)):
    f = {}
    if status:
        f["status"] = status
    if company_id:
        f["company_id"] = company_id
    return await db.sub_invoices.find(f, {"_id": 0}).sort("issued_at", -1).to_list(2000)


class PayIn(BaseModel):
    method: str = "Manual reconciliation"
    reference: Optional[str] = None


@router.post("/invoices/{iid}/record-payment")
async def rec_pay(iid: str, body: PayIn, ctx: Ctx = Depends(sup)):
    inv = await record_payment(iid, body.method, body.reference, ctx.real_user["email"])
    if not inv:
        raise HTTPException(400, "Invoice not found or already paid")
    await audit(ctx, "subscription.payment_recorded", "sub_invoice", iid, {"status": {"old": inv["status"], "new": "paid"}}, body.reference, company_id=inv["company_id"])
    return {"ok": True}


@router.post("/billing/run")
async def run_billing(ctx: Ctx = Depends(sup)):
    await run_all()
    return {"ok": True}


async def _sub_pdf(inv):
    c = await db.companies.find_one({"id": inv["company_id"]}, {"_id": 0}) or {}
    platform = {"legal_name": "RC.EVA911", "email": "RCEVA911@GMAIL.COM", "mc": None, "dot": None}
    lines = [(f"Standard Plan subscription {inv['period_start'][:10]} to {inv['period_end'][:10]}", inv["amount"])]
    return invoice_pdf({**inv, "title": "SUBSCRIPTION INVOICE", "due_date": inv["issued_at"]}, platform, f"{c.get('legal_name','')} - {c.get('email','')}", lines)


@router.get("/invoices/{iid}/pdf")
async def inv_pdf(iid: str, ctx: Ctx = Depends(sup)):
    inv = await db.sub_invoices.find_one({"id": iid}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    return Response(await _sub_pdf(inv), media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename={inv['number']}.pdf"})


@router.get("/invoices-export")
async def export_invoices(start: str, end: str, company_ids: Optional[str] = None, ctx: Ctx = Depends(sup)):
    f = {"issued_at": {"$gte": start, "$lte": end + "T23:59:59"}}
    if company_ids:
        f["company_id"] = {"$in": company_ids.split(",")}
    buf = io.BytesIO()
    rows = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        async for inv in db.sub_invoices.find(f, {"_id": 0}).sort("issued_at", 1):
            z.writestr(f"invoices/{inv['company_name'][:40].replace('/', '-')}/{inv['number']}.pdf", await _sub_pdf(inv))
            rows.append([inv["number"], inv["company_name"], inv["issued_at"][:10], inv["period_start"][:10], inv["period_end"][:10], inv["amount"], inv["currency"], inv["status"], (inv.get("paid_at") or "")[:10]])
        s = io.StringIO()
        w = csv.writer(s)
        w.writerow(["Invoice", "Company", "Issued", "Period Start", "Period End", "Amount", "Currency", "Status", "Paid At"])
        w.writerows(rows)
        z.writestr("billing_summary.csv", s.getvalue())
    await audit(ctx, "billing.bulk_export", "sub_invoice", None, {"count": {"old": None, "new": len(rows)}}, f"{start} to {end}", company_id="platform")
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f"attachment; filename=invoices_{start}_{end}.zip"})


@router.get("/appeals")
async def appeals(ctx: Ctx = Depends(sup)):
    return await db.appeals.find({}, {"_id": 0}).sort("created_at", -1).to_list(300)


class DecisionIn(BaseModel):
    decision: str
    reason: Optional[str] = None


@router.post("/appeals/{aid}")
async def decide_appeal(aid: str, body: DecisionIn, ctx: Ctx = Depends(sup)):
    a = await db.appeals.find_one({"id": aid}, {"_id": 0})
    if not a or a["status"] != "pending":
        raise HTTPException(400, "Appeal not found or already decided")
    if body.decision not in ("approved", "rejected"):
        raise HTTPException(400, "Invalid decision")
    await db.appeals.update_one({"id": aid}, {"$set": {"status": body.decision, "decided_by": ctx.real_user["email"], "decided_at": iso(), "decision_reason": body.reason}})
    if body.decision == "approved":
        await company_action(a["company_id"], ActionIn(action="unblock", reason=f"Reinstatement approved: {body.reason or ''}"), ctx)
    else:
        await notify(a["company_id"], "Reinstatement request reviewed", f"Your reinstatement request was not approved. {body.reason or ''}", "registration")
    return {"ok": True}


@router.get("/blocked-identifiers")
async def blocked(ctx: Ctx = Depends(sup)):
    return await db.blocked_identifiers.find({"active": True}, {"_id": 0}).to_list(1000)


@router.get("/audit")
async def audit_logs(company_id: Optional[str] = None, entity: Optional[str] = None, ctx: Ctx = Depends(sup)):
    f = {}
    if company_id:
        f["company_id"] = company_id
    if entity:
        f["entity"] = entity
    return await db.audit_logs.find(f, {"_id": 0}).sort("seq", -1).to_list(500)


@router.get("/audit/verify")
async def verify(ctx: Ctx = Depends(sup)):
    import hashlib, json
    prev = "GENESIS"
    n = 0
    async for e in db.audit_logs.find({}, {"_id": 0}).sort("seq", 1):
        h = e.pop("hash")
        if e["prev_hash"] != prev or hashlib.sha256(json.dumps(e, sort_keys=True, default=str).encode()).hexdigest() != h:
            return {"valid": False, "broken_at_seq": e["seq"], "checked": n}
        prev = h
        n += 1
    return {"valid": True, "checked": n}


@router.get("/alerts")
async def alerts(ctx: Ctx = Depends(sup)):
    return await db.security_alerts.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)


@router.post("/alerts/{aid}/resolve")
async def resolve_alert(aid: str, body: DecisionIn, ctx: Ctx = Depends(sup)):
    await db.security_alerts.update_one({"id": aid}, {"$set": {"status": "resolved", "resolved_by": ctx.real_user["email"], "resolution": body.reason, "resolved_at": iso()}})
    await audit(ctx, "security_alert.resolved", "security_alert", aid, None, body.reason, company_id="platform")
    return {"ok": True}


@router.get("/carrier-reports")
async def reports(ctx: Ctx = Depends(sup)):
    return await db.carrier_reports.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)


@router.post("/carrier-reports/{rid}")
async def moderate(rid: str, body: DecisionIn, ctx: Ctx = Depends(sup)):
    if body.decision not in ("published", "rejected", "removed"):
        raise HTTPException(400, "Invalid decision")
    if not (body.reason or "").strip():
        raise HTTPException(422, "A moderation reason is required")
    r = await db.carrier_reports.find_one({"id": rid}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Report not found")
    await db.carrier_reports.update_one({"id": rid}, {"$set": {"status": body.decision, "verification": "verified" if body.decision == "published" else body.decision},
                                                     "$push": {"history": {"at": iso(), "by": ctx.real_user["email"], "status": body.decision, "reason": body.reason}}})
    await audit(ctx, f"carrier_report.{body.decision}", "carrier_report", rid, {"status": {"old": r["status"], "new": body.decision}}, body.reason, company_id=r["company_id"])
    await notify(r["company_id"], "Carrier report reviewed", f"Your report on {r['carrier_name']} was {body.decision}.", "reports")
    return {"ok": True}


@router.get("/tickets")
async def tickets(status: Optional[str] = None, ctx: Ctx = Depends(sup)):
    f = {"status": status} if status else {}
    return await db.tickets.find(f, {"_id": 0, "messages": 0}).sort("updated_at", -1).to_list(500)


class TicketUpd(BaseModel):
    status: Optional[str] = None
    priority: Optional[str] = None
    assigned_to: Optional[str] = None
    resolution: Optional[str] = None


@router.put("/tickets/{tid}")
async def upd_ticket(tid: str, body: TicketUpd, ctx: Ctx = Depends(sup)):
    upd = {k: v for k, v in body.model_dump().items() if v is not None}
    upd["updated_at"] = iso()
    t = await db.tickets.find_one({"id": tid}, {"_id": 0})
    if not t:
        raise HTTPException(404, "Ticket not found")
    await db.tickets.update_one({"id": tid}, {"$set": upd})
    await notify(t["company_id"], f"Ticket {t['number']} updated", f"Status: {upd.get('status', t['status'])}", "support", f"/app/support?t={tid}")
    return {"ok": True}


@router.get("/contacts")
async def contacts(ctx: Ctx = Depends(sup)):
    return await db.contact_messages.find({}, {"_id": 0}).sort("created_at", -1).to_list(300)


@router.get("/users")
async def users(q: Optional[str] = None, ctx: Ctx = Depends(sup)):
    f = {"$or": [{"email": rx(q)}, {"name": rx(q)}]} if q else {}
    return await db.users.find(f, {"_id": 0, "password_hash": 0, "security_answer_hash": 0}).sort("created_at", -1).to_list(1000)



SKIP_DIRS = {"node_modules", ".git", "__pycache__", "build", ".emergent", "test_reports", ".pytest_cache", "tests", ".screenshots"}
SKIP_FILES = {"seed_test.py", "cleanup_test.py"}
BACKUP_SKIP = {"user_sessions", "auth_tokens", "login_failures"}
ROOT_FILES = ("README.md", "docker-compose.yml", "Caddyfile", ".env.example", ".gitignore", "design_guidelines.json")


def _secret(name):
    return name == ".env" or (name.startswith(".env.") and not name.endswith(".example"))


def _add_tree(z, src, prefix):
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        if p.is_file() and not (set(rel.parts) & SKIP_DIRS) and not _secret(p.name) and p.name not in SKIP_FILES and not p.name.endswith(".log"):
            z.write(p, f"{prefix}/{rel}")


@router.get("/free-hosting-package")
async def free_hosting_package(ctx: Ctx = Depends(sup)):
    from pathlib import Path
    site = Path("/app/deploy/public_html")
    if not (site / "index.html").is_file():
        raise HTTPException(409, "The website build is not ready yet")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in site.rglob("*"):
            if p.is_file():
                z.write(p, f"public_html/{p.relative_to(site)}")
        _add_tree(z, Path("/app/backend"), "backend_for_github")
        z.write("/app/docs/FREE_HOSTING.md", "FREE_HOSTING_GUIDE.md")
    await audit(ctx, "admin.free_hosting_package_downloaded", "platform")
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f"attachment; filename=rceva911_free_hosting_{iso()[:10]}.zip"})


@router.get("/source-code")
async def source_code(ctx: Ctx = Depends(sup)):
    from pathlib import Path
    root = Path("/app")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for sub in ("backend", "frontend", "scripts", "docs", "deploy", "memory"):
            _add_tree(z, root / sub, f"rceva911/{sub}")
        for f in ROOT_FILES:
            if (root / f).is_file():
                z.write(root / f, f"rceva911/{f}")
    await audit(ctx, "admin.source_code_downloaded", "platform")
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f"attachment; filename=rceva911_source_{iso()[:10]}.zip"})


@router.get("/data-backup")
async def data_backup(ctx: Ctx = Depends(sup)):
    from bson import json_util
    from storage import get_object
    from manage import file_paths
    buf = io.BytesIO()
    missing = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(set(await db.list_collection_names()) - BACKUP_SKIP):
            docs = await db[name].find({}).to_list(None)
            z.writestr(f"database/{name}.json", json_util.dumps(docs, json_options=json_util.CANONICAL_JSON_OPTIONS))
        for p in await file_paths():
            try:
                data, _ = await get_object(p)
                z.writestr(f"uploads/{p}", data)
            except Exception:
                missing.append(p)
        z.writestr("RESTORE.txt", "Contains customer data and password hashes: store securely. Sign-in sessions and reset links are not included.\n"
                   "Database: python manage.py import-json database/  (run inside the backend container or folder)\n"
                   "Files: copy the uploads/ folder contents into STORAGE_DIR (docker volume rc_uploads).\n"
                   + (f"Files that could not be read: {missing}\n" if missing else "All referenced files included.\n"))
    await audit(ctx, "admin.data_backup_downloaded", "platform", changes={"missing_files": {"old": None, "new": len(missing)}})
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f"attachment; filename=rceva911_data_{iso()[:10]}.zip"})