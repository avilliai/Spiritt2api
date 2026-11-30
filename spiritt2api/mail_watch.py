"""Temporary, read-only Outlook receiver for the explicitly selected registration mailbox."""
from __future__ import annotations

import asyncio
import imaplib
import json
import time
from pathlib import Path

import httpx

from .mail import Outlook, load_mailboxes
from .store import Store


async def watch(store: Store, mailbox_file: Path, *, index=0, timeout=600, interval=5,
                since: float | None = None):
    if not 1 <= timeout <= 3600 or not 1 <= interval <= 60:
        raise ValueError("timeout must be 1..3600 seconds; interval must be 1..60 seconds")
    mailboxes = load_mailboxes(mailbox_file)
    if not 0 <= index < len(mailboxes):
        raise ValueError("Mailbox index out of range")
    mailbox = mailboxes[index]
    account = store.ensure_account(mailbox.address)
    receiver = Outlook(mailbox)
    # Keep rotations local and encrypted; do not rewrite the user's input file.
    previous = store.secret(account["id"]).get("outlook_refresh_token")
    if previous:
        mailbox.refresh_token = previous
    if since is None:
        since = time.time() - 300
        bootstrap = store.directory / "bootstrap-status.json"
        if bootstrap.exists():
            record = json.loads(bootstrap.read_text("utf-8"))
            if record.get("account_id") == account["id"]:
                since = max(float(record["time"]) - 30, time.time() - 900)
    status_path = store.directory / "mail-watch-status.json"

    def emit(state, **fields):
        status = {"state": state, "account_id": account["id"], "time": time.time(), **fields}
        status_path.write_text(json.dumps(status, indent=2), "utf-8")
        print(json.dumps(status), flush=True)

    emit("connecting", since=since)
    deadline = time.monotonic() + timeout
    ready = False
    attempts = 0
    while time.monotonic() < deadline:
        try:
            token = await receiver.access_token()
            store.save_secret(account["id"], {"outlook_refresh_token": mailbox.refresh_token})
            result = await asyncio.to_thread(receiver._fetch, token, since)
            if not ready:
                emit("listening", oauth="ok", imap="ok", interval=interval, timeout=timeout)
                ready = True
            if result:
                stored = {**result, "received_at": time.time(), "since": since}
                store.save_secret(account["id"], {"mail_verification": stored})
                emit("received", kind=result["type"], encrypted_store="pool.sqlite3")
                # The requested OTP is returned only to the foreground caller, never status files.
                return stored
            attempts = 0
        except (httpx.HTTPError, imaplib.IMAP4.error, OSError, RuntimeError) as exc:
            attempts += 1
            emit("retrying", error_type=type(exc).__name__, attempt=attempts)
            if attempts >= 3:
                emit("failed", error_type=type(exc).__name__)
                raise RuntimeError("Mail receiver failed after 3 attempts; no credentials logged") from None
        await asyncio.sleep(min(interval, max(0, deadline - time.monotonic())))
    emit("timeout")
    raise TimeoutError("No recent Spiritt verification mail received before deadline")
