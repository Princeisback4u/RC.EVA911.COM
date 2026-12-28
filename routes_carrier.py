from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile, File, Form
from pydantic import BaseModel
from typing import Optional
from core import db, get_ctx, Ctx, require_company, now, iso, nid, audit, notify, rx, norm_mc, parse_dt
from storage import get_object
from pdfs import carrier_total
from routes_loads import apply_status, sign_rc, save_file, _ver, _ip, carrier_risk

router = APIRouter(prefix="/api")
ACTIVE = ["booked", "dispatched", "at_pickup", "picked_up", "on_route", "at_delivery"]


def car_ctx(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["carrier"])
    if not ctx.company.get("mc_norm"):
        raise HTTPException(422, "Add your MC number in Company Profile to receive loads")
    return ctx


async def _brokers(ids):
    return {c["id"]: c["legal_name"] for c in await db.companies.find({"id": {"$in": list(ids)}}, {"_id": 0, "id": 1, "legal_name": 1}).to_list(1000)}


def safe(ld, brokers):
    t = ld.get("tracking") or {}
    return {"id": ld["id"], "load_number": ld["load_number"], "brokerage_id": ld["company_id"], "brokerage_name": brokers.get(ld["company_id"]),
            "pickup": ld.get("pickup"), "delivery": ld.get("delivery"), "stops": ld.get("stops") or [],
            "pickup_number": ld.get("pickup_number"), "delivery_number": ld.get("delivery_number"), "temperature": ld.get("temperature"), "hazmat": ld.get("hazmat"), "pickup_at": ld.get("pickup_at"), "delivery_at": ld.get("delivery_at"),
            "equipment": ld.get("equipment"), "driver_name": ld.get("driver_name"), "driver_phone": ld.get("driver_phone"), "truck": ld.get("truck"), "trailer": ld.get("trailer"),
            "commodity": ld.get("commodity"), "weight": ld.get("weight"), "instructions": ld.get("instructions"), "reference": ld.get("reference"),
            "carrier_rate": ld.get("carrier_rate"), "accessorials": [{"name": a["name"], "amount": a["carrier_amount"]} for a in ld.get("accessorials") or []],
            "carrier_total": carrier_total(ld), "rc_status": ld.get("rc_status"), "status": ld["status"],
            "rc_versions": [{k: v.get(k) for k in ("version", "status", "created_at", "signed")} for v in ld.get("rc_versions") or []],
            "updates": [u for u in ld.get("updates") or [] if u["status"] not in ("created",)], "tracking_status": t.get("status"),
            "documents": [d for d in ld.get("documents") or [] if d.get("source") in ("carrier", "driver")], "last_update": (ld.get("updates") or [{}])[-1].get("at")}


async def _mine(ctx, lid):
    ld = await db.loads.find_one({"id": lid, "carrier_mc_norm": ctx.company["mc_norm"], "status": {"$ne": "draft"}}, {"_id": 0})
    if not ld:
        raise HTTPException(404, "Load not found")
    return ld


@router.get("/carrier/loads")
async def loads(status: Optional[str] = None, ctx: Ctx = Depends(car_ctx)):
    f = {"carrier_mc_norm": ctx.company["mc_norm"], "status": {"$ne": "draft"}}
    if status == "active":
        f["status"] = {"$in": ACTIVE}
    elif status:
        f["status"] = status
    rows = await db.loads.find(f, {"_id": 0}).sort("pickup_at", 1).to_list(2000)
    b = await _brokers({r["company_id"] for r in rows})
    return [safe(r, b) for r in rows]


@router.get("/carrier/dashboard")
async def dashboard(ctx: Ctx = Depends(car_ctx)):
    rows = await loads(None, ctx)
    today = iso()[:10]
    def cnt(fn):
        return sum(1 for r in rows if fn(r))
    setups = await setups_list(ctx)
    return {"booked": cnt(lambda r: r["status"] == "booked"), "running": cnt(lambda r: r["status"] in ACTIVE[1:]),
            "today_pickups": cnt(lambda r: (r.get("pickup_at") or "")[:10] == today), "today_deliveries": cnt(lambda r: (r.get("delivery_at") or "")[:10] == today),
            "upcoming_pickups": cnt(lambda r: (r.get("pickup_at") or "")[:10] > today and r["status"] in ACTIVE),
            "upcoming_deliveries": cnt(lambda r: (r.get("delivery_at") or "")[:10] > today and r["status"] in ACTIVE),
            "dispatched": cnt(lambda r: r["status"] == "dispatched"), "picked_up": cnt(lambda r: r["status"] in ("picked_up", "on_route")),
            "delivered": cnt(lambda r: r["status"] == "delivered"), "completed": cnt(lambda r: r["status"] == "completed"),
            "pending_rc": cnt(lambda r: r["rc_status"] in ("sent",)), "pending_documents": cnt(lambda r: r["status"] == "delivered" and not any(d["doc_type"] == "pod" for d in r["documents"])),
            "pending_setup": sum(1 for s in setups if s["status"] in ("sent", "in_progress", "corrections_requested", "documents_requested")),
            "tracking_requests": cnt(lambda r: r.get("tracking_status") in ("sent", "opened")), "recent": rows[:8]}


