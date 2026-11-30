from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx

HUB = "https://workspaces.spiritt.ai"
AUTH = "https://auth.spiritt.ai"


def allowed_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment
            or parsed.port not in (None, 443) or not (host == "spiritt.ai" or host.endswith(".spiritt.ai"))):
        raise ValueError("Only HTTPS Spiritt upstream URLs are allowed")
    return url


def cookie_jar(cookies):
    jar = httpx.Cookies()
    for item in cookies:
        domain = str(item.get("domain", "")).lstrip(".")
        if domain == "spiritt.ai" or domain.endswith(".spiritt.ai"):
            jar.set(item["name"], item["value"], domain=item["domain"], path=item.get("path", "/"))
    return jar


def export_cookies(jar):
    return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
             "secure": c.secure, "expires": c.expires if c.expires is not None else -1}
            for c in jar.jar]


def http_client(secret, **kwargs):
    return httpx.AsyncClient(cookies=cookie_jar(secret.get("cookies", [])), timeout=60,
                             follow_redirects=False, headers={"User-Agent": secret.get("user_agent", "Spiritt2api/0.1"),
                             "Accept": "application/json", "Origin": HUB, "Referer": HUB + "/"}, **kwargs)


async def check_session(store, account_id):
    secret = store.secret(account_id)
    if secret.get("scope") == "workspace":
        from .workspace import probe_workspace
        try:
            result = await probe_workspace(secret)
        except ValueError:
            store.outcome(account_id, 401)
            return {"authenticated": False, "scope": "workspace"}
        if result["email"] != store.account(account_id)["email"]:
            raise ValueError("Verified identity changed; refusing to overwrite account")
        store.save_secret(account_id, {"cookies": result["cookies"], "identity": result["identity"]}, "authenticated")
        return {"http_status": 200, "authenticated": True, "onboarded": True, "scope": "workspace"}
    async with http_client(secret) as client:
        response = await client.get(HUB + "/api/v1/me")
        if response.status_code == 401:
            refreshed = await client.post(HUB + "/api/v1/auth/refresh")
            if refreshed.is_success:
                response = await client.get(HUB + "/api/v1/me")
        if response.status_code != 200:
            store.outcome(account_id, response.status_code)
            return {"http_status": response.status_code, "authenticated": False}
        data = response.json()
        state = "authenticated" if data.get("org_id") else "onboarding_required"
        store.save_secret(account_id, {"cookies": export_cookies(client.cookies), "identity": data}, state)
        return {"http_status": 200, "authenticated": True, "onboarded": bool(data.get("org_id"))}


async def probe_session(secret):
    """Read identity before choosing an account; never bind OAuth to a mailbox guess."""
    async with http_client(secret) as client:
        response = await client.get(HUB + "/api/v1/me")
        if response.status_code == 401:
            refreshed = await client.post(HUB + "/api/v1/auth/refresh")
            if refreshed.is_success:
                response = await client.get(HUB + "/api/v1/me")
        if response.status_code != 200:
            return None
        data = response.json()
        email = data.get("email")
        if not isinstance(email, str) or "@" not in email:
            return None
        return {"identity": data, "cookies": export_cookies(client.cookies),
                "email": email.strip().lower(), "onboarded": bool(data.get("org_id"))}


async def inspect_registration():
    async with httpx.AsyncClient(timeout=40, follow_redirects=True) as client:
        response = await client.get(HUB + "/api/v1/auth/login", params={"register": "true", "return_to": "/workspaces"})
        response.raise_for_status()
        page = response.text
        return {"http_status": response.status_code,
                "auth_host": urlparse(str(response.url)).hostname,
                "captcha_required": bool(re.search(r'"recaptchaRequired"\s*:\s*true', page)),
                "password_required": bool(re.search(r'"passwordRequired"\s*:\s*true', page)),
                "transport": "http", "session_created": False}
