import math
import uuid
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile, File, Form
from pydantic import BaseModel
from typing import Optional
from core import db, get_ctx, Ctx, require_company, now, iso, nid, audit, notify, alert, diff, rx, norm_mc, next_seq, parse_dt
from storage import put_object, get_object, ext_of, MAX_BYTES, APP_NAME
from pdfs import rc_pdf, carrier_total, customer_total

router = APIRouter(prefix="/api")
STATUSES = ["draft", "booked", "dispatched", "at_pickup", "picked_up", "on_route", "at_delivery", "delivered", "completed", "cancelled"]
LABEL = {"at_pickup": "At Pickup", "picked_up": "Picked Up", "on_route": "On Route", "at_delivery": "At Delivery"}
FIELDS = ["customer_id", "carrier_id", "driver_id", "truck", "trailer", "pickup_facility_id", "delivery_facility_id", "pickup_at", "delivery_at",
          "commodity", "weight", "equipment", "customer_rate", "carrier_rate", "accessorials", "reference", "instructions", "assigned_user_id", "pieces", "miles",
          "internal_notes", "extra_stops", "temperature", "hazmat", "dispatcher_name", "dispatcher_phone", "po_number", "pickup_number", "delivery_number"]
MATERIAL = ["carrier_rate", "accessorials", "extra_stops", "pickup_facility_id", "delivery_facility_id", "pickup_at", "delivery_at", "carrier_id", "equipment"]
SEVERE = {"double_broker", "load_hijacking"}


def label(s):
    return LABEL.get(s, s.replace("_", " ").title())


def loads_ctx(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["brokerage"])
    if not (ctx.has("loads") or ctx.has("tracking") or ctx.has("accounting")):
        raise HTTPException(403, "You do not have load access")
    return ctx


def fac_snap(f):
    return {k: f.get(k) for k in ("id", "name", "address", "city", "state", "zip", "country", "lat", "lng", "contact", "phone", "appointment_info", "instructions", "hours")} if f else None


async def _ref(coll, cid, rid, what):
    if not rid:
        return None
    doc = await db[coll].find_one({"id": rid, "company_id": cid}, {"_id": 0})
    if not doc:
        raise HTTPException(404, f"{what} not found")
    return doc


async def snapshot(ctx, data):
    cu = await _ref("crm_customers", ctx.cid, data.get("customer_id"), "Customer")
    ca = await _ref("crm_carriers", ctx.cid, data.get("carrier_id"), "Carrier")
    dr = await _ref("crm_drivers", ctx.cid, data.get("driver_id"), "Driver")
    if dr and ca and dr["carrier_id"] != ca["id"]:
        raise HTTPException(422, "Selected driver does not belong to the selected carrier")
    pu = await _ref("crm_facilities", ctx.cid, data.get("pickup_facility_id"), "Pickup facility")
    de = await _ref("crm_facilities", ctx.cid, data.get("delivery_facility_id"), "Delivery facility")
    au = await db.users.find_one({"user_id": data.get("assigned_user_id"), "company_id": ctx.cid}, {"_id": 0}) if data.get("assigned_user_id") else None
    stops = []
    for st in data.get("extra_stops") or []:
        fa = await _ref("crm_facilities", ctx.cid, st.get("facility_id"), "Stop facility")
        stops.append({**st, **fac_snap(fa)})
    return {"customer_name": cu and cu["name"], "customer_email": cu and (cu.get("email") or "").lower(),
            "carrier_name": ca and ca["legal_name"], "carrier_mc": ca and ca.get("mc"), "carrier_dot": ca and ca.get("dot"), "carrier_email": ca and ca.get("email"),
            "carrier_mc_norm": ca and ca.get("mc_norm"), "driver_name": dr and dr["name"], "driver_phone": dr and dr.get("phone"),
            "pickup": fac_snap(pu), "delivery": fac_snap(de), "assigned_user_name": au and au.get("name"), "stops": stops}


async def carrier_risk(mc_norm, exclude_company=None):
    if not mc_norm:
        return {"reports": [], "not_approved": []}
    reports = await db.carrier_reports.find({"mc_norm": mc_norm, "status": "published"}, {"_id": 0, "evidence": 0, "history": 0}).to_list(50)
    f = {"mc_norm": mc_norm, "active": True, "decision": "not_approved", "published": True}
    na = await db.carrier_decisions.find(f, {"_id": 0}).to_list(50)
    return {"reports": reports, "not_approved": na}