@router.get("/carrier/loads/{lid}")
async def load(lid: str, ctx: Ctx = Depends(car_ctx)):
    ld = await _mine(ctx, lid)
    return safe(ld, await _brokers([ld["company_id"]]))


@router.post("/carrier/loads/{lid}/status")
async def status(lid: str, status: str = Form(...), note: Optional[str] = Form(None), location: Optional[str] = Form(None),
                 lat: Optional[float] = Form(None), lng: Optional[float] = Form(None), file: Optional[UploadFile] = File(None), ctx: Ctx = Depends(car_ctx)):
    if status not in ("dispatched", "at_pickup", "picked_up", "on_route", "at_delivery", "delivered"):
        raise HTTPException(400, "Invalid status")
    ld = await _mine(ctx, lid)
    fid = None
    if file is not None and file.filename:
        fid = await save_file(ld["company_id"], file, "carrier_doc", lid, ctx.company["mc_norm"])
        await db.loads.update_one({"id": lid}, {"$push": {"documents": {"id": fid, "doc_type": "pod" if status == "delivered" else "photo", "filename": file.filename, "uploaded_by": ctx.actor, "at": iso(), "source": "carrier"}}})
    e = await apply_status(ld, status, f"{ctx.user.get('name')} ({ctx.company['legal_name']})", "carrier", note, location, fid, {"lat": lat, "lng": lng} if lat is not None else None)
    await audit(ctx, "load.carrier_status", "load", lid, {"status": {"old": ld["status"], "new": status}}, note, company_id=ld["company_id"])
    return e


class SignIn(BaseModel):
    name: str
    title: Optional[str] = None
    agree: bool


@router.post("/carrier/loads/{lid}/rc/{v}/sign")
async def sign(lid: str, v: int, body: SignIn, request: Request, ctx: Ctx = Depends(car_ctx)):
    if not body.agree:
        raise HTTPException(422, "You must accept the Rate Confirmation terms")
    if ctx.imp:
        raise HTTPException(403, "Super Admin cannot sign on behalf of a carrier")
    ld = await _mine(ctx, lid)
    return await sign_rc(ld, v, body.name, body.title, ctx.user["email"], "carrier_account", _ip(request))


@router.get("/carrier/loads/{lid}/rc/{v}/pdf")
async def rc_pdf(lid: str, v: int, ctx: Ctx = Depends(car_ctx)):
    ld = await _mine(ctx, lid)
    x = _ver(ld, v)
    data, _ = await get_object(x.get("signed_path") or x["path"])
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=RC_{ld['load_number']}_v{v}.pdf"})


async def setups_list(ctx):
    emails = await db.users.distinct("email", {"company_id": ctx.cid})
    rows = await db.onboarding.find({"$or": [{"mc_norm": ctx.company["mc_norm"]}, {"carrier_email": {"$in": emails}}]},
                                    {"_id": 0, "id": 1, "token": 1, "company_name": 1, "company_id": 1, "status": 1, "created_at": 1, "reviews": 1}).sort("created_at", -1).to_list(500)
    for r in rows:
        r["reviews"] = [{"decision": x["decision"], "reason": x["reason"], "at": x["at"]} for x in r.get("reviews", [])]
    return rows


@router.get("/carrier/setups")
async def setups(ctx: Ctx = Depends(car_ctx)):
    return await setups_list(ctx)


@router.get("/carrier/brokers")
async def brokers(ctx: Ctx = Depends(car_ctx)):
    rows = await db.loads.aggregate([{"$match": {"carrier_mc_norm": ctx.company["mc_norm"], "status": {"$ne": "draft"}}},
                                     {"$group": {"_id": "$company_id", "loads": {"$sum": 1}, "last": {"$max": "$created_at"}}}]).to_list(500)
    s = await setups_list(ctx)
    ids = {r["_id"] for r in rows} | {x["company_id"] for x in s}
    names = await _brokers(ids)
    out = {i: {"id": i, "name": names.get(i), "loads": 0, "setup_status": None, "token": None} for i in ids}
    for r in rows:
        out[r["_id"]].update({"loads": r["loads"], "last_load": r["last"]})
    for x in s:
        if not out[x["company_id"]]["setup_status"]:
            out[x["company_id"]].update({"setup_status": x["status"], "token": x["token"]})
    return list(out.values())


