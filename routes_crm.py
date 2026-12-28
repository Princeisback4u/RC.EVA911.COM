from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from core import db, get_ctx, Ctx, require_company, iso, nid, audit, diff, rx, norm_mc

router = APIRouter(prefix="/api/crm")

ENT = {
    "customers": {"coll": "crm_customers", "req": ["name"], "search": ["name", "email", "phone", "city", "billing_contact"],
                  "fields": ["name", "billing_contact", "phone", "email", "address", "country", "state", "city", "zip", "payment_terms", "credit_limit", "pay_days", "tax_id", "notes"]},
    "carriers": {"coll": "crm_carriers", "req": ["legal_name"], "search": ["legal_name", "dba", "mc", "dot", "phone", "email", "contact_name"],
                 "fields": ["legal_name", "dba", "mc", "dot", "contact_name", "phone", "email", "address", "country", "state", "city", "zip", "insurance_provider",
                            "insurance_policy", "insurance_expiry", "authority_status", "w9_on_file", "factoring_company", "factoring_email", "equipment_types",
                            "payment_terms", "notes", "trucks", "agreement_expiry", "authority_expiry"]},
    "facilities": {"coll": "crm_facilities", "req": ["name", "kind"], "search": ["name", "city", "state", "zip", "address", "contact"],
                   "fields": ["name", "kind", "customer_id", "contact", "phone", "email", "country", "state", "city", "zip", "address", "lat", "lng",
                              "appointment_info", "hours", "requirements", "instructions"]},
    "drivers": {"coll": "crm_drivers", "req": ["name", "carrier_id"], "search": ["name", "phone", "email", "license_number"],
                "fields": ["name", "carrier_id", "phone", "email", "license_number", "truck", "trailer", "notes"]},
}


def crm_ctx(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["brokerage"])
    if not (ctx.has("crm") or ctx.has("loads") or ctx.has("onboarding")):
        raise HTTPException(403, "You do not have CRM access")
    return ctx


def _spec(entity):
    if entity not in ENT:
        raise HTTPException(404, "Unknown record type")
    return ENT[entity]


@router.get("/{entity}")
async def list_entities(entity: str, q: Optional[str] = None, carrier_id: Optional[str] = None, kind: Optional[str] = None, ctx: Ctx = Depends(crm_ctx)):
    s = _spec(entity)
    f = {"company_id": ctx.cid, "archived": {"$ne": True}}
    if q:
        f["$or"] = [{k: rx(q)} for k in s["search"]]
    if carrier_id:
        f["carrier_id"] = carrier_id
    if kind:
        f["kind"] = {"$in": [kind, "both"]}
    return await db[s["coll"]].find(f, {"_id": 0}).sort("created_at", -1).to_list(500)


def _validate(s, data):
    missing = [k for k in s["req"] if not str(data.get(k) or "").strip()]
    if missing:
        raise HTTPException(422, f"Required fields missing: {', '.join(missing)}")


@router.post("/{entity}")
async def create_entity(entity: str, body: dict, ctx: Ctx = Depends(crm_ctx)):
    s = _spec(entity)
    data = {k: body.get(k) for k in s["fields"] if k in body}
    _validate(s, data)
    if entity == "carriers":
        data["mc_norm"], data["dot_norm"] = norm_mc(data.get("mc")), norm_mc(data.get("dot"))
        dup = None
        if data["mc_norm"]:
            dup = await db.crm_carriers.find_one({"company_id": ctx.cid, "mc_norm": data["mc_norm"], "archived": {"$ne": True}}, {"_id": 0})
        if dup:
            raise HTTPException(409, f"Carrier with MC {data['mc']} already exists: {dup['legal_name']}")
    if entity == "drivers" and not await db.crm_carriers.find_one({"id": data["carrier_id"], "company_id": ctx.cid}, {"_id": 1}):
        raise HTTPException(404, "Carrier not found")
    doc = {**data, "id": nid(entity[:3] + "_"), "company_id": ctx.cid, "created_at": iso(), "created_by": ctx.uid, "created_by_name": ctx.user.get("name")}
    if entity == "customers":
        doc.update(owner_user_id=ctx.uid, owner_user_name=ctx.user.get("name"), owner_history=[{"user_id": ctx.uid, "user_name": ctx.user.get("name"), "from": iso(), "to": None}])
    await db[s["coll"]].insert_one(doc.copy())
    await audit(ctx, f"{entity}.created", entity, doc["id"], {k: {"old": None, "new": v} for k, v in data.items()})
    return doc


