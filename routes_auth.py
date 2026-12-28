import os
import secrets
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from typing import Optional
from core import db, get_ctx, Ctx, now, iso, nid, super_emails, audit, notify, alert, norm_mc, PERMISSIONS, SUPPORT_EMAIL, BLOCK_MSG, P
from auth_core import check_policy, hash_pw, verify_pw
from matching import scan_company

router = APIRouter(prefix="/api/auth")
MAX_FAILS = 5
SESSION_DAYS = 7
COOKIE_SAMESITE = (os.environ.get("COOKIE_SAMESITE") or "lax").lower()
SECURITY_QUESTIONS = [
    "What was the name of your first pet?",
    "In which city were you born?",
    "What was the make of your first truck or car?",
    "What is your mother's maiden name?",
    "What was the name of your first school?",
    "What is your favourite food?",
]
PENDING_MSG = "Your company registration is waiting for Super Admin approval. You can sign in as soon as it is approved."


def public_user(u):
    return {k: u.get(k) for k in ["user_id", "email", "name", "picture", "role", "company_id", "is_admin", "permissions", "designation", "status", "locked"]} | {"has_security_question": bool(u.get("security_answer_hash"))}


def _ip(request):
    return request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip()


def _email(v):
    e = (v or "").strip().lower()
    if "@" not in e or len(e) > 254:
        raise HTTPException(422, "Enter a valid email address")
    return e


def _answer(v):
    a = " ".join((v or "").strip().lower().split())
    if len(a) < 2:
        raise HTTPException(422, "Enter an answer to the security question")
    return a


class LoginIn(BaseModel):
    email: str
    password: str
    portal: Optional[str] = None


class EmailIn(BaseModel):
    email: str


class AnswerResetIn(BaseModel):
    email: str
    answer: str
    password: str


class ChangeIn(BaseModel):
    current_password: str
    new_password: str


class SecurityIn(BaseModel):
    question: str
    answer: str
    current_password: str


@router.get("/security-questions")
async def security_questions():
    return SECURITY_QUESTIONS


@router.post("/forgot/question")
async def forgot_question(body: EmailIn):
    """Return the user's security question so they can reset without email. Generic reply if none is set."""
    user = await db.users.find_one({"email": _email(body.email)}, P)
    if not user or user.get("status") == "deleted" or not user.get("security_answer_hash"):
        return {"question": None, "message": "No security question is set for this account. Ask your company administrator (or Super Admin) to set a new password for you."}
    return {"question": user.get("security_question")}