def _num(v):
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        raise HTTPException(422, "Rates must be numbers")


def _clean(body):
    data = {k: body[k] for k in FIELDS if k in body}
    for k in ("customer_rate", "carrier_rate"):
        if k in data:
            data[k] = _num(data[k])
    if "extra_stops" in data:
        data["extra_stops"] = [{"type": "pickup" if st.get("type") == "pickup" else "delivery", "facility_id": st.get("facility_id"), "at": st.get("at") or None,
                                "reference": str(st.get("reference") or "")[:80]} for st in (data["extra_stops"] or [])[:10] if st.get("facility_id")]
    if "accessorials" in data:
        data["accessorials"] = [{"name": str(a.get("name", ""))[:80], "customer_amount": _num(a.get("customer_amount")), "carrier_amount": _num(a.get("carrier_amount"))}
                                for a in data["accessorials"] or [] if a.get("name")]
    return data


async def _risk_gate(ctx, mc_norm, ack, carrier_id=None):
    from routes_ops import own_block, fraud_score
    risk = await carrier_risk(mc_norm)
    today = iso()[:10]
    ca = await db.crm_carriers.find_one({"id": carrier_id, "company_id": ctx.cid}, {"_id": 0}) if carrier_id else None
    blk = await own_block(ctx.cid, mc_norm, (ca or {}).get("dot"), (ca or {}).get("email"))
    if blk:
        raise HTTPException(409, {"code": "carrier_blocked", "block": blk, "message": "This carrier is in your blocked list. Please unblock it to assign."})
    fr = await fraud_score(mc_norm, ctx.cid, ca)
    risk["fraud"] = fr
    if fr["level"] == "high":
        if not ctx.is_admin:
            raise HTTPException(403, f"High fraud risk (score {fr['score']}/100): " + "; ".join(x["label"] for x in fr["factors"]) + ". Only your company administrator can assign this carrier.")
        if not ack:
            raise HTTPException(409, {"code": "carrier_warning", "risk": risk})
    risk["compliance"] = [{"item": lbl, "expiry": ca[k]} for k, lbl in (("insurance_expiry", "Certificate of Insurance"), ("agreement_expiry", "Carrier agreement / contract"), ("authority_expiry", "Operating authority")) if ca and ca.get(k) and ca[k][:10] < today]
    if risk["reports"] or risk["not_approved"] or risk["compliance"]:
        if (ctx.company.get("settings") or {}).get("block_severe_reported") and any(r["category"] in SEVERE for r in risk["reports"]):
            raise HTTPException(403, "Company policy blocks assigning carriers with verified severe reports")
        if not ack:
            raise HTTPException(409, {"code": "carrier_warning", "risk": risk})


def with_totals(load):
    load["carrier_total"] = carrier_total(load)
    load["customer_total"] = customer_total(load)
    load["margin"] = round(load["customer_total"] - load["carrier_total"], 2)
    return load


@router.post("/loads")
async def create_load(body: dict, ctx: Ctx = Depends(loads_ctx)):
    require_company(ctx, "loads")
    data = _clean(body)
    if not data.get("customer_id"):
        raise HTTPException(422, "Customer / Bill To is required")
    snap = await snapshot(ctx, data)
    if snap["carrier_mc_norm"] or data.get("carrier_id"):
        await _risk_gate(ctx, snap["carrier_mc_norm"], body.get("acknowledge_reports"), data.get("carrier_id"))
    from routes_ops import credit_gate, open_credit_request
    from pdfs import customer_total
    cg = await credit_gate(ctx, data, body, customer_total(data))
    cs, cnote = cg.pop("_credit", None), cg.pop("_note", "")
    data.update(cg)
    seq = await next_seq(f"load_{ctx.cid}")
    load = {**data, **snap, "id": nid("lod_"), "company_id": ctx.cid, "load_number": f"L{1000 + seq}",
            "status": "booked" if data.get("carrier_id") else "draft", "rc_status": "not_created", "rc_versions": [],
            "updates": [{"status": "created", "at": iso(), "by": ctx.actor, "source": "broker", "note": "Load created"}], "documents": [],
            "tracking": None, "created_at": iso(), "created_by": ctx.uid, "created_by_name": ctx.user.get("name"), "assigned_user_id": data.get("assigned_user_id") or ctx.uid}
    if not snap["assigned_user_name"]:
        load["assigned_user_name"] = ctx.user.get("name")
    await db.loads.insert_one(load.copy())
    await audit(ctx, "load.created", "load", load["id"], {k: {"old": None, "new": v} for k, v in data.items()})
    if load.get("credit_hold"):
        await open_credit_request(ctx, load, cs, cnote)
    return with_totals(load)


