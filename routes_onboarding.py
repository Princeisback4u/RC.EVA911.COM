import uuid
import io
import csv
import re
from datetime import timedelta
from fastapi.responses import Response
from fastapi import Request, APIRouter, Depends, HTTPException, UploadFile, File, Form
from pydantic import BaseModel
from typing import Optional
from core import db, get_ctx, Ctx, require_company, now, iso, nid, audit, notify, diff, norm_mc, parse_dt
import asyncio
import doc_ai
from storage import put_object, get_object, ext_of, MAX_BYTES, APP_NAME

router = APIRouter(prefix="/api")

BASE_FIELDS = [("legal_name", "Legal company name"), ("mc", "MC number"), ("dot", "DOT number"), ("address", "Company address"), ("country", "Country"),
               ("state", "State / Province"), ("city", "City"), ("zip", "ZIP / Postal code"), ("contact_name", "Contact name"), ("phone", "Phone"),
               ("email", "Email"), ("business_type", "Business type"), ("authority_status", "Authority status"), ("equipment_types", "Equipment types"),
               ("service_areas", "Service areas")]
OPTIONAL_FIELDS = ["dba", "operating_details", "factoring_company", "factoring_email", "payment_method", "remit_address", "fleet_size", "insurance_provider", "insurance_policy", "insurance_expiry"]
DOC_TYPES = {"w9": "W-9", "coi": "Certificate of Insurance", "authority": "Operating Authority", "registration": "Business Registration",
             "factoring_noa": "Factoring Notice of Assignment", "agreement": "Carrier Agreement / Contract", "other": "Other Document"}
FAIL_REASONS = {"insurance_expired": "Insurance document expired", "missing_w9": "Missing W-9", "mc_verification_failed": "MC verification failed",
                "incorrect_details": "Incorrect company details", "documents_missing": "Required documents missing", "authority_issue": "Authority verification issue",
                "other": "Did not meet onboarding requirements"}


def requirements(company):
    req = company.get("onboarding_requirements") or {}
    fields = BASE_FIELDS + [(f["key"], f["label"]) for f in req.get("extra_fields", [])]
    return fields, req.get("required_docs") or ["w9", "coi", "authority"]


def evaluate(app, company):
    fields, docs = requirements(company)
    data = app.get("data") or {}
    missing_fields = [{"key": k, "label": lbl} for k, lbl in fields if not str(data.get(k) or "").strip()]
    active_docs = [d for d in app.get("documents", []) if not d.get("replaced")]
    have = {d["doc_type"] for d in active_docs}
    missing_docs = [{"key": d, "label": DOC_TYPES.get(d, d)} for d in docs if d not in have]
    today = iso()[:10]
    expired = [d for d in active_docs if d.get("expiry_date") and d["expiry_date"] < today]
    total = len(fields) + len(docs)
    pct = round(100 * (total - len(missing_fields) - len(missing_docs)) / total) if total else 100
    checks = []
    if data.get("mc") and not norm_mc(data["mc"]):
        checks.append("MC number must contain digits")
    if data.get("insurance_expiry") and data["insurance_expiry"] < today:
        checks.append("Insurance expiry date is in the past")
    mm = [{**m, "doc_type": d["doc_type"], "doc_id": d["id"]} for d in active_docs for m in d.get("mismatches") or []]
    return {"mismatches": mm, "ocr_pending": sum(1 for d in active_docs if d.get("ocr_status") == "processing"), "missing_fields": missing_fields, "missing_docs": missing_docs, "expired_docs": [{"id": d["id"], "doc_type": d["doc_type"], "expiry_date": d["expiry_date"]} for d in expired],
            "completion": pct, "checks": checks, "fields": [{"key": k, "label": lbl} for k, lbl in fields], "required_docs": [{"key": d, "label": DOC_TYPES.get(d, d)} for d in docs]}


def onb_ctx(ctx: Ctx = Depends(get_ctx)):
    return require_company(ctx, "onboarding", types=["brokerage"])