@router.post("/forgot/reset")
async def forgot_reset(body: AnswerResetIn, request: Request):
    email, ip = _email(body.email), _ip(request)
    since = iso(now() - timedelta(minutes=15))
    if await db.login_failures.count_documents({"ip": ip, "at": {"$gte": since}}) >= 20:
        raise HTTPException(429, "Too many attempts from this network. Try again in 15 minutes.")
    check_policy(body.password)
    user = await db.users.find_one({"email": email}, P)
    bad = HTTPException(400, "The answer is not correct")
    if not user or user.get("status") in ("deleted", "inactive") or not user.get("security_answer_hash"):
        await db.login_failures.insert_one({"ip": ip, "email": email, "at": iso(), "ts": now(), "kind": "security_answer"})
        raise bad
    if user.get("lock_reason") == "admin_lock":
        raise HTTPException(423, "This account was locked by your administrator. Contact them to unlock it.")
    if not verify_pw(_answer(body.answer), user["security_answer_hash"]):
        n = user.get("failed_answers", 0) + 1
        await db.login_failures.insert_one({"ip": ip, "email": email, "at": iso(), "ts": now(), "kind": "security_answer"})
        upd = {"failed_answers": n}
        if n >= MAX_FAILS:
            upd.update(locked=True, lock_reason="failed_answer", locked_at=iso())
            await alert("account_locked", f"{email} was locked after {MAX_FAILS} wrong security answers (IP {ip}).", "medium", user.get("company_id"))
        await db.users.update_one({"user_id": user["user_id"]}, {"$set": upd})
        raise bad
    upd = {"password_hash": hash_pw(body.password), "password_changed_at": iso(), "failed_attempts": 0, "failed_answers": 0}
    if user.get("lock_reason") in ("failed_password", "failed_answer"):
        upd.update(locked=False, lock_reason=None)
    await db.users.update_one({"user_id": user["user_id"]}, {"$set": upd})
    await db.user_sessions.delete_many({"user_id": user["user_id"]})
    await audit(None, "auth.password_reset_security_question", "user", user["user_id"], reason=f"Password reset by security question for {email}", company_id=user.get("company_id"))
    return {"ok": True}


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response):
    email, ip = _email(body.email), _ip(request)
    since = iso(now() - timedelta(minutes=15))
    if await db.login_failures.count_documents({"ip": ip, "at": {"$gte": since}}) >= 20:
        raise HTTPException(429, "Too many sign-in attempts from this network. Try again in 15 minutes.")
    user = await db.users.find_one({"email": email}, P)
    bad = HTTPException(401, "Incorrect email or password")
    if not user or user.get("status") in ("deleted", "inactive"):
        await db.login_failures.insert_one({"ip": ip, "email": email, "at": iso(), "ts": now()})
        raise bad
    if user.get("locked"):
        raise HTTPException(423, "This account is locked. Use Forgot password (security question) or ask your company administrator to unlock it." if user.get("lock_reason") in ("failed_password", "failed_answer") else f"This account is locked. Contact your company administrator or {SUPPORT_EMAIL}.")
    if not user.get("password_hash"):
        raise HTTPException(409, "No password is set for this account yet. Ask your company administrator to set one.")
    if not verify_pw(body.password, user["password_hash"]):
        n = user.get("failed_attempts", 0) + 1
        upd = {"failed_attempts": n}
        await db.login_failures.insert_one({"ip": ip, "email": email, "at": iso(), "ts": now()})
        if n >= MAX_FAILS:
            upd.update(locked=True, lock_reason="failed_password", locked_at=iso())
            await db.users.update_one({"user_id": user["user_id"]}, {"$set": upd})
            await db.user_sessions.delete_many({"user_id": user["user_id"]})
            await alert("account_locked", f"{email} was locked after {MAX_FAILS} failed sign-in attempts (IP {ip}).", "medium", user.get("company_id"))
            if user.get("company_id"):
                await notify(user["company_id"], "User account locked", f"{email} was locked after {MAX_FAILS} failed sign-in attempts.", "security", "/app/users")
            raise HTTPException(423, f"Account locked after {MAX_FAILS} failed attempts. Use Forgot password or contact your company administrator.")
        await db.users.update_one({"user_id": user["user_id"]}, {"$set": upd})
        raise bad
    role = "super_admin" if email in super_emails() else "user"
    if body.portal == "super" and role != "super_admin":
        await alert("super_login_denied", f"{email} attempted Super Admin sign-in from {ip}.", "high")
        raise HTTPException(403, "This account is not authorized for the Super Admin portal.")
    if role != "super_admin" and user.get("company_id"):
        co = await db.companies.find_one({"id": user["company_id"]}, {"_id": 0, "status": 1})
        if co and co.get("status") == "pending":
            raise HTTPException(403, PENDING_MSG)
    upd = {"role": role, "last_login": iso(), "failed_attempts": 0}
    if user.get("status") == "invited":
        upd["status"] = "active"
    await db.users.update_one({"user_id": user["user_id"]}, {"$set": upd})
    user.update(upd)
    token = secrets.token_urlsafe(32)
    await db.user_sessions.insert_one({"session_token": token, "user_id": user["user_id"], "expires_at": now() + timedelta(days=SESSION_DAYS),
                                       "created_at": iso(), "last_activity": iso(), "ip": ip, "user_agent": request.headers.get("user-agent", "")[:200]})
    known = await db.login_events.find_one({"user_id": user["user_id"], "ip": ip}, {"_id": 1})
    await db.login_events.insert_one({"id": nid("lgn_"), "user_id": user["user_id"], "email": email, "ip": ip, "at": iso(), "company_id": user.get("company_id")})
    if not known and await db.login_events.count_documents({"user_id": user["user_id"]}) > 1:
        await alert("new_login_location", f"{email} signed in from a new IP address ({ip}).", "low", user.get("company_id"))
    response.set_cookie("session_token", token, httponly=True, secure=True, samesite=COOKIE_SAMESITE, path="/", max_age=SESSION_DAYS * 24 * 3600)
    return {"user": public_user(user)}


