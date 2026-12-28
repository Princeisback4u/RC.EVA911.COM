"""Customer payments per load, Super Admin customer edits + platform insights, monthly credit report, user earnings & payouts."""
import re
from datetime import datetime, timezone
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from core import db, get_ctx, Ctx, require_company, iso, now, nid, audit, notify, parse_dt
from routes_ops import broker_ctx, _super, credit_status, P0
from pdfs import customer_total, carrier_total

router = APIRouter(prefix="/api/ops")


# ---------------- mark customer payment received on loads ----------------
class PayIn(BaseModel):
    load_ids: List[str]
    amount: Optional[float] = None  # only for a single load; default = full open balance
    reference: Optional[str] = None
    date: Optional[str] = None
    note: Optional[str] = None


@router.post("/customer-payments")
async def customer_payments(body: PayIn, ctx: Ctx = Depends(broker_ctx)):
    """Marks customer payment received on one or many loads. Creates the customer invoice when missing. The customer's available credit goes up by the amount received."""
    if not ctx.has("accounting"):
        raise HTTPException(403, "Accounting permission required")
    from routes_accounting import create_invoice, add_tx, InvIn, TxIn
    done, errors = [], []
    for i, lid in enumerate(body.load_ids[:200]):
        try:
            inv = await db.invoices.find_one({"company_id": ctx.cid, "load_id": lid, "kind": "ar", "status": {"$ne": "void"}}, P0)
            if not inv:
                inv = await create_invoice(lid, InvIn(kind="ar"), ctx)
            if inv["status"] in ("paid", "overpaid") or inv.get("balance", 0) <= 0:
                errors.append({"load_id": lid, "error": f"{inv['load_number']} is already fully paid"})
                continue
            amt = body.amount if (body.amount and len(body.load_ids) == 1) else inv["balance"]
            ref = (f"{body.reference}-{i + 1}" if len(body.load_ids) > 1 else body.reference) if body.reference else None
            r = await add_tx(inv["id"], TxIn(type="payment", amount=float(amt), date=body.date, note=body.note or "Customer payment received", reference=ref), ctx)
            done.append({"load_id": lid, "load_number": inv["load_number"], "amount": round(float(amt), 2), "balance": r["balance"], "status": r["status"]})
        except HTTPException as e:
            ln = (await db.loads.find_one({"id": lid}, {"_id": 0, "load_number": 1}) or {}).get("load_number", lid)
            errors.append({"load_id": lid, "error": f"{ln}: {e.detail}"})
    return {"done": done, "errors": errors}


# ---------------- Super Admin: edit any customer / facility ----------------
EDITABLE = {"customers": ("crm_customers", ["name", "billing_contact", "phone", "email", "address", "country", "state", "city", "zip", "payment_terms", "credit_limit", "pay_days", "tax_id", "notes"]),
            "facilities": ("crm_facilities", ["name", "kind", "contact_name", "phone", "email", "address", "country", "state", "city", "zip", "hours", "appointment_info", "instructions", "notes"])}


@router.put("/super/{kind}/{rid}")
async def super_edit(kind: str, rid: str, body: dict, ctx: Ctx = Depends(_super)):
    if kind not in EDITABLE:
        raise HTTPException(400, "Unknown record type")
    coll, fields = EDITABLE[kind]
    old = await db[coll].find_one({"id": rid}, P0)
    if not old:
        raise HTTPException(404, "Record not found")
    data = {k: (body[k].strip() if isinstance(body[k], str) else body[k]) for k in fields if k in body}
    ch = {k: {"old": old.get(k), "new": v} for k, v in data.items() if (old.get(k) or "") != (v or "")}
    if not ch:
        return old
    entry = {"by": ctx.real_user.get("name") or "Super Admin", "role": "Super Admin", "at": iso(), "changes": ch, "reason": (body.get("reason") or "")[:300]}
    await db[coll].update_one({"id": rid}, {"$set": {**data, "updated_at": iso()}, "$push": {"edit_log": entry}})
    await audit(ctx, f"{kind}.updated_by_super_admin", kind, rid, ch, entry["reason"], company_id=old["company_id"])
    async for a in db.users.find({"company_id": old["company_id"], "is_admin": True, "status": "active"}, {"_id": 0, "user_id": 1}):
        await notify(old["company_id"], f"{kind[:-1].title()} updated by RC.EVA911 Super Admin", f"{old.get('name')}: " + "; ".join(f"{k}: '{c['old'] or ''}' -> '{c['new'] or ''}'" for k, c in ch.items())[:600],
                     "crm_edit", f"/app/crm?tab={kind}", user_id=a["user_id"])
    return {**old, **data, "edit_log": (old.get("edit_log") or []) + [entry]}


