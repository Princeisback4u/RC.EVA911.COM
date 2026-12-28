import io
import re
import csv
from datetime import timedelta
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from typing import Optional
from core import db, get_ctx, Ctx, require_company, now, iso, nid, audit, notify, alert, next_seq
from pdfs import invoice_pdf, carrier_total, customer_total
from routes_loads import logo_bytes

router = APIRouter(prefix="/api")
TX_TYPES = {"payment", "refund", "chargeback", "credit", "write_off", "adjustment"}


def acc_ctx(ctx: Ctx = Depends(get_ctx)):
    return require_company(ctx, "accounting", types=["brokerage"])


def compute(inv, txs):
    s = defaultdict(float)
    for t in txs:
        s[t["type"]] += t["amount"]
    paid = round(s["payment"] - s["refund"] - s["chargeback"], 2)
    balance = round(inv["amount"] - s["payment"] - s["credit"] - s["write_off"] + s["refund"] + s["chargeback"] + s["adjustment"], 2)
    if inv.get("status") == "void":
        st = "void"
    elif balance < 0:
        st = "overpaid"
    elif balance == 0:
        st = "written_off" if s["write_off"] and paid <= 0 else "paid"
    elif paid > 0 or s["credit"]:
        st = "partial"
    else:
        st = "open"
    overdue = st in ("open", "partial") and inv.get("due_date") and inv["due_date"] < iso()
    return {"paid": paid, "balance": balance, "status": st, "overdue": bool(overdue), "totals": dict(s)}


