from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from .auth import HUB, allowed_url, check_session
from .mail import load_mailboxes
from .store import Store


async def register(store: Store, mailbox_file: Path, index=0, timeout=900):
    """One explicit interactive enrollment, never an unattended account farm.

    Browser is isolated per account and closed after an authenticated HTTP session
    has been saved. Passwords/CAPTCHA/payment are exclusively manual UI actions.
    """
    from playwright.async_api import async_playwright

    mailbox = load_mailboxes(mailbox_file)[index]
    account = store.ensure_account(mailbox.address)
    account_id = account["id"]
    secret = store.secret(account_id)
    path = store.directory / "profiles" / account_id
    status_path = store.directory / "bootstrap-status.json"
    capture_path = store.directory / "captures" / account_id
    capture_path.mkdir(parents=True, exist_ok=True)

    def status(state, **extra):
        status_path.write_text(json.dumps({"state": state, "account_id": account_id,
                               "time": time.time(), **extra}, indent=2), "utf-8")
        print(json.dumps({"state": state, "account_id": account_id, **extra}), flush=True)

    async with async_playwright() as driver:
        channel = os.getenv("SPIRITT_BROWSER_CHANNEL", "msedge")
        context = await driver.chromium.launch_persistent_context(str(path), channel=channel, headless=False,
                    locale=secret["device"]["locale"], timezone_id=secret["device"]["timezone"],
                    viewport=secret["device"]["viewport"])
        page = context.pages[0] if context.pages else await context.new_page()
        tasks = set()
        counter = 0

        async def capture(response):
            nonlocal counter
            try:
                allowed_url(response.url)
                if "/api/" not in response.url or response.request.method not in ("POST", "GET"):
                    return
                # Encrypted trace permits later protocol adaptation without exposing tokens in logs.
                body = await response.body()
                if len(body) > 8 * 1024 * 1024:
                    return
                record = {"url": response.url, "status": response.status,
                          "method": response.request.method, "headers": await response.request.all_headers(),
                          "request": response.request.post_data, "content_type": response.headers.get("content-type", ""),
                          "response": body.decode("utf-8", "replace")}
                counter += 1
                (capture_path / f"{counter:05}.trace").write_bytes(store.cipher.encrypt(json.dumps(record).encode()))
            except Exception:
                pass  # A page closing during response capture must not destroy the saved session.

        def schedule(response):
            task = asyncio.create_task(capture(response))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        context.on("response", schedule)
        status("manual_registration", profile=str(path), mailbox_index=index)
        await page.goto(HUB + "/api/v1/auth/login?register=true&return_to=%2Fworkspaces")
        deadline = time.monotonic() + timeout
        authenticated = False
        try:
            while time.monotonic() < deadline and context.pages:
                state = await context.storage_state()
                store.save_secret(account_id, {"cookies": state["cookies"]})
                try:
                    result = await check_session(store, account_id)
                except Exception:
                    result = {"authenticated": False}
                if result["authenticated"]:
                    if not authenticated:
                        authenticated = True
                        status("saved_to_pool", **result)
                    # Allow the operator to finish onboarding and record a harmless chat request.
                    finish = store.directory / "bootstrap.finish"
                    if finish.exists():
                        finish.unlink()
                        status("complete", **result)
                        break
                await asyncio.sleep(5)
            else:
                status("saved_waiting_for_protocol" if authenticated else "timeout")
        finally:
            if context.pages:
                state = await context.storage_state()
                store.save_secret(account_id, {"cookies": state["cookies"]})
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await context.close()
    return store.account(account_id)


def provider_url(html: str, provider: str) -> str:
    """Use the live page's broker URL, preserving its state/PKCE/cookie session."""
    aliases = {"google": "google-direct", "apple": "apple"}
    if provider not in aliases:
        raise ValueError("Provider must be google or apple")
    soup = BeautifulSoup(html, "html.parser")
    anchor = soup.find("a", id="social-" + provider)
    if anchor is None or not anchor.get("href"):
        raise ValueError("Requested provider link was not exposed by the current login page")
    url = urljoin("https://auth.spiritt.ai", anchor["href"])
    parsed = urlparse(allowed_url(url))
    expected = "/realms/spiritt/broker/" + aliases[provider] + "/login"
    if parsed.hostname != "auth.spiritt.ai" or parsed.path != expected:
        raise ValueError("Login provider link does not match the official Spiritt broker")
    return url


def persist_oauth(store, provider, result, profile, device, user_agent):
    """Pool key comes exclusively from authenticated /me, never a form field."""
    account = store.ensure_account(result["email"])
    # Keep an established account's device ID stable across reauthorization.
    device = {**device, "id": account["device_id"]}
    state = "authenticated" if result["onboarded"] else "onboarding_required"
    store.save_secret(account["id"], {"cookies": result["cookies"], "identity": result["identity"],
                      "provider": provider, "user_agent": user_agent, "device": device,
                      "profile": str(profile), "authorized_at": time.time()}, state)
    return store.account(account["id"])


async def login(store: Store, provider: str, *, open_browser=True):
    """Open the OS browser, never a WebDriver/embedded browser, for manual OAuth.

    The normal browser retains its own credentials. Import only a user-exported
    Spiritt /api/v1/me request afterwards; no remote debugging or provider cookies.
    """
    import webbrowser

    if provider not in {"google", "apple"}:
        raise ValueError("Provider must be google or apple")
    url = HUB + "/api/v1/auth/login?return_to=%2Fworkspaces"
    opened = bool(webbrowser.open(url, new=2)) if open_browser else False
    result = {"state": "awaiting_manual_session_import", "provider": provider,
              "mode": "system-browser", "browser_launch_accepted": opened,
              "login_url": url, "time": time.time(), "credentials_saved": False,
              "next": "Complete sign-in in your normal browser, then import-har from a Spiritt /api/v1/me capture"}
    (store.directory / "oauth-status.json").write_text(json.dumps(result, indent=2), "utf-8")
    return result