@router.get("/loads")
async def list_loads(status: Optional[str] = None, q: Optional[str] = None, ctx: Ctx = Depends(loads_ctx)):
    f = {"company_id": ctx.cid}
    if status == "active":
        f["status"] = {"$in": ["booked", "dispatched", "at_pickup", "picked_up", "on_route", "at_delivery"]}
    elif status:
        f["status"] = status
    if q:
        f["$or"] = [{"load_number": rx(q)}, {"customer_name": rx(q)}, {"carrier_name": rx(q)}, {"reference": rx(q)}, {"carrier_mc": rx(q)}, {"driver_name": rx(q)}]
    rows = await db.loads.find(f, {"_id": 0, "updates": 0}).sort("created_at", -1).to_list(1000)
    gone = set(await db.users.distinct("user_id", {"company_id": ctx.cid, "status": {"$in": ["inactive", "deleted"]}}))
    for r in rows:
        r["assigned_user_removed"] = r.get("assigned_user_id") in gone and r["status"] not in ("completed", "cancelled")
    return [with_totals(r) for r in rows]


async def _load(ctx, lid):
    load = await db.loads.find_one({"id": lid, "company_id": ctx.cid}, {"_id": 0})
    if not load:
        raise HTTPException(404, "Load not found")
    return load


@router.get("/loads/{lid}")
async def get_load(lid: str, ctx: Ctx = Depends(loads_ctx)):
    load = with_totals(await _load(ctx, lid))
    load["invoices"] = await db.invoices.find({"company_id": ctx.cid, "load_id": lid}, {"_id": 0}).to_list(20)
    load["review"] = await db.carrier_reviews.find_one({"load_id": lid}, {"_id": 0})
    load["risk"] = await carrier_risk(load.get("carrier_mc_norm"))
    au = await db.users.find_one({"user_id": load.get("assigned_user_id")}, {"_id": 0, "status": 1}) if load.get("assigned_user_id") else None
    load["assigned_user_removed"] = bool(au and au.get("status") in ("inactive", "deleted"))
    if load.get("tracking"):
        load["tracking"]["summary"] = tracking_summary(load)
    return load


@router.put("/loads/{lid}")
async def update_load(lid: str, body: dict, ctx: Ctx = Depends(loads_ctx)):
    require_company(ctx, "loads")
    old = await _load(ctx, lid)
    if old["status"] in ("completed", "cancelled"):
        raise HTTPException(409, "Completed or cancelled loads cannot be edited")
    data = _clean(body)
    merged = {**old, **data}
    snap = await snapshot(ctx, merged)
    if data.get("carrier_id") and data["carrier_id"] != old.get("carrier_id"):
        await _risk_gate(ctx, snap["carrier_mc_norm"], body.get("acknowledge_reports"), data["carrier_id"])
    upd = {**data, **snap, "updated_at": iso()}
    if old["status"] == "draft" and merged.get("carrier_id"):
        upd["status"] = "booked"
    if old.get("rc_status") in ("sent", "signed") and any(k in data and data[k] != old.get(k) for k in MATERIAL):
        upd["rc_status"] = "revision_required"
    ch = diff(old, data)
    await db.loads.update_one({"id": lid}, {"$set": upd})
    await audit(ctx, "load.updated", "load", lid, ch)
    return with_totals({**old, **upd})


async def apply_status(load, status, actor, source, note=None, location=None, file_id=None, gps=None):
    if status not in STATUSES:
        raise HTTPException(400, "Invalid status")
    if load["status"] in ("completed", "cancelled") and source != "broker":
        raise HTTPException(409, "Load is closed")
    order = STATUSES[:8]
    if source != "broker" and status in order and load["status"] in order and order.index(status) < order.index(load["status"]):
        raise HTTPException(409, f"Load is already {label(load['status'])}; status cannot move backwards. Contact the brokerage to correct it.")
    if source == "broker" and status in order and load["status"] in order and order.index(status) < order.index(load["status"]) and not (note or "").strip():
        raise HTTPException(422, "A note is required when moving a load back to an earlier status")
    entry = {"status": status, "at": iso(), "by": actor, "source": source, "note": note, "location": location, "file_id": file_id, "gps": gps}
    upd = {"status": status, f"ts_{status}": iso()}
    await db.loads.update_one({"id": load["id"]}, {"$set": upd, "$push": {"updates": entry}})
    if source != "broker":
        await notify(load["company_id"], f"Load {load['load_number']}: {label(status)}", f"{actor} ({source}) updated status to {label(status)}. {note or ''}", "loads", f"/app/loads/{load['id']}", dedupe=f"st_{load['id']}_{status}_{entry['at'][:16]}")
    if status == "completed":
        await notify(load["company_id"], "Carrier review requested", f"Load {load['load_number']} is completed. Please review {load.get('carrier_name')}.", "reviews", f"/app/loads/{load['id']}?review=1", dedupe=f"rv_{load['id']}")
    return entry


