import re
import json
import asyncio
from datetime import date
from core import db, now, iso, norm_mc, notify
import ai

_lock = asyncio.Lock()
MIME = {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
PROMPT = """You are a document-verification assistant for a US freight brokerage. Read this carrier document and return ONLY a JSON object with these keys
(use null when a value is not clearly printed; never guess): document_type (one of "w9","coi","authority","registration","other"), company_name, dba, ein,
mc_number, dot_number, address, city, state, zip, insurer, policy_number, auto_liability_limit, cargo_limit, general_liability_limit, effective_date (YYYY-MM-DD),
expiry_date (YYYY-MM-DD), certificate_holder, signed (true/false/null)."""
COMPARE = [("company_name", "legal_name"), ("mc_number", "mc"), ("dot_number", "dot"), ("zip", "zip"), ("state", "state"), ("city", "city"),
           ("policy_number", "insurance_policy"), ("insurer", "insurance_provider"), ("expiry_date", "insurance_expiry")]


def _norm(k, v):
    s = str(v or "").strip().lower()
    if k in ("mc_number", "dot_number", "zip"):
        return norm_mc(s)[:5] if k == "zip" else norm_mc(s)
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(llc|inc|corp|co|ltd|incorporated|company)\b", "", s))


def mismatches(extracted, data, doc_type):
    out = []
    for ek, ak in COMPARE:
        if ak.startswith("insurance") and doc_type != "coi":
            continue
        ev, av = extracted.get(ek), data.get(ak)
        if ev and av and _norm(ek, ev) != _norm(ek, av) and not (ek == "company_name" and (_norm(ek, ev) in _norm(ek, av) or _norm(ek, av) in _norm(ek, ev))):
            out.append({"field": ak, "application": av, "document": ev})
    if extracted.get("document_type") and extracted["document_type"] != doc_type and doc_type != "other":
        out.append({"field": "document_type", "application": doc_type, "document": extracted["document_type"]})
    if extracted.get("expiry_date") and extracted["expiry_date"] < iso()[:10]:
        out.append({"field": "expiry_date", "application": "valid document required", "document": f"expired {extracted['expiry_date']}"})
    return out


MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _dates(text):
    out = []
    for m in re.finditer(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", text):
        mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        if 1 <= mo <= 12 and 1 <= d <= 31 and 1990 < y < 2100:
            out.append((m.start(), f"{y:04d}-{mo:02d}-{d:02d}"))
    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        out.append((m.start(), m.group(0)))
    for m in re.finditer(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", text, re.I):
        out.append((m.start(), f"{int(m.group(3)):04d}-{MONTHS[m.group(1).lower()[:3]]:02d}-{int(m.group(2)):02d}"))
    return sorted(out)


def free_extract(data: bytes, ext: str):
    """No-cost reader: pulls the text layer out of a PDF and finds MC, DOT, EIN, policy and dates with patterns.
    Scanned images have no text layer, so they go to manual review."""
    if ext != "pdf":
        return None
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    text = "\n".join(pdf[i].get_textpage().get_text_range() for i in range(min(len(pdf), 5)))
    if len(text.strip()) < 40:
        return None
    low = text.lower()
    ex = {}
    m = re.search(r"\b(?:mc|icc|mx|ff)[\s#:-]*(?:number|no\.?)?[\s#:-]*(\d{4,8})\b", text, re.I)
    ex["mc_number"] = m and m.group(1)
    m = re.search(r"\b(?:us\s*)?dot[\s#:-]*(?:number|no\.?)?[\s#:-]*(\d{5,8})\b", text, re.I)
    ex["dot_number"] = m and m.group(1)
    m = re.search(r"\b(\d{2}-\d{7})\b", text)
    ex["ein"] = m and m.group(1)
    m = re.search(r"policy\s*(?:number|no\.?|#)?[\s:#]*([A-Z0-9][A-Z0-9-]{5,24})", text, re.I)
    ex["policy_number"] = m and m.group(1)
    if "request for taxpayer" in low or "form w-9" in low or "w-9" in low:
        ex["document_type"] = "w9"
    elif "certificate of liability" in low or "acord" in low or "insurer" in low:
        ex["document_type"] = "coi"
    elif "operating authority" in low or "service date" in low or "fmcsa" in low:
        ex["document_type"] = "authority"
    ds = _dates(text)
    exp_pos = [m.start() for m in re.finditer(r"exp(?:iration|iry|\.)?\s*(?:date)?|policy\s*exp", low)]
    if ds:
        near = [d for p, d in ds if any(0 <= p - e < 200 for e in exp_pos)] if exp_pos else []
        ex["expiry_date"] = max(near) if near else (max(d for _, d in ds) if ex.get("document_type") == "coi" else None)
        eff = [d for _, d in ds if d < (ex.get("expiry_date") or "9999")]
        ex["effective_date"] = min(eff) if eff and ex.get("document_type") == "coi" else None
    ex["read_by"] = "free text reader"
    return {k: v for k, v in ex.items() if v}


async def extract(data: bytes, ext: str):
    if not ai.enabled():
        return free_extract(data, ext) or {}
    async with _lock:
        reply = await asyncio.wait_for(ai.read_document(PROMPT, data, ext), timeout=120)
    m = re.search(r"\{.*\}", str(reply), re.S)
    return json.loads(m.group(0)) if m else {}


async def process_document(app_id, file_id, data, ext, doc_type):
    if ext not in MIME:
        await _set(app_id, file_id, {"ocr_status": "unsupported"})
        return
    await _set(app_id, file_id, {"ocr_status": "processing"})
    try:
        ex = await extract(data, ext)
        if not ex:
            await _set(app_id, file_id, {"ocr_status": "manual review"})
            return
    except Exception as e:
        ai.logger.warning("AI document read failed: %s", e)
        await _set(app_id, file_id, {"ocr_status": "failed"})
        return
    app = await db.onboarding.find_one({"id": app_id}, {"_id": 0})
    mm = mismatches(ex, app.get("data") or {}, doc_type)
    upd = {"ocr_status": "done", "extracted": ex, "mismatches": mm, "ocr_at": iso()}
    doc = next((d for d in app["documents"] if d["id"] == file_id), {})
    if not doc.get("expiry_date") and ex.get("expiry_date") and re.match(r"^\d{4}-\d{2}-\d{2}$", ex["expiry_date"]):
        upd["expiry_date"] = ex["expiry_date"]
        upd["expiry_source"] = "ai_extracted"
    await _set(app_id, file_id, upd)
    if mm:
        await notify(app["company_id"], "Document mismatch detected", f"{app['data'].get('legal_name') or app['carrier_email']}: {len(mm)} field(s) differ from the uploaded document. Human review required.", "onboarding", f"/app/onboarding/{app_id}", dedupe=f"mm_{file_id}")


async def _set(app_id, file_id, fields):
    await db.onboarding.update_one({"id": app_id, "documents.id": file_id}, {"$set": {f"documents.$.{k}": v for k, v in fields.items()}})


async def recompare(app_id):
    app = await db.onboarding.find_one({"id": app_id}, {"_id": 0})
    for d in app.get("documents", []):
        if d.get("extracted"):
            await _set(app_id, d["id"], {"mismatches": mismatches(d["extracted"], app["data"], d["doc_type"])})


# ---------- expiry / compliance ----------
EXPIRY_FIELDS = {"coi": "insurance_expiry", "agreement": "agreement_expiry", "authority": "authority_expiry"}


def _sev(value, window=30):
    if not value:
        return None
    days = (date.fromisoformat(value[:10]) - now().date()).days
    return ("expired" if days < 0 else "expiring" if days <= window else None), days


async def brokerage_items(company_id, window=30):
    out = []
    async for c in db.crm_carriers.find({"company_id": company_id, "archived": {"$ne": True}}, {"_id": 0}):
        for k, lbl in (("insurance_expiry", "Certificate of Insurance"), ("agreement_expiry", "Carrier agreement / contract"), ("authority_expiry", "Operating authority")):
            if c.get(k):
                try:
                    sev, days = _sev(c[k], window)
                except ValueError:
                    continue
                if sev:
                    out.append({"carrier_id": c["id"], "carrier_name": c["legal_name"], "mc": c.get("mc"), "item": lbl, "field": k, "source": "Carrier record", "expiry": c[k][:10], "days_left": days, "severity": sev, "onboarding_id": c.get("onboarding_id")})
    async for a in db.onboarding.find({"company_id": company_id, "status": "approved"}, {"_id": 0, "id": 1, "data": 1, "documents": 1, "token": 1}):
        for d in a["documents"]:
            if d.get("replaced") or not d.get("expiry_date"):
                continue
            try:
                sev, days = _sev(d["expiry_date"], window)
            except ValueError:
                continue
            if sev:
                out.append({"carrier_name": a["data"].get("legal_name"), "mc": a["data"].get("mc"), "item": d["doc_type"].upper() + " document", "field": "document", "source": "Setup document", "expiry": d["expiry_date"],
                            "days_left": days, "severity": sev, "onboarding_id": a["id"]})
    return sorted(out, key=lambda x: x["days_left"])


async def scan_all():
    for cid in await db.companies.distinct("id", {"type": "brokerage", "status": "approved"}):
        items = await brokerage_items(cid)
        fresh, carrier_fresh = False, {}
        for it in items:
            stage = "expired" if it["severity"] == "expired" else ("7d" if it["days_left"] <= 7 else "30d")
            key = f"exp_{cid}_{it['mc']}_{it['field']}_{it['expiry']}_{stage}"
            fresh = fresh or not await db.notifications.find_one({"dedupe": key}, {"_id": 1})
            await notify(cid, f"Compliance: {it['item']} {'expired' if stage == 'expired' else 'expiring'}", f"{it['carrier_name']} (MC {it['mc'] or '—'}): {it['item']} {'expired on' if stage == 'expired' else 'expires on'} {it['expiry']}. Request an updated document.",
                         "compliance", f"/app/onboarding/{it['onboarding_id']}" if it.get("onboarding_id") else "/app/crm", dedupe=key)
            co = await db.companies.find_one({"type": "carrier", "mc_norm": norm_mc(it["mc"])}, {"_id": 0, "id": 1}) if it.get("mc") else None
            if co:
                ckey = f"cexp_{co['id']}_{it['field']}_{it['expiry']}_{stage}"
                if not await db.notifications.find_one({"dedupe": ckey}, {"_id": 1}):
                    bname = (await db.companies.find_one({"id": cid}, {"_id": 0, "legal_name": 1}) or {}).get("legal_name", "a brokerage")
                    carrier_fresh.setdefault(co["id"], []).append({**it, "brokerage": bname})
                await notify(co["id"], f"Your {it['item']} {'has expired' if stage == 'expired' else 'is expiring'}", f"{it['item']} on file with a brokerage {'expired on' if stage == 'expired' else 'expires on'} {it['expiry']}. Upload a current document.", "compliance", "/carrier", dedupe=ckey)
