"""Cross-company identity matching. Only Super Admin ever sees these results.

Finds the same email / phone / MC / DOT / Tax ID used by more than one company, a company's identifiers appearing
inside another company's CRM (carriers, customers) or carrier setup packets, and login emails reused across companies.
"""
import re
from core import db, iso, norm_mc

P0 = {"_id": 0}


def digits(v):
    d = re.sub(r"\D", "", str(v or ""))
    return d[-10:] if len(d) >= 7 else ""


def phone_rx(d):
    return {"$regex": r"\D*".join(d) + r"\D*$"}


def low(v):
    v = (v or "").strip().lower()
    return v if "@" in v else ""


def _co(c):
    return {"company_id": c["id"], "company_name": c.get("legal_name"), "company_type": c.get("type"), "company_status": c.get("status")}


async def lookup(email=None, phone=None, mc=None, dot=None, tax_id=None, exclude_company=None):
    """Return every other place these identifiers appear on the platform."""
    email, ph, mc, dot, tax = low(email), digits(phone), norm_mc(mc), norm_mc(dot), norm_mc(tax_id)
    out, names = [], {}

    async def cname(cid):
        if cid not in names:
            names[cid] = await db.companies.find_one({"id": cid}, {"_id": 0, "id": 1, "legal_name": 1, "type": 1, "status": 1}) or {"id": cid}
        return names[cid]

    ors = []
    if email:
        ors += [{"email": email}, {"admin_email": email}, {"billing_email": email}]
    if mc:
        ors.append({"mc_norm": mc})
    if dot:
        ors.append({"dot_norm": dot})
    if tax:
        ors.append({"tax_id_norm": tax})
    if ph:
        ors.append({"phone": phone_rx(ph)})
    if ors:
        async for c in db.companies.find({"$or": ors, "id": {"$ne": exclude_company}}, P0):
            for f, v in (("email", email), ("admin_email", email), ("billing_email", email), ("mc_norm", mc), ("dot_norm", dot), ("tax_id_norm", tax)):
                if v and (c.get(f) or "").lower() == v:
                    out.append({"source": "company", "field": f.replace("_norm", ""), "value": v, **_co(c), "record": c.get("legal_name")})
            if ph and digits(c.get("phone")) == ph:
                out.append({"source": "company", "field": "phone", "value": ph, **_co(c), "record": c.get("legal_name")})
    if email:
        async for u in db.users.find({"email": email, "company_id": {"$nin": [None, exclude_company]}}, P0):
            out.append({"source": "user", "field": "login email", "value": email, **_co(await cname(u["company_id"])), "record": f"{u.get('name')} ({u.get('status')})"})
    for coll, label, namek in (("crm_carriers", "carrier in CRM", "legal_name"), ("crm_customers", "customer in CRM", "name")):
        ors = []
        if email:
            ors.append({"email": email})
        if mc and coll == "crm_carriers":
            ors.append({"mc_norm": mc})
        if dot and coll == "crm_carriers":
            ors.append({"dot_norm": dot})
        if ph:
            ors.append({"phone": phone_rx(ph)})
        if tax and coll == "crm_customers":
            ors.append({"tax_id": {"$regex": r"\D*".join(tax)}})
        if not ors:
            continue
        async for r in db[coll].find({"$or": ors, "company_id": {"$ne": exclude_company}}, P0).limit(200):
            hit = [f for f, v in (("email", email), ("mc", mc), ("dot", dot)) if v and ((r.get(f"{f}_norm") if f != "email" else (r.get("email") or "").lower()) == v)]
            if ph and digits(r.get("phone")) == ph:
                hit.append("phone")
            for f in hit or ["tax_id"]:
                out.append({"source": coll, "field": f, "value": {"email": email, "mc": mc, "dot": dot, "phone": ph}.get(f, tax), **_co(await cname(r["company_id"])),
                            "record": f"{r.get(namek)} ({label})"})
    ors = []
    if email:
        ors.append({"carrier_email": email})
    if mc:
        ors.append({"data.mc": {"$regex": f"^\\D*{mc}\\D*$"}})
    if ors:
        async for a in db.onboarding.find({"$or": ors, "company_id": {"$ne": exclude_company}}, {"_id": 0, "versions": 0}).limit(200):
            out.append({"source": "carrier_setup", "field": "email" if email and a.get("carrier_email") == email else "mc", "value": email or mc,
                        **_co(await cname(a["company_id"])), "record": f"{(a.get('data') or {}).get('legal_name') or a.get('carrier_email')} (setup packet, {a.get('status')})"})
    seen, uniq = set(), []
    for m in out:
        k = (m["source"], m["field"], m["company_id"], m["record"])
        if k not in seen:
            seen.add(k)
            uniq.append(m)
    return uniq


async def scan_company(cid):
    c = await db.companies.find_one({"id": cid}, P0)
    if not c:
        return []
    found = await lookup(c.get("email"), c.get("phone"), c.get("mc"), c.get("dot"), c.get("tax_id"), exclude_company=cid)
    if c.get("admin_email") and c.get("admin_email") != c.get("email"):
        found += await lookup(c["admin_email"], exclude_company=cid)
    async for u in db.users.find({"company_id": cid, "email": {"$nin": [c.get("email"), c.get("admin_email")]}}, {"_id": 0, "email": 1}):
        found += [m for m in await lookup(u["email"], exclude_company=cid) if m["source"] in ("user", "company")]
    kinds = sorted({m["company_type"] for m in found if m.get("company_type")})
    await db.companies.update_one({"id": cid}, {"$set": {"identity_match_count": len(found), "identity_match_types": kinds, "identity_scanned_at": iso()}})
    return found


async def scan_all():
    total = 0
    async for c in db.companies.find({}, {"_id": 0, "id": 1}):
        total += len(await scan_company(c["id"]))
    return total


async def record_note(rec, cid, kind):
    """For a CRM record seen by Super Admin during a support session: where else does this identity appear?"""
    if kind == "carriers":
        return await lookup(rec.get("email"), rec.get("phone"), rec.get("mc"), rec.get("dot"), exclude_company=cid)
    if kind == "customers":
        return await lookup(rec.get("email"), rec.get("phone"), tax_id=rec.get("tax_id"), exclude_company=cid)
    return []
