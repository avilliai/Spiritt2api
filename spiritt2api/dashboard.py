"""Local management UI; admin sessions never expose stored upstream credentials."""
import asyncio
import secrets
import time
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .session_import import import_workspace_cookie
from .workspace import workspace_origin


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    key: str = Field(max_length=256)


class AccountInput(Input):
    origin: str = Field(min_length=10, max_length=200)
    cookie: str = Field(min_length=10, max_length=65536)
    label: str = Field(default="", max_length=80)


class OriginInput(Input):
    origin: str = Field(min_length=1, max_length=200)


class AccountPatch(Input):
    enabled: StrictBool | None = None
    label: str | None = Field(default=None, max_length=80)


class Settings(Input):
    enabled: StrictBool
    interval: int = Field(ge=60, le=3600, strict=True)


class AdminAuth:
    def __init__(self, store):
        self.store = store
        self.sessions = {}
        self.attempts = {}

    @staticmethod
    def cookie_name(request):
        # A legacy Secure cookie cannot be overwritten from HTTP. Keep scheme
        # namespaces separate so an HTTPS -> HTTP deployment remains usable.
        return "__Secure-spiritt_admin" if request.url.scheme == "https" else "spiritt_admin_http"

    def authorize(self, request, *, public=False):
        safe = request.method in {"GET", "HEAD", "OPTIONS"}
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        bearer = bool(token) and secrets.compare_digest(token.encode(), self.store.admin_key.encode())
        session = self.sessions.get(request.cookies.get(self.cookie_name(request), ""), 0) > time.time()
        if not safe:
            origin = request.headers.get("origin")
            same_origin = str(request.base_url).rstrip("/")
            if (origin and origin != same_origin) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "跨站管理请求已拒绝"}, status_code=403)
            if not bearer and request.headers.get("x-spiritt-admin") != "1":
                return JSONResponse({"detail": "缺少管理请求验证头"}, status_code=403)
        if not public and not (bearer or session):
            return JSONResponse({"detail": "请先登录管理面板"}, status_code=401)


def install_dashboard(app, store, pool):
    auth = AdminAuth(store)
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.exception_handler(RequestValidationError)
    async def validation(request, error):
        # Pydantic's default response repeats raw rejected input, possibly a Cookie.
        return JSONResponse({"detail": "输入格式无效，请检查字段和长度"}, status_code=422)

    @app.get("/")
    @app.get("/dashboard")
    async def dashboard():
        return FileResponse(static / "index.html")

    @app.post("/admin/login")
    async def login(body: Login, request: Request):
        now = time.time()
        host = request.client.host if request.client else "local"
        auth.attempts = {k: v for k, v in auth.attempts.items() if v[1] > now-60}
        count, last = auth.attempts.get(host, (0, now))
        if count >= 10:
            raise HTTPException(429, "尝试过多，请稍后再试")
        if not secrets.compare_digest(body.key.encode(), store.admin_key.encode()):
            auth.attempts[host] = (count+1, now)
            raise HTTPException(401, "管理密钥不正确")
        auth.attempts.pop(host, None)
        auth.sessions = {k: v for k, v in auth.sessions.items() if v > now}
        if len(auth.sessions) >= 100:
            auth.sessions.pop(next(iter(auth.sessions)))
        token = secrets.token_urlsafe(40)
        auth.sessions[token] = now + 43200
        response = JSONResponse({"authenticated": True})
        response.set_cookie(auth.cookie_name(request), token, max_age=43200, httponly=True,
                            samesite="strict", secure=request.url.scheme == "https", path="/admin")
        return response

    @app.post("/admin/logout")
    async def logout(request: Request):
        auth.sessions.pop(request.cookies.get(auth.cookie_name(request), ""), None)
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(auth.cookie_name(request), path="/admin", httponly=True,
                               samesite="strict", secure=request.url.scheme == "https")
        return response

    @app.get("/admin/state")
    async def state():
        accounts = [pool.view(a) for a in store.accounts()]
        return {"accounts": accounts, "settings": pool.settings(), "events": store.events(),
                "worker_running": pool.task is not None and not pool.task.done(),
                "now": time.time(), "scheduling": "round-robin", "concurrency_per_account": 1}

    @app.get("/admin/accounts")
    async def accounts():
        return {"accounts": [pool.view(a) for a in store.accounts()]}

    @app.post("/admin/normalize-origin")
    async def normalize_origin(body: OriginInput):
        try:
            origin = workspace_origin(body.origin)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        return {"origin": origin, "corrected": origin != body.origin,
                "note": "已规范为 HTTPS 工作区根地址，接口路径只拼接一次斜杠"}

    async def save_account(body, expected=None):
        try:
            async with pool.mutation():
                result = await import_workspace_cookie(store, body.cookie, body.origin, expected_account_id=expected)
                store.set_health(result["account_id"], label=body.label)
        except (ValueError, httpx.HTTPError, KeyError):
            raise HTTPException(400, "验证失败，未保存：请检查工作区地址、完整 Cookie 及会话有效期") from None
        health = await pool.maintain(result["account_id"])
        return {"account": pool.view(store.account(result["account_id"])), "check": health}

    @app.post("/admin/accounts")
    async def add_account(body: AccountInput):
        return await save_account(body)

    def exists(account_id):
        if not store.account(account_id):
            raise HTTPException(404, "账号不存在")

    @app.put("/admin/accounts/{account_id}/session")
    async def update_session(account_id: str, body: AccountInput):
        exists(account_id)
        return await save_account(body, account_id)

    @app.patch("/admin/accounts/{account_id}")
    async def patch(account_id: str, body: AccountPatch):
        exists(account_id)
        async with pool.mutation():
            exists(account_id)
            if body.enabled is not None:
                store.patch_account(account_id, enabled=body.enabled)
            if body.label is not None:
                store.set_health(account_id, label=body.label)
        return {"account": pool.view(store.account(account_id))}

    @app.delete("/admin/accounts/{account_id}")
    async def delete(account_id: str):
        exists(account_id)
        async with pool.mutation():
            store.delete_account(account_id)
        return {"deleted": True}

    @app.post("/admin/accounts/{account_id}/check")
    async def check(account_id: str):
        exists(account_id)
        return await pool.maintain(account_id)

    @app.post("/admin/accounts/{account_id}/balance")
    async def balance(account_id: str):
        exists(account_id)
        return await pool.maintain(account_id, refresh=False)

    @app.post("/admin/check")
    async def check_all():
        semaphore = asyncio.Semaphore(2)
        async def check_one(account):
            async with semaphore:
                return await pool.maintain(account["id"], wait=False)
        return {"results": await asyncio.gather(*(check_one(a) for a in store.accounts()
                 if a["enabled"] and store.secret(a["id"]).get("scope") == "workspace"))}

    @app.put("/admin/settings")
    async def settings(body: Settings):
        store.set_setting("keepalive_enabled", body.enabled)
        store.set_setting("keepalive_interval", body.interval)
        for account in store.accounts():
            store.set_health(account["id"], next_check=0)
        pool.wake.set()
        return pool.settings()

    @app.post("/admin/api-key")
    async def api_key():
        return {"api_key": store.api_key}

    return auth
