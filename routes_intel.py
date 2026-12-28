from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional, List
from core import db, get_ctx, Ctx, require_company, now, iso, nid, audit, notify, rx, norm_mc
from routes_loads import carrier_risk

router = APIRouter(prefix="/api/intel")
CATEGORIES = {"double_broker": "Double Broker", "on_time_cancellation": "On-time Cancellation", "load_hijacking": "Load Hijacking", "non_updates": "Non-Updates",
              "fraudulent_documents": "Fraudulent Documents", "cargo_damage": "Cargo Damage / Claim"}


def intel_ctx(ctx: Ctx = Depends(get_ctx)):
    return require_company(ctx, types=["brokerage"])


async def profile(mc):
    reviews = await db.carrier_reviews.find({"mc_norm": mc, "published": True}, {"_id": 0, "reviewer_id": 0}).sort("created_at", -1).to_list(500)
    done = await db.loads.find({"carrier_mc_norm": mc, "status": {"$in": ["delivered", "completed"]}}, {"_id": 0, "pickup": 1, "delivery": 1, "tracking": 1, "created_at": 1, "status": 1}).to_list(5000)
    cancelled = await db.loads.count_documents({"carrier_mc_norm": mc, "status": "cancelled"})
    risk = await carrier_risk(mc)
    n = len(reviews) + len(done)
    out = {"mc_norm": mc, "reviews_count": len(reviews), "completed_loads": len(done), "reviews": reviews[:20], "risk": risk}
    tracked = [d for d in done if d.get("tracking")]
    out["metrics"] = {
        "on_time_pickup": round(100 * sum(r["on_time_pickup"] for r in reviews) / len(reviews)) if reviews else None,
        "on_time_delivery": round(100 * sum(r["on_time_delivery"] for r in reviews) / len(reviews)) if reviews else None,
        "communication": round(sum(r["communication"] for r in reviews) / len(reviews), 1) if reviews else None,
        "tracking_compliance": round(100 * sum(1 for d in tracked if d["tracking"]["status"] in ("accepted", "active", "stopped")) / len(tracked)) if tracked else None,
        "load_completion": round(100 * sum(r["load_completion"] for r in reviews) / len(reviews)) if reviews else None,
        "cancellations": cancelled, "confirmed_reports": len(risk["reports"])}
    if n < 3:
        out.update({"score": None, "score_label": "Insufficient Data", "confidence": "none"})
    else:
        m = out["metrics"]
        parts = [(sum(r["score"] for r in reviews) / len(reviews) if reviews else 75, 0.45), (((m["on_time_pickup"] or 75) + (m["on_time_delivery"] or 75)) / 2, 0.2),
                 (m["tracking_compliance"] if m["tracking_compliance"] is not None else 75, 0.1), (m["load_completion"] or 90, 0.1),
                 (60 if risk["not_approved"] else 100, 0.1), (((m["communication"] or 3.75) / 5) * 100, 0.05)]
        raw = sum(v * w for v, w in parts)
        score = (n * raw + 5 * 75) / (n + 5) - min(15 * len(risk["reports"]), 45) - min(3 * cancelled, 15)
        out.update({"score": max(0, min(100, round(score))), "score_label": None, "confidence": "high" if n >= 20 else "medium" if n >= 8 else "low"})
    dates = [r["created_at"] for r in reviews] + [d["created_at"] for d in done]
    out["data_freshness"] = max(dates) if dates else None
    lanes = {}
    for d in done:
        k = f"{(d.get('pickup') or {}).get('state') or '?'} → {(d.get('delivery') or {}).get('state') or '?'}"
        lanes[k] = lanes.get(k, 0) + 1
    out["lanes"] = sorted([{"lane": k, "loads": v} for k, v in lanes.items()], key=lambda x: -x["loads"])[:10]
    today = iso()[:10]
    av = await db.carrier_availability.find({"mc_norm": mc, "deleted": False, "available_to": {"$gte": today}}, {"_id": 0}).sort("available_from", 1).to_list(20)
    out["availability"] = av
    if any(a["status"] == "unavailable" and a["available_from"] <= today for a in av):
        badge = "UNAVAILABLE"
    elif any(a["status"] == "confirmed" and a["available_from"] <= today for a in av):
        badge = "CONFIRMED AVAILABLE"
    elif any(a["status"] in ("tentative", "confirmed") for a in av):
        badge = "PENDING CONFIRMATION"
    elif lanes:
        badge = "HISTORICAL LANE EXPERIENCE"
    else:
        badge = "INSUFFICIENT DATA"
    out["availability_badge"] = badge
    return out


