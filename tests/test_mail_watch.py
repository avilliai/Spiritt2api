from __future__ import annotations

import asyncio
import json
import time
from email.message import EmailMessage
from email.utils import formatdate

from spiritt2api.mail import Mailbox, load_mailboxes, verification
from spiritt2api.mail_watch import watch
from spiritt2api.store import Store


def message(text="Your verification code is 314159", *, sender="SPIRITT <noreply@spiritt.ai>",
            recipient="test@hotmail.com", timestamp=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Date"] = formatdate(time.time() if timestamp is None else timestamp, usegmt=True)
    msg["Subject"] = "Verify your account"
    msg.set_content(text)
    return msg.as_bytes()


def test_extract_code():
    assert verification(message(), "test@hotmail.com", time.time() - 60) == {
        "type": "code", "value": "314159"}


def test_reject_other_mail_and_stale():
    now = time.time()
    assert verification(message(sender="Other <noreply@example.org>"), "test@hotmail.com", now) is None
    assert verification(message(recipient="someone@hotmail.com"), "test@hotmail.com", now) is None
    assert verification(message(timestamp=now - 3600), "test@hotmail.com", now) is None


def test_accept_verification_link_not_foreign_link():
    msg = EmailMessage()
    msg["From"] = "SPIRITT <noreply@spiritt.ai>"
    msg["To"] = "test@hotmail.com"
    msg["Date"] = formatdate(usegmt=True)
    msg.set_content('<a href="https://auth.spiritt.ai/realms/spiritt/login-actions/action-token?key=test">Verify</a>',
                    subtype="html")
    result = verification(msg.as_bytes(), "test@hotmail.com", time.time() - 60)
    assert result["type"] == "link"
    msg.set_payload('<a href="https://example.org/verify">Verify</a>')
    assert verification(msg.as_bytes(), "test@hotmail.com", time.time() - 60) is None


def test_watch_encrypts_result_and_never_writes_token_to_status(tmp_path, monkeypatch, capsys):
    from spiritt2api import mail_watch
    boxes = tmp_path / "input.txt"
    boxes.write_text("test@hotmail.com----password----client-id----original-token\n", "utf-8")
    store = Store(tmp_path / "data")

    class FakeOutlook:
        def __init__(self, mailbox):
            self.mailbox = mailbox

        async def access_token(self):
            self.mailbox.refresh_token = "rotated-token"
            return "access-secret"

        def _fetch(self, token, since):
            assert token == "access-secret"
            return {"type": "code", "value": "314159"}

    monkeypatch.setattr(mail_watch, "Outlook", FakeOutlook)
    result = asyncio.run(watch(store, boxes, timeout=1, interval=1))
    assert result["value"] == "314159"
    status = (store.directory / "mail-watch-status.json").read_text()
    stdout = capsys.readouterr().out
    for secret in ("rotated-token", "access-secret", "314159"):
        assert secret not in status
        assert secret not in stdout
    row = store.db.execute("SELECT secret FROM accounts").fetchone()[0]
    assert b"314159" not in row
    account = store.accounts()[0]
    assert store.secret(account["id"])["mail_verification"]["value"] == "314159"
    assert "original-token" in boxes.read_text()  # Original source unchanged.
    store.close()


def test_mailbox_parser_bom_and_duplicate(tmp_path):
    path = tmp_path / "boxes.txt"
    path.write_text("\ufefftest@hotmail.com----pw----client----token\n"
                    "TEST@hotmail.com----pw----client----token\n", "utf-8")
    assert len(load_mailboxes(path)) == 1
    assert "pw" not in repr(Mailbox("test@hotmail.com", "pw", "client", "token"))
