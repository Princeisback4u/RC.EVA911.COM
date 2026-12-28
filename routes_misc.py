import httpx
from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, File, Form
from pydantic import BaseModel
from typing import Optional, List
from core import db, get_ctx, Ctx, require_company, iso, nid, audit, notify, rx, SUPPORT_EMAIL
from storage import get_object
from routes_loads import save_file

router = APIRouter(prefix="/api")
UA = {"User-Agent": "RC.EVA911-TMS/1.0 (" + SUPPORT_EMAIL + ")"}


@router.post("/files/upload")
async def upload(file: UploadFile = File(...), context: str = Form("general"), ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, op=False)
    fid = await save_file(ctx.cid, file, context, None)
    return {"id": fid, "filename": file.filename}


@router.get("/files/{fid}")
async def download(fid: str, ctx: Ctx = Depends(get_ctx)):
    f = await db.files.find_one({"id": fid, "is_deleted": False}, {"_id": 0})
    if not f:
        raise HTTPException(404, "File not found")
    allowed = ctx.is_super or (ctx.cid and f["company_id"] == ctx.cid) or (ctx.company and ctx.company.get("type") == "carrier" and f.get("shared_mc") and f["shared_mc"] == ctx.company.get("mc_norm"))
    if not allowed:
        raise HTTPException(404, "File not found")
    data, ct = await get_object(f["storage_path"])
    return Response(data, media_type=f.get("content_type") or ct, headers={"Content-Disposition": f"inline; filename=\"{f['original_filename']}\""})


@router.get("/public/setup-contract/{company_id}")
async def setup_contract(company_id: str):
    c = await db.companies.find_one({"id": company_id}, {"_id": 0, "setup_contract_path": 1, "setup_contract_filename": 1})
    if not c or not c.get("setup_contract_path"):
        raise HTTPException(404, "No contract")
    data, _ = await get_object(c["setup_contract_path"])
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f"inline; filename={(c.get('setup_contract_filename') or 'contract.pdf').replace(' ', '_')}"})


@router.get("/public/logo/{company_id}")
async def logo(company_id: str):
    c = await db.companies.find_one({"id": company_id}, {"_id": 0, "logo_path": 1, "logo_type": 1})
    if not c or not c.get("logo_path"):
        raise HTTPException(404, "No logo")
    data, ct = await get_object(c["logo_path"])
    return Response(data, media_type=c.get("logo_type") or ct, headers={"Cache-Control": "public, max-age=3600"})


# ---------- address intelligence ----------
@router.get("/geo/zip")
async def geo_zip(zip: str, country: str = "us"):
    key = f"zip:{country}:{zip}".lower()
    hit = await db.geo_cache.find_one({"key": key}, {"_id": 0})
    if hit:
        return hit["data"]
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"https://api.zippopotam.us/{country.lower()}/{zip.strip()}")
    if r.status_code != 200:
        raise HTTPException(404, "Postal code not found")
    j = r.json()
    data = [{"city": p["place name"], "state": p.get("state abbreviation") or p.get("state"), "state_name": p.get("state"), "lat": float(p["latitude"]), "lng": float(p["longitude"]), "zip": j["post code"], "country": j["country"]} for p in j["places"]]
    await db.geo_cache.insert_one({"key": key, "data": data, "at": iso()})
    return data


@router.get("/geo/search")
async def geo_search(q: str, country: Optional[str] = None):
    if len(q.strip()) < 3:
        return []
    key = f"q:{country}:{q.strip().lower()}"
    hit = await db.geo_cache.find_one({"key": key}, {"_id": 0})
    if hit:
        return hit["data"]
    params = {"q": q, "format": "jsonv2", "addressdetails": 1, "limit": 6}
    if country:
        params["countrycodes"] = country.lower()
    async with httpx.AsyncClient(timeout=10, headers=UA) as c:
        r = await c.get("https://nominatim.openstreetmap.org/search", params=params)
    if r.status_code != 200:
        return []
    out = []
    for p in r.json():
        a = p.get("address", {})
        out.append({"label": p.get("display_name"), "address": " ".join(x for x in [a.get("house_number"), a.get("road")] if x) or None,
                    "city": a.get("city") or a.get("town") or a.get("village") or a.get("hamlet"), "state": a.get("state"), "zip": a.get("postcode"),
                    "country": a.get("country"), "lat": float(p["lat"]), "lng": float(p["lon"])})
    await db.geo_cache.insert_one({"key": key, "data": out, "at": iso()})
    return out


# ---------- notifications ----------
def _nf(ctx):
    if ctx.is_super and not ctx.imp:
        return {"company_id": "platform"}
    return {"company_id": ctx.cid, "$or": [{"user_id": None}, {"user_id": ctx.uid}]}


@router.get("/notifications")
async def notifications(ctx: Ctx = Depends(get_ctx)):
    rows = await db.notifications.find(_nf(ctx), {"_id": 0}).sort("created_at", -1).to_list(100)
    me = ctx.real_user["user_id"]
    for r in rows:
        r["read"] = me in r.get("read_by", [])
    return {"items": rows, "unread": sum(1 for r in rows if not r["read"])}


@router.post("/notifications/read-all")
async def read_all(ctx: Ctx = Depends(get_ctx)):
    await db.notifications.update_many(_nf(ctx), {"$addToSet": {"read_by": ctx.real_user["user_id"]}})
    return {"ok": True}


