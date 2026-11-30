"""Host-bound workspace sessions. Never forward a workspace cookie to the hub."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import httpx

COOKIE_NAME = "__Host-spiritt-function"


def workspace_origin(value: str) -> str:
    """Correct harmless paste errors while retaining exact-host/HTTPS isolation.

    The canonical origin never ends with a slash. Paths, credentials, queries,
    fragments and foreign hosts are rejected rather than silently discarded.
    """
    message = "请输入工作区根地址，例如 https://example1234.spiritt.app；不要附带页面路径、查询参数或登录信息"
    if not isinstance(value, str):
        raise ValueError(message)
    value = value.strip().strip("`\"'").strip()
    if not value or len(value) > 2048 or re.search(r"[\x00-\x20\x7f\\]|\s", value):
        raise ValueError(message)
    if value.startswith("//"):
        value = "https:" + value
    elif not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*://", value):
        value = "https://" + value
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in {"http", "https"} and parsed.username is None and parsed.password is None
                 and parsed.port in (None, 443) and not parsed.query and not parsed.fragment
                 and not parsed.path.strip("/")
                 and re.fullmatch(r"[a-z0-9]{6,64}\.spiritt\.app", parsed.hostname or ""))
    except ValueError:
        raise ValueError(message) from None
    if not valid:
        raise ValueError(message)
    # Even an explicitly pasted http:// address is upgraded before any network request.
    return "https://" + parsed.hostname


def extract_cookie(text: str) -> str:
    text = re.sub(r"\\+_", "_", text.strip())
    if len(text) > 65536 or "\r" in text or "\n" in text:
        raise ValueError("Cookie must be a single line, at most 64 KiB")
    values = re.findall(r"(?:^|;\s*)" + re.escape(COOKIE_NAME) + r"=([A-Za-z0-9_.-]+)(?=;|$)", text)
    if len(values) != 1:
        raise ValueError("Expected exactly one __Host-spiritt-function cookie")
    return values[0]


class WorkspaceClient:
    """Only relative paths; no redirected, foreign-host, or ambient proxy traffic."""

    def __init__(self, secret, *, transport=None, timeout=60):
        self.origin = workspace_origin(secret["workspace_origin"])
        cookies = [c["value"] for c in secret.get("cookies", []) if c.get("name") == COOKIE_NAME]
        if len(cookies) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+", cookies[0]):
            raise ValueError("Missing or malformed host-bound session")
        self.client = httpx.AsyncClient(base_url=self.origin, follow_redirects=False,
            trust_env=False, timeout=timeout, transport=transport,
            headers={"Cookie": COOKIE_NAME + "=" + cookies[0],
                     "User-Agent": secret.get("user_agent", "Spiritt2api/0.1"),
                     "Origin": self.origin, "Referer": self.origin + "/"})

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.client.__aexit__(*args)

    async def request(self, method, path, **kwargs):
        if (not path.startswith("/") or path.startswith("//") or "\\" in path
                or urlsplit(path).scheme or urlsplit(path).netloc
                or kwargs.get("follow_redirects") or "headers" in kwargs):
            raise ValueError("Workspace requests must remain on the exact imported origin")
        response = await self.client.request(method, path, **kwargs)
        # Honor only a host-only Secure replacement from this same origin.
        for cookie in response.cookies.jar:
            if cookie.name == COOKIE_NAME and cookie.secure and not cookie.domain_specified and cookie.path == "/":
                self.client.headers["Cookie"] = COOKIE_NAME + "=" + cookie.value
        return response

    def cookies(self):
        value = self.client.headers["Cookie"].split("=", 1)[1]
        return [{"name": COOKIE_NAME, "value": value, "domain": urlsplit(self.origin).hostname,
                 "path": "/", "secure": True, "host_only": True}]


async def probe_workspace(secret, *, transport=None):
    async with WorkspaceClient(secret, transport=transport) as client:
        response = await client.request("GET", "/api/v1/me")
        if response.status_code == 401:
            refresh = await client.request("POST", "/_auth/function/refresh")
            if refresh.is_success:
                response = await client.request("GET", "/api/v1/me")
        if response.status_code != 200:
            raise ValueError(f"Workspace session not authenticated (HTTP {response.status_code}); no account imported")
        try:
            identity = response.json()
        except (ValueError, json.JSONDecodeError):
            raise ValueError("Workspace identity endpoint did not return JSON") from None
        if (not isinstance(identity, dict) or not isinstance(identity.get("id"), str)
                or not isinstance(identity.get("email"), str) or "@" not in identity["email"]):
            raise ValueError("Workspace identity response lacks a verified id/email")
        return {"identity": identity, "email": identity["email"].strip().lower(),
                "cookies": client.cookies(), "onboarded": True}