@router.get("/search")
async def search(q: Optional[str] = None, equipment: Optional[str] = None, origin: Optional[str] = None, destination: Optional[str] = None, ctx: Ctx = Depends(intel_ctx)):
    cands = {}
    cf = {"type": "carrier", "status": "approved", "mc_norm": {"$ne": ""}}
    if q:
        cf["$or"] = [{"legal_name": rx(q)}, {"dba": rx(q)}, {"mc": rx(q)}, {"dot": rx(q)}, {"phone": rx(q)}, {"email": rx(q)}]
    if origin:
        cf.setdefault("$and", []).append({"$or": [{"state": rx(origin)}, {"city": rx(origin)}]})
    for c in await db.companies.find(cf, {"_id": 0}).to_list(50):
        cands[c["mc_norm"]] = {"mc_norm": c["mc_norm"], "legal_name": c["legal_name"], "mc": c.get("mc"), "dot": c.get("dot"), "city": c.get("city"), "state": c.get("state"),
                               "phone": c.get("phone"), "email": c.get("email"), "on_platform": True}
    pf = {"mc_norm": {"$nin": ["", None]}}
    if q:
        pf["$or"] = [{"legal_name": rx(q)}, {"mc": rx(q)}, {"dot": rx(q)}]
    if origin:
        pf.setdefault("$and", []).append({"$or": [{"state": rx(origin)}, {"city": rx(origin)}]})
    if equipment:
        pf["equipment_types"] = rx(equipment)
    for c in await db.crm_carriers.find(pf, {"_id": 0, "mc_norm": 1, "legal_name": 1, "mc": 1, "dot": 1, "city": 1, "state": 1}).to_list(200):
        cands.setdefault(c["mc_norm"], {**c, "on_platform": False})
    if q:
        of = {"mc_norm": {"$nin": ["", None]}, "$or": [{"data.legal_name": rx(q)}, {"data.mc": rx(q)}, {"data.dot": rx(q)}]}
        for a in await db.onboarding.find(of, {"_id": 0, "mc_norm": 1, "data": 1}).to_list(100):
            d = a["data"]
            cands.setdefault(a["mc_norm"], {"mc_norm": a["mc_norm"], "legal_name": d.get("legal_name"), "mc": d.get("mc"), "dot": d.get("dot"), "city": d.get("city"), "state": d.get("state"), "on_platform": False})
    if destination or (origin and len(cands) < 10):
        lf = {}
        if origin:
            lf["$or"] = [{"pickup.state": rx(origin)}, {"pickup.city": rx(origin)}]
        if destination:
            lf.setdefault("$and", []).append({"$or": [{"delivery.state": rx(destination)}, {"delivery.city": rx(destination)}]})
        lf["carrier_mc_norm"] = {"$nin": [None, ""]}
        for ld in await db.loads.find(lf, {"_id": 0, "carrier_mc_norm": 1, "carrier_name": 1, "carrier_mc": 1, "carrier_dot": 1}).to_list(300):
            cands.setdefault(ld["carrier_mc_norm"], {"mc_norm": ld["carrier_mc_norm"], "legal_name": ld["carrier_name"], "mc": ld["carrier_mc"], "dot": ld["carrier_dot"], "on_platform": False})
    out = []
    for c in list(cands.values())[:40]:
        p = await profile(c["mc_norm"])
        out.append({**c, "score": p["score"], "score_label": p["score_label"], "confidence": p["confidence"], "reviews_count": p["reviews_count"],
                    "completed_loads": p["completed_loads"], "availability_badge": p["availability_badge"], "data_freshness": p["data_freshness"],
                    "not_approved": [f"Not approved by {d['company_name']} — {d['reason']}" for d in p["risk"]["not_approved"]],
                    "reports_count": len(p["risk"]["reports"])})
    await audit(ctx, "intel.search", "intel", None, None, q or origin or destination)
    return out