class LinkIn(BaseModel):
    carrier_email: str
    carrier_name: Optional[str] = None
    mc: Optional[str] = None
    channel: str = "copy_link"


@router.post("/onboarding/links")
async def create_link(body: LinkIn, ctx: Ctx = Depends(onb_ctx)):
    app = {"id": nid("onb_"), "token": uuid.uuid4().hex + uuid.uuid4().hex[:8], "company_id": ctx.cid, "company_name": ctx.company["legal_name"],
           "carrier_email": body.carrier_email.lower().strip(), "status": "sent", "data": {"legal_name": body.carrier_name or "", "mc": body.mc or "", "email": body.carrier_email},
           "documents": [], "versions": [], "reviews": [], "created_at": iso(), "created_by": ctx.uid, "created_by_name": ctx.user.get("name"),
           "token_expires_at": iso(now() + timedelta(days=30)), "channel": body.channel, "mc_norm": norm_mc(body.mc)}
    await db.onboarding.insert_one(app.copy())
    await audit(ctx, "onboarding.link_created", "onboarding", app["id"], {"carrier_email": {"old": None, "new": app["carrier_email"]}})
    carrier_user = await db.users.find_one({"email": app["carrier_email"]}, {"_id": 0})
    if carrier_user and carrier_user.get("company_id"):
        await notify(carrier_user["company_id"], "New broker setup request", f"{ctx.company['legal_name']} invited you to complete carrier setup.", "onboarding", f"/carrier-setup/{app['token']}")
    app.pop("_id", None)
    return app


@router.get("/onboarding")
async def list_apps(status: Optional[str] = None, ctx: Ctx = Depends(onb_ctx)):
    f = {"company_id": ctx.cid}
    if status:
        f["status"] = status
    rows = await db.onboarding.find(f, {"_id": 0, "versions": 0}).sort("created_at", -1).to_list(1000)
    for r in rows:
        r["evaluation"] = evaluate(r, ctx.company)
    return rows


@router.get("/onboarding/{aid}")
async def get_app(aid: str, ctx: Ctx = Depends(onb_ctx)):
    a = await db.onboarding.find_one({"id": aid, "company_id": ctx.cid}, {"_id": 0})
    if not a:
        raise HTTPException(404, "Application not found")
    a["evaluation"] = evaluate(a, ctx.company)
    a["doc_types"] = DOC_TYPES
    a["fail_reasons"] = FAIL_REASONS
    return a


@router.put("/onboarding/{aid}")
async def broker_edit(aid: str, body: dict, ctx: Ctx = Depends(onb_ctx)):
    a = await db.onboarding.find_one({"id": aid, "company_id": ctx.cid}, {"_id": 0})
    if not a:
        raise HTTPException(404, "Application not found")
    fields, _ = requirements(ctx.company)
    allowed = {k for k, _ in fields} | set(OPTIONAL_FIELDS)
    upd = {k: v for k, v in (body.get("data") or {}).items() if k in allowed}
    ch = diff(a["data"], upd)
    data = {**a["data"], **upd}
    await db.onboarding.update_one({"id": aid}, {"$set": {"data": data, "mc_norm": norm_mc(data.get("mc")), "updated_at": iso()},
                                                 "$push": {"edits": {"by": ctx.user.get("name"), "at": iso(), "changes": ch, "reason": body.get("reason")}}})
    await audit(ctx, "onboarding.broker_edit", "onboarding", aid, ch, body.get("reason"))
    await doc_ai.recompare(aid)
    return {"ok": True}


