import calendar
from datetime import timedelta
from core import db, now, iso, nid, parse_dt, notify, next_seq, P

PLAN_AMOUNT = 79.0
TRIAL_DAYS = 30
GRACE_DAYS = 15
PAYMENT_LINK = None
DEFAULT_PAY_INSTRUCTIONS = "Pay by bank transfer, Zelle or check. Write your invoice number as the reference, then open a support ticket with the payment reference. Super Admin will mark the invoice paid."


async def pay_instructions():
    s = await db.settings.find_one({"id": "payment_instructions"}, {"_id": 0})
    return (s or {}).get("value") or DEFAULT_PAY_INSTRUCTIONS


def add_month(dt):
    m = dt.month + 1
    y = dt.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    return dt.replace(year=y, month=m, day=min(dt.day, calendar.monthrange(y, m)[1]))


def new_subscription():
    start = now()
    end = start + timedelta(days=TRIAL_DAYS)
    return {"plan": "standard", "amount": PLAN_AMOUNT, "currency": "USD", "status": "trialing",
            "trial_start": iso(start), "trial_end": iso(end), "next_billing_date": iso(end),
            "payment_method_status": "not_authorized", "cancel_at_period_end": False, "grace_until": None,
            "processor": "manual", "processor_connected": False}


async def _set(company_id, sub):
    await db.companies.update_one({"id": company_id}, {"$set": {"subscription": sub}})


async def create_invoice(company, start, end):
    seq = await next_seq("sub_invoice")
    inv = {"id": nid("sinv_"), "number": f"EVA-{start.year}-{seq:06d}", "company_id": company["id"],
           "company_name": company["legal_name"], "amount": PLAN_AMOUNT, "currency": "USD",
           "period_start": iso(start), "period_end": iso(end), "issued_at": iso(), "status": "pending",
           "attempts": [], "paid_at": None, "note": "RC.EVA911 Standard Plan - unlimited users."}
    await db.sub_invoices.insert_one(inv.copy())
    await notify(company["id"], "New subscription invoice", f"Invoice {inv['number']} for ${PLAN_AMOUNT} USD has been issued. Download it from Company > Subscription.", "billing")
    return inv


async def attempt_charge(company, inv, sub):
    attempt = {"at": iso(), "result": "awaiting_payment", "reason": "Awaiting manual payment. Super Admin marks the invoice paid once received."}
    await db.sub_invoices.update_one({"id": inv["id"]}, {"$set": {"status": "pending"}, "$push": {"attempts": attempt}})
    sub["status"] = "past_due"
    sub["grace_until"] = iso(now() + timedelta(days=GRACE_DAYS))
    await notify(company["id"], "Subscription payment due", f"Invoice {inv['number']} (${PLAN_AMOUNT} USD) is due. Please pay within {GRACE_DAYS} days to avoid suspension. See Company > Subscription for payment instructions.", "billing", "/app/company?tab=subscription", dedupe=f"fail_{inv['id']}")
    await notify("platform", "Subscription payment due", f"{company['legal_name']}: invoice {inv['number']} awaiting manual payment.", "billing", dedupe=f"pfail_{inv['id']}")


async def run_company(company):
    sub = company.get("subscription")
    if company.get("type") != "brokerage" or not sub:
        return sub
    n = now()
    st = sub["status"]
    due = parse_dt(sub.get("next_billing_date"))
    if st in ("trialing", "active") and due and n >= due:
        if sub.get("cancel_at_period_end"):
            sub["status"] = "cancelled"
            sub["cancelled_at"] = iso()
            await notify(company["id"], "Subscription ended", "Your subscription has ended as requested. Your data is preserved.", "billing", dedupe=f"cancel_{company['id']}_{sub['next_billing_date']}")
        else:
            end = add_month(due)
            inv = await create_invoice(company, due, end)
            sub["next_billing_date"] = iso(end)
            sub["status"] = "active"
            await attempt_charge(company, inv, sub)
    elif st == "past_due" and parse_dt(sub.get("grace_until")) and n >= parse_dt(sub["grace_until"]):
        sub["status"] = "suspended"
        await notify(company["id"], "Account suspended", "Operational access is suspended after 15 days of non-payment. Billing and support remain available.", "billing", dedupe=f"susp_{company['id']}_{sub['grace_until']}")
        await notify("platform", "Company suspended for non-payment", company["legal_name"], "billing", dedupe=f"psusp_{company['id']}_{sub['grace_until']}")
    await _set(company["id"], sub)
    return sub


async def run_all():
    async for c in db.companies.find({"type": "brokerage", "subscription": {"$ne": None}}, P):
        await run_company(c)


async def record_payment(inv_id, method, reference, actor):
    inv = await db.sub_invoices.find_one({"id": inv_id}, P)
    if not inv or inv["status"] == "paid":
        return None
    await db.sub_invoices.update_one({"id": inv_id}, {"$set": {"status": "paid", "paid_at": iso(), "payment_method": method, "payment_reference": reference, "recorded_by": actor},
                                                     "$push": {"attempts": {"at": iso(), "result": "succeeded", "reason": f"{method} {reference or ''}".strip()}}})
    company = await db.companies.find_one({"id": inv["company_id"]}, P)
    sub = company.get("subscription") or {}
    open_count = await db.sub_invoices.count_documents({"company_id": company["id"], "status": {"$in": ["pending", "failed"]}})
    if open_count == 0 and sub.get("status") in ("past_due", "suspended"):
        sub["status"] = "active"
        sub["grace_until"] = None
        await _set(company["id"], sub)
    await notify(company["id"], "Payment confirmed", f"Payment received for invoice {inv['number']}. Thank you.", "billing", dedupe=f"paid_{inv_id}")
    return inv