@router.post("/change-password")
async def change_password(body: ChangeIn, ctx: Ctx = Depends(get_ctx)):
    if ctx.imp:
        raise HTTPException(403, "Passwords cannot be changed during a support session")
    u = await db.users.find_one({"user_id": ctx.real_user["user_id"]}, P)
    if not verify_pw(body.current_password, u.get("password_hash")):
        raise HTTPException(400, "Current password is incorrect")
    check_policy(body.new_password)
    await db.users.update_one({"user_id": u["user_id"]}, {"$set": {"password_hash": hash_pw(body.new_password), "password_changed_at": iso()}})
    await db.user_sessions.delete_many({"user_id": u["user_id"], "session_token": {"$ne": ctx.session["session_token"]}})
    await audit(ctx, "auth.password_changed", "user", u["user_id"])
    return {"ok": True}


@router.post("/security-question")
async def set_security_question(body: SecurityIn, ctx: Ctx = Depends(get_ctx)):
    if ctx.imp:
        raise HTTPException(403, "Security questions cannot be changed during a support session")
    u = await db.users.find_one({"user_id": ctx.real_user["user_id"]}, P)
    if not verify_pw(body.current_password, u.get("password_hash")):
        raise HTTPException(400, "Current password is incorrect")
    if not body.question.strip():
        raise HTTPException(422, "Choose a security question")
    await db.users.update_one({"user_id": u["user_id"]}, {"$set": {"security_question": body.question.strip()[:200], "security_answer_hash": hash_pw(_answer(body.answer)), "failed_answers": 0}})
    await audit(ctx, "auth.security_question_set", "user", u["user_id"])
    return {"ok": True}


@router.get("/me")
async def me(ctx: Ctx = Depends(get_ctx)):
    company = ctx.company
    if company and company.get("type") == "brokerage" and company.get("subscription"):
        from billing import run_company
        company["subscription"] = await run_company(company)
    imp = None
    if ctx.imp:
        imp = {**ctx.imp, "admin_email": ctx.real_user["email"]}
    return {"user": public_user(ctx.user), "real_user": public_user(ctx.real_user), "company": company, "impersonation": imp,
            "support_email": SUPPORT_EMAIL, "all_permissions": PERMISSIONS}


@router.post("/logout")
async def logout(request: Request, response: Response):
    token = request.cookies.get("session_token")
    auth = request.headers.get("Authorization", "")
    if not token and auth.startswith("Bearer "):
        token = auth[7:]
    if token:
        await db.user_sessions.delete_one({"session_token": token})
    response.delete_cookie("session_token", path="/", secure=True, samesite=COOKIE_SAMESITE)
    return {"ok": True}


@router.post("/ping")
async def ping(ctx: Ctx = Depends(get_ctx)):
    return {"ok": True, "at": iso()}


@router.get("/sessions")
async def sessions(ctx: Ctx = Depends(get_ctx)):
    rows = await db.user_sessions.find({"user_id": ctx.real_user["user_id"]}, {"_id": 0, "session_token": 0, "imp": 0}).to_list(50)
    return rows


@router.post("/sessions/revoke-others")
async def revoke_others(ctx: Ctx = Depends(get_ctx)):
    res = await db.user_sessions.delete_many({"user_id": ctx.real_user["user_id"], "session_token": {"$ne": ctx.session["session_token"]}})
    return {"revoked": res.deleted_count}


class CompanyAccountIn(BaseModel):
    type: str
    legal_name: str
    dba: Optional[str] = None
    mc: Optional[str] = None
    dot: Optional[str] = None
    tax_id: Optional[str] = None
    phone: str
    email: str
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    zip: Optional[str] = None
    country: Optional[str] = "United States"
    business_type: Optional[str] = None
    admin_name: str
    admin_email: str
    password: str
    security_question: Optional[str] = None
    security_answer: Optional[str] = None