@router.post("/onboarding/{aid}/documents/{fid}/reextract")
async def reextract(aid: str, fid: str, ctx: Ctx = Depends(onb_ctx)):
    a = await db.onboarding.find_one({"id": aid, "company_id": ctx.cid}, {"_id": 0})
    d = next((x for x in (a or {}).get("documents", []) if x["id"] == fid), None)
    f = await db.files.find_one({"id": fid, "company_id": ctx.cid}, {"_id": 0})
    if not d or not f:
        raise HTTPException(404, "Document not found")
    data, _ = await get_object(f["storage_path"])
    await doc_ai.process_document(aid, fid, data, ext_of(f["original_filename"]), d["doc_type"])
    return {"ok": True}


@router.get("/compliance/expirations")
async def expirations(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["brokerage"])
    return await doc_ai.brokerage_items(ctx.cid)


@router.get("/compliance/report")
async def compliance_report(days: int = 30, ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["brokerage"])
    items = await doc_ai.brokerage_items(ctx.cid, max(0, min(days, 365)))
    s = io.StringIO()
    w = csv.writer(s)
    w.writerow(["Urgency rank", "Status", "Days left", "Carrier", "MC", "Item", "Expiry date", "Source"])
    for i, it in enumerate(items, 1):
        w.writerow([i, it["severity"].upper(), it["days_left"]] + [("'" + v if v[:1] in "=+-@\t\r" and v else v) for v in (str(it["carrier_name"] or ""), str(it["mc"] or ""), it["item"], it["expiry"], it["source"])])
    await audit(ctx, "compliance_report_exported", "compliance", changes={"days": days, "rows": len(items)})
    return Response(s.getvalue(), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=compliance_report_{iso()[:10]}.csv"})


CRM_LABELS = {"insurance_expiry": ("Certificate of Insurance", "coi"), "agreement_expiry": ("Carrier agreement / contract", "agreement"), "authority_expiry": ("Operating authority", "authority")}


@router.get("/carrier/compliance")
async def carrier_compliance(ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["carrier"])
    mc = ctx.company.get("mc_norm")
    out = {}
    if not mc:
        return []

    def add(company_id, brokerage, doc_type, item, expiry, kind, ref):
        try:
            sev = doc_ai._sev(expiry)
        except ValueError:
            return
        key = (company_id, doc_type)
        if sev and sev[0] and (key not in out or sev[1] < out[key]["days_left"]):
            out[key] = {"brokerage": brokerage, "item": item, "doc_type": doc_type, "expiry": expiry[:10], "days_left": sev[1], "severity": sev[0], "kind": kind, "ref_id": ref}

    async for a in db.onboarding.find({"mc_norm": mc, "status": {"$ne": "failed"}}, {"_id": 0, "id": 1, "company_id": 1, "company_name": 1, "documents": 1}):
        for d in a["documents"]:
            if not d.get("replaced") and d.get("expiry_date"):
                add(a["company_id"], a["company_name"], d["doc_type"], DOC_TYPES.get(d["doc_type"], d["doc_type"]), d["expiry_date"], "onboarding", a["id"])
    names = {}
    async for c in db.crm_carriers.find({"mc_norm": mc, "archived": {"$ne": True}}, {"_id": 0}):
        if c["company_id"] not in names:
            co = await db.companies.find_one({"id": c["company_id"]}, {"_id": 0, "legal_name": 1})
            names[c["company_id"]] = co["legal_name"] if co else "Brokerage"
        for f, (lbl, dt) in CRM_LABELS.items():
            if c.get(f):
                add(c["company_id"], names[c["company_id"]], dt, lbl, c[f], "crm", c["id"])
    return sorted(out.values(), key=lambda x: x["days_left"])


@router.post("/carrier/compliance/replace")
async def carrier_replace(kind: str = Form(...), ref_id: str = Form(...), doc_type: str = Form(...), expiry_date: str = Form(...), file: UploadFile = File(...), ctx: Ctx = Depends(get_ctx)):
    require_company(ctx, types=["carrier"])
    mc = ctx.company.get("mc_norm")
    if not mc or doc_type not in DOC_TYPES:
        raise HTTPException(422, "Unknown document type")
    _check_expiry(expiry_date)
    if kind == "onboarding":
        a = await db.onboarding.find_one({"id": ref_id, "mc_norm": mc}, {"_id": 0})
        crm = await db.crm_carriers.find_one({"company_id": a["company_id"], "mc_norm": mc, "archived": {"$ne": True}}, {"_id": 0}) if a else None
    else:
        crm = await db.crm_carriers.find_one({"id": ref_id, "mc_norm": mc, "archived": {"$ne": True}}, {"_id": 0})
        a = None
        if crm:
            q = {"id": crm["onboarding_id"]} if crm.get("onboarding_id") else {"company_id": crm["company_id"], "mc_norm": mc, "status": {"$ne": "failed"}}
            a = await db.onboarding.find_one(q, {"_id": 0}, sort=[("created_at", -1)])
    if not a and not crm:
        raise HTTPException(404, "Record not found")
    company_id = (a or crm)["company_id"]
    data = await file.read()
    if a:
        fid = await _store_doc(a, doc_type, expiry_date, data, file.filename, file.content_type)
    else:
        fid = await _save_file(company_id, "crm_carrier", crm["id"], data, file.filename, file.content_type)
    if crm:
        upd = {"updated_at": iso()}
        if doc_type in doc_ai.EXPIRY_FIELDS:
            upd[doc_ai.EXPIRY_FIELDS[doc_type]] = expiry_date
        await db.crm_carriers.update_one({"id": crm["id"]}, {"$set": upd, "$push": {"compliance_docs": {"file_id": fid, "doc_type": doc_type, "filename": file.filename, "expiry_date": expiry_date, "uploaded_at": iso(), "uploaded_by_carrier": ctx.cid}}})
    await audit(ctx, "compliance_document_replaced", "carrier_document", fid, changes={"doc_type": doc_type, "expiry_date": expiry_date}, company_id=company_id)
    label = DOC_TYPES[doc_type]
    await notify(company_id, f"Replacement {label} uploaded", f"{ctx.company['legal_name']} (MC {ctx.company.get('mc') or '—'}) uploaded a new {label} valid until {expiry_date}. Please review it.",
                 "compliance", f"/app/onboarding/{a['id']}" if a else f"/app/crm?carrier={crm['id']}")
    return {"ok": True, "file_id": fid}


class ReviewIn(BaseModel):
    decision: str
    reason: Optional[str] = None
    reason_code: Optional[str] = None
    publish: bool = True
    acknowledge_mismatches: bool = False


@router.post("/onboarding/{aid}/review")
async def review(aid: str, body: ReviewIn, ctx: Ctx = Depends(onb_ctx)):
    a = await db.onboarding.find_one({"id": aid, "company_id": ctx.cid}, {"_id": 0})
    if not a:
        raise HTTPException(404, "Application not found")
    status_map = {"approve": "approved", "fail": "failed", "corrections": "corrections_requested", "documents": "documents_requested"}
    if body.decision not in status_map:
        raise HTTPException(400, "Invalid decision")
    if body.decision != "approve" and not (body.reason or "").strip():
        raise HTTPException(422, "A review explanation is required")
    if body.decision == "fail" and body.reason_code not in FAIL_REASONS:
        raise HTTPException(422, "Select a failure reason category")
    ev = evaluate(a, ctx.company)
    if body.decision == "approve" and (ev["missing_fields"] or ev["missing_docs"] or ev["expired_docs"]):
        raise HTTPException(422, "Cannot approve: required fields or documents are missing or expired")
    if body.decision == "approve" and a["status"] not in ("submitted", "failed", "corrections_requested", "documents_requested"):
        raise HTTPException(409, "The carrier must submit the application before it can be approved")
    if body.decision == "approve" and ev["mismatches"] and not body.acknowledge_mismatches:
        raise HTTPException(409, "Document mismatches require human review. Confirm you have verified them to approve.")
    new_status = status_map[body.decision]
    rv = {"id": nid("rev_"), "decision": new_status, "reason": body.reason, "reason_code": body.reason_code, "reviewer": ctx.user.get("name"),
          "reviewer_id": ctx.uid, "at": iso(), "version": len(a.get("versions", []))}
    await db.onboarding.update_one({"id": aid}, {"$set": {"status": new_status, "reviewed_at": iso()}, "$push": {"reviews": rv}})
    d = a["data"]
    mc = norm_mc(d.get("mc"))
    if body.decision == "approve":
        await db.carrier_decisions.update_many({"company_id": ctx.cid, "mc_norm": mc, "active": True}, {"$set": {"active": False, "resolved_at": iso()}})
        await db.carrier_decisions.insert_one({"id": nid("dec_"), "company_id": ctx.cid, "company_name": ctx.company["legal_name"], "mc_norm": mc,
                                               "decision": "approved", "reason": None, "active": True, "published": True, "at": iso()})
        existing = await db.crm_carriers.find_one({"company_id": ctx.cid, "mc_norm": mc, "archived": {"$ne": True}}, {"_id": 0}) if mc else None
        rec = {k: d.get(k) for k in ["legal_name", "dba", "mc", "dot", "contact_name", "phone", "email", "address", "country", "state", "city", "zip",
                                     "factoring_company", "factoring_email", "insurance_provider", "insurance_policy", "insurance_expiry", "authority_status", "equipment_types"]}
        rec.update({"mc_norm": mc, "dot_norm": norm_mc(d.get("dot")), "onboarding_id": aid, "setup_status": "approved", "w9_on_file": True})
        if existing:
            await db.crm_carriers.update_one({"id": existing["id"]}, {"$set": rec})
        else:
            await db.crm_carriers.insert_one({**rec, "id": nid("car_"), "company_id": ctx.cid, "created_at": iso(), "created_by": ctx.uid, "created_by_name": ctx.user.get("name")})
    elif body.decision == "fail":
        await db.carrier_decisions.update_many({"company_id": ctx.cid, "mc_norm": mc, "active": True}, {"$set": {"active": False}})
        await db.carrier_decisions.insert_one({"id": nid("dec_"), "company_id": ctx.cid, "company_name": ctx.company["legal_name"], "mc_norm": mc,
                                               "decision": "not_approved", "reason": FAIL_REASONS[body.reason_code], "reason_code": body.reason_code,
                                               "active": True, "published": body.publish, "at": iso(), "onboarding_id": aid})
    await audit(ctx, f"onboarding.{new_status}", "onboarding", aid, {"status": {"old": a["status"], "new": new_status}}, body.reason)
    carrier_co = await db.companies.find_one({"type": "carrier", "mc_norm": mc}, {"_id": 0, "id": 1}) if mc else None
    if carrier_co:
        await notify(carrier_co["id"], "Broker setup reviewed", f"{ctx.company['legal_name']}: {new_status.replace('_', ' ')}. {body.reason or ''}", "onboarding", f"/carrier-setup/{a['token']}")
    return {"status": new_status}


@router.post("/onboarding/{aid}/resend")
async def resend(aid: str, ctx: Ctx = Depends(onb_ctx)):
    res = await db.onboarding.update_one({"id": aid, "company_id": ctx.cid}, {"$set": {"token_expires_at": iso(now() + timedelta(days=30)), "resent_at": iso()}})
    if not res.matched_count:
        raise HTTPException(404, "Application not found")
    a = await db.onboarding.find_one({"id": aid}, {"_id": 0, "token": 1})
    await audit(ctx, "onboarding.link_resent", "onboarding", aid)
    return {"token": a["token"]}


# ---------- public carrier-facing ----------
async def _by_token(token):
    a = await db.onboarding.find_one({"token": token}, {"_id": 0})
    if not a:
        raise HTTPException(404, "This setup link is invalid")
    if parse_dt(a["token_expires_at"]) < now():
        raise HTTPException(410, "This setup link has expired. Please ask the brokerage to resend it.")
    company = await db.companies.find_one({"id": a["company_id"]}, {"_id": 0})
    return a, company


def _public_view(a, company):
    return {"id": a["id"], "status": a["status"], "data": a["data"], "documents": [{k: d.get(k) for k in ("id", "doc_type", "filename", "expiry_date", "uploaded_at", "replaced", "version", "ocr_status", "mismatches")} for d in a["documents"]],
            "reviews": [{"decision": r["decision"], "reason": r["reason"], "at": r["at"]} for r in a.get("reviews", [])],
            "brokerage": {"name": company["legal_name"], "logo": bool(company.get("logo_path")), "id": company["id"], "phone": company.get("phone"), "email": company.get("email")},
            "contract": {"title": company.get("setup_contract_title") or "Broker-Carrier Agreement", "text": company.get("setup_contract_text") or "",
                         "has_file": bool(company.get("setup_contract_path")), "filename": company.get("setup_contract_filename")} if (company.get("setup_contract_text") or company.get("setup_contract_path")) else None,
            "contract_acceptance": a.get("contract_acceptance"),
            "carrier_account_exists": bool(a.get("mc_norm") and a.get("_carrier_exists")),
            "evaluation": evaluate(a, company), "doc_types": DOC_TYPES, "optional_fields": OPTIONAL_FIELDS, "locked": a["status"] in ("submitted", "approved")}


@router.get("/public/setup/{token}")
async def public_get(token: str):
    a, company = await _by_token(token)
    if a["status"] == "sent":
        await db.onboarding.update_one({"id": a["id"]}, {"$set": {"status": "in_progress", "opened_at": iso()}})
        a["status"] = "in_progress"
    a["_carrier_exists"] = bool(a.get("mc_norm") and await db.companies.find_one({"type": "carrier", "mc_norm": a["mc_norm"]}, {"_id": 1}))
    return _public_view(a, company)


@router.put("/public/setup/{token}")
async def public_save(token: str, body: dict):
    a, company = await _by_token(token)
    if a["status"] in ("submitted", "approved"):
        raise HTTPException(409, "This application is under review and cannot be edited")
    fields, _ = requirements(company)
    allowed = {k for k, _ in fields} | set(OPTIONAL_FIELDS)
    data = {**a["data"], **{k: str(v)[:500] for k, v in (body.get("data") or {}).items() if k in allowed}}
    await db.onboarding.update_one({"id": a["id"]}, {"$set": {"data": data, "mc_norm": norm_mc(data.get("mc")), "updated_at": iso(), "status": "in_progress" if a["status"] == "sent" else a["status"]}})
    a["data"] = data
    await doc_ai.recompare(a["id"])
    a = await db.onboarding.find_one({"id": a["id"]}, {"_id": 0})
    return _public_view(a, company)


@router.post("/public/setup/{token}/documents")
async def public_upload(token: str, doc_type: str = Form(...), expiry_date: Optional[str] = Form(None), file: UploadFile = File(...)):
    a, company = await _by_token(token)
    if a["status"] in ("submitted", "approved"):
        raise HTTPException(409, "This application is under review")
    if doc_type not in DOC_TYPES:
        raise HTTPException(422, "Unknown document type")
    if expiry_date:
        _check_expiry(expiry_date)
    await _store_doc(a, doc_type, expiry_date, await file.read(), file.filename, file.content_type)
    return _public_view(a, company)


def _check_expiry(expiry_date):
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", expiry_date or ""):
        raise HTTPException(422, "Expiry date must be in YYYY-MM-DD format")
    if expiry_date < iso()[:10]:
        raise HTTPException(422, "This document has already expired. Please upload a current document.")


async def _save_file(company_id, context, context_id, data, filename, content_type):
    ext = ext_of(filename)
    if ext not in ("pdf", "jpg", "jpeg", "png", "webp", "heic", "doc", "docx") or len(data) > MAX_BYTES:
        raise HTTPException(422, "Upload a PDF, JPG, PNG, WEBP, HEIC or Word document under 15 MB")
    res = await put_object(f"{APP_NAME}/{context}/{context_id}/{uuid.uuid4()}.{ext}", data, content_type or "application/octet-stream")
    fid = nid("fil_")
    await db.files.insert_one({"id": fid, "company_id": company_id, "storage_path": res["path"], "original_filename": filename,
                               "content_type": content_type, "size": len(data), "context": context, "context_id": context_id, "is_deleted": False, "created_at": iso()})
    return fid


async def _store_doc(a, doc_type, expiry_date, data, filename, content_type):
    fid = await _save_file(a["company_id"], "onboarding", a["id"], data, filename, content_type)
    ext = ext_of(filename)
    version = sum(1 for d in a["documents"] if d["doc_type"] == doc_type) + 1
    for d in a["documents"]:
        if d["doc_type"] == doc_type:
            d["replaced"] = True
    a["documents"].append({"id": fid, "doc_type": doc_type, "filename": filename, "expiry_date": expiry_date, "uploaded_at": iso(), "version": version,
                           "ocr_status": "processing" if ext in doc_ai.MIME else "unsupported"})
    await db.onboarding.update_one({"id": a["id"]}, {"$set": {"documents": a["documents"]}})
    asyncio.create_task(doc_ai.process_document(a["id"], fid, data, ext, doc_type))
    return fid


class AcceptIn(BaseModel):
    name: str
    title: Optional[str] = None
    agree: bool


@router.post("/public/setup/{token}/accept-contract")
async def accept_contract(token: str, body: AcceptIn, request: Request):
    a, company = await _by_token(token)
    if a["status"] in ("submitted", "approved"):
        raise HTTPException(409, "This application is under review")
    if not body.agree or len(body.name.strip()) < 3:
        raise HTTPException(422, "Type your full name and tick the box to accept the contract")
    acc = {"name": body.name.strip()[:120], "title": (body.title or "")[:80], "at": iso(), "ip": request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip(),
           "contract_title": company.get("setup_contract_title") or "Broker-Carrier Agreement", "contract_text": company.get("setup_contract_text") or "",
           "contract_file": company.get("setup_contract_path"), "contract_version": company.get("setup_contract_updated_at")}
    await db.onboarding.update_one({"id": a["id"]}, {"$set": {"contract_acceptance": acc}})
    a["contract_acceptance"] = acc
    return _public_view(a, company)


@router.post("/public/setup/{token}/submit")
async def public_submit(token: str):
    a, company = await _by_token(token)
    if a["status"] in ("submitted", "approved"):
        raise HTTPException(409, "Already submitted")
    if (company.get("setup_contract_text") or company.get("setup_contract_path")) and not a.get("contract_acceptance"):
        raise HTTPException(422, "Please read and accept the carrier contract before submitting")
    ev = evaluate(a, company)
    if ev["missing_fields"] or ev["missing_docs"]:
        raise HTTPException(422, {"message": "Please complete all required fields and documents", "missing_fields": ev["missing_fields"], "missing_docs": ev["missing_docs"]})
    version = {"version": len(a["versions"]) + 1, "data": a["data"], "documents": [d["id"] for d in a["documents"] if not d.get("replaced")], "submitted_at": iso()}
    await db.onboarding.update_one({"id": a["id"]}, {"$set": {"status": "submitted", "submitted_at": iso()}, "$push": {"versions": version}})
    await notify(a["company_id"], "Carrier setup submitted", f"{a['data'].get('legal_name')} (MC {a['data'].get('mc')}) submitted carrier setup for review.", "onboarding", f"/app/onboarding/{a['id']}")
    await audit(None, "onboarding.submitted", "onboarding", a["id"], None, None, company_id=a["company_id"])
    a["status"] = "submitted"
    return _public_view(a, company)
