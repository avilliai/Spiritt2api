"""Single-process round-robin leases and bounded, browser-free session maintenance."""
from __future__ import annotations

import asyncio
import base64
import json
import math
import random
import time
from contextlib import asynccontextmanager

import httpx

from .upstream import UpstreamError
from .workspace import WorkspaceClient


def expiry_hint(cookies):
    try:
        cookie = next(c for c in cookies if c["name"] == "__Host-spiritt-function")
        value = json.loads(base64.urlsafe_b64decode(cookie["value"].split(".")[0] + "==="))
        expiry = value.get("e")
        return float(expiry) if isinstance(expiry, (int, float)) and math.isfinite(expiry) else None
    except (ValueError, KeyError, StopIteration, TypeError):
        return None


def balance_view(data):
    def number(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None
    if not isinstance(data, dict):
        raise ValueError("余额响应格式无效")
    daily = data.get("daily_free", {})
    if not isinstance(daily, dict):
        daily = {}
    result = {"total": number(data.get("balance")), "paid": number(data.get("paid_balance")),
              "daily_remaining": number(daily.get("remaining")), "daily_limit": number(daily.get("limit")),
              "reset_at": daily.get("reset_at") if isinstance(daily.get("reset_at"), str) else None}
    if result["total"] is None:
        raise ValueError("余额响应缺少数值")
    return result


class PoolUnavailable(Exception):
    pass


class PoolManager:
    def __init__(self, store, *, client_factory=WorkspaceClient):
        self.store, self.client_factory = store, client_factory
        self.condition = asyncio.Condition()
        self.busy = set()
        self.importing = False
        self.cursor = store.setting("round_robin_last_id")
        self.task = None
        self.wake = asyncio.Event()

    def settings(self):
        return {"enabled": self.store.setting("keepalive_enabled", True),
                "interval": self.store.setting("keepalive_interval", 600)}

    def available(self, account, *, check_busy=True):
        if (not account["enabled"] or account["state"] != "authenticated" or account["cooldown"] > time.time()
                or check_busy and account["id"] in self.busy):
            return False
        secret = self.store.secret(account["id"])
        if secret.get("scope") != "workspace":
            return False
        health = self.store.health(account["id"])
        balance = health.get("balance")
        # Don't confuse an old zero balance with a confirmed current zero after a daily reset.
        fresh = time.time() - health["balance_checked"] < self.settings()["interval"]
        return not (fresh and balance and balance["total"] <= 0)

    @asynccontextmanager
    async def lease(self, kind="chat", *, wait_seconds=30):
        deadline = time.monotonic() + wait_seconds
        async with self.condition:
            while True:
                ordered = self.store.accounts()
                ids = [a["id"] for a in ordered]
                if self.cursor in ids:
                    pivot = ids.index(self.cursor) + 1
                    ordered = ordered[pivot:] + ordered[:pivot]
                account = next((a for a in ordered if self.available(a)), None) if not self.importing else None
                if account:
                    self.busy.add(account["id"])
                    self.cursor = account["id"]
                    self.store.set_setting("round_robin_last_id", self.cursor)
                    self.store.set_health(account["id"], last_used=time.time())
                    break
                if not self.importing and not any(self.available(a, check_busy=False) for a in ordered):
                    raise PoolUnavailable("没有可用账号：请检查会话、余额、启用状态与冷却时间")
                if time.monotonic() >= deadline:
                    raise PoolUnavailable("账号均在使用中，请稍后重试")
                try:
                    await asyncio.wait_for(self.condition.wait(), timeout=min(1, max(.01, deadline-time.monotonic())))
                except TimeoutError:
                    pass
        start, status, code = time.monotonic(), 200, "ok"
        try:
            yield account
        except UpstreamError as error:
            status, code = error.status, error.code
            if status >= 500:
                self.store.outcome(account["id"], status)
            raise
        except httpx.HTTPError:
            status, code = 502, "network_error"
            self.store.outcome(account["id"], status)
            raise
        except BaseException:
            status, code = 499, "cancelled_or_invalid_input"
            raise
        finally:
            if kind == "chat":
                self.store.event(account["id"], kind, status, code, time.monotonic()-start)
            async with self.condition:
                self.busy.discard(account["id"])
                self.condition.notify_all()

    @asynccontextmanager
    async def mutation(self):
        # Prevent re-import/deletion racing with an in-flight client's stale cookie snapshot.
        async with self.condition:
            await self.condition.wait_for(lambda: not self.importing)
            self.importing = True
            try:
                await self.condition.wait_for(lambda: not self.busy)
            except BaseException:
                self.importing = False
                self.condition.notify_all()
                raise
        try:
            yield
        finally:
            async with self.condition:
                self.importing = False
                self.condition.notify_all()
            self.wake.set()

    async def maintain(self, account_id, *, refresh=True, wait=True):
        async with self.condition:
            if wait:
                await self.condition.wait_for(lambda: account_id not in self.busy and not self.importing)
            elif account_id in self.busy or self.importing:
                return {"account_id": account_id, "skipped": "busy"}
            account = self.store.account(account_id)
            if not account:
                raise KeyError(account_id)
            if self.store.secret(account_id).get("scope") != "workspace":
                return {"account_id": account_id, "skipped": "not_workspace"}
            self.busy.add(account_id)
        start = time.monotonic()
        previous = self.store.health(account_id)
        status, code, authenticated = 200, "checked", False
        now = time.time()
        refreshed = False
        renewal_warning = not refresh and previous["last_error"].startswith("上游未接受续期")
        try:
            secret = self.store.secret(account_id)
            async with self.client_factory(secret, timeout=25) as client:
                original_cookies = client.cookies()
                if refresh:
                    response = await client.request("POST", "/_auth/function/refresh")
                    refreshed = response.is_success
                    if not refreshed:
                        status = response.status_code
                        # A failed refresh may leave an existing session usable; verify it before discarding.
                        code = "refresh_rejected"
                response = await client.request("GET", "/api/v1/me")
                if response.status_code != 200:
                    status = response.status_code if response.status_code in {401, 403, 429} else 502
                    raise ValueError("身份验证失败")
                identity = response.json()
                if not isinstance(identity, dict) or not isinstance(identity.get("email"), str) or identity["email"].strip().lower() != account["email"] or not identity.get("id"):
                    status = 401
                    raise ValueError("身份不匹配")
                authenticated = True
                cookies = client.cookies()
                self.store.save_secret(account_id, {"cookies": cookies, "identity": identity,
                    "expires_hint": expiry_hint(cookies)}, "authenticated")
                self.store.set_health(account_id, last_checked=now,
                    last_error=previous["last_error"] if renewal_warning else "",
                    error_count=previous["error_count"] if renewal_warning else 0)
                if refreshed:
                    self.store.set_health(account_id, last_refreshed=now, refresh_count=previous["refresh_count"]+1)
                    code = "cookie_rotated" if cookies != original_cookies else "refresh_accepted"
                status_before_billing = status
                billing = await client.request("GET", "/api/v1/org/billing")
                if billing.status_code != 200:
                    status = billing.status_code
                    raise ValueError("余额查询失败")
                status = 502  # Parsing errors are upstream failures, never HTTP 200.
                balance = balance_view(billing.json())
                status = 200 if not refresh or refreshed else status_before_billing
                self.store.set_health(account_id, balance_json=json.dumps(balance), balance_checked=now)
                self.store.save_secret(account_id, {"cookies": client.cookies(), "expires_hint": expiry_hint(client.cookies())})
                interval = self.settings()["interval"]
                hint = expiry_hint(client.cookies())
                next_check = now + interval + random.uniform(0, min(30, interval/10))
                if hint:
                    next_check = max(now+60, min(next_check, hint-120))
                # Balance-only checks must not erase an outstanding renewal warning.
                if renewal_warning:
                    next_check = min(next_check, max(now+1, previous["next_check"]))
                if refresh and not refreshed:
                    next_check = min(next_check, now + 60)
                    self.store.set_health(account_id, last_error="上游未接受续期，当前会话仍有效；60 秒后重试",
                                          error_count=previous["error_count"] + 1)
                self.store.set_health(account_id, next_check=next_check)
                if status == 200 or refreshed:
                    status = 200
                return {"account_id": account_id, "authenticated": True, "refresh_accepted": refreshed,
                        "cookie_rotated": cookies != original_cookies, "balance": balance, "http_status": status}
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
            if isinstance(error, httpx.HTTPError):
                status, code = 502, "network_error"
            elif code not in {"refresh_rejected"}:
                code = "balance_error" if authenticated else "identity_error" if status in {401, 403} else "identity_retry"
            failures = previous["error_count"] + 1
            message = {"network_error": "网络暂不可用，将自动重试", "balance_error": "余额查询失败，会话仍有效",
                       "identity_error": "会话验证失败，请更新 Cookie", "identity_retry": "身份检查暂时失败，将自动重试", "refresh_rejected": "上游未接受续期，请关注到期时间"}[code]
            self.store.set_health(account_id, last_checked=now, last_error=message, error_count=failures,
                                  next_check=now+min(3600, 60*2**min(failures-1, 6)))
            if not authenticated and status in {401, 403}:
                self.store.patch_account(account_id, state="expired" if status == 401 else "blocked")
            return {"account_id": account_id, "authenticated": authenticated, "refresh_accepted": refreshed,
                    "http_status": status, "error": message}
        finally:
            self.store.event(account_id, "keepalive" if refresh else "check", status, code, time.monotonic()-start)
            async with self.condition:
                self.busy.discard(account_id)
                self.condition.notify_all()

    def view(self, account):
        secret = self.store.secret(account["id"])
        health = self.store.health(account["id"])
        return {**account, **health, "workspace_origin": secret.get("workspace_origin"),
                "provider": secret.get("provider"), "expires_hint": secret.get("expires_hint"),
                "in_use": account["id"] in self.busy, "eligible": self.available(account)}

    async def run_due(self):
        if not self.settings()["enabled"]:
            return []
        due = [a for a in self.store.accounts() if a["enabled"] and a["state"] == "authenticated"
               and self.store.health(a["id"])["next_check"] <= time.time()
               and self.store.secret(a["id"]).get("scope") == "workspace"]
        semaphore = asyncio.Semaphore(2)
        async def run(account):
            async with semaphore:
                return await self.maintain(account["id"], refresh=True, wait=False)
        return await asyncio.gather(*(run(a) for a in due))

    async def worker(self):
        while True:
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the task alive; never log tokens or raw upstream content.
                self.store.event(None, "scheduler", 500, "maintenance_iteration_failed")
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except TimeoutError:
                pass

    def start(self):
        self.task = asyncio.create_task(self.worker(), name="spiritt-keepalive")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
