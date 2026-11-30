import asyncio
import copy
import json

import pytest

from spiritt2api.bootstrap import login
from spiritt2api.session_import import import_har, session_from_har
from spiritt2api.store import Store


def capture(url="https://workspaces.spiritt.ai/api/v1/me"):
    return {"log": {"entries": [{"request": {"method": "GET", "url": url,
             "headers": [{"name": "Cookie", "value": "session=secret; other=abc=="},
                         {"name": "User-Agent", "value": "captured-UA"}]},
             "response": {"status": 200, "content": {"text": '{"email":"user@gmail.com"}'}}}]}}


def test_extract_only_spiritt_cookies():
    raw = capture()
    raw["log"]["entries"].insert(0, {"request": {"method": "GET", "url": "https://accounts.google.com/",
        "headers": [{"name": "Cookie", "value": "SID=google-secret"}]}, "response": {"status": 200}})
    session = session_from_har(raw)
    assert "google-secret" not in json.dumps(session)
    assert {c["domain"] for c in session["cookies"]} == {"workspaces.spiritt.ai"}
    assert session["user_agent"] == "captured-UA"


@pytest.mark.parametrize("url", ["https://workspaces.spiritt.ai.evil.example/api/v1/me",
    "http://workspaces.spiritt.ai/api/v1/me", "https://auth.spiritt.ai/api/v1/me",
    "https://user:pw@workspaces.spiritt.ai/api/v1/me", "https://workspaces.spiritt.ai/api/v1/chat"])
def test_reject_other_urls(url):
    with pytest.raises(ValueError):
        session_from_har(capture(url))


def test_reject_sanitized_capture():
    raw = capture()
    raw["log"]["entries"][0]["request"]["headers"] = []
    with pytest.raises(ValueError, match="cookies"):
        session_from_har(raw)


def test_system_browser_only(tmp_path, monkeypatch):
    import webbrowser
    calls = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new: calls.append((url, new)) or True)
    store = Store(tmp_path)
    status = asyncio.run(login(store, "google"))
    assert status["mode"] == "system-browser"
    assert status["credentials_saved"] is False
    assert calls == [("https://workspaces.spiritt.ai/api/v1/auth/login?return_to=%2Fworkspaces", 2)]
    assert store.accounts() == []
    store.close()


@pytest.mark.parametrize("verified", [True, False])
def test_live_verification_required(tmp_path, monkeypatch, verified):
    from spiritt2api import session_import
    path = tmp_path / "capture.har"
    path.write_text(json.dumps(capture()), "utf-8")
    store = Store(tmp_path / "data")

    async def probe(session):
        return {"email": "user@gmail.com", "identity": {"email": "user@gmail.com"},
                "cookies": session["cookies"], "onboarded": True} if verified else None

    monkeypatch.setattr(session_import, "probe_session", probe)
    if verified:
        status = asyncio.run(import_har(store, path, "google"))
        assert status["http_verified"] is True
        secret = store.secret(status["account_id"])
        assert secret["provider"] == "google"
        assert len(secret["cookies"]) == 2
    else:
        with pytest.raises(ValueError, match="no account imported"):
            asyncio.run(import_har(store, path, "google"))
        assert store.accounts() == []
    assert path.read_text() == json.dumps(capture())
    store.close()