class AvailIn(BaseModel):
    origin: str
    destination: Optional[str] = None
    equipment: Optional[str] = None
    available_from: str
    available_to: str
    status: str = "confirmed"
    note: Optional[str] = None


@router.post("/carrier/availability")
async def add_avail(body: AvailIn, ctx: Ctx = Depends(car_ctx)):
    if body.status not in ("confirmed", "tentative", "unavailable"):
        raise HTTPException(422, "Invalid availability status")
    a = {"id": nid("avl_"), "company_id": ctx.cid, "mc_norm": ctx.company["mc_norm"], **body.model_dump(), "created_by": ctx.actor, "created_at": iso(), "deleted": False}
    await db.carrier_availability.insert_one(a.copy())
    return a


@router.get("/carrier/availability")
async def list_avail(ctx: Ctx = Depends(car_ctx)):
    return await db.carrier_availability.find({"company_id": ctx.cid, "deleted": False}, {"_id": 0}).sort("available_from", -1).to_list(200)


@router.post("/carrier/availability/{aid}/remove")
async def del_avail(aid: str, ctx: Ctx = Depends(car_ctx)):
    await db.carrier_availability.update_one({"id": aid, "company_id": ctx.cid}, {"$set": {"deleted": True}})
    return {"ok": True}


@router.get("/carrier/reputation")
async def reputation(ctx: Ctx = Depends(car_ctx)):
    mc = ctx.company["mc_norm"]
    reports = await db.carrier_reports.find({"mc_norm": mc, "status": {"$in": ["pending_review", "published", "disputed"]}}, {"_id": 0, "evidence": 0}).sort("created_at", -1).to_list(200)
    for r in reports:
        r["can_respond"] = bool(r.get("respond_by")) and parse_dt(r["respond_by"]) > now() and not r.get("carrier_response")
    reviews = await db.carrier_reviews.find({"mc_norm": mc, "published": True}, {"_id": 0, "reviewer_id": 0}).sort("created_at", -1).to_list(200)
    decisions = await db.carrier_decisions.find({"mc_norm": mc, "active": True}, {"_id": 0}).to_list(200)
    return {"reports": reports, "reviews": reviews, "decisions": decisions, "risk": await carrier_risk(mc)}


class RespIn(BaseModel):
    text: str


@router.post("/carrier/reports/{rid}/respond")
async def respond_report(rid: str, body: RespIn, ctx: Ctx = Depends(car_ctx)):
    r = await db.carrier_reports.find_one({"id": rid, "mc_norm": ctx.company["mc_norm"]}, {"_id": 0})
    if not r:
        raise HTTPException(404, "Report not found")
    if r.get("carrier_response"):
        raise HTTPException(409, "A response has already been submitted")
    if not r.get("respond_by") or parse_dt(r["respond_by"]) < now():
        raise HTTPException(403, "The 48-hour response window has closed. Please submit a formal dispute through Support.")
    await db.carrier_reports.update_one({"id": rid}, {"$set": {"carrier_response": {"text": body.text[:4000], "by": ctx.company["legal_name"], "at": iso()}}})
    await notify(r["company_id"], "Carrier responded to report", f"{ctx.company['legal_name']} responded to your report.", "reports")
    await notify("platform", "Carrier report response", f"{ctx.company['legal_name']} responded to report {rid}.", "reports", "/super/risk")
    return {"ok": True}


@router.post("/carrier/reviews/{rid}/respond")
async def respond_review(rid: str, body: RespIn, ctx: Ctx = Depends(car_ctx)):
    res = await db.carrier_reviews.update_one({"id": rid, "mc_norm": ctx.company["mc_norm"], "response": None}, {"$set": {"response": {"text": body.text[:2000], "at": iso()}}})
    if not res.matched_count:
        raise HTTPException(409, "Review not found or already answered")
    return {"ok": True}


@router.get("/carrier/drivers")
async def drivers(ctx: Ctx = Depends(car_ctx)):
    return await db.carrier_drivers.find({"company_id": ctx.cid, "deleted": False}, {"_id": 0}).to_list(500)


class DriverIn(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    license_number: Optional[str] = None
    truck: Optional[str] = None
    trailer: Optional[str] = None


@router.post("/carrier/drivers")
async def add_driver(body: DriverIn, ctx: Ctx = Depends(car_ctx)):
    d = {"id": nid("cdr_"), "company_id": ctx.cid, **body.model_dump(), "deleted": False, "created_at": iso()}
    await db.carrier_drivers.insert_one(d.copy())
    await audit(ctx, "driver.created", "driver", d["id"])
    return d
