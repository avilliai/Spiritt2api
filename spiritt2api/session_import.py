"""Import a user-exported Spiritt session, not Google/Apple credentials."""
from __future__ import annotations

import base64
import json
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlparse

from .auth import HUB, probe_session
from .bootstrap import persist_oauth

MAX_HAR_BYTES = 32 * 1024 * 1024


async def import_workspace_cookie(store, text: str, origin: str, provider: str | None = None, *, expected_account_id=None):
    from .workspace import COOKIE_NAME, extract_cookie, probe_workspace, workspace_origin

    if provider not in {None, "google", "apple"}:
        raise ValueError("Provider must be google or apple")
    origin = workspace_origin(origin)
    value = extract_cookie(text)
    # These are UNVERIFIED consistency hints, not authentication evidence.
    try:
        claims = json.loads(base64.urlsafe_b64decode(value.split(".")[0] + "==="))
    except (ValueError, UnicodeError):
        raise ValueError("Malformed workspace cookie") from None
    if not isinstance(claims, dict) or claims.get("host") != urlparse(origin).hostname:
        raise ValueError("Cookie host does not match the explicitly selected workspace")
    if provider is None:
        provider = {"google-direct": "google", "apple": "apple"}.get(claims.get("idp"))
    if provider is None or claims.get("idp") != {"google": "google-direct", "apple": "apple"}[provider]:
        raise ValueError("Cookie provider does not match selected provider")
    session = {"workspace_origin": origin, "cookies": [{"name": COOKIE_NAME, "value": value}],
               "user_agent": "Spiritt2api/0.1"}
    result = await probe_workspace(session)
    if expected_account_id:
        expected = store.account(expected_account_id)
        if not expected or expected["email"] != result["email"]:
            raise ValueError("此 Cookie 不属于正在更新的账号，未保存")
    account = persist_oauth(store, provider, result, "manual-workspace-cookie",
                           {"locale": "en-US", "timezone": "Europe/Moscow"}, session["user_agent"])
    store.save_secret(account["id"], {"scope": "workspace", "workspace_origin": origin,
                      "workspace_id": urlparse(origin).hostname.split(".")[0],
                      "expires_hint": claims.get("e")}, "authenticated")
    store.patch_account(account["id"], cooldown=0)
    store.set_health(account["id"], last_error="", error_count=0, next_check=0)
    status = {"state": "saved_to_pool", "account_id": account["id"], "provider": provider,
              "workspace_origin": origin, "http_verified": True, "credentials_saved": True,
              "time": time.time()}
    (store.directory / "oauth-status.json").write_text(json.dumps(status, indent=2), "utf-8")
    return status


def session_from_har(har: dict):
    """Use the last successful exact-host /me request; never replay HAR URLs."""
    candidates = []
    for entry in har.get("log", {}).get("entries", []):
        request = entry.get("request", {})
        parsed = urlparse(request.get("url", ""))
        if (parsed.scheme != "https" or parsed.netloc != "workspaces.spiritt.ai"
                or parsed.path != "/api/v1/me" or request.get("method") != "GET"
                or entry.get("response", {}).get("status") != 200):
            continue
        headers = {str(h["name"]).lower(): str(h["value"]) for h in request.get("headers", [])
                   if "name" in h and "value" in h}
        cookie_map = {}
        if headers.get("cookie"):
            cookie = SimpleCookie()
            cookie.load(headers["cookie"])
            cookie_map.update({k: v.value for k, v in cookie.items()})
        for item in request.get("cookies", []):
            if isinstance(item.get("name"), str) and isinstance(item.get("value"), str):
                cookie_map[item["name"]] = item["value"]
        if not cookie_map:
            continue
        user_agent = headers.get("user-agent", "")
        if "\r" in user_agent or "\n" in user_agent:
            raise ValueError("Invalid User-Agent in capture")
        # The response is only an identity-consistency hint, never authentication proof.
        content = entry.get("response", {}).get("content", {})
        recorded_email = None
        try:
            text = content.get("text", "")
            if content.get("encoding") == "base64":
                text = base64.b64decode(text, validate=True).decode("utf-8")
            recorded_email = json.loads(text).get("email")
        except (ValueError, TypeError, AttributeError, UnicodeError):
            pass
        candidates.append({"cookies": [{"name": name, "value": value, "domain": "workspaces.spiritt.ai",
                                       "path": "/", "secure": True} for name, value in cookie_map.items()],
                           "user_agent": user_agent or "Spiritt2api/0.1", "recorded_email": recorded_email})
    if not candidates:
        raise ValueError("No successful Spiritt /api/v1/me request with cookies found. A sanitized HAR may omit cookies.")
    return candidates[-1]


async def import_har(store, path: Path, provider: str):
    if provider not in {"google", "apple"}:
        raise ValueError("Provider must be google or apple")
    if path.stat().st_size > MAX_HAR_BYTES:
        raise ValueError("HAR exceeds 32 MiB; export only the Spiritt /api/v1/me request")
    try:
        har = json.loads(path.read_text("utf-8-sig"))
    except (ValueError, UnicodeError):
        raise ValueError("Invalid HAR JSON") from None
    session = session_from_har(har)
    result = await probe_session(session)
    if not result:
        raise ValueError("Spiritt did not verify this session over HTTP; no account imported")
    recorded = session.get("recorded_email")
    if recorded and (not isinstance(recorded, str) or recorded.strip().lower() != result["email"]):
        raise ValueError("Captured identity does not match live Spiritt identity; no account imported")
    account = persist_oauth(store, provider, result, "system-browser-import",
                           {"locale": "en-US", "timezone": "Europe/Moscow"}, session["user_agent"])
    status = {"state": "saved_to_pool", "account_id": account["id"], "provider": provider,
              "http_verified": True, "onboarded": result["onboarded"], "credentials_saved": True,
              "time": time.time()}
    (store.directory / "oauth-status.json").write_text(json.dumps(status, indent=2), "utf-8")
    return status