@router.get("/super/{kind}/{rid}")
async def super_record(kind: str, rid: str, ctx: Ctx = Depends(_super)):
    if kind not in EDITABLE:
        raise HTTPException(400, "Unknown record type")
    r = await db[EDITABLE[kind][0]].find_one({"id": rid}, P0)
    if not r:
        raise HTTPException(404, "Record not found")
    hist = await db.audit_logs.find({"entity": kind, "entity_id": rid}, {"_id": 0, "hash": 0, "prev_hash": 0}).sort("seq", -1).to_list(200)
    out = {**r, "history": hist}
    if kind == "customers":
        out["credit"] = await credit_status(r["company_id"], r)
    return out


# ---------------- Super Admin: platform customer insights ----------------
SUFFIX = re.compile(r"\b(inc|llc|l\.l\.c|corp|corporation|co|company|ltd|limited|lp|llp|the)\b\.?")


def _nkey(name):
    n = SUFFIX.sub(" ", (name or "").lower())
    return re.sub(r"[^a-z0-9]", "", n)


@router.get("/super/customer-insights")
async def customer_insights(min_companies: int = 2, q: Optional[str] = None, ctx: Ctx = Depends(_super)):
    """Customers that appear at several brokerages (same name, email or phone), with combined loads and late payments."""
    custs = await db.crm_customers.find({"archived": {"$ne": True}}, P0).to_list(50000)
    parent = {c["id"]: c["id"] for c in custs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    seen = {}
    for c in custs:
        keys = []
        if len(_nkey(c.get("name"))) >= 4:
            keys.append("n:" + _nkey(c.get("name")))
        if c.get("email") and "@" in c["email"]:
            keys.append("e:" + c["email"].strip().lower())
        ph = re.sub(r"\D", "", c.get("phone") or "")[-10:]
        if len(ph) == 10:
            keys.append("p:" + ph)
        for k in keys:
            if k in seen:
                parent[find(c["id"])] = find(seen[k])
            else:
                seen[k] = c["id"]
    groups = {}
    for c in custs:
        groups.setdefault(find(c["id"]), []).append(c)
    cos = {c["id"]: c.get("legal_name") async for c in db.companies.find({}, {"_id": 0, "id": 1, "legal_name": 1})}
    ids = [c["id"] for c in custs]
    stats = {}
    async for g in db.loads.aggregate([{"$match": {"customer_id": {"$in": ids}, "status": {"$ne": "cancelled"}}}, {"$group": {"_id": "$customer_id", "n": {"$sum": 1}, "last": {"$max": "$created_at"}}}]):
        stats[g["_id"]] = {"loads": g["n"], "last": g["last"]}
    today = iso()
    async for i in db.invoices.find({"kind": "ar", "party_id": {"$in": ids}, "status": {"$ne": "void"}}, {"_id": 0, "party_id": 1, "amount": 1, "balance": 1, "status": 1, "due_date": 1}):
        s = stats.setdefault(i["party_id"], {"loads": 0, "last": None})
        s["billed"] = s.get("billed", 0) + float(i.get("amount") or 0)
        if i["status"] in ("open", "partial"):
            s["open"] = s.get("open", 0) + float(i.get("balance") or 0)
            if (i.get("due_date") or "") < today:
                s["late_n"] = s.get("late_n", 0) + 1
                s["late"] = s.get("late", 0) + float(i.get("balance") or 0)
                s["max_late"] = max(s.get("max_late", 0), (now() - parse_dt(i["due_date"])).days)
    out = []
    for members in groups.values():
        comps = {m["company_id"] for m in members}
        if len(comps) < max(1, min_companies):
            continue
        if q and not any(q.lower() in (m.get("name") or "").lower() or q.lower() in (m.get("email") or "").lower() for m in members):
            continue
        rows = []
        for m in members:
            s = stats.get(m["id"], {})
            rows.append({"customer_id": m["id"], "company_id": m["company_id"], "company_name": cos.get(m["company_id"]), "name": m.get("name"), "email": m.get("email"), "phone": m.get("phone"),
                         "credit_limit": m.get("credit_limit"), "loads": s.get("loads", 0), "last_load": s.get("last"), "billed": round(s.get("billed", 0), 2), "open": round(s.get("open", 0), 2),
                         "late_invoices": s.get("late_n", 0), "late_amount": round(s.get("late", 0), 2), "max_days_late": s.get("max_late", 0)})
        out.append({"name": max((m.get("name") or "" for m in members), key=len), "companies": len(comps), "total_loads": sum(r["loads"] for r in rows), "total_billed": round(sum(r["billed"] for r in rows), 2),
                    "total_open": round(sum(r["open"] for r in rows), 2), "late_invoices": sum(r["late_invoices"] for r in rows), "late_amount": round(sum(r["late_amount"] for r in rows), 2),
                    "max_days_late": max([r["max_days_late"] for r in rows] or [0]), "late_at_companies": sum(1 for r in rows if r["late_invoices"]), "records": sorted(rows, key=lambda r: -r["loads"])})
    return sorted(out, key=lambda g: (-g["late_at_companies"], -g["companies"], -g["total_loads"]))


# ---------------- monthly customer credit report ----------------
def _month(m):
    m = m or iso()[:7]
    if not re.fullmatch(r"\d{4}-\d{2}", m):
        raise HTTPException(422, "Month must be YYYY-MM")
    y, mo = int(m[:4]), int(m[5:])
    start = datetime(y, mo, 1, tzinfo=timezone.utc)
    end = datetime(y + (mo == 12), 1 if mo == 12 else mo + 1, 1, tzinfo=timezone.utc)
    return m, start.isoformat(), end.isoformat()


@router.get("/reports/credit.pdf")
async def credit_report(month: Optional[str] = None, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can download the credit report")
    m, start, end = _month(month)
    rows = []
    async for cu in db.crm_customers.find({"company_id": ctx.cid, "archived": {"$ne": True}}, P0).sort("name", 1):
        cs = await credit_status(ctx.cid, cu)
        pays = await db.transactions.find({"company_id": ctx.cid, "invoice_kind": "ar", "type": "payment", "date": {"$gte": start, "$lt": end},
                                           "invoice_id": {"$in": await db.invoices.distinct("id", {"company_id": ctx.cid, "party_id": cu["id"], "kind": "ar"})}}, {"_id": 0, "amount": 1}).to_list(5000)
        reqs = await db.credit_requests.find({"company_id": ctx.cid, "customer_id": cu["id"], "created_at": {"$gte": start, "$lt": end}}, P0).to_list(500)
        direct = await db.loads.find({"company_id": ctx.cid, "customer_id": cu["id"], "credit_override.at": {"$gte": start, "$lt": end}}, {"_id": 0, "load_number": 1, "credit_override": 1}).to_list(500)
        ov = [f"{r['load_number']}: requested by {r['requested_by']}, {r['status']}{(' by ' + r['decided_by']) if r.get('decided_by') else ''}" for r in reqs]
        req_loads = {r["load_number"] for r in reqs}
        ov += [f"{d['load_number']}: overridden by {d['credit_override']['by']}" for d in direct if d["load_number"] not in req_loads]
        if not (cs["credit_limit"] or cs["exposure"] or pays or ov):
            continue
        rows.append({**cs, "received": round(sum(p["amount"] for p in pays), 2), "overrides": ov})
    from pdfs import credit_report_pdf
    from routes_loads import logo_bytes
    pdf = credit_report_pdf(ctx.company, m, rows, await logo_bytes(ctx.company))
    await audit(ctx, "report.credit_downloaded", "company", ctx.cid, None, m)
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=Credit_Report_{m}.pdf"})


async def monthly_credit_report_notice():
    """On the 1st of each month tell company admins last month's credit report is ready."""
    t = now()
    if t.day != 1:
        return
    prev = f"{t.year - (t.month == 1)}-{12 if t.month == 1 else t.month - 1:02d}"
    async for c in db.companies.find({"type": "brokerage", "status": "approved"}, {"_id": 0, "id": 1}):
        async for a in db.users.find({"company_id": c["id"], "is_admin": True, "status": "active"}, {"_id": 0, "user_id": 1}):
            await notify(c["id"], f"Credit report for {prev} is ready", "Download it from Accounting > Credit > Monthly credit report.", "credit", "/app/accounting?tab=credit", user_id=a["user_id"], dedupe=f"credrep_{prev}_{a['user_id']}")


# ---------------- user earnings & payouts ----------------
def _rate(company, user):
    s = company.get("settings") or {}
    r = user.get("commission_rate") if user and user.get("commission_rate") is not None else s.get("commission_rate")
    return float(r or 0)


async def _earn_rows(ctx, user_id=None, start=None, end=None):
    f = {"company_id": ctx.cid, "status": {"$in": ["delivered", "completed"]}}
    if user_id:
        f["assigned_user_id"] = user_id
    if start or end:
        f["created_at"] = {**({"$gte": start} if start else {}), **({"$lte": end + "T23:59:59"} if end else {})}
    loads = await db.loads.find(f, {"_id": 0, "id": 1, "load_number": 1, "customer_name": 1, "customer_rate": 1, "carrier_rate": 1, "accessorials": 1, "assigned_user_id": 1, "assigned_user_name": 1,
                                    "delivery_at": 1, "status": 1, "user_payout": 1, "pickup": 1, "delivery": 1, "updates": 1}).sort("delivery_at", -1).to_list(20000)
    ars = {i["load_id"]: i async for i in db.invoices.find({"company_id": ctx.cid, "kind": "ar", "status": {"$ne": "void"}, "load_id": {"$in": [ld["id"] for ld in loads]}}, P0)}
    users = {u["user_id"]: u async for u in db.users.find({"company_id": ctx.cid}, {"_id": 0, "user_id": 1, "name": 1, "status": 1, "commission_rate": 1, "email": 1, "original_email": 1})}
    cap = (ctx.company.get("settings") or {}).get("commission_cap")
    rows = []
    for ld in loads:
        u = users.get(ld.get("assigned_user_id")) or {}
        ct, cr = customer_total(ld), carrier_total(ld)
        margin = round(ct - cr, 2)
        rate = _rate(ctx.company, u)
        comm = max(margin, 0) * rate / 100
        if cap:
            comm = min(comm, float(cap))
        ar = ars.get(ld["id"])
        cstat = "not_invoiced" if not ar else "paid" if ar["status"] in ("paid", "overpaid") else "partial" if ar["status"] == "partial" else "pending"
        rows.append({"load_id": ld["id"], "load_number": ld["load_number"], "user_id": ld.get("assigned_user_id"), "user_name": u.get("name") or ld.get("assigned_user_name"), "user_status": u.get("status"),
                     "customer_name": ld.get("customer_name"), "lane": f"{(ld.get('pickup') or {}).get('city') or '-'} to {(ld.get('delivery') or {}).get('city') or '-'}", "delivered": (ld.get("delivery_at") or next((x["at"] for x in reversed(ld.get("updates") or []) if x.get("status") == "delivered"), "") or "")[:10],
                     "customer_total": ct, "carrier_total": cr, "margin": margin, "rate": rate, "commission": round(comm, 2), "customer_status": cstat,
                     "customer_received": round(float((ar or {}).get("paid") or 0), 2), "customer_pending": round(float((ar or {}).get("balance") if ar else ct), 2),
                     "invoice_number": (ar or {}).get("number"), "payout": ld.get("user_payout")})
    return rows, users


@router.get("/user-earnings")
async def user_earnings(user_id: Optional[str] = None, start: Optional[str] = None, end: Optional[str] = None, ctx: Ctx = Depends(broker_ctx)):
    """Admin: margin per user, and per user: commission pending (customer not paid), received (customer paid, not yet paid to user) and paid to user."""
    if not ctx.is_admin:
        user_id = ctx.uid  # users only see their own earnings
    rows, users = await _earn_rows(ctx, user_id, start, end)
    summ = {}
    for r in rows:
        s = summ.setdefault(r["user_id"] or "none", {"user_id": r["user_id"], "user_name": r["user_name"] or "Unassigned", "user_status": r["user_status"], "rate": r["rate"], "loads": 0, "revenue": 0.0, "carrier_cost": 0.0, "margin": 0.0,
                                                    "pending_from_customer": 0.0, "pending_commission": 0.0, "received_from_customer": 0.0, "earned_unpaid": 0.0, "paid_to_user": 0.0})
        s["loads"] += 1
        s["revenue"] += r["customer_total"]
        s["carrier_cost"] += r["carrier_total"]
        s["margin"] += r["margin"]
        s["received_from_customer"] += r["customer_received"]
        if r["payout"]:
            s["paid_to_user"] += r["payout"]["amount"]
        elif r["customer_status"] == "paid":
            s["earned_unpaid"] += r["commission"]
        else:
            s["pending_from_customer"] += r["customer_pending"]
            s["pending_commission"] += r["commission"]
    for s in summ.values():
        for k in ("revenue", "carrier_cost", "margin", "pending_from_customer", "pending_commission", "received_from_customer", "earned_unpaid", "paid_to_user"):
            s[k] = round(s[k], 2)
        s["margin_pct"] = round(s["margin"] / s["revenue"] * 100, 1) if s["revenue"] else 0
    return {"summary": sorted(summ.values(), key=lambda x: -x["margin"]), "rows": rows if user_id else [],
            "default_rate": float((ctx.company.get("settings") or {}).get("commission_rate") or 0)}


class PayoutIn(BaseModel):
    load_ids: List[str]
    reference: Optional[str] = None
    note: Optional[str] = None
    allow_unpaid_customer: bool = False


@router.post("/user-payouts")
async def user_payouts(body: PayoutIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can mark user payouts")
    rows, _ = await _earn_rows(ctx)
    by = {r["load_id"]: r for r in rows}
    done, errors = [], []
    for lid in body.load_ids[:500]:
        r = by.get(lid)
        if not r:
            errors.append(f"{lid}: load not delivered or not found")
            continue
        if r["payout"]:
            errors.append(f"{r['load_number']}: already paid to {r['user_name']} on {r['payout']['at'][:10]}")
            continue
        if r["customer_status"] != "paid" and not body.allow_unpaid_customer:
            errors.append(f"{r['load_number']}: customer has not paid yet")
            continue
        p = {"id": nid("pay_"), "amount": r["commission"], "rate": r["rate"], "margin": r["margin"], "user_id": r["user_id"], "user_name": r["user_name"], "at": iso(), "by": ctx.actor,
             "reference": body.reference, "note": body.note, "customer_status": r["customer_status"]}
        await db.loads.update_one({"id": lid}, {"$set": {"user_payout": p}})
        await db.user_payouts.insert_one({**p, "company_id": ctx.cid, "load_id": lid, "load_number": r["load_number"]})
        done.append({"load_number": r["load_number"], "amount": r["commission"]})
    if done:
        await audit(ctx, "user.payout_marked", "load", None, {"loads": {"old": None, "new": [d["load_number"] for d in done]}}, body.reference)
        uid = by[body.load_ids[0]]["user_id"] if body.load_ids and by.get(body.load_ids[0]) else None
        if uid:
            await notify(ctx.cid, "Commission paid", f"{len(done)} load(s), total ${sum(d['amount'] for d in done):,.2f}. {body.reference or ''}", "payout", "/app/users?tab=earnings", user_id=uid)
    return {"done": done, "errors": errors, "total": round(sum(d["amount"] for d in done), 2)}


@router.post("/user-payouts/{lid}/undo")
async def undo_payout(lid: str, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can change payouts")
    ld = await db.loads.find_one({"id": lid, "company_id": ctx.cid, "user_payout": {"$ne": None}}, {"_id": 0, "user_payout": 1, "load_number": 1})
    if not ld:
        raise HTTPException(404, "No payout on this load")
    await db.loads.update_one({"id": lid}, {"$set": {"user_payout": None}})
    await db.user_payouts.update_one({"id": ld["user_payout"]["id"]}, {"$set": {"undone_at": iso(), "undone_by": ctx.actor}})
    await audit(ctx, "user.payout_undone", "load", lid, {"payout": {"old": ld["user_payout"]["amount"], "new": None}})
    return {"ok": True}


class RateIn(BaseModel):
    rate: Optional[float] = None


@router.post("/users/{uid}/commission")
async def set_rate(uid: str, body: RateIn, ctx: Ctx = Depends(broker_ctx)):
    if not ctx.is_admin:
        raise HTTPException(403, "Only the company administrator can set commission")
    if body.rate is not None and not 0 <= body.rate <= 100:
        raise HTTPException(422, "Commission must be between 0 and 100 %")
    u = await db.users.find_one({"user_id": uid, "company_id": ctx.cid}, {"_id": 0, "commission_rate": 1})
    if u is None:
        raise HTTPException(404, "User not found")
    await db.users.update_one({"user_id": uid}, {"$set": {"commission_rate": body.rate}})
    await audit(ctx, "user.commission_set", "user", uid, {"commission_rate": {"old": u.get("commission_rate"), "new": body.rate}})
    return {"ok": True}
