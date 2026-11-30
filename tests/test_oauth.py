from pathlib import Path

import pytest

from spiritt2api.bootstrap import persist_oauth, provider_url
from spiritt2api.store import Store


@pytest.mark.parametrize("provider,alias", [("google", "google-direct"), ("apple", "apple")])
def test_provider_url_preserves_session(provider, alias):
    html = f'<a id="social-{provider}" href="/realms/spiritt/broker/{alias}/login?state=abc&amp;tab_id=xyz">Sign in</a>'
    assert provider_url(html, provider) == f"https://auth.spiritt.ai/realms/spiritt/broker/{alias}/login?state=abc&tab_id=xyz"


@pytest.mark.parametrize("href", ["https://evil.example/login", "https://x.auth.spiritt.ai/realms/spiritt/broker/apple/login", "/realms/spiritt/broker/google-direct/login", "javascript:alert(1)"])
def test_reject_wrong_broker(href):
    with pytest.raises(ValueError):
        provider_url(f'<a id="social-apple" href="{href}">Sign in</a>', "apple")


def test_unknown_provider_and_missing_link():
    with pytest.raises(ValueError):
        provider_url("", "apple")
    with pytest.raises(ValueError):
        provider_url("", "untrusted")


def test_pool_uses_actual_identity_and_stable_device(tmp_path):
    store = Store(tmp_path)
    store.ensure_account("pending@hotmail.com")
    result = {"email": "actual@gmail.com", "cookies": [{"name": "session", "value": "secret"}],
              "identity": {"email": "actual@gmail.com"}, "onboarded": False}
    device = {"id": "not-authoritative", "locale": "en-US"}
    account = persist_oauth(store, "google", result, Path("profile"), device, "test-agent")
    assert account["email"] == "actual@gmail.com"
    assert account["state"] == "onboarding_required"
    assert store.secret(account["id"])["device"]["id"] == account["device_id"]
    result["onboarded"] = True
    refreshed = persist_oauth(store, "google", result, Path("profile2"), {"id": "new"}, "test-agent")
    assert refreshed["id"] == account["id"]
    assert refreshed["device_id"] == account["device_id"]
    assert refreshed["state"] == "authenticated"
    assert store.accounts()[0]["state"] == "pending"
    assert "secret" not in account
    store.close()