class StatusIn(BaseModel):
    status: str
    note: Optional[str] = None
    location: Optional[str] = None


@router.post("/loads/{lid}/status")
async def broker_status(lid: str, body: StatusIn, ctx: Ctx = Depends(loads_ctx)):
    require_company(ctx, "loads")
    load = await _load(ctx, lid)
    if load.get("credit_hold") and body.status != "cancelled":
        raise HTTPException(423, "This load is on credit hold, waiting for your company administrator to approve the override")
    e = await apply_status(load, body.status, ctx.actor, "broker", body.note, body.location)
    await audit(ctx, "load.status", "load", lid, {"status": {"old": load["status"], "new": body.status}}, body.note)
    return e


class ReassignIn(BaseModel):
    user_id: str


@router.post("/loads/{lid}/reassign")
async def reassign(lid: str, body: ReassignIn, ctx: Ctx = Depends(loads_ctx)):
    require_company(ctx, admin=True)
    load = await _load(ctx, lid)
    u = await db.users.find_one({"user_id": body.user_id, "company_id": ctx.cid, "status": {"$in": ["active", "invited"]}}, {"_id": 0})
    if not u:
        raise HTTPException(404, "Active user not found")
    await db.loads.update_one({"id": lid}, {"$set": {"assigned_user_id": u["user_id"], "assigned_user_name": u.get("name"), "orphaned": False}})
    await audit(ctx, "load.reassigned", "load", lid, {"assigned_user": {"old": load.get("assigned_user_name"), "new": u.get("name")}})
    return {"ok": True}


@router.post("/loads/{lid}/documents")
async def load_doc(lid: str, doc_type: str = Form("other"), file: UploadFile = File(...), ctx: Ctx = Depends(loads_ctx)):
    load = await _load(ctx, lid)
    fid = await save_file(ctx.cid, file, "load", lid)
    doc = {"id": fid, "doc_type": doc_type, "filename": file.filename, "uploaded_by": ctx.actor, "at": iso(), "source": "broker"}
    await db.loads.update_one({"id": lid}, {"$push": {"documents": doc}})
    await audit(ctx, "load.document_uploaded", "load", lid, {"document": {"old": None, "new": f"{doc_type}: {file.filename}"}})
    return doc


async def save_file(company_id, file, context, context_id, shared_mc=None):
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is too large (15 MB maximum)")
    ext = ext_of(file.filename)
    if ext == "bin":
        raise HTTPException(422, "Unsupported file type")
    res = await put_object(f"{APP_NAME}/{context}/{company_id}/{uuid.uuid4()}.{ext}", data, file.content_type or "application/octet-stream")
    fid = nid("fil_")
    await db.files.insert_one({"id": fid, "company_id": company_id, "storage_path": res["path"], "original_filename": file.filename, "content_type": file.content_type,
                               "size": len(data), "context": context, "context_id": context_id, "shared_mc": shared_mc, "is_deleted": False, "created_at": iso()})
    return fid


# ---------- Rate Confirmation ----------
async def logo_bytes(company):
    if not company.get("logo_path"):
        return None
    try:
        data, _ = await get_object(company["logo_path"])
        return data
    except Exception:
        return None