async def create_company_account(body: CompanyAccountIn, by_email: str, status: str = "pending", created_by_super: bool = False, ip: str = ""):
    """Shared by public registration and Super Admin 'create on behalf'. Returns (company, user)."""
    email = _email(body.admin_email)
    check_policy(body.password)
    if not body.admin_name.strip():
        raise HTTPException(422, "Enter the administrator's full name")
    if not body.legal_name.strip():
        raise HTTPException(422, "Enter the legal company name")
    if body.type not in ("brokerage", "carrier", "shipper"):
        raise HTTPException(400, "Invalid company type")
    if body.type in ("brokerage", "carrier") and not (body.mc or body.dot):
        raise HTTPException(422, "MC or DOT number is required for brokerage and carrier companies")
    if not created_by_super and not (body.security_question and body.security_answer):
        raise HTTPException(422, "Choose a security question and answer. It is used to reset your password without email.")
    if await db.users.find_one({"email": email, "status": {"$ne": "deleted"}}, {"_id": 1}):
        await alert("duplicate_login_email", f"Registration for '{body.legal_name}' used login email {email}, which already belongs to another account.", "medium")
        raise HTTPException(409, f"An account with this login email already exists. Sign in instead, or contact {SUPPORT_EMAIL}.")
    idents = [("mc", norm_mc(body.mc)), ("dot", norm_mc(body.dot)), ("tax_id", norm_mc(body.tax_id))]
    for kind, val in idents:
        if val and await db.blocked_identifiers.find_one({"kind": kind, "value": val, "active": True}, {"_id": 1}):
            await alert("blocked_registration_attempt", f"{email} attempted to register '{body.legal_name}' with blocked {kind.upper()} {val}.", "high")
            raise HTTPException(403, BLOCK_MSG)
    for kind, val in idents[:2]:
        if val and await db.companies.find_one({"type": body.type, f"{kind}_norm": val}, {"_id": 1}):
            await alert("duplicate_company", f"Duplicate {body.type} registration attempt for {kind.upper()} {val} by {email}.", "medium")
            raise HTTPException(409, f"A {body.type} company with this {kind.upper()} is already registered. Ask its administrator to add you as a user, or contact {SUPPORT_EMAIL}.")
    cid, uid = nid("cmp_"), f"user_{nid()}"
    reason = "Created by Super Admin on behalf of the company" if created_by_super else "Registration submitted"
    data = body.model_dump(exclude={"admin_name", "admin_email", "password", "security_question", "security_answer"})
    company = {**data, "id": cid, "mc_norm": norm_mc(body.mc), "dot_norm": norm_mc(body.dot), "tax_id_norm": norm_mc(body.tax_id), "status": status,
               "status_history": [{"status": status, "at": iso(), "by": by_email, "reason": reason}],
               "subscription": None, "logo_path": None, "freight_terms": "", "payment_terms": "Net 30", "rc_instructions": "",
               "settings": {"commission_rate": 10.0, "commission_cap": None, "block_severe_reported": False},
               "onboarding_requirements": {"extra_fields": [], "required_docs": ["w9", "coi", "authority"]},
               "admin_email": email, "registration_ip": ip, "created_by_super": created_by_super, "created_at": iso(), "created_by": uid}
    if status == "approved" and body.type == "brokerage":
        from billing import new_subscription
        company["subscription"] = new_subscription()
        company["approved_at"] = iso()
    user = {"user_id": uid, "email": email, "name": body.admin_name.strip()[:120], "picture": None, "role": "user", "company_id": cid,
            "is_admin": True, "permissions": PERMISSIONS, "designation": "Administrator", "phone": body.phone, "status": "active", "locked": False,
            "email_verified": True, "password_hash": hash_pw(body.password), "password_changed_at": iso(), "failed_attempts": 0, "created_at": iso()}
    if body.security_question and body.security_answer:
        user.update(security_question=body.security_question.strip()[:200], security_answer_hash=hash_pw(_answer(body.security_answer)))
    await db.companies.insert_one(company.copy())
    await db.users.insert_one(user.copy())
    matches = await scan_company(cid)
    note = f" {len(matches)} possible identity match(es) with other companies found." if matches else ""
    if not created_by_super:
        await notify("platform", "New registration pending approval", f"{body.type.title()} company '{body.legal_name}' registered by {email}.{note}", "registration", "/super/companies?status=pending")
    await audit(None, "company.registered" if not created_by_super else "company.created_by_super", "company", cid, reason=f"{reason} ({by_email})", company_id=cid)
    company.pop("_id", None)
    return company, user


@router.post("/register-company")
async def register_company(body: CompanyAccountIn, request: Request):
    """One step: company + administrator login. Goes to Super Admin for approval. No email is sent."""
    ip = _ip(request)
    since = iso(now() - timedelta(hours=1))
    if await db.companies.count_documents({"registration_ip": ip, "created_at": {"$gte": since}}) >= 5:
        await alert("registration_flood", f"More than 5 company registrations in one hour from IP {ip}.", "high")
        raise HTTPException(429, "Too many registrations from this network. Try again later.")
    company, _ = await create_company_account(body, _email(body.admin_email), ip=ip)
    return {"ok": True, "company_id": company["id"], "message": "Registration submitted. Super Admin will review it. Once approved, sign in with the email and password you just entered."}
