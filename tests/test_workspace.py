import asyncio
import base64
import json

import httpx
import pytest

from spiritt2api import session_import
from spiritt2api.store import Store
from spiritt2api.workspace import COOKIE_NAME, WorkspaceClient, extract_cookie, probe_workspace, workspace_origin

ORIGIN = "https://abcdef1234.spiritt.app"


def token(host="abcdef1234.spiritt.app", provider="google-direct"):
    return base64.urlsafe_b64encode(json.dumps({"host": host, "idp": provider}).encode()).decode().rstrip("=") + ".signature"


def secret():
    return {"workspace_origin": ORIGIN, "cookies": [{"name": COOKIE_NAME, "value": token()}]}


@pytest.mark.parametrize("url", ["https://spiritt.app", ORIGIN + ".evil.test",
    ORIGIN + "/path", ORIGIN + "?q=1", ORIGIN + "#frag", "https://u:p@abcdef1234.spiritt.app", ORIGIN + ":8443"])
def test_origin_rejects_other_scopes(url):
    with pytest.raises(ValueError):
        workspace_origin(url)


def test_cookie_discards_analytics_and_normalizes_markdown():
    assert extract_cookie(r"analytics=abc; \_\_Host-spiritt-function=" + token()) == token()
    with pytest.raises(ValueError):
        extract_cookie(COOKIE_NAME + "=" + token() + "; " + COOKIE_NAME + "=" + token())
    with pytest.raises(ValueError):
        extract_cookie(COOKIE_NAME + "=" + token() + "\r\nX: a")


def test_replay_is_exact_origin_no_redirect():
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})
    async def run():
        async with WorkspaceClient(secret(), transport=httpx.MockTransport(handler)) as c:
            result = await c.request("GET", "/api/v1/me")
            assert result.status_code == 302
            for path in ["//elsewhere.example", "https://elsewhere.example/", "/\\elsewhere"]:
                with pytest.raises(ValueError):
                    await c.request("GET", path)
    asyncio.run(run())
    assert len(calls) == 1
    assert str(calls[0].url) == ORIGIN + "/api/v1/me"
    assert calls[0].headers["cookie"] == COOKIE_NAME + "=" + token()


def test_real_identity_json_required():
    async def run():
        for response in [httpx.Response(200, text="<html>Public page</html>"), httpx.Response(200, json={}),
                         httpx.Response(403, json={"error": "denied"})]:
            with pytest.raises(ValueError):
                await probe_workspace(secret(), transport=httpx.MockTransport(lambda _: response))
        result = await probe_workspace(secret(), transport=httpx.MockTransport(lambda _: httpx.Response(
            200, json={"id": "person-123", "email": "User@gmail.com"})))
        assert result["email"] == "user@gmail.com"
    asyncio.run(run())


@pytest.mark.parametrize("success", [True, False])
def test_import_only_persists_verified_identity(tmp_path, monkeypatch, success):
    s = Store(tmp_path)
    async def probe(session):
        if not success:
            raise ValueError("No verified identity")
        return {"email": "user@gmail.com", "identity": {"id": "123", "email": "user@gmail.com"},
                "cookies": [{**session["cookies"][0], "domain": "abcdef1234.spiritt.app", "host_only": True}], "onboarded": True}
    monkeypatch.setattr("spiritt2api.workspace.probe_workspace", probe)
    async def run():
        if not success:
            with pytest.raises(ValueError):
                await session_import.import_workspace_cookie(s, COOKIE_NAME + "=" + token(), ORIGIN, "google")
            assert s.accounts() == []
        else:
            one = await session_import.import_workspace_cookie(s, COOKIE_NAME + "=" + token(), ORIGIN, "google")
            two = await session_import.import_workspace_cookie(s, COOKIE_NAME + "=" + token(), ORIGIN, "google")
            assert one["account_id"] == two["account_id"]
            account = s.account(one["account_id"])
            saved = s.secret(account["id"])
            assert saved["scope"] == "workspace"
            assert saved["device"]["id"] == account["device_id"]
            assert saved["workspace_origin"] == ORIGIN
            assert token().encode() not in (tmp_path / "pool.sqlite3").read_bytes()
    asyncio.run(run())
    s.close()


def test_claimed_host_or_provider_never_selects_route(tmp_path):
    s = Store(tmp_path)
    for bad in [token("wrong.spiritt.app"), token(provider="apple")]:
        with pytest.raises(ValueError):
            asyncio.run(session_import.import_workspace_cookie(s, COOKIE_NAME + "=" + bad, ORIGIN, "google"))
    assert s.accounts() == []
    s.close()