@router.post("/loads/{lid}/rc")
async def create_rc(lid: str, ctx: Ctx = Depends(loads_ctx)):
    require_company(ctx, "loads")
    load = await _load(ctx, lid)
    if load.get("credit_hold"):
        raise HTTPException(423, "This load is on credit hold, waiting for your company administrator to approve the override")
    if not load.get("carrier_id") or not load.get("pickup") or not load.get("delivery"):
        raise HTTPException(422, "Carrier, pickup and delivery are required before generating a Rate Confirmation")
    if not load.get("carrier_rate"):
        raise HTTPException(422, "Carrier rate is required")
    v = len(load.get("rc_versions") or []) + 1
    pdf = safe_rc_pdf(load, ctx.company, v, await logo_bytes(ctx.company))
    res = await put_object(f"{APP_NAME}/rc/{ctx.cid}/{lid}/v{v}-{uuid.uuid4().hex[:6]}.pdf", pdf, "application/pdf")
    for old in load.get("rc_versions") or []:
        if old["status"] == "sent":
            old["status"] = "superseded"
    ver = {"version": v, "path": res["path"], "status": "sent", "created_at": iso(), "created_by": ctx.actor, "token": uuid.uuid4().hex,
           "carrier_total": carrier_total(load), "signed": None, "signed_path": None}
    versions = (load.get("rc_versions") or []) + [ver]
    await db.loads.update_one({"id": lid}, {"$set": {"rc_versions": versions, "rc_status": "sent"},
                                            "$push": {"updates": {"status": "rc_sent", "at": iso(), "by": ctx.actor, "source": "broker", "note": f"Rate Confirmation v{v} sent to carrier"}}})
    co = await db.companies.find_one({"type": "carrier", "mc_norm": load.get("carrier_mc_norm")}, {"_id": 0, "id": 1}) if load.get("carrier_mc_norm") else None
    if co:
        await notify(co["id"], "New Rate Confirmation", f"{ctx.company['legal_name']} sent RC v{v} for load {load['load_number']}.", "rc", f"/carrier/loads/{lid}")
    await audit(ctx, "rc.sent", "load", lid, {"rc_version": {"old": v - 1, "new": v}})
    return ver


def safe_rc_pdf(load, company, v, logo, sig=None):
    try:
        return rc_pdf(load, company, v, logo, sig)
    except Exception:
        return rc_pdf(load, company, v, None, sig)


def _ver(load, v):
    for x in load.get("rc_versions") or []:
        if x["version"] == v:
            return x
    raise HTTPException(404, "Rate Confirmation version not found")


@router.get("/loads/{lid}/rc/{v}/pdf")
async def rc_download(lid: str, v: int, ctx: Ctx = Depends(loads_ctx)):
    load = await _load(ctx, lid)
    x = _ver(load, v)
    data, _ = await get_object(x.get("signed_path") or x["path"])
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f"attachment; filename=RC_{load['load_number']}_v{v}.pdf"})


async def sign_rc(load, v, name, title, email, via, ip):
    x = _ver(load, v)
    if x["status"] != "sent":
        raise HTTPException(409, f"This Rate Confirmation is {x['status']} and cannot be signed")
    if not name or len(name.strip()) < 2:
        raise HTTPException(422, "Type your full legal name to sign")
    company = await db.companies.find_one({"id": load["company_id"]}, {"_id": 0})
    sig = {"name": name.strip(), "title": title, "email": email, "via": via, "at": iso(), "ip": ip}
    pdf = safe_rc_pdf(load, company, v, await logo_bytes(company), sig)
    res = await put_object(f"{APP_NAME}/rc/{company['id']}/{load['id']}/v{v}-signed-{uuid.uuid4().hex[:6]}.pdf", pdf, "application/pdf")
    for y in load["rc_versions"]:
        if y["version"] == v:
            y.update({"status": "signed", "signed": sig, "signed_path": res["path"]})
    note = "Carrier signed the Rate Confirmation from their carrier account." if via == "carrier_account" else "Carrier signed the Rate Confirmation via secure link."
    await db.loads.update_one({"id": load["id"]}, {"$set": {"rc_versions": load["rc_versions"], "rc_status": "signed"},
                                                    "$push": {"updates": {"status": "rc_signed", "at": iso(), "by": name, "source": "carrier", "note": note}}})
    await notify(load["company_id"], f"RC signed: {load['load_number']}", note, "rc", f"/app/loads/{load['id']}")
    await audit(None, "rc.signed", "load", load["id"], {"rc_status": {"old": "sent", "new": "signed"}}, f"{name} via {via}", company_id=load["company_id"])
    return sig


def _ip(request):
    return request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip()


async def _rc_by_token(token):
    load = await db.loads.find_one({"rc_versions.token": token}, {"_id": 0})
    if not load:
        raise HTTPException(404, "Invalid Rate Confirmation link")
    x = next(v for v in load["rc_versions"] if v["token"] == token)
    return load, x


