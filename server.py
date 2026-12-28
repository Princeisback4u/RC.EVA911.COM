import asyncio
import logging
from contextlib import suppress
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

import os  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from starlette.middleware.cors import CORSMiddleware  # noqa: E402
from pymongo import ASCENDING, DESCENDING, IndexModel  # noqa: E402
from core import db, client, super_emails, iso, nid  # noqa: E402
import routes_auth, routes_admin, routes_company, routes_crm, routes_onboarding, routes_loads, routes_accounting, routes_carrier, routes_intel, routes_misc, routes_ops, routes_insights  # noqa: E402,E401
from fastapi import Request  # noqa: E402
from site_url import remember_origin  # noqa: E402
from billing import run_all  # noqa: E402
from doc_ai import scan_all  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
log = logging.getLogger(__name__)

app = FastAPI(title="RC.EVA911 API", docs_url="/api/docs", redoc_url="/api/redoc", openapi_url="/api/openapi.json")
for r in (routes_auth, routes_admin, routes_company, routes_crm, routes_onboarding, routes_loads, routes_accounting, routes_carrier, routes_intel, routes_misc, routes_ops, routes_insights):
    app.include_router(r.router)


@app.middleware("http")
async def capture_origin(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.headers.get("origin"):
        with suppress(Exception):
            await remember_origin(request.headers.get("origin"), request.headers.get("x-forwarded-host") or request.headers.get("host"))
    return await call_next(request)


@app.get("/api/")
async def root():
    return {"service": "RC.EVA911", "status": "ok"}


app.add_middleware(CORSMiddleware, allow_credentials=True, allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","), allow_methods=["*"], allow_headers=["*"])