# ---------- support ----------
CATS = ["Account Access", "Registration", "Billing", "Subscription", "Carrier Setup", "Load Management", "Tracking", "Documents", "RC", "Payments",
        "Technical Issues", "Cancellation", "Data Export", "Report Dispute", "Other"]


class TicketIn(BaseModel):
    category: str
    priority: str = "normal"
    subject: str
    description: str
    attachments: List[str] = []


@router.post("/support/tickets")
async def create_ticket(body: TicketIn, ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, op=False)
    if body.category not in CATS or body.priority not in ("low", "normal", "high", "urgent"):
        raise HTTPException(422, "Invalid category or priority")
    from core import next_seq
    seq = await next_seq("ticket")
    t = {"id": nid("tkt_"), "number": f"TKT-{seq:06d}", "company_id": ctx.cid, "company_name": ctx.company["legal_name"], "company_type": ctx.company["type"],
         "created_by": ctx.uid, "created_by_name": ctx.user.get("name"), "created_by_email": ctx.user["email"], **body.model_dump(),
         "status": "open", "assigned_to": None, "resolution": None, "created_at": iso(), "updated_at": iso(),
         "messages": [{"id": nid("msg_"), "by": ctx.user.get("name"), "side": "customer", "text": body.description, "attachments": body.attachments, "at": iso()}]}
    await db.tickets.insert_one(t.copy())
    await notify("platform", f"New ticket {t['number']}", f"{ctx.company['legal_name']}: {body.subject}", "support", f"/super/support?t={t['id']}")
    t.pop("_id", None)
    return t


@router.get("/support/tickets")
async def my_tickets(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, op=False)
    return await db.tickets.find({"company_id": ctx.cid}, {"_id": 0, "messages": 0}).sort("updated_at", -1).to_list(500)


async def _ticket(ctx, tid):
    f = {"id": tid} if (ctx.is_super and not ctx.imp) else {"id": tid, "company_id": ctx.cid}
    t = await db.tickets.find_one(f, {"_id": 0})
    if not t:
        raise HTTPException(404, "Ticket not found")
    return t


@router.get("/support/tickets/{tid}")
async def get_ticket(tid: str, ctx: Ctx = Depends(get_ctx)):
    return await _ticket(ctx, tid)


class MsgIn(BaseModel):
    text: str
    attachments: List[str] = []


@router.post("/support/tickets/{tid}/messages")
async def reply(tid: str, body: MsgIn, ctx: Ctx = Depends(get_ctx)):
    t = await _ticket(ctx, tid)
    agent = ctx.is_super and not ctx.imp
    m = {"id": nid("msg_"), "by": "RC.EVA911 Support" if agent else ctx.user.get("name"), "side": "support" if agent else "customer", "text": body.text[:5000], "attachments": body.attachments, "at": iso()}
    upd = {"updated_at": iso()}
    if agent and t["status"] == "open":
        upd["status"] = "in_progress"
    await db.tickets.update_one({"id": tid}, {"$push": {"messages": m}, "$set": upd})
    if agent:
        await notify(t["company_id"], f"Support replied on {t['number']}", body.text[:140], "support", f"/app/support?t={tid}")
    else:
        await notify("platform", f"Customer replied on {t['number']}", body.text[:140], "support", f"/super/support?t={tid}")
    return m


@router.get("/support/categories")
async def cats():
    return CATS


# ---------- shipper ----------
@router.get("/shipper/loads")
async def shipper_loads(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["shipper"])
    emails = await db.users.distinct("email", {"company_id": ctx.cid})
    emails = [e.lower() for e in emails + [ctx.company.get("email") or ""] if e]
    rows = await db.loads.find({"customer_email": {"$in": emails}, "status": {"$ne": "draft"}}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    brokers = {c["id"]: c["legal_name"] for c in await db.companies.find({"id": {"$in": list({r["company_id"] for r in rows})}}, {"_id": 0, "id": 1, "legal_name": 1}).to_list(500)}
    return [{"id": r["id"], "load_number": r["load_number"], "brokerage_name": brokers.get(r["company_id"]), "status": r["status"], "pickup": r.get("pickup"), "delivery": r.get("delivery"),
             "pickup_at": r.get("pickup_at"), "delivery_at": r.get("delivery_at"), "equipment": r.get("equipment"), "reference": r.get("reference"),
             "last_location": (r.get("tracking") or {}).get("last"), "updates": [u for u in r.get("updates") or [] if u["status"] in ("dispatched", "at_pickup", "picked_up", "on_route", "at_delivery", "delivered")]} for r in rows]


# ---------- public ----------
class ContactIn(BaseModel):
    name: str
    email: str
    company: Optional[str] = None
    phone: Optional[str] = None
    message: str


@router.post("/public/contact")
async def contact(body: ContactIn):
    if len(body.message.strip()) < 10 or "@" not in body.email:
        raise HTTPException(422, "Please provide a valid email and a message")
    await db.contact_messages.insert_one({"id": nid("cnt_"), **body.model_dump(), "created_at": iso()})
    await notify("platform", "New contact message", f"{body.name} ({body.email}): {body.message[:120]}", "support", "/super/support")
    return {"ok": True}


@router.get("/public/status")
async def status():
    ok = True
    try:
        await db.command("ping")
    except Exception:
        ok = False
    return {"api": "operational", "database": "operational" if ok else "degraded", "tracking": "operational", "documents": "operational",
            "payments": "not_connected", "email": "not_configured", "checked_at": iso()}