@router.get("/public/rc/{token}")
async def public_rc(token: str):
    load, x = await _rc_by_token(token)
    company = await db.companies.find_one({"id": load["company_id"]}, {"_id": 0, "legal_name": 1, "id": 1})
    return {"load_number": load["load_number"], "brokerage": company, "version": x["version"], "status": x["status"], "signed": x["signed"],
            "carrier_name": load.get("carrier_name"), "pickup": load.get("pickup"), "delivery": load.get("delivery"), "carrier_total": x["carrier_total"]}


@router.get("/public/rc/{token}/pdf")
async def public_rc_pdf(token: str):
    load, x = await _rc_by_token(token)
    data, _ = await get_object(x.get("signed_path") or x["path"])
    return Response(data, media_type="application/pdf")


class SignIn(BaseModel):
    name: str
    title: Optional[str] = None
    email: Optional[str] = None
    agree: bool


@router.post("/public/rc/{token}/sign")
async def public_sign(token: str, body: SignIn, request: Request):
    if not body.agree:
        raise HTTPException(422, "You must accept the terms to sign")
    load, x = await _rc_by_token(token)
    return await sign_rc(load, x["version"], body.name, body.title, body.email, "secure_link", _ip(request))


# ---------- Driver tracking ----------
def miles(a, b):
    r = 3958.8
    la1, lo1, la2, lo2 = map(math.radians, [a[0], a[1], b[0], b[1]])
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _fmt(ts):
    return parse_dt(ts).strftime("%I:%M %p UTC on %b %d")