INDEXES = {
    "users": [IndexModel([("user_id", ASCENDING)], unique=True, name="user_id"), IndexModel([("company_id", ASCENDING)], name="company")],
    "user_sessions": [IndexModel([("session_token", ASCENDING)], unique=True, name="token"), IndexModel([("user_id", ASCENDING)], name="uid"),
                      IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl")],
    "companies": [IndexModel([("id", ASCENDING)], unique=True, name="id"), IndexModel([("type", ASCENDING), ("mc_norm", ASCENDING)], name="type_mc"), IndexModel([("status", ASCENDING)], name="status")],
    "loads": [IndexModel([("id", ASCENDING)], unique=True, name="id"), IndexModel([("company_id", ASCENDING), ("created_at", DESCENDING)], name="cmp_created"),
              IndexModel([("carrier_mc_norm", ASCENDING)], name="mc"), IndexModel([("tracking.token", ASCENDING)], name="trk"), IndexModel([("rc_versions.token", ASCENDING)], name="rc"),
              IndexModel([("customer_email", ASCENDING)], name="cust_email")],
    "audit_logs": [IndexModel([("seq", DESCENDING)], name="seq_unique", unique=True), IndexModel([("company_id", ASCENDING), ("seq", DESCENDING)], name="cmp_seq"), IndexModel([("entity_id", ASCENDING)], name="entity")],
    "notifications": [IndexModel([("company_id", ASCENDING), ("created_at", DESCENDING)], name="cmp"), IndexModel([("dedupe", ASCENDING)], name="dedupe", sparse=True)],
    "onboarding": [IndexModel([("token", ASCENDING)], unique=True, name="token"), IndexModel([("company_id", ASCENDING)], name="cmp"), IndexModel([("mc_norm", ASCENDING)], name="mc")],
    "crm_customers": [IndexModel([("company_id", ASCENDING)], name="cmp")], "crm_carriers": [IndexModel([("company_id", ASCENDING), ("mc_norm", ASCENDING)], name="cmp_mc"), IndexModel([("mc_norm", ASCENDING)], name="mc")],
    "crm_facilities": [IndexModel([("company_id", ASCENDING)], name="cmp")], "crm_drivers": [IndexModel([("company_id", ASCENDING), ("carrier_id", ASCENDING)], name="cmp_car")],
    "invoices": [IndexModel([("company_id", ASCENDING), ("load_id", ASCENDING)], name="cmp_load")], "transactions": [IndexModel([("invoice_id", ASCENDING)], name="inv")],
    "sub_invoices": [IndexModel([("company_id", ASCENDING)], name="cmp"), IndexModel([("issued_at", ASCENDING)], name="issued")],
    "tracking_points": [IndexModel([("load_id", ASCENDING), ("ts", DESCENDING)], name="load_ts")],
    "carrier_reviews": [IndexModel([("mc_norm", ASCENDING)], name="mc"), IndexModel([("load_id", ASCENDING)], name="load")],
    "carrier_reports": [IndexModel([("mc_norm", ASCENDING), ("status", ASCENDING)], name="mc_st")], "carrier_decisions": [IndexModel([("mc_norm", ASCENDING), ("active", ASCENDING)], name="mc_act")],
    "files": [IndexModel([("id", ASCENDING)], unique=True, name="id")], "tickets": [IndexModel([("company_id", ASCENDING)], name="cmp")],
    "geo_cache": [IndexModel([("key", ASCENDING)], name="key")], "counters": [IndexModel([("id", ASCENDING)], unique=True, name="id")],
    "razorpay_events": [IndexModel([("id", ASCENDING)], unique=True, name="id")],
    "auth_tokens": [IndexModel([("hash", ASCENDING)], unique=True, name="hash"), IndexModel([("user_id", ASCENDING), ("kind", ASCENDING)], name="uid_kind")],
    "login_failures": [IndexModel([("ip", ASCENDING), ("at", ASCENDING)], name="ip_at"), IndexModel([("ts", ASCENDING)], expireAfterSeconds=86400, name="ttl")],
}


async def ensure_indexes():
    info = await db.users.index_information()
    if "email_1" in info and "partialFilterExpression" not in info["email_1"]:
        await db.users.drop_index("email_1")
    with suppress(Exception):
        await db.users.create_index("email", unique=True, partialFilterExpression={"email": {"$type": "string"}})
    for coll, models in INDEXES.items():
        for m in models:
            try:
                await db[coll].create_indexes([m])
            except Exception as exc:
                log.error("index %s.%s: %s", coll, m.document["name"], exc)


async def billing_loop():
    while True:
        try:
            await run_all()
            await scan_all()
            from routes_ops import check_call_reminders
            await check_call_reminders()
            from routes_ops import credit_alerts
            await credit_alerts()
            from routes_insights import monthly_credit_report_notice
            await monthly_credit_report_notice()
        except Exception as exc:
            log.error("billing loop: %s", exc)
        await asyncio.sleep(900)


async def bootstrap_super_admin():
    """Free hosts have no shell: create/set the Super Admin password once from SUPER_ADMIN_INITIAL_PASSWORD, never overwriting an existing password."""
    pw = os.environ.get("SUPER_ADMIN_INITIAL_PASSWORD")
    if not pw:
        return
    from auth_core import hash_pw
    for email in super_emails():
        u = await db.users.find_one({"email": email}, {"_id": 0, "password_hash": 1})
        if u and u.get("password_hash"):
            continue
        fields = {"password_hash": hash_pw(pw), "password_changed_at": iso(), "email_verified": True, "role": "super_admin", "status": "active", "locked": False, "failed_attempts": 0}
        if u:
            await db.users.update_one({"email": email}, {"$set": fields})
        else:
            await db.users.insert_one({"user_id": f"user_{nid()}", "email": email, "name": "RC.EVA911 Super Admin", "picture": None, "company_id": None,
                                       "is_admin": False, "permissions": [], "created_at": iso(), **fields})
        logging.getLogger(__name__).warning("Super Admin %s initialised from SUPER_ADMIN_INITIAL_PASSWORD. Remove that variable now.", email)


@app.on_event("startup")
async def startup():
    await bootstrap_super_admin()
    app.state.tasks = [asyncio.create_task(ensure_indexes()), asyncio.create_task(billing_loop())]


@app.on_event("shutdown")
async def shutdown():
    for t in app.state.tasks:
        t.cancel()
    client.close()