@router.put("/{entity}/{eid}")
async def update_entity(entity: str, eid: str, body: dict, ctx: Ctx = Depends(crm_ctx)):
    s = _spec(entity)
    old = await db[s["coll"]].find_one({"id": eid, "company_id": ctx.cid}, {"_id": 0})
    if not old:
        raise HTTPException(404, "Record not found")
    data = {k: body.get(k) for k in s["fields"] if k in body}
    _validate(s, {**old, **data})
    if entity == "carriers":
        data["mc_norm"], data["dot_norm"] = norm_mc(data.get("mc", old.get("mc"))), norm_mc(data.get("dot", old.get("dot")))
    ch = diff(old, data)
    await db[s["coll"]].update_one({"id": eid}, {"$set": {**data, "updated_at": iso()}})
    await audit(ctx, f"{entity}.updated", entity, eid, ch)
    if ch and not ctx.is_admin and not ctx.imp and entity in ("customers", "facilities", "carriers"):
        label = old.get("name") or old.get("legal_name")
        summary = "; ".join(f"{k}: '{c['old'] or ''}' -> '{c['new'] or ''}'" for k, c in list(ch.items())[:6])[:600]
        async for a in db.users.find({"company_id": ctx.cid, "is_admin": True, "status": "active"}, {"_id": 0, "user_id": 1}):
            await notify(ctx.cid, f"{entity[:-1].title()} edited by {ctx.actor}", f"{label}: {summary}", "crm_edit", f"/app/crm?tab={entity}", user_id=a["user_id"])
    return {**old, **data}


@router.delete("/{entity}/{eid}")
async def archive_entity(entity: str, eid: str, ctx: Ctx = Depends(crm_ctx)):
    s = _spec(entity)
    res = await db[s["coll"]].update_one({"id": eid, "company_id": ctx.cid}, {"$set": {"archived": True, "archived_at": iso()}})
    if not res.matched_count:
        raise HTTPException(404, "Record not found")
    await audit(ctx, f"{entity}.archived", entity, eid)
    return {"ok": True}


@router.get("/{entity}/{eid}/detail")
async def detail(entity: str, eid: str, ctx: Ctx = Depends(crm_ctx)):
    s = _spec(entity)
    rec = await db[s["coll"]].find_one({"id": eid, "company_id": ctx.cid}, {"_id": 0})
    if not rec:
        raise HTTPException(404, "Record not found")
    out = {"record": rec, "history": await db.audit_logs.find({"company_id": ctx.cid, "entity_id": eid}, {"_id": 0}).sort("seq", -1).to_list(100)}
    key = {"customers": "customer_id", "carriers": "carrier_id", "drivers": "driver_id"}.get(entity)
    if key:
        out["loads"] = await db.loads.find({"company_id": ctx.cid, key: eid}, {"_id": 0, "load_number": 1, "id": 1, "status": 1, "pickup": 1, "delivery": 1, "customer_rate": 1, "carrier_rate": 1, "pickup_at": 1}).sort("created_at", -1).to_list(200)
    if entity == "customers":
        out["invoices"] = await db.invoices.find({"company_id": ctx.cid, "party_id": eid}, {"_id": 0}).to_list(200)
        out["facilities"] = await db.crm_facilities.find({"company_id": ctx.cid, "customer_id": eid}, {"_id": 0}).to_list(200)
    if entity == "carriers":
        out["drivers"] = await db.crm_drivers.find({"company_id": ctx.cid, "carrier_id": eid, "archived": {"$ne": True}}, {"_id": 0}).to_list(200)
        out["notes"] = await db.carrier_notes.find({"company_id": ctx.cid, "mc_norm": rec.get("mc_norm") or eid, "deleted": {"$ne": True}}, {"_id": 0}).sort("created_at", -1).to_list(200)
    if ctx.imp and entity in ("carriers", "customers"):
        from matching import record_note
        out["super_matches"] = await record_note(rec, ctx.cid, entity)
    return out


class NoteIn(BaseModel):
    text: str


@router.post("/carriers/{eid}/notes")
async def add_note(eid: str, body: NoteIn, ctx: Ctx = Depends(crm_ctx)):
    c = await db.crm_carriers.find_one({"id": eid, "company_id": ctx.cid}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Carrier not found")
    n = {"id": nid("note_"), "company_id": ctx.cid, "mc_norm": c.get("mc_norm") or eid, "carrier_id": eid, "text": body.text[:5000],
         "created_by": ctx.uid, "created_by_name": ctx.user.get("name"), "created_at": iso(), "history": []}
    await db.carrier_notes.insert_one(n.copy())
    return n


@router.put("/notes/{note_id}/edit")
async def edit_note(note_id: str, body: NoteIn, ctx: Ctx = Depends(crm_ctx)):
    n = await db.carrier_notes.find_one({"id": note_id, "company_id": ctx.cid}, {"_id": 0})
    if not n:
        raise HTTPException(404, "Note not found")
    if n["created_by"] != ctx.uid and not ctx.is_admin:
        raise HTTPException(403, "Only the author or the company administrator can edit this note")
    await db.carrier_notes.update_one({"id": note_id}, {"$set": {"text": body.text[:5000], "updated_at": iso()},
                                                       "$push": {"history": {"text": n["text"], "edited_by": ctx.user.get("name"), "at": iso()}}})
    return {"ok": True}


@router.post("/notes/{note_id}/remove")
async def del_note(note_id: str, ctx: Ctx = Depends(crm_ctx)):
    require_company(ctx, admin=True)
    await db.carrier_notes.update_one({"id": note_id, "company_id": ctx.cid}, {"$set": {"deleted": True, "deleted_by": ctx.uid, "deleted_at": iso()}})
    return {"ok": True}