def _dur(a, b):
    m = int((parse_dt(b) - parse_dt(a)).total_seconds() // 60)
    return f"{m // 60} hour{'s' if m // 60 != 1 else ''} {m % 60} minutes" if m >= 60 else f"{m} minutes"


def tracking_summary(load):
    t = load.get("tracking") or {}
    geo = t.get("geo") or {}
    out = []
    for stop in ("pickup", "delivery"):
        g = geo.get(stop) or {}
        if g.get("arrived_at"):
            s = f"Driver arrived at {stop} at {_fmt(g['arrived_at'])} (GPS-estimated)"
            if g.get("departed_at"):
                s += f" and remained at the facility for {_dur(g['arrived_at'], g['departed_at'])}. Driver departed at {_fmt(g['departed_at'])}."
            else:
                s += f" and has been at the facility for {_dur(g['arrived_at'], iso())}."
            out.append(s)
    if t.get("status") in ("sent", "opened") and t.get("sent_at"):
        out.append(f"Driver has not accepted tracking. Link sent {_dur(t['sent_at'], iso())} ago.")
    if t.get("status") == "rejected":
        out.append("Driver declined location tracking.")
    return out


@router.post("/loads/{lid}/tracking-link")
async def tracking_link(lid: str, ctx: Ctx = Depends(loads_ctx)):
    if not (ctx.has("tracking") or ctx.has("loads")):
        raise HTTPException(403, "Tracking permission required")
    load = await _load(ctx, lid)
    if load["status"] in ("completed", "cancelled", "delivered"):
        raise HTTPException(409, "Tracking cannot be started for a closed load")
    t = {"token": uuid.uuid4().hex + uuid.uuid4().hex[:8], "status": "sent", "generated_at": iso(), "sent_at": iso(), "expires_at": iso(now() + timedelta(days=7)),
         "opened_at": None, "accepted_at": None, "last": None, "geo": {}, "events": [{"type": "link_generated", "at": iso(), "by": ctx.actor}], "eta": {}}
    await db.loads.update_one({"id": lid}, {"$set": {"tracking": t}})
    await audit(ctx, "tracking.link_generated", "load", lid)
    return t


@router.post("/loads/{lid}/tracking/stop")
async def tracking_stop(lid: str, ctx: Ctx = Depends(loads_ctx)):
    load = await _load(ctx, lid)
    if not load.get("tracking"):
        raise HTTPException(400, "Tracking not started")
    await db.loads.update_one({"id": lid}, {"$set": {"tracking.status": "stopped"}, "$push": {"tracking.events": {"type": "stopped", "at": iso(), "by": ctx.actor}}})
    return {"ok": True}


@router.get("/loads/{lid}/tracking/points")
async def tracking_points(lid: str, ctx: Ctx = Depends(loads_ctx)):
    await _load(ctx, lid)
    return await db.tracking_points.find({"load_id": lid}, {"_id": 0}).sort("ts", -1).to_list(500)


async def _track(token):
    load = await db.loads.find_one({"tracking.token": token}, {"_id": 0})
    if not load:
        raise HTTPException(404, "Invalid tracking link")
    t = load["tracking"]
    if parse_dt(t["expires_at"]) < now() and t["status"] != "expired":
        await db.loads.update_one({"id": load["id"]}, {"$set": {"tracking.status": "expired"}})
        t["status"] = "expired"
    if t["status"] in ("expired", "stopped"):
        raise HTTPException(410, f"This tracking link is {t['status']}")
    return load, t


@router.get("/public/track/{token}")
async def public_track(token: str):
    load, t = await _track(token)
    if not t.get("opened_at"):
        await db.loads.update_one({"id": load["id"]}, {"$set": {"tracking.opened_at": iso(), "tracking.status": "opened" if t["status"] == "sent" else t["status"]},
                                                        "$push": {"tracking.events": {"type": "opened", "at": iso()}}})
    company = await db.companies.find_one({"id": load["company_id"]}, {"_id": 0, "legal_name": 1, "id": 1, "logo_path": 1, "phone": 1})
    return {"load_number": load["load_number"], "brokerage": {"name": company["legal_name"], "id": company["id"], "logo": bool(company.get("logo_path")), "phone": company.get("phone")},
            "pickup": load.get("pickup"), "delivery": load.get("delivery"), "pickup_at": load.get("pickup_at"), "delivery_at": load.get("delivery_at"),
            "status": load["status"], "tracking_status": t["status"] if t.get("opened_at") else "opened", "driver_name": load.get("driver_name")}


class ConsentIn(BaseModel):
    accept: bool


@router.post("/public/track/{token}/consent")
async def consent(token: str, body: ConsentIn, request: Request):
    load, t = await _track(token)
    st = "accepted" if body.accept else "rejected"
    await db.loads.update_one({"id": load["id"]}, {"$set": {"tracking.status": st, "tracking.accepted_at": iso() if body.accept else None, "tracking.consent_ip": _ip(request)},
                                                    "$push": {"tracking.events": {"type": st, "at": iso()}}})
    await notify(load["company_id"], f"Tracking {st}: {load['load_number']}", f"Driver {load.get('driver_name') or ''} {st} location tracking.", "tracking", f"/app/loads/{load['id']}")
    return {"status": st}


class PingIn(BaseModel):
    points: list


@router.post("/public/track/{token}/ping")
async def ping(token: str, body: PingIn):
    load, t = await _track(token)
    if t["status"] not in ("accepted", "active"):
        raise HTTPException(403, "Tracking consent has not been given")
    pts = sorted([p for p in body.points[:500] if isinstance(p, dict) and "lat" in p and "lng" in p], key=lambda p: p.get("ts") or iso())
    geo = t.get("geo") or {}
    events = []
    last = t.get("last")
    for p in pts:
        p = {"lat": float(p["lat"]), "lng": float(p["lng"]), "accuracy": p.get("accuracy"), "ts": p.get("ts") or iso(), "buffered": bool(p.get("buffered"))}
        if last:
            hrs = max((parse_dt(p["ts"]) - parse_dt(last["ts"])).total_seconds() / 3600, 1 / 3600)
            mph = miles((last["lat"], last["lng"]), (p["lat"], p["lng"])) / hrs
            if mph > 120 and hrs > 0.003:
                await alert("gps_anomaly", f"Load {load['load_number']}: implausible GPS jump ({int(mph)} mph).", "medium", load["company_id"])
        await db.tracking_points.insert_one({"load_id": load["id"], "company_id": load["company_id"], **p, "source": "browser_gps"})
        for stop in ("pickup", "delivery"):
            f = load.get(stop) or {}
            if f.get("lat") is None or f.get("lng") is None:
                continue
            d = miles((p["lat"], p["lng"]), (float(f["lat"]), float(f["lng"])))
            g = geo.setdefault(stop, {})
            if d <= 10 and not g.get("approaching_at"):
                g["approaching_at"] = p["ts"]
                events.append({"type": f"approaching_{stop}", "at": p["ts"], "source": "gps_estimated"})
            if d <= 0.5 and not g.get("arrived_at"):
                g["arrived_at"] = p["ts"]
                events.append({"type": f"arrived_{stop}", "at": p["ts"], "source": "gps_estimated"})
            elif d > 0.75 and g.get("arrived_at") and not g.get("departed_at"):
                g["departed_at"] = p["ts"]
                events.append({"type": f"departed_{stop}", "at": p["ts"], "source": "gps_estimated"})
            g["distance_miles"] = round(d, 1)
            g["eta_hours"] = round(d / 45, 1)
        last = p
    upd = {"tracking.geo": geo, "tracking.status": "active", "tracking.last": last}
    q = {"$set": upd}
    if events:
        q["$push"] = {"tracking.events": {"$each": events}}
        for e in events:
            await notify(load["company_id"], f"{load['load_number']}: {e['type'].replace('_', ' ')}", "GPS-estimated event. Driver confirmation pending.", "tracking", f"/app/loads/{load['id']}", dedupe=f"{load['id']}_{e['type']}")
    await db.loads.update_one({"id": load["id"]}, q)
    return {"ok": True, "accepted": len(pts)}


@router.post("/public/track/{token}/status")
async def driver_status(token: str, status: str = Form(...), note: Optional[str] = Form(None), lat: Optional[float] = Form(None), lng: Optional[float] = Form(None), file: Optional[UploadFile] = File(None)):
    load, t = await _track(token)
    if t["status"] not in ("accepted", "active"):
        raise HTTPException(403, "Please accept the tracking terms before sending status updates")
    if status not in ("at_pickup", "picked_up", "on_route", "at_delivery", "delivered"):
        raise HTTPException(400, "Invalid status")
    fid = None
    if file is not None and file.filename:
        fid = await save_file(load["company_id"], file, "pod", load["id"], load.get("carrier_mc_norm"))
        await db.loads.update_one({"id": load["id"]}, {"$push": {"documents": {"id": fid, "doc_type": "pod" if status == "delivered" else "photo", "filename": file.filename, "uploaded_by": load.get("driver_name") or "Driver", "at": iso(), "source": "driver"}}})
    gps = {"lat": lat, "lng": lng} if lat is not None else None
    return await apply_status(load, status, load.get("driver_name") or "Driver", "driver (confirmed)", note, None, fid, gps)


# ---------- Reviews ----------
class ReviewIn(BaseModel):
    score: int
    on_time_pickup: bool
    on_time_delivery: bool
    communication: int
    tracking: int
    professionalism: int
    load_completion: bool
    personal_note: Optional[str] = None
    global_review: Optional[str] = None


@router.post("/loads/{lid}/review")
async def review(lid: str, body: ReviewIn, ctx: Ctx = Depends(loads_ctx)):
    load = await _load(ctx, lid)
    if load["status"] not in ("delivered", "completed"):
        raise HTTPException(409, "Reviews can be submitted after delivery")
    if await db.carrier_reviews.find_one({"load_id": lid}, {"_id": 1}):
        raise HTTPException(409, "This load has already been reviewed")
    if not 0 <= body.score <= 100 or any(not 1 <= v <= 5 for v in (body.communication, body.tracking, body.professionalism)):
        raise HTTPException(422, "Score must be 0-100 and ratings 1-5")
    r = {"id": nid("rvw_"), "company_id": ctx.cid, "company_name": ctx.company["legal_name"], "load_id": lid, "load_number": load["load_number"],
         "mc_norm": load.get("carrier_mc_norm"), "carrier_name": load.get("carrier_name"), **body.model_dump(exclude={"personal_note"}),
         "reviewer_display": f"{(ctx.user.get('name') or 'User').split(' ')[0]} at {ctx.company['legal_name']}", "reviewer_id": ctx.uid,
         "published": bool(body.global_review is not None), "verified": True, "response": None, "history": [], "created_at": iso()}
    await db.carrier_reviews.insert_one(r.copy())
    if body.personal_note:
        await db.carrier_notes.insert_one({"id": nid("note_"), "company_id": ctx.cid, "mc_norm": load.get("carrier_mc_norm") or load.get("carrier_id"), "carrier_id": load.get("carrier_id"),
                                           "text": body.personal_note, "load_number": load["load_number"], "created_by": ctx.uid, "created_by_name": ctx.user.get("name"), "created_at": iso(), "history": []})
    co = await db.companies.find_one({"type": "carrier", "mc_norm": load.get("carrier_mc_norm")}, {"_id": 0, "id": 1}) if load.get("carrier_mc_norm") else None
    if co:
        await notify(co["id"], "New review received", f"{ctx.company['legal_name']} reviewed load {load['load_number']}.", "reviews", "/carrier/intel")
    await audit(ctx, "review.created", "review", r["id"])
    return r
