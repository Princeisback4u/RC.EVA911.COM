"""Operations features: carrier blocks + unblock requests, fraud score, check calls, customer check / ownership,
customer statements, carrier payment tracking."""
from datetime import timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from core import db, get_ctx, Ctx, require_company, iso, now, nid, audit, notify, norm_mc, rx, parse_dt

router = APIRouter(prefix="/api/ops")
P0 = {"_id": 0}
IN_TRANSIT = ["dispatched", "at_pickup", "picked_up", "on_route", "at_delivery"]
SEVERE = {"double_brokering", "load_hijacking", "theft", "fraud"}


def broker_ctx(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["brokerage"])
    return ctx


def mask(name):
    n = (name or "").strip()
    return f"{n[0].upper()}*****" if n else "*****"


def _low(v):
    return (v or "").strip().lower()


# ---------------- carrier blocks ----------------
def _block_filter(mc=None, dot=None, email=None):
    ors = []
    if norm_mc(mc):
        ors.append({"mc_norm": norm_mc(mc)})
    if norm_mc(dot):
        ors.append({"dot_norm": norm_mc(dot)})
    if _low(email) and "@" in _low(email):
        ors.append({"email": _low(email)})
    return {"$or": ors} if ors else None


async def own_block(cid, mc=None, dot=None, email=None):
    f = _block_filter(mc, dot, email)
    if not f:
        return None
    return await db.carrier_blocks.find_one({**f, "company_id": cid, "active": True}, P0)


class BlockIn(BaseModel):
    reason: str
    legal_name: Optional[str] = None
    mc: Optional[str] = None
    dot: Optional[str] = None
    email: Optional[str] = None
    carrier_id: Optional[str] = None


@router.get("/carrier-blocks")
async def list_blocks(q: Optional[str] = None, active: Optional[bool] = None, ctx: Ctx = Depends(broker_ctx)):
    f = {"company_id": ctx.cid}
    if active is not None:
        f["active"] = active
    if q:
        f["$or"] = [{"legal_name": rx(q)}, {"mc_norm": rx(norm_mc(q) or q)}, {"dot_norm": rx(norm_mc(q) or q)}, {"email": rx(q)}]
    return await db.carrier_blocks.find(f, P0).sort("updated_at", -1).to_list(1000)