@router.get("/carrier/{mc}")
async def carrier(mc: str, ctx: Ctx = Depends(intel_ctx)):
    m = norm_mc(mc)
    p = await profile(m)
    co = await db.companies.find_one({"type": "carrier", "mc_norm": m}, {"_id": 0, "legal_name": 1, "mc": 1, "dot": 1, "city": 1, "state": 1, "phone": 1, "email": 1, "status": 1})
    crm = await db.crm_carriers.find_one({"mc_norm": m, "company_id": ctx.cid}, {"_id": 0})
    p["company"] = co or (crm and {k: crm.get(k) for k in ("legal_name", "mc", "dot", "city", "state")}) or {"mc": m}
    p["my_record"] = crm
    p["my_notes"] = await db.carrier_notes.find({"company_id": ctx.cid, "mc_norm": m, "deleted": {"$ne": True}}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return p


class ReportIn(BaseModel):
    load_id: str
    category: str
    description: str
    incident_date: str
    evidence: List[str] = []


@router.post("/reports")
async def submit_report(body: ReportIn, ctx: Ctx = Depends(intel_ctx)):
    if not ctx.is_admin and "reports_submit" not in (ctx.user.get("permissions") or []):
        raise HTTPException(403, "Only the Brokerage Admin can submit formal carrier reports")
    if body.category not in CATEGORIES:
        raise HTTPException(422, "Invalid category")
    if len(body.description.strip()) < 30:
        raise HTTPException(422, "Please describe the incident in at least 30 characters")
    load = await db.loads.find_one({"id": body.load_id, "company_id": ctx.cid}, {"_id": 0})
    if not load or not load.get("carrier_mc_norm"):
        raise HTTPException(404, "Associated load with an assigned carrier is required")
    for fid in body.evidence:
        if not await db.files.find_one({"id": fid, "company_id": ctx.cid}, {"_id": 1}):
            raise HTTPException(404, "Evidence file not found")
    carrier_co = await db.companies.find_one({"type": "carrier", "mc_norm": load["carrier_mc_norm"]}, {"_id": 0, "id": 1})
    r = {"id": nid("rpt_"), "company_id": ctx.cid, "company_name": ctx.company["legal_name"], "load_id": load["id"], "load_number": load["load_number"],
         "mc_norm": load["carrier_mc_norm"], "carrier_name": load.get("carrier_name"), "category": body.category, "category_label": CATEGORIES[body.category],
         "description": body.description[:5000], "incident_date": body.incident_date, "evidence": body.evidence, "status": "pending_review", "verification": "unverified",
         "notified_at": iso() if carrier_co else None, "respond_by": iso(now() + timedelta(hours=48)) if carrier_co else None,
         "carrier_response": None, "dispute_status": None, "history": [{"at": iso(), "by": ctx.actor, "status": "pending_review"}], "created_at": iso(), "created_by": ctx.uid}
    await db.carrier_reports.insert_one(r.copy())
    if carrier_co:
        await notify(carrier_co["id"], "A brokerage filed a report about your company", f"{CATEGORIES[body.category]} report on load {load['load_number']}. You have 48 hours to respond.", "reports", "/carrier/reputation")
    await notify("platform", "New carrier report for review", f"{ctx.company['legal_name']} reported {load.get('carrier_name')} ({CATEGORIES[body.category]}).", "reports", "/super/risk")
    await audit(ctx, "carrier_report.submitted", "carrier_report", r["id"])
    r.pop("_id", None)
    return r


@router.get("/reports")
async def my_reports(ctx: Ctx = Depends(intel_ctx)):
    return await db.carrier_reports.find({"company_id": ctx.cid}, {"_id": 0}).sort("created_at", -1).to_list(500)


@router.get("/categories")
async def categories():
    return CATEGORIES
