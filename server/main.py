"""HTTP API for the user panel and the admin panel."""

import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, Header, HTTPException, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from pydantic import BaseModel  # noqa: E402

import db  # noqa: E402
import providers  # noqa: E402
import security  # noqa: E402
from manager import manager, wipe_user_data  # noqa: E402

SESSION_TTL = 7 * 24 * 3600
MAX_FAILURES = 8          # failed logins allowed per window, per username and per IP
FAILURE_WINDOW = 15 * 60


@asynccontextmanager
async def lifespan(app):
    db.init()
    security._fernet()  # fail fast if APP_SECRET is missing or malformed
    manager.resume_all()
    yield
    manager.shutdown()


app = FastAPI(title="Unibots", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

origins = [o.strip() for o in os.environ.get("FRONTEND_ORIGIN", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


# ================= helpers =================

_failures = defaultdict(list)


def _too_many_failures(*keys):
    now = time.time()
    for key in keys:
        _failures[key] = [t for t in _failures[key] if now - t < FAILURE_WINDOW]
    return any(len(_failures[k]) >= MAX_FAILURES for k in keys)


def _record_failure(*keys):
    now = time.time()
    for key in keys:
        _failures[key].append(now)


def current_session(authorization: Optional[str] = Header(None)):
    """Resolve the bearer token to (user row, token hash)."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Not signed in")
    token_hash = security.hash_token(authorization[7:].strip())
    user = db.session_user(token_hash)
    if not user or not user["active"]:
        raise HTTPException(401, "Session expired")
    return user, token_hash


def current_user(session=Depends(current_session)):
    return session[0]


def admin_user(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "Admin only")
    return user


def user_view(u):
    return {
        "id": u["id"],
        "username": u["username"],
        "role": u["role"],
        "active": bool(u["active"]),
        "created_at": u["created_at"],
        # The key itself is never sent back; only whether one is stored.
        "provider": providers.get(u["provider"]).id,
        "key_set": bool(u["openai_key_enc"]),
        "key_hint": u["openai_key_hint"],
        "share_link": u["share_link"],
        "knowledge_subfolder": u["knowledge_subfolder"],
        "bot_enabled": bool(u["bot_enabled"]),
    }


def _validated(fn, value):
    try:
        return fn(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ================= auth =================

class LoginBody(BaseModel):
    username: str
    password: str


_DUMMY_HASH = security.hash_password("not-a-real-password")


@app.post("/api/login")
def login(body: LoginBody, request: Request):
    ip = request.client.host if request.client else "?"
    name_key, ip_key = ("u", body.username.lower()), ("ip", ip)
    if _too_many_failures(name_key, ip_key):
        raise HTTPException(429, "Too many failed attempts. Try again later.")

    user = db.user_by_name(body.username.strip())
    # Hash even for unknown users so response time does not reveal which exist.
    ok = security.verify_password(body.password, user["password_hash"] if user else _DUMMY_HASH)
    if not user or not ok or not user["active"]:
        _record_failure(name_key, ip_key)
        raise HTTPException(401, "Invalid username or password")

    token = security.new_token()
    db.create_session(security.hash_token(token), user["id"], SESSION_TTL)
    return {"token": token, "user": user_view(user)}


@app.post("/api/logout")
def logout(session=Depends(current_session)):
    db.delete_session(session[1])
    return {"ok": True}


# ================= user =================

@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"user": user_view(user), "bot": manager.status(user["id"])}


class SettingsBody(BaseModel):
    provider: Optional[str] = None         # "openai" or "deepseek"
    api_key: Optional[str] = None          # empty/None keeps the stored key
    openai_api_key: Optional[str] = None   # older name for api_key
    share_link: Optional[str] = None
    knowledge_subfolder: Optional[str] = None


@app.put("/api/me/settings")
def update_settings(body: SettingsBody, user=Depends(current_user)):
    changes = {}

    provider_id = body.provider or user["provider"]
    if provider_id not in providers.PROVIDERS:
        raise HTTPException(400, "Unknown AI provider")
    provider = providers.PROVIDERS[provider_id]
    provider_changed = provider_id != user["provider"]

    key = (body.api_key or body.openai_api_key or "").strip()
    if provider_changed and not key:
        # The stored key belongs to the old provider and would not work.
        raise HTTPException(400, f"Enter your {provider.label} API key to switch to {provider.label}")
    if key:
        if not key.startswith("sk-") or len(key) < 20 or len(key) > 300 or " " in key:
            raise HTTPException(400, f"That does not look like a {provider.label} API key")
        _validated(lambda k: providers.check_key(provider, k), key)
        changes["openai_key_enc"] = security.encrypt(key)
        changes["openai_key_hint"] = key[-4:]
    if provider_changed:
        changes["provider"] = provider_id

    link_changed = False
    if body.share_link is not None:
        link = _validated(security.validate_share_link, body.share_link)
        link_changed = link != user["share_link"]
        changes["share_link"] = link

    if body.knowledge_subfolder is not None:
        changes["knowledge_subfolder"] = _validated(security.validate_subfolder, body.knowledge_subfolder)

    if changes:
        manager.stop(user["id"])
        if link_changed:
            # A different share is a different knowledge base; old vectors would be stale.
            wipe_user_data(user["id"])
        db.update_user(user["id"], **changes)
        manager.restart_if_enabled(user["id"])
    return {"user": user_view(db.user_by_id(user["id"]))}


class PasswordBody(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/me/password")
def change_password(body: PasswordBody, session=Depends(current_session)):
    user, token_hash = session
    if not security.verify_password(body.current_password, user["password_hash"]):
        raise HTTPException(400, "Current password is incorrect")
    new = _validated(security.validate_password, body.new_password)
    db.update_user(user["id"], password_hash=security.hash_password(new))
    db.delete_user_sessions(user["id"], keep_hash=token_hash)  # sign out every other device
    return {"ok": True}


@app.get("/api/me/bot")
def bot_status(user=Depends(current_user)):
    return {"bot": manager.status(user["id"]), "logs": manager.logs(user["id"])}


@app.post("/api/me/bot/start")
def bot_start(user=Depends(current_user)):
    user = db.user_by_id(user["id"])
    try:
        manager.start(user)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    db.update_user(user["id"], bot_enabled=1)
    return {"bot": manager.status(user["id"])}


@app.post("/api/me/bot/stop")
def bot_stop(user=Depends(current_user)):
    db.update_user(user["id"], bot_enabled=0)
    manager.stop(user["id"])
    return {"bot": manager.status(user["id"])}


@app.post("/api/me/bot/reindex")
def bot_reindex(user=Depends(current_user)):
    try:
        manager.reindex(user["id"])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


# ================= admin =================

@app.get("/api/admin/users")
def admin_list(_=Depends(admin_user)):
    users = []
    for u in db.list_users():
        view = user_view(u)
        view["bot"] = manager.status(u["id"])
        users.append(view)
    return {"users": users, "running": manager.running_count()}


class CreateUserBody(BaseModel):
    username: str
    password: Optional[str] = None   # generated when omitted
    role: str = "user"


@app.post("/api/admin/users")
def admin_create(body: CreateUserBody, _=Depends(admin_user)):
    username = _validated(security.validate_username, body.username)
    if body.role not in ("user", "admin"):
        raise HTTPException(400, "Role must be 'user' or 'admin'")
    password = _validated(security.validate_password, body.password) if body.password else security.generate_password()
    if db.user_by_name(username):
        raise HTTPException(409, "That username is taken")
    user_id = db.create_user(username, security.hash_password(password), body.role)
    # The plain password is returned exactly once so it can be handed to the user.
    return {"user": user_view(db.user_by_id(user_id)), "password": password}


class UpdateUserBody(BaseModel):
    active: Optional[bool] = None
    role: Optional[str] = None
    reset_password: Optional[bool] = None
    password: Optional[str] = None


@app.patch("/api/admin/users/{user_id}")
def admin_update(user_id: int, body: UpdateUserBody, admin=Depends(admin_user)):
    target = db.user_by_id(user_id)
    if not target:
        raise HTTPException(404, "No such user")

    changes, new_password = {}, None
    if body.role is not None:
        if body.role not in ("user", "admin"):
            raise HTTPException(400, "Role must be 'user' or 'admin'")
        changes["role"] = body.role
    if body.active is not None:
        changes["active"] = int(body.active)

    if target["id"] == admin["id"] and (changes.get("active") == 0 or changes.get("role") == "user"):
        raise HTTPException(400, "You cannot disable or demote your own account")

    if body.password:
        new_password = _validated(security.validate_password, body.password)
    elif body.reset_password:
        new_password = security.generate_password()
    if new_password:
        changes["password_hash"] = security.hash_password(new_password)

    if changes:
        db.update_user(user_id, **changes)
    if new_password or changes.get("active") == 0:
        db.delete_user_sessions(user_id)
    if changes.get("active") == 0:
        manager.stop(user_id)
    elif changes.get("active") == 1:
        manager.restart_if_enabled(user_id)

    out = {"user": user_view(db.user_by_id(user_id))}
    if body.reset_password and not body.password:
        out["password"] = new_password
    return out


@app.delete("/api/admin/users/{user_id}")
def admin_delete(user_id: int, admin=Depends(admin_user)):
    if user_id == admin["id"]:
        raise HTTPException(400, "You cannot delete your own account")
    if not db.user_by_id(user_id):
        raise HTTPException(404, "No such user")
    manager.stop(user_id)
    db.delete_user(user_id)
    wipe_user_data(user_id)
    return {"ok": True}


@app.get("/api/admin/users/{user_id}/bot")
def admin_bot(user_id: int, _=Depends(admin_user)):
    if not db.user_by_id(user_id):
        raise HTTPException(404, "No such user")
    return {"bot": manager.status(user_id), "logs": manager.logs(user_id)}


@app.post("/api/admin/users/{user_id}/bot/stop")
def admin_bot_stop(user_id: int, _=Depends(admin_user)):
    if not db.user_by_id(user_id):
        raise HTTPException(404, "No such user")
    db.update_user(user_id, bot_enabled=0)
    manager.stop(user_id)
    return {"bot": manager.status(user_id)}


@app.get("/api/health")
def health():
    return {"ok": True}