@router.post("/carrier-blocks")
async def block(body: BlockIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.has("onboarding") and not ctx.has("crm"):
        raise HTTPException(403, "You do not have permission to block carriers")
    if len(body.reason.strip()) < 3:
        raise HTTPException(422, "Give a reason for blocking")
    rec = {}
    if body.carrier_id:
        rec = await db.crm_carriers.find_one({"id": body.carrier_id, "company_id": ctx.cid}, P0) or {}
    mc, dot, email = body.mc or rec.get("mc"), body.dot or rec.get("dot"), body.email or rec.get("email")
    if not (norm_mc(mc) or norm_mc(dot) or _low(email)):
        raise HTTPException(422, "MC, DOT or email is required to block a carrier")
    ex = await own_block(ctx.cid, mc, dot, email)
    if ex:
        raise HTTPException(409, f"Already blocked on {ex['blocked_at'][:10]}: {ex['reason']}")
    h = {"action": "blocked", "at": iso(), "by": ctx.actor, "reason": body.reason.strip()}
    prev = await db.carrier_blocks.find_one({**_block_filter(mc, dot, email), "company_id": ctx.cid, "active": False}, P0)
    doc = {"legal_name": body.legal_name or rec.get("legal_name") or (prev or {}).get("legal_name"), "mc": mc, "dot": dot, "mc_norm": norm_mc(mc), "dot_norm": norm_mc(dot),
           "email": _low(email) or None, "reason": body.reason.strip(), "active": True, "blocked_at": iso(), "blocked_by": ctx.actor, "updated_at": iso(),
           "company_name": ctx.company["legal_name"]}
    if prev:
        await db.carrier_blocks.update_one({"id": prev["id"]}, {"$set": doc, "$push": {"history": h}})
        bid = prev["id"]
    else:
        bid = nid("blk_")
        await db.carrier_blocks.insert_one({**doc, "id": bid, "company_id": ctx.cid, "history": [h]})
    await audit(ctx, "carrier.blocked", "carrier_block", bid, {"mc": {"old": None, "new": mc}}, body.reason)
    return await db.carrier_blocks.find_one({"id": bid}, P0)


class ReasonIn(BaseModel):
    reason: Optional[str] = ""


async def _unblock(ctx, b, reason, approved_from=None):
    h = {"action": "unblocked", "at": iso(), "by": ctx.actor, "reason": reason or "", **({"requested_by": approved_from} if approved_from else {})}
    await db.carrier_blocks.update_one({"id": b["id"]}, {"$set": {"active": False, "unblocked_at": iso(), "unblocked_by": ctx.actor, "updated_at": iso()}, "$push": {"history": h}})
    await audit(ctx, "carrier.unblocked", "carrier_block", b["id"], None, reason)


@router.post("/carrier-blocks/{bid}/unblock")
async def unblock(bid: str, body: ReasonIn, ctx: Ctx = Depends(broker_ctx)):
    """Company admin unblocks directly. Any other user creates an unblock request for the admin."""
    b = await db.carrier_blocks.find_one({"id": bid, "company_id": ctx.cid, "active": True}, P0)
    if not b:
        raise HTTPException(404, "Active block not found")
    if ctx.is_admin:
        await _unblock(ctx, b, body.reason)
        return {"ok": True, "unblocked": True}
    if await db.unblock_requests.find_one({"block_id": bid, "status": "pending", "requested_by_id": ctx.uid}, {"_id": 1}):
        raise HTTPException(409, "You already asked your administrator to unblock this carrier")
    r = {"id": nid("ubr_"), "company_id": ctx.cid, "block_id": bid, "carrier": b.get("legal_name"), "mc": b.get("mc"), "block_reason": b["reason"],
         "reason": body.reason or "", "requested_by_id": ctx.uid, "requested_by": ctx.actor, "status": "pending", "created_at": iso()}
    await db.unblock_requests.insert_one(r.copy())
    async for a in db.users.find({"company_id": ctx.cid, "is_admin": True, "status": "active"}, {"_id": 0, "user_id": 1}):
        await notify(ctx.cid, "Unblock request", f"{ctx.actor} asked to unblock {b.get('legal_name') or 'carrier'} (MC {b.get('mc') or '-'}). Reason: {body.reason or '-'}", "carriers", "/app/onboarding?tab=blocked", user_id=a["user_id"])
    await audit(ctx, "carrier.unblock_requested", "carrier_block", bid, None, body.reason)
    return {"ok": True, "unblocked": False, "request_id": r["id"]}


@router.get("/unblock-requests")
async def unblock_requests(ctx: Ctx = Depends(broker_ctx)):
    f = {"company_id": ctx.cid}
    if not ctx.is_admin:
        f["requested_by_id"] = ctx.uid
    return await db.unblock_requests.find(f, P0).sort("created_at", -1).to_list(500)


@router.post("/unblock-requests/{rid}/{decision}")
async def decide_unblock(rid: str, decision: str, body: ReasonIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can approve unblock requests")
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "Invalid decision")
    r = await db.unblock_requests.find_one({"id": rid, "company_id": ctx.cid, "status": "pending"}, P0)
    if not r:
        raise HTTPException(404, "Request not found")
    if decision == "approve":
        b = await db.carrier_blocks.find_one({"id": r["block_id"], "active": True}, P0)
        if b:
            await _unblock(ctx, b, body.reason or r.get("reason"), approved_from=r["requested_by"])
    await db.unblock_requests.update_one({"id": rid}, {"$set": {"status": "approved" if decision == "approve" else "rejected", "decided_by": ctx.actor, "decided_at": iso(), "decision_note": body.reason}})
    await notify(ctx.cid, f"Unblock request {'approved' if decision == 'approve' else 'rejected'}", f"{r.get('carrier')} (MC {r.get('mc') or '-'}). {'You can now assign this carrier.' if decision == 'approve' else body.reason or ''}", "carriers", "/app/onboarding?tab=blocked", user_id=r["requested_by_id"])
    return {"ok": True}


@router.get("/carrier-blocks/lookup")
async def blocks_lookup(mc: Optional[str] = None, dot: Optional[str] = None, email: Optional[str] = None, name: Optional[str] = None, ctx: Ctx = Depends(broker_ctx)):
    """Platform-wide: which brokerages blocked this carrier, why, and when it was blocked / unblocked."""
    f = _block_filter(mc, dot, email)
    if name and name.strip():
        f = {"$or": (f or {"$or": []})["$or"] + [{"legal_name": rx(name)}]}
    if not f:
        return []
    rows = await db.carrier_blocks.find(f, P0).sort("updated_at", -1).to_list(200)
    return [{k: r.get(k) for k in ("id", "company_name", "legal_name", "mc", "dot", "reason", "active", "blocked_at", "unblocked_at", "history")} | {"mine": r["company_id"] == ctx.cid} for r in rows]


# ---------------- fraud score ----------------
async def fraud_score(mc=None, cid=None, crm=None):
    from matching import lookup
    mcn = norm_mc(mc or (crm or {}).get("mc"))
    crm = crm or (await db.crm_carriers.find_one({"company_id": cid, "mc_norm": mcn}, P0) if mcn and cid else None) or {}
    dotn = norm_mc(crm.get("dot"))
    f, pts = [], 0

    def add(label, p):
        nonlocal pts
        f.append({"label": label, "points": p})
        pts += p
    reps = await db.carrier_reports.find({"mc_norm": mcn, "status": "published"}, {"_id": 0, "category": 1, "category_label": 1}).to_list(50) if mcn else []
    if reps:
        add(f"{len(reps)} verified incident report(s): " + ", ".join(sorted({r.get('category_label') or r['category'] for r in reps})), min(60, sum(35 if r["category"] in SEVERE else 15 for r in reps)))
    dec = await db.carrier_decisions.count_documents({"mc_norm": mcn, "active": True, "decision": "not_approved", "published": True, "company_id": {"$ne": cid}}) if mcn else 0
    if dec:
        add(f"Not approved by {dec} other brokerage(s)", min(30, 10 * dec))
    bf = _block_filter(mcn, dotn, crm.get("email"))
    if bf:
        other = await db.carrier_blocks.count_documents({**bf, "active": True, "company_id": {"$ne": cid}})
        if other:
            add(f"Blocked by {other} other brokerage(s)", min(45, 15 * other))
        if cid and await db.carrier_blocks.find_one({**bf, "active": True, "company_id": cid}, {"_id": 1}):
            add("In your blocked list", 40)
    co = await db.companies.find_one({"type": "carrier", "mc_norm": mcn}, P0) if mcn else None
    email, phone = crm.get("email") or (co or {}).get("email"), crm.get("phone") or (co or {}).get("phone")
    if email or phone:
        ms = await lookup(email, phone, exclude_company=(co or {}).get("id"))
        brk = {m["company_id"] for m in ms if m.get("company_type") == "brokerage" and m["source"] in ("company", "user")}
        car = {m["company_id"] for m in ms if m.get("company_type") == "carrier" and m["source"] == "company"}
        if brk:
            add(f"Same email/phone as {len(brk)} brokerage account(s) (possible double broker)", min(40, 20 * len(brk)))
        if car:
            add(f"Same email/phone as {len(car)} other carrier company(ies)", min(30, 15 * len(car)))
    today = iso()[:10]
    for k, lbl in (("insurance_expiry", "Insurance expired"), ("authority_expiry", "Authority expired"), ("agreement_expiry", "Carrier agreement expired")):
        if crm.get(k) and crm[k][:10] < today:
            add(lbl, 15)
    if crm.get("authority_status") and crm["authority_status"].lower() not in ("active", "authorized", "valid"):
        add(f"Authority status: {crm['authority_status']}", 15)
    if co:
        if co.get("status") in ("blocked", "suspended"):
            add(f"Carrier account {co['status']} on RC.EVA911", 40)
        elif parse_dt(co["created_at"]) > now() - timedelta(days=30):
            add("Registered on RC.EVA911 less than 30 days ago", 10)
    elif mcn:
        add("Not registered on RC.EVA911 (identity not verified)", 5)
    score = min(100, pts)
    return {"mc_norm": mcn, "score": score, "level": "high" if score >= 60 else "medium" if score >= 30 else "low", "factors": f}


@router.get("/fraud")
async def fraud(mc: Optional[str] = None, carrier_id: Optional[str] = None, ctx: Ctx = Depends(broker_ctx)):
    crm = await db.crm_carriers.find_one({"id": carrier_id, "company_id": ctx.cid}, P0) if carrier_id else None
    return await fraud_score(mc, ctx.cid, crm)


@router.get("/setup-carriers")
async def setup_carriers(q: Optional[str] = None, ctx: Ctx = Depends(broker_ctx)):
    """Every carrier this company has sent setup to, with its block status and fraud score."""
    f = {"company_id": ctx.cid}
    if q:
        f["$or"] = [{"data.legal_name": rx(q)}, {"data.mc": rx(q)}, {"data.dot": rx(q)}, {"carrier_email": rx(q)}, {"data.email": rx(q)}]
    rows = await db.onboarding.find(f, {"_id": 0, "id": 1, "status": 1, "carrier_email": 1, "data": 1, "created_at": 1, "submitted_at": 1, "token": 1}).sort("created_at", -1).to_list(1000)
    out = []
    for a in rows:
        d = a.get("data") or {}
        b = await own_block(ctx.cid, d.get("mc"), d.get("dot"), a.get("carrier_email") or d.get("email"))
        fr = await fraud_score(d.get("mc"), ctx.cid) if d.get("mc") else None
        out.append({"id": a["id"], "status": a["status"], "legal_name": d.get("legal_name"), "mc": d.get("mc"), "dot": d.get("dot"), "email": a.get("carrier_email") or d.get("email"),
                    "phone": d.get("phone"), "created_at": a["created_at"], "block": b, "fraud": fr})
    return out


# ---------------- check calls ----------------
def cc_hours(company):
    try:
        return max(1, min(24, int((company.get("settings") or {}).get("check_call_hours") or 4)))
    except (TypeError, ValueError):
        return 4


def last_contact(ld):
    ts = [ld.get("last_check_call_at")] + [u.get("at") for u in ld.get("updates") or []]
    ts = [t for t in ts if t]
    return max(ts) if ts else ld.get("created_at")


class CheckCallIn(BaseModel):
    location: str
    note: Optional[str] = None
    eta: Optional[str] = None
    contact: Optional[str] = None


@router.post("/loads/{lid}/check-calls")
async def add_check_call(lid: str, body: CheckCallIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.has("loads") and not ctx.has("tracking"):
        raise HTTPException(403, "You do not have permission to log check calls")
    ld = await db.loads.find_one({"id": lid, "company_id": ctx.cid}, {"_id": 0, "id": 1})
    if not ld:
        raise HTTPException(404, "Load not found")
    if not body.location.strip():
        raise HTTPException(422, "Enter the driver's current location")
    cc = {"id": nid("cc_"), "at": iso(), "by": ctx.actor, "location": body.location.strip()[:200], "note": (body.note or "")[:500], "eta": body.eta, "contact": body.contact}
    await db.loads.update_one({"id": lid}, {"$push": {"check_calls": cc}, "$set": {"last_check_call_at": cc["at"]}})
    await audit(ctx, "load.check_call", "load", lid, {"location": {"old": None, "new": cc["location"]}})
    return cc


async def due_check_calls(company):
    hrs = cc_hours(company)
    cutoff = now() - timedelta(hours=hrs)
    rows = await db.loads.find({"company_id": company["id"], "status": {"$in": IN_TRANSIT}},
                               {"_id": 0, "id": 1, "load_number": 1, "status": 1, "carrier_name": 1, "driver_name": 1, "driver_phone": 1, "assigned_user_id": 1, "assigned_user_name": 1,
                                "last_check_call_at": 1, "updates": 1, "created_at": 1, "pickup": 1, "delivery": 1, "check_calls": {"$slice": -1}}).to_list(2000)
    out = []
    for r in rows:
        last = last_contact(r)
        if parse_dt(last) < cutoff:
            r.pop("updates", None)
            out.append({**r, "last_contact": last, "hours_since": round((now() - parse_dt(last)).total_seconds() / 3600, 1), "interval_hours": hrs,
                        "lane": f"{(r.get('pickup') or {}).get('city') or '-'} to {(r.get('delivery') or {}).get('city') or '-'}"})
    return sorted(out, key=lambda x: -x["hours_since"])


@router.get("/check-calls/due")
async def check_calls_due(mine: bool = False, ctx: Ctx = Depends(broker_ctx)):
    rows = await due_check_calls(ctx.company)
    if mine:
        rows = [r for r in rows if r.get("assigned_user_id") == ctx.uid]
    return {"interval_hours": cc_hours(ctx.company), "loads": rows}


async def check_call_reminders():
    """Called by the background loop: one in-app reminder per load per missed window."""
    async for c in db.companies.find({"type": "brokerage", "status": "approved"}, P0):
        for r in await due_check_calls(c):
            await notify(c["id"], "Check call due", f"Load {r['load_number']} ({r['lane']}): no driver update for {r['hours_since']} hours. Call {r.get('driver_name') or r.get('carrier_name') or 'the carrier'} and log the location.",
                         "check_call", f"/app/loads/{r['id']}", user_id=r.get("assigned_user_id"), dedupe=f"cc_{r['id']}_{r['last_contact']}")


# ---------------- customers: check, ownership, history ----------------
async def _last_loads(cid, ids):
    out = {}
    async for g in db.loads.aggregate([{"$match": {"company_id": cid, "customer_id": {"$in": ids}, "status": {"$ne": "cancelled"}}},
                                       {"$group": {"_id": "$customer_id", "last": {"$max": {"$ifNull": ["$pickup_at", "$created_at"]}}, "n": {"$sum": 1}}}]):
        out[g["_id"]] = g
    return out


def _owner(c):
    return c.get("owner_user_id") or c.get("created_by")


@router.get("/customer-check")
async def customer_check(q: str, ctx: Ctx = Depends(broker_ctx)):
    """Is anyone in my company already working with this customer? Shows only name, address, last load date and masked user names."""
    if len(q.strip()) < 2:
        raise HTTPException(422, "Type at least 2 characters")
    rows = await db.crm_customers.find({"company_id": ctx.cid, "archived": {"$ne": True}, "$or": [{"name": rx(q)}, {"address": rx(q)}, {"phone": rx(q)}, {"email": rx(q)}]}, P0).to_list(50)
    last = await _last_loads(ctx.cid, [r["id"] for r in rows])
    users = {u["user_id"]: u async for u in db.users.find({"company_id": ctx.cid}, {"_id": 0, "user_id": 1, "name": 1, "status": 1})}
    out = []
    for r in rows:
        own = users.get(_owner(r)) or {}
        hist = [{"user": mask(h.get("user_name")), "from": (h.get("from") or "")[:10], "to": (h.get("to") or "")[:10]} for h in r.get("owner_history") or []]
        out.append({"name": r.get("name"), "address": ", ".join(x for x in [r.get("address"), r.get("city"), r.get("state"), r.get("zip")] if x),
                    "last_load_date": ((last.get(r["id"]) or {}).get("last") or "")[:10] or None, "working_user": mask(own.get("name") or r.get("owner_user_name") or r.get("created_by_name")),
                    "user_active": own.get("status") in ("active", "invited"), "previous_users": hist, "is_mine": _owner(r) == ctx.uid})
    return out


@router.get("/customer-ownership")
async def ownership(days: Optional[int] = None, unassigned: bool = False, q: Optional[str] = None, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.has("users"):
        raise HTTPException(403, "Only the company administrator can manage customer assignment")
    f = {"company_id": ctx.cid, "archived": {"$ne": True}}
    if q:
        f["name"] = rx(q)
    rows = await db.crm_customers.find(f, P0).to_list(5000)
    last = await _last_loads(ctx.cid, [r["id"] for r in rows])
    users = {u["user_id"]: u async for u in db.users.find({"company_id": ctx.cid}, {"_id": 0, "user_id": 1, "name": 1, "status": 1, "email": 1})}
    out = []
    for r in rows:
        own = users.get(_owner(r))
        lst = (last.get(r["id"]) or {}).get("last")
        idle = (now() - parse_dt(lst)).days if lst else None
        row = {"id": r["id"], "name": r.get("name"), "city": r.get("city"), "state": r.get("state"), "owner_user_id": _owner(r) if own else None,
               "owner_name": (own or {}).get("name") or r.get("owner_user_name"), "owner_status": (own or {}).get("status") or "none",
               "unassigned": not own or own.get("status") in ("deleted", "inactive") or r.get("owner_user_id") == "", "last_load_date": (lst or "")[:10] or None,
               "days_idle": idle, "loads": (last.get(r["id"]) or {}).get("n", 0), "owner_history": r.get("owner_history") or []}
        if unassigned and not row["unassigned"]:
            continue
        if days and idle is not None and idle < days:
            continue
        out.append(row)
    return sorted(out, key=lambda x: -(x["days_idle"] if x["days_idle"] is not None else 99999))


class AssignIn(BaseModel):
    user_id: Optional[str] = None


@router.post("/customers/{cid_}/assign")
async def assign_customer(cid_: str, body: AssignIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.has("users"):
        raise HTTPException(403, "Only the company administrator can assign customers")
    c = await db.crm_customers.find_one({"id": cid_, "company_id": ctx.cid}, P0)
    if not c:
        raise HTTPException(404, "Customer not found")
    nu = None
    if body.user_id:
        nu = await db.users.find_one({"user_id": body.user_id, "company_id": ctx.cid, "status": {"$in": ["active", "invited"]}}, P0)
        if not nu:
            raise HTTPException(400, "Assign to an active user")
    old = await db.users.find_one({"user_id": _owner(c)}, {"_id": 0, "name": 1}) or {}
    hist = c.get("owner_history") or []
    if hist and not hist[-1].get("to"):
        hist[-1]["to"] = iso()
    elif _owner(c):
        hist.append({"user_id": _owner(c), "user_name": old.get("name") or c.get("created_by_name"), "from": c.get("created_at"), "to": iso()})
    if nu:
        hist.append({"user_id": nu["user_id"], "user_name": nu.get("name"), "from": iso(), "to": None, "by": ctx.actor})
    await db.crm_customers.update_one({"id": cid_}, {"$set": {"owner_user_id": nu["user_id"] if nu else "", "owner_user_name": nu.get("name") if nu else None, "owner_history": hist}})
    await audit(ctx, "customer.assigned", "customers", cid_, {"owner": {"old": old.get("name"), "new": nu.get("name") if nu else None}})
    if nu:
        await notify(ctx.cid, "Customer assigned to you", f"{c.get('name')} is now assigned to you.", "crm", "/app/crm?tab=customers", user_id=nu["user_id"])
    return {"ok": True}


@router.get("/records/{entity}/{eid}/history")
async def record_history(entity: str, eid: str, ctx: Ctx = Depends(broker_ctx)):
    if entity not in ("customers", "facilities", "carriers"):
        raise HTTPException(400, "Unknown record type")
    return await db.audit_logs.find({"company_id": ctx.cid, "entity": entity, "entity_id": eid}, {"_id": 0, "super_admin": 0, "hash": 0, "prev_hash": 0}).sort("seq", -1).to_list(200)


# ---------------- customer statement PDF ----------------
@router.get("/statements/{customer_id}/pdf")
async def statement(customer_id: str, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.has("accounting"):
        raise HTTPException(403, "Accounting permission required")
    cust = await db.crm_customers.find_one({"id": customer_id, "company_id": ctx.cid}, P0)
    if not cust:
        raise HTTPException(404, "Customer not found")
    invs = await db.invoices.find({"company_id": ctx.cid, "kind": "ar", "party_id": customer_id, "status": {"$in": ["open", "partial"]}}, P0).sort("issued_at", 1).to_list(2000)
    from pdfs import statement_pdf
    from routes_loads import logo_bytes
    pdf = statement_pdf(ctx.company, cust, invs, await logo_bytes(ctx.company))
    await audit(ctx, "customer.statement_downloaded", "customers", customer_id)
    name = "".join(ch for ch in (cust.get("name") or "customer") if ch.isalnum())[:30]
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=Statement_{name}_{iso()[:10]}.pdf"})


# ---------------- carrier payment tracking (carrier portal) ----------------
@router.get("/carrier/payments")
async def carrier_payments(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["carrier"])
    mc = ctx.company.get("mc_norm")
    if not mc:
        raise HTTPException(422, "Add your MC number in Company Profile to see payments")
    loads = await db.loads.find({"carrier_mc_norm": mc, "rc_status": {"$ne": "not_created"}, "status": {"$ne": "cancelled"}},
                                {"_id": 0, "id": 1, "load_number": 1, "company_id": 1, "status": 1, "pickup": 1, "delivery": 1, "delivery_at": 1, "carrier_rate": 1, "accessorials": 1}).sort("delivery_at", -1).to_list(3000)
    brokers = {c["id"]: c async for c in db.companies.find({"id": {"$in": list({ld["company_id"] for ld in loads})}}, {"_id": 0, "id": 1, "legal_name": 1, "payment_terms": 1, "accounting_email": 1, "accounting_phone": 1, "phone": 1})}
    invs = {i["load_id"]: i async for i in db.invoices.find({"kind": "ap", "load_id": {"$in": [ld["id"] for ld in loads]}, "status": {"$ne": "void"}}, P0)}
    from pdfs import carrier_total
    out, tot = [], {"paid": 0.0, "pending": 0.0, "overdue": 0.0, "awaiting_invoice": 0.0}
    for ld in loads:
        inv = invs.get(ld["id"])
        b = brokers.get(ld["company_id"]) or {}
        row = {"load_id": ld["id"], "load_number": ld["load_number"], "brokerage": b.get("legal_name"), "broker_contact": b.get("accounting_email") or b.get("accounting_phone") or b.get("phone"),
               "payment_terms": b.get("payment_terms"), "lane": f"{(ld.get('pickup') or {}).get('city') or '-'} to {(ld.get('delivery') or {}).get('city') or '-'}",
               "delivered": (ld.get("delivery_at") or "")[:10], "load_status": ld["status"], "amount": carrier_total(ld)}
        if inv:
            txs = await db.transactions.find({"invoice_id": inv["id"], "type": "payment"}, {"_id": 0, "date": 1, "amount": 1, "reference": 1}).sort("date", -1).to_list(50)
            overdue = inv["status"] in ("open", "partial") and (inv.get("due_date") or "") < iso()
            st = "paid" if inv["status"] in ("paid", "overpaid") else "overdue" if overdue else "partial" if inv["status"] == "partial" else "pending"
            row.update(amount=inv["amount"], paid=inv.get("paid", 0), balance=inv.get("balance", 0), status=st, expected_date=(inv.get("due_date") or "")[:10],
                       paid_on=(txs[0]["date"] if txs else None), reference=(txs[0].get("reference") if txs else None), bill_number=inv["number"])
            tot["paid" if st == "paid" else "overdue" if st == "overdue" else "pending"] += inv.get("balance", 0) if st != "paid" else inv["amount"]
        elif ld["status"] in ("delivered", "completed"):
            row.update(status="awaiting_invoice", paid=0, balance=row["amount"], expected_date=None)
            tot["awaiting_invoice"] += row["amount"]
        else:
            row.update(status="in_progress", paid=0, balance=row["amount"], expected_date=None)
        out.append(row)
    return {"rows": out, "totals": {k: round(v, 2) for k, v in tot.items()}}


@router.get("/guide.pdf")
async def guide(ctx: Ctx = Depends(get_ctx)):
    from guide import guide_pdf
    return Response(guide_pdf(), media_type="application/pdf", headers={"Content-Disposition": "attachment; filename=RC_EVA911_User_Guide.pdf"})


# ---------------- customer credit hold ----------------
def _num(v):
    try:
        return float(str(v or "").replace("$", "").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


async def credit_status(cid, cust, extra=0.0, exclude_load=None):
    """Exposure = open AR balance + value of active loads not yet invoiced. Hold when over the limit or an invoice is unpaid past the allowed days."""
    from pdfs import customer_total
    limit = _num(cust.get("credit_limit"))
    try:
        days = int(_num(cust.get("pay_days")) or 60)
    except ValueError:
        days = 60
    invs = await db.invoices.find({"company_id": cid, "kind": "ar", "party_id": cust["id"], "status": {"$in": ["open", "partial"]}}, {"_id": 0, "number": 1, "balance": 1, "issued_at": 1, "load_id": 1}).to_list(5000)
    open_ar = sum(float(i.get("balance") or 0) for i in invs)
    invoiced = {i["load_id"] for i in await db.invoices.find({"company_id": cid, "kind": "ar", "party_id": cust["id"], "status": {"$ne": "void"}}, {"_id": 0, "load_id": 1}).to_list(10000) if i.get("load_id")}
    uninv = 0.0
    async for ld in db.loads.find({"company_id": cid, "customer_id": cust["id"], "status": {"$ne": "cancelled"}}, {"_id": 0, "id": 1, "customer_rate": 1, "accessorials": 1}):
        if ld["id"] not in invoiced and ld["id"] != exclude_load:
            uninv += customer_total(ld)
    ages = [(now() - parse_dt(i["issued_at"])).days for i in invs if i.get("issued_at")]
    late = [i for i, a in zip(invs, ages) if a > days]
    exposure = round(open_ar + uninv, 2)
    reasons = []
    if limit > 0 and exposure + extra > limit:
        reasons.append(f"Over credit limit: exposure ${exposure + extra:,.2f} vs limit ${limit:,.2f}")
    if late:
        reasons.append(f"{len(late)} invoice(s) unpaid for more than {days} days ({', '.join(i['number'] for i in late[:5])})")
    return {"customer_id": cust["id"], "customer_name": cust.get("name"), "credit_limit": limit, "pay_days": days, "open_ar": round(open_ar, 2), "uninvoiced": round(uninv, 2),
            "exposure": exposure, "new_load": round(extra, 2), "available": round(limit - exposure, 2) if limit > 0 else None, "oldest_days": max(ages) if ages else 0,
            "late_invoices": len(late), "on_hold": bool(reasons), "reasons": reasons}


@router.get("/credit/{customer_id}")
async def get_credit(customer_id: str, ctx: Ctx = Depends(broker_ctx)):
    c = await db.crm_customers.find_one({"id": customer_id, "company_id": ctx.cid}, P0)
    if not c:
        raise HTTPException(404, "Customer not found")
    return await credit_status(ctx.cid, c)


async def credit_gate(ctx, data, body, load_value):
    """Called by create_load. Returns extra fields for the new load (credit_hold) or raises 409 credit_hold."""
    cust = await db.crm_customers.find_one({"id": data["customer_id"], "company_id": ctx.cid}, P0)
    if not cust:
        return {}
    cs = await credit_status(ctx.cid, cust, extra=load_value)
    if not cs["on_hold"]:
        return {}
    if ctx.is_admin:
        if not body.get("acknowledge_credit"):
            raise HTTPException(409, {"code": "credit_hold", "credit": cs, "admin": True})
        return {"credit_override": {"by": ctx.actor, "at": iso(), "reasons": cs["reasons"]}}
    if not body.get("request_credit_override"):
        raise HTTPException(409, {"code": "credit_hold", "credit": cs, "admin": False})
    return {"credit_hold": True, "_credit": cs, "_note": (body.get("credit_override_note") or "")[:500]}


async def open_credit_request(ctx, load, cs, note):
    r = {"id": nid("crq_"), "company_id": ctx.cid, "load_id": load["id"], "load_number": load["load_number"], "customer_id": load["customer_id"], "customer_name": cs["customer_name"],
         "credit": cs, "note": note, "requested_by_id": ctx.uid, "requested_by": ctx.actor, "status": "pending", "created_at": iso()}
    await db.credit_requests.insert_one(r.copy())
    async for a in db.users.find({"company_id": ctx.cid, "is_admin": True, "status": "active"}, {"_id": 0, "user_id": 1}):
        await notify(ctx.cid, "Credit override request", f"{ctx.actor} wants to book load {load['load_number']} for {cs['customer_name']} (on credit hold: {'; '.join(cs['reasons'])}).", "credit", "/app/accounting?tab=credit", user_id=a["user_id"])


@router.get("/credit-requests")
async def credit_requests(ctx: Ctx = Depends(broker_ctx)):
    f = {"company_id": ctx.cid}
    if not ctx.is_admin:
        f["requested_by_id"] = ctx.uid
    return await db.credit_requests.find(f, P0).sort("created_at", -1).to_list(500)


@router.post("/credit-requests/{rid}/{decision}")
async def decide_credit(rid: str, decision: str, body: ReasonIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can override a credit hold")
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "Invalid decision")
    r = await db.credit_requests.find_one({"id": rid, "company_id": ctx.cid, "status": "pending"}, P0)
    if not r:
        raise HTTPException(404, "Request not found")
    if decision == "approve":
        await db.loads.update_one({"id": r["load_id"]}, {"$set": {"credit_hold": False, "credit_override": {"by": ctx.actor, "at": iso(), "reasons": r["credit"]["reasons"], "note": body.reason}}})
    else:
        await db.loads.update_one({"id": r["load_id"]}, {"$set": {"credit_hold": False, "status": "cancelled", "cancel_reason": f"Credit override rejected: {body.reason or ''}"},
                                                         "$push": {"updates": {"status": "cancelled", "at": iso(), "by": ctx.actor, "source": "broker", "note": "Credit override rejected"}}})
    await db.credit_requests.update_one({"id": rid}, {"$set": {"status": "approved" if decision == "approve" else "rejected", "decided_by": ctx.actor, "decided_at": iso(), "decision_note": body.reason}})
    await audit(ctx, f"load.credit_override_{decision}d", "load", r["load_id"], None, body.reason)
    await notify(ctx.cid, f"Credit override {'approved' if decision == 'approve' else 'rejected'}", f"Load {r['load_number']} for {r['customer_name']}. {'You can now dispatch and send the RC.' if decision == 'approve' else 'The load was cancelled. ' + (body.reason or '')}", "credit", f"/app/loads/{r['load_id']}", user_id=r["requested_by_id"])
    return {"ok": True}


async def credit_alerts():
    """Background: tell company admins (once a day) about customers that are over limit or late."""
    async for c in db.companies.find({"type": "brokerage", "status": "approved"}, {"_id": 0, "id": 1}):
        ids = set(await db.invoices.distinct("party_id", {"company_id": c["id"], "kind": "ar", "status": {"$in": ["open", "partial"]}}))
        ids |= {x["id"] async for x in db.crm_customers.find({"company_id": c["id"], "credit_limit": {"$nin": [None, "", 0, "0"]}}, {"_id": 0, "id": 1})}
        admins = [a["user_id"] async for a in db.users.find({"company_id": c["id"], "is_admin": True, "status": "active"}, {"_id": 0, "user_id": 1})]
        async for cu in db.crm_customers.find({"company_id": c["id"], "id": {"$in": list(ids)}, "archived": {"$ne": True}}, P0):
            cs = await credit_status(c["id"], cu)
            if cs["on_hold"]:
                for a in admins:
                    await notify(c["id"], "Customer on credit hold", f"{cu.get('name')}: {'; '.join(cs['reasons'])}. New loads need your approval.", "credit", "/app/accounting?tab=credit", user_id=a, dedupe=f"credit_{cu['id']}_{a}_{iso()[:10]}")


@router.get("/credit-holds")
async def credit_holds(ctx: Ctx = Depends(broker_ctx)):
    out = []
    async for cu in db.crm_customers.find({"company_id": ctx.cid, "archived": {"$ne": True}}, P0):
        cs = await credit_status(ctx.cid, cu)
        if cs["on_hold"] or cs["credit_limit"]:
            out.append(cs)
    return sorted(out, key=lambda x: (not x["on_hold"], -x["exposure"]))


# ---------------- super admin: all customers / facilities directory ----------------
def _super(ctx: Ctx = Depends(get_ctx)):
    if not ctx.is_super:
        raise HTTPException(403, "Super Admin only")
    return ctx


async def _directory(kind, q=None, company_id=None):
    coll = db.crm_customers if kind == "customers" else db.crm_facilities
    f = {}
    if company_id:
        f["company_id"] = company_id
    if q:
        f["$or"] = [{"name": rx(q)}, {"email": rx(q)}, {"phone": rx(q)}, {"city": rx(q)}, {"address": rx(q)}]
    rows = await coll.find(f, P0).sort("name", 1).to_list(20000)
    cos = {c["id"]: c async for c in db.companies.find({}, {"_id": 0, "id": 1, "legal_name": 1, "type": 1})}
    counts = {}
    if kind == "customers":
        async for g in db.loads.aggregate([{"$match": {"status": {"$ne": "cancelled"}}}, {"$group": {"_id": "$customer_id", "n": {"$sum": 1}, "last": {"$max": "$created_at"}}}]):
            counts[g["_id"]] = g
    else:
        for fld in ("pickup_facility_id", "delivery_facility_id"):
            async for g in db.loads.aggregate([{"$match": {"status": {"$ne": "cancelled"}}}, {"$group": {"_id": f"${fld}", "n": {"$sum": 1}, "last": {"$max": "$created_at"}}}]):
                e = counts.setdefault(g["_id"], {"n": 0, "last": ""})
                e["n"] += g["n"]
                e["last"] = max(e["last"] or "", g["last"] or "")
    out = []
    for r in rows:
        g = counts.get(r["id"]) or {}
        out.append({"id": r["id"], "company_id": r["company_id"], "company_name": (cos.get(r["company_id"]) or {}).get("legal_name"), "name": r.get("name"), "kind": r.get("kind"),
                    "contact": r.get("billing_contact") or r.get("contact_name"), "email": r.get("email"), "phone": r.get("phone"), "address": r.get("address"), "city": r.get("city"),
                    "state": r.get("state"), "zip": r.get("zip"), "country": r.get("country"), "credit_limit": r.get("credit_limit"), "payment_terms": r.get("payment_terms"),
                    "notes": r.get("notes"), "archived": bool(r.get("archived")), "created_by": r.get("created_by_name"), "created_at": r.get("created_at"), "total_loads": g.get("n", 0), "last_load": g.get("last")})
    return out


@router.get("/super/directory")
async def super_directory(kind: str = "customers", q: Optional[str] = None, company_id: Optional[str] = None, ctx: Ctx = Depends(_super)):
    if kind not in ("customers", "facilities"):
        raise HTTPException(400, "kind must be customers or facilities")
    return await _directory(kind, q, company_id)


@router.get("/super/directory.csv")
async def super_directory_csv(kind: str = "customers", q: Optional[str] = None, company_id: Optional[str] = None, ctx: Ctx = Depends(_super)):
    import csv
    import io
    if kind not in ("customers", "facilities"):
        raise HTTPException(400, "kind must be customers or facilities")
    rows = await _directory(kind, q, company_id)
    cols = ["company_name", "name", "kind", "contact", "email", "phone", "address", "city", "state", "zip", "country", "total_loads", "last_load", "credit_limit", "payment_terms", "notes", "created_by", "created_at", "archived"]
    if kind == "customers":
        cols.remove("kind")
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in cols})
    await audit(ctx, f"super.{kind}_exported", "platform", None)
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=all_{kind}_{iso()[:10]}.csv"})