async def _inv(ctx, iid):
    inv = await db.invoices.find_one({"id": iid, "company_id": ctx.cid}, {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    return inv


async def _txs(iid):
    return await db.transactions.find({"invoice_id": iid}, {"_id": 0}).sort("date", 1).to_list(1000)


class InvIn(BaseModel):
    kind: str


@router.post("/loads/{lid}/invoice")
async def create_invoice(lid: str, body: InvIn, ctx: Ctx = Depends(acc_ctx)):
    load = await db.loads.find_one({"id": lid, "company_id": ctx.cid}, {"_id": 0})
    if not load:
        raise HTTPException(404, "Load not found")
    if body.kind not in ("ar", "ap"):
        raise HTTPException(400, "Invoice kind must be 'ar' (customer) or 'ap' (carrier)")
    if load["status"] not in ("delivered", "completed"):
        raise HTTPException(409, "Invoices can be created after the load is delivered")
    if await db.invoices.find_one({"company_id": ctx.cid, "load_id": lid, "kind": body.kind, "status": {"$ne": "void"}}, {"_id": 1}):
        await alert("duplicate_invoice", f"Duplicate {body.kind.upper()} invoice attempt for load {load['load_number']} by {ctx.actor}.", "low", ctx.cid)
        raise HTTPException(409, "An active invoice already exists for this load")
    terms = ctx.company.get("payment_terms") or "Net 30"
    days = int(re.findall(r"\d+", terms)[0]) if re.findall(r"\d+", terms) else 30
    if body.kind == "ar":
        amount, party, pid = customer_total(load), load.get("customer_name"), load.get("customer_id")
        lines = [(f"Freight charges - Load {load['load_number']} ({(load.get('pickup') or {}).get('city')} to {(load.get('delivery') or {}).get('city')})", load.get("customer_rate") or 0)]
        lines += [(a["name"], a["customer_amount"]) for a in load.get("accessorials") or []]
    else:
        amount, party, pid = carrier_total(load), load.get("carrier_name"), load.get("carrier_id")
        lines = [(f"Carrier line haul - Load {load['load_number']}", load.get("carrier_rate") or 0)] + [(a["name"], a["carrier_amount"]) for a in load.get("accessorials") or []]
    seq = await next_seq(f"inv_{ctx.cid}_{body.kind}")
    inv = {"id": nid("inv_"), "company_id": ctx.cid, "kind": body.kind, "number": f"{'INV' if body.kind == 'ar' else 'BILL'}-{seq:05d}", "load_id": lid,
           "load_number": load["load_number"], "party_name": party, "party_id": pid, "amount": amount, "lines": [[d, float(a)] for d, a in lines],
           "issued_at": iso(), "due_date": iso(now() + timedelta(days=days)), "status": "open", "balance": amount, "paid": 0,
           "assigned_user_id": load.get("assigned_user_id"), "created_by": ctx.uid}
    await db.invoices.insert_one(inv.copy())
    await audit(ctx, f"invoice.created_{body.kind}", "invoice", inv["id"], {"amount": {"old": None, "new": amount}})
    return inv


@router.get("/accounting/ready")
async def ready_to_invoice(ctx: Ctx = Depends(acc_ctx)):
    """Delivered / completed loads that are still missing a customer invoice (AR) or a carrier bill (AP)."""
    loads = await db.loads.find({"company_id": ctx.cid, "status": {"$in": ["delivered", "completed"]}},
                                {"_id": 0, "id": 1, "load_number": 1, "status": 1, "customer_name": 1, "carrier_name": 1, "customer_rate": 1, "carrier_rate": 1,
                                 "accessorials": 1, "delivery_at": 1, "pickup": 1, "delivery": 1, "documents": 1}).sort("delivery_at", -1).to_list(2000)
    have = defaultdict(set)
    async for i in db.invoices.find({"company_id": ctx.cid, "status": {"$ne": "void"}, "load_id": {"$in": [ld["id"] for ld in loads]}}, {"_id": 0, "load_id": 1, "kind": 1}):
        have[i["load_id"]].add(i["kind"])
    out = []
    for ld in loads:
        if {"ar", "ap"} <= have[ld["id"]]:
            continue
        docs = ld.pop("documents", None) or []
        out.append({**ld, "customer_total": customer_total(ld), "carrier_total": carrier_total(ld), "has_ar": "ar" in have[ld["id"]], "has_ap": "ap" in have[ld["id"]],
                    "has_pod": any(d.get("doc_type") in ("pod", "bol") for d in docs), "lane": f"{(ld.get('pickup') or {}).get('city') or '-'} to {(ld.get('delivery') or {}).get('city') or '-'}"})
    return out


class BulkIn(BaseModel):
    load_ids: list[str]
    kind: str


@router.post("/accounting/bulk-invoice")
async def bulk_invoice(body: BulkIn, ctx: Ctx = Depends(acc_ctx)):
    made, errors = [], []
    for lid in body.load_ids[:200]:
        try:
            made.append((await create_invoice(lid, InvIn(kind=body.kind), ctx))["number"])
        except HTTPException as e:
            errors.append({"load_id": lid, "error": e.detail})
    return {"created": made, "errors": errors}


BUCKETS = ["current", "1_30", "31_60", "61_90", "90_plus"]


@router.get("/accounting/aging")
async def aging(kind: str = "ar", ctx: Ctx = Depends(acc_ctx)):
    """Open balance by customer (AR) or carrier (AP), split by days past due."""
    if kind not in ("ar", "ap"):
        raise HTTPException(400, "kind must be ar or ap")
    today = now()
    parties, total = {}, {b: 0.0 for b in BUCKETS}
    async for inv in db.invoices.find({"company_id": ctx.cid, "kind": kind, "status": {"$in": ["open", "partial"]}}, {"_id": 0}):
        bal = float(inv.get("balance") or 0)
        if bal <= 0:
            continue
        due = inv.get("due_date") or inv.get("issued_at")
        try:
            from core import parse_dt
            days = (today - parse_dt(due)).days
        except Exception:
            days = 0
        b = "current" if days <= 0 else "1_30" if days <= 30 else "31_60" if days <= 60 else "61_90" if days <= 90 else "90_plus"
        key = inv.get("party_id") or inv.get("party_name") or "unknown"
        p = parties.setdefault(key, {"party_id": inv.get("party_id"), "party_name": inv.get("party_name") or "-", "invoices": 0, "total": 0.0, **{x: 0.0 for x in BUCKETS}, "oldest_days": 0})
        p[b] += bal
        p["total"] += bal
        p["invoices"] += 1
        p["oldest_days"] = max(p["oldest_days"], days)
        total[b] += bal
    rows = sorted(parties.values(), key=lambda r: -r["total"])
    for r in rows:
        for k in BUCKETS + ["total"]:
            r[k] = round(r[k], 2)
    return {"kind": kind, "rows": rows, "totals": {**{k: round(v, 2) for k, v in total.items()}, "total": round(sum(total.values()), 2)}}


@router.get("/invoices")
async def list_invoices(kind: Optional[str] = None, status: Optional[str] = None, ctx: Ctx = Depends(acc_ctx)):
    f = {"company_id": ctx.cid}
    if kind:
        f["kind"] = kind
    if status:
        f["status"] = status
    rows = await db.invoices.find(f, {"_id": 0}).sort("issued_at", -1).to_list(2000)
    for r in rows:
        r["overdue"] = r["status"] in ("open", "partial") and r.get("due_date", "") < iso()
    return rows


@router.get("/invoices/{iid}")
async def get_invoice(iid: str, ctx: Ctx = Depends(acc_ctx)):
    inv = await _inv(ctx, iid)
    txs = await _txs(iid)
    return {**inv, **compute(inv, txs), "transactions": txs}


class TxIn(BaseModel):
    type: str
    amount: float
    date: Optional[str] = None
    note: Optional[str] = None
    reference: Optional[str] = None


@router.post("/invoices/{iid}/transactions")
async def add_tx(iid: str, body: TxIn, ctx: Ctx = Depends(acc_ctx)):
    inv = await _inv(ctx, iid)
    if inv["status"] == "void":
        raise HTTPException(409, "Invoice is void")
    if body.type not in TX_TYPES:
        raise HTTPException(422, "Invalid transaction type")
    if body.type != "adjustment" and body.amount <= 0:
        raise HTTPException(422, "Amount must be greater than zero")
    if body.type in ("write_off", "adjustment") and not ctx.is_admin:
        raise HTTPException(403, "Write-offs and adjustments require company administrator approval")
    if body.type in ("write_off", "adjustment", "refund", "chargeback") and not (body.note or "").strip():
        raise HTTPException(422, "A note explaining this transaction is required")
    before = compute(inv, await _txs(iid))
    if body.type in ("payment", "credit", "write_off") and body.amount > before["balance"] + 0.005:
        await alert("payment_anomaly", f"Rejected {body.type} of ${body.amount:,.2f} above balance ${before['balance']:,.2f} on {inv['number']}.", "low", ctx.cid)
        raise HTTPException(422, f"Amount exceeds the open balance of ${before['balance']:,.2f}. Use an adjustment for exceptional cases.")
    if body.reference and await db.transactions.find_one({"company_id": ctx.cid, "reference": body.reference, "type": body.type}, {"_id": 1}):
        raise HTTPException(409, "A transaction with this reference already exists")
    tx = {"id": nid("txn_"), "company_id": ctx.cid, "invoice_id": iid, "invoice_kind": inv["kind"], "load_id": inv["load_id"], "type": body.type,
          "amount": round(body.amount, 2), "date": body.date or iso(), "note": body.note, "reference": body.reference, "created_by": ctx.actor, "created_at": iso()}
    await db.transactions.insert_one(tx.copy())
    after = compute(inv, await _txs(iid))
    await db.invoices.update_one({"id": iid}, {"$set": {"status": after["status"], "balance": after["balance"], "paid": after["paid"]}})
    await audit(ctx, f"ledger.{body.type}", "invoice", iid, {"balance": {"old": before["balance"], "new": after["balance"]}}, body.note)
    return {**tx, **after}


class VoidIn(BaseModel):
    reason: str


@router.post("/invoices/{iid}/void")
async def void(iid: str, body: VoidIn, ctx: Ctx = Depends(acc_ctx)):
    require_company(ctx, admin=True)
    inv = await _inv(ctx, iid)
    if inv["paid"]:
        raise HTTPException(409, "Invoices with payments cannot be voided; record a refund or credit instead")
    await db.invoices.update_one({"id": iid}, {"$set": {"status": "void", "void_reason": body.reason}})
    await audit(ctx, "invoice.void", "invoice", iid, {"status": {"old": inv["status"], "new": "void"}}, body.reason)
    return {"ok": True}


@router.get("/invoices/{iid}/pdf")
async def inv_pdf(iid: str, ctx: Ctx = Depends(acc_ctx)):
    inv = await _inv(ctx, iid)
    txs = await _txs(iid)
    inv.update(compute(inv, txs))
    inv["title"] = "INVOICE" if inv["kind"] == "ar" else "CARRIER PAYABLE STATEMENT"
    pdf = invoice_pdf(inv, ctx.company, inv["party_name"], inv["lines"], await logo_bytes(ctx.company), txs)
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename={inv['number']}.pdf"})


class ExpIn(BaseModel):
    category: str
    amount: float
    date: str
    note: Optional[str] = None


@router.post("/expenses")
async def add_expense(body: ExpIn, ctx: Ctx = Depends(acc_ctx)):
    if body.amount <= 0:
        raise HTTPException(422, "Amount must be greater than zero")
    e = {"id": nid("exp_"), "company_id": ctx.cid, **body.model_dump(), "created_by": ctx.actor, "created_at": iso()}
    await db.expenses.insert_one(e.copy())
    await audit(ctx, "expense.created", "expense", e["id"], {"amount": {"old": None, "new": body.amount}})
    return e


@router.get("/expenses")
async def list_expenses(ctx: Ctx = Depends(acc_ctx)):
    return await db.expenses.find({"company_id": ctx.cid}, {"_id": 0}).sort("date", -1).to_list(2000)


async def commission_rows(ctx, loads):
    s = ctx.company.get("settings") or {}
    rate = float(s.get("commission_rate") or 0)
    cap = s.get("commission_cap")
    ars = {i["load_id"]: i for i in await db.invoices.find({"company_id": ctx.cid, "kind": "ar", "status": {"$ne": "void"}}, {"_id": 0}).to_list(10000)}
    out = []
    for ld in loads:
        margin = round(customer_total(ld) - carrier_total(ld), 2)
        ar = ars.get(ld["id"])
        ratio = min(max(ar["paid"] / ar["amount"], 0), 1) if ar and ar["amount"] else 0
        full = max(margin, 0) * rate / 100
        if cap:
            full = min(full, float(cap))
        out.append({"load_id": ld["id"], "load_number": ld["load_number"], "user_id": ld.get("assigned_user_id"), "user_name": ld.get("assigned_user_name"),
                    "margin": margin, "customer_paid_ratio": round(ratio, 4), "potential": round(full, 2), "eligible": round(full * ratio, 2),
                    "flag": "negative_margin" if margin < 0 else ("zero_margin" if margin == 0 else None)})
    return out


@router.get("/reports/summary")
async def summary(start: Optional[str] = None, end: Optional[str] = None, ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, "reports", types=["brokerage"])
    start = start or iso(now() - timedelta(days=30))[:10]
    end = end or iso()[:10]
    rng = {"$gte": start, "$lte": end + "T23:59:59"}
    loads = await db.loads.find({"company_id": ctx.cid, "created_at": rng}, {"_id": 0, "updates": 0}).to_list(20000)
    done = [ld for ld in loads if ld["status"] in ("delivered", "completed")]
    revenue = round(sum(customer_total(ld) for ld in done), 2)
    cost = round(sum(carrier_total(ld) for ld in done), 2)
    exps = await db.expenses.find({"company_id": ctx.cid, "date": rng}, {"_id": 0}).to_list(10000)
    expenses = round(sum(e["amount"] for e in exps), 2)
    invs = await db.invoices.find({"company_id": ctx.cid, "status": {"$ne": "void"}}, {"_id": 0}).to_list(20000)
    by_status = defaultdict(int)
    daily = defaultdict(int)
    for ld in loads:
        by_status[ld["status"]] += 1
        daily[ld["created_at"][:10]] += 1
    def group(key, name):
        g = defaultdict(lambda: {"loads": 0, "revenue": 0.0, "cost": 0.0})
        for ld in loads:
            k = ld.get(name) or "Unassigned"
            g[k]["loads"] += 1
            g[k]["revenue"] += customer_total(ld)
            g[k]["cost"] += carrier_total(ld)
        return sorted([{"name": k, **v, "margin": round(v["revenue"] - v["cost"], 2)} for k, v in g.items()], key=lambda x: -x["margin"])[:20]
    tracked = [ld for ld in loads if ld.get("tracking")]
    accepted = [ld for ld in tracked if ld["tracking"]["status"] in ("accepted", "active", "stopped")]
    comm = await commission_rows(ctx, done)
    return {"start": start, "end": end, "loads_total": len(loads), "by_status": by_status, "daily": sorted(daily.items()),
            "running": sum(by_status[s] for s in ("dispatched", "at_pickup", "picked_up", "on_route", "at_delivery")),
            "revenue": revenue, "carrier_cost": cost, "gross_profit": round(revenue - cost, 2), "expenses": expenses, "net_profit": round(revenue - cost - expenses, 2),
            "ar_outstanding": round(sum(i["balance"] for i in invs if i["kind"] == "ar" and i["balance"] > 0), 2),
            "ap_outstanding": round(sum(i["balance"] for i in invs if i["kind"] == "ap" and i["balance"] > 0), 2),
            "overdue_invoices": [i for i in invs if i["status"] in ("open", "partial") and i.get("due_date", "") < iso()][:50],
            "negative_margin_loads": [{"load_number": ld["load_number"], "id": ld["id"], "margin": round(customer_total(ld) - carrier_total(ld), 2)} for ld in loads if customer_total(ld) < carrier_total(ld)],
            "customers": group("customer", "customer_name"), "carriers": group("carrier", "carrier_name"), "employees": group("employee", "assigned_user_name"),
            "tracking": {"links": len(tracked), "accepted": len(accepted), "rate": round(100 * len(accepted) / len(tracked)) if tracked else None},
            "commission": comm, "commission_total": round(sum(c["eligible"] for c in comm), 2)}


@router.get("/reports/export")
async def export(type: str, ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, "reports", types=["brokerage"])
    s = io.StringIO()
    w = csv.writer(s)
    if type == "loads":
        w.writerow(["Load", "Status", "Customer", "Carrier", "MC", "Pickup", "Delivery", "Pickup At", "Customer Total", "Carrier Total", "Margin", "Assigned"])
        async for ld in db.loads.find({"company_id": ctx.cid}, {"_id": 0}).sort("created_at", -1):
            w.writerow([ld["load_number"], ld["status"], ld.get("customer_name"), ld.get("carrier_name"), ld.get("carrier_mc"), (ld.get("pickup") or {}).get("city"),
                        (ld.get("delivery") or {}).get("city"), ld.get("pickup_at"), customer_total(ld), carrier_total(ld), round(customer_total(ld) - carrier_total(ld), 2), ld.get("assigned_user_name")])
    elif type == "invoices":
        w.writerow(["Number", "Kind", "Load", "Party", "Amount", "Paid", "Balance", "Status", "Issued", "Due"])
        async for i in db.invoices.find({"company_id": ctx.cid}, {"_id": 0}):
            w.writerow([i["number"], i["kind"].upper(), i["load_number"], i["party_name"], i["amount"], i["paid"], i["balance"], i["status"], i["issued_at"][:10], i["due_date"][:10]])
    elif type == "commission":
        loads = await db.loads.find({"company_id": ctx.cid, "status": {"$in": ["delivered", "completed"]}}, {"_id": 0}).to_list(20000)
        w.writerow(["Load", "Employee", "Margin", "Customer Paid %", "Potential", "Eligible", "Flag"])
        for c in await commission_rows(ctx, loads):
            w.writerow([c["load_number"], c["user_name"], c["margin"], round(c["customer_paid_ratio"] * 100, 1), c["potential"], c["eligible"], c["flag"] or ""])
    else:
        raise HTTPException(400, "Unknown report type")
    await audit(ctx, "report.exported", "report", type)
    return Response(s.getvalue(), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename={type}_report.csv"})
